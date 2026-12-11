"""Policy-controlled Core worker dispatch. Legacy v1 behavior stays unchanged."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

from herdr_master.cli.main import aihead_app
from herdr_master.core.available_models import AvailableModels
from herdr_master.core.catalog import CatalogError
from herdr_master.core.config import (
    HerdrMasterConfig,
    load_project_config,
    save_project_config,
)
from herdr_master.core.model_ratings import ModelRating
from herdr_master.pin_authority import PinAuthority
from herdr_master.pin_authority.errors import AuthorityError
from herdr_master.pin_authority.ledger import open_ledger
from herdr_master.pin_authority.peer import PeerPrincipal
from herdr_master.pipeline.bootstrap import FrozenRunReference
from herdr_master.pipeline.core_run_state import CoreRunBinding, CoreRunState
from herdr_master.pipeline.ergo_core_transport import REQUIRED_METHODS
from herdr_master.pipeline.launcher import enrollment_payload
from herdr_master.pipeline.squad import canonical_frozen_content, resolve_squad
from herdr_master.pipeline.worker_dispatch import (
    CoreWorkerApproval,
    CoreWorkerManifest,
    CoreWorkerTask,
    Difficulty,
    WorkerApproval,
    WorkerDispatchError,
    WorkerManifest,
    WorkerTask,
    canonical_digest,
    core_endpoint_binding,
    core_launch_fingerprint,
    create_run_policy,
    dispatch_worker,
    policy_snapshot,
    preflight_worker_assignment,
    reject_generic_phase_worker,
    resolve_core_executable,
    validate_worker_assignment,
)

RUN_ID = "ab" * 16
PARENT = "core-parent"
GENERATION = "7"
IDENTITY = "core-identity"
BRANCH = "ergo-core"
DEV = 11
INO = 22
RPC_GENERATION = 3


def _rating(tier: int) -> ModelRating:
    return ModelRating(
        intelligence=80,
        coding=80,
        agentic=80,
        speed=80,
        cost_efficiency=80,
        context_handling=80,
        family="test",
        worker_tier=tier,
    )


def _difficulty(*, hard: bool = False) -> Difficulty:
    return Difficulty(
        cross_system_invariant=hard,
        security_or_data_loss=hard,
        novel_algorithm_or_ambiguous_architecture=False,
        multiple_concurrent_state_boundaries=False,
    )


def _install_bins(home: Path, monkeypatch: pytest.MonkeyPatch, names: list[str]) -> None:
    bindir = home / "bin"
    bindir.mkdir(exist_ok=True)
    for name in names:
        path = bindir / name
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")


def _save_config(
    worktree: Path,
    *,
    harnesses: dict[str, bool] | None,
    allow: dict[str, list[str]],
    ratings: dict,
) -> None:
    cfg = HerdrMasterConfig()
    cfg.models.available = AvailableModels(core=allow)
    cfg.models.ratings = ratings
    if harnesses is not None:
        cfg.models.harnesses = harnesses
    save_project_config(cfg, worktree / ".herdr-master.toml")


class _Conn:
    def __init__(self, core: "_Core") -> None:
        self.core = core

    async def call(self, method: str, params: dict | None = None):
        return await self.core.handle(method, params or {})

    async def aclose(self) -> None:
        return None


class _Core:
    def __init__(self, worktree: str, *, pending: bool = False, delay: float = 0.0) -> None:
        self.pending = pending
        self.delay = delay
        self.runs: list[dict] = []
        self.terminals = {
            PARENT: {
                "address": PARENT,
                "created_ms": int(GENERATION),
                "parent": None,
                "argv": [],
                "cwd": worktree,
                "state": "live",
                "identity": "shell",
                "labels": {},
            }
        }
        self._n = 0
        self._lock = threading.Lock()

    async def handle(self, method: str, params: dict):
        if method == "hello":
            return {
                "generation": RPC_GENERATION,
                "version": "test",
                "core": {"id": IDENTITY, "name": "core"},
                "framed": False,
                "methods": sorted(REQUIRED_METHODS),
                "features": [],
            }
        if method == "terminal.get":
            payload = self.terminals.get(params["terminal"])
            if payload is None:
                raise RuntimeError("missing terminal")
            return payload
        if method == "terminal.list":
            return {"terminals": list(self.terminals.values())}
        if method == "terminal.run":
            if self.delay:
                await asyncio.sleep(self.delay)
            with self._lock:
                self.runs.append(dict(params))
                self._n += 1
                address = "term-pending" if self.pending else f"term-{self._n}"
                payload = {
                    "address": address,
                    "created_ms": int(GENERATION) + self._n,
                    "parent": params["parent"],
                    "argv": list(params["argv"]),
                    "cwd": params["cwd"],
                    "state": "live",
                    "identity": "bin",
                    "labels": dict(params["labels"]),
                    "name": params.get("name"),
                    "reason": "spawn_pending" if self.pending else None,
                }
                self.terminals[address] = payload
                return payload
        return {}


def _hold_watcher(run_dir: Path, run_id: str) -> None:
    started = threading.Event()

    def hold() -> None:
        directory = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY)
        lock = os.open(
            "core-watch.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=directory
        )
        os.fchmod(lock, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        ready = os.open(
            "core-watch.ready",
            os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        os.write(ready, run_id.encode())
        os.close(ready)
        started.set()
        threading.Event().wait()

    threading.Thread(target=hold, daemon=True).start()
    assert started.wait(2)


def _patch_ready(
    monkeypatch: pytest.MonkeyPatch,
    case: dict[str, object],
    *,
    pending: bool = False,
    delay: float = 0.0,
) -> _Core:
    policy = case["policy"]
    core = _Core(policy.worktree, pending=pending, delay=delay)

    async def connect(_endpoint, *, timeout: float = 10.0):
        return _Conn(core)

    monkeypatch.setattr(
        "herdr_master.pipeline.ergo_core_transport.open_pinned_endpoint", connect
    )
    _hold_watcher(Path(policy.run_dir), RUN_ID)
    return core


def _authority_peer(endpoint: str) -> PeerPrincipal:
    return PeerPrincipal(
        pid=os.getpid(),
        uid=os.getuid(),
        gid=os.getegid(),
        user="operator",
        groups=frozenset({"operator"}),
        endpoint=endpoint,
    )


def _open_authority(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> PinAuthority:
    """Hermetic in-process authority: real ledger and state machine, no sockets."""
    state = home / "authority"
    state.mkdir(parents=True, exist_ok=True)
    authority = PinAuthority(open_ledger(state / "ledger.sqlite3", create=True))

    def request(endpoint: str, op: str, payload: dict) -> dict:
        try:
            return authority.handle(
                endpoint, _authority_peer(endpoint), {"op": op, "payload": payload}
            )
        except AuthorityError as exc:
            raise CatalogError(
                f"Pin authority refused {op}: {exc.code}. No fallback."
            ) from exc

    monkeypatch.setattr("herdr_master.pipeline.launcher.authority_request", request)
    return authority


def _call_authority(
    authority: PinAuthority, endpoint: str, op: str, payload: dict
) -> dict:
    return authority.handle(endpoint, _authority_peer(endpoint), {"op": op, "payload": payload})


_ROLE_OVERRIDES = {
    "scout": "pi:openai/gpt-6-luna:low",
    "architect": "pi:openai/gpt-6-luna:medium",
    "reviewer": "pi:openai/gpt-6-luna:low",
}


def _core_case(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    kind: str = "pi",
    model: str = "openai/gpt-6-luna",
    effort: str = "low",
    tier: int | None = 1,
    worker_mode: str = "balanced",
    hard: bool = False,
    allow: list[str] | None = None,
    harnesses: dict[str, bool] | None = None,
    task_id: str = "t1",
    attempt: int = 1,
    workers: str | None = None,
    effort_pins: dict[str, dict[str, str]] | None = None,
    enroll_workers: str | None = None,
) -> dict[str, object]:
    worktree = home / "repo"
    worktree.mkdir(parents=True)
    run_dir = home / "run"
    run_dir.mkdir(parents=True)
    run_dir.chmod(0o700)
    names = ["pi", "agy", "claude", "opencode", "hermes"]
    _install_bins(home, monkeypatch, names)
    chosen = allow if allow is not None else [model]
    ratings = {} if tier is None else {kind: {model: _rating(tier)}}
    _save_config(
        worktree,
        harnesses=harnesses,
        allow={kind: chosen},
        ratings=ratings,
    )
    pool = workers or f"{kind}:{model}"
    resolved = resolve_squad(
        worktree,
        mode="core",
        worker_mode=worker_mode,
        overrides={**_ROLE_OVERRIDES, "workers": pool},
        implementation=True,
    )
    authority = _open_authority(home, monkeypatch)
    enrollment = enrollment_payload(
        resolved,
        repository="AiHead-Orchestrator",
        worktree=str(worktree.resolve()),
        backend="core",
        host="",
    )
    # A stored worker-list label is not a list pin here. Keep role pins only.
    enrollment["model_pins"] = {
        key: value
        for key, value in enrollment.get("model_pins", {}).items()
        if key != "workers"
    }
    if kind in {"claude", "opencode"} and effort_pins is None:
        # D5-A fixture: prompt-only workers need an explicit enrolled effort pin.
        effort_pins = {"workers": {"source": "project_global", "effort": effort}}
    if effort_pins:
        enrollment["effort_records"] = {
            **enrollment.get("effort_records", {}),
            **effort_pins,
        }
    # The authority only owns fixed-variant rows that carry an effort exemption.
    enrollment["fixed_variants"] = [
        row
        for row in enrollment.get("fixed_variants", [])
        if row.get("encoded_fixed") or row.get("explicit_effort") is not None
    ]
    if enroll_workers is not None:
        enrolled_kind, enrolled_model = enroll_workers.split(":", 1)
        enrollment["worker_bindings"] = [
            {"kind": enrolled_kind, "model": enrolled_model, "enabled": True, "order": 0}
        ]
        enrollment["pool_enabled"] = [True]
    enrolled = _call_authority(authority, "control", "enroll", enrollment)
    frozen_content = enrollment["frozen_content"]
    policy = create_run_policy(
        run_id=RUN_ID,
        worktree=worktree,
        mode="core",
        native_host=None,
        run_squad_path=None,
        workers_override=pool,
        run_dir=run_dir,
        branch=BRANCH,
        parent_terminal_id=PARENT,
        parent_generation=GENERATION,
        endpoint_socket=str((home / "core.sock").resolve()),
        endpoint_identity=IDENTITY,
        endpoint_dev=DEV,
        endpoint_ino=INO,
        endpoint_generation=RPC_GENERATION,
        frozen_content=frozen_content,
    )
    policy_path = home / "policy.json"
    policy_path.write_text(json.dumps(policy.model_dump(mode="json")), encoding="utf-8")
    snapshot = policy_snapshot(worktree)
    executable = resolve_core_executable(kind)
    task = CoreWorkerTask(
        id=task_id,
        scope="src",
        prompt="do the approved task",
        kind=kind,
        model=model,
        effort=effort,
        difficulty=_difficulty(hard=hard),
        attempt=attempt,
        launch_fingerprint=core_launch_fingerprint(kind, model, effort, executable),
    )
    manifest = CoreWorkerManifest(
        schema_version=2,
        classifier_version=1,
        run_id=RUN_ID,
        worktree=policy.worktree,
        run_dir=policy.run_dir,
        branch=policy.branch,
        mode="core",
        worker_mode=worker_mode,
        parent_terminal_id=policy.parent_terminal_id,
        parent_generation=policy.parent_generation,
        endpoint=policy.endpoint,
        snapshot_digest=canonical_digest(snapshot),
        run_policy_path=str(policy_path.resolve()),
        run_policy_digest=canonical_digest(policy.model_dump(mode="json")),
        tasks=[task],
    )
    digest = canonical_digest(manifest.model_dump(mode="json"))
    approval = CoreWorkerApproval(
        schema_version=2,
        approver_type="human",
        approver="ada",
        manifest_digest=digest,
        snapshot_digest=manifest.snapshot_digest,
        run_id=RUN_ID,
    )
    approval_path = Path(policy.run_dir) / "approval.json"
    approval_path.write_text(json.dumps(approval.model_dump(mode="json")), encoding="utf-8")
    manifest_path = home / "manifest.json"
    manifest_path.write_text(json.dumps(manifest.model_dump(mode="json")), encoding="utf-8")
    preview = _call_authority(
        authority,
        "control",
        "approval_preview",
        {
            "run_id": enrolled["run_id"],
            "revision": enrolled["revision"],
            "manifest_digest": digest,
            "snapshot_digest": manifest.snapshot_digest,
            "run_policy_digest": manifest.run_policy_digest,
            "tasks": [
                {
                    "task_id": task.id,
                    "role": "worker",
                    "kind": task.kind,
                    "model": task.model,
                    "applied_effort": task.effort,
                }
            ],
        },
    )
    _call_authority(
        authority,
        "control",
        "approval_commit",
        {"preview_id": preview["preview_id"], "display_digest": preview["display_digest"]},
    )
    reference = FrozenRunReference(
        run_id=enrolled["run_id"],
        revision=enrolled["revision"],
        contract_digest=enrolled["contract_digest"],
        frozen_content_digest=enrolled["frozen_content_digest"],
    )
    reference_path = home / "frozen-reference.json"
    reference_path.write_text(json.dumps(reference.to_dict()), encoding="utf-8")
    binding = CoreRunBinding(
        RUN_ID,
        core_endpoint_binding(policy.endpoint),
        PARENT,
        GENERATION,
        policy.worktree,
        BRANCH,
        {"core_id": IDENTITY, "generation": RPC_GENERATION},
    )
    CoreRunState.create(policy.run_dir, binding)
    return {
        "manifest": manifest,
        "manifest_path": manifest_path,
        "approval_path": approval_path,
        "policy": policy,
        "task_id": task_id,
        "reference_path": reference_path,
        "authority": authority,
    }


def _dispatch(case: dict[str, object]) -> dict[str, object]:
    return dispatch_worker(
        manifest_path=case["manifest_path"],
        task_id=case["task_id"],
        approval_path=case["approval_path"],
        frozen_reference_path=case.get("reference_path"),
    )


def _expect(case: dict[str, object], code: str) -> WorkerDispatchError:
    with pytest.raises(WorkerDispatchError) as caught:
        _dispatch(case)
    assert caught.value.code == code
    return caught.value


def _expect_any(case: dict[str, object], codes: set[str]) -> WorkerDispatchError:
    with pytest.raises(WorkerDispatchError) as caught:
        _dispatch(case)
    assert caught.value.code in codes
    return caught.value


@pytest.mark.parametrize(
    ("kind", "model"),
    [
        ("pi", "openai/gpt-6-luna"),
        ("agy", "gemini-3.8-flash"),
        ("claude", "haiku"),
        ("opencode", "opencode/beam-free"),
        ("hermes", "openai/gpt-4o"),
    ],
)
def test_exact_core_launch_for_each_harness(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, kind: str, model: str
) -> None:
    case = _core_case(isolated_home, monkeypatch, kind=kind, model=model)
    core = _patch_ready(monkeypatch, case)
    monkeypatch.setattr(
        "herdr_master.herdr.client.HerdrClient.create_tab",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("legacy tab allocation")),
    )
    result = _dispatch(case)
    assert set(result) == {"backend", "terminal_id", "state", "run_id", "task_id", "attempt"}
    assert result == {
        "backend": "core",
        "terminal_id": "term-1",
        "state": "confirmed",
        "run_id": RUN_ID,
        "task_id": "t1",
        "attempt": 1,
    }
    assert len(core.runs) == 1
    launched = core.runs[0]
    assert launched["parent"] == PARENT
    assert launched["cwd"] == case["policy"].worktree
    assert launched["labels"]["ergo.role"] == "coder"
    assert launched["labels"]["ergo.attempt"] == "1"
    assert launched["labels"]["ergo.token"] != "1"
    assert "prompt" not in launched
    assert model.split("/")[-1] in " ".join(launched["argv"]) or model in launched["argv"]
    state = CoreRunState.open(case["policy"].run_dir, _binding(case))
    assert len(state.attempts()) == 1


@pytest.mark.parametrize(
    ("kind", "model"),
    [
        ("claude", "haiku"),
        ("opencode", "opencode/beam-free"),
    ],
)
def test_prompt_only_worker_requires_enrolled_effort(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, kind: str, model: str
) -> None:
    case = _core_case(
        isolated_home / kind,
        monkeypatch,
        kind=kind,
        model=model,
        effort_pins={},
    )
    _patch_ready(monkeypatch, case)
    _expect(case, "effort_rejected")


def _binding(case: dict[str, object]) -> CoreRunBinding:
    policy = case["policy"]
    return CoreRunBinding(
        RUN_ID,
        core_endpoint_binding(policy.endpoint),
        PARENT,
        GENERATION,
        policy.worktree,
        BRANCH,
        {"core_id": policy.endpoint.identity, "generation": policy.endpoint.generation},
    )


def test_agy_family_accepts_effective_model_variant(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _core_case(
        isolated_home,
        monkeypatch,
        kind="agy",
        model="gemini-3.8-flash",
        allow=["gemini-3.8-flash-low"],
    )
    _patch_ready(monkeypatch, case)
    assert _dispatch(case)["state"] == "confirmed"


def test_opencode_enabled_and_disabled_use_the_same_pool(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    enabled = _core_case(isolated_home, monkeypatch, kind="opencode", model="opencode/beam-free")
    _patch_ready(monkeypatch, enabled)
    assert _dispatch(enabled)["state"] == "confirmed"
    disabled_home = isolated_home / "disabled"
    disabled_home.mkdir()
    disabled = _core_case(
        disabled_home,
        monkeypatch,
        kind="opencode",
        model="opencode/beam-free",
        harnesses={"opencode": False},
    )
    _patch_ready(monkeypatch, disabled)
    _expect(disabled, "harness_disabled")
    assert CoreRunState.open(disabled["policy"].run_dir, _binding(disabled)).attempts() == []


def test_symlink_executable_rejected_before_reserve(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _core_case(isolated_home, monkeypatch)
    bindir = isolated_home / "bin"
    target = isolated_home / "pi-target"
    target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    target.chmod(0o755)
    link = bindir / "pi"
    link.unlink()
    link.symlink_to(target)
    with pytest.raises(WorkerDispatchError) as caught:
        _dispatch(case)
    assert caught.value.code == "unverified_executable"
    assert CoreRunState.open(case["policy"].run_dir, _binding(case)).attempts() == []


def test_root_owned_executable_rejected_before_reserve(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owned = next(
        (
            path
            for path in (Path("/usr/bin/true"), Path("/bin/true"), Path("/usr/bin/python3"))
            if path.exists() and not path.is_symlink() and path.stat().st_uid == 0
        ),
        None,
    )
    if owned is None:
        pytest.skip("no root-owned regular executable available")
    case = _core_case(isolated_home, monkeypatch)
    monkeypatch.setattr(
        "herdr_master.pipeline.worker_dispatch.shutil.which",
        lambda _kind: str(owned),
    )
    with pytest.raises(WorkerDispatchError) as caught:
        _dispatch(case)
    assert caught.value.code == "unverified_executable"
    assert CoreRunState.open(case["policy"].run_dir, _binding(case)).attempts() == []


def test_prelaunch_transport_rejection_is_not_ambiguous(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _core_case(isolated_home, monkeypatch)
    core = _patch_ready(monkeypatch, case)
    opened = {"n": 0}

    async def down(endpoint, *, timeout: float = 10.0):
        opened["n"] += 1
        if opened["n"] >= 3:
            raise RuntimeError("core down")
        return _Conn(core)

    monkeypatch.setattr(
        "herdr_master.pipeline.ergo_core_transport.open_pinned_endpoint", down
    )
    with pytest.raises(WorkerDispatchError) as caught:
        _dispatch(case)
    assert caught.value.code == "authority_hold"
    attempts = CoreRunState.open(case["policy"].run_dir, _binding(case)).attempts()
    assert len(attempts) == 1
    assert attempts[0].state == "reserved"
    status = _call_authority(case["authority"], "control", "recovery_status", {})
    assert [row["state"] for row in status["unresolved_attempts"]] == ["held_ambiguous"]


def test_changed_launch_fingerprint_requires_reapproval(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _core_case(isolated_home, monkeypatch)
    core = _patch_ready(monkeypatch, case)
    monkeypatch.setattr(
        "herdr_master.pipeline.worker_dispatch.resolve_core_executable",
        lambda _kind: "/tmp/other-pi",
    )
    _expect(case, "approval_mismatch")
    assert core.runs == []


def test_stale_snapshot_and_digest_mismatch_require_reapproval(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _core_case(isolated_home, monkeypatch)
    approval = json.loads(case["approval_path"].read_text(encoding="utf-8"))
    approval["manifest_digest"] = "a" * 64
    case["approval_path"].write_text(json.dumps(approval), encoding="utf-8")
    _patch_ready(monkeypatch, case)
    _expect(case, "approval_mismatch")
    manifest = json.loads(case["manifest_path"].read_text(encoding="utf-8"))
    stale = "b" * 64
    manifest["snapshot_digest"] = stale
    case["manifest_path"].write_text(json.dumps(manifest), encoding="utf-8")
    approval["manifest_digest"] = canonical_digest(manifest)
    approval["snapshot_digest"] = stale
    case["approval_path"].write_text(json.dumps(approval), encoding="utf-8")
    # The authority committed the original snapshot digest, so its refusal is
    # surfaced through the wrapped authority lookup, never a launch.
    _expect(case, "authority_unavailable")


def test_policy_change_after_reservation_does_not_launch(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _core_case(isolated_home, monkeypatch)
    real = policy_snapshot

    def disabled(path: Path):
        snap = real(path)
        return {**snap, "harnesses": {**snap.get("harnesses", {}), "pi": False}}

    core = _patch_ready(monkeypatch, case)
    monkeypatch.setattr("herdr_master.pipeline.worker_dispatch.policy_snapshot", disabled)
    _expect(case, "harness_disabled")
    assert core.runs == []
    assert CoreRunState.open(case["policy"].run_dir, _binding(case)).attempts() == []


def test_frozen_eligibility_replays_without_live_config(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _core_case(isolated_home, monkeypatch)
    core = _patch_ready(monkeypatch, case)
    cfg = load_project_config(Path(case["policy"].worktree) / ".herdr-master.toml")
    cfg.models.available = AvailableModels(core={"pi": ["other-model"]})
    cfg.models.ratings = {}
    save_project_config(cfg, Path(case["policy"].worktree) / ".herdr-master.toml")
    result = _dispatch(case)
    assert result["state"] == "confirmed"
    assert len(core.runs) == 1


def test_drift_after_reservation_does_not_relaunch(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reserved attempt that drifts is held, never launched or retried.

    Live rating/pool drift is not re-resolved after approval (frozen replay is
    covered above). The reachable post-reservation drift is the launch
    executable: it is re-checked after the authority reserved the attempt.
    """
    case = _core_case(isolated_home, monkeypatch)
    core = _patch_ready(monkeypatch, case)
    real = resolve_core_executable
    calls = {"n": 0}

    def drift(kind: str) -> str:
        calls["n"] += 1
        if calls["n"] == 2:
            raise WorkerDispatchError("unverified_executable", "executable drifted")
        return real(kind)

    monkeypatch.setattr(
        "herdr_master.pipeline.worker_dispatch.resolve_core_executable", drift
    )
    _expect(case, "authority_hold")
    assert core.runs == []
    status = _call_authority(case["authority"], "control", "recovery_status", {})
    assert [row["state"] for row in status["unresolved_attempts"]] == ["held_ambiguous"]
    _expect(case, "authority_hold")
    assert core.runs == []


@pytest.mark.parametrize(
    ("label", "code"),
    [
        ("unlisted", "not_allowed"),
        ("pool", "authority_mismatch"),
        ("unrated", "unknown_tier"),
        ("tier3", "ineligible_tier"),
    ],
)
def test_core_eligibility_rejections(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, label: str, code: str
) -> None:
    root = isolated_home / label
    if label == "unlisted":
        case = _core_case(root, monkeypatch, allow=["other-model"])
    elif label == "pool":
        # Frozen pool and enrollment must agree before preflight; a mismatch is
        # rejected by the authority comparison, not by the preflight pool gate.
        case = _core_case(
            root,
            monkeypatch,
            workers="agy:gemini-3.8-flash",
            enroll_workers="pi:openai/gpt-6-luna",
        )
    elif label == "unrated":
        case = _core_case(root, monkeypatch, tier=None)
    else:
        case = _core_case(root, monkeypatch, tier=3)
    _patch_ready(monkeypatch, case)
    _expect(case, code)


def test_very_hard_and_quality_allow_tier_three(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hard = _core_case(isolated_home, monkeypatch, tier=3, hard=True)
    _patch_ready(monkeypatch, hard)
    assert _dispatch(hard)["state"] == "confirmed"
    quality = _core_case(
        isolated_home / "quality",
        monkeypatch,
        tier=3,
        worker_mode="quality",
    )
    _patch_ready(monkeypatch, quality)
    assert _dispatch(quality)["state"] == "confirmed"


def test_v1_digest_and_native_rejection_unchanged(isolated_home: Path) -> None:
    worktree = isolated_home / "repo"
    worktree.mkdir()
    cfg = HerdrMasterConfig()
    cfg.models.available = AvailableModels(herdr={"pi": ["openai/gpt-6-luna"]})
    cfg.models.ratings = {"pi": {"openai/gpt-6-luna": _rating(1)}}
    save_project_config(cfg, worktree / ".herdr-master.toml")
    resolved = resolve_squad(
        worktree,
        mode="herdr",
        worker_mode="balanced",
        overrides={
            "scout": "pi:openai/gpt-6-luna:low",
            "architect": "pi:openai/gpt-6-luna:medium",
            "reviewer": "pi:openai/gpt-6-luna:low",
        },
    )
    frozen_content = canonical_frozen_content(resolved, agy_mode="subagents")
    policy = create_run_policy(
        run_id="run-1",
        worktree=worktree,
        mode="herdr",
        native_host=None,
        run_squad_path=None,
        workers_override=None,
        frozen_content=frozen_content,
    )
    assert policy.schema_version == 1
    assert set(policy.model_dump(mode="json")) == {
        "schema_version",
        "run_id",
        "worktree",
        "mode",
        "native_host",
        "run_squad_path",
        "workers_override",
        "override_provenance",
        "worker_pool",
        "frozen_content",
    }
    policy_path = isolated_home / "policy.json"
    # The v1 assignment path is the legacy policy shape: no bound frozen content.
    legacy_policy = policy.model_copy(update={"frozen_content": None})
    policy_path.write_text(json.dumps(legacy_policy.model_dump(mode="json")), encoding="utf-8")
    snapshot = policy_snapshot(worktree)
    manifest = WorkerManifest(
        schema_version=1,
        classifier_version=1,
        run_id="run-1",
        workspace_id="w1",
        worktree=str(worktree.resolve()),
        mode="herdr",
        worker_mode="balanced",
        native_host=None,
        parent_pane_id="w1:p1",
        session="sess",
        socket_path=str((isolated_home / "herdr.sock").resolve()),
        snapshot_digest=canonical_digest(snapshot),
        run_policy_path=str(policy_path.resolve()),
        run_policy_digest=canonical_digest(legacy_policy.model_dump(mode="json")),
        tasks=[
            WorkerTask(
                id="t1",
                scope="src",
                prompt="legacy",
                kind="pi",
                model="openai/gpt-6-luna",
                effort="low",
                difficulty=_difficulty(),
                attempt=1,
            )
        ],
    )
    dumped = manifest.model_dump(mode="json")
    assert set(dumped) == {
        "schema_version",
        "classifier_version",
        "run_id",
        "workspace_id",
        "worktree",
        "mode",
        "worker_mode",
        "native_host",
        "parent_pane_id",
        "session",
        "socket_path",
        "snapshot_digest",
        "run_policy_path",
        "run_policy_digest",
        "tasks",
    }
    assert canonical_digest(dumped) == canonical_digest(
        WorkerManifest.model_validate(dumped).model_dump(mode="json")
    )
    approval = WorkerApproval(
        schema_version=1,
        approver_type="human",
        approver="ada",
        manifest_digest=canonical_digest(dumped),
        snapshot_digest=dumped["snapshot_digest"],
    )
    task = validate_worker_assignment(manifest, approval, "t1", snapshot, legacy_policy)
    assert task.id == "t1"
    native_policy = legacy_policy.model_copy(update={"mode": "native"})
    native = manifest.model_copy(
        update={
            "mode": "native",
            "run_policy_digest": canonical_digest(native_policy.model_dump(mode="json")),
        }
    )
    native_approval = approval.model_copy(
        update={"manifest_digest": canonical_digest(native.model_dump(mode="json"))}
    )
    with pytest.raises(WorkerDispatchError) as caught:
        validate_worker_assignment(native, native_approval, "t1", snapshot, native_policy)
    assert caught.value.code == "unverified_context"
    with pytest.raises(WorkerDispatchError) as caught:
        preflight_worker_assignment(
            mode="native",
            kind="pi",
            model="openai/gpt-6-luna",
            effort="low",
            worker_mode="balanced",
            difficulty=_difficulty(),
            snapshot=snapshot,
            pool=[route for route in policy.worker_pool],
            native_host=None,
        )
    assert caught.value.code == "native_unsupported"


def test_invalid_approver_and_wrong_binding(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _core_case(isolated_home, monkeypatch)
    _patch_ready(monkeypatch, case)
    approval = json.loads(case["approval_path"].read_text(encoding="utf-8"))
    approval["approver_type"] = "aihead"
    case["approval_path"].write_text(json.dumps(approval), encoding="utf-8")
    _expect(case, "invalid_approver")
    approval["approver_type"] = "human"
    approval["run_id"] = "cd" * 16
    case["approval_path"].write_text(json.dumps(approval), encoding="utf-8")
    _expect(case, "approval_mismatch")
    outside = isolated_home / "outside.json"
    outside.write_text(case["approval_path"].read_text(encoding="utf-8"), encoding="utf-8")
    case["approval_path"] = outside
    _expect(case, "approval_unbound")


def test_wrong_endpoint_and_worktree_do_not_launch(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    endpoint_case = _core_case(isolated_home / "endpoint", monkeypatch)
    _patch_ready(monkeypatch, endpoint_case)
    policy_path = isolated_home / "endpoint" / "policy.json"
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    policy["endpoint"]["identity"] = "other-core"
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    _expect(endpoint_case, "run_policy_unbound")
    worktree_case = _core_case(isolated_home / "worktree", monkeypatch)
    core = _patch_ready(monkeypatch, worktree_case)
    other = isolated_home / "other-run"
    other.mkdir()
    other.chmod(0o700)
    bad = CoreRunBinding(
        RUN_ID,
        core_endpoint_binding(worktree_case["policy"].endpoint),
        PARENT,
        GENERATION,
        str(other.resolve()),
        BRANCH,
        {"core_id": IDENTITY, "generation": RPC_GENERATION},
    )
    ledger = Path(worktree_case["policy"].run_dir) / "core-run.json"
    ledger.unlink()
    CoreRunState.create(worktree_case["policy"].run_dir, bad)
    _expect(worktree_case, "authority_hold")
    assert core.runs == []


def test_concurrent_same_attempt_launches_once(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _core_case(isolated_home, monkeypatch)
    core = _patch_ready(monkeypatch, case, delay=0.05)
    started = threading.Barrier(2)
    results: list[object] = []

    def run() -> None:
        started.wait()
        try:
            results.append(_dispatch(case))
        except WorkerDispatchError as exc:
            results.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    errors = [item for item in results if isinstance(item, WorkerDispatchError)]
    receipts = [item for item in results if isinstance(item, dict)]
    assert len(receipts) == 1
    assert len(errors) == 1
    assert errors[0].code == "authority_hold"
    assert len(core.runs) == 1


def test_spawn_pending_is_ambiguous_and_not_relaunched(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _core_case(isolated_home, monkeypatch)
    core = _patch_ready(monkeypatch, case, pending=True)
    _expect(case, "authority_hold")
    status = _call_authority(case["authority"], "control", "recovery_status", {})
    assert [row["state"] for row in status["unresolved_attempts"]] == ["held_ambiguous"]
    assert len(core.runs) == 1
    _expect(case, "authority_hold")
    assert len(core.runs) == 1


def test_generic_phase_cannot_launch_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    async def connect(*_args, **_kwargs):
        calls.append(True)
        raise AssertionError("generic phase launched a worker")

    monkeypatch.setattr(
        "herdr_master.pipeline.ergo_core_transport.open_pinned_endpoint", connect
    )
    for role in ("worker", "coder"):
        with pytest.raises(WorkerDispatchError) as caught:
            reject_generic_phase_worker(role)
        assert caught.value.code == "worker_requires_dispatch"
    reject_generic_phase_worker("scout")
    assert calls == []


def test_cli_schema_is_versioned_and_dispatch_prints_core_receipt(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    schema = runner.invoke(aihead_app, ["worker", "manifest", "schema"])
    assert schema.exit_code == 0
    payload = json.loads(schema.stdout)
    assert "oneOf" in payload
    versions = {item["properties"]["schema_version"]["const"] for item in payload["oneOf"]}
    assert versions == {1, 2}
    case = _core_case(isolated_home, monkeypatch)
    _patch_ready(monkeypatch, case)
    result = runner.invoke(
        aihead_app,
        [
            "worker",
            "dispatch",
            "--manifest",
            str(case["manifest_path"]),
            "--task-id",
            "t1",
            "--approval",
            str(case["approval_path"]),
            "--frozen-reference",
            str(case["reference_path"]),
        ],
    )
    assert result.exit_code == 0, result.stdout
    printed = json.loads(result.stdout)
    assert printed["backend"] == "core"
    assert "tab_id" not in printed
