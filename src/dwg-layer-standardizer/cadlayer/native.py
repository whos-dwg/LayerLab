"""AutoCAD 2026 native DWG scan and verified Save/Reopen adapter."""
from __future__ import annotations

from pathlib import Path
from typing import Any
import hashlib
import json
import os
import shutil
import subprocess
import uuid

BASE = Path(__file__).resolve().parent.parent
NATIVE = BASE / "integrations" / "autocad-2026-native"
SCAN_SCRIPT = NATIVE / "run-native-scan.ps1"
CONVERT_SCRIPT = NATIVE / "run-native-convert.ps1"
DWS_SCRIPT = NATIVE / "run-native-dws.ps1"


class NativeBusyError(ValueError):
    """Another LayerLab operation owns the AutoCAD adapter."""


def core_console() -> Path | None:
    root = os.environ.get("LAYERLAB_AUTOCAD_ROOT", "").strip()
    if root:
        return Path(root) / "accoreconsole.exe"
    program_files = os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles")
    return Path(program_files) / "Autodesk/AutoCAD 2026/accoreconsole.exe" if program_files else None


def available() -> bool:
    console = core_console()
    return bool(console and console.is_file() and SCAN_SCRIPT.is_file()
                and CONVERT_SCRIPT.is_file() and _powershell())


def dws_available() -> bool:
    return available() and DWS_SCRIPT.is_file()


def _powershell() -> str | None:
    windows = os.environ.get("SystemRoot")
    if windows:
        system = Path(windows) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        if system.is_file():
            return str(system)
    return shutil.which("pwsh.exe") or shutil.which("pwsh") or shutil.which("powershell.exe") or shutil.which("powershell")


def _clean_native_detail(raw: str) -> str:
    lines: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if (stripped.startswith("At ") and " char:" in stripped) or stripped.startswith("+ ~") or (
            stripped.startswith("+ CategoryInfo") or stripped.startswith("+ FullyQualifiedErrorId")
        ):
            continue
        if stripped.startswith("+ ") and len(stripped) > 2 and lines:
            continue
        lines.append(stripped)
    return "\n".join(lines)[:2000]


def _format_native_error(returncode: int, raw: str) -> str:
    cleaned = _clean_native_detail(raw)
    lower = cleaned.lower()
    summary: str | None = None
    if "cannot represent object-level mapping decisions" in lower:
        summary = "此圖面包含逐物件例外決策，AutoCAD 圖層轉換器（DWS）僅支援整層對照；請直接使用已通過驗證的標準化 DWG。"
    elif "has no reusable layer translations" in lower:
        summary = "本次審核皆為保留原圖層（沒有任何圖層對照變更），因此不需要產生 DWS 檔。"
    elif "autocad is busy with an active command" in lower:
        summary = "AutoCAD 2026 目前有未完成的指令，請先切回 AutoCAD 按 Esc 結束指令後再重試。"
    elif "standalone autocad executable was not found" in lower or "required autocad component not found" in lower:
        summary = "找不到 AutoCAD 2026 桌面版主程式（acad.exe）或 Laytrans.arx，無法進行 DWS 實際載入驗收。"
    elif "background autocad 2026 timed out" in lower or "before the timeout" in lower:
        summary = "AutoCAD 2026 DWS 載入驗收逾時（已自動強制清理背景程序）。請確認本機 AutoCAD 2026 授權與啟動對話框正常後再重試。"
    elif "background autocad 2026 exited" in lower:
        summary = "背景 AutoCAD 2026 在完成 Laytrans.arx 驗收前提前結束。請確認本機 AutoCAD 2026 可正常開啟且無阻擋對話框後再重試。"
    elif "a running autocad desktop session" in lower or "mk_e_unavailable" in lower:
        summary = "無法連線到本機 AutoCAD 2026 桌面視窗（可能未開啟、位於不同桌面或管理員權限不一致），請確認 AutoCAD 2026 狀態後再重試。"
    elif "did not emit success marker" in lower:
        summary = "AutoCAD 2026 原生階段未回報完成標記，已中止並清理未驗證輸出。"

    if summary:
        first_detail = cleaned.splitlines()[0] if cleaned else ""
        return f"{summary}\n技術細節：{first_detail}" if first_detail else summary
    fallback = cleaned or "unknown native adapter failure"
    return f"AutoCAD 2026 原生處理失敗（exit {returncode}）：\n{fallback}"


def _run_script(script: Path, arguments: list[str], timeout: int = 900) -> str:
    shell = _powershell()
    console = core_console()
    if not shell or console is None or not console.is_file():
        raise ValueError("此電腦未偵測到 AutoCAD 2026 Core Console 與 PowerShell，無法處理原生 DWG。")
    command = [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script), *arguments]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if result.returncode == 75:
        raise NativeBusyError("AutoCAD 正在執行另一個 LayerLab 作業，請稍後重試。")
    if result.returncode:
        detail = (result.stderr or result.stdout or "unknown native adapter failure")[-6000:]
        raise ValueError(_format_native_error(result.returncode, detail))
    return result.stdout


def scan_dwg(source: Path, job_id: str, standard: dict[str, Any], job_folder: Path,
             *, include_objects: bool = False) -> dict[str, Any]:
    if source.suffix.lower() != ".dwg":
        raise ValueError("原生掃描器只接受 .dwg。")
    standard_path = job_folder / "scan-standard.json"
    standard_path.write_text(json.dumps(standard, ensure_ascii=False, indent=2), encoding="utf-8")
    scan_folder = job_folder / "native-scan"
    arguments = ["-Source", str(source), "-OutFolder", str(scan_folder)]
    if include_objects:
        arguments.append("-IncludeObjects")
    _run_script(SCAN_SCRIPT, arguments)
    inventories = list(scan_folder.glob("*.native.inventory.json"))
    if len(inventories) != 1:
        raise ValueError("原生掃描未產生唯一 inventory JSON。")
    inventory = json.loads(inventories[0].read_text(encoding="utf-8"))
    if include_objects:
        objects_path = scan_folder / "objects.json"
        if objects_path.is_file():
            evidence = json.loads(objects_path.read_text(encoding="utf-8"))
            if (evidence.get("schema") != "cad-object-inventory/v1"
                    or evidence.get("source_sha256") != inventory["sha256"]
                    or not isinstance(evidence.get("objects"), list)):
                raise ValueError("逐物件證據與原生圖層盤點不符。")
            inventory["objects"] = evidence["objects"]
        if not isinstance(inventory.get("objects"), list):
            raise ValueError("原生掃描未產生逐物件證據。")
    else:
        inventory.pop("objects", None)
    inventory["job_id"] = job_id
    inventory["filename"] = source.name
    inventory["filetype"] = "DWG"
    inventory["can_convert"] = True
    inventory.setdefault("engine", {}).update({
        "application": "AutoCAD 2026",
        "method": "native .NET content scanner",
        "native_write_status": "VERIFIED_SAVE_REOPEN",
    })
    return inventory


def convert_dwg(source: Path, inventory: dict[str, Any], standard: dict[str, Any],
                actions: list[dict[str, Any]], output_dir: Path,
                entity_actions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if source.suffix.lower() != ".dwg" or inventory.get("filetype") != "DWG":
        raise ValueError("原生 DWG writer 收到非 DWG 工作。")
    if output_dir.exists():
        validation_path = output_dir / "validation.json"
        try:
            prior = json.loads(validation_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            prior = None
        if (isinstance(prior, dict) and prior.get("status") == "PASS" and
                prior.get("output", {}).get("save_reopen") is True and
                len(list(output_dir.glob("*_standardized.dwg"))) == 1):
            raise ValueError("此工作已有通過 Save/Reopen 的 DWG；請使用既有驗證成果。")
        failed_dir = output_dir.with_name(f"{output_dir.name}-failed-{uuid.uuid4().hex[:8]}")
        output_dir.rename(failed_dir)
    input_dir = output_dir.parent / "native-convert-input"
    input_dir.mkdir(parents=False, exist_ok=True)
    mapping_path = input_dir / "approved-mapping.json"
    standard_path = input_dir / "approved-standard.json"
    mapping_path.write_text(json.dumps({
        "schema": "cad-layer-mapping/v1",
        "state": "APPROVED",
        "source_file": inventory["filename"],
        "source_sha256": inventory["sha256"],
        "scope": "model_paper_and_editable_block_definitions",
        "actions": actions,
        "entity_actions": entity_actions or [],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    standard_path.write_text(json.dumps(standard, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        _run_script(CONVERT_SCRIPT, [
            "-Source", str(source), "-Mapping", str(mapping_path),
            "-Standard", str(standard_path), "-OutFolder", str(output_dir),
        ], timeout=1800)
    except Exception:
        # Keep the audit trail for diagnosis; never retain an unverified deliverable.
        for candidate in output_dir.glob("*_standardized.dwg"):
            candidate.unlink(missing_ok=True)
        raise
    outputs = list(output_dir.glob("*_standardized.dwg"))
    if len(outputs) != 1:
        raise ValueError("原生 writer 未產生唯一的標準化 DWG。")
    validation_path = output_dir / "validation.json"
    receipt_path = output_dir / "mapping.json"
    validation = json.loads(validation_path.read_text(encoding="utf-8"))
    if validation.get("status") != "PASS" or not validation.get("output", {}).get("save_reopen"):
        raise ValueError("DWG 輸出未通過 Save/Reopen 驗證。")
    return {
        "output": outputs[0].name,
        "mapping": receipt_path.name,
        "validation": validation_path.name,
        "report": validation,
    }


def completed_dws(output_dir: Path) -> dict[str, Any] | None:
    outputs = list(output_dir.glob("*_layer_mapping.dws"))
    validation_path = output_dir / "dws-validation.json"
    if len(outputs) != 1 or not validation_path.is_file():
        return None
    try:
        validation = json.loads(validation_path.read_text(encoding="utf-8"))
        output_hash = hashlib.sha256(outputs[0].read_bytes()).hexdigest().upper()
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    dws = validation.get("dws") if isinstance(validation, dict) else None
    if (validation.get("status") != "PASS" or not isinstance(dws, dict) or
            dws.get("actual_autocad_load") is not True or dws.get("path") != outputs[0].name or
            str(dws.get("sha256", "")).upper() != output_hash):
        return None
    return {"status": "PASS", "output": outputs[0].name,
            "validation": validation_path.name, "report": validation}


def create_dws(source: Path, verified_dwg: Path, mapping_path: Path, standard_path: Path,
               output_dir: Path) -> dict[str, Any]:
    existing = completed_dws(output_dir)
    if existing is not None:
        return existing
    if not dws_available():
        raise ValueError("此電腦未偵測到可用的 AutoCAD 2026 DWS adapter。")
    if source.suffix.lower() != ".dwg" or verified_dwg.suffix.lower() != ".dwg":
        raise ValueError("DWS 只適用於已驗證的原生 DWG 工作。")
    _run_script(DWS_SCRIPT, [
        "-Source", str(source), "-VerifiedDwg", str(verified_dwg),
        "-Mapping", str(mapping_path), "-Standard", str(standard_path),
        "-OutFolder", str(output_dir),
    ], timeout=1800)
    result = completed_dws(output_dir)
    if result is None:
        raise ValueError("DWS 未通過 AutoCAD 實際載入驗收。")
    return result
