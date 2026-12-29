"""Unit tests for the Cockpit secrets vault (store, CLI, and HTTP API)."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from herdr_master.cli.cockpit import cockpit_app
from herdr_master.cockpit import vault as vault_module
from herdr_master.cockpit.server import CockpitConfig, CockpitServer
from herdr_master.cockpit.vault import VaultDecryptionError, VaultStore


def test_vault_permissions_0600_and_dir_0700(tmp_path: Path):
    auth_dir = tmp_path / "cockpit-auth"
    store = VaultStore(auth_dir)
    meta = store.set_secret("OPENAI_API_KEY", "sk-super-secret-1234", label="OpenAI", scope="global")

    assert meta["key"] == "OPENAI_API_KEY"
    assert meta["label"] == "OpenAI"
    assert meta["scope"] == "global"
    assert meta["is_set"] is True
    assert "value" not in meta
    assert "sk-super-secret-1234" not in json.dumps(meta)

    vault_file = auth_dir / "vault.json"
    assert vault_file.is_file()
    raw_on_disk = vault_file.read_text(encoding="utf-8")
    assert "sk-super-secret-1234" not in raw_on_disk
    if os.name != "nt":
        key_file = auth_dir / "vault.key"
        assert key_file.is_file()
        assert len(key_file.read_bytes()) == 32
        assert stat.S_IMODE(os.stat(auth_dir).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(vault_file).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(key_file).st_mode) == 0o600


def test_vault_atomic_write_and_file_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = VaultStore(tmp_path)
    replace_calls: list[tuple[Path, Path]] = []
    lock_calls: list[bool] = []

    real_replace = os.replace
    real_lock = vault_module.file_lock

    def tracked_replace(src, dst):
        replace_calls.append((Path(src), Path(dst)))
        return real_replace(src, dst)

    def tracked_lock(lock_path, *, shared: bool = False):
        lock_calls.append(shared)
        return real_lock(lock_path, shared=shared)

    monkeypatch.setattr(os, "replace", tracked_replace)
    monkeypatch.setattr(vault_module, "file_lock", tracked_lock)

    store.set_secret("db-password", "p@ssw0rd!")
    assert len(replace_calls) == 1
    src, dst = replace_calls[0]
    assert src.parent == tmp_path
    assert dst == tmp_path / "vault.json"
    assert not list(tmp_path.glob("*.tmp"))
    assert lock_calls == [False]

    assert store.get_secret("db-password") == "p@ssw0rd!"
    assert lock_calls == [False, True]


def test_vault_set_get_update_delete_and_list_never_leaks(tmp_path: Path):
    store = VaultStore(tmp_path)
    secret_a = "ghp_very_secret_token_AAA"
    secret_b = "proj_secret_password_BBB"

    m1 = store.set_secret("GITHUB_TOKEN", secret_a, label="GitHub PAT", scope="global")
    m2 = store.set_secret("stripe-key", secret_b, description="Stripe test", scope="project")

    assert store.get_secret("GITHUB_TOKEN") == secret_a
    assert store.get_secret("stripe-key") == secret_b
    assert store.get_secret("MISSING_KEY") is None

    # Update preserves created_ms and label/scope when omitted
    m1_updated = store.set_secret("GITHUB_TOKEN", "ghp_rotated_CCC")
    assert m1_updated["created_ms"] == m1["created_ms"]
    assert m1_updated["updated_ms"] >= m1["updated_ms"]
    assert m1_updated["label"] == "GitHub PAT"
    assert m1_updated["scope"] == "global"
    assert store.get_secret("GITHUB_TOKEN") == "ghp_rotated_CCC"

    # list_secrets never returns raw values
    all_items = store.list_secrets()
    assert len(all_items) == 2
    serialized = json.dumps(all_items)
    for raw in (secret_a, secret_b, "ghp_rotated_CCC"):
        assert raw not in serialized
    for item in all_items:
        assert set(item.keys()) == {"key", "label", "scope", "created_ms", "updated_ms", "is_set"}
        assert item["is_set"] is True
        assert "value" not in item

    # scope filtering
    project_items = store.list_secrets(scope="project")
    assert [i["key"] for i in project_items] == ["stripe-key"]
    assert project_items[0]["label"] == m2["label"]

    # delete
    assert store.delete_secret("GITHUB_TOKEN") is True
    assert store.delete_secret("GITHUB_TOKEN") is False
    assert store.get_secret("GITHUB_TOKEN") is None
    assert [i["key"] for i in store.list_secrets()] == ["stripe-key"]


def test_vault_validation(tmp_path: Path):
    store = VaultStore(tmp_path)
    for bad_key in ("", "   ", "has space", "../escape", "a/b", "key.with.dot"):
        with pytest.raises(ValueError):
            store.set_secret(bad_key, "val")
    with pytest.raises(ValueError):
        store.set_secret("VALID_KEY", "")
    with pytest.raises(ValueError):
        store.set_secret("VALID_KEY", "val", scope="workspace")


def test_vault_cli_commands(tmp_path: Path):
    runner = CliRunner()
    auth_arg = ["--auth-dir", str(tmp_path)]
    secret_val = "cli-secret-xyz-987"

    res_set = runner.invoke(
        cockpit_app,
        [
            "vault",
            "set",
            "ANTHROPIC_API_KEY",
            "--value",
            secret_val,
            "--label",
            "Anthropic",
            "--scope",
            "project",
            *auth_arg,
        ],
    )
    assert res_set.exit_code == 0, res_set.output
    assert secret_val not in res_set.output

    res_list_json = runner.invoke(cockpit_app, ["vault", "list", "--json", *auth_arg])
    assert res_list_json.exit_code == 0, res_list_json.output
    assert secret_val not in res_list_json.output
    parsed = json.loads(res_list_json.output)
    assert len(parsed["secrets"]) == 1
    assert parsed["secrets"][0]["key"] == "ANTHROPIC_API_KEY"
    assert parsed["secrets"][0]["scope"] == "project"
    assert parsed["secrets"][0]["is_set"] is True
    assert "value" not in parsed["secrets"][0]

    res_list_text = runner.invoke(cockpit_app, ["vault", "list", *auth_arg])
    assert res_list_text.exit_code == 0
    assert "ANTHROPIC_API_KEY" in res_list_text.output
    assert secret_val not in res_list_text.output

    res_get = runner.invoke(cockpit_app, ["vault", "get", "ANTHROPIC_API_KEY", *auth_arg])
    assert res_get.exit_code == 0
    assert res_get.output.strip() == secret_val

    res_del = runner.invoke(cockpit_app, ["vault", "delete", "ANTHROPIC_API_KEY", *auth_arg])
    assert res_del.exit_code == 0
    assert secret_val not in res_del.output

    res_get_missing = runner.invoke(cockpit_app, ["vault", "get", "ANTHROPIC_API_KEY", *auth_arg])
    assert res_get_missing.exit_code == 1


# --- HTTP route tests --------------------------------------------------------


def _headers(server: CockpitServer, body: bytes = b"") -> dict[str, str]:
    return {
        "Host": f"127.0.0.1:{server.port}",
        "X-Cockpit-Token": server.config.token,
        **({"Content-Type": "application/json"} if body else {}),
        "Content-Length": str(len(body)),
    }


async def _request(server: CockpitServer, path: str, method: str = "GET", body=None):
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    payload = json.dumps(body).encode() if body is not None else b""
    head = f"{method} {path} HTTP/1.1\r\n" + "".join(
        f"{k}: {v}\r\n" for k, v in _headers(server, payload).items()
    )
    writer.write(head.encode() + b"\r\n" + payload)
    await writer.drain()
    raw = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    status = int(raw.split(b" ", 2)[1])
    raw_body = raw.split(b"\r\n\r\n", 1)[1]
    return status, raw_body.decode("utf-8"), json.loads(raw_body or b"null")


async def test_vault_http_routes_never_leak_values(tmp_path: Path):
    server = CockpitServer(CockpitConfig(port=0, token="secret", auth_dir=tmp_path))
    await server.start()
    try:
        secret_value = "super-sensitive-api-key-99999"

        # POST /api/vault (create)
        status, raw_post, post_data = await _request(
            server,
            "/api/vault",
            method="POST",
            body={
                "key": "OPENAI_API_KEY",
                "value": secret_value,
                "label": "Prod OpenAI",
                "scope": "global",
            },
        )
        assert status == 200
        assert secret_value not in raw_post
        assert post_data["key"] == "OPENAI_API_KEY"
        assert post_data["is_set"] is True
        assert "value" not in post_data

        # GET /api/vault (metadata only, NEVER raw values)
        status, raw_get, get_data = await _request(server, "/api/vault")
        assert status == 200
        assert secret_value not in raw_get
        assert len(get_data["secrets"]) == 1
        entry = get_data["secrets"][0]
        assert entry["key"] == "OPENAI_API_KEY"
        assert entry["label"] == "Prod OpenAI"
        assert entry["scope"] == "global"
        assert entry["is_set"] is True
        assert "value" not in entry

        # GET /api/vault/<key> must NOT expose raw values
        status, raw_single, _ = await _request(server, "/api/vault/OPENAI_API_KEY")
        assert status == 404
        assert secret_value not in raw_single

        # DELETE /api/vault/<key>
        status, _, del_data = await _request(server, "/api/vault/OPENAI_API_KEY", method="DELETE")
        assert status == 200
        assert del_data == {"deleted": "OPENAI_API_KEY"}

        # DELETE again returns 404
        status, _, _ = await _request(server, "/api/vault/OPENAI_API_KEY", method="DELETE")
        assert status == 404

        # Verify empty list
        status, _, empty_data = await _request(server, "/api/vault")
        assert status == 200
        assert empty_data == {"secrets": []}
    finally:
        await server.stop()


# --- Encryption at rest tests ------------------------------------------------


def test_vault_encrypts_at_rest_and_round_trips(tmp_path: Path):
    store = VaultStore(tmp_path)
    secret_plain = "sk-live-very-secret-value-42-🔐"
    secret_prefixed = "enc:literal-user-secret"

    store.set_secret("API_KEY", secret_plain, label="Main")
    store.set_secret("PREFIXED", secret_prefixed)

    raw_text = (tmp_path / "vault.json").read_text(encoding="utf-8")
    assert secret_plain not in raw_text
    assert secret_prefixed not in raw_text

    doc = json.loads(raw_text)
    stored_a = doc["secrets"]["API_KEY"]["value"]
    stored_b = doc["secrets"]["PREFIXED"]["value"]
    assert stored_a.startswith("enc:")
    assert stored_b.startswith("enc:")

    # Re-writing the same secret uses a fresh nonce (non-deterministic ciphertext)
    store.set_secret("API_KEY", secret_plain)
    stored_a2 = json.loads((tmp_path / "vault.json").read_text(encoding="utf-8"))["secrets"][
        "API_KEY"
    ]["value"]
    assert stored_a2 != stored_a

    # Transparent round-trip decryption and delete
    assert store.get_secret("API_KEY") == secret_plain
    assert store.get_secret("PREFIXED") == secret_prefixed
    assert store.delete_secret("API_KEY") is True
    assert store.get_secret("API_KEY") is None


def test_vault_backwards_compatible_legacy_plaintext_and_upgrade(tmp_path: Path):
    vault_file = tmp_path / "vault.json"
    vault_file.write_text(
        json.dumps(
            {
                "version": 1,
                "secrets": {
                    "LEGACY_KEY": {
                        "key": "LEGACY_KEY",
                        "value": "old-plaintext-secret",
                        "label": "Legacy",
                        "scope": "global",
                        "created_ms": 1000,
                        "updated_ms": 1000,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    store = VaultStore(tmp_path)
    assert store.get_secret("LEGACY_KEY") == "old-plaintext-secret"

    # Re-saving upgrades the entry to encrypted at rest
    store.set_secret("LEGACY_KEY", "old-plaintext-secret")
    raw_text = vault_file.read_text(encoding="utf-8")
    assert "old-plaintext-secret" not in raw_text
    assert store.get_secret("LEGACY_KEY") == "old-plaintext-secret"


def test_vault_corrupt_or_wrong_key_fails_closed(tmp_path: Path):
    store = VaultStore(tmp_path)
    store.set_secret("TOKEN", "top-secret-token")
    vault_file = tmp_path / "vault.json"
    key_file = tmp_path / "vault.key"

    # 1. Tampered ciphertext / tag fails closed
    doc = json.loads(vault_file.read_text(encoding="utf-8"))
    orig_val = doc["secrets"]["TOKEN"]["value"]
    prefix, payload = orig_val.rsplit(":", 1)
    tampered_bytes = bytearray(base64.urlsafe_b64decode(payload.encode("ascii")))
    tampered_bytes[-1] ^= 0xFF
    doc["secrets"]["TOKEN"]["value"] = (
        f"{prefix}:{base64.urlsafe_b64encode(bytes(tampered_bytes)).decode('ascii')}"
    )
    vault_file.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(VaultDecryptionError):
        store.get_secret("TOKEN")

    # 2. Invalid base64 fails closed
    doc["secrets"]["TOKEN"]["value"] = f"{prefix}:!!!not-base64!!!"
    vault_file.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(VaultDecryptionError):
        store.get_secret("TOKEN")

    # 3. Unknown enc: prefix fails closed
    doc["secrets"]["TOKEN"]["value"] = "enc:unknown:abc123"
    vault_file.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(VaultDecryptionError):
        store.get_secret("TOKEN")

    # 4. Restore valid ciphertext, then replace vault.key with a different key -> fails closed
    doc["secrets"]["TOKEN"]["value"] = orig_val
    vault_file.write_text(json.dumps(doc), encoding="utf-8")
    assert store.get_secret("TOKEN") == "top-secret-token"

    orig_key = key_file.read_bytes()
    key_file.write_bytes(bytes(b ^ 0xAA for b in orig_key))
    with pytest.raises(VaultDecryptionError):
        store.get_secret("TOKEN")

    # 5. Missing vault.key fails closed (and does NOT auto-create a new key)
    key_file.unlink()
    with pytest.raises(VaultDecryptionError):
        store.get_secret("TOKEN")
    assert not key_file.exists()

    # list_secrets remains metadata-only and does not need the key
    items = store.list_secrets()
    assert len(items) == 1
    assert items[0]["key"] == "TOKEN"
    assert "value" not in items[0]


def test_vault_fernet_backend_and_missing_cryptography_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    class _FakeInvalidToken(Exception):
        pass

    class _FakeFernet:
        def __init__(self, key: bytes) -> None:
            raw = base64.urlsafe_b64decode(key)
            assert len(raw) == 32
            self._key = raw

        def encrypt(self, data: bytes) -> bytes:
            xored = bytes(b ^ self._key[i % len(self._key)] for i, b in enumerate(data))
            return base64.urlsafe_b64encode(b"F1" + xored)

        def decrypt(self, token: bytes) -> bytes:
            try:
                raw = base64.urlsafe_b64decode(token)
            except Exception as exc:
                raise _FakeInvalidToken() from exc
            if not raw.startswith(b"F1"):
                raise _FakeInvalidToken()
            body = raw[2:]
            return bytes(b ^ self._key[i % len(self._key)] for i, b in enumerate(body))

    monkeypatch.setattr(vault_module, "_get_fernet_cls", lambda: (_FakeFernet, _FakeInvalidToken))
    store = VaultStore(tmp_path)
    store.set_secret("FERNET_KEY", "fernet-secret-value")

    raw_text = (tmp_path / "vault.json").read_text(encoding="utf-8")
    assert "fernet-secret-value" not in raw_text
    stored_val = json.loads(raw_text)["secrets"]["FERNET_KEY"]["value"]
    assert stored_val.startswith("enc:fernet:")
    assert store.get_secret("FERNET_KEY") == "fernet-secret-value"

    # Corrupt Fernet token fails closed
    doc = json.loads(raw_text)
    doc["secrets"]["FERNET_KEY"]["value"] = "enc:fernet:not-a-valid-token"
    (tmp_path / "vault.json").write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(VaultDecryptionError):
        store.get_secret("FERNET_KEY")

    # Restore valid Fernet entry and simulate cryptography uninstalled -> clear error
    doc["secrets"]["FERNET_KEY"]["value"] = stored_val
    (tmp_path / "vault.json").write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(vault_module, "_get_fernet_cls", lambda: (None, None))
    with pytest.raises(VaultDecryptionError, match="cryptography"):
        store.get_secret("FERNET_KEY")


def test_vault_windows_dpapi_codepath(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    allocated_buffers: list[ctypes.Array] = []
    freed_ptrs: list[int] = []
    flags_seen: list[int] = []

    def fake_protect(blob_in_ptr, _descr, _entropy, _reserved, _prompt, flags, blob_out_ptr):
        flags_seen.append(flags)
        blob_in = blob_in_ptr._obj
        raw = ctypes.string_at(blob_in.pbData, blob_in.cbData)
        enc = b"DPAPI:" + bytes(b ^ 0x5A for b in raw)
        buf = ctypes.create_string_buffer(enc, len(enc))
        allocated_buffers.append(buf)
        blob_out = blob_out_ptr._obj
        blob_out.cbData = len(enc)
        blob_out.pbData = ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))
        return 1

    def fake_unprotect(blob_in_ptr, _descr, _entropy, _reserved, _prompt, flags, blob_out_ptr):
        flags_seen.append(flags)
        blob_in = blob_in_ptr._obj
        raw = ctypes.string_at(blob_in.pbData, blob_in.cbData)
        if not raw.startswith(b"DPAPI:"):
            return 0
        dec = bytes(b ^ 0x5A for b in raw[6:])
        buf = ctypes.create_string_buffer(dec, len(dec))
        allocated_buffers.append(buf)
        blob_out = blob_out_ptr._obj
        blob_out.cbData = len(dec)
        blob_out.pbData = ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))
        return 1

    def fake_local_free(ptr):
        freed_ptrs.append(ptr)
        return 0

    fake_windll = SimpleNamespace(
        crypt32=SimpleNamespace(
            CryptProtectData=fake_protect,
            CryptUnprotectData=fake_unprotect,
        ),
        kernel32=SimpleNamespace(LocalFree=fake_local_free),
    )

    monkeypatch.setattr(vault_module, "_is_windows", lambda: True)
    monkeypatch.setattr(vault_module.ctypes, "windll", fake_windll, raising=False)

    store = VaultStore(tmp_path)
    store.set_secret("WIN_SECRET", "windows-dpapi-secret")

    raw_text = (tmp_path / "vault.json").read_text(encoding="utf-8")
    assert "windows-dpapi-secret" not in raw_text
    stored_val = json.loads(raw_text)["secrets"]["WIN_SECRET"]["value"]
    assert stored_val.startswith("enc:dpapi:")
    assert not (tmp_path / "vault.key").exists()

    assert store.get_secret("WIN_SECRET") == "windows-dpapi-secret"
    assert flags_seen == [0x1, 0x1]
    assert len(freed_ptrs) == 2

    # Corrupt DPAPI ciphertext fails closed
    doc = json.loads(raw_text)
    doc["secrets"]["WIN_SECRET"]["value"] = "enc:dpapi:" + base64.b64encode(b"corrupt").decode()
    (tmp_path / "vault.json").write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(VaultDecryptionError):
        store.get_secret("WIN_SECRET")
