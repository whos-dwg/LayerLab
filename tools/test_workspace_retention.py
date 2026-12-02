"""Behavior checks for manual job and artifact cleanup."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src/dwg-layer-standardizer"))
from cadlayer.workspace import JobActivityMiddleware, delete_expired_jobs, expired_jobs, job_lock


class WorkspaceRetentionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        (ROOT / "temp").mkdir(exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT / "temp")))

    def job(self):
        identity = uuid.uuid4()
        folder = self.root / str(identity)
        folder.mkdir()
        (folder / "inventory.json").write_text(json.dumps({
            "schema": "cad-layer-inventory/v1", "filename": "fixture.dwg", "job_id": str(identity)
        }), encoding="utf-8")
        return identity, folder

    def create_run(self, identity, folder, status):
        run_id = uuid.uuid4()
        artifacts = self.root / f"run-{run_id.hex}"
        output = artifacts / "output"
        output.mkdir(parents=True)
        (artifacts / "run.json").write_text(json.dumps({
            "job_id": str(identity), "run_id": str(run_id), "status": status
        }), encoding="utf-8")
        history = folder / "runs"
        history.mkdir(exist_ok=True)
        (history / f"{run_id}.run").touch()
        return artifacts, output

    def age(self, *folders):
        then = time.time() - 31 * 86400
        for folder in folders:
            for path in folder.rglob("*"):
                if path.is_file():
                    os.utime(path, (then, then))

    def test_preview_and_delete_only_expired_selected_jobs_and_owned_artifacts(self):
        yes, job = self.job()
        artifacts, output = self.create_run(yes, job, "verified")
        (output / "verified_standardized.dwg").touch()
        older, other = self.job()
        recent, fresh = self.job()
        self.age(job, artifacts, other)
        preview = {item["job_id"]: item for item in expired_jobs(self.root)["jobs"]}
        self.assertEqual(set(preview), {str(yes), str(older)})
        self.assertTrue(preview[str(yes)]["has_outputs"])
        self.assertTrue(artifacts.exists())
        result = delete_expired_jobs(self.root, [yes, recent])
        self.assertEqual(result, {"removed": [str(yes)], "skipped": [str(recent)], "failed": []})
        self.assertFalse(job.exists())
        self.assertFalse(artifacts.exists())
        self.assertTrue(other.exists() and fresh.exists())

    def test_cleanup_keeps_running_unknown_and_unreconciled_jobs(self):
        running, active = self.job()
        run_artifacts, _ = self.create_run(running, active, "running")
        unknown, legacy = self.job()
        (legacy / "runs").mkdir()
        (legacy / "runs" / f"{uuid.uuid4()}.verified").touch()
        trust, recorded = self.job()
        trust_artifacts, output = self.create_run(trust, recorded, "failed")
        (output / "load.trust").touch()
        self.age(active, run_artifacts, legacy, recorded, trust_artifacts)
        self.assertEqual(expired_jobs(self.root)["jobs"], [])
        result = delete_expired_jobs(self.root, [running, unknown, trust])
        self.assertEqual(result["skipped"], [str(running), str(unknown), str(trust)])
        self.assertTrue(run_artifacts.exists() and trust_artifacts.exists() and legacy.exists())

    def test_failed_cleanup_reports_the_preserved_staging_directory(self):
        job_id, folder = self.job()
        self.age(folder)
        with patch("cadlayer.workspace.shutil.rmtree", side_effect=PermissionError("Release the fixture handle")):
            result = delete_expired_jobs(self.root, [job_id])
        self.assertEqual(result["failed"], [str(job_id)])
        self.assertEqual(result["removed"], [])
        retained = Path(result["retained_paths"][str(job_id)][0])
        self.assertEqual(retained.parent, self.root)
        self.assertTrue(retained.name.startswith(".retired-"))
        self.assertTrue((retained / "inventory.json").is_file())

    async def test_job_read_lease_blocks_cleanup_and_refreshes_after_preview(self):
        job_id, folder = self.job()
        self.age(folder)
        self.assertEqual(len(expired_jobs(self.root)["jobs"]), 1)
        seen = []

        async def serve(scope, receive, send):
            with job_lock(self.root, job_id) as shared:
                self.assertTrue(shared)
            # A protected request owns its lease until the response has been sent.
            with job_lock(self.root, job_id, exclusive=True) as acquired:
                seen.append(acquired)
            self.assertEqual(delete_expired_jobs(self.root, [job_id])["skipped"], [str(job_id)])

        middleware = JobActivityMiddleware(serve, lambda: self.root)
        await middleware({"type": "http", "path": f"/api/jobs/{job_id}/files/inventory.json"}, None, None)
        self.assertEqual(seen, [False])
        self.assertEqual(delete_expired_jobs(self.root, [job_id])["skipped"], [str(job_id)])
        self.assertTrue(folder.exists())
