"""End-to-end integration tests for per-run AiHead configuration.

Verifies the full vertical boundary from Cockpit HTTP API -> CockpitServices ->
ensure_core_aihead -> Core terminal.run env & prompt -> CLI catalog commands,
triage, squad resolution, and Core delegation/workflow launch, while asserting
byte-for-byte and mtime immutability of `.herdr-master.toml`.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from herdr_master.cli.catalog import catalog_app
from herdr_master.cockpit.server import CockpitConfig, CockpitServer
from herdr_master.cockpit.services import CockpitServices
from herdr_master.core.available_models import AvailableModels
from herdr_master.core.catalog import HarnessKind
from herdr_master.core.config import HerdrMasterConfig, save_project_config
from herdr_master.core.model_ratings import ModelRating
from herdr_master.core.models import HarnessBinding, Squad
from herdr_master.core.run_config import (
    RUN_CONFIG_ENV,
    RUN_CONFIG_WORKFLOW_SKILLS,
    parse_run_config,
)
from herdr_master.herdr import core_client, core_delegation
from herdr_master.pipeline.squad import resolve_squad
from herdr_master.pipeline.triage import RoutingPlan, TriageScoutReport, run_triage

runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolate_env_and_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate HOME, CWD, and HERDR_AIHEAD_RUN_CONFIG from the host environment."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv(RUN_CONFIG_ENV, raising=False)
    monkeypatch.chdir(tmp_path)


def _rating(worker_tier: int = 2, family: str = "openai") -> ModelRating:
    return ModelRating(
        intelligence=90,
        coding=90,
        agentic=88,
        speed=80,
        cost_efficiency=80,
        context_handling=85,
        family=family,
        worker_tier=worker_tier,
    )


def _install_fake_harness(bin_dir: Path, name: str) -> Path:
    exe = bin_dir / name
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


async def _http_request(
    server: CockpitServer,
    path: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, Any]]:
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    req_headers = {"Host": f"127.0.0.1:{server.port}", **(headers or {})}
    writer.write(
        (
            f"{method} {path} HTTP/1.1\r\n"
            + "".join(f"{k}: {v}\r\n" for k, v in req_headers.items())
            + f"Content-Length: {len(body)}\r\n\r\n"
        ).encode("utf-8")
        + body
    )
    await writer.drain()
    raw = await reader.read()
    writer.close()
    await writer.wait_closed()

    head, _, payload = raw.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("utf-8")
    status_code = int(status_line.split(" ", 2)[1])
    return status_code, json.loads(payload.decode("utf-8"))


@pytest.mark.asyncio
async def test_cockpit_to_core_to_pipeline_and_cli_per_run_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pi_exe = _install_fake_harness(bin_dir, "pi")

    # Configure project .herdr-master.toml with codex disabled in base config,
    # pi + claude enabled, and explicit ratings/allowlists.
    cfg = HerdrMasterConfig()
    cfg.ai_head.binding = HarnessBinding(kind=HarnessKind.PI, model="openai/gpt-6.1-sol")
    cfg.models.harnesses = {"codex": False, "pi": True, "claude": True}
    cfg.models.available = AvailableModels(
        herdr={
            "pi": ["openai/gpt-6.1-sol", "openai/gpt-5.4"],
            "claude": ["claude-sonnet-4-6"],
        }
    )
    cfg.models.ratings = {
        "pi": {
            "openai/gpt-6.1-sol": _rating(2, "openai"),
            "openai/gpt-5.4": _rating(1, "openai"),
        },
        "claude": {"claude-sonnet-4-6": _rating(2, "anthropic")},
    }
    cfg_path = save_project_config(cfg, project / ".herdr-master.toml")
    before_bytes = cfg_path.read_bytes()
    before_mtime_ns = cfg_path.stat().st_mtime_ns

    # Isolate host/docker/executable lookup and capture Core RPC terminal.run calls.
    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    monkeypatch.setattr(
        "herdr_master.cockpit.services.discover_model_catalog",
        lambda c=None, squad=None, *, probe_live=True: __import__(
            "herdr_master.cli.setup_catalog", fromlist=["discover_model_catalog"]
        ).discover_model_catalog(c, squad, probe_live=False),
    )

    spawned_rpc: list[dict[str, Any]] = []

    async def fake_terminal_list(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"terminals": []}

    async def fake_core_request(
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 5.0,
        executable: str = "hc",
    ) -> dict[str, Any]:
        spawned_rpc.append({"method": method, "params": dict(params or {})})
        return {"address": "aihead-e2e", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_list", fake_terminal_list)
    monkeypatch.setattr(core_client, "request", fake_core_request)

    async def _noop() -> None:
        return None

    bridge = SimpleNamespace(
        socket_path=tmp_path / "core.sock",
        list_terminals=fake_terminal_list,
        start=_noop,
        stop=_noop,
    )
    services = CockpitServices(project_root=project, bridge=bridge)

    async def fake_resolve_exe(kind: str | None) -> str | None:
        return str(pi_exe) if kind == "pi" else str(bin_dir / (kind or "pi"))

    monkeypatch.setattr(services, "_resolve_host_harness_executable", fake_resolve_exe)

    server = CockpitServer(
        CockpitConfig(port=0, token="secret"),
        bridge=bridge,
        services=services,
    )
    await server.start()
    try:
        headers = {"X-Cockpit-Token": "secret"}

        # 1. GET /api/aihead exposes skills, disabled_harnesses, and all 8 known_harness_models
        status_code, status_body = await _http_request(server, "/api/aihead", headers=headers)
        assert status_code == 200, status_body
        assert status_body["available_skills"] == list(RUN_CONFIG_WORKFLOW_SKILLS)
        assert "codex" in status_body["disabled_harnesses"]
        assert "codex" not in status_body["harness_models"]
        assert set(status_body["known_harness_models"]) == {k.value for k in HarnessKind}

        # 2. Fail-closed: launching AiHead on a harness disabled by run_config returns 400
        bad_code, bad_body = await _http_request(
            server,
            "/api/aihead/ensure",
            method="POST",
            headers=headers,
            body=json.dumps(
                {
                    "kind": "pi",
                    "model": "openai/gpt-6.1-sol",
                    "run_config": {
                        "skills": ["ergo", "direct"],
                        "harnesses": {"pi": False},
                    },
                }
            ).encode("utf-8"),
        )
        assert bad_code == 400
        assert "disabled" in bad_body["error"]["message"].lower()
        assert spawned_rpc == []

        # 3. Valid POST /api/aihead/ensure with per-run overrides launches via Core terminal.run
        run_config_payload = {
            "skills": ["ergo", "direct"],
            "harnesses": {"claude": False},
            "models": {"pi": ["openai/gpt-6.1-sol"]},
        }
        ok_code, ok_body = await _http_request(
            server,
            "/api/aihead/ensure",
            method="POST",
            headers=headers,
            body=json.dumps(
                {
                    "kind": "pi",
                    "model": "openai/gpt-6.1-sol",
                    "run_config": run_config_payload,
                }
            ).encode("utf-8"),
        )
        assert ok_code == 200
        assert ok_body["created"] is True
        assert ok_body["state"] == "live"
        assert ok_body["address"] == "aihead-e2e"
    finally:
        await server.stop()

    # Verify terminal.run received HERDR_AIHEAD_RUN_CONFIG and scoped bootstrap prompt.
    # The lifecycle flow also issues a post-spawn terminal.get verification (plan §1.4).
    run_calls = [call for call in spawned_rpc if call["method"] == "terminal.run"]
    assert len(run_calls) == 1
    assert spawned_rpc[0]["method"] == "terminal.run"
    rpc_params = spawned_rpc[0]["params"]
    emitted_env = rpc_params["env"]
    assert RUN_CONFIG_ENV in emitted_env
    parsed_emitted = parse_run_config(emitted_env[RUN_CONFIG_ENV])
    assert parsed_emitted is not None
    assert parsed_emitted.skills == ["ergo", "direct"]
    assert parsed_emitted.harnesses == {"claude": False}
    assert parsed_emitted.models == {"pi": ["openai/gpt-6.1-sol"]}

    argv_joined = " ".join(rpc_params["argv"])
    assert "PER-RUN SCOPE CONSTRAINTS:" in argv_joined
    assert "ergo, direct" in argv_joined
    assert "claude" in argv_joined
    assert RUN_CONFIG_ENV in argv_joined

    # .herdr-master.toml untouched after Cockpit HTTP + ensure_core_aihead
    assert cfg_path.read_bytes() == before_bytes
    assert cfg_path.stat().st_mtime_ns == before_mtime_ns

    # 4. Apply exact emitted HERDR_AIHEAD_RUN_CONFIG to spawned AiHead environment
    emitted_raw = emitted_env[RUN_CONFIG_ENV]
    monkeypatch.setenv(RUN_CONFIG_ENV, emitted_raw)

    # 4a. CLI `catalog available`
    avail_res = runner.invoke(
        catalog_app, ["available", "--project", str(cfg_path), "--json"]
    )
    assert avail_res.exit_code == 0, avail_res.output
    avail_data = json.loads(avail_res.output)
    assert {"claude", "codex"} <= set(avail_data["disabled_harnesses"])
    assert "claude" not in avail_data["modes"]["herdr"]
    assert avail_data["modes"]["herdr"]["pi"]["enabled"] == ["openai/gpt-6.1-sol"]

    # 4b. CLI `catalog triage-models`
    triage_bad = runner.invoke(
        catalog_app,
        ["triage-models", "--harness", "claude", "--project", str(cfg_path), "--json"],
    )
    assert triage_bad.exit_code != 0

    triage_ok = runner.invoke(
        catalog_app,
        ["triage-models", "--harness", "pi", "--project", str(cfg_path), "--json"],
    )
    assert triage_ok.exit_code == 0, triage_ok.output
    assert json.loads(triage_ok.output)["scout_binding"] == "pi:openai/gpt-6.1-sol"

    # 4c. CLI `catalog validate-route` and `catalog proposal`
    squad = Squad()
    council_plan = RoutingPlan(
        workflow="council",
        confidence="high",
        rationale="Multi-agent debate.",
        target_mode="core",
        worker_mode="balanced",
        scout=squad.scout.to_slug(),
        architect=squad.architect.to_slug(),
        reviewer=squad.reviewer.to_slug(),
    ).model_dump_json()
    ergo_plan = RoutingPlan(
        workflow="ergo",
        confidence="high",
        rationale="Standard feature.",
        target_mode="core",
        worker_mode="balanced",
        scout=squad.scout.to_slug(),
        architect="pi:openai/gpt-6.1-sol:medium",
        reviewer="pi:openai/gpt-6.1-sol:medium",
    ).model_dump_json()

    val_bad = runner.invoke(
        catalog_app,
        ["validate-route", "--from-json", "-", "--project", str(cfg_path), "--json"],
        input=council_plan,
    )
    assert val_bad.exit_code == 1
    assert json.loads(val_bad.output)["valid"] is False

    val_ok = runner.invoke(
        catalog_app,
        ["validate-route", "--from-json", "-", "--project", str(cfg_path), "--json"],
        input=ergo_plan,
    )
    assert val_ok.exit_code == 0, val_ok.output
    assert json.loads(val_ok.output)["valid"] is True

    prop_bad = runner.invoke(
        catalog_app,
        ["proposal", "--from-json", "-", "--project", str(cfg_path), "--json"],
        input=council_plan,
    )
    assert prop_bad.exit_code == 1
    assert json.loads(prop_bad.stdout)["gating"]["valid"] is False

    prop_ok = runner.invoke(
        catalog_app,
        ["proposal", "--from-json", "-", "--project", str(cfg_path), "--json"],
        input=ergo_plan,
    )
    assert prop_ok.exit_code == 0, prop_ok.output
    assert json.loads(prop_ok.output)["gating"]["valid"] is True

    # 4d. `run_triage` retries away from disallowed `council` to allowed `direct`
    stage2_prompts: list[str] = []
    calls = 0

    def fake_runner(binding: str, effort: str | None, prompt: str, cwd: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return TriageScoutReport(summary="Small edit").model_dump_json()
        stage2_prompts.append(prompt)
        if calls == 2:
            return council_plan
        return RoutingPlan(
            workflow="direct",
            confidence="high",
            rationale="Direct edit allowed.",
            target_mode="herdr",
            worker_mode="balanced",
            direct_binding="pi:openai/gpt-6.1-sol:medium",
        ).model_dump_json()

    triage_result = run_triage(
        "Update README",
        cwd=project,
        project_path=cfg_path,
        host_harness="pi",
        dry_run=True,
        runner_fn=fake_runner,
    )
    assert triage_result.ok is True
    assert triage_result.retries_used == 1
    assert triage_result.routing_plan is not None
    assert triage_result.routing_plan.workflow == "direct"
    assert "allowed_workflows (per-run): ergo, direct" in stage2_prompts[0]
    assert "claude:" not in stage2_prompts[0]

    # 4e. `resolve_squad` excludes disabled harnesses (claude, codex)
    resolved_squad = resolve_squad(cfg_path, mode="herdr")
    for role in (
        resolved_squad.squad.scout,
        resolved_squad.squad.architect,
        resolved_squad.squad.reviewer,
        *resolved_squad.squad.worker_pool,
    ):
        assert role.kind.value not in {"claude", "codex"}

    # 4f. `launch_core_workflow` & `delegate_core_task` enforce & propagate exact env
    delegated_rpc: list[dict[str, Any]] = []

    async def fake_delegate_terminal_run(
        argv: list[str],
        *,
        cwd: str | None = None,
        name: str | None = None,
        labels: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        parent: str | None = None,
        no_parent: bool = False,
        wait: bool = False,
        timeout: float = 5.0,
        executable: str = "hc",
    ) -> dict[str, Any]:
        delegated_rpc.append({"argv": argv, "env": env, "labels": labels})
        return {"address": "child-e2e", "state": "live"}

    monkeypatch.setattr(core_client, "terminal_run", fake_delegate_terminal_run)
    monkeypatch.setenv("HC_TERMINAL_ID", "aihead-e2e")

    with pytest.raises(core_delegation.CoreDelegationError, match="disabled by active run"):
        await core_delegation.launch_core_workflow(
            "council",
            "Debate design",
            cwd=project,
            harness="pi",
            model="openai/gpt-6.1-sol",
            harness_executable=str(pi_exe),
        )

    wf = await core_delegation.launch_core_workflow(
        "ergo",
        "Implement feature",
        cwd=project,
        harness="pi",
        model="openai/gpt-6.1-sol",
        harness_executable=str(pi_exe),
    )
    assert wf.address == "child-e2e"
    assert delegated_rpc[-1]["env"] == {RUN_CONFIG_ENV: emitted_raw}

    with pytest.raises(core_delegation.CoreDelegationError, match="disabled"):
        await core_delegation.delegate_core_task(
            "Inspect code",
            cwd=project,
            harness="claude",
            model="claude-sonnet-4-6",
            harness_executable=str(pi_exe),
        )

    with pytest.raises(core_delegation.CoreDelegationError, match="not permitted by allowlist"):
        await core_delegation.delegate_core_task(
            "Inspect code",
            cwd=project,
            harness="pi",
            model="openai/gpt-5.4",
            harness_executable=str(pi_exe),
        )

    task_res = await core_delegation.delegate_core_task(
        "Inspect code",
        cwd=project,
        harness="pi",
        model="openai/gpt-6.1-sol",
        harness_executable=str(pi_exe),
    )
    assert task_res.address == "child-e2e"
    assert delegated_rpc[-1]["env"] == {RUN_CONFIG_ENV: emitted_raw}

    # Final immutability check: .herdr-master.toml byte-for-byte & mtime untouched
    assert cfg_path.read_bytes() == before_bytes
    assert cfg_path.stat().st_mtime_ns == before_mtime_ns
