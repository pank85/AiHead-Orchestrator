from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from herdr_master.cli.main import aihead_app
from herdr_master.herdr import core_aihead
from herdr_master.pipeline import startup_binding as sb


def _capture(root: Path, *, model="m"):
    cfg = SimpleNamespace(
        ai_head=SimpleNamespace(
            binding=SimpleNamespace(kind="pi", model=model, effort="high"),
            dangerously_skip_permissions=False,
            cwd=None,
            automode=False,
            use_merge_requests=False,
        ),
        ergo=SimpleNamespace(coordinator=None),
    )
    return sb.capture_startup_binding(
        cfg,
        project_root=root,
        resolver=lambda harness, chosen_model, effort: (
            harness or "pi", chosen_model or model, effort or "high"
        ),
    )


def test_ensure_core_aihead_rejects_snapshot_pair_path_and_project_before_core_calls(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    capture = _capture(project)

    class NoCalls:
        calls = []

        async def rpc(self, method, params, *, timeout):
            self.calls.append((method, params))
            raise AssertionError("invalid snapshot must be rejected before Core calls")

    bridge = NoCalls()
    common = {"backend": "core", "cwd": str(project), "bridge": bridge}
    with pytest.raises(core_aihead.CoreAiHeadError, match="given together"):
        import asyncio
        asyncio.run(core_aihead.ensure_core_aihead(**common, snapshot=capture.snapshot))
    with pytest.raises(core_aihead.CoreAiHeadError, match="given together"):
        asyncio.run(core_aihead.ensure_core_aihead(**common, snapshot_path=project / "x"))
    with pytest.raises(core_aihead.CoreAiHeadError, match="project-rooted default"):
        asyncio.run(
            core_aihead.ensure_core_aihead(
                **common, snapshot=capture.snapshot, snapshot_path=Path("relative.json")
            )
        )
    other = _capture(elsewhere)
    with pytest.raises(core_aihead.CoreAiHeadError, match="project"):
        asyncio.run(
            core_aihead.ensure_core_aihead(
                **common,
                snapshot=other.snapshot,
                snapshot_path=sb.default_snapshot_path(project),
            )
        )
    assert bridge.calls == []


def test_ensure_core_aihead_refuses_on_disk_snapshot_mismatch_without_terminal_run(tmp_path):
    import asyncio

    project = tmp_path / "project"
    project.mkdir()
    captured = _capture(project, model="captured")
    on_disk = _capture(project, model="disk")
    path = sb.write_default_startup_binding(project, on_disk.snapshot)

    class NoCalls:
        calls = []

        async def rpc(self, method, params, *, timeout):
            self.calls.append((method, params))
            raise AssertionError("mismatched snapshot must be refused before Core calls")

    bridge = NoCalls()
    with pytest.raises(core_aihead.CoreAiHeadError, match="does not match the captured snapshot"):
        asyncio.run(
            core_aihead.ensure_core_aihead(
                backend="core", cwd=str(project), bridge=bridge,
                snapshot=captured.snapshot, snapshot_path=path,
            )
        )
    assert bridge.calls == []


def test_ensure_core_aihead_exports_absolute_snapshot_path_and_binds_after_get_and_hello(
    monkeypatch, tmp_path
):
    import asyncio

    project = tmp_path / "project"
    project.mkdir()
    captured = _capture(project)
    path = sb.write_default_startup_binding(project, captured.snapshot)
    binding = SimpleNamespace(kind=SimpleNamespace(value="pi"), model="m", effort="high")
    cfg = SimpleNamespace(
        ai_head=SimpleNamespace(
            binding=binding, automode=False, use_merge_requests=False,
            dangerously_skip_permissions=False,
        )
    )
    events = []

    class Bridge:
        async def list_terminals(self, all_terminals=True):
            events.append("list")
            return {"terminals": []}

        async def rpc(self, method, params, *, timeout):
            events.append(method)
            if method == "terminal.run":
                self.params = params
                return {"address": "head", "state": "live"}
            if method == "terminal.get":
                return {
                    "address": "head", "state": "live", "created_ms": 42,
                    "parent": None, "labels": self.params["labels"],
                }
            if method == "hello":
                return {"generation": 3, "version": "v", "core": {"id": "core-id", "name": "core"}}
            raise AssertionError(method)

    bridge = Bridge()
    monkeypatch.setattr(core_aihead, "load_project_config", lambda *_a, **_k: cfg)
    monkeypatch.setattr(core_aihead, "load_active_run_config", lambda: None)
    monkeypatch.setattr(core_aihead, "load_effective_models_state", lambda *_a, **_k: SimpleNamespace(
        available=object(), disabled_harnesses=set()
    ))
    monkeypatch.setattr(core_aihead, "get_harness", lambda _kind: SimpleNamespace(
        kind="pi", supports_core=True,
        core=SimpleNamespace(head_supported=True, prompt_delivery="argv"),
    ))
    monkeypatch.setattr(core_aihead, "supported_harnesses", lambda **_k: {"pi"})
    monkeypatch.setattr(core_aihead, "core_allowlist_for_harness", lambda *_a, **_k: None)
    monkeypatch.setattr(core_aihead, "effective_launch_model", lambda _k, model, _e: model)
    monkeypatch.setattr(core_aihead, "build_core_aihead_prompt", lambda **_k: "prompt")

    async def same_host(*_a, **_k):
        return True

    monkeypatch.setattr(core_aihead, "_bridge_confirms_same_host_os", same_host)
    result = asyncio.run(
        core_aihead.ensure_core_aihead(
            backend="core", cwd=str(project), kind="pi", model="m", effort="high",
            use_merge_requests=False, bridge=bridge, harness_executable="/bin/pi",
            snapshot=captured.snapshot, snapshot_path=path,
        )
    )
    assert bridge.params["env"][sb.STARTUP_BINDING_ENV] == str(path.resolve())
    assert Path(bridge.params["env"][sb.STARTUP_BINDING_ENV]).is_absolute()
    assert events == ["list", "terminal.run", "terminal.get", "hello"]
    assert result.binding["core_id"] == "core-id"
    assert sb.parse_startup_binding(path)["head"]["address"] == "head"


def test_ensure_core_aihead_reuses_matching_head_without_terminal_run(monkeypatch, tmp_path):
    import asyncio
    import hashlib
    import json

    project = tmp_path / "project"
    project.mkdir()
    captured = _capture(project)
    path = sb.write_default_startup_binding(project, captured.snapshot)
    binding = SimpleNamespace(kind=SimpleNamespace(value="pi"), model="m", effort="high")
    cfg = SimpleNamespace(ai_head=SimpleNamespace(binding=binding, automode=False))
    project_digest = hashlib.sha256(str(project).encode("utf-8")).hexdigest()
    labels = {
        "aihead.role": "head",
        "aihead.project": project_digest,
        "aihead.binding.harness": captured.snapshot["coordinator"]["harness"],
        "aihead.binding.model": captured.snapshot["coordinator"]["model"],
        "aihead.binding.effort": captured.snapshot["coordinator"]["effort"] or "absent",
    }
    digest = project_digest[:24]
    events = []

    class Bridge:
        async def list_terminals(self, all_terminals=True):
            events.append("list")
            return {"terminals": [{
                "address": "head", "name": f"aihead-{digest}", "state": "live",
                "created_ms": 42, "labels": labels,
            }]}

        async def rpc(self, method, params, *, timeout):
            events.append(method)
            if method == "hello":
                return {"generation": 3, "version": "v", "core": {"id": "core-id", "name": "core"}}
            raise AssertionError(f"unexpected RPC {method}")

    bridge = Bridge()
    monkeypatch.setattr(core_aihead, "load_project_config", lambda *_a, **_k: cfg)
    monkeypatch.setattr(core_aihead, "load_active_run_config", lambda: None)
    monkeypatch.setattr(core_aihead, "load_effective_models_state", lambda *_a, **_k: SimpleNamespace(
        available=object(), disabled_harnesses=set()
    ))
    labels["aihead.binding.model"] = "different-model"
    with pytest.raises(core_aihead.CoreAiHeadError, match="different startup binding"):
        asyncio.run(
            core_aihead.ensure_core_aihead(
                backend="core", cwd=str(project), bridge=bridge,
                snapshot=captured.snapshot, snapshot_path=path,
            )
        )
    assert events == ["list"]
    labels["aihead.binding.model"] = captured.snapshot["coordinator"]["model"]
    events.clear()
    result = asyncio.run(
        core_aihead.ensure_core_aihead(
            backend="core", cwd=str(project), bridge=bridge,
            snapshot=captured.snapshot, snapshot_path=path,
        )
    )
    assert result.address == "head" and result.created is False
    assert result.binding["core_id"] == "core-id"
    assert events == ["list", "hello"]
    assert sb.parse_startup_binding(path)["head"]["address"] == "head"

    document = json.loads(path.read_text(encoding="utf-8"))
    document["head"]["address"] = "other-head"
    document = sb._with_digest(sb._snapshot_payload(document))
    path.write_text(json.dumps(document) + "\n", encoding="utf-8")
    path.chmod(0o600)
    events.clear()
    with pytest.raises(core_aihead.CoreAiHeadError, match="already bound to a different head"):
        asyncio.run(
            core_aihead.ensure_core_aihead(
                backend="core", cwd=str(project), bridge=bridge,
                snapshot=captured.snapshot, snapshot_path=path,
            )
        )
    assert events == ["list"]


def test_head_and_standalone_aihead_pass_frozen_capture_tuple(monkeypatch, tmp_path):
    from herdr_master.cli import main

    root = tmp_path / "project"
    root.mkdir()
    capture = _capture(root, model="model-x")
    snapshot = capture.snapshot
    snapshot_path = sb.default_snapshot_path(root)
    calls = []
    config = SimpleNamespace(
        ai_head=SimpleNamespace(dangerously_skip_permissions=False, cwd=None)
    )
    monkeypatch.setattr(main, "load_effective_project_config", lambda *_a, **_k: config)
    monkeypatch.setattr(main, "_effective_aihead_cwd", lambda *_a: root)
    monkeypatch.setattr(sb, "capture_startup_binding", lambda *_a, **_k: capture)

    async def ensure(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(state="live", address="head", created=True)

    monkeypatch.setattr(core_aihead, "ensure_core_aihead", ensure)
    runner = CliRunner()
    for args in (
        ["head", "--no-attach", "--cwd", str(root)],
        ["--tui", "--no-attach", "--cwd", str(root)],
    ):
        result = runner.invoke(aihead_app, args)
        assert result.exit_code == 0, result.output
    assert len(calls) == 2
    assert sb.parse_startup_binding(snapshot_path)["coordinator"] == snapshot["coordinator"]
    for kwargs in calls:
        assert kwargs["snapshot"] is snapshot
        assert kwargs["snapshot_path"] == snapshot_path
        assert kwargs["cwd"] == str(root)
