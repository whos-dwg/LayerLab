"""Dependency-free validation shared by native DWG and DXF entry points."""
from __future__ import annotations

import re
import unicodedata

PROTECTED = {"0", "DEFPOINTS"}
LAYER_LINEWEIGHTS = {-3, 0, 5, 9, 13, 15, 18, 20, 25, 30, 35, 40, 50, 53,
                     60, 70, 80, 90, 100, 106, 120, 140, 158, 200, 211}


def convention_key(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip().casefold()


def validate_recognition(data, layers):
    fields = {"layer_conventions", "object_targets", "object_existing_prefix", "object_ceiling_terms"}
    if not isinstance(data, dict) or data.keys() - fields:
        raise ValueError("recognition 須包含已支援的判讀設定。")
    target_names = {row["name"] for row in layers if row["name"] != "0"}
    targets = {}
    for name in target_names:
        key = convention_key(name)
        targets[key] = None if key in targets else name
    clean = dict(data)
    for field in ("layer_conventions", "object_targets"):
        if field not in data:
            continue
        mappings = data[field]
        if not isinstance(mappings, dict):
            raise ValueError(f"recognition.{field} 須為名稱對照物件。")
        checked = {}
        for source, target in mappings.items():
            key = convention_key(source) if isinstance(source, str) else ""
            canonical = None
            if isinstance(target, str):
                canonical = target if target in target_names else targets.get(convention_key(target))
            if not key or len(source) > 255 or key in checked or canonical is None:
                raise ValueError(f"recognition.{field} 有重複／空白來源，或目標不唯一／不在核准標準：{source!r}")
            checked[key] = canonical
        clean[field] = checked
    if "object_existing_prefix" in data:
        prefix = data["object_existing_prefix"]
        if not isinstance(prefix, str) or len(prefix) > 255:
            raise ValueError("recognition.object_existing_prefix 須為字串。")
    if "object_ceiling_terms" in data:
        terms = data["object_ceiling_terms"]
        if not isinstance(terms, list) or any(not isinstance(term, str) or not term.strip() or len(term) > 255 for term in terms):
            raise ValueError("recognition.object_ceiling_terms 須為非空白字串的清單。")
    return clean


def validate_standard(data: dict) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("layers"), list) or not data["layers"]:
        raise ValueError("標準檔須為 JSON，且包含非空的 layers 清單。")
    seen, clean = set(), []
    for raw in data["layers"]:
        if not isinstance(raw, dict):
            raise ValueError("layers 的每一列必須是物件。")
        name = raw.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 255 or re.search(r'[<>/\\":;?*|=,]', name):
            raise ValueError(f"不合法標準圖層名稱：{name!r}")
        if name.upper() == "DEFPOINTS" or name.upper() in seen:
            raise ValueError(f"重複或保護的目標圖層：{name}")
        seen.add(name.upper())
        aci, lineweight = raw.get("aci", 7), raw.get("lineweight", -3)
        if type(aci) is not int or not 1 <= aci <= 255:
            raise ValueError(f"{name}: ACI 必須是 1–255")
        if type(lineweight) is not int or lineweight not in LAYER_LINEWEIGHTS:
            raise ValueError(f"{name}: 無效線寬")
        linetype = raw.get("linetype", "CONTINUOUS")
        if not isinstance(linetype, str) or not linetype.strip():
            raise ValueError(f"{name}: 無效線型")
        clean.append({"name": name, "aci": aci, "linetype": linetype, "lineweight": lineweight,
                      "plot": bool(raw.get("plot", True)), "category": str(raw.get("category", "")),
                      "aliases": [str(a) for a in raw.get("aliases", []) if isinstance(a, str)][:50]})
    standard = {"schema": "cad-layer-standard/v1", "name": str(data.get("name", "Unnamed Standard")),
                "version": str(data.get("version", "1.0.0")), "layers": clean}
    if "recognition" in data:
        standard["recognition"] = validate_recognition(data["recognition"], clean)
    return standard


def verify_actions(inventory: dict, standard: dict, actions: list[dict]):
    allowed = {row["name"] for row in validate_standard(standard)["layers"]}
    originals = {row["name"]: row for row in inventory["layers"]}
    indexed = {}
    for action in actions:
        if not isinstance(action, dict) or action.get("source") not in originals:
            raise ValueError("映射中含有未知來源圖層。")
        source = action["source"]
        if source in indexed:
            raise ValueError(f"來源圖層重複：{source}")
        indexed[source] = action
    if indexed.keys() != originals.keys():
        raise ValueError(f"尚未審核全部來源圖層：{', '.join(sorted(originals.keys() - indexed.keys()))}")
    mapping, normalized = {}, []
    for source, action in indexed.items():
        decision, target = action.get("decision"), action.get("target")
        if originals[source].get("protected") or source.upper() in PROTECTED or "|" in source:
            if decision != "keep" or target not in (None, source):
                raise ValueError(f"受保護圖層不可轉換：{source}")
        elif decision == "map":
            if target not in allowed:
                raise ValueError(f"{source} 的目標不在標準圖層：{target}")
            mapping[source] = target
        elif decision != "keep":
            raise ValueError(f"{source} 尚未獲得人工核准（map/keep）。")
        normalized.append({"source": source, "decision": decision,
                           "target": target if decision == "map" else None,
                           "approved": True, "reason": action.get("reason", "human_review")})
    return mapping, normalized
