import ast
import asyncio
import base64
import json
import os
import random
import shutil
import subprocess
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from herdr_master.cockpit.core_bridge import (
    CockpitError,
    CoreBridge,
    _resolve_executable,
    resolve_cockpit_socket,
)
from herdr_master.cockpit.services import (
    _UNIX_BROWSE_LIST_SCRIPT,
    _UNIX_CANONICALIZE_SCRIPT,
    _UNIX_SYMLINK_CHECK_SCRIPT,
    MAX_ARTIFACT_BYTES,
    MAX_BROWSE_ENTRIES,
    CockpitServices,
)


def test_resolve_executable_falls_back_only_for_executable_hc(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("HOME", str(tmp_path))
    hc = tmp_path / ".local" / "bin" / "hc"
    hc.parent.mkdir(parents=True)
    hc.write_text("#!/bin/sh\n")
    assert _resolve_executable("hc") == "hc"
    hc.chmod(0o755)
    assert _resolve_executable("hc") == str(hc)
    assert _resolve_executable("other") == "other"
    monkeypatch.setenv("PATH", str(hc.parent))
    assert _resolve_executable("hc") == str(hc)


@pytest.mark.asyncio
async def test_put_file_private_sanitized_and_size(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "herdr_master.cockpit.core_bridge.resolve_cockpit_socket",
        lambda *args, **kwargs: SimpleNamespace(socket_path=tmp_path / "core.sock"),
    )
    bridge = CoreBridge(socket_path=tmp_path / "core.sock")
    seen = {}

    class FakeClient:
        connected = True

        async def terminal_put(self, terminal, name, data):
            seen.update(terminal=terminal, name=name, data=data)
            return {"path": f"/remote/{name}", "bytes": len(data)}

        async def aclose(self):
            pass

    monkeypatch.setattr(bridge, "_open", AsyncMock(return_value=FakeClient()))
    result = await bridge.put_file("t1", "../../image.png", b"image")
    assert result == {"path": "/remote/image.png", "filename": "image.png", "size": 5}
    assert seen == {"terminal": "t1", "name": "image.png", "data": b"image"}
    with pytest.raises(CockpitError) as error:
        await bridge.put_file("t1", "x", b"x" * (10 * 1024 * 1024 + 1))
    assert error.value.status_code == 413


@pytest.mark.asyncio
async def test_put_file_parses_json_stdout_path(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "herdr_master.cockpit.core_bridge.resolve_cockpit_socket",
        lambda *args, **kwargs: SimpleNamespace(socket_path=tmp_path / "core.sock"),
    )
    bridge = CoreBridge(socket_path=tmp_path / "core.sock")
    expected_path = "/home/pank/.local/state/herdr-core/default/files/t78/foo.png"

    class FakeClient:
        connected = True

        async def terminal_put(self, terminal, name, data):
            assert (terminal, name, data) == ("t78", "foo.png", b"hi")
            return {"bytes": 2, "path": expected_path}

        async def aclose(self):
            pass

    monkeypatch.setattr(bridge, "_open", AsyncMock(return_value=FakeClient()))
    result = await bridge.put_file("t78", "foo.png", b"hi")
    assert result == {"path": expected_path, "filename": "foo.png", "size": 2}


@pytest.mark.parametrize("docker", [False, True])
def test_list_folders(tmp_path, monkeypatch, docker):
    is_file = Path.is_file
    monkeypatch.setattr(
        Path, "is_file", lambda path: docker if path == Path("/.dockerenv") else is_file(path)
    )
    project = Path("/data/home") if docker else tmp_path
    cfg = SimpleNamespace(
        projects=SimpleNamespace(
            default_folder="~/default",
            favorites=[SimpleNamespace(path="~/favorite"), SimpleNamespace(path="~/favorite")],
        )
    )
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config", lambda _: cfg
    )
    machine_exec = AsyncMock(
        return_value=_exec_reply_text("Linux x86_64\n/host/home\n")
    )
    bridge = SimpleNamespace(
        socket_path=Path("/core.sock"),
        machine_exec=machine_exec,
        list_terminals=AsyncMock(
            return_value={
                "terminals": [
                    {"cwd": "/one"},
                    {"cwd": "/one"},
                    {"cwd": "/two"},
                    {},
                ]
            }
        ),
    )
    home = Path("/host/home") if docker else Path.home()
    service = CockpitServices(project_root=project, bridge=bridge)
    result = asyncio.run(service.list_folders())
    assert result == {
        "default_folder": str(home / "default"),
        "shell_default_folder": str(home / "default"),
        "favorites": [str(home / "favorite")],
        "recent": ["/one", "/two"],
    }
    bridge.list_terminals.assert_awaited_once_with(all_terminals=False)
    assert machine_exec.await_count == (2 if docker else 0)
    cfg.projects.default_folder = None
    cfg.projects.favorites = []
    result = asyncio.run(service.list_folders())
    assert result["default_folder"] == ("" if docker else str(project.resolve()))
    assert result["shell_default_folder"] == result["default_folder"]
    assert machine_exec.await_count == (2 if docker else 0)


def test_list_folders_remote_windows_without_docker(tmp_path, monkeypatch):
    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    cfg = SimpleNamespace(
        projects=SimpleNamespace(
            default_folder="~/work",
            favorites=[SimpleNamespace(path="~/repos/app"), SimpleNamespace(path="D:\\code")],
        )
    )
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config", lambda _: cfg
    )

    async def fake_exec(*, argv=None, **_kwargs):
        if argv and argv[0] == "sh":
            raise CockpitError("sh not found", status_code=502, code="core_rpc_error")
        return _exec_reply_text("Windows_NT\r\nC:\\Users\\alice\r\nAMD64\r\n")

    bridge = SimpleNamespace(
        is_remote=True,
        socket_path=None,
        machine_exec=AsyncMock(side_effect=fake_exec),
        list_terminals=AsyncMock(return_value={"terminals": [{"cwd": "C:\\Users\\alice\\work"}]}),
    )
    service = CockpitServices(project_root=tmp_path, bridge=bridge)
    result = asyncio.run(service.list_folders())
    assert result == {
        "default_folder": "C:\\Users\\alice\\work",
        "shell_default_folder": "C:\\Users\\alice\\work",
        "favorites": ["C:\\Users\\alice\\repos\\app", "D:\\code"],
        "recent": ["C:\\Users\\alice\\work"],
    }


def test_launcher_merge_request_checkbox_visibility_and_payload():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the Cockpit launcher JavaScript")
    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    source = app.read_text()
    update = source[
        source.index("function updateLauncher() {") : source.index(
            "$('#spawn-form').elements.harness.onchange="
        )
    ]
    submit = (
        source[source.index("$('#spawn-form').onsubmit=async e=>{") :].split("\n};", 1)[0]
        + "\n};\n"
    )
    script = """
const assert = require('node:assert/strict');
const dom = {};
const $ = key => dom[key] ??= {};
const form = $('#spawn-form');
form.elements = Object.fromEntries(
  (
    'terminal_type skill cwd name harness effort model_select intent ' +
    'automode use_merge_requests allow_standalone'
  ).split(' ')
    .map(key => [key, {value: ''}])
);
$('#spawn-dialog').close = () => {};
const state = {skills: []}, setSpawnError = message => {if (message) throw Error(message);};
const updateLauncherEffort = () => {};
const updateLauncherModels = () => {};
const suggestSessionName = () => {};
const notice = () => {}, refreshFleet = async () => {};
const calls = [];
const api = async (path, method, data) => {calls.push({path, method, data}); return {};};
""" + update + submit + """
(async () => {
  form.elements.terminal_type.value = 'agent';
  form.elements.skill.value = 'aihead';
  updateLauncher();
  assert.equal($('#spawn-merge-requests').hidden, false);
  for (const checked of [true, false]) {
    form.elements.use_merge_requests.checked = checked;
    await form.onsubmit({currentTarget: form, preventDefault() {}});
    assert.equal(calls.at(-1).path, '/api/aihead/ensure');
    assert.equal(calls.at(-1).data.use_merge_requests, checked);
  }
  for (const skill of ['ergo', '']) {
    form.elements.skill.value = skill;
    updateLauncher();
    assert.equal($('#spawn-merge-requests').hidden, true);
    await form.onsubmit({currentTarget: form, preventDefault() {}});
    assert.equal(calls.at(-1).path, skill ? '/api/workflows/launch' : '/api/agents/launch');
    assert.equal(Object.hasOwn(calls.at(-1).data, 'use_merge_requests'), false);
  }
  form.elements.terminal_type.value = 'shell';
  form.elements.skill.value = 'aihead';
  updateLauncher();
  assert.equal($('#spawn-merge-requests').hidden, true);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, "-e", script], text=True, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_launcher_working_folder_prefill():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the Cockpit launcher JavaScript")
    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    load_folders = app.read_text().split("async function loadFolders(", 1)[1].split("\n}\n", 1)[0]
    script = "async function loadFolders(" + load_folders + "\n}\n" + """
const assert = require('node:assert/strict');
const cwd = {value: ''}, skill = {value: ''}, terminal_type = {value: ''};
const buttons = [], options = [];
const dom = {
  '#spawn-form': {elements: {cwd, skill, terminal_type}},
  '#folder-chips': {replaceChildren: () => {buttons.length = 0;}, append: b => buttons.push(b)},
  '#folder-options': {replaceChildren: () => {options.length = 0;}, append: o => options.push(o)},
};
const $ = selector => dom[selector];
const text = () => ({}), suggestSessionName = () => {}, updateLauncher = () => {};
const Option = class {constructor(label, value) {this.value = value;}};
let data = {default_folder: '', shell_default_folder: ''};
const api = async () => data;
function choose(type) {terminal_type.value = type; terminal_type.onchange();}
async function test() {
  await loadFolders();
  assert.equal(cwd.value, '');
  choose('agent');
  assert.equal(cwd.value, '');
  data = {
    default_folder: '/host/agent', shell_default_folder: '/host/shell',
    favorites: ['/host/fav'], recent: ['/host/recent', '/host/fav'],
  };
  await loadFolders();
  assert.equal(cwd.value, '/host/agent');
  choose('shell');
  assert.equal(cwd.value, '/host/shell');
  assert.deepEqual(options.map(x => x.value), ['/host/fav', '/host/recent']);
  buttons[1].onclick();
  choose('agent');
  skill.value = 'aihead';
  skill.onchange();
  assert.equal(cwd.value, '/host/recent');
  await loadFolders();
  cwd.value = '/host/typed';
  cwd.oninput();
  choose('shell');
  assert.equal(cwd.value, '/host/typed');
}
test().catch(error => { console.error(error); process.exitCode = 1; });
"""
    timeout = 60
    try:
        result = subprocess.run(
            [node, "-e", script], text=True, capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"Node.js did not finish the Cockpit launcher working-folder checks within {timeout}s",
            pytrace=False,
        )
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_launch_agent_uses_core_argv_without_a_skill(tmp_path, monkeypatch):
    monkeypatch.setattr(
        'herdr_master.cockpit.services.load_effective_project_config',
        lambda _: SimpleNamespace(ai_head=SimpleNamespace(binding=SimpleNamespace(kind='pi'))),
    )
    bridge = SimpleNamespace(run_terminal=AsyncMock(return_value={'address': 't1'}))
    service = CockpitServices(project_root=tmp_path, bridge=bridge)
    host_executable = AsyncMock(return_value='/home/operator/.local/bin/pi')
    monkeypatch.setattr(service, '_resolve_host_harness_executable', host_executable)

    result = await service.launch_agent(cwd='/host/project', name='agent-project')
    assert result == {'address': 't1'}
    host_executable.assert_awaited_once_with('pi')
    bridge.run_terminal.assert_awaited_once_with(
        argv=['/home/operator/.local/bin/pi'], cwd='/host/project', name='agent-project'
    )

    await service.launch_agent(harness='pi', model='provider/model', effort='high')
    bridge.run_terminal.assert_awaited_with(
        argv=['/home/operator/.local/bin/pi', '--provider', 'provider', '--model', 'model',
              '--thinking', 'high'],
        cwd=None,
        name=None,
    )
    with pytest.raises(ValueError, match='does not support effort without a skill'):
        await service.launch_agent(harness='claude', effort='high')
    with pytest.raises(ValueError, match='permission-bypass'):
        await service.launch_agent(harness='pi', model='--yolo')
    with pytest.raises(ValueError, match='model must be a string'):
        await service.launch_agent(harness='pi', model=['not', 'a', 'string'])
    assert bridge.run_terminal.await_count == 2


@pytest.fixture
def folder_browser(tmp_path, monkeypatch):
    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    bridge = SimpleNamespace(
        machine_exec=AsyncMock(side_effect=AssertionError("Native browsing must not call hc"))
    )
    project, default, favorite = (tmp_path / name for name in ("project", "default", "favorite"))
    for folder in (project, default, favorite):
        folder.mkdir()
    cfg = SimpleNamespace(
        projects=SimpleNamespace(
            default_folder=str(default), favorites=[SimpleNamespace(path=str(favorite))],
        )
    )
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config", lambda _: cfg
    )
    return CockpitServices(project_root=project, bridge=bridge), project, default, favorite


def test_browse_folders_lists_visible_directories_and_parent(folder_browser):
    service, project, _, _ = folder_browser
    child = project / "child"
    child.mkdir()
    for name in ("Zulu", "alpha", ".ssh"):
        (child / name).mkdir()
    (child / "not-a-folder").touch()
    (child / "alias").symlink_to(child / "alpha", target_is_directory=True)
    assert asyncio.run(service.browse_folders(str(child))) == {
        "path": str(child),
        "parent": str(project),
        "directories": [{"name": name, "path": str(child / name)} for name in ("alpha", "Zulu")],
        "truncated": False,
    }


@pytest.mark.parametrize("path", [None, "", "  "])
def test_browse_folders_empty_path_lists_only_configured_roots(folder_browser, path):
    service, *roots = folder_browser
    assert asyncio.run(service.browse_folders(path)) == {
        "path": None,
        "parent": None,
        "directories": [{"name": str(root), "path": str(root)} for root in roots],
        "truncated": False,
    }
    for root in roots:
        assert asyncio.run(service.browse_folders(str(root)))["parent"] is None


def test_browse_folders_rejects_escape_and_private_paths(folder_browser):
    service, project, _, _ = folder_browser
    outside = project.with_name("project-sibling")
    outside.mkdir()
    (project / "escape").symlink_to(outside, target_is_directory=True)
    (project / ".ssh").mkdir()
    (project / "private-alias").symlink_to(project / ".ssh", target_is_directory=True)
    assert asyncio.run(service.browse_folders(str(project)))["directories"] == []
    for path in (
        outside, project / ".." / outside.name, project / "escape", project / ".ssh",
        project / "private-alias",
    ):
        with pytest.raises(CockpitError) as exc:
            asyncio.run(service.browse_folders(str(path)))
        assert exc.value.status_code == 403
        assert exc.value.code == "folder_forbidden"


def test_browse_folders_missing_or_unreadable(folder_browser, monkeypatch):
    service, project, _, _ = folder_browser
    child = project / "unreadable"
    child.mkdir()
    (project / "file").touch()

    def unreadable(_):
        raise PermissionError("private error details")

    monkeypatch.setattr(os, "scandir", unreadable)
    for path in (child, project / "not-mounted", project / "file"):
        with pytest.raises(CockpitError, match="not available from the Cockpit") as exc:
            asyncio.run(service.browse_folders(str(path)))
        assert exc.value.status_code == 404
        assert exc.value.code == "folder_unavailable"
        assert "private error details" not in str(exc.value)


def test_browse_folders_caps_entries(folder_browser):
    service, project, _, _ = folder_browser
    for n in range(MAX_BROWSE_ENTRIES + 1):
        (project / f"folder-{n:03}").mkdir()
    result = asyncio.run(service.browse_folders(str(project)))
    assert result["truncated"] is True
    assert len(result["directories"]) == MAX_BROWSE_ENTRIES


def _exec_reply_records(*records, **overrides):
    output = b"".join(os.fsencode(record) + b"\0" for record in records)
    return {
        "code": 0,
        "stdout": base64.b64encode(output).decode(),
        "stderr": "",
        "timed_out": False,
        "truncated": False,
        **overrides,
    }


def _exec_reply_text(text: str, **overrides):
    return {
        "code": 0,
        "stdout": base64.b64encode(text.encode("utf-8")).decode(),
        "stderr": "",
        "timed_out": False,
        "truncated": False,
        **overrides,
    }


@pytest.fixture
def docker_browser(monkeypatch):
    cfg = SimpleNamespace(projects=SimpleNamespace(
        default_folder="/host/work", favorites=[SimpleNamespace(path="/other/favorite")],
    ))
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config", lambda _: cfg
    )
    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: True)
    machine_exec = AsyncMock()
    service = CockpitServices(
        project_root=Path("/data/home"),
        bridge=SimpleNamespace(
            socket_path=Path("/core.sock"),
            machine_exec=machine_exec,
            list_terminals=AsyncMock(return_value={"terminals": []}),
        ),
        executable="/usr/local/bin/hc",
    )
    return service, machine_exec


def test_docker_browse_lists_host_folders(docker_browser, monkeypatch):
    service, run = docker_browser
    monkeypatch.setattr(os, "scandir", Mock(side_effect=AssertionError("Container scan")))
    run.side_effect = [
        _exec_reply_text("", code=1),
        _exec_reply_text("Linux x86_64\n/home/alias\n"),
        _exec_reply_records("/home/pank"),
        _exec_reply_records("/home/pank/work/child"),
        _exec_reply_records("Zulu", "alpha\nnew line", ".secret", "../escape", "/etc"),
    ]
    assert asyncio.run(service.browse_folders("~/work/child")) == {
        "path": "/home/pank/work/child", "parent": "/home/pank/work",
        "directories": [
            {"name": name, "path": f"/home/pank/work/child/{name}"}
            for name in ("alpha\nnew line", "Zulu")
        ],
        "truncated": False,
    }
    win_probe, probe, resolve_base, resolve_child, listing = run.await_args_list
    assert win_probe.kwargs["argv"][0] == "cmd.exe"
    assert probe.kwargs["argv"][:2] == ["sh", "-c"]
    assert "uname -sm" in probe.kwargs["argv"][2]
    assert resolve_base.kwargs["argv"][:2] == ["sh", "-c"]
    assert "realpath" not in resolve_base.kwargs["argv"][2]
    assert resolve_base.kwargs["argv"][-1] == "/home/alias"
    assert resolve_child.kwargs["argv"][-1] == "/home/alias/work/child"
    assert listing.kwargs["argv"][:2] == ["sh", "-c"]
    assert "find -P" not in listing.kwargs["argv"][2]
    assert listing.kwargs["cwd"] == "/"
    assert listing.kwargs["argv"][-2:] == ["/home/pank/work/child", str(MAX_BROWSE_ENTRIES + 1)]


def test_docker_browse_home_and_entry_cap(docker_browser, monkeypatch):
    service, run = docker_browser
    monkeypatch.setenv("HOME", "/data/home")
    service.bridge.list_terminals.side_effect = AssertionError("No terminal inventory needed")
    run.side_effect = [
        _exec_reply_text("", code=1),
        _exec_reply_text("Linux x86_64\n/home/pank\n"),
        _exec_reply_records("/home/pank"),
        _exec_reply_records(*(f"child-{i:03}" for i in range(MAX_BROWSE_ENTRIES + 1))),
    ]
    result = asyncio.run(service.browse_folders(None))
    assert result["path"] == "/home/pank"
    assert result["parent"] is None
    assert result["truncated"] is True
    assert len(result["directories"]) == MAX_BROWSE_ENTRIES


def test_docker_browse_navigates_beyond_recent_folders(docker_browser):
    service, run = docker_browser
    service.bridge.list_terminals.return_value = {"terminals": [{"cwd": "/home/pank/work"}]}
    run.side_effect = [
        _exec_reply_text("", code=1),
        _exec_reply_text("Linux x86_64\n/home/pank\n"),
        _exec_reply_records("/home/pank"),
        _exec_reply_records("work", "elsewhere"),
        # Second call reuses cached OS profile -> resolve base, resolve child, list
        _exec_reply_records("/home/pank"),
        _exec_reply_records("/home/pank/elsewhere"),
        _exec_reply_records("nested"),
        # Third call reuses cached OS profile
        _exec_reply_records("/home/pank"),
        _exec_reply_records("/home/pank/elsewhere/nested"),
        _exec_reply_records(),
    ]
    base = asyncio.run(service.browse_folders(None))
    assert base["parent"] is None
    elsewhere = asyncio.run(service.browse_folders(base["directories"][0]["path"]))
    assert elsewhere["path"] == "/home/pank/elsewhere"
    assert elsewhere["parent"] == base["path"]
    nested = asyncio.run(service.browse_folders(elsewhere["directories"][0]["path"]))
    assert nested["path"] == "/home/pank/elsewhere/nested"
    assert nested["parent"] == elsewhere["path"]
    service.bridge.list_terminals.assert_not_awaited()


@pytest.mark.parametrize("path", [
    "/data/home", "/app/skills", "/home/pank/../pank", "/home/pank/.hidden", "/etc",
    "//data/home", "relative", "/home/pank/with\0nul",
])
def test_docker_browse_rejects_private_or_invalid_paths_without_host_io(docker_browser, path):
    service, run = docker_browser
    with pytest.raises(CockpitError) as exc:
        asyncio.run(service.browse_folders(path))
    assert (exc.value.status_code, exc.value.code) == (403, "folder_forbidden")
    run.assert_not_awaited()


@pytest.mark.parametrize("path", ["/", "/home", "/home/pank-sibling", "~/../pank"])
def test_docker_browse_rejects_paths_outside_base(docker_browser, path):
    service, run = docker_browser
    run.side_effect = [
        _exec_reply_text("", code=1),
        _exec_reply_text("Linux x86_64\n/home/pank\n"),
        _exec_reply_records("/home/pank"),
    ]
    with pytest.raises(CockpitError) as exc:
        asyncio.run(service.browse_folders(path))
    assert (exc.value.status_code, exc.value.code) == (403, "folder_forbidden")
    assert run.await_count == 3  # Windows probe + POSIX probe + resolve base, not rejected path.


@pytest.mark.parametrize("canonical", [
    "/home/pank-sibling", "/home/pank/.hidden", "/etc/private", "/data/home", "/app",
])
def test_docker_browse_rejects_host_realpath_escape(docker_browser, canonical):
    service, run = docker_browser
    run.side_effect = [
        _exec_reply_text("", code=1),
        _exec_reply_text("Linux x86_64\n/home/pank\n"),
        _exec_reply_records("/home/pank"),
        _exec_reply_records(canonical),
    ]
    with pytest.raises(CockpitError) as exc:
        asyncio.run(service.browse_folders("/home/pank/link"))
    assert (exc.value.status_code, exc.value.code) == (403, "folder_forbidden")
    assert run.await_count == 4  # Do not list the rejected path.


@pytest.mark.parametrize("canonical", ["/", "/data/home", "/app", "/etc"])
def test_docker_browse_rejects_unsafe_base(docker_browser, canonical):
    service, run = docker_browser
    run.side_effect = [
        _exec_reply_text("", code=1),
        _exec_reply_text("Linux x86_64\n/home/pank\n"),
        _exec_reply_records(canonical),
    ]
    with pytest.raises(CockpitError) as exc:
        asyncio.run(service.browse_folders(None))
    assert (exc.value.status_code, exc.value.code) == (403, "folder_forbidden")
    assert run.await_count == 3


@pytest.mark.parametrize(("name", "failure"), [
    (
        "missing",
        _exec_reply_records(
            code=1, stderr=base64.b64encode(b"private error details: missing").decode()
        ),
    ),
    (
        "unreadable",
        _exec_reply_records(code=1, stderr=base64.b64encode(b"private error details").decode()),
    ),
    ("no-hc", CockpitError("private error details", status_code=503, code="core_unavailable")),
    ("timeout", _exec_reply_records(timed_out=True)),
    ("truncated", _exec_reply_records("partial", truncated=True)),
])
def test_docker_browse_unavailable(docker_browser, name, failure):
    service, run = docker_browser
    requested = f"/home/pank/{name}"
    run.side_effect = [
        _exec_reply_text("", code=1),
        _exec_reply_text("Linux x86_64\n/home/pank\n"),
        _exec_reply_records("/home/pank"),
        _exec_reply_records(requested),
        failure,
    ]
    with pytest.raises(CockpitError, match="not available from the Cockpit") as exc:
        asyncio.run(service.browse_folders(requested))
    assert (exc.value.status_code, exc.value.code) == (404, "folder_unavailable")
    assert "private error details" not in str(exc.value)


def test_windows_browse_folders_via_powershell_and_remote_bridge(tmp_path, monkeypatch):
    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    calls: list[dict] = []

    async def fake_exec(*, argv=None, env=None, on=None, **_kwargs):
        calls.append({"argv": list(argv or []), "env": dict(env or {}), "on": on})
        if argv and argv[0] == "sh":
            raise CockpitError("sh missing", status_code=502, code="core_rpc_error")
        if argv and argv[0] == "cmd.exe":
            return _exec_reply_text("Windows_NT\r\nC:\\Users\\alice\r\nAMD64\r\n")
        if argv and argv[0] == "powershell.exe" and "AIHEAD_TARGET" not in (env or {}):
            return _exec_reply_text(json.dumps({"drives": ["C:\\", "D:\\", "Z:\\"]}))
        target = (env or {}).get("AIHEAD_TARGET", "")
        if target.lower().endswith("\\reparse"):
            return _exec_reply_text("", code=3)
        if target.lower() == "c:\\":
            return _exec_reply_text(
                json.dumps(
                    {
                        "path": "C:\\",
                        "directories": ["Projects", "Users", "Windows", "$Recycle.Bin", ".git"],
                    }
                )
            )
        if target.lower() == "d:\\projects":
            return _exec_reply_text(
                json.dumps({"path": "D:\\Projects", "directories": ["demo", "app"]})
            )
        if target.lower().endswith("\\work"):
            return _exec_reply_text(
                json.dumps(
                    {"path": "C:\\Users\\alice\\work", "directories": ["Zulu", "alpha", ".git"]}
                )
            )
        return _exec_reply_text(
            json.dumps({"path": "C:\\Users\\alice", "directories": ["work", "Projects"]})
        )

    bridge = SimpleNamespace(
        is_remote=True,
        socket_path=None,
        machine_exec=AsyncMock(side_effect=fake_exec),
    )
    service = CockpitServices(project_root=tmp_path, bridge=bridge)

    root = asyncio.run(service.browse_folders(None))
    assert root == {
        "path": None,
        "parent": None,
        "directories": [
            {"name": "C:\\", "path": "C:\\"},
            {"name": "D:\\", "path": "D:\\"},
            {"name": "Z:\\", "path": "Z:\\"},
        ],
        "truncated": False,
    }
    assert calls[-1]["argv"][0] == "powershell.exe"

    child = asyncio.run(service.browse_folders("~/work"))
    assert child == {
        "path": "C:\\Users\\alice\\work",
        "parent": "C:\\Users\\alice",
        "directories": [
            {"name": "alpha", "path": "C:\\Users\\alice\\work\\alpha"},
            {"name": "Zulu", "path": "C:\\Users\\alice\\work\\Zulu"},
        ],
        "truncated": False,
    }

    # Drive root C:\ allowed; system/hidden entries filtered out
    c_root = asyncio.run(service.browse_folders("C:\\"))
    assert c_root == {
        "path": "C:\\",
        "parent": None,
        "directories": [
            {"name": "Projects", "path": "C:\\Projects"},
            {"name": "Users", "path": "C:\\Users"},
        ],
        "truncated": False,
    }

    # Browsing folders outside home on Windows allowed
    d_projects = asyncio.run(service.browse_folders("D:\\Projects"))
    assert d_projects == {
        "path": "D:\\Projects",
        "parent": "D:\\",
        "directories": [
            {"name": "app", "path": "D:\\Projects\\app"},
            {"name": "demo", "path": "D:\\Projects\\demo"},
        ],
        "truncated": False,
    }

    # Private/system, hidden, and reparse paths still rejected with 403
    for bad in (
        "C:\\Windows\\System32",
        "C:\\$Recycle.Bin",
        "C:\\System Volume Information",
        "C:\\Users\\alice\\.ssh",
        "C:\\Users\\alice\\reparse",
    ):
        with pytest.raises(CockpitError) as exc:
            asyncio.run(service.browse_folders(bad))
        assert (exc.value.status_code, exc.value.code) == (403, "folder_forbidden")


def test_unix_portable_sh_browse_and_symlink_scripts_real_sh(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX /bin/sh verification runs on Unix hosts")
    root = tmp_path / "home"
    root.mkdir()
    (root / "Zulu").mkdir()
    (root / "alpha\nline").mkdir()
    (root / ".hidden").mkdir()
    (root / "regular-file").write_text("hi")
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "dirlink").symlink_to(outside, target_is_directory=True)

    # Canonicalize resolves symlink target physically
    canon = subprocess.run(
        ["sh", "-c", _UNIX_CANONICALIZE_SCRIPT, "test", str(root / "dirlink")],
        check=True,
        capture_output=True,
    )
    assert canon.stdout == os.fsencode(str(outside.resolve())) + b"\0"

    # Listing returns only visible non-symlink directories (preserving newlines)
    listed = subprocess.run(
        ["sh", "-c", _UNIX_BROWSE_LIST_SCRIPT, "test", str(root.resolve()), "10"],
        check=True,
        capture_output=True,
    )
    names = [r.decode() for r in listed.stdout[:-1].split(b"\0")]
    assert sorted(names) == ["Zulu", "alpha\nline"]

    # Symlink pre-check detects both symlinked parent dirs and symlinked files
    skills_src = tmp_path / "repo-skills"
    skills_src.mkdir()
    (root / ".pi" / "agent").mkdir(parents=True)
    (root / ".pi" / "agent" / "skills").symlink_to(skills_src, target_is_directory=True)
    (root / ".claude" / "commands").mkdir(parents=True)
    (root / ".claude" / "commands" / "aihead.md").write_text("regular")
    check = subprocess.run(
        [
            "sh",
            "-c",
            _UNIX_SYMLINK_CHECK_SCRIPT,
            "test",
            str(root),
            ".pi/agent/skills/aihead/SKILL.md",
            ".claude/commands/aihead.md",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert check.stdout.splitlines() == [".pi/agent/skills/aihead/SKILL.md"]


def test_unix_browse_folders_last_entry_is_directory_under_max(tmp_path):
    """Regression: _UNIX_BROWSE_LIST_SCRIPT must exit 0 when last entry is a dir and count < max."""
    if os.name == "nt":
        pytest.skip("POSIX /bin/sh verification runs on Unix hosts")
    root = tmp_path / "home"
    root.mkdir()
    (root / "alpha").mkdir()
    (root / "beta").mkdir()
    (root / "zulu").mkdir()
    # Intentionally no trailing regular file after 'zulu'; count (3) < max (10).
    listed = subprocess.run(
        ["sh", "-c", _UNIX_BROWSE_LIST_SCRIPT, "test", str(root.resolve()), "10"],
        check=True,
        capture_output=True,
    )
    assert listed.returncode == 0
    names = [r.decode() for r in listed.stdout[:-1].split(b"\0")]
    assert sorted(names) == ["alpha", "beta", "zulu"]

    async def machine_exec(argv=None, *, cwd=None, env=None, on=None, timeout=None):
        proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True)
        return {
            "code": proc.returncode,
            "stdout": base64.b64encode(proc.stdout).decode("ascii"),
            "stderr": proc.stderr.decode("utf-8", errors="replace"),
            "timed_out": False,
        }

    bridge = SimpleNamespace(
        is_remote=True,
        probe_host_profile=AsyncMock(
            return_value={"os": "linux", "arch": "x86_64", "home": str(root.resolve())}
        ),
        machine_exec=machine_exec,
    )
    service = CockpitServices(project_root=tmp_path, bridge=bridge)
    result = asyncio.run(service.browse_folders(str(root.resolve())))
    assert [entry["name"] for entry in result["directories"]] == ["alpha", "beta", "zulu"]


def test_remote_posix_cwd_preserved_on_windows_client(tmp_path, monkeypatch):
    """Regression: remote Linux paths stay PurePosixPath with '/' even when os.name == 'nt'."""
    from herdr_master.herdr.core_aihead import _resolve_core_project_dir
    from herdr_master.herdr.core_delegation import _resolve_core_workflow_project_dir

    def _exec_records(*records: str) -> dict:
        raw = b"".join(r.encode("utf-8") + b"\0" for r in records)
        return {
            "code": 0,
            "stdout": base64.b64encode(raw).decode("ascii"),
            "stderr": "",
            "timed_out": False,
        }

    machine_exec = AsyncMock(
        side_effect=[
            _exec_records("/home/pank/projects"),
            _exec_records("/home/pank/projects"),
        ]
    )
    bridge = SimpleNamespace(
        is_remote=True,
        probe_host_profile=AsyncMock(
            return_value={"os": "linux", "arch": "x86_64", "home": "/home/pank"}
        ),
        machine_exec=machine_exec,
    )
    cfg = SimpleNamespace(projects=SimpleNamespace(default_folder=None))
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config", lambda _: cfg
    )
    service = CockpitServices(project_root=tmp_path, bridge=bridge)
    service.project_root = PureWindowsPath(r"C:\Users\pank\local-workspace")

    # Simulate a Windows client where Path('/home/pank/projects') becomes '\home\pank\projects'.
    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    monkeypatch.setattr("herdr_master.cockpit.services.os.name", "nt")
    monkeypatch.setattr("herdr_master.cockpit.services.Path", PureWindowsPath)
    monkeypatch.setattr("herdr_master.herdr.core_aihead.Path", PureWindowsPath)
    monkeypatch.setattr("herdr_master.herdr.core_delegation.Path", PureWindowsPath)

    resolved_dir = asyncio.run(service._resolve_host_dir("/home/pank/projects", target_os="linux"))
    assert isinstance(resolved_dir, PurePosixPath)
    assert str(resolved_dir) == "/home/pank/projects"

    resolved_cwd = asyncio.run(service._resolve_launch_cwd("~/projects"))
    assert isinstance(resolved_cwd, PurePosixPath)
    assert str(resolved_cwd) == "/home/pank/projects"

    fallback_home = asyncio.run(service._resolve_launch_cwd(None))
    assert isinstance(fallback_home, PurePosixPath)
    assert str(fallback_home) == "/home/pank"

    aihead_dir = _resolve_core_project_dir(resolved_cwd, verify_cwd=False)
    assert isinstance(aihead_dir, PurePosixPath)
    assert str(aihead_dir) == "/home/pank/projects"

    workflow_dir = _resolve_core_workflow_project_dir(resolved_cwd, verify_cwd=False)
    assert isinstance(workflow_dir, PurePosixPath)
    assert str(workflow_dir) == "/home/pank/projects"


def test_launch_cwd_validation(tmp_path, monkeypatch):
    from dataclasses import dataclass

    @dataclass
    class Result:
        state: str = "ok"

    head = AsyncMock(return_value=Result())
    workflow = AsyncMock(return_value=Result())
    monkeypatch.setattr("herdr_master.cockpit.services.ensure_core_aihead", head)
    monkeypatch.setattr("herdr_master.cockpit.services.launch_core_workflow", workflow)
    service = CockpitServices(project_root=tmp_path, bridge=SimpleNamespace())
    folder = tmp_path / "project"
    folder.mkdir()
    asyncio.run(service.ensure_aihead(cwd=str(folder / ".." / "project"), use_merge_requests=False))
    assert head.await_args.kwargs["use_merge_requests"] is False
    asyncio.run(service.launch_workflow(skill="ergo", intent="task", cwd=str(folder)))
    assert head.await_args.kwargs["cwd"] == folder.resolve()
    assert workflow.await_args.kwargs["cwd"] == folder.resolve()
    asyncio.run(service.ensure_aihead())
    asyncio.run(service.launch_workflow(skill="ergo", intent="task"))
    assert head.await_args.kwargs["cwd"] == tmp_path.resolve()
    assert workflow.await_args.kwargs["cwd"] == tmp_path.resolve()
    calls = (
        service.ensure_aihead,
        lambda **kw: service.launch_workflow(skill="ergo", intent="task", **kw),
    )
    for call in calls:
        for invalid in (tmp_path / "missing", __file__):
            with pytest.raises(CockpitError, match="Working directory does not exist") as exc:
                asyncio.run(call(cwd=str(invalid)))
            assert exc.value.status_code == 400


def test_artifact_containment_and_limit(tmp_path):
    root = tmp_path / ".orchestration"
    run = root / "run"
    run.mkdir(parents=True)
    (run / "plan.md").write_text("hello")
    (run / "huge").write_bytes(b"x" * (MAX_ARTIFACT_BYTES + 1))
    (run / "link").symlink_to(tmp_path, target_is_directory=True)
    service = CockpitServices(project_root=tmp_path, bridge=SimpleNamespace(socket_path="socket"))
    assert service.read_artifact("run/plan.md")["content"] == "hello"
    assert service.list_runs()["runs"][0]["has_plan"]
    for path in ("../outside", "/etc/passwd", "run/link/x", "run/\x00"):
        with pytest.raises(CockpitError) as exc:
            service.read_artifact(path)
        assert exc.value.status_code == 403
    with pytest.raises(CockpitError) as exc:
        service.read_artifact("run/huge")
    assert exc.value.status_code == 413


def test_skills_catalog_and_validation(tmp_path):
    service = CockpitServices(project_root=tmp_path, bridge=SimpleNamespace(socket_path="socket"))
    assert [s["name"] for s in service.list_skills()["skills"]] == [
        "aihead",
        "ergo",
        "council",
        "orchestration",
    ]
    assert service.get_skill_detail("ergo")["body"]
    assert service.get_catalog()["core_capabilities"]
    with pytest.raises(CockpitError):
        service.evaluate_proposal({})


def test_skill_default_bindings(tmp_path, monkeypatch):
    binding = SimpleNamespace(kind="pi", model="test/model", effort="low")
    cfg = SimpleNamespace(
        ai_head=SimpleNamespace(binding=binding),
        ergo=SimpleNamespace(coordinator=None),
        models=SimpleNamespace(default_squad={"scout": "pi:scout:high"}),
        council=SimpleNamespace(coordinator=binding),
        orchestration=SimpleNamespace(default_harness="agy", harness="pi"),
    )
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config", lambda _: cfg
    )
    service = CockpitServices(project_root=tmp_path, bridge=SimpleNamespace(socket_path="socket"))
    skills = {item["name"]: item["default_binding"] for item in service.list_skills()["skills"]}
    assert len(skills) == 4
    assert skills["aihead"] == {
        "harness": "pi",
        "model": "test/model",
        "effort": "low",
        "source": "config",
    }
    assert skills["ergo"]["model"] == "scout"
    assert skills["ergo"]["effort"] == "high"
    assert skills["orchestration"]["harness"] == "agy"
    assert skills["council"] == skills["aihead"]
    cfg.models.default_squad = None
    skills = {item["name"]: item["default_binding"] for item in service.list_skills()["skills"]}
    assert skills["ergo"]["source"] == "catalog"
    assert skills["ergo"]["harness"]


def test_rpc_and_events(tmp_path, monkeypatch):
    async def run():
        calls = []

        class FakeEventStream:
            def __init__(self):
                self.snapshot = {"seq": 1, "terminals": [], "channel": 1}

            def __aiter__(self):
                async def gen():
                    yield {"jsonrpc": "2.0", "method": "missed", "params": {}}

                return gen()

            async def aclose(self):
                pass

        class FakeClient:
            connected = True

            async def call(self, method, params=None, *, timeout=None):
                calls.append(method)
                return {"method": method}

            async def subscribe_events(self, params=None, *, timeout=None):
                calls.append("events.subscribe")
                return FakeEventStream()

            async def aclose(self):
                self.connected = False

        path = tmp_path / "core.sock"
        server = await asyncio.start_unix_server(lambda r, w: None, path=str(path))
        os.chmod(path, 0o600)
        bridge = CoreBridge(socket_path=path)
        monkeypatch.setattr(bridge, "_open", AsyncMock(return_value=FakeClient()))
        try:
            assert (await bridge.get_terminal("t1"))["method"] == "terminal.get"
            assert (await bridge.send_terminal("t1", "hello"))["method"] == "terminal.send"
            requests = [
                (bridge.status(), "server.status"),
                (bridge.list_terminals(), "terminal.list"),
                (bridge.read_terminal("t1"), "terminal.read"),
                (bridge.send_keys("t1", ["enter"]), "terminal.keys"),
                (bridge.interrupt_terminal("t1"), "terminal.interrupt"),
                (bridge.kill_terminal("t1"), "terminal.kill"),
                (bridge.remove_terminal("t1"), "terminal.rm"),
                (bridge.keep_terminal("t1", True), "terminal.keep"),
                (bridge.label_terminal("t1", {"a": "b"}), "terminal.label"),
                (bridge.run_terminal(["echo", "hello"]), "terminal.run"),
                (bridge.list_templates(), "templates.list"),
                (bridge.list_machines(), "machine.list"),
            ]
            for request, method in requests:
                await request
                assert method in calls
            await bridge.start()
            await asyncio.sleep(0.1)
            assert any(event["type"] == "resync" for event in bridge.recent_events())
            assert "events.subscribe" in calls
        finally:
            await bridge.stop()
            server.close()
            await server.wait_closed()

    asyncio.run(run())


def test_read_only_reconnects_but_mutation_never_retries(tmp_path, monkeypatch):
    from herdr_master.herdr.core_client import CoreClientError

    async def run():
        calls = []

        class FakeClient:
            def __init__(self):
                self.connected = True

            async def call(self, method, params=None, *, timeout=None):
                calls.append(method)
                if method == "terminal.send" or calls.count(method) == 1:
                    self.connected = False
                    raise CoreClientError("framed connection closed")
                return {"ok": True}

            async def aclose(self):
                self.connected = False

        path = tmp_path / "core.sock"
        server = await asyncio.start_unix_server(lambda r, w: None, path=str(path))
        os.chmod(path, 0o600)
        bridge = CoreBridge(socket_path=path)
        monkeypatch.setattr(bridge, "_open", AsyncMock(side_effect=lambda: FakeClient()))
        try:
            assert await bridge.get_terminal("t1") == {"ok": True}
            assert calls.count("terminal.get") == 2
            with pytest.raises(CockpitError) as exc:
                await bridge.send_terminal("t1", "message")
            assert exc.value.status_code == 503
            assert calls.count("terminal.send") == 1
        finally:
            await bridge.stop()
            server.close()
            await server.wait_closed()

    asyncio.run(run())


def test_late_subscriber_receives_snapshot_and_buffer(tmp_path):
    async def run():
        path = tmp_path / "core.sock"
        server = await asyncio.start_unix_server(lambda r, w: None, path=str(path))
        os.chmod(path, 0o600)
        bridge = CoreBridge(socket_path=path)
        snapshot = {"type": "snapshot", "seq": 1}
        bridge._snapshot = snapshot
        bridge._publish(snapshot)
        bridge._publish({"type": "event", "seq": 2})
        bridge._publish({"type": "event", "seq": 3})
        stream = bridge.subscribe_events()
        try:
            assert await anext(stream) == snapshot
            assert (await anext(stream))["seq"] == 2
            assert (await anext(stream))["seq"] == 3
            bridge._publish({"type": "event", "seq": 4})
            assert (await anext(stream))["seq"] == 4
        finally:
            await stream.aclose()
            await bridge.stop()
            server.close()
            await server.wait_closed()

    asyncio.run(run())


def test_no_direct_legacy_imports():
    root = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit"
    forbidden = {
        "client",
        "socket",
        "subscribe",
        "snapshot",
        "discovery",
        "aihead_discovery",
        "menu",
    }
    for path in (root / "__init__.py", root / "core_bridge.py", root / "services.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not any(node.module == f"herdr_master.herdr.{name}" for name in forbidden)
            if isinstance(node, ast.Import):
                assert not any(
                    alias.name in {f"herdr_master.herdr.{name}" for name in forbidden}
                    for alias in node.names
                )


def test_ambiguous_socket_rejected():
    with pytest.raises(Exception, match="ambiguous endpoint"):
        resolve_cockpit_socket(environ={"HC_SOCKET": "/tmp/socket"})
    with pytest.raises(Exception, match="ambiguous endpoint"):
        resolve_cockpit_socket(
            environ={"HC_TERMINAL_SOCKET": "/tmp/default.sock", "HC_SOCKET": "/tmp/other.sock"}
        )


def test_resolve_cockpit_socket_uses_hc_terminal_socket(monkeypatch):
    seen = []
    monkeypatch.setattr(
        "herdr_master.cockpit.core_bridge.pin_endpoint",
        lambda path: seen.append(path) or SimpleNamespace(socket_path=path),
    )
    sock = "/run/user/1000/herdr-core/default.sock"
    first = resolve_cockpit_socket(environ={"HC_TERMINAL_SOCKET": sock})
    second = resolve_cockpit_socket(environ={"HC_TERMINAL_SOCKET": sock, "HC_SOCKET": sock})
    assert first.socket_path == Path(sock)
    assert second.socket_path == Path(sock)
    assert seen == [Path(sock), Path(sock)]


def test_inbox_and_plans_lifecycle(tmp_path):
    class Bridge:
        def __init__(self):
            self.turn = 1
            self.calls = []

        async def list_terminals(self, *, all_terminals):
            return {
                "terminals": [
                    {
                        "address": "t1",
                        "state": "live",
                        "name": "worker",
                        "turn": self.turn,
                        "status": {"state": "blocked", "kind": "question"},
                    }
                ]
            }

        async def send_terminal(self, address, text, *, force=False):
            self.calls.append((address, text, force))
            return {"sent": True}

    async def run():
        bridge = Bridge()
        service = CockpitServices(
            project_root=tmp_path, bridge=bridge, dropbox_dir=tmp_path / "dropbox"
        )
        item = await service.create_inbox({"kind": "question", "title": "Help", "body": "Details"})
        assert (await service.list_inbox())["unread_count"] == 2
        reply = await service.reply_inbox(item["id"], "answer")
        assert reply["item"]["status"] == "answered" and not reply["delivered"]
        await service.dismiss_inbox("live:t1")
        assert (await service.list_inbox())["unread_count"] == 0
        bridge.turn = 2
        assert (await service.list_inbox())["unread_count"] == 1
        await service.reply_inbox("live:t1", "yes", True)
        assert bridge.calls[-1] == ("t1", "Inbox reply (worker): yes", True)
        plan = await service.create_plan(
            {"title": "Plan", "plan": "body", "source_terminal": "t1"}
        )
        assert (await service.list_plans())["pending_count"] == 1
        result = await service.decide_plan(plan["id"], "approve", "fine")
        assert result["delivered"] and result["plan"]["status"] == "approved"
        assert bridge.calls[-1][1] == "APPROVED: fine"
        assert (await service.get_plan(plan["id"]))["views"]["plan"]["content"] == "body"
        assert (tmp_path / ".orchestration").stat().st_mode & 0o777 == 0o700

    asyncio.run(run())


@pytest.mark.parametrize(
    "progress",
    [
        "handoff.md",
        "review_report.md",
        "final_plan.md",
        "briefs/coder-1.md",
        "briefs/integrator.md",
        "approval.json",
    ],
)
def test_discovered_plan_progress_is_ai_approved(tmp_path, progress):
    root = tmp_path / ".orchestration"
    pending = root / "pending"
    pending.mkdir(parents=True)
    (pending / "plan.md").write_text("Plan")
    run = root / "progressed"
    run.mkdir()
    (run / "plan.md").write_text("Plan")
    marker = run / progress
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text('{"approved_by": "ai"}' if progress == "approval.json" else "Done")
    service = CockpitServices(project_root=tmp_path, bridge=None, dropbox_dir=tmp_path / "dropbox")
    assert asyncio.run(service.get_plan("run:progressed"))["status"] == "approved_by_ai"
    assert asyncio.run(service.get_plan("run:pending"))["status"] == "pending"
    assert asyncio.run(service.list_plans())["pending_count"] == 1
    asyncio.run(service.decide_plan("run:progressed", "archive"))
    assert asyncio.run(service.get_plan("run:progressed"))["status"] == "archived"
    assert asyncio.run(service.list_plans())["pending_count"] == 1


def test_create_ai_approved_plan_persists(tmp_path):
    service = CockpitServices(project_root=tmp_path, bridge=None, dropbox_dir=tmp_path / "dropbox")
    plan = asyncio.run(
        service.create_plan({"title": "Plan", "plan": "body", "status": "approved_by_ai"})
    )
    assert plan["status"] == "approved_by_ai"
    reloaded = asyncio.run(
        CockpitServices(
            project_root=tmp_path, bridge=None, dropbox_dir=tmp_path / "dropbox"
        ).get_plan(plan["id"])
    )
    assert reloaded["status"] == "approved_by_ai"
    assert asyncio.run(service.list_plans())["pending_count"] == 0


def test_discovered_plan_containment_and_decisions(tmp_path):
    run = tmp_path / ".orchestration" / "run"
    run.mkdir(parents=True)
    (run / "plan.md").write_text("Plan")
    (run / "spec.md").write_text("Spec")
    (run / "prompt.md").symlink_to(tmp_path / "secret")
    service = CockpitServices(project_root=tmp_path, bridge=None)
    plan = asyncio.run(service.get_plan("run:run"))
    assert plan["views"]["plan"]["content"] == "Plan"
    assert plan["views"]["prompt"]["content"] == ""
    assert plan["views"]["summary"]["content"]
    asyncio.run(service.decide_plan("run:run", "request_changes", "fix"))
    assert asyncio.run(service.get_plan("run:run"))["status"] == "changes_requested"


def test_delete_and_clear_inbox_and_plans(tmp_path):
    class Bridge:
        async def list_terminals(self, **kwargs):
            return {"terminals": [{"address": "t1", "labels": {"aihead.view": "question"}}]}

    async def run():
        service = CockpitServices(
            project_root=tmp_path, bridge=Bridge(), dropbox_dir=tmp_path / "dropbox"
        )
        pending = await service.create_inbox({"kind": "question", "title": "Keep", "body": "body"})
        done = await service.create_inbox({"kind": "update", "title": "Done", "body": "body"})
        await service.dismiss_inbox(done["id"])
        assert await service.clear_non_pending_inbox() == {"deleted_count": 1, "unread_count": 2}
        assert (await service._find_inbox(pending["id"])) == pending
        assert await service.delete_inbox_item("live:t1") == {"deleted": "live:t1"}
        assert (await service.list_inbox())["unread_count"] == 1
        assert await service.delete_inbox_item(pending["id"]) == {"deleted": pending["id"]}
        with pytest.raises(CockpitError) as missing:
            await service.delete_inbox_item(pending["id"])
        assert missing.value.status_code == 404
        keep = await service.create_plan({"title": "Keep", "plan": "body"})
        await service.create_plan({"title": "Done", "plan": "body", "status": "approved_by_ai"})
        root = tmp_path / ".orchestration"
        run = root / "done-run"
        run.mkdir()
        (run / "plan.md").write_text("body")
        (run / "handoff.md").write_text("done")
        assert await service.clear_non_pending_plans() == {"deleted_count": 2, "pending_count": 1}
        assert not run.exists()
        assert await service.get_plan(keep["id"]) == keep
        assert await service.delete_plan(keep["id"]) == {"deleted": keep["id"]}

    asyncio.run(run())


def test_persona_store(tmp_path):
    from herdr_master.cockpit.services import UNSET, CockpitServices
    from herdr_master.core.persona import PersonaLaunchError

    directory = tmp_path / "persona"
    service = CockpitServices(project_root=tmp_path, bridge=None, persona_dir=directory)
    initial = service.get_persona()
    assert initial["id"] == "human-architect"
    assert initial["name"] == "persona-human-architect"
    assert not initial["is_custom"] and "read_only: true" in initial["prompt"]
    assert initial["launch_spec"] == {
        "mode": "subagent",
        "model_source": "inherit",
        "harness": None,
        "model": None,
        "effort": None,
    }
    assert initial["launch_error"] is None
    assert "subagent" in initial["launch_options"] and "oneshot" in initial["launch_options"]
    sub_by_id = {h["id"]: h for h in initial["launch_options"]["subagent"]["harnesses"]}
    one_by_id = {h["id"]: h for h in initial["launch_options"]["oneshot"]["harnesses"]}
    assert sub_by_id["agy"]["supported"] is True
    assert sub_by_id["codex"]["supported"] is False and sub_by_id["codex"]["blocked_reason"]
    assert "gemini" not in one_by_id
    assert one_by_id["codex"]["supported_efforts"] == [] and one_by_id["codex"]["effort_hint"]
    assert one_by_id["pi"]["supported_efforts"] == ["low", "medium", "high", "max"]

    saved = service.save_persona(prompt="custom", decisions="history\n")
    assert saved["is_custom"] and saved["prompt"] == "custom"
    assert directory.stat().st_mode & 0o777 == 0o700
    assert (directory / "human-architect.md").stat().st_mode & 0o777 == 0o600
    appended = service.append_persona_decision(topic="Scope", decision="Keep it small")
    assert "history\n## [" in appended["decisions"]
    assert "- **Decision:** Keep it small" in appended["decisions"]
    assert (directory / "decisions.md").stat().st_mode & 0o777 == 0o600

    # Save valid launch_spec independently (prompt & decisions untouched)
    launch = service.save_persona(
        launch_spec={
            "mode": "oneshot",
            "model_source": "explicit",
            "harness": "pi",
            "model": "openai/gpt-5",
            "effort": "medium",
        }
    )
    assert launch["launch_spec"] == {
        "mode": "oneshot",
        "model_source": "explicit",
        "harness": "pi",
        "model": "openai/gpt-5",
        "effort": "medium",
    }
    assert launch["prompt"] == "custom"
    assert launch["decisions"] == appended["decisions"]
    assert (directory / "human-architect.launch.json").is_file()

    # Omitted launch_spec (UNSET) leaves sidecar intact
    prompt_only = service.save_persona(prompt="custom-2", launch_spec=UNSET)
    assert prompt_only["prompt"] == "custom-2"
    assert prompt_only["launch_spec"]["model"] == "openai/gpt-5"

    # Prompt reset does not touch decisions or launch_spec
    reset = service.reset_persona()
    assert not reset["is_custom"]
    assert reset["decisions"] == appended["decisions"]
    assert reset["launch_spec"]["model"] == "openai/gpt-5"

    # Null launch_spec clears sidecar back to default
    cleared = service.save_persona(launch_spec=None)
    assert not (directory / "human-architect.launch.json").exists()
    assert cleared["launch_spec"]["model_source"] == "inherit"
    assert cleared["launch_error"] is None

    import pytest

    # Corrupt sidecar returns launch_spec=None + repairable launch_error,
    # without breaking prompt/decisions editing; valid save or null repairs it.
    (directory / "human-architect.launch.json").write_text("{not-json", encoding="utf-8")
    corrupt = service.get_persona()
    assert corrupt["launch_spec"] is None
    assert corrupt["launch_error"] is not None
    still_edits = service.save_persona(prompt="still works")
    assert still_edits["prompt"] == "still works" and still_edits["launch_error"] is not None
    repaired = service.save_persona(launch_spec=None)
    assert repaired["launch_error"] is None and repaired["launch_spec"]["model_source"] == "inherit"

    # Invalid launch_spec raises PersonaLaunchError with field and does not write prompt
    with pytest.raises(PersonaLaunchError) as exc_info:
        service.save_persona(
            prompt="must-not-write",
            launch_spec={"mode": "oneshot", "model_source": "inherit"},
        )
    assert exc_info.value.field == "launch_spec.model_source"
    assert service.get_persona()["prompt"] == "still works"

    with pytest.raises(PersonaLaunchError) as exc_info:
        service.save_persona(
            launch_spec={
                "mode": "oneshot",
                "model_source": "explicit",
                "harness": "gemini",
                "model": "gemini-2.5-pro",
            }
        )
    assert exc_info.value.field == "launch_spec.harness"
    assert exc_info.value.code == "invalid_persona_launch"

    with pytest.raises(PersonaLaunchError) as exc_info:
        service.save_persona(
            launch_spec={
                "mode": "subagent",
                "model_source": "explicit",
                "harness": "codex",
                "model": "gpt-5",
            }
        )
    assert exc_info.value.field == "launch_spec.harness"

    with pytest.raises(ValueError):
        service.append_persona_decision(topic=" ", decision="yes")
    with pytest.raises(ValueError):
        service.save_persona(prompt="not written", decisions=3)


def test_persona_launch_respects_project_policy(tmp_path):
    import pytest

    from herdr_master.cockpit.services import CockpitServices
    from herdr_master.core.persona import PersonaLaunchError

    cfg = tmp_path / ".herdr-master.toml"
    cfg.write_text(
        '[models.harnesses]\ncodex = false\n\n'
        '[models.available.herdr]\npi = ["openai/allowed-model"]\n\n'
        '[models.available.native]\nagy = ["pro"]\n',
        encoding="utf-8",
    )
    service = CockpitServices(
        project_root=tmp_path,
        bridge=None,
        config_path=cfg,
        persona_dir=tmp_path / "persona",
    )
    data = service.get_persona()
    one_by_id = {h["id"]: h for h in data["launch_options"]["oneshot"]["harnesses"]}
    sub_by_id = {h["id"]: h for h in data["launch_options"]["subagent"]["harnesses"]}
    assert one_by_id["codex"]["enabled"] is False
    assert one_by_id["codex"]["blocked_reason"]
    assert one_by_id["pi"]["allowed_models"] == ["openai/allowed-model"]
    assert sub_by_id["agy"]["allowed_models"] == ["pro"]

    with pytest.raises(PersonaLaunchError) as exc_info:
        service.save_persona(
            launch_spec={
                "mode": "oneshot",
                "model_source": "explicit",
                "harness": "pi",
                "model": "openai/denied-model",
            }
        )
    assert exc_info.value.field == "launch_spec.model"

    with pytest.raises(PersonaLaunchError) as exc_info:
        service.save_persona(
            launch_spec={
                "mode": "oneshot",
                "model_source": "explicit",
                "harness": "codex",
                "model": "gpt-5",
            }
        )
    assert exc_info.value.field == "launch_spec.harness"

    saved = service.save_persona(
        launch_spec={
            "mode": "oneshot",
            "model_source": "explicit",
            "harness": "pi",
            "model": "openai/allowed-model",
        }
    )
    assert saved["launch_spec"]["model"] == "openai/allowed-model"


def test_inbox_filters_child_workers_but_keeps_parents_aihead_and_standalone(tmp_path):
    terminals = [
        {
            "address": "t_head",
            "state": "live",
            "name": "aihead-1234",
            "labels": {"aihead.role": "head", "aihead.name": "aihead-project"},
            "status": {"state": "blocked", "kind": "question", "message": "Approve deploy?"},
        },
        {
            "address": "t_child",
            "state": "live",
            "name": "coder-1",
            "parent": "t_head",
            "status": {"state": "blocked", "kind": "permission", "message": "Allow bash?"},
        },
        {
            "address": "t_child_insp",
            "state": "live",
            "name": "child-inspector",
            "parent": {"address": "t_head"},
            "labels": {"herdr.role": "inspector"},
        },
        {
            "address": "t_mid",
            "state": "live",
            "name": "ergo-coord",
            "parent": "t_head",
            "status": {"state": "blocked", "kind": "question", "message": "Mid question"},
        },
        {
            "address": "t_grandchild",
            "state": "live",
            "name": "scout-1",
            "parent": "t_mid",
            "status": {"state": "blocked", "kind": "question", "message": "Leaf question"},
        },
        {
            "address": "t_standalone",
            "state": "live",
            "name": "solo",
            "parent": "t_exited_parent",
            "status": {"state": "blocked", "kind": "auth", "message": "Login needed"},
        },
    ]

    class Bridge:
        async def list_terminals(self, *, all_terminals=False):
            return {"terminals": terminals}

    service = CockpitServices(
        project_root=tmp_path, bridge=Bridge(), dropbox_dir=tmp_path / "dropbox"
    )
    inbox = asyncio.run(service.list_inbox())
    ids = {item["id"] for item in inbox["items"]}
    assert ids == {"live:t_head", "live:t_mid", "live:t_standalone"}
    by_id = {item["id"]: item for item in inbox["items"]}
    assert by_id["live:t_head"]["title"] == "aihead-project"
    assert by_id["live:t_head"]["source_name"] == "aihead-project"


def test_dropbox_inbox_and_plans_lifecycle_and_symlink_rejection(tmp_path):
    class Bridge:
        def __init__(self):
            self.calls = []

        async def list_terminals(self, *, all_terminals=False):
            return {"terminals": []}

        async def send_terminal(self, address, text, *, force=False):
            self.calls.append((address, text, force))
            return {"sent": True}

    dropbox = tmp_path / "dropbox"
    inbox_dir = dropbox / "inbox"
    plans_dir = dropbox / "plans"
    inbox_dir.mkdir(parents=True)
    plans_dir.mkdir(parents=True)
    proj_inbox = tmp_path / ".orchestration" / "inbox"
    proj_inbox.mkdir(parents=True)

    secret = tmp_path / "secret.md"
    secret.write_text("TOP SECRET", encoding="utf-8")

    # Inbox drop-in files
    q1 = inbox_dir / "q1.md"
    q1.write_text(
        "---\n"
        "kind: question\n"
        'title: "Deploy: prod?"\n'
        "status: pending\n"
        "source_terminal: t78\n"
        "source_name: aihead-demo\n"
        "source_role: aihead\n"
        "created_ms: 2000\n"
        "---\n\n"
        "Ready to deploy?",
        encoding="utf-8",
    )
    q2 = proj_inbox / "q2.md"
    q2.write_text(
        "---\nkind: update\ntitle: Keep pending\ncreated_ms: 1000\n---\n\nStill waiting.",
        encoding="utf-8",
    )
    (inbox_dir / "evil.md").symlink_to(secret)
    (inbox_dir / "huge.md").write_bytes(b"x" * (MAX_ARTIFACT_BYTES + 1))

    # Plan drop-in files
    spec_file = tmp_path / "spec.md"
    spec_file.write_text("# Spec body", encoding="utf-8")
    summary_file = tmp_path / "summary.md"
    summary_file.write_text("# Summary body", encoding="utf-8")
    prompt_link = tmp_path / "prompt_link.md"
    prompt_link.symlink_to(secret)

    p1 = plans_dir / "p1.md"
    p1.write_text(
        "---\n"
        "title: Refactor Auth\n"
        "status: pending\n"
        "source_terminal: t78\n"
        "source_name: aihead-demo\n"
        "source_role: aihead\n"
        f"spec_path: {spec_file}\n"
        f"summary_path: {summary_file}\n"
        f"prompt_path: {prompt_link}\n"
        "created_ms: 3000\n"
        "---\n\n"
        "# Plan Body",
        encoding="utf-8",
    )
    (plans_dir / "badlink.md").symlink_to(secret)

    bridge = Bridge()
    service = CockpitServices(project_root=tmp_path, bridge=bridge, dropbox_dir=dropbox)

    async def run():
        # Inbox discovery ignores symlink and huge file
        inbox = await service.list_inbox()
        assert [i["id"] for i in inbox["items"]] == ["drop:q1", "drop:q2"]
        assert inbox["unread_count"] == 2
        assert inbox["items"][0]["title"] == "Deploy: prod?"
        assert inbox["items"][0]["body"] == "Ready to deploy?"

        # Symlink deletion rejected with 403
        with pytest.raises(CockpitError) as exc:
            await service.delete_inbox_item("drop:evil")
        assert exc.value.status_code == 403
        assert secret.exists()

        # Reply persists in drop_states and delivers to terminal
        replied = await service.reply_inbox("drop:q1", "Ship it")
        assert replied["delivered"] is True
        assert replied["item"]["status"] == "answered"
        assert bridge.calls[-1] == ("t78", "Inbox reply (Deploy: prod?): Ship it", False)
        assert (await service.list_inbox())["unread_count"] == 1

        # Clear non-pending removes answered drop-in file q1, keeps pending q2
        cleared = await service.clear_non_pending_inbox()
        assert cleared == {"deleted_count": 1, "unread_count": 1}
        assert not q1.exists()
        assert q2.exists()

        # Single delete removes remaining drop-in file
        assert await service.delete_inbox_item("drop:q2") == {"deleted": "drop:q2"}
        assert not q2.exists()

        # Plans discovery & views (symlinked prompt_path safely ignored)
        plans = await service.list_plans()
        assert [p["id"] for p in plans["plans"]] == ["drop:p1"]
        assert plans["pending_count"] == 1
        detail = await service.get_plan("drop:p1")
        assert detail["views"]["plan"]["content"] == "# Plan Body"
        assert detail["views"]["spec"]["content"] == "# Spec body"
        assert detail["views"]["summary"]["content"] == "# Summary body"
        assert detail["views"]["prompt"]["content"] == ""

        # Symlink plan deletion rejected with 403
        with pytest.raises(CockpitError) as exc:
            await service.delete_plan("drop:badlink")
        assert exc.value.status_code == 403
        assert secret.exists()

        # Decide plan persists in plan_decisions and delivers
        decided = await service.decide_plan("drop:p1", "approve", "Looks good")
        assert decided["delivered"] is True
        assert decided["plan"]["status"] == "approved"
        assert bridge.calls[-1] == ("t78", "APPROVED: Looks good", False)
        assert (await service.get_plan("drop:p1"))["status"] == "approved"

        # Clear non-pending plans unlinks approved drop-in plan
        cleared_plans = await service.clear_non_pending_plans()
        assert cleared_plans == {"deleted_count": 1, "pending_count": 0}
        assert not p1.exists()

    asyncio.run(run())


def test_custom_session_name_labels_launched_terminals(tmp_path, monkeypatch):
    from dataclasses import dataclass

    @dataclass
    class Result:
        state: str = "started"
        address: str = "t99"

    monkeypatch.setattr(
        "herdr_master.cockpit.services.ensure_core_aihead", AsyncMock(return_value=Result())
    )
    monkeypatch.setattr(
        "herdr_master.cockpit.services.launch_core_workflow", AsyncMock(return_value=Result())
    )
    bridge = SimpleNamespace(label_terminal=AsyncMock(return_value={"ok": True}))
    service = CockpitServices(
        project_root=tmp_path, bridge=bridge, dropbox_dir=tmp_path / "dropbox"
    )

    asyncio.run(service.ensure_aihead(name="aihead-readable"))
    bridge.label_terminal.assert_awaited_with("t99", {"aihead.name": "aihead-readable"})

    asyncio.run(service.launch_workflow(skill="ergo", intent="build", name="ergo-readable"))
    bridge.label_terminal.assert_awaited_with("t99", {"aihead.name": "ergo-readable"})

    # Labeling failure is best-effort and does not fail launch
    bridge.label_terminal = AsyncMock(side_effect=RuntimeError("rpc error"))
    res = asyncio.run(service.ensure_aihead(name="still-ok"))
    assert res["address"] == "t99"


def test_run_terminal_labels_display_name_and_supports_plain_shell_or_line(tmp_path):
    from herdr_master.cockpit.core_bridge import CoreBridge

    bridge = CoreBridge.__new__(CoreBridge)
    rpc = AsyncMock(return_value={"address": "t12", "state": "live"})
    bridge._rpc = rpc

    asyncio.run(
        bridge.run_terminal(
            [],
            cwd=str(tmp_path),
            name="shell-AiHead-Orchestrator",
            keep=True,
        )
    )
    method, params = rpc.await_args.args
    assert method == "terminal.run"
    assert params["argv"] == []
    assert "name" not in params
    assert params["labels"] == {"aihead.name": "shell-AiHead-Orchestrator"}
    assert params["keep"] is True

    asyncio.run(bridge.run_terminal(line="python -m http.server", name="My Server"))
    method, params = rpc.await_args.args
    assert method == "terminal.run"
    assert params["line"] == "python -m http.server"
    assert "argv" not in params
    assert params["labels"] == {"aihead.name": "My Server"}


def test_aihead_status_exposes_harness_models_from_herdr_fallback(tmp_path, monkeypatch):
    from herdr_master.core.available_models import AvailableModels

    fake_state = SimpleNamespace(
        available=AvailableModels(
            herdr={
                "pi": ["litellm/coding-flash", "litellm/hermes-flash"],
                "claude": ["sonnet", "opus"],
                "codex": ["gpt-6.1-terra"],
            },
            core=None,
        ),
        disabled_harnesses={"codex"},
        ratings={"agy": {"gemini-4-neon-medium": SimpleNamespace(manual_override=True)}},
    )
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_models_state", lambda _root: fake_state
    )
    bridge = SimpleNamespace(
        socket_path=tmp_path / "core.sock",
        list_terminals=AsyncMock(return_value={"terminals": []}),
    )
    service = CockpitServices(project_root=tmp_path, bridge=bridge)
    status = asyncio.run(service.get_aihead_status())
    assert status["harness_models"]["pi"] == ["litellm/coding-flash", "litellm/hermes-flash"]
    assert status["harness_models"]["claude"] == ["sonnet", "opus"]
    assert status["harness_models"]["agy"] == ["gemini-4-neon-medium"]
    assert "codex" not in status["harness_models"]


def test_discover_host_capabilities_and_install_large_skills_to_host(tmp_path, monkeypatch):
    socket_path = tmp_path / "core.sock"
    endpoint = SimpleNamespace(socket_path=socket_path)
    monkeypatch.setattr("herdr_master.cockpit.core_bridge.pin_endpoint", lambda path: endpoint)
    monkeypatch.setenv("HC_SESSION", "unwanted")
    monkeypatch.setenv("HC_TERMINAL_SOCKET", "/tmp/unwanted.sock")
    bridge = CoreBridge(socket_path=socket_path, executable="test-hc")
    exec_probe = AsyncMock(return_value={
        "exit_code": 0,
        "text": (
            "__AIHEAD_PROBE_START__\n"
            "HOME=/home/hostuser\n"
            "HOST=dev-box\n"
            "HARNESS:agy=/home/hostuser/.local/bin/agy\n"
            "HARNESS:pi=/home/hostuser/.pi/agent/bin/pi\n"
            "MISSING_SKILL:pi=aihead\n"
            "__AIHEAD_PROBE_END__\n"
        ),
    })
    monkeypatch.setattr(bridge, "exec_probe", exec_probe)

    rng = random.Random(0)
    rendered = {}

    def render(skill, harness):
        # Distinct text keeps payloads large without relying on tar/argv.
        content = f"# {skill} ({harness})\n" + base64.b64encode(rng.randbytes(64 * 1024)).decode()
        rendered[(skill, harness)] = content.encode()
        return content

    monkeypatch.setattr(
        "herdr_master.cockpit.services.skill_resources.render_skill_for_harness", render
    )
    written_files: dict[str, bytes] = {}
    symlink_rel = ".pi/agent/skills/ergo/SKILL.md"
    exec_calls = []

    class FakeClient:
        connected = True

        async def machine_exec(
            self,
            *,
            argv=None,
            line=None,
            cwd=None,
            env=None,
            input=None,
            on=None,
            timeout=None,
        ):
            exec_calls.append((list(argv or []), cwd, on, timeout))
            if argv and argv[0] == "cmd.exe":
                return _exec_reply_text("", code=1)
            if argv and len(argv) >= 3 and "uname -sm" in argv[2]:
                return _exec_reply_text("Linux x86_64\n/home/hostuser\n")
            if argv and len(argv) >= 4 and argv[3] == "cockpit-symlink-check":
                return _exec_reply_text(f"{symlink_rel}\n")
            raise AssertionError(f"Unexpected machine_exec argv: {argv}")

        async def file_write(self, path, data, *, cwd=None, on=None, timeout=None):
            raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
            written_files[path] = raw
            return {"path": path, "bytes": len(raw)}

        async def aclose(self):
            pass

    monkeypatch.setattr(bridge, "_open", AsyncMock(return_value=FakeClient()))
    service = CockpitServices(project_root=tmp_path, bridge=bridge)

    caps = asyncio.run(service.discover_host_capabilities())
    assert caps["hostname"] == "dev-box"
    assert caps["home"] == "/home/hostuser"
    assert caps["os"] == "linux"
    assert caps["os_family"] == "unix"
    assert caps["harnesses"] == {
        "agy": "/home/hostuser/.local/bin/agy",
        "pi": "/home/hostuser/.pi/agent/bin/pi",
    }
    assert caps["detected_count"] == 2
    assert caps["missing_skills"] == {"pi": ["aihead"]}
    assert exec_probe.await_count == 1
    assert "__AIHEAD_PROBE_START__" in exec_probe.call_args.args[0][-1]

    # Cached call should not re-probe unless refresh=True.
    cached = asyncio.run(service.discover_host_capabilities())
    assert cached["hostname"] == "dev-box"
    assert exec_probe.await_count == 1

    sync = asyncio.run(service.install_skills_to_host())
    assert sync["ok"] is True
    assert sync["hostname"] == "dev-box"
    assert sync["home"] == "/home/hostuser"
    assert set(sync["harnesses"]) == {"agy", "pi"}
    skipped_full = f"/home/hostuser/{symlink_rel}"
    assert sync["skipped_paths"] == [skipped_full]
    assert skipped_full not in written_files
    assert sync["count"] == len(written_files) == len(rendered) - 1
    assert set(sync["installed_paths"]) == written_files.keys()
    assert all(p.startswith("/home/hostuser/") and p.endswith("SKILL.md") for p in written_files)
    # Every written file matches rendered bytes
    assert written_files["/home/hostuser/.pi/agent/skills/aihead/SKILL.md"] == rendered[
        ("aihead", "pi")
    ]
    assert exec_probe.await_count == 2  # Initial capability probe and install refresh only.
    assert any(argv[3] == "cockpit-symlink-check" for argv, *_ in exec_calls if len(argv) >= 4)


@pytest.mark.asyncio
async def test_install_skills_to_host_windows_uses_pure_windows_path_and_skips_symlink_check(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "herdr_master.cockpit.services.skill_resources.render_skill_for_harness",
        lambda skill, harness: f"# {skill} for {harness}\n",
    )
    writes: list[tuple[str, bytes, str | None]] = []
    exec_argvs: list[list[str]] = []

    class FakeWinBridge:
        async def probe_host_profile(self, *, on=None, refresh=False):
            return {
                "os": "windows",
                "arch": "x86_64",
                "home": "C:\\Users\\alice",
                "shell": "powershell",
            }

        async def machine_exec(self, *, argv=None, on=None, **_kwargs):
            exec_argvs.append(list(argv or []))
            return _exec_reply_text(
                "__AIHEAD_PROBE_START__\n"
                "HOME=C:\\Users\\alice\n"
                "HOST=WIN-DEV\n"
                "HARNESS:claude=C:\\Users\\alice\\.local\\bin\\claude.exe\n"
                "__AIHEAD_PROBE_END__\n"
            )

        async def file_write(self, path, data, *, cwd=None, on=None):
            raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
            writes.append((path, raw, on))
            return {"path": path, "bytes": len(raw)}

    service = CockpitServices(project_root=tmp_path, bridge=FakeWinBridge())
    sync = await service.install_skills_to_host(
        harnesses=["claude"], skills=["aihead"], on="winbox"
    )
    assert sync["ok"] is True
    assert sync["os"] == "windows"
    assert sync["skipped_paths"] == []
    assert sync["installed_paths"] == ["C:\\Users\\alice\\.claude\\commands\\aihead.md"]
    assert writes == [
        ("C:\\Users\\alice\\.claude\\commands\\aihead.md", b"# aihead for claude\n", "winbox")
    ]
    # No POSIX sh symlink check invoked on Windows
    assert not any(argv and argv[0] == "sh" for argv in exec_argvs)


@pytest.mark.parametrize(
    ("phase", "outcome", "status", "code", "message"),
    [
        (
            "symlink",
            {"code": 2, "stdout": "", "stderr": base64.b64encode(b"check failed\n").decode()},
            502,
            "host_sync_failed",
            "symlink pre-check failed",
        ),
        ("symlink", {"code": None, "timed_out": True}, 504, "probe_timeout", "timed out"),
        (
            "write",
            ("rpc_error", -32000, "socket unavailable", {"kind": "unavailable"}),
            503,
            "core_unavailable",
            "socket unavailable",
        ),
        (
            "write",
            ("rpc_error", -32000, "permission denied", {"kind": "io_error"}),
            502,
            "core_rpc_error",
            "permission denied",
        ),
    ],
)
async def test_install_skills_to_host_errors(
    tmp_path, monkeypatch, phase, outcome, status, code, message
):
    from herdr_master.herdr.core_client import CoreRPCError

    endpoint = SimpleNamespace(socket_path=tmp_path / "core.sock")
    monkeypatch.setattr("herdr_master.cockpit.core_bridge.pin_endpoint", lambda path: endpoint)
    bridge = CoreBridge(socket_path=endpoint.socket_path)
    service = CockpitServices(project_root=tmp_path, bridge=bridge)
    monkeypatch.setattr(
        service,
        "discover_host_capabilities",
        AsyncMock(return_value={"home": "/home/u", "os": "linux"}),
    )

    class FakeClient:
        connected = True

        async def machine_exec(self, **kwargs):
            if phase == "symlink":
                if isinstance(outcome, tuple) and outcome[0] == "rpc_error":
                    raise CoreRPCError(outcome[1], outcome[2], outcome[3])
                return outcome
            return _exec_reply_text("")

        async def file_write(self, path, data, **kwargs):
            if phase == "write" and isinstance(outcome, tuple) and outcome[0] == "rpc_error":
                raise CoreRPCError(outcome[1], outcome[2], outcome[3])
            return {"path": path, "bytes": len(data)}

        async def aclose(self):
            pass

    monkeypatch.setattr(bridge, "_open", AsyncMock(return_value=FakeClient()))

    with pytest.raises(CockpitError, match=message) as error:
        await service.install_skills_to_host(harnesses=["pi"], skills=["aihead"])
    assert (error.value.status_code, error.value.code) == (status, code)


def test_get_aihead_status_exposes_available_skills_and_known_harness_models(tmp_path, monkeypatch):
    from herdr_master.core.available_models import AvailableModels
    from herdr_master.core.catalog import HarnessKind
    from herdr_master.core.run_config import RUN_CONFIG_WORKFLOW_SKILLS

    fake_state = SimpleNamespace(
        available=AvailableModels(
            herdr={
                "pi": ["litellm/coding-flash"],
                "codex": ["gpt-6.1-terra"],
            },
            core=None,
        ),
        disabled_harnesses={"codex"},
        ratings={"agy": {"gemini-4-neon-medium": SimpleNamespace(manual_override=True)}},
    )
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_models_state", lambda _root: fake_state
    )
    probe_flags: list[bool] = []
    real_discover = __import__(
        "herdr_master.cli.setup_catalog", fromlist=["discover_model_catalog"]
    ).discover_model_catalog

    def spy_discover(cfg=None, squad=None, *, probe_live=True):
        probe_flags.append(probe_live)
        return real_discover(cfg, squad, probe_live=probe_live)

    monkeypatch.setattr("herdr_master.cockpit.services.discover_model_catalog", spy_discover)

    bridge = SimpleNamespace(
        socket_path=tmp_path / "core.sock",
        list_terminals=AsyncMock(return_value={"terminals": []}),
    )
    service = CockpitServices(project_root=tmp_path, bridge=bridge)
    status = asyncio.run(service.get_aihead_status())

    assert probe_flags == [False]
    assert status["available_skills"] == list(RUN_CONFIG_WORKFLOW_SKILLS)
    assert "codex" not in status["harness_models"]
    assert set(status["known_harness_models"]) == {kind.value for kind in HarnessKind}
    assert "gpt-6.1-terra" in status["known_harness_models"]["codex"]
    assert "litellm/coding-flash" in status["known_harness_models"]["pi"]
    assert "gemini-4-neon-medium" in status["known_harness_models"]["agy"]


def test_ensure_aihead_validates_and_forwards_run_config_without_mutating_toml(
    tmp_path, monkeypatch
):
    from dataclasses import dataclass

    from herdr_master.core.run_config import AiHeadRunConfig

    toml_path = tmp_path / ".herdr-master.toml"
    original_toml = (
        '[ai_head]\nautomode = true\n\n'
        '[ai_head.binding]\nkind = "pi"\nmodel = "litellm/coding-flash"\n'
    )
    toml_path.write_text(original_toml, encoding="utf-8")

    @dataclass
    class Result:
        state: str = "started"
        address: str = "t42"

    head = AsyncMock(return_value=Result())
    monkeypatch.setattr("herdr_master.cockpit.services.ensure_core_aihead", head)
    service = CockpitServices(project_root=tmp_path, bridge=SimpleNamespace())
    monkeypatch.setattr(
        service, "_resolve_host_harness_executable", AsyncMock(return_value="/host/bin/pi")
    )

    run_cfg = {
        "skills": ["ergo", "direct"],
        "harnesses": {"codex": False},
        "models": {"pi": ["litellm/coding-flash"]},
    }
    asyncio.run(service.ensure_aihead(kind="pi", run_config=run_cfg))
    forwarded = head.await_args.kwargs["run_config"]
    assert isinstance(forwarded, AiHeadRunConfig)
    assert forwarded.skills == ["ergo", "direct"]
    assert forwarded.harnesses == {"codex": False}
    assert forwarded.models == {"pi": ["litellm/coding-flash"]}

    asyncio.run(service.ensure_aihead(kind="pi", run_config={}))
    assert head.await_args.kwargs["run_config"] is None

    with pytest.raises(ValueError, match="unsupported workflow skill"):
        asyncio.run(service.ensure_aihead(kind="pi", run_config={"skills": ["not-a-skill"]}))

    assert toml_path.read_text(encoding="utf-8") == original_toml


async def test_host_harnesses_discovery_versions_tools_and_cache_invalidation(tmp_path):
    probe_calls = 0

    class FakeBridge:
        def __init__(self):
            self.terminals = {}

        async def exec_probe(self, argv, *, timeout=15.0):
            nonlocal probe_calls
            probe_calls += 1
            assert "VERSION:" in argv[-1]
            assert "TOOL:" in argv[-1]
            extra = (
                "HARNESS:codex=/home/host/.local/bin/codex\nVERSION:codex=codex 1.0.0\n"
                if probe_calls >= 2
                else ""
            )
            return {
                "exit_code": 0,
                "text": (
                    "__AIHEAD_PROBE_START__\n"
                    "HOME=/home/host\n"
                    "HOST=workstation\n"
                    "TOOL:npm=1\n"
                    "TOOL:curl=1\n"
                    "TOOL:git=0\n"
                    "HARNESS:agy=/home/host/.local/bin/agy\n"
                    "VERSION:agy=\x1b[36m1.6.0\x1b[0m\n"
                    "HARNESS:claude=/home/host/.local/bin/claude\n"
                    "VERSION:claude=2.1.348 (Claude Code)\n"
                    "MISSING_SKILL:claude=aihead\n"
                    + extra
                    + "__AIHEAD_PROBE_END__\n"
                ),
            }

        async def run_terminal(self, *, argv=None, no_parent=False, keep=False, labels=None):
            self.terminals["t9"] = {"address": "t9", "state": "finished", "exit_code": 0}
            return {"address": "t9"}

        async def get_terminal(self, address):
            return {"terminal": self.terminals[address]}

        async def read_terminal(self, address, *, lines=120):
            return {"text": "codex installed\n"}

        async def kill_terminal(self, address):
            return {"killed": address}

    bridge = FakeBridge()
    service = CockpitServices(project_root=tmp_path, bridge=bridge)
    service._harness_jobs.poll_interval = 0.01
    try:
        listing = await service.list_host_harnesses(refresh=True)
        assert listing["hostname"] == "workstation"
        assert listing["tools"] == {"npm": True, "curl": True, "git": False}
        by_kind = {item["kind"]: item for item in listing["harnesses"]}
        assert len(by_kind) == 7
        assert by_kind["agy"]["installed"] is True
        assert by_kind["agy"]["version"] == "1.6.0"
        assert by_kind["agy"]["manual_only_install"] is True
        assert by_kind["claude"]["missing_skills"] == ["aihead"]
        assert by_kind["hermes"]["missing_install_prerequisites"] == ["git"]
        assert by_kind["codex"]["installed"] is False
        assert probe_calls == 1

        # Cached read does not re-probe
        await service.list_host_harnesses(refresh=False)
        assert probe_calls == 1

        # Running a harness install job invalidates _host_capabilities upon completion
        job = await service.start_harness_op("codex", "install")
        assert job["status"] == "running"
        await asyncio.sleep(0.05)
        done = await service.get_harness_job(job["job_id"])
        assert done["status"] == "succeeded"
        assert service._host_capabilities is None

        refreshed = await service.list_host_harnesses(refresh=False)
        assert probe_calls == 2
        refreshed_by_kind = {item["kind"]: item for item in refreshed["harnesses"]}
        assert refreshed_by_kind["codex"]["installed"] is True
        assert refreshed_by_kind["codex"]["version"] == "codex 1.0.0"
    finally:
        await service.aclose()


async def test_discover_host_capabilities_parallel_version_probe_handles_hanging_binaries(
    tmp_path,
):
    if shutil.which("timeout") is None:
        pytest.skip("timeout(1) is required to verify bounded parallel version probing")

    fake_home = tmp_path / "home"
    fake_bin = fake_home / ".local" / "bin"
    fake_bin.mkdir(parents=True)
    probe_tmp = tmp_path / "probe-tmp"
    probe_tmp.mkdir()

    def write_bin(name: str, body: str) -> None:
        path = fake_bin / name
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    write_bin("claude", 'echo "claude 2.1.0"')
    write_bin("pi", 'echo "pi 1.10.0"')
    # Three binaries that hang: serial timeout=2s would take >=6s; parallel takes ~2s.
    write_bin("codex", "exec sleep 10")
    write_bin("hermes", "exec sleep 10")
    write_bin("kilo", "exec sleep 10")

    class SubprocessBridge:
        async def exec_probe(self, argv, *, timeout=15.0):
            env = {
                "HOME": str(fake_home),
                "TMPDIR": str(probe_tmp),
                "PATH": f"{fake_bin}:/usr/bin:/bin",
            }
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            return {
                "exit_code": proc.returncode,
                "text": stdout.decode("utf-8", errors="replace"),
            }

    service = CockpitServices(project_root=tmp_path, bridge=SubprocessBridge())
    started = time.monotonic()
    caps = await service.discover_host_capabilities(refresh=True)
    elapsed = time.monotonic() - started

    # Parallel 2s timeout across 3 hanging binaries completes well under serial 6s.
    assert elapsed < 4.5, f"Version probes appear serial ({elapsed:.2f}s)"
    assert set(caps["harnesses"]) >= {"claude", "pi", "codex", "hermes", "kilo"}
    assert caps["versions"]["claude"] == "claude 2.1.0"
    assert caps["versions"]["pi"] == "pi 1.10.0"
    assert "codex" not in caps["versions"]
    assert "hermes" not in caps["versions"]
    assert "kilo" not in caps["versions"]
    # Temp directory must be cleaned up by the probe script.
    assert list(probe_tmp.iterdir()) == []


@pytest.mark.asyncio
async def test_remote_inbox_and_plans_posix_storage_lifecycle(tmp_path):
    """Remote POSIX Core uses probe_host_profile + file_read/file_write/machine_exec."""
    import base64

    remote_home = tmp_path / "remote_home"
    dropbox = remote_home / ".herdr-master" / "cockpit"
    inbox_dir = dropbox / "inbox"
    plans_dir = dropbox / "plans"
    inbox_dir.mkdir(parents=True)
    plans_dir.mkdir(parents=True)

    secret = tmp_path / "secret.md"
    secret.write_text("TOP SECRET", encoding="utf-8")

    (inbox_dir / "q1.md").write_text(
        "---\n"
        "kind: question\n"
        'title: "Remote deploy?"\n'
        "status: pending\n"
        "source_terminal: t42\n"
        "created_ms: 5000\n"
        "---\n\n"
        "Deploy to staging?",
        encoding="utf-8",
    )
    (inbox_dir / "q2.md").write_text(
        "---\nkind: update\ntitle: Pending note\ncreated_ms: 4000\n---\n\nWaiting.",
        encoding="utf-8",
    )
    (inbox_dir / "evil.md").symlink_to(secret)

    spec_file = remote_home / "docs" / "spec.md"
    spec_file.parent.mkdir(parents=True)
    spec_file.write_text("# Remote Spec", encoding="utf-8")
    summary_file = remote_home / "docs" / "summary.md"
    summary_file.write_text("# Remote Summary", encoding="utf-8")
    prompt_file = remote_home / "docs" / "prompt.md"
    prompt_file.write_text("Remote Prompt", encoding="utf-8")

    (plans_dir / "p1.md").write_text(
        "---\n"
        "title: Remote Plan\n"
        "status: pending\n"
        "source_terminal: t42\n"
        f"spec_path: {spec_file}\n"
        "summary_path: ~/docs/summary.md\n"
        f"prompt_path: {prompt_file}\n"
        "created_ms: 6000\n"
        "---\n\n"
        "# Remote Plan Body",
        encoding="utf-8",
    )
    (plans_dir / "badlink.md").symlink_to(secret)

    class RemotePosixBridge:
        is_remote = True

        def __init__(self) -> None:
            self.probe_calls = 0
            self.sent: list[tuple[str, str, bool]] = []
            self.reads: list[str] = []
            self.writes: list[str] = []

        async def probe_host_profile(self, *, on=None, refresh=False):
            self.probe_calls += 1
            return {"os": "linux", "arch": "x86_64", "home": str(remote_home), "shell": "sh"}

        async def list_terminals(self, *, all_terminals=False):
            return {"terminals": []}

        async def send_terminal(self, address, text, *, force=False):
            self.sent.append((address, text, force))
            return {"sent": True}

        async def file_read(self, path, *, cwd=None, offset=None, limit=None, on=None):
            self.reads.append(path)
            p = Path(path)
            if not p.is_file():
                raise CockpitError(f"no file {path}", status_code=404, code="core_rpc_error")
            return {"text": p.read_text(encoding="utf-8")}

        async def file_write(self, path, data, *, cwd=None, on=None):
            self.writes.append(path)
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
            p.write_bytes(raw)
            return {"path": path, "bytes": len(raw)}

        async def machine_exec(
            self, argv=None, *, line=None, cwd=None, env=None, input=None, on=None, timeout=None
        ):
            proc = await asyncio.create_subprocess_exec(
                *(argv or []),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout or 10.0)
            return {
                "code": proc.returncode,
                "stdout": base64.b64encode(stdout).decode("ascii"),
                "stderr": base64.b64encode(stderr).decode("ascii"),
                "timed_out": False,
                "truncated": False,
            }

    bridge = RemotePosixBridge()
    local_root = tmp_path / "local_client"
    local_root.mkdir()
    service = CockpitServices(project_root=local_root, bridge=bridge)

    # Inbox list reads remote dropbox, ignores symlink, handles missing cockpit_inbox.json -> {}
    inbox = await service.list_inbox()
    assert [i["id"] for i in inbox["items"]] == ["drop:q1", "drop:q2"]
    assert inbox["unread_count"] == 2
    assert not (local_root / ".orchestration").exists()

    # Create inbox item writes remote cockpit_inbox.json (never local)
    created = await service.create_inbox(
        {"kind": "question", "title": "Manual remote", "body": "Body"}
    )
    remote_store = dropbox / "cockpit_inbox.json"
    assert remote_store.is_file()
    assert str(remote_store) in bridge.writes
    assert not (local_root / ".orchestration").exists()

    # Reply to dropbox inbox item persists in remote store & delivers
    replied = await service.reply_inbox("drop:q1", "Go ahead")
    assert replied["delivered"] is True
    assert replied["item"]["status"] == "answered"
    assert bridge.sent[-1] == ("t42", "Inbox reply (Remote deploy?): Go ahead", False)

    # Symlink & traversal deletion rejected with 403
    with pytest.raises(CockpitError) as exc:
        await service.delete_inbox_item("drop:evil")
    assert exc.value.status_code == 403
    assert secret.exists()
    with pytest.raises(CockpitError) as exc:
        await service.delete_inbox_item("drop:../escape")
    assert exc.value.status_code == 403

    # Clear non-pending removes answered q1, keeps pending q2 + created
    cleared = await service.clear_non_pending_inbox()
    assert cleared == {"deleted_count": 1, "unread_count": 2}
    assert not (inbox_dir / "q1.md").exists()
    assert (inbox_dir / "q2.md").exists()
    assert await service.delete_inbox_item(created["id"]) == {"deleted": created["id"]}
    assert await service.delete_inbox_item("drop:q2") == {"deleted": "drop:q2"}
    assert not (inbox_dir / "q2.md").exists()

    # Plans list + get reads referenced summary_path (~ expanded), spec_path, prompt_path
    plans = await service.list_plans()
    assert [p["id"] for p in plans["plans"]] == ["drop:p1"]
    assert plans["pending_count"] == 1

    detail = await service.get_plan("drop:p1")
    assert detail["views"]["plan"]["content"] == "# Remote Plan Body"
    assert detail["views"]["spec"]["content"] == "# Remote Spec"
    assert detail["views"]["summary"]["content"] == "# Remote Summary"
    assert detail["views"]["prompt"]["content"] == "Remote Prompt"
    assert str(summary_file) in bridge.reads
    assert str(spec_file) in bridge.reads
    assert str(prompt_file) in bridge.reads

    # Symlink plan rejected with 403 on get and delete
    with pytest.raises(CockpitError) as exc:
        await service.get_plan("drop:badlink")
    assert exc.value.status_code == 403
    with pytest.raises(CockpitError) as exc:
        await service.delete_plan("drop:badlink")
    assert exc.value.status_code == 403
    assert secret.exists()

    # Create + decide + clear non-pending plans remotely
    manual_plan = await service.create_plan({"title": "Manual", "plan": "# Body"})
    decided = await service.decide_plan("drop:p1", "approve", "LGTM")
    assert decided["delivered"] is True
    assert decided["plan"]["status"] == "approved"
    assert (await service.get_plan("drop:p1"))["status"] == "approved"
    cleared_plans = await service.clear_non_pending_plans()
    assert cleared_plans == {"deleted_count": 1, "pending_count": 1}
    assert not (plans_dir / "p1.md").exists()
    assert await service.delete_plan(manual_plan["id"]) == {"deleted": manual_plan["id"]}


@pytest.mark.asyncio
async def test_remote_inbox_and_plans_windows_paths_and_powershell(tmp_path):
    """Remote Windows Core uses PureWindowsPath and PowerShell scripts via machine_exec."""
    import base64

    win_home = r"C:\Users\alice"
    win_store = r"C:\Users\alice\.herdr-master\cockpit\cockpit_inbox.json"
    win_plan = r"C:\Users\alice\.herdr-master\cockpit\plans\p1.md"
    win_spec = r"C:\Users\alice\work\spec.md"

    files: dict[str, str] = {
        win_plan: (
            "---\n"
            "title: Win Plan\n"
            "status: pending\n"
            "spec_path: ~/work/spec.md\n"
            "---\n\n"
            "# Windows Body"
        ),
        win_spec: "# Win Spec Content",
    }
    exec_calls: list[tuple[list[str], dict | None]] = []

    class RemoteWindowsBridge:
        is_remote = True

        async def probe_host_profile(self, *, on=None, refresh=False):
            return {"os": "windows", "arch": "x86_64", "home": win_home, "shell": "powershell"}

        async def list_terminals(self, *, all_terminals=False):
            return {"terminals": []}

        async def file_read(self, path, *, cwd=None, offset=None, limit=None, on=None):
            if path not in files:
                raise CockpitError(f"no file {path}", status_code=404, code="core_rpc_error")
            return {"text": files[path]}

        async def file_write(self, path, data, *, cwd=None, on=None):
            text = data if isinstance(data, str) else data.decode("utf-8")
            files[path] = text
            return {"path": path, "bytes": len(text.encode("utf-8"))}

        async def machine_exec(
            self, argv=None, *, line=None, cwd=None, env=None, input=None, on=None, timeout=None
        ):
            exec_calls.append((list(argv or []), env))
            script = (argv or [""])[-1]
            if "Remove-Item" in script:
                target = f"{env['AIHEAD_DROPBOX_DIR']}\\{env['AIHEAD_DROPBOX_NAME']}"
                if target in files:
                    del files[target]
                    return {"code": 0, "stdout": "", "stderr": "", "timed_out": False}
                return {"code": 4, "stdout": "", "stderr": "", "timed_out": False}
            if "ConvertTo-Json" in script:
                items = (
                    [{"name": "p1.md", "mtime_ms": 9000, "size": len(files[win_plan])}]
                    if win_plan in files
                    else []
                )
                raw = json.dumps(items).encode("utf-8")
                return {
                    "code": 0,
                    "stdout": base64.b64encode(raw).decode("ascii"),
                    "stderr": "",
                    "timed_out": False,
                }
            # Stat single file
            target = f"{env['AIHEAD_DROPBOX_DIR']}\\{env['AIHEAD_DROPBOX_NAME']}"
            if target in files:
                raw = f"9000 {len(files[target])}".encode("utf-8")
                return {
                    "code": 0,
                    "stdout": base64.b64encode(raw).decode("ascii"),
                    "stderr": "",
                    "timed_out": False,
                }
            return {"code": 4, "stdout": "", "stderr": "", "timed_out": False}

    service = CockpitServices(project_root=tmp_path, bridge=RemoteWindowsBridge())

    plans = await service.list_plans()
    assert [p["id"] for p in plans["plans"]] == ["drop:p1"]
    detail = await service.get_plan("drop:p1")
    assert detail["views"]["plan"]["content"] == "# Windows Body"
    assert detail["views"]["spec"]["content"] == "# Win Spec Content"
    assert detail["views"]["spec"]["path"] == win_spec
    assert detail["artifacts"][0]["name"] == "p1.md"

    # Reject drive-letter/colon stem on Windows
    with pytest.raises(CockpitError) as exc:
        await service.delete_plan("drop:C:evil")
    assert exc.value.status_code == 403

    await service.decide_plan("drop:p1", "archive")
    assert win_store in files
    assert await service.delete_plan("drop:p1") == {"deleted": "drop:p1"}
    assert win_plan not in files
    assert any(argv[0] == "powershell.exe" for argv, _ in exec_calls)


@pytest.mark.asyncio
async def test_remote_iter_drop_files_bounded_concurrency_preserves_order_and_forwards_on(
    tmp_path, monkeypatch
):
    import asyncio
    import base64

    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    count = 20
    names = [f"item-{i:02d}.md" for i in range(count)]
    in_flight = 0
    max_in_flight = 0
    seen_on: list[tuple[str, str | None]] = []

    class ConcurrentPeerBridge:
        is_remote = False

        async def probe_host_profile(self, *, on=None, refresh=False):
            seen_on.append(("probe", on))
            return {"os": "linux", "arch": "x86_64", "home": "/home/hp", "shell": "sh"}

        async def machine_exec(
            self, argv=None, *, line=None, cwd=None, env=None, input=None, on=None, timeout=None
        ):
            seen_on.append(("exec", on))
            # Emit unsorted records to verify deterministic sorting + order preservation.
            records = "".join(
                f"{name}\t1700000{i:03d} 32\0" for i, name in enumerate(reversed(names))
            )
            return {
                "code": 0,
                "stdout": base64.b64encode(records.encode("utf-8")).decode("ascii"),
                "stderr": "",
                "timed_out": False,
            }

        async def file_read(self, path, *, cwd=None, offset=None, limit=None, on=None):
            nonlocal in_flight, max_in_flight
            seen_on.append(("read", on))
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                # Reverse delay so later items finish earlier than earlier items.
                idx = int(path.rsplit("-", 1)[1].split(".")[0])
                await asyncio.sleep((count - idx) * 0.002)
                return {"text": f"---\ntitle: Item {idx:02d}\n---\nBody {idx:02d}"}
            finally:
                in_flight -= 1

    service = CockpitServices(project_root=tmp_path, bridge=ConcurrentPeerBridge())
    target_os, results = await service._remote_iter_drop_files("inbox", on="hp")

    assert target_os == "linux"
    assert [stem for stem, *_ in results] == [f"item-{i:02d}" for i in range(count)]
    assert 1 < max_in_flight <= 8
    assert seen_on and all(on_val == "hp" for _, on_val in seen_on)


@pytest.mark.asyncio
async def test_resolve_host_harness_executable_windows_cross_os_and_rejects_posix_path(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    monkeypatch.setattr("herdr_master.cockpit.services.shutil.which", lambda _name: "/home/pank/.local/bin/agy")

    # 1. Local Linux cockpit talking to Windows Core (is_remote=False, on=None):
    #    must NOT short-circuit on local shutil.which; resolves Windows path.
    win_bridge = SimpleNamespace(
        is_remote=False,
        probe_host_profile=AsyncMock(
            return_value={"os": "windows", "arch": "x86_64", "home": r"C:\Users\pank", "shell": "powershell"}
        ),
        machine_exec=AsyncMock(),
    )
    service = CockpitServices(project_root=tmp_path, bridge=win_bridge)
    monkeypatch.setattr(
        service,
        "discover_host_capabilities",
        AsyncMock(
            return_value={
                "os": "windows",
                "harnesses": {"agy": r"C:\Users\pank\AppData\Roaming\npm\agy.cmd"},
            }
        ),
    )
    assert await service._resolve_host_harness_executable("agy") == r"C:\Users\pank\AppData\Roaming\npm\agy.cmd"

    # 2. Target os==windows but caps returns a POSIX-rooted exe path -> reject and fall back to bare harness name.
    monkeypatch.setattr(
        service,
        "discover_host_capabilities",
        AsyncMock(
            return_value={
                "os": "windows",
                "harnesses": {"agy": "/home/pank/.local/bin/agy"},
            }
        ),
    )
    assert await service._resolve_host_harness_executable("agy") == "agy"

    # 3. Local Linux cockpit talking to confirmed Linux Core -> short-circuits and returns None.
    linux_bridge = SimpleNamespace(
        is_remote=False,
        probe_host_profile=AsyncMock(
            return_value={"os": "linux", "arch": "x86_64", "home": "/home/pank", "shell": "sh"}
        ),
        machine_exec=AsyncMock(),
    )
    linux_service = CockpitServices(project_root=tmp_path, bridge=linux_bridge)
    discover_mock = AsyncMock(side_effect=AssertionError("should short-circuit on same OS"))
    monkeypatch.setattr(linux_service, "discover_host_capabilities", discover_mock)
    assert await linux_service._resolve_host_harness_executable("agy") is None


@pytest.mark.asyncio
async def test_inbox_reply_and_decide_plan_qualify_bare_terminal_with_on(tmp_path):
    sent: list[tuple[str, str, bool]] = []

    class Bridge:
        async def list_terminals(self, all_terminals=False):
            return {"terminals": []}

        async def send_terminal(self, address, text, *, force=False):
            sent.append((address, text, force))
            return {"turn": 3, "started": True, "status": "running"}

    service = CockpitServices(project_root=tmp_path, bridge=Bridge(), dropbox_dir=tmp_path / "drop")
    item_bare = await service.create_inbox(
        {"kind": "question", "title": "Q1", "body": "Body", "source_terminal": "t42"}
    )
    item_qual = await service.create_inbox(
        {"kind": "question", "title": "Q2", "body": "Body", "source_terminal": "other/t99"}
    )
    plan_bare = await service.create_plan(
        {"title": "P1", "plan": "# Plan", "source_terminal": "t55"}
    )

    # Qualifies bare terminal with on="winbox"
    res1 = await service.reply_inbox(item_bare["id"], "go", on=None)
    assert res1["delivered"] is True
    assert sent[-1][0] == "t42"

    # Direct _deliver with on="winbox" qualifies bare terminal but keeps qualified terminal intact
    d1 = await service._deliver("t42", "hi", on="winbox")
    assert d1 == {"sent": True}
    assert sent[-1][0] == "winbox/t42"

    d2 = await service._deliver("other/t99", "hi", on="winbox")
    assert d2 == {"sent": True}
    assert sent[-1][0] == "other/t99"

    # reply_inbox and decide_plan forward on= to _deliver
    monkeypatch_load = service._load_store
    monkeypatch_save = service._save_store_async
    store_data = await monkeypatch_load()

    async def fake_load(*, on=None):
        return store_data

    async def fake_save(store, *, on=None):
        nonlocal store_data
        store_data = store

    service._load_store = fake_load  # type: ignore[method-assign]
    service._save_store_async = fake_save  # type: ignore[method-assign]

    # force=True: the item is already answered, and the non-forced guard skips redelivery
    res2 = await service.reply_inbox(item_bare["id"], "yes", True, on="winbox")
    assert res2["delivered"] is True
    assert sent[-1][0] == "winbox/t42"

    res_qual = await service.reply_inbox(item_qual["id"], "yes", on="winbox")
    assert res_qual["delivered"] is True
    assert sent[-1][0] == "other/t99"

    plan_res = await service.decide_plan(plan_bare["id"], "approve", "LGTM", on="winbox")
    assert plan_res["delivered"] is True
    assert sent[-1][0] == "winbox/t55"


@pytest.mark.asyncio
async def test_inbox_reply_checks_real_receipt_persists_error_and_retry_succeeds(
    tmp_path, caplog
):
    dropbox = tmp_path / "dropbox"
    inbox_dir = dropbox / "inbox"
    inbox_dir.mkdir(parents=True)
    (inbox_dir / "q1.md").write_text(
        "---\ntitle: Deploy?\nkind: question\nsource_terminal: t78\n---\nReady?"
    )

    responses: list[dict | Exception] = [
        {"turn": 1, "started": False, "status": "busy"},
        {"error": "terminal not found"},
        RuntimeError("rpc timeout"),
        {"turn": 2, "started": True, "status": "running"},
    ]

    class Bridge:
        async def list_terminals(self, all_terminals=False):
            return {"terminals": []}

        async def send_terminal(self, address, text, *, force=False):
            resp = responses.pop(0)
            if isinstance(resp, Exception):
                raise resp
            return resp

    service = CockpitServices(project_root=tmp_path, bridge=Bridge(), dropbox_dir=dropbox)

    with caplog.at_level("WARNING"):
        # 1. started=False -> failed delivery, NOT marked answered, persisted in drop_states
        r1 = await service.reply_inbox("drop:q1", "Ship it")
        assert r1["delivered"] is False
        assert r1["delivery"]["error"] == "busy"
        assert r1["item"]["status"] == "pending"
        assert r1["item"]["delivery_status"] == "failed"
        assert r1["item"]["delivery_error"] == "busy"

        listed = await service.list_inbox()
        assert listed["unread_count"] == 1
        assert listed["items"][0]["status"] == "pending"
        assert listed["items"][0]["reply"] == "Ship it"
        assert listed["items"][0]["delivery_status"] == "failed"
        assert listed["items"][0]["delivery_error"] == "busy"

        # 2. error receipt -> still pending, updated delivery_error
        r2 = await service.reply_inbox("drop:q1", "Ship it")
        assert r2["delivered"] is False
        assert r2["item"]["status"] == "pending"
        assert r2["item"]["delivery_error"] == "terminal not found"

        # 3. exception -> still pending, error persisted and logged
        r3 = await service.reply_inbox("drop:q1", "Ship it")
        assert r3["delivered"] is False
        assert r3["item"]["status"] == "pending"
        assert r3["item"]["delivery_error"] == "rpc timeout"

    assert any("Delivery to terminal" in rec.message for rec in caplog.records)

    # 4. Retry succeeds with started=True -> marked answered, delivery_error cleared
    r4 = await service.reply_inbox("drop:q1", "Ship it")
    assert r4["delivered"] is True
    assert r4["item"]["status"] == "answered"
    assert r4["item"]["delivery_status"] == "delivered"
    assert r4["item"]["delivery_error"] is None
    listed_after = await service.list_inbox()
    assert listed_after["unread_count"] == 0
    assert listed_after["items"][0]["status"] == "answered"
    assert listed_after["items"][0]["delivery_error"] is None


@pytest.mark.asyncio
async def test_inbox_reply_skips_redelivery_once_answered_unless_forced(tmp_path):
    dropbox = tmp_path / "dropbox"
    inbox_dir = dropbox / "inbox"
    inbox_dir.mkdir(parents=True)
    (inbox_dir / "q1.md").write_text(
        "---\ntitle: Deploy?\nkind: question\nsource_terminal: t78\n---\nReady?"
    )

    sent: list[tuple[str, str]] = []

    class Bridge:
        async def list_terminals(self, all_terminals=False):
            return {"terminals": []}

        async def send_terminal(self, address, text, *, force=False):
            sent.append((address, text, force))
            return {"turn": 1, "started": True, "status": "running"}

    service = CockpitServices(project_root=tmp_path, bridge=Bridge(), dropbox_dir=dropbox)

    # Pending item delivers normally.
    first = await service.reply_inbox("drop:q1", "Ship it")
    assert first["delivered"] is True
    assert first["item"]["status"] == "answered"
    assert len(sent) == 1

    # Second POST on the answered item: no delivery, nothing persisted, HTTP-200-shaped result.
    second = await service.reply_inbox("drop:q1", "Ship it again")
    assert second["delivered"] is False
    assert second["delivery"] == {"sent": False, "skipped": True, "reason": "not_pending"}
    assert second["item"]["status"] == "answered"
    assert second["item"]["reply"] == "Ship it"
    assert len(sent) == 1
    # The skipped text was not written to the dropbox either.
    persisted = await service._find_inbox("drop:q1")
    assert persisted["status"] == "answered"
    assert persisted["reply"] == "Ship it"

    # Retry path on a failed delivery stays pending, so it still delivers.
    (inbox_dir / "q2.md").write_text(
        "---\ntitle: Rollback?\nkind: blocker\nsource_terminal: t79\n---\nNow?"
    )
    failed = await service._update_inbox(
        await service._find_inbox("drop:q2"), reply="no", delivery_status="failed"
    )
    assert failed["status"] == "pending"
    retried = await service.reply_inbox("drop:q2", "no")
    assert retried["delivered"] is True
    assert retried["item"]["status"] == "answered"
    assert len(sent) == 2

    # force=True bypasses the guard and re-delivers an answered item.
    forced = await service.reply_inbox("drop:q1", "Ship it again", True)
    assert forced["delivered"] is True
    assert forced["item"]["reply"] == "Ship it again"
    assert len(sent) == 3
    assert sent[-1] == ("t78", "Inbox reply (Deploy?): Ship it again", True)


def test_cockpit_ensure_aihead_publishes_snapshot_for_local_host_and_skips_it_for_remote_host(
    tmp_path, monkeypatch
):
    from dataclasses import dataclass

    toml_path = tmp_path / ".herdr-master.toml"
    toml_path.write_text(
        '[ai_head]\nautomode = true\n\n'
        '[ai_head.binding]\nkind = "pi"\nmodel = "litellm/coding-flash"\n',
        encoding="utf-8",
    )

    @dataclass
    class Result:
        state: str = "started"
        address: str = "t42"

    calls = []

    async def fake_ensure(**kwargs):
        calls.append(kwargs)
        return Result()

    monkeypatch.setattr("herdr_master.cockpit.services.ensure_core_aihead", fake_ensure)
    service = CockpitServices(project_root=tmp_path, bridge=SimpleNamespace())
    monkeypatch.setattr(
        service, "_resolve_host_harness_executable", AsyncMock(return_value="/host/bin/pi")
    )
    monkeypatch.setattr(service, "_resolve_launch_cwd", AsyncMock(return_value=tmp_path))
    monkeypatch.setattr(
        service, "_effective_config_path_for_launch", Mock(return_value=toml_path)
    )
    monkeypatch.setattr(service, "_label_custom_name", AsyncMock())

    asyncio.run(
        service.ensure_aihead(
            kind="pi", model="litellm/coding-flash", effort="high", cwd=str(tmp_path)
        )
    )
    local = calls[-1]
    snapshot_path = tmp_path / ".orchestration" / "aihead_startup_binding.json"
    assert snapshot_path.is_file()
    assert local["snapshot"] is not None
    assert local["snapshot_path"] == snapshot_path
    assert local["snapshot"]["coordinator"]["harness"] == "pi"
    assert local["snapshot"]["coordinator"]["model"] == "litellm/coding-flash"
    assert local["snapshot"]["coordinator"]["effort"] == "high"

    snapshot_path.unlink()
    asyncio.run(
        service.ensure_aihead(
            kind="pi",
            model="litellm/coding-flash",
            effort="high",
            cwd=str(tmp_path),
            on="host-b",
        )
    )
    remote = calls[-1]
    assert remote["snapshot"] is None
    assert remote["snapshot_path"] is None
    assert not snapshot_path.exists()


def test_reminder_capability_refuses_qualified_result_for_another_project_scope(
    tmp_path, monkeypatch
):
    from herdr_master.cockpit.reminders import Qualified, ReminderHostCapability

    service = CockpitServices(project_root=tmp_path, bridge=object())
    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    mismatched = ReminderHostCapability(
        Qualified("local", ("host", "core", str(tmp_path.parent.resolve())))
    )
    monkeypatch.setattr(
        "herdr_master.cockpit.reminder_host.qualify", lambda _root: mismatched
    )
    result = asyncio.run(service.reminder_capability())
    assert result.qualified is False
    assert result.reason == "scope_mismatch"


def test_sync_reminders_anchors_previous_to_first_idle_observation_and_unknown_restarts_grace(
    tmp_path, monkeypatch
):
    from herdr_master.cockpit.reminders import Qualified, ReminderHostCapability

    run_id = "a" * 32
    run_dir = tmp_path / ".orchestration" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "core-run.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "lifecycle": {"schema": 1},
                "binding": {
                    "run_id": run_id,
                    "parent": "p1",
                    "parent_generation": "1",
                },
                "attempts": [
                    {
                        "schema_version": 1,
                        "role": "scout",
                        "task_id": "scout",
                        "attempt": 1,
                        "launch_token": "tok1",
                        "address": "c1",
                        "generation": "5",
                        "state": "prompt_accepted",
                        "report_digest": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    class FakeBridge:
        def __init__(self):
            self.fail_reads = False
            self.terminals = [
                {
                    "address": "c1",
                    "parent": "p1",
                    "created_ms": 5,
                    "status": {"state": "idle", "app": "pi"},
                    "labels": {
                        "ergo.run": run_id,
                        "ergo.role": "scout",
                        "ergo.attempt": "1",
                        "ergo.token": "tok1",
                        "aihead.binding.harness": "pi",
                    },
                }
            ]

        async def list_terminals(self, all_terminals=False):
            return {"terminals": self.terminals}

        async def get_terminal(self, address):
            if self.fail_reads:
                raise OSError("temporary terminal read failure")
            return next((row for row in self.terminals if row["address"] == address), None)

    bridge = FakeBridge()
    service = CockpitServices(project_root=tmp_path, bridge=bridge)
    capability = ReminderHostCapability(
        Qualified("local", ("host", "local", str(tmp_path.resolve())))
    )
    monkeypatch.setattr(
        service, "_require_reminder_capability", AsyncMock(return_value=capability)
    )
    clock = [0.0]
    monkeypatch.setattr(
        "herdr_master.cockpit.services.time.time", lambda: clock[0]
    )
    for value in (0.0, 240.0, 300.0, 360.0):
        clock[0] = value
        asyncio.run(service.sync_reminders())

    ledger_path = tmp_path / ".orchestration" / "cockpit_reminders.json"
    document = json.loads(ledger_path.read_text(encoding="utf-8"))
    active = [
        row
        for row in document["records"]
        if row["kind"] == "idle_child_check" and row["state"] == "active"
    ]
    assert len(active) == 1
    idle_row = active[0]
    assert (
        idle_row["observations"]["previous"]["observed_at"]
        != idle_row["observations"]["current"]["observed_at"]
    )
    assert idle_row["delivery"]["state"] == "not_requested"
    assert idle_row["delivery"]["attempts"] == 0
    before = ledger_path.read_bytes()

    bridge.fail_reads = True
    clock[0] = 390.0
    asyncio.run(service.sync_reminders())
    assert ledger_path.read_bytes() == before
    bridge.fail_reads = False

    bridge.terminals[0]["status"]["state"] = "unknown"
    clock[0] = 420.0
    asyncio.run(service.sync_reminders())
    assert ledger_path.read_bytes() == before

    bridge.terminals[0]["status"]["state"] = "idle"
    clock[0] = 480.0
    asyncio.run(service.sync_reminders())
    assert ledger_path.read_bytes() == before
    document = json.loads(ledger_path.read_text(encoding="utf-8"))
    still_active = [
        row
        for row in document["records"]
        if row["kind"] == "idle_child_check" and row["state"] == "active"
    ]
    assert len(still_active) == 1
    assert still_active[0]["id"] == idle_row["id"]
