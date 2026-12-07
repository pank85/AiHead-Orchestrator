"""AF_UNIX control and runtime endpoints. Importing this module does not listen.

The dedicated service process owns its Unix listeners. No socket activation,
TCP, command execution, or worker launch is supported.
"""

from __future__ import annotations

import grp
import json
import os
import pwd
import select
import socket
import stat
import sys
from pathlib import Path
from typing import Any, Mapping, Optional

from herdr_master.pin_authority.errors import (
    AuthorityError,
    isolation_not_configured,
    malformed,
)
from herdr_master.pin_authority.ledger import Ledger, open_ledger
from herdr_master.pin_authority.operations import PinAuthority
from herdr_master.pin_authority.peer import authorize, read_peer, require_linux
from herdr_master.pin_authority.provisioning import (
    CONTROL_SOCKET_NAME,
    LEDGER_NAME,
    OPERATOR_GROUP,
    RUNTIME_DIR,
    RUNTIME_GROUP,
    RUNTIME_SOCKET_NAME,
    SERVICE_USER,
    STATE_DIR,
)
from herdr_master.pin_authority.recovery import scan

_MAX_REQUEST = 1_048_576


def owned_sockets() -> dict[str, socket.socket]:
    """Bind only in the protected, service-owned runtime directory; never unlink."""
    require_linux()
    if os.environ.get("LISTEN_FDS", "0") != "0":
        raise isolation_not_configured("Socket activation is not supported.")
    try:
        uid = pwd.getpwnam(SERVICE_USER).pw_uid
        if os.geteuid() != uid or uid == 0:
            raise isolation_not_configured("Service must run as the dedicated non-root UID.")
        directory = Path(RUNTIME_DIR)
        info = directory.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != uid
            or stat.S_IMODE(info.st_mode) != 0o711
        ):
            raise isolation_not_configured("Unsafe runtime directory owner, type, or mode.")
        groups = {
            "control": grp.getgrnam(OPERATOR_GROUP).gr_gid,
            "runtime": grp.getgrnam(RUNTIME_GROUP).gr_gid,
        }
        if groups["control"] == groups["runtime"]:
            raise isolation_not_configured("Endpoint groups must be distinct.")
        paths = {
            "control": directory / CONTROL_SOCKET_NAME,
            "runtime": directory / RUNTIME_SOCKET_NAME,
        }
        for path in paths.values():
            if os.path.lexists(path):
                raise isolation_not_configured(f"Endpoint already exists: {path}. Refusing unlink.")
        sockets = {}
        for name, path in paths.items():
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sockets[name] = sock
            sock.bind(str(path))
            os.chown(path, -1, groups[name], follow_symlinks=False)
            os.chmod(path, 0o660, follow_symlinks=False)
            info = path.lstat()
            if (
                not stat.S_ISSOCK(info.st_mode)
                or info.st_uid != uid
                or info.st_gid != groups[name]
                or stat.S_IMODE(info.st_mode) != 0o660
            ):
                raise isolation_not_configured(f"Unsafe endpoint: {path}")
            sock.listen(16)
        return sockets
    except (OSError, KeyError) as exc:
        raise isolation_not_configured(f"Cannot establish protected listeners: {exc}") from exc


def serve(
    ledger: Ledger,
    sockets: Mapping[str, socket.socket],
    *,
    operator_group: str = OPERATOR_GROUP,
    runtime_group: str = RUNTIME_GROUP,
    service_user: str = SERVICE_USER,
) -> None:
    """Accept peers until the process is stopped. This function is not called on import."""
    require_linux()
    if set(sockets) != {"control", "runtime"}:
        raise isolation_not_configured("Service requires exactly the control and runtime sockets.")
    authority = PinAuthority(ledger)
    scan(ledger)
    by_fd = {}
    for name, sock in sockets.items():
        if sock.family != socket.AF_UNIX:
            raise isolation_not_configured(f"{name} is not AF_UNIX. TCP is refused.")
        sock.setblocking(False)
        by_fd[sock.fileno()] = (name, sock)
    while True:
        readable, _, _ = select.select(list(sockets.values()), [], [], None)
        for ready in readable:
            name, sock = by_fd[ready.fileno()]
            try:
                conn, _addr = sock.accept()
            except OSError:
                continue
            try:
                _serve_one(
                    authority,
                    conn,
                    name,
                    operator_group=operator_group,
                    runtime_group=runtime_group,
                    service_user=service_user,
                )
            finally:
                conn.close()


def _serve_one(
    authority: PinAuthority,
    conn: socket.socket,
    endpoint: str,
    *,
    operator_group: str,
    runtime_group: str,
    service_user: str,
) -> None:
    try:
        peer = read_peer(conn, endpoint)
        authorize(
            peer,
            endpoint=endpoint,
            operator_group=operator_group,
            runtime_group=runtime_group,
            service_user=service_user,
        )
        request = _read_request(conn)
        if not isinstance(request, Mapping):
            raise malformed("Request must be one JSON object.")
        result = authority.handle(endpoint, peer, request)
    except AuthorityError as exc:
        result = exc.to_dict()
    _write(conn, result)


def _read_request(conn: socket.socket) -> Any:
    chunks: list[bytes] = []
    size = 0
    while b"\n" not in b"".join(chunks):
        part = conn.recv(4096)
        if not part:
            break
        size += len(part)
        if size > _MAX_REQUEST:
            raise malformed("Request exceeds 1 MiB. Refused.")
        chunks.append(part)
        if b"\n" in part:
            break
    raw = b"".join(chunks)
    line, _, extra = raw.partition(b"\n")
    if extra.strip():
        raise malformed("One JSON object per connection. Extra bytes were refused.")
    try:
        return json.loads(line.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise malformed("Request is not UTF-8 JSON.") from exc


def _write(conn: socket.socket, result: Mapping[str, Any]) -> None:
    text = json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    conn.sendall((text + "\n").encode("utf-8"))


def main(argv: Optional[list[str]] = None) -> int:
    """Process entry. Not invoked by import, packaging, or this coding lane."""
    del argv
    try:
        require_linux()
    except AuthorityError as exc:
        print(json.dumps(exc.to_dict()), file=sys.stderr)
        return 2
    state = os.environ.get("AIHEAD_PIN_AUTHORITY_STATE", STATE_DIR)
    ledger_path = os.path.join(state, LEDGER_NAME)
    try:
        sockets = owned_sockets()
        ledger = open_ledger(
            Path(ledger_path),
            create=not os.path.exists(ledger_path),
        )
        if not ledger.healthy:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "code": "corrupt_record",
                        "message": ledger.recovery_note,
                    }
                )
            )
            return 3
        serve(ledger, sockets)
    except AuthorityError as exc:
        print(json.dumps(exc.to_dict()), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
