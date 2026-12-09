"""Runtime executors & connectivity probes for `.gfn` v2 custom nodes (`http_template`, `python_handler`)."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import inspect
import json
import time
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
import jmespath

from geefox_actuator.browser.session import ArtifactStore, BrowserSession
from geefox_actuator.engine.nodes.data_nodes import _load_artifact_or_file
from geefox_actuator.engine.resolver import resolve_kv_pairs, resolve_value
from geefox_actuator.engine.scope import ExecutionScope
from geefox_actuator.models.ir import FieldSchema, GFlowNode
from geefox_actuator.node_packages import (
    CustomNodeDefV2,
    InstalledCustomNode,
    NodeBundleV2,
    ParameterV2,
    validate_output,
    validate_value,
)


def _interpolate_nested(val: Any, scope: ExecutionScope) -> Any:
    if isinstance(val, str):
        return resolve_value(val, scope)
    if isinstance(val, list):
        return [_interpolate_nested(item, scope) for item in val]
    if isinstance(val, dict):
        if val.get("$kind") in ("ref", "expr", "template", "literal"):
            return resolve_value(val, scope)
        return {k: _interpolate_nested(v, scope) for k, v in val.items()}
    return val


def resolve_custom_inputs(
    params: list[ParameterV2],
    node_config: dict[str, Any],
    scope: ExecutionScope,
) -> dict[str, Any]:
    resolved: dict[str, Any] = {}
    for param in params:
        if param.key in node_config:
            raw = node_config[param.key]
            if param.kind == "kv" and isinstance(raw, list):
                val: Any = resolve_kv_pairs(raw, scope)
            else:
                val = resolve_value(raw, scope)
                if param.kind == "json" and isinstance(val, str) and val.strip():
                    try:
                        val = json.loads(val)
                    except ValueError as exc:
                        raise ValueError(f"参数「{param.label}」需要合法 JSON：{exc}") from exc
        else:
            val = deepcopy(param.default)
        validate_value(val, param.kind, param.label, param.required)
        resolved[param.key] = val
    return resolved


def resolve_custom_profile(
    entry: InstalledCustomNode,
    node_config: dict[str, Any],
    scope: ExecutionScope,
    node_manager: Any,
    config_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if config_override is not None:
        return deepcopy(config_override)
    schema = entry.config_schema_obj()
    if schema is None or not schema.fields:
        return {}
    target_id = entry.bundle.manifest.id if entry.bundle.manifest.packageConfigSchema else entry.node_def.id
    defaults = {f.key: deepcopy(f.default) for f in schema.fields if f.default is not None}
    if node_manager is None:
        return defaults
    profile_id = str(resolve_value(node_config.get("profileId", ""), scope) or "").strip()
    requires_cfg = any(f.required for f in schema.fields)
    if requires_cfg or profile_id:
        resolved = node_manager.resolve_profile(target_id, profile_id)["values"]
        return {**defaults, **resolved}
    if node_manager.list_masked_profiles(target_id):
        try:
            resolved = node_manager.resolve_profile(target_id, "")["values"]
            return {**defaults, **resolved}
        except ValueError:
            return defaults
    return defaults


def _apply_profile_defaults(headers: dict[str, str], profile_vals: dict[str, Any]) -> None:
    default_headers = profile_vals.get("defaultHeaders")
    if isinstance(default_headers, list):
        for pair in default_headers:
            if isinstance(pair, dict) and pair.get("key"):
                headers.setdefault(str(pair["key"]).strip(), str(pair.get("value", "")))
    elif isinstance(default_headers, dict):
        for k, v in default_headers.items():
            if k:
                headers.setdefault(str(k).strip(), str(v))


async def exec_http_template_node(
    node: GFlowNode,
    entry: InstalledCustomNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    node_manager: Any = None,
    config_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tpl = entry.node_def.httpTemplate
    if tpl is None:
        raise ValueError(f"节点「{entry.node_def.label}」缺少 HTTP 模板配置。")

    inputs = resolve_custom_inputs(entry.node_def.params, node.config, scope)
    profile_vals = resolve_custom_profile(entry, node.config, scope, node_manager, config_override)
    tpl_scope = ExecutionScope(
        inputs=inputs,
        local_bindings={"$config": profile_vals, "config": profile_vals, "input": inputs},
    )

    raw_url = str(resolve_value(tpl.url, tpl_scope) or "").strip()
    if not raw_url:
        raise ValueError(f"节点「{entry.node_def.label}」解析后的请求 URL 为空。")
    base_url = str(profile_vals.get("baseUrl") or "").strip()
    if raw_url.startswith(("/", "./", "../", "?")):
        if not base_url:
            raise ValueError(f"填写了相对路径「{raw_url}」，但配置中未提供 baseUrl。")
        target_url = urljoin(base_url.rstrip("/") + "/", raw_url.lstrip("/"))
    else:
        target_url = raw_url if raw_url.startswith(("http://", "https://")) else f"https://{raw_url}"

    parsed = urlsplit(target_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"无效的 HTTP URL：{target_url}")

    query_params = [
        (str(resolve_value(item.key, tpl_scope) or "").strip(), str(resolve_value(item.value, tpl_scope) or ""))
        for item in tpl.query
    ]
    query_params = [(k, v) for k, v in query_params if k]

    headers: dict[str, str] = {}
    _apply_profile_defaults(headers, profile_vals)
    for item in tpl.headers:
        k = str(resolve_value(item.key, tpl_scope) or "").strip()
        if k:
            headers[k] = str(resolve_value(item.value, tpl_scope) or "")

    auth_tuple: tuple[str, str] | None = None
    if tpl.auth.type == "bearer":
        token = str(resolve_value(tpl.auth.tokenExpr, tpl_scope) or "").strip()
        if token:
            headers.setdefault("Authorization", f"Bearer {token}")
    elif tpl.auth.type == "header":
        token = str(resolve_value(tpl.auth.tokenExpr, tpl_scope) or "").strip()
        hname = str(resolve_value(tpl.auth.headerName, tpl_scope) or "X-API-Key").strip()
        if token and hname:
            headers.setdefault(hname, token)
    elif tpl.auth.type == "basic":
        uname = str(resolve_value(tpl.auth.usernameExpr, tpl_scope) or "")
        pwd = str(resolve_value(tpl.auth.passwordExpr, tpl_scope) or "")
        if uname:
            auth_tuple = (uname, pwd)

    if tpl.inheritBrowserSession and session.is_started and session.context is not None:
        cookies = await session.context.cookies([target_url])
        if cookies and not any(k.lower() == "cookie" for k in headers):
            headers["Cookie"] = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
        if not any(k.lower() == "user-agent" for k in headers):
            try:
                ua = await session.current_page.evaluate("() => navigator.userAgent")
                if ua:
                    headers["User-Agent"] = str(ua)
            except Exception:
                pass

    req_kwargs: dict[str, Any] = {"params": query_params, "headers": headers}
    if auth_tuple:
        req_kwargs["auth"] = auth_tuple
    method = tpl.method.upper()
    if method not in ("GET", "HEAD", "OPTIONS"):
        if tpl.bodyMode == "json" and tpl.bodyJson is not None:
            resolved_body = _interpolate_nested(tpl.bodyJson, tpl_scope)
            if isinstance(resolved_body, str) and resolved_body.strip():
                req_kwargs["json"] = json.loads(resolved_body)
            else:
                req_kwargs["json"] = resolved_body
        elif tpl.bodyMode == "form":
            req_kwargs["data"] = {
                str(resolve_value(item.key, tpl_scope) or "").strip(): str(resolve_value(item.value, tpl_scope) or "")
                for item in tpl.bodyForm
                if str(resolve_value(item.key, tpl_scope) or "").strip()
            }
        elif tpl.bodyMode == "text":
            req_kwargs["content"] = str(resolve_value(tpl.bodyText, tpl_scope) or "").encode("utf-8")
        elif tpl.bodyMode == "multipart":
            form_data: dict[str, str] = {}
            files_arg: list[tuple[str, tuple[str, bytes, str]]] = []
            for mf in tpl.multipartFields:
                fkey = str(resolve_value(mf.key, tpl_scope) or "").strip()
                if not fkey:
                    continue
                fval = str(resolve_value(mf.value, tpl_scope) or "")
                if mf.kind == "artifact":
                    fname, fbytes, fmime = _load_artifact_or_file(fval, session.artifacts)
                    files_arg.append((fkey, (fname, fbytes, fmime)))
                else:
                    form_data[fkey] = fval
            if form_data:
                req_kwargs["data"] = form_data
            if files_arg:
                req_kwargs["files"] = files_arg

    async with httpx.AsyncClient(timeout=tpl.timeoutSeconds, follow_redirects=True, trust_env=False) as client:
        resp = await client.request(method, target_url, **req_kwargs)

    if resp.status_code >= 400:
        raise ValueError(f"自定义 HTTP 节点请求失败（HTTP {resp.status_code}）：{resp.text[:300]}")

    text_val = resp.text
    json_val: Any = None
    if tpl.responseFormat == "json":
        try:
            json_val = resp.json()
        except ValueError as exc:
            raise ValueError(f"接口未返回有效 JSON：{text_val[:200]}") from exc

    resp_env = {
        "status": resp.status_code,
        "headers": dict(resp.headers),
        "text": text_val,
        "json": json_val,
    }
    if not tpl.outputMappings:
        return {
            "status": resp.status_code,
            "data": json_val if tpl.responseFormat == "json" else text_val,
            "text": text_val,
        }

    result: dict[str, Any] = {}
    for mapping in tpl.outputMappings:
        expr = mapping.expression.strip()
        if not expr:
            val: Any = json_val if tpl.responseFormat == "json" else text_val
        elif expr == "$response":
            val = resp_env
        elif expr.startswith("$response."):
            val = jmespath.search(expr[len("$response."):], resp_env)
        else:
            target_obj = json_val if (tpl.responseFormat == "json" and json_val is not None) else resp_env
            val = jmespath.search(expr, target_obj)
        validate_output(
            val,
            FieldSchema(name=mapping.name, type=mapping.type, required=mapping.required, description=mapping.description),
            mapping.name,
        )
        result[mapping.name] = val
    return result


class _ArtifactFacade:
    """Scoped filesystem/artifact accessor exposed to python_handler nodes."""

    def __init__(self, store: ArtifactStore) -> None:
        self._store = store

    def read_bytes(self, ref: str) -> bytes:
        _, data, _ = _load_artifact_or_file(ref, self._store)
        return data

    def save_bytes(self, data: bytes, filename: str, mime_type: str | None = None) -> dict[str, Any]:
        return self._store.save_bytes(data, filename, mime_type=mime_type)


class CustomNodeContext:
    """Permission-checked execution context injected into `python_handler` functions."""

    def __init__(
        self,
        *,
        inputs: dict[str, Any],
        config: dict[str, Any],
        permissions: set[str],
        session: BrowserSession,
        requires_page: bool,
    ) -> None:
        self.inputs = inputs
        self.config = config
        self.permissions = permissions
        self._session = session
        self._requires_page = requires_page
        self.logs: list[str] = []
        self._http_client: httpx.AsyncClient | None = None
        self._artifact_facade = _ArtifactFacade(session.artifacts)

    def log(self, message: Any) -> None:
        if len(self.logs) < 100:
            self.logs.append(str(message)[:1000])

    @property
    def http(self) -> httpx.AsyncClient:
        if "network" not in self.permissions:
            raise PermissionError("该自定义节点未声明 `network` 权限，禁止调用 ctx.http。")
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=30.0, follow_redirects=True, trust_env=False)
        return self._http_client

    @property
    def artifacts(self) -> _ArtifactFacade:
        if "filesystem" not in self.permissions:
            raise PermissionError("该自定义节点未声明 `filesystem` 权限，禁止读写 ctx.artifacts。")
        return self._artifact_facade

    @property
    def page(self) -> Any:
        if "browser" not in self.permissions or not self._requires_page:
            raise PermissionError("该自定义节点未声明 `browser` 权限或未勾选页面依赖，禁止访问 ctx.page。")
        return self._session.current_page

    async def aclose(self) -> None:
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None


async def exec_python_handler_node(
    node: GFlowNode,
    entry: InstalledCustomNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    node_manager: Any = None,
    config_override: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    py_spec = entry.node_def.pythonHandler
    if py_spec is None:
        raise ValueError(f"节点「{entry.node_def.label}」缺少 Python 处理代码。")

    inputs = resolve_custom_inputs(entry.node_def.params, node.config, scope)
    profile_vals = resolve_custom_profile(entry, node.config, scope, node_manager, config_override)
    perms = set(entry.bundle.manifest.permissions)
    ctx = CustomNodeContext(
        inputs=inputs,
        config=profile_vals,
        permissions=perms,
        session=session,
        requires_page=entry.node_def.requiresPage,
    )

    namespace: dict[str, Any] = {"__name__": f"geefox_custom_{entry.node_def.slug}"}
    compiled = compile(py_spec.code, f"<custom:{entry.node_def.id}>", "exec")
    exec(compiled, namespace)
    fn = namespace.get(py_spec.entryFunction)
    if not callable(fn):
        raise ValueError(f"未在代码中找到可调用的入口函数 `{py_spec.entryFunction}(ctx)`。")

    timeout_sec = max(1.0, (node.policy.timeoutMs if node else 30000) / 1000)
    try:
        async with asyncio.timeout(timeout_sec):
            if inspect.iscoroutinefunction(fn):
                raw_out = await fn(ctx)
            else:
                res = await asyncio.to_thread(fn, ctx)
                raw_out = await res if inspect.isawaitable(res) else res
    finally:
        await ctx.aclose()

    if not isinstance(raw_out, dict):
        raise ValueError(f"自定义 Python 节点「{entry.node_def.label}」必须返回 dict 对象。")

    for out_schema in entry.node_def.outputs:
        validate_output(raw_out.get(out_schema.name), out_schema, out_schema.name)
    return raw_out, ctx.logs


async def probe_custom_config(
    bundle: NodeBundleV2,
    node_def: CustomNodeDefV2 | None,
    values: dict[str, Any],
) -> str:
    py_nodes = [node_def] if (node_def and node_def.pythonHandler) else [n for n in bundle.nodes if n.pythonHandler]
    for cand in py_nodes:
        if cand is None or cand.pythonHandler is None:
            continue
        ns: dict[str, Any] = {"__name__": f"geefox_custom_probe_{cand.slug}"}
        compiled = compile(cand.pythonHandler.code, f"<custom_probe:{cand.id}>", "exec")
        exec(compiled, ns)
        test_fn = ns.get(cand.pythonHandler.testFunction)
        if callable(test_fn):
            async with asyncio.timeout(10.0):
                if inspect.iscoroutinefunction(test_fn):
                    res = await test_fn(deepcopy(values))
                else:
                    res = await asyncio.to_thread(test_fn, deepcopy(values))
            return str(res or "自定义测试函数校验通过")

    schema = (node_def.configSchema if node_def and node_def.configSchema else bundle.manifest.packageConfigSchema)
    base_url = str(values.get("baseUrl") or values.get("endpointUrl") or "").strip()
    probe = schema.testProbe if schema else None
    if probe is not None or base_url:
        cfg_scope = ExecutionScope(local_bindings={"$config": values, "config": values})
        probe_path = str(resolve_value(probe.path, cfg_scope) or "").strip() if probe else ""
        if probe_path.startswith(("http://", "https://")):
            probe_url = probe_path
        elif base_url:
            probe_url = urljoin(base_url.rstrip("/") + "/", probe_path.lstrip("/")) if probe_path else base_url
        else:
            probe_url = ""
        if probe_url:
            parsed = urlsplit(probe_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError(f"连通性测试地址无效：{probe_url}")
            headers: dict[str, str] = {}
            _apply_profile_defaults(headers, values)
            if probe:
                for h in probe.headers:
                    hk = str(h.get("key") or "").strip()
                    if hk:
                        headers[hk] = str(resolve_value(h.get("value", ""), cfg_scope) or "")
            method = probe.method if probe else "HEAD"
            max_status = probe.expectedStatusMax if probe else 499
            t0 = time.perf_counter()
            async with httpx.AsyncClient(timeout=6.0, follow_redirects=True, trust_env=False) as client:
                resp = await client.request(method, probe_url, headers=headers)
            elapsed = round((time.perf_counter() - t0) * 1000, 1)
            if resp.status_code > max_status:
                raise ValueError(f"探针请求返回 HTTP {resp.status_code}（超过期望上限 {max_status}）")
            return f"服务可达（HTTP {resp.status_code} · {elapsed} ms）"

    return "配置字段校验通过"
