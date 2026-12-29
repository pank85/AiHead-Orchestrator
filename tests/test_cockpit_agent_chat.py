"""Regression coverage for AgentChat transcript filtering and reply routing."""

import json
import sqlite3
from pathlib import Path

import pytest

from herdr_master.cockpit.agent_chat import AgentChat, terminal_session
from herdr_master.cockpit.agent_chat_host import (
    candidate,
    completed_messages,
    correlate,
    human_text,
    scan,
    useful_answer,
)
from herdr_master.cockpit.core_bridge import CockpitError

START = 1_798_000_000_000


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n")
    return path


def codex_message(role, value, timestamp, phase=None):
    return {
        "type": "response_item",
        "timestamp": timestamp,
        "payload": {
            "type": "message",
            "role": role,
            "phase": phase,
            "content": [
                {"type": "output_text" if role == "assistant" else "input_text", "text": value}
            ],
        },
    }


def test_codex_scan_filters_completion_and_correlates_without_guessing(tmp_path):
    root = tmp_path / ".codex"
    path = write_jsonl(
        root / "sessions/rollout-one.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "one", "cwd": "/work", "timestamp": START}},
            codex_message("user", "Please check the release", START + 1),
            codex_message("assistant", "Running the build", START + 2, "commentary"),
            codex_message("assistant", "The build passed.", START + 3, "final_answer"),
            {
                "type": "event_msg",
                "timestamp": START + 4,
                "payload": {
                    "type": "task_complete",
                    "last_agent_message": "The build passed.",
                    "turn_id": "same",
                },
            },
            codex_message("user", '<hc from="t2">internal work</hc>', START + 5),
            codex_message("assistant", "Ελήφθη", START + 6, "final_answer"),
            codex_message("user", "What next?", START + 7),
            codex_message("assistant", "Review the changes.", START + 8, "final_answer"),
        ],
    )
    write_jsonl(root / "session_index.jsonl", [{"id": "one", "thread_name": "Release"}])
    term = {
        "kind": "codex",
        "id": "t1",
        "name": "Main",
        "title": "Release | Project",
        "cwd": "/work",
        "created": START - 1000,
        "argv": [],
        "live": True,
    }
    result = scan(tmp_path, [term], {})
    assert result["links"] == {"t1": "one"}
    assert [(m["text"], m["user_text"]) for m in result["messages"]] == [
        ("Review the changes.", "What next?"),
        ("The build passed.", "Please check the release"),
    ]
    one = candidate("codex", "one", "/work", "Release", START, START, path)
    two = candidate("codex", "two", "/work", "Other", START, START, path)
    assert correlate({**term, "title": ""}, [one, two], None) is None
    assert correlate({**term, "title": "", "argv": ["--resume", "two"]}, [one, two], None) == two
    assert scan(tmp_path, [term, {**term, "id": "t2"}], {})["messages"] == []


@pytest.mark.parametrize("kind", ["pi", "claude"])
def test_jsonl_readers_keep_user_prompt_across_tools(tmp_path, kind):
    if kind == "pi":
        records = [
            {"type": "message", "message": {"role": "user", "content": "Fix it"}},
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "stopReason": "toolUse",
                    "content": "I will investigate",
                },
            },
            {"type": "message", "message": {"role": "toolResult", "content": "secret tool output"}},
            {
                "type": "message",
                "id": "final",
                "message": {
                    "role": "assistant",
                    "stopReason": "stop",
                    "content": "Fixed and verified.",
                },
            },
        ]
    else:
        records = [
            {"type": "user", "message": {"content": "Fix it"}},
            {
                "type": "assistant",
                "message": {"stop_reason": "tool_use", "content": "Investigating"},
            },
            {
                "type": "user",
                "message": {"content": [{"type": "tool_result", "content": "output"}]},
            },
            {
                "type": "assistant",
                "message": {
                    "stop_reason": "end_turn",
                    "id": "final",
                    "content": "Fixed and verified.",
                },
            },
        ]
    path = write_jsonl(tmp_path / "transcript.jsonl", records)
    item = candidate(kind, "session", "/work", "Task", START, START, path)
    messages = completed_messages(item)
    assert [(m["text"], m["user_text"]) for m in messages] == [("Fixed and verified.", "Fix it")]


def proto_int(number):
    out = bytearray()
    while number > 127:
        out.append((number & 127) | 128)
        number >>= 7
    out.append(number)
    return bytes(out)


def proto_field(number, value):
    return proto_int((number << 3) | 2) + proto_int(len(value)) + value


def test_antigravity_reader_reads_message_fields_not_command_steps(tmp_path):
    path = tmp_path / "conversation.db"
    timestamp = proto_field(1, b"\x08" + proto_int(START // 1000))
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE steps(idx, step_type, status, metadata, step_payload)")
        db.executemany(
            "INSERT INTO steps VALUES (?, ?, ?, ?, ?)",
            [
                (1, 14, 3, timestamp, proto_field(19, proto_field(2, b"Check the result"))),
                (2, 132, 3, timestamp, proto_field(20, proto_field(1, b"tool result"))),
                (3, 15, 2, timestamp, proto_field(20, proto_field(1, b"unfinished reply"))),
                (4, 15, 3, timestamp, proto_field(20, proto_field(1, b"Everything passed."))),
            ],
        )
    item = candidate("agy", "session", "/work", "Task", START, START, path)
    assert [(m["text"], m["user_text"]) for m in completed_messages(item)] == [
        ("Everything passed.", "Check the result")
    ]


class Bridge:
    socket_path = Path("/tmp/test-core.sock")

    def __init__(self):
        self.term = {
            "address": "t1",
            "state": "live",
            "created_ms": START,
            "foreground": {"name": "codex", "pid": 100, "cwd": "/work"},
            "name": "Main",
            "labels": {"aihead.role": "head"},
            "status": {"state": "working", "app": "codex"},
        }
        self.calls = []
        self.scan_count = 0

    async def list_terminals(self, *, all_terminals):
        return {"terminals": [self.term] if self.term else []}

    async def get_terminal(self, address):
        assert address == "t1"
        return self.term

    async def exec_with_stdin(self, argv, payload, *, timeout, on=None):
        assert argv[:2] == ["python3", "-c"]
        assert len(argv[2]) < 500
        self.scan_count += 1
        envelope = json.loads(payload)
        assert "code" in envelope and "payload" in envelope
        session = envelope["payload"]["terminals"][0]
        key = session["id"]
        messages = [
            {
                "id": str(i),
                "text": f"Response {i}",
                "user_text": "Question",
                "timestamp": START + i,
                "session_id": key,
                "session_name": "Main",
                "harness": "codex",
            }
            for i in range(160)
        ]
        return {
            "exit_code": 0,
            "text": json.dumps({"links": {key: "transcript"}, "messages": messages}),
            "stderr": "",
        }

    async def send_terminal(self, address, text, *, force):
        self.calls.append((address, text, force))
        return {"sent": True}


async def test_history_retained_cached_and_reply_target_verified(tmp_path):
    bridge = Bridge()
    chat = AgentChat(bridge, tmp_path)
    listing = await chat.list()
    key = listing["default_session"]
    assert len(listing["messages"]) == 150
    assert listing["messages"][0]["text"] == "Response 159"
    assert listing["sessions"][0]["linked"]
    assert listing["sessions"][0]["status"] == "working"
    await chat.list()
    assert bridge.scan_count == 1
    assert (await chat.send(key, "Reply"))["sent"]
    assert bridge.calls == [("t1", "Reply", False)]
    bridge.term["foreground"]["pid"] = 101
    with pytest.raises(CockpitError, match="Session changed"):
        await chat.send(key, "Do not send")
    assert len(bridge.calls) == 1
    bridge.term["state"] = "finished"
    restored = AgentChat(bridge, tmp_path)
    archived = await restored.list()
    assert len(restored.messages) == 150  # Keep captured history locally, outside the live feed.
    assert archived["messages"] == []
    assert archived["sessions"] == []
    assert archived["default_session"] is None
    assert bridge.scan_count == 1
    with pytest.raises(CockpitError, match="active session"):
        await restored.send(key, "Do not send")


def test_excluded_background_and_shell_sessions():
    term = Bridge().term
    assert terminal_session({**term, "name": "app-gate"}) is None
    assert terminal_session({**term, "name": "bg-worker"}) is None
    assert terminal_session({**term, "foreground": {"name": "bash", "pid": 100}}) is None


@pytest.mark.parametrize("kind", ["opencode", "kilo", "hermes", "gemini"])
def test_other_harness_readers_keep_only_completed_responses(tmp_path, kind):
    if kind == "gemini":
        path = tmp_path / "session.json"
        path.write_text(
            json.dumps(
                {
                    "messages": [
                        {"type": "user", "content": [{"text": "Check the service"}]},
                        {
                            "type": "gemini",
                            "content": "Running checks",
                            "toolCalls": [{"id": "tool"}],
                        },
                        {"type": "gemini", "content": "Service is healthy.", "id": "final"},
                    ]
                }
            )
        )
    else:
        path = tmp_path / "conversation.db"
        with sqlite3.connect(path) as db:
            if kind == "hermes":
                db.execute(
                    "CREATE TABLE messages(id, session_id, role, content, timestamp, "
                    "finish_reason, tool_calls, active)"
                )
                db.executemany(
                    "INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (1, "session", "user", "Check the service", START, None, None, 1),
                        (
                            2,
                            "session",
                            "assistant",
                            "Running checks",
                            START + 1,
                            "tool_calls",
                            "[]",
                            1,
                        ),
                        (
                            3,
                            "session",
                            "assistant",
                            "Service is healthy.",
                            START + 2,
                            "stop",
                            None,
                            1,
                        ),
                    ],
                )
            else:
                db.execute("CREATE TABLE message(id, session_id, time_created, data)")
                db.execute("CREATE TABLE part(id, message_id, time_created, data)")
                for i, role, finish, value in [
                    (1, "user", None, "Check the service"),
                    (2, "assistant", "tool-calls", "Running checks"),
                    (3, "assistant", "stop", "Service is healthy."),
                ]:
                    db.execute(
                        "INSERT INTO message VALUES (?, ?, ?, ?)",
                        (i, "session", START + i, json.dumps({"role": role, "finish": finish})),
                    )
                    db.execute(
                        "INSERT INTO part VALUES (?, ?, ?, ?)",
                        (i, i, START + i, json.dumps({"type": "text", "text": value})),
                    )
    item = candidate(kind, "session", "/work", "Task", START, START, path)
    assert [(m["text"], m["user_text"]) for m in completed_messages(item)] == [
        ("Service is healthy.", "Check the service")
    ]


async def test_background_poll_captures_history_without_browser(tmp_path, monkeypatch):
    import asyncio

    from herdr_master.cockpit import agent_chat

    monkeypatch.setattr(agent_chat, "POLL_SECONDS", 0.01)
    chat = AgentChat(Bridge(), tmp_path)
    chat.start()
    try:
        for _ in range(100):
            if chat.path.exists():
                break
            await asyncio.sleep(0.01)
        assert chat.path.exists()
        assert len(json.loads(chat.path.read_text())["messages"]) == 150
    finally:
        await chat.aclose()
    assert chat._task is None


def test_frozen_pyinstaller_host_reader_resolution(tmp_path, monkeypatch):
    import sys

    from herdr_master.cockpit import agent_chat, agent_chat_host

    # 1) Simulated frozen .pyc __file__ with sibling .py missing -> resolves via _MEIPASS
    fake_pyc = tmp_path / "frozen" / "agent_chat_host.pyc"
    fake_pyc.parent.mkdir(parents=True)
    fake_pyc.write_bytes(b"\x00\x00compiled-bytecode")
    meipass = tmp_path / "meipass"
    bundled = meipass / "herdr_master" / "cockpit" / "agent_chat_host.py"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("# bundled via MEIPASS\n", encoding="utf-8")

    monkeypatch.setattr(agent_chat_host, "__file__", str(fake_pyc))
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    assert agent_chat._resolve_host_reader_path() == bundled
    assert agent_chat._load_host_reader_source() == "# bundled via MEIPASS\n"

    # 2) Sibling .py next to .pyc takes priority over _MEIPASS
    sibling_py = fake_pyc.with_suffix(".py")
    sibling_py.write_text("# sibling py\n", encoding="utf-8")
    assert agent_chat._resolve_host_reader_path() == sibling_py
    assert agent_chat._load_host_reader_source() == "# sibling py\n"

    # 3) Missing .py and no _MEIPASS -> falls back to inspect.getsource(agent_chat_host)
    sibling_py.unlink()
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.setattr(agent_chat.inspect, "getsource", lambda mod: "# inspect fallback\n")
    assert agent_chat._resolve_host_reader_path() is None
    assert agent_chat._load_host_reader_source() == "# inspect fallback\n"


def test_stdin_bootstrap_runs_host_reader_with_tiny_argv(tmp_path):
    import subprocess
    import sys

    from herdr_master.cockpit.agent_chat import _HOST_BOOTSTRAP, _load_host_reader_source

    source = _load_host_reader_source()
    assert len(source) > 10_000
    assert len(_HOST_BOOTSTRAP) < 300

    envelope = json.dumps({"code": source, "payload": {"terminals": [], "links": {}}}).encode(
        "utf-8"
    )
    proc = subprocess.run(
        [sys.executable, "-c", _HOST_BOOTSTRAP],
        input=envelope,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    parsed = json.loads(proc.stdout.decode("utf-8"))
    assert parsed == {"links": {}, "messages": []}


async def test_stderr_does_not_corrupt_json_stdout_in_agent_chat(tmp_path):
    import base64

    from herdr_master.cockpit.core_bridge import CoreBridge

    class NoisyStderrBridge(CoreBridge):
        def __init__(self):
            self.socket_path = None
            self.connect_command = ("ssh", "devbox", "hc", "connect")
            self.exec_calls = []

        async def list_terminals(self, *, all_terminals=False):
            return {"terminals": [Bridge().term]}

        async def machine_exec(
            self, argv=None, *, line=None, cwd=None, env=None, input=None, on=None, timeout=None
        ):
            self.exec_calls.append((list(argv or []), cwd, on))
            if argv and argv[-1].startswith("import sys; print"):
                return {
                    "code": 0,
                    "stdout": base64.b64encode(b"3\n").decode("ascii"),
                    "stderr": base64.b64encode(b"DeprecationWarning: noisy\n").decode("ascii"),
                    "timed_out": False,
                }
            envelope = json.loads(input.decode("utf-8"))
            session = envelope["payload"]["terminals"][0]
            out = json.dumps(
                {
                    "links": {session["id"]: "tr-1"},
                    "messages": [
                        {
                            "id": "m1",
                            "text": "Clean answer",
                            "user_text": "Hi",
                            "timestamp": START + 10,
                            "session_id": session["id"],
                            "session_name": "Main",
                            "harness": "codex",
                        }
                    ],
                }
            ).encode("utf-8")
            return {
                "code": 0,
                "stdout": base64.b64encode(out).decode("ascii"),
                "stderr": base64.b64encode(b"WARNING: sqlite3/runtime noise\n").decode("ascii"),
                "timed_out": False,
            }

    bridge = NoisyStderrBridge()
    chat = AgentChat(bridge, tmp_path)
    listing = await chat.list()
    assert listing["error"] == ""
    assert len(listing["messages"]) == 1
    assert listing["messages"][0]["text"] == "Clean answer"
    # Verify bootstrap argv is tiny (not 22KB host source)
    scan_argv = bridge.exec_calls[-1][0]
    assert len(scan_argv[2]) < 300


async def test_agent_chat_groups_sessions_by_machine_and_routes_on(tmp_path):
    import base64

    def b64(text: str) -> str:
        return base64.b64encode(text.encode("utf-8")).decode("ascii")

    local_term = {
        "address": "t1",
        "state": "live",
        "created_ms": START,
        "foreground": {"name": "codex", "pid": 100, "cwd": "/work"},
        "name": "LocalMain",
        "labels": {"aihead.role": "head"},
        "status": {"state": "working", "app": "codex"},
    }
    win_term = {
        "address": "winbox/t2",
        "machine": "winbox",
        "state": "live",
        "created_ms": START + 1,
        "foreground": {"name": "claude.exe", "pid": 200, "cwd": r"C:\Work"},
        "name": "WinWorker",
        "labels": {},
        "status": {"state": "idle", "app": "claude"},
    }
    no_py_term = {
        "address": "minimal/t3",
        "machine": "minimal",
        "state": "live",
        "created_ms": START + 2,
        "foreground": {"name": "pi", "pid": 300, "cwd": "/srv"},
        "name": "MinimalWorker",
        "labels": {},
        "status": {"state": "idle", "app": "pi"},
    }

    assert terminal_session(local_term)["machine"] is None
    assert terminal_session(win_term)["machine"] == "winbox"

    probe_log: list[tuple[str | None, list[str]]] = []
    exec_log: list[tuple[str | None, list[str], list[str]]] = []

    class MultiMachineBridge:
        socket_path = None
        connect_command = ("ssh", "hub", "hc", "connect")

        async def list_terminals(self, *, all_terminals=False):
            return {"terminals": [local_term, win_term, no_py_term]}

        async def machine_exec(self, *, argv, timeout=None, on=None, **_kwargs):
            probe_log.append((on, list(argv)))
            if on is None and argv[0] == "python3":
                return {"code": 0, "stdout": b64("3\n"), "stderr": b64("")}
            if on == "winbox" and argv[:2] == ["py", "-3"]:
                return {"code": 0, "stdout": b64("3\n"), "stderr": b64("")}
            return {"code": 127, "stdout": b64(""), "stderr": b64("not found")}

        async def exec_with_stdin(self, argv, payload, *, timeout, on=None):
            envelope = json.loads(payload.decode("utf-8"))
            terms = envelope["payload"]["terminals"]
            exec_log.append((on, list(argv), [t["address"] for t in terms]))
            session = terms[0]
            return {
                "exit_code": 0,
                "text": json.dumps(
                    {
                        "links": {session["id"]: f"tr-{on or 'local'}"},
                        "messages": [
                            {
                                "id": f"msg-{on or 'local'}",
                                "text": f"Reply from {on or 'local'}",
                                "user_text": "Ping",
                                "timestamp": START + (20 if on == "winbox" else 10),
                                "session_id": session["id"],
                                "session_name": session["name"],
                                "harness": session["kind"],
                            }
                        ],
                    }
                ),
                "stderr": "",
            }

    chat = AgentChat(MultiMachineBridge(), tmp_path)
    listing = await chat.list()

    # Local and winbox both succeeded despite minimal lacking Python 3
    assert chat._python_argv_by_machine == {None: ["python3"], "winbox": ["py", "-3"]}
    assert [m["id"] for m in listing["messages"]] == ["msg-winbox", "msg-local"]
    assert "[minimal]" in listing["error"] and "Python 3" in listing["error"]

    # Each machine scan received ONLY its own terminals and matching on= target
    assert [(on, addrs) for on, _, addrs in exec_log] == [
        (None, ["t1"]),
        ("winbox", ["winbox/t2"]),
    ]
    assert exec_log[0][1][:2] == ["python3", "-c"]
    assert exec_log[1][1][:3] == ["py", "-3", "-c"]
    assert all(len(argv[-1]) < 300 for _, argv, _ in exec_log)

    # Second scan reuses cached _python_argv_by_machine (no re-probing for local/winbox)
    probe_count_before = len(probe_log)
    await chat.list(refresh=True)
    new_probes = probe_log[probe_count_before:]
    assert all(on == "minimal" for on, _ in new_probes)


def test_terminal_session_reads_status_title_fallback():
    base = Bridge().term
    agy_term = {
        **base,
        "title": "",
        "foreground": {"name": "agy", "pid": 4242, "cwd": "/work"},
        "status": {
            "app": "antigravity",
            "state": "working",
            "title": "Initialize AiHead orchestrator persona",
        },
    }
    session = terminal_session(agy_term)
    assert session is not None
    assert session["kind"] == "agy"
    assert session["title"] == "Initialize AiHead orchestrator persona"

    # Explicit non-blank term.title still takes precedence over status.title
    explicit = terminal_session({**agy_term, "title": "Explicit Terminal Title"})
    assert explicit is not None
    assert explicit["title"] == "Explicit Terminal Title"

    # Non-dict status does not crash
    str_status = terminal_session({**base, "title": "", "status": "working"})
    assert str_status is not None
    assert str_status["title"] == ""

    # Excluded names in status.title are still filtered out
    excluded_term = {**agy_term, "status": {**agy_term["status"], "title": "bg-worker"}}
    assert terminal_session(excluded_term) is None


def test_agy_presence_lock_fd_correlates_live_session(tmp_path, monkeypatch):
    from herdr_master.cockpit import agent_chat_host

    root = tmp_path / ".gemini" / "antigravity-cli"
    conv_a = root / "conversations" / "aaa-111.db"
    conv_b = root / "conversations" / "bbb-222.db"
    lock_b = root / "presence" / "bbb-222.lock"
    conv_a.parent.mkdir(parents=True)
    lock_b.parent.mkdir(parents=True)
    conv_a.write_bytes(b"")
    conv_b.write_bytes(b"")
    lock_b.write_bytes(b"")

    fake_proc_fd = tmp_path / "proc" / "1113222" / "fd"
    fake_proc_fd.mkdir(parents=True)
    (fake_proc_fd / "7").symlink_to(lock_b)

    real_path = agent_chat_host.Path

    def fake_path(value):
        if str(value) == "/proc/1113222/fd":
            return real_path(fake_proc_fd)
        return real_path(value)

    monkeypatch.setattr(agent_chat_host.os, "name", "posix")
    monkeypatch.setattr(agent_chat_host, "Path", fake_path)

    cand_a = candidate("agy", "aaa-111", "/work", "Session A", START, START, conv_a)
    cand_b = candidate("agy", "bbb-222", "/work", "Session B", START, START, conv_b)
    term = {
        "kind": "agy",
        "id": "t29t:1:1113222",
        "name": "aihead",
        "title": "",
        "cwd": "/work",
        "created": START - 1000,
        "finished": None,
        "argv": [],
        "pid": 1113222,
        "live": True,
    }
    assert correlate(term, [cand_a, cand_b], None) == cand_b


def test_live_session_tight_window_disambiguates_busy_cwd(tmp_path):
    path = tmp_path / "transcript.jsonl"
    # Build 25 candidates in the same busy cwd: 12 older, 1 real startup match, 12 newer
    candidates = []
    for idx in range(1, 13):
        ts = START - idx * 60_000
        candidates.append(candidate("pi", f"old-{idx}", "/work", "", ts, ts, path))
    target = candidate("pi", "target-live", "/work", "", START + 450, START + 450, path)
    candidates.append(target)
    # Include a child spawned 20s later (outside 15s tight window, inside 60s) plus 11 later ones
    candidates.append(
        candidate("pi", "child-20s", "/work", "", START + 20_300, START + 20_300, path)
    )
    for idx in range(1, 12):
        ts = START + (idx + 1) * 90_000
        candidates.append(candidate("pi", f"new-{idx}", "/work", "", ts, ts, path))

    term = {
        "kind": "pi",
        "id": "t27s:1:100",
        "name": "aihead",
        "title": "pi - work",
        "cwd": "/work",
        "created": START,
        "finished": None,
        "argv": [],
        "pid": 0,
        "live": True,
    }
    assert correlate(term, candidates, None) == target

    # Slow startup (35s after terminal launch) still links if unique within 60s startup window
    slow_target = candidate("pi", "slow-live", "/work", "", START + 35_000, START + 35_000, path)
    only_distant = [
        candidate("pi", "old-far", "/work", "", START - 120_000, START - 120_000, path),
        slow_target,
        candidate("pi", "new-far", "/work", "", START + 120_000, START + 120_000, path),
    ]
    assert correlate(term, only_distant, None) == slow_target


def test_live_session_does_not_mislink_when_no_candidate_fits_or_ambiguous(tmp_path):
    path = tmp_path / "transcript.jsonl"
    term = {
        "kind": "pi",
        "id": "t99:1:0",
        "name": "worker",
        "title": "",
        "cwd": "/work",
        "created": START,
        "finished": None,
        "argv": [],
        "pid": 0,
        "live": True,
    }
    # Only candidates outside [-5s, +60s] -> must not mis-link
    outside = [
        candidate("pi", "too-old", "/work", "", START - 10_000, START - 10_000, path),
        candidate("pi", "too-new", "/work", "", START + 75_000, START + 75_000, path),
    ]
    assert correlate(term, outside, None) is None

    # Two candidates both within the 15s tight window -> ambiguous -> must return None
    ambiguous_tight = [
        candidate("pi", "a", "/work", "", START + 500, START + 500, path),
        candidate("pi", "b", "/work", "", START + 4_000, START + 4_000, path),
    ]
    assert correlate(term, ambiguous_tight, None) is None

    # Two candidates both within [15s, 60s] -> ambiguous -> must return None
    ambiguous_startup = [
        candidate("pi", "a", "/work", "", START + 25_000, START + 25_000, path),
        candidate("pi", "b", "/work", "", START + 45_000, START + 45_000, path),
    ]
    assert correlate(term, ambiguous_startup, None) is None


async def test_agent_chat_local_missing_python_keeps_healthy_peer_sessions_and_messages(tmp_path):
    import base64

    def b64(text: str) -> str:
        return base64.b64encode(text.encode("utf-8")).decode("ascii")

    local_win_term = {
        "address": "t1",
        "state": "live",
        "created_ms": START,
        "foreground": {"name": "codex.exe", "pid": 111, "cwd": r"C:\Work"},
        "name": "LocalWin",
        "labels": {},
        "status": {"state": "idle", "app": "codex"},
    }
    # Peer terminal omits explicit 'machine' field — inferred from 'hp/t2' prefix
    hp_peer_term = {
        "address": "hp/t2",
        "state": "live",
        "created_ms": START + 5,
        "foreground": {"name": "claude", "pid": 222, "cwd": "/srv/app"},
        "name": "HpAgent",
        "labels": {"aihead.role": "head"},
        "status": {"state": "working", "app": "claude"},
    }
    seen_timeouts: list[int] = []

    class MixedBridge:
        socket_path = Path("/tmp/local.sock")

        async def list_terminals(self, *, all_terminals=False):
            return {"terminals": [local_win_term, hp_peer_term]}

        async def machine_exec(self, *, argv, timeout=None, on=None, **_kwargs):
            if on == "hp" and argv[0] == "python3":
                return {"code": 0, "stdout": b64("3\n"), "stderr": b64("")}
            return {"code": 9009, "stdout": b64(""), "stderr": b64("not found")}

        async def exec_with_stdin(self, argv, payload, *, timeout, on=None):
            assert on == "hp"
            seen_timeouts.append(timeout)
            envelope = json.loads(payload.decode("utf-8"))
            session = envelope["payload"]["terminals"][0]
            return {
                "exit_code": 0,
                "text": json.dumps(
                    {
                        "links": {session["id"]: "tr-hp"},
                        "messages": [
                            {
                                "id": "msg-hp-1",
                                "text": "Healthy reply from hp",
                                "user_text": "Status?",
                                "timestamp": START + 50,
                                "session_id": session["id"],
                                "session_name": "HpAgent",
                                "harness": "claude",
                            }
                        ],
                    }
                ),
                "stderr": "",
            }

    chat = AgentChat(MixedBridge(), tmp_path)
    listing = await chat.list()

    assert [m["id"] for m in listing["messages"]] == ["msg-hp-1"]
    sessions_by_addr = {s["address"]: s for s in listing["sessions"]}
    assert sessions_by_addr["hp/t2"]["linked"] is True
    assert sessions_by_addr["t1"]["linked"] is False
    assert "[local]" in listing["error"]
    assert "Python 3" in listing["error"]
    assert seen_timeouts == [20]


@pytest.mark.parametrize(
    ("mode", "expected_fragment"),
    [
        ("reply_timed_out", "Timed out probing Python 3 on hp"),
        ("rpc_504", "peer rpc timed out"),
        ("rpc_404_machine", "machine 'hp' not found"),
        ("rpc_502_unreachable", "peer hp unreachable"),
    ],
)
async def test_agent_chat_detect_python_does_not_swallow_or_cache_transient_errors(
    tmp_path, mode, expected_fragment
):
    import base64

    def b64(text: str) -> str:
        return base64.b64encode(text.encode("utf-8")).decode("ascii")

    hp_term = {
        "address": "hp/t9",
        "machine": "hp",
        "state": "live",
        "created_ms": START,
        "foreground": {"name": "pi", "pid": 303, "cwd": "/work"},
        "name": "HpPi",
        "labels": {},
        "status": {"state": "idle", "app": "pi"},
    }
    state = {"healthy": False, "probe_calls": 0}

    class FlakyPeerBridge:
        socket_path = Path("/tmp/local.sock")

        async def list_terminals(self, *, all_terminals=False):
            return {"terminals": [hp_term]}

        async def machine_exec(self, *, argv, timeout=None, on=None, **_kwargs):
            state["probe_calls"] += 1
            if state["healthy"]:
                return {"code": 0, "stdout": b64("3\n"), "stderr": b64("")}
            if mode == "reply_timed_out":
                return {"code": None, "stdout": "", "stderr": "", "timed_out": True}
            if mode == "rpc_504":
                raise CockpitError("peer rpc timed out", status_code=504, code="probe_timeout")
            if mode == "rpc_404_machine":
                raise CockpitError("machine 'hp' not found", status_code=404, code="core_rpc_error")
            raise CockpitError("peer hp unreachable", status_code=502, code="core_rpc_error")

        async def exec_with_stdin(self, argv, payload, *, timeout, on=None):
            envelope = json.loads(payload.decode("utf-8"))
            session = envelope["payload"]["terminals"][0]
            return {
                "exit_code": 0,
                "text": json.dumps(
                    {
                        "links": {session["id"]: "tr-recovered"},
                        "messages": [
                            {
                                "id": "msg-recovered",
                                "text": "Recovered!",
                                "user_text": "Hello",
                                "timestamp": START + 100,
                                "session_id": session["id"],
                                "session_name": "HpPi",
                                "harness": "pi",
                            }
                        ],
                    }
                ),
                "stderr": "",
            }

    chat = AgentChat(FlakyPeerBridge(), tmp_path)
    first = await chat.list()
    assert expected_fragment in first["error"]
    assert "Python 3 was not found" not in first["error"]
    # Must fail fast on first candidate (not burn 3 timeouts) and NOT permanently cache 'hp'
    assert state["probe_calls"] == 1
    assert "hp" not in chat._python_unavailable_machines

    # Once the peer recovers, the next poll succeeds without needing manual refresh=True
    state["healthy"] = True
    chat.last_poll = 0.0
    recovered = await chat.list()
    assert recovered["error"] == ""
    assert [m["id"] for m in recovered["messages"]] == ["msg-recovered"]
    assert recovered["sessions"][0]["linked"] is True


HC_BLOCK = '<hc from="t9" to="me">\ninter-session delivery\nline two\n</hc>'


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(
            f'<pasted_content id="a1b2">{HC_BLOCK}</pasted_content>', "", id="pasted-wrapped-hc"
        ),
        pytest.param(HC_BLOCK, "", id="bare-anchored-hc"),
        pytest.param(f"before\n{HC_BLOCK}\nafter", "before\n\nafter", id="mid-string-hc-stripped"),
        pytest.param(
            'real question\n<hc from="t9">truncated tail',
            "real question",
            id="unclosed-trailing-open-tag",
        ),
        pytest.param(
            '<pasted_content id="c3d">def f():\n    return 1\n\nprint(f())</pasted_content>',
            '<pasted_content id="c3d">def f():\n    return 1\n\nprint(f())</pasted_content>',
            id="plain-multiline-paste-kept",
        ),
        pytest.param(
            f'<pasted_content id="a1b2">{HC_BLOCK}</pasted_content>\nwhat do you think?',
            "what do you think?",
            id="pasted-hc-plus-trailing-typed-text-keeps-question",
        ),
        pytest.param(
            f'what do you think?\n<pasted_content id="a1b2">{HC_BLOCK}</pasted_content>',
            "what do you think?",
            id="typed-text-before-pasted-hc-still-kept",
        ),
    ],
)
def test_human_text_drops_hc_deliveries(raw, expected):
    assert human_text(raw) == expected
    assert useful_answer(raw) == expected


async def test_payload_hides_legacy_leaked_hc_entries_at_serve_time(tmp_path):
    chat = AgentChat(Bridge(), tmp_path)
    chat.messages = [
        {
            "id": "leak",
            "session_id": "t1",
            "text": f'<pasted_content id="x">{HC_BLOCK}</pasted_content>',
            "user_text": HC_BLOCK,
        },
        {"id": "kept", "session_id": "t1", "text": "Response 1", "user_text": "hello"},
    ]
    chat.links["t1"] = {"machine": "m1"}
    chat.sessions = {
        "t1": {
            "id": "t1",
            "address": "t1",
            "name": "Main",
            "kind": "codex",
            "live": True,
            "status": "working",
            "parent": None,
            "head": None,
        }
    }
    payload = chat._payload()
    assert [message["id"] for message in payload["messages"]] == ["kept"]
    assert len(chat.messages) == 2  # store untouched


async def test_payload_hides_realistic_legacy_leak_but_keeps_genuine_user_text(tmp_path):
    # Legacy shape: a genuine assistant answer whose user_text was the leaked paste-wrapped
    # hc delivery recorded from the OLD human_text (the question itself was never typed).
    chat = AgentChat(Bridge(), tmp_path)
    chat.messages = [
        {"id": "legacy", "session_id": "t1", "text": "The answer is 4.", "user_text": HC_BLOCK},
        {
            "id": "prompt-only",
            "session_id": "t1",
            "text": f'<pasted_content id="x">{HC_BLOCK}</pasted_content>',
            "user_text": "what is 2+2?",
        },
        {"id": "leak", "session_id": "t1", "text": "", "user_text": HC_BLOCK},
    ]
    chat.links["t1"] = {"machine": "m1"}
    chat.sessions = dict(chat.sessions, t1=dict(SESSION, id="t1", address="t1"))
    payload = chat._payload()
    # The leaked hc user_text is hidden from the You bubble; the genuine answer stays. A
    # message with nothing human left on either side is dropped entirely.
    assert [(m["id"], m["text"], m["user_text"]) for m in payload["messages"]] == [
        ("legacy", "The answer is 4.", ""),
        ("prompt-only", "", "what is 2+2?"),
    ]
    assert len(chat.messages) == 3  # store untouched


SESSION = {
    "id": "t1",
    "address": "t1",
    "name": "Main",
    "kind": "codex",
    "live": True,
    "status": "working",
    "parent": None,
    "head": None,
}
