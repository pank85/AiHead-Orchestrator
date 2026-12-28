"""Lifecycle reminder ledger: dedup, invalidation, answers, ownership, hosts."""
from __future__ import annotations

import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from herdr_master.cockpit import reminders
from herdr_master.cockpit.reminders import (
    ReminderConflict,
    ReminderError,
    ReminderHostUnsupported,
    ReminderStore,
    ReminderStoreError,
    build_idle_reminder_observation,
    build_task_finished_observation,
    idle_observation,
    idle_transition_eligible,
    reminder_id,
    sync_reminders,
)

T0 = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
RECIPIENT = {"address": "t2j8", "generation": 1798402674233}


def _obs(**overrides):
    base = {
        "scope": "run_abc",
        "kind": "reconcile_child",
        "subject": "squad-1/coder-1",
        "recipient": RECIPIENT,
        "condition_revision": "report-digest-1",
        "eligible": True,
        "observations": {"child": "abc", "parent": "def"},
    }
    base.update(overrides)
    return base


def test_absent_ledger_is_empty_and_requires_no_write(tmp_path: Path):
    store = ReminderStore(tmp_path)
    assert store.list() == []
    assert store.load() == {
        "schema_version": 1,
        "revision": 0,
        "records": [],
    }
    assert not (tmp_path / ".orchestration" / "cockpit_reminders.json").exists()


def test_corrupt_and_future_ledgers_fail_closed_without_overwrite(tmp_path: Path):
    directory = tmp_path / ".orchestration"
    directory.mkdir()
    path = directory / "cockpit_reminders.json"
    path.write_text("{broken", encoding="utf-8")
    store = ReminderStore(tmp_path)
    with pytest.raises(ReminderStoreError, match="corrupt"):
        store.list()
    with pytest.raises(ReminderStoreError, match="corrupt"):
        store.sync([_obs()], now=T0)
    assert path.read_text(encoding="utf-8") == "{broken"

    path.write_text(
        json.dumps({"schema_version": 99, "revision": 1, "records": []}),
        encoding="utf-8",
    )
    with pytest.raises(ReminderStoreError, match="newer"):
        store.list()
    with pytest.raises(ReminderStoreError, match="newer"):
        store.sync([_obs()], now=T0)


def test_qualified_host_normalizes_uppercase_hostname(monkeypatch, tmp_path: Path):
    from herdr_master.cockpit import reminder_host

    monkeypatch.setattr(reminder_host.platform, "node", lambda: "WORKSTATION-A")
    capability = reminder_host.qualify(tmp_path)
    assert capability.qualified
    assert capability.result.scope[0] == "workstation-a"


def test_unqualified_host_is_read_only_fail_closed(tmp_path: Path):
    store = ReminderStore(tmp_path, host_qualified=False)
    with pytest.raises(ReminderHostUnsupported):
        store.sync([_obs()], now=T0)
    assert not (tmp_path / ".orchestration" / "cockpit_reminders.json").exists()


def test_unchanged_poll_deduplicates_and_tracks_delivery(tmp_path: Path):
    store = ReminderStore(tmp_path)
    first = store.sync([_obs()], now=T0)
    assert len(first) == 1
    row = first[0]
    assert row["state"] == "active"
    assert row["epoch"] == 1
    assert row["id"] == reminder_id(row["slot"], 1)

    second = store.sync([_obs()], now=T0 + timedelta(minutes=1))
    assert second == first
    assert len(second) == 1

    delivered = store.record_delivery(row["id"], 1, ok=False, error="offline", now=T0)
    assert delivered["state"] == "active"
    assert delivered["delivery"]["attempts"] == 1
    assert delivered["delivery"]["last_error"] == "offline"
    # A transport failure never duplicates the reminder.
    again = store.sync([_obs()], now=T0 + timedelta(minutes=2))
    assert len(again) == 1
    assert again[0]["id"] == row["id"]


def test_meaningful_revision_invalidates_and_a_b_a_opens_new_epoch(tmp_path: Path):
    store = ReminderStore(tmp_path)
    rows = store.sync([_obs(condition_revision="A")], now=T0)
    assert len(rows) == 1
    rows = store.sync([_obs(condition_revision="B")], now=T0)
    assert len(rows) == 2
    assert rows[0]["epoch"] == 1 and rows[0]["state"] == "superseded"
    assert rows[1]["epoch"] == 2 and rows[1]["state"] == "active"
    rows = store.sync([_obs(condition_revision="A")], now=T0)
    assert len(rows) == 3
    assert [r["state"] for r in rows] == ["superseded", "superseded", "active"]
    assert [r["epoch"] for r in rows] == [1, 2, 3]
    assert [r["condition_revision"] for r in rows] == ["A", "B", "A"]
    assert len({r["id"] for r in rows}) == 3


def test_answers_persist_and_unchanged_condition_stays_suppressed(tmp_path: Path):
    store = ReminderStore(tmp_path)
    row = store.sync(
        [_obs(kind="awaiting_user", condition_revision="question-1")], now=T0
    )[0]
    answered = store.answer(
        row["id"], row["epoch"], responder="t2j8", text="use option B", now=T0
    )
    assert answered["state"] == "answered"
    assert answered["answer"] == {
        "responder": "t2j8",
        "text": "use option B",
        "at": T0.isoformat(),
    }
    # Idempotent retry of the exact answer.
    retried = store.answer(
        row["id"], row["epoch"], responder="t2j8", text="use option B", now=T0
    )
    assert retried["state"] == "answered"
    # Conflicting overwrite is rejected.
    with pytest.raises(ReminderConflict, match="already has"):
        store.answer(row["id"], row["epoch"], responder="t2j8", text="other", now=T0)
    # Same logical condition polled again does not reopen a card.
    after = store.sync(
        [_obs(kind="awaiting_user", condition_revision="question-1")],
        now=T0 + timedelta(minutes=10),
    )
    assert len(after) == 1
    assert after[0]["id"] == row["id"]
    assert after[0]["state"] == "answered"
    assert after[0]["answer"]["text"] == "use option B"
    # Meaningful change opens a fresh active epoch while preserving history.
    changed = store.sync(
        [_obs(kind="awaiting_user", condition_revision="question-2")], now=T0
    )
    assert len(changed) == 2
    new_row = max(changed, key=lambda r: r["epoch"])
    assert new_row["epoch"] == 2 and new_row["state"] == "active"
    assert changed[0]["state"] == "answered"


def test_concurrent_answer_and_sync_preserve_one_locked_answered_epoch(tmp_path: Path):
    store = ReminderStore(tmp_path)
    row = store.sync([_obs(kind="awaiting_user", condition_revision="question-1")], now=T0)[0]

    def answer():
        return store.answer(row["id"], row["epoch"], responder="t2j8", text="keep", now=T0)

    def sync():
        return store.sync(
            [_obs(kind="awaiting_user", condition_revision="question-1")],
            now=T0 + timedelta(seconds=1),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        left = pool.submit(answer)
        right = pool.submit(sync)
        left.result()
        right.result()
    records = store.list()
    assert len(records) == 1
    assert records[0]["id"] == row["id"]
    assert records[0]["epoch"] == row["epoch"]
    assert records[0]["state"] == "answered"
    assert records[0]["answer"]["text"] == "keep"


def test_dismissal_is_suppressed_until_meaningful_change(tmp_path: Path):
    store = ReminderStore(tmp_path)
    row = store.sync([_obs()], now=T0)[0]
    dismissed = store.dismiss(row["id"], row["epoch"], actor="t2j8", now=T0)
    assert dismissed["state"] == "dismissed"
    assert store.sync([_obs()], now=T0 + timedelta(minutes=5))[0]["state"] == "dismissed"
    with pytest.raises(ReminderConflict):
        store.answer(row["id"], row["epoch"], responder="t2j8", text="late", now=T0)
    changed = store.sync([_obs(condition_revision="new")], now=T0)
    assert max(changed, key=lambda r: r["epoch"])["state"] == "active"


def test_unknown_or_unowned_observation_never_creates_and_supersedes_active(tmp_path: Path):
    store = ReminderStore(tmp_path)
    row = store.sync([_obs()], now=T0)[0]
    assert store.sync([_obs(eligible=False)], now=T0) == [
        {**row, "state": "superseded", "updated_at": T0.isoformat(), "superseded_at": T0.isoformat(),
         "superseded_reason": "source_no_longer_eligible"}
    ]
    unknown_slot = _obs(subject="unowned-session", eligible=False)
    rows = store.sync([unknown_slot], now=T0)
    assert len(rows) == 1
    assert rows[0]["state"] == "superseded"


def test_task_finished_requires_verified_completion_and_lists_owned_children(tmp_path: Path):
    store = ReminderStore(tmp_path)
    unverified = build_task_finished_observation(
        scope="run_abc",
        run_id="run_abc",
        recipient=RECIPIENT,
        completion_digest="digest",
        owned_children=["t1", "t2"],
        completion_verified=False,
    )
    assert store.sync([unverified], now=T0) == []
    verified = build_task_finished_observation(
        scope="run_abc",
        run_id="run_abc",
        recipient=RECIPIENT,
        completion_digest="digest",
        owned_children=["t2", "t1", "t1"],
        completion_verified=True,
    )
    rows = store.sync([verified], now=T0)
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "task_finished"
    assert row["observations"]["owned_children"] == ["t1", "t2"]
    assert row["observations"]["cleanup_remaining"] is True
    # Compact remains a manual suggestion, never an automatic destructive action.
    assert row["observations"]["compact_suggestion"] == "manual"


def test_idle_grace_requires_two_exact_owned_idle_observations():
    base = dict(
        scope="run_abc",
        subject="squad-1/coder-1",
        recipient=RECIPIENT,
        assignment="assign-1",
        child_address="c1",
        parent_address="p1",
        core_host="host-a",
        core_instance="core-1",
        child_generation=10,
        parent_generation=5,
        owned=True,
    )
    first = idle_observation(observed_at=T0, **base)
    too_soon = idle_observation(observed_at=T0 + timedelta(minutes=4), **base)
    later = idle_observation(observed_at=T0 + timedelta(minutes=5), **base)
    assert idle_transition_eligible(None, first) is False
    assert idle_transition_eligible(first, too_soon) is False
    assert idle_transition_eligible(first, later) is True
    assert idle_transition_eligible(first, idle_observation(
        observed_at=T0 + timedelta(minutes=5), **{**base, "status": "working"}
    )) is False
    assert idle_transition_eligible(first, idle_observation(
        observed_at=T0 + timedelta(minutes=5), **{**base, "status": "unknown"}
    )) is False
    assert idle_transition_eligible(first, idle_observation(
        observed_at=T0 + timedelta(minutes=5), **{**base, "completion_verified": True}
    )) is False
    assert idle_transition_eligible(first, idle_observation(
        observed_at=T0 + timedelta(minutes=5), **{**base, "owned": False}
    )) is False
    # Restart or reassignment resets the grace window.
    assert idle_transition_eligible(first, idle_observation(
        observed_at=T0 + timedelta(minutes=5), **{**base, "child_generation": 11}
    )) is False
    assert idle_transition_eligible(first, idle_observation(
        observed_at=T0 + timedelta(minutes=5), **{**base, "assignment": "assign-2"}
    )) is False
    assert idle_transition_eligible(first, idle_observation(
        observed_at=T0 + timedelta(minutes=5), **{**base, "parent_address": "p2"}
    )) is False


def test_idle_reminder_observation_only_actionable_after_grace(tmp_path: Path):
    base = dict(
        scope="run_abc",
        subject="squad-1/coder-1",
        recipient=RECIPIENT,
        assignment="assign-1",
        child_address="c1",
        parent_address="p1",
        core_host="host-a",
        core_instance="core-1",
        child_generation=10,
        parent_generation=5,
    )
    previous = idle_observation(observed_at=T0, **base)
    first = build_idle_reminder_observation(observed_at=T0, previous=previous, **base)
    assert first["eligible"] is False  # zero-second interval is not enough
    too_soon = build_idle_reminder_observation(
        observed_at=T0 + timedelta(minutes=1), previous=previous, **base
    )
    assert too_soon["eligible"] is False
    later = build_idle_reminder_observation(
        observed_at=T0 + timedelta(minutes=5), previous=previous, **base
    )
    assert later["eligible"] is True
    store = ReminderStore(tmp_path)
    assert store.sync([too_soon], now=T0) == []
    rows = store.sync([later], now=T0)
    assert len(rows) == 1
    assert rows[0]["kind"] == "idle_child_check"


def test_ledger_is_private_atomic_and_leaves_no_temp_files(tmp_path: Path):
    store = ReminderStore(tmp_path)
    store.sync([_obs()], now=T0)
    path = tmp_path / ".orchestration" / "cockpit_reminders.json"
    assert path.exists()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    leftovers = [
        p.name for p in path.parent.iterdir()
        if p.name.startswith(".cockpit_reminders.json.")
    ]
    assert leftovers == []
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["schema_version"] == 1
    assert data["revision"] == 1
    assert len(data["records"]) == 1


def test_module_level_helpers_and_errors(tmp_path: Path):
    with pytest.raises(ReminderError):
        sync_reminders(tmp_path, [_obs(condition_revision="")], now=T0)
    with pytest.raises(ReminderError):
        sync_reminders(tmp_path, [_obs(kind="not-a-kind")], now=T0)
    with pytest.raises(ReminderHostUnsupported):
        sync_reminders(tmp_path, [_obs()], now=T0, host_qualified=False)
    rows = sync_reminders(tmp_path, [_obs()], now=T0)
    assert len(rows) == 1
    assert reminders.list_reminders(tmp_path, recipient="t2j8", active_only=True)


def _idle_kwargs(**overrides):
    base = dict(
        scope="run_abc",
        subject="squad-1/coder-1",
        recipient={"address": "p1", "generation": 5},
        assignment="a1",
        child_address="c1",
        parent_address="p1",
        core_host="local",
        core_instance="core-1",
        child_generation=9,
        parent_generation=5,
    )
    base.update(overrides)
    return base


def _active_idle_store(tmp_path):
    store = ReminderStore(tmp_path)
    kw = _idle_kwargs()
    first = build_idle_reminder_observation(observed_at=T0, previous=None, **kw)
    later = build_idle_reminder_observation(
        observed_at=T0 + timedelta(minutes=5), previous=first["observations"]["current"], **kw
    )
    assert later["eligible"] is True
    store.sync([first], now=T0)
    rows = store.sync([later], now=T0 + timedelta(minutes=5))
    return store, rows[0], kw


def test_ineligible_reason_is_optional_but_must_be_known_when_given(tmp_path: Path):
    store = ReminderStore(tmp_path)
    store.sync([_obs()], now=T0)
    path = tmp_path / ".orchestration" / "cockpit_reminders.json"
    before = path.read_bytes()
    for bad in (
        _obs(eligible=False, reason="bogus"),
        _obs(eligible=True, reason="not_idle"),
        _obs(eligible=False, reason="not_idle", authoritative=False),
    ):
        with pytest.raises(ReminderError):
            store.sync([bad], now=T0)
        assert path.read_bytes() == before
    rows = store.sync([_obs(eligible=False)], now=T0)
    assert rows[0]["state"] == "superseded"
    assert rows[0]["superseded_reason"] == "source_no_longer_eligible"


def test_grace_pending_and_completion_unverified_are_no_ops_on_active_cards(tmp_path: Path):
    store, row, kw = _active_idle_store(tmp_path)
    path = tmp_path / ".orchestration" / "cockpit_reminders.json"
    before = path.read_bytes()
    grace = build_idle_reminder_observation(observed_at=T0 + timedelta(minutes=6), previous=None, **kw)
    assert grace["reason"] == "grace_pending"
    assert store.sync([grace], now=T0 + timedelta(minutes=6))[0]["state"] == "active"
    assert path.read_bytes() == before

    done = build_task_finished_observation(
        scope="run_abc", run_id="run_abc", recipient={"address": "p1", "generation": 5},
        completion_digest="d1", owned_children=["c1"], completion_verified=True,
    )
    store.sync([done], now=T0)
    before = path.read_bytes()
    unverified = build_task_finished_observation(
        scope="run_abc", run_id="run_abc", recipient={"address": "p1", "generation": 5},
        completion_digest="d1", owned_children=["c1"], completion_verified=False,
    )
    assert unverified["reason"] == "completion_unverified"
    store.sync([unverified], now=T0 + timedelta(minutes=1))
    assert path.read_bytes() == before


def test_build_idle_reminder_observation_reason_table():
    kw = _idle_kwargs()
    cur = idle_observation(observed_at=T0, **kw)
    cases = [
        ({"telemetry": "unavailable"}, False, False, "telemetry_unavailable"),
        ({"status": "unknown"}, False, True, "status_unknown"),
        ({"owned": False}, False, True, "unowned"),
        ({"completion_verified": True}, False, True, "completion_verified"),
        ({"previous": {**cur, "child_generation": 8}}, False, True, "replaced"),
        ({"previous": {**cur, "assignment": "old"}}, False, True, "identity_changed"),
        ({"status": "working"}, False, True, "not_idle"),
        ({"previous": None}, False, True, "grace_pending"),
    ]
    for extra, eligible, authoritative, reason in cases:
        obs = build_idle_reminder_observation(observed_at=T0, **{**kw, **extra})
        assert obs["eligible"] is eligible
        assert obs["authoritative"] is authoritative
        assert obs["reason"] == reason
    eligible = build_idle_reminder_observation(
        observed_at=T0 + timedelta(minutes=5), previous=cur, **kw
    )
    assert eligible["eligible"] is True and eligible["reason"] is None


def test_transient_telemetry_failure_is_a_no_op(tmp_path: Path):
    store, row, kw = _active_idle_store(tmp_path)
    before = (tmp_path / ".orchestration" / "cockpit_reminders.json").read_bytes()
    obs = build_idle_reminder_observation(
        observed_at=T0 + timedelta(minutes=6), telemetry="unavailable", **kw
    )
    assert obs["eligible"] is False and obs["authoritative"] is False
    assert store.sync([obs], now=T0 + timedelta(minutes=6))[0]["state"] == "active"
    assert (tmp_path / ".orchestration" / "cockpit_reminders.json").read_bytes() == before


def test_authoritative_unknown_status_retains_active_card_and_creates_nothing(tmp_path: Path):
    store, row, kw = _active_idle_store(tmp_path)
    before = (tmp_path / ".orchestration" / "cockpit_reminders.json").read_bytes()
    obs = build_idle_reminder_observation(
        observed_at=T0 + timedelta(minutes=6), status="unknown", **kw
    )
    assert obs["reason"] == "status_unknown"
    rows = store.sync([obs], now=T0 + timedelta(minutes=6))
    assert all(r["id"] == row["id"] for r in rows)
    assert (tmp_path / ".orchestration" / "cockpit_reminders.json").read_bytes() == before


def test_answer_context_must_match_recipient_identity(tmp_path: Path):
    store, row, kw = _active_idle_store(tmp_path)
    path = tmp_path / ".orchestration" / "cockpit_reminders.json"
    current = row["observations"]["current"]
    context = {
        "source_revision": row["condition_revision"],
        "assignment_epoch": current["assignment"],
        "responder_generation": str(current["parent_generation"]),
        "core_identity": current["core_instance"],
    }
    before = path.read_bytes()
    with pytest.raises(ReminderConflict):
        store.answer(row["id"], row["epoch"], responder="p2", text="ok", context=context)
    assert path.read_bytes() == before
    answered = store.answer(row["id"], row["epoch"], responder="p1", text="ok", context=context)
    assert answered["state"] == "answered"


def test_answer_with_stale_context_is_refused_without_write(tmp_path: Path):
    store, row, kw = _active_idle_store(tmp_path)
    path = tmp_path / ".orchestration" / "cockpit_reminders.json"
    current = row["observations"]["current"]
    context = {
        "source_revision": "stale",
        "assignment_epoch": current["assignment"],
        "responder_generation": str(current["parent_generation"]),
        "core_identity": current["core_instance"],
    }
    before = path.read_bytes()
    with pytest.raises(ReminderConflict):
        store.answer(row["id"], row["epoch"], responder="p1", text="ok", context=context)
    assert path.read_bytes() == before


def test_answer_without_observations_is_unfenceable(tmp_path: Path):
    store = ReminderStore(tmp_path)
    row = store.sync([_obs()], now=T0)[0]
    before = (tmp_path / ".orchestration" / "cockpit_reminders.json").read_bytes()
    with pytest.raises(ReminderConflict):
        store.answer(
            row["id"], row["epoch"], responder="t2j8", text="ok",
            context={"source_revision": row["condition_revision"], "assignment_epoch": "a",
                     "responder_generation": "1", "core_identity": "c"},
        )
    assert (tmp_path / ".orchestration" / "cockpit_reminders.json").read_bytes() == before
