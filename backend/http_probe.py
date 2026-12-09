"""Non-browser HTTP/JSON/JSONP/CSV/XML API probe for Product Hub.

New module for Product Hub (2026-12-09), licensed under the GeeFox Dual License (LICENSE).
Allows external coding agents (Codex / Claude Code via MCP) to inspect REST/JSON/CSV
data endpoints cleanly on headless Linux without launching a browser.
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
from typing import Any, Literal
from urllib.parse import parse_qsl, urlsplit

import httpx
from pydantic import BaseModel, Field

from geefox_actuator.browser.proxy import httpx_proxy_url, parse_proxy_url


class HttpProbeRequest(BaseModel):
    url: str = Field(min_length=1, max_length=4096)
    method: Literal["GET", "POST", "PUT", "PATCH", "HEAD"] = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    jsonBody: Any = None
    rawBody: str | None = None
    timeoutSeconds: float = Field(default=15.0, ge=1.0, le=60.0)
    followRedirects: bool = True
    verifySsl: bool = True
    sampleRows: int = Field(default=5, ge=1, le=20)
    proxyUrl: str | None = None


_JSONP_RE = re.compile(r"^\s*[A-Za-z_$][\w$.]*\s*\(([\s\S]*)\)\s*;?\s*$")
_PAGINATION_QUERY_KEYS = frozenset({
    "page", "pageno", "pagenum", "pageindex", "p", "pg",
    "pagesize", "per_page", "perpage", "limit", "lmt", "size", "count",
    "offset", "cursor", "next", "after", "before", "since", "until",
    "beg", "end", "start", "startdate", "enddate", "from", "to", "range", "interval",
})
_PAGINATION_BODY_KEYS = frozenset({
    "total", "dktotal", "totalcount", "total_count", "count", "pages", "pagecount",
    "page_count", "hasmore", "has_more", "nextcursor", "next_cursor", "nextpage",
    "next_page", "cursor", "offset", "limit", "page", "pagesize", "page_size",
})
_SAFE_RESPONSE_HEADERS = frozenset({
    "content-type", "content-length", "content-encoding", "cache-control",
    "etag", "last-modified", "x-ratelimit-limit", "x-ratelimit-remaining",
    "retry-after", "x-total-count", "link",
})


def _infer_schema(value: Any, depth: int = 3) -> Any:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        item_schema: Any = "any"
        if value and depth > 0:
            item_schema = _infer_schema(value[0], depth - 1)
        return {"type": "array", "length": len(value), "itemSchema": item_schema}
    if isinstance(value, dict):
        if depth <= 0:
            return {"type": "object", "keys": [str(k) for k in list(value.keys())[:20]]}
        return {str(k): _infer_schema(v, depth - 1) for k, v in list(value.items())[:30]}
    return type(value).__name__


def _detect_list_candidates(body: Any, max_depth: int = 5) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []

    def _walk(val: Any, path: str, depth: int) -> None:
        if depth > max_depth:
            return
        if isinstance(val, list):
            if not val:
                candidates.append({
                    "path": path or "$root",
                    "length": 0,
                    "itemType": "empty",
                    "itemKeys": [],
                    "delimiterHint": None,
                    "sampleItem": None,
                })
                return
            first = val[0]
            if isinstance(first, dict):
                candidates.append({
                    "path": path or "$root",
                    "length": len(val),
                    "itemType": "object",
                    "itemKeys": [str(k) for k in list(first.keys())[:25]],
                    "delimiterHint": None,
                    "sampleItem": first,
                })
            elif isinstance(first, list):
                candidates.append({
                    "path": path or "$root",
                    "length": len(val),
                    "itemType": "array",
                    "itemKeys": [f"[{i}]" for i in range(min(len(first), 20))],
                    "delimiterHint": None,
                    "sampleItem": first[:20],
                })
            elif isinstance(first, str):
                delimiter = None
                for sep in (",", "\t", "|", ";"):
                    if first.count(sep) >= 2:
                        delimiter = sep
                        break
                candidates.append({
                    "path": path or "$root",
                    "length": len(val),
                    "itemType": "delimited_string" if delimiter else "string",
                    "itemKeys": (
                        [f"col_{i}" for i in range(len(first.split(delimiter)))]
                        if delimiter
                        else []
                    ),
                    "delimiterHint": delimiter,
                    "sampleItem": first[:300],
                })
            else:
                candidates.append({
                    "path": path or "$root",
                    "length": len(val),
                    "itemType": type(first).__name__,
                    "itemKeys": [],
                    "delimiterHint": None,
                    "sampleItem": first,
                })
            return
        if isinstance(val, dict):
            for k, v in list(val.items())[:40]:
                next_path = f"{path}.{k}" if path else str(k)
                _walk(v, next_path, depth + 1)

    _walk(body, "", 0)

    def _score(entry: dict[str, Any]) -> tuple[int, int]:
        priority = {"object": 4, "array": 3, "delimited_string": 3, "string": 2}.get(entry["itemType"], 1)
        return (priority if entry["length"] > 0 else 0, entry["length"])

    candidates.sort(key=_score, reverse=True)
    return candidates[:8]


def _resolve_dot_path(body: Any, path: str) -> Any:
    if not path or path == "$root":
        return body
    cur = body
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _extract_pagination_hints(url: str, body: Any, response_headers: dict[str, str]) -> dict[str, Any]:
    parsed = urlsplit(url)
    query_hints: dict[str, str] = {}
    for k, v in parse_qsl(parsed.query, keep_blank_values=True):
        if k.lower() in _PAGINATION_QUERY_KEYS:
            query_hints[k] = v

    body_hints: dict[str, Any] = {}

    def _scan(val: Any, prefix: str, depth: int) -> None:
        if depth > 3 or not isinstance(val, dict):
            return
        for k, v in list(val.items())[:30]:
            full = f"{prefix}.{k}" if prefix else str(k)
            if str(k).lower() in _PAGINATION_BODY_KEYS and isinstance(v, (str, int, float, bool)):
                body_hints[full] = v
            elif isinstance(v, dict):
                _scan(v, full, depth + 1)

    if isinstance(body, dict):
        _scan(body, "", 0)

    header_hints: dict[str, str] = {}
    for hk in ("link", "x-total-count", "x-ratelimit-remaining"):
        if hk in response_headers:
            header_hints[hk] = response_headers[hk]

    return {
        "queryParams": query_hints,
        "bodyFields": body_hints,
        "headers": header_hints,
    }


def _try_parse_json_or_jsonp(text: str) -> tuple[str | None, Any]:
    stripped = text.strip()
    if not stripped:
        return None, None
    if stripped.startswith(("{", "[")):
        try:
            return "json", json.loads(stripped)
        except ValueError:
            pass
    match = _JSONP_RE.match(stripped)
    if match:
        inner = match.group(1).strip()
        if inner.startswith(("{", "[")):
            try:
                return "jsonp", json.loads(inner)
            except ValueError:
                pass
    return None, None


def _try_parse_csv(text: str, content_type: str, sample_rows: int) -> dict[str, Any] | None:
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    looks_csv = "csv" in content_type or ("," in lines[0] and not lines[0].lstrip().startswith("<"))
    if not looks_csv:
        return None
    sample_chunk = "\n".join(lines[: max(sample_rows + 5, 25)])
    try:
        reader = csv.DictReader(io.StringIO(sample_chunk))
        fieldnames = [f for f in (reader.fieldnames or []) if f]
        if len(fieldnames) < 2:
            return None
        rows = []
        for row in reader:
            rows.append(dict(row))
            if len(rows) >= sample_rows:
                break
        if not rows:
            return None
        return {
            "totalRows": max(0, len(lines) - 1),
            "columns": fieldnames[:40],
            "fieldSchema": {col: "string" for col in fieldnames[:40]},
            "sampleRecords": rows,
        }
    except Exception:
        return None


async def probe_http_endpoint(req: HttpProbeRequest) -> dict[str, Any]:
    raw_url = req.url.strip()
    target_url = raw_url if raw_url.startswith(("http://", "https://")) else f"https://{raw_url}"
    parsed = urlsplit(target_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"无效的 HTTP URL：{target_url}")

    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/csv, text/plain, */*",
    }
    headers.update({str(k): str(v) for k, v in req.headers.items()})

    req_kwargs: dict[str, Any] = {
        "headers": headers,
        "params": {str(k): str(v) for k, v in req.params.items()} if req.params else None,
    }
    if req.method not in ("GET", "HEAD"):
        if req.jsonBody is not None:
            req_kwargs["json"] = req.jsonBody
        elif req.rawBody is not None:
            req_kwargs["content"] = req.rawBody.encode("utf-8")

    proxy_spec = parse_proxy_url(req.proxyUrl.strip()) if (req.proxyUrl and req.proxyUrl.strip()) else None

    t0 = time.perf_counter()
    async with (
        httpx_proxy_url(proxy_spec) as effective_proxy,
        httpx.AsyncClient(
            timeout=req.timeoutSeconds,
            follow_redirects=req.followRedirects,
            verify=req.verifySsl,
            proxy=effective_proxy,
        ) as client,
    ):
        resp = await client.request(req.method, target_url, **req_kwargs)
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)

    ctype = (resp.headers.get("content-type") or "").lower()
    resp_headers = {
        k.lower(): v for k, v in resp.headers.items() if k.lower() in _SAFE_RESPONSE_HEADERS
    }
    text = resp.text if req.method != "HEAD" else ""

    result: dict[str, Any] = {
        "ok": resp.is_success,
        "status": resp.status_code,
        "method": req.method,
        "url": str(resp.url),
        "elapsedMs": elapsed_ms,
        "contentType": ctype,
        "contentLength": len(resp.content),
        "headers": resp_headers,
        "format": "text",
        "topLevelType": None,
        "topLevelKeys": [],
        "detectedListPaths": [],
        "fieldSchema": None,
        "sampleRecords": [],
        "paginationHints": _extract_pagination_hints(str(resp.url), None, resp_headers),
        "textPreview": None,
    }

    if req.method == "HEAD":
        return result

    json_fmt, parsed_json = _try_parse_json_or_jsonp(text)
    if json_fmt is not None:
        result["format"] = json_fmt
        result["topLevelType"] = (
            "object" if isinstance(parsed_json, dict)
            else "array" if isinstance(parsed_json, list)
            else type(parsed_json).__name__
        )
        if isinstance(parsed_json, dict):
            result["topLevelKeys"] = [str(k) for k in list(parsed_json.keys())[:40]]
        list_paths = _detect_list_candidates(parsed_json)
        result["detectedListPaths"] = list_paths
        result["paginationHints"] = _extract_pagination_hints(str(resp.url), parsed_json, resp_headers)

        primary = next((item for item in list_paths if item["length"] > 0), None)
        if primary is not None:
            raw_list = _resolve_dot_path(parsed_json, primary["path"])
            if isinstance(raw_list, list):
                samples = raw_list[: req.sampleRows]
                result["sampleRecords"] = samples
                result["fieldSchema"] = _infer_schema(samples[0], depth=3) if samples else None
        else:
            result["fieldSchema"] = _infer_schema(parsed_json, depth=3)
            result["sampleRecords"] = [parsed_json] if isinstance(parsed_json, dict) else []
        return result

    csv_info = _try_parse_csv(text, ctype, req.sampleRows)
    if csv_info is not None:
        result["format"] = "csv"
        result["topLevelType"] = "table"
        result["topLevelKeys"] = csv_info["columns"]
        result["detectedListPaths"] = [{
            "path": "$csv_rows",
            "length": csv_info["totalRows"],
            "itemType": "object",
            "itemKeys": csv_info["columns"],
            "delimiterHint": ",",
            "sampleItem": csv_info["sampleRecords"][0],
        }]
        result["fieldSchema"] = csv_info["fieldSchema"]
        result["sampleRecords"] = csv_info["sampleRecords"]
        return result

    stripped = text.lstrip()
    if "html" in ctype or stripped.lower().startswith(("<!doctype html", "<html")):
        result["format"] = "html"
    elif "xml" in ctype or stripped.startswith("<?xml") or stripped.startswith("<rss") or stripped.startswith("<feed"):
        result["format"] = "xml"
    else:
        result["format"] = "text"
    result["textPreview"] = text[:2000]
    return result
