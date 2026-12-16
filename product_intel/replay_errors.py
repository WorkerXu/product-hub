"""Shared exception hierarchy for Product Hub model transport and replay integrity.

Kept dependency-free so `replay_bundle`, `image_prep`, `model_client`, and engines can share
exact exception types without circular imports.

Hierarchy:
- `ModelClientError(RuntimeError)`
- `ReplayError(RuntimeError)`
  - `ModelReplayMissError(ModelClientError, ReplayError)`
    - `ReplayIntegrityError(ModelReplayMissError)`  (missing/extra event, hash mismatch, corrupt blob/manifest)
  - `ReplayOfflineGuardError(ReplayError)`          (attempted network/SSH/MySQL in replay mode)
  - `ReplayInputConflictError(ReplayError)`         (fetched image SHA-256 conflicts with sealed snapshot)
"""

from __future__ import annotations


class ModelClientError(RuntimeError):
    """Base error raised on LLM/Embedding transport or protocol failures."""

    def __init__(self, message: str, *, error_type: str = "client_error") -> None:
        super().__init__(message)
        self.error_type = error_type


class ReplayError(RuntimeError):
    """Base error for replay integrity, offline-guard, and input-conflict violations.

    Must NEVER be swallowed by routine image-fetch or model-client degradation blocks.
    """

    def __init__(self, message: str, *, error_type: str = "replay_error") -> None:
        super().__init__(message)
        self.error_type = error_type


class ModelReplayMissError(ModelClientError, ReplayError):
    """Raised in replay mode when a recorded event or canonicalized request is missing."""

    def __init__(self, message: str, *, error_type: str = "replay_miss") -> None:
        ModelClientError.__init__(self, message, error_type=error_type)


class ReplayIntegrityError(ModelReplayMissError):
    """Raised when a replay bundle is corrupted, incomplete, mismatched, or has unconsumed events."""

    def __init__(self, message: str) -> None:
        super().__init__(message, error_type="replay_integrity_error")


class ReplayOfflineGuardError(ReplayError):
    """Raised when replay mode attempts to touch network, SSH, MySQL, or external image sources."""

    def __init__(self, message: str) -> None:
        super().__init__(message, error_type="replay_offline_guard")


class ReplayInputConflictError(ReplayError):
    """Raised during signed recording when fetched image bytes conflict with expected input SHA-256."""

    def __init__(self, message: str) -> None:
        super().__init__(message, error_type="replay_input_conflict")
