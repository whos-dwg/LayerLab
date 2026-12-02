"""Loopback-only DWG/DXF layer standardization workbench API."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
from tempfile import gettempdir
from time import sleep
from typing import BinaryIO
import json
import os
import re
import secrets
import shutil
import uuid

from fastapi import FastAPI, File, HTTPException, Request, UploadFile, Body
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StrictBool

from .engine import scan_dxf, validate_standard, suggest, convert_dxf, verify_actions
from .native import (NativeBusyError, available as native_available, completed_dws, create_dws,
                     scan_dwg, convert_dwg)
from .semantic import configuration as semantic_configuration, semantic_suggest
from .workspace import JobActivityMiddleware, delete_expired_jobs, expired_jobs

BASE = Path(__file__).resolve().parent.parent
WORKSPACE = Path(os.environ.get("CADLAYER_WORKSPACE", str(Path(gettempdir()) / "cadlayer-mvp-jobs"))).resolve()
STANDARD_PATH = Path(os.environ.get(
    "CADLAYER_STANDARD",
    str(BASE / "standards" / "DEFAULT_STANDARD.json"),
)).resolve()
DEMO_DXF = BASE / "examples" / "demo_input.dxf"
MAX_UPLOAD = 250 * 1024 * 1024
UPLOAD_CHUNK_SIZE = 1024 * 1024
LOOPBACK_HOST = re.compile(r"(127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?", re.IGNORECASE)
SESSION_TOKEN = secrets.token_urlsafe(32)

app = FastAPI(title="DWG Layer Standardizer", version="1.0.0", docs_url="/api/docs", redoc_url=None)
app.add_middleware(JobActivityMiddleware, workspace=lambda: WORKSPACE)


class ActionsPayload(BaseModel):
    standard: dict
    actions: list[dict]


class SemanticPayload(BaseModel):
    standard: dict


class ModelSuggestionsPayload(SemanticPayload):
    include_text_samples: StrictBool = False


class CleanupPayload(BaseModel):
    job_ids: list[uuid.UUID]


@app.middleware("http")
async def local_requests(request: Request, call_next):
    hosts = request.headers.getlist("host")
    match = LOOPBACK_HOST.fullmatch(hosts[0]) if len(hosts) == 1 else None
    if not match or (match[2] is not None and not 1 <= int(match[2]) <= 65535):
        return JSONResponse(status_code=400, content={"detail": "工作台只接受本機 Host。"})

    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        fetch_site = request.headers.get("sec-fetch-site")
        scheme = request.url.scheme
        default_port = 443 if scheme == "https" else 80
        origin_scheme, _, origin_host = (origin or "").partition("://")
        origin_match = LOOPBACK_HOST.fullmatch(origin_host)
        same_origin = (origin_match is not None and origin_scheme.lower() == scheme
                       and origin_match[1].lower() == match[1].lower()
                       and int(origin_match[2] or default_port) == int(match[2] or default_port))
        token = request.headers.get("x-layerlab-token", "").encode("utf-8")
        if ((origin is not None and not same_origin)
                or (fetch_site is not None and fetch_site != "same-origin")
                or (origin is None and fetch_site is None
                    and not secrets.compare_digest(token, SESSION_TOKEN.encode("ascii")))):
            return JSONResponse(status_code=403, content={"detail": "請從本機工作台發出寫入請求。"})
    return await call_next(request)


def get_job(job_id: str) -> Path:
    try:
        job_id = str(uuid.UUID(job_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Unknown job")
    folder = WORKSPACE / job_id
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail="Job not found")
    return folder


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def run_artifacts(folder: Path, run_id: uuid.UUID) -> Path:
    # Keep native paths as short as the legacy job/output paths on Windows.
    return folder.parent / f"run-{run_id.hex}"


def run_marker(folder: Path, run_id: uuid.UUID) -> Path:
    return folder / "runs" / f"{run_id}.verified"


def read_run_record(path: Path) -> dict:
    try:
        record = load_json(path)
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def write_run_record(path: Path, record: dict) -> None:
    temporary = path.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        for attempt in range(5):
            try:
                temporary.replace(path)
                return
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in {5, 32} or attempt == 4:
                    raise
                sleep(0.025)
    finally:
        temporary.unlink(missing_ok=True)


def run_record(folder: Path, run_id: uuid.UUID) -> dict:
    record = read_run_record(run_artifacts(folder, run_id) / "run.json")
    return record if record.get("job_id") == folder.name and record.get("run_id") == str(run_id) else {}


def verified_run_folder(folder: Path, run_id: uuid.UUID) -> Path:
    run_folder = run_artifacts(folder, run_id)
    record = run_record(folder, run_id)
    if record.get("status") != "verified" and not run_marker(folder, run_id).is_file():
        raise HTTPException(status_code=404, detail="此轉換尚無通過回讀驗證的輸出。")
    return run_folder


def completed_result(folder: Path) -> dict | None:
    """Return only a fully verified prior conversion; partial output stays unusable."""
    output_dir = folder / "output"
    validation_path = output_dir / "validation.json"
    receipt_path = output_dir / "mapping.json"
    outputs = list(output_dir.glob("*_standardized.dwg")) + list(output_dir.glob("*_standardized.dxf"))
    if (len(outputs) != 1 or not outputs[0].is_file()
            or not validation_path.is_file() or not receipt_path.is_file()):
        return None
    try:
        validation = load_json(validation_path)
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(validation, dict) or validation.get("status") != "PASS":
        return None
    output = validation.get("output")
    if isinstance(output, dict):
        # Native DWG validation uses nested output metadata.
        reported_name = str(output.get("path", "")).replace("\\", "/").rsplit("/", 1)[-1]
        verified_reopen = output.get("save_reopen") is True and reported_name == outputs[0].name
    elif isinstance(output, str):
        # DXF validation records its output filename and reopen flag at the top level.
        verified_reopen = output == outputs[0].name and validation.get("save_reopen") is True
    else:
        verified_reopen = False
    if not verified_reopen:
        return None
    result = {
        "output": outputs[0].name,
        "mapping": receipt_path.name,
        "validation": validation_path.name,
        "report": validation,
    }
    if outputs[0].suffix.lower() == ".dwg":
        dws = completed_dws(output_dir)
        if dws is not None:
            result["dws"] = dws
    return result


def output_links(job_id: str, run_id: uuid.UUID | None) -> dict:
    job_url = f"/api/jobs/{job_id}"
    if run_id is None:
        return {"download_prefix": f"{job_url}/files/", "dws_endpoint": f"{job_url}/dws"}
    return {"run_id": str(run_id), "download_prefix": f"{job_url}/runs/{run_id}/files/",
            "dws_endpoint": f"{job_url}/dws?run_id={run_id}"}


def result_with_links(result: dict, job_id: str, run_id: uuid.UUID | None) -> dict:
    links = output_links(job_id, run_id)
    if not result["output"].lower().endswith(".dwg"):
        links.pop("dws_endpoint")
    return {**result, **links}


def latest_conversion(folder: Path) -> tuple[uuid.UUID | None, dict | None]:
    history = folder / "runs"
    try:
        latest = uuid.UUID(read_run_record(history / "latest.json").get("run_id", ""))
    except (ValueError, TypeError, AttributeError):
        latest = None
    if latest is not None and run_record(folder, latest).get("status") == "verified":
        result = completed_result(run_artifacts(folder, latest))
        if result is not None:
            return latest, result
    # Legacy markers predate the publication pointer. A tied timestamp has no recoverable order.
    legacy = []
    for marker in history.glob("*.verified"):
        try:
            legacy.append((marker.stat().st_mtime_ns, uuid.UUID(marker.stem)))
        except (OSError, ValueError):
            continue
    for _, run_id in sorted(legacy, reverse=True):
        result = completed_result(run_artifacts(folder, run_id))
        if result is not None:
            return run_id, result
    return None, completed_result(folder)


def create_job(original_filename: str, data: bytes | BinaryIO, kind: str) -> dict:
    job_id = str(uuid.uuid4())
    folder = WORKSPACE / job_id
    folder.mkdir(parents=True, exist_ok=False)
    filename = Path(original_filename.replace('\\', '/')).name
    if not filename or len(filename) > 140:
        filename = "input." + kind
    inp = folder / filename
    try:
        source = BytesIO(data) if isinstance(data, bytes) else data
        size = 0
        with inp.open("wb") as output:
            while chunk := source.read(UPLOAD_CHUNK_SIZE):
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise HTTPException(status_code=413, detail="檔案超過 250 MB 上限。")
                output.write(chunk)
        if size == 0:
            raise HTTPException(status_code=422, detail="空白檔案。")
        if kind == "dxf":
            inventory = scan_dxf(inp, job_id)
        elif kind == "dwg":
            if not native_available():
                raise ValueError("此電腦未偵測到 AutoCAD 2026 原生 DWG adapter。")
            inventory = scan_dwg(inp, job_id, load_json(STANDARD_PATH), folder)
        elif kind == "json":
            inventory = load_json(inp)
            if inventory.get("schema") != "cad-layer-inventory/v1" or not isinstance(inventory.get("layers"), list):
                raise ValueError("JSON 不是有效的 cad-layer-inventory/v1。")
            # Imported Autodesk manifests are read-only until a native adapter is verified.
            inventory["job_id"] = job_id
            inventory["filename"] = filename
            inventory["filetype"] = "MANIFEST"
            inventory["can_convert"] = False
            for layer in inventory["layers"]:
                if not isinstance(layer.get("name"), str):
                    raise ValueError("Manifest layer 缺少 name。")
                layer.setdefault("protected", layer["name"].upper() in ("0", "DEFPOINTS") or "|" in layer["name"])
                layer.setdefault("protected_reason", "受保護" if layer["protected"] else None)
                layer.setdefault("types", {})
                layer.setdefault("preview", [])
                layer.setdefault("total", 0)
                layer.setdefault("counts", {"model": 0, "paper": 0, "block": 0})
                layer.setdefault("override_count", 0)
                layer.setdefault("block_names", {})
                layer.setdefault("color", {"aci": 7, "true_color": None})
                layer.setdefault("linetype", "UNKNOWN")
                layer.setdefault("lineweight", -3)
            inventory.setdefault("total_entities", sum(x["total"] for x in inventory["layers"]))
            inventory.setdefault("warnings", [])
            inventory["warnings"].append("外部盤點清單僅能審核映射；尚未接入原生 DWG 寫入。")
        else:
            raise ValueError("不支援的檔案類型。")
        inventory.pop("objects", None)
        (folder / "inventory.json").write_text(json.dumps(inventory, ensure_ascii=False, indent=2), encoding="utf-8")
        standard = load_json(STANDARD_PATH)
        return {"inventory": inventory, "standard": standard, "suggestions": suggest(inventory, standard)}
    except Exception:
        unresolved = (
            kind == "dwg" and any(
                not journal.with_name(journal.name + ".restored").is_file()
                for journal in (folder / "native-scan").glob("*.trust")
            )
        )
        if unresolved:
            # The native error points to this journal for a guarded manual recovery.
            inp.unlink(missing_ok=True)
        else:
            shutil.rmtree(folder, ignore_errors=True)
        raise


@app.exception_handler(ValueError)
async def value_error_handler(request, exc: ValueError):
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@app.exception_handler(NativeBusyError)
async def native_busy_handler(request, exc: NativeBusyError):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.get("/api/health")
def health():
    native = native_available()
    configured_standard = load_json(STANDARD_PATH)
    semantic = semantic_configuration()
    return {"version": "1.0.0", "dxf_scan": True, "dxf_convert": True,
            "dwg_scan": native, "dwg_convert": native, "mode": "local_loopback",
            "dwg_engine": "AutoCAD 2026 Core Console" if native else None,
            "standard": {"name": configured_standard.get("name"),
                         "version": configured_standard.get("version"),
                         "path": str(STANDARD_PATH),
                         "demo": "DEMO" in str(configured_standard.get("name", "")).upper()},
            "semantic_suggest": semantic}


@app.get("/api/standard")
def standard():
    return load_json(STANDARD_PATH)


@app.get("/api/session")
def session():
    return JSONResponse({"token": SESSION_TOKEN}, headers={"Cache-Control": "no-store"})


@app.post("/api/scan")
async def scan(file: UploadFile = File(...)):
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in (".dwg", ".dxf", ".json"):
        raise HTTPException(status_code=422, detail="支援原生 .dwg、.dxf 或 inventory.json。")
    if file.size is not None and file.size > MAX_UPLOAD:
        raise HTTPException(status_code=413, detail="檔案超過 250 MB 上限。")
    return await run_in_threadpool(create_job, file.filename or "input" + suffix, file.file, suffix[1:])


@app.get("/api/workspace/cleanup")
def cleanup_candidates():
    return expired_jobs(WORKSPACE)


@app.post("/api/workspace/cleanup")
def cleanup_workspace(payload: CleanupPayload):
    return delete_expired_jobs(WORKSPACE, payload.job_ids)


@app.post("/api/demo")
def demo():
    return create_job(DEMO_DXF.name, DEMO_DXF.read_bytes(), "dxf")


@app.post("/api/suggest")
def suggested(payload: dict = Body(...)):
    inventory = payload.get("inventory", {})
    return {"standard": validate_standard(payload.get("standard", {})),
            "suggestions": suggest(inventory, payload.get("standard", {}))}


@app.get("/api/jobs/{job_id}/inventory")
def job_inventory(job_id: str):
    inventory = load_json(get_job(job_id) / "inventory.json")
    inventory.pop("objects", None)
    return inventory


@app.post("/api/jobs/{job_id}/suggest")
def job_suggested(job_id: str, payload: SemanticPayload):
    standard = validate_standard(payload.standard)
    return {"standard": standard, "suggestions": suggest(job_inventory(job_id), standard)}


@app.post("/api/jobs/{job_id}/semantic-suggest")
def semantic_suggested(job_id: str, payload: ModelSuggestionsPayload):
    folder = get_job(job_id)
    inventory = load_json(folder / "inventory.json")
    standard = validate_standard(payload.standard)
    result = semantic_suggest(inventory, standard, payload.include_text_samples)
    receipt_name = f"semantic-suggestions-{uuid.uuid4().hex[:12]}.json"
    receipt_path = folder / receipt_name
    receipt_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return {**result, "receipt": receipt_name,
            "download": f"/api/jobs/{job_id}/files/{receipt_name}"}


@app.post("/api/jobs/{job_id}/plan")
def plan(job_id: str, payload: ActionsPayload):
    folder = get_job(job_id)
    inventory = load_json(folder / "inventory.json")
    std = validate_standard(payload.standard)
    # Allow pending decisions in an exported review draft, but never permit those to execute.
    originals = {x["name"] for x in inventory["layers"]}
    if {x.get("source") for x in payload.actions} != originals or len(payload.actions) != len(originals):
        raise ValueError("Mapping Profile 應包含每一個來源圖層一次。")
    targets = {x["name"] for x in std["layers"]}
    for act in payload.actions:
        if act.get("decision") == "map" and act.get("target") not in targets:
            raise ValueError(f"{act['source']} 的目標圖層不在標準清單。")
    profile = {"schema": "cad-layer-mapping/v1", "source": inventory["filename"],
               "source_sha256": inventory.get("sha256"),
               "source_type": inventory["filetype"], "standard": std, "actions": payload.actions,
               "approved": all(a.get("decision") in ("map", "keep") for a in payload.actions),
               "write_performed": False,
               "scope": "model_paper_and_editable_block_definitions" if inventory["filetype"] == "DWG" else "model_and_paper_only",
               "block_definition_policy": "map_editable_preserve_xref" if inventory["filetype"] == "DWG" else "preserve",
               "entity_property_override_policy": "preserve"}
    path = folder / "mapping-draft.json"
    path.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"filename": path.name, "approved": profile["approved"],
            "download": f"/api/jobs/{job_id}/files/{path.name}"}


@app.post("/api/jobs/{job_id}/convert")
def convert(job_id: str, payload: ActionsPayload, run_id: uuid.UUID | None = None):
    folder = get_job(job_id)
    inventory = load_json(folder / "inventory.json")
    if not inventory.get("can_convert"):
        raise ValueError("此工作只有清單，沒有可安全寫入的來源檔。")
    standard = validate_standard(payload.standard)
    verify_actions(inventory, standard, payload.actions)
    source = folder / inventory["filename"]
    if not source.is_file() or source.parent != folder:
        raise ValueError("找不到可驗證的來源檔案。")
    filetype = inventory.get("filetype")
    if filetype not in {"DWG", "DXF"}:
        raise ValueError("此來源類型只允許審核，不允許寫入。")
    run_id = run_id or uuid.uuid4()
    run_folder = run_artifacts(folder, run_id)
    try:
        run_folder.mkdir()
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail="此轉換識別碼已使用。") from exc
    state_path = run_folder / "run.json"
    state = {"job_id": folder.name, "run_id": str(run_id), "status": "running"}
    try:
        write_run_record(state_path, state)
    except OSError:
        run_folder.rmdir()
        raise
    history = folder / "runs"
    try:
        history.mkdir(exist_ok=True)
        (history / f"{run_id}.run").touch(exist_ok=False)
        output_dir = run_folder / "output"
        if filetype == "DWG":
            convert_dwg(source, inventory, standard, payload.actions, output_dir)
        else:
            convert_dxf(source, inventory, standard, payload.actions, output_dir)
        result = completed_result(run_folder)
        if result is None:
            raise ValueError("本次轉換未產生通過回讀驗證的成果。")
    except Exception as exc:
        detail = str(exc) if isinstance(exc, ValueError) else "本次轉換失敗。"
        write_run_record(state_path, {**state, "status": "failed", "detail": detail})
        raise
    write_run_record(state_path, {**state, "status": "verified"})
    write_run_record(history / "latest.json", {"run_id": str(run_id)})
    return result_with_links(result, job_id, run_id)


@app.get("/api/jobs/{job_id}/result")
def conversion_result(job_id: str, run_id: uuid.UUID | None = None):
    folder = get_job(job_id)
    if run_id is not None:
        result = completed_result(verified_run_folder(folder, run_id))
    else:
        run_id, result = latest_conversion(folder)
    if result is None:
        raise HTTPException(status_code=404, detail="尚無通過回讀驗證的輸出。")
    return result_with_links(result, job_id, run_id)


@app.get("/api/jobs/{job_id}/runs/{run_id}")
def conversion_status(job_id: str, run_id: uuid.UUID):
    folder = get_job(job_id)
    record = run_record(folder, run_id)
    if record.get("status") in {"running", "failed"}:
        return {"run_id": str(run_id), "status": record["status"], "detail": record.get("detail")}
    result = conversion_result(job_id, run_id)
    return {"run_id": str(run_id), "status": "verified", "result": result}


@app.post("/api/jobs/{job_id}/dws")
def dws_result(job_id: str, run_id: uuid.UUID | None = None):
    folder = get_job(job_id)
    history = folder / "runs"
    run_folder = verified_run_folder(folder, run_id) if run_id is not None else folder
    if run_id is None and any(path.suffix in {".run", ".verified"} for path in history.glob("*")):
        raise HTTPException(status_code=400, detail="匯出 DWS 須指定 run_id，請使用驗證成果回傳的 DWS 端點。")
    primary = completed_result(run_folder)
    if primary is None or not primary["output"].lower().endswith(".dwg"):
        raise ValueError("必須先完成並通過 Save/Reopen 驗證的原生 DWG。")
    inventory = load_json(folder / "inventory.json")
    source = folder / inventory["filename"]
    output_dir = run_folder / "output"
    verified_dwg = output_dir / primary["output"]
    mapping_path = run_folder / "native-convert-input" / "approved-mapping.json"
    standard_path = run_folder / "native-convert-input" / "approved-standard.json"
    try:
        result = create_dws(source, verified_dwg, mapping_path, standard_path, output_dir)
    except NativeBusyError:
        raise
    except Exception as exc:
        return {"status": "FAILED", "primary_dwg_status": "PASS",
                "message": "DWG 已完成、DWS 未產生。", "detail": str(exc)}
    result["primary_dwg_status"] = "PASS"
    links = output_links(job_id, run_id)
    result["download_prefix"] = links["download_prefix"]
    return result


def verified_download(folder: Path, filename: str):
    result = completed_result(folder)
    if result is not None:
        allowed = {result["output"], result["mapping"], result["validation"]}
        if "dws" in result:
            allowed.update((result["dws"]["output"], result["dws"]["validation"]))
        if filename in allowed:
            return FileResponse(folder / "output" / filename, filename=filename,
                                media_type="application/octet-stream")
    raise HTTPException(status_code=404, detail="File not found")


@app.get("/api/jobs/{job_id}/files/{filename}")
def download(job_id: str, filename: str):
    folder = get_job(job_id)
    if not filename or Path(filename).name != filename:
        raise HTTPException(status_code=404, detail="Invalid file")
    is_semantic_receipt = filename.startswith("semantic-suggestions-") and filename.endswith(".json")
    candidate = folder / filename
    if (filename in {"inventory.json", "mapping-draft.json"} or is_semantic_receipt) and candidate.is_file():
        return FileResponse(candidate, filename=filename, media_type="application/octet-stream")
    return verified_download(folder, filename)


@app.get("/api/jobs/{job_id}/runs/{run_id}/files/{filename}")
def run_download(job_id: str, run_id: uuid.UUID, filename: str):
    return verified_download(verified_run_folder(get_job(job_id), run_id), filename)


UI = BASE / "ui"
app.mount("/", StaticFiles(directory=UI, html=True), name="ui")
