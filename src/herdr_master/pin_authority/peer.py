"""Linux Unix-socket peer checks. Group membership is not a name in a JSON body."""

from __future__ import annotations

import os
import socket
import struct
import sys
from dataclasses import dataclass

from herdr_master.pin_authority.errors import (
    isolation_not_configured,
    peer_rejected,
    unsupported_platform,
)
from herdr_master.pin_authority.provisioning import (
    OPERATOR_GROUP,
    RUNTIME_GROUP,
    SERVICE_USER,
)

# Linux SOL_SOCKET / SO_PEERCRED. ucred is pid, uid, gid as 32-bit fields on
# the architectures this package targets. A size mismatch fails closed.
_SO_PEERCRED = 17
_UCRED = struct.Struct("3i")


@dataclass(frozen=True)
class PeerPrincipal:
    """Calling OS principal from SO_PEERCRED plus the groups of that uid."""

    pid: int
    uid: int
    gid: int
    user: str
    groups: frozenset[str]
    endpoint: str


def require_linux() -> None:
    if sys.platform != "linux":
        raise unsupported_platform()


def read_peer(conn: socket.socket, endpoint: str) -> PeerPrincipal:
    """Read SO_PEERCRED. The identity named in the request is ignored."""
    require_linux()
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, _UCRED.size)
    except OSError as exc:
        raise peer_rejected(f"SO_PEERCRED unavailable: {exc}") from exc
    if len(raw) != _UCRED.size:
        raise peer_rejected(
            f"SO_PEERCRED size {len(raw)} is not {_UCRED.size}. Refusing an unknown ucred layout."
        )
    pid, uid, gid = _UCRED.unpack(raw)
    if uid < 0 or pid <= 0:
        raise peer_rejected("Peer uid or pid is not a local principal.")
    user, groups = _groups_for_uid(uid)
    return PeerPrincipal(
        pid=pid,
        uid=uid,
        gid=gid,
        user=user,
        groups=groups,
        endpoint=endpoint,
    )


def _groups_for_uid(uid: int) -> tuple[str, frozenset[str]]:
    import grp
    import pwd

    try:
        account = pwd.getpwuid(uid)
    except KeyError as exc:
        raise peer_rejected(f"Peer uid {uid} has no local account.") from exc
    try:
        gids = os.getgrouplist(account.pw_name, account.pw_gid)
    except OSError as exc:
        raise peer_rejected(f"Cannot list groups for uid {uid}: {exc}") from exc
    names: set[str] = set()
    for gid in gids:
        try:
            names.add(grp.getgrgid(gid).gr_name)
        except KeyError as exc:
            raise peer_rejected(f"Peer gid {gid} has no local group name.") from exc
    return account.pw_name, frozenset(names)


def assert_configured_groups(
    operator_group: str = OPERATOR_GROUP,
    runtime_group: str = RUNTIME_GROUP,
    service_user: str = SERVICE_USER,
) -> None:
    """Fail closed when the proposed principals are absent. Does not create them."""
    require_linux()
    import grp
    import pwd

    missing: list[str] = []
    try:
        pwd.getpwnam(service_user)
    except KeyError:
        missing.append(f"service user {service_user}")
    for name in (operator_group, runtime_group):
        try:
            grp.getgrnam(name)
        except KeyError:
            missing.append(f"group {name}")
    if missing:
        raise isolation_not_configured(
            "Missing " + ", ".join(missing) + ". This package does not create accounts."
        )


def authorize(
    peer: PeerPrincipal,
    *,
    endpoint: str,
    operator_group: str = OPERATOR_GROUP,
    runtime_group: str = RUNTIME_GROUP,
    service_user: str = SERVICE_USER,
) -> None:
    """Distinct control and runtime principals. Disjoint membership is required."""
    if peer.endpoint != endpoint:
        raise peer_rejected("Peer endpoint label does not match the socket that accepted it.")
    if peer.uid == 0 or peer.user == "root":
        raise peer_rejected("Root is not the operator or runtime principal.")
    if peer.user == service_user:
        raise peer_rejected("The authority service user cannot call either endpoint.")
    in_operator = operator_group in peer.groups
    in_runtime = runtime_group in peer.groups
    if in_operator and in_runtime:
        raise peer_rejected(
            "Peer is in both operator and runtime groups. Principals must be disjoint."
        )
    if endpoint == "control":
        if not in_operator:
            raise peer_rejected(
                f"Control endpoint requires group {operator_group}. "
                "A supervisor name or approval record is not a credential."
            )
        return
    if endpoint == "runtime":
        if not in_runtime:
            raise peer_rejected(f"Runtime endpoint requires group {runtime_group}.")
        if in_operator:
            raise peer_rejected("Operator group cannot use the runtime endpoint.")
        return
    raise peer_rejected(f"Unknown endpoint {endpoint}.")


def reject_if_not_principal(peer: PeerPrincipal) -> None:
    if not isinstance(peer, PeerPrincipal):
        raise peer_rejected("An in-process caller must pass a PeerPrincipal from SO_PEERCRED.")
