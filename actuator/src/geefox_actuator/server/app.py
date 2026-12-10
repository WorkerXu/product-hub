"""FastAPI + WebSocket/SSE service for GeeFox Actuator (default port 8765)."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Callable, Literal

from anyio import CancelScope
from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from playwright.async_api import Error as PlaywrightError
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from geefox_actuator.browser.proxy import ProxyResolverContext, ProxySpec, parse_proxy_url
from geefox_actuator.browser.session import BrowserSession
from geefox_actuator.engine.compiler import compile_workflow, workflow_requires_browser
from geefox_actuator.engine.custom_nodes import exec_http_template_node, exec_python_handler_node
from geefox_actuator.engine.debug import StepReplayError
from geefox_actuator.engine.kernel import ActuatorRunner
from geefox_actuator.engine.nodes.context_nodes import resolve_navigation_url
from geefox_actuator.engine.output_sinks import OutputEmitContext
from geefox_actuator.engine.resolver import resolve_value
from geefox_actuator.engine.scope import ExecutionScope, StateStore
from geefox_actuator.engine.step_context import StepHistory, picker_navigation
from geefox_actuator.models.events import ActuatorEvent, utc_now_iso
from geefox_actuator.models.ir import GFlowNode, GFlowWorkflow
from geefox_actuator.node_manager import NodeManagerStore
from geefox_actuator.node_packages import (
    InstalledCustomNode,
    MAX_PACKAGE_BYTES,
    NodeBundleV2,
    NodePackage,
    NodeRegistry,
    decode_any_gfn,
    validate_bundle_v2,
    validate_package,
)
from geefox_actuator.server.preview import PreviewStream, VIEWPORT_JS
from geefox_actuator.server.sessions import LEASE_SECONDS, SessionHub


class EnabledToggleRequest(BaseModel):
    enabled: bool


class ProfileSaveRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    values: dict[str, Any] = Field(default_factory=dict)
    isDefault: bool = True
    enableAfterSave: bool = False
    clearSecrets: list[str] = Field(default_factory=list)
    testResult: dict[str, Any] | None = None


class ProfileTestRequest(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    profileId: str | None = None
    clearSecrets: list[str] = Field(default_factory=list)


class CloakProfileCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    seed: int | None = None
    platform: str = "inherit"
    note: str = ""


class CloakProfileResetSeedRequest(BaseModel):
    seed: int | None = None


class HumanCheckpointResolveRequest(BaseModel):
    action: Literal["resume", "cancel"] = "resume"
    userInputs: dict[str, Any] = Field(default_factory=dict)


class SessionCreateRequest(BaseModel):
    sessionId: str | None = None
    headless: bool = True


class PackageTrialRequest(BaseModel):
    package: NodePackage
    inputs: dict[str, Any] = Field(default_factory=dict)
    sessionId: str


class BundleV2InstallRequest(BaseModel):
    bundle: NodeBundleV2
    allowOverwrite: bool = False


class BundleV2TestRequest(BaseModel):
    bundle: NodeBundleV2
    nodeId: str
    inputs: dict[str, Any] = Field(default_factory=dict)
    configValues: dict[str, Any] | None = None
    sessionId: str | None = None


class ReconRequest(BaseModel):
    url: str | None = None
    waitUntil: str = "domcontentloaded"
    settleMs: int = 1200
    proxyMode: Literal["inherit", "profile", "custom", "direct"] | None = None
    proxyId: str | None = None
    proxyUrl: str | None = None


class ProxySetRequest(BaseModel):
    mode: Literal["inherit", "profile", "custom", "direct"] = "direct"
    proxyId: str | None = None
    proxyUrl: str | None = None
    applyScope: Literal["all", "http_only", "browser_only"] = "all"
    preserveBrowserState: bool = True
    reopenCurrentUrl: bool = False
    syncTimezone: bool = False


class LocatorTestRequest(BaseModel):
    locator: dict[str, Any]
    captureScreenshot: bool = True


class InspectDomRequest(BaseModel):
    selector: str = "body"
    maxDepth: int = Field(default=4, ge=1, le=8)
    maxChildren: int = Field(default=12, ge=1, le=30)
    maxNodes: int = Field(default=120, ge=10, le=250)
    includeAttributes: bool = True
    frameChain: list[str] = Field(default_factory=list)


class InspectApiRequest(BaseModel):
    urlPattern: str = ""
    includeSample: bool = True
    limit: int = Field(default=5, ge=1, le=10)


class InteractProbeRequest(BaseModel):
    actionType: Literal[
        "click",
        "fill",
        "press",
        "hover",
        "scrollBottom",
        "goto",
        "goBack",
        "removeOverlay",
        "waitFor",
    ] = "click"
    strategy: str = "css"
    selector: str = ""
    roleName: str = ""
    hasText: str = ""
    text: str = ""
    pressEnter: bool = False
    url: str = ""
    waitMs: int = Field(default=1000, ge=0, le=15000)
    frameChain: list[str] = Field(default_factory=list)


class PreviewViewport(BaseModel):
    width: float
    height: float
    scrollX: float
    scrollY: float


class DiscoveryTarget(BaseModel):
    selector: str
    frameChain: list[str] = Field(default_factory=list)


class PickElementRequest(BaseModel):
    pageVersion: str | None = None
    viewport: PreviewViewport | None = None
    x: float
    y: float
    includeAttributes: bool = False
    collection: bool = False
    discover: DiscoveryTarget | None = None
    relativeTo: str | None = None
    relativeStrategy: Literal["css", "xpath"] = "css"
    frameChain: list[str] = Field(default_factory=list)
    navigation: list[Literal["parent"] | int] = Field(default_factory=list, max_length=64)


class PickerPreviewRequest(BaseModel):
    workflow: GFlowWorkflow
    nodeId: str
    captureScreenshot: bool = True


class PreviewNavigateRequest(BaseModel):
    url: str


class PreviewInput(BaseModel):
    kind: Literal["key", "text"]
    value: str


class PreviewActionRequest(BaseModel):
    pageVersion: str | None = None
    viewport: PreviewViewport | None = None
    captureScreenshot: bool = True
    action: Literal["click", "scroll", "back", "forward", "home", "reload", "keyboard", "move", "leave", "down", "up", "cancel"]
    gestureId: str | None = Field(default=None, min_length=1, max_length=64)
    x: float = 0
    y: float = 0
    deltaX: float = 0
    deltaY: float = 0
    inputs: list[PreviewInput] = Field(default_factory=list, max_length=32)


class StepRunRequest(BaseModel):
    workflow: dict[str, Any]
    nodeId: str
    inputs: dict[str, Any] | None = None
    priorOutputs: dict[str, Any] = Field(default_factory=dict)
    sampleLimit: int | None = Field(default=None, ge=1, le=50)
    captureStepScreenshots: bool | None = None


class WorkflowRunRequest(BaseModel):
    workflow: dict[str, Any]
    inputs: dict[str, Any] = Field(default_factory=dict)
    sessionId: str | None = None
    headless: bool = True
    captureStepFrames: bool = True
    captureStepScreenshots: bool | None = None
    captureStepInputs: bool = False
    maxIterationsCap: int | None = Field(default=None, ge=1)
    sampleLimit: int | None = Field(default=None, ge=1, le=50)
    allowOutputDelivery: bool | None = None
    dryRun: bool | None = None
    requestId: str | None = Field(default=None, min_length=1, max_length=80)
    autoSkipHumanCheckpoints: bool = False


class ReplayStepRequest(BaseModel):
    workflow: GFlowWorkflow
    nodeId: str
    checkpointId: str


def page_version_check(session: BrowserSession, expected: str | None) -> None:
    if expected is None:
        return
    try:
        if session.page_version == expected:
            return
    except RuntimeError:
        pass
    raise HTTPException(status_code=409, detail="浏览器画面已更新，请在新画面上重新操作。")


def create_actuator_app(
    artifact_dir: str = "artifacts",
    default_capture_step_screenshots: Callable[[], bool] | None = None,
    emit_context_factory: Callable[[GFlowWorkflow, str], OutputEmitContext | None] | None = None,
    proxy_context_factory: Callable[[dict[str, Any] | None], ProxyResolverContext | None] | None = None,
) -> FastAPI:
    hub = SessionHub(artifact_dir=artifact_dir)

    def _resolve_step_screenshots(explicit: bool | None, frames_enabled: bool) -> bool:
        if not frames_enabled:
            return False
        if explicit is not None:
            return explicit
        if default_capture_step_screenshots is not None:
            return bool(default_capture_step_screenshots())
        return True
    registry = NodeRegistry(Path(artifact_dir) / "node-packages")
    node_manager = NodeManagerStore(Path(artifact_dir) / "node-manager")
    preview_streams: dict[str, PreviewStream] = {}

    async def verify_viewport(session: BrowserSession, expected: PreviewViewport | None) -> None:
        if expected is None:
            return
        actual = await session.current_page.evaluate(VIEWPORT_JS)
        if any(abs(actual[key] - value) > 1 for key, value in expected.model_dump().items()):
            raise HTTPException(409, "网页位置已变化，请等画面更新后重新操作。")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        sweeper = asyncio.create_task(hub.sweep())
        try:
            yield
        finally:
            sweeper.cancel()
            with suppress(asyncio.CancelledError):
                await sweeper
            await hub.close_all()

    async def active_session(session_id: str):
        async with hub.use(session_id) as session:
            async with session.temporary_pages():
                yield session

    async def existing_session(session_id: str):
        async with hub.use(session_id, create=False) as session:
            if session is None:
                raise HTTPException(status_code=409, detail="浏览器现场已回收，请重新打开页面或试跑。")
            yield session

    app = FastAPI(
        title="GeeFox Actuator API",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.hub = hub
    app.state.registry = registry
    app.state.node_manager = node_manager

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "geefox-actuator",
            "activeSessions": list(hub.sessions.keys()),
        }

    @app.get("/protocol/node-specs")
    async def node_specs() -> dict[str, Any]:
        return registry.catalog(node_manager)

    @app.get("/node-manager/packages")
    async def list_managed_packages() -> dict[str, Any]:
        cat = registry.catalog(node_manager)
        return {
            "categories": cat["categories"],
            "packages": cat["packages"],
            "nodes": cat["nodes"],
            "catalog": cat,
        }

    @app.patch("/node-manager/packages/{package_id}/enabled")
    async def toggle_managed_package(package_id: str, req: EnabledToggleRequest) -> dict[str, Any]:
        try:
            node_manager.set_package_enabled(package_id, req.enabled)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"catalog": registry.catalog(node_manager)}

    @app.patch("/node-manager/nodes/{node_type}/enabled")
    async def toggle_managed_node(node_type: str, req: EnabledToggleRequest) -> dict[str, Any]:
        try:
            node_manager.set_node_enabled(node_type, req.enabled)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"catalog": registry.catalog(node_manager)}

    @app.put("/node-manager/configs/{target_id}/profiles/{profile_id}")
    async def save_managed_profile(target_id: str, profile_id: str, req: ProfileSaveRequest) -> dict[str, Any]:
        try:
            pid = None if profile_id == "new" else profile_id
            saved = node_manager.save_profile(
                target_id,
                pid,
                name=req.name,
                values=req.values,
                is_default=req.isDefault,
                enable_after_save=req.enableAfterSave,
                clear_secrets=req.clearSecrets,
                test_result=req.testResult,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"profile": saved, "catalog": registry.catalog(node_manager)}

    @app.delete("/node-manager/configs/{target_id}/profiles/{profile_id}")
    async def delete_managed_profile(target_id: str, profile_id: str) -> dict[str, Any]:
        node_manager.delete_profile(target_id, profile_id)
        return {"catalog": registry.catalog(node_manager)}

    @app.post("/node-manager/configs/{target_id}/test")
    async def test_managed_profile(target_id: str, req: ProfileTestRequest) -> dict[str, Any]:
        try:
            result = await node_manager.test_profile(
                target_id,
                req.values,
                profile_id=req.profileId,
                clear_secrets=req.clearSecrets,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {**result, "catalog": registry.catalog(node_manager)}

    @app.get("/node-manager/cloak/profiles")
    async def list_cloak_profiles() -> dict[str, Any]:
        vault = node_manager.get_cloak_vault()
        profiles = await asyncio.to_thread(vault.list_profiles)
        return {"vaultDir": str(vault.vault_dir), "profiles": profiles}

    @app.post("/node-manager/cloak/profiles", status_code=201)
    async def create_cloak_profile(req: CloakProfileCreateRequest) -> dict[str, Any]:
        vault = node_manager.get_cloak_vault()
        try:
            profile = await asyncio.to_thread(
                vault.create_profile,
                req.name,
                seed=req.seed,
                platform=req.platform,
                note=req.note,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        profiles = await asyncio.to_thread(vault.list_profiles)
        return {"profile": profile, "vaultDir": str(vault.vault_dir), "profiles": profiles}

    @app.post("/node-manager/cloak/profiles/{slug}/reset-seed")
    async def reset_cloak_profile_seed(slug: str, req: CloakProfileResetSeedRequest | None = None) -> dict[str, Any]:
        vault = node_manager.get_cloak_vault()
        try:
            profile = await asyncio.to_thread(
                vault.reset_seed,
                slug,
                seed=req.seed if req is not None else None,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        profiles = await asyncio.to_thread(vault.list_profiles)
        return {"profile": profile, "vaultDir": str(vault.vault_dir), "profiles": profiles}

    @app.delete("/node-manager/cloak/profiles/{slug}")
    async def delete_cloak_profile(slug: str) -> dict[str, Any]:
        vault = node_manager.get_cloak_vault()
        try:
            await asyncio.to_thread(vault.delete_profile, slug)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        profiles = await asyncio.to_thread(vault.list_profiles)
        return {"deleted": True, "vaultDir": str(vault.vault_dir), "profiles": profiles}

    @app.post("/human-checkpoints/{checkpoint_id}/resolve")
    async def resolve_human_checkpoint(checkpoint_id: str, req: HumanCheckpointResolveRequest) -> dict[str, Any]:
        if not hub.resolve_human_checkpoint(checkpoint_id, action=req.action, user_inputs=req.userInputs):
            raise HTTPException(status_code=404, detail="人工介入等待点已结束或不存在。")
        return {"ok": True}

    @app.post("/node-packages/export")
    async def export_node_package(package: NodePackage) -> Response:
        try:
            validate_package(package)
            registry.resolve(package.type, {**registry.packages, package.type: package})
            data = package.encode()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return Response(data, media_type="application/zip")

    @app.post("/node-packages/v2/export")
    async def export_bundle_v2(bundle: NodeBundleV2) -> Response:
        try:
            validate_bundle_v2(bundle)
            candidate_entries = {
                f"{nd.id}@{bundle.manifest.version}": InstalledCustomNode(bundle, nd)
                for nd in bundle.nodes
            }
            merged = {**registry.packages, **candidate_entries}
            for nt in candidate_entries:
                registry.resolve(nt, merged)
            data = bundle.encode()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        filename = f"{bundle.manifest.id}@{bundle.manifest.version}.gfn"
        return Response(
            data,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/node-packages/bundle/{package_id}/export")
    async def download_installed_bundle(package_id: str) -> Response:
        try:
            filename, data = registry.export_installed(package_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        return Response(
            data,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/node-packages/v2/{package_id}")
    async def get_bundle_v2(package_id: str) -> dict[str, Any]:
        bundle = registry.get_latest_bundle(package_id)
        if bundle is None:
            raise HTTPException(404, "找不到此 .gfn v2 自定义节点包。")
        return bundle.model_dump(mode="json")

    @app.post("/node-packages/v2/install")
    async def install_bundle_v2(req: BundleV2InstallRequest) -> dict[str, Any]:
        try:
            node_types = registry.install(req.bundle, allow_overwrite=req.allowOverwrite)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {
            "packageId": req.bundle.manifest.id,
            "version": req.bundle.manifest.version,
            "nodeTypes": node_types,
            "catalog": registry.catalog(node_manager),
        }

    @app.post("/node-packages/v2/test")
    async def test_bundle_v2(req: BundleV2TestRequest) -> dict[str, Any]:
        try:
            validate_bundle_v2(req.bundle)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

        target_def = next(
            (n for n in req.bundle.nodes if n.id == req.nodeId or n.slug == req.nodeId),
            None,
        )
        if target_def is None:
            raise HTTPException(404, f"找不到测试节点 {req.nodeId}。")

        entry = InstalledCustomNode(req.bundle, target_def)
        test_entries = {
            f"{nd.id}@{req.bundle.manifest.version}": InstalledCustomNode(req.bundle, nd)
            for nd in req.bundle.nodes
        }
        test_packages = {**registry.packages, **test_entries}
        try:
            registry.resolve(entry.type, test_packages)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

        synthetic_node = GFlowNode.model_validate({
            "id": "sandbox_node",
            "slug": target_def.slug,
            "type": entry.type,
            "label": target_def.label,
            "config": {k: {"$kind": "literal", "value": v} for k, v in req.inputs.items()},
        })

        t0 = time.perf_counter()
        logs: list[str] = []

        async def _run_in_session(sess: BrowserSession) -> dict[str, Any]:
            nonlocal logs
            if target_def.implementation == "http_template":
                output = await exec_http_template_node(
                    synthetic_node,
                    entry,
                    sess,
                    ExecutionScope(),
                    node_manager=node_manager,
                    config_override=req.configValues,
                )
                return {
                    "status": "success",
                    "durationMs": round((time.perf_counter() - t0) * 1000, 1),
                    "output": output,
                    "error": None,
                    "logs": logs,
                }
            if target_def.implementation == "python_handler":
                output, logs = await exec_python_handler_node(
                    synthetic_node,
                    entry,
                    sess,
                    ExecutionScope(),
                    node_manager=node_manager,
                    config_override=req.configValues,
                )
                return {
                    "status": "success",
                    "durationMs": round((time.perf_counter() - t0) * 1000, 1),
                    "output": output,
                    "error": None,
                    "logs": logs,
                }
            workflow = GFlowWorkflow.model_validate({
                "id": "bundle-v2-sandbox",
                "nodes": [synthetic_node.model_dump(mode="json")],
            })
            runner = ActuatorRunner(
                artifact_dir=artifact_dir,
                capture_step_inputs=True,
                max_iterations_cap=3,
                preview_limit=5,
                node_packages=test_packages,
                node_manager=node_manager,
                allow_output_delivery=False,
                dry_run=True,
            )
            report = await runner.run(workflow, session=sess)
            return {
                "status": "success" if report.status == "completed" else "error",
                "durationMs": round((time.perf_counter() - t0) * 1000, 1),
                "output": report.nodeOutputs.get(target_def.slug),
                "error": report.error,
                "logs": logs,
            }

        try:
            if target_def.requiresPage:
                async with hub.use(req.sessionId or "sandbox") as sess:
                    return await _run_in_session(sess)
            lightweight_sess = BrowserSession(headless=True, artifact_dir=artifact_dir)
            return await _run_in_session(lightweight_sess)
        except Exception as exc:
            return {
                "status": "error",
                "durationMs": round((time.perf_counter() - t0) * 1000, 1),
                "output": None,
                "error": str(exc),
                "logs": logs,
            }

    @app.delete("/node-packages/bundle/{package_id}")
    async def remove_bundle(package_id: str) -> dict[str, Any]:
        if not registry.remove_bundle(package_id):
            raise HTTPException(404, "找不到要卸载的自定义节点包。")
        return {"deleted": package_id, "catalog": registry.catalog(node_manager)}

    async def read_any_package(request: Request) -> NodePackage | NodeBundleV2:
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > MAX_PACKAGE_BYTES:
                raise HTTPException(413, "节点包超过大小限制。")
        try:
            return decode_any_gfn(bytes(data))
        except (ValueError, RecursionError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/node-packages/inspect")
    async def inspect_node_package(request: Request) -> dict[str, Any]:
        loaded = await read_any_package(request)
        try:
            if isinstance(loaded, NodeBundleV2):
                validate_bundle_v2(loaded)
                specs = [InstalledCustomNode(loaded, nd).spec(available=False, preferred=True) for nd in loaded.nodes]
                pkg_schema = loaded.manifest.packageConfigSchema
                requires_cfg = bool(
                    (pkg_schema and any(f.required for f in pkg_schema.fields))
                    or any(nd.configSchema and any(f.required for f in nd.configSchema.fields) for nd in loaded.nodes)
                )
                handler_previews = {
                    nd.slug: nd.pythonHandler.code
                    for nd in loaded.nodes
                    if nd.pythonHandler is not None
                }
                return {
                    "formatVersion": 2,
                    "type": loaded.bundle_key,
                    "packageId": loaded.manifest.id,
                    "label": loaded.manifest.name,
                    "description": loaded.manifest.description,
                    "version": loaded.manifest.version,
                    "author": loaded.manifest.author,
                    "permissions": list(loaded.manifest.permissions),
                    "requiresConfig": requires_cfg,
                    "hasPythonHandler": bool(handler_previews),
                    "handlerPreviews": handler_previews,
                    "dependencies": list(loaded.manifest.dependencies),
                    "nodes": specs,
                }
            validate_package(loaded)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        spec = loaded.spec(available=False, preferred=False)
        return {
            **spec,
            "formatVersion": 1,
            "permissions": [],
            "hasPythonHandler": False,
            "requiresConfig": False,
            "nodes": [spec],
        }

    @app.post("/node-packages")
    async def install_node_package(request: Request) -> dict[str, Any]:
        loaded = await read_any_package(request)
        try:
            node_types = registry.install(loaded)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        key = loaded.bundle_key if isinstance(loaded, NodeBundleV2) else loaded.type
        return {"type": key, "nodeTypes": node_types, "catalog": registry.catalog(node_manager)}

    @app.get("/node-packages/schema")
    async def node_package_schema() -> dict[str, Any]:
        return NodePackage.model_json_schema()

    @app.get("/node-packages/{node_type}")
    async def get_node_package(node_type: str) -> Any:
        if package := registry.packages.get(node_type):
            if isinstance(package, InstalledCustomNode):
                return package.composite_payload()
            return package
        raise HTTPException(404, "找不到此封装节点版本。")

    @app.delete("/node-packages/{node_type}")
    async def remove_node_package(node_type: str) -> dict[str, Any]:
        try:
            registry.remove(node_type)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        return registry.catalog(node_manager)

    @app.post("/node-packages/test")
    async def test_node_package(req: PackageTrialRequest) -> dict[str, Any]:
        package = req.package
        packages = {**registry.packages, package.type: package}
        try:
            validate_package(package)
            registry.resolve(package.type, packages)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        workflow = GFlowWorkflow.model_validate({
            "id": "package-draft", "nodes": [{"id": "draft", "slug": "draft", "type": package.type,
                                             "label": package.node.label, "config": {
                                                 key: {"$kind": "literal", "value": value} for key, value in req.inputs.items()
                                             }}],
        })
        async with hub.use(req.sessionId) as sess:
            runner = ActuatorRunner(
                artifact_dir=artifact_dir, capture_step_inputs=True, max_iterations_cap=3,
                preview_limit=5, node_packages=packages, node_manager=node_manager,
                allow_output_delivery=False,
                dry_run=True,
            )
            return (await runner.run(workflow, session=sess)).model_dump()

    @app.post("/validate")
    async def validate_workflow(payload: dict[str, Any]) -> dict[str, Any]:
        wf = GFlowWorkflow.model_validate(payload.get("workflow", payload))
        compiled = compile_workflow(wf, set(registry.packages))
        error = None
        try:
            runner = ActuatorRunner(node_packages=registry.packages, node_manager=node_manager)
            runner._check_nodes_availability(runner._compile(wf))
        except ValueError as exc:
            error = str(exc)
            compiled.warnings.append(error)
        return {
            "valid": compiled.entry_node_id is not None and error is None,
            "entryNodeId": compiled.entry_node_id,
            "nodeCount": len(wf.nodes),
            "edgeCount": len(wf.edges),
            "warnings": compiled.warnings,
        }

    @app.post("/sessions")
    async def create_session(req: SessionCreateRequest) -> dict[str, Any]:
        async with hub.use(req.sessionId, headless=req.headless) as sess:
            page = await sess.ensure_started()
            return {"sessionId": sess.session_id, "headless": sess.headless, "url": page.url}

    @app.put("/sessions/{session_id}/leases/{lease_id}")
    async def renew_session_lease(session_id: str, lease_id: str) -> dict[str, int]:
        await hub.set_lease(session_id, lease_id, active=True)
        return {"expiresInSeconds": LEASE_SECONDS}

    @app.delete("/sessions/{session_id}/leases/{lease_id}", status_code=204)
    async def release_session_lease(session_id: str, lease_id: str) -> None:
        await hub.set_lease(session_id, lease_id, active=False)

    @app.get("/sessions")
    async def list_sessions() -> dict[str, Any]:
        items = []
        for sid, s in hub.sessions.items():
            url = ""
            try:
                url = s.current_page.url
            except Exception:
                pass
            items.append({"sessionId": sid, "headless": s.headless, "url": url})
        return {"sessions": items}

    @app.delete("/sessions/{session_id}")
    async def close_session(session_id: str) -> dict[str, Any]:
        if not await hub.delete(session_id):
            raise HTTPException(status_code=409, detail="浏览器正在使用，请在当前操作结束后重试。")
        return {"closed": session_id}

    async def snapshot(session_id: str, *, live: bool = False, quality: int = 78) -> dict[str, Any]:
        empty = {"sessionId": session_id, "url": "", "screenshotBase64": None, "pageVersion": None}
        sess = hub.sessions.get(session_id)
        if sess is None:
            return empty
        if live:
            result = await sess.live_preview()
            return result if hub.sessions.get(session_id) is sess else empty
        try:
            url, version = sess.current_page.url, sess.page_version
        except RuntimeError:
            return empty
        clamped_quality = min(95, max(20, int(quality)))
        shot = await sess.capture_viewport_base64(quality=clamped_quality)
        if hub.sessions.get(session_id) is not sess:
            return empty
        return {"sessionId": session_id, "url": url, "pageVersion": version, "screenshotBase64": shot}

    @app.get("/sessions/{session_id}/screenshot")
    async def session_screenshot(session_id: str, live: bool = False, quality: int = 78) -> dict[str, Any]:
        return await snapshot(session_id, live=live, quality=quality)

    @app.get("/sessions/{session_id}/preview-navigation")
    async def preview_navigation(session_id: str) -> dict[str, Any]:
        if session := hub.sessions.get(session_id):
            with suppress(RuntimeError):
                return await session.preview_navigation()
        return {"url": "", "pageVersion": None, "canGoBack": False, "canGoForward": False, "supportsPointerDrag": True}

    def _build_proxy_context(override: dict[str, Any] | None = None) -> ProxyResolverContext | None:
        if proxy_context_factory is None:
            return None
        return proxy_context_factory(override)

    def _resolve_requested_proxy(
        mode: str,
        proxy_id: str | None,
        proxy_url: str | None,
    ) -> ProxySpec | None:
        norm = (mode or "direct").strip().lower()
        if norm in ("direct", "inherit"):
            return None
        if norm == "custom":
            raw = (proxy_url or "").strip()
            if not raw:
                raise HTTPException(status_code=422, detail="自定义代理地址不能为空。")
            try:
                return parse_proxy_url(raw, name="自定义代理")
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        if norm == "profile":
            ctx = _build_proxy_context()
            if ctx is None:
                raise HTTPException(status_code=503, detail="当前运行时未启用代理管理器。")
            prof = ctx.resolve_profile(proxy_id or "__default__")
            if not isinstance(prof, dict):
                raise HTTPException(status_code=404, detail="找不到或未启用指定的代理配置。")
            return ProxySpec.from_dict(prof)
        raise HTTPException(status_code=422, detail=f"不支持的代理模式：{mode}")

    @app.put("/sessions/{session_id}/proxy")
    async def session_set_proxy(
        session_id: str,
        req: ProxySetRequest,
        sess: BrowserSession = Depends(active_session),
    ) -> dict[str, Any]:
        target_spec = _resolve_requested_proxy(req.mode, req.proxyId, req.proxyUrl)
        result = await sess.switch_proxy(
            target_spec,
            apply_scope=req.applyScope,
            preserve_state=req.preserveBrowserState,
            reopen_url=req.reopenCurrentUrl,
            sync_timezone=req.syncTimezone,
        )
        if result.get("contextRestarted") and sess.is_started:
            with suppress(Exception):
                shot = await sess.capture_viewport_base64(quality=65)
                if shot:
                    await hub.broadcast(
                        sess.session_id,
                        {
                            "event": "viewport.frame",
                            "runId": "proxy_switch",
                            "sessionId": sess.session_id,
                            "pageUrl": sess.current_page.url,
                            "pageVersion": sess.page_version,
                            "screenshotBase64": shot,
                            "timestamp": utc_now_iso(),
                        },
                    )
        return result

    @app.post("/sessions/{session_id}/recon")
    async def session_recon(session_id: str, req: ReconRequest, sess: BrowserSession = Depends(active_session)) -> dict[str, Any]:
        if req.proxyMode is not None or req.proxyId or req.proxyUrl:
            mode = req.proxyMode or ("profile" if req.proxyId else "custom")
            target_spec = _resolve_requested_proxy(mode, req.proxyId, req.proxyUrl)
            need_switch = (
                sess.active_browser_proxy != target_spec
                or (mode == "direct") != sess.explicit_direct_proxy
            )
            if need_switch:
                await sess.switch_proxy(
                    target_spec,
                    apply_scope="all",
                    preserve_state=True,
                    reopen_url=False,
                )
        report = await sess.recon_page(url=req.url, wait_until=req.waitUntil, settle_ms=req.settleMs)
        report["proxy"] = sess.active_browser_proxy.to_summary_dict() if sess.active_browser_proxy else None
        await hub.broadcast(
            sess.session_id,
            {
                "event": "viewport.frame",
                "runId": "recon",
                "sessionId": sess.session_id,
                "pageUrl": report["dom"].get("url", ""),
                "pageVersion": report["pageVersion"],
                "screenshotBase64": report.get("screenshotBase64"),
                "timestamp": utc_now_iso(),
            },
        )
        return report

    @app.post("/sessions/{session_id}/test-locator")
    async def session_test_locator(session_id: str, req: LocatorTestRequest, sess: BrowserSession = Depends(active_session)) -> dict[str, Any]:
        res = await sess.test_locator(req.locator, capture_screenshot=req.captureScreenshot)
        if res.screenshotBase64:
            await hub.broadcast(
                sess.session_id,
                {
                    "event": "viewport.frame",
                    "runId": "locator_test",
                    "sessionId": sess.session_id,
                    "pageUrl": sess.current_page.url,
                    "screenshotBase64": res.screenshotBase64,
                    "timestamp": utc_now_iso(),
                },
            )
        return res.model_dump()

    @app.post("/sessions/{session_id}/inspect-dom")
    async def session_inspect_dom(
        session_id: str,
        req: InspectDomRequest,
        sess: BrowserSession = Depends(active_session),
    ) -> dict[str, Any]:
        return await sess.inspect_dom(
            selector=req.selector,
            max_depth=req.maxDepth,
            max_children=req.maxChildren,
            max_nodes=req.maxNodes,
            include_attributes=req.includeAttributes,
            frame_chain=req.frameChain,
        )

    @app.post("/sessions/{session_id}/inspect-api")
    async def session_inspect_api(
        session_id: str,
        req: InspectApiRequest,
        sess: BrowserSession = Depends(active_session),
    ) -> dict[str, Any]:
        return sess.inspect_captured_apis(
            url_pattern=req.urlPattern,
            include_sample=req.includeSample,
            limit=req.limit,
        )

    @app.post("/sessions/{session_id}/interact")
    async def session_interact_probe(
        session_id: str,
        req: InteractProbeRequest,
        sess: BrowserSession = Depends(active_session),
    ) -> dict[str, Any]:
        res = await sess.interact_probe(
            action_type=req.actionType,
            strategy=req.strategy,
            selector=req.selector,
            role_name=req.roleName,
            has_text=req.hasText,
            text=req.text,
            press_enter=req.pressEnter,
            url=req.url,
            wait_ms=req.waitMs,
            frame_chain=req.frameChain,
        )
        if res.get("ok"):
            with suppress(Exception):
                shot = await sess.capture_viewport_base64(quality=75)
                if shot:
                    await hub.broadcast(
                        sess.session_id,
                        {
                            "event": "viewport.frame",
                            "runId": "interact",
                            "sessionId": sess.session_id,
                            "pageUrl": sess.current_page.url,
                            "pageVersion": sess.page_version,
                            "screenshotBase64": shot,
                            "timestamp": utc_now_iso(),
                        },
                    )
        return res

    @app.post("/sessions/{session_id}/pick-element")
    async def session_pick_element(session_id: str, req: PickElementRequest) -> dict[str, Any]:
        async with hub.use_for_preview(session_id, create=False) as sess:
            if sess is None:
                raise HTTPException(status_code=409, detail="浏览器现场已回收，请重新打开页面或试跑。")
            page_version_check(sess, req.pageVersion)
            await verify_viewport(sess, req.viewport)
            picked = await sess.pick_element(
                req.x, req.y, include_attributes=req.includeAttributes, collection=req.collection,
                relative_to=req.relativeTo, relative_frame_chain=req.frameChain, relative_strategy=req.relativeStrategy,
                navigation=req.navigation, discover=req.discover is not None,
            )
            page_version_check(sess, req.pageVersion)
            await verify_viewport(sess, req.viewport)
            if req.discover and (not picked or picked["cssSelector"] != req.discover.selector
                                 or picked["frameChain"] != req.discover.frameChain):
                raise HTTPException(409, "选中的元素已变化，请重新点选后再查找。")
            return {"element": picked}

    @app.post("/sessions/{session_id}/picker-preview")
    async def prepare_picker_preview(session_id: str, req: PickerPreviewRequest, sess: BrowserSession = Depends(active_session)) -> dict[str, Any]:
        page = await sess.ensure_started()
        if page.url in ("", "about:blank") or page.url.startswith("chrome-error:"):
            navigation = picker_navigation(req.workflow, req.nodeId)
            if navigation is None:
                raise HTTPException(status_code=422, detail="没有可用于点选的上游页面导航。请配置导航节点，或在上方打开网址。")
            history = hub.step_histories.get(session_id)
            scope = ExecutionScope(
                inputs=history.inputs if history and history.workflow_id == req.workflow.id else None,
                input_schema=req.workflow.inputs,
                state_store=StateStore(req.workflow.stateSchema),
            )
            try:
                target = resolve_navigation_url(navigation.config.get("url"), scope, page.url)
                referer = str(resolve_value(navigation.config.get("referer", ""), scope) or "").strip()
                sess.browser_revision += 1
                await page.goto(target, wait_until="domcontentloaded",
                                timeout=min(navigation.policy.timeoutMs, 35000), referer=referer or None)
            except (ValueError, PlaywrightError) as exc:
                raise HTTPException(status_code=422, detail=f"无法打开「{navigation.label}」的页面：{str(exc).splitlines()[0]}") from exc
        result = {"url": page.url, "pageVersion": sess.page_version}
        if req.captureScreenshot:
            result["screenshotBase64"] = await sess.capture_viewport_base64(quality=78)
        return result

    def _is_managed_session_id(session_id: str) -> bool:
        return session_id.startswith(("task_", "dry_"))

    @app.post("/sessions/{session_id}/preview-navigate")
    async def preview_navigate(session_id: str, req: PreviewNavigateRequest) -> dict[str, Any]:
        target = req.url.strip()
        if not target.startswith(("http://", "https://", "file://")):
            raise HTTPException(422, "请输入完整的网页地址。")
        managed = _is_managed_session_id(session_id)
        try:
            async with hub.use_for_preview(
                session_id,
                create=not managed,
                require_awaiting_human=managed,
            ) as sess:
                if sess is None:
                    raise HTTPException(409, "浏览器现场尚未启动或已回收，请重新打开页面或试跑。")
                await sess.cancel_preview_pointer()
                page = await sess.ensure_started()
                try:
                    await page.goto(target, wait_until="commit", timeout=15000)
                except PlaywrightError as exc:
                    raise HTTPException(422, f"无法打开网页：{str(exc).splitlines()[0]}") from exc
                return {"url": page.url, "pageVersion": sess.page_version}
        except PermissionError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/sessions/{session_id}/preview-action")
    async def preview_action(session_id: str, req: PreviewActionRequest) -> dict[str, Any]:
        if req.action in ("down", "up", "cancel") and not req.gestureId:
            raise HTTPException(422, "鼠标操作缺少手势标识。")
        managed = _is_managed_session_id(session_id)
        try:
            async with hub.use_for_preview(
                session_id,
                create=(req.action == "home" and not managed),
                require_awaiting_human=managed,
            ) as sess:
                if sess is None:
                    raise HTTPException(409, "浏览器现场尚未启动或已回收，请重新打开页面或试跑。")
                if req.action not in ("up", "cancel"):
                    page_version_check(sess, req.pageVersion)
                if req.action in ("click", "down"):
                    await verify_viewport(sess, req.viewport)
                    page_version_check(sess, req.pageVersion)
                if req.action not in ("move", "leave", "cancel"):
                    sess.browser_revision += 1
                try:
                    await sess.perform_preview_action(
                        req.action, req.x, req.y, req.deltaX, req.deltaY,
                        inputs=[(entry.kind, entry.value) for entry in req.inputs],
                        gesture_id=req.gestureId,
                    )
                except PlaywrightError as exc:
                    raise HTTPException(422, f"网页操作失败：{str(exc).splitlines()[0]}") from exc
                try:
                    result = {"url": sess.current_page.url, "pageVersion": sess.page_version}
                except RuntimeError:
                    if req.action in ("up", "cancel"):
                        return {"url": "", "pageVersion": None}
                    raise
                if req.action in ("back", "forward", "home", "reload"):
                    result.update(await sess.preview_navigation())
                if req.captureScreenshot:
                    result["screenshotBase64"] = await sess.capture_viewport_base64(quality=78)
                return result
        except PermissionError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/sessions/{session_id}/step")
    async def session_run_step(session_id: str, req: StepRunRequest, sess: BrowserSession = Depends(active_session)) -> dict[str, Any]:
        workflow = GFlowWorkflow.model_validate(req.workflow)
        if req.sampleLimit is not None:
            node = next((node for node in workflow.nodes if node.id == req.nodeId), None)
            if not node or node.type != "extract.structured":
                raise HTTPException(status_code=422, detail="字段预览需要结构化提取节点。")

        async def _forward(evt: ActuatorEvent) -> None:
            await hub.broadcast(sess.session_id, evt.model_dump())

        runner = ActuatorRunner(
            headless=sess.headless,
            artifact_dir=str(hub.artifact_dir),
            on_event=_forward if req.sampleLimit is None else None,
            capture_step_frames=req.sampleLimit is None,
            capture_step_screenshots=_resolve_step_screenshots(req.captureStepScreenshots, req.sampleLimit is None),
            capture_step_inputs=True,
            preview_limit=req.sampleLimit,
            node_packages=registry.packages,
            node_manager=node_manager,
            human_checkpoints=hub.human_checkpoints,
            allow_output_delivery=False,
            dry_run=True,
            proxy_context=_build_proxy_context(),
        )
        try:
            if req.sampleLimit is not None or req.priorOutputs:
                trace = await runner.run_single_step(workflow, req.nodeId, sess, req.inputs, req.priorOutputs)
                traces, reused = [trace], False
            else:
                history = hub.step_histories.get(session_id)
                if (history is None or history.workflow_id != workflow.id
                    or (req.inputs is not None and req.inputs != history.inputs)):
                    history = hub.step_histories[session_id] = StepHistory(workflow.id, req.inputs or {})
                trace, traces, reused = await runner.run_through_step(workflow, req.nodeId, sess, history)
                if runner.checkpoints:
                    saved = hub.checkpoints.setdefault(session_id, {})
                    saved.update(runner.checkpoints)
                    hub.retain_checkpoint(session_id)
                    while len(saved) > 20:
                        saved.pop(next(iter(saved)))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        try:
            url, version = sess.current_page.url, sess.page_version
        except RuntimeError:
            url, version = "", None
        shot = await sess.capture_viewport_base64(quality=75) if req.sampleLimit is None else None
        return {
            "trace": trace.model_dump(),
            "traces": [step.model_dump() for step in traces],
            "reusedContext": reused,
            "screenshotBase64": shot,
            "pageUrl": url,
            "pageVersion": version,
        }

    async def execute_workflow(req: WorkflowRunRequest, on_event=None) -> dict[str, Any]:

        async def _forward(evt: ActuatorEvent) -> None:
            if on_event:
                await on_event(evt)
            if req.sessionId and (on_event is None or req.requestId is None):
                await hub.broadcast(req.sessionId, evt.model_dump())

        workflow = GFlowWorkflow.model_validate(req.workflow)
        is_full_run = req.sampleLimit is None
        deliver_outputs = is_full_run if req.allowOutputDelivery is None else bool(req.allowOutputDelivery)
        is_dry_run = (not deliver_outputs) if req.dryRun is None else bool(req.dryRun)
        if is_dry_run:
            deliver_outputs = False
        emit_ctx = emit_context_factory(workflow, "studio") if (deliver_outputs and emit_context_factory) else None

        runner = ActuatorRunner(
            headless=req.headless,
            artifact_dir=str(hub.artifact_dir),
            on_event=_forward,
            capture_step_frames=req.captureStepFrames,
            capture_step_screenshots=_resolve_step_screenshots(req.captureStepScreenshots, req.captureStepFrames),
            max_iterations_cap=req.maxIterationsCap if is_full_run else min(req.maxIterationsCap or req.sampleLimit, req.sampleLimit),
            capture_step_inputs=req.captureStepInputs,
            preview_limit=req.sampleLimit,
            node_packages=registry.packages,
            node_manager=node_manager,
            human_checkpoints=hub.human_checkpoints,
            auto_skip_human_checkpoint=req.autoSkipHumanCheckpoints,
            allow_output_delivery=deliver_outputs,
            dry_run=is_dry_run,
            emit_context=emit_ctx,
            proxy_context=_build_proxy_context(),
        )
        request_id = req.requestId
        if request_id:
            if request_id in hub.runners:
                raise HTTPException(status_code=409, detail="这个运行请求已启动。")
            task = asyncio.current_task()
            assert task is not None
            hub.runners[request_id] = (runner, task)
        try:
            if req.sessionId:
                needs_browser = workflow_requires_browser(workflow)
                async with hub.use(req.sessionId, headless=req.headless, require_browser=needs_browser) as sess:
                    runner.step_history = StepHistory(workflow.id, req.inputs)
                    hub.step_histories[sess.session_id] = runner.step_history
                    result = await runner.run(workflow, inputs=req.inputs, session=sess)
                    if req.captureStepInputs:
                        hub.checkpoints[sess.session_id] = runner.checkpoints
                        if runner.checkpoints:
                            hub.retain_checkpoint(sess.session_id)
            else:
                result = await runner.run(workflow, inputs=req.inputs)
            return result.model_dump()
        finally:
            if request_id:
                hub.runners.pop(request_id, None)

    @app.post("/runs")
    async def run_workflow_sync(req: WorkflowRunRequest) -> dict[str, Any]:
        return await execute_workflow(req)

    @app.post("/runs/{request_id}/stop")
    async def stop_workflow(request_id: str) -> dict[str, bool]:
        active = hub.runners.get(request_id)
        if active is None:
            return {"stopping": False}
        runner, task = active
        if not task.cancelling():
            runner.request_stop()
            task.cancel()
        return {"stopping": True}

    @app.post("/sessions/{session_id}/replay-step")
    async def replay_step(session_id: str, req: ReplayStepRequest, sess: BrowserSession = Depends(existing_session)) -> dict[str, Any]:
        checkpoint = hub.checkpoints.get(session_id, {}).get(req.checkpointId)
        if checkpoint is None:
            raise HTTPException(status_code=404, detail="步骤检查点不存在，请重新试跑。")

        async def forward(evt: ActuatorEvent) -> None:
            await hub.broadcast(session_id, evt.model_dump())

        runner = ActuatorRunner(
            on_event=forward,
            capture_step_frames=True,
            capture_step_screenshots=_resolve_step_screenshots(None, True),
            capture_step_inputs=True,
            artifact_dir=artifact_dir, node_packages=registry.packages,
            node_manager=node_manager, human_checkpoints=hub.human_checkpoints,
            allow_output_delivery=False,
            dry_run=True,
            proxy_context=_build_proxy_context(),
        )
        try:
            trace, recovery = await runner.replay_single_step(req.workflow, req.nodeId, sess, checkpoint)
        except StepReplayError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"trace": trace.model_dump(exclude={"checkpointId"}), "pageRecovery": recovery}

    @app.post("/runs/stream")
    async def run_workflow_stream(req: WorkflowRunRequest) -> EventSourceResponse:
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        async def _on_evt(evt: ActuatorEvent) -> None:
            payload = evt.model_dump()
            await queue.put({"event": "trace", "data": json.dumps(payload, ensure_ascii=False, default=str)})

        async def _bg_run() -> None:
            try:
                res = await execute_workflow(req, on_event=_on_evt)
                await queue.put({"event": "result", "data": json.dumps(res, ensure_ascii=False, default=str)})
            except Exception as exc:
                await queue.put({"event": "error", "data": json.dumps({"error": str(exc)}, ensure_ascii=False)})
            finally:
                await queue.put(None)

        asyncio.create_task(_bg_run())

        async def _gen():
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item

        return EventSourceResponse(_gen(), ping=5)

    @app.websocket("/ws/preview/{session_id}")
    async def preview_ws(websocket: WebSocket, session_id: str, mini: bool = False) -> None:
        await websocket.accept()
        stream = preview_streams.get(session_id)
        if stream is None:
            stream = preview_streams[session_id] = PreviewStream(lambda: hub.sessions.get(session_id))
        queue = stream.subscribe(interactive=not mini)
        event_queue = hub.subscribe_preview_events(session_id)
        acknowledged = asyncio.Event()
        send_lock = asyncio.Lock()

        async def _send_json(payload: dict[str, Any]) -> None:
            async with send_lock:
                await websocket.send_json(payload)

        async def _send_bytes(data: bytes) -> None:
            async with send_lock:
                await websocket.send_bytes(data)

        async def receive() -> None:
            while True:
                msg = await websocket.receive_text()
                if msg == "frame.ack":
                    acknowledged.set()
                elif msg == "ping":
                    await _send_json({"type": "pong"})

        async def send_frames() -> None:
            await _send_json({"type": "ready"})
            if active_cp := hub.active_preview_checkpoints.get(session_id):
                await _send_json({"type": "checkpoint.waiting", "checkpoint": dict(active_cp)})
            while True:
                packet = await queue.get()
                if packet is None:
                    await _send_json({"type": "empty"})
                else:
                    acknowledged.clear()
                    await _send_bytes(packet)
                    await asyncio.wait_for(acknowledged.wait(), timeout=6)
                    if mini:
                        await asyncio.sleep(1 / 8)

        async def send_events() -> None:
            while True:
                evt = await event_queue.get()
                await _send_json(evt)

        tasks = [
            asyncio.create_task(receive()),
            asyncio.create_task(send_frames()),
            asyncio.create_task(send_events()),
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            # Keep cleanup running when the ASGI connection is cancelled during disconnect.
            with CancelScope(shield=True):
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                hub.unsubscribe_preview_events(session_id, event_queue)
                await stream.unsubscribe(queue)
                if not stream.subscribers:
                    preview_streams.pop(session_id, None)
                with suppress(RuntimeError, WebSocketDisconnect, OSError):
                    await websocket.close()

    @app.websocket("/ws/sessions/{session_id}")
    async def session_ws(websocket: WebSocket, session_id: str) -> None:
        await websocket.accept()
        hub.subscribe(session_id, websocket)
        switched_workflow = False
        try:
            await websocket.send_json({"event": "browser.snapshot", **await snapshot(session_id)})
            while True:
                msg = await websocket.receive_text()
                if msg == "ping":
                    await websocket.send_json({"event": "pong"})
        except WebSocketDisconnect as exc:
            switched_workflow = exc.code == 4001
        finally:
            hub.unsubscribe(session_id, websocket, switched_workflow=switched_workflow)

    @app.get("/artifacts/{artifact_id}")
    async def serve_artifact(artifact_id: str) -> FileResponse:
        safe_name = Path(artifact_id).name
        target = hub.artifact_dir / safe_name
        if not target.exists():
            raise HTTPException(status_code=404, detail="Artifact not found")
        return FileResponse(target)

    return app


app = create_actuator_app()
