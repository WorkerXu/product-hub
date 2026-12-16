"""Deterministic, schema-driven mock LLM for offline scale & pipeline testing.

Never contacts GPU endpoints or the network, contains zero hardcoded product
category/brand/material dictionaries, and guarantees identical outputs for
identical inputs.

Supports all OpenAI `/chat/completions` schemas emitted by `product_intel`:
- `route_classification`
- `joint_attribute_extraction` (standard + structured recovery mode)
- `facet_frame_cn` / `facet_frame_en`
- `pivot_consolidation`
- `counterexample_probe` / `adversarial_falsification_critic`
- `independent_bilingual_recall` / `contrastive_slate_*`
- `roi_grounding`, `vis_ocr_*`, `vis_attr_*`
- generic JSON-schema and connectivity-probe fallbacks
"""

from __future__ import annotations

import ast
from functools import lru_cache
import hashlib
import json
import re
from typing import Any
import unicodedata

import httpx

_SLOT_SPEC_RE = re.compile(r"^- `([^`]+)` \(([^)]+)\):\s*(.+)$")
_KV_LINE_RE = re.compile(r"^\[([^\]]+)\]\s*(.+)$")
_STRUCT_REC_LINE_RE = re.compile(r"^-\s*\[([^\]]+)\]\s*\(([^/\)]+?)\s*/\s*([^\)]+)\):\s*(.+)$")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_DIGIT_RE = re.compile(r"\d")
_CODE_CAND_RE = re.compile(r"(?<![A-Za-z0-9\u4e00-\u9fff])([A-Za-z0-9][A-Za-z0-9._/\-]{2,28})(?![A-Za-z0-9\u4e00-\u9fff])")
_MEASURE_CAND_RE = re.compile(
    r"(\d+(?:\.\d+)?\s*(?:mm|cm|m|atm|bar|ft|hrs?|hours?|days?|h|毫米|厘米|米|巴|英尺|小时|天|日))",
    flags=re.IGNORECASE,
)
_COMP_SPLIT_RE = re.compile(r"\s*[/／、,，+＋与和及]\s*")
_NESTED_SEG_SPLIT_RE = re.compile(r"[;；\n]+")
_NESTED_KV_RE = re.compile(r"^([^:：]{1,24})\s*[:：]\s*(.+)$")
_SPACE_RE = re.compile(r"\s+")
_NORM_KEY_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")
_LIST_SPLIT_RE = re.compile(r"\s*[,，、;；/|｜·]\s*")
_ANCHOR_SPLIT_RE = re.compile(r"[/|｜,，]")

_UNKNOWN_SENTINELS = frozenset({
    "", "null", "none", "n/a", "na", "unknown", "uncertain", "occluded",
    "unreadable", "未知", "不确定", "无法判断", "看不清", "遮挡", "无", "暂无", "-", "--", "—", "?",
})
_EXPLICIT_OTHER = frozenset({
    "other", "其他", "其它", "异形", "其他形状", "其它形状", "其他材质", "其它材质", "其他颜色", "其它颜色",
})


def _clean(val: Any) -> str:
    if val is None:
        return ""
    s = str(val)
    if not s:
        return ""
    if not s.isascii():
        s = unicodedata.normalize("NFKC", s)
    return " ".join(s.split())


def _norm_key(val: str) -> str:
    if not val:
        return ""
    s = val if val.isascii() else unicodedata.normalize("NFKC", val)
    return _NORM_KEY_RE.sub("", s.casefold())


def _stable_hash_int(seed: str) -> int:
    return int.from_bytes(hashlib.sha256(seed.encode("utf-8")).digest()[:8], "big")


def _extract_messages_text(messages: list[dict[str, Any]]) -> tuple[str, str, list[str]]:
    sys_parts: list[str] = []
    user_parts: list[str] = []
    img_refs: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        content = msg.get("content")
        texts: list[str] = []
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    texts.append(str(part.get("text") or ""))
                elif part.get("type") == "image_url":
                    io = part.get("image_url")
                    url = io.get("url") if isinstance(io, dict) else str(io or "")
                    if url:
                        img_refs.append(str(url))
        joined = "\n".join(t for t in texts if t)
        if role == "system":
            sys_parts.append(joined)
        else:
            user_parts.append(joined)
    return "\n".join(sys_parts), "\n".join(user_parts), img_refs


def _parse_listing_fields(user_txt: str) -> tuple[dict[str, str], dict[str, str], str]:
    """Parse top-level `[field] val`, recovery `- [field] (code / label): val`, and nested `K: V` pairs."""
    top_kv: dict[str, str] = {}
    nested_kv: dict[str, str] = {}
    raw_lines: list[str] = []

    for raw_line in (user_txt or "").splitlines():
        line = raw_line.strip()
        if not line or line in ("Product listing:", "Populated structured fields to decompose:"):
            continue
        m_rec = _STRUCT_REC_LINE_RE.match(line)
        if m_rec:
            fkey, code, _lbl, val = m_rec.group(1).strip(), m_rec.group(2).strip(), m_rec.group(3).strip(), m_rec.group(4).strip()
            if val:
                top_kv[fkey] = val
                top_kv[code] = val
                raw_lines.append(val)
            continue
        m_kv = _KV_LINE_RE.match(line)
        if m_kv:
            k = m_kv.group(1).strip()
            v = m_kv.group(2).strip()
            if k and v:
                top_kv[k] = v
                raw_lines.append(v)
                # Parse JSON dict strings (e.g. properties_map / arguments_map)
                if v.startswith("{") and v.endswith("}"):
                    parsed_obj: Any = None
                    try:
                        parsed_obj = json.loads(v)
                    except Exception:
                        try:
                            parsed_obj = ast.literal_eval(v)
                        except Exception:
                            parsed_obj = None
                    if isinstance(parsed_obj, dict):
                        for nk, nv in parsed_obj.items():
                            sk = _clean(nk)
                            sv = _clean(nv)
                            if sk and sv and not sv.startswith(("{", "[", "http://", "https://")):
                                nested_kv.setdefault(sk, sv)
                else:
                    # Parse semicolon-delimited nested K: V pairs (e.g. properties_text / arguments_text)
                    if ":" in v or "：" in v:
                        for seg in _NESTED_SEG_SPLIT_RE.split(v):
                            seg = seg.strip()
                            mkv = _NESTED_KV_RE.match(seg)
                            if mkv:
                                nk = _clean(mkv.group(1))
                                nv = _clean(mkv.group(2))
                                if nk and nv:
                                    nested_kv.setdefault(nk, nv)
            continue
        raw_lines.append(line)

    return top_kv, nested_kv, "\n".join(raw_lines)


@lru_cache(maxsize=64)
def _parse_slot_specs(sys_txt: str) -> dict[str, dict[str, Any]]:
    specs: dict[str, dict[str, Any]] = {}
    for raw_line in (sys_txt or "").splitlines():
        line = raw_line.strip()
        m = _SLOT_SPEC_RE.match(line)
        if not m:
            continue
        code = m.group(1).strip()
        label = m.group(2).strip()
        meta_str = m.group(3).strip()
        arch = "taxonomic"
        multi = False
        composite = False
        prefer_fields: list[str] = []
        for bit in [b.strip() for b in meta_str.split("|")]:
            if bit.startswith("type="):
                arch = bit[len("type="):].strip().lower()
            elif bit.startswith("multi=true"):
                multi = True
            elif bit.startswith("composite=true"):
                composite = True
            elif bit.startswith("prefer_fields="):
                prefer_fields = [f.strip() for f in bit[len("prefer_fields="):].split(",") if f.strip()]
        specs[code] = {
            "code": code,
            "label": label,
            "arch": arch,
            "multi": multi,
            "composite": composite,
            "prefer_fields": prefer_fields,
        }
    return specs


def _parse_list_like(val: str) -> list[str]:
    s = val.strip()
    if not s:
        return []
    if s.startswith("[") and s.endswith("]"):
        parsed: Any = None
        try:
            parsed = json.loads(s)
        except Exception:
            try:
                parsed = ast.literal_eval(s)
            except Exception:
                parsed = None
        if isinstance(parsed, list):
            out = [_clean(x) for x in parsed if _clean(x) and _clean(x).casefold() not in _UNKNOWN_SENTINELS]
            return out
    parts = _LIST_SPLIT_RE.split(s)
    return [p.strip() for p in parts if p.strip() and p.strip().casefold() not in _UNKNOWN_SENTINELS]


def _mock_route_classification(schema: dict[str, Any], sys_txt: str, user_txt: str) -> dict[str, Any]:
    props = schema.get("properties") or {}
    ma_spec = props.get("matchedAnchor") or {}
    anchor_names: list[str] = []
    for branch in ma_spec.get("anyOf") or []:
        if isinstance(branch, dict) and isinstance(branch.get("enum"), list):
            anchor_names = [str(x) for x in branch["enum"] if str(x).strip()]
            break

    top_kv, nested_kv, full_text = _parse_listing_fields(user_txt)
    cat_candidates = [
        top_kv.get("category_name") or "",
        top_kv.get("parent_category_name") or "",
        nested_kv.get("类别") or "",
        nested_kv.get("品类") or "",
    ]
    cat_vals = [_clean(c) for c in cat_candidates if _clean(c) and _clean(c).casefold() not in _UNKNOWN_SENTINELS]

    def _anchor_matches_text(anchor: str, haystack: str) -> bool:
        if not anchor or not haystack:
            return False
        nh = _norm_key(haystack)
        for tok in [t.strip() for t in _ANCHOR_SPLIT_RE.split(anchor) if t.strip()]:
            nt = _norm_key(tok)
            if nt and nt in nh:
                return True
        return False

    # 1. Explicit category field match against declared anchors
    for cv in cat_vals:
        for anchor in anchor_names:
            if _anchor_matches_text(anchor, cv) or _anchor_matches_text(cv, anchor):
                return {
                    "saleObject": anchor[:6],
                    "relation": "whole_product",
                    "matchedAnchor": anchor,
                    "confidence": "high",
                }

    # 2. If explicit category field exists and didn't match any anchor, classify as `other`
    if cat_vals:
        return {
            "saleObject": cat_vals[0][:6],
            "relation": "other",
            "matchedAnchor": None,
            "confidence": "high",
        }

    # 3. Direct anchor token match in full listing text
    for anchor in anchor_names:
        if _anchor_matches_text(anchor, full_text):
            return {
                "saleObject": anchor[:6],
                "relation": "whole_product",
                "matchedAnchor": anchor,
                "confidence": "high",
            }

    # 4. Single-anchor profile with no conflicting category field (e.g. dedicated category dataset)
    if len(anchor_names) == 1:
        only = anchor_names[0]
        return {
            "saleObject": only[:6],
            "relation": "whole_product",
            "matchedAnchor": only,
            "confidence": "high",
        }

    # 5. Deterministic hash fallback across declared anchors (or other) when text lacks explicit category
    if anchor_names:
        idx = _stable_hash_int(user_txt) % len(anchor_names)
        chosen = anchor_names[idx]
        return {
            "saleObject": chosen[:6],
            "relation": "whole_product",
            "matchedAnchor": chosen,
            "confidence": "high",
        }

    return {
        "saleObject": "商品",
        "relation": "other",
        "matchedAnchor": None,
        "confidence": "high",
    }


def _find_code_in_text(text: str) -> str | None:
    best: str | None = None
    for m in _CODE_CAND_RE.finditer(text or ""):
        tok = m.group(1).strip("._/-")
        if len(tok) < 3:
            continue
        if not _DIGIT_RE.search(tok):
            continue
        # Prefer alphanumeric codes containing both letter and digit over pure numeric sequences
        if _LATIN_RE.search(tok):
            return tok
        if best is None and len(tok) >= 5:
            best = tok
    return best


def _mock_joint_extraction(schema: dict[str, Any], sys_txt: str, user_txt: str) -> dict[str, Any]:
    props = schema.get("properties") or {}
    specs = _parse_slot_specs(sys_txt)
    top_kv, nested_kv, full_text = _parse_listing_fields(user_txt)
    title_text = top_kv.get("title") or top_kv.get("sku_name") or full_text

    # Normalized lookup table for nested KV matching by schema label
    nested_norm: list[tuple[str, str, str]] = [
        (_norm_key(nk), nk, nv) for nk, nv in nested_kv.items()
    ]

    result: dict[str, Any] = {}
    for code, slot_schema in props.items():
        slot_props = (slot_schema.get("properties") or {}) if isinstance(slot_schema, dict) else {}
        is_multi = "values" in slot_props
        is_composite = "components" in slot_props
        spec = specs.get(code) or {"code": code, "label": code, "arch": "taxonomic", "prefer_fields": []}
        arch = spec["arch"]
        label = spec["label"]
        prefer_fields: list[str] = list(spec.get("prefer_fields") or [])

        raw_match: str | None = None

        # Step A: explicit `prefer_fields` declared in attribute schema
        for pf in prefer_fields:
            cand = _clean(top_kv.get(pf))
            if cand:
                raw_match = cand
                break

        # Step B: direct top-level key matching attribute code
        if raw_match is None and code in top_kv:
            cand = _clean(top_kv.get(code))
            if cand:
                raw_match = cand

        # Step C: nested KV match by attribute's declared `label` (or `code`)
        if raw_match is None and nested_norm:
            n_label = _norm_key(label)
            n_code = _norm_key(code)
            for nk_norm, _nk_raw, nv in nested_norm:
                if not nk_norm:
                    continue
                if nk_norm == n_label or nk_norm == n_code:
                    raw_match = nv
                    break
            if raw_match is None and len(n_label) >= 2:
                for nk_norm, _nk_raw, nv in nested_norm:
                    if n_label in nk_norm or (len(nk_norm) >= 2 and nk_norm in n_label):
                        raw_match = nv
                        break

        # Step D: type-specific deterministic fallback from listing text (always verbatim grounded)
        if raw_match is None:
            if arch == "code":
                raw_match = _find_code_in_text(title_text) or _find_code_in_text(full_text)
            elif arch == "measure":
                m_meas = _MEASURE_CAND_RE.search(title_text) or _MEASURE_CAND_RE.search(full_text)
                if m_meas:
                    raw_match = m_meas.group(1).strip()

        # Format slot according to its strict JSON schema
        if raw_match is None or raw_match.casefold() in _UNKNOWN_SENTINELS:
            if is_multi:
                result[code] = {"span": "", "dropped": "", "values": []}
            elif is_composite:
                result[code] = {"span": "", "dropped": "", "value": None, "components": []}
            else:
                result[code] = {"span": "", "dropped": "", "value": None}
            continue

        if raw_match.casefold() in _EXPLICIT_OTHER:
            if is_multi:
                result[code] = {"span": raw_match, "dropped": "", "values": []}
            elif is_composite:
                result[code] = {"span": raw_match, "dropped": "", "value": None, "components": []}
            else:
                result[code] = {"span": raw_match, "dropped": "", "value": None}
            continue

        if is_multi:
            vals = _parse_list_like(raw_match)
            result[code] = {"span": raw_match, "dropped": "", "values": vals}
        elif is_composite:
            parts = [p.strip() for p in _COMP_SPLIT_RE.split(raw_match) if p.strip()]
            comps = parts if parts else [raw_match]
            result[code] = {
                "span": raw_match,
                "dropped": "",
                "value": raw_match,
                "components": comps[:4],
            }
        else:
            result[code] = {"span": raw_match, "dropped": "", "value": raw_match}

    return result


def _pivot_token(part: str) -> str:
    cleaned = _clean(part)
    ascii_slug = re.sub(r"[^a-z0-9]+", "_", cleaned.lower()).strip("_")
    if ascii_slug and not _CJK_RE.search(cleaned):
        return ascii_slug[:32]
    nk = _norm_key(cleaned)
    digest = hashlib.sha256(nk.encode("utf-8")).hexdigest()[:10]
    return f"c_{digest}"


def _mock_facet_frame(schema_name: str, user_txt: str) -> dict[str, Any]:
    term = _clean(user_txt.replace("Value:", "", 1))
    parts = [p.strip() for p in _COMP_SPLIT_RE.split(term) if p.strip() and len(_norm_key(p)) >= 1]
    unique_parts = sorted(set(parts)) if parts else ([term] if term else ["unknown"])
    arity = "multi" if len(unique_parts) >= 2 else "single"
    pivots = sorted({_pivot_token(p) for p in unique_parts}) or ["unknown"]
    out: dict[str, Any] = {
        "arity": arity,
        "droppedModifiers": [],
        "corePivots": pivots,
        "canonicalCn": term or "unknown",
    }
    if schema_name == "facet_frame_cn":
        out["synonymsZh"] = []
    return out


def _mock_pivot_consolidation(user_txt: str) -> dict[str, Any]:
    buckets: dict[tuple[str, str], list[str]] = {}
    for raw_line in (user_txt or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("- "):
            continue
        body = line[2:].strip()
        m = re.match(r"^(.+?)\s*\[arity=([^,\]]+),\s*pivots=([^\]]*)\]$", body)
        if not m:
            continue
        term = m.group(1).strip()
        key = (m.group(2).strip(), m.group(3).strip())
        buckets.setdefault(key, []).append(term)
    groups = [sorted(set(ms)) for ms in buckets.values() if len(set(ms)) >= 2]
    groups.sort(key=lambda g: g[0])
    return {"mergeGroups": groups}


def _mock_counterexample_probe(user_txt: str) -> dict[str, Any]:
    x_val = ""
    y_val = ""
    for line in (user_txt or "").splitlines():
        s = line.strip()
        if s.startswith("X:"):
            x_val = _clean(s[2:])
        elif s.startswith("Y:"):
            y_val = _clean(s[2:])
    nx = _norm_key(x_val)
    ny = _norm_key(y_val)
    if not nx or not ny:
        return {"witness": "empty", "hasCounterexample": True}
    if nx == ny:
        return {"witness": "", "hasCounterexample": False}
    # Narrower term (contains broader term) -> no counterexample from narrower to broader,
    # while broader -> narrower HAS a counterexample (prevents parent/child collapse).
    if len(ny) >= 2 and ny in nx:
        return {"witness": "", "hasCounterexample": False}
    if len(nx) >= 2 and nx in ny:
        return {"witness": f"other_subtype_of_{x_val}", "hasCounterexample": True}
    return {"witness": f"distinct_{x_val}_vs_{y_val}", "hasCounterexample": True}


def _mock_bilingual_recall(user_txt: str) -> dict[str, Any]:
    ent = _clean(user_txt.replace("Entity name:", "", 1))
    if not ent:
        return {"officialChinese": None, "officialEnglish": None, "isNicknameOrAlias": False}
    has_cjk = bool(_CJK_RE.search(ent))
    has_lat = bool(_LATIN_RE.search(ent))
    if has_cjk and has_lat:
        parts = [p.strip(" -_·") for p in re.split(r"\s*[/|｜()（）【】\[\]]+\s*", ent) if p.strip(" -_·")]
        cn_part = next((p for p in parts if _CJK_RE.search(p) and not _LATIN_RE.search(p)), None)
        en_part = next((p for p in parts if _LATIN_RE.search(p) and not _CJK_RE.search(p)), None)
        if cn_part or en_part:
            return {"officialChinese": cn_part, "officialEnglish": en_part, "isNicknameOrAlias": False}
    if has_cjk and not has_lat:
        return {"officialChinese": ent, "officialEnglish": None, "isNicknameOrAlias": False}
    if has_lat and not has_cjk:
        return {"officialChinese": None, "officialEnglish": ent, "isNicknameOrAlias": False}
    return {"officialChinese": None, "officialEnglish": None, "isNicknameOrAlias": False}


def _mock_roi_grounding(schema: dict[str, Any]) -> dict[str, Any]:
    reg_schema = ((schema.get("properties") or {}).get("regions") or {})
    region_keys = list(reg_schema.get("required") or (reg_schema.get("properties") or {}).keys())
    regions = {
        rk: {"x1": 150, "y1": 150, "x2": 850, "y2": 850, "visible": True, "occluded": False}
        for rk in region_keys
    }
    return {"multiProductCollage": False, "regions": regions}


def _mock_visual_attr(schema_name: str, schema: dict[str, Any], user_txt: str, img_refs: list[str]) -> dict[str, Any]:
    if schema_name.startswith("vis_ocr_"):
        return {"status": "uncertain", "printedText": None, "value": None}
    props = schema.get("properties") or {}
    obs_props = ((props.get("observations") or {}).get("properties") or {})
    seed = f"{schema_name}|{user_txt}|{'|'.join(img_refs[:1])}"
    h = _stable_hash_int(seed)
    obs: dict[str, Any] = {}
    chosen_val: str | None = None
    for idx, (k, spec) in enumerate(sorted(obs_props.items())):
        enum_vals = spec.get("enum") if isinstance(spec, dict) else None
        if isinstance(enum_vals, list) and enum_vals:
            non_uncertain = [str(v) for v in enum_vals if str(v).strip().casefold() not in _UNKNOWN_SENTINELS]
            pool = non_uncertain or [str(v) for v in enum_vals]
            pick = pool[(h + idx) % len(pool)]
            obs[k] = pick
            chosen_val = pick
        else:
            obs[k] = "observed"
    out: dict[str, Any] = {"observations": obs, "status": "ok"}
    if "value" in props:
        out["value"] = chosen_val
    return out


def _synthesize_from_schema(schema: dict[str, Any], seed: str) -> Any:
    if not isinstance(schema, dict):
        return {}
    if "enum" in schema and isinstance(schema["enum"], list) and schema["enum"]:
        return schema["enum"][_stable_hash_int(seed) % len(schema["enum"])]
    if "anyOf" in schema and isinstance(schema["anyOf"], list) and schema["anyOf"]:
        return _synthesize_from_schema(schema["anyOf"][0], seed)
    stype = schema.get("type")
    if stype == "object":
        props = schema.get("properties") or {}
        return {k: _synthesize_from_schema(v, f"{seed}.{k}") for k, v in props.items()}
    if stype == "array":
        return []
    if stype == "boolean":
        return False
    if stype == "integer":
        return int(schema.get("minimum", 0))
    if stype == "number":
        return float(schema.get("minimum", 0.0))
    if stype == "null":
        return None
    return ""


def _mock_v4_route_classification(schema: dict[str, Any], sys_txt: str, user_txt: str) -> dict[str, Any]:
    props = schema.get("properties") or {}
    cat_spec = props.get("category") or {}
    cat_enum = [str(x) for x in (cat_spec.get("enum") or []) if str(x).strip()]
    non_missing = [c for c in cat_enum if c != "MISSING"]
    terminal_cat = non_missing[-1] if len(non_missing) >= 2 else (non_missing[0] if non_missing else "MISSING")
    target_cats = non_missing[:-1] if len(non_missing) >= 2 else non_missing

    top_kv, nested_kv, full_text = _parse_listing_fields(user_txt)

    def _matches(cat: str, hay: str) -> bool:
        nh = _norm_key(hay)
        if not nh:
            return False
        for part in [p.strip() for p in _ANCHOR_SPLIT_RE.split(cat) if p.strip()]:
            np = _norm_key(part)
            if np and np in nh:
                return True
        return False

    # 1. Explicit category field match against declared categories
    for key in ("category_name", "parent_category_name"):
        cv = _clean(top_kv.get(key))
        if not cv or cv.casefold() in _UNKNOWN_SENTINELS:
            continue
        for c in target_cats:
            if _matches(c, cv) or _matches(cv, c):
                return {
                    "saleObject": c,
                    "evidence": cv,
                    "relation": "whole_product",
                    "category": c,
                    "textImageConflict": False,
                    "confidence": "high",
                }

    # 2. Direct declared category name appearing in text
    for c in target_cats:
        if _matches(c, full_text):
            return {
                "saleObject": c,
                "evidence": c,
                "relation": "whole_product",
                "category": c,
                "textImageConflict": False,
                "confidence": "high",
            }

    # 3. Deterministic fallback to terminal category when unrecognized
    return {
        "saleObject": terminal_cat,
        "evidence": full_text[:32],
        "relation": "out_of_scope",
        "category": terminal_cat,
        "textImageConflict": False,
        "confidence": "medium",
    }


def _mock_v4_text_joint_extraction(schema: dict[str, Any], sys_txt: str, user_txt: str) -> dict[str, Any]:
    props = schema.get("properties") or {}
    specs = _parse_slot_specs(sys_txt)
    top_kv, nested_kv, full_text = _parse_listing_fields(user_txt)

    nested_with_field: list[tuple[str, str, str, str]] = []
    for fk, fv in top_kv.items():
        if "." in fk:
            leaf = fk.rsplit(".", 1)[-1]
            nested_with_field.append((_norm_key(leaf), fk, leaf, fv))
    for nk, nv in nested_kv.items():
        nested_with_field.append((_norm_key(nk), nk, nk, nv))

    title_field = "title" if "title" in top_kv else (next(iter(top_kv.keys()), "text"))
    title_val = top_kv.get(title_field, full_text)

    # Sparse-array schema: {"attributes": [{"attr": enum, "source_field": ..., "span": ..., "value": ...}]}
    attrs_prop = props.get("attributes")
    if isinstance(attrs_prop, dict) and attrs_prop.get("type") == "array":
        item_props = ((attrs_prop.get("items") or {}).get("properties") or {})
        allowed_codes = list((item_props.get("attr") or {}).get("enum") or specs.keys())
        items_out: list[dict[str, Any]] = []
        for code in allowed_codes:
            spec = specs.get(code) or {"code": code, "label": code, "prefer_fields": []}
            label = spec.get("label") or code
            prefer_fields = list(spec.get("prefer_fields") or [])
            matched_field = ""
            matched_val: str | None = None

            for pf in prefer_fields:
                cand = _clean(top_kv.get(pf))
                if cand and cand.casefold() not in _UNKNOWN_SENTINELS and cand.casefold() not in _EXPLICIT_OTHER:
                    matched_field = pf
                    matched_val = cand
                    break
            if matched_val is None and code in top_kv:
                cand = _clean(top_kv.get(code))
                if cand and cand.casefold() not in _UNKNOWN_SENTINELS and cand.casefold() not in _EXPLICIT_OTHER:
                    matched_field = code
                    matched_val = cand
            if matched_val is None:
                n_label = _norm_key(label)
                n_code = _norm_key(code)
                for nk_norm, fk, _leaf, nv in nested_with_field:
                    if nk_norm and (nk_norm == n_label or nk_norm == n_code):
                        if nv.casefold() not in _UNKNOWN_SENTINELS and nv.casefold() not in _EXPLICIT_OTHER:
                            matched_field = fk
                            matched_val = nv
                            break
            if matched_val is None:
                if f"`{code}`" in sys_txt and "valueType=identifier" in sys_txt.split(f"`{code}`", 1)[1].splitlines()[0]:
                    cand_code = _find_code_in_text(title_val)
                    if cand_code:
                        matched_field = title_field
                        matched_val = cand_code
            if matched_val is not None:
                items_out.append(
                    {
                        "attr": code,
                        "source_field": matched_field,
                        "span": matched_val,
                        "value": matched_val,
                    }
                )
        return {"attributes": items_out}

    out: dict[str, Any] = {}
    for code, slot_schema in props.items():
        slot_props = (slot_schema.get("properties") or {}) if isinstance(slot_schema, dict) else {}
        is_multi = "values" in slot_props
        spec = specs.get(code) or {"code": code, "label": code, "prefer_fields": []}
        label = spec.get("label") or code
        prefer_fields = list(spec.get("prefer_fields") or [])

        matched_field = ""
        matched_val = None

        for pf in prefer_fields:
            cand = _clean(top_kv.get(pf))
            if cand and cand.casefold() not in _UNKNOWN_SENTINELS and cand.casefold() not in _EXPLICIT_OTHER:
                matched_field = pf
                matched_val = cand
                break

        if matched_val is None and code in top_kv:
            cand = _clean(top_kv.get(code))
            if cand and cand.casefold() not in _UNKNOWN_SENTINELS and cand.casefold() not in _EXPLICIT_OTHER:
                matched_field = code
                matched_val = cand

        if matched_val is None:
            n_label = _norm_key(label)
            n_code = _norm_key(code)
            for nk_norm, fk, _leaf, nv in nested_with_field:
                if nk_norm and (nk_norm == n_label or nk_norm == n_code):
                    if nv.casefold() not in _UNKNOWN_SENTINELS and nv.casefold() not in _EXPLICIT_OTHER:
                        matched_field = fk
                        matched_val = nv
                        break

        if matched_val is None:
            if f"`{code}`" in sys_txt and "valueType=identifier" in sys_txt.split(f"`{code}`", 1)[1].splitlines()[0]:
                cand_code = _find_code_in_text(title_val)
                if cand_code:
                    matched_field = title_field
                    matched_val = cand_code

        if matched_val is None:
            if is_multi:
                out[code] = {"source_field": "", "span": "", "values": []}
            else:
                out[code] = {"source_field": "", "span": "", "value": None}
        elif is_multi:
            vals = _parse_list_like(matched_val)
            out[code] = {"source_field": matched_field, "span": matched_val, "values": vals}
        else:
            out[code] = {"source_field": matched_field, "span": matched_val, "value": matched_val}

    return out


def _mock_v4_visual(prompt):
    rules = json.loads(next(line for line in prompt.splitlines() if line.startswith("{")))
    answer = {"subject": "unique"}
    for code, config in rules.items():
        cue, value = next((k, v) for k, v in config["observations"].items() if v is not None)
        answer[code] = {
            "part": config["part"], "bbox": [0, 0, 1000, 1000],
            "visible": True, "confused": False, "observation": cue, "risk": "clear",
            config["valueField"]: value,
        }
    return answer


def generate_mock_chat_response(payload: dict[str, Any]) -> dict[str, Any]:
    """Deterministically synthesize an OpenAI `/chat/completions` JSON response for `payload`."""
    model = str(payload.get("model") or "mock-model")
    messages = payload.get("messages") or []
    sys_txt, user_txt, img_refs = _extract_messages_text(messages)
    rf = payload.get("response_format") or {}
    js = rf.get("json_schema") if isinstance(rf, dict) else None
    schema_name = str((js or {}).get("name") or "")
    schema = (js or {}).get("schema") if isinstance(js, dict) else None

    if schema_name == "v4_route_classification" and isinstance(schema, dict):
        answer_obj: Any = _mock_v4_route_classification(schema, sys_txt, user_txt)
    elif schema_name == "v4_text_joint_extraction" and isinstance(schema, dict):
        answer_obj = _mock_v4_text_joint_extraction(schema, sys_txt, user_txt)
    elif schema_name == "v4_visual_joint_extraction_v1":
        answer_obj = _mock_v4_visual(sys_txt or user_txt)
    elif schema_name == "route_classification" and isinstance(schema, dict):
        answer_obj = _mock_route_classification(schema, sys_txt, user_txt)
    elif schema_name == "joint_attribute_extraction" and isinstance(schema, dict):
        answer_obj = _mock_joint_extraction(schema, sys_txt, user_txt)
    elif schema_name in ("facet_frame_cn", "facet_frame_en"):
        answer_obj = _mock_facet_frame(schema_name, user_txt)
    elif schema_name == "pivot_consolidation":
        answer_obj = _mock_pivot_consolidation(user_txt)
    elif schema_name == "counterexample_probe":
        answer_obj = _mock_counterexample_probe(user_txt)
    elif schema_name == "adversarial_falsification_critic":
        res = _mock_counterexample_probe(
            user_txt.replace("Term A:", "X:").replace("Term B:", "Y:")
        )
        answer_obj = {
            "coreDistinction": res["witness"] or "无",
            "noValidDistinction": not res["hasCounterexample"],
        }
    elif schema_name == "independent_bilingual_recall":
        answer_obj = _mock_bilingual_recall(user_txt)
    elif schema_name.startswith("contrastive_slate_") and isinstance(schema, dict):
        props = schema.get("properties") or {}
        answer_obj = {k: None for k in props}
    elif schema_name == "roi_grounding" and isinstance(schema, dict):
        answer_obj = _mock_roi_grounding(schema)
    elif (schema_name.startswith("vis_attr_") or schema_name.startswith("vis_ocr_")) and isinstance(schema, dict):
        answer_obj = _mock_visual_attr(schema_name, schema, user_txt, img_refs)
    elif user_txt.strip() == "ping":
        answer_obj = {"ok": True}
    elif isinstance(schema, dict):
        answer_obj = _synthesize_from_schema(schema, f"{schema_name}|{user_txt}")
    else:
        answer_obj = {"ok": True}

    content_str = json.dumps(answer_obj, ensure_ascii=False, separators=(",", ":"))
    digest_id = hashlib.sha256(f"{model}|{schema_name}|{user_txt}".encode("utf-8")).hexdigest()[:16]
    prompt_tokens = max(1, (len(sys_txt) + len(user_txt)) // 4)
    comp_tokens = max(1, len(content_str) // 4)
    return {
        "id": f"chatcmpl-mock-{digest_id}",
        "object": "chat.completion",
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": content_str,
                },
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": comp_tokens,
            "total_tokens": prompt_tokens + comp_tokens,
        },
    }


@lru_cache(maxsize=1)
def _synthetic_png():
    from io import BytesIO
    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (128, 128), color=(180, 180, 180)).save(buf, format="PNG")
    return buf.getvalue()


def synthetic_image_response(request):
    return httpx.Response(200, content=_synthetic_png(), headers={"content-type": "image/png"}, request=request)


class MockModelTransport(httpx.AsyncBaseTransport):
    """In-process deterministic httpx AsyncBaseTransport backed by `generate_mock_chat_response`."""

    def __init__(self, *, fault_injector: Any = None, record_requests: bool = True) -> None:
        self.call_count: int = 0
        self.requests: list[dict[str, Any]] = []
        self._fault_injector = fault_injector
        self._record_requests = bool(record_requests)
        self.image_transport = self

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.rstrip("/")
        if request.method.upper() == "GET" and path.endswith("/models"):
            from .v4_review_vote import DEFAULT_MODEL_4B, DEFAULT_MODEL_9B
            models = ("mock-primary", "mock-secondary", DEFAULT_MODEL_9B, DEFAULT_MODEL_4B)
            return httpx.Response(200, json={"object": "list", "data": [{"id": name} for name in models]})
        if request.method.upper() == "GET":
            return synthetic_image_response(request)
        if request.method.upper() == "POST" and path.endswith("/chat/completions"):
            self.call_count += 1
            body = json.loads(request.content.decode("utf-8"))
            if self._record_requests:
                self.requests.append(body)
            if self._fault_injector is not None:
                injected = self._fault_injector(body, self.call_count)
                if isinstance(injected, Exception):
                    raise injected
                if isinstance(injected, httpx.Response):
                    return injected
            resp_data = generate_mock_chat_response(body)
            return httpx.Response(200, json=resp_data)
        return httpx.Response(404, json={"error": f"Unsupported mock route: {request.method} {path}"})
