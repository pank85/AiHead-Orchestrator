"""Cron store, scheduler and route tests for the cockpit crons API."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from herdr_master.cockpit import crons as crons_mod
from herdr_master.cockpit.crons import CronError, CronScheduler, CronStore, validate_schedule
from herdr_master.cockpit.server import CockpitConfig, CockpitServer

# --- schedule validation -----------------------------------------------------


def test_schedule_requires_five_fields():
    assert validate_schedule("*/5 * * * *") == "*/5 * * * *"
    for bad in ("* * * *", "* * * * * *", "@daily", "", "61 * * * *", "nonsense"):
        with pytest.raises(CronError):
            validate_schedule(bad)


# --- store -------------------------------------------------------------------


def test_store_roundtrip_and_defaults(tmp_path):
    store = CronStore(tmp_path)
    cron = store.create({"name": "lint", "schedule": "0 9 * * 1", "prompt": "run lint"})
    assert cron["kind"] == "prompt"
    assert cron["enabled"] is True
    assert cron["on"] == "local"
    assert cron["timeout_s"] == 1800
    assert cron["source"] == "user"
    assert cron["run_count"] == 0 and cron["last_run_ms"] is None
    assert len(cron["id"]) == 32

    reloaded = CronStore(tmp_path).get(cron["id"])
    assert reloaded == cron

    patched = store.update(cron["id"], {"enabled": False, "effort": "high"})
    assert patched["enabled"] is False and patched["effort"] == "high"
    assert patched["name"] == "lint"

    assert store.delete(cron["id"]) is True
    assert store.get(cron["id"]) is None
    assert store.delete(cron["id"]) is False
    with pytest.raises(CronError):
        store.update("missing", {"enabled": True})


def test_store_validation_errors(tmp_path):
    store = CronStore(tmp_path)
    with pytest.raises(CronError, match="schedule"):
        store.create({"prompt": "x"})
    with pytest.raises(CronError, match="prompt"):
        store.create({"schedule": "* * * * *"})
    with pytest.raises(CronError, match="line"):
        store.create({"schedule": "* * * * *", "kind": "command"})
    with pytest.raises(CronError, match="kind"):
        store.create({"schedule": "* * * * *", "kind": "magic", "prompt": "x"})
    with pytest.raises(CronError, match="timeout_s"):
        store.create({"schedule": "* * * * *", "prompt": "x", "timeout_s": 0})
    with pytest.raises(CronError, match="enabled"):
        store.create({"schedule": "* * * * *", "prompt": "x", "enabled": "yes"})
    # empty `on` falls back to the local host
    assert store.create({"schedule": "* * * * *", "prompt": "x", "on": ""})["on"] == "local"


def test_store_rejects_unknown_fields_and_immutable_id(tmp_path):
    store = CronStore(tmp_path)
    with pytest.raises(CronError, match="bogus"):
        store.create({"schedule": "* * * * *", "prompt": "x", "bogus": 1})
    cron = store.create({"schedule": "* * * * *", "prompt": "x"})
    with pytest.raises(CronError, match="id"):
        store.update(cron["id"], {"id": "other"})


def test_mark_run_updates_counters(tmp_path):
    store = CronStore(tmp_path)
    cron = store.create({"schedule": "* * * * *", "prompt": "x"})
    before = int(time.time() * 1000)
    store.mark_run(cron["id"], "running")
    stored = store.get(cron["id"])
    assert stored["run_count"] == 1
    assert stored["last_status"] == "running"
    assert stored["last_run_ms"] >= before


# --- volatile mode -----------------------------------------------------------


def test_volatile_mode_discards_stored_crons(tmp_path, monkeypatch, caplog):
    store = CronStore(tmp_path)
    store.create({"schedule": "* * * * *", "prompt": "keep me?"})
    monkeypatch.setenv(crons_mod.VOLATILE_ENV, "1")
    volatile = CronStore(tmp_path)
    assert volatile.volatile is True
    assert volatile.list() == []
    assert "discard" in caplog.text
    # and the on-disk ledger is now empty for the next non-volatile boot too
    monkeypatch.delenv(crons_mod.VOLATILE_ENV)
    assert CronStore(tmp_path).list() == []


# --- scheduler ---------------------------------------------------------------


class FakeClock:
    """Returns aware UTC datetimes; starts 10 s before a Thursday 00:00:00 fire."""

    def __init__(self, offset: float = 0.0) -> None:
        self.offset = offset

    def __call__(self) -> datetime:
        return datetime.fromtimestamp(T0 + self.offset, tz=timezone.utc)


# 2026-01-01 00:00:00 UTC is a Thursday; "0 0 * * 4" fires right then.
T0 = 1767225600.0 - 10.0
WEEK = 7 * 86400


@pytest.mark.asyncio
async def test_scheduler_fires_matching_cron_and_skips_missed(tmp_path):
    store = CronStore(tmp_path)
    cron = store.create({"schedule": "0 0 * * 4", "prompt": "weekly"})
    ran = []

    async def execute(c):
        ran.append(c["id"])
        return "t1abc"

    clock = FakeClock()
    sched = CronScheduler(store, execute, tick=30, clock=clock, grace=10)
    assert await sched.scan() == []  # first scan only primes the window
    clock.offset = 30  # fire was 20 s ago: beyond the 10 s grace -> missed
    assert await sched.scan() == []
    assert ran == []
    assert store.get(cron["id"])["run_count"] == 0

    clock.offset = WEEK + 15  # next weekly fire (T0+10+WEEK) was 5 s ago -> fires
    assert await sched.scan() == [cron["id"]]
    assert ran == [cron["id"]]
    assert sched.is_live(cron["id"])
    assert sched.live == {cron["id"]: "t1abc"}
    assert store.get(cron["id"])["run_count"] == 1
    assert store.get(cron["id"])["last_status"] == "running"


@pytest.mark.asyncio
async def test_scheduler_max_concurrent_one(tmp_path):
    store = CronStore(tmp_path)
    cron = store.create({"schedule": "0 0 * * 4", "prompt": "weekly"})
    ran = []

    async def execute(c):
        ran.append(c["id"])
        return "t1abc"

    clock = FakeClock()
    sched = CronScheduler(store, execute, tick=30, clock=clock, grace=10)
    await sched.scan()
    clock.offset = WEEK + 15
    assert await sched.scan() == [cron["id"]]
    clock.offset = 2 * WEEK + 15
    assert await sched.scan() == []  # previous run still live -> skipped
    assert ran == [cron["id"]]

    assert sched.handle_event({"type": "finished", "terminal": "other"}) is None
    released = sched.handle_event(
        {"type": "finished", "terminal": "t1abc", "data": {"exit_code": 0, "reason": "exited"}}
    )
    assert released == cron["id"]
    assert not sched.is_live(cron["id"])
    assert store.get(cron["id"])["last_status"] == "done"

    clock.offset = 3 * WEEK + 15
    assert await sched.scan() == [cron["id"]]
    assert ran == [cron["id"], cron["id"]]


@pytest.mark.asyncio
async def test_scheduler_failed_and_cancelled_statuses(tmp_path):
    store = CronStore(tmp_path)
    cron = store.create({"schedule": "0 0 * * 4", "prompt": "weekly"})

    async def boom(c):
        raise RuntimeError("no core")

    clock = FakeClock()
    sched = CronScheduler(store, boom, tick=30, clock=clock, grace=10)
    await sched.scan()
    clock.offset = WEEK + 15
    with pytest.raises(RuntimeError):
        await sched.scan()
    assert store.get(cron["id"])["last_status"] == "failed"
    assert not sched.is_live(cron["id"])

    # a run that returns no address (sync command) completes immediately
    clock.offset = 2 * WEEK + 15
    sched._execute = lambda c: _ret_none()
    assert await sched.scan() == [cron["id"]]
    assert store.get(cron["id"])["last_status"] == "done"

    # killed terminal -> cancelled
    sched.live[cron["id"]] = "tkill"
    sched.handle_event({"type": "finished", "terminal": "tkill", "data": {"reason": "killed"}})
    assert store.get(cron["id"])["last_status"] == "cancelled"


async def _ret_none():
    return None


@pytest.mark.asyncio
async def test_scheduler_disabled_cron_never_fires(tmp_path):
    store = CronStore(tmp_path)
    store.create({"schedule": "* * * * *", "prompt": "x", "enabled": False})
    ran = []
    clock = FakeClock()
    sched = CronScheduler(store, lambda c: ran.append(c["id"]), tick=30, clock=clock, grace=10)
    await sched.scan()
    clock.offset = 600
    assert await sched.scan() == []
    assert ran == []


@pytest.mark.asyncio
async def test_scheduler_loop_can_start_and_close(tmp_path):
    store = CronStore(tmp_path)
    calls = []

    async def execute(c):
        calls.append(c["id"])
        return None

    sched = CronScheduler(store, execute, tick=0.01)
    sched.start()
    assert sched.running
    await asyncio.sleep(0.05)
    await sched.aclose()
    assert not sched.running
    assert calls == []


# --- routes ------------------------------------------------------------------


def _auth_headers(server):
    return {"X-Cockpit-Token": server.config.token}


async def _request(server, path, method="GET", body=None):
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    payload = json.dumps(body).encode() if body is not None else b""
    headers = {
        "Host": f"127.0.0.1:{server.port}",
        **_auth_headers(server),
        **({"Content-Type": "application/json"} if payload else {}),
        "Content-Length": str(len(payload)),
    }
    head = f"{method} {path} HTTP/1.1\r\n" + "".join(
        f"{k}: {v}\r\n" for k, v in headers.items()
    )
    writer.write(head.encode() + b"\r\n" + payload)
    await writer.drain()
    raw = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    status = int(raw.split(b" ", 2)[1])
    data = json.loads(raw.split(b"\r\n\r\n", 1)[1] or b"null")
    return status, data


async def _cron_server(tmp_path):
    """A running CockpitServer whose crons/tasks ledgers live under tmp_path."""
    server = CockpitServer(CockpitConfig(port=0, token="secret", auth_dir=Path(tmp_path)))
    await server.start()
    return server


@pytest.mark.asyncio
async def test_cron_routes(tmp_path):
    server = await _cron_server(tmp_path)
    try:
        status, data = await _request(server, "/api/crons")
        assert status == 200 and data == {"crons": [], "volatile": False}

        status, cron = await _request(
            server, "/api/crons", "POST", {"name": "lint", "schedule": "bad", "prompt": "x"}
        )
        assert status == 400 and "schedule" in cron["error"]["message"]

        status, cron = await _request(
            server, "/api/crons", "POST", {"name": "lint", "schedule": "0 9 * * *", "prompt": "x"}
        )
        assert status == 201 and cron["name"] == "lint" and cron["enabled"] is True

        status, data = await _request(server, "/api/crons")
        assert status == 200 and [c["id"] for c in data["crons"]] == [cron["id"]]

        status, fetched = await _request(server, f"/api/crons/{cron['id']}")
        assert status == 200 and fetched == cron

        status, patched = await _request(
            server, f"/api/crons/{cron['id']}", "PATCH", {"enabled": False}
        )
        assert status == 200 and patched["enabled"] is False

        status, data = await _request(server, "/api/crons/nope", "PATCH", {"enabled": True})
        assert status == 404

        status, data = await _request(server, "/api/crons/nope", "DELETE")
        assert status == 404

        status, data = await _request(server, f"/api/crons/{cron['id']}", "DELETE")
        assert status == 200 and data == {"deleted": cron["id"]}
        assert (await _request(server, "/api/crons"))[1]["crons"] == []
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_cron_run_route_fires_and_records_task(tmp_path):
    server = await _cron_server(tmp_path)
    fired = []

    async def fake_run(cron):
        fired.append(cron["id"])
        server.tasks.record(cron["prompt"], session_address="t9zzz", origin="cron", host="local")
        return "t9zzz"

    server.scheduler._execute = fake_run
    try:
        _, cron = await _request(
            server, "/api/crons", "POST", {"schedule": "* * * * *", "prompt": "go"}
        )
        status, data = await _request(server, f"/api/crons/{cron['id']}/run", "POST")
        assert status == 200 and data == {"ok": True, "session_address": "t9zzz"}
        assert fired == [cron["id"]]
        # second run while the first is live -> 409
        status, data = await _request(server, f"/api/crons/{cron['id']}/run", "POST")
        assert status == 409
        # tasks endpoint lists the cron run newest-first
        status, data = await _request(server, "/api/tasks")
        assert status == 200
        assert [t["session_address"] for t in data["tasks"]] == ["t9zzz"]
        assert data["tasks"][0]["origin"] == "cron"
        assert data["tasks"][0]["status"] == "running"
    finally:
        await server.stop()


def test_crons_skill_bundled_and_cli_cron_list(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from herdr_master.cli.main import aihead_app
    from herdr_master.core.catalog import CANONICAL_SKILLS
    from herdr_master.core.skill_resources import load_skill_body

    assert "crons" in CANONICAL_SKILLS
    body = load_skill_body("crons")
    assert "X-Cockpit-Token" in body and "$BASE/api/crons" in body and "AIHEAD_COCKPIT_URL" in body
    assert "Crons run with full Cockpit authority" in body
    repo_root = Path(__file__).resolve().parents[1]
    assert '"skills/crons/SKILL.md" = "herdr_master/_skills/crons/SKILL.md"' in (
        repo_root / "pyproject.toml"
    ).read_text(encoding="utf-8")

    calls = []

    def fake_http(base_url, token, method, path, **_kw):
        calls.append((base_url, token, method, path))
        return {"crons": [{"id": "a1", "name": "T", "schedule": "0 * * * *", "kind": "command",
                           "enabled": False, "on": "local", "run_count": 2, "last_status": "done"}],
                "volatile": True}

    monkeypatch.setenv("AIHEAD_COCKPIT_URL", "http://127.0.0.1:7420/")
    monkeypatch.setenv("AIHEAD_COCKPIT_TOKEN", "tok")
    monkeypatch.setattr("herdr_master.cli.cockpit._cockpit_http_json", fake_http)
    result = CliRunner().invoke(aihead_app, ["cockpit", "cron-list"])
    assert result.exit_code == 0, result.output
    assert "Volatile mode" in result.output
    assert "a1" in result.output and "[disabled]" in result.output
    assert calls == [("http://127.0.0.1:7420", "tok", "GET", "/api/crons")]

    monkeypatch.delenv("AIHEAD_COCKPIT_TOKEN")
    result = CliRunner().invoke(aihead_app, ["cockpit", "cron-list", "--json"])
    assert result.exit_code == 1


# --- launch races / parentless spawn ----------------------------------------


@pytest.mark.asyncio
async def test_cron_run_fast_exit_is_reconciled(tmp_path):
    """A run that finishes before it is registered must not stay live/running."""
    server = CockpitServer(CockpitConfig(port=0, token="secret", auth_dir=Path(tmp_path)))
    cron = server.crons.create({"schedule": "* * * * *", "prompt": "quick"})
    finished = {
        "type": "finished", "terminal": "tfAst", "data": {"exit_code": 0, "reason": "exited"}
    }

    async def launch_worker(**kwargs):
        # The Core event consumer sees the exit while the launch call is still
        # in flight: the cron slot is reserved but the address is not bound yet.
        assert server.scheduler.is_live(cron["id"])
        server._park_early_finish(finished)
        server.scheduler.handle_event(finished)
        server.tasks.handle_event(finished)
        return {"address": "tfAst"}

    server.services = SimpleNamespace(launch_worker=launch_worker)
    try:
        address = await server.scheduler.fire(cron)
        assert address == "tfAst"
        assert not server.scheduler.is_live(cron["id"])
        assert server.crons.get(cron["id"])["last_status"] == "done"
        task = server.tasks.load()["tasks"][0]
        assert task["session_address"] == "tfAst" and task["status"] == "done"
        assert server._early_finished == {}
        # the slot is free, so the cron can fire again
        assert await server.scheduler.fire(server.crons.get(cron["id"])) == "tfAst"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_cron_run_reconciles_against_terminal_state(tmp_path):
    """Without a parked event, the post-launch check reads the terminal itself."""
    server = CockpitServer(CockpitConfig(port=0, token="secret", auth_dir=Path(tmp_path)))
    cron = server.crons.create({"schedule": "* * * * *", "line": "false", "kind": "command"})

    async def run_terminal(**kwargs):
        return {"address": "tFail"}

    server.bridge = SimpleNamespace(
        run_terminal=run_terminal,
        get_terminal=AsyncMock(return_value={"state": "finished", "exit_code": 1}),
    )
    try:
        server.scheduler.live[cron["id"]] = ""  # as CronScheduler.fire does before awaiting
        assert await server._run_cron(cron) == "tFail"
        assert not server.scheduler.is_live(cron["id"])
        assert server.crons.get(cron["id"])["last_status"] == "failed"
        assert server.tasks.load()["tasks"][0]["status"] == "failed"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_scheduler_reserves_slot_before_launch_and_releases_on_error(tmp_path):
    store = CronStore(tmp_path)
    cron = store.create({"schedule": "0 0 * * *", "prompt": "x"})
    seen = {}

    async def execute(c):
        seen["live_during_launch"] = dict(sched.live)
        raise RuntimeError("hc down")

    sched = CronScheduler(store, execute)
    with pytest.raises(RuntimeError):
        await sched.fire(cron)
    assert seen["live_during_launch"] == {cron["id"]: ""}
    assert not sched.is_live(cron["id"])
    assert store.get(cron["id"])["last_status"] == "failed"


@pytest.mark.asyncio
async def test_standalone_launch_worker_ignores_inherited_parent(
    tmp_path, monkeypatch, isolated_home
):
    """standalone=True must not adopt the Cockpit's HC_TERMINAL_ID as a parent."""
    from herdr_master.herdr import core_delegation

    monkeypatch.setenv("HC_TERMINAL_ID", "tCockpit")
    from herdr_master.core import config as core_config
    from herdr_master.core import run_config

    monkeypatch.setattr(core_config, "find_project_config_path", lambda _: None)
    monkeypatch.setattr(run_config, "load_active_run_config", lambda: None)
    spawned = {}

    async def fake_delegate(argv, **kwargs):
        spawned.clear()
        spawned.update(kwargs, argv=list(argv))
        return {"address": "tNew"}

    monkeypatch.setattr(core_delegation, "delegate_core_child", fake_delegate)
    result = await core_delegation.delegate_core_task(
        objective="nightly report",
        harness="pi",
        harness_executable="/usr/bin/pi",
        model="openai/gpt-4o",
        cwd=tmp_path,
        parent=None,
        extra_labels={"aihead.cron": "abc"},
        standalone=True,
    )
    assert result == {"address": "tNew"}
    assert spawned["parent"] in (None, "")
    assert "aihead.parent" not in spawned["labels"]
    assert spawned["allow_standalone"] is True
    assert "tCockpit" not in " ".join(spawned["argv"])

    # normal launches keep the inherited parent and the report-to-parent preamble
    await core_delegation.delegate_core_task(
        objective="nightly report",
        harness="pi",
        harness_executable="/usr/bin/pi",
        model="openai/gpt-4o",
        cwd=tmp_path,
        parent=None,
    )
    assert spawned["parent"] == "tCockpit"
    assert spawned["labels"]["aihead.parent"] == "tCockpit"
    assert spawned["allow_standalone"] is False
    assert "hc send tCockpit" in " ".join(spawned["argv"])
