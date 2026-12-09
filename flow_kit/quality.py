"""Evaluate explicit output expectations against a real dry-run receipt."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from geefox_actuator.engine.debug import sample_value
from geefox_actuator.engine.resolver import lookup_path


def has_sample(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(has_sample(item) for item in value)
    if isinstance(value, dict):
        return any(has_sample(item) for item in value.values())
    return value is not None


def output_sources(run: dict[str, Any]) -> dict[tuple[str, str], list[Any]]:
    sources = {("dataset", name): rows for name, rows in (run.get("datasets") or {}).items()}
    for trace in run.get("traces", []):
        if trace.get("status") != "success" or not trace.get("nodeType", "").startswith("extract."):
            continue
        value = trace.get("output")
        if isinstance(value, dict) and isinstance(value.get("items"), list) and "count" in value:
            value = value["items"]
        rows = value if isinstance(value, list) else [value]
        sources.setdefault(("node", trace["slug"]), []).extend(rows)
    return sources


class OutputCheck(BaseModel):
    source: Literal["dataset", "node"]
    name: str = Field(min_length=1, max_length=160)
    minRecords: int = Field(ge=0, le=10000)
    maxRecords: int | None = Field(default=None, ge=0, le=10000)
    requiredFields: list[str] = Field(default_factory=list, max_length=20)
    uniqueBy: str | None = None
    urlFields: list[str] = Field(default_factory=list, max_length=10)
    minTextLengths: dict[str, int] = Field(default_factory=dict, max_length=10)


class OutputReview(BaseModel):
    runId: str = Field(min_length=1)
    decision: Literal["accept", "repair"]
    reason: str = Field(min_length=1, max_length=800)
    checks: list[OutputCheck] = Field(default_factory=list, max_length=10)


def _field(row: Any, path: str) -> Any:
    if isinstance(row, dict):
        return row[path] if path in row else lookup_path(row, path)
    return None


def _absolute_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value.strip())
        return url.scheme in ("http", "https") and bool(url.hostname)
    except ValueError:
        return False


def _record_issues(check: OutputCheck, rows: list[Any]) -> Iterable[str]:
    valid_count = sum(has_sample(row) for row in rows)
    if valid_count < check.minRecords:
        yield f"有效记录只有 {valid_count} 条，预期至少 {check.minRecords} 条。"
    if check.maxRecords is not None and valid_count > check.maxRecords:
        yield f"有效记录有 {valid_count} 条，超出预期上限 {check.maxRecords} 条。"
    if check.minRecords == 0 and len(rows) == 0:
        return
    if any(isinstance(row, dict) for row in rows) and not (
        check.requiredFields or check.uniqueBy or check.urlFields or check.minTextLengths
    ):
        yield "结构化记录需要至少一项字段检查，单独核对行数无法判断内容。"

    for field in check.requiredFields:
        missing = sum(not has_sample(_field(row, field)) for row in rows)
        if missing:
            yield f"{missing} 条记录缺少有效字段 {field}。"
    for field in check.urlFields:
        invalid = sum(not _absolute_url(_field(row, field)) for row in rows)
        if invalid:
            yield f"{invalid} 条记录的 {field} 不是有效的绝对 HTTP(S) URL。"
    for field, minimum in check.minTextLengths.items():
        if not 1 <= minimum <= 100000:
            yield f"{field} 的最小文本长度超出有效范围。"
            continue
        too_short = sum(
            not isinstance(value, str) or len(value.strip()) < minimum
            for value in (_field(row, field) for row in rows)
        )
        if too_short:
            yield f"{too_short} 条记录的 {field} 少于 {minimum} 个字符。"
    if check.uniqueBy:
        seen = set()
        duplicates = missing = 0
        for row in rows:
            key = _field(row, check.uniqueBy)
            if not isinstance(key, (str, int, float)) or not has_sample(key):
                missing += 1
                continue
            key = key.strip() if isinstance(key, str) else key
            duplicates += key in seen
            seen.add(key)
        if missing or duplicates:
            yield f"{check.uniqueBy} 存在 {missing} 条空键或非标量键，{duplicates} 条重复记录。"


def review_output(review: OutputReview, run: dict[str, Any], expects_data: bool) -> dict[str, Any]:
    sources = output_sources(run)
    errors = []
    checked_sources = []
    run_status = run.get("status")
    if run_status != "completed":
        err_detail = str(run.get("error") or run.get("errorMessage") or "").strip()
        suffix = f"（{err_detail}）" if err_detail else ""
        errors.append(f"运行状态为 {run_status!r}，未完成成功，无法通过输出验收{suffix}。")
    if not review.reason.strip():
        errors.append("请说明样本与用户目标匹配或不匹配的理由。")
    if expects_data and not review.checks:
        errors.append("请依据用户需求，对实际数据集或提取节点声明验收条件。")
    if run.get("datasets") and not any(check.source == "dataset" for check in review.checks):
        errors.append("流程已有交付数据集，验收必须核对实际交付的数据集。")

    for check in review.checks:
        rows = sources.get((check.source, check.name))
        if rows is None:
            if check.minRecords == 0 and check.source == "dataset":
                rows = []
            else:
                errors.append(f"试跑中没有找到 {check.source} {check.name!r}。")
                continue
        checked_sources.append({"source": check.source, "name": check.name, "totalCount": len(rows)})
        errors.extend(f"{check.name}: {issue}" for issue in _record_issues(check, rows))

    accepted = review.decision == "accept" and not errors
    return {
        "ok": accepted,
        "status": "accepted" if accepted else "needs_repair",
        "reason": review.reason.strip(),
        "runId": review.runId,
        "checkedSources": checked_sources,
        "issues": errors,
        "error": None if accepted else errors[0] if errors else review.reason.strip(),
    }


def preview_rows(rows: list[Any]) -> dict[str, Any]:
    text_previews: list[dict[str, Any]] = []
    preview = {"totalCount": len(rows), "sampleRows": sample_value(rows, text_previews=text_previews)}
    if text_previews:
        preview["textPreviews"] = text_previews
    return preview


def output_samples(run: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"source": source, "name": name, **preview_rows(rows)}
        for (source, name), rows in output_sources(run).items()
    ][:12]
