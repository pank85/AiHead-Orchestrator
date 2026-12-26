"""Strict allowlisted host harness install/update recipes and async job runner."""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from herdr_master.core.catalog import HarnessKind, get_harness

from .core_bridge import CockpitError

VALID_HARNESS_ACTIONS = frozenset({"install", "update"})
DEFAULT_JOB_TIMEOUT_SECONDS = 300.0
MAX_JOB_TIMEOUT_SECONDS = 600.0
MAX_CONCURRENT_JOBS = 2
MAX_RETAINED_JOBS = 50
DEFAULT_POLL_INTERVAL_SECONDS = 0.5
LOG_TAIL_LINES = 120
MAX_LOG_CHARS = 16_000

# Prepend standard user-level install locations so host probes and self-updaters
# find freshly installed binaries without mutating system files.
HOST_PATH_PREFIX = (
    'export PATH="$HOME/.local/bin:$HOME/.opencode/bin:'
    '$HOME/.pi/agent/bin:$HOME/.npm-global/bin:$HOME/.cargo/bin:$PATH"; '
    'export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"; '
    'if [ -s "$NVM_DIR/nvm.sh" ]; then '
    '. "$NVM_DIR/nvm.sh" --no-use; '
    'nvm use --silent default >/dev/null 2>&1 || true; fi'
)

# Refresh Machine and User PATH in PowerShell so freshly installed Windows tools
# (e.g. Claude Code native installer, npm globals) resolve in the same session.
WINDOWS_PATH_PREFIX = (
    "$env:Path = (@("
    "[System.Environment]::GetEnvironmentVariable('Path','Machine'), "
    "[System.Environment]::GetEnvironmentVariable('Path','User'), "
    "(Join-Path $env:USERPROFILE '.local\\bin')"
    ") | Where-Object { $_ }) -join ';'"
)

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_KNOWN_HARNESSES = frozenset(kind.value for kind in HarnessKind)


def normalize_os_family(os_name: str | None) -> str:
    """Normalize an OS name or family into ``'unix'`` or ``'windows'``."""
    if not os_name:
        return "unix"
    cleaned = str(os_name).strip().lower()
    if cleaned in {"unix", "linux", "darwin", "macos", "posix"}:
        return "unix"
    if cleaned in {"windows", "win32", "nt"}:
        return "windows"
    raise CockpitError(
        f"Unsupported OS family '{os_name}'. Expected 'unix' or 'windows'.",
        status_code=400,
        code="invalid_os",
    )


def _shell_recipe(command: str) -> tuple[str, ...]:
    """Wrap a compile-time constant host command in a login shell with standard PATH."""
    return ("sh", "-lc", f"{HOST_PATH_PREFIX}; {command}")


def _powershell_recipe(command: str) -> tuple[str, ...]:
    """Wrap a compile-time constant host command in PowerShell with refreshed PATH."""
    return (
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        f"{WINDOWS_PATH_PREFIX}; {command}",
    )


def sanitize_version_line(raw: str) -> str:
    """Strip ANSI escapes and control characters from a detected version string."""
    cleaned = _ANSI_RE.sub("", raw or "")
    cleaned = "".join(ch for ch in cleaned if ch >= " " or ch == "\t").strip()
    if len(cleaned) > 160:
        cleaned = cleaned[:157] + "..."
    return cleaned


@dataclass(frozen=True)
class HarnessRecipe:
    """Server-side allowlisted install and update commands for one catalog harness."""

    kind: str
    label: str
    install_argv: tuple[str, ...] | None
    install_display: str | None
    install_prerequisites: tuple[str, ...]
    update_argv: tuple[str, ...] | None
    update_display: str | None
    update_prerequisites: tuple[str, ...]
    manual_url: str | None = None
    notes: str = ""

    def to_metadata(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "label": self.label,
            "can_install": self.install_argv is not None,
            "can_update": self.update_argv is not None,
            "manual_only_install": self.install_argv is None,
            "install_command": self.install_display,
            "update_command": self.update_display,
            "install_prerequisites": list(self.install_prerequisites),
            "update_prerequisites": list(self.update_prerequisites),
            "manual_url": self.manual_url,
            "notes": self.notes,
        }


_HERMES_INSTALL_CMD = (
    "curl -fsSL https://raw.githubusercontent.com/"
    "NousResearch/hermes-agent/main/scripts/install.sh | bash"
)


def _build_unix_recipes() -> dict[str, HarnessRecipe]:
    entries = (
        HarnessRecipe(
            kind="agy",
            label=get_harness("agy").label,
            install_argv=None,
            install_display=None,
            install_prerequisites=(),
            update_argv=_shell_recipe("agy update"),
            update_display="agy update",
            update_prerequisites=(),
            manual_url="https://antigravity.google",
            notes="Manual install required; self-updates via agy update.",
        ),
        HarnessRecipe(
            kind="pi",
            label=get_harness("pi").label,
            install_argv=_shell_recipe("npm install -g @mariozechner/pi-coding-agent@latest"),
            install_display="npm install -g @mariozechner/pi-coding-agent@latest",
            install_prerequisites=("npm",),
            update_argv=_shell_recipe("pi update self"),
            update_display="pi update self",
            update_prerequisites=(),
            manual_url="https://github.com/badlogic/pi-mono",
            notes="Installs via npm; self-updates via pi update self.",
        ),
        HarnessRecipe(
            kind="claude",
            label=get_harness("claude").label,
            install_argv=_shell_recipe("curl -fsSL https://claude.ai/install.sh | bash"),
            install_display="curl -fsSL https://claude.ai/install.sh | bash",
            install_prerequisites=("curl",),
            update_argv=_shell_recipe("claude update"),
            update_display="claude update",
            update_prerequisites=(),
            manual_url="https://docs.anthropic.com/en/docs/claude-code",
            notes="Native installer; self-updates via claude update.",
        ),
        HarnessRecipe(
            kind="opencode",
            label=get_harness("opencode").label,
            install_argv=_shell_recipe("curl -fsSL https://opencode.ai/install | bash"),
            install_display="curl -fsSL https://opencode.ai/install | bash",
            install_prerequisites=("curl",),
            update_argv=_shell_recipe("opencode upgrade"),
            update_display="opencode upgrade",
            update_prerequisites=(),
            manual_url="https://opencode.ai",
            notes="Official installer; updates via opencode upgrade.",
        ),
        HarnessRecipe(
            kind="codex",
            label=get_harness("codex").label,
            install_argv=_shell_recipe("npm install -g @openai/codex@latest"),
            install_display="npm install -g @openai/codex@latest",
            install_prerequisites=("npm",),
            update_argv=_shell_recipe("npm install -g @openai/codex@latest"),
            update_display="npm install -g @openai/codex@latest",
            update_prerequisites=("npm",),
            manual_url="https://github.com/openai/codex",
            notes="Managed via npm global package.",
        ),
        HarnessRecipe(
            kind="gemini",
            label=get_harness("gemini").label,
            install_argv=_shell_recipe("npm install -g @google/gemini-cli@latest"),
            install_display="npm install -g @google/gemini-cli@latest",
            install_prerequisites=("npm",),
            update_argv=_shell_recipe("npm install -g @google/gemini-cli@latest"),
            update_display="npm install -g @google/gemini-cli@latest",
            update_prerequisites=("npm",),
            manual_url="https://github.com/google-gemini/gemini-cli",
            notes="Managed via npm global package.",
        ),
        HarnessRecipe(
            kind="hermes",
            label=get_harness("hermes").label,
            install_argv=_shell_recipe(_HERMES_INSTALL_CMD),
            install_display=_HERMES_INSTALL_CMD,
            install_prerequisites=("curl", "git"),
            update_argv=_shell_recipe("hermes update"),
            update_display="hermes update",
            update_prerequisites=(),
            manual_url="https://github.com/NousResearch/hermes-agent",
            notes="Official installer; updates via hermes update.",
        ),
        HarnessRecipe(
            kind="kilo",
            label=get_harness("kilo").label,
            install_argv=_shell_recipe("npm install -g @kilocode/cli@latest"),
            install_display="npm install -g @kilocode/cli@latest",
            install_prerequisites=("npm",),
            update_argv=_shell_recipe("npm install -g @kilocode/cli@latest"),
            update_display="npm install -g @kilocode/cli@latest",
            update_prerequisites=("npm",),
            manual_url="https://kilo.ai",
            notes="Managed via npm global package.",
        ),
    )
    return {entry.kind: entry for entry in entries}


def _build_windows_recipes() -> dict[str, HarnessRecipe]:
    entries = (
        HarnessRecipe(
            kind="agy",
            label=get_harness("agy").label,
            install_argv=None,
            install_display=None,
            install_prerequisites=(),
            update_argv=_powershell_recipe("agy update"),
            update_display="agy update",
            update_prerequisites=(),
            manual_url="https://antigravity.google",
            notes="Manual install required; self-updates via agy update.",
        ),
        HarnessRecipe(
            kind="pi",
            label=get_harness("pi").label,
            install_argv=_powershell_recipe("npm install -g @mariozechner/pi-coding-agent@latest"),
            install_display="npm install -g @mariozechner/pi-coding-agent@latest",
            install_prerequisites=("npm",),
            update_argv=_powershell_recipe("pi update self"),
            update_display="pi update self",
            update_prerequisites=(),
            manual_url="https://github.com/badlogic/pi-mono",
            notes="Installs via npm; self-updates via pi update self.",
        ),
        HarnessRecipe(
            kind="claude",
            label=get_harness("claude").label,
            install_argv=_powershell_recipe("irm https://claude.ai/install.ps1 | iex"),
            install_display="irm https://claude.ai/install.ps1 | iex",
            install_prerequisites=(),
            update_argv=_powershell_recipe("claude update"),
            update_display="claude update",
            update_prerequisites=(),
            manual_url="https://docs.anthropic.com/en/docs/claude-code",
            notes="Native PowerShell installer; self-updates via claude update.",
        ),
        HarnessRecipe(
            kind="opencode",
            label=get_harness("opencode").label,
            install_argv=_powershell_recipe("npm install -g opencode-ai@latest"),
            install_display="npm install -g opencode-ai@latest",
            install_prerequisites=("npm",),
            update_argv=_powershell_recipe("opencode upgrade"),
            update_display="opencode upgrade",
            update_prerequisites=(),
            manual_url="https://opencode.ai",
            notes="Installs via npm on Windows; updates via opencode upgrade.",
        ),
        HarnessRecipe(
            kind="codex",
            label=get_harness("codex").label,
            install_argv=_powershell_recipe("npm install -g @openai/codex@latest"),
            install_display="npm install -g @openai/codex@latest",
            install_prerequisites=("npm",),
            update_argv=_powershell_recipe("npm install -g @openai/codex@latest"),
            update_display="npm install -g @openai/codex@latest",
            update_prerequisites=("npm",),
            manual_url="https://github.com/openai/codex",
            notes="Managed via npm global package.",
        ),
        HarnessRecipe(
            kind="gemini",
            label=get_harness("gemini").label,
            install_argv=_powershell_recipe("npm install -g @google/gemini-cli@latest"),
            install_display="npm install -g @google/gemini-cli@latest",
            install_prerequisites=("npm",),
            update_argv=_powershell_recipe("npm install -g @google/gemini-cli@latest"),
            update_display="npm install -g @google/gemini-cli@latest",
            update_prerequisites=("npm",),
            manual_url="https://github.com/google-gemini/gemini-cli",
            notes="Managed via npm global package.",
        ),
        HarnessRecipe(
            kind="hermes",
            label=get_harness("hermes").label,
            install_argv=None,
            install_display=None,
            install_prerequisites=(),
            update_argv=None,
            update_display=None,
            update_prerequisites=(),
            manual_url="https://github.com/NousResearch/hermes-agent",
            notes="Manual install required on Windows (WSL2 recommended).",
        ),
        HarnessRecipe(
            kind="kilo",
            label=get_harness("kilo").label,
            install_argv=_powershell_recipe("npm install -g @kilocode/cli@latest"),
            install_display="npm install -g @kilocode/cli@latest",
            install_prerequisites=("npm",),
            update_argv=_powershell_recipe("npm install -g @kilocode/cli@latest"),
            update_display="npm install -g @kilocode/cli@latest",
            update_prerequisites=("npm",),
            manual_url="https://kilo.ai",
            notes="Managed via npm global package.",
        ),
    )
    return {entry.kind: entry for entry in entries}


_RECIPES_BY_OS: dict[str, dict[str, HarnessRecipe]] = {
    "unix": _build_unix_recipes(),
    "windows": _build_windows_recipes(),
}
_RECIPES: dict[str, HarnessRecipe] = _RECIPES_BY_OS["unix"]


def list_harness_recipes(*, os_family: str = "unix") -> list[HarnessRecipe]:
    """Return all allowlisted harness recipes for an OS family in canonical order."""
    family = normalize_os_family(os_family)
    table = _RECIPES_BY_OS[family]
    return [table[kind.value] for kind in HarnessKind]


def get_harness_recipe(kind: str, *, os_family: str = "unix") -> HarnessRecipe:
    """Validate and return the allowlisted recipe for a harness kind and OS family."""
    family = normalize_os_family(os_family)
    if not isinstance(kind, str) or kind not in _KNOWN_HARNESSES:
        valid = ", ".join(member.value for member in HarnessKind)
        raise CockpitError(
            f"Unknown harness '{kind}'. Expected one of: {valid}.",
            status_code=400,
            code="unknown_harness",
        )
    return _RECIPES_BY_OS[family][kind]


def resolve_harness_command(
    kind: str, action: str, *, os_family: str = "unix"
) -> tuple[HarnessRecipe, tuple[str, ...], str, tuple[str, ...]]:
    """Resolve a strict allowlisted (recipe, argv, display_command, prerequisites) tuple."""
    recipe = get_harness_recipe(kind, os_family=os_family)
    if not isinstance(action, str) or action not in VALID_HARNESS_ACTIONS:
        raise CockpitError(
            f"Unsupported harness action '{action}'. Expected 'install' or 'update'.",
            status_code=400,
            code="invalid_action",
        )
    if action == "install":
        argv = recipe.install_argv
        display = recipe.install_display
        prereqs = recipe.install_prerequisites
    else:
        argv = recipe.update_argv
        display = recipe.update_display
        prereqs = recipe.update_prerequisites
    if argv is None or display is None:
        raise CockpitError(
            f"Harness '{recipe.kind}' does not support automated {action}; manual setup required.",
            status_code=501,
            code="manual_only",
        )
    return recipe, argv, display, prereqs


def _extract_terminal_address(created: Any) -> str:
    if not isinstance(created, dict):
        return ""
    nested = created.get("terminal")
    nested_addr = nested.get("address") if isinstance(nested, dict) else ""
    return str(
        created.get("address") or created.get("addr") or created.get("id") or nested_addr or ""
    ).strip()


def _trim_log(text: str) -> str:
    if len(text) <= MAX_LOG_CHARS:
        return text
    return text[-MAX_LOG_CHARS:]


@dataclass
class HarnessJob:
    """Tracked async install/update execution running inside a host Core terminal."""

    job_id: str
    harness: str
    action: str
    command_display: str
    terminal_address: str
    status: str
    started_ms: int
    finished_ms: int | None = None
    exit_code: int | None = None
    error: str | None = None
    log_tail: str = ""
    machine: str | None = None

    def to_dict(self, *, include_log: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "job_id": self.job_id,
            "harness": self.harness,
            "action": self.action,
            "command": self.command_display,
            "terminal_address": self.terminal_address,
            "status": self.status,
            "started_ms": self.started_ms,
            "finished_ms": self.finished_ms,
            "exit_code": self.exit_code,
            "error": self.error,
        }
        if self.machine is not None:
            payload["machine"] = self.machine
        if include_log:
            payload["log_tail"] = self.log_tail
        return payload


class HarnessJobManager:
    """Manages allowlisted host harness install/update jobs via Core terminals."""

    def __init__(
        self,
        *,
        bridge: Any,
        on_complete: Callable[[HarnessJob], None] | None = None,
        timeout_seconds: float = DEFAULT_JOB_TIMEOUT_SECONDS,
        max_concurrent: int = MAX_CONCURRENT_JOBS,
        poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    ) -> None:
        self.bridge = bridge
        self._on_complete = on_complete
        self.timeout_seconds = max(
            1.0, min(float(timeout_seconds), MAX_JOB_TIMEOUT_SECONDS)
        )
        self.max_concurrent = max(1, int(max_concurrent))
        self.poll_interval = max(0.01, float(poll_interval))
        self._lock = asyncio.Lock()
        self._active_by_harness: dict[str, str] = {}
        self._jobs: dict[str, HarnessJob] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    @staticmethod
    def _now_ms() -> int:
        return int(time.time() * 1000)

    def _require_bridge(self) -> None:
        required = ("run_terminal", "get_terminal", "read_terminal", "kill_terminal")
        if not all(hasattr(self.bridge, method) for method in required):
            raise CockpitError(
                "Host harness operations are unavailable on this bridge",
                status_code=501,
                code="harness_ops_unavailable",
            )

    def _prune_jobs(self) -> None:
        if len(self._jobs) <= MAX_RETAINED_JOBS:
            return
        finished_ids = [
            jid for jid, job in self._jobs.items() if job.status != "running"
        ]
        for jid in finished_ids[: max(0, len(self._jobs) - MAX_RETAINED_JOBS)]:
            self._jobs.pop(jid, None)

    def _notify_complete(self, job: HarnessJob) -> None:
        if self._on_complete is None:
            return
        try:
            self._on_complete(job)
        except Exception:
            pass

    @staticmethod
    def _lock_key(harness: str, on: str | None = None) -> str:
        return f"{on}:{harness}" if on else harness

    async def start_operation(
        self,
        harness: str,
        action: str,
        *,
        host_tools: Mapping[str, bool] | None = None,
        os_family: str = "unix",
        on: str | None = None,
    ) -> dict[str, Any]:
        """Validate, lock, and launch an allowlisted install/update terminal on the host."""
        recipe, argv, display, prereqs = resolve_harness_command(
            harness, action, os_family=os_family
        )
        if host_tools:
            missing = [tool for tool in prereqs if host_tools.get(tool) is False]
            if missing:
                raise CockpitError(
                    f"Cannot {action} '{recipe.kind}': missing host tool(s): {', '.join(missing)}.",
                    status_code=400,
                    code="missing_prerequisite",
                )
        self._require_bridge()

        job_id = uuid.uuid4().hex[:12]
        lock_key = self._lock_key(recipe.kind, on)
        async with self._lock:
            if lock_key in self._active_by_harness:
                active_id = self._active_by_harness[lock_key]
                raise CockpitError(
                    f"An operation ({active_id}) is already running for harness '{recipe.kind}'.",
                    status_code=409,
                    code="harness_op_in_progress",
                )
            if len(self._active_by_harness) >= self.max_concurrent:
                raise CockpitError(
                    f"Too many concurrent harness operations (limit {self.max_concurrent}).",
                    status_code=409,
                    code="too_many_harness_ops",
                )
            self._active_by_harness[lock_key] = job_id

        try:
            run_kwargs: dict[str, Any] = {
                "argv": list(argv),
                "no_parent": True,
                "keep": True,
                "labels": {
                    "aihead.role": "harness-ops",
                    "aihead.harness": recipe.kind,
                    "aihead.harness_op": action,
                    "aihead.job_id": job_id,
                    "aihead.name": f"{action}-{recipe.kind}",
                },
            }
            if on is not None:
                run_kwargs["on"] = on
            created = await self.bridge.run_terminal(**run_kwargs)
            address = _extract_terminal_address(created)
            if not address:
                raise CockpitError(
                    "Core did not return a terminal address for harness operation",
                    status_code=502,
                    code="core_rpc_error",
                )
        except Exception:
            async with self._lock:
                if self._active_by_harness.get(lock_key) == job_id:
                    self._active_by_harness.pop(lock_key, None)
            raise

        job = HarnessJob(
            job_id=job_id,
            harness=recipe.kind,
            action=action,
            command_display=display,
            terminal_address=address,
            status="running",
            started_ms=self._now_ms(),
            machine=on,
        )
        async with self._lock:
            self._jobs[job_id] = job
            self._prune_jobs()
            self._tasks[job_id] = asyncio.create_task(self._watch_job(job))
        return job.to_dict()

    async def _read_tail(self, address: str) -> str | None:
        try:
            result = await self.bridge.read_terminal(address, lines=LOG_TAIL_LINES)
        except Exception:
            return None
        if isinstance(result, dict):
            return _trim_log(str(result.get("text") or ""))
        return None

    async def _watch_job(self, job: HarnessJob) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout_seconds
        terminal_lost_error: str | None = None
        finished = False
        cancelled = False
        exit_code: int | None = None

        try:
            while loop.time() < deadline:
                if job.status != "running":
                    return
                try:
                    info = await self.bridge.get_terminal(job.terminal_address)
                except CockpitError as exc:
                    if exc.status_code == 404:
                        terminal_lost_error = "Operation terminal disappeared before completion"
                        break
                    await asyncio.sleep(self.poll_interval)
                    continue
                except Exception:
                    await asyncio.sleep(self.poll_interval)
                    continue

                term = (
                    info.get("terminal")
                    if isinstance(info, dict) and isinstance(info.get("terminal"), dict)
                    else (info if isinstance(info, dict) else {})
                )
                tail = await self._read_tail(job.terminal_address)
                if tail is not None:
                    job.log_tail = tail

                if term.get("state") == "finished" or term.get("exit_code") is not None:
                    exit_code = term.get("exit_code")
                    finished = True
                    break

                await asyncio.sleep(self.poll_interval)

            if job.status != "running":
                return

            if not finished and terminal_lost_error is None:
                try:
                    await self.bridge.kill_terminal(job.terminal_address)
                except Exception:
                    pass
                final_tail = await self._read_tail(job.terminal_address)
                async with self._lock:
                    if job.status == "running":
                        if final_tail is not None:
                            job.log_tail = final_tail
                        job.status = "timed_out"
                        job.error = f"Operation timed out after {int(self.timeout_seconds)}s"
                        job.finished_ms = self._now_ms()
            elif terminal_lost_error is not None:
                async with self._lock:
                    if job.status == "running":
                        job.status = "failed"
                        job.error = terminal_lost_error
                        job.finished_ms = self._now_ms()
            else:
                final_tail = await self._read_tail(job.terminal_address)
                async with self._lock:
                    if job.status == "running":
                        if final_tail is not None:
                            job.log_tail = final_tail
                        job.exit_code = exit_code
                        if exit_code == 0:
                            job.status = "succeeded"
                        else:
                            job.status = "failed"
                            job.error = (
                                f"Command exited with status {exit_code}"
                                if exit_code is not None
                                else "Command finished without an exit code"
                            )
                        job.finished_ms = self._now_ms()
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            lock_key = self._lock_key(job.harness, job.machine)
            async with self._lock:
                if self._active_by_harness.get(lock_key) == job.job_id:
                    self._active_by_harness.pop(lock_key, None)
                self._tasks.pop(job.job_id, None)
            if not cancelled:
                self._notify_complete(job)

    async def get_job(self, job_id: str, *, refresh_log: bool = True) -> dict[str, Any]:
        job = self._jobs.get(job_id)
        if job is None:
            raise CockpitError(
                f"Harness job '{job_id}' not found", status_code=404, code="not_found"
            )
        if refresh_log and job.terminal_address and hasattr(self.bridge, "read_terminal"):
            tail = await self._read_tail(job.terminal_address)
            if tail is not None:
                job.log_tail = tail
        return job.to_dict()

    def list_jobs(self) -> list[dict[str, Any]]:
        jobs = sorted(self._jobs.values(), key=lambda j: j.started_ms, reverse=True)
        return [job.to_dict(include_log=False) for job in jobs]

    def active_job_for(self, harness: str, *, on: str | None = None) -> dict[str, Any] | None:
        job_id = self._active_by_harness.get(self._lock_key(harness, on))
        if not job_id:
            return None
        job = self._jobs.get(job_id)
        return job.to_dict() if job is not None else None

    def latest_job_for(self, harness: str, *, on: str | None = None) -> dict[str, Any] | None:
        candidates = [
            job
            for job in self._jobs.values()
            if job.harness == harness and job.machine == on
        ]
        if not candidates:
            return None
        latest = max(candidates, key=lambda j: j.started_ms)
        return latest.to_dict()

    async def cancel_job(self, job_id: str) -> dict[str, Any]:
        job = self._jobs.get(job_id)
        if job is None:
            raise CockpitError(
                f"Harness job '{job_id}' not found", status_code=404, code="not_found"
            )
        if job.status != "running":
            return job.to_dict()
        self._require_bridge()
        try:
            await self.bridge.kill_terminal(job.terminal_address)
        except CockpitError as exc:
            if exc.status_code != 404:
                raise
        final_tail = await self._read_tail(job.terminal_address)
        task: asyncio.Task[None] | None = None
        lock_key = self._lock_key(job.harness, job.machine)
        async with self._lock:
            if job.status == "running":
                if final_tail is not None:
                    job.log_tail = final_tail
                job.status = "cancelled"
                job.error = "Cancelled by operator"
                job.finished_ms = self._now_ms()
            if self._active_by_harness.get(lock_key) == job.job_id:
                self._active_by_harness.pop(lock_key, None)
            task = self._tasks.pop(job.job_id, None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._notify_complete(job)
        return job.to_dict()

    async def aclose(self) -> None:
        async with self._lock:
            tasks = list(self._tasks.values())
            self._tasks.clear()
            self._active_by_harness.clear()
            running_jobs = [job for job in self._jobs.values() if job.status == "running"]
            now_ms = self._now_ms()
            for job in running_jobs:
                job.status = "cancelled"
                job.error = "Cancelled during server shutdown"
                job.finished_ms = now_ms
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if hasattr(self.bridge, "kill_terminal"):
            for job in running_jobs:
                if not job.terminal_address:
                    continue
                try:
                    await self.bridge.kill_terminal(job.terminal_address)
                except Exception:
                    pass
