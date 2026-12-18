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
            "herdr-master",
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
    created = service.create_inbox({"kind": "question", "title": "Pick", "body": "Choice", "options": [{"label": "Approve", "value": "yes"}], "recommended": "yes"})
    assert created["options"] == [{"label": "Approve", "value": "yes"}]
    (dropbox / "inbox" / "structured-bad.md").write_text('---\ntitle: Bad recommendation\noptions: [{"label":"Approve","value":"yes"}]\nrecommended: no\n---\n\nChoose\n')
    inbox = asyncio.run(service.list_inbox())
    assert next(item for item in inbox["items"] if item["title"] == "Bad recommendation")["recommended"] is None
    with pytest.raises(ValueError):
        service.create_inbox({"kind": "question", "title": "Bad", "body": "Choice", "options": [{"label": "Approve", "value": "yes"}], "recommended": "no"})
    assert service.create_inbox({"kind": "question", "title": "By label", "body": "Choice", "options": [{"label": "Approve", "value": "yes"}], "recommended": "Approve"})["recommended"] == "Approve"
    inbox = asyncio.run(service.list_inbox())
    assert next(item for item in inbox["items"] if item["id"] == created["id"])["recommended"] == "yes"
    by_title = {item["title"]: item for item in inbox["items"]}
    assert by_title["Need input: deploy?"]["source_terminal"] == "t78"
    assert by_title["Need input: deploy?"]["body"].strip() == "Should we proceed?"
    assert by_title["Done"]["source_role"] == "herdr-master"
    assert by_title["Done"]["body"].strip() == "Build succeeded."


def test_plan_post_cli_writes_mode_0600_dropin(tmp_path):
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
    detail = service.get_plan(plan_id)
    assert detail["title"] == "Auth Refactor"
    assert detail["source_terminal"] == "t78"
    assert detail["views"]["plan"]["content"].strip() == "# Implementation Plan"
    assert detail["views"]["summary"]["content"].strip() == "# Summary"
    assert detail["views"]["spec"]["content"].strip() == "# Spec"
    assert detail["views"]["prompt"]["content"].strip() == "Original user request"
