"""Tests for the desktop Cockpit sidecar entrypoint."""

from __future__ import annotations

import http.client
import os
import queue
import signal
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SIDECAR_SCRIPT = REPO_ROOT / "desktop" / "sidecar" / "aihead_cockpit_sidecar.py"


def _stderr_diagnostics(proc: subprocess.Popen[str]) -> str:
    """Terminate if still running and return exit code + captured stderr for diagnostics."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
    stderr_text = ""
    if proc.stderr is not None:
        try:
            stderr_text = proc.stderr.read().strip()
        except OSError:
            stderr_text = ""
    return f"returncode={proc.returncode}, stderr={stderr_text!r}"


def _read_ready_line(proc: subprocess.Popen[str], timeout: float = 15.0) -> str:
    """Read stdout lines until READY is seen or timeout/EOF occurs (cross-platform)."""
    assert proc.stdout is not None
    result_queue: queue.Queue[tuple[str, str]] = queue.Queue(maxsize=1)

    def _reader() -> None:
        assert proc.stdout is not None
        try:
            while True:
                line = proc.stdout.readline()
                if not line:
                    result_queue.put(("eof", ""))
                    return
                stripped = line.strip()
                if stripped:
                    result_queue.put(("line", stripped))
                    return
        except (OSError, ValueError) as exc:
            result_queue.put(("error", str(exc)))

    thread = threading.Thread(target=_reader, name="sidecar-ready-reader", daemon=True)
    thread.start()
    try:
        kind, payload = result_queue.get(timeout=timeout)
    except queue.Empty as exc:
        diag = _stderr_diagnostics(proc)
        raise TimeoutError(
            f"Timed out waiting for READY line from Cockpit sidecar ({diag})"
        ) from exc

    if kind == "line":
        return payload
    diag = _stderr_diagnostics(proc)
    if kind == "eof":
        raise TimeoutError(
            f"Cockpit sidecar closed stdout before emitting READY ({diag})"
        )
    raise RuntimeError(
        f"Failed reading READY line from Cockpit sidecar: {payload} ({diag})"
    )


def _http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, body
    finally:
        conn.close()


def _base_env(tmp_path: Path, token: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    env["APPDATA"] = str(tmp_path / "appdata")
    env["LOCALAPPDATA"] = str(tmp_path / "localappdata")
    env["PYTHONUNBUFFERED"] = "1"
    for key in list(env):
        if key.startswith("AIHEAD_COCKPIT_") or key in {
            "XDG_RUNTIME_DIR",
            "HC_SOCKET",
            "HC_TERMINAL_SOCKET",
            "HC_SESSION",
            "HC_TERMINAL_ID",
            "HC_SCOPE",
        }:
            env.pop(key, None)
    if token is not None:
        env["AIHEAD_COCKPIT_TOKEN"] = token
    return env


def test_sidecar_ready_auth_serve_and_stdin_eof_shutdown(tmp_path: Path):
    token = "sidecar-test-token-0123456789abcdef"
    auth_dir = tmp_path / "auth"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(SIDECAR_SCRIPT),
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--project",
            str(tmp_path),
            "--auth-dir",
            str(auth_dir),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_base_env(tmp_path, token=token),
    )
    try:
        ready_line = _read_ready_line(proc)
        assert ready_line.startswith("READY http://127.0.0.1:"), ready_line
        assert token not in ready_line

        url = ready_line.split(" ", 1)[1]
        parsed = urlsplit(url)
        assert parsed.scheme == "http"
        assert parsed.hostname == "127.0.0.1"
        assert parsed.port is not None and parsed.port > 0
        port = parsed.port

        # Unauthenticated request is rejected with 401.
        status, _, _ = _http_request("127.0.0.1", port, "GET", "/")
        assert status == 401

        # Wrong token is rejected with 401.
        status, _, _ = _http_request("127.0.0.1", port, "GET", "/?token=wrong-token")
        assert status == 401

        # Valid query token issues the session cookie and redirects to /.
        status, headers, _ = _http_request("127.0.0.1", port, "GET", f"/?token={token}")
        assert status == 302
        assert headers.get("location") == "/"
        set_cookie = headers.get("set-cookie", "")
        assert f"aihead_cockpit_session={token}" in set_cookie
        assert "HttpOnly" in set_cookie

        # Cookie-authenticated request serves the Cockpit UI HTML.
        cookie_pair = set_cookie.split(";", 1)[0]
        status, headers, body = _http_request(
            "127.0.0.1", port, "GET", "/", headers={"Cookie": cookie_pair}
        )
        assert status == 200
        assert "text/html" in headers.get("content-type", "")
        assert b"AiHead Cockpit" in body

        # Header token auth also works.
        status, _, body = _http_request(
            "127.0.0.1", port, "GET", "/", headers={"X-Cockpit-Token": token}
        )
        assert status == 200
        assert b"AiHead Cockpit" in body

        # Closing piped stdin triggers clean shutdown.
        assert proc.stdin is not None
        proc.stdin.close()
        exit_code = proc.wait(timeout=10)
        assert exit_code == 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM signal test is POSIX-only")
def test_sidecar_devnull_stdin_survives_and_exits_cleanly_on_sigterm(tmp_path: Path):
    token = "sigterm-test-token-fedcba9876543210"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(SIDECAR_SCRIPT),
            "--port",
            "0",
            "--token",
            token,
            "--project",
            str(tmp_path),
            "--auth-dir",
            str(tmp_path / "auth"),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_base_env(tmp_path),
    )
    try:
        ready_line = _read_ready_line(proc)
        assert ready_line.startswith("READY http://127.0.0.1:"), ready_line
        port = urlsplit(ready_line.split(" ", 1)[1]).port
        assert port is not None and port > 0

        # Confirm the server stays alive with DEVNULL stdin and serves /.
        status, _, _ = _http_request(
            "127.0.0.1", port, "GET", "/", headers={"X-Cockpit-Token": token}
        )
        assert status == 200

        proc.send_signal(signal.SIGTERM)
        exit_code = proc.wait(timeout=10)
        assert exit_code == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_sidecar_rejects_non_loopback_host(tmp_path: Path):
    result = subprocess.run(
        [
            sys.executable,
            str(SIDECAR_SCRIPT),
            "--host",
            "0.0.0.0",
            "--port",
            "0",
            "--project",
            str(tmp_path),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
        env=_base_env(tmp_path, token="short"),
        check=False,
    )
    assert result.returncode == 1
    assert "ERROR:" in result.stderr


def test_read_ready_line_includes_stderr_on_early_exit(tmp_path: Path):
    proc = subprocess.Popen(
        [
            sys.executable,
            str(SIDECAR_SCRIPT),
            "--host",
            "0.0.0.0",
            "--port",
            "0",
            "--project",
            str(tmp_path),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_base_env(tmp_path, token="short"),
    )
    try:
        with pytest.raises(TimeoutError, match="Remote binding requires"):
            _read_ready_line(proc, timeout=5.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_sidecar_and_server_import_without_posix_stdlib_modules():
    probe = (
        "import importlib.util, sys\n"
        "POSIX_ONLY = {'fcntl', 'pty', 'termios', 'pwd', 'grp', 'resource'}\n"
        "class BlockPosix:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname.split('.')[0] in POSIX_ONLY:\n"
        "            raise ModuleNotFoundError(f'Blocked: {fullname}', name=fullname)\n"
        "        return None\n"
        "sys.meta_path.insert(0, BlockPosix())\n"
        "for m in list(sys.modules):\n"
        "    if m.split('.')[0] in POSIX_ONLY:\n"
        "        sys.modules.pop(m, None)\n"
        "import herdr_master.cockpit.server\n"
        "import herdr_master.cockpit.services\n"
        "spec = importlib.util.spec_from_file_location('sidecar', sys.argv[1])\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe, str(SIDECAR_SCRIPT)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
