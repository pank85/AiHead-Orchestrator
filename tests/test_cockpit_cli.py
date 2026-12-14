import re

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
