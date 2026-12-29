"""Cockpit secrets vault: secure local storage for passwords and API keys.

Secrets live cockpit-side in ``<auth_dir>/vault.json`` (dir mode 0700,
file mode 0600) using ``file_lock`` + atomic write + fsync.

``list_secrets()`` and metadata responses NEVER return raw secret values.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from herdr_master.cockpit.fs_lock import file_lock

logger = logging.getLogger(__name__)

VAULT_FILENAME = "vault.json"
LOCK_FILENAME = ".vault.lock"
VALID_SCOPES = ("global", "project")
_KEY_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,127}$")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _default_auth_dir() -> Path:
    return Path.home() / ".config" / "aihead-cockpit"


def _fsync_dir(directory: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(os.fspath(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def validate_secret_key(key: str) -> str:
    """Validate a secret key as a safe slug or environment variable name."""
    if not isinstance(key, str):
        raise ValueError("Secret key must be a string.")
    cleaned = key.strip()
    if not cleaned or not _KEY_RE.match(cleaned):
        raise ValueError(
            "Invalid secret key: use 1-128 characters matching [A-Za-z0-9_][A-Za-z0-9_-]*."
        )
    return cleaned


def validate_secret_scope(scope: str | None) -> str:
    """Validate and normalize secret scope ('global' or 'project')."""
    if scope is None or scope == "":
        return "global"
    if not isinstance(scope, str):
        raise ValueError("scope must be a string.")
    cleaned = scope.strip().lower()
    if not cleaned:
        return "global"
    if cleaned not in VALID_SCOPES:
        raise ValueError(f"scope must be one of: {', '.join(VALID_SCOPES)}")
    return cleaned


def _safe_metadata(key: str, entry: dict[str, Any]) -> dict[str, Any]:
    """Build a public metadata dict that NEVER includes the raw secret value."""
    return {
        "key": key,
        "label": str(entry.get("label") or ""),
        "scope": str(entry.get("scope") or "global"),
        "created_ms": int(entry.get("created_ms") or 0),
        "updated_ms": int(entry.get("updated_ms") or 0),
        "is_set": True,
    }


def _empty_document() -> dict[str, Any]:
    return {"version": 1, "secrets": {}}


def _read_document(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_document()
    except OSError as exc:
        raise OSError(f"Cannot read vault store: {exc}") from exc
    if not raw.strip():
        return _empty_document()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("cockpit vault: store corrupt (%s); starting empty", exc)
        return _empty_document()
    if not isinstance(data, dict) or not isinstance(data.get("secrets"), dict):
        return _empty_document()
    secrets_map = {
        str(k): v
        for k, v in data["secrets"].items()
        if isinstance(k, str) and isinstance(v, dict)
    }
    return {"version": int(data.get("version", 1) or 1), "secrets": secrets_map}


def _write_document(path: Path, data: dict[str, Any]) -> None:
    directory = path.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
    payload = (json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=os.fspath(directory)
    )
    tmp_path = Path(tmp_name)
    try:
        if hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        if os.name != "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        _fsync_dir(directory)
    finally:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass


class VaultStore:
    """Secure secrets store rooted at ``<auth_dir>/vault.json`` (mode 0600)."""

    def __init__(self, auth_dir: str | Path | None = None) -> None:
        self.directory = Path(auth_dir) if auth_dir is not None else _default_auth_dir()
        self.path = self.directory / VAULT_FILENAME
        self.lock_path = self.directory / LOCK_FILENAME

    def _ensure_dir(self) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(self.directory, 0o700)
            except OSError:
                pass

    def set_secret(
        self,
        key: str,
        value: str,
        *,
        label: str | None = None,
        description: str | None = None,
        scope: str | None = None,
    ) -> dict[str, Any]:
        """Store or update a secret. Returns safe metadata (never raw value)."""
        cleaned_key = validate_secret_key(key)
        if not isinstance(value, str) or not value:
            raise ValueError("Secret value must be a non-empty string.")
        if "\x00" in value:
            raise ValueError("Secret value must not contain null bytes.")
        if label is not None and not isinstance(label, str):
            raise ValueError("label must be a string.")
        if description is not None and not isinstance(description, str):
            raise ValueError("description must be a string.")
        resolved_label = label if label is not None else description
        validated_scope = validate_secret_scope(scope) if scope is not None else None

        self._ensure_dir()
        with file_lock(self.lock_path):
            doc = _read_document(self.path)
            existing = doc["secrets"].get(cleaned_key)
            now = _now_ms()
            if isinstance(existing, dict):
                created_ms = int(existing.get("created_ms") or now)
                final_label = (
                    resolved_label.strip()
                    if resolved_label is not None
                    else str(existing.get("label") or "")
                )
                final_scope = (
                    validated_scope
                    if validated_scope is not None
                    else str(existing.get("scope") or "global")
                )
            else:
                created_ms = now
                final_label = resolved_label.strip() if resolved_label is not None else ""
                final_scope = validated_scope if validated_scope is not None else "global"

            entry = {
                "key": cleaned_key,
                "value": value,
                "label": final_label,
                "scope": final_scope,
                "created_ms": created_ms,
                "updated_ms": now,
            }
            doc["secrets"][cleaned_key] = entry
            _write_document(self.path, doc)
            return _safe_metadata(cleaned_key, entry)

    def get_secret(self, key: str) -> str | None:
        """Retrieve a raw secret value by key, or None if not found."""
        cleaned_key = validate_secret_key(key)
        if not self.path.is_file():
            return None
        self._ensure_dir()
        with file_lock(self.lock_path, shared=True):
            doc = _read_document(self.path)
            entry = doc["secrets"].get(cleaned_key)
            if not isinstance(entry, dict):
                return None
            val = entry.get("value")
            return val if isinstance(val, str) else None

    def delete_secret(self, key: str) -> bool:
        """Delete a secret by key. Returns True if it existed and was removed."""
        cleaned_key = validate_secret_key(key)
        if not self.path.is_file():
            return False
        self._ensure_dir()
        with file_lock(self.lock_path):
            doc = _read_document(self.path)
            if cleaned_key not in doc["secrets"]:
                return False
            del doc["secrets"][cleaned_key]
            _write_document(self.path, doc)
            return True

    def list_secrets(self, *, scope: str | None = None) -> list[dict[str, Any]]:
        """List stored secret metadata. NEVER returns raw secret values."""
        scope_filter = validate_secret_scope(scope) if scope is not None and scope != "" else None
        if not self.path.is_file():
            return []
        self._ensure_dir()
        with file_lock(self.lock_path, shared=True):
            doc = _read_document(self.path)
        items: list[dict[str, Any]] = []
        for entry_key in sorted(doc["secrets"]):
            entry = doc["secrets"][entry_key]
            if not isinstance(entry, dict):
                continue
            meta = _safe_metadata(entry_key, entry)
            if scope_filter is not None and meta["scope"] != scope_filter:
                continue
            items.append(meta)
        return items


def set_secret(
    key: str,
    value: str,
    *,
    label: str | None = None,
    description: str | None = None,
    scope: str | None = None,
    auth_dir: str | Path | None = None,
) -> dict[str, Any]:
    return VaultStore(auth_dir).set_secret(
        key, value, label=label, description=description, scope=scope
    )


def get_secret(key: str, *, auth_dir: str | Path | None = None) -> str | None:
    return VaultStore(auth_dir).get_secret(key)


def delete_secret(key: str, *, auth_dir: str | Path | None = None) -> bool:
    return VaultStore(auth_dir).delete_secret(key)


def list_secrets(
    *, scope: str | None = None, auth_dir: str | Path | None = None
) -> list[dict[str, Any]]:
    return VaultStore(auth_dir).list_secrets(scope=scope)
