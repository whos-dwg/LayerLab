"""Manual retention cleanup and job access coordination for the workbench."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import stat
from time import time_ns
import uuid

from starlette.responses import JSONResponse

RETENTION_DAYS = 30
DAY_NS = 86_400 * 10**9

if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class Overlapped(ctypes.Structure):
        _fields_ = [("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
                    ("offset", wintypes.DWORD), ("offset_high", wintypes.DWORD),
                    ("event", wintypes.HANDLE)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    lock_file = kernel32.LockFileEx
    lock_file.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                          wintypes.DWORD, ctypes.POINTER(Overlapped)]
    lock_file.restype = wintypes.BOOL
    unlock_file = kernel32.UnlockFileEx
    unlock_file.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                            ctypes.POINTER(Overlapped)]
    unlock_file.restype = wintypes.BOOL
else:
    import fcntl


@contextmanager
def job_lock(workspace: Path, job_id: uuid.UUID, *, exclusive: bool = False):
    # Keep lock files outside jobs and cap their count. A busy shard defers cleanup.
    lock_dir = workspace / ".job-locks"
    lock_dir.mkdir(exist_ok=True)
    if not _ordinary(lock_dir, stat.S_ISDIR):
        raise OSError("Workspace lock directory must be an ordinary directory.")
    lock_path = lock_dir / f"{job_id.int % 256:02x}.lock"
    if (lock_path.exists() or lock_path.is_symlink()) and not _ordinary(lock_path, stat.S_ISREG):
        raise OSError("Workspace lock file must be an ordinary file.")
    with lock_path.open("a+b") as stream:
        if os.name == "nt":
            handle = msvcrt.get_osfhandle(stream.fileno())
            region = Overlapped()
            flags = 0x01 | (0x02 if exclusive else 0)
            acquired = bool(lock_file(handle, flags, 0, 1, 0, ctypes.byref(region)))
            if not acquired and (error := ctypes.get_last_error()) != 33:
                raise ctypes.WinError(error)
            try:
                yield acquired
            finally:
                if acquired:
                    unlock_file(handle, 0, 1, 0, ctypes.byref(region))
        else:
            mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            try:
                fcntl.flock(stream, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                try:
                    yield True
                finally:
                    fcntl.flock(stream, fcntl.LOCK_UN)


class JobActivityMiddleware:
    def __init__(self, app, workspace):
        self.app = app
        self.workspace = workspace

    async def __call__(self, scope, receive, send):
        prefix = "/api/jobs/"
        path = scope.get("path", "")
        if scope["type"] == "http" and path.startswith(prefix):
            try:
                job_id = uuid.UUID(path[len(prefix):].split("/", 1)[0])
            except ValueError:
                pass
            else:
                root = self.workspace()
                folder = root / str(job_id)
                if _ordinary(folder, stat.S_ISDIR):
                    with job_lock(root, job_id) as acquired:
                        if not acquired:
                            response = JSONResponse({"detail": "暫存正在清理，請稍後重試。"}, status_code=409)
                            return await response(scope, receive, send)
                        if _ordinary(folder, stat.S_ISDIR):
                            marker = folder / ".last-used"
                            if not marker.exists() or _ordinary(marker, stat.S_ISREG):
                                if not marker.is_symlink():
                                    marker.touch()
                            # Keep the job leased through file streaming and native work.
                            return await self.app(scope, receive, send)
        return await self.app(scope, receive, send)


def _read_json(path: Path) -> dict:
    if not _ordinary(path, stat.S_ISREG):
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _ordinary(path: Path, predicate) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (predicate(info.st_mode)
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _safe_tree(folder: Path):
    """Enumerate only ordinary files and directories without following links."""
    for path in folder.iterdir():
        if _ordinary(path, stat.S_ISDIR):
            yield from _safe_tree(path)
        elif _ordinary(path, stat.S_ISREG):
            yield path
        else:
            raise ValueError("Unsupported workspace entry")


def _owned_runs(root: Path) -> dict[str, dict[uuid.UUID, tuple[Path, str]]]:
    runs: dict[str, dict[uuid.UUID, tuple[Path, str]]] = {}
    for folder in root.glob("run-*"):
        if not _ordinary(folder, stat.S_ISDIR) or folder.resolve().parent != root:
            continue
        record = _read_json(folder / "run.json")
        try:
            run_id = uuid.UUID(record.get("run_id", ""))
            owner = str(uuid.UUID(record.get("job_id", "")))
        except (ValueError, AttributeError, TypeError):
            continue
        if folder.name == f"run-{run_id.hex}":
            runs.setdefault(owner, {})[run_id] = (folder, record.get("status", ""))
    return runs


def _cleanup_candidate(root: Path, job_id: uuid.UUID, runs: dict, cutoff: int):
    folder = root / str(job_id)
    if not _ordinary(folder, stat.S_ISDIR) or folder.resolve().parent != root:
        return None
    inventory = _read_json(folder / "inventory.json")
    if (inventory.get("schema") != "cad-layer-inventory/v1" or inventory.get("job_id") != str(job_id)
            or not isinstance(inventory.get("filename"), str)):
        return None
    if any(status not in ("verified", "failed") for _, status in runs.values()):
        return None

    try:
        paths = [folder, *(artifact for artifact, _ in runs.values())]
        files = [path for directory in paths for path in _safe_tree(directory)]
        known_markers = {f"{run_id}{suffix}" for run_id in runs for suffix in (".run", ".verified")}
        if any(path.parent == folder / "runs" and path.suffix in {".run", ".verified"}
               and path.name not in known_markers for path in files):
            return None
        latest = folder / "runs" / "latest.json"
        if latest in files and _read_json(latest).get("run_id") not in [str(run_id) for run_id in runs]:
            return None
        for journal in (path for path in files if path.suffix == ".trust"):
            marker = journal.with_name(journal.name + ".restored")
            if not _ordinary(marker, stat.S_ISREG) or marker.read_text(encoding="ascii").strip() != "RESTORED":
                return None
        last_used = max(path.stat().st_mtime_ns for path in files)
    except (OSError, ValueError):
        return None
    if last_used > cutoff:
        return None
    info = {
        "job_id": str(job_id),
        "filename": inventory["filename"],
        "last_used": datetime.fromtimestamp(last_used / 10**9, timezone.utc).isoformat(),
        "has_outputs": any(path.parent.name == "output" and path.suffix.lower() in {".dwg", ".dxf", ".dws"}
                           for path in files),
    }
    return info, paths


def expired_jobs(root: Path) -> dict:
    owned = _owned_runs(root)
    cutoff = time_ns() - RETENTION_DAYS * DAY_NS
    candidates = []
    if root.is_dir():
        for folder in root.iterdir():
            try:
                job_id = uuid.UUID(folder.name)
            except ValueError:
                continue
            if folder.name != str(job_id):
                continue
            with job_lock(root, job_id, exclusive=True) as acquired:
                if acquired and (candidate := _cleanup_candidate(root, job_id, owned.get(str(job_id), {}), cutoff)):
                    candidates.append(candidate[0])
    return {"retention_days": RETENTION_DAYS, "jobs": sorted(candidates, key=lambda job: job["last_used"])}


def delete_expired_jobs(root: Path, job_ids: list[uuid.UUID]) -> dict:
    cutoff = time_ns() - RETENTION_DAYS * DAY_NS
    result = {"removed": [], "skipped": [], "failed": []}
    for job_id in dict.fromkeys(job_ids):
        key = str(job_id)
        if not (root / key).is_dir():
            result["skipped"].append(key)
            continue
        with job_lock(root, job_id, exclusive=True) as acquired:
            candidate = _cleanup_candidate(root, job_id, _owned_runs(root).get(key, {}), cutoff) if acquired else None
            if candidate is None:
                result["skipped"].append(key)
                continue
            staged = []
            try:
                for path in candidate[1]:
                    retired = root / f".retired-{uuid.uuid4().hex}"
                    path.rename(retired)
                    staged.append((path, retired))
            except OSError:
                moved = {original for original, _ in staged}
                retained = [path for path in candidate[1] if path not in moved]
                for original, retired in reversed(staged):
                    try:
                        retired.rename(original)
                        retained.append(original)
                    except OSError:
                        # Keep the unremoved data in its staging directory for inspection.
                        retained.append(retired)
                result["failed"].append(key)
                result.setdefault("retained_paths", {})[key] = [str(path) for path in retained]
                continue
            retained = []
            for _, retired in staged:
                try:
                    if retired.resolve().parent != root or not _ordinary(retired, stat.S_ISDIR):
                        raise OSError("Cleanup staging path changed.")
                    shutil.rmtree(retired)
                except OSError:
                    retained.append(str(retired))
            if retained:
                result["failed"].append(key)
                result.setdefault("retained_paths", {})[key] = retained
            else:
                result["removed"].append(key)
    return result
