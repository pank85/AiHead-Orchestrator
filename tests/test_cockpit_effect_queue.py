"""Unit tests for the durable per-terminal Cockpit effect queue."""

from __future__ import annotations

import asyncio
import json

import pytest

from herdr_master.cockpit.effect_queue import EffectQueue


@pytest.mark.asyncio
async def test_per_terminal_fifo_ordering(tmp_path):
    queue = EffectQueue(state_dir=tmp_path)
    events: list[str] = []

    async def slow_send(name: str, delay: float) -> str:
        events.append(f"start:{name}")
        await asyncio.sleep(delay)
        events.append(f"end:{name}")
        return name

    results = await asyncio.gather(
        queue.run("t1", "send", lambda: slow_send("first", 0.05)),
        queue.run("t1", "send", lambda: slow_send("second", 0.01)),
    )

    assert results == ["first", "second"]
    assert events == ["start:first", "end:first", "start:second", "end:second"]
    st = queue.status("t1")
    assert st["counts"]["done"] == 2
    assert st["last_error"] is None


@pytest.mark.asyncio
async def test_kill_bypasses_hung_terminal_lock(tmp_path):
    queue = EffectQueue(state_dir=tmp_path, default_timeout=5.0)
    gate = asyncio.Event()
    started = asyncio.Event()
    order: list[str] = []

    async def blocked_send() -> str:
        order.append("send:start")
        started.set()
        await gate.wait()
        order.append("send:end")
        return "sent"

    async def fast_kill() -> str:
        order.append("kill:run")
        return "killed"

    send_task = asyncio.create_task(queue.run("t1", "send", blocked_send))
    await started.wait()

    kill_result = await queue.run("t1", "kill", fast_kill)
    assert kill_result == "killed"
    assert order == ["send:start", "kill:run"]

    gate.set()
    assert await send_task == "sent"
    assert order == ["send:start", "kill:run", "send:end"]


@pytest.mark.asyncio
async def test_timeout_marks_effect_failed(tmp_path):
    queue = EffectQueue(state_dir=tmp_path, default_timeout=0.03)

    async def hung() -> None:
        await asyncio.sleep(1.0)

    with pytest.raises(asyncio.TimeoutError):
        await queue.run("t2", "send", hung)

    st = queue.status("t2")
    assert st["counts"]["failed"] == 1
    assert st["last_error"] is not None
    assert "timeout" in st["last_error"].lower()


def test_retires_stale_in_flight_effects_on_startup(tmp_path):
    effects_file = tmp_path / "effects.json"
    effects_file.write_text(
        json.dumps(
            {
                "effects": [
                    {
                        "id": "e1",
                        "terminal": "t1",
                        "action": "send",
                        "status": "running",
                        "priority": False,
                        "error": None,
                    },
                    {
                        "id": "e2",
                        "terminal": "t1",
                        "action": "label",
                        "status": "pending",
                        "priority": False,
                        "error": None,
                    },
                    {
                        "id": "e3",
                        "terminal": "t1",
                        "action": "kill",
                        "status": "done",
                        "priority": True,
                        "error": None,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    queue = EffectQueue(state_dir=tmp_path)
    st = queue.status("t1")
    assert st["counts"]["retired"] == 2
    assert st["counts"]["done"] == 1
    assert st["counts"]["running"] == 0
    assert st["counts"]["pending"] == 0
    assert st["last_error"] == "retired on startup/restart"

    persisted = json.loads(effects_file.read_text(encoding="utf-8"))
    by_id = {e["id"]: e for e in persisted["effects"]}
    assert by_id["e1"]["status"] == "retired"
    assert by_id["e2"]["status"] == "retired"
    assert by_id["e3"]["status"] == "done"


@pytest.mark.asyncio
async def test_connection_manager_forwards_effect_queue_when_services_none(tmp_path):
    from herdr_master.cockpit.server import CockpitConfig, CockpitServer

    class _FakeBridge:
        async def start(self):
            return None

    server = CockpitServer(
        CockpitConfig(
            project_root=tmp_path / "project",
            auth_dir=tmp_path / "auth",
            connections_dir=tmp_path / "connections",
        ),
        bridge=_FakeBridge(),
        services=None,
    )
    entry = await server.connections.ensure_ready(start_stream=False)
    assert entry.services is not None
    assert server.services is entry.services
    assert server.services.effect_queue is server.effect_queue
