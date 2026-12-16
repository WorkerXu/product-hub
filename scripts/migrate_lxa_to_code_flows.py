#!/usr/bin/env python3
# @desc: 将线上雷小安工作流安全幂等迁移为 Code Flow + shared.lxa_client + lxa_api 加密凭据
# @risk: write
"""Idempotent, fail-safe CLI migration tool for LeiXiaoAn (雷小安) workflows.

Primary active production rules (2):
  - wf_1277057711ff (雷小安分类品牌系列同步)
  - wf_779e4bec9626 (雷小安商品全量与新品增量同步, including v5 trialMode)

Optional legacy rule (only migrated if already present on target; NEVER newly created):
  - wf_37646e056fc9 (雷小安新品增量同步)

Usage:
  # Preview planned changes (no mutation):
  uv run python scripts/migrate_lxa_to_code_flows.py --api-base http://127.0.0.1:8765 --dry-run

  # Safe production apply (requires explicit backup file; refuses to overwrite existing backup):
  uv run python scripts/migrate_lxa_to_code_flows.py \\
      --api-base http://127.0.0.1:8765 \\
      --require-engine mysql \\
      --backup-file ./lxa_backup.json \\
      --migrate-secrets-from-data-dir /path/to/product-hub-data \\
      --seed-dedupe \\
      --apply
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (REPO_ROOT, REPO_ROOT / "actuator" / "src"):
    if _p.exists() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from backend.code_flow_schema import normalize_code_flow_workflow
from backend.code_flow_security import is_masked_placeholder
from backend.lxa_migration_defs import (
    LXA_ACTIVE_RULE_IDS,
    LXA_CLIENT_CODE,
    LXA_OPTIONAL_LEGACY_RULE_IDS,
    LXA_SECRET_PLACEHOLDER_FIELDS,
    LXA_SECRET_PROFILE_NAME,
    LXA_SHARED_MODULE_DESCRIPTION,
    LXA_SHARED_MODULE_NAME,
    build_lxa_code_flow_workflows,
    build_optional_lxa_legacy_workflows,
)
from backend.store import DesktopStore
from geefox_actuator.engine.nodes.cache_nodes import _build_cache_key, _open_cache_backend
from geefox_actuator.node_manager import NodeManagerStore


_REQUIRED_LXA_SECRET_FIELDS: tuple[str, ...] = ("accessToken", "signKey", "decryptKey")
_EXTRACTABLE_LXA_SCHEDULE_FIELDS: tuple[str, ...] = (
    "accessToken",
    "signKey",
    "decryptKey",
    "registrationId",
)
_SCRUB_LXA_SCHEDULE_FIELDS: tuple[str, ...] = ("accessToken", "signKey", "decryptKey")
_LXA_DATASET_TO_DEDUPE_NS: dict[str, str] = {
    "lxa_market_products": "dataset:lxa_market_products",
    "lxa_categories": "lxa_dim_v2_categories",
    "lxa_brands": "lxa_dim_v2_brands",
    "lxa_series": "lxa_dim_v2_series",
}


_CSRF_COOKIE_NAME = "ph_csrf_token"
_CSRF_HEADER_NAME = "X-Product-Hub-CSRF"
_CSRF_RETRY_CODES = frozenset({"csrf_token_invalid", "csrf_subject_mismatch"})


def _get_cookie_value(cookies: httpx.Cookies, name: str) -> str | None:
    value: str | None = None
    for cookie in cookies.jar:
        if cookie.name == name:
            value = cookie.value
    return value


def _set_single_cookie(cookies: httpx.Cookies, name: str, value: str) -> None:
    cookies.delete(name)
    cookies.set(name, value)


def _ensure_csrf_token(client: httpx.Client, *, force: bool = False) -> str | None:
    if not force:
        existing = _get_cookie_value(client.cookies, _CSRF_COOKIE_NAME)
        if existing:
            return existing
    for endpoint in ("/desktop/csrf-token", "/desktop/product-intel/csrf-token"):
        resp = client.get(endpoint)
        if resp.status_code == 404:
            continue
        if not resp.is_success:
            return None
        token = _get_cookie_value(resp.cookies, _CSRF_COOKIE_NAME) or _get_cookie_value(
            client.cookies, _CSRF_COOKIE_NAME
        )
        if not token:
            try:
                payload = resp.json()
                if isinstance(payload, dict) and isinstance(payload.get("csrfToken"), str):
                    token = payload["csrfToken"]
            except Exception:
                token = None
        if token:
            _set_single_cookie(client.cookies, _CSRF_COOKIE_NAME, token)
            return token
        return None
    return None


def _request_with_csrf(client: httpx.Client, method: str, path: str, **kwargs: Any) -> httpx.Response:
    base_headers = dict(kwargs.pop("headers", None) or {})
    for attempt in range(2):
        token = _ensure_csrf_token(client, force=attempt > 0)
        req_headers = dict(base_headers)
        if token:
            _set_single_cookie(client.cookies, _CSRF_COOKIE_NAME, token)
            req_headers[_CSRF_HEADER_NAME] = token
            req_headers["X-Requested-With"] = "fetch"
        resp = client.request(method, path, headers=req_headers or None, **kwargs)
        if attempt == 0 and resp.status_code == 403:
            try:
                detail = resp.json().get("detail")
                code = detail.get("code") if isinstance(detail, dict) else None
            except Exception:
                code = None
            if code in _CSRF_RETRY_CODES:
                continue
        return resp
    return resp  # pragma: no cover


def _build_auth(user: str | None, password_file: str | None) -> httpx.BasicAuth | None:
    if not user and not password_file:
        return None
    if not user or not password_file:
        raise ValueError("必须同时指定 --basic-auth-user 和 --basic-auth-password-file。")
    pw_path = Path(password_file).expanduser()
    if not pw_path.is_file():
        raise ValueError(f"找不到密码文件：{pw_path}")
    password = pw_path.read_text(encoding="utf-8").strip()
    return httpx.BasicAuth(username=user, password=password)


def _write_backup_file(
    backup_path: Path,
    payload: dict[str, Any],
    *,
    overwrite_backup: bool = False,
) -> None:
    resolved = backup_path.expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if overwrite_backup else os.O_EXCL)
    fd = os.open(str(resolved), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
    except Exception:
        raise


def _workflows_equal(existing_rule: dict[str, Any], target_workflow: dict[str, Any]) -> bool:
    if str(existing_rule.get("flowKind") or "graph") != "code":
        return False
    existing_wf = existing_rule.get("workflow")
    if not isinstance(existing_wf, dict) or existing_wf.get("kind") != "code_flow":
        return False
    try:
        norm_existing = normalize_code_flow_workflow(existing_wf, validate_syntax=False)
        norm_target = normalize_code_flow_workflow(target_workflow, validate_syntax=False)
    except Exception:
        return False
    return norm_existing == norm_target


def migrate_schedule_secrets(data_dir: Path, *, apply: bool = False) -> dict[str, Any]:
    """Extract LXA credentials from scheduled_jobs.inputs_json -> encrypted lxa_api -> scrub schedules."""
    store = DesktopStore(Path(data_dir).expanduser().resolve())
    lxa_rule_set = set(LXA_ACTIVE_RULE_IDS) | set(LXA_OPTIONAL_LEGACY_RULE_IDS)
    sched_payload = store.list_schedules(include_secrets=True)
    schedules = sched_payload.get("schedules") or [] if isinstance(sched_payload, dict) else list(sched_payload or [])

    existing_profile: dict[str, Any] | None = None
    existing_raw_fields: dict[str, str] = {}
    try:
        existing_profile = store.get_secret_profile(LXA_SECRET_PROFILE_NAME)
        existing_raw_fields = store.resolve_secret_profile(LXA_SECRET_PROFILE_NAME)
    except KeyError:
        existing_profile = None
        existing_raw_fields = {}

    extracted_fields: dict[str, str] = {}
    schedules_to_scrub: list[tuple[str, dict[str, Any], list[str]]] = []

    for sched in schedules:
        rid = str(sched.get("ruleId") or "")
        inputs = sched.get("inputs") if isinstance(sched.get("inputs"), dict) else {}
        has_lxa_secret = any(
            k in inputs and str(inputs.get(k) or "").strip() != ""
            for k in _SCRUB_LXA_SCHEDULE_FIELDS
        )
        if rid not in lxa_rule_set and not has_lxa_secret:
            continue

        for field_name in _EXTRACTABLE_LXA_SCHEDULE_FIELDS:
            raw_val = str(inputs.get(field_name) or "").strip()
            if raw_val and not is_masked_placeholder(raw_val):
                extracted_fields.setdefault(field_name, raw_val)

        present_secret_keys = [k for k in _SCRUB_LXA_SCHEDULE_FIELDS if k in inputs]
        if present_secret_keys:
            cleaned_inputs = {k: v for k, v in inputs.items() if k not in _SCRUB_LXA_SCHEDULE_FIELDS}
            schedules_to_scrub.append((str(sched["id"]), cleaned_inputs, present_secret_keys))

    merged_fields: dict[str, str] = {}
    preserved_existing: list[str] = []
    populated_from_schedules: list[str] = []
    for field_name in _EXTRACTABLE_LXA_SCHEDULE_FIELDS:
        cur_val = str(existing_raw_fields.get(field_name) or "").strip()
        if cur_val and not is_masked_placeholder(cur_val):
            merged_fields[field_name] = cur_val
            preserved_existing.append(field_name)
        elif field_name in extracted_fields:
            merged_fields[field_name] = extracted_fields[field_name]
            populated_from_schedules.append(field_name)
        else:
            merged_fields[field_name] = ""

    missing_required = [
        f for f in _REQUIRED_LXA_SECRET_FIELDS if not str(merged_fields.get(f) or "").strip()
    ]

    summary: dict[str, Any] = {
        "dataDir": str(store.data_dir),
        "profileName": LXA_SECRET_PROFILE_NAME,
        "existingProfileFound": existing_profile is not None,
        "preservedExistingFields": preserved_existing,
        "populatedFromSchedules": populated_from_schedules,
        "missingRequiredFields": missing_required,
        "schedulesToScrub": [
            {"scheduleId": sid, "scrubbedKeys": keys}
            for sid, _, keys in schedules_to_scrub
        ],
        "applied": False,
    }

    if not apply:
        return summary

    if missing_required:
        raise RuntimeError(
            f"Cannot complete schedule secret migration: lxa_api is missing required fields {missing_required}. "
            "Configure them in lxa_api before scrubbing schedules."
        )

    saved_profile = store.save_secret_profile(
        LXA_SECRET_PROFILE_NAME,
        description=(
            existing_profile.get("description")
            if existing_profile and existing_profile.get("description")
            else "雷小安 API 凭据（由定时任务自动迁移加密保存）"
        ),
        fields=merged_fields,
    )
    configured = set(saved_profile.get("configuredFields") or [])
    still_missing = [f for f in _REQUIRED_LXA_SECRET_FIELDS if f not in configured]
    if still_missing:
        raise RuntimeError(
            f"Verification failed: lxa_api configuredFields is missing required fields {still_missing}"
        )

    scrubbed_ids: list[str] = []
    for sched_id, cleaned_inputs, _ in schedules_to_scrub:
        store.update_schedule_inputs_raw(sched_id, cleaned_inputs)
        scrubbed_ids.append(sched_id)

    summary["applied"] = True
    summary["configuredFields"] = sorted(configured)
    summary["scrubbedScheduleIds"] = scrubbed_ids
    return summary


async def _seed_cache_namespaces(
    node_manager: NodeManagerStore,
    keys_by_ns: dict[str, list[str]],
) -> dict[str, int]:
    seeded: dict[str, int] = {}
    prof, backend = _open_cache_backend(node_manager, "")
    try:
        prefix = str((prof.get("values") or {}).get("keyPrefix") or "geefox")
        for ns, keys in keys_by_ns.items():
            unique_keys = list(dict.fromkeys(k for k in keys if k))
            count = 0
            for offset in range(0, len(unique_keys), 1000):
                batch = unique_keys[offset : offset + 1000]
                entries = [(_build_cache_key(prefix, ns, k, hash_key=True), True, 0) for k in batch]
                flags = await backend.set_many(entries, if_absent=False)
                count += sum(1 for f in flags if f)
            seeded[ns] = count
    finally:
        await backend.close()
    return seeded


def seed_lxa_dedupe_and_merge_duplicates(data_dir: Path, *, apply: bool = False) -> dict[str, Any]:
    """Merge legacy cross-rule duplicate rows in emitted_records and seed LXA dedupe cache namespaces."""
    resolved_dir = Path(data_dir).expanduser().resolve()
    store = DesktopStore(resolved_dir)
    tbl = store._db.t("emitted_records")  # noqa: SLF001
    datasets = tuple(_LXA_DATASET_TO_DEDUPE_NS.keys())
    placeholders = ",".join("?" for _ in datasets)

    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    with store._lock, closing(store._connect()) as conn:  # noqa: SLF001
        rows = conn.execute(
            f"""
            SELECT id, rule_id, dataset_name, business_key, dedup_scope_key,
                   payload_json, cache_refs_json, emitted_at
            FROM {tbl}
            WHERE dataset_name IN ({placeholders})
              AND business_key IS NOT NULL
              AND business_key != ''
            ORDER BY emitted_at DESC, id DESC
            """,
            datasets,
        ).fetchall()
        for row in rows:
            item = {
                "id": str(row["id"]),
                "rule_id": str(row["rule_id"] or ""),
                "dataset_name": str(row["dataset_name"]),
                "business_key": str(row["business_key"]),
                "dedup_scope_key": str(row["dedup_scope_key"] or ""),
                "payload_json": str(row["payload_json"] or "{}"),
                "cache_refs_json": str(row["cache_refs_json"] or "[]"),
            }
            groups.setdefault((item["dataset_name"], item["business_key"]), []).append(item)

    duplicate_rows_to_delete: list[str] = []
    rows_to_update: list[tuple[str, str]] = []  # (id, merged_cache_refs_json)
    scope_only_to_normalize: list[str] = []
    keys_by_ns: dict[str, list[str]] = {ns: [] for ns in _LXA_DATASET_TO_DEDUPE_NS.values()}

    for (ds_name, bkey), group_rows in groups.items():
        keeper = group_rows[0]
        ns = _LXA_DATASET_TO_DEDUPE_NS[ds_name]

        # Seed key: products use business_key (`product:<id>`); dimensions use payload.cache_key (fallback business_key)
        seed_key = bkey
        if ds_name != "lxa_market_products":
            try:
                payload_obj = json.loads(keeper["payload_json"])
                if isinstance(payload_obj, dict) and str(payload_obj.get("cache_key") or "").strip():
                    seed_key = str(payload_obj["cache_key"]).strip()
            except Exception:
                pass
        keys_by_ns[ns].append(seed_key)

        if len(group_rows) > 1:
            merged_refs: list[dict[str, Any]] = []
            seen_ref_keys: set[tuple[str, str]] = set()
            for r in group_rows:
                try:
                    refs = json.loads(r["cache_refs_json"])
                    if isinstance(refs, list):
                        for ref in refs:
                            if isinstance(ref, dict):
                                sig = (str(ref.get("namespace") or ""), str(ref.get("key") or ""))
                                if sig not in seen_ref_keys:
                                    seen_ref_keys.add(sig)
                                    merged_refs.append(ref)
                except Exception:
                    pass
            rows_to_update.append((keeper["id"], json.dumps(merged_refs, ensure_ascii=False)))
            for dup in group_rows[1:]:
                duplicate_rows_to_delete.append(dup["id"])
        elif keeper["dedup_scope_key"] != "__dataset__":
            scope_only_to_normalize.append(keeper["id"])

    summary: dict[str, Any] = {
        "dataDir": str(resolved_dir),
        "duplicateRowsToMerge": len(duplicate_rows_to_delete),
        "scopeRowsToNormalize": len(scope_only_to_normalize),
        "dedupeKeysByNamespace": {ns: len(keys) for ns, keys in keys_by_ns.items()},
        "applied": False,
    }

    if not apply:
        return summary

    with store._lock, closing(store._connect()) as conn, conn:  # noqa: SLF001
        for dup_id in duplicate_rows_to_delete:
            conn.execute(f"DELETE FROM {tbl} WHERE id = ?", (dup_id,))
        for keeper_id, merged_refs_json in rows_to_update:
            conn.execute(
                f"UPDATE {tbl} SET dedup_scope_key = '__dataset__', cache_refs_json = ? WHERE id = ?",
                (merged_refs_json, keeper_id),
            )
        for keeper_id in scope_only_to_normalize:
            conn.execute(
                f"UPDATE {tbl} SET dedup_scope_key = '__dataset__' WHERE id = ?",
                (keeper_id,),
            )

    node_manager = NodeManagerStore(resolved_dir / "artifacts" / "node-manager")
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        seeded_counts = asyncio.run(_seed_cache_namespaces(node_manager, keys_by_ns))
    else:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as pool:
            seeded_counts = pool.submit(asyncio.run, _seed_cache_namespaces(node_manager, keys_by_ns)).result()
    summary["applied"] = True
    summary["mergedDuplicatesDeleted"] = len(duplicate_rows_to_delete)
    summary["normalizedScopeRows"] = len(scope_only_to_normalize)
    summary["seededCountsByNamespace"] = seeded_counts
    return summary


def run_migration(
    *,
    api_base: str,
    apply: bool = False,
    backup_file: Path | None = None,
    overwrite_backup: bool = False,
    require_engine: str | None = None,
    allow_create: bool = False,
    migrate_secrets_from_data_dir: Path | None = None,
    seed_dedupe_from_data_dir: Path | None = None,
    auth: httpx.BasicAuth | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    base_url = api_base.rstrip("/")
    active_workflows = build_lxa_code_flow_workflows(include_optional_legacy=False)
    optional_workflows = build_optional_lxa_legacy_workflows()

    plan: dict[str, Any] = {
        "apiBase": base_url,
        "mode": "apply" if apply else "dry-run",
        "backupFile": str(backup_file) if backup_file else None,
        "activeEngine": None,
        "sharedModule": {"name": LXA_SHARED_MODULE_NAME, "action": "upsert"},
        "secretProfile": {"name": LXA_SECRET_PROFILE_NAME, "action": "ensure_placeholder"},
        "rules": [],
        "optionalLegacyRules": [],
        "verified": False,
    }

    client_kwargs: dict[str, Any] = {
        "base_url": base_url,
        "timeout": 30.0,
        "trust_env": False,
    }
    if auth is not None:
        client_kwargs["auth"] = auth
    if transport is not None:
        client_kwargs["transport"] = transport

    with httpx.Client(**client_kwargs) as client:
        # 0. Inspect storage engine via /desktop/bootstrap
        boot_resp = client.get("/desktop/bootstrap")
        boot_resp.raise_for_status()
        boot_data = boot_resp.json() if boot_resp.content else {}
        storage_status = boot_data.get("storageStatus") if isinstance(boot_data, dict) else {}
        active_engine = str(
            (storage_status or {}).get("activeEngine")
            or (storage_status or {}).get("engine")
            or "unknown"
        ).strip().lower()
        plan["activeEngine"] = active_engine
        if require_engine is not None and require_engine.strip():
            expected_engine = require_engine.strip().lower()
            if active_engine != expected_engine:
                raise RuntimeError(
                    f"Target storage engine mismatch: expected '{expected_engine}', got '{active_engine}'."
                )

        # 1. Inspect shared module `lxa_client`
        existing_mod = client.get(f"/desktop/shared-modules/{LXA_SHARED_MODULE_NAME}")
        if existing_mod.status_code == 200:
            mod_data = existing_mod.json()
            plan["sharedModule"]["existingVersion"] = mod_data.get("version")
            same_code = (mod_data.get("code") or "").strip() == LXA_CLIENT_CODE.strip()
            same_desc = (mod_data.get("description") or "").strip() == LXA_SHARED_MODULE_DESCRIPTION.strip()
            plan["sharedModule"]["action"] = "unchanged" if (same_code and same_desc) else "update"
        elif existing_mod.status_code == 404:
            plan["sharedModule"]["existingVersion"] = None
            plan["sharedModule"]["action"] = "create"
        else:
            existing_mod.raise_for_status()

        # 2. Inspect `lxa_api` secret profile
        existing_sec = client.get(f"/desktop/secrets/{LXA_SECRET_PROFILE_NAME}")
        if existing_sec.status_code == 200:
            sec_data = existing_sec.json()
            plan["secretProfile"]["action"] = "preserve_existing"
            plan["secretProfile"]["existingFieldNames"] = sec_data.get("fieldNames") or []
            plan["secretProfile"]["configuredFields"] = sec_data.get("configuredFields") or []
        elif existing_sec.status_code == 404:
            plan["secretProfile"]["action"] = "create_placeholder"
            plan["secretProfile"]["placeholderFields"] = list(LXA_SECRET_PLACEHOLDER_FIELDS.keys())
            plan["secretProfile"]["configuredFields"] = []
        else:
            existing_sec.raise_for_status()

        # 3. Inspect primary active rules + optional legacy rules
        backed_up_rules: list[dict[str, Any]] = []
        existing_rules_by_id: dict[str, dict[str, Any]] = {}
        missing_active_rule_ids: list[str] = []
        target_workflows: list[dict[str, Any]] = []
        rule_action_by_id: dict[str, str] = {}

        for wf in active_workflows:
            rid = wf["id"]
            resp = client.get(f"/desktop/rules/{rid}")
            if resp.status_code == 200:
                cur_rule = resp.json()
                existing_rules_by_id[rid] = cur_rule
                backed_up_rules.append(cur_rule)
                action = "unchanged" if _workflows_equal(cur_rule, wf) else "update_to_code_flow"
                rule_action_by_id[rid] = action
                target_workflows.append(wf)
                plan["rules"].append({
                    "ruleId": rid,
                    "name": wf["name"],
                    "currentFlowKind": cur_rule.get("flowKind", "graph"),
                    "currentVersion": cur_rule.get("version"),
                    "action": action,
                })
            elif resp.status_code == 404:
                missing_active_rule_ids.append(rid)
                action = "create_code_flow" if allow_create else "blocked_missing_rule"
                rule_action_by_id[rid] = action
                if allow_create:
                    target_workflows.append(wf)
                plan["rules"].append({
                    "ruleId": rid,
                    "name": wf["name"],
                    "currentFlowKind": None,
                    "currentVersion": None,
                    "action": action,
                })
            else:
                resp.raise_for_status()

        for wf in optional_workflows:
            rid = wf["id"]
            resp = client.get(f"/desktop/rules/{rid}")
            if resp.status_code == 200:
                cur_rule = resp.json()
                existing_rules_by_id[rid] = cur_rule
                backed_up_rules.append(cur_rule)
                action = "unchanged" if _workflows_equal(cur_rule, wf) else "update_to_code_flow"
                rule_action_by_id[rid] = action
                target_workflows.append(wf)
                plan["optionalLegacyRules"].append({
                    "ruleId": rid,
                    "name": wf["name"],
                    "currentFlowKind": cur_rule.get("flowKind", "graph"),
                    "currentVersion": cur_rule.get("version"),
                    "action": action,
                })
            elif resp.status_code == 404:
                plan["optionalLegacyRules"].append({
                    "ruleId": rid,
                    "name": wf["name"],
                    "currentFlowKind": None,
                    "currentVersion": None,
                    "action": "skipped_absent_optional",
                })
            else:
                resp.raise_for_status()

        if not apply:
            if migrate_secrets_from_data_dir is not None:
                plan["scheduleSecretsMigration"] = migrate_schedule_secrets(
                    migrate_secrets_from_data_dir,
                    apply=False,
                )
            if seed_dedupe_from_data_dir is not None:
                plan["dedupeSeeding"] = seed_lxa_dedupe_and_merge_duplicates(
                    seed_dedupe_from_data_dir,
                    apply=False,
                )
            return plan

        # 4. Pre-mutation safety gates for --apply
        if backup_file is None:
            raise ValueError("--backup-file is mandatory when running with --apply.")
        if missing_active_rule_ids and not allow_create:
            raise RuntimeError(
                f"Refusing to create missing active LXA rule(s) on 404: {missing_active_rule_ids}. "
                "Pass --allow-create to explicitly create them."
            )

        # 5. Exclusively write backup BEFORE ANY mutation (refuses overwrite unless --overwrite-backup)
        backup_payload = {
            "backedUpAt": datetime.now(timezone.utc).isoformat(),
            "apiBase": base_url,
            "activeEngine": active_engine,
            "ruleIds": [wf["id"] for wf in target_workflows],
            "rules": backed_up_rules,
        }
        _write_backup_file(backup_file, backup_payload, overwrite_backup=overwrite_backup)
        plan["backedUpCount"] = len(backed_up_rules)

        # 6. Optional local schedule secrets migration & dedupe seeding (when running locally against data_dir)
        if migrate_secrets_from_data_dir is not None:
            sec_mig = migrate_schedule_secrets(migrate_secrets_from_data_dir, apply=True)
            plan["scheduleSecretsMigration"] = sec_mig
            plan["secretProfile"]["action"] = "migrated_from_schedules"
            plan["secretProfile"]["configuredFields"] = sec_mig.get("configuredFields") or []

        if seed_dedupe_from_data_dir is not None:
            plan["dedupeSeeding"] = seed_lxa_dedupe_and_merge_duplicates(
                seed_dedupe_from_data_dir,
                apply=True,
            )

        # 7. Idempotently upsert shared module `lxa_client` (skip PUT if unchanged)
        if plan["sharedModule"]["action"] != "unchanged":
            mod_put_body: dict[str, Any] = {
                "description": LXA_SHARED_MODULE_DESCRIPTION,
                "code": LXA_CLIENT_CODE,
            }
            if plan["sharedModule"].get("existingVersion") is not None:
                mod_put_body["expectedVersion"] = plan["sharedModule"]["existingVersion"]
            mod_resp = _request_with_csrf(client, "PUT", f"/desktop/shared-modules/{LXA_SHARED_MODULE_NAME}", json=mod_put_body)
            mod_resp.raise_for_status()
            saved_mod = mod_resp.json()
            plan["sharedModule"]["savedVersion"] = saved_mod.get("version")
        else:
            plan["sharedModule"]["savedVersion"] = plan["sharedModule"].get("existingVersion")

        # 8. Ensure `lxa_api` secret profile placeholder exists WITHOUT overwriting existing secrets
        if plan["secretProfile"]["action"] == "create_placeholder":
            sec_resp = _request_with_csrf(
                client,
                "PUT",
                f"/desktop/secrets/{LXA_SECRET_PROFILE_NAME}",
                json={
                    "name": LXA_SECRET_PROFILE_NAME,
                    "description": "雷小安 API 凭据（请在安全凭据页面填入真实 accessToken / signKey / decryptKey / registrationId）",
                    "fields": LXA_SECRET_PLACEHOLDER_FIELDS,
                },
            )
            sec_resp.raise_for_status()
            plan["secretProfile"]["savedId"] = sec_resp.json().get("id")

        # 9. Idempotently update (or create) target rules (skip PUT if unchanged so versions/snapshots stay clean)
        for wf in target_workflows:
            rid = wf["id"]
            if rule_action_by_id.get(rid) == "unchanged":
                continue
            existing = existing_rules_by_id.get(rid)
            put_body: dict[str, Any] = {"workflow": wf, "runtimeId": "rt_none"}
            if existing is not None and existing.get("version") is not None:
                put_body["expectedVersion"] = existing["version"]
            elif existing is None:
                put_body["expectedVersion"] = 0
            r_resp = _request_with_csrf(client, "PUT", f"/desktop/rules/{rid}", json=put_body)
            r_resp.raise_for_status()

        # 10. Verify read-back of shared module, secret profile, and all migrated rules
        verify_mod = client.get(f"/desktop/shared-modules/{LXA_SHARED_MODULE_NAME}")
        verify_mod.raise_for_status()
        vmod_json = verify_mod.json()
        assert vmod_json["name"] == LXA_SHARED_MODULE_NAME
        ref_ids = {ref["ruleId"] for ref in (vmod_json.get("referencedBy") or [])}
        for wf in target_workflows:
            rid = wf["id"]
            assert rid in ref_ids, f"Shared module lxa_client not linked to {rid}"

        verify_sec = client.get(f"/desktop/secrets/{LXA_SECRET_PROFILE_NAME}")
        verify_sec.raise_for_status()
        vsec_json = verify_sec.json()
        plan["secretProfile"]["verifiedConfiguredFields"] = vsec_json.get("configuredFields") or []
        if migrate_secrets_from_data_dir is not None:
            configured = set(vsec_json.get("configuredFields") or [])
            missing_req = [f for f in _REQUIRED_LXA_SECRET_FIELDS if f not in configured]
            if missing_req:
                raise RuntimeError(
                    f"Post-migration verification failed: lxa_api missing required configuredFields {missing_req}"
                )

        verified_rules: list[dict[str, Any]] = []
        for wf in target_workflows:
            rid = wf["id"]
            vr = client.get(f"/desktop/rules/{rid}")
            vr.raise_for_status()
            vr_json = vr.json()
            assert vr_json.get("flowKind") == "code", f"Rule {rid} was not migrated to flowKind='code'"
            assert vr_json.get("workflow", {}).get("kind") == "code_flow"
            verified_rules.append({
                "ruleId": rid,
                "name": vr_json.get("name"),
                "flowKind": vr_json.get("flowKind"),
                "version": vr_json.get("version"),
            })

        plan["verified"] = True
        plan["verifiedRules"] = verified_rules
        plan["verifiedSharedModuleVersion"] = vmod_json.get("version")
        return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Idempotently and safely migrate live LeiXiaoAn workflows to Code Flows + shared.lxa_client.",
    )
    parser.add_argument("--api-base", default="http://127.0.0.1:8765", help="Product Hub backend base URL")
    parser.add_argument("--basic-auth-user", default=None, help="Optional HTTP Basic Auth username")
    parser.add_argument("--basic-auth-password-file", default=None, help="Path to file containing HTTP Basic Auth password")
    parser.add_argument(
        "--backup-file",
        default=None,
        help="Path to save pre-migration JSON backup of existing rules (mandatory on --apply; exclusive by default)",
    )
    parser.add_argument(
        "--overwrite-backup",
        action="store_true",
        help="Allow overwriting an existing --backup-file (off by default to protect original graph backup)",
    )
    parser.add_argument(
        "--require-engine",
        default=None,
        help="Require target /desktop/bootstrap storageStatus.activeEngine to match (e.g. mysql or sqlite)",
    )
    parser.add_argument(
        "--allow-create",
        action="store_true",
        help="Allow creating missing active rules on 404 (disabled by default; legacy wf_37646e056fc9 is never created)",
    )
    parser.add_argument(
        "--migrate-secrets-from-data-dir",
        default=None,
        help="Local Product Hub data dir: extract plaintext LXA secrets from scheduled_jobs -> encrypt into lxa_api -> scrub schedules",
    )
    parser.add_argument(
        "--seed-dedupe",
        action="store_true",
        help="Seed LXA dedupe namespaces from emitted_records & merge legacy cross-rule duplicate rows (uses --seed-dedupe-from-data-dir or --migrate-secrets-from-data-dir)",
    )
    parser.add_argument(
        "--seed-dedupe-from-data-dir",
        default=None,
        help="Explicit local Product Hub data dir for seeding dedupe namespaces & merging legacy duplicate rows",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", action="store_true", help="Print planned changes without mutating (default)")
    mode_group.add_argument("--apply", action="store_true", help="Apply migration and verify read-back")
    args = parser.parse_args(argv)

    auth = _build_auth(args.basic_auth_user, args.basic_auth_password_file)
    backup_path = Path(args.backup_file) if args.backup_file else None
    secrets_dir = Path(args.migrate_secrets_from_data_dir) if args.migrate_secrets_from_data_dir else None
    dedupe_dir = (
        Path(args.seed_dedupe_from_data_dir)
        if args.seed_dedupe_from_data_dir
        else (secrets_dir if args.seed_dedupe else None)
    )
    if args.seed_dedupe and dedupe_dir is None:
        raise ValueError("--seed-dedupe requires --seed-dedupe-from-data-dir or --migrate-secrets-from-data-dir.")

    result = run_migration(
        api_base=args.api_base,
        apply=bool(args.apply),
        backup_file=backup_path,
        overwrite_backup=bool(args.overwrite_backup),
        require_engine=args.require_engine,
        allow_create=bool(args.allow_create),
        migrate_secrets_from_data_dir=secrets_dir,
        seed_dedupe_from_data_dir=dedupe_dir,
        auth=auth,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
