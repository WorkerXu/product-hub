#!/usr/bin/env python3
# @desc: 将 3 个雷小安工作流幂等迁移为 Code Flow + shared.lxa_client + lxa_api 加密凭据
# @risk: write
"""Idempotent CLI migration tool for the 3 live LeiXiaoAn (雷小安) workflows.

Usage:
  # Preview planned changes (no mutation):
  uv run python scripts/migrate_lxa_to_code_flows.py --api-base http://127.0.0.1:8765 --dry-run

  # Back up existing 3 graph rules and apply migration idempotently:
  uv run python scripts/migrate_lxa_to_code_flows.py \\
      --api-base http://127.0.0.1:8765 \\
      --backup-file ./lxa_backup.json \\
      --apply
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.lxa_migration_defs import (
    LXA_CLIENT_CODE,
    LXA_RULE_IDS,
    LXA_SECRET_PLACEHOLDER_FIELDS,
    LXA_SECRET_PROFILE_NAME,
    LXA_SHARED_MODULE_DESCRIPTION,
    LXA_SHARED_MODULE_NAME,
    build_lxa_code_flow_workflows,
)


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


def run_migration(
    *,
    api_base: str,
    apply: bool = False,
    backup_file: Path | None = None,
    auth: httpx.BasicAuth | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    base_url = api_base.rstrip("/")
    workflows = build_lxa_code_flow_workflows()
    plan: dict[str, Any] = {
        "apiBase": base_url,
        "mode": "apply" if apply else "dry-run",
        "backupFile": str(backup_file) if backup_file else None,
        "sharedModule": {"name": LXA_SHARED_MODULE_NAME, "action": "upsert"},
        "secretProfile": {"name": LXA_SECRET_PROFILE_NAME, "action": "ensure_placeholder"},
        "rules": [],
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
        # 1. Inspect current state
        existing_mod = client.get(f"/desktop/shared-modules/{LXA_SHARED_MODULE_NAME}")
        if existing_mod.status_code == 200:
            mod_data = existing_mod.json()
            plan["sharedModule"]["existingVersion"] = mod_data.get("version")
            plan["sharedModule"]["action"] = (
                "unchanged" if (mod_data.get("code") or "").strip() == LXA_CLIENT_CODE.strip() else "update"
            )
        elif existing_mod.status_code == 404:
            plan["sharedModule"]["existingVersion"] = None
            plan["sharedModule"]["action"] = "create"
        else:
            existing_mod.raise_for_status()

        existing_sec = client.get(f"/desktop/secrets/{LXA_SECRET_PROFILE_NAME}")
        if existing_sec.status_code == 200:
            sec_data = existing_sec.json()
            plan["secretProfile"]["action"] = "preserve_existing"
            plan["secretProfile"]["existingFieldNames"] = sec_data.get("fieldNames") or []
        elif existing_sec.status_code == 404:
            plan["secretProfile"]["action"] = "create_placeholder"
            plan["secretProfile"]["placeholderFields"] = list(LXA_SECRET_PLACEHOLDER_FIELDS.keys())
        else:
            existing_sec.raise_for_status()

        backed_up_rules: list[dict[str, Any]] = []
        existing_rules_by_id: dict[str, dict[str, Any]] = {}
        for wf in workflows:
            rid = wf["id"]
            resp = client.get(f"/desktop/rules/{rid}")
            if resp.status_code == 200:
                cur_rule = resp.json()
                existing_rules_by_id[rid] = cur_rule
                backed_up_rules.append(cur_rule)
                plan["rules"].append({
                    "ruleId": rid,
                    "name": wf["name"],
                    "currentFlowKind": cur_rule.get("flowKind", "graph"),
                    "currentVersion": cur_rule.get("version"),
                    "action": "update_to_code_flow",
                })
            elif resp.status_code == 404:
                plan["rules"].append({
                    "ruleId": rid,
                    "name": wf["name"],
                    "currentFlowKind": None,
                    "currentVersion": None,
                    "action": "create_code_flow",
                })
            else:
                resp.raise_for_status()

        if not apply:
            return plan

        # 2. Backup existing rules BEFORE mutating
        if backup_file is not None:
            backup_path = Path(backup_file).expanduser().resolve()
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            backup_payload = {
                "backedUpAt": datetime.now(timezone.utc).isoformat(),
                "apiBase": base_url,
                "ruleIds": list(LXA_RULE_IDS),
                "rules": backed_up_rules,
            }
            backup_path.write_text(
                json.dumps(backup_payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            plan["backedUpCount"] = len(backed_up_rules)

        # 3. Upsert shared module `lxa_client`
        mod_put_body: dict[str, Any] = {
            "description": LXA_SHARED_MODULE_DESCRIPTION,
            "code": LXA_CLIENT_CODE,
        }
        mod_resp = client.put(f"/desktop/shared-modules/{LXA_SHARED_MODULE_NAME}", json=mod_put_body)
        mod_resp.raise_for_status()
        saved_mod = mod_resp.json()
        plan["sharedModule"]["savedVersion"] = saved_mod.get("version")

        # 4. Ensure `lxa_api` secret profile placeholder exists WITHOUT overwriting existing secrets
        if plan["secretProfile"]["action"] == "create_placeholder":
            sec_resp = client.put(
                f"/desktop/secrets/{LXA_SECRET_PROFILE_NAME}",
                json={
                    "name": LXA_SECRET_PROFILE_NAME,
                    "description": "雷小安 API 凭据（请在安全凭据页面填入真实 accessToken / signKey / decryptKey / registrationId）",
                    "fields": LXA_SECRET_PLACEHOLDER_FIELDS,
                },
            )
            sec_resp.raise_for_status()
            plan["secretProfile"]["savedId"] = sec_resp.json().get("id")

        # 5. Update (or create) the 3 rules as Code Flows preserving exact rule IDs
        saved_rules: list[dict[str, Any]] = []
        for wf in workflows:
            rid = wf["id"]
            existing = existing_rules_by_id.get(rid)
            put_body: dict[str, Any] = {"workflow": wf, "runtimeId": "rt_none"}
            if existing is not None and existing.get("version") is not None:
                put_body["expectedVersion"] = existing["version"]
            r_resp = client.put(f"/desktop/rules/{rid}", json=put_body)
            r_resp.raise_for_status()
            saved_rules.append(r_resp.json())

        # 6. Verify read-back of shared module, secret profile, and all 3 Code Flows
        verify_mod = client.get(f"/desktop/shared-modules/{LXA_SHARED_MODULE_NAME}")
        verify_mod.raise_for_status()
        vmod_json = verify_mod.json()
        assert vmod_json["name"] == LXA_SHARED_MODULE_NAME
        ref_ids = {ref["ruleId"] for ref in (vmod_json.get("referencedBy") or [])}
        for rid in LXA_RULE_IDS:
            assert rid in ref_ids, f"Shared module lxa_client not linked to {rid}"

        verify_sec = client.get(f"/desktop/secrets/{LXA_SECRET_PROFILE_NAME}")
        verify_sec.raise_for_status()

        verified_rules: list[dict[str, Any]] = []
        for wf in workflows:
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
        description="Idempotently migrate the 3 live LeiXiaoAn workflows to Code Flows + shared.lxa_client.",
    )
    parser.add_argument("--api-base", default="http://127.0.0.1:8765", help="Product Hub backend base URL")
    parser.add_argument("--basic-auth-user", default=None, help="Optional HTTP Basic Auth username")
    parser.add_argument("--basic-auth-password-file", default=None, help="Path to file containing HTTP Basic Auth password")
    parser.add_argument("--backup-file", default=None, help="Path to save pre-migration JSON backup of existing rules")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", action="store_true", help="Print planned changes without mutating (default)")
    mode_group.add_argument("--apply", action="store_true", help="Apply migration and verify read-back")
    args = parser.parse_args(argv)

    auth = _build_auth(args.basic_auth_user, args.basic_auth_password_file)
    backup_path = Path(args.backup_file) if args.backup_file else None
    result = run_migration(
        api_base=args.api_base,
        apply=bool(args.apply),
        backup_file=backup_path,
        auth=auth,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
