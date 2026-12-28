"""Durable, private receipts for a Core Ergo run."""

from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import re
import secrets
import stat
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from herdr_master.pipeline.ergo_core_transport import CoreTransportError

LIFECYCLE_SCHEMA = 1


def _cleanup_pending(row) -> bool:
    cleanup = row.get("cleanup") if isinstance(row, Mapping) else getattr(row, "cleanup", None)
    return (
        isinstance(cleanup, Mapping)
        and cleanup.get("reserved_at") is not None
        and cleanup.get("result") in (None, "pending", "ambiguous")
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _row_schema(row) -> int:
    value = row.get("schema_version", 0) if isinstance(row, Mapping) else getattr(row, "schema_version", 0)
    return 0 if value is None else value


def _row_is_known(row) -> bool:
    schema = _row_schema(row)
    return schema in (0, 1)


def _attempt_from_row(row) -> CoreAttempt:
    known = {f.name for f in dataclasses.fields(CoreAttempt) if f.name != "extra"}
    values = {key: value for key, value in row.items() if key in known}
    if values.get("schema_version") is None:
        values["schema_version"] = 0
    extra = {key: value for key, value in row.items() if key not in known}
    return CoreAttempt(**values, extra=extra)


@dataclass(frozen=True)
class CoreRunBinding:
    run_id: str
    endpoint: dict
    parent: str
    parent_generation: str
    worktree: str
    branch: str
    rpc: dict | None = None
    squad: dict | None = None
    phase_recipes: dict | None = None
    project: str | None = None
    brief_paths: dict | None = None
    report_paths: dict | None = None

    def __post_init__(self):
        if not re.fullmatch(r"[0-9a-f]{32}", self.run_id):
            raise ValueError("invalid run ID")
        if not all(
            (self.parent, self.parent_generation, self.worktree, self.branch, self.endpoint)
        ):
            raise ValueError("incomplete run binding")


@dataclass(frozen=True)
class CoreAttempt:
    role: str
    task_id: str
    attempt: int
    launch_token: str
    approved_digest: str | None = None
    address: str | None = None
    generation: str | None = None
    state: str = "reserved"
    report_digest: str | None = None
    alert_status: str | None = None
    schema_version: int = 0
    correlation_nonce: str | None = None
    receipt: dict | None = None
    outcome: str | None = None
    disposition: dict | None = None
    cleanup: dict | None = None
    extra: dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def name(self):
        return f"ergo-{self.role}-{self.task_id}-{self.attempt}"


class CoreRunState:
    def __init__(self, directory: Path, binding: CoreRunBinding):
        self.directory = Path(directory)
        self.binding = binding
        self._validate_directory()

    def _open_directory(self):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open("/", flags)
        try:
            for component in self.directory.absolute().parts[1:]:
                parent = os.fstat(fd)
                if parent.st_mode & 0o022 and not (
                    parent.st_mode & stat.S_ISVTX or parent.st_uid == os.getuid()
                ):
                    raise ValueError("untrusted writable parent directory")
                try:
                    next_fd = os.open(component, flags, dir_fd=fd)
                except OSError as exc:
                    raise ValueError("invalid run directory or symlink") from exc
                os.close(fd)
                fd = next_fd
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("run directory must be private and owned")
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _validate_directory(self):
        fd = self._open_directory()
        os.close(fd)

    @contextmanager
    def _locked(self):
        directory = self._open_directory()
        try:
            lock = os.open(
                "core-run.lock",
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
                dir_fd=directory,
            )
            try:
                info = os.fstat(lock)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                ):
                    raise ValueError("run lock must be private and owned")
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    yield directory
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
            finally:
                os.close(lock)
        finally:
            os.close(directory)

    def _read(self, directory):
        fd = os.open("core-run.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("run receipt must be private and owned")
            content = file.read(1024 * 1024 + 1)
            if len(content) > 1024 * 1024:
                raise ValueError("run receipt too large")
        data = json.loads(content)
        if data.get("version") != 1:
            raise ValueError("run binding mismatch")
        if self.binding is not None:
            try:
                stored = CoreRunBinding(**data["binding"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("run binding mismatch") from exc
            if stored != self.binding:
                raise ValueError("run binding mismatch")
        return data

    def _write(self, directory, data):
        name = ".core-run-" + secrets.token_hex(16)
        fd = os.open(
            name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(data, file, sort_keys=True)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(name, "core-run.json", src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            try:
                os.unlink(name, dir_fd=directory)
            except FileNotFoundError:
                pass

    @classmethod
    def create(cls, directory, binding, lifecycle=None):
        state = cls(directory, binding)
        if lifecycle is None:
            lifecycle = {"schema": 0}
        schema = lifecycle.get("schema", 0) if isinstance(lifecycle, Mapping) else lifecycle
        if schema not in (0, 1):
            raise ValueError("lifecycle schema must be 0 or 1")
        with state._locked() as directory:
            try:
                os.stat("core-run.json", dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError("run already exists")
            state._write(
                directory,
                {
                    "version": 1,
                    "binding": dataclasses.asdict(binding),
                    "lifecycle": {"schema": schema},
                    "attempts": [],
                },
            )
        return state

    @classmethod
    def open(cls, directory, binding):
        state = cls(directory, binding)
        with state._locked() as directory:
            state._read(directory)
        return state

    @classmethod
    def load(cls, directory, *, run_id, parent):
        state = cls(directory, None)
        with state._locked() as fd:
            data = state._read(fd)
            try:
                binding = CoreRunBinding(**data["binding"])
            except (KeyError, TypeError) as exc:
                raise ValueError("invalid run binding") from exc
            if binding.run_id != run_id or binding.parent != parent:
                raise ValueError("run binding mismatch")
            state.binding = binding
        return state

    @classmethod
    def load_for_coordinator(cls, directory):
        state = cls(directory, None)
        with state._locked() as fd:
            data = state._read(fd)
            try:
                state.binding = CoreRunBinding(**data["binding"])
            except (KeyError, TypeError) as exc:
                raise ValueError("invalid run binding") from exc
            state.verify_coordinator()
        return state

    def verify_coordinator(self):
        if os.environ.get("HC_TERMINAL_ID") != self.binding.parent:
            raise ValueError("coordinator terminal does not match run binding")

    def attempts(self):
        with self._locked() as directory:
            rows = self._read(directory)["attempts"]
            return [_attempt_from_row(row) for row in rows if _row_is_known(row)]

    def unknown_attempts(self):
        with self._locked() as directory:
            rows = self._read(directory)["attempts"]
            return [row for row in rows if not _row_is_known(row)]

    def reserve(self, role, task_id, attempt, approved_digest=None):
        if (
            not role
            or not task_id
            or isinstance(attempt, bool)
            or not isinstance(attempt, int)
            or attempt < 1
        ):
            raise ValueError("invalid attempt identity")
        with self._locked() as directory:
            data = self._read(directory)
            if any(
                (r["role"], r["task_id"], r["attempt"]) == (role, task_id, attempt)
                for r in data["attempts"]
            ):
                raise ValueError("attempt already reserved")
            prior = [r for r in data["attempts"] if (r["role"], r["task_id"]) == (role, task_id)]
            unknown = [r for r in prior if not _row_is_known(r)]
            if unknown:
                raise ValueError(
                    f"prior attempt uses unsupported lifecycle schema {_row_schema(unknown[0])}"
                )
            pending = [r for r in prior if _cleanup_pending(r)]
            if pending:
                result = (pending[0].get("cleanup") or {}).get("result")
                raise ValueError(f"prior attempt has a pending cleanup reservation ({result})")
            if prior and (
                attempt <= max(r["attempt"] for r in prior)
                or any(r["state"] not in {"reported", "abandoned"} for r in prior)
            ):
                raise ValueError("unresolved or non-increasing prior attempt")
            lifecycle = data.get("lifecycle") if isinstance(data.get("lifecycle"), Mapping) else {}
            lifecycle_schema = lifecycle.get("schema", 0)
            if lifecycle_schema not in (0, 1):
                raise ValueError(f"unsupported lifecycle schema {lifecycle_schema}")
            row = {
                "role": role,
                "task_id": task_id,
                "attempt": attempt,
                "launch_token": secrets.token_hex(32),
                "approved_digest": approved_digest,
                "address": None,
                "generation": None,
                "state": "reserved",
                "report_digest": None,
                "alert_status": None,
            }
            if lifecycle_schema == 1:
                row["schema_version"] = 1
                row["correlation_nonce"] = secrets.token_hex(16)
            data["attempts"].append(row)
            self._write(directory, data)
            return _attempt_from_row(row)

    @contextmanager
    def _watch_gate(self, directory, mode):
        fd = os.open(
            "core-watch.gate",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=directory,
        )
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("watcher gate must be private and owned")
            fcntl.flock(fd, mode)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    @contextmanager
    def watcher_owner(self):
        directory = self._open_directory()
        try:
            fd = os.open(
                "core-watch.lock",
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
                dir_fd=directory,
            )
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                ):
                    raise ValueError("watcher lock must be private and owned")
                with self._watch_gate(directory, fcntl.LOCK_EX):
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        raise ValueError("Core watcher still running") from None
                    try:
                        os.unlink("core-watch.ready", dir_fd=directory)
                    except FileNotFoundError:
                        pass
                try:
                    yield directory
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        finally:
            os.close(directory)

    def watcher_ready(self):
        try:
            directory = self._open_directory()
            try:
                with self._watch_gate(directory, fcntl.LOCK_SH):
                    fd = os.open(
                        "core-watch.ready",
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=directory,
                    )
                    with os.fdopen(fd, "rb") as file:
                        info = os.fstat(file.fileno())
                        if (
                            not stat.S_ISREG(info.st_mode)
                            or info.st_uid != os.getuid()
                            or info.st_mode & 0o077
                            or file.read(128).decode() != self.binding.run_id
                        ):
                            return False
                    if self.watcher_stop_requested():
                        return False
                    lock = os.open(
                        "core-watch.lock",
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=directory,
                    )
                    try:
                        info = os.fstat(lock)
                        if (
                            not stat.S_ISREG(info.st_mode)
                            or info.st_uid != os.getuid()
                            or info.st_mode & 0o077
                        ):
                            return False
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            return True
                        fcntl.flock(lock, fcntl.LOCK_UN)
                        return False
                    finally:
                        os.close(lock)
            finally:
                os.close(directory)
        except (OSError, ValueError, UnicodeError):
            return False

    def request_watcher_stop(self):
        directory = self._open_directory()
        try:
            fd = os.open(
                "core-watch.stop",
                os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
                dir_fd=directory,
            )
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                ):
                    raise ValueError("invalid watcher stop sentinel")
                os.fsync(fd)
                os.fsync(directory)
            finally:
                os.close(fd)
        finally:
            os.close(directory)

    def watcher_stop_requested(self):
        directory = self._open_directory()
        try:
            try:
                os.stat("core-watch.stop", dir_fd=directory, follow_symlinks=False)
                return True
            except FileNotFoundError:
                return False
        finally:
            os.close(directory)

    def reserve_alert(self, role, task_id, attempt):
        with self._locked() as directory:
            data = self._read(directory)
            for row in data["attempts"]:
                if (row["role"], row["task_id"], row["attempt"]) == (role, task_id, attempt):
                    if (
                        row.get("report_digest")
                        or row.get("alert_status")
                        or row["state"] == "abandoned"
                    ):
                        return False
                    row["alert_status"] = "reserved"
                    self._write(directory, data)
                    return True
            raise KeyError("unknown attempt")

    async def cleanup_owned(self, transport, rpc):
        self._check_transport(transport, rpc)
        self.request_watcher_stop()
        cleaned = []
        with self.watcher_owner():
            for record in self.cleanup_candidates():
                parent = await transport.get_terminal(rpc, self.binding.parent)
                if (
                    parent is None
                    or parent.state != "live"
                    or str(parent.created_ms) != self.binding.parent_generation
                ):
                    break
                child = await transport.get_terminal(rpc, record.address)
                if (
                    child is None
                    or child.state != "live"
                    or child.parent != self.binding.parent
                    or str(child.created_ms) != record.generation
                    or not child.labels.contains(self.labels(record))
                ):
                    continue
                with self._locked() as directory:
                    data = self._read(directory)
                    row = next(
                        (
                            r
                            for r in data["attempts"]
                            if (r["role"], r["task_id"], r["attempt"])
                            == (record.role, record.task_id, record.attempt)
                        ),
                        None,
                    )
                    if (
                        row is None
                        or row["state"] != "reported"
                        or row["report_digest"] != record.report_digest
                    ):
                        continue
                    row["state"] = "cleanup_pending"
                    self._write(directory, data)
                labels = {
                    **self.labels(record),
                    "herdr.run": self.binding.run_id,
                    "herdr.attempt": str(record.attempt),
                }
                try:
                    await transport.kill_owned(
                        rpc, child, parent=self.binding.parent, labels=labels
                    )
                except CoreTransportError as exc:
                    definite = {"not_owned", "unavailable", "core_replaced", "invalid_terminal"}
                    if exc.code in definite:
                        with self._locked() as directory:
                            data = self._read(directory)
                            row = next(
                                r
                                for r in data["attempts"]
                                if (r["role"], r["task_id"], r["attempt"])
                                == (record.role, record.task_id, record.attempt)
                            )
                            if row["state"] == "cleanup_pending":
                                row["state"] = "reported"
                                self._write(directory, data)
                    raise
                with self._locked() as directory:
                    data = self._read(directory)
                    row = next(
                        r
                        for r in data["attempts"]
                        if (r["role"], r["task_id"], r["attempt"])
                        == (record.role, record.task_id, record.attempt)
                    )
                    if row["state"] == "cleanup_pending":
                        row["state"] = "cleaned"
                        self._write(directory, data)
                cleaned.append(record.address)
        return cleaned

    def _path_a_row(self, row) -> bool:
        receipt = row.get("receipt")
        return bool(
            row.get("state") == "reported"
            and isinstance(receipt, Mapping)
            and receipt.get("provenance") == "qualified"
            and receipt.get("report_digest") == row.get("report_digest")
            and row.get("report_digest")
            and row.get("address")
            and row.get("generation")
            and row.get("address") != self.binding.parent
        )

    def _legacy_path_a_row(self, row) -> bool:
        return bool(
            _row_schema(row) == 0
            and row.get("state") == "reported"
            and row.get("report_digest")
            and row.get("address")
            and row.get("generation")
            and row.get("address") != self.binding.parent
        )

    def _path_b_row(self, row) -> bool:
        cleanup = row.get("cleanup")
        return bool(
            isinstance(cleanup, Mapping)
            and cleanup.get("eligible") == "abandonment"
            and row.get("state") in {"reserved", "awaiting_start", "prompt_accepted", "ambiguous", "abandoned"}
        )

    def _continuation_row(self, row) -> bool:
        cleanup = row.get("cleanup")
        return bool(
            row.get("state") == "cleanup_pending"
            and _cleanup_pending(row)
            and isinstance(cleanup, Mapping)
            and cleanup.get("eligible") in {"report", "abandonment"}
        )

    def _labels_for_row(self, row):
        return {
            "ergo.run": self.binding.run_id,
            "ergo.role": row["role"],
            "ergo.attempt": str(row["attempt"]),
            "ergo.token": row.get("launch_token"),
        }

    def cleanup_candidates(self, only=None):
        rows = []
        for record in self.attempts():
            row = dataclasses.asdict(record)
            row.update(record.extra)
            if _row_schema(row) == 0:
                eligible = self._legacy_path_a_row(row)
            else:
                eligible = (
                    self._path_a_row(row)
                    or self._path_b_row(row)
                    or self._continuation_row(row)
                )
            if eligible:
                rows.append(record)
        if only is not None:
            allowed = set(only)
            rows = [
                r for r in rows
                if (r.role, r.task_id, r.attempt) in allowed or r.role in allowed
            ]
        return rows

    async def cleanup_child(self, transport, rpc, role, task_id, attempt):
        with self._locked() as directory:
            data = self._read(directory)
            row = next(
                (
                    r for r in data["attempts"]
                    if (r["role"], r["task_id"], r["attempt"]) == (role, task_id, attempt)
                ),
                None,
            )
            if row is None:
                raise KeyError("unknown attempt")
            schema = _row_schema(row)
            if schema not in (0, 1):
                raise ValueError(
                    f"attempt {role}/{task_id}/{attempt} uses unsupported lifecycle schema {schema}"
                )
            if any(
                r is not row
                and r.get("role") == role
                and r.get("task_id") == task_id
                and isinstance(r.get("attempt"), int)
                and r["attempt"] > attempt
                for r in data["attempts"]
            ):
                raise ValueError("attempt was reassigned; cleanup reservation refused")

            continuing = self._continuation_row(row)
            if continuing:
                cleanup = row["cleanup"]
                eligible = cleanup["eligible"]
                from_state = cleanup.get("from_state")
                if from_state is None:
                    from_state = "reported" if eligible == "report" else row.get("state")
                if from_state == "cleanup_pending":
                    from_state = "reported" if eligible == "report" else "ambiguous"
            elif self._path_a_row(row):
                eligible, from_state = "report", "reported"
            elif self._path_b_row(row):
                eligible, from_state = "abandonment", row["state"]
            else:
                raise ValueError(
                    "attempt is not cleanup-eligible (no qualified receipt and no explicit should_close disposition)"
                )

            def result(value, state):
                return {
                    "role": role,
                    "task_id": task_id,
                    "attempt": attempt,
                    "eligible": eligible,
                    "result": value,
                    "state": state,
                }

            if eligible == "abandonment" and not row.get("address"):
                row["cleanup"] = {
                    "eligible": "abandonment",
                    "reserved_at": _now_iso(),
                    "result": "already_exited",
                    "from_state": from_state,
                }
                row["state"] = "abandoned"
                self._write(directory, data)
                return result("already_exited", "abandoned")

            parent = await transport.get_terminal(rpc, self.binding.parent)
            if (
                parent is None
                or parent.state != "live"
                or str(parent.created_ms) != self.binding.parent_generation
            ):
                raise ValueError("Core parent is absent or replaced")
            child = await transport.get_terminal(rpc, row.get("address"))
            if child is None:
                raise ValueError("owning attempt terminal is unknown; cleanup refused")
            matches = (
                str(child.created_ms) == str(row.get("generation"))
                and child.parent == self.binding.parent
                and child.labels.contains(self._labels_for_row(row))
            )
            if child.state in {"live", "finished"} and not matches:
                row["cleanup"] = {
                    "eligible": eligible,
                    "reserved_at": None,
                    "result": "replaced",
                    "from_state": from_state,
                }
                row["state"] = from_state
                self._write(directory, data)
                return result("replaced", from_state)
            if child.state == "finished" and matches:
                if not continuing:
                    row["cleanup"] = {
                        "eligible": eligible,
                        "reserved_at": _now_iso(),
                        "result": "already_exited",
                        "from_state": from_state,
                    }
                else:
                    row["cleanup"]["result"] = "already_exited"
                    row["cleanup"]["from_state"] = from_state
                row["state"] = "cleaned" if eligible == "report" else "abandoned"
                self._write(directory, data)
                return result("already_exited", row["state"])
            if child.state != "live":
                raise ValueError("owning attempt terminal is not live or finished; cleanup refused")

            if not continuing:
                row["cleanup"] = {
                    "eligible": eligible,
                    "reserved_at": _now_iso(),
                    "result": None,
                    "from_state": from_state,
                }
                row["state"] = "cleanup_pending"
                self._write(directory, data)
            labels = {
                **self._labels_for_row(row),
                "herdr.run": self.binding.run_id,
                "herdr.attempt": str(attempt),
            }
            try:
                killed = await transport.kill_owned(
                    rpc, child, parent=self.binding.parent, labels=labels
                )
            except CoreTransportError as exc:
                definite = {"not_owned", "unavailable", "core_replaced", "invalid_terminal"}
                cleanup = row.get("cleanup") or {
                    "eligible": eligible,
                    "reserved_at": _now_iso(),
                    "from_state": from_state,
                }
                cleanup["eligible"] = eligible
                cleanup["from_state"] = from_state
                if cleanup.get("reserved_at") is None:
                    cleanup["reserved_at"] = _now_iso()
                row["cleanup"] = cleanup
                if exc.code in definite:
                    cleanup["result"] = "pending"
                    row["state"] = from_state
                    self._write(directory, data)
                    raise
                cleanup["result"] = "ambiguous"
                row["state"] = "cleanup_pending"
                self._write(directory, data)
                return result("ambiguous", "cleanup_pending")
            except Exception:
                cleanup = row.get("cleanup") or {
                    "eligible": eligible,
                    "reserved_at": _now_iso(),
                    "from_state": from_state,
                }
                cleanup["eligible"] = eligible
                cleanup["from_state"] = from_state
                if cleanup.get("reserved_at") is None:
                    cleanup["reserved_at"] = _now_iso()
                cleanup["result"] = None
                row["cleanup"] = cleanup
                row["state"] = "cleanup_pending"
                self._write(directory, data)
                raise
            outcome = "killed" if killed is not None else "already_exited"
            cleanup = row.get("cleanup") or {
                "eligible": eligible,
                "reserved_at": _now_iso(),
                "from_state": from_state,
            }
            cleanup["eligible"] = eligible
            cleanup["from_state"] = from_state
            if cleanup.get("reserved_at") is None:
                cleanup["reserved_at"] = _now_iso()
            cleanup["result"] = outcome
            row["cleanup"] = cleanup
            row["state"] = "cleaned" if eligible == "report" else "abandoned"
            self._write(directory, data)
            return result(outcome, row["state"])

    def record_disposition(
        self,
        role,
        task_id,
        attempt,
        disposition,
        *,
        responder,
        responder_generation,
        reminder_id,
        epoch,
        assignment,
        now=None,
    ):
        if isinstance(disposition, Mapping):
            value = disposition.get("value")
        else:
            value = disposition
        if value not in {"keep", "reusable", "should_close", "resumed", "restarted", "finished"}:
            raise ValueError("unknown disposition value")
        with self._locked() as directory:
            data = self._read(directory)
            row = next(
                (
                    r for r in data["attempts"]
                    if (r["role"], r["task_id"], r["attempt"]) == (role, task_id, attempt)
                ),
                None,
            )
            if row is None:
                raise KeyError("unknown attempt")
            schema = _row_schema(row)
            if schema not in (0, 1):
                raise ValueError(
                    f"attempt {role}/{task_id}/{attempt} uses unsupported lifecycle schema {schema}"
                )
            if schema != 1:
                raise ValueError("v1 lifecycle required for dispositions")
            state = row.get("state")
            if state == "cleaned":
                raise ValueError("attempt was already cleaned")
            if state == "reported":
                raise ValueError("attempt already completed; use cleanup")
            if _cleanup_pending(row):
                raise ValueError("attempt has a pending cleanup reservation")
            if state not in {"reserved", "awaiting_start", "prompt_accepted", "ambiguous", "abandoned"}:
                raise ValueError("attempt cannot receive a disposition in this state")
            existing = row.get("disposition")
            if (
                isinstance(existing, Mapping)
                and existing.get("value") == value
                and existing.get("reminder_id") == reminder_id
                and existing.get("epoch") == epoch
            ):
                return row
            recorded_at = now if isinstance(now, str) else _now_iso()
            row["disposition"] = {
                "value": value,
                "responder": responder,
                "responder_generation": responder_generation,
                "reminder_id": reminder_id,
                "epoch": epoch,
                "assignment": assignment,
                "recorded_at": recorded_at,
            }
            if value == "should_close":
                row["cleanup"] = {
                    "eligible": "abandonment",
                    "reserved_at": None,
                    "result": None,
                    "from_state": None,
                }
            else:
                cleanup = row.get("cleanup")
                if (
                    isinstance(cleanup, Mapping)
                    and cleanup.get("eligible") == "abandonment"
                    and cleanup.get("reserved_at") is None
                    and cleanup.get("result") is None
                ):
                    row["cleanup"] = None
            self._write(directory, data)
            return row

    def mark_ambiguous(self, role, task_id, attempt):
        with self._locked() as directory:
            data = self._read(directory)
            for row in data["attempts"]:
                if (row["role"], row["task_id"], row["attempt"]) == (role, task_id, attempt):
                    if row["state"] not in {"reserved", "ambiguous"}:
                        raise ValueError("attempt cannot become ambiguous")
                    row["state"] = "ambiguous"
                    self._write(directory, data)
                    return
            raise KeyError("unknown attempt")

    def labels(self, attempt):
        return {
            "ergo.run": self.binding.run_id,
            "ergo.role": attempt.role,
            "ergo.attempt": str(attempt.attempt),
            "ergo.token": attempt.launch_token,
        }

    def _check_transport(self, transport, rpc):
        endpoint = getattr(transport, "_endpoint", None)
        pinned = self.binding.rpc
        if (
            not pinned
            or getattr(rpc, "core_id", None) != pinned.get("core_id")
            or getattr(rpc, "generation", None) != pinned.get("generation")
            or endpoint is None
            or str(getattr(endpoint, "socket_path", "")) != self.binding.endpoint.get("socket_path")
            or getattr(endpoint, "dev", None) != self.binding.endpoint.get("dev")
            or getattr(endpoint, "ino", None) != self.binding.endpoint.get("ino")
        ):
            raise ValueError("Core transport binding mismatch")

    async def record_launch(self, transport, rpc, role, task_id, attempt, identity):
        self._check_transport(transport, rpc)
        with self._locked() as directory:
            data = self._read(directory)
            for row in data["attempts"]:
                if (row["role"], row["task_id"], row["attempt"]) != (role, task_id, attempt):
                    continue
                record = CoreAttempt(**row)
                if (
                    row["state"] != "reserved"
                    or identity.address == self.binding.parent
                    or identity.parent != self.binding.parent
                    or not identity.labels.contains(self.labels(record))
                ):
                    raise ValueError("launch does not match reserved attempt")
                row.update(
                    address=identity.address, generation=str(identity.created_ms), state="ambiguous"
                )
                self._write(directory, data)
                break
            else:
                raise KeyError("unknown attempt")
        return await self.reconcile(transport, rpc, role, task_id, attempt)

    async def reconcile(self, transport, rpc, role, task_id, attempt):
        self._check_transport(transport, rpc)
        records = [
            row
            for row in self.attempts()
            if (row.role, row.task_id, row.attempt) == (role, task_id, attempt)
        ]
        if len(records) != 1:
            raise KeyError("unknown attempt")
        record = records[0]
        if record.state not in {"reserved", "ambiguous"}:
            return None
        parent = await transport.get_terminal(rpc, self.binding.parent)
        if (
            parent is None
            or parent.state != "live"
            or str(parent.created_ms) != self.binding.parent_generation
        ):
            return None
        labels = self.labels(record)
        rows = await transport.list_terminals(rpc)
        matches = [
            row
            for row in rows
            if row.parent == self.binding.parent
            and row.labels.contains(labels)
            and (record.address is None or row.address == record.address)
            and (record.generation is None or str(row.created_ms) == record.generation)
        ]
        if len(matches) != 1:
            return None
        candidate = await transport.get_terminal(rpc, matches[0].address)
        if (
            candidate is None
            or not matches[0].matches(candidate)
            or candidate.parent != self.binding.parent
            or not candidate.labels.contains(labels)
        ):
            return None
        current_parent = await transport.get_terminal(rpc, self.binding.parent)
        if (
            current_parent is None
            or current_parent.state != "live"
            or not parent.matches(current_parent)
        ):
            return None
        with self._locked() as directory:
            data = self._read(directory)
            for row in data["attempts"]:
                if (row["role"], row["task_id"], row["attempt"]) == (role, task_id, attempt):
                    if (
                        row["state"] not in {"reserved", "ambiguous"}
                        or row["launch_token"] != record.launch_token
                    ):
                        return None
                    row.update(
                        address=candidate.address,
                        generation=str(candidate.created_ms),
                        state="awaiting_start",
                    )
                    self._write(directory, data)
                    return candidate
        return None

    def abandon(self, role, task_id, attempt):
        with self._locked() as directory:
            data = self._read(directory)
            for row in data["attempts"]:
                if (row["role"], row["task_id"], row["attempt"]) == (role, task_id, attempt):
                    if row["state"] == "reported":
                        raise ValueError("reported attempt cannot be abandoned")
                    row["state"] = "abandoned"
                    self._write(directory, data)
                    return
            raise KeyError("unknown attempt")

    def acknowledge_start(self, role, task_id, attempt, filename):
        if not isinstance(filename, str) or filename in {"", ".", ".."} or "/" in filename:
            raise ValueError("invalid start receipt name")
        with self._locked() as directory:
            data = self._read(directory)
            row = next(
                (
                    r
                    for r in data["attempts"]
                    if (r["role"], r["task_id"], r["attempt"]) == (role, task_id, attempt)
                ),
                None,
            )
            if row is None:
                raise KeyError("unknown attempt")
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                ):
                    raise ValueError("start receipt must be private and owned")
                content = file.read(8193)
                if len(content) > 8192:
                    raise ValueError("start receipt too large")
            receipt = json.loads(content)
            expected = {
                "run_id": self.binding.run_id,
                "role": role,
                "task_id": task_id,
                "attempt": attempt,
                "launch_token": row["launch_token"],
            }
            if receipt != expected or row["state"] not in {"awaiting_start", "prompt_accepted"}:
                raise ValueError("start receipt mismatch")
            row["state"] = "prompt_accepted"
            self._write(directory, data)

    def acknowledge_report(self, role, task_id, attempt, digest, *, evidence=None, outcome=None):
        if not digest:
            raise ValueError("missing report digest")
        with self._locked() as directory:
            data = self._read(directory)
            for row in data["attempts"]:
                if (row["role"], row["task_id"], row["attempt"]) != (role, task_id, attempt):
                    continue
                schema = _row_schema(row)
                if schema not in (0, 1):
                    raise ValueError(
                        f"attempt {role}/{task_id}/{attempt} uses unsupported lifecycle schema {schema}"
                    )
                if schema != 1:
                    if row["report_digest"] not in (None, digest):
                        raise ValueError("report digest conflict")
                    if row["report_digest"] == digest:
                        return
                    row["report_digest"] = digest
                    row["state"] = "reported"
                    self._write(directory, data)
                    return
                if not isinstance(evidence, Mapping):
                    raise ValueError("v1 report evidence does not match the ledger attempt")
                if row.get("report_digest") is not None:
                    if row["report_digest"] != digest:
                        raise ValueError("report digest conflict")
                    receipt = row.get("receipt") if isinstance(row.get("receipt"), Mapping) else {}
                    if evidence.get("nonce") != row.get("correlation_nonce") or (
                        receipt.get("nonce") is not None and evidence.get("nonce") != receipt.get("nonce")
                    ):
                        raise ValueError("report digest conflict")
                required = (
                    "provenance", "nonce", "run_id", "role", "task_id", "attempt",
                    "report_digest", "core_identity", "parent_address",
                    "parent_generation", "child_address", "child_generation",
                )
                if any(key not in evidence for key in required):
                    raise ValueError("v1 report evidence does not match the ledger attempt")
                if (
                    evidence.get("provenance") != "qualified"
                    or evidence.get("nonce") != row.get("correlation_nonce")
                    or evidence.get("run_id") != self.binding.run_id
                    or evidence.get("role") != role
                    or evidence.get("task_id") != task_id
                    or evidence.get("attempt") != attempt
                    or evidence.get("report_digest") != digest
                ):
                    raise ValueError("v1 report evidence does not match the ledger attempt")
                if not all(
                    str(evidence.get(key) or "")
                    for key in (
                        "core_identity", "parent_address", "parent_generation",
                        "child_address", "child_generation",
                    )
                ):
                    raise ValueError("v1 report evidence does not match the ledger attempt")
                if row["report_digest"] == digest:
                    return row
                if role == "reviewer":
                    chosen = outcome if outcome is not None else evidence.get("outcome")
                    if chosen not in {"approved", "changes_requested"}:
                        raise ValueError("v1 reviewer report outcome is required")
                else:
                    chosen = None
                receipt = {
                    "receipt_id": secrets.token_hex(16),
                    "schema_version": 1,
                    "core_identity": evidence["core_identity"],
                    "parent_address": evidence["parent_address"],
                    "parent_generation": evidence["parent_generation"],
                    "child_address": evidence["child_address"],
                    "child_generation": evidence["child_generation"],
                    "nonce": row["correlation_nonce"],
                    "report_digest": digest,
                    "outcome": chosen,
                    "provenance": "qualified",
                    "reconciled_at": _now_iso(),
                }
                row["report_digest"] = digest
                row["state"] = "reported"
                row["receipt"] = receipt
                row["outcome"] = chosen
                self._write(directory, data)
                return row
            raise KeyError("unknown attempt")
