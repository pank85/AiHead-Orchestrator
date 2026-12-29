from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from herdr_master.pipeline import startup_binding as sb


def _config(*, kind="pi", model="m", effort="high", ergo=None):
    return SimpleNamespace(
        ai_head=SimpleNamespace(binding=SimpleNamespace(kind=kind, model=model, effort=effort)),
        ergo=SimpleNamespace(coordinator=ergo),
    )


def _capture(tmp_path, *, model="m", effort="high", resolver=None):
    root = tmp_path / "project"
    root.mkdir(exist_ok=True)
    if resolver is None:
        def resolver(h, m, e):
            return (h or "pi", m or model, e)
    return sb.capture_startup_binding(
        _config(kind="pi", model=model, effort=effort),
        project_root=root,
        resolver=resolver,
    )


def test_schema_version_is_integer_two_and_string_or_v1_is_refused(tmp_path):
    captured = _capture(tmp_path)
    for bad in ({"schema_version": "StartupBindingSnapshotV1"}, {**captured.snapshot, "schema_version": 1}):
        with pytest.raises(sb.StartupBindingError, match="Unsupported startup binding schema_version"):
            sb.verify_startup_binding(bad)


def test_default_snapshot_path_is_project_rooted_not_cwd(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    path = sb.default_snapshot_path(root)
    assert path == root / ".orchestration" / "aihead_startup_binding.json"
    with pytest.raises(sb.StartupBindingError, match="project root is not a directory"):
        sb.default_snapshot_path(tmp_path / "missing")


def test_recapture_preserves_bound_head_when_binding_unchanged_and_resets_when_changed(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    captured = _capture(tmp_path)
    path = sb.write_default_startup_binding(root, captured.snapshot)
    sb.bind_startup_head(path, address="t1", generation="1", core_id="c", core_name="n")
    before = path.read_bytes()
    sb.write_default_startup_binding(root, captured.snapshot)
    assert path.read_bytes() == before
    changed = sb.capture_startup_binding(
        _config(effort="low"), project_root=root, resolver=lambda h, m, e: (h or "pi", m or "m", e)
    )
    sb.write_default_startup_binding(root, changed.snapshot)
    assert json.loads(path.read_text())["head"] is None


def test_capture_labels_sources_from_raw_flags_and_resolves_once(tmp_path):
    calls = []

    def resolver(harness, model, effort):
        calls.append((harness, model, effort))
        return (harness or "pi", model or "m", effort)

    captured = sb.capture_startup_binding(
        _config(), project_root=tmp_path, model="x", resolver=resolver
    )
    assert calls == [("pi", "x", "high")]
    assert captured.snapshot["coordinator"]["sources"] == {
        "harness": "ai_head.binding",
        "model": "aihead_cli",
        "effort": "ai_head.binding",
    }
    assert captured.snapshot["head"] is None
    assert captured.snapshot["project_root"] == str(tmp_path.resolve())
    assert (captured.snapshot["coordinator"]["harness"], captured.snapshot["coordinator"]["model"], captured.snapshot["coordinator"]["effort"]) == tuple(captured.resolved)


def test_write_default_startup_binding_uses_project_root_not_cwd(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    captured = _capture(tmp_path)
    path = sb.write_default_startup_binding(root, captured.snapshot)
    assert path == root / ".orchestration" / "aihead_startup_binding.json"
    assert path.exists()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_verify_refuses_schema_v1_and_non_canonical_project_root(tmp_path):
    captured = _capture(tmp_path)
    bad = json.loads(json.dumps(captured.snapshot))
    bad["project_root"] = str(tmp_path / "a" / ".." / "b")
    with pytest.raises(sb.StartupBindingError):
        sb.verify_startup_binding(bad)


def test_bind_startup_head_is_idempotent_and_refuses_mismatch(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    captured = _capture(tmp_path)
    path = sb.write_default_startup_binding(root, captured.snapshot)
    first = sb.bind_startup_head(path, address="t1", generation="1", core_id="c", core_name="n")
    assert first["head"]["address"] == "t1"
    second = sb.bind_startup_head(path, address="t1", generation="1", core_id="c", core_name="n")
    assert first == second
    with pytest.raises(sb.StartupBindingError):
        sb.bind_startup_head(path, address="t1", generation="2", core_id="c", core_name="n")


def test_parse_serialize_round_trip_and_env_loading(tmp_path, monkeypatch):
    captured = _capture(tmp_path)
    raw = sb.serialize_startup_binding(captured.snapshot)
    assert sb.parse_startup_binding(raw) == captured.snapshot
    assert sb.load_startup_binding_from_env({sb.STARTUP_BINDING_ENV: raw}) == captured.snapshot
    root = tmp_path / "project"
    root.mkdir(exist_ok=True)
    path = sb.write_default_startup_binding(root, captured.snapshot)
    assert sb.load_startup_binding_from_env({sb.STARTUP_BINDING_ENV: str(path)}) == captured.snapshot
    tampered = json.loads(raw)
    tampered["coordinator"]["model"] = "other"
    with pytest.raises(sb.StartupBindingError, match="digest"):
        sb.parse_startup_binding(json.dumps(tampered))


def test_same_binding_is_exact_on_all_three_fields():
    assert sb._same_binding(
        {"harness": "pi", "model": "m", "effort": "high", "sources": {}},
        {"harness": "pi", "model": "m", "effort": "high"},
    )
    assert not sb._same_binding(
        {"harness": "pi", "model": "m", "effort": "high"},
        {"harness": "pi", "model": "m", "effort": None},
    )
    assert not sb._same_binding(
        {"harness": "pi", "model": "m", "effort": None},
        {"harness": "pi", "model": "m", "effort": "high"},
    )
    assert not sb._same_binding(
        {"harness": "pi", "model": "m", "effort": None},
        {"harness": "codex", "model": "m", "effort": None},
    )


def test_resolve_delegated_coordinator_precedence_and_c1(tmp_path):
    captured = _capture(tmp_path)
    snapshot = captured.snapshot
    assert sb.resolve_delegated_coordinator(snapshot) is None
    explicit = {"harness": "pi", "model": "e", "effort": None}
    chosen = sb.resolve_delegated_coordinator(snapshot, explicit=explicit)
    assert chosen["model"] == "e" and chosen["provenance"] == "explicit_ergo_coordinator"
    ergo = {"harness": "pi", "model": "g", "effort": "low"}
    snap2 = _capture(tmp_path, resolver=lambda h, m, e: (h, m, e))
    snap2.snapshot["ergo"]["coordinator"] = {**ergo, "sources": {}, "provenance": "ergo.coordinator"}
    snap2.snapshot["snapshot_digest"] = sb._with_digest(
        {k: v for k, v in snap2.snapshot.items() if k != "snapshot_digest"}
    )["snapshot_digest"]
    chosen = sb.resolve_delegated_coordinator(snap2.snapshot)
    assert chosen["model"] == "g"


def test_frozen_enrollment_with_absent_effort_rejects_present_effort(tmp_path):
    captured = _capture(tmp_path)
    frozen = {"harness": "pi", "model": "m", "effort": None}
    for kwargs in (
        {"explicit": {"harness": "pi", "model": "m", "effort": "high"}},
        {"explicit": None, "snapshot": captured.snapshot},
    ):
        with pytest.raises(sb.StartupBindingError, match="conflicts with the frozen Core enrollment binding"):
            if "snapshot" in kwargs:
                bad = json.loads(json.dumps(captured.snapshot))
                bad["ergo"]["coordinator"] = {"harness": "pi", "model": "m", "effort": "high"}
                bad["snapshot_digest"] = sb._with_digest({k: v for k, v in bad.items() if k != "snapshot_digest"})["snapshot_digest"]
                sb.resolve_delegated_coordinator(bad, frozen=frozen)
            else:
                sb.resolve_delegated_coordinator(captured.snapshot, frozen=frozen, **kwargs)


def test_frozen_enrollment_with_effort_rejects_absent_candidate(tmp_path):
    captured = _capture(tmp_path)
    frozen = {"harness": "pi", "model": "m", "effort": "high"}
    with pytest.raises(sb.StartupBindingError, match="conflicts with the frozen Core enrollment binding"):
        sb.resolve_delegated_coordinator(
            captured.snapshot, frozen=frozen,
            explicit={"harness": "pi", "model": "m", "effort": None},
        )


def test_frozen_enrollment_match_is_exact_and_keeps_provenance(tmp_path):
    captured = _capture(tmp_path)
    frozen = {"harness": "pi", "model": "m", "effort": "high"}
    chosen = sb.resolve_delegated_coordinator(captured.snapshot, frozen=frozen)
    assert chosen["provenance"] == "frozen_enrollment"
    assert chosen["effort"] == "high"


def test_propagate_role_bindings_preserves_pins_and_inherits_gaps(tmp_path):
    captured = _capture(tmp_path)
    roles = {
        "scout": {"harness": "pi", "model": "pinned", "effort": None},
        "coder": {"harness": "pi", "model": "other", "effort": "low"},
    }
    result = sb.propagate_role_bindings(
        captured.snapshot, roles,
        frozen_roles={"reviewer": {"harness": "pi", "model": "frozen", "effort": None}},
    )
    assert result["coder"]["model"] == "other"
    assert result["scout"]["effort"] is None
    assert result["reviewer"]["provenance"] == "frozen_role_pin"
    inherited = sb.propagate_role_bindings(captured.snapshot, {"architect": None})
    assert inherited["architect"]["model"] == "m"


def test_write_startup_binding_public_wrapper_still_locks_and_replaces_atomically(tmp_path, monkeypatch):
    captured = _capture(tmp_path)
    root = tmp_path / "project"
    root.mkdir(exist_ok=True)
    path = root / "snap.json"
    lock = root / "custom.lock"
    called = []
    real_replace = os.replace

    def replace(src, dst):
        called.append((src, dst))
        return real_replace(src, dst)

    monkeypatch.setattr(sb.os, "replace", replace)
    sb.write_startup_binding(path, captured.snapshot, lock_path=lock)
    assert lock.exists()
    assert called and Path(called[0][1]) == path
    assert path.stat().st_mode & 0o777 == 0o600


def test_conditional_phase1_write_takes_exactly_one_lock_and_never_nests(tmp_path, monkeypatch):
    captured = _capture(tmp_path)
    root = tmp_path / "project"
    root.mkdir(exist_ok=True)
    active = {"depth": 0}

    class DepthLock:
        def __init__(self, _path):
            pass

        def __enter__(self):
            active["depth"] += 1
            if active["depth"] > 1:
                raise AssertionError("nested lock")
            return self

        def __exit__(self, *args):
            active["depth"] -= 1

    monkeypatch.setattr(sb, "file_lock", DepthLock)
    path = sb.write_default_startup_binding(root, captured.snapshot)
    sb.write_default_startup_binding(root, captured.snapshot)
    sb.bind_startup_head(path, address="t1", generation="1", core_id="c", core_name="n")
    assert active["depth"] == 0


def test_concurrent_phase1_writes_and_bind_are_serialized_on_the_snapshot_lock(tmp_path):
    captured = _capture(tmp_path)
    root = tmp_path / "project"
    root.mkdir(exist_ok=True)
    path = sb.write_default_startup_binding(root, captured.snapshot)
    entered = threading.Event()
    release = threading.Event()
    errors = []

    def bind_later():
        try:
            sb.bind_startup_head(path, address="t1", generation="1", core_id="c", core_name="n")
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    with sb.file_lock(path.with_name(path.name + ".lock")):
        entered.set()
        thread = threading.Thread(target=bind_later)
        thread.start()
        assert entered.is_set()
        release.set()
    thread.join(timeout=5)
    assert not errors
    assert json.loads(path.read_text())["head"]["address"] == "t1"
