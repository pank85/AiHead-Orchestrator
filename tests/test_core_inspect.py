"""The shared inspection launcher is display-only and does not call herdr or Ovis."""

import json
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from herdr_master.cli.main import aihead_app
from herdr_master.pipeline.core_inspect import inspection_argv, inspection_labels, inspection_name


def test_inspection_builder_is_display_only_and_parented(monkeypatch):
    def fail(*_args, **_kwargs):
        raise AssertionError("builder must not spawn a process")

    monkeypatch.setattr("subprocess.run", fail)
    monkeypatch.setattr("os.system", fail)
    argv = inspection_argv(
        Path("/opt/herdr-ask.sh"), Path("/tmp/q.md"), "t1y", "Q", "req1", "aihead Q req1 digest",
    )
    assert "--answer" not in argv
    assert "--display-only" in argv
    assert argv[argv.index("--to") + 1] == "t1y"
    assert argv[argv.index("--backend") + 1] == "core"
    assert "herdr" not in argv[1:]
    assert "ovis" not in argv
    assert inspection_name("Plan", "req1") == "Plan-req1"
    labels = inspection_labels("Q", "req1")
    assert labels["herdr.role"] == "inspector"
    assert labels["aihead.view"] == "question"
    assert labels["aihead.request"] == "req1"


def test_core_ask_starts_one_hc_terminal_under_the_coordinator(monkeypatch, tmp_path):
    target = tmp_path / "question.md"
    target.write_text("Need a decision\n")
    monkeypatch.setenv("HC_TERMINAL_ID", "t1y")
    calls = []

    async def fake_request(method, params, **_kwargs):
        calls.append((method, params))
        assert method == "terminal.get"
        return {"address": "t1y", "state": "live", "created_ms": 1000}

    async def fake_run(argv, **kwargs):
        calls.append(("terminal.run", {"argv": argv, **kwargs}))
        return {"address": "t9", "state": "live", "parent": "t1y"}

    monkeypatch.setattr("herdr_master.herdr.core_client.request", fake_request)
    monkeypatch.setattr("herdr_master.herdr.core_client.terminal_run", fake_run)
    monkeypatch.setattr("subprocess.run", lambda *a, **k: (_ for _ in ()).throw(AssertionError(a)))

    result = CliRunner().invoke(aihead_app, ["core", "ask", "--file", str(target), "--type", "Q"])
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.stdout)
    assert receipt["terminal_id"] == "t9"
    assert receipt["placed"] is False
    spawned = calls[1][1]
    assert spawned["parent"] == "t1y"
    assert "executable" not in spawned
    assert spawned["argv"][0].endswith("herdr-ask.sh")
    assert "--answer" not in spawned["argv"]
    assert "--display-only" in spawned["argv"]
    assert "--consume-snapshot" in spawned["argv"]
    snapshot = Path(spawned["argv"][spawned["argv"].index("--file") + 1])
    assert snapshot != target
    assert snapshot.name == "snapshot.md"
    assert snapshot.read_bytes() == b"Need a decision\n"
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
    assert stat.S_IMODE(snapshot.parent.stat().st_mode) == 0o700
    assert spawned["cwd"] == str(snapshot.parent)
    snapshot.unlink()
    snapshot.parent.rmdir()
    assert spawned["argv"][spawned["argv"].index("--to") + 1] == "t1y"
    assert "ovis" not in spawned["argv"]
    assert not any(part == "herdr" for part in spawned["argv"])


def test_core_ask_refuses_without_parent_or_symlink(monkeypatch, tmp_path):
    target = tmp_path / "question.md"
    target.write_text("x\n")
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    missing = CliRunner().invoke(aihead_app, ["core", "ask", "--file", str(target)])
    assert missing.exit_code != 0
    link = tmp_path / "link.md"
    link.symlink_to(target)
    monkeypatch.setenv("HC_TERMINAL_ID", "t1y")
    followed = CliRunner().invoke(aihead_app, ["core", "ask", "--file", str(link)])
    assert followed.exit_code != 0
    assert "symlink" in followed.output.lower()


def test_core_ask_refuses_unpinned_or_replaced_parent(monkeypatch, tmp_path):
    target = tmp_path / "question.md"
    target.write_text("Need a decision\n")
    monkeypatch.setenv("HC_TERMINAL_ID", "t1y")
    runs = []
    killed = []

    async def missing_generation(method, params, **_kwargs):
        assert method == "terminal.get"
        return {"address": "t1y", "state": "live"}

    async def fail_run(*_args, **_kwargs):
        raise AssertionError("must not launch without a parent generation")

    monkeypatch.setattr("herdr_master.herdr.core_client.request", missing_generation)
    monkeypatch.setattr("herdr_master.herdr.core_client.terminal_run", fail_run)
    missing = CliRunner().invoke(aihead_app, ["core", "ask", "--file", str(target), "--type", "Q"])
    assert missing.exit_code != 0

    async def replaced(method, params, **_kwargs):
        assert method == "terminal.get"
        created = 1000 if not runs else 2000
        return {"address": "t1y", "state": "live", "created_ms": created}

    async def fake_run(argv, **kwargs):
        runs.append(argv)
        return {"address": "t9", "state": "live", "parent": "t1y"}

    async def fake_kill(address, **_kwargs):
        killed.append(address)

    monkeypatch.setattr("herdr_master.herdr.core_client.request", replaced)
    monkeypatch.setattr("herdr_master.herdr.core_client.terminal_run", fake_run)
    monkeypatch.setattr("herdr_master.herdr.core_client.terminal_kill", fake_kill)
    result = CliRunner().invoke(aihead_app, ["core", "ask", "--file", str(target), "--type", "Q"])
    assert result.exit_code != 0
    assert killed == ["t9"]


def _snapshot_root(monkeypatch, tmp_path):
    import tempfile

    created = []

    def fake_mkdtemp(prefix):
        path = tmp_path / f"{prefix}fixed"
        path.mkdir()
        created.append(path)
        return str(path)

    monkeypatch.setattr(tempfile, "mkdtemp", fake_mkdtemp)
    return created


def test_core_ask_cleans_snapshot_and_kills_unverified_child(monkeypatch, tmp_path):
    target = tmp_path / "question.md"
    target.write_text("Need a decision\n")
    monkeypatch.setenv("HC_TERMINAL_ID", "t1y")
    created = _snapshot_root(monkeypatch, tmp_path)
    killed = []

    async def wrong_parent(method, params, **_kwargs):
        assert method == "terminal.get"
        return {"address": "t1y", "state": "live", "created_ms": 4}

    async def fake_run(argv, **kwargs):
        return {"address": "t9", "state": "live", "parent": "other"}

    async def fake_kill(address, **_kwargs):
        killed.append(address)

    monkeypatch.setattr("herdr_master.herdr.core_client.request", wrong_parent)
    monkeypatch.setattr("herdr_master.herdr.core_client.terminal_run", fake_run)
    monkeypatch.setattr("herdr_master.herdr.core_client.terminal_kill", fake_kill)
    result = CliRunner().invoke(aihead_app, ["core", "ask", "--file", str(target), "--type", "Q"])
    assert result.exit_code != 0
    assert killed == ["t9"]
    assert created and not created[0].exists()

    killed.clear()
    created.clear()

    async def throwing_second_get(method, params, **_kwargs):
        assert method == "terminal.get"
        if not killed and created and (created[-1] / "snapshot.md").exists():
            raise RuntimeError("terminal.get failed")
        return {"address": "t1y", "state": "live", "created_ms": 4}

    async def live_run(argv, **kwargs):
        return {"address": "t8", "state": "live", "parent": "t1y"}

    monkeypatch.setattr("herdr_master.herdr.core_client.request", throwing_second_get)
    monkeypatch.setattr("herdr_master.herdr.core_client.terminal_run", live_run)
    result = CliRunner().invoke(aihead_app, ["core", "ask", "--file", str(target), "--type", "Q"])
    assert result.exit_code != 0
    assert killed == ["t8"]
    assert created and not any(path.exists() for path in created)


def test_core_ask_refuses_negative_generation_without_launch(monkeypatch, tmp_path):
    target = tmp_path / "question.md"
    target.write_text("x\n")
    monkeypatch.setenv("HC_TERMINAL_ID", "t1y")
    created = _snapshot_root(monkeypatch, tmp_path)

    async def negative(method, params, **_kwargs):
        return {"address": "t1y", "state": "live", "created_ms": -1}

    async def fail_run(*_args, **_kwargs):
        raise AssertionError("must not launch with a negative generation")

    monkeypatch.setattr("herdr_master.herdr.core_client.request", negative)
    monkeypatch.setattr("herdr_master.herdr.core_client.terminal_run", fail_run)
    result = CliRunner().invoke(aihead_app, ["core", "ask", "--file", str(target), "--type", "Q"])
    assert result.exit_code != 0
    assert created == []


def test_display_only_helper_does_not_relay(tmp_path):
    import os
    import subprocess

    script = Path(__file__).resolve().parents[1] / "scripts" / "herdr-ask.sh"
    question = tmp_path / "question.md"
    question.write_text("shown only\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    hc = fake_bin / "hc"
    hc.write_text("#!/bin/sh\necho relayed > \"$HC_RELAY\"\nexit 0\n")
    hc.chmod(0o755)
    relay = tmp_path / "relay"
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["HC_RELAY"] = str(relay)
    result = subprocess.run(
        [str(script), "--file", str(question), "--to", "t1y", "--tag", "Q1",
         "--tab-id", "req1", "--type", "Q", "--backend", "core", "--display-only"],
        cwd=tmp_path, env=env, text=True, capture_output=True, input="typed answer\n",
    )
    assert result.returncode == 0, result.stderr
    assert "shown only" in result.stdout
    assert not relay.exists()
    assert question.exists()

    herdr = subprocess.run(
        [str(script), "--file", str(question), "--to", "t1y", "--tag", "Q1",
         "--backend", "herdr", "--display-only"],
        cwd=tmp_path, env=env, text=True, capture_output=True,
    )
    assert herdr.returncode == 2
    assert question.exists()
    assert not relay.exists()

    from herdr_master.pipeline.core_inspect import private_snapshot

    snapshot = private_snapshot(b"private bytes\n")
    consumed = subprocess.run(
        [str(script), "--file", str(snapshot), "--to", "t1y", "--tag", "Q1",
         "--tab-id", "req1", "--type", "Q", "--backend", "core",
         "--display-only", "--consume-snapshot"],
        cwd=tmp_path, env=env, text=True, capture_output=True,
    )
    assert consumed.returncode == 0, consumed.stderr
    assert "private bytes" in consumed.stdout
    assert not snapshot.exists()
    assert not snapshot.parent.exists()
    assert not relay.exists()

    user_file = tmp_path / "plan.md"
    user_file.write_text("keep me\n")
    refused = subprocess.run(
        [str(script), "--file", str(user_file), "--to", "t1y", "--tag", "Q1",
         "--tab-id", "req1", "--type", "Q", "--backend", "core",
         "--display-only", "--consume-snapshot"],
        cwd=tmp_path, env=env, text=True, capture_output=True,
    )
    assert refused.returncode != 0
    assert user_file.read_text() == "keep me\n"
    assert not relay.exists()
