from __future__ import annotations

import os
import pty
import select
import signal
import subprocess
import termios
import time
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "herdr-ask.sh"
IUTF8 = getattr(termios, "IUTF8", 0o40000)


def _setup_stubs(tmp_path: Path, *, herdr_exit: int = 0) -> tuple[Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "calls.log"
    md_file = tmp_path / "note.md"
    md_file.write_text("Hello\n", encoding="utf-8")

    herdr_stub = bin_dir / "herdr"
    herdr_stub.write_text(
        f"#!/bin/bash\n"
        f"printf 'herdr:%s\\n' \"$*\" >> {str(log_file)!r}\n"
        f"exit {herdr_exit}\n",
        encoding="utf-8",
    )
    herdr_stub.chmod(0o755)

    hc_stub = bin_dir / "hc"
    hc_stub.write_text(
        f"#!/usr/bin/env bash\nprintf 'hc:%s\\n' \"$*\" >> {str(log_file)!r}\nexit {herdr_exit}\n",
        encoding="utf-8",
    )
    hc_stub.chmod(0o755)
    return bin_dir, log_file, md_file


def _run_pty(
    args: list[str],
    *,
    iutf8: bool,
    send_bytes: bytes | None = None,
    send_signal: int | None = None,
    env_overrides: dict[str, str] | None = None,
) -> tuple[int, bytes, termios._Attr, termios._Attr]:
    master, slave = pty.openpty()
    orig_attrs = termios.tcgetattr(slave)
    if iutf8:
        orig_attrs[0] |= IUTF8
    else:
        orig_attrs[0] &= ~IUTF8
    termios.tcsetattr(slave, termios.TCSANOW, orig_attrs)
    pre_attrs = termios.tcgetattr(slave)

    env = os.environ.copy()
    env["INPUTRC"] = "/dev/null"
    if env_overrides:
        env.update(env_overrides)

    proc = subprocess.Popen(
        ["bash", str(SCRIPT_PATH), *args],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        preexec_fn=os.setsid,
        close_fds=True,
    )
    os.close(slave)

    out = b""
    sent = False
    deadline = time.time() + 4.0
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        r, _, _ = select.select([master], [], [], 0.05)
        if master in r:
            try:
                chunk = os.read(master, 4096)
                if not chunk:
                    break
                out += chunk
            except OSError:
                break
        if not sent and (b":" in out or b"Hello" in out):
            time.sleep(0.05)
            if send_bytes is not None:
                os.write(master, send_bytes)
            if send_signal is not None:
                time.sleep(0.05)
                os.killpg(proc.pid, send_signal)
            sent = True

    rc = proc.wait(timeout=3)
    while select.select([master], [], [], 0.05)[0]:
        try:
            chunk = os.read(master, 4096)
            if not chunk:
                break
            out += chunk
        except OSError:
            break

    # Check slave attributes via master before closing? On Linux, tcgetattr(master)
    # reflects the pty line discipline settings.
    post_attrs = termios.tcgetattr(master)
    os.close(master)
    return rc, out, pre_attrs, post_attrs


@pytest.mark.parametrize("iutf8", [False, True])
def test_greek_backspace_valid_utf8_and_stty_restored(tmp_path: Path, iutf8: bool) -> None:
    bin_dir, log_file, md_file = _setup_stubs(tmp_path)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}"}
    rc, _out, pre, post = _run_pty(
        ["--file", str(md_file), "--to", "w1:p1", "--tag", "Q1"],
        iutf8=iutf8,
        send_bytes="αβ".encode("utf-8") + b"\x7f\r",
        env_overrides=env,
    )
    assert rc == 0
    assert post[0] == pre[0]
    assert post[3] == pre[3]
    logged = log_file.read_text(encoding="utf-8")
    assert "Q1: α" in logged


def test_lc_all_c_with_iutf8_off_still_handles_greek_backspace_and_restores_stty(
    tmp_path: Path,
) -> None:
    bin_dir, log_file, md_file = _setup_stubs(tmp_path)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "LC_ALL": "C"}
    rc, _out, pre, post = _run_pty(
        ["--file", str(md_file), "--to", "w1:p1", "--tag", "Q1"],
        iutf8=False,
        send_bytes="αβ".encode("utf-8") + b"\x7f\r",
        env_overrides=env,
    )
    assert rc == 0
    assert post[0] == pre[0]
    assert "Q1: α" in log_file.read_text(encoding="utf-8")


def test_pty_eof_and_failure_restore_stty(tmp_path: Path) -> None:
    bin_dir, _log_file, md_file = _setup_stubs(tmp_path, herdr_exit=1)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}"}

    # EOF via Ctrl-D on empty line
    rc_eof, out_eof, pre_eof, post_eof = _run_pty(
        ["--file", str(md_file), "--to", "w1:p1", "--tag", "Q1"],
        iutf8=False,
        send_bytes=b"\x04",
        env_overrides=env,
    )
    assert rc_eof == 1
    assert "Ακυρώθηκε (EOF)." in out_eof.decode("utf-8", errors="replace")
    assert post_eof[0] == pre_eof[0]

    # Send failure
    rc_fail, _out_fail, pre_fail, post_fail = _run_pty(
        ["--file", str(md_file), "--to", "w1:p1", "--tag", "Q1", "--answer", "ok"],
        iutf8=False,
        send_bytes=b"\r",
        env_overrides=env,
    )
    assert rc_fail == 1
    assert post_fail[0] == pre_fail[0]


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_signal_interruption_restores_stty_and_preserves_signal_status(
    tmp_path: Path, sig: int
) -> None:
    bin_dir, _log_file, md_file = _setup_stubs(tmp_path)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}"}
    rc, _out, pre, post = _run_pty(
        ["--file", str(md_file), "--to", "w1:p1", "--tag", "Q1"],
        iutf8=False,
        send_signal=sig,
        env_overrides=env,
    )
    assert rc == -sig
    assert post[0] == pre[0]


def test_non_tty_invalid_answer_fails_fast_and_info_empty_enter(tmp_path: Path) -> None:
    bin_dir, log_file, md_file = _setup_stubs(tmp_path)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"

    bad = subprocess.run(
        [
            "bash",
            str(SCRIPT_PATH),
            "--file",
            str(md_file),
            "--to",
            "w1:p1",
            "--tag",
            "Q1",
            "--answer",
            b"\xce",
        ],
        capture_output=True,
        env=env,
    )
    assert bad.returncode == 1
    assert not log_file.exists()

    info = subprocess.run(
        [
            "bash",
            str(SCRIPT_PATH),
            "--file",
            str(md_file),
            "--to",
            "w1:p1",
            "--tag",
            "I1",
            "--info",
        ],
        input=b"\n",
        capture_output=True,
        env=env,
    )
    assert info.returncode == 0
    assert "I1: οκ" in log_file.read_text(encoding="utf-8")


def test_core_backend_and_hc_terminal_id_autoselect(tmp_path: Path) -> None:
    bin_dir, log_file, md_file = _setup_stubs(tmp_path)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["HC_TERMINAL_ID"] = "term_123"

    res = subprocess.run(
        [
            "bash",
            str(SCRIPT_PATH),
            "--file",
            str(md_file),
            "--to",
            "w1:p1",
            "--tag",
            "Q1",
            "--answer",
            "ναι",
        ],
        capture_output=True,
        env=env,
    )
    assert res.returncode == 0
    assert "hc:send w1:p1 Q1: ναι" in log_file.read_text(encoding="utf-8")


def test_missing_iconv_and_python_warns_honestly(tmp_path: Path) -> None:
    bin_dir, log_file, md_file = _setup_stubs(tmp_path)
    (bin_dir / "cat").symlink_to("/bin/cat")
    # With iconv and python3 absent from PATH, validation must warn honestly.
    env = {"PATH": str(bin_dir)}
    res = subprocess.run(
        [
            "/bin/bash",
            str(SCRIPT_PATH),
            "--file",
            str(md_file),
            "--to",
            "w1:p1",
            "--tag",
            "Q1",
            "--answer",
            "ok",
        ],
        capture_output=True,
        env=env,
    )
    assert res.returncode == 0
    assert "μη επαληθευμένο" in res.stderr.decode("utf-8", errors="replace")
    assert "Q1: ok" in log_file.read_text(encoding="utf-8")
