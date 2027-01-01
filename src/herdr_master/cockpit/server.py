"""Local, authenticated asyncio HTTP server for the cockpit."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import mimetypes
import os
import secrets
import struct
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from herdr_master.core.persona import PersonaLaunchError
from herdr_master.herdr.core_aihead import CoreAiHeadError
from herdr_master.herdr.core_delegation import CoreDelegationError

from .auth import AuthError, CockpitAuthStore, RateLimitError
from .connections import ConnectionManager
from .crons import CRON_LABEL, CronError, CronScheduler, CronStore, terminal_status
from .effect_queue import EffectQueue
from .experts import ExpertStore
from .git_checkpoints import (
    GitCheckpointError,
    create_checkpoint,
    get_diff,
    list_checkpoints,
    rollback_to_checkpoint,
)
from .mcp import (
    CockpitMCPDispatcher,
    JSONRPC_PARSE_ERROR,
    MCP_PROTOCOL_VERSION,
    MCP_SERVER_NAME,
    MCP_SERVER_VERSION,
    MCP_URL_ENV,
    SUPPORTED_MCP_HARNESSES,
    SkillDiscovery,
    build_launch_mcp_wiring,
    build_mcp_env,
    default_local_skill_roots,
    list_local_skills,
    resolve_mcp_endpoint,
    uninstall_local_skills,
)
from .memory import MemoryError as CockpitMemoryError, SqliteMemoryStore
from .onboarding import SessionOnboarder
from .tasks import TaskNotifier, TaskStore
from .watchdog import SessionWatchdog


@dataclass(frozen=True)
class CockpitConfig:
    host: str = "127.0.0.1"
    port: int = 7420
    project_root: Path = field(default_factory=Path.cwd)
    socket_path: Path | None = None
    session: str | None = None
    token: str = ""
    allow_remote: bool = False
    executable: str = "hc"
    rpc_timeout: float = 10.0
    auth_dir: Path | None = None
    behind_proxy: bool = False
    public_origin: str | None = None
    connect_command: tuple[str, ...] | None = None
    connections_dir: Path | None = None
    experts_dir: Path | None = None


def validate_bind_config(config: CockpitConfig) -> CockpitConfig:
    if config.token and any(ord(c) < 33 or ord(c) > 126 or c in ';,\\"' for c in config.token):
        raise ValueError("Token contains characters unsafe for an HTTP cookie")
    if config.host not in {"127.0.0.1", "localhost", "::1"}:
        if not config.allow_remote or len(config.token.strip()) < 16:
            raise ValueError(
                "Remote binding requires --allow-remote and a token of at least 16 characters"
            )
    if not config.token:
        return replace(config, token=secrets.token_urlsafe(32))
    return config


_SECURITY = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "connect-src 'self' ws: wss:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
}
_COOKIE = "aihead_cockpit_session"
_LIMIT = 1024 * 1024
_STATIC = Path(__file__).parent / "static"
def _resolve_docs_dir(repo_docs: Path | None = None, bundled_docs: Path | None = None) -> Path:
    repo = repo_docs if repo_docs is not None else Path(__file__).resolve().parents[3] / "docs"
    if repo.is_dir():
        return repo
    return bundled_docs if bundled_docs is not None else Path(__file__).resolve().parents[1] / "_docs"


_DOCS_DIR = _resolve_docs_dir()
_PUBLIC_INSTALL_ASSETS = {
    "/static/manifest.webmanifest": "manifest.webmanifest",
    "/static/icon-192.png": "icon-192.png",
    "/static/icon-512.png": "icon-512.png",
    "/static/icon-maskable-512.png": "icon-maskable-512.png",
}


def _norm_origin(scheme, hostname, port):
    scheme = scheme.lower()
    return scheme, hostname.lower(), port or (443 if scheme == "https" else 80)


class HTTPError(Exception):
    def __init__(self, status_code: int, message: str, code: str = "bad_request"):
        super().__init__(message)
        self.status_code, self.code = status_code, code


logger = logging.getLogger(__name__)


class CockpitServer:
    def __init__(
        self,
        config: CockpitConfig,
        *,
        bridge=None,
        services=None,
        connections=None,
        experts_store: ExpertStore | None = None,
    ):
        self.config = validate_bind_config(config)
        self._bridge, self._services = bridge, services
        self.server = None
        self._clients = set()
        self.auth_store = CockpitAuthStore(self.config.auth_dir)
        resolved_experts_dir = (
            self.config.experts_dir
            if self.config.experts_dir is not None
            else (
                (self.config.connections_dir / "experts")
                if self.config.connections_dir is not None
                else (
                    (self.config.auth_dir / "experts")
                    if self.config.auth_dir is not None
                    else None
                )
            )
        )
        self.experts = (
            experts_store if experts_store is not None else ExpertStore(resolved_experts_dir)
        )
        # Crons + tasks live cockpit-side, next to the auth ledger (never on hc hosts).
        self.crons = CronStore(self.auth_store.auth_dir)
        self.tasks = TaskStore(self.auth_store.auth_dir)
        self.memory = SqliteMemoryStore(self.auth_store.auth_dir / "memory")
        self.onboarder = SessionOnboarder(self.auth_store.auth_dir)
        self.scheduler = CronScheduler(self.crons, self._run_cron)
        self.task_notifier = TaskNotifier(
            self.tasks,
            bridge_getter=lambda: self.bridge,
            services_getter=lambda: self.services,
        )
        self.watchdog = SessionWatchdog(
            self.auth_store.auth_dir,
            bridge_getter=lambda: self.bridge,
            services_getter=lambda: self.services,
            task_store=self.tasks,
        )
        self.mcp = CockpitMCPDispatcher(
            skills=SkillDiscovery(
                project_root=self.config.project_root,
                state_dir=self.auth_store.auth_dir,
            ),
            experts_store=self.experts,
            task_store=self.tasks,
            memory_store=self.memory,
            services_getter=lambda: self.services,
            experts_service_resolver=lambda: self._resolve_experts_service({}),
        )
        self._jobs_task: asyncio.Task | None = None
        self._onboarding_tasks: set[asyncio.Task] = set()
        self.effect_queue = EffectQueue(state_dir=self.auth_store.auth_dir)
        if self._services is not None:
            self._services.effect_queue = self.effect_queue
        # ``finished`` events seen for an address no run is registered under yet
        # (bounded; consumed by the post-launch reconcile in ``_run_cron``).
        self._early_finished: dict[str, str] = {}
        self.connections = (
            connections
            if connections is not None
            else ConnectionManager(
                config_dir=(
                    self.config.connections_dir
                    if self.config.connections_dir is not None
                    else self.config.auth_dir
                ),
                project_root=self.config.project_root,
                socket_path=self.config.socket_path,
                session=self.config.session,
                executable=self.config.executable,
                rpc_timeout=self.config.rpc_timeout,
                auth_dir=self.config.auth_dir,
                connect_command=self.config.connect_command,
                default_bridge=bridge,
                default_services=services,
                effect_queue=self.effect_queue,
            )
        )

    @property
    def bridge(self):
        entry = self.connections.active_entry
        return entry.bridge if entry.bridge is not None else self._bridge

    @bridge.setter
    def bridge(self, value):
        self._bridge = value
        self.connections.active_entry.bridge = value

    @property
    def services(self):
        entry = self.connections.active_entry
        return entry.services if entry.services is not None else self._services

    @services.setter
    def services(self, value):
        self._services = value
        self.connections.active_entry.services = value

    @property
    def port(self):
        return self.server.sockets[0].getsockname()[1] if self.server else self.config.port

    async def start(self):
        await self.connections.start_active()
        try:
            self.server = await asyncio.start_server(
                self._handle, self.config.host, self.config.port, limit=32769
            )
        except BaseException:
            await self.connections.close_all()
            raise
        self.scheduler.start()
        self.task_notifier.start()
        self.watchdog.start()
        if self._jobs_task is None:
            self._jobs_task = asyncio.create_task(self._jobs_loop())
        return self

    async def stop(self):
        await self.watchdog.aclose()
        await self.task_notifier.aclose()
        await self.scheduler.aclose()
        if self._jobs_task is not None:
            self._jobs_task.cancel()
            await asyncio.gather(self._jobs_task, return_exceptions=True)
            self._jobs_task = None
        for task in list(self._onboarding_tasks):
            task.cancel()
        if self._onboarding_tasks:
            await asyncio.gather(*self._onboarding_tasks, return_exceptions=True)
            self._onboarding_tasks.clear()
        if self.server:
            self.server.close()
        for task in list(self._clients):
            task.cancel()
        if self._clients:
            await asyncio.gather(*self._clients, return_exceptions=True)
        if self.server:
            await self.server.wait_closed()
        await self.connections.close_all()

    async def _resolve_target(self, query):
        conn_id = query.get("conn", [None])[0]
        if isinstance(conn_id, str) and conn_id.strip():
            entry = await self.connections.ensure_ready(conn_id.strip(), start_stream=True)
            return entry.bridge, entry.services
        return self.bridge, self.services

    @staticmethod
    def _parse_on(query, data=None) -> str | None:
        raw = None
        if isinstance(data, dict) and "on" in data:
            raw = data.get("on")
        elif query is not None and "on" in query:
            raw = query.get("on", [None])[0]
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise HTTPError(400, "on must be a string")
        cleaned = raw.strip()
        return cleaned or None

    def _safe_mcp_override_url(self, *, is_remote_host: bool) -> str | None:
        """Return a validated AIHEAD_COCKPIT_MCP_URL override safe for the target host."""
        raw = os.environ.get(MCP_URL_ENV, "").strip()
        if not raw:
            return None
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return None
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in {"http", "https"} or not host:
            return None
        if host in {"0.0.0.0", "::"}:
            return None
        if is_remote_host and host in {"127.0.0.1", "localhost", "::1"}:
            return None
        return raw

    def _cockpit_env_for_target(
        self, bridge, *, on: str | None = None
    ) -> dict[str, str] | None:
        """Return safe AIHEAD_COCKPIT_URL/TOKEN and MCP env vars for a spawned terminal."""
        token = self.config.token.strip()
        if not token:
            return None
        loopback_hosts = {"127.0.0.1", "localhost", "::1"}
        wildcard_hosts = {"0.0.0.0", "::"}
        is_remote_host = (
            on is not None or getattr(bridge, "is_remote", False) is True
        )
        in_docker = Path("/.dockerenv").is_file()
        advertised = (
            self.config.public_origin
            or os.environ.get("AIHEAD_COCKPIT_ADVERTISE_URL", "")
            or ""
        ).strip()
        url: str | None = None
        if advertised:
            parsed = urlsplit(advertised)
            host = (parsed.hostname or "").lower()
            if parsed.scheme in {"http", "https"} and host and host not in wildcard_hosts:
                if not is_remote_host or host not in loopback_hosts:
                    url = advertised.rstrip("/")
        if url is None:
            bind_host = self.config.host.strip().lower()
            if not is_remote_host and not in_docker:
                effective_host = (
                    "127.0.0.1" if bind_host in (loopback_hosts | wildcard_hosts) else bind_host
                )
                url = f"http://{effective_host}:{self.port}"
            elif self.config.allow_remote and bind_host not in (loopback_hosts | wildcard_hosts):
                url = f"http://{bind_host}:{self.port}"
        if not url:
            return None
        safe_mcp_override = self._safe_mcp_override_url(is_remote_host=is_remote_host)
        endpoint = resolve_mcp_endpoint(
            override_url=safe_mcp_override or "",
            remote_cockpit_url=url,
            local_port=self.port,
            local_host=self.config.host,
        )
        env = {
            "AIHEAD_COCKPIT_URL": url,
            "AIHEAD_COCKPIT_TOKEN": token,
            # Header-style alias so spawned AI sessions can call /api/crons, /api/tasks.
            "X-Cockpit-Token": token,
        }
        env.update(build_mcp_env(endpoint["url"], token=token))
        return env

    def _prepare_launch_mcp_env(
        self,
        bridge,
        *,
        harness: str | None = None,
        on: str | None = None,
    ) -> dict[str, str] | None:
        """Build Cockpit + MCP env vars for a launched terminal without mutating disk."""
        is_remote_host = (
            on is not None or getattr(bridge, "is_remote", False) is True
        )
        base_env = self._cockpit_env_for_target(bridge, on=on)
        token = self.config.token.strip()
        safe_mcp_override = self._safe_mcp_override_url(is_remote_host=is_remote_host)
        if base_env is None and not safe_mcp_override:
            return None
        env: dict[str, str] = dict(base_env) if base_env is not None else {}
        remote_url = (
            base_env.get("AIHEAD_COCKPIT_URL") if base_env is not None else None
        )
        harness_key = (
            str(harness).strip().lower()
            if isinstance(harness, str) and harness.strip()
            else None
        )
        if harness_key in SUPPORTED_MCP_HARNESSES:
            wiring = build_launch_mcp_wiring(
                harness=harness_key,
                override_url=safe_mcp_override or "",
                remote_cockpit_url=remote_url,
                local_port=self.port,
                local_host=self.config.host,
                token=token or None,
                auto_register=False,
            )
            env.update(wiring["env"])
        else:
            endpoint = resolve_mcp_endpoint(
                override_url=safe_mcp_override or "",
                remote_cockpit_url=remote_url,
                local_port=self.port,
                local_host=self.config.host,
            )
            env.update(build_mcp_env(endpoint["url"], token=token or None))
        return env

    # --- crons + tasks -----------------------------------------------------

    async def _run_cron(self, cron: dict) -> str | None:
        """Execute one cron on its target host; returns the spawned session address.

        The scheduler has already reserved the cron's slot (``live[cron_id]``)
        before awaiting us, so the only remaining race is a ``finished`` event
        that arrives before the address is bound and the task recorded.  Such
        events are parked in ``_early_finished`` by ``_jobs_loop``; after the
        launch returns we reconcile once against them and against the live
        terminal state, so a fast-exiting run is never lost.
        """
        b, s = await self._resolve_target({})
        on = cron.get("on") or None
        if on == "local":
            on = None
        labels = {CRON_LABEL: cron["id"]}
        if cron.get("name"):
            labels["aihead.name"] = cron["name"]
        if cron.get("kind") == "command":
            result = await b.run_terminal(
                line=cron["line"],
                cwd=cron.get("cwd"),
                on=on,
                keep=False,
                labels=labels,
                no_parent=True,
            )
        else:
            result = await s.launch_worker(
                objective=cron["prompt"],
                harness=cron.get("harness") or "pi",
                model=cron.get("model"),
                effort=cron.get("effort"),
                name=cron.get("name"),
                parent=None,
                on=on,
                keep=False,
                labels=labels,
                cwd=cron.get("cwd"),
                env=self._prepare_launch_mcp_env(
                    b, harness=cron.get("harness") or "pi", on=on
                ),
                standalone=True,
            )
        address = result.get("address") if isinstance(result, dict) else None
        if not address:
            return None
        if s is not None and hasattr(s, "record_task_async"):
            task = await s.record_task_async(
                self.tasks,
                cron.get("prompt") or cron.get("line"),
                session_address=address,
                origin="cron",
                host=cron.get("on"),
                on=on,
            )
        else:
            task = self.tasks.record(
                cron.get("prompt") or cron.get("line"),
                session_address=address,
                origin="cron",
                host=cron.get("on"),
            )
        await self._reconcile_cron_run(
            cron, address, task["id"], bridge=b, services=s, on=on
        )
        return address

    async def _reconcile_cron_run(
        self,
        cron: dict,
        address: str,
        task_id: str,
        *,
        bridge,
        services=None,
        on: str | None = None,
    ) -> None:
        """Complete a freshly launched cron run if it already finished.

        A fast-exiting terminal can emit ``finished`` before this run was
        registered; the slot would then stay live forever (blocking every later
        fire) and the task would stay ``running`` forever.  Checks the parked
        events first, then the terminal's live state, and releases both.
        """
        status = self._early_finished.pop(address, None)
        if status is None and bridge is not None:
            try:
                term = await bridge.get_terminal(address)
            except Exception as exc:  # best effort; the event path still works
                logger.debug("cockpit crons: cannot inspect %s: %s", address, exc)
                term = None
            if isinstance(term, dict) and (
                term.get("state") == "finished" or term.get("exit_code") is not None
            ):
                status = terminal_status(
                    {"exit_code": term.get("exit_code"), "reason": term.get("reason")}
                )
        if status is None:
            return
        self.scheduler.finish(cron["id"], status)
        svc = services if services is not None else self.services
        if svc is not None and hasattr(svc, "finish_task_async"):
            await svc.finish_task_async(self.tasks, task_id, status, on=on)
        else:
            self.tasks.finish(task_id, status)
        logger.info(
            "cockpit crons: %s (%s) finished before registration -> %s",
            cron.get("name"), cron["id"], status,
        )

    def _park_early_finish(self, event: dict) -> None:
        """Remember a ``finished`` event so a not-yet-registered run can pick it up."""
        address = event.get("terminal")
        if not isinstance(address, str) or not address:
            return
        if address in self.scheduler.live.values():
            return  # already registered; handle_event will complete it
        if len(self._early_finished) >= 200:
            self._early_finished.pop(next(iter(self._early_finished)))
        self._early_finished[address] = terminal_status(
            event.get("data") if isinstance(event.get("data"), dict) else {}
        )

    async def _record_launch(
        self, result, objective, *, origin: str, on: str | None, services=None
    ) -> None:
        """Record a running task for a freshly spawned session (best effort)."""
        try:
            if not isinstance(result, dict):
                return
            address = result.get("address")
            if not isinstance(address, str) or not address:
                return
            if origin == "ai" and result.get("created") is False:
                return  # re-used an existing AiHead session, nothing new is running
            svc = services if services is not None else self.services
            if svc is not None and hasattr(svc, "record_task_async"):
                await svc.record_task_async(
                    self.tasks,
                    objective,
                    session_address=address,
                    origin=origin,
                    host=on or "local",
                    on=on,
                )
            else:
                self.tasks.record(
                    objective,
                    session_address=address,
                    origin=origin,
                    host=on or "local",
                )
        except Exception as exc:  # never fail a launch because the ledger hiccuped
            logger.warning("cockpit tasks: could not record %s launch: %s", origin, exc)

    def _schedule_onboarding(self, event: dict, *, bridge) -> None:
        """Dispatch one-time session onboarding without blocking ``_jobs_loop``."""

        async def _run() -> None:
            try:
                await self.onboarder.handle_event(event, bridge=bridge)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("cockpit onboarding: event handling failed: %s", exc)

        task = asyncio.create_task(_run())
        self._onboarding_tasks.add(task)
        task.add_done_callback(self._onboarding_tasks.discard)

    async def _jobs_loop(self) -> None:
        """Follow Core events to release finished cron runs, close running tasks, and onboard root sessions."""
        while True:
            events = None
            try:
                bridge = self.bridge
                events = bridge.subscribe_events()
                async for event in events:
                    if not isinstance(event, dict):
                        continue
                    event_type = event.get("type")
                    if event_type == "finished":
                        self._park_early_finish(event)
                        self.watchdog.handle_event(event)
                    elif event_type in {"status", "terminal.status"}:
                        self.watchdog.handle_event(event)
                    elif event_type == "snapshot":
                        self.onboarder.record_snapshot(event)
                    elif self.onboarder.is_new_session_event(event):
                        self._schedule_onboarding(event, bridge=bridge)
                    try:
                        self.scheduler.handle_event(event)
                        await self.services.handle_task_event_async(self.tasks, event)
                    except Exception as exc:
                        logger.warning("cockpit jobs: event handling failed: %s", exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("cockpit jobs: event stream lost (%s); retrying", exc)
            finally:
                if events is not None:
                    try:
                        await events.aclose()
                    except Exception:
                        pass
            await asyncio.sleep(1.0)

    def _valid_token(self, value):
        return isinstance(value, str) and hmac.compare_digest(
            value.encode(), self.config.token.encode()
        )

    def _auth(self, headers):
        header = self._valid_token(headers.get("x-cockpit-token", ""))
        if not header:
            authz = headers.get("authorization", "")
            if authz.lower().startswith("bearer "):
                header = self._valid_token(authz[7:].strip())
        cookies = {}
        for part in headers.get("cookie", "").split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                cookies[k] = v
        token = cookies.get(_COOKIE, "")
        return header, self._valid_token(token) or bool(
            self.auth_store.validate_device_token(token)
        )

    def _configured_origin_urls(self) -> list:
        """Return parsed http(s) URLs from public_origin, advertise URL, and MCP URL override."""
        parsed_origins = []
        for raw in (
            self.config.public_origin,
            os.environ.get("AIHEAD_COCKPIT_ADVERTISE_URL"),
            os.environ.get(MCP_URL_ENV),
        ):
            if not raw or not str(raw).strip():
                continue
            try:
                parsed = urlsplit(str(raw).strip())
            except ValueError:
                continue
            if parsed.scheme in {"http", "https"} and parsed.hostname:
                parsed_origins.append(parsed)
        return parsed_origins

    def _check_host_origin(self, headers, method, websocket):
        https = self.config.behind_proxy or headers.get("x-forwarded-proto", "").lower() == "https"
        scheme = "https" if https else "http"
        configured = self._configured_origin_urls()
        allowed = {self.config.host.lower()}
        if self.config.host in {"127.0.0.1", "localhost", "::1"}:
            allowed = {"127.0.0.1", "localhost", "::1"}
        try:
            host = urlsplit("//" + headers.get("host", ""))
            if (
                not host.hostname
                or host.username
                or host.password
                or host.path
                or host.query
                or host.fragment
            ):
                raise ValueError
            host_key = _norm_origin(scheme, host.hostname, host.port)
            valid = {_norm_origin(scheme, h, self.port) for h in allowed}
            for pub in configured:
                valid.add(_norm_origin(scheme, pub.hostname, pub.port))
            if host_key not in valid:
                raise ValueError
        except ValueError:
            raise HTTPError(403, "Invalid Host", "forbidden") from None
        origin = headers.get("origin")
        if (method in {"POST", "PUT", "PATCH", "DELETE"} or websocket) and origin:
            try:
                parsed = urlsplit(origin)
                if (
                    parsed.scheme not in {"http", "https"}
                    or not parsed.hostname
                    or parsed.username
                    or parsed.password
                    or parsed.path
                    or parsed.query
                    or parsed.fragment
                ):
                    raise ValueError
                valid_origins = {_norm_origin("http", host.hostname, host.port)}
                if https:
                    valid_origins.add(_norm_origin("https", host.hostname, host.port))
                for pub in configured:
                    valid_origins.add(_norm_origin(pub.scheme, pub.hostname, pub.port))
                if _norm_origin(parsed.scheme, parsed.hostname, parsed.port) not in valid_origins:
                    raise ValueError
            except ValueError:
                raise HTTPError(403, "Invalid Origin", "forbidden") from None
        header, cookie = self._auth(headers)
        if websocket and cookie and not header and not origin:
            raise HTTPError(403, "Origin required", "forbidden")

    async def _reply(self, writer, status, body=b"", content_type="application/json", headers=None):
        reasons = {
            200: "OK",
            201: "Created",
            202: "Accepted",
            302: "Found",
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
            405: "Method Not Allowed",
            409: "Conflict",
            413: "Payload Too Large",
            415: "Unsupported Media Type",
            429: "Too Many Requests",
            431: "Request Header Fields Too Large",
            500: "Internal Server Error",
            501: "Not Implemented",
            502: "Bad Gateway",
            503: "Service Unavailable",
            504: "Gateway Timeout",
        }
        all_headers = {
            **_SECURITY,
            "Content-Type": content_type,
            "Content-Length": str(len(body)),
            "Connection": "close",
            **(headers or {}),
        }
        writer.write(
            (
                f"HTTP/1.1 {status} {reasons.get(status, 'Error')}\r\n"
                + "".join(f"{k}: {v}\r\n" for k, v in all_headers.items())
                + "\r\n"
            ).encode()
            + body
        )
        await writer.drain()

    async def _json(self, writer, status, obj, headers=None):
        await self._reply(writer, status, json.dumps(obj).encode(), headers=headers)

    def _cookie(self, token=None, *, headers=None, max_age=None):
        value = self.config.token if token is None else token
        cookie = f"{_COOKIE}={value}; HttpOnly; SameSite=Strict; Path=/"
        if max_age is not None:
            cookie += f"; Max-Age={max_age}"
        if (
            self.config.behind_proxy
            or (headers or {}).get("x-forwarded-proto", "").lower() == "https"
        ):
            cookie += "; Secure"
        return cookie

    async def _handle(self, reader, writer):
        task = asyncio.current_task()
        self._clients.add(task)
        try:
            try:
                raw = await reader.readuntil(b"\r\n\r\n")
            except (asyncio.LimitOverrunError, ValueError):
                raise HTTPError(431, "Headers too large") from None
            if len(raw) > 32768:
                raise HTTPError(431, "Headers too large")
            lines = raw.decode("iso-8859-1").split("\r\n")
            try:
                method, target, version = lines[0].split(" ")
                if version != "HTTP/1.1":
                    raise ValueError()
                headers = {}
                for line in lines[1:]:
                    if line:
                        k, v = line.split(":", 1)
                        k = k.lower().strip()
                        if k in headers:
                            raise ValueError()
                        headers[k] = v.strip()
                if "transfer-encoding" in headers:
                    raise ValueError()
                length = int(headers.get("content-length", "0"))
                if length < 0:
                    raise ValueError()
            except ValueError:
                raise HTTPError(400, "Malformed request") from None
            parsed = urlsplit(target)
            raw_path = parsed.path
            raw_segments = [unquote(seg) for seg in raw_path.split("/")]
            path, query = unquote(raw_path), parse_qs(parsed.query, keep_blank_values=True)
            is_put = (
                method == "POST"
                and len(raw_segments) == 5
                and raw_segments[0] == ""
                and raw_segments[1:3] == ["api", "terminals"]
                and bool(raw_segments[3])
                and raw_segments[4] == "put"
            )
            is_stt_transcribe = method == "POST" and path == "/api/stt/transcribe"
            if length > (15 * 1024 * 1024 if (is_put or is_stt_transcribe) else _LIMIT):
                raise HTTPError(413, "Body too large")
            body = await reader.readexactly(length)
            ws = raw_path.startswith("/ws/")
            self._check_host_origin(headers, method, ws)
            header_auth, cookie_auth = self._auth(headers)
            if method == "GET" and path in _PUBLIC_INSTALL_ASSETS:
                await self._static(writer, _PUBLIC_INSTALL_ASSETS[path])
                return
            if method == "GET" and path == "/" and "token" in query:
                if not self._valid_token(query["token"][0]):
                    raise HTTPError(401, "Invalid token", "unauthorized")
                await self._reply(
                    writer,
                    302,
                    headers={"Location": "/", "Set-Cookie": self._cookie(headers=headers)},
                )
                return
            if path == "/api/auth/session" and method == "POST":
                if headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
                    token = parse_qs(body.decode()).get("token", [""])[0]
                    if not self._valid_token(token):
                        raise HTTPError(401, "Invalid token", "unauthorized")
                    await self._reply(
                        writer,
                        302,
                        headers={"Location": "/", "Set-Cookie": self._cookie(headers=headers)},
                    )
                else:
                    data = self._body(body)
                    if not self._valid_token(data.get("token")):
                        raise HTTPError(401, "Invalid token", "unauthorized")
                    await self._json(
                        writer,
                        200,
                        {"authenticated": True},
                        {"Set-Cookie": self._cookie(headers=headers)},
                    )
                return
            if path in {"/api/auth/totp", "/api/auth/pair"} and method == "POST":
                form = headers.get("content-type", "").startswith(
                    "application/x-www-form-urlencoded"
                )
                data = (
                    {k: v[0] for k, v in parse_qs(body.decode()).items()}
                    if form
                    else self._body(body)
                )
                peer = writer.get_extra_info("peername")
                try:
                    kwargs = {
                        "device_name": data.get("device_name") or "Browser",
                        "user_agent": headers.get("user-agent", ""),
                        "client_ip": str(peer[0]) if peer else "",
                    }
                    if path.endswith("totp"):
                        result = self.auth_store.verify_totp_and_issue_device(
                            data.get("code", ""), **kwargs
                        )
                    else:
                        result = self.auth_store.redeem_pairing_code(data.get("code", ""), **kwargs)
                except (RateLimitError, AuthError) as exc:
                    status = 429 if isinstance(exc, RateLimitError) else 401
                    if form:
                        await self._reply(
                            writer,
                            status,
                            self._login_page(error=str(exc)),
                            "text/html; charset=utf-8",
                        )
                        return
                    code = "rate_limited" if status == 429 else "unauthorized"
                    raise HTTPError(status, str(exc), code) from exc
                response_headers = {
                    "Set-Cookie": self._cookie(
                        result["session_token"], headers=headers, max_age=7776000
                    )
                }
                if form:
                    response_headers["Location"] = "/"
                    await self._reply(writer, 302, headers=response_headers)
                else:
                    await self._json(
                        writer,
                        200,
                        {"authenticated": True, "device": result["device"]},
                        response_headers,
                    )
                return
            if not (header_auth or cookie_auth):
                if path == "/" and method == "GET":
                    await self._reply(
                        writer,
                        401,
                        self._login_page(),
                        "text/html; charset=utf-8",
                    )
                    return
                raise HTTPError(401, "Authentication required", "unauthorized")
            if path == "/api/auth/logout" and method == "POST":
                cookies = dict(
                    part.strip().split("=", 1)
                    for part in headers.get("cookie", "").split(";")
                    if "=" in part
                )
                device = self.auth_store.validate_device_token(cookies.get(_COOKIE, ""))
                if device:
                    self.auth_store.revoke_device(device["id"])
                await self._json(
                    writer,
                    200,
                    {"logged_out": True},
                    {"Set-Cookie": self._cookie("", headers=headers, max_age=0)},
                )
            elif method == "GET" and (
                path in {"/", "/sw.js"} or path.startswith("/static/")
            ):
                if path == "/":
                    relative = "index.html"
                elif path == "/sw.js":
                    relative = "sw.js"
                else:
                    relative = path[len("/static/") :]
                await self._static(writer, relative)
            elif method == "GET" and path == "/api/events":
                await self._sse(writer, query)
            elif ws and method == "GET":
                await self._websocket(reader, writer, path, query, headers, raw_path=raw_path)
            elif method == "POST" and path == "/mcp":
                await self._handle_mcp(writer, body)
            elif path == "/mcp":
                raise HTTPError(405, "Method Not Allowed", "method_not_allowed")
            elif method == "GET" and path == "/api/experts/export":
                await self._handle_experts_export(writer, query)
            elif method == "POST" and path == "/api/experts/import":
                await self._handle_experts_import(writer, query, headers, body)
            elif is_stt_transcribe:
                _, s = await self._resolve_target(query)
                language = query.get("language", [None])[0]
                content_type = headers.get("content-type", "")
                result = await s.transcribe_stt(
                    body,
                    content_type=content_type,
                    language=language,
                )
                await self._json(writer, 200, result)
            else:
                try:
                    result, status = await self._dispatch(
                        method, path, query, self._body(body), raw_path=raw_path
                    )
                except PersonaLaunchError:
                    raise
                except (KeyError, TypeError, ValueError) as exc:
                    raise HTTPError(400, str(exc)) from exc
                await self._json(writer, status, result)
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        except PersonaLaunchError as exc:
            try:
                await self._json(
                    writer,
                    400,
                    {"error": str(exc), "code": exc.code, "field": exc.field},
                )
            except ConnectionError:
                pass
        except Exception as exc:
            status = getattr(exc, "status_code", 500)
            code = getattr(exc, "code", "internal_error")
            err_body: dict[str, object] = {"code": code, "message": str(exc)}
            field_errors = getattr(exc, "field_errors", None)
            if field_errors:
                err_body["field_errors"] = field_errors
            try:
                await self._json(writer, status, {"error": err_body})
            except ConnectionError:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass
            self._clients.discard(task)

    def _login_page(self, error: str | None = None):
        totp = (
            '<form method="post" action="/api/auth/totp"><label>'
            "Bitwarden / Authenticator (6-digit TOTP code)"
            '<input name="code" inputmode="numeric" autocomplete="one-time-code" required>'
            '</label><label>Device Name (optional)<input name="device_name"></label>'
            "<button>Sign in</button></form>"
            if self.auth_store.totp_enabled()
            else ""
        )
        return (
            '<!doctype html><html><head><meta name="viewport" content="width=device-width, '
            'initial-scale=1"><title>AiHead Cockpit</title><style>'
            "body{background:#12191b;color:#e5efeb;font:16px sans-serif;max-width:28rem;"
            "margin:10vh auto;padding:1rem}form{background:#202d2e;padding:1.2rem;"
            "margin:1rem 0;border-radius:.5rem}label{display:block}"
            "input{display:block;box-sizing:border-box;width:100%;padding:.7rem;margin:.7rem 0}"
            "button{padding:.6rem 1rem;background:#9bd4b2;border:0;border-radius:.3rem}"
            "</style></head><body><h1>AiHead Cockpit</h1>"
            + (f'<p role="alert">{html.escape(error)}</p>' if error else "")
            + totp
            + '<form method="post" action="/api/auth/pair"><label>Pairing Code'
            '<input name="code" required></label><button>Pair device</button></form>'
            '<form method="post" action="/api/auth/session"><label>Launch Token '
            '<input name="token" type="password" required></label>'
            "<button>Sign in</button></form></body></html>"
        ).encode()

    @staticmethod
    def _parse_bool_query(query, key: str, *, default: bool = False) -> bool:
        if key not in query:
            return default
        raw = query.get(key, [""])[0]
        lowered = raw.strip().lower() if isinstance(raw, str) else ""
        if lowered == "true":
            return True
        if lowered == "false":
            return False
        raise HTTPError(400, f"{key} must be true or false")

    async def _resolve_experts_service(self, query, *, on: str | None = None):
        """Resolve the connection target for /api/experts* routes.

        Defaults to the active connection when ``?conn=`` is omitted. Returns the
        target CockpitServices when it backs Experts over the connected hc host
        filesystem, or None to use the local ExpertStore.
        """
        _, s = await self._resolve_target(query)
        if s is not None and callable(getattr(type(s), "_uses_remote_experts_fs", None)):
            uses_remote = (
                s._uses_remote_experts_fs(on=on)
                if on is not None
                else s._uses_remote_experts_fs()
            )
            if uses_remote:
                return s
        return None

    async def _handle_mcp(self, writer, body: bytes):
        try:
            payload = json.loads(body) if body else None
        except (ValueError, UnicodeDecodeError):
            await self._json(
                writer,
                400,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": JSONRPC_PARSE_ERROR, "message": "Parse error"},
                },
            )
            return
        response = await self.mcp.handle_message(payload)
        if response is None:
            await self._reply(writer, 202, b"")
            return
        await self._json(writer, 200, response)

    async def _handle_experts_export(self, writer, query):
        raw_ids_values = query.get("ids", [])
        ids: list[str] | None = None
        parsed_ids: list[str] = []
        for entry in raw_ids_values:
            for part in entry.split(","):
                cleaned = part.strip()
                if cleaned:
                    parsed_ids.append(cleaned)
        if parsed_ids:
            ids = parsed_ids
        fmt = query.get("format", ["json"])[0]
        on_target = self._parse_on(query)
        on_kw = {"on": on_target} if on_target is not None else {}
        s = await self._resolve_experts_service(query, on=on_target)
        if s is not None:
            filename, content_type, payload = await s.export_experts(ids=ids, fmt=fmt, **on_kw)
        else:
            filename, content_type, payload = self.experts.export_experts(ids=ids, fmt=fmt)
        await self._reply(
            writer,
            200,
            payload,
            content_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    async def _handle_experts_import(self, writer, query, headers, body):
        content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type in {"text/markdown", "text/plain"}:
            on_target = self._parse_on(query)
            on_kw = {"on": on_target} if on_target is not None else {}
            s = await self._resolve_experts_service(query, on=on_target)
            try:
                md_text = body.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise HTTPError(400, "Expected UTF-8 Markdown body") from exc
            conflict = query.get("conflict", ["skip"])[0]
            dry_run = self._parse_bool_query(query, "dry_run", default=False)
            if s is not None:
                result = await s.import_experts(
                    md_text, conflict=conflict, dry_run=dry_run, **on_kw
                )
            else:
                result = self.experts.import_experts(md_text, conflict=conflict, dry_run=dry_run)
        else:
            data = self._body(body)
            on_target = self._parse_on(query, data)
            on_kw = {"on": on_target} if on_target is not None else {}
            s = await self._resolve_experts_service(query, on=on_target)
            payload = {k: v for k, v in data.items() if k != "on"} if "on" in data else data
            conflict = (
                payload["conflict"]
                if "conflict" in payload
                else query.get("conflict", ["skip"])[0]
            )
            dry_run = (
                payload["dry_run"]
                if "dry_run" in payload
                else self._parse_bool_query(query, "dry_run", default=False)
            )
            if s is not None:
                result = await s.import_experts(
                    payload, conflict=conflict, dry_run=dry_run, **on_kw
                )
            else:
                result = self.experts.import_experts(payload, conflict=conflict, dry_run=dry_run)
        await self._json(writer, 200, result)

    @staticmethod
    def _body(body):
        if not body:
            return {}
        try:
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError()
            return data
        except (ValueError, UnicodeDecodeError):
            raise HTTPError(400, "Expected a JSON object") from None

    async def _static(self, writer, relative):
        root = _STATIC.resolve()
        candidate = _STATIC / relative
        if (
            not relative
            or Path(relative).is_absolute()
            or ".." in Path(relative).parts
            or "\x00" in relative
        ):
            raise HTTPError(403, "Invalid static path", "forbidden")
        current = _STATIC
        for component in Path(relative).parts:
            current = current / component
            if current.is_symlink():
                raise HTTPError(403, "Invalid static path", "forbidden")
        if not candidate.resolve().is_relative_to(root):
            raise HTTPError(403, "Invalid static path", "forbidden")
        if not candidate.is_file():
            raise HTTPError(404, "Not found", "not_found")
        await self._reply(
            writer,
            200,
            candidate.read_bytes(),
            mimetypes.guess_type(candidate.name)[0] or "application/octet-stream",
            headers={"Cache-Control": "no-store"},
        )

    async def _dispatch(self, method, path, query, data, *, raw_path=None):
        raw_segments = [
            unquote(seg) for seg in (raw_path if raw_path is not None else path).split("/")
        ]

        def q(k, default=None):
            return query.get(k, [default])[0]

        def required(name, kind):
            value = data.get(name)
            if not isinstance(value, kind):
                raise HTTPError(400, f"{name} has invalid type")
            return value

        if path == "/api/connections":
            if method == "GET":
                return self.connections.list_connections(), 200
            if method == "POST":
                return await self.connections.add_connection(data), 201
        if path == "/api/connections/machine" and method in {"PUT", "POST"}:
            machine = data.get("machine") if "machine" in data else data.get("active_machine", "")
            return self.connections.set_active_machine(machine), 200
        if (
            len(raw_segments) >= 4
            and raw_segments[0] == ""
            and raw_segments[1:3] == ["api", "connections"]
        ):
            conn_tail = raw_segments[3:]
            conn_id = conn_tail[0]
            conn_action = conn_tail[1] if len(conn_tail) == 2 else ""
            if len(conn_tail) > 2 or not conn_id:
                raise HTTPError(404, "Not found", "not_found")
            if method == "DELETE" and not conn_action:
                return await self.connections.remove_connection(conn_id), 200
            if method == "POST" and conn_action == "activate":
                return await self.connections.select_active(conn_id), 200
            if method == "POST" and conn_action == "test":
                return await self.connections.test_connection(conn_id), 200
            raise HTTPError(404, "Not found", "not_found")
        if path == "/api/machines" and method == "GET":
            return await self.connections.list_machines(q("conn")), 200

        if path == "/api/docs" and method == "GET":
            docs_root = _DOCS_DIR.resolve()
            items = []
            if docs_root.is_dir():
                for entry in sorted(docs_root.iterdir(), key=lambda p: p.name.lower()):
                    if entry.suffix.lower() != ".md" or not entry.is_file():
                        continue
                    try:
                        resolved = entry.resolve()
                    except OSError:
                        continue
                    if not resolved.is_relative_to(docs_root):
                        continue
                    text = resolved.read_text(encoding="utf-8", errors="replace")
                    title = resolved.stem
                    for line in text.splitlines():
                        stripped = line.strip()
                        if stripped.startswith("# "):
                            title = stripped[2:].strip() or title
                            break
                    items.append({"name": resolved.stem, "title": title, "filename": resolved.name})
            return {"docs": items}, 200
        if (
            len(raw_segments) == 4
            and raw_segments[0] == ""
            and raw_segments[1:3] == ["api", "docs"]
            and method == "GET"
        ):
            raw_name = unquote(raw_segments[3])
            if (
                not raw_name
                or "/" in raw_name
                or "\\" in raw_name
                or ".." in raw_name
                or "\x00" in raw_name
                or Path(raw_name).name != raw_name
                or not raw_name.lower().endswith(".md")
            ):
                raise HTTPError(400, "Invalid documentation filename", "bad_request")
            docs_root = _DOCS_DIR.resolve()
            target = (docs_root / raw_name).resolve()
            if not target.is_relative_to(docs_root):
                raise HTTPError(400, "Invalid documentation path", "bad_request")
            if not target.is_file():
                raise HTTPError(404, "Documentation file not found", "not_found")
            content = target.read_text(encoding="utf-8", errors="replace")
            title = target.stem
            for line in content.splitlines():
                stripped = line.strip()
                if stripped.startswith("# "):
                    title = stripped[2:].strip() or title
                    break
            return {
                "name": target.stem,
                "filename": target.name,
                "title": title,
                "content": content,
            }, 200

        if path == "/api/experts":
            on_target = self._parse_on(query, data if method != "GET" else None)
            on_kw = {"on": on_target} if on_target is not None else {}
            experts_svc = await self._resolve_experts_service(query, on=on_target)
            if method == "GET":
                include_instructions = self._parse_bool_query(
                    query, "include_instructions", default=False
                )
                if experts_svc is not None:
                    experts = await experts_svc.list_experts(q=q("q"), tag=q("tag"), **on_kw)
                else:
                    experts = self.experts.list_experts(q=q("q"), tag=q("tag"))
                return {
                    "experts": [
                        item.to_dict(include_instructions=include_instructions)
                        for item in experts
                    ]
                }, 200
            if method == "POST":
                expert_data = {k: v for k, v in data.items() if k != "on"} if "on" in data else data
                if experts_svc is not None:
                    created = await experts_svc.create_expert(expert_data, **on_kw)
                else:
                    created = self.experts.create_expert(expert_data)
                return created.to_dict(include_instructions=True), 201
            raise HTTPError(404, "Not found", "not_found")
        if (
            len(raw_segments) == 4
            and raw_segments[0] == ""
            and raw_segments[1:3] == ["api", "experts"]
        ):
            expert_id = raw_segments[3]
            if not expert_id or expert_id in {"export", "import"}:
                raise HTTPError(404, "Not found", "not_found")
            on_target = self._parse_on(query, data if method != "GET" else None)
            on_kw = {"on": on_target} if on_target is not None else {}
            experts_svc = await self._resolve_experts_service(query, on=on_target)
            if method == "GET":
                expert = (
                    await experts_svc.get_expert(expert_id, **on_kw)
                    if experts_svc is not None
                    else self.experts.get_expert(expert_id)
                )
                return expert.to_dict(include_instructions=True), 200
            if method == "PUT":
                expert_data = {k: v for k, v in data.items() if k != "on"} if "on" in data else data
                updated = (
                    await experts_svc.update_expert(expert_id, expert_data, **on_kw)
                    if experts_svc is not None
                    else self.experts.update_expert(expert_id, expert_data)
                )
                return updated.to_dict(include_instructions=True), 200
            if method == "DELETE":
                deleted_id = (
                    await experts_svc.delete_expert(expert_id, **on_kw)
                    if experts_svc is not None
                    else self.experts.delete_expert(expert_id)
                )
                return {"deleted": deleted_id}, 200
            raise HTTPError(404, "Not found", "not_found")

        if path == "/api/crons" or raw_segments[1:3] == ["api", "crons"]:
            return await self._dispatch_crons(method, raw_segments, data)

        if path == "/api/git/diff":
            if method != "GET":
                raise HTTPError(405, "Method not allowed", "method_not_allowed")
            cwd = (query.get("cwd") or [""])[0]
            base = (query.get("base") or ["HEAD"])[0] or "HEAD"
            await self._assert_allowed_git_cwd(cwd)
            try:
                result = await asyncio.to_thread(get_diff, cwd, base)
            except GitCheckpointError as exc:
                raise HTTPError(400, str(exc), "git_error") from exc
            return result, 200

        if path == "/api/git/checkpoints":
            if method == "GET":
                cwd = (query.get("cwd") or [""])[0]
                await self._assert_allowed_git_cwd(cwd)
                try:
                    items = await asyncio.to_thread(list_checkpoints, cwd)
                except GitCheckpointError as exc:
                    raise HTTPError(400, str(exc), "git_error") from exc
                return {"checkpoints": items}, 200
            if method == "POST":
                cwd = data.get("cwd")
                label = data.get("label") if isinstance(data.get("label"), str) else ""
                await self._assert_allowed_git_cwd(cwd)
                try:
                    created = await asyncio.to_thread(create_checkpoint, cwd, label)
                except GitCheckpointError as exc:
                    raise HTTPError(400, str(exc), "git_error") from exc
                return {"checkpoint": created}, 201
            raise HTTPError(405, "Method not allowed", "method_not_allowed")

        if path == "/api/git/rollback":
            if method != "POST":
                raise HTTPError(405, "Method not allowed", "method_not_allowed")
            cwd = data.get("cwd")
            ref = data.get("ref")
            await self._assert_allowed_git_cwd(cwd)
            try:
                restored = await asyncio.to_thread(rollback_to_checkpoint, cwd, ref)
            except GitCheckpointError as exc:
                raise HTTPError(400, str(exc), "git_error") from exc
            return restored, 200

        b, s = await self._resolve_target(query)
        on_query = self._parse_on(query)

        if path == "/api/memory":
            if method == "GET":
                status = await asyncio.to_thread(self.memory.status)
                rooms = await asyncio.to_thread(self.memory.list_rooms)
                recent = await asyncio.to_thread(self.memory.search_drawers, "", limit=50)
                return {"status": status, "rooms": rooms, "drawers": recent}, 200
            if method == "POST":
                content = data.get("content")
                if not isinstance(content, str) or not content.strip():
                    raise HTTPError(400, "content must be a non-empty string")
                title = data.get("title") or ""
                wing = data.get("wing") or "general"
                room = data.get("room") or "notes"
                source = data.get("source") or "rest"
                tags = data.get("tags")
                if tags is not None and not isinstance(tags, list):
                    raise HTTPError(400, "tags must be a list of strings")
                try:
                    drawer = await asyncio.to_thread(
                        self.memory.add_drawer,
                        content=content,
                        title=str(title),
                        wing=str(wing),
                        room=str(room),
                        source=str(source),
                        tags=tags,
                    )
                except CockpitMemoryError as exc:
                    raise HTTPError(400, str(exc), "invalid_memory") from exc
                return {"drawer": drawer}, 201
            raise HTTPError(404, "Not found", "not_found")
        if path == "/api/memory/search" and method == "GET":
            q = (query.get("q", [""])[0] or "").strip()
            wing = (query.get("wing", [None])[0] or "").strip() or None
            room = (query.get("room", [None])[0] or "").strip() or None
            raw_limit = query.get("limit", ["20"])[0]
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError) as exc:
                raise HTTPError(400, "limit must be an integer") from exc
            drawers = await asyncio.to_thread(
                self.memory.search_drawers, q, wing=wing, room=room, limit=limit
            )
            return {"drawers": drawers}, 200
        if (
            len(raw_segments) == 4
            and raw_segments[0] == ""
            and raw_segments[1:3] == ["api", "memory"]
            and raw_segments[3]
            and method == "DELETE"
        ):
            drawer_id = unquote(raw_segments[3])
            deleted = await asyncio.to_thread(self.memory.delete_drawer, drawer_id)
            if not deleted:
                raise HTTPError(404, "Memory drawer not found", "not_found")
            return {"deleted": drawer_id}, 200

        if path == "/api/tasks":
            on_target = self._parse_on(query, data if method != "GET" else None)
            if method == "GET":
                return {"tasks": await s.list_tasks_async(self.tasks, on=on_target)}, 200
            if method == "POST":
                objective = data.get("objective")
                if not isinstance(objective, str) or not objective.strip():
                    raise HTTPError(400, "objective must be a non-empty string")
                origin = data.get("origin")
                if origin is None or origin == "":
                    origin = "manual"
                elif not isinstance(origin, str):
                    raise HTTPError(400, "origin must be a string")
                host = data.get("host")
                if host is not None and not isinstance(host, str):
                    raise HTTPError(400, "host must be a string")
                status = data.get("status")
                if status is None or status == "":
                    status = "pending"
                elif not isinstance(status, str):
                    raise HTTPError(400, "status must be a string")
                info = data.get("info")
                if info is not None and not isinstance(info, str):
                    raise HTTPError(400, "info must be a string")
                verdict = data.get("verdict")
                if verdict is not None and not isinstance(verdict, str):
                    raise HTTPError(400, "verdict must be a string")
                task = await s.record_task_async(
                    self.tasks,
                    objective.strip(),
                    session_address=None,
                    origin=origin,
                    host=host.strip() if isinstance(host, str) and host.strip() else None,
                    status=status,
                    info=info.strip() if isinstance(info, str) and info.strip() else None,
                    verdict=verdict.strip() if isinstance(verdict, str) and verdict.strip() else None,
                    on=on_target,
                )
                return {"task": task}, 201
            raise HTTPError(404, "Not found", "not_found")
        if (
            len(raw_segments) == 4
            and raw_segments[0] == ""
            and raw_segments[1:3] == ["api", "tasks"]
            and raw_segments[3]
        ):
            on_target = self._parse_on(query, data if method != "GET" else None)
            if method == "DELETE":
                task_id = raw_segments[3]
                if not await s.delete_task_async(self.tasks, task_id, on=on_target):
                    raise HTTPError(404, "Task not found", "not_found")
                return {"deleted": task_id}, 200
            raise HTTPError(404, "Not found", "not_found")

        if path == "/api/vault":
            if method == "GET":
                return s.list_vault_secrets(scope=q("scope")), 200
            if method == "POST":
                if not isinstance(data, dict):
                    raise HTTPError(400, "Payload must be an object")
                key = required("key", str)
                value = required("value", str)
                return s.set_vault_secret(
                    key,
                    value,
                    label=data.get("label"),
                    description=data.get("description"),
                    scope=data.get("scope"),
                ), 200
            raise HTTPError(404, "Not found", "not_found")
        if (
            len(raw_segments) == 4
            and raw_segments[0] == ""
            and raw_segments[1:3] == ["api", "vault"]
            and raw_segments[3]
        ):
            if method == "DELETE":
                return s.delete_vault_secret(raw_segments[3]), 200
            raise HTTPError(404, "Not found", "not_found")

        if path == "/api/persona" and method == "GET":
            return s.get_persona(), 200
        if path == "/api/persona" and method == "PUT":
            allowed_keys = {"prompt", "decisions", "launch_spec"}
            unknown = set(data) - allowed_keys
            if unknown:
                raise HTTPError(400, f"Unknown persona field(s): {', '.join(sorted(unknown))}")
            for field_name in ("prompt", "decisions"):
                if field_name in data and data[field_name] is None:
                    raise HTTPError(400, f"{field_name} must be a string")
            from .services import UNSET

            return s.save_persona(
                prompt=data["prompt"] if "prompt" in data else None,
                decisions=data["decisions"] if "decisions" in data else None,
                launch_spec=data["launch_spec"] if "launch_spec" in data else UNSET,
            ), 200
        if path == "/api/persona/reset" and method == "POST":
            return s.reset_persona(), 200
        if path == "/api/persona/decisions" and method == "POST":
            return s.append_persona_decision(
                topic=required("topic", str),
                decision=required("decision", str),
                rationale=data.get("rationale", ""),
            ), 201

        if path == "/api/auth/devices" and method == "GET":
            return {
                "totp_enabled": self.auth_store.totp_enabled(),
                "devices": self.auth_store.list_devices(),
            }, 200
        if path.startswith("/api/auth/devices/") and method == "DELETE":
            device_id = path[len("/api/auth/devices/") :]
            if not self.auth_store.revoke_device(device_id):
                raise HTTPError(404, "Device not found", "not_found")
            return {"revoked": device_id}, 200
        if path == "/api/auth/pair-code" and method == "POST":
            return self.auth_store.create_pairing_code(label=data.get("label", "")), 201
        if path == "/api/folders" and method == "GET":
            if on_query is not None:
                return await s.list_folders(on=on_query), 200
            return await s.list_folders(), 200
        if path == "/api/folders/browse" and method == "GET":
            if on_query is not None:
                return await s.browse_folders(q("path"), on=on_query), 200
            return await s.browse_folders(q("path")), 200

        try:
            on_req = self._parse_on(query, data if method != "GET" else None)
            on_kw = {"on": on_req} if on_req is not None else {}
            if path == "/api/agent-chat" and method == "GET":
                if q("refresh", "false").lower() == "true":
                    return await s.agent_chat.list(refresh=True), 200
                return await s.agent_chat.list(), 200
            if path == "/api/agent-chat/send" and method == "POST":
                return await s.agent_chat.send(data.get("session_id"), data.get("text")), 200
            if path == "/api/inbox":
                if method == "GET":
                    return await s.list_inbox(**on_kw), 200
                if method == "POST":
                    return await s.create_inbox(data, **on_kw), 201
            if path == "/api/inbox/clear-non-pending" and method == "POST":
                return await s.clear_non_pending_inbox(**on_kw), 200
            if (
                len(raw_segments) == 4
                and raw_segments[:3] == ["", "api", "inbox"]
                and raw_segments[3]
                and method == "DELETE"
            ):
                return await s.delete_inbox_item(raw_segments[3], **on_kw), 200
            if (
                len(raw_segments) == 5
                and raw_segments[:3] == ["", "api", "inbox"]
                and raw_segments[3]
                and method == "POST"
            ):
                if raw_segments[4] == "reply":
                    return await s.reply_inbox(
                        raw_segments[3], data.get("text"), data.get("force", False), **on_kw
                    ), 200
                if raw_segments[4] == "dismiss":
                    return await s.dismiss_inbox(raw_segments[3], **on_kw), 200
            if path == "/api/reminders" or path.startswith("/api/reminders/"):
                from herdr_master.cockpit.reminders import ReminderConflict

                capability = await s.reminder_capability(on=on_req)
                if not capability.qualified:
                    return {
                        "capability": "unavailable",
                        "reason": capability.reason or "host_unqualified",
                        "records": [],
                    }, 503
                if path == "/api/reminders" and method == "GET":
                    return await s.list_reminders(**on_kw), 200
                if path == "/api/reminders/sync" and method == "POST":
                    return await s.sync_reminders(**on_kw), 200
                if path.startswith("/api/reminders/") and method == "POST":
                    parts = path[len("/api/reminders/") :].split("/")
                    if len(parts) == 2 and parts[0] and parts[1] == "dismiss":
                        epoch = data.get("epoch")
                        if isinstance(epoch, bool) or not isinstance(epoch, int):
                            raise ValueError("epoch must be an integer")
                        try:
                            return await s.dismiss_reminder(
                                parts[0], epoch, actor="cockpit", **on_kw
                            ), 200
                        except ReminderConflict as exc:
                            return {
                                "capability": "available",
                                "error": str(exc),
                                "code": "conflict",
                            }, 409
            if path == "/api/plans":
                if method == "GET":
                    return await s.list_plans(**on_kw), 200
                if method == "POST":
                    return await s.create_plan(data, **on_kw), 201
            if path == "/api/plans/clear-non-pending" and method == "POST":
                return await s.clear_non_pending_plans(**on_kw), 200
            if path.startswith("/api/plans/") and method == "DELETE":
                return await s.delete_plan(path[len("/api/plans/") :], **on_kw), 200
            if path.startswith("/api/plans/"):
                parts = path[len("/api/plans/") :].split("/")
                if len(parts) == 1 and parts[0] and method == "GET":
                    return await s.get_plan(parts[0], **on_kw), 200
                if len(parts) == 2 and parts[0] and parts[1] == "decide" and method == "POST":
                    return await s.decide_plan(
                        parts[0], data.get("decision"), data.get("note", ""), **on_kw
                    ), 200
        except (TypeError, KeyError, ValueError, CoreAiHeadError, CoreDelegationError) as exc:
            raise HTTPError(400, str(exc)) from exc

        if method == "GET":
            if path == "/api/health":
                return {
                    "ok": True,
                    "core": await b.status(),
                    "workspace": await s.workspace_summary(),
                    "stt": s.get_stt_status(),
                }, 200
            if path == "/api/mcp/info":
                remote_url = self.config.public_origin
                if not remote_url:
                    advertised = os.environ.get("AIHEAD_COCKPIT_ADVERTISE_URL", "").strip()
                    if advertised:
                        remote_url = advertised
                endpoint = resolve_mcp_endpoint(
                    remote_cockpit_url=remote_url,
                    local_port=self.port,
                    local_host=self.config.host,
                )
                return {
                    "endpoint": endpoint,
                    "url": endpoint["url"],
                    "mode": endpoint["mode"],
                    "protocol_version": MCP_PROTOCOL_VERSION,
                    "server": {"name": MCP_SERVER_NAME, "version": MCP_SERVER_VERSION},
                    "tools": self.mcp.tool_names(),
                    "supported_harnesses": list(SUPPORTED_MCP_HARNESSES),
                }, 200
            if path == "/api/mcp/local-skills":
                local_roots = getattr(self, "local_skill_roots", None)
                skills = list_local_skills(roots=local_roots)
                resolved_roots = (
                    [str(Path(r).expanduser().resolve()) for r in local_roots if Path(r).expanduser().is_dir()]
                    if local_roots is not None
                    else [str(r) for r in default_local_skill_roots()]
                )
                return {"skills": skills, "roots": resolved_roots}, 200
            if path == "/api/stt/status":
                return s.get_stt_status(), 200
            if path == "/api/terminals":
                if q("all", "false").lower() not in {"true", "false"}:
                    raise HTTPError(400, "all must be true or false")
                result = await b.list_terminals(all_terminals=q("all", "false").lower() == "true")
                machines = await b.list_machines()
                return {**result, "machines": machines.get("machines", [])}, 200
            if path == "/api/templates":
                return await b.list_templates(), 200
            if path == "/api/aihead":
                return await s.get_aihead_status(), 200
            if path == "/api/settings":
                return s.get_settings(), 200
            if path == "/api/skills":
                return s.list_skills(), 200
            if path == "/api/host/capabilities":
                cap_kwargs = {"refresh": q("refresh", "false").lower() == "true"}
                if on_query is not None:
                    cap_kwargs["on"] = on_query
                return await s.discover_host_capabilities(**cap_kwargs), 200
            if path == "/api/host/harnesses":
                har_kwargs = {"refresh": q("refresh", "false").lower() == "true"}
                if on_query is not None:
                    har_kwargs["on"] = on_query
                return await s.list_host_harnesses(**har_kwargs), 200
            if path == "/api/host/harnesses/jobs":
                return await s.list_harness_jobs(), 200
            if path.startswith("/api/host/harnesses/jobs/"):
                parts = path[len("/api/host/harnesses/jobs/") :].split("/")
                if len(parts) == 1 and parts[0]:
                    return await s.get_harness_job(parts[0]), 200
            if path.startswith("/api/skills/"):
                subpath = q("path")
                return s.get_skill_detail(path[12:], harness=q("harness"), path=subpath), 200
            if path == "/api/catalog":
                return s.get_catalog(), 200
            if path == "/api/squad":
                squad_mode = q("mode", "core").strip().lower()
                if squad_mode == "herdr":
                    raise HTTPError(
                        400,
                        "Legacy 'herdr' mode is no longer supported; use 'core' or 'native'.",
                    )
                return s.get_squad_preview(
                    mode=squad_mode, worker_mode=q("worker_mode")
                ), 200
            if path == "/api/runs":
                return s.list_runs(), 200
            if path == "/api/runs/artifact":
                return s.read_artifact(q("path", "")), 200
        if (
            len(raw_segments) >= 4
            and raw_segments[0] == ""
            and raw_segments[1:3] == ["api", "terminals"]
        ):
            tail = raw_segments[3:]
            addr = tail[0]
            action = tail[1] if len(tail) == 2 else ""
            if len(tail) > 2 or not addr:
                raise HTTPError(404, "Not found", "not_found")
            if method == "GET" and not action:
                return await b.get_terminal(addr), 200
            if method == "GET" and action == "read":
                return await b.read_terminal(addr, lines=int(q("lines", "200"))), 200
            if method == "GET" and action == "effects":
                return self.effect_queue.status(addr, limit=int(q("limit", "50"))), 200
            if method == "DELETE" and not action:
                return await self.effect_queue.run(addr, "remove", lambda: b.remove_terminal(addr)), 200
            if method == "POST":
                if action == "put":
                    encoded = required("data_base64", str)
                    try:
                        content = base64.b64decode(encoded, validate=True)
                    except (ValueError, UnicodeEncodeError) as exc:
                        raise HTTPError(400, "Invalid base64") from exc
                    if len(content) > 10 * 1024 * 1024:
                        raise HTTPError(413, "File too large")
                    filename = required("filename", str)
                    return await self.effect_queue.run(
                        addr, "put", lambda: b.put_file(addr, filename, content)
                    ), 200
                if action == "send":
                    if not isinstance(data.get("force", False), bool):
                        raise HTTPError(400, "force must be a boolean")
                    text = required("text", str)
                    force = data.get("force", False)
                    return await self.effect_queue.run(
                        addr, "send", lambda: b.send_terminal(addr, text, force=force)
                    ), 200
                if action == "keys":
                    keys = required("keys", list)
                    if not all(isinstance(key, str) for key in keys):
                        raise HTTPError(400, "keys must contain strings")
                    return await self.effect_queue.run(
                        addr, "keys", lambda: b.send_keys(addr, keys)
                    ), 200
                if action == "interrupt":
                    return await self.effect_queue.run(
                        addr, "interrupt", lambda: b.interrupt_terminal(addr)
                    ), 200
                if action == "kill":
                    return await self.effect_queue.run(
                        addr, "kill", lambda: b.kill_terminal(addr)
                    ), 200
                if action == "keep":
                    keep_val = required("keep", bool)
                    return await self.effect_queue.run(
                        addr, "keep", lambda: b.keep_terminal(addr, keep_val)
                    ), 200
                if action == "label":
                    labels_val = required("labels", dict)
                    return await self.effect_queue.run(
                        addr, "label", lambda: b.label_terminal(addr, labels_val)
                    ), 200
        try:
            if method == "POST":
                if path == "/api/mcp/wire":
                    if not isinstance(data, dict):
                        raise HTTPError(400, "Payload must be an object")
                    harness = data.get("harness")
                    override_url = data.get("override_url")
                    if override_url is not None and not isinstance(override_url, str):
                        raise HTTPError(400, "override_url must be a string")
                    remote_url = self.config.public_origin
                    if not remote_url:
                        advertised = os.environ.get("AIHEAD_COCKPIT_ADVERTISE_URL", "").strip()
                        if advertised:
                            remote_url = advertised
                    if harness is None or (isinstance(harness, str) and not harness.strip()):
                        wired: list[str] = []
                        skipped: list[str] = []
                        errors: dict[str, str] = {}
                        resolved_url = ""
                        for h in SUPPORTED_MCP_HARNESSES:
                            try:
                                wiring = build_launch_mcp_wiring(
                                    harness=h,
                                    override_url=override_url,
                                    remote_cockpit_url=remote_url,
                                    local_port=self.port,
                                    local_host=self.config.host,
                                    token=self.config.token,
                                    auto_register=True,
                                    project_root=self.config.project_root,
                                    redact_token=True,
                                )
                                if not resolved_url and wiring.get("url"):
                                    resolved_url = str(wiring["url"])
                                if wiring.get("registered"):
                                    wired.append(h)
                                else:
                                    skipped.append(h)
                            except Exception as exc:
                                errors[h] = str(exc)
                        return {
                            "url": resolved_url,
                            "wired": wired,
                            "skipped": skipped,
                            "errors": errors,
                        }, 200
                    if not isinstance(harness, str):
                        raise HTTPError(400, "harness must be a non-empty string")
                    auto_register = bool(data.get("auto_register", False))
                    try:
                        wiring = build_launch_mcp_wiring(
                            harness=harness,
                            override_url=override_url,
                            remote_cockpit_url=remote_url,
                            local_port=self.port,
                            local_host=self.config.host,
                            token=self.config.token,
                            auto_register=auto_register,
                            project_root=self.config.project_root,
                            redact_token=True,
                        )
                    except ValueError as exc:
                        raise HTTPError(400, str(exc)) from exc
                    return wiring, 200
                if path == "/api/mcp/local-skills/uninstall":
                    if not isinstance(data, dict):
                        raise HTTPError(400, "Payload must be an object")
                    if data.get("confirm", False) is not True:
                        raise HTTPError(
                            400,
                            "Confirmation required (confirm=true) to uninstall local skills",
                        )
                    raw_targets = data.get("paths")
                    if raw_targets is None:
                        raw_targets = data.get("paths_or_names")
                    if raw_targets is None:
                        raw_targets = data.get("names")
                    if not isinstance(raw_targets, list):
                        raise HTTPError(400, "paths must be a list of strings")
                    local_roots = getattr(self, "local_skill_roots", None)
                    return (
                        uninstall_local_skills(
                            raw_targets, confirm=True, roots=local_roots
                        ),
                        200,
                    )
                if path == "/api/terminals":
                    argv = data.get("argv")
                    line = data.get("line")
                    if argv is None and line is None:
                        raise HTTPError(400, "argv or line is required")
                    if argv is not None and (
                        not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv)
                    ):
                        raise HTTPError(400, "argv must be a list of strings")
                    if line is not None and (not isinstance(line, str) or not line.strip()):
                        raise HTTPError(400, "line must be a non-empty string")
                    run_kwargs = dict(data)
                    on_target = self._parse_on(query, data)
                    if on_target is not None:
                        run_kwargs["on"] = on_target
                    elif "on" in run_kwargs and run_kwargs["on"] is None:
                        run_kwargs.pop("on")
                    return await b.run_terminal(**run_kwargs), 201
                if path == "/api/agents/launch":
                    launch_kwargs = dict(data)
                    on_target = self._parse_on(query, data)
                    if on_target is not None:
                        launch_kwargs["on"] = on_target
                    elif "on" in launch_kwargs and launch_kwargs["on"] is None:
                        launch_kwargs.pop("on")
                    mcp_env = self._prepare_launch_mcp_env(
                        b, harness=launch_kwargs.get("harness"), on=on_target
                    )
                    if mcp_env:
                        existing_env = launch_kwargs.get("env")
                        launch_kwargs["env"] = (
                            {**mcp_env, **existing_env}
                            if isinstance(existing_env, dict)
                            else mcp_env
                        )
                    return await s.launch_agent(**launch_kwargs), 201
                if (
                    len(raw_segments) == 5
                    and raw_segments[0] == ""
                    and raw_segments[1:3] == ["api", "experts"]
                    and raw_segments[3]
                    and raw_segments[4] == "launch"
                ):
                    expert_id = raw_segments[3]
                    allowed_launch_fields = {
                        "harness",
                        "model",
                        "effort",
                        "cwd",
                        "name",
                        "task",
                        "on",
                    }
                    unknown = sorted(set(data.keys()) - allowed_launch_fields)
                    if unknown:
                        raise HTTPError(
                            400, f"Unsupported launch field(s): {', '.join(unknown)}"
                        )
                    on_target = self._parse_on(query, data)
                    on_kw = {"on": on_target} if on_target is not None else {}
                    uses_remote_experts = (
                        s is not None
                        and callable(getattr(type(s), "_uses_remote_experts_fs", None))
                        and (
                            s._uses_remote_experts_fs(on=on_target)
                            if on_target is not None
                            else s._uses_remote_experts_fs()
                        )
                    )
                    if uses_remote_experts:
                        expert = await s.get_expert(expert_id, **on_kw)
                    else:
                        expert = self.experts.get_expert(expert_id)
                    expert_kwargs: dict[str, object] = {}
                    for key in ("harness", "model", "effort", "cwd", "name", "task"):
                        if key in data:
                            expert_kwargs[key] = data[key]
                    if on_target is not None:
                        expert_kwargs["on"] = on_target
                    cockpit_env = self._prepare_launch_mcp_env(
                        b, harness=expert_kwargs.get("harness") or getattr(expert, "harness", None), on=on_target
                    )
                    if cockpit_env:
                        expert_kwargs["env"] = cockpit_env
                    result = await s.launch_expert(expert, **expert_kwargs)
                    await self._record_launch(
                        result, expert, origin="expert", on=on_target, services=s
                    )
                    return result, 201
                if path == "/api/aihead/ensure":
                    if "use_merge_requests" in data:
                        required("use_merge_requests", bool)
                    if data.get("run_config") is not None:
                        required("run_config", dict)
                    ensure_kwargs = dict(data)
                    if "harness" in ensure_kwargs:
                        harness_val = ensure_kwargs.pop("harness")
                        if harness_val and not ensure_kwargs.get("kind"):
                            ensure_kwargs["kind"] = harness_val
                    on_target = self._parse_on(query, data)
                    if on_target is not None:
                        ensure_kwargs["on"] = on_target
                    elif "on" in ensure_kwargs and ensure_kwargs["on"] is None:
                        ensure_kwargs.pop("on")
                    cockpit_env = self._prepare_launch_mcp_env(
                        b, harness=ensure_kwargs.get("kind"), on=on_target
                    )
                    if cockpit_env:
                        existing_env = ensure_kwargs.get("env")
                        ensure_kwargs["env"] = (
                            {**cockpit_env, **existing_env}
                            if isinstance(existing_env, dict)
                            else cockpit_env
                        )
                    result = await s.ensure_aihead(**ensure_kwargs)
                    await self._record_launch(
                        result,
                        data.get("task") or "AiHead session",
                        origin="ai",
                        on=on_target,
                        services=s,
                    )
                    return result, 200
                if path == "/api/aihead/send":
                    required("text", str)
                    if not isinstance(data.get("force", False), bool):
                        raise HTTPError(400, "force must be a boolean")
                    return await s.send_aihead_objective(**data), 200
                if path == "/api/workflows/launch":
                    wf_kwargs = dict(data)
                    on_target = self._parse_on(query, data)
                    if on_target is not None:
                        wf_kwargs["on"] = on_target
                    elif "on" in wf_kwargs and wf_kwargs["on"] is None:
                        wf_kwargs.pop("on")
                    mcp_env = self._prepare_launch_mcp_env(
                        b, harness=wf_kwargs.get("harness"), on=on_target
                    )
                    if mcp_env:
                        existing_env = wf_kwargs.get("env")
                        wf_kwargs["env"] = (
                            {**mcp_env, **existing_env}
                            if isinstance(existing_env, dict)
                            else mcp_env
                        )
                    return await s.launch_workflow(**wf_kwargs), 201
                if path == "/api/workers/launch":
                    wk_kwargs = dict(data)
                    on_target = self._parse_on(query, data)
                    if on_target is not None:
                        wk_kwargs["on"] = on_target
                    elif "on" in wk_kwargs and wk_kwargs["on"] is None:
                        wk_kwargs.pop("on")
                    cockpit_env = self._prepare_launch_mcp_env(
                        b, harness=wk_kwargs.get("harness"), on=on_target
                    )
                    if cockpit_env:
                        existing_env = wk_kwargs.get("env")
                        wk_kwargs["env"] = (
                            {**cockpit_env, **existing_env}
                            if isinstance(existing_env, dict)
                            else cockpit_env
                        )
                    result = await s.launch_worker(**wk_kwargs)
                    await self._record_launch(
                        result, wk_kwargs.get("objective"), origin="user", on=on_target, services=s
                    )
                    return result, 201
                if path == "/api/host/skills/install":
                    install_kwargs = {
                        "harnesses": data.get("harnesses"),
                        "skills": data.get("skills"),
                        "all_harnesses": bool(data.get("all_harnesses", False)),
                    }
                    on_target = self._parse_on(query, data)
                    if on_target is not None:
                        install_kwargs["on"] = on_target
                    return await s.install_skills_to_host(**install_kwargs), 200
                if path.startswith("/api/host/harnesses/jobs/"):
                    parts = path[len("/api/host/harnesses/jobs/") :].split("/")
                    if len(parts) == 2 and parts[0] and parts[1] == "cancel":
                        return await s.cancel_harness_job(parts[0]), 200
                if path.startswith("/api/host/harnesses/"):
                    parts = path[len("/api/host/harnesses/") :].split("/")
                    if len(parts) == 2 and parts[0] and parts[1] in {"install", "update"}:
                        on_target = self._parse_on(query, data)
                        if on_target is not None:
                            return await s.start_harness_op(parts[0], parts[1], on=on_target), 202
                        return await s.start_harness_op(parts[0], parts[1]), 202
                if path == "/api/proposal":
                    return s.evaluate_proposal(data), 200
                if path == "/api/route/validate":
                    return s.validate_route_plan(data), 200
                if path == "/api/settings/discover-models":
                    harness_val = data.get("harness")
                    harnesses_val = data.get("harnesses")
                    all_val = data.get("all", False)
                    include_disabled_val = data.get("include_disabled", False)
                    if harness_val is not None and not isinstance(harness_val, str):
                        raise HTTPError(400, "harness must be a string")
                    if harnesses_val is not None and (
                        not isinstance(harnesses_val, list)
                        or not all(isinstance(item, str) for item in harnesses_val)
                    ):
                        raise HTTPError(400, "harnesses must be a list of strings")
                    if not isinstance(all_val, bool):
                        raise HTTPError(400, "all must be a boolean")
                    if not isinstance(include_disabled_val, bool):
                        raise HTTPError(400, "include_disabled must be a boolean")
                    modes = (
                        int(harness_val is not None)
                        + int(harnesses_val is not None)
                        + int(bool(all_val))
                    )
                    if modes == 0:
                        raise HTTPError(
                            400, "Provide one of 'harness', 'harnesses', or 'all': true"
                        )
                    if modes > 1:
                        raise HTTPError(
                            400, "Provide only one of 'harness', 'harnesses', or 'all': true"
                        )
                    return await s.discover_settings_models(
                        harness=harness_val,
                        harnesses=harnesses_val,
                        all_harnesses=all_val,
                        include_disabled=include_disabled_val,
                    ), 200
                if path == "/api/settings/evaluate-models":
                    return await s.evaluate_settings_models(data), 200
                if path == "/api/settings/coder-scope-preview":
                    return s.preview_coder_scope(data), 200
                if path == "/api/stt/test":
                    return await s.test_stt_connection(data), 200
            if method == "PUT" and path == "/api/settings":
                return await s.save_settings(data), 200
            if method == "PATCH" and path == "/api/aihead/settings":
                return await s.update_aihead_settings(**data), 200
            if method == "POST" and path == "/api/skills":
                return await asyncio.to_thread(s.install_skill, data), 201
            if method == "POST" and path.startswith("/api/skills/") and path.endswith("/sync"):
                skill_name = path[len("/api/skills/") : -len("/sync")]
                return await asyncio.to_thread(s.sync_skill, skill_name), 200
            if method == "PATCH" and path.startswith("/api/skills/"):
                skill_name = path[len("/api/skills/") :]
                return await asyncio.to_thread(s.update_skill, skill_name, data), 200
            if method == "DELETE" and path.startswith("/api/skills/"):
                skill_name = path[len("/api/skills/") :]
                return await asyncio.to_thread(s.delete_skill, skill_name), 200
        except (TypeError, KeyError, ValueError, CoreAiHeadError, CoreDelegationError) as exc:
            raise HTTPError(400, str(exc)) from exc
        raise HTTPError(404, "Not found", "not_found")

    async def _assert_allowed_git_cwd(self, cwd: Any) -> Path:
        if not isinstance(cwd, (str, Path)) or not str(cwd).strip():
            raise HTTPError(400, "cwd must be a non-empty path", "git_error")
        try:
            candidate = Path(cwd).expanduser().resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPError(400, f"Invalid cwd: {cwd!r}", "git_error") from exc

        allowed_roots: list[Path] = []
        services = self.services
        if services is not None:
            project_root = getattr(services, "project_root", None)
            if project_root:
                try:
                    allowed_roots.append(Path(project_root).expanduser().resolve())
                except (OSError, RuntimeError, ValueError):
                    pass
            try:
                from ..config import load_effective_project_config

                cfg = await asyncio.to_thread(load_effective_project_config, services.project_root)
                projects = getattr(cfg, "projects", None)
                if projects is not None:
                    for raw in [
                        getattr(projects, "default_folder", None),
                        *(getattr(f, "path", None) for f in getattr(projects, "favorites", ()) or ()),
                    ]:
                        if not raw:
                            continue
                        try:
                            allowed_roots.append(Path(raw).expanduser().resolve())
                        except (OSError, RuntimeError, ValueError):
                            continue
            except Exception:
                pass
        bridge = self.bridge
        if bridge is not None:
            list_fn = getattr(bridge, "list_terminals", None)
            if callable(list_fn):
                try:
                    listing = await list_fn()
                    terms = listing.get("terminals", ()) if isinstance(listing, dict) else (listing or ())
                    for term in terms:
                        term_cwd = term.get("cwd") if isinstance(term, dict) else getattr(term, "cwd", None)
                        if not term_cwd:
                            continue
                        try:
                            allowed_roots.append(Path(term_cwd).expanduser().resolve())
                        except (OSError, RuntimeError, ValueError):
                            continue
                except Exception:
                    pass

        for root in allowed_roots:
            if candidate == root or candidate.is_relative_to(root):
                return candidate
        raise HTTPError(
            403,
            f"Folder is outside allowed project roots: {candidate}",
            "folder_forbidden",
        )

    async def _dispatch_crons(self, method, raw_segments, data):
        """GET/POST /api/crons, GET/PATCH/DELETE /api/crons/{id}, POST .../run."""
        try:
            segments = raw_segments[1:]
            if segments == ["api", "crons"]:
                if method == "GET":
                    return {"crons": self.crons.list(), "volatile": self.crons.volatile}, 200
                if method == "POST":
                    if not isinstance(data, dict):
                        raise CronError("Payload must be an object")
                    return self.crons.create(data), 201
            if len(segments) in {3, 4} and segments[:2] == ["api", "crons"] and segments[2]:
                cron_id, action = segments[2], (segments[3] if len(segments) == 4 else "")
                if not action:
                    if method == "GET":
                        cron = self.crons.get(cron_id)
                        if cron is None:
                            raise CronError("Cron not found", status_code=404, code="not_found")
                        return cron, 200
                    if method == "PATCH":
                        if not isinstance(data, dict):
                            raise CronError("Payload must be an object")
                        return self.crons.update(cron_id, data), 200
                    if method == "DELETE":
                        if not self.crons.delete(cron_id):
                            raise CronError("Cron not found", status_code=404, code="not_found")
                        return {"deleted": cron_id}, 200
                elif action == "run" and method == "POST":
                    cron = self.crons.get(cron_id)
                    if cron is None:
                        raise CronError("Cron not found", status_code=404, code="not_found")
                    if self.scheduler.is_live(cron_id):
                        raise CronError(
                            f"Cron {cron_id} already running ({self.scheduler.live[cron_id]})",
                            status_code=409,
                            code="conflict",
                        )
                    address = await self.scheduler.fire(cron)
                    if address is None:  # lost a race with a scheduled fire
                        raise CronError(
                            f"Cron {cron_id} already running ({self.scheduler.live.get(cron_id)})",
                            status_code=409,
                            code="conflict",
                        )
                    return {"ok": True, "session_address": address or None}, 200
        except CronError as exc:
            raise HTTPError(exc.status_code, str(exc), exc.code) from exc
        raise HTTPError(404, "Not found", "not_found")

    async def _sse(self, writer, query=None):
        b, _ = await self._resolve_target(query or {})
        headers = {
            **_SECURITY,
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        }
        writer.write(
            (
                "HTTP/1.1 200 OK\r\n"
                + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
                + "\r\n"
            ).encode()
        )
        await writer.drain()
        events = b.subscribe_events()
        iterator = events.__aiter__()
        pending = asyncio.create_task(anext(iterator))
        try:
            while True:
                done, _ = await asyncio.wait({pending}, timeout=15)
                if not done:
                    writer.write(b": ping\n\n")
                else:
                    try:
                        event = pending.result()
                    except StopAsyncIteration:
                        return
                    kind = event.get("type", "core")
                    if kind not in {"snapshot", "resync"}:
                        kind = "core"
                    writer.write(f"event: {kind}\ndata: {json.dumps(event)}\n\n".encode())
                    pending = asyncio.create_task(anext(iterator))
                await writer.drain()
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await events.aclose()

    async def _websocket(self, reader, writer, path, query, headers, *, raw_path=None):
        raw_segments = [
            unquote(seg) for seg in (raw_path if raw_path is not None else path).split("/")
        ]
        is_events = raw_segments == ["", "ws", "events"]
        is_terminal = (
            len(raw_segments) == 4
            and raw_segments[0] == ""
            and raw_segments[1:3] == ["ws", "terminals"]
            and bool(raw_segments[3])
        )
        if not is_events and not is_terminal:
            raise HTTPError(404, "Not found", "not_found")
        b, _ = await self._resolve_target(query)
        addr = None
        cols, rows = 120, 36
        if is_terminal:
            addr = raw_segments[3]
            try:
                cols = int(query.get("cols", ["120"])[0])
                rows = int(query.get("rows", ["36"])[0])
            except ValueError:
                raise HTTPError(400, "Invalid terminal dimensions") from None
            if not 20 <= cols <= 500 or not 5 <= rows <= 200:
                raise HTTPError(400, "Invalid terminal dimensions")
            await b.get_terminal(addr)
        try:
            key = headers["sec-websocket-key"]
            if (
                len(base64.b64decode(key, validate=True)) != 16
                or headers.get("sec-websocket-version") != "13"
                or headers.get("upgrade", "").lower() != "websocket"
                or "upgrade"
                not in {v.strip() for v in headers.get("connection", "").lower().split(",")}
            ):
                raise ValueError()
        except (KeyError, ValueError):
            raise HTTPError(400, "Invalid WebSocket upgrade") from None
        accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        ).decode()
        writer.write(
            (
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                "Connection: Upgrade\r\nSec-WebSocket-Accept: "
                + accept
                + "\r\n"
                + "".join(f"{k}: {v}\r\n" for k, v in _SECURITY.items())
                + "\r\n"
            ).encode()
        )
        await writer.drain()
        lock = asyncio.Lock()

        async def send(payload, opcode=1):
            if not isinstance(payload, bytes):
                payload = json.dumps(payload).encode()
            n = len(payload)
            head = bytes([0x80 | opcode]) + (
                bytes([n])
                if n < 126
                else b"\x7e" + struct.pack("!H", n)
                if n < 65536
                else b"\x7f" + struct.pack("!Q", n)
            )
            async with lock:
                writer.write(head + payload)
                await writer.drain()

        pty = None
        background = None
        heartbeat = None
        try:

            async def ping_loop():
                try:
                    while True:
                        await asyncio.sleep(25)
                        await send(b"ping", 9)
                except ConnectionError:
                    pass

            heartbeat = asyncio.create_task(ping_loop())
            if is_events:

                async def forward():
                    async for event in b.subscribe_events():
                        await send(
                            event
                            if event.get("type") in {"snapshot", "resync"}
                            else {"type": "event", "event": event}
                        )

                background = asyncio.create_task(forward())
            else:
                try:
                    pty = await b.open_pty_attach(addr, cols=cols, rows=rows)
                except Exception as exc:
                    if exc.__class__.__name__ != "PtyAttachUnavailableError":
                        raise
                await send({"type": "mode", "mode": "pty" if pty else "snapshot"})

                async def forward_pty():
                    async for chunk in pty.read_chunks():
                        await send({"type": "output", "data": base64.b64encode(chunk).decode()})
                    await send({"type": "closed", "reason": "PTY closed"})

                async def snapshot(lines=200):
                    result = await b.read_terminal(addr, lines=lines)
                    await send({"type": "snapshot", **result})

                if pty:
                    background = asyncio.create_task(forward_pty())
                else:
                    await snapshot()
            while True:
                first, second = await reader.readexactly(2)
                opcode, masked, n = first & 15, second & 128, second & 127
                if not first & 128 or first & 0x70 or not masked or opcode not in {1, 2, 8, 9, 10}:
                    await send(struct.pack("!H", 1002), 8)
                    break
                if n == 126:
                    n = struct.unpack("!H", await reader.readexactly(2))[0]
                elif n == 127:
                    n = struct.unpack("!Q", await reader.readexactly(8))[0]
                if n > _LIMIT:
                    await send(struct.pack("!H", 1009), 8)
                    break
                if opcode >= 8 and n > 125:
                    await send(struct.pack("!H", 1002), 8)
                    break
                mask = await reader.readexactly(4)
                payload = bytes(v ^ mask[i % 4] for i, v in enumerate(await reader.readexactly(n)))
                if opcode == 8:
                    await send(payload, 8)
                    break
                if opcode == 9:
                    await send(payload, 10)
                elif opcode in {1, 2} and not is_events:
                    data = json.loads(payload)
                    kind = data.get("type")
                    if kind == "input" and pty:
                        pty.write(data["data"].encode())
                    elif kind == "input":
                        await b.send_terminal(addr, data["data"])
                    elif kind == "resize" and pty:
                        pty.resize(int(data["cols"]), int(data["rows"]))
                    elif kind == "keys":
                        await b.send_keys(addr, data["keys"])
                    elif kind == "refresh":
                        await snapshot(int(data.get("lines", 200)))
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            raise
        except Exception:
            # After the upgrade, errors must be WebSocket frames, not HTTP responses.
            try:
                await send({"type": "closed", "reason": "WebSocket operation failed"})
                await send(struct.pack("!H", 1011), 8)
            except ConnectionError:
                pass
        finally:
            tasks = [task for task in (heartbeat, background) if task]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if pty:
                await pty.aclose()
