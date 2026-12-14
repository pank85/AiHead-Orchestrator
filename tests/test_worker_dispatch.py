"""Essential tests for controlled worker dispatch, tier gates, and CLI workflow."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from herdr_master.cli.main import aihead_app
from herdr_master.core.available_models import AvailableModels
from herdr_master.core.catalog import CORE_BYPASS_FLAGS
from herdr_master.core.config import (
    ErgoConfig,
    HerdrMasterConfig,
    load_project_config,
    save_project_config,
)
from herdr_master.core.model_ratings import ModelRating
from herdr_master.pipeline.squad import canonical_frozen_content, resolve_squad
from herdr_master.pipeline.worker_dispatch import (
    Difficulty,
    WorkerApproval,
    WorkerDispatchError,
    WorkerManifest,
    WorkerTask,
    _worker_descriptor,
    canonical_digest,
    canonical_frozen_worker_pool,
    classify_difficulty,
    create_run_policy,
    policy_snapshot,
    validate_worker_assignment,
)


def _setup_worktree(tmp_path: Path) -> Path:
    worktree = tmp_path / "repo"
    worktree.mkdir()
    cfg = HerdrMasterConfig()
    cfg.models.available = AvailableModels(
        herdr={"pi": ["openai/gpt-6-luna", "openai/gpt-6-terra", "openai/gpt-6.1-sol"]}
    )
    cfg.models.ratings = {
        "pi": {
            "openai/gpt-6-luna": ModelRating(
                intelligence=78,
                coding=80,
                agentic=78,
                speed=90,
                cost_efficiency=88,
                context_handling=80,
                family="openai",
                worker_tier=1,
            ),
            "openai/gpt-6-terra": ModelRating(
                intelligence=86,
                coding=84,
                agentic=82,
                speed=80,
                cost_efficiency=75,
                context_handling=85,
                family="openai",
                worker_tier=2,
            ),
            "openai/gpt-6.1-sol": ModelRating(
                intelligence=94,
                coding=95,
                agentic=92,
                speed=65,
                cost_efficiency=55,
                context_handling=95,
                family="openai",
                worker_tier=3,
            ),
        }
    }
    save_project_config(cfg, worktree / ".herdr-master.toml")
    return worktree


def _frozen_content(
    worktree: Path, *, worker_mode: str = "balanced", workers: str | None = None
) -> dict:
    """Canonical frozen content with legal role overrides for the current catalog."""
    overrides = {
        "scout": "pi:openai/gpt-6-luna:low",
        "architect": "pi:openai/gpt-6-terra:medium",
        "reviewer": "pi:openai/gpt-6-luna:low",
    }
    if workers is not None:
        overrides["workers"] = workers
    resolved = resolve_squad(
        worktree,
        mode="herdr",
        worker_mode=worker_mode,
        overrides=overrides,
    )
    return canonical_frozen_content(resolved, agy_mode="subagents")


def _routine_difficulty() -> Difficulty:
    return Difficulty(
        cross_system_invariant=False,
        security_or_data_loss=False,
        novel_algorithm_or_ambiguous_architecture=False,
        multiple_concurrent_state_boundaries=False,
    )


def _hard_difficulty() -> Difficulty:
    return Difficulty(
        cross_system_invariant=True,
        security_or_data_loss=True,
        novel_algorithm_or_ambiguous_architecture=False,
        multiple_concurrent_state_boundaries=False,
    )


def test_difficulty_classifier() -> None:
    assert classify_difficulty(_routine_difficulty()) is False
    assert classify_difficulty(_hard_difficulty()) is True


def test_dispatch_descriptor_never_grants_permission_bypass() -> None:
    for kind, model, effort in (
        ("claude", "claude-sonnet", "high"),
        ("agy", "gemini-3.8-flash-medium", None),
    ):
        descriptor = _worker_descriptor(kind, model, effort)
        assert not set(descriptor["argv"]) & CORE_BYPASS_FLAGS


def test_dispatch_descriptor_refuses_permission_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    def fake_describe(*args: object, **kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {
            "kind": "claude",
            "argv": ["--model", "claude-sonnet", "--dangerously-skip-permissions"],
        }

    monkeypatch.setattr("herdr_master.pipeline.worker_dispatch.describe_herdr_agent", fake_describe)
    with pytest.raises(WorkerDispatchError) as exc_info:
        _worker_descriptor("claude", "claude-sonnet", None)
    assert exc_info.value.code == "permission_bypass_refused"
    assert calls[0]["skip_permissions"] is False


def test_controlled_dispatch_enforces_tier_gate_and_approval_digests(
    isolated_home: Path,
) -> None:
    worktree = _setup_worktree(isolated_home)
    snap = policy_snapshot(worktree)
    snap_digest = canonical_digest(snap)

    run_policy = create_run_policy(
        run_id="run-1",
        worktree=worktree,
        mode="herdr",
        native_host=None,
        run_squad_path=None,
        workers_override=None,
        frozen_content=_frozen_content(
            worktree,
            workers="pi:openai/gpt-6-luna,pi:openai/gpt-6-terra,pi:openai/gpt-6.1-sol",
        ),
    )
    # The frozen policy is the approval basis end to end.
    run_policy_path = isolated_home / "run-policy.json"
    run_policy_path.write_text(
        json.dumps(run_policy.model_dump(mode="json")),
        encoding="utf-8",
    )
    run_policy_digest = canonical_digest(run_policy.model_dump(mode="json"))

    def make_manifest(
        worker_mode: str,
        model: str,
        difficulty: Difficulty,
        effort: str | None = "medium",
    ) -> WorkerManifest:
        return WorkerManifest(
            schema_version=1,
            classifier_version=1,
            run_id="run-1",
            workspace_id="w1",
            worktree=str(worktree.resolve()),
            mode="herdr",
            worker_mode=worker_mode,
            native_host=None,
            parent_pane_id="w1:p1",
            session="default",
            socket_path="/tmp/fake.sock",
            snapshot_digest=snap_digest,
            run_policy_path=str(run_policy_path.resolve()),
            run_policy_digest=run_policy_digest,
            tasks=[
                WorkerTask(
                    id="task-1",
                    scope="tests",
                    prompt="Implement feature",
                    kind="pi",
                    model=model,
                    effort=effort,
                    difficulty=difficulty,
                    attempt=1,
                )
            ],
        )

    def approve(manifest: WorkerManifest) -> WorkerApproval:
        return WorkerApproval(
            schema_version=1,
            approver_type="human",
            approver="tester",
            manifest_digest=canonical_digest(manifest.model_dump(mode="json")),
            snapshot_digest=snap_digest,
        )

    # Tier 3 rejected on routine task in balanced mode
    m_bal_t3 = make_manifest("balanced", "openai/gpt-6.1-sol", _routine_difficulty())
    with pytest.raises(WorkerDispatchError):
        validate_worker_assignment(m_bal_t3, approve(m_bal_t3), "task-1", snap, run_policy)

    # Tier 3 allowed on routine task in quality mode
    m_qual_t3 = make_manifest("quality", "openai/gpt-6.1-sol", _routine_difficulty())
    task = validate_worker_assignment(m_qual_t3, approve(m_qual_t3), "task-1", snap, run_policy)
    assert task.model == "openai/gpt-6.1-sol"

    # Tier 3 allowed on very-hard task in balanced mode
    m_bal_hard = make_manifest("balanced", "openai/gpt-6.1-sol", _hard_difficulty())
    task_hard = validate_worker_assignment(
        m_bal_hard, approve(m_bal_hard), "task-1", snap, run_policy
    )
    assert task_hard.id == "task-1"

    # Frugal mode excludes Tier 3 even when task difficulty is very hard.
    m_frugal_hard = make_manifest("frugal", "openai/gpt-6.1-sol", _hard_difficulty())
    with pytest.raises(WorkerDispatchError) as exc_info:
        validate_worker_assignment(
            m_frugal_hard, approve(m_frugal_hard), "task-1", snap, run_policy
        )
    assert exc_info.value.code == "ineligible_tier"

    # Approval digest mismatch fails closed
    bad_approval = WorkerApproval(
        schema_version=1,
        approver_type="human",
        approver="tester",
        manifest_digest="0" * 64,
        snapshot_digest=snap_digest,
    )
    with pytest.raises(WorkerDispatchError):
        validate_worker_assignment(m_qual_t3, bad_approval, "task-1", snap, run_policy)

    # Missing frozen content fails closed before any pool is trusted.
    with pytest.raises(WorkerDispatchError) as exc_info:
        create_run_policy(
            run_id="run-1",
            worktree=worktree,
            mode="herdr",
            native_host=None,
            run_squad_path=None,
            workers_override=None,
        )
    assert exc_info.value.code == "unverified_context"

    # Omitted effort on a configurable coder is rejected, never re-picked.
    m_no_effort = make_manifest("balanced", "openai/gpt-6-luna", _routine_difficulty(), effort=None)
    with pytest.raises(WorkerDispatchError) as exc_info:
        validate_worker_assignment(
            m_no_effort, approve(m_no_effort), "task-1", snap, run_policy
        )
    assert exc_info.value.code == "effort_rejected"


def test_create_run_policy_frugal_excludes_tier_three_from_pool(
    isolated_home: Path,
) -> None:
    worktree = _setup_worktree(isolated_home)
    cfg_path = worktree / ".herdr-master.toml"
    cfg = load_project_config(cfg_path)
    cfg.ergo = ErgoConfig(worker_mode="frugal")
    save_project_config(cfg, cfg_path)

    run_policy = create_run_policy(
        run_id="run-frugal",
        worktree=worktree,
        mode="herdr",
        native_host=None,
        run_squad_path=None,
        workers_override=None,
        frozen_content=_frozen_content(worktree, worker_mode="frugal"),
    )

    assert all(route.model != "openai/gpt-6.1-sol" for route in run_policy.worker_pool)
    assert any(route.model == "openai/gpt-6-luna" for route in run_policy.worker_pool)


def test_frozen_herdr_policy_preserves_exact_model_and_effort(
    isolated_home: Path,
) -> None:
    """The frozen policy is the assignment basis: exact model and effort, no re-pick."""
    worktree = _setup_worktree(isolated_home)
    content = _frozen_content(worktree)
    policy = create_run_policy(
        run_id="run-frozen",
        worktree=worktree,
        mode="herdr",
        native_host=None,
        run_squad_path=None,
        workers_override=None,
        frozen_content=content,
    )
    assert [(route.kind, route.model) for route in policy.worker_pool] == [
        (row["kind"], row["model"]) for row in canonical_frozen_worker_pool(content)
    ]
    policy_path = isolated_home / "frozen-policy.json"
    policy_path.write_text(json.dumps(policy.model_dump(mode="json")), encoding="utf-8")
    snapshot = policy_snapshot(worktree)
    manifest = WorkerManifest(
        schema_version=1,
        classifier_version=1,
        run_id="run-frozen",
        workspace_id="w1",
        worktree=str(worktree.resolve()),
        mode="herdr",
        worker_mode="balanced",
        native_host=None,
        parent_pane_id="w1:p1",
        session="default",
        socket_path="/tmp/fake.sock",
        snapshot_digest=canonical_digest(snapshot),
        run_policy_path=str(policy_path.resolve()),
        run_policy_digest=canonical_digest(policy.model_dump(mode="json")),
        tasks=[
            WorkerTask(
                id="task-1",
                scope="tests",
                prompt="Exact frozen assignment",
                kind="pi",
                model="openai/gpt-6-luna",
                effort="medium",
                difficulty=_routine_difficulty(),
                attempt=1,
            )
        ],
    )
    approval = WorkerApproval(
        schema_version=1,
        approver_type="human",
        approver="tester",
        manifest_digest=canonical_digest(manifest.model_dump(mode="json")),
        snapshot_digest=manifest.snapshot_digest,
    )
    task = validate_worker_assignment(manifest, approval, "task-1", snapshot, policy)
    assert (task.kind, task.model, task.effort) == ("pi", "openai/gpt-6-luna", "medium")


def test_worker_cli_snapshot_policy_validate_approval_dispatch(
    isolated_home: Path,
) -> None:
    runner = CliRunner()
    worktree = _setup_worktree(isolated_home)
    out_dir = isolated_home / "artifacts"
    out_dir.mkdir()

    snap_path = out_dir / "policy.json"
    rp_path = out_dir / "run-policy.json"
    manifest_path = out_dir / "manifest.json"
    approval_path = out_dir / "approval.json"
    frozen_path = out_dir / "frozen-content.json"
    frozen_path.write_text(json.dumps(_frozen_content(worktree)), encoding="utf-8")

    r_snap = runner.invoke(
        aihead_app,
        ["worker", "snapshot", "--worktree", str(worktree), "--output", str(snap_path)],
    )
    assert r_snap.exit_code == 0, r_snap.output
    snap_digest = json.loads(r_snap.output)["snapshot_digest"]

    r_rp = runner.invoke(
        aihead_app,
        [
            "worker",
            "run-policy",
            "create",
            "--run-id",
            "run-cli",
            "--worktree",
            str(worktree),
            "--mode",
            "herdr",
            "--frozen-content",
            str(frozen_path),
            "--output",
            str(rp_path),
        ],
    )
    assert r_rp.exit_code == 0, r_rp.output
    r_rp_denied = runner.invoke(
        aihead_app,
        [
            "worker",
            "run-policy",
            "create",
            "--run-id",
            "run-cli-denied",
            "--worktree",
            str(worktree),
            "--mode",
            "herdr",
            "--output",
            str(out_dir / "run-policy-denied.json"),
        ],
    )
    assert r_rp_denied.exit_code == 1
    rp_digest = json.loads(r_rp.output)["run_policy_digest"]

    manifest_data = {
        "schema_version": 1,
        "classifier_version": 1,
        "run_id": "run-cli",
        "workspace_id": "w1",
        "worktree": str(worktree.resolve()),
        "mode": "herdr",
        "worker_mode": "balanced",
        "native_host": None,
        "parent_pane_id": "w1:p1",
        "session": "default",
        "socket_path": "/tmp/fake.sock",
        "snapshot_digest": snap_digest,
        "run_policy_path": str(rp_path.resolve()),
        "run_policy_digest": rp_digest,
        "tasks": [
            {
                "id": "t1",
                "scope": "core",
                "prompt": "Do routine work",
                "kind": "pi",
                "model": "openai/gpt-6-luna",
                "effort": "low",
                "difficulty": _routine_difficulty().model_dump(),
                "attempt": 1,
            }
        ],
    }
    manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

    r_val = runner.invoke(
        aihead_app,
        ["worker", "manifest", "validate", "--manifest", str(manifest_path)],
    )
    assert r_val.exit_code == 0, r_val.output
    manifest_digest = json.loads(r_val.output)["manifest_digest"]

    r_app = runner.invoke(
        aihead_app,
        [
            "worker",
            "approval",
            "create",
            "--manifest",
            str(manifest_path),
            "--manifest-digest",
            manifest_digest,
            "--snapshot-digest",
            snap_digest,
            "--approver-type",
            "human",
            "--approver",
            "tester",
            "--confirm-approved",
            "--output",
            str(approval_path),
        ],
    )
    assert r_app.exit_code == 0, r_app.output

    with patch(
        "herdr_master.pipeline.worker_dispatch.dispatch_worker",
        return_value={"status": "dispatched", "task_id": "t1", "pane_id": "w1:p2"},
    ) as mock_dispatch:
        r_disp = runner.invoke(
            aihead_app,
            [
                "worker",
                "dispatch",
                "--manifest",
                str(manifest_path),
                "--task-id",
                "t1",
                "--approval",
                str(approval_path),
            ],
        )
    assert r_disp.exit_code == 0, r_disp.output
    mock_dispatch.assert_called_once()
