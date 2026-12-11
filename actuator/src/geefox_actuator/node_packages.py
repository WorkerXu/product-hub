"""Versioned local packages (`.gfn` v1 & v2) for callable GFlow nodes and suites."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import re
import zlib
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from typing import Any, Literal
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

import jmespath
from pydantic import BaseModel, ConfigDict, Field

from geefox_actuator.engine.resolver import iter_binding_references
from geefox_actuator.models.ir import FieldSchema, GFlowWorkflow, TypeDescriptor
from geefox_actuator.protocol import get_node_spec_map, load_node_specs

MAX_PACKAGE_BYTES = 4 * 1024 * 1024
NODE_ID = r"custom\.(?:[a-z][a-z0-9_]*\.)+[a-z][a-z0-9_]*"
VERSION = r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
TYPE = re.compile(rf"{NODE_ID}@{VERSION}")
KEY = r"^[a-zA-Z_][a-zA-Z_0-9]*$"
# These nodes depend on the enclosing task or execute code supplied by the author.
TASK_NODES = {"flow.start", "output.emit", "code.script"}
FILES = {"manifest.json", "node.json", "graph.gflow.json"}
ALLOWED_PERMISSIONS = ("network", "filesystem", "browser", "subprocess")
PermissionKind = Literal["network", "filesystem", "browser", "subprocess"]
ConfigFieldKind = Literal["string", "number", "boolean", "select", "secret", "kv", "json"]
PrimitiveType = Literal["string", "number", "boolean", "object", "array", "url", "any"]


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    formatVersion: Literal[1] = 1
    coreContract: Literal["1.0"] = "1.0"
    implementation: Literal["composite"] = "composite"
    id: str = Field(pattern=rf"^{NODE_ID}$", max_length=120)
    version: str = Field(pattern=rf"^{VERSION}$", max_length=32)
    dependencies: list[str] = Field(default_factory=list, max_length=128)
    dependencyDigests: dict[str, str] = Field(default_factory=dict)


class Parameter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(pattern=KEY, max_length=64)
    label: str = Field(min_length=1, max_length=100)
    kind: Literal["string", "number", "boolean", "locator", "json", "any"] = "any"
    required: bool = False
    default: Any = None


class ParameterV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(pattern=KEY, max_length=64)
    label: str = Field(min_length=1, max_length=100)
    kind: Literal["string", "number", "boolean", "locator", "json", "any", "select", "kv"] = "any"
    required: bool = False
    default: Any = None
    placeholder: str = Field(default="", max_length=240)
    options: list[dict[str, str]] = Field(default_factory=list, max_length=64)


class ConfigFieldDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(pattern=KEY, max_length=64)
    label: str = Field(min_length=1, max_length=100)
    kind: ConfigFieldKind = "string"
    required: bool = False
    default: Any = None
    placeholder: str = Field(default="", max_length=240)
    options: list[dict[str, str]] = Field(default_factory=list, max_length=64)
    showWhen: dict[str, list[str]] | None = None


class HttpTestProbe(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method: Literal["GET", "HEAD", "OPTIONS", "POST"] = "GET"
    path: str = Field(default="", max_length=500)
    headers: list[dict[str, str]] = Field(default_factory=list, max_length=32)
    expectedStatusMax: int = Field(default=399, ge=100, le=599)


class ConfigSchemaDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=1000)
    supportsProfiles: bool = True
    allowNodeOverride: bool = True
    testable: bool = False
    fields: list[ConfigFieldDef] = Field(default_factory=list, max_length=40)
    testProbe: HttpTestProbe | None = None


class HttpAuthSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["none", "bearer", "header", "basic"] = "none"
    tokenExpr: str = Field(default="", max_length=500)
    headerName: str = Field(default="X-API-Key", max_length=120)
    usernameExpr: str = Field(default="", max_length=500)
    passwordExpr: str = Field(default="", max_length=500)


class HttpKvItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=120)
    value: str = Field(default="", max_length=2000)


class HttpMultipartField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=120)
    value: str = Field(default="", max_length=2000)
    kind: Literal["text", "artifact"] = "text"


class HttpOutputMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=KEY, max_length=64)
    type: PrimitiveType = "any"
    expression: str = Field(default="", max_length=400)
    required: bool = False
    description: str = Field(default="", max_length=300)


class HttpTemplateSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    url: str = Field(min_length=1, max_length=2000)
    query: list[HttpKvItem] = Field(default_factory=list, max_length=40)
    headers: list[HttpKvItem] = Field(default_factory=list, max_length=40)
    auth: HttpAuthSpec = Field(default_factory=HttpAuthSpec)
    bodyMode: Literal["none", "json", "form", "text", "multipart"] = "none"
    bodyJson: Any = None
    bodyForm: list[HttpKvItem] = Field(default_factory=list, max_length=40)
    bodyText: str = Field(default="", max_length=50000)
    multipartFields: list[HttpMultipartField] = Field(default_factory=list, max_length=20)
    responseFormat: Literal["json", "text"] = "json"
    timeoutSeconds: float = Field(default=30.0, gt=0.0, le=300.0)
    inheritBrowserSession: bool = False
    outputMappings: list[HttpOutputMapping] = Field(default_factory=list, max_length=40)


class PythonHandlerSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=200000)
    entryFunction: str = Field(default="run", pattern=KEY, max_length=64)
    testFunction: str = Field(default="test_config", pattern=KEY, max_length=64)


class PublicOutput(FieldSchema):
    name: str = Field(pattern=KEY, max_length=64)
    path: str = Field(pattern=r"^\$?\w+(?:\.\w+|\[\d+\])*$", max_length=240)


class CompositeSpecV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entryId: str = Field(min_length=1, max_length=120)
    exitId: str = Field(min_length=1, max_length=120)
    graph: GFlowWorkflow
    outputs: list[PublicOutput] = Field(default_factory=list, max_length=100)


class CustomNodeDefV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=rf"^{NODE_ID}$", max_length=120)
    slug: str = Field(pattern=KEY, max_length=64)
    label: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=2000)
    category: str = "data"
    keywords: list[str] = Field(default_factory=list, max_length=30)
    requiresPage: bool = False
    implementation: Literal["http_template", "python_handler", "composite"]
    params: list[ParameterV2] = Field(default_factory=list, max_length=100)
    outputs: list[FieldSchema] = Field(default_factory=list, max_length=100)
    configSchema: ConfigSchemaDef | None = None
    httpTemplate: HttpTemplateSpec | None = None
    pythonHandler: PythonHandlerSpec | None = None
    composite: CompositeSpecV2 | None = None


class ManifestV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    formatVersion: Literal[2] = 2
    coreContract: Literal["1.0"] = "1.0"
    kind: Literal["single", "package"] = "single"
    id: str = Field(pattern=rf"^{NODE_ID}$", max_length=120)
    name: str = Field(min_length=1, max_length=100)
    version: str = Field(pattern=rf"^{VERSION}$", max_length=32)
    description: str = Field(default="", max_length=2000)
    author: str = Field(default="本地自定义", max_length=100)
    icon: str = Field(default="Package", max_length=64)
    themeColor: str = Field(default="#14b8a6", max_length=32)
    permissions: list[PermissionKind] = Field(default_factory=list, max_length=10)
    packageConfigSchema: ConfigSchemaDef | None = None
    dependencies: list[str] = Field(default_factory=list, max_length=128)
    dependencyDigests: dict[str, str] = Field(default_factory=dict)
    registryMeta: dict[str, Any] | None = None


class NodeBundleV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest: ManifestV2
    nodes: list[CustomNodeDefV2] = Field(min_length=1, max_length=50)

    @property
    def bundle_key(self) -> str:
        return f"{self.manifest.id}@{self.manifest.version}"

    @property
    def digest(self) -> str:
        content = json.dumps(self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, allow_nan=False)
        return hashlib.sha256(content.encode()).hexdigest()

    def encode(self) -> bytes:
        data = io.BytesIO()
        total = 0

        def _write(arcname: str, raw: bytes) -> None:
            nonlocal total
            total += len(raw)
            if total > MAX_PACKAGE_BYTES:
                raise ValueError("节点包解压内容超过大小限制。")
            archive.writestr(arcname, raw)

        with ZipFile(data, "w", ZIP_DEFLATED) as archive:
            manifest_bytes = json.dumps(
                self.manifest.model_dump(mode="json"), ensure_ascii=False, allow_nan=False, indent=2
            ).encode("utf-8")
            _write("manifest.json", manifest_bytes)
            for node_def in self.nodes:
                node_dict = node_def.model_dump(mode="json")
                if node_def.implementation == "composite" and node_def.composite is not None:
                    graph_bytes = json.dumps(
                        node_def.composite.graph.model_dump(mode="json"), ensure_ascii=False, allow_nan=False, indent=2
                    ).encode("utf-8")
                    _write(f"graphs/{node_def.slug}.gflow.json", graph_bytes)
                if node_def.implementation == "python_handler" and node_def.pythonHandler is not None:
                    handler_bytes = node_def.pythonHandler.code.encode("utf-8")
                    _write(f"handlers/{node_def.slug}.py", handler_bytes)
                node_bytes = json.dumps(node_dict, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
                _write(f"nodes/{node_def.slug}.json", node_bytes)
        encoded = data.getvalue()
        if len(encoded) > MAX_PACKAGE_BYTES:
            raise ValueError("节点包超过大小限制。")
        return encoded

    @classmethod
    def decode(cls, data: bytes) -> NodeBundleV2:
        if len(data) > MAX_PACKAGE_BYTES:
            raise ValueError("节点包超过大小限制。")
        try:
            with ZipFile(io.BytesIO(data)) as archive:
                infos = archive.infolist()
                if not infos or sum(item.file_size for item in infos) > MAX_PACKAGE_BYTES:
                    raise ValueError("节点包文件结构或大小无效。")
                names: dict[str, bytes] = {}
                for info in infos:
                    if info.is_dir():
                        continue
                    posix = PurePosixPath(info.filename)
                    if posix.is_absolute() or ".." in posix.parts:
                        raise ValueError("节点包包含非法路径。")
                    names[posix.as_posix()] = archive.read(info.filename)
                if "manifest.json" not in names:
                    raise ValueError("缺少 manifest.json。")
                manifest_raw = json.loads(names["manifest.json"].decode("utf-8"))
                node_files = sorted(k for k in names if k.startswith("nodes/") and k.endswith(".json"))
                if not node_files:
                    raise ValueError("节点包内未包含任何 nodes/*.json 定义。")
                nodes_raw: list[dict[str, Any]] = []
                for nf in node_files:
                    nd = json.loads(names[nf].decode("utf-8"))
                    slug = nd.get("slug") or PurePosixPath(nf).stem
                    handler_path = f"handlers/{slug}.py"
                    if nd.get("implementation") == "python_handler" and handler_path in names:
                        nd.setdefault("pythonHandler", {})["code"] = names[handler_path].decode("utf-8")
                    graph_path = f"graphs/{slug}.gflow.json"
                    if nd.get("implementation") == "composite" and graph_path in names:
                        nd.setdefault("composite", {})["graph"] = json.loads(names[graph_path].decode("utf-8"))
                    nodes_raw.append(nd)
                return cls.model_validate({"manifest": manifest_raw, "nodes": nodes_raw})
        except (BadZipFile, OSError, RuntimeError, NotImplementedError, RecursionError, zlib.error, UnicodeDecodeError) as exc:
            raise ValueError("无法读取此 .gfn v2 节点包。") from exc


class InstalledCustomNodeManifestAdapter:
    """Exposes dependency & identity fields compatible with v1 NodeRegistry.resolve."""

    def __init__(self, bundle: NodeBundleV2, node_def: CustomNodeDefV2) -> None:
        self.id = node_def.id
        self.bundle_id = bundle.manifest.id
        self.version = bundle.manifest.version
        self.formatVersion = 2
        self.implementation = node_def.implementation
        self.dependencies = list(bundle.manifest.dependencies)
        self.dependencyDigests = dict(bundle.manifest.dependencyDigests)
        self.permissions = list(bundle.manifest.permissions)


class InstalledCustomNode:
    """Adapter wrapping one node inside a NodeBundleV2 so kernel & registry work uniformly."""

    def __init__(self, bundle: NodeBundleV2, node_def: CustomNodeDefV2) -> None:
        self.bundle = bundle
        self.node_def = node_def
        self.manifest = InstalledCustomNodeManifestAdapter(bundle, node_def)
        self.implementation = node_def.implementation
        self.graph = node_def.composite.graph if node_def.composite else None

    @property
    def type(self) -> str:
        return f"{self.node_def.id}@{self.bundle.manifest.version}"

    @property
    def digest(self) -> str:
        return self.bundle.digest

    @property
    def node(self) -> Contract:
        comp = self.node_def.composite
        return Contract(
            label=self.node_def.label,
            description=self.node_def.description,
            category=self.node_def.category,
            keywords=self.node_def.keywords,
            requiresPage=self.node_def.requiresPage,
            params=[
                Parameter(
                    key=p.key,
                    label=p.label,
                    kind=(p.kind if p.kind in ("string", "number", "boolean", "locator", "json", "any") else "any"),
                    required=p.required,
                    default=p.default,
                )
                for p in self.node_def.params
            ],
            outputs=comp.outputs if comp else [],
            entryId=comp.entryId if comp else "",
            exitId=comp.exitId if comp else "",
        )

    def encode(self) -> bytes:
        return self.bundle.encode()

    def config_schema_obj(self) -> ConfigSchemaDef | None:
        return self.bundle.manifest.packageConfigSchema or self.node_def.configSchema

    def composite_payload(self) -> dict[str, Any]:
        return {
            "manifest": {"id": self.node_def.id, "version": self.bundle.manifest.version},
            "node": {
                "label": self.node_def.label,
                "description": self.node_def.description,
                "category": self.node_def.category,
                "requiresPage": self.node_def.requiresPage,
                "entryId": self.node_def.composite.entryId if self.node_def.composite else "",
                "exitId": self.node_def.composite.exitId if self.node_def.composite else "",
                "params": [p.model_dump(mode="json") for p in self.node_def.params],
                "outputs": [o.model_dump(mode="json") for o in (self.node_def.composite.outputs if self.node_def.composite else [])],
            },
            "graph": self.graph.model_dump(mode="json") if self.graph else None,
        }

    def spec(self, *, available: bool, preferred: bool) -> dict[str, Any]:
        schema = self.config_schema_obj()
        has_config = bool(schema and schema.fields)
        config_scope = "package" if self.bundle.manifest.packageConfigSchema else ("node" if self.node_def.configSchema else "none")
        config_target = (
            self.bundle.manifest.id if self.bundle.manifest.packageConfigSchema
            else (self.node_def.id if self.node_def.configSchema else None)
        )
        raw_params = [p.model_dump(mode="json") for p in self.node_def.params]
        if has_config and not any(p["key"] == "profileId" for p in raw_params):
            raw_params = [{
                "key": "profileId",
                "label": "连接配置方案",
                "kind": "profileSelect",
                "required": False,
                "default": "",
                "placeholder": "",
            }, *raw_params]

        if self.node_def.implementation == "http_template" and self.node_def.httpTemplate and self.node_def.httpTemplate.outputMappings:
            out_props = [
                {
                    "name": m.name,
                    "type": m.type,
                    "description": m.description,
                    "required": m.required,
                }
                for m in self.node_def.httpTemplate.outputMappings
            ]
        elif self.node_def.implementation == "composite" and self.node_def.composite:
            out_props = [o.model_dump(exclude={"path"}) for o in self.node_def.composite.outputs]
        else:
            out_props = [o.model_dump(mode="json") for o in self.node_def.outputs]

        return {
            "type": self.type,
            "packageId": self.node_def.id,
            "managerPackageId": self.bundle.manifest.id,
            "packageVersion": self.bundle.manifest.version,
            "digest": self.digest,
            "available": available,
            "preferred": preferred,
            "implementation": self.node_def.implementation,
            "formatVersion": 2,
            "permissions": list(self.bundle.manifest.permissions),
            "label": self.node_def.label,
            "description": self.node_def.description or self.bundle.manifest.description,
            "category": self.node_def.category,
            "keywords": list(self.node_def.keywords),
            "defaultSlug": self.node_def.slug,
            "hasInput": True,
            "outputHandles": [{"id": "out", "label": "完成"}],
            "params": raw_params,
            "defaultConfig": {p["key"]: p["default"] for p in raw_params if p.get("default") is not None},
            "outputSchema": {"type": "object", "properties": out_props},
            "requiresPage": self.node_def.requiresPage,
            "requiresConfig": bool(has_config and any(f.required for f in schema.fields)) if schema else False,
            "configScope": config_scope,
            "configTargetId": config_target,
            "dependencies": list(self.bundle.manifest.dependencies),
        }


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=2000)
    category: str = "data"
    keywords: list[str] = Field(default_factory=list, max_length=30)
    requiresPage: bool = False
    params: list[Parameter] = Field(default_factory=list, max_length=100)
    outputs: list[PublicOutput] = Field(default_factory=list, max_length=100)
    entryId: str
    exitId: str


class NodePackage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest: Manifest
    node: Contract
    graph: GFlowWorkflow

    @property
    def type(self) -> str:
        return f"{self.manifest.id}@{self.manifest.version}"

    @property
    def digest(self) -> str:
        content = json.dumps(self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, allow_nan=False)
        return hashlib.sha256(content.encode()).hexdigest()

    def spec(self, *, available: bool, preferred: bool) -> dict[str, Any]:
        return {
            "type": self.type, "packageId": self.manifest.id, "packageVersion": self.manifest.version,
            "digest": self.digest, "available": available, "preferred": preferred,
            "label": self.node.label, "description": self.node.description, "category": self.node.category,
            "keywords": self.node.keywords, "defaultSlug": self.manifest.id.rsplit(".", 1)[1],
            "hasInput": True, "outputHandles": [{"id": "out", "label": "完成"}],
            "params": [param.model_dump() for param in self.node.params],
            "defaultConfig": {param.key: param.default for param in self.node.params if param.default is not None},
            "outputSchema": {"type": "object", "properties": [
                output.model_dump(exclude={"path"}) for output in self.node.outputs
            ]},
            "requiresPage": self.node.requiresPage, "dependencies": self.manifest.dependencies,
        }

    def encode(self) -> bytes:
        data = io.BytesIO()
        size = 0
        with ZipFile(data, "w", ZIP_DEFLATED) as archive:
            for section, value in self.model_dump(mode="json").items():
                file = {"manifest": "manifest.json", "node": "node.json", "graph": "graph.gflow.json"}[section]
                content = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
                size += len(content)
                if size > MAX_PACKAGE_BYTES:
                    raise ValueError("节点包解压内容超过大小限制。")
                archive.writestr(file, content)
        encoded = data.getvalue()
        if len(encoded) > MAX_PACKAGE_BYTES:
            raise ValueError("节点包超过大小限制。")
        return encoded

    @classmethod
    def decode(cls, data: bytes) -> NodePackage:
        if len(data) > MAX_PACKAGE_BYTES:
            raise ValueError("节点包超过大小限制。")
        try:
            with ZipFile(io.BytesIO(data)) as archive:
                infos = archive.infolist()
                if (len(infos) != len(FILES) or {item.filename for item in infos} != FILES
                    or sum(item.file_size for item in infos) > MAX_PACKAGE_BYTES):
                    raise ValueError("节点包文件结构或大小无效。")
                return cls(manifest=json.loads(archive.read("manifest.json")),
                           node=json.loads(archive.read("node.json")), graph=json.loads(archive.read("graph.gflow.json")))
        except (BadZipFile, OSError, RuntimeError, NotImplementedError, RecursionError, zlib.error) as exc:
            raise ValueError("无法读取此 .gfn 节点包。") from exc


def validate_value(value: Any, kind: str, label: str, required: bool = False) -> None:
    if value is None:
        if required:
            raise ValueError(f"「{label}」缺少必填值。")
        return
    types = {
        "string": str,
        "url": str,
        "number": (int, float),
        "boolean": bool,
        "object": dict,
        "array": list,
        "locator": (str, dict),
        "kv": (list, dict),
    }
    if kind in types and (not isinstance(value, types[kind]) or kind == "number" and isinstance(value, bool)):
        raise ValueError(f"「{label}」需要 {kind} 类型。")


def validate_output(value: Any, schema: FieldSchema | TypeDescriptor, path: str) -> None:
    validate_value(value, schema.type, path, getattr(schema, "required", False))
    if schema.type == "object" and isinstance(value, dict):
        for field in schema.properties:
            validate_output(value.get(field.name), field, f"{path}.{field.name}")
    if schema.type == "array" and isinstance(value, list) and schema.items:
        for index, item in enumerate(value):
            validate_output(item, schema.items, f"{path}[{index}]")


def _validate_config_schema_def(schema: ConfigSchemaDef, scope_label: str) -> None:
    seen: set[str] = set()
    for field in schema.fields:
        if field.key in seen:
            raise ValueError(f"{scope_label}的配置字段「{field.key}」重复。")
        seen.add(field.key)
        if field.kind == "select" and not field.options:
            raise ValueError(f"{scope_label}的下拉配置字段「{field.label}」需要至少一个选项。")


def validate_package(package: NodePackage) -> None:
    spec_map = get_node_spec_map()
    graph, contract = package.graph, package.node
    nodes = {node.id: node for node in graph.nodes}
    ports = {node.slug: node for node in graph.nodes}
    params = {param.key for param in contract.params}
    if contract.category not in {entry["key"] for entry in load_node_specs()["categories"]}:
        raise ValueError("节点分类不受支持。")
    if not nodes or len(nodes) > 250 or len(nodes) != len(graph.nodes) or len(ports) != len(nodes):
        raise ValueError("子图须有 1 到 250 个节点，且节点 ID 和变量名各自唯一。")
    if graph.inputs or graph.version != "1.0":
        raise ValueError("子图输入由节点契约声明，子图须使用 GFlow 1.0。")
    if len(params) != len(contract.params) or len({output.name for output in contract.outputs}) != len(contract.outputs):
        raise ValueError("公开输入或输出的字段名重复。")
    if (nodes.keys() & ports.keys()) - {node.id for node in nodes.values() if node.id == node.slug}:
        raise ValueError("节点 ID 与其他节点的变量名冲突。")
    for param in contract.params:
        validate_value(param.default, param.kind, param.label)

    deps = {node.type for node in graph.nodes if TYPE.fullmatch(node.type)}
    if (deps != set(package.manifest.dependencies) or deps != set(package.manifest.dependencyDigests)
        or package.type in deps):
        raise ValueError("节点包依赖须与子图一致，且不能引用自身。")
    for node in graph.nodes:
        if node.disabled or node.type in TASK_NODES or node.type not in spec_map and node.type not in deps:
            raise ValueError(f"「{node.label}」不能用于封装节点。")
        ancestors: set[str] = set()
        parent = node.parentId
        while parent:
            owner = nodes.get(parent)
            if not owner or parent in ancestors or parent == node.id or not spec_map.get(owner.type, {}).get("isContainer"):
                raise ValueError(f"「{node.label}」的容器作用域无效。")
            ancestors.add(parent)
            parent = owner.parentId
        if node.type == "control.loop_exit" and not any(nodes[n].type == "control.loop" for n in ancestors):
            raise ValueError(f"「{node.label}」须位于封装内部的循环中。")
        for field, binding, root in iter_binding_references(node.config, "config"):
            if root in ("input", "$input"):
                prefix = re.search(r"\$?input\.([A-Za-z_]\w*)", binding)
                if prefix and prefix[1] not in params:
                    raise ValueError(f"「{node.label}」的 {field} 引用了未公开的输入 {prefix[1]}。")
                continue
            if root in ("state", "$state", "$loop", "$tab", "$error"):
                continue
            target = ports.get(root) or nodes.get(root)
            if target is None or (target.parentId != node.parentId and target.parentId is not None and target.parentId not in ancestors):
                raise ValueError(f"「{node.label}」的 {field} 引用了作用域外变量 {root}。请将它映射到公开输入。")

    graph_edges: dict[str, list[str]] = {key: [] for key in nodes}
    targets: set[str] = set()
    for edge in graph.edges:
        source, target = nodes.get(edge.source), nodes.get(edge.target)
        if source is None or target is None:
            raise ValueError("子图连线引用了不存在的节点。")
        if source.parentId != target.parentId:
            if target.parentId == source.id and edge.sourceHandle in ("body", "try", "catch"):
                continue
            raise ValueError("子图连线跨越了容器边界。")
        handles = spec_map.get(source.type, {}).get("outputHandles", [{"id": "out"}])
        if edge.sourceHandle not in {handle["id"] for handle in handles} or edge.targetHandle != "in":
            raise ValueError("子图连线端口无效。")
        graph_edges[source.id].append(target.id)
        targets.add(target.id)

    top = {node.id for node in graph.nodes if not node.parentId}
    if top - targets != {contract.entryId} or {key for key in top if not graph_edges[key]} != {contract.exitId}:
        raise ValueError("封装子图需要一个入口和一个正常出口。")
    visited: set[str] = set()

    def check_cycle(key: str, active: set[str]) -> None:
        if key in active:
            raise ValueError("封装子图存在环形连线，请使用循环容器。")
        if key in visited:
            return
        for target in graph_edges[key]:
            check_cycle(target, active | {key})
        visited.add(key)

    for key in nodes:
        check_cycle(key, set())
    for output in contract.outputs:
        root = re.split(r"\.|\[", output.path, 1)[0]
        source = ports.get(root) or nodes.get(root)
        if root not in ("$state", "state", "$input", "input") and (source is None or source.id not in top):
            raise ValueError(f"输出「{output.name}」须来自子图顶层，容器内的数据可先写入封装的本地状态。")
        if root in ("$input", "input") and "." in output.path and re.split(r"\.|\[", output.path, 2)[1] not in params:
            raise ValueError(f"输出「{output.name}」引用了未公开的输入。")


def validate_bundle_v2(bundle: NodeBundleV2) -> None:
    categories = {entry["key"] for entry in load_node_specs()["categories"]}
    if bundle.manifest.packageConfigSchema:
        _validate_config_schema_def(bundle.manifest.packageConfigSchema, f"节点包「{bundle.manifest.name}」")

    seen_ids: set[str] = set()
    seen_slugs: set[str] = set()
    bundle_composite_deps: set[str] = set()

    for node_def in bundle.nodes:
        if node_def.id in seen_ids:
            raise ValueError(f"包内节点 ID「{node_def.id}」重复。")
        seen_ids.add(node_def.id)
        if node_def.slug in seen_slugs:
            raise ValueError(f"包内节点标识「{node_def.slug}」重复。")
        seen_slugs.add(node_def.slug)
        if node_def.category not in categories:
            raise ValueError(f"节点「{node_def.label}」的分类「{node_def.category}」不受支持。")

        param_keys: set[str] = set()
        for param in node_def.params:
            if param.key == "profileId":
                raise ValueError("参数名「profileId」为连接配置保留字段，请更换字段名。")
            if param.key in param_keys:
                raise ValueError(f"节点「{node_def.label}」存在重复参数「{param.key}」。")
            param_keys.add(param.key)
            validate_value(param.default, param.kind, param.label)

        out_names: set[str] = set()
        for out_field in node_def.outputs:
            if out_field.name in out_names:
                raise ValueError(f"节点「{node_def.label}」存在重复输出字段「{out_field.name}」。")
            out_names.add(out_field.name)

        if node_def.configSchema:
            _validate_config_schema_def(node_def.configSchema, f"节点「{node_def.label}」")

        if node_def.implementation == "http_template":
            tpl = node_def.httpTemplate
            if tpl is None:
                raise ValueError(f"HTTP 模板节点「{node_def.label}」缺少 httpTemplate 定义。")
            if not tpl.url.strip():
                raise ValueError(f"节点「{node_def.label}」的请求 URL 不能为空。")
            map_names: set[str] = set()
            for mapping in tpl.outputMappings:
                if mapping.name in map_names:
                    raise ValueError(f"节点「{node_def.label}」的输出映射字段「{mapping.name}」重复。")
                map_names.add(mapping.name)
                expr = mapping.expression.strip()
                if expr and expr != "$response":
                    compiled_expr = expr[len("$response."):] if expr.startswith("$response.") else expr
                    try:
                        jmespath.compile(compiled_expr)
                    except Exception as exc:
                        raise ValueError(f"节点「{node_def.label}」输出「{mapping.name}」的提取表达式无效：{exc}") from exc

        elif node_def.implementation == "python_handler":
            py_spec = node_def.pythonHandler
            if py_spec is None:
                raise ValueError(f"Python 脚本节点「{node_def.label}」缺少 pythonHandler 代码定义。")
            try:
                tree = ast.parse(py_spec.code)
            except SyntaxError as exc:
                raise ValueError(f"节点「{node_def.label}」Python 语法错误（第 {exc.lineno} 行）：{exc.msg}") from exc
            fn_names = {
                stmt.name
                for stmt in tree.body
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            if py_spec.entryFunction not in fn_names:
                raise ValueError(f"节点「{node_def.label}」脚本中未找到入口函数 `def {py_spec.entryFunction}(ctx)`。")

        elif node_def.implementation == "composite":
            comp = node_def.composite
            if comp is None:
                raise ValueError(f"子图封装节点「{node_def.label}」缺少 composite 定义。")
            deps = {n.type for n in comp.graph.nodes if TYPE.fullmatch(n.type)}
            bundle_composite_deps.update(deps)
            if not deps <= set(bundle.manifest.dependencies) or not deps <= set(bundle.manifest.dependencyDigests):
                raise ValueError(f"节点「{node_def.label}」子图引用了未在包 manifest 中声明的自定义节点依赖。")
            synthetic_manifest = Manifest(
                id=node_def.id,
                version=bundle.manifest.version,
                dependencies=sorted(deps),
                dependencyDigests={d: bundle.manifest.dependencyDigests[d] for d in deps},
            )
            synthetic_contract = Contract(
                label=node_def.label,
                description=node_def.description,
                category=node_def.category,
                keywords=node_def.keywords,
                requiresPage=node_def.requiresPage,
                params=[
                    Parameter(
                        key=p.key,
                        label=p.label,
                        kind=(p.kind if p.kind in ("string", "number", "boolean", "locator", "json", "any") else "any"),
                        required=p.required,
                        default=p.default,
                    )
                    for p in node_def.params
                ],
                outputs=comp.outputs,
                entryId=comp.entryId,
                exitId=comp.exitId,
            )
            validate_package(NodePackage(manifest=synthetic_manifest, node=synthetic_contract, graph=comp.graph))


def decode_any_gfn(data: bytes) -> NodePackage | NodeBundleV2:
    if len(data) > MAX_PACKAGE_BYTES:
        raise ValueError("节点包超过大小限制。")
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            if "manifest.json" not in archive.namelist():
                raise ValueError("无法识别此 .gfn 节点包（缺少 manifest.json）。")
            manifest_raw = json.loads(archive.read("manifest.json").decode("utf-8"))
    except (BadZipFile, OSError, RuntimeError, ValueError, UnicodeDecodeError) as exc:
        if isinstance(exc, ValueError) and "manifest.json" in str(exc):
            raise
        raise ValueError("无法读取此 .gfn 节点包。") from exc

    fmt_ver = manifest_raw.get("formatVersion", 1) if isinstance(manifest_raw, dict) else 1
    if fmt_ver == 2:
        return NodeBundleV2.decode(data)
    return NodePackage.decode(data)


class NodeRegistry:
    """Atomic local installs and immutable snapshots for active executions."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.packages: dict[str, NodePackage | InstalledCustomNode] = {}
        self.bundles: dict[str, NodeBundleV2] = {}
        for path in sorted(root.glob("*.gfn")):
            try:
                loaded = decode_any_gfn(path.read_bytes())
                if isinstance(loaded, NodeBundleV2):
                    validate_bundle_v2(loaded)
                    self.bundles[loaded.bundle_key] = loaded
                    for node_def in loaded.nodes:
                        entry = InstalledCustomNode(loaded, node_def)
                        self.packages[entry.type] = entry
                else:
                    validate_package(loaded)
                    self.packages[loaded.type] = loaded
            except (ValueError, OSError):
                continue

    @staticmethod
    def resolve(
        node_type: str,
        packages: dict[str, Any],
        active: tuple[str, ...] = (),
    ) -> Any:
        if node_type in active or len(active) >= 16:
            raise ValueError(f"封装节点依赖成环或嵌套过深（{' → '.join((*active, node_type))}）。")
        package = packages.get(node_type)
        if not package:
            raise ValueError(f"缺少封装节点 {node_type}，请从节点库安装所需版本。")
        for dependency in package.manifest.dependencies:
            child = NodeRegistry.resolve(dependency, packages, (*active, node_type))
            if package.manifest.dependencyDigests[dependency] != child.digest:
                raise ValueError(f"封装节点 {node_type} 需要 {dependency} 的原始版本。")
        return package

    def catalog(self, node_manager: Any = None) -> dict[str, Any]:
        builtin = load_node_specs()
        if node_manager is not None:
            node_manager.sync_custom_packages(self.bundles, self.packages)
        available: set[str] = set()
        preferred: dict[str, Any] = {}
        for package in self.packages.values():
            try:
                self.resolve(package.type, self.packages)
            except ValueError:
                continue
            available.add(package.type)
            current = preferred.get(package.manifest.id)
            version = lambda item: tuple(map(int, item.manifest.version.split(".")))
            if current is None or version(package) > version(current):
                preferred[package.manifest.id] = package
        raw_catalog = {**builtin, "nodes": list(builtin["nodes"]) + [
            package.spec(available=package.type in available, preferred=preferred.get(package.manifest.id) is package)
            for package in sorted(self.packages.values(), key=lambda item: item.type)
        ]}
        if node_manager is not None:
            return node_manager.enrich_catalog(raw_catalog, self.packages, self.bundles)
        return raw_catalog

    def _bundle_file_name(self, bundle: NodeBundleV2) -> str:
        return f"{bundle.bundle_key}.bundle.gfn"

    def install(self, package: NodePackage | NodeBundleV2, *, allow_overwrite: bool = False) -> list[str]:
        if isinstance(package, NodeBundleV2):
            validate_bundle_v2(package)
            bkey = package.bundle_key
            old_bundle = self.bundles.get(bkey)
            if old_bundle and old_bundle.digest != package.digest and not allow_overwrite:
                raise ValueError("该节点包版本已经存在，修改内容后请提高版本号。")
            new_entries: dict[str, InstalledCustomNode] = {}
            for node_def in package.nodes:
                entry = InstalledCustomNode(package, node_def)
                existing = self.packages.get(entry.type)
                if existing is not None:
                    owner_id = existing.bundle.manifest.id if isinstance(existing, InstalledCustomNode) else existing.manifest.id
                    if owner_id != package.manifest.id:
                        raise ValueError(f"节点「{entry.type}」已被「{owner_id}」占用，请更换节点 ID。")
                new_entries[entry.type] = entry
            candidate_packages = {
                k: v for k, v in self.packages.items()
                if not (isinstance(v, InstalledCustomNode) and v.bundle.bundle_key == bkey)
            }
            candidate_packages.update(new_entries)
            for nt in new_entries:
                self.resolve(nt, candidate_packages)
            data = package.encode()
            self.root.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=self.root, delete=False) as target:
                temp = Path(target.name)
                target.write(data)
            try:
                os.replace(temp, self.root / self._bundle_file_name(package))
            finally:
                temp.unlink(missing_ok=True)
            self.packages = candidate_packages
            self.bundles = {**self.bundles, bkey: package}
            return list(new_entries.keys())

        validate_package(package)
        old = self.packages.get(package.type)
        if old and (isinstance(old, InstalledCustomNode) or (old.digest != package.digest and not allow_overwrite)):
            raise ValueError("该节点版本已经存在，修改内容后请提高版本号。")
        self.resolve(package.type, {**self.packages, package.type: package})
        data = package.encode()
        self.root.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.root, delete=False) as target:
            temp = Path(target.name)
            target.write(data)
        try:
            os.replace(temp, self.root / f"{package.type}.gfn")
        finally:
            temp.unlink(missing_ok=True)
        self.packages = {**self.packages, package.type: package}
        return [package.type]

    def get_latest_bundle(self, package_id: str) -> NodeBundleV2 | None:
        matches = [b for b in self.bundles.values() if b.manifest.id == package_id]
        if not matches:
            return None
        matches.sort(key=lambda b: tuple(int(x) for x in b.manifest.version.split(".")), reverse=True)
        return matches[0]

    def export_installed(self, package_id: str) -> tuple[str, bytes]:
        bundle = self.get_latest_bundle(package_id)
        if bundle is not None:
            return f"{bundle.manifest.id}@{bundle.manifest.version}.gfn", bundle.encode()
        v1_matches = [
            p for p in self.packages.values()
            if not isinstance(p, InstalledCustomNode) and p.manifest.id == package_id
        ]
        if not v1_matches:
            raise ValueError(f"找不到可导出的本地自定义节点包「{package_id}」。")
        v1_matches.sort(key=lambda p: tuple(int(x) for x in p.manifest.version.split(".")), reverse=True)
        latest = v1_matches[0]
        return f"{latest.type}.gfn", latest.encode()

    def remove(self, node_type: str) -> None:
        package = self.packages.get(node_type)
        if not package:
            raise ValueError("此节点版本已移除。")
        if isinstance(package, InstalledCustomNode):
            bkey = package.bundle.bundle_key
            (self.root / self._bundle_file_name(package.bundle)).unlink(missing_ok=True)
            self.packages = {
                key: item for key, item in self.packages.items()
                if not (isinstance(item, InstalledCustomNode) and item.bundle.bundle_key == bkey)
            }
            self.bundles = {k: b for k, b in self.bundles.items() if k != bkey}
            return
        (self.root / f"{package.type}.gfn").unlink(missing_ok=True)
        self.packages = {key: item for key, item in self.packages.items() if key != node_type}

    def remove_bundle(self, package_id: str) -> bool:
        removed = False
        bkeys = [k for k, b in self.bundles.items() if b.manifest.id == package_id]
        for bkey in bkeys:
            bundle = self.bundles[bkey]
            (self.root / self._bundle_file_name(bundle)).unlink(missing_ok=True)
            self.packages = {
                key: item for key, item in self.packages.items()
                if not (isinstance(item, InstalledCustomNode) and item.bundle.bundle_key == bkey)
            }
            self.bundles.pop(bkey, None)
            removed = True
        v1_types = [
            nt for nt, p in self.packages.items()
            if not isinstance(p, InstalledCustomNode) and p.manifest.id == package_id
        ]
        for nt in v1_types:
            (self.root / f"{nt}.gfn").unlink(missing_ok=True)
            self.packages.pop(nt, None)
            removed = True
        return removed
