"""Read-only host-side transcript readers. Executed via Core's machine.exec.

This module deliberately depends only on the standard library, since the host
need not have the Cockpit package installed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

MAX_MESSAGES = 150
MAX_TEXT = 12_000
MAX_FILES = 80
MAX_TAIL = 8 * 1024 * 1024
LIVE_TIGHT_WINDOW_MS = 15_000
LIVE_STARTUP_WINDOW_MS = 60_000
_WIN_DRIVE_URI_RE = re.compile(r"^/[A-Za-z]:/")
_WIN_PATH_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|\\\\)")


def _norm_path(value):
    text = str(value or "").strip()
    if not text:
        return ""
    if _WIN_PATH_RE.match(text) or ("\\" in text and not text.startswith("/")):
        is_unc = text.startswith("\\\\") or text.startswith("//")
        body = text.replace("/", "\\")
        if is_unc:
            body = "\\\\" + re.sub(r"\\+", r"\\", body.lstrip("\\"))
        else:
            body = re.sub(r"\\+", r"\\", body)
        if len(body) > 3 or (len(body) > 1 and not re.match(r"^[A-Za-z]:\\$", body)):
            body = body.rstrip("\\")
        return body.casefold()
    if len(text) > 1:
        return text.rstrip("/")
    return text


def _file_uri_to_path(uri):
    if not isinstance(uri, str) or not uri.startswith("file:"):
        return ""
    parsed = urlparse(uri)
    decoded = unquote(parsed.path)
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        return f"//{parsed.netloc}{decoded}"
    if _WIN_DRIVE_URI_RE.match(decoded):
        return decoded[1:]
    return decoded


def millis(value):
    if isinstance(value, (int, float)):
        return int(value * 1000 if value < 100_000_000_000 else value)
    if isinstance(value, str):
        try:
            # Some harnesses write nanosecond precision; datetime accepts microseconds.
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            pass
    return 0


def text_content(content):
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "\n".join(
            part["text"]
            for part in content
            if isinstance(part, dict)
            and part.get("type", "text") in {"text", "input_text", "output_text"}
            and isinstance(part.get("text"), str)
        ).strip()
    return ""


# A complete inter-session Herdr-Core delivery, wherever it appears in the text.
_HC_BLOCK_RE = re.compile(r"(?is)<hc\b[^>]*>.*?</hc\s*>")
# A bracketed-paste wrapper as Claude transcripts record it (id repeated in the closing tag).
_PASTED_RE = re.compile(r"(?is)^<pasted_content\b[^>]*>(.*?)</pasted_content\s*>")


def _strip_hc(value):
    """Drop hc deliveries from *value*; empty string means nothing human remains."""
    value = value.strip()
    if not value or re.match(
        r"(?is)^(?:<hc\b|<agent[_ -]?message\b|<subagent_notification\b|"
        r"<environment_context>|<system-reminder>|\[internal\]|"
        r"\[message from |\[from (?:agent|session)|# AGENTS\.md instructions|"
        r"The following system message was injected|<command-name>|<local-command|"
        r"Report your completion to your direct parent terminal|REPORT:\s)",
        value,
    ):
        return ""
    pasted = _PASTED_RE.match(value)
    if pasted and pasted.end() == len(value) and not _strip_hc(pasted.group(1)):
        # Unwrap-and-drop only when the wrapper spans the whole value: a paste whose body is
        # exactly one hc block. Otherwise fall through so a typed question after the paste
        # survives (only the hc block itself is removed).
        return ""
    stripped = _HC_BLOCK_RE.sub("", value)
    # Defensive: an unclosed trailing open-tag tail (truncated delivery).
    stripped = re.sub(r"(?is)<hc\b[^>]*>[^<]*$", "", stripped)
    # A paste wrapper left empty once its hc block was removed carries nothing human.
    stripped = re.sub(r"(?is)<pasted_content\b[^>]*>\s*</pasted_content\s*>", "", stripped)
    stripped = stripped.strip()
    return stripped[:MAX_TEXT] if stripped else ""


def human_text(value):
    return _strip_hc(value)


def useful_answer(value):
    value = human_text(value)
    if not value or re.fullmatch(
        r"(?is)(?:ok(?:ay)?|ack(?:nowledged)?|received|done|thanks|"
        r"ελήφθη|εντάξει|οκ|έγινε|ευχαριστώ)[.!\s✅👍]*",
        value,
    ):
        return ""
    if re.match(r"(?i)^(?:\$ |hc (?:send|run|exec|kill|read|wait)\b)", value) and "\n" not in value:
        return ""
    return value


def json_records(path, *, tail=False):
    try:
        with path.open("rb") as handle:
            if tail and path.stat().st_size > MAX_TAIL:
                handle.seek(-MAX_TAIL, 2)
                handle.readline()
            for line in handle:
                try:
                    record = json.loads(line)
                    if isinstance(record, dict):
                        yield record
                except (ValueError, UnicodeError):
                    continue
    except OSError:
        return


def recent_files(root, pattern):
    if not root.is_dir():
        return []
    files = []
    for path in root.rglob(pattern):
        try:
            if path.is_file() and not path.is_symlink() and "subagents" not in path.parts:
                files.append((path.stat().st_mtime, path))
        except OSError:
            continue
    return [path for _, path in sorted(files, reverse=True)[:MAX_FILES]]


def candidate(kind, session_id, cwd, title, created, updated, path):
    if not session_id or not cwd:
        return None
    if re.search(r"(?i)\b(?:app-gate|bg-worker)\b", str(title or "")):
        return None
    return {
        "kind": kind,
        "id": str(session_id),
        "cwd": str(cwd),
        "title": str(title or ""),
        "created": millis(created),
        "updated": millis(updated),
        "path": str(path),
    }


def jsonl_candidates(home, kind):
    roots = {
        "codex": (home / ".codex/sessions", "rollout-*.jsonl"),
        "pi": (home / ".pi/agent/sessions", "*.jsonl"),
        "claude": (home / ".claude/projects", "*.jsonl"),
    }
    root, pattern = roots[kind]
    titles = {}
    if kind == "codex":
        for record in json_records(home / ".codex/session_index.jsonl", tail=True):
            titles[record.get("id")] = record.get("thread_name", "")
    for path in recent_files(root, pattern):
        for index, record in enumerate(json_records(path)):
            if index >= 100:
                break
            if kind == "codex" and record.get("type") == "session_meta":
                meta = record.get("payload", {})
                if meta.get("parent_thread_id") or isinstance(meta.get("source"), dict):
                    break  # internal Codex subagents have no Core terminal
                ident = meta.get("id")
                item = candidate(
                    kind,
                    ident,
                    meta.get("cwd"),
                    titles.get(ident),
                    meta.get("timestamp"),
                    path.stat().st_mtime,
                    path,
                )
                if item:
                    yield item
                break
            if kind == "pi" and record.get("type") == "session":
                item = candidate(
                    kind,
                    record.get("id"),
                    record.get("cwd"),
                    record.get("name"),
                    record.get("timestamp"),
                    path.stat().st_mtime,
                    path,
                )
                if item:
                    yield item
                break
            if kind == "claude" and record.get("cwd") and record.get("sessionId"):
                if record.get("isSidechain"):
                    break
                item = candidate(
                    kind,
                    record["sessionId"],
                    record["cwd"],
                    record.get("slug"),
                    record.get("timestamp"),
                    path.stat().st_mtime,
                    path,
                )
                if item:
                    yield item
                break


def open_database(path):
    try:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        return closing(sqlite3.connect(uri, uri=True, timeout=1))
    except (OSError, ValueError):
        return closing(sqlite3.connect(str(path), timeout=1))


def database_candidates(home, kind):
    if kind in {"opencode", "kilo"}:
        path = home / f".local/share/{kind}/{kind}.db"
        query = (
            "SELECT id, directory, title, time_created, time_updated FROM session "
            "WHERE coalesce(parent_id, '') = '' ORDER BY time_updated DESC LIMIT ?"
        )
    elif kind == "hermes":
        path = home / ".hermes/state.db"
        query = (
            "SELECT id, cwd, title, started_at, last_activity_at FROM sessions "
            "WHERE coalesce(parent_session_id, '') = '' AND source IN ('cli', 'tui') "
            "ORDER BY last_activity_at DESC LIMIT ?"
        )
    else:
        return
    if not path.is_file():
        return
    with open_database(path) as db:
        for ident, cwd, title, created, updated in db.execute(query, (MAX_FILES,)):
            item = candidate(kind, ident, cwd, title, created, updated, path)
            if item:
                yield item


def wire_fields(data):
    """Decode the protobuf wire fields used by Antigravity's saved trajectory."""
    index = 0

    def varint():
        nonlocal index
        result = 0
        for shift in range(0, 70, 7):
            byte = data[index]
            index += 1
            result |= (byte & 127) << shift
            if byte < 128:
                return result
        raise ValueError("invalid protobuf integer")

    while index < len(data):
        tag = varint()
        number, wire = tag >> 3, tag & 7
        if not number:
            raise ValueError("invalid protobuf field")
        if wire == 0:
            value = varint()
        elif wire in {1, 2, 5}:
            length = varint() if wire == 2 else (8 if wire == 1 else 4)
            value = data[index : index + length]
            index += length
            if len(value) != length:
                raise ValueError("truncated protobuf field")
        else:
            raise ValueError("unsupported protobuf wire type")
        yield number, value


def wire_value(data, *path):
    for number in path:
        if not isinstance(data, bytes):
            return None
        data = next((value for field, value in wire_fields(data) if field == number), None)
    return data


def agy_timestamp(metadata):
    seconds = wire_value(metadata, 1, 1)
    return millis(seconds) if isinstance(seconds, int) else 0


def agy_candidates(home):
    root = home / ".gemini/antigravity-cli"
    db_path = root / "conversation_summaries.db"
    if not db_path.is_file():
        return
    with open_database(db_path) as db:
        rows = db.execute(
            "SELECT conversation_id, workspace_uris, title, last_modified_time "
            "FROM conversation_summaries WHERE coalesce(parent_conversation_id, '') = '' "
            "ORDER BY last_modified_time DESC LIMIT ?",
            (MAX_FILES,),
        ).fetchall()
    for ident, uris, title, updated in rows:
        if not re.fullmatch(r"[a-zA-Z0-9-]+", ident):
            continue
        path = root / "conversations" / f"{ident}.db"
        if not path.is_file():
            continue
        try:
            uri = next(iter(json.loads(uris)), "")
            cwd = _file_uri_to_path(uri)
            with open_database(path) as db:
                first = db.execute("SELECT metadata FROM steps ORDER BY idx LIMIT 1").fetchone()
            created = agy_timestamp(first[0]) if first else 0
            item = candidate("agy", ident, cwd, title, created, updated, path)
            if item:
                yield item
        except (ValueError, TypeError, IndexError, sqlite3.Error):
            continue


def gemini_candidates(home):
    for path in recent_files(home / ".gemini/tmp", "session-*.json"):
        try:
            if path.stat().st_size > MAX_TAIL:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            # Gemini CLI writes project root into its per-project directory's .project_root.
            root_file = path.parent.parent / ".project_root"
            cwd = data.get("cwd") or (
                root_file.read_text(encoding="utf-8", errors="replace").strip()
                if root_file.is_file()
                else ""
            )
            item = candidate(
                "gemini",
                data.get("sessionId"),
                cwd,
                data.get("summary"),
                data.get("startTime"),
                data.get("lastUpdated"),
                path,
            )
            if item:
                yield item
        except (OSError, ValueError, TypeError):
            continue


def jsonl_turns(item):
    kind = item["kind"]
    for record in json_records(Path(item["path"]), tail=True):
        message = record.get("message") or record.get("payload") or {}
        timestamp = record.get("timestamp") or message.get("timestamp")
        if kind == "codex":
            if record.get("type") == "response_item" and message.get("type") == "message":
                if message.get("role") == "user":
                    yield "user", text_content(message.get("content")), timestamp, ""
                elif message.get("role") == "assistant" and message.get("phase") == "final_answer":
                    yield "assistant", text_content(message.get("content")), timestamp, ""
            # Older Codex transcripts have no phase on response items.
            elif record.get("type") == "event_msg" and message.get("type") == "task_complete":
                yield (
                    "assistant",
                    message.get("last_agent_message") or "",
                    timestamp,
                    message.get("turn_id", ""),
                )
        elif kind == "pi" and record.get("type") == "message":
            if message.get("role") == "user" or (
                message.get("role") == "assistant" and message.get("stopReason") == "stop"
            ):
                yield (
                    message["role"],
                    text_content(message.get("content")),
                    timestamp,
                    record.get("id", ""),
                )
        elif kind == "claude" and not record.get("isSidechain"):
            if record.get("type") == "user" and not record.get("isMeta"):
                yield (
                    "user",
                    text_content(message.get("content")),
                    timestamp,
                    record.get("uuid", ""),
                )
            elif record.get("type") == "assistant" and message.get("stop_reason") == "end_turn":
                yield (
                    "assistant",
                    text_content(message.get("content")),
                    timestamp,
                    message.get("id", ""),
                )


def database_turns(item):
    with open_database(item["path"]) as db:
        if item["kind"] == "hermes":
            records = db.execute(
                "SELECT role, content, timestamp, id, finish_reason, tool_calls FROM messages "
                "WHERE session_id = ? AND role IN ('user', 'assistant') AND active = 1 "
                "ORDER BY id DESC LIMIT 600",
                (item["id"],),
            ).fetchall()
            for role, content, timestamp, ident, finish, calls in reversed(records):
                if role == "user" or (not calls and finish in ("stop", "end_turn")):
                    yield role, text_content(content), timestamp, str(ident)
        else:
            records = db.execute(
                "SELECT id, time_created, data FROM message WHERE session_id = ? "
                "ORDER BY time_created DESC LIMIT 600",
                (item["id"],),
            ).fetchall()
            for ident, timestamp, raw in reversed(records):
                message = json.loads(raw)
                role = message.get("role")
                if role != "user" and not (role == "assistant" and message.get("finish") == "stop"):
                    continue
                parts = [
                    json.loads(row[0])
                    for row in db.execute(
                        "SELECT data FROM part WHERE message_id = ? ORDER BY time_created, id",
                        (ident,),
                    )
                ]
                yield role, text_content(parts), timestamp, ident


def agy_turns(item):
    with open_database(item["path"]) as db:
        rows = db.execute(
            "SELECT idx, step_type, metadata, step_payload FROM steps "
            "WHERE status = 3 AND step_type IN (14, 15) ORDER BY idx DESC LIMIT 600"
        ).fetchall()
    for index, kind, metadata, payload in reversed(rows):
        try:
            value = wire_value(payload, 19, 2) if kind == 14 else wire_value(payload, 20, 1)
            if isinstance(value, bytes):
                yield (
                    ("user" if kind == 14 else "assistant"),
                    value.decode("utf-8"),
                    agy_timestamp(metadata),
                    str(index),
                )
        except (ValueError, UnicodeError, IndexError, TypeError):
            continue


def gemini_turns(item):
    data = json.loads(Path(item["path"]).read_text(encoding="utf-8"))
    for message in data.get("messages", []):
        kind = message.get("type")
        if kind == "user" or (kind == "gemini" and not message.get("toolCalls")):
            yield (
                ("user" if kind == "user" else "assistant"),
                text_content(message.get("content")),
                message.get("timestamp"),
                message.get("id", ""),
            )


def completed_messages(item):
    kind = item["kind"]
    if kind in {"codex", "pi", "claude"}:
        turns = jsonl_turns(item)
    elif kind == "agy":
        turns = agy_turns(item)
    elif kind == "gemini":
        turns = gemini_turns(item)
    else:
        turns = database_turns(item)
    replies = []
    prompt = ""
    last_answer = ""
    for role, value, timestamp, event_id in turns:
        if role == "user":
            if value.strip():
                prompt = human_text(value)
                last_answer = ""
            continue
        answer = useful_answer(value)
        if not answer or answer == last_answer:
            continue
        last_answer = answer
        timestamp = millis(timestamp) or item["updated"]
        ident = hashlib.sha256(
            f"{kind}:{item['id']}:{event_id or timestamp}:{answer}".encode()
        ).hexdigest()
        replies.append({"id": ident, "text": answer, "user_text": prompt, "timestamp": timestamp})
        prompt = ""
    return replies[-MAX_MESSAGES:]


def matching_title(terminal, item):
    title = terminal.get("title", "").strip().casefold()
    session_title = item["title"].strip().casefold()
    return bool(
        title
        and session_title
        and (title == session_title or title.startswith(session_title + " | "))
    )


def _candidate_file_targets(item):
    targets = {_norm_path(item.get("path"))}
    if item.get("kind") == "agy" and item.get("id") and item.get("path"):
        conv_path = Path(item["path"])
        root = (
            conv_path.parent.parent
            if conv_path.parent.name == "conversations"
            else conv_path.parent
        )
        targets.add(_norm_path(root / "presence" / f"{item['id']}.lock"))
    return {target for target in targets if target}


def correlate(terminal, candidates, previous):
    """Prefer IDs/paths and exact titles; only infer from unique cwd/time pairs."""
    possible = [item for item in candidates if item["kind"] == terminal["kind"]]
    argv = terminal.get("argv", [])
    norm_argv = {_norm_path(arg) for arg in argv if isinstance(arg, str)}
    file_targets = set()
    if os.name != "nt":
        try:
            process_id = terminal.get("pid") if terminal.get("live") else 0
            for fd in Path(f"/proc/{int(process_id or 0)}/fd").iterdir():
                try:
                    file_targets.add(_norm_path(fd.readlink()))
                except OSError:
                    continue
        except (OSError, ValueError, TypeError):
            pass
    explicit = [
        item
        for item in possible
        if item["id"] in argv
        or item["path"] in argv
        or _norm_path(item["path"]) in norm_argv
        or bool(_candidate_file_targets(item) & file_targets)
        or any(arg.endswith("=" + item["id"]) for arg in argv if isinstance(arg, str))
    ]
    if explicit:
        return explicit[0] if len(explicit) == 1 else None
    term_cwd = _norm_path(terminal.get("cwd"))
    same_folder = [item for item in possible if _norm_path(item.get("cwd")) == term_cwd]
    titles = [item for item in same_folder if matching_title(terminal, item)]
    if titles:
        return titles[0] if len(titles) == 1 else None
    linked = [item for item in same_folder if item["id"] == previous]
    if linked:
        return linked[0]
    created = terminal.get("created", 0)
    if not created:
        return None
    finished = terminal.get("finished")
    if finished:
        plausible = [
            item
            for item in same_folder
            if created - 5_000 <= item["created"] <= finished + 5_000
        ]
        return plausible[0] if len(plausible) == 1 else None
    for window_ms in (LIVE_TIGHT_WINDOW_MS, LIVE_STARTUP_WINDOW_MS):
        plausible = [
            item
            for item in same_folder
            if created - 5_000 <= item["created"] <= created + window_ms
        ]
        if len(plausible) == 1:
            return plausible[0]
        if len(plausible) > 1:
            return None
    return None


def scan(home, terminals, links):
    candidates = []
    for kind in sorted({terminal["kind"] for terminal in terminals}):
        try:
            if kind in {"codex", "pi", "claude"}:
                candidates.extend(jsonl_candidates(home, kind))
            elif kind == "agy":
                candidates.extend(agy_candidates(home))
            elif kind == "gemini":
                candidates.extend(gemini_candidates(home))
            else:
                candidates.extend(database_candidates(home, kind))
        except (OSError, ValueError, TypeError, sqlite3.Error):
            continue
    matches = [
        (terminal, correlate(terminal, candidates, links.get(terminal["id"])))
        for terminal in terminals
    ]
    owners = {}
    for terminal, item in matches:
        if item:
            owners.setdefault((item["kind"], item["id"]), []).append(terminal)

    messages, new_links = [], {}
    for terminal, item in matches:
        if not item:
            continue
        matching = owners[(item["kind"], item["id"])]
        if len(matching) > 1:
            live = [owner for owner in matching if owner.get("live")]
            if len(live) != 1 or live[0] != terminal:
                continue
        new_links[terminal["id"]] = item["id"]
        try:
            for message in completed_messages(item):
                messages.append(
                    {
                        **message,
                        "session_id": terminal["id"],
                        "session_name": terminal["name"],
                        "harness": terminal["kind"],
                    }
                )
        except (OSError, ValueError, TypeError, sqlite3.Error):
            continue
    messages.sort(key=lambda message: (message["timestamp"], message["id"]), reverse=True)
    return {"links": new_links, "messages": messages[:MAX_MESSAGES]}


if __name__ == "__main__":
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    request = json.load(sys.stdin)
    print(
        json.dumps(
            scan(Path.home(), request["terminals"], request.get("links", {})), ensure_ascii=False
        )
    )
