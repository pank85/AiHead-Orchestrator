import ast
import asyncio
import base64
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from herdr_master.cockpit.core_bridge import (
    CockpitError,
    CoreBridge,
    _resolve_executable,
    resolve_cockpit_socket,
)
from herdr_master.cockpit.services import MAX_ARTIFACT_BYTES, MAX_BROWSE_ENTRIES, CockpitServices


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
    monkeypatch.delenv("HC_SOCKET", raising=False)
    monkeypatch.setenv("HC_SESSION", "unwanted")
    monkeypatch.setattr(
        "herdr_master.cockpit.core_bridge.resolve_cockpit_socket",
        lambda *args, **kwargs: SimpleNamespace(socket_path=tmp_path / "core.sock"),
    )
    bridge = CoreBridge(socket_path=tmp_path / "core.sock")
    seen = {}

    async def spawn(*args, **kwargs):
        path = Path(args[3])
        seen.update(
            name=path.name,
            data=path.read_bytes(),
            mode=path.stat().st_mode & 0o777,
            env=kwargs["env"],
            path=path,
        )

        class Process:
            returncode = 0

            async def communicate(self):
                return b"/remote/image.png\n", b""

        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    result = await bridge.put_file("t1", "../../image.png", b"image")
    assert result == {"path": "/remote/image.png", "filename": "image.png", "size": 5}
    assert seen["name"] == "image.png" and seen["data"] == b"image"
    assert seen["mode"] == 0o600 and not seen["path"].exists()
    assert seen["env"]["HC_SOCKET"] == str(bridge.socket_path)
    assert "HC_SESSION" not in seen["env"]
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

    async def spawn(*args, **kwargs):
        class Process:
            returncode = 0

            async def communicate(self):
                return json.dumps({"bytes": 2, "path": expected_path}).encode() + b"\n", b""

        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    result = await bridge.put_file("t78", "foo.png", b"hi")
    assert result == {"path": expected_path, "filename": "foo.png", "size": 2}


@pytest.mark.parametrize("docker", [False, True])
def test_list_folders(tmp_path, monkeypatch, docker, hc_exec):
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
    bridge = SimpleNamespace(
        list_terminals=AsyncMock(
            return_value={
                "terminals": [
                    {"cwd": "/one"},
                    {"cwd": "/one"},
                    {"cwd": "/two"},
                    {},
                ]
            }
        )
    )
    bridge.socket_path = Path("/core.sock")
    hc_exec.side_effect = [_hc_reply("/host/home")]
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
    assert hc_exec.call_count == int(docker)
    cfg.projects.default_folder = None
    cfg.projects.favorites = []
    result = asyncio.run(service.list_folders())
    assert result["default_folder"] == ("" if docker else str(project.resolve()))
    assert result["shell_default_folder"] == result["default_folder"]
    assert hc_exec.call_count == int(docker)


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
    result = subprocess.run([node, "-"], input=script, text=True, capture_output=True, timeout=10)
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
def folder_browser(tmp_path, monkeypatch, hc_exec):
    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: False)
    hc_exec.side_effect = AssertionError("Native browsing must not call hc")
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
    return CockpitServices(project_root=project, bridge=object()), project, default, favorite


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


def _hc_reply(*records, **overrides):
    output = b"".join(os.fsencode(record) + b"\0" for record in records)
    reply = {"code": 0, "stdout": base64.b64encode(output).decode(), **overrides}
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=json.dumps(reply).encode())


@pytest.fixture
def hc_exec(monkeypatch):
    run = Mock()
    monkeypatch.setattr("herdr_master.cockpit.services.subprocess.run", run)
    return run


@pytest.fixture
def docker_browser(monkeypatch, hc_exec):
    cfg = SimpleNamespace(projects=SimpleNamespace(
        default_folder="/host/work", favorites=[SimpleNamespace(path="/other/favorite")],
    ))
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config", lambda _: cfg
    )
    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: True)
    monkeypatch.setenv("HC_SESSION", "other-session")
    service = CockpitServices(
        project_root=Path("/data/home"), bridge=SimpleNamespace(
            socket_path=Path("/core.sock"), list_terminals=AsyncMock(return_value={"terminals": []}),
        ), executable="/usr/local/bin/hc",
    )
    return service, hc_exec, cfg.projects


def test_docker_browse_lists_host_folders(docker_browser, monkeypatch):
    service, run, _ = docker_browser
    monkeypatch.setattr(os, "scandir", Mock(side_effect=AssertionError("Container scan")))
    run.side_effect = [
        _hc_reply("/srv/work", "/other/favorite", "/srv/work/child"),
        _hc_reply("Zulu", "alpha\nnew line", ".secret", "../escape", "/etc"),
    ]
    assert asyncio.run(service.browse_folders("/host/work/child")) == {
        "path": "/srv/work/child", "parent": "/srv/work",
        "directories": [
            {"name": name, "path": f"/srv/work/child/{name}"}
            for name in ("alpha\nnew line", "Zulu")
        ],
        "truncated": False,
    }
    resolve, listing = run.call_args_list
    assert resolve.args[0] == [
        "/usr/local/bin/hc", "exec", "--json", "--cwd", "/", "--timeout", "5",
        "realpath", "-mz", "--", "/host/work", "/other/favorite", "/host/work/child",
    ]
    assert listing.args[0][3:5] == ["--cwd", "/"]
    assert "find -P ." in listing.args[0][9]
    assert listing.args[0][-2:] == ["/srv/work/child", str(MAX_BROWSE_ENTRIES + 1)]
    assert listing.kwargs["env"]["HC_SOCKET"] == "/core.sock"
    assert "HC_SESSION" not in listing.kwargs["env"]


def test_docker_browse_roots_and_entry_cap(docker_browser):
    service, run, _ = docker_browser
    run.side_effect = [
        _hc_reply("/srv/work", "/etc/private"),
        _hc_reply("/srv/work", "/etc/private", "/srv/work"),
        _hc_reply(*(f"child-{i:03}" for i in range(MAX_BROWSE_ENTRIES + 1))),
    ]
    assert asyncio.run(service.browse_folders(None))["directories"] == [
        {"name": "/host/work", "path": "/host/work"},
    ]
    result = asyncio.run(service.browse_folders("/host/work"))
    assert result["parent"] is None
    assert result["truncated"] is True
    assert len(result["directories"]) == MAX_BROWSE_ENTRIES


def test_docker_browse_uses_live_recent_cwds(docker_browser):
    service, run, projects = docker_browser
    projects.default_folder = None
    projects.favorites = []
    first, second = "/host/projects/team/one", "/host/projects/two"
    service.bridge.list_terminals.return_value = {
        "terminals": [{"cwd": cwd} for cwd in (first, second, first, "", None)] + [{}],
    }
    result = asyncio.run(service.list_folders())
    assert result["default_folder"] == ""
    assert result["recent"] == [first, second]
    run.return_value = _hc_reply(first, second)
    assert asyncio.run(service.browse_folders(None))["directories"] == [
        {"name": first, "path": first}, {"name": second, "path": second},
    ]
    assert run.call_args.args[0][-2:] == [first, second]
    service.bridge.list_terminals.assert_awaited_with(all_terminals=False)

    for path, parent, names, branches in (
        (first, "/host/projects/team", ("child",), []),
        ("/host/projects/team", "/host/projects", ("one", "unrelated"), ["one"]),
        ("/host/projects", None, ("team", "two", "unrelated"), ["team", "two"]),
    ):
        run.side_effect = [_hc_reply(first, second, path), _hc_reply(*names)]
        result = asyncio.run(service.browse_folders(path))
        assert result["path"] == path
        assert result["parent"] == parent
        assert result["directories"] == [
            {"name": name, "path": f"{path}/{name}"} for name in (branches or names)
        ]
        assert run.call_args.args[0][11:] == [path, str(MAX_BROWSE_ENTRIES + 1), *branches]

    for path in ("/host", "/host/projects/unrelated"):
        run.reset_mock()
        run.side_effect = [_hc_reply(first, second, path)]
        with pytest.raises(CockpitError) as exc:
            asyncio.run(service.browse_folders(path))
        assert (exc.value.status_code, exc.value.code) == (403, "folder_forbidden")
        run.assert_called_once()


def test_docker_browse_excludes_container_paths(docker_browser):
    service, run, projects = docker_browser
    projects.default_folder = "/data/home/configured"
    projects.favorites = [SimpleNamespace(path="/app/skills"), SimpleNamespace(path="/alias")]
    service.bridge.list_terminals.return_value = {"terminals": [
        {"cwd": "/data/home"}, {"cwd": "/app"}, {"cwd": "/data"},
    ]}
    run.side_effect = [
        _hc_reply("/data/home", "/data"),
        _hc_reply("/data/home", "/data", "/data"), _hc_reply("home", "host-projects"),
    ]
    assert asyncio.run(service.browse_folders(None))["directories"] == [
        {"name": "/data", "path": "/data"},
    ]
    assert run.call_args.args[0][-2:] == ["/alias", "/data"]
    assert asyncio.run(service.browse_folders("/data"))["directories"] == [
        {"name": "host-projects", "path": "/data/host-projects"},
    ]
    run.reset_mock()
    for path in ("/data/home", "/app/skills"):
        with pytest.raises(CockpitError) as exc:
            asyncio.run(service.browse_folders(path))
        assert (exc.value.status_code, exc.value.code) == (403, "folder_forbidden")
    run.assert_not_called()


@pytest.mark.parametrize(("requested", "canonical"), [
    ("/host/work/link", "/srv/work-sibling"),
    ("/host/work/../escape", "/host/escape"),
    ("/host/work/link", "/srv/work/.hidden"),
    ("/host/work/link", "/etc/private"),
])
def test_docker_browse_rejects_host_realpath_escape(docker_browser, requested, canonical):
    service, run, _ = docker_browser
    run.return_value = _hc_reply("/srv/work", "/other/favorite", canonical)
    with pytest.raises(CockpitError) as exc:
        asyncio.run(service.browse_folders(requested))
    assert (exc.value.status_code, exc.value.code) == (403, "folder_forbidden")
    assert run.call_count == 1  # Do not list the rejected path.


def test_docker_browse_terminal_inventory_unavailable(docker_browser):
    service, run, _ = docker_browser
    service.bridge.list_terminals.side_effect = CockpitError(
        "private error details", status_code=503, code="core_unavailable",
    )
    with pytest.raises(CockpitError) as exc:
        asyncio.run(service.browse_folders(None))
    assert (exc.value.status_code, exc.value.code) == (404, "folder_unavailable")
    assert "private error details" not in str(exc.value)
    run.assert_not_called()


@pytest.mark.parametrize(("name", "failure"), [
    ("missing", _hc_reply(code=1, stderr="private error details: missing")),
    ("unreadable", _hc_reply(code=1, stderr="private error details")),
    ("no-hc", FileNotFoundError("private error details")),
    ("timeout", subprocess.TimeoutExpired("hc", 7)),
    ("truncated", _hc_reply("partial", truncated=True)),
])
def test_docker_browse_unavailable(docker_browser, name, failure):
    service, run, _ = docker_browser
    requested = f"/host/work/{name}"
    run.side_effect = [_hc_reply("/host/work", "/other/favorite", requested), failure]
    with pytest.raises(CockpitError, match="not available from the Cockpit") as exc:
        asyncio.run(service.browse_folders(requested))
    assert (exc.value.status_code, exc.value.code) == (404, "folder_unavailable")
    assert "private error details" not in str(exc.value)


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
    asyncio.run(service.ensure_aihead(cwd=str(folder / ".." / "project")))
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
        "herdr-master",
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
        master_coordinator=binding,
    )
    monkeypatch.setattr(
        "herdr_master.cockpit.services.load_effective_project_config", lambda _: cfg
    )
    service = CockpitServices(project_root=tmp_path, bridge=SimpleNamespace(socket_path="socket"))
    skills = {item["name"]: item["default_binding"] for item in service.list_skills()["skills"]}
    assert len(skills) == 5
    assert skills["aihead"] == {
        "harness": "pi",
        "model": "test/model",
        "effort": "low",
        "source": "config",
    }
    assert skills["ergo"]["model"] == "scout"
    assert skills["ergo"]["effort"] == "high"
    assert skills["orchestration"]["harness"] == "agy"
    assert skills["council"] == skills["herdr-master"] == skills["aihead"]
    cfg.models.default_squad = None
    cfg.master_coordinator = None
    skills = {item["name"]: item["default_binding"] for item in service.list_skills()["skills"]}
    assert skills["ergo"]["source"] == "catalog"
    assert skills["ergo"]["harness"]
    assert skills["herdr-master"]["source"] == "unset"


def test_rpc_and_events(tmp_path):
    async def run():
        calls = []

        async def handler(reader, writer):
            try:
                while line := await reader.readline():
                    request = json.loads(line)
                    method = request["method"]
                    calls.append(method)
                    result = (
                        {"seq": 1, "terminals": []}
                        if method == "events.subscribe"
                        else {"method": method}
                    )
                    writer.write(
                        (
                            json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result})
                            + "\n"
                        ).encode()
                    )
                    await writer.drain()
                    if method == "events.subscribe":
                        writer.write(b'{"jsonrpc":"2.0","method":"missed","params":{}}\n')
                        await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        path = tmp_path / "core.sock"
        server = await asyncio.start_unix_server(handler, path=str(path))
        os.chmod(path, 0o600)
        bridge = CoreBridge(socket_path=path)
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


def test_read_only_reconnects_but_mutation_never_retries(tmp_path):
    async def run():
        calls = []

        async def handler(reader, writer):
            try:
                while line := await reader.readline():
                    request = json.loads(line)
                    method = request["method"]
                    calls.append(method)
                    if method == "terminal.send" or calls.count(method) == 1:
                        break
                    writer.write(
                        (
                            json.dumps(
                                {"jsonrpc": "2.0", "id": request["id"], "result": {"ok": True}}
                            )
                            + "\n"
                        ).encode()
                    )
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        path = tmp_path / "core.sock"
        server = await asyncio.start_unix_server(handler, path=str(path))
        os.chmod(path, 0o600)
        bridge = CoreBridge(socket_path=path)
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
        service = CockpitServices(project_root=tmp_path, bridge=bridge)
        item = service.create_inbox({"kind": "question", "title": "Help", "body": "Details"})
        assert (await service.list_inbox())["unread_count"] == 2
        reply = await service.reply_inbox(item["id"], "answer")
        assert reply["item"]["status"] == "answered" and not reply["delivered"]
        await service.dismiss_inbox("live:t1")
        assert (await service.list_inbox())["unread_count"] == 0
        bridge.turn = 2
        assert (await service.list_inbox())["unread_count"] == 1
        await service.reply_inbox("live:t1", "yes", True)
        assert bridge.calls[-1] == ("t1", "Inbox reply (worker): yes", True)
        plan = service.create_plan({"title": "Plan", "plan": "body", "source_terminal": "t1"})
        assert service.list_plans()["pending_count"] == 1
        result = await service.decide_plan(plan["id"], "approve", "fine")
        assert result["delivered"] and result["plan"]["status"] == "approved"
        assert bridge.calls[-1][1] == "APPROVED: fine"
        assert service.get_plan(plan["id"])["views"]["plan"]["content"] == "body"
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
    service = CockpitServices(project_root=tmp_path, bridge=None)
    assert service.get_plan("run:progressed")["status"] == "approved_by_ai"
    assert service.get_plan("run:pending")["status"] == "pending"
    assert service.list_plans()["pending_count"] == 1
    asyncio.run(service.decide_plan("run:progressed", "archive"))
    assert service.get_plan("run:progressed")["status"] == "archived"
    assert service.list_plans()["pending_count"] == 1


def test_create_ai_approved_plan_persists(tmp_path):
    service = CockpitServices(project_root=tmp_path, bridge=None)
    plan = service.create_plan({"title": "Plan", "plan": "body", "status": "approved_by_ai"})
    assert plan["status"] == "approved_by_ai"
    reloaded = CockpitServices(project_root=tmp_path, bridge=None).get_plan(plan["id"])
    assert reloaded["status"] == "approved_by_ai"
    assert service.list_plans()["pending_count"] == 0


def test_discovered_plan_containment_and_decisions(tmp_path):
    run = tmp_path / ".orchestration" / "run"
    run.mkdir(parents=True)
    (run / "plan.md").write_text("Plan")
    (run / "spec.md").write_text("Spec")
    (run / "prompt.md").symlink_to(tmp_path / "secret")
    service = CockpitServices(project_root=tmp_path, bridge=None)
    plan = service.get_plan("run:run")
    assert plan["views"]["plan"]["content"] == "Plan"
    assert plan["views"]["prompt"]["content"] == ""
    assert plan["views"]["summary"]["content"]
    asyncio.run(service.decide_plan("run:run", "request_changes", "fix"))
    assert service.get_plan("run:run")["status"] == "changes_requested"


def test_delete_and_clear_inbox_and_plans(tmp_path):
    class Bridge:
        async def list_terminals(self, **kwargs):
            return {"terminals": [{"address": "t1", "labels": {"aihead.view": "question"}}]}

    async def run():
        service = CockpitServices(project_root=tmp_path, bridge=Bridge())
        pending = service.create_inbox({"kind": "question", "title": "Keep", "body": "body"})
        done = service.create_inbox({"kind": "update", "title": "Done", "body": "body"})
        await service.dismiss_inbox(done["id"])
        assert await service.clear_non_pending_inbox() == {"deleted_count": 1, "unread_count": 2}
        assert (await service._find_inbox(pending["id"])) == pending
        assert await service.delete_inbox_item("live:t1") == {"deleted": "live:t1"}
        assert (await service.list_inbox())["unread_count"] == 1
        assert await service.delete_inbox_item(pending["id"]) == {"deleted": pending["id"]}
        with pytest.raises(CockpitError) as missing:
            await service.delete_inbox_item(pending["id"])
        assert missing.value.status_code == 404
        keep = service.create_plan({"title": "Keep", "plan": "body"})
        service.create_plan({"title": "Done", "plan": "body", "status": "approved_by_ai"})
        root = tmp_path / ".orchestration"
        run = root / "done-run"
        run.mkdir()
        (run / "plan.md").write_text("body")
        (run / "handoff.md").write_text("done")
        assert service.clear_non_pending_plans() == {"deleted_count": 2, "pending_count": 1}
        assert not run.exists()
        assert service.get_plan(keep["id"]) == keep
        assert service.delete_plan(keep["id"]) == {"deleted": keep["id"]}

    asyncio.run(run())


def test_persona_store(tmp_path):
    from herdr_master.cockpit.services import CockpitServices

    directory = tmp_path / "persona"
    service = CockpitServices(project_root=tmp_path, bridge=None, persona_dir=directory)
    initial = service.get_persona()
    assert not initial["is_custom"] and "read_only: true" in initial["prompt"]
    saved = service.save_persona(prompt="custom", decisions="history\n")
    assert saved["is_custom"] and saved["prompt"] == "custom"
    assert directory.stat().st_mode & 0o777 == 0o700
    assert (directory / "human-architect.md").stat().st_mode & 0o777 == 0o600
    appended = service.append_persona_decision(topic="Scope", decision="Keep it small")
    assert "history\n## [" in appended["decisions"]
    assert "- **Decision:** Keep it small" in appended["decisions"]
    assert (directory / "decisions.md").stat().st_mode & 0o777 == 0o600
    reset = service.reset_persona()
    assert not reset["is_custom"] and reset["decisions"] == appended["decisions"]
    service.reset_persona()
    import pytest

    with pytest.raises(ValueError):
        service.append_persona_decision(topic=" ", decision="yes")
    with pytest.raises(ValueError):
        service.save_persona(prompt="not written", decisions=3)
    assert not (directory / "human-architect.md").exists()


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
        plans = service.list_plans()
        assert [p["id"] for p in plans["plans"]] == ["drop:p1"]
        assert plans["pending_count"] == 1
        detail = service.get_plan("drop:p1")
        assert detail["views"]["plan"]["content"] == "# Plan Body"
        assert detail["views"]["spec"]["content"] == "# Spec body"
        assert detail["views"]["summary"]["content"] == "# Summary body"
        assert detail["views"]["prompt"]["content"] == ""

        # Symlink plan deletion rejected with 403
        with pytest.raises(CockpitError) as exc:
            service.delete_plan("drop:badlink")
        assert exc.value.status_code == 403
        assert secret.exists()

        # Decide plan persists in plan_decisions and delivers
        decided = await service.decide_plan("drop:p1", "approve", "Looks good")
        assert decided["delivered"] is True
        assert decided["plan"]["status"] == "approved"
        assert bridge.calls[-1] == ("t78", "APPROVED: Looks good", False)
        assert service.get_plan("drop:p1")["status"] == "approved"

        # Clear non-pending plans unlinks approved drop-in plan
        cleared_plans = service.clear_non_pending_plans()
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


def test_discover_host_capabilities_and_install_skills_to_host(tmp_path):
    calls = []

    async def exec_probe(argv, *, timeout=15.0):
        calls.append(argv)
        script = argv[-1]
        if "__AIHEAD_PROBE_START__" in script:
            return {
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
            }
        assert "base64 -d | tar -xzf - -C \"$HOME\"" in script
        return {"exit_code": 0, "text": "__AIHEAD_SYNC_OK__\n"}

    bridge = SimpleNamespace(
        socket_path=tmp_path / "core.sock",
        exec_probe=exec_probe,
    )
    service = CockpitServices(project_root=tmp_path, bridge=bridge)

    caps = asyncio.run(service.discover_host_capabilities())
    assert caps["hostname"] == "dev-box"
    assert caps["home"] == "/home/hostuser"
    assert caps["harnesses"] == {
        "agy": "/home/hostuser/.local/bin/agy",
        "pi": "/home/hostuser/.pi/agent/bin/pi",
    }
    assert caps["detected_count"] == 2
    assert caps["missing_skills"] == {"pi": ["aihead"]}
    assert len(calls) == 1

    # Cached call should not re-probe unless refresh=True
    cached = asyncio.run(service.discover_host_capabilities())
    assert cached["hostname"] == "dev-box"
    assert len(calls) == 1

    sync = asyncio.run(service.install_skills_to_host())
    assert sync["ok"] is True
    assert sync["hostname"] == "dev-box"
    assert set(sync["harnesses"]) == {"agy", "pi"}
    assert sync["count"] > 0
    assert any(p.endswith("SKILL.md") for p in sync["installed_paths"])
    assert len(calls) == 3  # 1 initial probe + 1 refresh probe + 1 tar extract
