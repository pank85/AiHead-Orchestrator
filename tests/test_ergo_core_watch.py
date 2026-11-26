import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from herdr_master.pipeline.child_watch import (
    ChildIdentity,
    ChildStatus,
    CoreAdapter,
    run_core_watcher,
)
from herdr_master.pipeline.core_run_state import CoreRunBinding, CoreRunState
from herdr_master.pipeline.ergo_core_transport import (
    REQUIRED_METHODS,
    CoreEndpoint,
    CoreErgoAdapter,
    CoreTerminalIdentity,
    CoreTerminalLabels,
    CoreTransportError,
    pin_rpc,
)


def test_core_probe_distinguishes_unknown_absent_replaced_and_exit():
    parent = CoreTerminalIdentity(
        "parent", 1, None, (), "/work", "shell", "live", CoreTerminalLabels(())
    )
    child = CoreTerminalIdentity(
        "child",
        2,
        "parent",
        (),
        "/work",
        "worker",
        "live",
        CoreTerminalLabels((("ergo.run", "run"),)),
    )

    class Transport:
        result = child

        async def get_terminal(self, rpc, address):
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    transport = Transport()
    adapter = CoreAdapter(transport, object(), parent, {"child": child})
    identity = ChildIdentity("core", "child", "2")
    assert asyncio.run(adapter.probe_child(identity)).status is ChildStatus.ALIVE
    transport.result = RuntimeError("timeout")
    assert asyncio.run(adapter.probe_child(identity)).status is ChildStatus.UNKNOWN
    transport.result = None
    assert asyncio.run(adapter.probe_child(identity)).status is ChildStatus.ABSENT
    transport.result = replace(child, created_ms=3)
    assert asyncio.run(adapter.probe_child(identity)).status is ChildStatus.REPLACED
    transport.result = replace(child, state="finished")
    assert asyncio.run(adapter.probe_child(identity)).status is ChildStatus.EXITED
    transport.result = replace(child, labels=CoreTerminalLabels(()))
    assert asyncio.run(adapter.probe_child(identity)).status is ChildStatus.UNKNOWN


def test_run_binding_preserves_run_configuration_and_artifact_paths(tmp_path):
    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32,
        {"socket_path": "/tmp/core.sock"},
        "parent",
        "gen",
        "/work",
        "branch",
        squad={"scout": {"model": "example"}},
        phase_recipes={"scout": {"effort": "high"}},
        project="/project",
        brief_paths={"scout": "/run/scout-brief.md"},
        report_paths={"scout": "/run/scout-report.md"},
    )
    CoreRunState.create(tmp_path, binding)
    loaded = CoreRunState.load(tmp_path, run_id=binding.run_id, parent="parent")
    assert loaded.binding == binding
    with pytest.raises(ValueError, match="binding mismatch"):
        CoreRunState.open(tmp_path, replace(binding, project="/other"))


def test_legacy_binding_without_new_fields_remains_readable(tmp_path):
    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32, {"socket_path": "/tmp/core.sock"}, "parent", "gen", "/work", "branch"
    )
    CoreRunState.create(tmp_path, binding)
    receipt = tmp_path / "core-run.json"
    data = json.loads(receipt.read_text())
    for key in ("squad", "phase_recipes", "project", "brief_paths", "report_paths"):
        del data["binding"][key]
    receipt.write_text(json.dumps(data))
    state = CoreRunState.load(tmp_path, run_id=binding.run_id, parent=binding.parent)
    assert state.attempts() == []
    assert CoreRunState.open(tmp_path, binding).attempts() == []


def test_reservations_and_report_acknowledgements_survive_restart(tmp_path):
    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32, {"socket_path": "/tmp/core.sock"}, "parent", "gen", "/work", "branch"
    )
    state = CoreRunState.create(tmp_path, binding)
    attempt = state.reserve("scout", "task", 1)
    assert attempt.launch_token
    with pytest.raises(ValueError):
        state.reserve("scout", "task", 1)
    state.acknowledge_report("scout", "task", 1, "digest")
    reopened = CoreRunState.load(tmp_path, run_id=binding.run_id, parent=binding.parent)
    assert reopened.attempts()[0].report_digest == "digest"
    assert reopened.attempts()[0].state == "reported"
    reopened.acknowledge_report("scout", "task", 1, "digest")
    with pytest.raises(ValueError):
        reopened.acknowledge_report("scout", "task", 1, "different")


def test_reconcile_requires_unique_exact_parent_and_attempt_labels(tmp_path):
    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32,
        {"socket_path": "/tmp/core.sock", "dev": 1, "ino": 2},
        "parent",
        "1",
        "/work",
        "branch",
        {"core_id": "core", "generation": 1},
    )
    state = CoreRunState.create(tmp_path, binding)
    attempt = state.reserve("scout", "task", 1)
    labels = CoreTerminalLabels(
        tuple(
            sorted(
                {
                    "ergo.run": binding.run_id,
                    "ergo.role": "scout",
                    "ergo.attempt": "1",
                    "ergo.token": attempt.launch_token,
                    "herdr.run": binding.run_id,
                    "herdr.attempt": "1",
                }.items()
            )
        )
    )
    parent = CoreTerminalIdentity(
        "parent", 1, None, (), "/work", "shell", "live", CoreTerminalLabels(())
    )
    child = CoreTerminalIdentity("child", 2, "parent", (), "/work", "worker", "live", labels)

    class Transport:
        rows = []
        current_parent = parent
        _endpoint = SimpleNamespace(socket_path="/tmp/core.sock", dev=1, ino=2)
        kills = 0

        async def kill_owned(self, rpc, identity, *, parent, labels):
            self.kills += 1
            assert parent == "parent" and identity.labels.contains(labels)
            return replace(identity, state="finished")

        async def get_terminal(self, rpc, address):
            return (
                self.current_parent
                if address == "parent"
                else next((row for row in self.rows if row.address == address), None)
            )

        async def list_terminals(self, rpc):
            return self.rows

    transport = Transport()
    rpc = SimpleNamespace(core_id="core", generation=1)
    transport.rows = [child]
    with pytest.raises(ValueError, match="binding"):
        asyncio.run(
            state.reconcile(
                transport, SimpleNamespace(core_id="other", generation=1), "scout", "task", 1
            )
        )
    transport.rows = []
    assert asyncio.run(state.reconcile(transport, rpc, "scout", "task", 1)) is None
    transport.rows = [child, replace(child, address="another", created_ms=3)]
    assert asyncio.run(state.reconcile(transport, rpc, "scout", "task", 1)) is None
    transport.rows = [replace(child, address="other", parent="wrong"), child]
    assert asyncio.run(state.reconcile(transport, rpc, "scout", "task", 1)).address == "child"
    assert CoreRunState.open(tmp_path, binding).attempts()[0].generation == "2"
    assert state.attempts()[0].state == "awaiting_start"
    receipt = tmp_path / "start.json"
    receipt.write_text(
        json.dumps(
            {
                "run_id": binding.run_id,
                "role": "scout",
                "task_id": "task",
                "attempt": 1,
                "launch_token": "wrong",
            }
        )
    )
    receipt.chmod(0o600)
    with pytest.raises(ValueError):
        state.acknowledge_start("scout", "task", 1, "start.json")
    receipt.write_text(
        json.dumps(
            {
                "run_id": binding.run_id,
                "role": "scout",
                "task_id": "task",
                "attempt": 1,
                "launch_token": attempt.launch_token,
            }
        )
    )
    state.acknowledge_start("scout", "task", 1, "start.json")
    assert state.attempts()[0].state == "prompt_accepted"
    assert state.cleanup_candidates() == []
    state.acknowledge_report("scout", "task", 1, "digest")
    assert [row.address for row in state.cleanup_candidates()] == ["child"]
    assert not state.reserve_alert("scout", "task", 1)
    state.reserve("reviewer", "task2", 1)
    assert state.reserve_alert("reviewer", "task2", 1)
    assert not CoreRunState.open(tmp_path, binding).reserve_alert("reviewer", "task2", 1)
    assert asyncio.run(state.cleanup_owned(transport, rpc)) == ["child"]
    assert asyncio.run(state.cleanup_owned(transport, rpc)) == []
    assert transport.kills == 1
    with pytest.raises(ValueError):
        asyncio.run(state.record_launch(transport, rpc, "reviewer", "task2", 1, child))


@pytest.mark.parametrize(
    "scenario",
    ["success", "not_owned", "unavailable", "core_replaced", "invalid_before", "invalid_after"],
)
def test_cleanup_with_real_adapter_tracks_definite_rejection(tmp_path, scenario):
    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32,
        {"socket_path": "/tmp/core.sock", "dev": 1, "ino": 2},
        "parent",
        "1",
        "/work",
        "branch",
        {"core_id": "core", "generation": 1},
    )
    state = CoreRunState.create(tmp_path, binding)
    attempt = state.reserve("scout", "task", 1)
    labels = {**state.labels(attempt), "herdr.run": binding.run_id, "herdr.attempt": "1"}
    parent = CoreTerminalIdentity(
        "parent", 1, None, (), "/work", "shell", "live", CoreTerminalLabels(())
    )
    child = CoreTerminalIdentity(
        "child",
        2,
        "parent",
        (),
        "/work",
        "worker",
        "live",
        CoreTerminalLabels(tuple(sorted(labels.items()))),
    )
    hello = {
        "generation": 1,
        "version": "1",
        "core": {"id": "core", "name": "local"},
        "framed": False,
        "methods": sorted(REQUIRED_METHODS),
        "features": [],
    }
    payload = {
        "address": "child",
        "created_ms": 2,
        "parent": "parent",
        "argv": [],
        "cwd": "/work",
        "state": "live",
        "labels": labels,
        "identity": "worker",
        "name": "worker",
    }
    calls = []

    class Connection:
        async def call(self, method, params):
            calls.append(method)
            if method == "hello":
                return {**hello, "generation": 2} if scenario == "core_replaced" else hello
            if method == "terminal.get":
                if scenario == "not_owned":
                    return {**payload, "parent": "other"}
                bad = {"invalid_before": 1, "invalid_after": 2}.get(scenario)
                if calls.count("terminal.get") == bad:
                    return {**payload, "created_ms": "2"}
                return {**payload, "state": "finished" if "terminal.kill" in calls else "live"}
            return {}

    async def connect(endpoint):
        if scenario == "unavailable":
            raise OSError("socket unavailable")
        return Connection()

    class Adapter(CoreErgoAdapter):
        async def get_terminal(self, rpc, address):
            return parent if address == "parent" else child

        async def list_terminals(self, rpc):
            return [child]

    transport = Adapter(
        CoreEndpoint("/tmp/core.sock", 1, 2), connect, trusted_executables={"pi": "/bin/true"}
    )
    rpc = pin_rpc(hello)
    asyncio.run(state.record_launch(transport, rpc, "scout", "task", 1, child))
    state.acknowledge_report("scout", "task", 1, "digest")
    if scenario == "invalid_after":
        with pytest.raises(CoreTransportError) as error:
            asyncio.run(state.cleanup_owned(transport, rpc))
        assert error.value.code == "kill_unverified"
        assert state.attempts()[0].state == "cleanup_pending"
        assert asyncio.run(state.cleanup_owned(transport, rpc)) == []
        assert calls.count("terminal.kill") == 1
    elif scenario != "success":
        with pytest.raises(CoreTransportError) as error:
            asyncio.run(state.cleanup_owned(transport, rpc))
        expected = "invalid_terminal" if scenario == "invalid_before" else scenario
        assert error.value.code == expected
        assert state.attempts()[0].state == "reported"
        assert "terminal.kill" not in calls
    else:
        assert asyncio.run(state.cleanup_owned(transport, rpc)) == ["child"]
        assert state.attempts()[0].state == "cleaned"
        assert calls.count("terminal.kill") == 1


def test_uncertain_cleanup_never_kills_twice(tmp_path):
    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32,
        {"socket_path": "/tmp/core.sock", "dev": 1, "ino": 2},
        "parent",
        "1",
        "/work",
        "branch",
        {"core_id": "core", "generation": 1},
    )
    state = CoreRunState.create(tmp_path, binding)
    attempt = state.reserve("scout", "task", 1)
    parent = CoreTerminalIdentity(
        "parent", 1, None, (), "/work", "shell", "live", CoreTerminalLabels(())
    )
    child = CoreTerminalIdentity(
        "child",
        2,
        "parent",
        (),
        "/work",
        "worker",
        "live",
        CoreTerminalLabels(tuple(sorted(state.labels(attempt).items()))),
    )

    class Transport:
        _endpoint = SimpleNamespace(socket_path="/tmp/core.sock", dev=1, ino=2)
        kills = 0

        async def get_terminal(self, rpc, address):
            return parent if address == "parent" else child

        async def list_terminals(self, rpc):
            return [child]

        async def kill_owned(self, rpc, identity, **kwargs):
            self.kills += 1
            raise RuntimeError("kill outcome unknown")

    transport = Transport()
    rpc = SimpleNamespace(core_id="core", generation=1)
    asyncio.run(state.reconcile(transport, rpc, "scout", "task", 1))
    state.acknowledge_report("scout", "task", 1, "digest")
    with pytest.raises(RuntimeError):
        asyncio.run(state.cleanup_owned(transport, rpc))
    state.acknowledge_report("scout", "task", 1, "digest")
    assert asyncio.run(state.cleanup_owned(transport, rpc)) == []
    assert transport.kills == 1


def test_ambiguous_launch_is_durable_and_cannot_be_retried(tmp_path):
    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32, {"socket_path": "/tmp/core.sock"}, "parent", "1", "/work", "branch"
    )
    state = CoreRunState.create(tmp_path, binding)
    state.reserve("scout", "task", 1)
    state.mark_ambiguous("scout", "task", 1)
    reopened = CoreRunState.open(tmp_path, binding)
    assert reopened.attempts()[0].state == "ambiguous"
    with pytest.raises(ValueError, match="unresolved"):
        reopened.reserve("scout", "task", 2)


def test_core_watcher_signals_readiness_and_stops_by_sentinel(tmp_path):
    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32,
        {"socket_path": "/tmp/core.sock", "dev": 1, "ino": 2},
        "parent",
        "1",
        "/work",
        "branch",
        {"core_id": "core", "generation": 1},
    )
    state = CoreRunState.create(tmp_path, binding)
    parent = CoreTerminalIdentity(
        "parent", 1, None, (), "/work", "shell", "live", CoreTerminalLabels(())
    )

    class Transport:
        _endpoint = SimpleNamespace(socket_path="/tmp/core.sock", dev=1, ino=2)

        async def get_terminal(self, rpc, address):
            return parent

    async def exercise():
        ready = asyncio.Event()
        watcher = asyncio.create_task(
            run_core_watcher(
                state,
                Transport(),
                SimpleNamespace(core_id="core", generation=1),
                ready=ready,
                interval_seconds=0.01,
            )
        )
        await asyncio.wait_for(ready.wait(), 1)
        assert state.watcher_ready()
        with pytest.raises(ValueError, match="running"):
            with state.watcher_owner():
                pass
        state.request_watcher_stop()
        await asyncio.wait_for(watcher, 1)
        assert not state.watcher_ready()
        with state.watcher_owner():
            pass

    asyncio.run(exercise())


def test_watcher_never_replays_uncertain_notification(tmp_path):
    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32,
        {"socket_path": "/tmp/core.sock", "dev": 1, "ino": 2},
        "parent",
        "1",
        "/work",
        "branch",
        {"core_id": "core", "generation": 1},
    )
    state = CoreRunState.create(tmp_path, binding)
    attempt = state.reserve("scout", "task", 1)
    labels = CoreTerminalLabels(tuple(sorted(state.labels(attempt).items())))
    parent = CoreTerminalIdentity(
        "parent", 1, None, (), "/work", "shell", "live", CoreTerminalLabels(())
    )
    child = CoreTerminalIdentity("child", 2, "parent", (), "/work", "worker", "finished", labels)

    class Transport:
        _endpoint = SimpleNamespace(socket_path="/tmp/core.sock", dev=1, ino=2)
        sends = 0

        async def get_terminal(self, rpc, address):
            return parent if address == "parent" else child

        async def list_terminals(self, rpc):
            return [child]

        async def send(self, rpc, identity, text):
            self.sends += 1
            raise RuntimeError("send outcome unknown")

    transport = Transport()
    rpc = SimpleNamespace(core_id="core", generation=1)
    assert asyncio.run(state.reconcile(transport, rpc, "scout", "task", 1)) == child

    async def watch_once():
        stop = asyncio.Event()
        ready = asyncio.Event()
        watcher = asyncio.create_task(
            run_core_watcher(state, transport, rpc, ready=ready, stop=stop, interval_seconds=0.01)
        )
        await asyncio.wait_for(ready.wait(), 1)
        await asyncio.sleep(0.03)
        stop.set()
        await watcher

    asyncio.run(watch_once())
    asyncio.run(watch_once())
    assert transport.sends == 1


def test_competing_reservations_create_only_one_attempt(tmp_path):
    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32, {"socket_path": "/tmp/core.sock"}, "parent", "gen", "/work", "branch"
    )
    state = CoreRunState.create(tmp_path, binding)

    def reserve():
        try:
            return state.reserve("scout", "task", 1)
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: reserve(), range(2)))
    assert sum(result is not None for result in results) == 1
    assert len(state.attempts()) == 1


def test_unresolved_attempt_blocks_retry_until_explicit_abandonment(tmp_path):
    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32, {"socket_path": "/tmp/core.sock"}, "parent", "gen", "/work", "branch"
    )
    state = CoreRunState.create(tmp_path, binding)
    state.reserve("scout", "task", 1)
    with pytest.raises(ValueError, match="unresolved"):
        state.reserve("scout", "task", 2)
    state.abandon("scout", "task", 1)
    assert CoreRunState.open(tmp_path, binding).reserve("scout", "task", 2).attempt == 2


def test_directory_swap_cannot_redirect_receipt_write(tmp_path, monkeypatch):
    run = tmp_path / "run"
    other = tmp_path / "other"
    run.mkdir(mode=0o700)
    other.mkdir(mode=0o700)
    binding = CoreRunBinding(
        "a" * 32, {"socket_path": "/tmp/core.sock"}, "parent", "gen", "/work", "branch"
    )
    state = CoreRunState.create(run, binding)
    receipt = (run / "core-run.json").read_text()
    (other / "core-run.json").write_text(receipt)
    (other / "core-run.json").chmod(0o600)
    real_open = os.open
    swapped = False

    def swap_at_lock(path, flags, *args, **kwargs):
        nonlocal swapped
        if not swapped and os.path.basename(path) == "core-run.lock":
            swapped = True
            run.rename(tmp_path / "original")
            run.symlink_to(other, target_is_directory=True)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_at_lock)
    try:
        state.reserve("scout", "task", 1)
    except (OSError, ValueError):
        pass
    assert swapped
    assert (other / "core-run.json").read_text() == receipt


def test_coordinator_must_match_pinned_core_parent(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32, {"socket_path": "/tmp/core.sock"}, "parent", "1", "/work", "branch"
    )
    CoreRunState.create(tmp_path, binding)
    monkeypatch.setenv("HC_TERMINAL_ID", "other")
    with pytest.raises(ValueError):
        CoreRunState.load_for_coordinator(tmp_path)
    monkeypatch.setenv("HC_TERMINAL_ID", "parent")
    assert CoreRunState.load_for_coordinator(tmp_path).binding == binding


def test_binding_mismatch_and_symlink_are_rejected(tmp_path):
    tmp_path.chmod(0o700)
    binding = CoreRunBinding(
        "a" * 32, {"socket_path": "/tmp/core.sock"}, "parent", "gen", "/work", "branch"
    )
    CoreRunState.create(tmp_path, binding)
    other = CoreRunBinding(
        "a" * 32, {"socket_path": "/tmp/other.sock"}, "parent", "gen", "/work", "branch"
    )
    with pytest.raises(ValueError, match="binding"):
        CoreRunState.open(tmp_path, other)
    link = tmp_path.parent / (tmp_path.name + "-link")
    link.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        CoreRunState.open(link, binding)
