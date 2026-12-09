"""Secret encryption (Fernet), input masking, and runtime log/payload redaction."""

from __future__ import annotations

import os
from pathlib import Path
import re
import threading
from typing import Any

from cryptography.fernet import Fernet, InvalidToken


_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "secret",
    "token",
    "password",
    "passwd",
    "pwd",
    "apikey",
    "api_key",
    "signkey",
    "sign_key",
    "decryptkey",
    "decrypt_key",
    "privatekey",
    "private_key",
    "accesskey",
    "access_key",
    "credential",
    "authorization",
    "cookie",
    "authtoken",
    "auth_token",
    "registrationid",
    "registration_id",
)

_SENSITIVE_KEY_NORMALIZE_RE = re.compile(r"[^a-z0-9_]+")
_FERNET_PREFIX = "enc:fernet:"
_MASKED_SENTINEL_RE = re.compile(r"^(\*{3,}|•{4,}.{0,2}|.{1,4}••••.{1,4})$")


def is_sensitive_key(key_name: str) -> bool:
    """Return True if an input or field name looks like a credential/secret."""
    clean = _SENSITIVE_KEY_NORMALIZE_RE.sub("", str(key_name or "").strip().lower())
    if not clean:
        return False
    compact = clean.replace("_", "")
    for token in _SENSITIVE_KEY_TOKENS:
        tok_compact = token.replace("_", "")
        if token in clean or tok_compact in compact:
            return True
    return False


def mask_secret_value(plaintext: str) -> str:
    """Return a non-reversible masked preview of a stored secret."""
    s = str(plaintext or "").strip()
    if not s:
        return ""
    if len(s) < 12:
        return "••••"
    return f"••••{s[-2:]}"


def is_masked_placeholder(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    s = value.strip()
    if not s:
        return False
    return bool(_MASKED_SENTINEL_RE.fullmatch(s))


def extract_secret_input_names(input_schemas: list[dict[str, Any]] | None) -> set[str]:
    names: set[str] = set()
    for item in input_schemas or ():
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        if bool(item.get("secret")) or is_sensitive_key(name):
            names.add(name)
    return names


def redact_inputs(
    inputs: dict[str, Any] | None,
    input_schemas: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a copy of inputs with sensitive values replaced by '***'."""
    if not isinstance(inputs, dict):
        return {}
    secret_names = extract_secret_input_names(input_schemas)
    return _redact_mapping_keys(inputs, secret_names)


def _redact_mapping_keys(mapping: dict[str, Any], explicit_secret_names: set[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for raw_k, raw_v in mapping.items():
        k = str(raw_k)
        if k in explicit_secret_names or is_sensitive_key(k):
            if raw_v is None or raw_v == "":
                out[k] = raw_v
            else:
                out[k] = "***"
        elif isinstance(raw_v, dict):
            out[k] = _redact_mapping_keys(raw_v, explicit_secret_names)
        elif isinstance(raw_v, list):
            out[k] = [
                _redact_mapping_keys(el, explicit_secret_names) if isinstance(el, dict) else el
                for el in raw_v
            ]
        else:
            out[k] = raw_v
    return out


def collect_secret_values_from_inputs(
    inputs: dict[str, Any] | None,
    input_schemas: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Extract live raw secret values supplied via runtime inputs for redaction registration."""
    if not isinstance(inputs, dict):
        return []
    secret_names = extract_secret_input_names(input_schemas)
    found: list[str] = []

    def _walk(mapping: dict[str, Any]) -> None:
        for raw_k, raw_v in mapping.items():
            k = str(raw_k)
            if k in secret_names or is_sensitive_key(k):
                if isinstance(raw_v, str) and raw_v.strip() and not is_masked_placeholder(raw_v):
                    found.append(raw_v)
            elif isinstance(raw_v, dict):
                _walk(raw_v)
            elif isinstance(raw_v, list):
                for el in raw_v:
                    if isinstance(el, dict):
                        _walk(el)

    _walk(inputs)
    return found


def find_redacted_secret_inputs(
    inputs: dict[str, Any] | None,
    input_schemas: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Return sensitive input keys whose runtime values are masked placeholders (e.g. '***')."""
    if not isinstance(inputs, dict):
        return []
    secret_names = extract_secret_input_names(input_schemas)
    redacted_keys: list[str] = []

    def _walk(mapping: dict[str, Any], prefix: str = "") -> None:
        for raw_k, raw_v in mapping.items():
            k = str(raw_k)
            full_key = f"{prefix}.{k}" if prefix else k
            if k in secret_names or is_sensitive_key(k):
                if is_masked_placeholder(raw_v) and full_key not in redacted_keys:
                    redacted_keys.append(full_key)
            elif isinstance(raw_v, dict):
                _walk(raw_v, full_key)
            elif isinstance(raw_v, list):
                for idx, el in enumerate(raw_v):
                    if isinstance(el, dict):
                        _walk(el, f"{full_key}[{idx}]")

    _walk(inputs)
    return redacted_keys


class SecretBox:
    """Fernet encryption helper backed by a 0600 key file in `<data_dir>`."""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.key_file = self.data_dir / ".secret_profiles.key"
        self._lock = threading.Lock()
        self._fernet: Fernet | None = None

    def _get_fernet(self) -> Fernet:
        if self._fernet is not None:
            return self._fernet
        with self._lock:
            if self._fernet is not None:
                return self._fernet
            self.data_dir.mkdir(parents=True, exist_ok=True)
            if self.key_file.is_file():
                key = self.key_file.read_bytes().strip()
            else:
                key = Fernet.generate_key()
                tmp = self.data_dir / f".secret_profiles.key.tmp.{os.getpid()}"
                fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                try:
                    os.write(fd, key)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                os.replace(tmp, self.key_file)
            self._fernet = Fernet(key)
            return self._fernet

    def encrypt(self, plaintext: str) -> str:
        raw = str(plaintext or "")
        if not raw:
            return ""
        token = self._get_fernet().encrypt(raw.encode("utf-8")).decode("ascii")
        return f"{_FERNET_PREFIX}{token}"

    def decrypt(self, ciphertext: str) -> str:
        raw = str(ciphertext or "")
        if not raw:
            return ""
        if raw.startswith(_FERNET_PREFIX):
            token = raw[len(_FERNET_PREFIX):].encode("ascii")
            try:
                return self._get_fernet().decrypt(token).decode("utf-8")
            except InvalidToken as exc:
                raise ValueError("无法解密凭据字段，请检查本机密钥文件或重新保存凭据。") from exc
        return raw


class SecretRedactor:
    """Thread-safe runtime secret redactor for logs, errors, traces, and outputs."""

    def __init__(self, initial_secrets: list[str] | None = None) -> None:
        self._lock = threading.Lock()
        self._secrets: set[str] = set()
        self._sorted_cache: list[str] = []
        if initial_secrets:
            for item in initial_secrets:
                self.register(item)

    def register(self, value: Any) -> None:
        if not isinstance(value, str):
            return
        candidates = [value]
        stripped = value.strip()
        if stripped and stripped != value:
            candidates.append(stripped)
        added = False
        with self._lock:
            for cand in candidates:
                if len(cand) >= 6 and not is_masked_placeholder(cand) and cand not in self._secrets:
                    self._secrets.add(cand)
                    added = True
            if added:
                self._sorted_cache = sorted(self._secrets, key=len, reverse=True)

    def register_mapping(self, values: dict[str, Any] | None) -> None:
        if not isinstance(values, dict):
            return
        for val in values.values():
            if isinstance(val, str):
                self.register(val)
            elif isinstance(val, dict):
                self.register_mapping(val)

    def redact_text(self, text: str) -> str:
        if not text:
            return text
        with self._lock:
            secrets_list = list(self._sorted_cache)
        if not secrets_list:
            return text
        out = text
        for secret in secrets_list:
            if secret in out:
                out = out.replace(secret, "***")
        return out

    def redact_obj(self, obj: Any) -> Any:
        if obj is None or isinstance(obj, (int, float, bool)):
            return obj
        if isinstance(obj, str):
            return self.redact_text(obj)
        if isinstance(obj, list):
            return [self.redact_obj(item) for item in obj]
        if isinstance(obj, tuple):
            return [self.redact_obj(item) for item in obj]
        if isinstance(obj, dict):
            return {str(k): self.redact_obj(v) for k, v in obj.items()}
        return self.redact_text(str(obj))
