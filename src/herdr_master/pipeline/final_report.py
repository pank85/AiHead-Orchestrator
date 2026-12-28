"""Strict final-report wire line parsing and transcript qualification.

The production ``CoreErgoAdapter.read_terminal`` contract (plan v5 §2.3) is
``{"address": str, "lines": int, "truncated": bool, "text": str}``.  A transport
adapter converts that raw transcript ``text`` into the final-assistant
boundary; nothing outside the contract shape is required or trusted, and the
transport table stays empty until a live qualification fixture is committed.

The Pi-on-Core adapter models the byte stream of Pi's interactive main-screen
renderer closely enough to isolate the last complete assistant message: Pi
brackets every user message and every tool-free assistant message with OSC 133
zone markers, paints every user-message row with the ``userMessageBg``
background, and rewrites growing rows in place with carriage returns and
cursor moves.  Messages that contain tool calls carry no markers and are
never read.  When the text keeps no markers the boundary is unreadable and
nothing qualifies.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Mapping

FINAL_REPORT_PREFIX = "AIHEAD_FINAL_REPORT_V1"
WIRE_KEYS = ("run_id", "role", "task_id", "attempt", "nonce", "report_digest")
_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class FinalReport:
    run_id: str
    role: str
    task_id: str
    attempt: int
    nonce: str
    report_digest: str


def build_final_report_line(
    *,
    run_id: str,
    role: str,
    task_id: str,
    attempt: int,
    nonce: str,
    report_digest: str,
) -> str:
    payload = {
        "run_id": run_id,
        "role": role,
        "task_id": task_id,
        "attempt": attempt,
        "nonce": nonce,
        "report_digest": report_digest,
    }
    _validate_values(payload)
    return f"{FINAL_REPORT_PREFIX} " + json.dumps(
        payload, sort_keys=False, separators=(",", ":"), ensure_ascii=False
    )


def _validate_values(payload: Mapping[str, Any]) -> None:
    if tuple(payload.keys()) != WIRE_KEYS:
        raise ValueError("final report keys are missing, extra, or out of order")
    if not isinstance(payload["run_id"], str) or not _HEX32.fullmatch(payload["run_id"]):
        raise ValueError("final report has invalid run_id")
    if not isinstance(payload["role"], str) or not payload["role"]:
        raise ValueError("final report has invalid role")
    if not isinstance(payload["task_id"], str) or not payload["task_id"]:
        raise ValueError("final report has invalid task_id")
    attempt = payload["attempt"]
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise ValueError("final report has invalid attempt")
    if not isinstance(payload["nonce"], str) or not _HEX32.fullmatch(payload["nonce"]):
        raise ValueError("final report has invalid nonce")
    if not isinstance(payload["report_digest"], str) or not _HEX64.fullmatch(payload["report_digest"]):
        raise ValueError("final report has invalid report_digest")


def parse_final_report_line(text: str) -> FinalReport | None:
    if not isinstance(text, str):
        return None
    # Transcripts may carry the report on one line among other output. Find
    # candidate report lines; anything that is not exactly one canonical line
    # (or carries trailing prose) parses as None.
    candidates = [
        stripped
        for stripped in (raw.strip() for raw in text.splitlines())
        if stripped.startswith(FINAL_REPORT_PREFIX + " ")
    ]
    if len(candidates) != 1:
        return None
    line = candidates[0]
    raw_payload = line[len(FINAL_REPORT_PREFIX) + 1 :]
    pairs: list[tuple[str, Any]] = []

    def hook(items):
        pairs.extend(items)
        return dict(items)

    try:
        payload = json.loads(raw_payload, object_pairs_hook=hook)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        if tuple(key for key, _ in pairs) != WIRE_KEYS:
            return None
        _validate_values(payload)
    except (ValueError, TypeError):
        return None
    canonical = json.dumps(
        {key: payload[key] for key in WIRE_KEYS},
        sort_keys=False,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    if raw_payload != canonical:
        return None
    return FinalReport(**{key: payload[key] for key in WIRE_KEYS})


# Adapter ids are keyed by exact (core_version, harness, harness_version).
# Empty until a live qualification fixture is reviewed and committed.
QUALIFIED_TRANSPORTS: dict[tuple[str, str, str], str] = {}
PI_ON_CORE_ADAPTER = "pi-on-core-final-v1"


@dataclass(frozen=True)
class TranscriptBoundary:
    """One transport adapter's reading of a production ``terminal.read`` body."""

    adapter_id: str
    final_text: str | None  # visible text of the final assistant response
    reason: str  # plan reason when ``final_text`` is None; empty otherwise


def parse_transcript(
    raw_read: Mapping[str, Any], *, adapter_id: str | None
) -> TranscriptBoundary:
    """Validate the ``read_terminal`` contract shape, then run one adapter."""
    if not isinstance(raw_read, Mapping):
        return TranscriptBoundary(str(adapter_id), None, "terminal_read_unavailable")
    if raw_read.get("truncated") is True:
        return TranscriptBoundary(str(adapter_id), None, "transcript_clipped")
    if raw_read.get("truncated") is not False:
        return TranscriptBoundary(str(adapter_id), None, "final_turn_boundary_unavailable")
    lines = raw_read.get("lines")
    if (
        not isinstance(raw_read.get("address"), str)
        or not raw_read["address"]
        or isinstance(lines, bool)
        or not isinstance(lines, int)
        or lines < 1
        or not isinstance(raw_read.get("text"), str)
    ):
        return TranscriptBoundary(str(adapter_id), None, "terminal_read_unavailable")
    adapter = TRANSPORT_ADAPTERS.get(adapter_id) if isinstance(adapter_id, str) else None
    if adapter is None:
        return TranscriptBoundary(str(adapter_id), None, "transport_not_qualified")
    return adapter(raw_read["text"], adapter_id)


def extract_final_assistant_text(
    raw_read: Mapping[str, Any], *, adapter_id: str | None
) -> str | None:
    """Return text only when an adapter isolates one complete, unique final turn."""
    return parse_transcript(raw_read, adapter_id=adapter_id).final_text


def match_final_report(final_text: str) -> tuple[str, str, FinalReport | None]:
    """Locate the one complete wire line inside one final assistant response.

    Pi wraps markdown at the terminal width and drops the whitespace at every
    wrap point, so a long wire line arrives as several rows.  A row starting
    with the prefix is re-joined with the rows after it until it parses; a
    prefix row that never parses is a malformed report, not a missing one.
    """
    paragraphs: list[list[str]] = []
    paragraph: list[str] = []
    for raw_line in final_text.splitlines():
        line = raw_line.strip()
        if line:
            paragraph.append(line)
        elif paragraph:
            paragraphs.append(paragraph)
            paragraph = []
    if paragraph:
        paragraphs.append(paragraph)
    found: list[FinalReport] = []
    for paragraph in paragraphs:
        for index, line in enumerate(paragraph):
            if not line.startswith(FINAL_REPORT_PREFIX):
                continue
            report = parse_final_report_line(line)
            candidate = line
            if report is None:
                for offset in range(index + 1, len(paragraph)):
                    # A wrap directly after the prefix dropped the separating space.
                    candidate += (" " if candidate == FINAL_REPORT_PREFIX else "") + paragraph[offset]
                    report = parse_final_report_line(candidate)
                    if report is not None:
                        break
            if report is None:
                return "mismatch", "malformed_final_report", None
            found.append(report)
    if not found:
        return "unavailable", "no_final_report", None
    if len(found) != 1:
        return "mismatch", "duplicate_final_report", None
    return "qualified", "", found[0]


def classify_transcript(
    raw_read: Mapping[str, Any],
    *,
    adapter_id: str | None,
    expected: FinalReport,
) -> tuple[str, str]:
    """Classify a bounded transcript read against an expected final report.

    Only a uniquely identifiable final assistant response from a committed
    qualified transport adapter can qualify.  Clipped or unreadable content is
    unavailable; conflicting or mismatching records are mismatch.  The adapter
    comes from the ledger's transport key, never from the transcript body.
    """
    boundary = parse_transcript(raw_read, adapter_id=adapter_id)
    if boundary.final_text is None:
        return "unavailable", boundary.reason or "final_turn_boundary_unavailable"
    provenance, reason, report = match_final_report(boundary.final_text)
    if report is None:
        return provenance, reason
    for field in WIRE_KEYS:
        if getattr(report, field) != getattr(expected, field):
            return "mismatch", f"{field}_mismatch"
    return "qualified", f"{adapter_id}:exact_final_report"


# Pi interactive renderer byte stream, modelled row by row.
_ZONE_START, _ZONE_END, _ZONE_FINAL = "A", "B", "C"
_TOKEN = re.compile(
    r"\x1b\[[0-9:;<=>?]*[ -/]*[@-~]"  # CSI
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC, possibly unterminated
    r"|\x1b[ ()#%*+./-]."  # three-byte escapes (charset designations)
    r"|\x1b."  # other two-byte escapes
    r"|[\x00-\x09\x0b-\x1f\x7f\u0080-\u009f]"  # C0, DEL and C1 controls
    r"|\r|\n"
    r"|[^\x1b\r\n\x00-\x1f\x7f\u0080-\u009f]+"  # printable run
)
_CSI = re.compile(r"\x1b\[([0-9:;<=>?]*)([ -/]*)([@-~])")
_ZONE_OSC = re.compile(r"\x1b\]133;([ABC])(?:\x07|\x1b\\)$")
_OSC_TERMINATED = re.compile(r"(?:\x07|\x1b\\)$")
_PI_TRUNCATED_MARKER = "Response was truncated before completion."
_PI_ERROR_PREFIX = "Error: "


def _sets_background(params: str) -> bool:
    """Return whether one SGR parameter string sets a background colour."""
    tokens = params.split(";")
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token and not token.isdigit():
            return False
        code = int(token) if token else 0
        if code in (38, 48):
            if index + 1 >= len(tokens) or tokens[index + 1] not in ("2", "5"):
                return False
            if code == 48:
                return True
            index += 5 if tokens[index + 1] == "2" else 3
            continue
        if 40 <= code <= 47 or 100 <= code <= 107:
            return True
        index += 1
    return False


class _Row:
    __slots__ = ("chars", "start", "end", "painted", "suspicious")

    def __init__(self) -> None:
        self.chars: list[str] = []  # column-aligned cells; "" follows a wide cell
        self.start = False
        self.end = False
        self.painted = False  # a userMessageBg SGR arrived at column 0
        self.suspicious = False  # a marker or control landed somewhere unexpected

    def text(self) -> str:
        return "".join(self.chars).rstrip()


class _Screen:
    """Row-level model of the terminal output Pi's renderer produces.

    Pi writes every row from column zero as one sequence of zone markers,
    attributes and text, and separates rows with CRLF (full renders) or
    rewrites a row in place with ``CUU/CUD`` + ``CR`` + content + ``EL``.
    A row therefore loses its markers and paint only when it is written
    again from column zero, never on the CR that merely terminates it.
    """

    def __init__(self) -> None:
        self.rows = [_Row()]
        self.row = 0
        self.col = 0
        self.fresh = True  # the next write on this row starts it over
        self.structural = False  # a sequence outside the modelled subset was seen
        self._last_zone_marker: str | None = None

    def feed(self, token: str) -> None:
        current = self.rows[self.row]
        last_marker, self._last_zone_marker = self._last_zone_marker, None
        if token.startswith("\x1b["):
            self._csi(token, current)
        elif token.startswith("\x1b]"):
            self._begin(current)
            self._osc(token, current, last_marker)
        elif token == "\r":
            self.col = 0
            self.fresh = True
        elif token == "\n":
            if self.row == len(self.rows) - 1:
                self.rows.append(_Row())
            self.row += 1
            self.fresh = True
        elif token == "\x07":
            return
        elif token == "\x08":
            self.col = max(0, self.col - 1)
        elif token.startswith("\x1b"):
            # Keypad modes (ESC =, ESC >) and string terminators write nothing.
            if len(token) == 2 and token[1] not in "=>\\":
                self.structural = True
        elif len(token) == 1:
            self._begin(current)
            current.suspicious = True  # an unmodelled C0/C1 control
        else:
            self._begin(current)
            self._write(current, token)

    def _begin(self, current: _Row) -> None:
        """Start a write sequence: a row written again from column zero is new."""
        if self.fresh:
            current.start = current.end = current.painted = False
            self.fresh = False

    def _csi(self, token: str, current: _Row) -> None:
        match = _CSI.fullmatch(token)
        if match is None:
            self.structural = True
            return
        params, intermediate, final = match.groups()
        if intermediate:
            if final != "q":  # DECSCUSR cursor style
                self.structural = True
            return
        if params[:1] in ("?", "<", "=", ">"):
            return  # private modes: cursor visibility, sync output, mouse, keyboard
        values = [int(part) if part.isdigit() else 0 for part in params.split(";")]
        count = values[0] if values and values[0] > 0 else 1
        if final == "m":
            self._begin(current)
            if self.col == 0 and _sets_background(params):
                current.painted = True
        elif final == "A":
            self.row = max(0, self.row - count)
            self.fresh = True
        elif final == "B":
            self.row = min(len(self.rows) - 1, self.row + count)
            self.fresh = True
        elif final == "C":
            self.col += count  # horizontal placement stays inside the row write
        elif final == "D":
            self.col = max(0, self.col - count)
        elif final == "G":
            self.col = max(0, (values[0] if values else 1) - 1)
        elif final == "K":
            self._begin(current)
            if not params or params == "0":
                del current.chars[self.col :]
            elif params == "2":
                current.chars.clear()
                current.start = current.end = current.painted = False
            else:
                self.structural = True
        elif final == "J":
            self._begin(current)
            if not params or params == "0":
                del self.rows[self.row + 1 :]
            elif params in ("2", "3"):
                self.rows, self.row, self.col = [_Row()], 0, 0
                self.fresh = True
            else:
                self.structural = True
        elif final in ("H", "f"):
            if not params and len(self.rows) == 1:
                self.row = self.col = 0  # Pi homes the cursor before a full redraw
                self.fresh = True
            else:
                self.structural = True
        elif final not in ("q", "t", "n", "c"):
            self.structural = True

    def _osc(self, token: str, current: _Row, last_marker: str | None) -> None:
        if not _OSC_TERMINATED.search(token):
            self.structural = True  # an unterminated string: stream cut mid-sequence
            return
        marker = _ZONE_OSC.fullmatch(token)
        if marker is None:
            return  # titles, hyperlinks, progress and colour queries write nothing
        kind = marker.group(1)
        if kind == _ZONE_START and self.col == 0:
            current.start = True
        elif kind == _ZONE_END:
            self._last_zone_marker = _ZONE_END
        elif kind == _ZONE_FINAL and self.col == 0 and last_marker == _ZONE_END:
            current.end = True  # Pi always writes B and C together
        else:
            current.suspicious = True

    def _write(self, current: _Row, run: str) -> None:
        for ch in run:
            if unicodedata.combining(ch):
                if self.col > 0 and self.col - 1 < len(current.chars):
                    current.chars[self.col - 1] += ch
                continue
            width = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
            while len(current.chars) < self.col:
                current.chars.append(" ")
            if self.col < len(current.chars):
                current.chars[self.col] = ch
            else:
                current.chars.append(ch)
            if width == 2:
                if self.col + 1 < len(current.chars):
                    current.chars[self.col + 1] = ""
                else:
                    current.chars.append("")
            self.col += width


def parse_pi_on_core_transcript(text: str, adapter_id: str) -> TranscriptBoundary:
    """Isolate the last complete tool-free assistant message of a Pi screen."""
    screen = _Screen()
    for token in _TOKEN.findall(text):
        screen.feed(token)
    unavailable = TranscriptBoundary(adapter_id, None, "final_turn_boundary_unavailable")
    if screen.structural:
        return unavailable
    rows = screen.rows
    zones: list[tuple[int, int | None]] = []
    open_start: int | None = None
    for index, row in enumerate(rows):
        if row.start:
            if open_start is not None:
                zones.append((open_start, None))
            open_start = index
        if row.end and open_start is not None:
            zones.append((open_start, index))
            open_start = None
    if open_start is not None or not zones or zones[-1][1] is None:
        return unavailable  # the last message is still open, or no marker survived
    start, end = zones[-1]
    final_rows = rows[start : end + 1]
    painted = [row.painted for row in final_rows]
    if any(row.suspicious for row in final_rows) or (any(painted) and not all(painted)):
        return unavailable
    if all(painted):
        return unavailable  # a prompt is the last message: nothing to read
    if not any(
        all(row.painted for row in rows[user_start : user_end + 1])
        for user_start, user_end in zones[:-1]
        if user_end is not None
    ):
        return unavailable  # prompts cannot be told from responses (no user background)
    lines = [row.text() for row in final_rows]
    if any(line == _PI_TRUNCATED_MARKER for line in lines):
        return TranscriptBoundary(adapter_id, None, "transcript_clipped")
    if any(line.startswith(_PI_ERROR_PREFIX) for line in lines):
        return unavailable  # the response ended in a harness error, not a report
    return TranscriptBoundary(adapter_id, "\n".join(lines), "")


TRANSPORT_ADAPTERS: dict[str, Callable[[str, str], TranscriptBoundary]] = {
    PI_ON_CORE_ADAPTER: parse_pi_on_core_transcript,
}
