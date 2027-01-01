"""Multi-connection profiles, persistence, argv builders, and live connection manager."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .core_bridge import CockpitError, CoreBridge
from .fs_lock import file_lock

DEFAULT_LOCAL_ID = "local"
VALID_CONNECTION_KINDS = frozenset({"local", "wsl", "ssh", "command"})
VALID_REMOTE_OS_HINTS = frozenset({"linux", "darwin", "windows", "unix"})
ALLOWED_PROFILE_FIELDS = frozenset(
    {
        "id",
        "name",
        "kind",
        "host",
        "port",
        "user",
        "distro",
        "session",
        "command",
        "remote_os_hint",
    }
)
SSH_PATH_PREFIX = 'export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/usr/local/bin:$PATH"'

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAFE_TOKEN_BAD_CHARS = ("\x00", "\r", "\n")


def default_connections_dir(
    *, os_name: str | None = None, environ: Mapping[str, str] | None = None
) -> Path:
    """Return the platform-appropriate config directory for Cockpit connection profiles."""
    effective_os = os.name if os_name is None else os_name
    env = os.environ if environ is None else environ
    if effective_os == "nt":
        appdata = env.get("APPDATA")
        if appdata:
            return Path(appdata) / "aihead-cockpit"
        return Path.home() / "AppData" / "Roaming" / "aihead-cockpit"
    return Path.home() / ".config" / "aihead-cockpit"


def _clean_optional_str(value: Any, *, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise CockpitError(
            f"{field_name} must be a string", status_code=400, code="invalid_connection"
        )
    if any(ch in value for ch in _SAFE_TOKEN_BAD_CHARS):
        raise CockpitError(
            f"{field_name} contains invalid control characters",
            status_code=400,
            code="invalid_connection",
        )
    cleaned = value.strip()
    return cleaned or None


def _normalize_active_machine(value: Any) -> str:
    cleaned = _clean_optional_str(value, field_name="active_machine")
    if cleaned is None:
        return ""
    if cleaned.startswith("-"):
        raise CockpitError(
            "active_machine must not start with '-'",
            status_code=400,
            code="invalid_connection",
        )
    return cleaned


def _slugify(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", raw.lower()).strip("-_")
    if not slug:
        return f"conn-{uuid.uuid4().hex[:6]}"
    if not slug[0].isalnum():
        slug = f"c-{slug}"
    return slug[:64]


def _normalize_command(raw: Any) -> str | tuple[str, ...] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        if any(ch in raw for ch in _SAFE_TOKEN_BAD_CHARS):
            raise CockpitError(
                "command contains invalid control characters",
                status_code=400,
                code="invalid_connection",
            )
        cleaned = raw.strip()
        if not cleaned:
            return None
        try:
            tokens = shlex.split(cleaned)
        except ValueError as exc:
            raise CockpitError(
                f"Invalid command quoting: {exc}",
                status_code=400,
                code="invalid_connection",
            ) from exc
        if not tokens:
            return None
        return cleaned
    if isinstance(raw, (list, tuple)):
        tokens: list[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise CockpitError(
                    "command argv entries must be non-empty strings",
                    status_code=400,
                    code="invalid_connection",
                )
            if any(ch in item for ch in _SAFE_TOKEN_BAD_CHARS):
                raise CockpitError(
                    "command argv entries contain invalid control characters",
                    status_code=400,
                    code="invalid_connection",
                )
            tokens.append(item)
        if not tokens:
            return None
        return tuple(tokens)
    raise CockpitError(
        "command must be a string or list of strings",
        status_code=400,
        code="invalid_connection",
    )


@dataclass(frozen=True)
class ConnectionProfile:
    """Zero-secret connection profile. Authentication is delegated to OS OpenSSH / ssh-agent."""

    id: str
    name: str
    kind: str
    host: str | None = None
    port: int | None = None
    user: str | None = None
    distro: str | None = None
    session: str | None = None
    command: str | tuple[str, ...] | None = None
    remote_os_hint: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _ID_RE.match(self.id):
            raise CockpitError(
                "Connection id must match ^[a-z0-9][a-z0-9_-]{0,63}$",
                status_code=400,
                code="invalid_connection",
            )
        if not isinstance(self.name, str) or not self.name.strip():
            raise CockpitError(
                "Connection name must be a non-empty string",
                status_code=400,
                code="invalid_connection",
            )
        if any(ch in self.name for ch in _SAFE_TOKEN_BAD_CHARS):
            raise CockpitError(
                "Connection name contains invalid control characters",
                status_code=400,
                code="invalid_connection",
            )
        object.__setattr__(self, "name", self.name.strip())

        if self.kind not in VALID_CONNECTION_KINDS:
            raise CockpitError(
                f"Unsupported connection kind '{self.kind}'. "
                f"Expected one of: {', '.join(sorted(VALID_CONNECTION_KINDS))}",
                status_code=400,
                code="invalid_connection",
            )

        host = _clean_optional_str(self.host, field_name="host")
        user = _clean_optional_str(self.user, field_name="user")
        distro = _clean_optional_str(self.distro, field_name="distro")
        session = _clean_optional_str(self.session, field_name="session")
        remote_os_hint = _clean_optional_str(self.remote_os_hint, field_name="remote_os_hint")
        command = _normalize_command(self.command)

        port = self.port
        if port is not None:
            if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
                raise CockpitError(
                    "port must be an integer between 1 and 65535",
                    status_code=400,
                    code="invalid_connection",
                )

        if host is not None and (host.startswith("-") or any(ch.isspace() for ch in host)):
            raise CockpitError(
                "host must not start with '-' or contain whitespace",
                status_code=400,
                code="invalid_connection",
            )
        if user is not None and (
            user.startswith("-") or "@" in user or any(ch.isspace() for ch in user)
        ):
            raise CockpitError(
                "user must not start with '-', contain '@', or contain whitespace",
                status_code=400,
                code="invalid_connection",
            )
        if distro is not None and distro.startswith("-"):
            raise CockpitError(
                "distro must not start with '-'",
                status_code=400,
                code="invalid_connection",
            )
        if session is not None and session.startswith("-"):
            raise CockpitError(
                "session must not start with '-'",
                status_code=400,
                code="invalid_connection",
            )
        if remote_os_hint is not None:
            remote_os_hint = remote_os_hint.lower()
            if remote_os_hint not in VALID_REMOTE_OS_HINTS:
                raise CockpitError(
                    f"remote_os_hint must be one of: {', '.join(sorted(VALID_REMOTE_OS_HINTS))}",
                    status_code=400,
                    code="invalid_connection",
                )

        if self.kind == "ssh" and not host:
            raise CockpitError(
                "SSH connection requires a non-empty host",
                status_code=400,
                code="invalid_connection",
            )
        if self.kind == "wsl" and not distro:
            raise CockpitError(
                "WSL connection requires a non-empty distro",
                status_code=400,
                code="invalid_connection",
            )
        if self.kind == "command" and command is None:
            raise CockpitError(
                "Command connection requires a non-empty command",
                status_code=400,
                code="invalid_connection",
            )

        object.__setattr__(self, "host", host)
        object.__setattr__(self, "port", port)
        object.__setattr__(self, "user", user)
        object.__setattr__(self, "distro", distro)
        object.__setattr__(self, "session", session)
        object.__setattr__(self, "command", command)
        object.__setattr__(self, "remote_os_hint", remote_os_hint)

    @classmethod
    def default_local(cls, *, session: str | None = None) -> ConnectionProfile:
        return cls(id=DEFAULT_LOCAL_ID, name="Local", kind="local", session=session)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ConnectionProfile:
        if not isinstance(raw, Mapping):
            raise CockpitError(
                "Connection profile must be a JSON object",
                status_code=400,
                code="invalid_connection",
            )
        unknown = sorted(set(raw.keys()) - ALLOWED_PROFILE_FIELDS)
        if unknown:
            raise CockpitError(
                f"Unsupported connection field(s): {', '.join(unknown)}",
                status_code=400,
                code="invalid_connection",
            )
        kind = raw.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            raise CockpitError(
                "Connection kind is required",
                status_code=400,
                code="invalid_connection",
            )
        kind = kind.strip().lower()

        raw_name = raw.get("name")
        if raw_name is None or (isinstance(raw_name, str) and not raw_name.strip()):
            if kind == "local":
                name = "Local"
            elif kind == "ssh" and isinstance(raw.get("host"), str) and raw["host"].strip():
                name = f"SSH: {raw['host'].strip()}"
            elif kind == "wsl" and isinstance(raw.get("distro"), str) and raw["distro"].strip():
                name = f"WSL: {raw['distro'].strip()}"
            else:
                name = f"{kind.capitalize()} Connection"
        elif isinstance(raw_name, str):
            name = raw_name.strip()
        else:
            raise CockpitError(
                "Connection name must be a string",
                status_code=400,
                code="invalid_connection",
            )

        raw_id = raw.get("id")
        if raw_id is None or (isinstance(raw_id, str) and not raw_id.strip()):
            if kind == "local":
                conn_id = DEFAULT_LOCAL_ID
            else:
                basis = raw.get("host") or raw.get("distro") or name
                conn_id = _slugify(f"{kind}-{basis}" if isinstance(basis, str) else kind)
        elif isinstance(raw_id, str):
            conn_id = raw_id.strip()
        else:
            raise CockpitError(
                "Connection id must be a string",
                status_code=400,
                code="invalid_connection",
            )

        return cls(
            id=conn_id,
            name=name,
            kind=kind,
            host=raw.get("host"),
            port=raw.get("port"),
            user=raw.get("user"),
            distro=raw.get("distro"),
            session=raw.get("session"),
            command=raw.get("command"),
            remote_os_hint=raw.get("remote_os_hint"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "distro": self.distro,
            "session": self.session,
            "command": list(self.command) if isinstance(self.command, tuple) else self.command,
            "remote_os_hint": self.remote_os_hint,
        }


def build_connection_argv(
    profile: ConnectionProfile, *, executable: str = "hc"
) -> tuple[str, ...]:
    """Build the ``hc connect`` transport argv for a ConnectionProfile."""
    if profile.kind == "local":
        argv = [executable, "connect"]
        if profile.session:
            argv.extend(["--session", profile.session])
        return tuple(argv)

    if profile.kind == "wsl":
        assert profile.distro is not None
        hc_cmd = (
            f"exec hc connect --session {shlex.quote(profile.session)}"
            if profile.session
            else "exec hc connect"
        )
        remote_line = f"{SSH_PATH_PREFIX}; {hc_cmd}"
        argv = ["wsl.exe", "-d", profile.distro]
        if profile.user:
            argv.extend(["-u", profile.user])
        argv.extend(["-e", "sh", "-lc", remote_line])
        return tuple(argv)

    if profile.kind == "ssh":
        assert profile.host is not None
        dest = f"{profile.user}@{profile.host}" if profile.user else profile.host
        argv = ["ssh", "-T", "-o", "BatchMode=yes"]
        if profile.port is not None:
            argv.extend(["-p", str(profile.port)])
        if profile.remote_os_hint == "windows":
            remote_line = (
                f"hc connect --session {profile.session}" if profile.session else "hc connect"
            )
        else:
            hc_cmd = (
                f"exec hc connect --session {shlex.quote(profile.session)}"
                if profile.session
                else "exec hc connect"
            )
            remote_line = f"{SSH_PATH_PREFIX}; {hc_cmd}"
        argv.extend(["--", dest, remote_line])
        return tuple(argv)

    if profile.kind == "command":
        assert profile.command is not None
        if isinstance(profile.command, str):
            tokens = shlex.split(profile.command)
        else:
            tokens = list(profile.command)
        if (
            profile.session
            and "--session" not in tokens
            and len(tokens) >= 2
            and Path(tokens[-2]).name.lower() in {"hc", "hc.exe"}
            and tokens[-1] == "connect"
        ):
            tokens.extend(["--session", profile.session])
        return tuple(tokens)

    raise CockpitError(
        f"Unsupported connection kind '{profile.kind}'",
        status_code=400,
        code="invalid_connection",
    )


class ConnectionStore:
    """Thread/process-safe JSON persistence for saved Cockpit connection profiles."""

    def __init__(self, config_dir: Path | None = None) -> None:
        self.config_dir = Path(config_dir) if config_dir is not None else default_connections_dir()
        self.path = self.config_dir / "connections.json"
        self.lock_path = self.config_dir / ".connections.lock"

    def _read_state_unlocked(self) -> tuple[list[ConnectionProfile], str, str]:
        profiles: list[ConnectionProfile] = []
        active_id = DEFAULT_LOCAL_ID
        active_machine = ""
        if self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
            if isinstance(raw, dict):
                raw_active = raw.get("active_id")
                if isinstance(raw_active, str) and raw_active.strip():
                    active_id = raw_active.strip()
                raw_machine = raw.get("active_machine")
                if isinstance(raw_machine, str):
                    try:
                        active_machine = _normalize_active_machine(raw_machine)
                    except CockpitError:
                        active_machine = ""
                raw_items = raw.get("connections")
                if isinstance(raw_items, list):
                    seen: set[str] = set()
                    for item in raw_items:
                        try:
                            profile = ConnectionProfile.from_dict(item)
                        except CockpitError:
                            continue
                        if profile.id not in seen:
                            seen.add(profile.id)
                            profiles.append(profile)
        if not any(p.id == DEFAULT_LOCAL_ID for p in profiles):
            profiles.insert(0, ConnectionProfile.default_local())
        if not any(p.id == active_id for p in profiles):
            active_id = DEFAULT_LOCAL_ID
            active_machine = ""
        return profiles, active_id, active_machine

    def _read_unlocked(self) -> tuple[list[ConnectionProfile], str]:
        profiles, active_id, _ = self._read_state_unlocked()
        return profiles, active_id

    def _write_unlocked(
        self,
        profiles: Sequence[ConnectionProfile],
        *,
        active_id: str,
        active_machine: str = "",
    ) -> None:
        ordered = list(profiles)
        if not any(p.id == DEFAULT_LOCAL_ID for p in ordered):
            ordered.insert(0, ConnectionProfile.default_local())
        effective_active = (
            active_id if any(p.id == active_id for p in ordered) else DEFAULT_LOCAL_ID
        )
        effective_machine = _normalize_active_machine(active_machine)
        self.config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(self.config_dir, 0o700)
        payload = {
            "version": 1,
            "active_id": effective_active,
            "active_machine": effective_machine,
            "connections": [profile.to_dict() for profile in ordered],
        }
        fd_tmp, tmp_name = tempfile.mkstemp(dir=self.config_dir, prefix=".connections-")
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd_tmp, 0o600)
            with os.fdopen(fd_tmp, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, indent=2)
                stream.write("\n")
                stream.flush()
            os.replace(tmp_name, self.path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    def load_state(self) -> tuple[list[ConnectionProfile], str, str]:
        if not self.path.exists():
            return [ConnectionProfile.default_local()], DEFAULT_LOCAL_ID, ""
        with file_lock(self.lock_path, shared=True):
            return self._read_state_unlocked()

    def load(self) -> tuple[list[ConnectionProfile], str]:
        profiles, active_id, _ = self.load_state()
        return profiles, active_id

    def save(
        self,
        profiles: Sequence[ConnectionProfile],
        *,
        active_id: str = DEFAULT_LOCAL_ID,
        active_machine: str = "",
    ) -> None:
        with file_lock(self.lock_path):
            self._write_unlocked(profiles, active_id=active_id, active_machine=active_machine)

    def add(self, profile: ConnectionProfile) -> ConnectionProfile:
        with file_lock(self.lock_path):
            profiles, active_id, active_machine = self._read_state_unlocked()
            if any(existing.id == profile.id for existing in profiles):
                raise CockpitError(
                    f"Connection '{profile.id}' already exists",
                    status_code=409,
                    code="conflict",
                )
            profiles.append(profile)
            self._write_unlocked(profiles, active_id=active_id, active_machine=active_machine)
            return profile

    def remove(self, conn_id: str) -> ConnectionProfile:
        if conn_id == DEFAULT_LOCAL_ID:
            raise CockpitError(
                "Cannot remove the default local connection",
                status_code=400,
                code="bad_request",
            )
        with file_lock(self.lock_path):
            profiles, active_id, active_machine = self._read_state_unlocked()
            removed: ConnectionProfile | None = None
            remaining: list[ConnectionProfile] = []
            for profile in profiles:
                if profile.id == conn_id:
                    removed = profile
                else:
                    remaining.append(profile)
            if removed is None:
                raise CockpitError(
                    f"Connection '{conn_id}' not found",
                    status_code=404,
                    code="not_found",
                )
            next_active = DEFAULT_LOCAL_ID if active_id == conn_id else active_id
            next_machine = "" if active_id == conn_id else active_machine
            self._write_unlocked(remaining, active_id=next_active, active_machine=next_machine)
            return removed

    def set_active(self, conn_id: str) -> str:
        with file_lock(self.lock_path):
            profiles, prev_active, active_machine = self._read_state_unlocked()
            if not any(profile.id == conn_id for profile in profiles):
                raise CockpitError(
                    f"Connection '{conn_id}' not found",
                    status_code=404,
                    code="not_found",
                )
            next_machine = active_machine if conn_id == prev_active else ""
            self._write_unlocked(profiles, active_id=conn_id, active_machine=next_machine)
            return conn_id

    def set_active_machine(self, machine: Any) -> str:
        normalized = _normalize_active_machine(machine)
        with file_lock(self.lock_path):
            profiles, active_id, _ = self._read_state_unlocked()
            self._write_unlocked(profiles, active_id=active_id, active_machine=normalized)
            return normalized


@dataclass
class ManagedConnection:
    """Live runtime state for a saved or CLI-provided connection."""

    id: str
    profile: ConnectionProfile
    bridge: Any | None = None
    services: Any | None = None
    status: str = "disconnected"
    last_error: str | None = None
    core_info: dict[str, Any] | None = None
    host_profile: dict[str, str] | None = None
    machines: list[dict[str, Any]] = field(default_factory=list)
    ephemeral: bool = False
    _started: bool = False

    def to_dict(self, *, active_id: str) -> dict[str, Any]:
        return {
            **self.profile.to_dict(),
            "status": self.status,
            "last_error": self.last_error,
            "core_info": self.core_info,
            "host_profile": self.host_profile,
            "machines": list(self.machines),
            "active": self.id == active_id,
            "removable": self.id != DEFAULT_LOCAL_ID and not self.ephemeral,
            "ephemeral": self.ephemeral,
        }


class ConnectionManager:
    """Manages saved & active Core connections with lazy bridge/service instantiation."""

    def __init__(
        self,
        *,
        store: ConnectionStore | None = None,
        config_dir: Path | None = None,
        project_root: Path | None = None,
        socket_path: Path | None = None,
        session: str | None = None,
        executable: str = "hc",
        rpc_timeout: float = 10.0,
        auth_dir: Path | None = None,
        connect_command: Sequence[str] | None = None,
        default_bridge: Any = None,
        default_services: Any = None,
        effect_queue: Any = None,
        bridge_factory: Callable[[ConnectionProfile], Any] | None = None,
        services_factory: Callable[[ConnectionProfile, Any], Any] | None = None,
    ) -> None:
        self.store = store if store is not None else ConnectionStore(config_dir)
        self.project_root = Path(project_root) if project_root is not None else Path.cwd()
        self.socket_path = Path(socket_path) if socket_path is not None else None
        self.session = session
        self.executable = executable
        self.rpc_timeout = rpc_timeout
        self.auth_dir = Path(auth_dir) if auth_dir is not None else None
        self.effect_queue = effect_queue
        self._bridge_factory = bridge_factory
        self._services_factory = services_factory
        self._lock = asyncio.Lock()

        profiles, saved_active_id, saved_active_machine = self.store.load_state()
        self._entries: dict[str, ManagedConnection] = {
            profile.id: ManagedConnection(id=profile.id, profile=profile)
            for profile in profiles
        }

        if connect_command is not None:
            cli_id = "cli"
            if cli_id in self._entries:
                cli_id = "cli-target"
            cli_profile = ConnectionProfile(
                id=cli_id,
                name="CLI Target",
                kind="command",
                command=tuple(connect_command),
                session=session,
            )
            self._entries[cli_id] = ManagedConnection(
                id=cli_id,
                profile=cli_profile,
                bridge=default_bridge,
                services=default_services,
                ephemeral=True,
            )
            self.active_id = cli_id
            self.active_machine = ""
        elif default_bridge is not None or default_services is not None:
            local_entry = self._entries[DEFAULT_LOCAL_ID]
            local_entry.bridge = default_bridge
            local_entry.services = default_services
            self.active_id = DEFAULT_LOCAL_ID
            self.active_machine = saved_active_machine if saved_active_id == DEFAULT_LOCAL_ID else ""
        else:
            self.active_id = (
                saved_active_id if saved_active_id in self._entries else DEFAULT_LOCAL_ID
            )
            self.active_machine = saved_active_machine if self.active_id == saved_active_id else ""

    @property
    def active_entry(self) -> ManagedConnection:
        return self._entries[self.active_id]

    def get_entry(self, conn_id: str | None = None) -> ManagedConnection:
        target = conn_id if conn_id else self.active_id
        entry = self._entries.get(target)
        if entry is None:
            raise CockpitError(
                f"Connection '{target}' not found",
                status_code=404,
                code="not_found",
            )
        return entry

    def _create_bridge(self, profile: ConnectionProfile) -> Any:
        if self._bridge_factory is not None:
            return self._bridge_factory(profile)
        if profile.kind == "local":
            return CoreBridge(
                socket_path=self.socket_path,
                session=profile.session or self.session,
                executable=self.executable,
                rpc_timeout=self.rpc_timeout,
            )
        argv = build_connection_argv(profile, executable=self.executable)
        return CoreBridge(
            connect_command=argv,
            session=profile.session,
            executable=self.executable,
            rpc_timeout=self.rpc_timeout,
        )

    def _create_services(self, profile: ConnectionProfile, bridge: Any) -> Any:
        if self._services_factory is not None:
            return self._services_factory(profile, bridge)
        from .services import CockpitServices

        return CockpitServices(
            project_root=self.project_root,
            bridge=bridge,
            executable=self.executable,
            auth_dir=self.auth_dir,
            effect_queue=self.effect_queue,
        )

    async def ensure_ready(
        self, conn_id: str | None = None, *, start_stream: bool = True
    ) -> ManagedConnection:
        entry = self.get_entry(conn_id)
        async with self._lock:
            if entry.bridge is None:
                entry.bridge = self._create_bridge(entry.profile)
            if entry.services is None:
                entry.services = self._create_services(entry.profile, entry.bridge)
            if start_stream and not entry._started:
                start_bridge = getattr(entry.bridge, "start", None)
                if callable(start_bridge):
                    await start_bridge()
                if callable(getattr(type(entry.services), "start", None)):
                    entry.services.start()
                entry._started = True
        return entry

    async def start_active(self) -> ManagedConnection:
        return await self.ensure_ready(self.active_id, start_stream=True)

    def list_connections(self) -> dict[str, Any]:
        return {
            "active_id": self.active_id,
            "active_machine": self.active_machine,
            "connections": [
                entry.to_dict(active_id=self.active_id) for entry in self._entries.values()
            ],
        }

    def set_active_machine(self, machine: Any) -> dict[str, Any]:
        normalized = _normalize_active_machine(machine)
        self.active_machine = normalized
        if not self.active_entry.ephemeral:
            self.store.set_active_machine(normalized)
        return {
            "active_id": self.active_id,
            "active_machine": self.active_machine,
        }

    async def test_connection(self, conn_id: str) -> dict[str, Any]:
        entry = self.get_entry(conn_id)
        async with self._lock:
            if entry.bridge is None:
                entry.bridge = self._create_bridge(entry.profile)
            bridge = entry.bridge
        entry.status = "connecting"
        try:
            status_payload = await bridge.status()
            core_info = (
                status_payload.get("status", status_payload)
                if isinstance(status_payload, dict)
                else {"status": status_payload}
            )
            machines_raw = (
                status_payload.get("machines") if isinstance(status_payload, dict) else None
            )
            if isinstance(machines_raw, dict):
                machines = list(machines_raw.get("machines", []))
            elif isinstance(machines_raw, list):
                machines = list(machines_raw)
            else:
                machines = []
            host_profile: dict[str, str] | None = None
            if hasattr(bridge, "probe_host_profile"):
                host_profile = await bridge.probe_host_profile(refresh=True)
        except Exception as exc:
            entry.status = "error"
            entry.last_error = str(exc)
            return {
                "ok": False,
                "error": str(exc),
                "connection": entry.to_dict(active_id=self.active_id),
            }

        entry.status = "connected"
        entry.last_error = None
        entry.core_info = core_info if isinstance(core_info, dict) else {"value": core_info}
        entry.host_profile = host_profile
        entry.machines = machines
        return {
            "ok": True,
            "connection": entry.to_dict(active_id=self.active_id),
        }

    async def add_connection(
        self, payload: Mapping[str, Any], *, test: bool = False
    ) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise CockpitError(
                "Connection payload must be a JSON object",
                status_code=400,
                code="invalid_connection",
            )
        profile_data = dict(payload)
        raw_test = profile_data.pop("test", None)
        if raw_test is not None and not isinstance(raw_test, bool):
            raise CockpitError(
                "test must be a boolean", status_code=400, code="invalid_connection"
            )
        run_test = test or bool(raw_test)
        profile = ConnectionProfile.from_dict(profile_data)
        if profile.id in self._entries:
            raise CockpitError(
                f"Connection '{profile.id}' already exists",
                status_code=409,
                code="conflict",
            )
        self.store.add(profile)
        entry = ManagedConnection(id=profile.id, profile=profile)
        self._entries[profile.id] = entry
        result: dict[str, Any] = {"connection": entry.to_dict(active_id=self.active_id)}
        if run_test:
            test_result = await self.test_connection(profile.id)
            result["connection"] = test_result["connection"]
            result["test"] = {
                "ok": test_result["ok"],
                **({"error": test_result["error"]} if "error" in test_result else {}),
            }
        return result

    async def select_active(self, conn_id: str) -> dict[str, Any]:
        entry = await self.ensure_ready(conn_id, start_stream=True)
        changed = entry.id != self.active_id
        self.active_id = entry.id
        if changed:
            self.active_machine = ""
        if not entry.ephemeral:
            self.store.set_active(entry.id)
        return {
            "active_id": self.active_id,
            "active_machine": self.active_machine,
            "connection": entry.to_dict(active_id=self.active_id),
        }

    async def _close_entry(self, entry: ManagedConnection) -> None:
        if entry.services is not None and callable(getattr(type(entry.services), "aclose", None)):
            try:
                await entry.services.aclose()
            except Exception:
                pass
        if entry.bridge is not None and callable(getattr(entry.bridge, "stop", None)):
            try:
                await entry.bridge.stop()
            except Exception:
                pass
        entry._started = False
        entry.status = "disconnected"

    async def remove_connection(self, conn_id: str) -> dict[str, Any]:
        if conn_id == DEFAULT_LOCAL_ID:
            raise CockpitError(
                "Cannot remove the default local connection",
                status_code=400,
                code="bad_request",
            )
        entry = self.get_entry(conn_id)
        if entry.ephemeral:
            raise CockpitError(
                "Cannot remove CLI target connection",
                status_code=400,
                code="bad_request",
            )
        await self._close_entry(entry)
        self.store.remove(conn_id)
        self._entries.pop(conn_id, None)
        if self.active_id == conn_id:
            self.active_id = DEFAULT_LOCAL_ID
            self.active_machine = ""
            await self.ensure_ready(DEFAULT_LOCAL_ID, start_stream=True)
        return {"removed": conn_id, "active_id": self.active_id}

    async def list_machines(self, conn_id: str | None = None) -> dict[str, Any]:
        entry = await self.ensure_ready(conn_id, start_stream=False)
        raw = await entry.bridge.list_machines()
        if isinstance(raw, dict):
            machines = list(raw.get("machines", []))
        elif isinstance(raw, list):
            machines = list(raw)
        else:
            machines = []
        entry.machines = machines
        return {"connection_id": entry.id, "machines": machines}

    async def close_all(self) -> None:
        for entry in list(self._entries.values()):
            await self._close_entry(entry)
