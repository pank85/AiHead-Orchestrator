import asyncio
import json
import sys

import pytest
from pydantic import ValidationError

from herdr_master.core.config import HerdrMasterConfig
from herdr_master.core.models import PersonaLaunchSpec
from herdr_master.core.persona import (
    PersonaLaunchError, _run_process, compose_persona_request, get_persona_launch,
    reset_persona_launch, resolve_persona_launch, run_persona_oneshot, save_persona_launch,
)


def test_spec_rules():
    assert PersonaLaunchSpec().model_source == "inherit"
    with pytest.raises(ValidationError):
        PersonaLaunchSpec(extra=True)
    with pytest.raises(ValidationError):
        PersonaLaunchSpec(mode="oneshot")
    with pytest.raises(ValidationError):
        PersonaLaunchSpec(model="x")
    spec = PersonaLaunchSpec(model_source="explicit", harness="pi", model="p/m", effort="xhigh")
    assert spec.effort.value == "max"


def test_sidecar_repair_and_permissions(tmp_path):
    assert get_persona_launch("human-architect", persona_dir=tmp_path)["launch_spec"] == PersonaLaunchSpec()
    prompt = tmp_path / "human-architect.md"
    prompt.write_text("unchanged")
    path = tmp_path / "human-architect.launch.json"
    path.write_text('{bad')
    assert get_persona_launch("human-architect", persona_dir=tmp_path)["launch_error"]["code"] == "repairable_persona_launch"
    save_persona_launch("human-architect", {}, persona_dir=tmp_path)
    assert json.loads(path.read_text())["schema_version"] == 1
    assert path.stat().st_mode & 0o777 == 0o600
    assert prompt.read_text() == "unchanged"
    path.write_text('{"schema_version": 2, "launch_spec": {}}')
    assert get_persona_launch("human-architect", persona_dir=tmp_path)["launch_spec"] is None
    reset_persona_launch("human-architect", persona_dir=tmp_path)
    assert not path.exists()
    with pytest.raises(PersonaLaunchError):
        get_persona_launch("../bad", persona_dir=tmp_path)


def test_policy_and_gate():
    spec = PersonaLaunchSpec(mode="oneshot", model_source="explicit", harness="pi", model="provider/model")
    config = HerdrMasterConfig()
    config.models.harnesses["pi"] = False
    with pytest.raises(PersonaLaunchError, match="disabled"):
        resolve_persona_launch("human-architect", spec=spec, config=config)
    config.models.harnesses["pi"] = True
    assert resolve_persona_launch("human-architect", spec=spec, config=config)["kind"] == "pi"
    with pytest.raises(PersonaLaunchError, match="actual calling harness"):
        resolve_persona_launch("human-architect", spec=PersonaLaunchSpec(), config=config)


async def test_runner_caps_and_timeout(tmp_path):
    result = await _run_process([sys.executable, "-c", "import sys; sys.stdin.buffer.read(); sys.stdout.write('a'*300000); sys.stderr.write('err')"], b"prompt", cwd=tmp_path, timeout_s=5)
    assert result["status"] == "completed"
    assert len(result["stdout"]) == 262144 and result["stdout_truncated"]
    assert result["stderr"] == "err" and not result["stderr_truncated"]
    result = await _run_process([sys.executable, "-c", "import time; time.sleep(10)"], b"", cwd=tmp_path, timeout_s=0.1)
    assert result["status"] == "timeout" and result["exit_code"] is None


async def test_unavailable_oneshot(tmp_path):
    spec = PersonaLaunchSpec(mode="oneshot", model_source="explicit", harness="pi", model="p/m")
    with pytest.raises(PersonaLaunchError, match="64 KiB"):
        await run_persona_oneshot("human-architect", spec=spec, config=HerdrMasterConfig(), task="x" * 65536, cwd=tmp_path)


@pytest.mark.parametrize("kind,model,effort,expected,transport", [
    ("pi", "provider/id", "high", ["pi", "--print", "--no-session", "--no-tools", "--no-extensions", "--provider", "provider", "--model", "id", "--thinking", "high", "--"], "argument"),
    ("claude", "model", "medium", ["claude", "--print", "--no-session-persistence", "--tools", "", "--strict-mcp-config", "--disable-slash-commands", "--model", "model", "--effort", "medium"], "stdin"),
    ("agy", "gemini-3.8-flash", "high", ["agy", "--model", "gemini-3.8-flash-high", "--effort", "high", "--print"], "argument"),
    ("codex", "model", None, ["codex", "exec", "--ephemeral", "--sandbox", "read-only", "--model", "model", "-"], "stdin"),
    ("opencode", "provider/id", None, ["opencode", "run", "--model", "provider/id", "--"], "argument"),
    ("hermes", "provider/id", "low", ["hermes", "chat", "--oneshot", "--quiet", "--model", "id", "--provider", "provider", "--reasoning", "low", "--query-file"], "file"),
    ("kilo", "provider/id", None, ["kilo", "run", "--model", "provider/id", "--"], "argument"),
])
async def test_recipes_and_fixture_execution(tmp_path, monkeypatch, kind, model, effort, expected, transport):
    import os
    binary = tmp_path / kind
    output = tmp_path / "capture.json"
    binary.write_text(f"#!{sys.executable}\n" + '''import json, os, sys
args = sys.argv[1:]
prompt = open(args[-1], encoding="utf-8").read() if "--query-file" in args else (sys.stdin.read() if os.environ["TRANSPORT"] == "stdin" else args[-1])
with open(os.environ["CAPTURE"], "w") as f: json.dump({"args": args, "prompt": prompt}, f)
print("out")
print("err", file=sys.stderr)
''')
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("CAPTURE", str(output))
    monkeypatch.setenv("TRANSPORT", transport)
    spec = PersonaLaunchSpec(mode="oneshot", model_source="explicit", harness=kind, model=model, effort=effort)
    route = resolve_persona_launch("human-architect", spec=spec, config=HerdrMasterConfig())
    assert route["argv"] == expected and route["prompt_transport"] == transport
    result = await run_persona_oneshot("human-architect", spec=spec, config=HerdrMasterConfig(), task="--data\nreview", cwd=tmp_path)
    assert (result["status"], result["stdout"], result["stderr"]) == ("completed", "out\n", "err\n")
    capture = json.loads(output.read_text())
    assert "--data\nreview" in capture["prompt"]
    assert capture["args"][:len(expected)-1] == expected[1:]
    if transport == "file":
        assert not os.path.exists(capture["args"][-1])


def test_native_and_allowlists():
    from herdr_master.core.available_models import AvailableModels
    config = HerdrMasterConfig()
    spec = PersonaLaunchSpec()
    for kind, model in [("pi", "provider/id"), ("agy", "flash"), ("claude", "model"), ("opencode", "provider/id")]:
        descriptor = resolve_persona_launch("human-architect", spec=spec, config=config, parent_harness=kind, parent_model=model)
        assert descriptor["mode"] == "native" and descriptor["route_verified"] is False
        explicit = PersonaLaunchSpec(model_source="explicit", harness=kind, model=model)
        assert resolve_persona_launch("human-architect", spec=explicit, config=config, parent_harness=kind, parent_model="other")["model"] == descriptor["model"]
    config.models.available = AvailableModels(native={"pi": []})
    with pytest.raises(PersonaLaunchError, match="denied"):
        resolve_persona_launch("human-architect", spec=spec, config=config, parent_harness="pi", parent_model="provider/id")
    config.models.available = AvailableModels(herdr={"pi": ["other"]})
    explicit = PersonaLaunchSpec(mode="oneshot", model_source="explicit", harness="pi", model="provider/id")
    with pytest.raises(PersonaLaunchError, match="denied"):
        resolve_persona_launch("human-architect", spec=explicit, config=config)
    config.models.available = AvailableModels(herdr={"claude": []})
    assert resolve_persona_launch("human-architect", spec=explicit, config=config)["kind"] == "pi"
    with pytest.raises(PersonaLaunchError, match="match"):
        resolve_persona_launch("human-architect", spec=PersonaLaunchSpec(model_source="explicit", harness="pi", model="p/m"), config=config, parent_harness="claude")
    with pytest.raises(PersonaLaunchError, match="unavailable"):
        resolve_persona_launch("human-architect", spec=PersonaLaunchSpec(mode="oneshot", model_source="explicit", harness="gemini", model="model"), config=config)


async def test_timeout_partial_missing_and_failure(tmp_path, monkeypatch):
    result = await _run_process([sys.executable, "-c", "import time; print('partial',flush=True); time.sleep(10)"], b"", cwd=tmp_path, timeout_s=.2)
    assert result["status"] == "timeout" and result["stdout"] == "partial\n"
    result = await _run_process([sys.executable, "-c", "import sys; sys.exit(7)"], b"", cwd=tmp_path, timeout_s=2)
    assert result["status"] == "failed" and result["exit_code"] == 7
    monkeypatch.setenv("PATH", str(tmp_path))
    spec = PersonaLaunchSpec(mode="oneshot", model_source="explicit", harness="pi", model="p/m")
    result = await run_persona_oneshot("human-architect", spec=spec, config=HerdrMasterConfig(), task="review", cwd=tmp_path)
    assert result["status"] == "unavailable" and result["exit_code"] is None


async def test_cancellation_reaps_process_and_cleans_hermes_file(tmp_path, monkeypatch):
    import os
    binary = tmp_path / "hermes"
    capture = tmp_path / "capture.json"
    binary.write_text(f"#!{sys.executable}\n" + '''import json, os, sys, time
with open(os.environ["CAPTURE"], "w") as f:
    json.dump({"pid": os.getpid(), "query": sys.argv[-1]}, f)
time.sleep(30)
''')
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("CAPTURE", str(capture))
    spec = PersonaLaunchSpec(mode="oneshot", model_source="explicit", harness="hermes", model="p/m")
    running = asyncio.create_task(run_persona_oneshot("human-architect", spec=spec, config=HerdrMasterConfig(), task="review", cwd=tmp_path))
    for _ in range(200):
        if capture.exists() and capture.stat().st_size:
            break
        await asyncio.sleep(.01)
    details = json.loads(capture.read_text())
    assert os.path.exists(details["query"])
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert not os.path.exists(details["query"])
    with pytest.raises(ProcessLookupError):
        os.kill(details["pid"], 0)


def test_oneshot_effort_and_unsafe_ids():
    config = HerdrMasterConfig()
    for kind in ("codex", "opencode", "kilo"):
        spec = PersonaLaunchSpec(mode="oneshot", model_source="explicit", harness=kind, model="p/m", effort="high")
        with pytest.raises(PersonaLaunchError, match="effort"):
            resolve_persona_launch("human-architect", spec=spec, config=config)
    spec = PersonaLaunchSpec(mode="oneshot", model_source="explicit", harness="pi", model="p/-bad")
    with pytest.raises(PersonaLaunchError, match="identifier"):
        resolve_persona_launch("human-architect", spec=spec, config=config)
    spec = PersonaLaunchSpec(mode="oneshot", model_source="explicit", harness="agy", model="gemini-3.8-flash-low", effort="high")
    with pytest.raises(PersonaLaunchError, match="conflicting"):
        resolve_persona_launch("human-architect", spec=spec, config=config)


async def test_timeout_kills_descendant_and_retains_both_streams(tmp_path):
    pidfile = tmp_path / "child.pid"
    code = ("import subprocess,sys,time; "
            "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
            f"open({str(pidfile)!r},'w').write(str(p.pid)); "
            "print('out',flush=True); print('err',file=sys.stderr,flush=True); time.sleep(30)")
    result = await _run_process([sys.executable, "-c", code], b"", cwd=tmp_path, timeout_s=.3)
    assert result["status"] == "timeout" and result["stdout"] == "out\n" and result["stderr"] == "err\n"
    pid = int(pidfile.read_text())
    for _ in range(100):
        status = f"/proc/{pid}/stat"
        try:
            with open(status) as fh:
                if fh.read().split()[2] == "Z":
                    break
        except (FileNotFoundError, ProcessLookupError):
            break
        await asyncio.sleep(.01)
    else:
        pytest.fail("descendant survived process group termination")


async def test_both_stream_truncation(tmp_path):
    script = "import sys; sys.stdout.buffer.write(b'a'*300000); sys.stderr.buffer.write(b'b'*300000)"
    result = await _run_process([sys.executable, "-c", script], b"", cwd=tmp_path, timeout_s=5)
    assert result["status"] == "completed"
    assert result["stdout"] == "a" * 262144 and result["stdout_truncated"]
    assert result["stderr"] == "b" * 262144 and result["stderr_truncated"]


def test_opencode_oneshot_uses_normalized_model():
    from herdr_master.core.available_models import AvailableModels

    config = HerdrMasterConfig()
    spec = PersonaLaunchSpec(
        mode="oneshot", model_source="explicit", harness="opencode", model="openai-codex/gpt-6.1-sol"
    )
    route = resolve_persona_launch("human-architect", spec=spec, config=config)
    assert route["model"] == "openai/gpt-6.1-sol"
    assert route["argv"] == ["opencode", "run", "--model", "openai/gpt-6.1-sol", "--"]

    config.models.available = AvailableModels(herdr={"opencode": ["openai/gpt-6.1-sol"]})
    assert resolve_persona_launch("human-architect", spec=spec, config=config)["model"] == "openai/gpt-6.1-sol"

    config.models.available = AvailableModels(herdr={"opencode": ["openai-codex/gpt-6.1-sol"]})
    with pytest.raises(PersonaLaunchError, match="denied"):
        resolve_persona_launch("human-architect", spec=spec, config=config)


def test_compose_persona_request_uses_persona_dir(tmp_path):
    (tmp_path / "human-architect.md").write_text("custom prompt", encoding="utf-8")
    (tmp_path / "decisions.md").write_text("custom decision", encoding="utf-8")
    request = compose_persona_request("human-architect", "check this", persona_dir=tmp_path)
    assert "custom prompt" in request
    assert "custom decision" in request
    assert "check this" in request
    with pytest.raises(PersonaLaunchError, match="Unknown persona"):
        compose_persona_request("missing", "check this", persona_dir=tmp_path)
    with pytest.raises(PersonaLaunchError, match="64 KiB"):
        compose_persona_request("human-architect", "x" * 65536, persona_dir=tmp_path)


def test_save_persona_launch_tolerates_eperm_and_erofs_on_chmod(tmp_path, monkeypatch):
    import errno
    import os

    for err in (errno.EPERM, errno.EROFS):
        monkeypatch.setattr(os, "chmod", lambda _p, _m, _e=err: (_ for _ in ()).throw(OSError(_e, "nope")))
        saved = save_persona_launch("human-architect", {}, persona_dir=tmp_path)
        assert saved == PersonaLaunchSpec()

    monkeypatch.setattr(os, "chmod", lambda _p, _m: (_ for _ in ()).throw(OSError(errno.EIO, "io")))
    with pytest.raises(OSError) as exc_info:
        save_persona_launch("human-architect", {}, persona_dir=tmp_path)
    assert exc_info.value.errno == errno.EIO


async def test_run_process_cancellation_leaves_no_pending_tasks(tmp_path):
    before = set(asyncio.all_tasks())
    running = asyncio.create_task(
        _run_process([sys.executable, "-c", "import time; time.sleep(30)"], b"data", cwd=tmp_path, timeout_s=30)
    )
    await asyncio.sleep(0.05)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    await asyncio.sleep(0)
    assert set(asyncio.all_tasks()) == before
