import re

import pytest
from typer.testing import CliRunner

from herdr_master.cli import cockpit
from herdr_master.cli.main import aihead_app


def test_cockpit_registered_in_both_groups():
    runner = CliRunner()
    for args in (["cockpit", "--help"], ["core", "cockpit", "--help"]):
        result = runner.invoke(aihead_app, args)
        assert result.exit_code == 0
        plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
        assert "allow" in plain and "remote" in plain


def test_remote_binding_fails_closed():
    result = CliRunner().invoke(aihead_app, ["cockpit", "--host", "0.0.0.0", "--no-open"])
    assert result.exit_code != 0
    assert "Remote binding requires" in result.output


def test_mocked_startup(monkeypatch):
    seen = []

    class Server:
        def __init__(self, config):
            self.port = 12345
            seen.append(config)

        async def start(self):
            seen.append("started")

        async def stop(self):
            seen.append("stopped")

    class Event:
        def set(self):
            pass

        async def wait(self):
            pass

    monkeypatch.setattr(cockpit, "CockpitServer", Server)
    monkeypatch.setattr(cockpit.asyncio, "Event", Event)
    monkeypatch.setattr(cockpit.webbrowser, "open", lambda url: seen.append(url))
    result = CliRunner().invoke(aihead_app, ["cockpit", "--port", "0", "--token", "secret"])
    assert result.exit_code == 0, result.exception
    assert "http://127.0.0.1:12345/?token=secret" in result.output
    assert "http://127.0.0.1:12345/?token=secret" in seen
    assert seen[-1] == "stopped"


def test_inbox_post_cli_writes_mode_0600_dropin(tmp_path):
    import asyncio
    from pathlib import Path

    from herdr_master.cockpit.services import CockpitServices

    dropbox = tmp_path / "dropbox"
    runner = CliRunner()
    result = runner.invoke(
        aihead_app,
        [
            "cockpit",
            "inbox-post",
            "--kind",
            "question",
            "--title",
            "Need input: deploy?",
            "--body",
            "Should we proceed?",
            "--option", "Yes",
            "-o", "No",
            "--recommended", "Yes",
            "--name",
            "aihead-demo",
            "--dropbox-dir",
            str(dropbox),
        ],
        env={"HC_TERMINAL_ID": "t78"},
    )
    assert result.exit_code == 0, result.output
    written = Path(result.output.strip())
    assert written.is_file()
    assert written.parent == dropbox / "inbox"
    assert written.stat().st_mode & 0o777 == 0o600
    assert written.parent.stat().st_mode & 0o777 == 0o700
    bad = runner.invoke(aihead_app, ["cockpit", "inbox-post", "--title", "X", "--body", "Y", "-o", "Yes", "--recommended", "No", "--dropbox-dir", str(dropbox)])
    assert bad.exit_code != 0

    body_file = tmp_path / "update.md"
    body_file.write_text("Build succeeded.\n", encoding="utf-8")
    result2 = runner.invoke(
        aihead_app,
        [
            "cockpit",
            "inbox-post",
            "--kind",
            "update",
            "--title",
            "Done",
            "--body-file",
            str(body_file),
            "--role",
            "worker",
            "--dropbox-dir",
            str(dropbox),
        ],
    )
    assert result2.exit_code == 0, result2.output

    class Bridge:
        async def list_terminals(self, *, all_terminals=False):
            return {"terminals": []}

    service = CockpitServices(project_root=tmp_path, bridge=Bridge(), dropbox_dir=dropbox)
    inbox = asyncio.run(service.list_inbox())
    assert inbox["unread_count"] == 2
    question = next(item for item in inbox["items"] if item["title"] == "Need input: deploy?")
    assert question["options"] == ["Yes", "No"]
    assert question["recommended"] == "Yes"
    (dropbox / "inbox" / "structured.md").write_text('---\ntitle: Structured\noptions: [{"label":"Approve","value":"yes"}]\nrecommended: yes\n---\n\nChoose\n')
    inbox = asyncio.run(service.list_inbox())
    structured = next(item for item in inbox["items"] if item["title"] == "Structured")
    assert structured["options"] == [{"label": "Approve", "value": "yes"}]
    assert structured["recommended"] == "yes"
    created = asyncio.run(
        service.create_inbox(
            {
                "kind": "question",
                "title": "Pick",
                "body": "Choice",
                "options": [{"label": "Approve", "value": "yes"}],
                "recommended": "yes",
            }
        )
    )
    assert created["options"] == [{"label": "Approve", "value": "yes"}]
    (dropbox / "inbox" / "structured-bad.md").write_text(
        '---\ntitle: Bad recommendation\n'
        'options: [{"label":"Approve","value":"yes"}]\n'
        "recommended: no\n---\n\nChoose\n"
    )
    inbox = asyncio.run(service.list_inbox())
    bad_rec = next(item for item in inbox["items"] if item["title"] == "Bad recommendation")
    assert bad_rec["recommended"] is None
    with pytest.raises(ValueError):
        asyncio.run(
            service.create_inbox(
                {
                    "kind": "question",
                    "title": "Bad",
                    "body": "Choice",
                    "options": [{"label": "Approve", "value": "yes"}],
                    "recommended": "no",
                }
            )
        )
    by_label = asyncio.run(
        service.create_inbox(
            {
                "kind": "question",
                "title": "By label",
                "body": "Choice",
                "options": [{"label": "Approve", "value": "yes"}],
                "recommended": "Approve",
            }
        )
    )
    assert by_label["recommended"] == "Approve"
    inbox = asyncio.run(service.list_inbox())
    assert next(item for item in inbox["items"] if item["id"] == created["id"])["recommended"] == "yes"
    by_title = {item["title"]: item for item in inbox["items"]}
    assert by_title["Need input: deploy?"]["source_terminal"] == "t78"
    assert by_title["Need input: deploy?"]["body"].strip() == "Should we proceed?"
    assert by_title["Done"]["source_role"] == "worker"
    assert by_title["Done"]["body"].strip() == "Build succeeded."


def test_plan_post_cli_writes_mode_0600_dropin(tmp_path):
    import asyncio
    from pathlib import Path

    from herdr_master.cockpit.services import CockpitServices

    dropbox = tmp_path / "dropbox"
    plan_file = tmp_path / "plan.md"
    summary_file = tmp_path / "summary.md"
    spec_file = tmp_path / "spec.md"
    prompt_file = tmp_path / "prompt.md"
    plan_file.write_text("# Implementation Plan\n", encoding="utf-8")
    summary_file.write_text("# Summary\n", encoding="utf-8")
    spec_file.write_text("# Spec\n", encoding="utf-8")
    prompt_file.write_text("Original user request\n", encoding="utf-8")

    runner = CliRunner()
    result = runner.invoke(
        aihead_app,
        [
            "cockpit",
            "plan-post",
            "--title",
            "Auth Refactor",
            "--plan",
            str(plan_file),
            "--summary",
            str(summary_file),
            "--spec",
            str(spec_file),
            "--prompt",
            str(prompt_file),
            "--status",
            "pending",
            "--dropbox-dir",
            str(dropbox),
        ],
        env={"HC_TERMINAL_ID": "t78"},
    )
    assert result.exit_code == 0, result.output
    written = Path(result.output.strip())
    assert written.is_file()
    assert written.parent == dropbox / "plans"
    assert written.stat().st_mode & 0o777 == 0o600

    service = CockpitServices(project_root=tmp_path, bridge=None, dropbox_dir=dropbox)
    plan_id = f"drop:{written.stem}"
    detail = asyncio.run(service.get_plan(plan_id))
    assert detail["title"] == "Auth Refactor"
    assert detail["source_terminal"] == "t78"
    assert detail["source_name"] == ""
    assert detail["views"]["plan"]["content"].strip() == "# Implementation Plan"
    assert detail["views"]["summary"]["content"].strip() == "# Summary"
    assert detail["views"]["spec"]["content"].strip() == "# Spec"
    assert detail["views"]["prompt"]["content"].strip() == "Original user request"


def test_plan_post_cli_metadata_and_terminal_enrichment(tmp_path):
    import asyncio
    from pathlib import Path

    from herdr_master.cockpit.services import CockpitServices

    dropbox = tmp_path / "dropbox"
    plan_file = tmp_path / "plan.md"
    plan_file.write_text("# Plan Body\n", encoding="utf-8")

    runner = CliRunner()
    # 1. Explicit metadata + inline prompt/summary text via CLI options
    res_explicit = runner.invoke(
        aihead_app,
        [
            "cockpit",
            "plan-post",
            "--title",
            "Explicit Metadata Plan",
            "--plan",
            str(plan_file),
            "--name",
            "AiHead Lead",
            "--persona",
            "human-architect",
            "--harness",
            "agy",
            "--model",
            "gemini-3-pro",
            "--effort",
            "high",
            "--prompt-text",
            "Polish Cockpit UX",
            "--summary-text",
            "Approved architecture choices",
            "--dropbox-dir",
            str(dropbox),
        ],
        env={"HC_TERMINAL_ID": "t90"},
    )
    assert res_explicit.exit_code == 0, res_explicit.output
    explicit_path = Path(res_explicit.output.strip())

    # 2. Minimal plan-post with only --terminal; metadata should be enriched from live terminal
    res_minimal = runner.invoke(
        aihead_app,
        [
            "cockpit",
            "plan-post",
            "--title",
            "Enriched Plan",
            "--plan",
            str(plan_file),
            "--dropbox-dir",
            str(dropbox),
        ],
        env={"HC_TERMINAL_ID": "t2r3"},
    )
    assert res_minimal.exit_code == 0, res_minimal.output
    minimal_path = Path(res_minimal.output.strip())

    class _FakeBridge:
        async def list_terminals(self, *, all_terminals: bool = False):
            return {
                "terminals": [
                    {
                        "address": "t2r3",
                        "name": "aihead-orch",
                        "labels": {
                            "aihead.name": "Orchestrator Head",
                            "aihead.binding.harness": "pi",
                            "aihead.binding.model": "gpt-6.1-sol",
                            "aihead.binding.effort": "medium",
                            "aihead.persona": "human-architect",
                        },
                    }
                ]
            }

    service = CockpitServices(project_root=tmp_path, bridge=_FakeBridge(), dropbox_dir=dropbox)

    explicit_detail = asyncio.run(service.get_plan(f"drop:{explicit_path.stem}"))
    assert explicit_detail["source_name"] == "AiHead Lead"
    assert explicit_detail["persona"] == "human-architect"
    assert explicit_detail["harness"] == "agy"
    assert explicit_detail["model"] == "gemini-3-pro"
    assert explicit_detail["effort"] == "high"
    assert explicit_detail["views"]["prompt"]["content"] == "Polish Cockpit UX"
    assert explicit_detail["views"]["summary"]["content"] == "Approved architecture choices"

    minimal_detail = asyncio.run(service.get_plan(f"drop:{minimal_path.stem}"))
    assert minimal_detail["source_name"] == "Orchestrator Head"
    assert minimal_detail["harness"] == "pi"
    assert minimal_detail["model"] == "gpt-6.1-sol"
    assert minimal_detail["effort"] == "medium"
    assert minimal_detail["persona"] == "human-architect"

    listing = asyncio.run(service.list_plans())
    by_title = {p["title"]: p for p in listing["plans"]}
    assert by_title["Enriched Plan"]["harness"] == "pi"
    assert by_title["Enriched Plan"]["model"] == "gpt-6.1-sol"
    assert by_title["Explicit Metadata Plan"]["has_prompt"] is True
    assert by_title["Explicit Metadata Plan"]["has_summary"] is True
    assert by_title["Enriched Plan"]["has_prompt"] is False


@pytest.mark.parametrize(
    ("extra_args", "expected_cmd"),
    [
        ([], None),
        (["--ssh", "alice@devbox"], ("ssh", "-T", "--", "alice@devbox", "hc", "connect")),
        (
            ["--ssh", "devbox", "--session", "work"],
            ("ssh", "-T", "--", "devbox", "hc", "connect", "--session", "work"),
        ),
        (["--wsl", "Ubuntu-24.04"], ("wsl.exe", "-d", "Ubuntu-24.04", "--", "hc", "connect")),
        (
            ["--wsl", "Ubuntu", "--session", "dev"],
            ("wsl.exe", "-d", "Ubuntu", "--", "hc", "connect", "--session", "dev"),
        ),
        (
            ["--via", "fly ssh console -a myapp --pty=false -C"],
            ("fly", "ssh", "console", "-a", "myapp", "--pty=false", "-C", "hc connect"),
        ),
        (
            ["--via", "docker exec -i mybox hc connect"],
            ("docker", "exec", "-i", "mybox", "hc", "connect"),
        ),
        (
            ["--via", "docker exec -i mybox hc connect", "--session", "s1"],
            ("docker", "exec", "-i", "mybox", "hc", "connect", "--session", "s1"),
        ),
    ],
)
def test_cockpit_cli_target_flags(monkeypatch, extra_args, expected_cmd):
    configs = []

    class Server:
        def __init__(self, config):
            self.port = 12345
            configs.append(config)

        async def start(self):
            pass

        async def stop(self):
            pass

    class Event:
        def set(self):
            pass

        async def wait(self):
            pass

    monkeypatch.setattr(cockpit, "CockpitServer", Server)
    monkeypatch.setattr(cockpit.asyncio, "Event", Event)
    result = CliRunner().invoke(
        aihead_app,
        ["cockpit", "--port", "0", "--token", "secret", "--no-open", *extra_args],
    )
    assert result.exit_code == 0, result.output
    assert len(configs) == 1
    assert configs[0].connect_command == expected_cmd


@pytest.mark.parametrize(
    ("bad_args", "expected_msg"),
    [
        (["--ssh", "box", "--wsl", "Ubuntu"], "at most one"),
        (["--via", "ssh box", "--ssh", "box"], "at most one"),
        (["--ssh", "box", "--socket", "/tmp/a.sock"], "cannot be combined"),
        (["--ssh", "   "], "non-empty"),
        (["--wsl", ""], "non-empty"),
        (["--via", "   "], "non-empty"),
    ],
)
def test_cockpit_cli_target_flag_validation(bad_args, expected_msg):
    result = CliRunner().invoke(
        aihead_app,
        ["cockpit", "--port", "0", "--token", "secret", "--no-open", *bad_args],
    )
    assert result.exit_code != 0
    assert expected_msg in result.output


@pytest.mark.parametrize("platform_name", ["darwin", "win32"])
@pytest.mark.parametrize("subcmd", ["install", "status", "start", "stop", "restart", "logs"])
def test_cockpit_service_subcommands_gated_on_non_linux(monkeypatch, platform_name, subcmd):
    monkeypatch.setattr(cockpit.sys, "platform", platform_name)

    def fail_run(*_args, **_kwargs):
        raise AssertionError("systemctl must not be invoked on non-Linux platforms")

    monkeypatch.setattr(cockpit.subprocess, "run", fail_run)
    result = CliRunner().invoke(aihead_app, ["cockpit", "service", subcmd])
    assert result.exit_code != 0
    assert "only supported on Linux" in result.output
    expected_label = "macOS" if platform_name == "darwin" else "Windows"
    assert expected_label in result.output
