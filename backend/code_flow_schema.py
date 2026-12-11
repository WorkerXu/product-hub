"""Validation, normalization, and static analysis helpers for Code Flows and Shared Modules."""

from __future__ import annotations

import ast
import keyword
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


VALID_MODULE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
VALID_SECRET_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.-]{0,63}$")


def validate_shared_module_name(name: str) -> str:
    clean = str(name or "").strip()
    if not VALID_MODULE_NAME_RE.fullmatch(clean):
        raise ValueError(
            f"共享模块名 '{clean}' 无效：仅允许小写字母开头，由小写字母、数字和下划线组成（最多 64 字符）。"
        )
    if keyword.iskeyword(clean):
        raise ValueError(f"共享模块名 '{clean}' 不能使用 Python 保留关键字。")
    return clean


def validate_secret_profile_name(name: str) -> str:
    clean = str(name or "").strip()
    if not VALID_SECRET_NAME_RE.fullmatch(clean):
        raise ValueError(
            f"凭据配置名 '{clean}' 无效：仅允许字母开头，由字母、数字、下划线、点或短横线组成（最多 64 字符）。"
        )
    return clean


def validate_python_syntax(
    code: str,
    *,
    filename: str = "<code_flow>",
    require_run_fn: bool = False,
) -> ast.Module:
    src = str(code or "")
    if not src.strip():
        raise ValueError("Python 代码不能为空。")
    try:
        tree = ast.parse(src, filename=filename)
    except SyntaxError as exc:
        line_info = f"第 {exc.lineno} 行" if exc.lineno else ""
        msg = exc.msg or str(exc)
        raise ValueError(f"Python 语法错误（{line_info}）：{msg}") from exc

    if require_run_fn:
        has_run = any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "run"
            for node in tree.body
        )
        if not has_run:
            raise ValueError("Code Flow 入口代码必须定义顶层 `def run(ctx):`（或 `async def run(ctx):`）函数。")
    return tree


class CodeFlowInputSchema(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = Field(min_length=1, max_length=100)
    type: Literal["string", "number", "boolean", "object", "array", "url", "any"] = "string"
    label: str = ""
    description: str = ""
    default: Any = None
    required: bool = False
    secret: bool = False
    options: list[Any] | None = None


class CodeFlowOutputSchema(BaseModel):
    model_config = ConfigDict(extra="allow")

    datasetName: str = Field(min_length=1, max_length=180)
    businessKeyField: str = "record_key"
    label: str = ""


class CodeFlowWorkflow(BaseModel):
    model_config = ConfigDict(extra="allow")

    kind: Literal["code_flow"] = "code_flow"
    version: str = "1.0"
    id: str = ""
    name: str = ""
    description: str = ""
    entryCode: str
    inputs: list[CodeFlowInputSchema] = Field(default_factory=list)
    outputs: list[CodeFlowOutputSchema] = Field(default_factory=list)
    requiredSecrets: list[str] = Field(default_factory=list)
    sharedModules: list[str] = Field(default_factory=list)
    dependsOn: list[str] = Field(default_factory=list)
    autoTriggerOnUpstream: bool = False
    timeoutSeconds: int = Field(default=1800, ge=1, le=86400)
    browserMode: Literal["none", "managed"] = "none"
    browserCdpEnabled: bool = False

    @model_validator(mode="after")
    def _validate_browser_cdp(self) -> CodeFlowWorkflow:
        if self.browserCdpEnabled and self.browserMode == "none":
            raise ValueError(
                "仅在托管浏览器模式（browserMode='managed'）下支持启用原生 Playwright CDP 逃生舱（browserCdpEnabled=true）。"
            )
        return self


def is_code_flow_workflow(workflow: Any) -> bool:
    return isinstance(workflow, dict) and str(workflow.get("kind") or "").strip() == "code_flow"


def is_managed_browser_code_flow(workflow: Any) -> bool:
    return is_code_flow_workflow(workflow) and str(workflow.get("browserMode") or "none").strip() == "managed"


def validate_no_secret_input_defaults(workflow: dict[str, Any]) -> None:
    """Reject non-empty plaintext `default` values on `secret: true` Code Flow inputs."""
    if not isinstance(workflow, dict):
        return
    inputs = workflow.get("inputs")
    if not isinstance(inputs, list):
        return
    for item in inputs:
        if not isinstance(item, dict):
            continue
        if not bool(item.get("secret")):
            continue
        default_val = item.get("default")
        if default_val is not None and default_val != "":
            name = str(item.get("name") or "").strip() or "未命名参数"
            raise ValueError(
                f"敏感参数 '{name}'（secret=true）不支持设置明文默认值，请清空默认值并改用加密凭据配置（Secret Profiles）。"
            )


def normalize_code_flow_workflow(raw: dict[str, Any], *, validate_syntax: bool = True) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Code Flow workflow 必须是 JSON 对象。")
    validate_no_secret_input_defaults(raw)
    model = CodeFlowWorkflow.model_validate(raw)
    if validate_syntax:
        validate_python_syntax(model.entryCode, filename=f"{model.id or 'code_flow'}.py", require_run_fn=True)
    clean_modules: list[str] = []
    for mod in model.sharedModules:
        clean_mod = validate_shared_module_name(mod)
        if clean_mod not in clean_modules:
            clean_modules.append(clean_mod)
    clean_secrets: list[str] = []
    for sec in model.requiredSecrets:
        s = str(sec or "").strip()
        if s and s not in clean_secrets:
            clean_secrets.append(s)
    clean_deps: list[str] = []
    for dep in model.dependsOn:
        d = str(dep or "").strip()
        if d and d not in clean_deps:
            clean_deps.append(d)

    dumped = model.model_dump(mode="json")
    for inp in dumped.get("inputs") or []:
        if isinstance(inp, dict) and bool(inp.get("secret")) and inp.get("default") == "":
            inp["default"] = None
    dumped["kind"] = "code_flow"
    dumped["browserMode"] = model.browserMode
    dumped["browserCdpEnabled"] = bool(model.browserCdpEnabled)
    dumped["sharedModules"] = clean_modules
    dumped["requiredSecrets"] = clean_secrets
    dumped["dependsOn"] = clean_deps
    if not dumped.get("id"):
        dumped.pop("id", None)
    if not dumped.get("name"):
        dumped.pop("name", None)
    return dumped


def validate_code_flow_inputs(
    workflow: dict[str, Any],
    supplied_inputs: dict[str, Any] | None,
) -> dict[str, Any]:
    """Merge defaults and validate runtime inputs against a Code Flow's input schema."""
    raw_inputs = dict(supplied_inputs or {})
    resolved: dict[str, Any] = dict(raw_inputs)
    schemas = workflow.get("inputs") or []
    for item in schemas:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        ftype = str(item.get("type") or "string")
        required = bool(item.get("required"))
        default = item.get("default")
        options = item.get("options")

        if name not in resolved or resolved[name] is None:
            val = default
        else:
            val = resolved[name]

        if required and (val is None or (isinstance(val, str) and not val.strip())):
            raise ValueError(f"缺少必填输入参数 '{name}'。")

        if val is not None and val != "":
            if ftype == "number":
                if isinstance(val, bool):
                    raise ValueError(f"输入参数 '{name}' 必须为数字。")
                if isinstance(val, str):
                    try:
                        val = float(val) if "." in val else int(val)
                    except ValueError as exc:
                        raise ValueError(f"输入参数 '{name}' 必须为数字。") from exc
                elif not isinstance(val, (int, float)):
                    raise ValueError(f"输入参数 '{name}' 必须为数字。")
            elif ftype == "boolean":
                if isinstance(val, str):
                    lowered = val.strip().lower()
                    if lowered in ("true", "1", "yes", "on"):
                        val = True
                    elif lowered in ("false", "0", "no", "off"):
                        val = False
                    else:
                        raise ValueError(f"输入参数 '{name}' 必须为布尔值。")
                elif not isinstance(val, bool):
                    raise ValueError(f"输入参数 '{name}' 必须为布尔值。")
            elif ftype == "array" and not isinstance(val, list):
                raise ValueError(f"输入参数 '{name}' 必须为数组。")
            elif ftype == "object" and not isinstance(val, dict):
                raise ValueError(f"输入参数 '{name}' 必须为对象。")
            elif ftype in ("string", "url") and not isinstance(val, str):
                val = str(val)

            if isinstance(options, list) and options and val not in options:
                raise ValueError(f"输入参数 '{name}' 的值 {val!r} 不在允许范围 {options} 内。")

        resolved[name] = val
    return resolved


def detect_shared_module_references(workflow: dict[str, Any]) -> set[str]:
    """Return all shared module names referenced either declaratively or via imports in entryCode."""
    refs: set[str] = set()
    if not isinstance(workflow, dict):
        return refs
    for mod in workflow.get("sharedModules") or ():
        clean = str(mod or "").strip()
        if clean:
            refs.add(clean)
    code = str(workflow.get("entryCode") or "")
    if not code.strip():
        return refs
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return refs
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = str(alias.name or "")
                if name.startswith("shared."):
                    parts = name.split(".")
                    if len(parts) >= 2 and parts[1]:
                        refs.add(parts[1])
        elif isinstance(node, ast.ImportFrom):
            mod = str(node.module or "")
            if mod == "shared":
                for alias in node.names:
                    if alias.name and alias.name != "*":
                        refs.add(str(alias.name))
            elif mod.startswith("shared."):
                parts = mod.split(".")
                if len(parts) >= 2 and parts[1]:
                    refs.add(parts[1])
    return refs
