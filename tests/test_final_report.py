import json

import pytest

from herdr_master.pipeline import final_report
from herdr_master.pipeline.final_report import (
    FINAL_REPORT_PREFIX,
    QUALIFIED_TRANSPORTS,
    FinalReport,
    build_final_report_line,
    classify_transcript,
    extract_final_assistant_text,
    match_final_report,
    parse_final_report_line,
    parse_transcript,
)


RUN = "a" * 32
NONCE = "b" * 32
DIGEST = "c" * 64
EXPECTED = FinalReport(RUN, "coder", "task-1", 1, NONCE, DIGEST)
PI = final_report.PI_ON_CORE_ADAPTER
KEY = ("core-v", "pi", "pi-v")


def _line(**changes):
    fields = {
        "run_id": RUN,
        "role": "coder",
        "task_id": "task-1",
        "attempt": 1,
        "nonce": NONCE,
        "report_digest": DIGEST,
    }
    fields.update(changes)
    return build_final_report_line(**fields)


def test_parse_final_report_positive_canonical_line():
    assert parse_final_report_line(_line()) == EXPECTED
    assert parse_final_report_line("noise\n" + _line() + "\n") == EXPECTED


def test_parse_final_report_rejects_key_order_duplicate_extra_and_noncanonical_json():
    payload = {
        "run_id": RUN,
        "role": "coder",
        "task_id": "task-1",
        "attempt": 1,
        "nonce": NONCE,
        "report_digest": DIGEST,
    }
    reversed_line = FINAL_REPORT_PREFIX + " " + json.dumps(dict(reversed(list(payload.items()))), separators=(",", ":"))
    duplicate_line = FINAL_REPORT_PREFIX + " " + (
        '{"run_id":"' + RUN + '","role":"coder","role":"coder",'
        '"task_id":"task-1","attempt":1,"nonce":"' + NONCE + '","report_digest":"' + DIGEST + '"}'
    )
    extra_line = FINAL_REPORT_PREFIX + " " + json.dumps({**payload, "extra": 1}, separators=(",", ":"))
    spaced_line = FINAL_REPORT_PREFIX + " " + json.dumps(payload)
    for invalid in (reversed_line, duplicate_line, extra_line, spaced_line, _line() + " trailing"):
        assert parse_final_report_line(invalid) is None


def test_build_final_report_rejects_invalid_values_and_types():
    for changes in (
        {"run_id": "short"},
        {"role": ""},
        {"task_id": ""},
        {"attempt": True},
        {"attempt": 0},
        {"nonce": "Z" * 32},
        {"report_digest": "x" * 64},
    ):
        fields = {
            "run_id": RUN,
            "role": "coder",
            "task_id": "task-1",
            "attempt": 1,
            "nonce": NONCE,
            "report_digest": DIGEST,
        }
        fields.update(changes)
        try:
            build_final_report_line(**fields)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid fields: {changes}")


# Pi interactive renderer fixtures, built from the real renderer's bytes.
A, B, C = "\x1b]133;A\x07", "\x1b]133;B\x07", "\x1b]133;C\x07"
SEGMENT_RESET = "\x1b[0m\x1b]8;;\x07"
BG, BG_END = "\x1b[48;5;24m", "\x1b[49m"  # theme userMessageBg ("blueBg")
WIDTH = 60
FOOTER = "context 12k tok · sonnet"  # editor/footer chrome: never part of a message


def _user_zone(*lines):
    """A painted user message: padding rows above and below, markers on the ends."""
    rows = [BG + " " * WIDTH + BG_END]
    rows += [BG + line.ljust(WIDTH) + BG_END for line in lines]
    rows.append(BG + " " * WIDTH + BG_END)
    rows[0] = A + rows[0]
    rows[-1] = B + C + rows[-1]
    return rows


def _assistant_zone(*lines):
    """A tool-free assistant message: plain rows padded to the width."""
    rows = [line.ljust(WIDTH) for line in lines]
    rows[0] = A + rows[0]
    rows[-1] = B + C + rows[-1]
    return rows


def _stream(*rows):
    """Main-screen frame bytes: every row is followed by the segment reset."""
    return "".join(row + SEGMENT_RESET + "\r\n" for row in rows)


def _frame(*rows):
    """A production frame exactly as Pi's fullRender writes it (CRLF between rows)."""
    return (
        "\x1b[?2026h\x1b[2J\x1b[H\x1b[3J"
        + "\r\n".join(row + SEGMENT_RESET for row in rows)
        + "\x1b[?2026l"
    )


def _read(text, **overrides):
    """The production CoreErgoAdapter.read_terminal body."""
    return {
        "address": "t7",
        "lines": text.count("\r\n") or 1,
        "truncated": False,
        "text": text,
        **overrides,
    }


def _qualified(text, expected=EXPECTED):
    return classify_transcript(_read(text), adapter_id=PI, expected=expected)


@pytest.fixture
def qualified_pi(monkeypatch):
    monkeypatch.setitem(QUALIFIED_TRANSPORTS, KEY, PI)
    return KEY


def test_qualification_table_is_empty_by_default():
    assert QUALIFIED_TRANSPORTS == {}
    text = _stream(*_user_zone("fix the bug"), *_assistant_zone("done", _line()))
    for adapter_id in (None, "", "pi-final-v1", "uncommitted-adapter"):
        assert classify_transcript(_read(text), adapter_id=adapter_id, expected=EXPECTED) == (
            "unavailable",
            "transport_not_qualified",
        )
    assert extract_final_assistant_text(_read(text), adapter_id=None) is None


def test_pi_on_core_classifies_the_production_read_terminal_shape(qualified_pi):
    text = _stream(
        *_user_zone("fix the bug"),
        *_assistant_zone("Fixed. Summary:", _line()),
        FOOTER,
    )
    assert _qualified(text) == ("qualified", f"{PI}:exact_final_report")
    assert extract_final_assistant_text(_read(text), adapter_id=PI) == (
        "Fixed. Summary:\n" + _line()
    )
    assert QUALIFIED_TRANSPORTS[qualified_pi] == PI
    assert final_report.QUALIFIED_TRANSPORTS[KEY] == PI


def test_pi_on_core_requires_the_read_terminal_contract_shape(qualified_pi):
    text = _stream(*_user_zone("go"), *_assistant_zone(_line()))
    unreadable = "terminal_read_unavailable"
    boundary = "final_turn_boundary_unavailable"
    broken_reads = [
        (None, unreadable),
        ("screen text", unreadable),
        ({}, boundary),
        ({"address": "t7", "lines": 1, "truncated": False}, unreadable),
        ({"address": "", "lines": 1, "truncated": False, "text": text}, unreadable),
        ({"address": "t7", "lines": True, "truncated": False, "text": text}, unreadable),
        ({"address": "t7", "lines": 0, "truncated": False, "text": text}, unreadable),
        ({"address": "t7", "lines": "1", "truncated": False, "text": text}, unreadable),
        ({"address": "t7", "lines": 1, "truncated": False, "text": None}, unreadable),
        ({"address": "t7", "lines": 1, "text": text}, boundary),
        ({"address": "t7", "lines": 1, "truncated": "false", "text": text}, boundary),
    ]
    for broken, reason in broken_reads:
        assert classify_transcript(broken, adapter_id=PI, expected=EXPECTED) == ("unavailable", reason), broken
        assert extract_final_assistant_text(broken, adapter_id=PI) is None, broken
    assert parse_transcript(None, adapter_id=PI).reason == unreadable
    assert parse_transcript(_read(text, lines=0), adapter_id=PI).final_text is None
    assert parse_transcript(_read(text), adapter_id=PI).final_text == _line()


def test_pi_on_core_never_reads_prompts_tool_echo_or_earlier_turns(qualified_pi):
    # A live prompt quoted by the user is the last message: nothing to read.
    prompt_last = _stream(*_user_zone("continue"), *_user_zone(_line()))
    assert _qualified(prompt_last) == ("unavailable", "final_turn_boundary_unavailable")
    assert extract_final_assistant_text(_read(prompt_last), adapter_id=PI) is None

    # Tool echo rows sit between zones and carry no markers: never read.
    tool_echo = ["│ tool bash", "│ " + _line(), "│ exit 0"]
    after_tools = _stream(
        *_user_zone("run tests"),
        *tool_echo,
        *_assistant_zone("All tests pass."),
    )
    assert _qualified(after_tools) == ("unavailable", "no_final_report")
    assert extract_final_assistant_text(_read(after_tools), adapter_id=PI) == "All tests pass."

    # An earlier assistant turn is not the final turn, even when it holds the line.
    earlier_turn = _stream(
        *_user_zone("first"),
        *_assistant_zone(_line()),
        *_user_zone("again"),
        *_assistant_zone("Done again."),
    )
    assert _qualified(earlier_turn) == ("unavailable", "no_final_report")

    # The final turn is the one read: its nonce differs, the earlier one matched.
    stale = _stream(
        *_user_zone("first"),
        *_assistant_zone(_line()),
        *_user_zone("again"),
        *_assistant_zone(_line(nonce="d" * 32)),
    )
    assert _qualified(stale) == ("mismatch", "nonce_mismatch")
    assert _qualified(_stream(*_user_zone("go"), *_assistant_zone(_line(report_digest="e" * 64)))) == (
        "mismatch",
        "report_digest_mismatch",
    )


def test_pi_on_core_clipped_or_unreadable_boundaries_never_qualify(qualified_pi):
    good_final = _assistant_zone("Fixed.", _line())
    unpainted_user = _user_zone("go")
    unpainted_user[1] = "go".ljust(WIDTH)  # the user background never arrived for this row
    unreadable = "final_turn_boundary_unavailable"
    cases = {
        "clipped": (_stream(*_user_zone("go"), *good_final), {"truncated": True}, "transcript_clipped"),
        "truncated unknown": (_stream(*_user_zone("go"), *good_final), {"truncated": None}, unreadable),
        "pi truncation marker": (
            _stream(*_user_zone("go"), *_assistant_zone("Fixed.", "Response was truncated before completion.", _line())),
            {},
            "transcript_clipped",
        ),
        "still streaming": (
            _stream(*_user_zone("go"), A + "Fixed.".ljust(WIDTH), _line().ljust(WIDTH), FOOTER),
            {},
            unreadable,
        ),
        "no markers": (_stream(*_user_zone("go"), "Fixed.".ljust(WIDTH), _line().ljust(WIDTH)), {}, unreadable),
        "prompt last": (_stream(*good_final, *_user_zone("thanks")), {}, unreadable),
        "mixed paint": (
            _stream(*_user_zone("go"), A + BG + "Fixed.".ljust(WIDTH) + BG_END, B + C + _line().ljust(WIDTH)),
            {},
            unreadable,
        ),
        "no user background": (
            _stream(*_assistant_zone("go"), *good_final),
            {},
            unreadable,
        ),
        "user background missing rows": (_stream(*unpainted_user, *good_final), {}, unreadable),
        "insert lines in final zone": (
            _stream(*_user_zone("go"), A + "Fixed.".ljust(WIDTH) + "\x1b[2L", B + C + _line().ljust(WIDTH)),
            {},
            unreadable,
        ),
        "unterminated escape": (
            _stream(*_user_zone("go"), *good_final) + "\x1b]133;A",
            {},
            unreadable,
        ),
        "harness error": (
            _stream(*_user_zone("go"), *_assistant_zone("Error: rate limited", _line())),
            {},
            unreadable,
        ),
        "marker mid-row": (
            _stream(*_user_zone("go"), "Fixed. ".ljust(WIDTH) + A + _line().ljust(WIDTH - 7), B + C + _line().ljust(WIDTH)),
            {},
            unreadable,
        ),
    }
    for name, (text, overrides, reason) in cases.items():
        raw = _read(text, **overrides)
        result = classify_transcript(raw, adapter_id=PI, expected=EXPECTED)
        assert result == ("unavailable", reason), name
        assert extract_final_assistant_text(raw, adapter_id=PI) is None, name


def test_pi_on_core_ignores_in_place_rewrites_and_chrome(qualified_pi):
    # Frame 1: the final row is still growing; frame 2 rewrites it in place.
    text = _stream(
        *_user_zone("go"),
        A + "Fixed.".ljust(WIDTH),
        B + C + "AIHEAD_FINAL_RE".ljust(WIDTH),
        FOOTER,
    )
    text += "\x1b[2A\r" + B + C + _line().ljust(WIDTH) + "\x1b[K" + SEGMENT_RESET
    text += "\x1b[2B\r" + FOOTER + "\x1b[K" + SEGMENT_RESET
    text += "\x1b[1A\r" + FOOTER.ljust(WIDTH - 1) + "\x1b[7m \x1b[27m" + SEGMENT_RESET
    text += "\x1b[?25l\x1b[?2026h"
    assert _qualified(text) == ("qualified", f"{PI}:exact_final_report")
    final_text = extract_final_assistant_text(_read(text), adapter_id=PI)
    assert final_text == "Fixed.\n" + _line()
    assert "AIHEAD_FINAL_RE" not in final_text.replace(_line(), "")
    assert FOOTER not in final_text


def test_pi_on_core_parses_production_crlf_frames(qualified_pi):
    # Every production row ends in CRLF: that CR terminates the row and must not
    # wipe the zone markers and user paint that were just written on it.
    frame = _frame(*_user_zone("fix the bug"), FOOTER, *_assistant_zone("Fixed.", _line()))
    assert _qualified(frame) == ("qualified", f"{PI}:exact_final_report")
    assert extract_final_assistant_text(_read(frame), adapter_id=PI) == "Fixed.\n" + _line()
    assert _qualified(frame + "\r\n") == ("qualified", f"{PI}:exact_final_report")
    multi = _frame(
        *_user_zone("fix the bug"),
        *_assistant_zone("first", "turn"),
        *_user_zone("and the report?"),
        FOOTER,
        *_assistant_zone("Fixed.", _line()),
    )
    assert extract_final_assistant_text(_read(multi), adapter_id=PI) == "Fixed.\n" + _line()


def test_pi_on_core_in_place_rewrites_of_crlf_frames(qualified_pi):
    rows = [
        *_user_zone("fix the bug"),
        A + "Fixed.".ljust(WIDTH),
        B + C + "AIHEAD_FINAL_RE".ljust(WIDTH),
        FOOTER,
    ]
    grown = B + C + _line().ljust(WIDTH) + "\x1b[K" + SEGMENT_RESET
    footer = FOOTER + "\x1b[K" + SEGMENT_RESET
    # Frame 2 rewrites rows 4-5 in place (CUU, CR, content, EL) and re-declares B/C.
    text = _frame(*rows) + "\x1b[?2026h\x1b[1A\r" + grown + "\x1b[1B\r" + footer + "\x1b[?2026l"
    assert _qualified(text) == ("qualified", f"{PI}:exact_final_report")
    assert extract_final_assistant_text(_read(text), adapter_id=PI) == "Fixed.\n" + _line()
    # Rewriting the opening row without re-declaring A leaves the zone unreadable.
    text = _frame(*rows)
    text += "\x1b[?2026h\x1b[2A\r" + "Fixed.".ljust(WIDTH) + "\x1b[K" + SEGMENT_RESET + "\x1b[?2026l"
    assert _qualified(text) == ("unavailable", "final_turn_boundary_unavailable")
    assert extract_final_assistant_text(_read(text), adapter_id=PI) is None
    # Rewriting the closing row without B/C leaves the final message open.
    text = _frame(*rows)
    text += "\x1b[?2026h\x1b[1A\r" + "still thinking".ljust(WIDTH) + "\x1b[K" + SEGMENT_RESET + "\x1b[?2026l"
    assert _qualified(text) == ("unavailable", "final_turn_boundary_unavailable")
    # A rewrite that routes an unmodelled C0 control through the final zone fails closed
    # even though the markers come back.
    text = _frame(*rows)
    text += "\x1b[?2026h\x1b[1A\r\x0c" + grown + "\x1b[?2026l"
    assert _qualified(text) == ("unavailable", "final_turn_boundary_unavailable")


def test_pi_on_core_rejoins_wire_lines_wrapped_by_markdown(qualified_pi):
    payload = _line()[len(FINAL_REPORT_PREFIX) + 1 :]
    # A token longer than the width is broken character by character with no marker.
    char_broken = _stream(
        *_user_zone("go"),
        *_assistant_zone("Report:", FINAL_REPORT_PREFIX, payload[:30], payload[30:]),
    )
    assert _qualified(char_broken) == ("qualified", f"{PI}:exact_final_report")
    # The prefix and the payload fit on one row, the payload continues on the next.
    split_json = _stream(*_user_zone("go"), *_assistant_zone(_line()[:70], _line()[70:]))
    assert _qualified(split_json) == ("qualified", f"{PI}:exact_final_report")
    # Indented code block rows; a blank line closes the paragraph.
    indented = _stream(
        *_user_zone("go"),
        *_assistant_zone("```", "  " + _line()[:50], "  " + _line()[50:], "```", "", "Done."),
    )
    assert _qualified(indented) == ("qualified", f"{PI}:exact_final_report")
    assert match_final_report("Done.\n\n" + _line() + "\n\n") == ("qualified", "", EXPECTED)


def test_match_final_report_rejects_malformed_and_duplicate_lines():
    prose = "\n".join([FINAL_REPORT_PREFIX + " is the wire prefix", "the report follows"])
    assert match_final_report(prose) == ("mismatch", "malformed_final_report", None)
    assert match_final_report("no report here") == ("unavailable", "no_final_report", None)
    assert match_final_report(_line() + "\n" + _line()) == ("mismatch", "duplicate_final_report", None)
    assert match_final_report("") == ("unavailable", "no_final_report", None)
    broken = _line(nonce="f" * 32)
    changed = FinalReport(RUN, "coder", "task-1", 1, "f" * 32, DIGEST)
    assert match_final_report(broken) == ("qualified", "", changed)


def test_classify_transcript_reads_the_adapter_from_the_ledger_not_the_body(qualified_pi):
    text = _stream(*_user_zone("go"), *_assistant_zone(_line()))
    # A transcript body claiming a different adapter or transport never changes the key.
    claimed = _read(text, adapter_id="other", core_version="x", harness_version="y")
    assert classify_transcript(claimed, adapter_id=PI, expected=EXPECTED) == ("qualified", f"{PI}:exact_final_report")
    assert classify_transcript(claimed, adapter_id="other", expected=EXPECTED) == ("unavailable", "transport_not_qualified")
