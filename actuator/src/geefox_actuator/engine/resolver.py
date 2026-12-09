"""Safe, deterministic ValueBinding & Expression Resolver.

Eliminates legacy regex greediness (`${a}/${b}`), JS/Python syntax mismatch,
and unsafe `eval()` vulnerabilities. Supports:
- `{"$kind": "ref", "path": "..."}`
- `{"$kind": "expr", "expr": "..."}`
- `{"$kind": "template", "template": "... {{ path }} ..."}`
- Shorthand strings with `{{ ... }}` (and legacy `${ ... }` compatibility)
"""

from __future__ import annotations

import ast
import operator
import re
from collections.abc import Iterator
from typing import Any
import jmespath

from geefox_actuator.engine.scope import ExecutionScope

_TOKEN_RE = re.compile(r"\{\{\s*(.+?)\s*\}\}|\$\{\s*([^{}]+?)\s*\}")

_SAFE_BIN_OPS: dict[type[ast.operator], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}

_SAFE_CMP_OPS: dict[type[ast.cmpop], Any] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b if b is not None else False,
    ast.NotIn: lambda a, b: a not in b if b is not None else True,
}


def _safe_len(val: Any) -> int:
    if val is None:
        return 0
    try:
        return len(val)
    except TypeError:
        return 0


_SAFE_FUNCTIONS: dict[str, Any] = {
    "len": _safe_len,
    "length": _safe_len,
    "str": lambda x="": "" if x is None else str(x),
    "int": lambda x=0: int(float(x)) if x not in (None, "") else 0,
    "float": lambda x=0.0: float(x) if x not in (None, "") else 0.0,
    "bool": bool,
    "lower": lambda s="": str(s).lower(),
    "upper": lambda s="": str(s).upper(),
    "trim": lambda s="": str(s).strip(),
    "contains": lambda container, item: (item in container) if container is not None else False,
    "startsWith": lambda s, prefix: str(s).startswith(str(prefix)),
    "endsWith": lambda s, suffix: str(s).endswith(str(suffix)),
    "coalesce": lambda *vals: next((v for v in vals if v not in (None, "")), None),
    "min": min,
    "max": max,
    "abs": abs,
    "round": round,
}


def lookup_path(env: dict[str, Any], raw_path: str) -> Any:
    """Resolve dot/bracket path such as `$loop.item.url` or `extract_items.0.title`."""
    path = raw_path.strip()
    if not path:
        return None

    if path in env:
        return env[path]

    # Normalize bracket indexing `a[0].b` -> `a.0.b`
    normalized = re.sub(r"\[(\d+)\]", r".\1", path)
    parts = [p for p in normalized.split(".") if p != ""]
    if not parts:
        return None

    cur: Any = env
    for idx, part in enumerate(parts):
        if idx == 0 and part in env:
            cur = env[part]
            continue
        if isinstance(cur, dict):
            if part in cur:
                cur = cur[part]
            else:
                return None
        elif isinstance(cur, list) and part.lstrip("-").isdigit():
            i = int(part)
            if -len(cur) <= i < len(cur):
                cur = cur[i]
            else:
                return None
        elif hasattr(cur, part) and not part.startswith("_"):
            cur = getattr(cur, part)
        else:
            return None
    return cur


def _normalize_expression_syntax(expr: str) -> tuple[str, dict[str, str]]:
    """Normalize cross-language conveniences (`$input`, `&&`, `||`, `true`, `false`, `null`)."""
    placeholder_map: dict[str, str] = {}

    def _replace_dollar(match: re.Match[str]) -> str:
        ident = match.group(1)
        alias = f"__dlr_{ident}"
        placeholder_map[alias] = f"${ident}"
        return alias

    s = re.sub(r"\$([a-zA-Z_][a-zA-Z0-9_]*)", _replace_dollar, expr.strip())
    s = re.sub(r"&&", " and ", s)
    s = re.sub(r"\|\|", " or ", s)
    s = re.sub(r"(?<![=!<>])!(?!=)", " not ", s)
    s = re.sub(r"\btrue\b", "True", s)
    s = re.sub(r"\bfalse\b", "False", s)
    s = re.sub(r"\bnull\b", "None", s)
    return s, placeholder_map


class _SafeAstEvaluator(ast.NodeVisitor):
    def __init__(self, env: dict[str, Any]) -> None:
        self.env = env

    def visit_Expression(self, node: ast.Expression) -> Any:
        return self.visit(node.body)

    def visit_Constant(self, node: ast.Constant) -> Any:
        return node.value

    def visit_Name(self, node: ast.Name) -> Any:
        if node.id in ("True", "False", "None"):
            return {"True": True, "False": False, "None": None}[node.id]
        if node.id in self.env:
            return self.env[node.id]
        return None

    def visit_Attribute(self, node: ast.Attribute) -> Any:
        if node.attr.startswith("_"):
            raise ValueError(f"Private attribute access '{node.attr}' is forbidden.")
        base = self.visit(node.value)
        if base is None:
            return None
        if isinstance(base, dict):
            if node.attr == "length" and "length" not in base:
                return len(base)
            return base.get(node.attr)
        if isinstance(base, (list, str)) and node.attr == "length":
            return len(base)
        return getattr(base, node.attr, None)

    def visit_Subscript(self, node: ast.Subscript) -> Any:
        base = self.visit(node.value)
        if base is None:
            return None
        if isinstance(node.slice, ast.Slice):
            lower = self.visit(node.slice.lower) if node.slice.lower else None
            upper = self.visit(node.slice.upper) if node.slice.upper else None
            step = self.visit(node.slice.step) if node.slice.step else None
            return base[lower:upper:step]
        idx = self.visit(node.slice)
        if isinstance(base, dict):
            return base.get(idx)
        if isinstance(base, (list, tuple, str)) and isinstance(idx, int):
            return base[idx] if -len(base) <= idx < len(base) else None
        return None

    def visit_List(self, node: ast.List) -> list[Any]:
        return [self.visit(el) for el in node.elts]

    def visit_Dict(self, node: ast.Dict) -> dict[Any, Any]:
        return {
            self.visit(k) if k is not None else None: self.visit(v)
            for k, v in zip(node.keys, node.values, strict=False)
        }

    def visit_UnaryOp(self, node: ast.UnaryOp) -> Any:
        val = self.visit(node.operand)
        if isinstance(node.op, ast.Not):
            return not bool(val)
        if isinstance(node.op, ast.USub):
            return -val
        if isinstance(node.op, ast.UAdd):
            return +val
        raise ValueError(f"Unsupported unary operator: {type(node.op).__name__}")

    def visit_BinOp(self, node: ast.BinOp) -> Any:
        left = self.visit(node.left)
        right = self.visit(node.right)
        fn = _SAFE_BIN_OPS.get(type(node.op))
        if not fn:
            raise ValueError(f"Unsupported binary operator: {type(node.op).__name__}")
        return fn(left, right)

    def visit_BoolOp(self, node: ast.BoolOp) -> Any:
        if isinstance(node.op, ast.And):
            result: Any = True
            for val_node in node.values:
                result = self.visit(val_node)
                if not result:
                    return result
            return result
        if isinstance(node.op, ast.Or):
            result = False
            for val_node in node.values:
                result = self.visit(val_node)
                if result:
                    return result
            return result
        raise ValueError(f"Unsupported boolean operator: {type(node.op).__name__}")

    def visit_Compare(self, node: ast.Compare) -> bool:
        left = self.visit(node.left)
        for op, comp in zip(node.ops, node.comparators, strict=False):
            right = self.visit(comp)
            fn = _SAFE_CMP_OPS.get(type(op))
            if not fn:
                raise ValueError(f"Unsupported comparison operator: {type(op).__name__}")
            if not fn(left, right):
                return False
            left = right
        return True

    def visit_IfExp(self, node: ast.IfExp) -> Any:
        return self.visit(node.body) if self.visit(node.test) else self.visit(node.orelse)

    def visit_Call(self, node: ast.Call) -> Any:
        if isinstance(node.func, ast.Name):
            fn = _SAFE_FUNCTIONS.get(node.func.id)
            if not fn:
                raise ValueError(f"Function '{node.func.id}' is not allowed in safe expressions.")
            args = [self.visit(a) for a in node.args]
            return fn(*args)
        raise ValueError("Method calls are not allowed directly; use built-in functions or JMESPath.")

    def generic_visit(self, node: ast.AST) -> Any:
        raise ValueError(f"Unsupported syntax in safe expression: {type(node).__name__}")


def evaluate_safe_expression(expr: str, scope: ExecutionScope) -> Any:
    raw = expr.strip()
    if not raw:
        return None

    env = scope.to_eval_dict()

    # Fast path for simple path lookup
    direct = lookup_path(env, raw)
    if direct is not None:
        return direct

    # First try safe AST evaluation (handles comparisons, arithmetic, `$input.x + 1`, `length(a) > 0`)
    norm_expr, alias_map = _normalize_expression_syntax(raw)
    eval_env = dict(env)
    for alias, orig in alias_map.items():
        if orig in env:
            eval_env[alias] = env[orig]

    try:
        tree = ast.parse(norm_expr, mode="eval")
        return _SafeAstEvaluator(eval_env).visit(tree)
    except SyntaxError:
        # Fallback to JMESPath projection (e.g. `items[?score > \`10\`].title`)
        clean_jmes = raw.lstrip("$") if raw.startswith(("$input.", "$state.")) else raw
        return jmespath.search(clean_jmes, env)


def _interpolate_string(text: str, scope: ExecutionScope) -> Any:
    matches = list(_TOKEN_RE.finditer(text))
    if not matches:
        return text

    # Exact single-token string like `"{{ extract_items }}"` preserves native Python type!
    if len(matches) == 1 and matches[0].start() == 0 and matches[0].end() == len(text.strip()):
        stripped_matches = list(_TOKEN_RE.finditer(text.strip()))
        if len(stripped_matches) == 1 and stripped_matches[0].span() == (0, len(text.strip())):
            inner = stripped_matches[0].group(1) or stripped_matches[0].group(2) or ""
            return evaluate_safe_expression(inner, scope)

    def _replace(m: re.Match[str]) -> str:
        inner = m.group(1) or m.group(2) or ""
        val = evaluate_safe_expression(inner, scope)
        if val is None:
            return ""
        return str(val)

    return _TOKEN_RE.sub(_replace, text)


def resolve_value(binding: Any, scope: ExecutionScope) -> Any:
    """Resolve any ValueBinding (`ref`, `expr`, `template`, string interpolation, or nested container)."""
    if binding is None or isinstance(binding, (int, float, bool)):
        return binding

    if isinstance(binding, str):
        return _interpolate_string(binding, scope)

    if isinstance(binding, dict):
        kind = binding.get("$kind")
        if kind == "ref":
            path = str(binding.get("path") or "").strip()
            if not path:
                return None
            return lookup_path(scope.to_eval_dict(), path)
        if kind == "expr":
            expr = str(binding.get("expr") or "").strip()
            return evaluate_safe_expression(expr, scope)
        if kind == "template":
            tpl = str(binding.get("template") or "")
            return str(_interpolate_string(tpl, scope) or "")
        if kind == "literal":
            return binding.get("value")
        return {k: resolve_value(v, scope) for k, v in binding.items()}

    if isinstance(binding, list):
        return [resolve_value(item, scope) for item in binding]

    return binding


def _expression_roots(expression: str) -> Iterator[str]:
    # Numeric dot indexes are valid paths but are not Python expressions.
    direct = re.fullmatch(r"(\$?\w+)(?:\.\w+|\[\d+\])*", expression.strip())
    if direct:
        yield direct[1]
        return
    normalized, aliases = _normalize_expression_syntax(expression)
    try:
        tree = ast.parse(normalized, mode="eval")
    except SyntaxError:
        return  # JMESPath has its own local evaluation contexts.
    call_targets = {item.func for item in ast.walk(tree) if isinstance(item, ast.Call)}
    for item in ast.walk(tree):
        if isinstance(item, ast.Name) and item not in call_targets:
            yield aliases.get(item.id, item.id)


def iter_binding_references(binding: Any, field: str) -> Iterator[tuple[str, str, str]]:
    """Yield (config field, binding text, variable root) for statically known references."""
    if isinstance(binding, dict):
        kind = binding.get("$kind")
        if kind == "ref":
            path = str(binding.get("path") or "").strip()
            if path:
                yield field, path, re.split(r"\.|\[\d+\]", path, maxsplit=1)[0]
        elif kind == "expr":
            expression = str(binding.get("expr") or "")
            for root in _expression_roots(expression):
                yield field, expression, root
        elif kind == "template":
            yield from iter_binding_references(str(binding.get("template") or ""), field)
        elif kind != "literal":
            for key, value in binding.items():
                yield from iter_binding_references(value, f"{field}.{key}")
    elif isinstance(binding, list):
        for index, value in enumerate(binding):
            yield from iter_binding_references(value, f"{field}[{index}]")
    elif isinstance(binding, str):
        for match in _TOKEN_RE.finditer(binding):
            expression = match[1] or match[2]
            for root in _expression_roots(expression):
                yield field, expression, root


def resolve_kv_pairs(raw_kv: Any, scope: ExecutionScope) -> dict[str, Any]:
    if isinstance(raw_kv, dict):
        return {str(k): resolve_value(v, scope) for k, v in raw_kv.items() if k}
    if isinstance(raw_kv, list):
        out: dict[str, Any] = {}
        for row in raw_kv:
            if isinstance(row, dict) and row.get("key"):
                out[str(row["key"])] = resolve_value(row.get("value", ""), scope)
        return out
    return {}
