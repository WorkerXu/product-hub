"""Canonical shared `lxa_client` module and migrated Code Flow definitions for the live LXA workflows.

Primary active production set on india (2 rules):
  - wf_1277057711ff (雷小安分类品牌系列同步)
  - wf_779e4bec9626 (雷小安商品全量与新品增量同步, including v5 trialMode)

Optional legacy rule (only migrated when already present on target; never newly created):
  - wf_37646e056fc9 (雷小安新品增量同步)
"""

from __future__ import annotations

from typing import Any


LXA_ACTIVE_RULE_IDS: tuple[str, str] = (
    "wf_1277057711ff",
    "wf_779e4bec9626",
)
LXA_OPTIONAL_LEGACY_RULE_IDS: tuple[str, ...] = (
    "wf_37646e056fc9",
)
LXA_RULE_IDS: tuple[str, str] = LXA_ACTIVE_RULE_IDS

LXA_SECRET_PROFILE_NAME = "lxa_api"
LXA_SECRET_PLACEHOLDER_FIELDS: dict[str, str] = {
    "accessToken": "",
    "signKey": "",
    "decryptKey": "",
    "registrationId": "",
}

LXA_SHARED_MODULE_NAME = "lxa_client"
LXA_SHARED_MODULE_DESCRIPTION = (
    "雷小安公共客户端：统一封装 HMAC-SHA256 请求签名、AES-CBC 响应解密、限频退避重试、"
    "分页抓取与分类/品牌/系列/商品标准化逻辑。"
)

LXA_CLIENT_CODE = '''"""Shared LeiXiaoAn (雷小安) API client, crypto/signing helpers, and record normalizers."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import random
import string
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7


DEFAULT_BASE_URL = "https://api.leixiaoan.com"
OFFICIAL_LXA_HOST = "api.leixiaoan.com"
DEFAULT_SECRET_PROFILE = "lxa_api"

SHARED_STATE_NAMESPACE = "lxa_shared_state_v2"
SERIES_CATALOG_KEY = "series_catalog"
PRODUCT_SYNC_STATE_KEY = "product_sync_state"

CATEGORIES_DATASET = "lxa_categories"
BRANDS_DATASET = "lxa_brands"
SERIES_DATASET = "lxa_series"
PRODUCTS_DATASET = "lxa_market_products"
PRODUCTS_TRIAL_DATASET = "lxa_market_products_trial"
PRODUCTS_DEDUPE_NAMESPACE = "dataset:lxa_market_products"

DIM_CATEGORIES_CACHE_NS = "lxa_dim_v2_categories"
DIM_BRANDS_CACHE_NS = "lxa_dim_v2_brands"
DIM_SERIES_CACHE_NS = "lxa_dim_v2_series"

_DEFAULT_HASH_EXCLUDE = (
    "record_hash",
    "cache_key",
    "fetched_at",
    "first_seen_at",
    "last_seen_at",
    "last_full_at",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def rand_text(length: int) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(random.choice(alphabet) for _ in range(length))


def yuan(cents: Any) -> float | None:
    try:
        return round(int(cents) / 100.0, 2)
    except Exception:
        return None


def make_nonce(ts: int) -> str:
    now = time.gmtime(ts)
    date_part = f"{now.tm_year}{now.tm_mon}{now.tm_mday}"
    return date_part + str(ts) + rand_text(6)


def stable_hash(value: dict[str, Any] | None, *, exclude_keys: tuple[str, ...] = _DEFAULT_HASH_EXCLUDE) -> str:
    clean = dict(value or {})
    for key in exclude_keys:
        clean.pop(key, None)
    encoded = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def parse_json_obj(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return json.loads(value)
        except Exception:
            return default
    return default


def sign_request_params(
    params: dict[str, Any],
    sign_key: str,
    *,
    ts: int | None = None,
    nonce: str | None = None,
) -> tuple[int, str, str]:
    actual_ts = int(time.time()) if ts is None else int(ts)
    actual_nonce = make_nonce(actual_ts) if nonce is None else str(nonce)
    signed = {str(k): v for k, v in (params or {}).items() if v is not None}
    signed["noncestr"] = actual_nonce
    signed["timestamp"] = actual_ts
    payload = "&".join(f"{k}={signed[k]}" for k in sorted(signed))
    signature = hmac.new(
        sign_key.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return actual_ts, actual_nonce, signature


def build_signed_headers(
    params: dict[str, Any],
    *,
    access_token: str,
    sign_key: str,
    app_version: str = "2.1.2",
    registration_id: str = "",
) -> dict[str, str]:
    ts, nonce, signature = sign_request_params(params, sign_key)
    headers = {
        "accept": "application/json, text/plain, */*",
        "authorization": "Bearer " + access_token,
        "timestamp": str(ts),
        "noncestr": nonce,
        "scenestr": signature,
        "platform": "android",
        "appversion": "3.7.2",
        "businessversion": "3.7.2",
        "appname": "com.leixiaoan.saas",
        "app-version": str(app_version),
        "x-client-request-id": rand_text(6) + "-" + rand_text(6),
        "User-Agent": "okhttp/4.9.2",
        "accept-encoding": "identity",
    }
    if registration_id:
        headers["registrationid"] = registration_id
    return headers


def decrypt_data(value: str, decrypt_key: str) -> Any:
    raw = base64.b64decode(value)
    iv = raw[:16]
    ciphertext = raw[16:]
    key = decrypt_key.encode("utf-8")[:16]
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = PKCS7(128).unpadder()
    plain = unpadder.update(padded) + unpadder.finalize()
    return json.loads(plain.decode("utf-8"))


def resolve_base_url(candidate: str | None = None) -> str:
    """Pin production LXA traffic to the official HTTPS origin.

    Local loopback HTTP overrides (`http://127.0.0.1:...` / `http://localhost:...`) are
    accepted ONLY when `PRODUCT_HUB_ALLOW_LOCAL_TEST_URL=1` is set in the environment.
    """
    cleaned = str(candidate or "").strip().rstrip("/")
    if not cleaned:
        return DEFAULT_BASE_URL
    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if (
        scheme == "https"
        and host == OFFICIAL_LXA_HOST
        and parsed.port in (None, 443)
        and not parsed.username
        and not parsed.password
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
    ):
        return DEFAULT_BASE_URL
    if (
        os.environ.get("PRODUCT_HUB_ALLOW_LOCAL_TEST_URL") == "1"
        and scheme == "http"
        and host in ("127.0.0.1", "localhost")
        and not parsed.username
        and not parsed.password
        and not parsed.query
        and not parsed.fragment
    ):
        return cleaned
    raise ValueError(
        f"baseUrl '{cleaned}' is not allowed; LXA client is pinned to {DEFAULT_BASE_URL}"
    )


def resolve_credentials(ctx: Any, secret_profile: str = DEFAULT_SECRET_PROFILE) -> dict[str, str]:
    """Load credentials from encrypted secret profile with optional runtime input overrides."""
    stored: dict[str, str] = {}
    try:
        loaded = ctx.secrets.get(secret_profile)
        if isinstance(loaded, dict):
            stored = {str(k): str(v or "").strip() for k, v in loaded.items()}
    except Exception:
        stored = {}

    inputs = ctx.inputs if isinstance(getattr(ctx, "inputs", None), dict) else {}

    def _pick(key: str, default: str = "") -> str:
        runtime_val = str(inputs.get(key) or "").strip()
        if runtime_val and runtime_val != "***":
            return runtime_val
        stored_val = str(stored.get(key) or "").strip()
        return stored_val or default

    raw_base_url = str(inputs.get("baseUrl") or "").strip() or str(stored.get("baseUrl") or "").strip()
    pinned_base_url = resolve_base_url(raw_base_url)

    return {
        "accessToken": _pick("accessToken"),
        "signKey": _pick("signKey"),
        "decryptKey": _pick("decryptKey"),
        "registrationId": _pick("registrationId"),
        "baseUrl": pinned_base_url,
    }


class BloomFilter:
    """Bit-array bloom filter compatible with existing `product_sync_state['bloom']`."""

    def __init__(self, bits: int = 8000000, encoded: str = "") -> None:
        self.bits = 8000000 if int(bits or 0) < 1000000 else int(bits)
        byte_len = (self.bits + 7) // 8
        raw: bytearray | None = None
        if encoded:
            try:
                candidate = base64.b64decode(encoded.encode("ascii"), validate=True)
                if len(candidate) == byte_len:
                    raw = bytearray(candidate)
            except Exception:
                raw = None
        self._buf = raw if raw is not None else bytearray(byte_len)

    def _positions(self, product_id: Any) -> list[int]:
        digest = hashlib.sha256(str(product_id).encode("utf-8")).digest()
        return [int.from_bytes(digest[i * 4 : (i + 1) * 4], "big") % self.bits for i in range(5)]

    def seen(self, product_id: Any) -> bool:
        for pos in self._positions(product_id):
            if not (self._buf[pos // 8] & (1 << (pos % 8))):
                return False
        return True

    def add(self, product_id: Any) -> None:
        for pos in self._positions(product_id):
            self._buf[pos // 8] |= 1 << (pos % 8)

    def encode(self) -> str:
        return base64.b64encode(bytes(self._buf)).decode("ascii")


def normalize_category(
    row: dict[str, Any],
    *,
    fallback_parent_id: int = 0,
    level: int = 1,
    path_names: list[str] | None = None,
    fetched_at: str | None = None,
) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    try:
        cid = int(row.get("id") or 0)
    except Exception:
        cid = 0
    if cid <= 0:
        return None
    ts = fetched_at or utc_now_iso()
    parent_id = int(row.get("parent_id") or fallback_parent_id or 0)
    names = list(path_names or [])
    name = str(row.get("name") or "")
    if not names or names[-1] != name:
        names.append(name)
    nfp = row.get("nfpCategory") or {}
    rec: dict[str, Any] = {
        "record_key": f"category:{cid}",
        "category_id": cid,
        "name": name,
        "parent_id": parent_id,
        "level": int(level),
        "is_leaf": not bool(row.get("children")),
        "path": "/".join([x for x in names if x]),
        "logo": row.get("logo"),
        "weighted_value": row.get("weighted_value"),
        "tag_id": row.get("tag_id"),
        "is_photo_authentication": row.get("is_photo_authentication"),
        "zj_category": row.get("zjCategory"),
        "nfp_category_id": nfp.get("id") if isinstance(nfp, dict) else None,
        "nfp_category_name": nfp.get("name") if isinstance(nfp, dict) else None,
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "source": "leixiaoan",
    }
    rec["record_hash"] = stable_hash(rec)
    rec["cache_key"] = rec["record_key"] + ":" + rec["record_hash"]
    rec["fetched_at"] = ts
    return rec


def normalize_brand(
    row: dict[str, Any],
    category: dict[str, Any],
    *,
    fetched_at: str | None = None,
) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    try:
        bid = int(row.get("id") or 0)
    except Exception:
        bid = 0
    if bid <= 0:
        return None
    cid = int(category.get("category_id") or category.get("id") or 0)
    ts = fetched_at or utc_now_iso()
    rec: dict[str, Any] = {
        "record_key": f"brand:{cid}:{bid}",
        "brand_id": bid,
        "category_id": cid,
        "category_name": category.get("name"),
        "name": row.get("name"),
        "chinese_brand_name": row.get("chinese_brand_name"),
        "english_brand_name": row.get("english_brand_name"),
        "other_name": row.get("other_name"),
        "logo": row.get("logo"),
        "series_count": row.get("series_count"),
        "child_category_count": row.get("child_category_count"),
        "child_category_items": row.get("child_category_items") or [],
        "source": "leixiaoan",
    }
    rec["record_hash"] = stable_hash(rec)
    rec["cache_key"] = rec["record_key"] + ":" + rec["record_hash"]
    rec["fetched_at"] = ts
    return rec


def normalize_series(
    row: dict[str, Any],
    brand: dict[str, Any],
    *,
    fetched_at: str | None = None,
) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    try:
        sid = int(row.get("id") or 0)
    except Exception:
        sid = 0
    if sid <= 0:
        return None
    cid = int(brand.get("category_id") or 0)
    bid = int(brand.get("brand_id") or brand.get("id") or 0)
    ts = fetched_at or utc_now_iso()
    rec: dict[str, Any] = {
        "record_key": f"series:{cid}:{bid}:{sid}",
        "series_id": sid,
        "category_id": cid,
        "category_name": brand.get("category_name"),
        "brand_id": bid,
        "brand_name": brand.get("name"),
        "name": row.get("name"),
        "other_name": row.get("other_name"),
        "image_url": row.get("series"),
        "pid": row.get("pid"),
        "child_category_id": row.get("child_category_id"),
        "source": "leixiaoan",
    }
    rec["record_hash"] = stable_hash(rec)
    rec["cache_key"] = rec["record_key"] + ":" + rec["record_hash"]
    rec["fetched_at"] = ts
    return rec


def build_series_catalog(series: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "record_key": row["record_key"],
            "series_id": row["series_id"],
            "category_id": row["category_id"],
            "category_name": row.get("category_name"),
            "brand_id": row["brand_id"],
            "brand_name": row.get("brand_name"),
            "name": row.get("name"),
            "other_name": row.get("other_name"),
            "image_url": row.get("image_url"),
        }
        for row in series
    ]


def normalize_product(
    item: dict[str, Any],
    series: dict[str, Any],
    *,
    mode: str,
    trial_mode: bool = False,
    fetched_at: str | None = None,
) -> dict[str, Any]:
    item = item if isinstance(item, dict) else {}
    ts = fetched_at or utc_now_iso()
    average = item.get("average_market_price") or {}
    history = item.get("history_price") or []
    first_history = history[0] if history and isinstance(history[0], dict) else {}
    created_dates = [
        str(row.get("created_at"))
        for row in history
        if isinstance(row, dict) and row.get("created_at")
    ]
    first_seen = min(created_dates) if created_dates else ts
    media = item.get("media") or {}
    official_size = item.get("official_size_subtable") or {}
    material = item.get("material_classification") or {}
    size_class = item.get("size_classification") or {}
    product_id = item.get("id")
    market_cent = average.get("average_market_price")
    official_cent = first_history.get("price")
    recycle_min = average.get("recommend_min_recycle_price")
    recycle_max = average.get("recommend_max_recycle_price")
    sid = series.get("series_id") if series.get("series_id") is not None else series.get("id")
    rec: dict[str, Any] = {
        "record_key": f"product:{product_id}",
        "product_id": product_id,
        "title": item.get("title"),
        "category_id": series.get("category_id"),
        "category_name": series.get("category_name"),
        "brand_id": series.get("brand_id"),
        "brand_name": series.get("brand_name"),
        "series_id": sid,
        "series_name": series.get("name"),
        "series_other_name": series.get("other_name"),
        "hot_tag": item.get("tag_hot"),
        "new_tag": item.get("tag_new"),
        "market_price_cent": market_cent,
        "market_price_yuan": yuan(market_cent),
        "month_change_rate": average.get("price_float_month"),
        "recycle_min_price_cent": recycle_min,
        "recycle_min_price_yuan": yuan(recycle_min),
        "recycle_max_price_cent": recycle_max,
        "recycle_max_price_yuan": yuan(recycle_max),
        "official_price_cent": official_cent,
        "official_price_yuan": yuan(official_cent),
        "size_name": official_size.get("name"),
        "size_name_en": official_size.get("name_en"),
        "size_length": official_size.get("length"),
        "size_width": official_size.get("width"),
        "size_height": official_size.get("height"),
        "material_name": material.get("name"),
        "size_class_name": size_class.get("name"),
        "image_url": media.get("official_positive_images"),
        "raw_payload": item,
        "source": "leixiaoan",
        "sync_mode": "trial" if trial_mode else mode,
        "first_seen_at": first_seen,
        "last_seen_at": ts,
        "last_full_at": ts if mode == "full" else "",
    }
    rec["record_hash"] = stable_hash(rec)
    rec["cache_key"] = rec["record_key"] + ":" + rec["record_hash"]
    rec["fetched_at"] = ts
    return rec


class LxaClient:
    """Reusable signed + AES-decrypted HTTP client for 雷小安 APIs."""

    def __init__(
        self,
        ctx: Any,
        *,
        access_token: str,
        sign_key: str,
        decrypt_key: str,
        registration_id: str = "",
        base_url: str = DEFAULT_BASE_URL,
        pause_range: tuple[float, float] = (0.8, 1.3),
        rate_limit_sleep: float = 65.0,
        max_attempts: int = 4,
    ) -> None:
        self.ctx = ctx
        self.access_token = access_token.strip()
        self.sign_key = sign_key.strip()
        self.decrypt_key = decrypt_key.strip()
        self.registration_id = registration_id.strip()
        self.base_url = resolve_base_url(base_url)
        self.pause_range = pause_range
        self.rate_limit_sleep = rate_limit_sleep
        self.max_attempts = max(1, int(max_attempts))
        inputs = ctx.inputs if isinstance(getattr(ctx, "inputs", None), dict) else {}
        self.disable_pauses = bool(ctx.dry_run) or bool(inputs.get("disablePauses"))

    @classmethod
    def from_ctx(
        cls,
        ctx: Any,
        *,
        secret_profile: str = DEFAULT_SECRET_PROFILE,
        pause_range: tuple[float, float] = (0.8, 1.3),
        max_attempts: int = 4,
    ) -> "LxaClient":
        creds = resolve_credentials(ctx, secret_profile=secret_profile)
        if not creds["accessToken"] or not creds["signKey"] or not creds["decryptKey"]:
            raise ValueError("missing credentials: accessToken/signKey/decryptKey are required (configure lxa_api secret profile)")
        return cls(
            ctx,
            access_token=creds["accessToken"],
            sign_key=creds["signKey"],
            decrypt_key=creds["decryptKey"],
            registration_id=creds["registrationId"],
            base_url=creds["baseUrl"],
            pause_range=pause_range,
            max_attempts=max_attempts,
        )

    def pause(self, custom_range: tuple[float, float] | None = None) -> None:
        if self.disable_pauses:
            return
        lo, hi = custom_range or self.pause_range
        if hi > 0:
            time.sleep(random.uniform(lo, hi))

    def signed_headers(self, params: dict[str, Any], app_version: str = "2.1.2") -> dict[str, str]:
        return build_signed_headers(
            params,
            access_token=self.access_token,
            sign_key=self.sign_key,
            app_version=app_version,
            registration_id=self.registration_id,
        )

    def request_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        app_version: str = "2.1.2",
        max_attempts: int | None = None,
    ) -> Any:
        clean = {str(k): v for k, v in (params or {}).items() if v is not None}
        attempts = max(1, int(max_attempts or self.max_attempts))
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            response = None
            try:
                response = self.ctx.http.get(
                    self.base_url + path,
                    params=clean,
                    headers=self.signed_headers(clean, app_version),
                    timeout=30.0,
                )
                if response.status_code == 429 or response.status_code >= 500:
                    raise RuntimeError(f"retryable HTTP {response.status_code}")
                response.raise_for_status()
                body = response.json()
                code = int(body.get("code") or 0)
                if code == 80:
                    raise RuntimeError("RATE_LIMITED: 上游要求限频后重试(code=80)")
                if code == 20001:
                    raise RuntimeError("AUTH_EXPIRED: token已过期或未登录(code=20001)")
                if code == 12001:
                    raise RuntimeError("SIGNATURE_INVALID: 缺少必要签名参数(code=12001)")
                if code != 0:
                    message = str(body.get("message") or "api error")
                    raise RuntimeError(f"API code={code} message={message[:180]}")
                data = body.get("data")
                if body.get("is_encrypt") and isinstance(data, str):
                    data = decrypt_data(data, self.decrypt_key)
                self.pause()
                return data
            except Exception as exc:
                last_error = exc
                message = str(exc)
                if message.startswith("AUTH_EXPIRED") or message.startswith("SIGNATURE_INVALID"):
                    raise
                retryable = (
                    isinstance(exc, (httpx.TimeoutException, httpx.NetworkError))
                    or message.startswith("RATE_LIMITED")
                    or "retryable HTTP" in message
                    or (response is not None and (response.status_code == 429 or 500 <= response.status_code < 600))
                )
                if not retryable or attempt >= attempts:
                    raise
                if not self.disable_pauses:
                    if message.startswith("RATE_LIMITED"):
                        time.sleep(self.rate_limit_sleep + random.uniform(0.0, 5.0))
                    else:
                        time.sleep((2 ** (attempt - 1)) * 0.8 + random.uniform(0.0, 0.4))
        raise RuntimeError(f"request failed: {last_error}")

    def fetch_top_categories(
        self,
        *,
        category_filter: int = 0,
    ) -> list[dict[str, Any]]:
        category_payload = self.request_json("/app/v1/m-category/list", {}, app_version="2.1.2") or {}
        top_categories = category_payload.get("data") if isinstance(category_payload, dict) else category_payload
        if not isinstance(top_categories, list):
            top_categories = []
        if category_filter > 0:
            top_categories = [
                row
                for row in top_categories
                if isinstance(row, dict) and int(row.get("id") or 0) == category_filter
            ]
            if not top_categories:
                raise RuntimeError(f"categoryId={category_filter} not found")
        return [row for row in top_categories if isinstance(row, dict)]

    def fetch_categories(
        self,
        *,
        category_filter: int = 0,
        top_categories: list[dict[str, Any]] | None = None,
        fetched_at: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        ts = fetched_at or utc_now_iso()
        categories_by_key: dict[str, dict[str, Any]] = {}

        def _merge_cat(row: dict[str, Any], parent_id: int = 0, level: int = 1, path_names: list[str] | None = None):
            rec = normalize_category(
                row,
                fallback_parent_id=parent_id,
                level=level,
                path_names=path_names,
                fetched_at=ts,
            )
            if rec is None:
                return None
            existing = categories_by_key.get(rec["record_key"]) or {}
            merged = dict(existing)
            merged.update({k: v for k, v in rec.items() if v not in (None, "", [], {})})
            merged["record_hash"] = stable_hash(merged)
            merged["cache_key"] = merged["record_key"] + ":" + merged["record_hash"]
            merged["fetched_at"] = ts
            categories_by_key[merged["record_key"]] = merged
            return rec

        if top_categories is None:
            top_categories = self.fetch_top_categories(category_filter=category_filter)

        def _walk(nodes: list[Any], parent_id: int = 0, level: int = 1, parent_names: list[str] | None = None) -> None:
            for row in nodes or []:
                if not isinstance(row, dict):
                    continue
                rec = _merge_cat(row, parent_id, level, parent_names)
                if rec is None:
                    continue
                children = row.get("children") or []
                if isinstance(children, list) and children:
                    _walk(children, rec["category_id"], level + 1, rec["path"].split("/"))

        _walk(top_categories)

        for top in top_categories:
            if not isinstance(top, dict):
                continue
            parent_id = int(top.get("id") or 0)
            if parent_id <= 0:
                continue
            page = 1
            while True:
                payload = self.request_json(
                    "/app/v1/m-category/catalog-options",
                    {"parent_id": parent_id, "page": page, "per_page": 100, "refresh": 1},
                    app_version="2.1.2",
                ) or {}
                rows = payload.get("data") if isinstance(payload, dict) else []
                if not isinstance(rows, list):
                    rows = []
                for row in rows:
                    _merge_cat(
                        row,
                        parent_id,
                        2,
                        [str(top.get("name") or ""), str(row.get("name") or "")],
                    )
                last_page = int(payload.get("last_page") or page) if isinstance(payload, dict) else page
                if page >= last_page or not rows:
                    break
                page += 1

        categories = sorted(categories_by_key.values(), key=lambda x: x["record_key"])
        top_records = [
            categories_by_key[f"category:{int(c.get('id') or 0)}"]
            for c in top_categories
            if isinstance(c, dict) and f"category:{int(c.get('id') or 0)}" in categories_by_key
        ]
        return categories, top_records

    def fetch_brands(
        self,
        top_records: list[dict[str, Any]],
        *,
        fetched_at: str | None = None,
    ) -> list[dict[str, Any]]:
        ts = fetched_at or utc_now_iso()
        brands_by_key: dict[str, dict[str, Any]] = {}
        for category in top_records:
            cid = int(category.get("category_id") or category.get("id") or 0)
            if cid <= 0:
                continue
            page = 1
            while True:
                payload = self.request_json(
                    "/app/v1/m-brand/catalog-preview",
                    {
                        "category_id": cid,
                        "with_series": 1,
                        "with_child_category_id": 1,
                        "page": page,
                        "per_page": 50,
                        "refresh": 1,
                    },
                    app_version="2.1.2",
                ) or {}
                rows = payload.get("data") if isinstance(payload, dict) else []
                if not isinstance(rows, list):
                    rows = []
                for row in rows:
                    rec = normalize_brand(row, category, fetched_at=ts)
                    if rec is not None:
                        brands_by_key[rec["record_key"]] = rec
                last_page = int(payload.get("last_page") or page) if isinstance(payload, dict) else page
                if page >= last_page or not rows:
                    break
                page += 1
        return sorted(brands_by_key.values(), key=lambda x: x["record_key"])

    def fetch_series(
        self,
        brands: list[dict[str, Any]],
        *,
        fetched_at: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        ts = fetched_at or utc_now_iso()
        series_by_key: dict[str, dict[str, Any]] = {}
        for brand in brands:
            cid = int(brand.get("category_id") or 0)
            bid = int(brand.get("brand_id") or brand.get("id") or 0)
            if cid <= 0 or bid <= 0:
                continue
            page = 1
            while True:
                payload = self.request_json(
                    "/app/v1/trading-attribute/series-options",
                    {
                        "category_id": cid,
                        "brand_id": bid,
                        "per_page": 9999,
                        "current_page": page,
                        "pid": 0,
                    },
                    app_version="2.1.2",
                ) or {}
                rows = payload.get("data") if isinstance(payload, dict) else []
                if not isinstance(rows, list):
                    rows = []
                for row in rows:
                    rec = normalize_series(row, brand, fetched_at=ts)
                    if rec is not None:
                        series_by_key[rec["record_key"]] = rec
                last_page = int(payload.get("last_page") or page) if isinstance(payload, dict) else page
                if page >= last_page or not rows:
                    break
                page += 1
        series = sorted(series_by_key.values(), key=lambda x: x["record_key"])
        return series, build_series_catalog(series)

    def fetch_series_header(self, series_id: int) -> dict[str, Any]:
        header = self.request_json("/app/v1/m-series/header-preview", {"id": int(series_id)}, app_version="2.1.2") or {}
        brand_obj = header.get("brand") or {}
        category_obj = brand_obj.get("category") or {}
        cid = int(category_obj.get("id") or 0)
        bid = int(brand_obj.get("id") or 0)
        sid = int(series_id)
        return {
            "record_key": f"series:{cid}:{bid}:{sid}",
            "series_id": sid,
            "id": sid,
            "name": header.get("name"),
            "other_name": header.get("other_name"),
            "brand_id": bid,
            "brand_name": brand_obj.get("name") or "",
            "category_id": cid,
            "category_name": category_obj.get("name") or "",
        }

    def discover_series_targets(
        self,
        *,
        category_id: int = 0,
        brand_id: int = 0,
        series_id: int = 0,
        max_series: int = 0,
    ) -> list[dict[str, Any]]:
        if series_id > 0:
            return [self.fetch_series_header(series_id)]

        categories_payload = self.request_json("/app/v1/m-category/list", {}, app_version="2.1.2") or {}
        categories = categories_payload.get("data") if isinstance(categories_payload, dict) else categories_payload
        if not isinstance(categories, list):
            categories = []
        if category_id > 0:
            categories = [c for c in categories if isinstance(c, dict) and int(c.get("id") or 0) == category_id]
        if not categories:
            raise RuntimeError("no categories matched")

        targets: list[dict[str, Any]] = []
        for category in categories:
            cid = int(category.get("id") or 0)
            if cid <= 0:
                continue
            brands: list[dict[str, Any]] = []
            if brand_id > 0:
                brands = [{"id": brand_id, "name": ""}]
            else:
                page = 1
                while True:
                    data = self.request_json(
                        "/app/v1/m-brand/catalog-preview",
                        {
                            "category_id": cid,
                            "with_series": 1,
                            "with_child_category_id": 1,
                            "page": page,
                            "per_page": 50,
                            "refresh": 1,
                        },
                        app_version="2.1.2",
                    ) or {}
                    batch = data.get("data") if isinstance(data, dict) else []
                    if isinstance(batch, list):
                        brands.extend(batch)
                    last_page = int(data.get("last_page") or page) if isinstance(data, dict) else page
                    if page >= last_page:
                        break
                    page += 1
                    self.pause((0.3, 0.8))

            for brand in brands:
                bid = int(brand.get("id") or 0)
                if bid <= 0:
                    continue
                data = self.request_json(
                    "/app/v1/trading-attribute/series-options",
                    {
                        "category_id": cid,
                        "brand_id": bid,
                        "per_page": 9999,
                        "current_page": 1,
                        "pid": 0,
                    },
                    app_version="2.1.2",
                ) or {}
                series_rows = data.get("data") if isinstance(data, dict) else []
                if not isinstance(series_rows, list):
                    series_rows = []
                for row in series_rows:
                    if not isinstance(row, dict):
                        continue
                    sid = int(row.get("id") or 0)
                    if sid <= 0:
                        continue
                    targets.append({
                        "record_key": f"series:{cid}:{bid}:{sid}",
                        "series_id": sid,
                        "id": sid,
                        "name": row.get("name"),
                        "other_name": row.get("other_name"),
                        "brand_id": bid,
                        "brand_name": brand.get("name") or "",
                        "category_id": cid,
                        "category_name": category.get("name") or "",
                    })
                self.pause((0.3, 0.8))

        if max_series > 0:
            targets = targets[:max_series]
        return targets

    def fetch_products_page(
        self,
        *,
        category_id: int,
        brand_id: int,
        series_id: int,
        page: int,
        sort_type: int,
        max_attempts: int = 4,
    ) -> dict[str, Any]:
        data = self.request_json(
            "/app/v1/platform/list-es-v4",
            {
                "sort_type": int(sort_type),
                "page": int(page),
                "per_page": 50,
                "platform": 1,
                "category_id": int(category_id),
                "brand_id": int(brand_id),
                "p_series_id": int(series_id),
            },
            app_version="2.1.1",
            max_attempts=max_attempts,
        )
        return data if isinstance(data, dict) else {}
'''


WF_DIMENSIONS_CODE = '''"""雷小安分类、品牌与系列同步 (wf_1277057711ff) - Code Flow."""

from shared.lxa_client import (
    BRANDS_DATASET,
    CATEGORIES_DATASET,
    DIM_BRANDS_CACHE_NS,
    DIM_CATEGORIES_CACHE_NS,
    DIM_SERIES_CACHE_NS,
    LxaClient,
    SERIES_CATALOG_KEY,
    SERIES_DATASET,
    SHARED_STATE_NAMESPACE,
    utc_now_iso,
)


def _sync_dimension(ctx, *, dataset: str, cache_ns: str, rows: list[dict], mode: str, st) -> dict:
    # Persist rows by stable `record_key` while tracking change hashes (`cache_key`)
    # inside `lxa_dim_v2_*` through `ctx.emit` so `cache_refs` are recorded on every
    # emitted_record and Data Center deletion cleans up `lxa_dim_v2_*` cleanly.
    emit_res = ctx.emit(
        dataset,
        rows,
        business_key="record_key",
        mode=mode,
        dedupe_namespace=cache_ns,
        dedupe_key="cache_key",
    )
    st.metric("fetched", len(rows))
    st.metric("emitted", int(emit_res.get("inserted") or 0) + int(emit_res.get("deduped") or 0))
    st.metric("inserted", emit_res.get("inserted", 0))
    st.metric("deduped", emit_res.get("deduped", 0))
    st.metric("skipped", emit_res.get("skipped", 0))
    return emit_res


def run(ctx):
    mode = str(ctx.inputs.get("syncMode") or "incremental").strip().lower()
    if mode not in ("full", "incremental"):
        raise ValueError("syncMode must be full or incremental")
    category_filter = int(ctx.inputs.get("categoryId") or 0)
    probe_only = bool(ctx.inputs.get("probeOnly"))

    if probe_only:
        with ctx.stage("fetch_dimensions", "探测运行环境") as st:
            st.metric("probeOnly", True)
            ctx.log("probeOnly enabled; skipping upstream API calls")
        return {
            "probeOnly": True,
            "syncMode": mode,
            "pythonHttp": "httpx",
            "aes": "cryptography",
        }

    fetched_at = utc_now_iso()
    client = LxaClient.from_ctx(ctx, max_attempts=4)

    with ctx.stage("fetch_dimensions", "初始化并抓取一级分类树") as st:
        top_categories = client.fetch_top_categories(category_filter=category_filter)
        st.metric("topCategoryCount", len(top_categories))
        ctx.log("Fetched top-level LXA categories", top_categories=len(top_categories))

    with ctx.stage("sync_categories", "抓取并写入分类数据集") as st:
        categories, top_records = client.fetch_categories(
            category_filter=category_filter,
            top_categories=top_categories,
            fetched_at=fetched_at,
        )
        cat_res = _sync_dimension(
            ctx,
            dataset=CATEGORIES_DATASET,
            cache_ns=DIM_CATEGORIES_CACHE_NS,
            rows=categories,
            mode=mode,
            st=st,
        )

    with ctx.stage("sync_brands", "抓取并写入分类品牌关系数据集") as st:
        brands = client.fetch_brands(top_records, fetched_at=fetched_at)
        brand_res = _sync_dimension(
            ctx,
            dataset=BRANDS_DATASET,
            cache_ns=DIM_BRANDS_CACHE_NS,
            rows=brands,
            mode=mode,
            st=st,
        )

    with ctx.stage("sync_series", "抓取并写入系列数据集") as st:
        series, series_catalog = client.fetch_series(brands, fetched_at=fetched_at)
        series_res = _sync_dimension(
            ctx,
            dataset=SERIES_DATASET,
            cache_ns=DIM_SERIES_CACHE_NS,
            rows=series,
            mode=mode,
            st=st,
        )

    with ctx.stage("update_catalog_checkpoint", "更新共享系列目录与检查点") as st:
        ctx.kv.set(SHARED_STATE_NAMESPACE, SERIES_CATALOG_KEY, series_catalog)
        checkpoint_payload = {
            "syncMode": mode,
            "fetchedAt": fetched_at,
            "categoryCount": len(categories),
            "brandRelationCount": len(brands),
            "seriesCount": len(series),
        }
        ctx.checkpoint.set("last_dimension_sync", checkpoint_payload)
        st.metric("seriesCatalogSize", len(series_catalog))

    return {
        "syncMode": mode,
        "fetchedAt": fetched_at,
        "categories": cat_res,
        "brands": brand_res,
        "series": series_res,
        "seriesCatalogSize": len(series_catalog),
    }
'''


WF_PRODUCTS_FULL_INC_CODE = '''"""雷小安商品全量与新品增量同步 (wf_779e4bec9626) - Code Flow (aligned with v5 trialMode)."""

from datetime import datetime, timezone

from shared.lxa_client import (
    BloomFilter,
    LxaClient,
    PRODUCTS_DATASET,
    PRODUCTS_DEDUPE_NAMESPACE,
    PRODUCTS_TRIAL_DATASET,
    PRODUCT_SYNC_STATE_KEY,
    SERIES_CATALOG_KEY,
    SERIES_DATASET,
    SHARED_STATE_NAMESPACE,
    build_series_catalog,
    normalize_product,
    parse_json_obj,
)


def run(ctx):
    mode = str(ctx.inputs.get("syncMode") or "incremental").strip().lower()
    if mode not in ("full", "incremental"):
        raise ValueError("syncMode must be full or incremental")

    trial_mode = bool(ctx.inputs.get("trialMode"))
    probe_only = bool(ctx.inputs.get("probeOnly"))
    max_series_batch = max(1, int(ctx.inputs.get("maxSeriesBatch") or 100))
    max_pages_full = int(ctx.inputs.get("maxPagesFull") or 0)
    max_pages_inc = int(ctx.inputs.get("maxPagesIncremental") or 200)
    category_id = int(ctx.inputs.get("categoryId") or 0)
    brand_id = int(ctx.inputs.get("brandId") or 0)
    series_id = int(ctx.inputs.get("seriesId") or 0)

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()

    with ctx.stage("load_catalog_and_state", "读取共享系列目录与同步游标") as st:
        raw_catalog = ctx.kv.get(SHARED_STATE_NAMESPACE, SERIES_CATALOG_KEY, [])
        raw_state = ctx.checkpoint.get(PRODUCT_SYNC_STATE_KEY, {}, namespace=SHARED_STATE_NAMESPACE)
        series_catalog = parse_json_obj(raw_catalog, [])
        state = parse_json_obj(raw_state, {})
        if not isinstance(series_catalog, list):
            series_catalog = []
        if not series_catalog and hasattr(ctx, "datasets"):
            ds_rows = ctx.datasets.read_all(SERIES_DATASET, page_size=500)
            rebuilt = [r for r in ds_rows if isinstance(r, dict) and r.get("record_key") and r.get("series_id")]
            if rebuilt:
                series_catalog = build_series_catalog(sorted(rebuilt, key=lambda x: str(x["record_key"])))
                ctx.log(
                    "Rebuilt shared series catalog from Data Center fallback",
                    level="warning",
                    dataset=SERIES_DATASET,
                    rebuiltCount=len(series_catalog),
                )
                st.metric("catalogRebuiltFromDataset", True)
                if not trial_mode and not ctx.dry_run:
                    ctx.kv.set(SHARED_STATE_NAMESPACE, SERIES_CATALOG_KEY, series_catalog)
        if not isinstance(state, dict):
            state = {}

        next_state = dict(state)
        next_state.setdefault("cursor_full", "")
        next_state.setdefault("cursor_incremental", "")
        next_state.setdefault("baseline_complete", False)
        next_state.setdefault("last_full_completed_at", "")
        next_state.setdefault("last_incremental_completed_at", "")
        next_state.setdefault("approximately_known_products", 0)
        st.metric("seriesCatalogSize", len(series_catalog))
        st.metric("trialMode", trial_mode)

        if probe_only:
            st.metric("probeOnly", True)
            return {
                "probeOnly": True,
                "trialMode": trial_mode,
                "syncMode": mode,
                "seriesCatalogSize": len(series_catalog),
                "pythonHttp": "httpx",
                "aes": "cryptography",
            }

        client = LxaClient.from_ctx(ctx, max_attempts=4)
        if not series_catalog:
            raise ValueError("series catalog is empty; run the dimension sync workflow first")

        if mode == "incremental" and not trial_mode and not bool(next_state.get("baseline_complete")):
            st.metric("skipped", True)
            return {"syncMode": mode, "trialMode": trial_mode, "skipped": True, "reason": "baseline_not_complete"}

        if mode == "full" and not trial_mode and next_state.get("last_full_completed_at"):
            try:
                last_full = datetime.fromisoformat(str(next_state["last_full_completed_at"]).replace("Z", "+00:00"))
                if last_full.tzinfo is None:
                    last_full = last_full.replace(tzinfo=timezone.utc)
                if (now_dt - last_full).total_seconds() < 6 * 86400:
                    st.metric("skipped", True)
                    return {
                        "syncMode": mode,
                        "trialMode": trial_mode,
                        "skipped": True,
                        "reason": "full_cycle_already_completed_within_6_days",
                    }
            except Exception:
                pass

        filtered_series = []
        for row in series_catalog:
            if not isinstance(row, dict):
                continue
            try:
                sid = int(row.get("series_id") or 0)
                cid = int(row.get("category_id") or 0)
                bid = int(row.get("brand_id") or 0)
            except Exception:
                continue
            if sid <= 0:
                continue
            if category_id > 0 and cid != category_id:
                continue
            if brand_id > 0 and bid != brand_id:
                continue
            if series_id > 0 and sid != series_id:
                continue
            rec = dict(row)
            rec["series_id"] = sid
            rec["category_id"] = cid
            rec["brand_id"] = bid
            rec["record_key"] = str(rec.get("record_key") or f"series:{cid}:{bid}:{sid}")
            filtered_series.append(rec)
        filtered_series.sort(key=lambda r: r["record_key"])
        if not filtered_series:
            st.metric("skipped", True)
            return {"syncMode": mode, "trialMode": trial_mode, "skipped": True, "reason": "no_series_matched_filters"}

        cursor_key = "cursor_full" if mode == "full" else "cursor_incremental"
        cursor = str(next_state.get(cursor_key) or "")
        start_index = 0
        if cursor:
            for idx, row in enumerate(filtered_series):
                if row["record_key"] > cursor:
                    start_index = idx
                    break
            else:
                start_index = 0
        batch = filtered_series[start_index : start_index + max_series_batch]
        reached_end = start_index + len(batch) >= len(filtered_series)
        st.metric("batchSize", len(batch))
        st.metric("startIndex", start_index)

    bloom = BloomFilter(
        bits=int(ctx.inputs.get("bloomBits") or 8000000),
        encoded=str(next_state.get("bloom") or ""),
    )

    last_successful_cursor = cursor
    pages_fetched = 0
    series_seen = 0
    series_ok = 0
    series_failed = 0
    emitted_total = 0
    inserted_total = 0
    deduped_total = 0
    skipped_total = 0
    fresh_product_count = 0
    error_samples = []
    stop_reason = "batch_complete"
    trial_truncated = False
    seen_in_run: set[str] = set()

    stage_label = "分批抓取并写入试跑商品数据集" if trial_mode else "分批抓取并原子入库商品"
    with ctx.stage("sync_product_batches", stage_label) as st:
        for series in batch:
            series_seen += 1
            sid = int(series["series_id"])
            cid = int(series["category_id"])
            bid = int(series["brand_id"])
            page = 1
            consecutive_empty = 0
            series_finished = False
            series_items = []
            series_fresh_pids = []
            series_bloom_backfill_pids = []
            try:
                while True:
                    if mode == "full" and max_pages_full > 0 and page > max_pages_full:
                        if trial_mode:
                            trial_truncated = True
                            series_finished = True
                            stop_reason = "trial_page_limit"
                            break
                        raise RuntimeError(f"maxPagesFull reached for series {sid}; refusing silent truncation")
                    if mode == "incremental" and max_pages_inc > 0 and page > max_pages_inc:
                        if trial_mode:
                            trial_truncated = True
                            series_finished = True
                            stop_reason = "trial_page_limit"
                            break
                        raise RuntimeError(f"maxPagesIncremental reached for series {sid}; refusing silent truncation")
                    if page > 2000:
                        raise RuntimeError(f"hard pagination guard reached for series {sid}")

                    data = client.fetch_products_page(
                        category_id=cid,
                        brand_id=bid,
                        series_id=sid,
                        page=page,
                        sort_type=1 if mode == "full" else 2,
                        max_attempts=4,
                    )
                    rows = data.get("data") if isinstance(data, dict) else []
                    if not isinstance(rows, list):
                        rows = []
                    pages_fetched += 1

                    valid_rows = [r for r in rows if isinstance(r, dict) and r.get("id") is not None]
                    if mode == "incremental":
                        # 1. Primary check: persistent Bloom filter + in-run seen set
                        bloom_candidates = []
                        for row in valid_rows:
                            pid = row["id"]
                            pid_str = str(pid)
                            if pid_str in seen_in_run or bloom.seen(pid):
                                continue
                            bloom_candidates.append((row, pid, pid_str, f"product:{pid}"))

                        # 2. Secondary check: dataset-level dedupe store for Bloom misses
                        if bloom_candidates:
                            cand_keys = [rkey for _, _, _, rkey in bloom_candidates]
                            unseen_keys = set(ctx.dedupe.check_new(PRODUCTS_DEDUPE_NAMESPACE, cand_keys))
                        else:
                            unseen_keys = set()

                        fresh_on_page = 0
                        for row, pid, pid_str, rkey in bloom_candidates:
                            seen_in_run.add(pid_str)
                            if rkey in unseen_keys:
                                series_items.append(
                                    normalize_product(
                                        row,
                                        series,
                                        mode=mode,
                                        trial_mode=trial_mode,
                                        fetched_at=now_iso,
                                    )
                                )
                                series_fresh_pids.append(pid)
                                fresh_on_page += 1
                            else:
                                # Known in dataset dedupe but missing from Bloom; backfill Bloom on non-trial commit
                                series_bloom_backfill_pids.append(pid)

                        if fresh_on_page == 0:
                            consecutive_empty += 1
                        else:
                            consecutive_empty = 0
                        if consecutive_empty >= 2:
                            series_finished = True
                            break
                    else:
                        for row in valid_rows:
                            pid = row["id"]
                            pid_str = str(pid)
                            if pid_str in seen_in_run:
                                continue
                            seen_in_run.add(pid_str)
                            series_items.append(
                                normalize_product(
                                    row,
                                    series,
                                    mode=mode,
                                    trial_mode=trial_mode,
                                    fetched_at=now_iso,
                                )
                            )
                            if not bloom.seen(pid):
                                series_fresh_pids.append(pid)

                    if not rows or not bool(data.get("has_more")):
                        series_finished = True
                        break
                    page += 1
                    client.pause()

                if not series_finished:
                    raise RuntimeError(f"series {sid} ended without a terminal pagination state")
            except Exception as exc:
                message = str(exc)
                if message.startswith("AUTH_EXPIRED") or message.startswith("SIGNATURE_INVALID"):
                    raise
                series_failed += 1
                stop_reason = "series_failed"
                if len(error_samples) < 20:
                    error_samples.append({
                        "series_id": sid,
                        "type": type(exc).__name__,
                        "message": message[:240],
                    })
                ctx.log("Series fetch failed", level="error", series_id=sid, error=message[:240])
                break

            # Keep ctx.emit OUTSIDE broad try/except so persistence failures ALWAYS fail the stage/run.
            if trial_mode:
                emit_res = ctx.emit(
                    PRODUCTS_TRIAL_DATASET,
                    series_items,
                    business_key="record_key",
                    mode="full",
                    dedupe_namespace=f"dataset:{PRODUCTS_TRIAL_DATASET}",
                )
                emitted_total += len(series_items)
                inserted_total += int(emit_res.get("inserted") or 0)
                deduped_total += int(emit_res.get("deduped") or 0)
                skipped_total += int(emit_res.get("skipped") or 0)
                fresh_product_count += len(series_fresh_pids)
                series_ok += 1
                client.pause()
            else:
                emit_res = ctx.emit(
                    PRODUCTS_DATASET,
                    series_items,
                    business_key="record_key",
                    mode=mode,
                    dedupe_namespace=PRODUCTS_DEDUPE_NAMESPACE,
                )
                emitted_total += len(series_items)
                inserted_total += int(emit_res.get("inserted") or 0)
                deduped_total += int(emit_res.get("deduped") or 0)
                skipped_total += int(emit_res.get("skipped") or 0)

                # ONLY AFTER ctx.emit succeeds: advance bloom & per-batch checkpoint cursor
                for pid in series_fresh_pids:
                    bloom.add(pid)
                for pid in series_bloom_backfill_pids:
                    bloom.add(pid)
                fresh_product_count += len(series_fresh_pids)
                series_ok += 1
                last_successful_cursor = series["record_key"]

                next_state[cursor_key] = last_successful_cursor
                next_state["bloom"] = bloom.encode()
                next_state["approximately_known_products"] = (
                    int(next_state.get("approximately_known_products") or 0) + len(series_fresh_pids)
                )
                next_state["updated_at"] = now_iso
                ctx.checkpoint.set(PRODUCT_SYNC_STATE_KEY, next_state, namespace=SHARED_STATE_NAMESPACE)
                client.pause()

        st.metric("seriesSeen", series_seen)
        st.metric("seriesOk", series_ok)
        st.metric("seriesFailed", series_failed)
        st.metric("pagesFetched", pages_fetched)
        st.metric("inserted", inserted_total)
        st.metric("deduped", deduped_total)
        st.metric("skipped", skipped_total)

    with ctx.stage("finalize_cycle_checkpoint", "更新批次周期状态与游标") as st:
        if trial_mode:
            cycle_completed = False
            next_cursor = str(state.get(cursor_key) or "")
            st.metric("trialMode", True)
            st.metric("stateChanged", False)
            st.metric("cycleCompleted", False)
            st.metric("nextCursor", next_cursor)
        else:
            cycle_completed = bool(reached_end and series_failed == 0)
            if cycle_completed:
                next_cursor = ""
                next_state["last_incremental_completed_at" if mode == "incremental" else "last_full_completed_at"] = now_iso
                if mode == "full":
                    next_state["baseline_complete"] = True
            else:
                next_cursor = last_successful_cursor
            next_state[cursor_key] = next_cursor
            next_state["bloom"] = bloom.encode()
            next_state["updated_at"] = now_iso
            ctx.checkpoint.set(PRODUCT_SYNC_STATE_KEY, next_state, namespace=SHARED_STATE_NAMESPACE)
            st.metric("trialMode", False)
            st.metric("stateChanged", True)
            st.metric("cycleCompleted", cycle_completed)
            st.metric("nextCursor", next_cursor)

    return {
        "syncMode": mode,
        "trialMode": trial_mode,
        "stateChanged": not trial_mode,
        "trialTruncated": trial_truncated,
        "targetDataset": PRODUCTS_TRIAL_DATASET if trial_mode else PRODUCTS_DATASET,
        "seriesCatalogSize": len(filtered_series),
        "batchStartIndex": start_index,
        "batchSize": len(batch),
        "seriesSeen": series_seen,
        "seriesOk": series_ok,
        "seriesFailed": series_failed,
        "pagesFetched": pages_fetched,
        "emittedItems": emitted_total,
        "insertedItems": inserted_total,
        "dedupedItems": deduped_total,
        "skippedItems": skipped_total,
        "freshProducts": fresh_product_count,
        "reachedEndOfCatalog": reached_end,
        "cycleCompleted": cycle_completed,
        "nextCursor": next_cursor,
        "stopReason": stop_reason,
        "errors": error_samples,
    }
'''


WF_NEW_PRODUCTS_INC_CODE = '''"""雷小安新品增量同步 (wf_37646e056fc9) - Thin Code Flow reusing shared.lxa_client."""

from shared.lxa_client import (
    LxaClient,
    PRODUCTS_DATASET,
    PRODUCTS_DEDUPE_NAMESPACE,
    normalize_product,
    utc_now_iso,
)


def run(ctx):
    mode = "incremental"
    category_id = int(ctx.inputs.get("categoryId") or 0)
    brand_id = int(ctx.inputs.get("brandId") or 0)
    series_id = int(ctx.inputs.get("seriesId") or 0)
    max_series = int(ctx.inputs.get("maxSeries") or 0)
    max_pages_inc = max(1, int(ctx.inputs.get("maxPagesIncremental") or 3))
    probe_only = bool(ctx.inputs.get("probeOnly"))

    if probe_only:
        with ctx.stage("resolve_series_targets", "探测运行环境") as st:
            st.metric("probeOnly", True)
        return {
            "probeOnly": True,
            "pythonHttp": "httpx",
            "aes": "cryptography",
            "mode": mode,
        }

    client = LxaClient.from_ctx(ctx, pause_range=(0.3, 0.8), max_attempts=4)

    with ctx.stage("resolve_series_targets", "解析目标分类品牌与系列") as st:
        series_list = client.discover_series_targets(
            category_id=category_id,
            brand_id=brand_id,
            series_id=series_id,
            max_series=max_series,
        )
        st.metric("targetSeriesCount", len(series_list))

    pages_fetched = 0
    series_seen = 0
    series_ok = 0
    series_failed = 0
    inserted_total = 0
    deduped_total = 0
    skipped_total = 0
    errors = []
    fetched_at = utc_now_iso()

    with ctx.stage("sync_new_products", "串行抓取并增量入库新品") as st:
        for series in series_list:
            series_seen += 1
            sid = int(series.get("series_id") or series.get("id") or 0)
            cid = int(series.get("category_id") or 0)
            bid = int(series.get("brand_id") or 0)
            series_items = []
            fetch_ok = False
            try:
                for page in range(1, max_pages_inc + 1):
                    data = client.fetch_products_page(
                        category_id=cid,
                        brand_id=bid,
                        series_id=sid,
                        page=page,
                        sort_type=2,
                        max_attempts=4,
                    )
                    rows = data.get("data") if isinstance(data, dict) else []
                    if not isinstance(rows, list):
                        rows = []
                    pages_fetched += 1
                    for row in rows:
                        if isinstance(row, dict) and row.get("id") is not None:
                            series_items.append(
                                normalize_product(row, series, mode=mode, fetched_at=fetched_at)
                            )
                    if not rows or not data.get("has_more"):
                        break
                    client.pause((0.3, 0.8))
                fetch_ok = True
            except Exception as exc:
                series_failed += 1
                if len(errors) < 100:
                    errors.append({
                        "series_id": sid,
                        "stage": "products",
                        "type": type(exc).__name__,
                        "message": str(exc)[:180],
                    })
                ctx.log("New-product series sync error", level="error", series_id=sid, error=str(exc)[:180])

            # Keep ctx.emit outside try/except so persistence failures always surface loudly.
            if fetch_ok:
                emit_res = ctx.emit(
                    PRODUCTS_DATASET,
                    series_items,
                    business_key="record_key",
                    mode="incremental",
                    dedupe_namespace=PRODUCTS_DEDUPE_NAMESPACE,
                )
                inserted_total += int(emit_res.get("inserted") or 0)
                deduped_total += int(emit_res.get("deduped") or 0)
                skipped_total += int(emit_res.get("skipped") or 0)
                series_ok += 1
            client.pause((0.3, 0.8))

        st.metric("seriesSeen", series_seen)
        st.metric("seriesOk", series_ok)
        st.metric("seriesFailed", series_failed)
        st.metric("pagesFetched", pages_fetched)
        st.metric("inserted", inserted_total)
        st.metric("deduped", deduped_total)
        st.metric("skipped", skipped_total)

    return {
        "mode": mode,
        "sort_type": 2,
        "series_seen": series_seen,
        "series_ok": series_ok,
        "series_failed": series_failed,
        "pages_fetched": pages_fetched,
        "inserted_count": inserted_total,
        "deduped_count": deduped_total,
        "skipped_count": skipped_total,
        "errors": errors,
    }
'''


def _secret_input(name: str, label: str, description: str) -> dict[str, Any]:
    return {
        "name": name,
        "type": "string",
        "label": label,
        "description": description,
        "default": "",
        "required": False,
        "secret": True,
    }


def build_optional_lxa_legacy_workflows() -> list[dict[str, Any]]:
    """Return optional legacy LXA workflows (migrated ONLY if already present on target)."""
    wf_new_products_inc = {
        "kind": "code_flow",
        "version": "1.0",
        "id": "wf_37646e056fc9",
        "name": "雷小安新品增量同步",
        "description": (
            "仅同步雷小安新品，复用 shared.lxa_client 与统一数据集级去重命名空间 "
            "dataset:lxa_market_products，避免跨流程重复入库；不更新旧商品价格。"
        ),
        "entryCode": WF_NEW_PRODUCTS_INC_CODE,
        "inputs": [
            {
                "name": "categoryId",
                "type": "number",
                "label": "一级分类 ID",
                "description": "一级分类 ID；0 表示全部分类",
                "default": 1,
                "required": False,
                "secret": False,
            },
            {
                "name": "brandId",
                "type": "number",
                "label": "品牌 ID",
                "description": "品牌 ID；0 表示该分类下全部品牌",
                "default": 0,
                "required": False,
                "secret": False,
            },
            {
                "name": "seriesId",
                "type": "number",
                "label": "系列 ID",
                "description": "系列 ID；大于 0 时只抓该系列",
                "default": 0,
                "required": False,
                "secret": False,
            },
            {
                "name": "maxSeries",
                "type": "number",
                "label": "最大系列数",
                "description": "本次最多处理的系列数；0 表示不限制",
                "default": 200,
                "required": False,
                "secret": False,
            },
            {
                "name": "maxPagesIncremental",
                "type": "number",
                "label": "单系列最大检查页数",
                "description": "新品增量模式下每个系列最多检查页数",
                "default": 3,
                "required": False,
                "secret": False,
            },
            _secret_input("accessToken", "Bearer Token（可选覆盖）", "可选运行时覆盖；默认从加密凭据 lxa_api 读取"),
            _secret_input("signKey", "签名密钥（可选覆盖）", "可选运行时覆盖；默认从加密凭据 lxa_api 读取"),
            _secret_input("decryptKey", "AES 解密密钥（可选覆盖）", "可选运行时覆盖；默认从加密凭据 lxa_api 读取"),
            _secret_input("registrationId", "设备注册 ID（可选覆盖）", "可选运行时覆盖；默认从加密凭据 lxa_api 读取"),
            {
                "name": "probeOnly",
                "type": "boolean",
                "label": "仅环境探测",
                "description": "仅探测运行环境，不访问雷小安接口",
                "default": False,
                "required": False,
                "secret": False,
            },
        ],
        "outputs": [
            {"datasetName": "lxa_market_products", "businessKeyField": "record_key", "label": "雷小安商品行情"},
        ],
        "requiredSecrets": [LXA_SECRET_PROFILE_NAME],
        "sharedModules": [LXA_SHARED_MODULE_NAME],
        "dependsOn": ["wf_1277057711ff"],
        "autoTriggerOnUpstream": False,
        "timeoutSeconds": 3600,
        "browserMode": "none",
    }
    return [wf_new_products_inc]


def build_lxa_code_flow_workflows(*, include_optional_legacy: bool = False) -> list[dict[str, Any]]:
    """Return the active LXA Code Flow workflow payloads preserving live rule IDs & schemas.

    By default returns the 2 active production rules (`wf_1277057711ff`, `wf_779e4bec9626`).
    Pass `include_optional_legacy=True` only when explicitly including legacy `wf_37646e056fc9`.
    """
    wf_dimensions = {
        "kind": "code_flow",
        "version": "1.0",
        "id": "wf_1277057711ff",
        "name": "雷小安分类品牌系列同步",
        "description": (
            "同步一级/二级分类、分类品牌关系与全部系列；支持 full 全量刷新和 incremental "
            "按内容哈希增量更新，并将系列目录写入共享缓存供商品流程使用。"
        ),
        "entryCode": WF_DIMENSIONS_CODE,
        "inputs": [
            {
                "name": "syncMode",
                "type": "string",
                "label": "同步模式",
                "description": "full=全量刷新；incremental=仅输出新增或变更记录",
                "default": "incremental",
                "required": False,
                "secret": False,
                "options": ["full", "incremental"],
            },
            {
                "name": "categoryId",
                "type": "number",
                "label": "一级分类 ID",
                "description": "可选一级分类 ID；0 表示全部",
                "default": 0,
                "required": False,
                "secret": False,
            },
            _secret_input("accessToken", "Bearer Token（可选覆盖）", "可选运行时覆盖；默认从加密凭据 lxa_api 读取"),
            _secret_input("signKey", "签名密钥（可选覆盖）", "可选运行时覆盖；默认从加密凭据 lxa_api 读取"),
            _secret_input("decryptKey", "AES 解密密钥（可选覆盖）", "可选运行时覆盖；默认从加密凭据 lxa_api 读取"),
            _secret_input("registrationId", "设备注册 ID（可选覆盖）", "可选运行时覆盖；默认从加密凭据 lxa_api 读取"),
            {
                "name": "probeOnly",
                "type": "boolean",
                "label": "仅环境探测",
                "description": "仅检查运行环境，不访问雷小安接口",
                "default": False,
                "required": False,
                "secret": False,
            },
        ],
        "outputs": [
            {"datasetName": "lxa_categories", "businessKeyField": "record_key", "label": "雷小安分类"},
            {"datasetName": "lxa_brands", "businessKeyField": "record_key", "label": "雷小安分类品牌关系"},
            {"datasetName": "lxa_series", "businessKeyField": "record_key", "label": "雷小安系列"},
        ],
        "requiredSecrets": [LXA_SECRET_PROFILE_NAME],
        "sharedModules": [LXA_SHARED_MODULE_NAME],
        "dependsOn": [],
        "autoTriggerOnUpstream": False,
        "timeoutSeconds": 1800,
        "browserMode": "none",
    }

    wf_products_full_inc = {
        "kind": "code_flow",
        "version": "1.0",
        "id": "wf_779e4bec9626",
        "name": "雷小安商品全量与新品增量同步",
        "description": (
            "从共享系列目录分批处理商品。full 全量回扫并更新商品行情；incremental 使用持久 Bloom 过滤"
            "结合统一数据集级去重与连续两页无新品停止规则；支持 trialMode 试跑隔离。"
        ),
        "entryCode": WF_PRODUCTS_FULL_INC_CODE,
        "inputs": [
            {
                "name": "syncMode",
                "type": "string",
                "label": "同步模式",
                "description": "full=商品全量回扫；incremental=只抓新品",
                "default": "incremental",
                "required": False,
                "secret": False,
                "options": ["full", "incremental"],
            },
            {
                "name": "trialMode",
                "type": "boolean",
                "label": "试跑模式",
                "description": "试跑模式：输出到试跑数据集，不推进生产游标、布隆过滤器或基线状态",
                "default": False,
                "required": False,
                "secret": False,
            },
            _secret_input("accessToken", "Bearer Token（可选覆盖）", "可选运行时覆盖；默认从加密凭据 lxa_api 读取"),
            _secret_input("signKey", "签名密钥（可选覆盖）", "可选运行时覆盖；默认从加密凭据 lxa_api 读取"),
            _secret_input("decryptKey", "AES 解密密钥（可选覆盖）", "可选运行时覆盖；默认从加密凭据 lxa_api 读取"),
            _secret_input("registrationId", "设备注册 ID（可选覆盖）", "可选运行时覆盖；默认从加密凭据 lxa_api 读取"),
            {
                "name": "maxSeriesBatch",
                "type": "number",
                "label": "单批最大系列数",
                "description": "每次任务处理的最大系列数",
                "default": 100,
                "required": False,
                "secret": False,
            },
            {
                "name": "maxPagesFull",
                "type": "number",
                "label": "全量单系列最大页数",
                "description": "每个系列全量最大页数；0 表示不限制；试跑模式达到上限会正常停止",
                "default": 0,
                "required": False,
                "secret": False,
            },
            {
                "name": "maxPagesIncremental",
                "type": "number",
                "label": "增量单系列最大页数",
                "description": "每个系列新品安全页数上限；0 表示不限制",
                "default": 200,
                "required": False,
                "secret": False,
            },
            {
                "name": "categoryId",
                "type": "number",
                "label": "一级分类 ID",
                "description": "可选一级分类 ID；0 表示全部",
                "default": 0,
                "required": False,
                "secret": False,
            },
            {
                "name": "brandId",
                "type": "number",
                "label": "品牌 ID",
                "description": "可选品牌 ID；0 表示全部",
                "default": 0,
                "required": False,
                "secret": False,
            },
            {
                "name": "seriesId",
                "type": "number",
                "label": "系列 ID",
                "description": "可选系列 ID；0 表示全部",
                "default": 0,
                "required": False,
                "secret": False,
            },
            {
                "name": "probeOnly",
                "type": "boolean",
                "label": "仅环境探测",
                "description": "仅检查运行环境，不访问雷小安接口",
                "default": False,
                "required": False,
                "secret": False,
            },
        ],
        "outputs": [
            {"datasetName": "lxa_market_products", "businessKeyField": "record_key", "label": "雷小安商品行情"},
            {"datasetName": "lxa_market_products_trial", "businessKeyField": "record_key", "label": "雷小安商品试跑数据集"},
        ],
        "requiredSecrets": [LXA_SECRET_PROFILE_NAME],
        "sharedModules": [LXA_SHARED_MODULE_NAME],
        "dependsOn": ["wf_1277057711ff"],
        "autoTriggerOnUpstream": False,
        "timeoutSeconds": 3600,
        "browserMode": "none",
    }

    active = [wf_dimensions, wf_products_full_inc]
    if include_optional_legacy:
        active.extend(build_optional_lxa_legacy_workflows())
    return active
