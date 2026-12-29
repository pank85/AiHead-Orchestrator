import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from herdr_master.pipeline.core_run_state import CoreRunBinding, CoreRunState
from herdr_master.pipeline.ergo_core_transport import CoreTerminalLabels, CoreTransportError


def _state(tmp_path):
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
    return CoreRunState.create(tmp_path, binding, lifecycle={"schema": 1})


def _write_row(state, row):
    path = state.directory / "core-run.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["attempts"] = [row]
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    path.chmod(0o600)


def _row(state=None, *, state_name="prompt_accepted", address="child", cleanup=None):
    return {
        "schema_version": 1,
        "role": "scout",
        "task_id": "task",
        "attempt": 1,
        "launch_token": "t" * 64,
        "approved_digest": None,
        "address": address,
        "generation": "2" if address else None,
        "state": state_name,
        "report_digest": "d" * 64 if state_name == "reported" else None,
        "correlation_nonce": "n" * 32,
        "receipt": {
            "provenance": "qualified",
            "report_digest": "d" * 64,
        } if state_name == "reported" else None,
        "cleanup": cleanup,
    }


def _transport(
    state, *, child_state="live", child_generation=2, child_parent="parent",
    child_labels=None, error=None, kill_result=True,
):
    label_map = dict(state._labels_for_row(_row(state))) if child_labels is None else dict(child_labels)
    labels = CoreTerminalLabels(tuple(sorted(label_map.items())))
    parent = SimpleNamespace(state="live", created_ms=1)
    child = SimpleNamespace(
        address="child",
        state=child_state,
        created_ms=child_generation,
        parent=child_parent,
        labels=labels,
    )

    class Transport:
        calls = []

        async def get_terminal(self, rpc, address):
            self.calls.append(("get", address))
            return parent if address == "parent" else child

        async def kill_owned(self, rpc, identity, *, parent, labels):
            self.calls.append(("kill", identity.address))
            if error:
                raise error
            return identity if kill_result else None

    return Transport()


def test_cleanup_reserve_race_is_serialized(tmp_path):
    state = _state(tmp_path)

    def reserve():
        try:
            state.reserve("scout", "task", 1)
            return "reserved"
        except ValueError:
            return "refused"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _i: reserve(), range(2)))
    assert sorted(outcomes) == ["refused", "reserved"]
    assert len(state.attempts()) == 1


def test_cleanup_child_refuses_when_attempt_was_reassigned_or_not_eligible(tmp_path):
    state = _state(tmp_path)
    legacy = {**_row(state, state_name="reported"), "schema_version": 0, "report_digest": None}
    cases = [
        (legacy, "not cleanup-eligible"),
        ({**_row(state, state_name="reported"), "receipt": {"provenance": "unavailable"}},
         "not cleanup-eligible"),
        (_row(state), "not cleanup-eligible"),
        ({**_row(state), "schema_version": 2}, "unsupported lifecycle schema 2"),
    ]
    for row, message in cases:
        _write_row(state, row)
        before = (tmp_path / "core-run.json").read_bytes()
        with pytest.raises(ValueError, match=message):
            asyncio.run(state.cleanup_child(_transport(state), object(), "scout", "task", 1))
        assert (tmp_path / "core-run.json").read_bytes() == before

    row = _row(state)
    _write_row(state, row)
    data = json.loads((tmp_path / "core-run.json").read_text())
    data["attempts"].append({**row, "attempt": 2})
    (tmp_path / "core-run.json").write_text(json.dumps(data))
    (tmp_path / "core-run.json").chmod(0o600)
    with pytest.raises(ValueError, match="reassigned"):
        asyncio.run(state.cleanup_child(_transport(state), object(), "scout", "task", 1))


def test_record_disposition_should_close_marks_abandonment_without_completing(tmp_path):
    state = _state(tmp_path)
    _write_row(state, _row())
    closed = state.record_disposition(
        "scout", "task", 1, "should_close", responder="parent",
        responder_generation="1", reminder_id="rem-1", epoch=1, assignment="a1",
    )
    assert closed["state"] == "prompt_accepted"
    assert closed["report_digest"] is None
    assert closed["cleanup"]["eligible"] == "abandonment"
    assert len(state.cleanup_candidates()) == 1
    replay = state.record_disposition(
        "scout", "task", 1, "should_close", responder="parent",
        responder_generation="1", reminder_id="rem-1", epoch=1, assignment="a1",
    )
    assert replay["cleanup"] == closed["cleanup"]
    keep = state.record_disposition(
        "scout", "task", 1, "keep", responder="parent",
        responder_generation="1", reminder_id="rem-1", epoch=1, assignment="a1",
    )
    assert keep["cleanup"] is None

    reported = _row(state_name="reported")
    reported["cleanup"] = {
        "eligible": "report", "reserved_at": "then", "result": "pending",
        "from_state": "reported",
    }
    cleaned = {**reported, "state": "cleaned"}
    pending = _row()
    pending["state"] = "cleanup_pending"
    pending["cleanup"] = {
        "eligible": "abandonment", "reserved_at": "then", "result": None,
        "from_state": "prompt_accepted",
    }
    for row, message in (
        (cleaned, "attempt was already cleaned"),
        (reported, "attempt already completed; use cleanup"),
        (pending, "attempt has a pending cleanup reservation"),
    ):
        _write_row(state, row)
        before = (tmp_path / "core-run.json").read_bytes()
        with pytest.raises(ValueError, match=message):
            state.record_disposition(
                "scout", "task", 1, "should_close", responder="parent",
                responder_generation="1", reminder_id="r", epoch=1, assignment="a",
            )
        assert (tmp_path / "core-run.json").read_bytes() == before


def test_record_disposition_refuses_pending_cleanup_reservation_in_allowed_states(tmp_path):
    state = _state(tmp_path)
    for state_name, eligible in (("cleanup_pending", "report"), ("prompt_accepted", "abandonment"), ("ambiguous", "report")):
        row = _row(state_name=state_name)
        row["cleanup"] = {
            "eligible": eligible,
            "reserved_at": "then",
            "result": "ambiguous" if state_name == "ambiguous" else (None if state_name == "cleanup_pending" else "pending"),
            "from_state": "reported" if eligible == "report" else "prompt_accepted",
        }
        _write_row(state, row)
        before = (tmp_path / "core-run.json").read_bytes()
        with pytest.raises(ValueError, match="pending cleanup reservation"):
            state.record_disposition(
                "scout", "task", 1, "should_close", responder="parent",
                responder_generation="1", reminder_id="r", epoch=1, assignment="a",
            )
        assert (tmp_path / "core-run.json").read_bytes() == before
        with pytest.raises(ValueError, match="pending cleanup reservation"):
            state.reserve("scout", "task", 2)


@pytest.mark.parametrize("outcome", ["killed", "already_exited"])
def test_cleanup_child_abandonment_success_releases_reservation_and_allows_next_attempt(tmp_path, outcome):
    state = _state(tmp_path)
    row = _row()
    row["disposition"] = {"value": "should_close"}
    row["cleanup"] = {"eligible": "abandonment", "reserved_at": None, "result": None}
    _write_row(state, row)
    transport = _transport(state, kill_result=(outcome == "killed"))
    result = asyncio.run(state.cleanup_child(transport, object(), "scout", "task", 1))
    assert result["result"] == outcome
    assert result["state"] == "abandoned"
    next_attempt = state.reserve("scout", "task", 2)
    assert next_attempt.attempt == 2


def test_cleanup_child_definite_error_reverts_and_blocks_reserve(tmp_path):
    state = _state(tmp_path)
    row = _row()
    row["disposition"] = {"value": "should_close"}
    row["cleanup"] = {"eligible": "abandonment", "reserved_at": None, "result": None}
    _write_row(state, row)
    transport = _transport(state, error=CoreTransportError("not_owned", "terminal is not owned"))
    with pytest.raises(CoreTransportError):
        asyncio.run(state.cleanup_child(transport, object(), "scout", "task", 1))
    attempt = state.attempts()[0]
    assert attempt.state == "prompt_accepted"
    assert attempt.cleanup["result"] == "pending"
    with pytest.raises(ValueError, match="pending cleanup reservation"):
        state.reserve("scout", "task", 2)


def test_cleanup_child_report_path_reverts_to_reported_on_definite_error_and_blocks_reserve(tmp_path):
    state = _state(tmp_path)
    row = _row(state_name="reported")
    _write_row(state, row)
    transport = _transport(
        state, error=CoreTransportError("not_owned", "terminal is not owned")
    )
    with pytest.raises(CoreTransportError):
        asyncio.run(state.cleanup_child(transport, object(), "scout", "task", 1))
    attempt = state.attempts()[0]
    assert attempt.state == "reported"
    assert attempt.report_digest == "d" * 64
    assert attempt.cleanup["result"] == "pending"
    with pytest.raises(ValueError, match="pending cleanup reservation"):
        state.reserve("scout", "task", 2)


def test_cleanup_child_replaced_or_spawn_pending_refuses_without_kill_or_reservation(tmp_path):
    state = _state(tmp_path)
    row = _row(state_name="reported")
    _write_row(state, row)
    replaced_transport = _transport(state, child_generation=3)
    result = asyncio.run(state.cleanup_child(replaced_transport, object(), "scout", "task", 1))
    assert result["result"] == "replaced"
    assert result["state"] == "reported"
    assert not any(call[0] == "kill" for call in replaced_transport.calls)
    assert state.attempts()[0].cleanup["reserved_at"] is None

    finished_transport = _transport(state, child_state="finished")
    finished = asyncio.run(
        state.cleanup_child(finished_transport, object(), "scout", "task", 1)
    )
    assert finished["result"] == "already_exited"
    assert finished["state"] == "cleaned"
    assert not any(call[0] == "kill" for call in finished_transport.calls)

    row = _row(state_name="reported")
    _write_row(state, row)
    mismatched_finished_transport = _transport(
        state, child_state="finished", child_generation=3
    )
    mismatched_finished = asyncio.run(
        state.cleanup_child(
            mismatched_finished_transport, object(), "scout", "task", 1
        )
    )
    assert mismatched_finished["result"] == "replaced"
    assert mismatched_finished["state"] == "reported"
    assert state.attempts()[0].cleanup["reserved_at"] is None
    assert not any(call[0] == "kill" for call in mismatched_finished_transport.calls)

    for child_parent, child_labels in (
        ("other-parent", None),
        (
            "parent",
            {
                key: value for key, value in state._labels_for_row(_row(state_name="reported")).items()
                if key != "ergo.token"
            },
        ),
    ):
        row = _row(state_name="reported")
        _write_row(state, row)
        mismatched_identity_transport = _transport(
            state, child_state="finished", child_parent=child_parent,
            child_labels=child_labels,
        )
        replaced = asyncio.run(
            state.cleanup_child(
                mismatched_identity_transport, object(), "scout", "task", 1
            )
        )
        assert replaced["result"] == "replaced"
        assert replaced["state"] == "reported"
        assert state.attempts()[0].cleanup["reserved_at"] is None
        assert not any(call[0] == "kill" for call in mismatched_identity_transport.calls)

    row = _row(state_name="prompt_accepted")
    row["disposition"] = {"value": "should_close"}
    row["cleanup"] = {"eligible": "abandonment", "reserved_at": None, "result": None}
    _write_row(state, row)
    pending_transport = _transport(state, child_state="spawn_pending")
    before_pending = (tmp_path / "core-run.json").read_bytes()
    with pytest.raises(ValueError, match="not live or finished"):
        asyncio.run(state.cleanup_child(pending_transport, object(), "scout", "task", 1))
    assert not any(call[0] == "kill" for call in pending_transport.calls)
    assert (tmp_path / "core-run.json").read_bytes() == before_pending


def test_cleanup_child_continues_stale_pending_reservation_without_replacing_origin(tmp_path):
    state = _state(tmp_path)
    row = _row(state_name="reported")
    row["state"] = "cleanup_pending"
    row["cleanup"] = {
        "eligible": "report", "reserved_at": "before-crash", "result": None,
        "from_state": "reported",
    }
    _write_row(state, row)
    transport = _transport(state)
    result = asyncio.run(state.cleanup_child(transport, object(), "scout", "task", 1))
    attempt = state.attempts()[0]
    assert result["result"] == "killed"
    assert attempt.state == "cleaned"
    assert attempt.cleanup["from_state"] == "reported"
    assert attempt.cleanup["reserved_at"] == "before-crash"
    assert sum(call[0] == "kill" for call in transport.calls) == 1


def test_cleanup_child_continuation_releases_mismatched_labels_without_kill(tmp_path):
    state = _state(tmp_path)
    row = _row(state_name="reported")
    row["state"] = "cleanup_pending"
    row["cleanup"] = {
        "eligible": "report", "reserved_at": "before-crash", "result": None,
        "from_state": "reported",
    }
    labels = state._labels_for_row(row)
    labels.pop("ergo.token")
    _write_row(state, row)
    transport = _transport(
        state, child_state="finished", child_labels=labels
    )
    result = asyncio.run(state.cleanup_child(transport, object(), "scout", "task", 1))
    attempt = state.attempts()[0]
    assert result["result"] == "replaced"
    assert attempt.state == "reported"
    assert attempt.cleanup["result"] == "replaced"
    assert attempt.cleanup["reserved_at"] is None
    assert not any(call[0] == "kill" for call in transport.calls)
    assert state.reserve("scout", "task", 2).attempt == 2


def test_cleanup_child_unlaunched_abandonment_retires_without_transport(tmp_path):
    state = _state(tmp_path)
    row = _row(address=None)
    row["disposition"] = {"value": "should_close"}
    row["cleanup"] = {"eligible": "abandonment", "reserved_at": None, "result": None}
    _write_row(state, row)

    class NeverCalled:
        async def get_terminal(self, *_args):
            raise AssertionError("unlaunched attempt must not contact Core")

    result = asyncio.run(state.cleanup_child(NeverCalled(), object(), "scout", "task", 1))
    assert result == {
        "role": "scout", "task_id": "task", "attempt": 1,
        "eligible": "abandonment", "result": "already_exited", "state": "abandoned",
    }


def test_cleanup_owned_sweep_never_kills_abandonment_rows(tmp_path):
    from contextlib import nullcontext

    state = _state(tmp_path)
    report = _row(state_name="reported")
    abandonment = _row(state_name="prompt_accepted")
    abandonment["attempt"] = 2
    abandonment["launch_token"] = "u" * 64
    abandonment["disposition"] = {"value": "should_close"}
    abandonment["cleanup"] = {
        "eligible": "abandonment", "reserved_at": None, "result": None,
    }
    _write_row(state, report)
    data = json.loads((tmp_path / "core-run.json").read_text())
    data["attempts"].append(abandonment)
    (tmp_path / "core-run.json").write_text(json.dumps(data))
    (tmp_path / "core-run.json").chmod(0o600)

    report_labels = state._labels_for_row(report)
    parent = SimpleNamespace(state="live", created_ms=1)
    child = SimpleNamespace(
        address="child",
        state="live", created_ms=2, parent="parent",
        labels=CoreTerminalLabels(tuple(sorted(report_labels.items()))),
    )

    class SweepTransport:
        calls = []

        async def get_terminal(self, _rpc, address):
            return parent if address == "parent" else child

        async def kill_owned(self, _rpc, identity, *, parent, labels):
            self.calls.append(identity.address)
            return identity

    transport = SweepTransport()
    state._check_transport = lambda *_a: None
    state.request_watcher_stop = lambda: None
    state.watcher_owner = lambda: nullcontext()
    cleaned = asyncio.run(state.cleanup_owned(transport, object()))
    assert cleaned == ["child"]
    assert transport.calls == ["child"]
    assert state.attempts()[1].state == "prompt_accepted"


def test_record_disposition_overwrites_replaced_abandonment_result(tmp_path):
    state = _state(tmp_path)
    row = _row()
    row["cleanup"] = {
        "eligible": "abandonment", "reserved_at": None,
        "result": "replaced", "from_state": "prompt_accepted",
    }
    _write_row(state, row)
    updated = state.record_disposition(
        "scout", "task", 1, "should_close", responder="parent",
        responder_generation="1", reminder_id="rem-2", epoch=2, assignment="a2",
    )
    assert updated["cleanup"] == {
        "eligible": "abandonment", "reserved_at": None, "result": None,
        "from_state": None,
    }


def test_reserve_allowed_after_cleanup_result_replaced(tmp_path):
    state = _state(tmp_path)
    row = _row(state_name="reported")
    row["cleanup"] = {"eligible": "report", "reserved_at": None, "result": "replaced"}
    _write_row(state, row)
    assert state.reserve("scout", "task", 2).attempt == 2
