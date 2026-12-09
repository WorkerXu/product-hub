"""Helper evaluators for Category 5: Control Flow (`control.branch`, `control.loop_exit`)."""

from __future__ import annotations

import re
from typing import Any

from geefox_actuator.engine.compiler import LoopBreakSignal, LoopContinueSignal
from geefox_actuator.engine.resolver import evaluate_safe_expression, resolve_value
from geefox_actuator.engine.scope import ExecutionScope
from geefox_actuator.models.ir import GFlowNode


def _to_float_or_none(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    if isinstance(val, str):
        s = val.strip()
        try:
            return float(s)
        except ValueError:
            return None
    return None


def eval_branch_condition(node: GFlowNode, scope: ExecutionScope) -> tuple[bool, str]:
    cfg = node.config
    mode = str(cfg.get("mode") or "structured")

    if mode == "expression":
        expr = str(cfg.get("expression") or "").strip()
        if not expr:
            return False, "else"
        matched = bool(evaluate_safe_expression(expr, scope))
        return matched, ("if_true" if matched else "else")

    left = resolve_value(cfg.get("left"), scope)
    op = str(cfg.get("operator") or "notEmpty")
    right = resolve_value(cfg.get("right"), scope)

    matched = False
    if op == "notEmpty":
        matched = left not in (None, "", [], {})
    elif op == "isEmpty":
        matched = left in (None, "", [], {})
    elif op == "eq":
        lf, rf = _to_float_or_none(left), _to_float_or_none(right)
        matched = (lf == rf) if (lf is not None and rf is not None) else (
            str(left) == str(right)
            if isinstance(left, (str, int, float)) and isinstance(right, (str, int, float))
            else left == right
        )
    elif op == "neq":
        lf, rf = _to_float_or_none(left), _to_float_or_none(right)
        matched = (lf != rf) if (lf is not None and rf is not None) else (left != right)
    elif op == "contains":
        if isinstance(left, (list, tuple, set, dict)):
            matched = right in left
        else:
            matched = str(right or "") in str(left or "")
    elif op == "matches":
        matched = bool(re.search(str(right or ""), str(left or "")))
    elif op in ("gt", "gte", "lt", "lte"):
        lf = _to_float_or_none(left)
        rf = _to_float_or_none(right)
        if lf is not None and rf is not None:
            if op == "gt":
                matched = lf > rf
            elif op == "gte":
                matched = lf >= rf
            elif op == "lt":
                matched = lf < rf
            else:
                matched = lf <= rf

    return matched, ("if_true" if matched else "else")


def trigger_loop_exit(node: GFlowNode, scope: ExecutionScope) -> None:
    mode = str(resolve_value(node.config.get("exitMode", "break"), scope) or "break")
    reason = str(resolve_value(node.config.get("reason", ""), scope) or "")
    if mode == "continue":
        raise LoopContinueSignal(reason)
    raise LoopBreakSignal(reason)
def canonical_loop_mode(mode: Any) -> Any:
    """Accept the legacy value emitted by older Agent versions."""
    return "forEachData" if mode in (None, "", "items") else mode

