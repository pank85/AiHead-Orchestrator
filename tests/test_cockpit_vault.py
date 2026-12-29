"""Unit tests for the Cockpit secrets vault (store, CLI, and HTTP API)."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from herdr_master.cli.cockpit import cockpit_app
from herdr_master.cockpit import vault as vault_module
from herdr_master.cockpit.server import CockpitConfig, CockpitServer
from herdr_master.cockpit.vault import VaultStore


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
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(auth_dir).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(vault_file).st_mode) == 0o600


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
