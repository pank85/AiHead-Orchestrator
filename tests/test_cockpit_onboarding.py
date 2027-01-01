"""Unit tests for automatic one-time Cockpit session onboarding."""

from __future__ import annotations

import asyncio
from pathlib import Path

from herdr_master.cockpit import onboarding as onboarding_mod
from herdr_master.cockpit.onboarding import (
    ONBOARDING_MESSAGE,
    SessionOnboarder,
    should_onboard_terminal,
)
from herdr_master.cockpit.server import CockpitConfig, CockpitServer


class FakeBridge:
    def __init__(self, terminals: dict[str, dict] | None = None, *, snapshot_terminals=None):
        self.terminals = dict(terminals or {})
        self.snapshot_terminals = list(snapshot_terminals or [])
        self.sent: list[tuple[str, str, bool]] = []
        self.get_calls: list[str] = []
        self.events: asyncio.Queue[dict] = asyncio.Queue()
        self.sent_event = asyncio.Event()

    async def start(self):
        pass

    async def stop(self):
        pass

    async def status(self):
        return {"connected": True}

    async def get_terminal(self, address: str):
        self.get_calls.append(address)
        return dict(self.terminals.get(address, {}))

    async def send_terminal(self, address: str, text: str, *, force: bool = False, timeout=None):
        self.sent.append((address, text, force))
        self.sent_event.set()
        return {"ok": True}

    async def subscribe_events(self):
        yield {"type": "snapshot", "terminals": list(self.snapshot_terminals)}
        while True:
            yield await self.events.get()


async def test_root_live_session_onboarded_once(tmp_path):
    bridge = FakeBridge(
        {
            "t1root": {
                "address": "t1root",
                "state": "live",
                "parent": "",
                "labels": {"aihead.harness": "claude", "aihead.role": "head"},
                "argv": ["claude"],
            }
        }
    )
    onboarder = SessionOnboarder(tmp_path)

    sent = await onboarder.handle_event({"type": "created", "terminal": "t1root"}, bridge=bridge)
    assert sent is True
    assert len(bridge.sent) == 1
    addr, text, force = bridge.sent[0]
    assert addr == "t1root"
    assert force is False
    assert text == ONBOARDING_MESSAGE
    assert "aihead cockpit plan-post" in text
    assert "aihead cockpit inbox-post" in text
    assert "aihead cockpit cron-list" in text
    assert "/crons" in text
    assert "/api/tasks" in text

    # Duplicate event for the same terminal address is skipped.
    sent_again = await onboarder.handle_event(
        {"type": "created", "terminal": "t1root"}, bridge=bridge
    )
    assert sent_again is False
    assert len(bridge.sent) == 1

    # Persisted state prevents re-onboarding across restarts.
    restarted = SessionOnboarder(tmp_path)
    sent_after_restart = await restarted.handle_event(
        {"type": "created", "terminal": "t1root"}, bridge=bridge
    )
    assert sent_after_restart is False
    assert len(bridge.sent) == 1


async def test_child_sessions_skipped_for_parent_field_and_label(tmp_path):
    bridge = FakeBridge(
        {
            "t_child_str": {
                "address": "t_child_str",
                "state": "live",
                "parent": "t1root",
                "labels": {"aihead.harness": "pi"},
            },
            "t_child_dict": {
                "address": "t_child_dict",
                "state": "live",
                "parent": {"address": "t1root"},
                "labels": {"aihead.harness": "pi"},
            },
            "t_child_label": {
                "address": "t_child_label",
                "state": "live",
                "parent": "",
                "labels": {"aihead.harness": "codex", "aihead.parent": "t1root"},
            },
        }
    )
    onboarder = SessionOnboarder(tmp_path)

    for addr in ("t_child_str", "t_child_dict", "t_child_label"):
        assert (
            await onboarder.handle_event({"type": "created", "terminal": addr}, bridge=bridge)
            is False
        )
    assert bridge.sent == []


async def test_plain_shell_probe_harness_ops_and_finished_skipped(tmp_path):
    bridge = FakeBridge(
        {
            "t_shell": {
                "address": "t_shell",
                "state": "live",
                "argv": ["/bin/zsh", "-l"],
                "labels": {},
            },
            "t_fg_shell": {
                "address": "t_fg_shell",
                "state": "live",
                "foreground": {"name": "bash"},
                "labels": {},
            },
            "t_probe": {
                "address": "t_probe",
                "state": "live",
                "labels": {"aihead.probe": "1", "aihead.harness": "claude"},
            },
            "t_ops": {
                "address": "t_ops",
                "state": "live",
                "labels": {"aihead.role": "harness-ops", "aihead.harness": "pi"},
            },
            "t_done": {
                "address": "t_done",
                "state": "finished",
                "exit_code": 0,
                "labels": {"aihead.harness": "claude"},
            },
            "t_wrapped_harness": {
                "address": "t_wrapped_harness",
                "state": "live",
                "argv": ["bash", "-lc", "claude"],
                "labels": {"aihead.harness": "claude"},
            },
        }
    )
    onboarder = SessionOnboarder(tmp_path)

    for addr in ("t_shell", "t_fg_shell", "t_probe", "t_ops", "t_done"):
        assert (
            await onboarder.handle_event({"type": "created", "terminal": addr}, bridge=bridge)
            is False
        )

    assert (
        await onboarder.handle_event(
            {"type": "created", "terminal": "t_wrapped_harness"}, bridge=bridge
        )
        is True
    )
    assert [addr for addr, _, _ in bridge.sent] == ["t_wrapped_harness"]


async def test_snapshot_prevents_replay_spam(tmp_path):
    bridge = FakeBridge(
        {
            "t_existing": {
                "address": "t_existing",
                "state": "live",
                "labels": {"aihead.harness": "pi"},
            }
        }
    )
    onboarder = SessionOnboarder(tmp_path)

    assert (
        await onboarder.handle_event(
            {"type": "snapshot", "terminals": [{"address": "t_existing"}]}, bridge=bridge
        )
        is False
    )
    assert (
        await onboarder.handle_event({"type": "created", "terminal": "t_existing"}, bridge=bridge)
        is False
    )
    assert bridge.sent == []


async def test_concurrent_duplicate_events_send_only_once(tmp_path):
    bridge = FakeBridge(
        {
            "t_dup": {
                "address": "t_dup",
                "state": "live",
                "labels": {"aihead.harness": "agy"},
            }
        }
    )
    onboarder = SessionOnboarder(tmp_path)

    results = await asyncio.gather(
        onboarder.handle_event({"type": "created", "terminal": "t_dup"}, bridge=bridge),
        onboarder.handle_event({"type": "created", "terminal": "t_dup"}, bridge=bridge),
        onboarder.handle_event({"type": "started", "terminal": "t_dup"}, bridge=bridge),
    )
    assert results.count(True) == 1
    assert len(bridge.sent) == 1


def test_should_onboard_terminal_helpers():
    assert should_onboard_terminal({"state": "live", "labels": {"aihead.harness": "pi"}}) is True
    assert should_onboard_terminal({"state": "live"}) is True
    assert should_onboard_terminal({"state": "live", "parent": "t0"}) is False
    assert should_onboard_terminal({"state": "live", "labels": {"aihead.parent": "t0"}}) is False
    assert should_onboard_terminal({"state": "live", "labels": {"aihead.probe": "true"}}) is False
    assert (
        should_onboard_terminal({"state": "live", "labels": {"aihead.role": "harness-ops"}})
        is False
    )
    assert should_onboard_terminal({"state": "live", "argv": ["pwsh"]}) is False
    assert should_onboard_terminal({"state": "finished"}) is False


async def test_cockpit_server_jobs_loop_onboards_new_root_session(tmp_path):
    bridge = FakeBridge(
        terminals={
            "t_old": {"address": "t_old", "state": "live", "labels": {"aihead.harness": "pi"}},
            "t_child": {
                "address": "t_child",
                "state": "live",
                "parent": "t_old",
                "labels": {"aihead.harness": "pi"},
            },
            "t_new": {"address": "t_new", "state": "live", "labels": {"aihead.harness": "claude"}},
        },
        snapshot_terminals=[{"address": "t_old"}],
    )
    server = CockpitServer(
        CockpitConfig(port=0, token="secret", auth_dir=Path(tmp_path)),
        bridge=bridge,
    )
    await server.start()
    try:
        # Give _jobs_loop a tick to consume the initial snapshot.
        await asyncio.sleep(0.05)
        await bridge.events.put({"type": "created", "terminal": "t_old"})
        await bridge.events.put({"type": "created", "terminal": "t_child"})
        await bridge.events.put({"type": "created", "terminal": "t_new"})
        await bridge.events.put({"type": "created", "terminal": "t_new"})

        await asyncio.wait_for(bridge.sent_event.wait(), timeout=2.0)
        await asyncio.sleep(0.05)

        assert [addr for addr, _, _ in bridge.sent] == ["t_new"]
        assert bridge.sent[0][1] == ONBOARDING_MESSAGE
    finally:
        await server.stop()


async def test_transient_send_error_retries_and_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr(onboarding_mod, "_SEND_RETRY_DELAYS", (0.0, 0.0))
    calls = 0

    class FlakyBridge(FakeBridge):
        async def send_terminal(self, address: str, text: str, *, force: bool = False, timeout=None):
            nonlocal calls
            calls += 1
            if calls < 3:
                raise RuntimeError("RPC -32000: terminal is still starting: its output has not settled")
            return await super().send_terminal(address, text, force=force, timeout=timeout)

    bridge = FlakyBridge(
        {"t_flaky": {"address": "t_flaky", "state": "live", "labels": {"aihead.harness": "claude"}}}
    )
    onboarder = SessionOnboarder(tmp_path)

    sent = await onboarder.handle_event({"type": "created", "terminal": "t_flaky"}, bridge=bridge)
    assert sent is True
    assert calls == 3
    assert len(bridge.sent) == 1
    assert "t_flaky" in onboarder._seen


async def test_persistent_transient_error_releases_seen_for_later_event(tmp_path, monkeypatch):
    monkeypatch.setattr(onboarding_mod, "_SEND_RETRY_DELAYS", (0.0,))
    calls = 0
    fail = True

    class TransientBridge(FakeBridge):
        async def send_terminal(self, address: str, text: str, *, force: bool = False, timeout=None):
            nonlocal calls
            calls += 1
            if fail:
                raise RuntimeError("RPC -32000: is still starting: its output has not settled")
            return await super().send_terminal(address, text, force=force, timeout=timeout)

    bridge = TransientBridge(
        {"t_retry": {"address": "t_retry", "state": "live", "labels": {"aihead.harness": "pi"}}}
    )
    onboarder = SessionOnboarder(tmp_path)

    sent_first = await onboarder.handle_event(
        {"type": "created", "terminal": "t_retry"}, bridge=bridge
    )
    assert sent_first is False
    assert calls == 2
    assert "t_retry" not in onboarder._seen
    assert bridge.sent == []

    # A later event retries and succeeds once the terminal has settled.
    fail = False
    sent_second = await onboarder.handle_event(
        {"type": "started", "terminal": "t_retry"}, bridge=bridge
    )
    assert sent_second is True
    assert calls == 3
    assert len(bridge.sent) == 1
    assert "t_retry" in onboarder._seen


def test_onboarding_message_includes_mcp_pointer_and_inline_fallback():
    """Fresh sessions without local skills get MCP tool pointers + compact inline fallback."""
    for required in (
        "no local skills required",
        "aihead-cockpit",
        "skills_list",
        "skills_read",
        'skills_read("aihead")',
        "experts_list",
        "experts_get",
        "inbox_post",
        "plan_post",
        "tasks_list",
        "tasks_add",
        "tasks_delete",
        "aihead cockpit plan-post",
        "aihead cockpit inbox-post",
        "aihead cockpit expert-list --json",
        "aihead cockpit cron-list",
        "/api/tasks",
        "aihead cockpit vault list",
        "Inline fallback",
        "aihead core work",
        "$HC_TERMINAL_ID",
        "hc kill <child-address>",
    ):
        assert required in ONBOARDING_MESSAGE

