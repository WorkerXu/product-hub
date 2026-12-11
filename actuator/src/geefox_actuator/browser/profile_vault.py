"""Lightweight local CloakBrowser Profile Vault management & async locking."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import NamedTemporaryFile
from typing import Any

from geefox_actuator.browser.fingerprint import (
    read_or_create_profile_seed,
    read_profile_seed,
    reset_profile_seed,
    write_profile_seed,
)
from geefox_actuator.models.events import utc_now_iso

PROFILE_META_FILE = "profile-meta.json"
_VALID_PROFILE_PLATFORMS = ("inherit", "auto", "windows", "macos", "linux")

_PROFILE_LOCKS: dict[Path, asyncio.Lock] = {}
_LOCKED_PATHS: set[Path] = set()


def _lock_for_path(profile_dir: Path) -> asyncio.Lock:
    resolved = profile_dir.resolve()
    lock = _PROFILE_LOCKS.get(resolved)
    if lock is None:
        lock = asyncio.Lock()
        _PROFILE_LOCKS[resolved] = lock
    return lock


def is_profile_locked(profile_dir: Path | str) -> bool:
    """Return True when the given profile directory is currently held by an async lock."""
    return Path(profile_dir).resolve() in _LOCKED_PATHS


def normalize_profile_slug(name: str) -> str:
    """Validate and convert an arbitrary profile name into a safe filesystem directory slug."""
    clean = str(name or "").strip()
    if not clean:
        raise ValueError("指纹档案名称不能为空。")
    if clean in (".", "..") or ".." in clean or "/" in clean or "\\" in clean or "\x00" in clean:
        raise ValueError("指纹档案名称不能包含路径分隔符或相对路径符号（/、\\、..）。")
    if len(clean) > 80:
        raise ValueError("指纹档案名称过长（最多 80 个字符）。")

    if re.fullmatch(r"[A-Za-z0-9._-]+", clean) and not clean.startswith("."):
        slug = clean.lower()[:48].strip("._-")
        if slug:
            return slug

    ascii_prefix = re.sub(r"[^a-z0-9_-]+", "-", clean.lower()).strip("-_")[:20]
    digest = hashlib.sha1(clean.encode("utf-8")).hexdigest()[:10]
    return f"{ascii_prefix}-{digest}" if ascii_prefix else f"profile-{digest}"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tf:
        tmp = Path(tf.name)
        tf.write(text)
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _dir_size_bytes(directory: Path) -> int:
    total = 0
    try:
        for item in directory.rglob("*"):
            if item.is_file():
                try:
                    total += item.stat().st_size
                except OSError:
                    continue
    except OSError:
        return 0
    return total


class CloakProfileVault:
    """Stores persistent CloakBrowser identity profiles under `<vault_dir>/<slug>/`."""

    def __init__(self, vault_dir: Path | str) -> None:
        self.vault_dir = Path(vault_dir).expanduser().resolve()

    def _profile_dir_for_slug(self, slug: str) -> Path:
        candidate = (self.vault_dir / slug).resolve()
        if candidate.parent != self.vault_dir:
            raise ValueError("非法的档案路径。")
        return candidate

    def _read_profile_record(self, profile_dir: Path) -> dict[str, Any]:
        meta_path = profile_dir / PROFILE_META_FILE
        meta: dict[str, Any] = {}
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
            except (OSError, ValueError):
                meta = {}
        slug = str(meta.get("slug") or profile_dir.name)
        name = str(meta.get("name") or profile_dir.name)
        platform = str(meta.get("platform") or "inherit")
        if platform not in _VALID_PROFILE_PLATFORMS:
            platform = "inherit"
        note = str(meta.get("note") or "")
        created_at = meta.get("createdAt")
        last_used_at = meta.get("lastUsedAt")
        seed = read_or_create_profile_seed(profile_dir)
        return {
            "slug": slug,
            "name": name,
            "seed": seed,
            "platform": platform,
            "note": note,
            "path": str(profile_dir),
            "createdAt": created_at,
            "lastUsedAt": last_used_at,
            "sizeBytes": _dir_size_bytes(profile_dir),
            "locked": is_profile_locked(profile_dir),
        }

    def list_profiles(self) -> list[dict[str, Any]]:
        if not self.vault_dir.is_dir():
            return []
        entries: list[dict[str, Any]] = []
        for child in self.vault_dir.iterdir():
            if not child.is_dir() or child.name.startswith("."):
                continue
            entries.append(self._read_profile_record(child))
        entries.sort(
            key=lambda item: (str(item.get("lastUsedAt") or item.get("createdAt") or ""), str(item.get("name") or "")),
            reverse=True,
        )
        return entries

    def _find_profile_dir(self, name_or_slug: str) -> Path | None:
        raw = str(name_or_slug or "").strip()
        if not raw or not self.vault_dir.is_dir():
            return None
        if not raw.startswith(".") and "/" not in raw and "\\" not in raw and ".." not in raw:
            direct = (self.vault_dir / raw).resolve()
            if direct.parent == self.vault_dir and direct.is_dir():
                return direct
        candidate_slug = normalize_profile_slug(raw)
        slug_dir = self.vault_dir / candidate_slug
        if slug_dir.is_dir():
            return slug_dir.resolve()
        for child in self.vault_dir.iterdir():
            if not child.is_dir() or child.name.startswith("."):
                continue
            meta_path = child / PROFILE_META_FILE
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    meta = {}
                if isinstance(meta, dict) and (meta.get("name") == raw or meta.get("slug") == raw):
                    return child.resolve()
        return None

    def get_profile(self, name_or_slug: str) -> dict[str, Any] | None:
        found = self._find_profile_dir(name_or_slug)
        if found is None:
            return None
        return self._read_profile_record(found)

    def create_profile(
        self,
        name: str,
        *,
        seed: int | None = None,
        platform: str = "inherit",
        note: str = "",
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        slug = normalize_profile_slug(clean_name)
        existing_by_name = self.get_profile(clean_name)
        if existing_by_name is not None:
            raise ValueError(f"指纹档案「{clean_name}」已存在。")
        profile_dir = self._profile_dir_for_slug(slug)
        if profile_dir.exists():
            raise ValueError(f"指纹档案标识「{slug}」已存在。")

        norm_platform = str(platform or "inherit").strip().lower()
        if norm_platform not in _VALID_PROFILE_PLATFORMS:
            norm_platform = "inherit"

        profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            if seed is not None:
                write_profile_seed(profile_dir, int(seed))
            else:
                read_or_create_profile_seed(profile_dir)
            now = utc_now_iso()
            meta = {
                "slug": slug,
                "name": clean_name,
                "platform": norm_platform,
                "note": str(note or "").strip(),
                "createdAt": now,
                "lastUsedAt": None,
            }
            _atomic_write_json(profile_dir / PROFILE_META_FILE, meta)
        except Exception:
            shutil.rmtree(profile_dir, ignore_errors=True)
            raise
        return self._read_profile_record(profile_dir)

    def get_or_create_profile(
        self,
        name_or_slug: str,
        *,
        seed: int | None = None,
        platform: str = "inherit",
        note: str = "",
    ) -> dict[str, Any]:
        existing = self.get_profile(name_or_slug)
        if existing is not None:
            return existing
        return self.create_profile(name_or_slug, seed=seed, platform=platform, note=note)

    def touch_profile(self, name_or_slug: str) -> dict[str, Any] | None:
        profile_dir = self._find_profile_dir(name_or_slug)
        if profile_dir is None:
            return None
        meta_path = profile_dir / PROFILE_META_FILE
        meta: dict[str, Any] = {}
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
            except (OSError, ValueError):
                meta = {}
        meta.setdefault("slug", profile_dir.name)
        meta.setdefault("name", profile_dir.name)
        meta.setdefault("platform", "inherit")
        meta.setdefault("note", "")
        meta.setdefault("createdAt", utc_now_iso())
        meta["lastUsedAt"] = utc_now_iso()
        _atomic_write_json(meta_path, meta)
        return self._read_profile_record(profile_dir)

    def reset_seed(self, name_or_slug: str, *, seed: int | None = None) -> dict[str, Any]:
        profile_dir = self._find_profile_dir(name_or_slug)
        if profile_dir is None:
            raise KeyError(f"找不到指纹档案「{name_or_slug}」。")
        if is_profile_locked(profile_dir):
            raise RuntimeError(f"指纹档案「{name_or_slug}」正在运行中，请等待任务结束后再重置种子。")
        reset_profile_seed(profile_dir, seed=seed)
        return self._read_profile_record(profile_dir)

    def delete_profile(self, name_or_slug: str) -> bool:
        profile_dir = self._find_profile_dir(name_or_slug)
        if profile_dir is None:
            raise KeyError(f"找不到指纹档案「{name_or_slug}」。")
        if is_profile_locked(profile_dir):
            raise RuntimeError(f"指纹档案「{name_or_slug}」正在被任务使用，无法删除。")
        shutil.rmtree(profile_dir)
        return True

    @asynccontextmanager
    async def lock_profile(self, slug_or_name: str):
        profile_dir = self._find_profile_dir(slug_or_name)
        if profile_dir is None:
            created = self.create_profile(slug_or_name)
            profile_dir = Path(created["path"]).resolve()
        lock = _lock_for_path(profile_dir)
        await lock.acquire()
        _LOCKED_PATHS.add(profile_dir)
        try:
            self.touch_profile(profile_dir.name)
            yield self._read_profile_record(profile_dir)
        finally:
            _LOCKED_PATHS.discard(profile_dir)
            lock.release()
