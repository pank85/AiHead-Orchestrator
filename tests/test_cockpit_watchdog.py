"""Tests for Cockpit SessionWatchdog health monitoring & smart wakeup."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from herdr_master.cockpit.tasks import TaskStore
from herdr_master.cockpit.watchdog import (
    BLOCKED_HEURISTIC_GRACE_S,
    CHILD_IDLE_STALL_S,
    DEFAULT_WATCHDOG_INTERVAL_S,
    STALL_STARTUP_S,
    STALL_WORKING_S,
    WATCHDOG_INTERVAL_ENV,
    WATCHDOG_NUDGE_TEXT_ENV,
    SessionWatchdog,
    WatchdogStateStore,
    compute_screen_hash,
    detect_blocked_prompt,
    is_monitored_session,
    resolve_watchdog_interval,
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FakeBridge:
    def __init__(
        self,
        terminals: list[dict[str, Any]] | None = None,
        screens: dict[str, str] | None = None,
    ) -> None:
        self.terminals: list[dict[str, Any]] = list(terminals or [])
        self.screens: dict[str, str] = dict(screens or {})
        self.preflight_terminals: dict[str, dict[str, Any]] = {}
        self.preflight_screens: dict[str, str] = {}
        self.sent: list[tuple[str, str, bool]] = []
        self.reads: list[tuple[str, int]] = []
        self.gets: list[str] = []
        self.fail_send_for: set[str] = set()

    async def list_terminals(self, *, all_terminals: bool = False) -> dict[str, Any]:
        return {"terminals": [dict(t) for t in self.terminals]}

    async def get_terminal(self, address: str) -> dict[str, Any]:
        self.gets.append(address)
        if address in self.preflight_terminals:
            return {"terminal": dict(self.preflight_terminals[address])}
        for term in self.terminals:
            if term.get("address") == address:
                return {"terminal": dict(term)}
        return {}

    async def read_terminal(self, address: str, *, lines: int = 200) -> dict[str, Any]:
        self.reads.append((address, lines))
        if lines == 30 and address in self.preflight_screens:
            return {"text": self.preflight_screens[address]}
        return {"text": self.screens.get(address, "")}

    async def send_terminal(self, address: str, text: str, *, force: bool = False) -> dict[str, Any]:
        if address in self.fail_send_for:
            raise RuntimeError("transient send failure")
        self.sent.append((address, text, force))
        return {"ok": True}


class FakeServices:
    def __init__(self) -> None:
        self.inbox: list[dict[str, Any]] = []

    async def create_inbox(self, data: dict[str, Any], *, on: str | None = None) -> dict[str, Any]:
        item = dict(data)
        self.inbox.append(item)
        return item


def _term(
    address: str,
    *,
    name: str = "worker",
    parent: str | None = None,
    created_ms: int = 1000,
    status: dict[str, Any] | None = None,
    labels: dict[str, Any] | None = None,
    state: str = "live",
    argv: list[str] | None = None,
) -> dict[str, Any]:
    merged_labels = {"aihead.harness": "claude", "aihead.name": name}
    if labels:
        merged_labels.update(labels)
    payload: dict[str, Any] = {
        "address": address,
        "name": name,
        "state": state,
        "created_ms": created_ms,
        "labels": merged_labels,
    }
    if parent is not None:
        payload["parent"] = parent
    if status is not None:
        payload["status"] = status
    if argv is not None:
        payload["argv"] = argv
    return payload


def test_screen_hash_normalizes_ansi_spinners_and_timers() -> None:
    frame1 = "\x1b[32m⠋ Thinking...\x1b[0m (12s)\nWorking on step 1\n00:12 elapsed\n"
    frame2 = "\x1b[33m⠸ Thinking...\x1b[0m (47s)\nWorking on step 1\n00:47 elapsed\n"
    frame3 = "\x1b[33m⠸ Thinking...\x1b[0m (1m 05s)\nWorking on step 2\n01:05 elapsed\n"

    assert compute_screen_hash(frame1) == compute_screen_hash(frame2)
    assert compute_screen_hash(frame1) != compute_screen_hash(frame3)


def test_detect_blocked_prompt_patterns() -> None:
    assert detect_blocked_prompt("Running tests...\nAll good.") is None
    hit = detect_blocked_prompt("Tool call: rm -rf tmp\nAllow tool execution? [y/n]")
    assert hit is not None
    assert hit[0] == "permission"

    auth_hit = detect_blocked_prompt("Session expired.\nLogin required: enter API key")
    assert auth_hit is not None
    assert auth_hit[0] == "auth"


def test_is_monitored_session_filters_non_ai_terminals() -> None:
    assert is_monitored_session(_term("t1", name="aihead")) is True
    assert is_monitored_session(_term("t2", name="child", parent="t1")) is True
    assert is_monitored_session(_term("t3", state="finished")) is False
    assert is_monitored_session(_term("t4", labels={"aihead.probe": "1"})) is False
    assert is_monitored_session(_term("t5", labels={"aihead.role": "harness-ops"})) is False
    assert is_monitored_session(_term("t6", labels={"herdr.role": "inspector"})) is False
    assert is_monitored_session(_term("t7", name="bg-worker")) is False
    assert (
        is_monitored_session(
            {"address": "t8", "state": "live", "argv": ["/bin/bash"], "labels": {}}
        )
        is False
    )


def test_interval_env_zero_disables_watchdog(tmp_path: Path) -> None:
    assert resolve_watchdog_interval(environ={}) == DEFAULT_WATCHDOG_INTERVAL_S
    assert resolve_watchdog_interval(environ={WATCHDOG_INTERVAL_ENV: "0"}) == 0.0

    async def _run() -> None:
        wd = SessionWatchdog(
            tmp_path,
            bridge_getter=lambda: FakeBridge(),
            environ={WATCHDOG_INTERVAL_ENV: "0"},
        )
        wd.start()
        assert wd.running is False
        await wd.aclose()

    asyncio.run(_run())


def test_root_stalled_single_go_nudge_and_dedup_across_restart(tmp_path: Path) -> None:
    clock = FakeClock(1000.0)
    term = _term("t1", name="aihead", status={"state": "working", "turn": 2})
    bridge = FakeBridge([term], screens={"t1": "⠋ Compiling (12s)\nStill stuck"})
    services = FakeServices()

    async def _run() -> None:
        wd = SessionWatchdog(
            tmp_path,
            bridge_getter=lambda: bridge,
            services_getter=lambda: services,
            clock=clock,
            environ={WATCHDOG_NUDGE_TEXT_ENV: "go"},
        )
        # First tick establishes baseline without reading screen (OSC working)
        assert await wd.scan_once() == 0
        assert bridge.reads == []
        assert bridge.sent == []

        # Below threshold: still no nudge
        clock.advance(STALL_WORKING_S - 10)
        assert await wd.scan_once() == 0
        assert bridge.sent == []

        # Past threshold: reads screen, runs preflight get+read(30), sends single 'go' with force=False
        clock.advance(15)
        assert await wd.scan_once() == 1
        assert bridge.sent == [("t1", "go", False)]
        assert "t1" in bridge.gets
        assert ("t1", 30) in bridge.reads

        # Spinner / timer changes on next tick -> same normalized hash -> deduplicated (no second nudge)
        bridge.screens["t1"] = "⠸ Compiling (5m 30s)\nStill stuck"
        clock.advance(60)
        assert await wd.scan_once() == 0
        assert len(bridge.sent) == 1

        # Restart SessionWatchdog from same auth_dir -> still deduplicated!
        wd2 = SessionWatchdog(
            tmp_path,
            bridge_getter=lambda: bridge,
            services_getter=lambda: services,
            clock=clock,
        )
        clock.advance(60)
        assert await wd2.scan_once() == 0
        assert len(bridge.sent) == 1

        # Genuine progress (turn++) resets episode; if it stalls again later, it can nudge once more
        term["status"] = {"state": "working", "turn": 3}
        clock.advance(30)
        assert await wd2.scan_once() == 0
        clock.advance(STALL_WORKING_S + 5)
        assert await wd2.scan_once() == 1
        assert len(bridge.sent) == 2
        assert bridge.sent[-1] == ("t1", "go", False)

    asyncio.run(_run())


def test_root_preflight_aborts_on_blocked_idle_or_progress(tmp_path: Path) -> None:
    async def _case(preflight_term: dict[str, Any] | None, preflight_screen: str | None) -> int:
        clock = FakeClock(1000.0)
        term = _term("t1", name="aihead", status={"state": "working", "turn": 1})
        bridge = FakeBridge([term], screens={"t1": "Step 1 output"})
        if preflight_term is not None:
            bridge.preflight_terminals["t1"] = preflight_term
        if preflight_screen is not None:
            bridge.preflight_screens["t1"] = preflight_screen
        wd = SessionWatchdog(tmp_path / f"case_{id(bridge)}", bridge_getter=lambda: bridge, clock=clock)
        await wd.scan_once()
        clock.advance(STALL_WORKING_S + 10)
        actions = await wd.scan_once()
        assert bridge.sent == []
        return actions

    async def _run() -> None:
        # 1. Pre-flight sees OSC blocked
        assert await _case(_term("t1", status={"state": "blocked", "turn": 1}), None) == 0
        # 2. Pre-flight sees OSC done
        assert await _case(_term("t1", status={"state": "done", "turn": 1}), None) == 0
        # 3. Pre-flight sees turn advanced
        assert await _case(_term("t1", status={"state": "working", "turn": 2}), None) == 0
        # 4. Pre-flight sees permission prompt on screen
        assert await _case(None, "Allow tool command? [y/n]") == 0
        # 5. Pre-flight sees new screen output
        assert await _case(None, "Step 1 output\nStep 2 new progress!") == 0

    asyncio.run(_run())


def test_root_blocked_never_nudged_and_heuristic_posts_inbox_once(tmp_path: Path) -> None:
    clock = FakeClock(1000.0)
    # No OSC status -> heuristic path with 15s debounce
    term = _term("t1", name="aihead")
    bridge = FakeBridge([term], screens={"t1": "Waiting...\nAllow tool execution? [y/n]"})
    services = FakeServices()

    async def _run() -> None:
        wd = SessionWatchdog(
            tmp_path,
            bridge_getter=lambda: bridge,
            services_getter=lambda: services,
            clock=clock,
        )
        # First sight starts 15s debounce -> no action
        assert await wd.scan_once() == 0
        assert bridge.sent == []
        assert services.inbox == []

        # Still within 15s grace
        clock.advance(BLOCKED_HEURISTIC_GRACE_S - 5)
        assert await wd.scan_once() == 0
        assert services.inbox == []

        # Past 15s grace -> posts 1 blocker to inbox, NEVER nudges terminal
        clock.advance(10)
        assert await wd.scan_once() == 1
        assert bridge.sent == []
        assert len(services.inbox) == 1
        assert services.inbox[0]["kind"] == "blocker"
        assert services.inbox[0]["source_terminal"] == "t1"

        # Next tick -> deduplicated
        clock.advance(30)
        assert await wd.scan_once() == 0
        assert len(services.inbox) == 1
        assert bridge.sent == []

    asyncio.run(_run())


def test_child_blocked_and_stalled_route_to_live_direct_parent(tmp_path: Path) -> None:
    clock = FakeClock(1000.0)
    parent = _term("p1", name="aihead", status={"state": "working", "turn": 1})
    child_blocked = _term(
        "c1",
        name="coder-1",
        parent="p1",
        status={"state": "blocked", "kind": "permission", "message": "needs approval", "turn": 1},
    )
    child_stalled = _term(
        "c2",
        name="coder-2",
        parent="p1",
        status={"state": "working", "turn": 0},
    )
    bridge = FakeBridge(
        [parent, child_blocked, child_stalled],
        screens={"c1": "Allow bash?", "c2": "Starting up..."},
    )
    services = FakeServices()

    async def _run() -> None:
        wd = SessionWatchdog(
            tmp_path,
            bridge_getter=lambda: bridge,
            services_getter=lambda: services,
            clock=clock,
        )
        # First tick: c1 is immediately OSC blocked -> notifies p1; parent p1 has live children -> never stalled
        assert await wd.scan_once() == 1
        assert len(bridge.sent) == 1
        addr, msg, force = bridge.sent[0]
        assert addr == "p1"
        assert force is False
        assert "[Watchdog] Child c1 (coder-1) is blocked" in msg
        assert "hc read c1" in msg

        # Advance past STALL_STARTUP_S (120s) -> c2 stalls (turn=0) and notifies p1; c1 deduplicated
        clock.advance(STALL_STARTUP_S + 5)
        assert await wd.scan_once() == 1
        assert len(bridge.sent) == 2
        addr2, msg2, force2 = bridge.sent[1]
        assert addr2 == "p1"
        assert force2 is False
        assert "[Watchdog] Child c2 (coder-2) appears stalled" in msg2
        assert "turn=0" in msg2
        assert "hc read c2" in msg2

        # Even past STALL_WORKING_S, parent p1 waiting on live children is NEVER stalled!
        clock.advance(STALL_WORKING_S + 60)
        assert await wd.scan_once() == 0
        assert len(bridge.sent) == 2

    asyncio.run(_run())


def test_dead_parent_falls_back_to_inbox_never_grandparent(tmp_path: Path) -> None:
    clock = FakeClock(1000.0)
    grandparent = _term("gp1", name="aihead", status={"state": "working", "turn": 1})
    # parent 'p_dead' is NOT in live terminals
    child = _term(
        "c1",
        name="orphan-worker",
        parent="p_dead",
        status={"state": "blocked", "kind": "question", "message": "which branch?", "turn": 2},
    )
    bridge = FakeBridge([grandparent, child], screens={"c1": "Which branch?"})
    services = FakeServices()

    async def _run() -> None:
        wd = SessionWatchdog(
            tmp_path,
            bridge_getter=lambda: bridge,
            services_getter=lambda: services,
            clock=clock,
        )
        assert await wd.scan_once() == 1
        # Must NOT notify grandparent
        assert bridge.sent == []
        # Must post blocker to Cockpit inbox
        assert len(services.inbox) == 1
        assert services.inbox[0]["kind"] == "blocker"
        assert services.inbox[0]["source_terminal"] == "c1"
        assert "p_dead" in services.inbox[0]["body"]

    asyncio.run(_run())


def test_idle_finished_guards_for_root_and_children(tmp_path: Path) -> None:
    clock = FakeClock(1000.0)
    tasks = TaskStore(tmp_path)
    t_done = tasks.record("completed job", session_address="c_task_done")
    tasks.finish(t_done["id"], "done")

    parent = _term("p1", name="aihead", status={"state": "done", "turn": 3})
    child_task_done = _term("c_task_done", name="w1", parent="p1", status={"state": "idle", "turn": 2})
    child_reported = _term("c_reported", name="w2", parent="p1", status={"state": "done", "turn": 2})
    child_forgot = _term("c_forgot", name="w3", parent="p1", status={"state": "idle", "turn": 2})

    bridge = FakeBridge(
        [parent, child_task_done, child_reported, child_forgot],
        screens={
            "c_reported": "All tests passed.\nREPORT: finished work",
            "c_forgot": "Done editing file.\n> ",
        },
    )

    async def _run() -> None:
        wd = SessionWatchdog(
            tmp_path,
            bridge_getter=lambda: bridge,
            task_store=tasks,
            clock=clock,
        )
        assert await wd.scan_once() == 0
        clock.advance(CHILD_IDLE_STALL_S + 10)
        # Only c_forgot should stall and notify p1; p1 (root done), c_task_done, and c_reported are idle_finished
        assert await wd.scan_once() == 1
        assert len(bridge.sent) == 1
        assert bridge.sent[0][0] == "p1"
        assert "c_forgot" in bridge.sent[0][1]

    asyncio.run(_run())


def test_failed_send_retries_next_tick(tmp_path: Path) -> None:
    clock = FakeClock(1000.0)
    term = _term("t1", name="aihead", status={"state": "working", "turn": 1})
    bridge = FakeBridge([term], screens={"t1": "stuck"})
    bridge.fail_send_for.add("t1")

    async def _run() -> None:
        wd = SessionWatchdog(tmp_path, bridge_getter=lambda: bridge, clock=clock)
        await wd.scan_once()
        clock.advance(STALL_WORKING_S + 5)
        # First attempt fails -> acted_episode_id must NOT be recorded
        assert await wd.scan_once() == 0
        assert bridge.sent == []

        # Next tick succeeds -> sends once
        bridge.fail_send_for.clear()
        clock.advance(30)
        assert await wd.scan_once() == 1
        assert bridge.sent == [("t1", "go", False)]

    asyncio.run(_run())


def test_finished_event_prunes_state_and_store_caps_at_500(tmp_path: Path) -> None:
    clock = FakeClock(1000.0)
    term = _term("t1", name="aihead", created_ms=5555, status={"state": "working", "turn": 1})
    bridge = FakeBridge([term], screens={"t1": "stuck"})

    async def _run() -> None:
        wd = SessionWatchdog(tmp_path, bridge_getter=lambda: bridge, clock=clock)
        await wd.scan_once()
        assert "t1:5555" in wd.store.load()

        wd.handle_event({"type": "finished", "terminal": "t1", "data": {"exit_code": 0}})
        assert "t1:5555" not in wd.store.load()

    asyncio.run(_run())

    # Verify WatchdogStateStore caps persisted entries at 500
    store = WatchdogStateStore(tmp_path / "cap_test")
    bulk = {
        f"t{i}:1000": {
            "acted_episode_id": None,
            "last_progress_ts": float(i),
            "last_turn": 1,
            "last_screen_hash": "",
        }
        for i in range(550)
    }
    store.save_many(bulk)
    loaded = store.load()
    assert len(loaded) == 500
    # Oldest 50 evicted, newest kept
    assert "t549:1000" in loaded
    assert "t0:1000" not in loaded
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    assert len(raw["sessions"]) == 500


def test_address_reuse_uses_distinct_session_key_and_reactive_status_event(tmp_path: Path) -> None:
    clock = FakeClock(1000.0)
    term_old = _term("t1", name="aihead", created_ms=1111, status={"state": "working", "turn": 1})
    bridge = FakeBridge([term_old], screens={"t1": "stuck"})

    async def _run() -> None:
        wd = SessionWatchdog(tmp_path, bridge_getter=lambda: bridge, clock=clock)
        await wd.scan_once()
        clock.advance(STALL_WORKING_S + 5)
        assert await wd.scan_once() == 1
        assert len(bridge.sent) == 1

        # Address 't1' reused with a new created_ms -> fresh session_key, old one pruned
        term_new = _term("t1", name="aihead", created_ms=2222, status={"state": "working", "turn": 1})
        bridge.terminals = [term_new]
        clock.advance(30)
        assert await wd.scan_once() == 0
        persisted = wd.store.load()
        assert "t1:2222" in persisted
        assert "t1:1111" not in persisted

        # Reactive status event marks child blocked immediately
        child = _term("c1", name="w1", parent="t1", created_ms=3333, status={"state": "working", "turn": 1})
        bridge.terminals = [term_new, child]
        bridge.screens["c1"] = "waiting for input"
        wd.handle_event(
            {
                "type": "status",
                "terminal": "c1",
                "data": {"state": "blocked", "kind": "question", "message": "need choice", "turn": 1},
            }
        )
        assert await wd.scan_once() == 1
        assert bridge.sent[-1][0] == "t1"
        assert "Child c1 (w1) is blocked" in bridge.sent[-1][1]

    asyncio.run(_run())


def test_cockpit_server_wires_watchdog_lifecycle(tmp_path: Path) -> None:
    from herdr_master.cockpit.server import CockpitConfig, CockpitServer

    async def _run() -> None:
        bridge = FakeBridge()
        services = FakeServices()

        async def _empty_events():
            if False:
                yield {}

        bridge.subscribe_events = _empty_events  # type: ignore[attr-defined]
        cfg = CockpitConfig(port=0, auth_dir=tmp_path, token="t" * 24)
        server = CockpitServer(cfg, bridge=bridge, services=services)
        assert isinstance(server.watchdog, SessionWatchdog)
        assert server.watchdog.running is False
        await server.start()
        try:
            assert server.watchdog.running is True
        finally:
            await server.stop()
        assert server.watchdog.running is False

    asyncio.run(_run())

