"""Executors for AI & Document Parsing nodes (`doc.parse`, `ai.llm`, `doc.ocr`, `product.extract_and_group`)."""

from __future__ import annotations

import base64
import csv
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

from bs4 import BeautifulSoup
import httpx
import jmespath
import openpyxl
from pypdf import PdfReader

from geefox_actuator.browser.session import BrowserSession
from geefox_actuator.engine.nodes.data_nodes import _load_artifact_or_file, _unwrap_items_if_envelope
from geefox_actuator.engine.resolver import resolve_kv_pairs, resolve_value
from geefox_actuator.engine.scope import ExecutionScope
from geefox_actuator.models.ir import GFlowNode


def _detect_doc_format(fmt: str, filename: str, raw_bytes: bytes) -> str:
    clean = (fmt or "auto").strip().lower()
    if clean != "auto":
        return clean
    lower_name = filename.lower()
    if lower_name.endswith(".pdf") or raw_bytes.startswith(b"%PDF-"):
        return "pdf"
    if lower_name.endswith(".xlsx"):
        return "xlsx"
    if lower_name.endswith(".docx"):
        return "docx"
    if lower_name.endswith(".csv"):
        return "csv"
    if lower_name.endswith((".rss", ".atom", ".xml")):
        return "rss"
    if raw_bytes.startswith(b"PK"):
        try:
            with zipfile.ZipFile(BytesIO(raw_bytes)) as zf:
                names = set(zf.namelist())
                if "xl/workbook.xml" in names:
                    return "xlsx"
                if "word/document.xml" in names:
                    return "docx"
        except Exception:
            pass
    head = raw_bytes[:1024].decode("utf-8", errors="ignore").lstrip().lower()
    if "<rss" in head or "<feed" in head or (head.startswith("<?xml") and "<html" not in head):
        return "rss"
    return "html"


def _decode_text(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _xml_text(el: ET.Element | None, *names: str) -> str:
    if el is None:
        return ""
    for child in el:
        tag = child.tag.rsplit("}", 1)[-1].lower()
        if tag in names:
            return (child.text or "").strip()
    return ""


async def exec_doc_parse(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> dict[str, Any]:
    cfg = node.config
    source_type = str(resolve_value(cfg.get("sourceType", "text"), scope) or "text")
    fmt_req = str(resolve_value(cfg.get("format", "auto"), scope) or "auto")
    max_rows = max(1, int(resolve_value(cfg.get("maxRows", 500), scope) or 500))

    filename = ""
    raw_bytes = b""
    if source_type == "artifact":
        aid = str(resolve_value(cfg.get("artifactId", ""), scope) or "").strip()
        filename, raw_bytes, _ = _load_artifact_or_file(aid, session.artifacts)
    elif source_type == "file":
        fpath = str(resolve_value(cfg.get("filePath", ""), scope) or "").strip()
        filename, raw_bytes, _ = _load_artifact_or_file(fpath, session.artifacts)
    else:
        raw_content = resolve_value(cfg.get("content", ""), scope)
        if isinstance(raw_content, (dict, list)):
            raw_bytes = json.dumps(raw_content, ensure_ascii=False).encode("utf-8")
        else:
            raw_bytes = str(raw_content or "").encode("utf-8")

    fmt = _detect_doc_format(fmt_req, filename, raw_bytes)

    if fmt == "pdf":
        reader = PdfReader(BytesIO(raw_bytes))
        pages_text: list[str] = []
        items: list[dict[str, Any]] = []
        for idx, page in enumerate(reader.pages[:max_rows]):
            txt = (page.extract_text() or "").strip()
            pages_text.append(txt)
            items.append({"page": idx + 1, "text": txt})
        full_text = "\n\n".join(pages_text)
        return {
            "format": "pdf",
            "text": full_text,
            "items": items,
            "tables": [],
            "count": len(items),
            "metadata": {"pageCount": len(reader.pages)},
        }

    if fmt == "xlsx":
        wb = openpyxl.load_workbook(BytesIO(raw_bytes), data_only=True, read_only=True)
        try:
            sheet_name = str(resolve_value(cfg.get("sheetName", ""), scope) or "").strip()
            ws = wb[sheet_name] if sheet_name and sheet_name in wb.sheetnames else wb.active
            if ws is None:
                return {"format": "xlsx", "text": "", "items": [], "tables": [], "count": 0, "metadata": {}}
            rows_raw = list(ws.iter_rows(values_only=True, max_row=max_rows + 1))
            if not rows_raw:
                return {"format": "xlsx", "text": "", "items": [], "tables": [], "count": 0, "metadata": {"sheet": ws.title}}
            headers = [str(h if h is not None else f"col_{i}") for i, h in enumerate(rows_raw[0])]
            items = [
                {headers[i]: (row[i] if i < len(row) else None) for i in range(len(headers))}
                for row in rows_raw[1:max_rows + 1]
            ]
            tables = [[list(r) for r in rows_raw]]
            return {
                "format": "xlsx",
                "text": json.dumps(items, ensure_ascii=False, default=str),
                "items": items,
                "tables": tables,
                "count": len(items),
                "metadata": {"sheet": ws.title, "columns": headers, "sheets": wb.sheetnames},
            }
        finally:
            wb.close()

    if fmt == "csv":
        decoded = _decode_text(raw_bytes)
        reader_csv = csv.DictReader(StringIO(decoded))
        items = []
        for row in reader_csv:
            items.append(dict(row))
            if len(items) >= max_rows:
                break
        return {
            "format": "csv",
            "text": decoded,
            "items": items,
            "tables": [],
            "count": len(items),
            "metadata": {"columns": list(reader_csv.fieldnames or [])},
        }

    if fmt == "docx":
        with zipfile.ZipFile(BytesIO(raw_bytes)) as zf:
            xml_data = zf.read("word/document.xml")
        root = ET.fromstring(xml_data)
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        paragraphs = []
        for p in root.findall(".//w:body/w:p", ns):
            txt = "".join((t.text or "") for t in p.findall(".//w:t", ns)).strip()
            if txt:
                paragraphs.append(txt)
        tables_out: list[list[list[str]]] = []
        for tbl in root.findall(".//w:body/w:tbl", ns):
            t_rows: list[list[str]] = []
            for tr in tbl.findall("./w:tr", ns):
                cells = ["".join((t.text or "") for t in tc.findall(".//w:t", ns)).strip() for tc in tr.findall("./w:tc", ns)]
                t_rows.append(cells)
            if t_rows:
                tables_out.append(t_rows)
        return {
            "format": "docx",
            "text": "\n\n".join(paragraphs),
            "items": [{"text": p} for p in paragraphs[:max_rows]],
            "tables": tables_out,
            "count": len(paragraphs),
            "metadata": {"tableCount": len(tables_out)},
        }

    text_content = _decode_text(raw_bytes)
    if fmt in ("rss", "xml"):
        root = ET.fromstring(text_content.strip())
        items_out: list[dict[str, Any]] = []
        for el in root.iter():
            tag = el.tag.rsplit("}", 1)[-1].lower()
            if tag not in ("item", "entry"):
                continue
            link_val = _xml_text(el, "link")
            if not link_val:
                for child in el:
                    if child.tag.rsplit("}", 1)[-1].lower() == "link" and child.attrib.get("href"):
                        link_val = child.attrib["href"]
                        break
            items_out.append({
                "title": _xml_text(el, "title"),
                "link": link_val,
                "published": _xml_text(el, "pubdate", "published", "updated"),
                "summary": _xml_text(el, "description", "summary", "content"),
                "id": _xml_text(el, "guid", "id") or link_val,
            })
            if len(items_out) >= max_rows:
                break
        return {
            "format": "rss",
            "text": text_content,
            "items": items_out,
            "tables": [],
            "count": len(items_out),
            "metadata": {"rootTag": root.tag.rsplit("}", 1)[-1]},
        }

    # HTML static parsing via BeautifulSoup
    soup = BeautifulSoup(text_content, "html.parser")
    item_sel = str(resolve_value(cfg.get("itemSelector", ""), scope) or "").strip()
    single_sel = str(resolve_value(cfg.get("selector", ""), scope) or "").strip()
    field_map = resolve_kv_pairs(cfg.get("fields", []), scope)

    def _pick_from_node(root_el: Any, sel_spec: str) -> Any:
        if not sel_spec:
            return root_el.get_text(" ", strip=True)
        if "@" in sel_spec:
            css_part, attr_name = sel_spec.rsplit("@", 1)
            target_el = root_el.select_one(css_part.strip()) if css_part.strip() else root_el
            if target_el is None:
                return None
            return target_el.get(attr_name.strip())
        target_el = root_el.select_one(sel_spec)
        return target_el.get_text(" ", strip=True) if target_el is not None else None

    items_html: list[Any] = []
    if item_sel:
        cards = soup.select(item_sel)[:max_rows]
        for card in cards:
            if field_map:
                items_html.append({fname: _pick_from_node(card, str(fsel)) for fname, fsel in field_map.items()})
            else:
                items_html.append({"text": card.get_text(" ", strip=True)})
        out_text = "\n".join(json.dumps(x, ensure_ascii=False) for x in items_html[:10])
    elif single_sel:
        el = soup.select_one(single_sel)
        out_text = el.get_text(" ", strip=True) if el else ""
    elif field_map:
        row = {fname: _pick_from_node(soup, str(fsel)) for fname, fsel in field_map.items()}
        items_html = [row]
        out_text = json.dumps(row, ensure_ascii=False)
    else:
        out_text = soup.get_text(" ", strip=True)

    title_tag = soup.title.string.strip() if soup.title and soup.title.string else ""
    return {
        "format": "html",
        "text": out_text,
        "items": items_html,
        "tables": [],
        "count": len(items_html),
        "metadata": {"title": title_tag},
    }


def _strip_json_fences(raw_text: str) -> str:
    s = raw_text.strip()
    m = re.match(r"^```(?:json)?\s*([\s\S]*?)\s*```$", s, re.IGNORECASE)
    return m.group(1).strip() if m else s


async def exec_ai_llm(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    node_manager: Any = None,
) -> dict[str, Any]:
    if node_manager is None:
        raise RuntimeError("节点管理器不可用，无法读取大模型服务配置。")
    cfg = node.config
    profile_id = str(resolve_value(cfg.get("profileId", ""), scope) or "").strip()
    prof = node_manager.resolve_profile("ai.llm", profile_id)
    pvals = prof["values"]

    if str(pvals.get("mode") or "reuse_agent") == "reuse_agent":
        agent_cfg = node_manager.read_agent_llm_settings()
        base_url = agent_cfg["baseUrl"].rstrip("/")
        api_key = agent_cfg["apiKey"].strip()
        model = agent_cfg["model"]
        default_temp = agent_cfg["temperature"]
    else:
        base_url = str(pvals.get("baseUrl") or "https://api.openai.com/v1").rstrip("/")
        api_key = str(pvals.get("apiKey") or "").strip()
        model = str(pvals.get("model") or "gpt-4o-mini").strip()
        default_temp = float(pvals.get("defaultTemperature") if pvals.get("defaultTemperature") is not None else 0.2)

    system_prompt = str(resolve_value(cfg.get("systemPrompt", ""), scope) or "").strip()
    prompt = str(resolve_value(cfg.get("prompt", ""), scope) or "").strip()
    input_data = _unwrap_items_if_envelope(resolve_value(cfg.get("inputData"), scope))
    raw_images = resolve_value(cfg.get("imageArtifactIds", []), scope)
    if isinstance(raw_images, str):
        image_refs = [x.strip() for x in raw_images.split(",") if x.strip()]
    elif isinstance(raw_images, list):
        image_refs = [str(x).strip() for x in raw_images if str(x).strip()]
    else:
        image_refs = []

    output_mode = str(resolve_value(cfg.get("outputMode", "text"), scope) or "text")
    raw_schema = resolve_value(cfg.get("jsonSchema", "{}"), scope)
    temp_val = resolve_value(cfg.get("temperature"), scope)
    temperature = float(temp_val) if temp_val not in (None, "") else default_temp
    max_tokens = max(64, int(resolve_value(cfg.get("maxTokens", 2048), scope) or 2048))

    if not prompt and input_data in (None, "") and not image_refs:
        raise ValueError("LLM 节点至少需要提供提示词、输入数据或图片产物之一。")

    sys_parts = [system_prompt] if system_prompt else []
    if output_mode == "json":
        sys_parts.append("你必须严格输出合法的 JSON 对象或数组，不要包含额外解释性文字。")
        schema_txt = json.dumps(raw_schema, ensure_ascii=False) if isinstance(raw_schema, (dict, list)) else str(raw_schema or "").strip()
        if schema_txt and schema_txt != "{}":
            sys_parts.append(f"期望输出 JSON 结构参考：{schema_txt}")

    text_blocks = [prompt] if prompt else []
    if input_data not in (None, ""):
        data_txt = input_data if isinstance(input_data, str) else json.dumps(input_data, ensure_ascii=False, indent=2, default=str)
        text_blocks.append(f"输入数据：\n{data_txt}")
    combined_prompt = "\n\n".join(text_blocks) or "请分析以下内容。"

    if image_refs:
        user_content: Any = [{"type": "text", "text": combined_prompt}]
        for ref in image_refs:
            _, img_bytes, img_mime = _load_artifact_or_file(ref, session.artifacts)
            if not img_mime.startswith("image/"):
                img_mime = "image/png"
            b64 = base64.b64encode(img_bytes).decode("ascii")
            user_content.append({"type": "image_url", "image_url": {"url": f"data:{img_mime};base64,{b64}"}})
    else:
        user_content = combined_prompt

    messages: list[dict[str, Any]] = []
    if sys_parts:
        messages.append({"role": "system", "content": "\n\n".join(sys_parts)})
    messages.append({"role": "user", "content": user_content})

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if output_mode == "json":
        payload["response_format"] = {"type": "json_object"}

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=90.0, trust_env=False) as client:
        resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
        if resp.status_code == 400 and "response_format" in payload:
            payload.pop("response_format", None)
            resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
        resp.raise_for_status()
        body = resp.json()

    content_out = ""
    choices = body.get("choices") or []
    if choices:
        content_out = str(choices[0].get("message", {}).get("content") or "")

    parsed_data: Any = None
    if output_mode == "json" and content_out.strip():
        parsed_data = json.loads(_strip_json_fences(content_out))

    return {
        "text": content_out,
        "data": parsed_data,
        "model": body.get("model", model),
        "usage": body.get("usage") or {},
    }


def _extract_ocr_fallback(raw: Any) -> tuple[str, list[Any]]:
    if isinstance(raw, str):
        return raw, [{"text": line} for line in raw.splitlines() if line.strip()]
    if not isinstance(raw, dict):
        return str(raw or ""), []
    # Common layouts: {text: ...}, {data: {text: ...}}, PaddleOCR {results: [...]}, Baidu {words_result: [...]}
    lines: list[Any] = []
    for key in ("lines", "results", "words_result", "data"):
        candidate = raw.get(key)
        if isinstance(candidate, list):
            lines = candidate
            break
        if isinstance(candidate, dict) and isinstance(candidate.get("lines"), list):
            lines = candidate["lines"]
            break
    if isinstance(raw.get("text"), str) and raw["text"].strip():
        return raw["text"], lines
    if isinstance(raw.get("data"), dict) and isinstance(raw["data"].get("text"), str):
        return raw["data"]["text"], lines
    line_texts: list[str] = []
    for row in lines:
        if isinstance(row, str):
            line_texts.append(row)
        elif isinstance(row, dict):
            t = row.get("text") or row.get("words") or row.get("content") or row.get("label")
            if t:
                line_texts.append(str(t))
    return "\n".join(line_texts), lines


async def exec_doc_ocr(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    node_manager: Any = None,
) -> dict[str, Any]:
    if node_manager is None:
        raise RuntimeError("节点管理器不可用，无法读取 OCR 服务配置。")
    cfg = node.config
    profile_id = str(resolve_value(cfg.get("profileId", ""), scope) or "").strip()
    prof = node_manager.resolve_profile("doc.ocr", profile_id)
    pvals = prof["values"]

    source_type = str(resolve_value(cfg.get("sourceType", "artifact"), scope) or "artifact")
    filename = "image.png"
    mime = "image/png"
    if source_type == "artifact":
        aid = str(resolve_value(cfg.get("artifactId", ""), scope) or "").strip()
        filename, img_bytes, mime = _load_artifact_or_file(aid, session.artifacts)
    elif source_type == "file":
        fpath = str(resolve_value(cfg.get("filePath", ""), scope) or "").strip()
        filename, img_bytes, mime = _load_artifact_or_file(fpath, session.artifacts)
    else:
        raw_b64 = str(resolve_value(cfg.get("base64Data", ""), scope) or "").strip()
        if not raw_b64:
            raise ValueError("OCR 节点缺少 Base64 图片数据。")
        if "," in raw_b64 and raw_b64.startswith("data:"):
            header, b64_part = raw_b64.split(",", 1)
            if ";" in header:
                mime = header[5:].split(";", 1)[0] or mime
            img_bytes = base64.b64decode(b64_part)
        else:
            img_bytes = base64.b64decode(raw_b64)

    endpoint = str(pvals.get("endpointUrl") or "").strip()
    method = str(pvals.get("method") or "POST").upper()
    auth_type = str(pvals.get("authType") or "none")
    auth_name = str(pvals.get("authHeaderName") or "Authorization").strip()
    api_key = str(pvals.get("apiKey") or "").strip()
    payload_mode = str(pvals.get("payloadMode") or "json_base64")
    img_field = str(pvals.get("imageFieldName") or "image").strip() or "image"
    with_prefix = bool(pvals.get("includeDataUriPrefix", False))

    headers: dict[str, str] = {}
    for pair in pvals.get("extraHeaders") or []:
        if isinstance(pair, dict) and pair.get("key"):
            headers[str(pair["key"])] = str(pair.get("value", ""))
    params: dict[str, str] = {}
    if auth_type == "bearer" and api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    elif auth_type == "header" and api_key:
        headers[auth_name] = api_key
    elif auth_type == "query" and api_key:
        params[auth_name] = api_key

    static_raw = pvals.get("staticBodyJson")
    static_body = json.loads(static_raw) if isinstance(static_raw, str) and static_raw.strip() else (static_raw if isinstance(static_raw, dict) else {})
    extra_raw = resolve_value(cfg.get("extraParams", "{}"), scope)
    extra_body = json.loads(extra_raw) if isinstance(extra_raw, str) and extra_raw.strip() else (extra_raw if isinstance(extra_raw, dict) else {})
    merged_extra = {**static_body, **extra_body}
    language = str(resolve_value(cfg.get("language", ""), scope) or "").strip()
    if language and "language" not in merged_extra:
        merged_extra["language"] = language

    req_kwargs: dict[str, Any] = {"headers": headers, "params": params}
    if payload_mode == "multipart_file":
        req_kwargs["files"] = {img_field: (filename, img_bytes, mime)}
        if merged_extra:
            req_kwargs["data"] = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)) for k, v in merged_extra.items()}
    else:
        b64_val = base64.b64encode(img_bytes).decode("ascii")
        if with_prefix:
            b64_val = f"data:{mime};base64,{b64_val}"
        req_kwargs["json"] = {**merged_extra, img_field: b64_val}

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.request(method, endpoint, **req_kwargs)
        resp.raise_for_status()
        try:
            raw_out = resp.json()
        except ValueError:
            raw_out = resp.text

    text_jmes = str(pvals.get("textJmespath") or "").strip()
    lines_jmes = str(pvals.get("linesJmespath") or "").strip()
    fallback_text, fallback_lines = _extract_ocr_fallback(raw_out)

    lines_val = jmespath.search(lines_jmes, raw_out) if lines_jmes and isinstance(raw_out, (dict, list)) else fallback_lines
    if not isinstance(lines_val, list):
        lines_val = []

    if text_jmes and isinstance(raw_out, (dict, list)):
        searched = jmespath.search(text_jmes, raw_out)
        if isinstance(searched, list):
            text_val = "\n".join(str(x) for x in searched if x is not None)
        else:
            text_val = "" if searched is None else str(searched)
    else:
        text_val = fallback_text

    return {
        "text": text_val,
        "lines": lines_val,
        "lineCount": len(lines_val),
        "raw": raw_out,
    }


def _resolve_product_intel_service(node_manager: Any, session: BrowserSession, data_dir_override: str = "") -> Any:
    existing = getattr(node_manager, "product_intel_service", None)
    if existing is not None and not data_dir_override:
        return existing

    from product_intel.service import ProductIntelService

    if data_dir_override:
        data_dir = Path(data_dir_override).resolve()
    elif os.environ.get("PRODUCT_HUB_DATA_DIR"):
        data_dir = Path(os.environ["PRODUCT_HUB_DATA_DIR"]).resolve()
    elif node_manager is not None and getattr(node_manager, "base_dir", None):
        base = Path(node_manager.base_dir).resolve()
        # node_manager lives at <data_dir>/artifacts/node-manager or <data_dir>/node-manager
        if base.parent.name == "artifacts":
            data_dir = base.parent.parent
        else:
            data_dir = base.parent
    else:
        art_dir = Path(getattr(session.artifacts, "base_dir", "artifacts")).resolve()
        data_dir = art_dir.parent if art_dir.name == "artifacts" else art_dir

    return ProductIntelService(data_dir=data_dir)


async def exec_product_extract_and_group(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    node_manager: Any = None,
) -> dict[str, Any]:
    """Non-browser node calling the local Product Attribute Center engine."""
    cfg = node.config or {}
    profile_id = str(resolve_value(cfg.get("profileId", ""), scope) or "").strip()
    if not profile_id:
        raise ValueError("product.extract_and_group 节点缺少必填参数 profileId。")

    raw_text = resolve_value(cfg.get("text", ""), scope)
    raw_item = resolve_value(cfg.get("item"), scope)
    raw_images = resolve_value(cfg.get("images"), scope)
    persist_result = bool(resolve_value(cfg.get("persistResult", False), scope))
    bypass_cache = bool(resolve_value(cfg.get("bypassCache", False), scope))
    data_dir_override = str(resolve_value(cfg.get("dataDir", ""), scope) or "").strip()

    item_dict = raw_item if isinstance(raw_item, dict) else None
    text_str = ""
    if isinstance(raw_text, (dict, list)):
        text_str = json.dumps(raw_text, ensure_ascii=False, default=str)
    elif raw_text is not None:
        text_str = str(raw_text)

    images_list: list[str] = []
    if isinstance(raw_images, list):
        images_list = [str(x).strip() for x in raw_images if str(x or "").strip()]
    elif isinstance(raw_images, str) and raw_images.strip():
        stripped = raw_images.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            try:
                parsed_imgs = json.loads(stripped)
                if isinstance(parsed_imgs, list):
                    images_list = [str(x).strip() for x in parsed_imgs if str(x or "").strip()]
                else:
                    images_list = [stripped]
            except Exception:
                images_list = [stripped]
        elif "\n" in stripped:
            images_list = [line.strip() for line in stripped.splitlines() if line.strip()]
        else:
            images_list = [stripped]

    service = _resolve_product_intel_service(node_manager, session, data_dir_override=data_dir_override)
    result = await service.process_single(
        profile_id=profile_id,
        text=text_str,
        item=item_dict,
        images=images_list,
        persist_result=persist_result,
        bypass_cache=bypass_cache,
    )
    return {
        "profileId": result["profileId"],
        "itemId": result.get("itemId"),
        "cacheHit": bool(result.get("cacheHit")),
        "matchedNodePath": result.get("matchedNodePath") or [],
        "attributes": result["attributes"],
        "groups": result["groups"],
        "discoveredAttributes": result["discoveredAttributes"],
        "trace": result["trace"],
    }
