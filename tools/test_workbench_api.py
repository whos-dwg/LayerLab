"""Regression tests for conversion runs and local API request checks."""
from io import BytesIO
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

import ezdxf
from fastapi import HTTPException, Request, Response

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src/dwg-layer-standardizer"))

from cadlayer import app as api


class ConversionRunTests(unittest.TestCase):
    def setUp(self):
        (ROOT / "temp").mkdir(exist_ok=True)
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT / "temp")))
        self.enterContext(patch.object(api, "WORKSPACE", workspace))
        self.enterContext(patch.object(api, "STANDARD_PATH", api.BASE / "standards/DEMO_STANDARD.json"))
        self.inventory = api.demo()["inventory"]
        self.job_id = self.inventory["job_id"]
        self.job_folder = workspace / self.job_id
        self.source = self.job_folder / self.inventory["filename"]
        self.layer = next(layer["name"] for layer in self.inventory["layers"]
                          if not layer["protected"] and layer["counts"]["model"])

    def payload(self, target, color=7):
        actions = [{"source": layer["name"], "decision": "keep"} for layer in self.inventory["layers"]]
        next(action for action in actions if action["source"] == self.layer).update(decision="map", target=target)
        return api.ActionsPayload(standard={"layers": [{"name": target, "aci": color}]}, actions=actions)

    def test_changed_mapping_and_standard_produce_distinct_downloads(self):
        before = self.source.read_bytes()
        first = api.convert(self.job_id, self.payload("TEST-FIRST"))
        second_id = uuid.uuid4()
        second = api.convert(self.job_id, self.payload("TEST-SECOND", color=3), second_id)

        for result, target, color in [(first, "TEST-FIRST", 7), (second, "TEST-SECOND", 3)]:
            with self.subTest(target=target):
                run_id = uuid.UUID(result["run_id"])
                self.assertEqual(api.conversion_result(self.job_id, run_id), result)
                response = api.run_download(self.job_id, run_id, result["output"])
                drawing = ezdxf.readfile(response.path)
                self.assertTrue(drawing.modelspace().query(f'*[layer=="{target}"]'))
                self.assertEqual(drawing.layers.get(target).dxf.color, color)

        self.assertNotEqual(first["download_prefix"], second["download_prefix"])
        self.assertEqual(api.conversion_result(self.job_id), second)
        self.assertEqual(self.source.read_bytes(), before)
        with self.assertRaises(HTTPException) as error:
            api.convert(self.job_id, self.payload("TEST-DUPLICATE"), second_id)
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(api.conversion_result(self.job_id, second_id), second)

    def test_late_failure_cannot_publish_a_run_even_with_a_pass_report(self):
        previous = api.convert(self.job_id, self.payload("TEST-FIRST"))
        failed = uuid.uuid4()
        convert_dxf = api.convert_dxf

        def late_failure(*args):
            self.assertEqual(api.conversion_status(self.job_id, failed)["status"], "running")
            convert_dxf(*args)
            raise ValueError("Fixture late failure")

        with patch.object(api, "convert_dxf", side_effect=late_failure):
            with self.assertRaisesRegex(ValueError, "Fixture late failure"):
                api.convert(self.job_id, self.payload("TEST-SECOND"), failed)

        with self.assertRaises(HTTPException) as result_error:
            api.conversion_result(self.job_id, failed)
        with self.assertRaises(HTTPException) as file_error:
            api.run_download(self.job_id, failed, previous["output"])
        self.assertEqual(result_error.exception.status_code, 404)
        self.assertEqual(file_error.exception.status_code, 404)
        self.assertEqual(api.conversion_result(self.job_id), previous)
        self.assertEqual(api.conversion_status(self.job_id, failed)["status"], "failed")
        self.assertEqual(api.run_record(self.job_folder, failed)["job_id"], self.job_id)
        self.assertTrue((self.job_folder / "runs" / f"{failed}.run").is_file())

    def test_legacy_job_artifacts_are_still_available(self):
        payload = self.payload("TEST-LEGACY")
        legacy = api.convert_dxf(self.source, self.inventory, payload.standard,
                                 payload.actions, self.job_folder / "output")
        result = api.conversion_result(self.job_id)
        self.assertEqual(result["download_prefix"], f"/api/jobs/{self.job_id}/files/")
        self.assertEqual(api.download(self.job_id, legacy["output"]).path,
                         self.job_folder / "output" / legacy["output"])
        with self.assertRaises(HTTPException) as error:
            api.conversion_result(self.job_id, uuid.uuid4())
        self.assertEqual(error.exception.status_code, 404)
        invalid = self.job_folder / "runs" / "bad-name.verified"
        invalid.parent.mkdir()
        invalid.touch()
        self.assertEqual(api.conversion_result(self.job_id), result)

    def test_dws_uses_the_selected_run_inputs_and_verified_dwg(self):
        run_ids = [uuid.uuid4(), uuid.uuid4()]
        output_name = "fixture_standardized.dwg"
        for run_id in run_ids:
            folder = api.run_artifacts(self.job_folder, run_id)
            output = folder / "output"
            output.mkdir(parents=True)
            (output / output_name).touch()
            (output / "mapping.json").write_text("{}", encoding="utf-8")
            (output / "validation.json").write_text(json.dumps({
                "status": "PASS", "output": {"path": str(output / output_name), "save_reopen": True},
            }), encoding="utf-8")
            marker = api.run_marker(self.job_folder, run_id)
            marker.parent.mkdir(exist_ok=True)
            marker.touch()

        selected = run_ids[0]
        result = api.conversion_result(self.job_id, selected)
        with self.assertRaisesRegex(HTTPException, "run_id") as error:
            api.dws_result(self.job_id)
        self.assertEqual(error.exception.status_code, 400)
        self.assertEqual(result["dws_endpoint"], f"/api/jobs/{self.job_id}/dws?run_id={selected}")
        with patch.object(api, "create_dws", return_value={"status": "PASS"}) as create:
            dws = api.dws_result(self.job_id, selected)
        folder = api.run_artifacts(self.job_folder, selected)
        create.assert_called_once_with(self.source, folder / "output" / output_name,
                                       folder / "native-convert-input/approved-mapping.json",
                                       folder / "native-convert-input/approved-standard.json",
                                       folder / "output")
        self.assertEqual(dws["download_prefix"], result["download_prefix"])

    def test_dxf_inventory_merges_case_variants_and_reopen_preserves_off_layer(self):
        source = self.job_folder / "case-mixed.dxf"
        drawing = ezdxf.new()
        drawing.layers.new("CASE-WALL")
        drawing.layers.new("ACCEPTED").off()
        model = drawing.modelspace()
        model.add_line((0, 0), (1, 1), dxfattribs={"layer": "CASE-WALL"})
        model.add_line((0, 0), (1, 2), dxfattribs={"layer": "case-wall"})
        drawing.saveas(source)
        inventory = api.scan_dxf(source)
        layers = [row for row in inventory["layers"] if row["name"].lower() == "case-wall"]
        self.assertEqual([(row["name"], row["total"]) for row in layers], [("CASE-WALL", 2)])
        actions = [
            {"source": "CASE-WALL", "decision": "map", "target": "ACCEPTED"} if row["name"] == "CASE-WALL"
            else {"source": row["name"], "decision": "keep"} for row in inventory["layers"]
        ]
        output = self.job_folder / "case-output"
        result = api.convert_dxf(source, inventory, {"layers": [{"name": "ACCEPTED", "aci": 3}]}, actions, output)
        reopened = ezdxf.readfile(output / result["output"])
        self.assertEqual(reopened.layers.get("ACCEPTED").dxf.color, -3)
        self.assertEqual(len(reopened.modelspace().query('*[layer=="ACCEPTED"]')), 2)

    def test_standard_rejects_bool_and_unsupported_lineweight(self):
        for invalid in [{"aci": True}, {"lineweight": False}, {"lineweight": 10}, {"lineweight": -1}]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                api.validate_standard({"layers": [{"name": "ACCEPTED", **invalid}]})

    def test_case_only_layer_name_survives_dxf_reopen(self):
        source = self.job_folder / "case-only.dxf"
        drawing = ezdxf.new()
        drawing.layers.new("A-WALL").off()
        drawing.modelspace().add_line((0, 0), (2, 2), dxfattribs={"layer": "A-WALL"})
        drawing.blocks.new("fixture").add_line((0, 0), (1, 1), dxfattribs={"layer": "A-WALL"})
        drawing.saveas(source)
        inventory = api.scan_dxf(source)
        actions = [
            {"source": row["name"], "decision": "map", "target": "A-wall"} if row["name"] == "A-WALL"
            else {"source": row["name"], "decision": "keep"} for row in inventory["layers"]
        ]
        output = self.job_folder / "case-only-out"
        result = api.convert_dxf(source, inventory, {"layers": [{"name": "A-wall", "aci": 3}]}, actions, output)
        reopened = ezdxf.readfile(output / result["output"])
        self.assertEqual(reopened.layers.get("A-wall").dxf.name, "A-wall")
        self.assertEqual(reopened.layers.get("A-wall").dxf.color, -3)
        self.assertEqual(reopened.modelspace()[0].dxf.layer, "A-wall")
        self.assertEqual(reopened.blocks.get("fixture")[0].dxf.layer, "A-WALL")

    def test_streamed_upload_reads_bounded_chunks_and_discards_incomplete_jobs(self):
        class Chunked(BytesIO):
            def read(self, size=-1):
                if size != 32:
                    raise AssertionError("Unbounded read")
                return super().read(size)

        with patch.object(api, "UPLOAD_CHUNK_SIZE", 32):
            imported = api.create_job("streamed.dxf", Chunked(api.DEMO_DXF.read_bytes()), "dxf")
            self.assertEqual(imported["inventory"]["total_entities"], self.inventory["total_entities"])
            before = sorted(api.WORKSPACE.iterdir())
            with patch.object(api, "MAX_UPLOAD", 40):
                for data, status in [(b"x" * 60, 413), (b"", 422)]:
                    with self.subTest(status=status), self.assertRaises(HTTPException) as error:
                        api.create_job("invalid.dxf", Chunked(data), "dxf")
                    self.assertEqual(error.exception.status_code, status)
                    self.assertEqual(sorted(api.WORKSPACE.iterdir()), before)

    def test_failed_scan_keeps_an_unreconciled_trust_journal(self):
        journals = []

        def fail_scan(source, _job_id, _standard, folder):
            journal = folder / "native-scan" / "scan.trust"
            journal.parent.mkdir()
            journal.touch()
            journals.append((journal, source))
            raise ValueError("Trust recovery needs inspection")

        with patch.object(api, "native_available", return_value=True), patch.object(api, "scan_dwg", side_effect=fail_scan):
            with self.assertRaisesRegex(ValueError, "Trust recovery"):
                api.create_job("fixture.dwg", b"fixture", "dwg")

        journal, source = journals[0]
        self.assertTrue(journal.is_file())
        self.assertFalse(source.exists())


class LocalRequestTests(unittest.IsolatedAsyncioTestCase):
    async def request_status(self, method, headers):
        request = Request({"type": "http", "method": method, "scheme": "http", "path": "/api/demo",
                           "headers": [(name.encode(), value.encode()) for name, value in headers]})

        async def next_handler(_request):
            return Response(status_code=204)

        return (await api.local_requests(request, next_handler)).status_code

    async def test_rejects_requests_with_non_loopback_or_ambiguous_hosts(self):
        for host in ["example.test:8765", "localhost.example.test", "127.0.0.1:99999"]:
            self.assertEqual(await self.request_status("GET", [("host", host)]), 400)
        self.assertEqual(await self.request_status("GET", [("host", "localhost"), ("host", "localhost")]), 400)
        for host in ["127.0.0.1:8765", "localhost", "[::1]:8765"]:
            self.assertEqual(await self.request_status("GET", [("host", host)]), 204)
        self.assertEqual(await self.request_status("POST", [("host", "LOCALHOST:80"), ("origin", "http://LocalHost")]), 204)

    async def test_requires_same_origin_or_session_token_for_mutations(self):
        headers = [("host", "127.0.0.1:8765")]
        self.assertEqual(await self.request_status("POST", headers), 403)
        token_response = api.session()
        self.assertEqual(token_response.headers["cache-control"], "no-store")
        token = ("x-layerlab-token", json.loads(token_response.body)["token"])
        for allowed in [[("origin", "http://127.0.0.1:8765")], [("sec-fetch-site", "same-origin")], [token]]:
            self.assertEqual(await self.request_status("POST", headers + allowed), 204)
        for blocked in [[("origin", "http://127.0.0.1:8877")], [("origin", "null")],
                        [("sec-fetch-site", "same-site"), token], [("sec-fetch-site", "cross-site")],
                        [("x-layerlab-token", "wrong-token")]]:
            self.assertEqual(await self.request_status("POST", headers + blocked), 403)
