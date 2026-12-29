"""Cockpit secrets vault: secure local storage for passwords and API keys.

Secrets live cockpit-side in ``<auth_dir>/vault.json`` (dir mode 0700,
file mode 0600) using ``file_lock`` + atomic write + fsync.

Secret values are encrypted at rest before being written to ``vault.json``:
- On Windows (``os.name == "nt"``): Windows DPAPI via stdlib ``ctypes``
  (``CryptProtectData`` / ``CryptUnprotectData`` with
  ``CRYPTPROTECT_UI_FORBIDDEN``), stored as ``enc:dpapi:<base64>``.
- On Linux/macOS: uses ``cryptography.fernet.Fernet`` when ``cryptography`` is
  installed, stored as ``enc:fernet:<token>`` using a 32-byte key in
  ``<auth_dir>/vault.key`` (mode 0600, atomic create). When ``cryptography`` is
  not installed, falls back to a stdlib-only Encrypt-then-MAC scheme
  (HMAC-SHA256-derived encryption and MAC subkeys, 16-byte random nonce,
  HMAC-SHA256-CTR keystream, and 32-byte HMAC-SHA256 tag over
  domain + nonce + ciphertext) using the same 32-byte ``<auth_dir>/vault.key``,
  stored as ``enc:hmac-ctr:<urlsafe-base64>``.

Legacy plaintext entries in ``vault.json`` are still readable via
``get_secret()`` for backwards compatibility; ``set_secret()`` always writes
encrypted values. ``list_secrets()`` and metadata responses NEVER return raw
secret values.
"""

from __future__ import annotations

import base64
import binascii
import ctypes
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any

from herdr_master.cockpit.fs_lock import file_lock

logger = logging.getLogger(__name__)

VAULT_FILENAME = "vault.json"
KEY_FILENAME = "vault.key"
LOCK_FILENAME = ".vault.lock"
VALID_SCOPES = ("global", "project")
_KEY_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,127}$")

ENC_PREFIX = "enc:"
DPAPI_PREFIX = "enc:dpapi:"
FERNET_PREFIX = "enc:fernet:"
HMAC_CTR_PREFIX = "enc:hmac-ctr:"

_CRYPTPROTECT_UI_FORBIDDEN = 0x1
_KEY_BYTES_LEN = 32
_NONCE_LEN = 16
_TAG_LEN = 32
_HMAC_ENC_INFO = b"aihead-cockpit-vault:enc:v1"
_HMAC_MAC_INFO = b"aihead-cockpit-vault:mac:v1"
_HMAC_TAG_DOMAIN = b"enc:hmac-ctr:"


class VaultError(ValueError):
    """Base error for Cockpit vault encryption/decryption failures."""


class VaultEncryptionError(VaultError):
    """Raised when a vault secret cannot be encrypted."""


class VaultDecryptionError(VaultError):
    """Raised when a stored vault secret cannot be decrypted or verified."""


class _DPAPIBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _get_fernet_cls() -> tuple[Any, type[Exception]] | tuple[None, None]:
    """Return ``(Fernet, InvalidToken)`` if ``cryptography`` is installed."""
    try:
        from cryptography.fernet import Fernet, InvalidToken
    except ImportError:
        return None, None
    return Fernet, InvalidToken


def _parse_key_bytes(raw: bytes) -> bytes:
    """Validate and normalize a 32-byte vault key (raw or urlsafe-base64)."""
    if len(raw) == _KEY_BYTES_LEN:
        return raw
    stripped = raw.strip()
    if len(stripped) == 44:
        try:
            decoded = base64.b64decode(stripped, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError):
            decoded = b""
        if len(decoded) == _KEY_BYTES_LEN:
            return decoded
    raise VaultDecryptionError("Invalid vault key file: expected a 32-byte key.")


def _read_key(key_path: Path) -> bytes:
    """Read an existing 32-byte key from ``key_path``. Fails closed if missing."""
    try:
        raw = key_path.read_bytes()
    except FileNotFoundError as exc:
        raise VaultDecryptionError(f"Vault key file missing: {key_path}") from exc
    except OSError as exc:
        raise VaultDecryptionError(f"Cannot read vault key file: {exc}") from exc
    return _parse_key_bytes(raw)


def _load_or_create_key(key_path: Path) -> bytes:
    """Load the 32-byte vault key or atomically create it with mode 0600."""
    if key_path.is_file():
        return _read_key(key_path)

    directory = key_path.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass

    key_bytes = secrets.token_bytes(_KEY_BYTES_LEN)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{key_path.name}.", suffix=".tmp", dir=os.fspath(directory)
    )
    tmp_path = Path(tmp_name)
    try:
        if hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "wb") as handle:
            handle.write(key_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp_path, key_path)
        except FileExistsError:
            return _read_key(key_path)
        except OSError:
            os.replace(tmp_path, key_path)
        if os.name != "nt":
            try:
                os.chmod(key_path, 0o600)
            except OSError:
                pass
        _fsync_dir(directory)
    finally:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
    return key_bytes


def _dpapi_encrypt(plaintext: str) -> str:
    """Encrypt ``plaintext`` using Windows DPAPI (CRYPTPROTECT_UI_FORBIDDEN)."""
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        raise VaultEncryptionError("Windows DPAPI is unavailable on this platform.")
    crypt32 = windll.crypt32
    kernel32 = windll.kernel32

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DPAPIBlob),
        ctypes.c_wchar_p,
        ctypes.POINTER(_DPAPIBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_DPAPIBlob),
    ]
    crypt32.CryptProtectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    raw = plaintext.encode("utf-8")
    in_buf = ctypes.create_string_buffer(raw, len(raw))
    blob_in = _DPAPIBlob(len(raw), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DPAPIBlob()

    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        raise VaultEncryptionError("Windows DPAPI CryptProtectData failed.")
    try:
        encrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(blob_out.pbData)
    return DPAPI_PREFIX + base64.b64encode(encrypted).decode("ascii")


def _dpapi_decrypt(payload_b64: str) -> str:
    """Decrypt a Windows DPAPI ``<base64>`` payload."""
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        raise VaultDecryptionError("Cannot decrypt Windows DPAPI vault entry on this platform.")
    if not payload_b64:
        raise VaultDecryptionError("Corrupt DPAPI vault entry: empty payload.")
    try:
        cipher_bytes = base64.b64decode(payload_b64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise VaultDecryptionError("Corrupt DPAPI vault entry: invalid base64.") from exc
    if not cipher_bytes:
        raise VaultDecryptionError("Corrupt DPAPI vault entry: empty ciphertext.")

    crypt32 = windll.crypt32
    kernel32 = windll.kernel32

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DPAPIBlob),
        ctypes.POINTER(ctypes.c_wchar_p),
        ctypes.POINTER(_DPAPIBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_DPAPIBlob),
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_buf = ctypes.create_string_buffer(cipher_bytes, len(cipher_bytes))
    blob_in = _DPAPIBlob(len(cipher_bytes), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DPAPIBlob()

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        raise VaultDecryptionError("Windows DPAPI CryptUnprotectData failed.")
    try:
        plaintext_bytes = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(blob_out.pbData)
    try:
        return plaintext_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VaultDecryptionError("Decrypted DPAPI vault entry is not valid UTF-8.") from exc


def _fernet_encrypt(plaintext: str, key_bytes: bytes) -> str:
    """Encrypt ``plaintext`` with Fernet using ``key_bytes``."""
    fernet_cls, _ = _get_fernet_cls()
    if fernet_cls is None:
        raise VaultEncryptionError(
            "Cannot encrypt with Fernet: 'cryptography' is not installed."
        )
    fernet_key = base64.urlsafe_b64encode(key_bytes)
    token = fernet_cls(fernet_key).encrypt(plaintext.encode("utf-8")).decode("ascii")
    return FERNET_PREFIX + token


def _fernet_decrypt(token: str, key_bytes: bytes) -> str:
    """Decrypt a Fernet token using ``key_bytes``."""
    fernet_cls, invalid_token_cls = _get_fernet_cls()
    if fernet_cls is None or invalid_token_cls is None:
        raise VaultDecryptionError(
            "Cannot decrypt Fernet-encrypted vault entry: 'cryptography' is not installed. "
            "Install it with: pip install cryptography"
        )
    if not token:
        raise VaultDecryptionError("Corrupt Fernet vault entry: empty token.")
    try:
        token_bytes = token.encode("ascii")
    except UnicodeEncodeError as exc:
        raise VaultDecryptionError("Corrupt Fernet vault entry: non-ASCII token.") from exc
    fernet_key = base64.urlsafe_b64encode(key_bytes)
    try:
        plaintext_bytes = fernet_cls(fernet_key).decrypt(token_bytes)
    except (invalid_token_cls, ValueError, TypeError, binascii.Error) as exc:
        raise VaultDecryptionError(
            "Vault secret decryption failed (wrong key or corrupt Fernet token)."
        ) from exc
    try:
        return plaintext_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VaultDecryptionError("Decrypted Fernet vault entry is not valid UTF-8.") from exc


def _hmac_ctr_xor(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    """XOR ``data`` with an HMAC-SHA256-CTR keystream derived from ``enc_key`` and ``nonce``."""
    out = bytearray(len(data))
    offset = 0
    counter = 0
    while offset < len(data):
        block = hmac.new(
            enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256
        ).digest()
        chunk = data[offset : offset + len(block)]
        for i, b in enumerate(chunk):
            out[offset + i] = b ^ block[i]
        offset += len(chunk)
        counter += 1
    return bytes(out)


def _hmac_ctr_encrypt(plaintext: str, key_bytes: bytes) -> str:
    """Encrypt ``plaintext`` with stdlib Encrypt-then-MAC (HMAC-SHA256-CTR + HMAC-SHA256)."""
    enc_key = hmac.new(key_bytes, _HMAC_ENC_INFO, hashlib.sha256).digest()
    mac_key = hmac.new(key_bytes, _HMAC_MAC_INFO, hashlib.sha256).digest()
    nonce = secrets.token_bytes(_NONCE_LEN)
    ciphertext = _hmac_ctr_xor(enc_key, nonce, plaintext.encode("utf-8"))
    tag = hmac.new(mac_key, _HMAC_TAG_DOMAIN + nonce + ciphertext, hashlib.sha256).digest()
    payload = base64.urlsafe_b64encode(nonce + ciphertext + tag).decode("ascii")
    return HMAC_CTR_PREFIX + payload


def _hmac_ctr_decrypt(payload_b64: str, key_bytes: bytes) -> str:
    """Verify MAC and decrypt an ``enc:hmac-ctr:<urlsafe-base64>`` payload."""
    if not payload_b64:
        raise VaultDecryptionError("Corrupt vault entry: empty payload.")
    try:
        raw = base64.b64decode(payload_b64.encode("ascii"), altchars=b"-_", validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise VaultDecryptionError("Corrupt vault entry: invalid base64 payload.") from exc
    if len(raw) < _NONCE_LEN + _TAG_LEN:
        raise VaultDecryptionError("Corrupt vault entry: truncated ciphertext.")

    nonce = raw[:_NONCE_LEN]
    ciphertext = raw[_NONCE_LEN:-_TAG_LEN]
    tag = raw[-_TAG_LEN:]

    mac_key = hmac.new(key_bytes, _HMAC_MAC_INFO, hashlib.sha256).digest()
    expected_tag = hmac.new(
        mac_key, _HMAC_TAG_DOMAIN + nonce + ciphertext, hashlib.sha256
    ).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise VaultDecryptionError(
            "Vault secret authentication failed (wrong key or corrupt ciphertext)."
        )

    enc_key = hmac.new(key_bytes, _HMAC_ENC_INFO, hashlib.sha256).digest()
    plaintext_bytes = _hmac_ctr_xor(enc_key, nonce, ciphertext)
    try:
        return plaintext_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VaultDecryptionError("Decrypted vault entry is not valid UTF-8.") from exc


def _is_windows() -> bool:
    return os.name == "nt"


def _encrypt_value(value: str, key_path: Path) -> str:
    """Encrypt a secret value for at-rest storage in ``vault.json``."""
    if _is_windows():
        return _dpapi_encrypt(value)
    key_bytes = _load_or_create_key(key_path)
    fernet_cls, _ = _get_fernet_cls()
    if fernet_cls is not None:
        return _fernet_encrypt(value, key_bytes)
    return _hmac_ctr_encrypt(value, key_bytes)


def _decrypt_value(stored: str, key_path: Path) -> str:
    """Decrypt a stored vault value, preserving backwards compatibility for plaintext."""
    if stored.startswith(DPAPI_PREFIX):
        if not _is_windows():
            raise VaultDecryptionError(
                "Cannot decrypt Windows DPAPI vault entry on a non-Windows platform."
            )
        return _dpapi_decrypt(stored[len(DPAPI_PREFIX) :])
    if stored.startswith(FERNET_PREFIX):
        key_bytes = _read_key(key_path)
        return _fernet_decrypt(stored[len(FERNET_PREFIX) :], key_bytes)
    if stored.startswith(HMAC_CTR_PREFIX):
        key_bytes = _read_key(key_path)
        return _hmac_ctr_decrypt(stored[len(HMAC_CTR_PREFIX) :], key_bytes)
    if stored.startswith(ENC_PREFIX):
        raise VaultDecryptionError("Unsupported or corrupt encrypted vault entry format.")
    # Backwards-compatible read of legacy plaintext entries.
    return stored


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
        self.key_path = self.directory / KEY_FILENAME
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

            encrypted_value = _encrypt_value(value, self.key_path)
            entry = {
                "key": cleaned_key,
                "value": encrypted_value,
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
            if not isinstance(val, str):
                return None
            return _decrypt_value(val, self.key_path)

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
