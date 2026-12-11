"""Production-grade GFlow IR v1 crawler blueprints & recon pattern matcher."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from geefox_actuator.protocol import load_workflow_templates


def _load_recipes() -> dict[str, dict[str, Any]]:
    raw = load_workflow_templates()
    items = raw.get("templates") if isinstance(raw, dict) else []
    result: dict[str, dict[str, Any]] = {}
    for item in items or []:
        if isinstance(item, dict) and item.get("pattern"):
            result[str(item["pattern"])] = deepcopy(item)
    return result


RECIPES: dict[str, dict[str, Any]] = _load_recipes()


def list_recipe_summaries() -> str:
    """Return a concise one-line-per-recipe index for the system prompt."""
    lines = []
    for key, recipe in RECIPES.items():
        lines.append(f"- `{key}` ({recipe['title']}): {recipe['whenToUse']}")
    return "\n".join(lines)


def get_recipe(pattern: str) -> dict[str, Any] | None:
    """Return a deep copy of the named recipe blueprint, or None if unknown."""
    recipe = RECIPES.get((pattern or "").strip())
    return deepcopy(recipe) if recipe else None


def suggest_recipes_for_recon(recon_summary: dict[str, Any]) -> list[str]:
    """Recommend 1-3 realistic blueprint patterns based on recon findings."""
    suggestions: list[str] = []
    dom = recon_summary.get("dom") if isinstance(recon_summary.get("dom"), dict) else {}
    apis = recon_summary.get("capturedJsonApis") if isinstance(recon_summary.get("capturedJsonApis"), list) else []
    diag = recon_summary.get("diagnostics") if isinstance(recon_summary.get("diagnostics"), dict) else {}

    if diag.get("suspectedLoginWall") or diag.get("suspectedBotChallenge"):
        suggestions.append("login_checkpoint")

    has_api_lists = any(
        isinstance(api, dict) and (api.get("detectedListPaths") or (api.get("listLength") or 0) >= 2)
        for api in apis
    )
    if has_api_lists:
        suggestions.append("api_tap_list")
        if any(isinstance(api, dict) and str(api.get("method") or "GET").upper() == "GET" for api in apis):
            suggestions.append("http_api_pagination")

    collections = dom.get("repeatingCollections") if isinstance(dom.get("repeatingCollections"), list) else []
    pagination = dom.get("paginationControls") if isinstance(dom.get("paginationControls"), list) else []
    inputs = dom.get("interactiveInputs") if isinstance(dom.get("interactiveInputs"), list) else []

    top = collections[0] if collections and isinstance(collections[0], dict) else {}
    card_tag = str(top.get("cardTag") or "").lower()
    container_sel = str(top.get("containerSelector") or "").lower()
    is_table_list = bool(top and (card_tag == "tr" or "table" in container_sel or "tbody" in container_sel))
    has_links = any(
        isinstance(f, dict) and f.get("suggestedName") == "url"
        for f in (top.get("candidateFields") or [])
    )

    if is_table_list:
        suggestions.append("table_pagination")
    elif collections and pagination:
        suggestions.append("list_pagination")
        if has_links:
            suggestions.append("paginated_list_to_detail")
    elif collections:
        if has_links:
            suggestions.append("list_to_detail")
        if not pagination:
            suggestions.append("infinite_scroll")

    if inputs and not collections and "search_and_extract" not in suggestions:
        suggestions.append("search_and_extract")

    # Preserve order and uniqueness, cap at 3
    return list(dict.fromkeys(suggestions))[:3]
