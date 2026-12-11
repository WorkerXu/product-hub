"""Reusable non-LLM workflow construction, quality verification, and blueprint helpers.

Derived from GeeFox (`geefox-agent`, Copyright (c) 2026 Yansong Zhu) under the
GeeFox Dual License (Non-Commercial Source License v1.0).
Modified 2026-12-09 for standalone Product Hub Web + MCP usage (removed built-in LLM chat loop).
"""

from flow_kit.graph_builder import BatchUpsertError, CanvasGraphBuilder, ConnectionScopeError
from flow_kit.quality import OutputCheck, OutputReview, output_samples, output_sources, preview_rows, review_output
from flow_kit.recipes import RECIPES, get_recipe, list_recipe_summaries, suggest_recipes_for_recon

__all__ = [
    "BatchUpsertError",
    "CanvasGraphBuilder",
    "ConnectionScopeError",
    "OutputCheck",
    "OutputReview",
    "RECIPES",
    "get_recipe",
    "list_recipe_summaries",
    "output_samples",
    "output_sources",
    "preview_rows",
    "review_output",
    "suggest_recipes_for_recon",
]
