"""Durable, deduplicated Cockpit reminders for session and task lifecycle.

The reminder ledger is deliberately separate from the plan/inbox store.  It is a
small, versioned JSON document guarded by the same cross-platform advisory lock
used by Cockpit and written with a same-directory atomic replace.  Reminder
identity is a logical slot plus a monotonic activation epoch, not a terminal
screen scrape.  Polling an unchanged condition therefore never creates a new
card; only a meaningful condition revision (including A -> B -> A) starts a new
epoch.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from herdr_master.cockpit.fs_lock import file_lock

SCHEMA_VERSION = 1
REMINDER_FILENAME = "cockpit_reminders.json"
LOCK_FILENAME = "cockpit_reminders.lock"
REMINDER_KINDS = frozenset(
    {"awaiting_user", "reconcile_child", "idle_child_check", "task_finished"}
)
TERMINAL_STATES = frozenset({"answered", "dismissed", "superseded"})
ACTIVE_STATE = "active"
IDLE_GRACE_SECONDS = 300.0
HOST_OP_SCHEMA = "ReminderHostOpV1"
INVALIDATING_REASONS = frozenset(
    {
        "not_idle",
        "identity_changed",
        "replaced",
        "unowned",
        "completion_verified",
        "missing",
    }
)
NON_INVALIDATING_REASONS = frozenset(
    {
        "status_unknown",
        "telemetry_unavailable",
        "grace_pending",
        "completion_unverified",
    }
)
INELIGIBLE_REASONS = INVALIDATING_REASONS | NON_INVALIDATING_REASONS
LEGACY_SUPERSEDE_REASON = "source_no_longer_eligible"


@dataclass(frozen=True)
class Qualified:
    core_identity: str
    scope: tuple[str, str, str]
    qualified: bool = True
    reason: str | None = None


@dataclass(frozen=True)
class Unqualified:
    reason: str
    qualified: bool = False
    core_identity: str = ""
    scope: tuple[str, str, str] | None = None


@dataclass(frozen=True)
class ReminderHostCapability:
    """Result of qualifying atomic reminder storage on a selected host."""

    result: Qualified | Unqualified

    @property
    def qualified(self) -> bool:
        return bool(self.result.qualified)

    @property
    def reason(self) -> str | None:
        return self.result.reason

    @classmethod
    def qualify(
        cls, probe: Mapping[str, Any], *, scope: tuple[str, str, str]
    ) -> "ReminderHostCapability":
        if not isinstance(probe, Mapping) or probe.get("schema") != HOST_OP_SCHEMA:
            return cls(Unqualified("host_unqualified"))
        if probe.get("lock_ok") is not True or probe.get("replace_ok") is not True:
            return cls(Unqualified("host_unqualified"))
        if not isinstance(scope, (tuple, list)) or len(scope) != 3:
            return cls(Unqualified("scope_mismatch"))
        canonical_scope = (str(scope[0]), str(scope[1]), str(scope[2]))
        probe_host = probe.get("host")
        probe_core = probe.get("core_identity")
        if probe_host is not None and str(probe_host) != canonical_scope[0]:
            return cls(Unqualified("scope_mismatch"))
        if probe_core is not None and str(probe_core) != canonical_scope[1]:
            return cls(Unqualified("scope_mismatch"))
        return cls(Qualified(canonical_scope[1], canonical_scope))

class ReminderError(Exception):
    """Base error for reminder storage and lifecycle operations."""


class ReminderStoreError(ReminderError):
    """The reminder ledger is corrupt, unsupported, or cannot be written."""


class ReminderHostUnsupported(ReminderError):
    """Atomic reminder mutation is not qualified on the target host."""


class ReminderConflict(ReminderError):
    """An operation would overwrite a terminal reminder or persisted answer."""


def _iso_now(value: datetime | float | int | None = None) -> str:
    if value is None:
        dt = datetime.now(timezone.utc)
    elif isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
    else:
        dt = datetime.fromtimestamp(float(value), timezone.utc)
    return dt.isoformat()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _recipient_key(recipient: Any) -> str:
    if isinstance(recipient, str):
        recipient = {"address": recipient}
    if not isinstance(recipient, Mapping) or not str(recipient.get("address") or "").strip():
        raise ReminderError("A reminder recipient requires a non-empty address")
    return _canonical(dict(recipient))


def _slot_key(scope: str, kind: str, subject: str, recipient: Mapping[str, Any]) -> str:
    return _canonical(
        {
            "scope": str(scope),
            "kind": str(kind),
            "subject": str(subject),
            "recipient": _recipient_key(recipient),
        }
    )


def reminder_id(slot_key: str, epoch: int) -> str:
    """Stable identity for one logical reminder slot at one activation epoch."""
    digest = hashlib.sha256(f"{slot_key}\x00{int(epoch)}".encode("utf-8")).hexdigest()
    return f"rem_{digest[:24]}"


def _empty_document() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "revision": 0, "records": []}


def _validate_document(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ReminderStoreError("Reminder ledger must be a JSON object")
    version = data.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise ReminderStoreError("Reminder ledger has no integer schema_version")
    if version > SCHEMA_VERSION:
        raise ReminderStoreError(
            f"Reminder ledger schema_version {version} is newer than supported {SCHEMA_VERSION}"
        )
    if version != SCHEMA_VERSION:
        raise ReminderStoreError(f"Unsupported reminder ledger schema_version {version}")
    revision = data.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ReminderStoreError("Reminder ledger has an invalid revision")
    records = data.get("records")
    if not isinstance(records, list):
        raise ReminderStoreError("Reminder ledger records must be a list")
    seen: set[str] = set()
    for row in records:
        if not isinstance(row, dict):
            raise ReminderStoreError("Reminder record must be an object")
        required = (
            "id",
            "scope",
            "kind",
            "subject",
            "recipient",
            "slot",
            "condition_revision",
            "epoch",
            "state",
        )
        missing = [key for key in required if key not in row]
        if missing:
            raise ReminderStoreError(
                f"Reminder record missing field(s): {', '.join(missing)}"
            )
        rid = row["id"]
        if not isinstance(rid, str) or not rid or rid in seen:
            raise ReminderStoreError("Reminder record ids must be unique non-empty strings")
        seen.add(rid)
        if row["kind"] not in REMINDER_KINDS:
            raise ReminderStoreError(f"Unknown reminder kind {row['kind']!r}")
        epoch = row["epoch"]
        if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
            raise ReminderStoreError("Reminder epoch must be a positive integer")
        state = row["state"]
        if state != ACTIVE_STATE and state not in TERMINAL_STATES:
            raise ReminderStoreError(f"Invalid reminder state {state!r}")
        if not isinstance(row["recipient"], dict) or not row["recipient"].get("address"):
            raise ReminderStoreError("Reminder recipient must include an address")
    return data


def _fsync_dir(directory: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(os.fspath(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_document(path: Path, data: dict[str, Any]) -> None:
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    payload = (json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=os.fspath(directory))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        _fsync_dir(directory)
    finally:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass


def _read_document(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_document()
    except OSError as exc:
        raise ReminderStoreError(f"Cannot read reminder ledger: {exc}") from exc
    if not raw.strip():
        raise ReminderStoreError("Reminder ledger is empty")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ReminderStoreError(f"Reminder ledger is corrupt: {exc}") from exc
    return _validate_document(data)


class ReminderStore:
    """Private reminder ledger rooted at a project directory.

    ``host_qualified=False`` keeps the ledger readable but fails closed for all
    mutations.  Remote hosts must provide their own qualified host operation;
    silently writing a local file would violate ownership.
    """

    def __init__(
        self,
        project_root: str | Path,
        *,
        host_qualified: bool | ReminderHostCapability | None = True,
        capability: ReminderHostCapability | None = None,
    ) -> None:
        self.root = Path(project_root)
        self.directory = self.root / ".orchestration"
        self.path = self.directory / REMINDER_FILENAME
        self.lock_path = self.directory / LOCK_FILENAME
        selected = capability if capability is not None else host_qualified
        if isinstance(selected, ReminderHostCapability):
            self.host_qualified = selected.qualified
            self.capability = selected
        else:
            self.host_qualified = bool(selected)
            self.capability = ReminderHostCapability(
                Qualified("", ("", "", str(self.root.resolve()))) if self.host_qualified
                else Unqualified("host_unqualified")
            )

    def _require_writable(self) -> None:
        if not self.host_qualified:
            reason = self.capability.reason or "host_unqualified"
            raise ReminderHostUnsupported(
                f"Atomic reminder mutation is not qualified on this host: {reason}"
            )

    def load(self) -> dict[str, Any]:
        with file_lock(self.lock_path, shared=True):
            return _read_document(self.path)

    def records(self) -> list[dict[str, Any]]:
        return list(self.load()["records"])

    def mutate(self, mutator):
        self._require_writable()
        with file_lock(self.lock_path):
            data = _read_document(self.path)
            before = _canonical(data)
            result = mutator(data)
            if _canonical(data) == before:
                return result
            data["revision"] = int(data["revision"]) + 1
            _validate_document(data)
            _write_document(self.path, data)
            return result

    def set_host_qualified(self, qualified: bool) -> None:
        self.host_qualified = bool(qualified)

    def list(
        self,
        *,
        recipient: str | Mapping[str, Any] | None = None,
        active_only: bool = False,
        scope: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = self.records()
        if recipient is not None:
            if isinstance(recipient, str):
                wanted_address = recipient.strip()
                rows = [
                    row for row in rows
                    if str(row["recipient"].get("address") or "") == wanted_address
                ]
            else:
                wanted = _recipient_key(recipient)
                rows = [row for row in rows if _recipient_key(row["recipient"]) == wanted]
        if active_only:
            rows = [row for row in rows if row["state"] == ACTIVE_STATE]
        if scope is not None:
            rows = [row for row in rows if row["scope"] == str(scope)]
        return rows

    def get(self, rid: str, *, epoch: int | None = None) -> dict[str, Any] | None:
        for row in self.records():
            if row["id"] == rid and (epoch is None or row["epoch"] == epoch):
                return row
        return None

    def sync(self, observations: Iterable[Mapping[str, Any]], *, now: datetime | float | None = None) -> list[dict[str, Any]]:
        """Apply actionable lifecycle observations and return all records.

        Each observation contains ``scope``, ``kind``, ``subject``, ``recipient``,
        ``condition_revision`` and ``eligible`` (or ``active``).  Ineligible or
        unknown/unowned observations never create reminders; if they supersede
        an active row for the same slot, that row becomes non-actionable.  A
        changed condition revision for an eligible slot opens exactly one new
        monotonic epoch, even if the revision returns to an earlier value.
        """
        observations = list(observations)
        normalized = [self._normalize_observation(obs) for obs in observations]
        stamp = _iso_now(now)

        def apply(data: dict[str, Any]) -> list[dict[str, Any]]:
            records: list[dict[str, Any]] = data["records"]
            by_slot: dict[str, list[dict[str, Any]]] = {}
            for row in records:
                by_slot.setdefault(row["slot"], []).append(row)
            changed_ids: set[str] = set()
            for obs in normalized:
                slot = obs["slot"]
                slot_rows = by_slot.setdefault(slot, [])
                latest = max(slot_rows, key=lambda r: int(r["epoch"])) if slot_rows else None
                if not obs["eligible"]:
                    reason = obs["reason"]
                    if reason is not None and reason in NON_INVALIDATING_REASONS:
                        # Transient failures, unknown activity and pending grace
                        # leave an active card and its bytes untouched.
                        continue
                    if latest is not None and latest["state"] == ACTIVE_STATE:
                        latest["state"] = "superseded"
                        latest["updated_at"] = stamp
                        latest["superseded_at"] = stamp
                        latest["superseded_reason"] = reason or LEGACY_SUPERSEDE_REASON
                        changed_ids.add(latest["id"])
                    continue
                if (
                    latest is not None
                    and latest["condition_revision"] == obs["condition_revision"]
                    and latest["state"] in TERMINAL_STATES | {ACTIVE_STATE}
                ):
                    # Polling an unchanged condition never reactivates answered or
                    # dismissed rows and never creates a duplicate active card.
                    if latest["state"] == ACTIVE_STATE:
                        if latest.get("observations") != obs["observations"]:
                            latest["observations"] = obs["observations"]
                            latest["updated_at"] = stamp
                            changed_ids.add(latest["id"])
                    continue
                epoch = (int(latest["epoch"]) + 1) if latest is not None else 1
                if latest is not None and latest["state"] == ACTIVE_STATE:
                    latest["state"] = "superseded"
                    latest["superseded_by_epoch"] = epoch
                    latest["updated_at"] = stamp
                    latest["superseded_at"] = stamp
                    changed_ids.add(latest["id"])
                rid = reminder_id(slot, epoch)
                row = {
                    "id": rid,
                    "scope": obs["scope"],
                    "kind": obs["kind"],
                    "subject": obs["subject"],
                    "recipient": dict(obs["recipient"]),
                    "slot": slot,
                    "condition_revision": obs["condition_revision"],
                    "epoch": epoch,
                    "state": ACTIVE_STATE,
                    "created_at": stamp,
                    "updated_at": stamp,
                    "observations": obs["observations"],
                    "answer": None,
                    "delivery": {
                        "state": "not_requested",
                        "attempts": 0,
                        "last_attempt_at": None,
                        "last_error": None,
                        "delivered_revision": None,
                        "reserved_at": None,
                        "destination": None,
                        "post_check": None,
                    },
                }
                records.append(row)
                slot_rows.append(row)
                changed_ids.add(rid)
            return records

        return self.mutate(apply)

    def _normalize_observation(self, obs: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(obs, Mapping):
            raise ReminderError("Reminder observation must be an object")
        scope = str(obs.get("scope") or "").strip()
        subject = str(obs.get("subject") or "").strip()
        kind = str(obs.get("kind") or "").strip()
        if not scope or not subject:
            raise ReminderError("Reminder observation requires scope and subject")
        if kind not in REMINDER_KINDS:
            raise ReminderError(f"Unsupported reminder kind {kind!r}")
        recipient = dict(obs["recipient"]) if isinstance(obs["recipient"], Mapping) else {
            "address": str(obs.get("recipient") or "")
        }
        _recipient_key(recipient)
        if "condition_revision" not in obs or obs["condition_revision"] is None:
            raise ReminderError("Reminder observation requires condition_revision")
        revision = obs["condition_revision"]
        if not isinstance(revision, (str, int, float)) or isinstance(revision, bool):
            revision = _canonical(revision)
        revision = str(revision)
        if not revision:
            raise ReminderError("Reminder observation condition_revision cannot be empty")
        eligible = obs.get("eligible", obs.get("active"))
        if eligible is None:
            raise ReminderError("Reminder observation requires eligible/active boolean")
        if not isinstance(eligible, bool):
            raise ReminderError("Reminder observation eligible/active must be boolean")
        authoritative = obs.get("authoritative", True)
        if not isinstance(authoritative, bool):
            raise ReminderError("Reminder observation authoritative must be boolean")
        raw_reason = obs.get("reason")
        reason: str | None = None
        if raw_reason is not None:
            if not isinstance(raw_reason, str) or raw_reason not in INELIGIBLE_REASONS:
                raise ReminderError(
                    f"ineligible observation has unknown reason {raw_reason!r}"
                )
            reason = raw_reason
        if eligible:
            if reason is not None:
                raise ReminderError("eligible observation must not carry a reason")
        if not authoritative and (eligible or reason != "telemetry_unavailable"):
            raise ReminderError("non-authoritative observation must be telemetry_unavailable")
        observations = obs.get("observations") or {}
        if not isinstance(observations, Mapping):
            raise ReminderError("Reminder observation details must be an object")
        return {
            "scope": scope,
            "kind": kind,
            "subject": subject,
            "recipient": recipient,
            "condition_revision": revision,
            "eligible": eligible,
            "authoritative": authoritative,
            "reason": reason,
            "slot": _slot_key(scope, kind, subject, recipient),
            "observations": json.loads(_canonical(observations)),
        }

    def answer(
        self,
        rid: str,
        epoch: int,
        *,
        responder: str,
        text: str,
        now: datetime | float | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist the first answer and keep later unchanged conditions suppressed."""
        if not str(responder or "").strip():
            raise ReminderError("An answer requires a responder identity")
        if not isinstance(text, str) or not text.strip():
            raise ReminderError("An answer requires non-empty text")
        normalized_context: dict[str, str] | None = None
        if context is not None:
            if not isinstance(context, Mapping):
                raise ReminderError(
                    "answer context requires source_revision, assignment_epoch, "
                    "responder_generation and core_identity"
                )
            required = (
                "source_revision",
                "assignment_epoch",
                "responder_generation",
                "core_identity",
            )
            if any(not str(context.get(key) or "").strip() for key in required):
                raise ReminderError(
                    "answer context requires source_revision, assignment_epoch, "
                    "responder_generation and core_identity"
                )
            normalized_context = {key: str(context[key]) for key in required}
        stamp = _iso_now(now)

        def apply(data: dict[str, Any]) -> dict[str, Any]:
            row = _find_record(data, rid, epoch)
            if row["state"] in {"dismissed", "superseded"}:
                raise ReminderConflict(
                    f"Reminder {rid} at epoch {epoch} is {row['state']} and cannot be answered"
                )
            if row["state"] == "answered":
                answer = row.get("answer") or {}
                same_context = answer.get("context") == normalized_context
                if (
                    answer.get("responder") == responder
                    and answer.get("text") == text
                    and same_context
                ):
                    return row
                raise ReminderConflict(
                    f"Reminder {rid} at epoch {epoch} already has a persisted answer"
                )
            if normalized_context is not None:
                current = (row.get("observations") or {}).get("current")
                if not isinstance(current, Mapping):
                    raise ReminderConflict(
                        f"Reminder {rid} at epoch {epoch} no longer matches the answering "
                        "parent (source revision, assignment, generation or identity changed)"
                    )
                recipient = row.get("recipient")
                recipient_address = (
                    str(recipient.get("address") or "")
                    if isinstance(recipient, Mapping)
                    else ""
                )
                stale = (
                    row.get("kind") != "idle_child_check"
                    or row.get("state") != ACTIVE_STATE
                    or int(row.get("epoch")) != int(epoch)
                    or responder != recipient_address
                    or normalized_context["source_revision"]
                    != str(row.get("condition_revision") or "")
                    or normalized_context["assignment_epoch"]
                    != str(current.get("assignment") or "")
                    or normalized_context["responder_generation"]
                    != str(current.get("parent_generation") or "")
                    or normalized_context["core_identity"]
                    != str(current.get("core_instance") or "")
                )
                if stale:
                    raise ReminderConflict(
                        f"Reminder {rid} at epoch {epoch} no longer matches the answering "
                        "parent (source revision, assignment, generation or identity changed)"
                    )
            row["state"] = "answered"
            answer = {"responder": responder, "text": text, "at": stamp}
            if normalized_context is not None:
                answer["context"] = normalized_context
            row["answer"] = answer
            row["answered_at"] = stamp
            row["updated_at"] = stamp
            return row

        return self.mutate(apply)

    def dismiss(
        self,
        rid: str,
        epoch: int,
        *,
        actor: str,
        now: datetime | float | None = None,
    ) -> dict[str, Any]:
        if not str(actor or "").strip():
            raise ReminderError("Dismissal requires an actor identity")
        stamp = _iso_now(now)

        def apply(data: dict[str, Any]) -> dict[str, Any]:
            row = _find_record(data, rid, epoch)
            if row["state"] == "dismissed":
                return row
            if row["state"] != ACTIVE_STATE:
                raise ReminderConflict(
                    f"Reminder {rid} at epoch {epoch} is {row['state']} and cannot be dismissed"
                )
            row["state"] = "dismissed"
            row["dismissed_at"] = stamp
            row["dismissed_by"] = actor
            row["updated_at"] = stamp
            return row

        return self.mutate(apply)

    def reserve_delivery(
        self,
        rid: str,
        epoch: int,
        *,
        destination: Mapping[str, Any] | None,
        now: datetime | float | None = None,
        retry: bool = False,
    ) -> dict[str, Any]:
        """Durably reserve the single automatic send for this reminder epoch."""
        stamp = _iso_now(now)
        dest = json.loads(_canonical(dict(destination))) if destination is not None else None

        def apply(data: dict[str, Any]) -> dict[str, Any]:
            row = _find_record(data, rid, epoch)
            delivery = row.setdefault("delivery", {})
            state = delivery.get("state", "not_requested")
            if state != "not_requested" and not (retry and state == "rejected"):
                raise ReminderConflict(
                    f"Delivery for reminder {rid} at epoch {epoch} is already {state}"
                )
            delivery["state"] = "reserved"
            delivery["reserved_at"] = stamp
            delivery["destination"] = dest
            delivery["post_check"] = None
            delivery["turn"] = None
            delivery["last_attempt_at"] = stamp
            delivery["attempts"] = int(delivery.get("attempts") or 0) + 1
            delivery["last_error"] = None
            row["updated_at"] = stamp
            return row

        return self.mutate(apply)

    def finalize_delivery(
        self,
        rid: str,
        epoch: int,
        *,
        outcome: str,
        post_check: str = "unverified",
        turn: str | None = None,
        error: str | None = None,
        now: datetime | float | None = None,
    ) -> dict[str, Any]:
        """Finish a reserved send against its original epoch, even if superseded."""
        if outcome not in {"confirmed", "rejected", "unknown"}:
            raise ReminderError(f"Invalid delivery outcome {outcome!r}")
        if post_check not in {"matched", "mismatch", "unverified"}:
            raise ReminderError(f"Invalid delivery post_check {post_check!r}")
        stamp = _iso_now(now)

        def apply(data: dict[str, Any]) -> dict[str, Any]:
            row = _find_record(data, rid, epoch)
            delivery = row.setdefault("delivery", {})
            delivery["state"] = outcome
            delivery["post_check"] = post_check
            delivery["turn"] = turn
            delivery["last_attempt_at"] = stamp
            if error:
                delivery["last_error"] = str(error)
            elif outcome == "confirmed":
                delivery["last_error"] = None
                delivery["delivered_revision"] = row["condition_revision"]
            row["updated_at"] = stamp
            return row

        return self.mutate(apply)

    def record_delivery(
        self,
        rid: str,
        epoch: int,
        *,
        ok: bool,
        error: str | None = None,
        now: datetime | float | None = None,
    ) -> dict[str, Any]:
        """Record a transport attempt without changing reminder identity or state."""
        stamp = _iso_now(now)

        def apply(data: dict[str, Any]) -> dict[str, Any]:
            row = _find_record(data, rid, epoch)
            delivery = row.setdefault("delivery", {})
            delivery["attempts"] = int(delivery.get("attempts") or 0) + 1
            delivery["last_attempt_at"] = stamp
            delivery["state"] = "confirmed" if ok else "rejected"
            delivery["post_check"] = "unverified"
            if ok:
                delivery["last_error"] = None
                delivery["delivered_revision"] = row["condition_revision"]
            else:
                delivery["last_error"] = str(error or "delivery failed")
            row["updated_at"] = stamp
            return row

        return self.mutate(apply)


def _find_record(data: Mapping[str, Any], rid: str, epoch: int) -> dict[str, Any]:
    for row in data["records"]:
        if row["id"] == rid and int(row["epoch"]) == int(epoch):
            return row
    raise ReminderError(f"Unknown reminder {rid!r} at epoch {epoch}")


def sync_reminders(
    project_root: str | Path,
    observations: Iterable[Mapping[str, Any]],
    *,
    now: datetime | float | None = None,
    host_qualified: bool = True,
) -> list[dict[str, Any]]:
    return ReminderStore(project_root, host_qualified=host_qualified).sync(
        observations, now=now
    )


def list_reminders(
    project_root: str | Path,
    *,
    recipient: str | Mapping[str, Any] | None = None,
    active_only: bool = False,
    scope: str | None = None,
) -> list[dict[str, Any]]:
    return ReminderStore(project_root, host_qualified=False).list(
        recipient=recipient, active_only=active_only, scope=scope
    )


def answer_reminder(
    project_root: str | Path,
    rid: str,
    epoch: int,
    *,
    responder: str,
    text: str,
    now: datetime | float | None = None,
    host_qualified: bool = True,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return ReminderStore(project_root, host_qualified=host_qualified).answer(
        rid, epoch, responder=responder, text=text, now=now, context=context
    )


def dismiss_reminder(
    project_root: str | Path,
    rid: str,
    epoch: int,
    *,
    actor: str,
    now: datetime | float | None = None,
    host_qualified: bool = True,
) -> dict[str, Any]:
    return ReminderStore(project_root, host_qualified=host_qualified).dismiss(
        rid, epoch, actor=actor, now=now
    )


def _parse_timestamp(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ReminderError(f"Invalid observation timestamp {value!r}") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    raise ReminderError("Observation requires a timestamp")


_IDLE_IDENTITY_FIELDS = (
    "child_address",
    "parent_address",
    "assignment",
    "core_host",
    "core_instance",
    "child_generation",
    "parent_generation",
)


def idle_transition_eligible(
    previous: Mapping[str, Any] | None,
    current: Mapping[str, Any],
    *,
    min_interval_seconds: float = IDLE_GRACE_SECONDS,
) -> bool:
    """Return True for two qualifying idle observations of the same exact child.

    ``current`` must be a normalized idle observation with status ``idle`` and
    the identity fields above plus ``observed_at``.  Live/unknown/finished rows
    never qualify, and a restart, reassignment, or parent replacement resets the
    grace window because all identity fields must match.
    """
    if previous is None or not isinstance(previous, Mapping):
        return False
    if not isinstance(current, Mapping):
        return False
    for obs in (previous, current):
        if obs.get("status") != "idle" or obs.get("eligible") is False:
            return False
        if obs.get("owned") is False or obs.get("owned") is None:
            return False
        if obs.get("completion_verified") is True:
            return False
    for field in _IDLE_IDENTITY_FIELDS:
        # Plan §3.2: a field mismatch means the child was replaced; equal values
        # (including equal empty values such as a binding without rpc identity)
        # are the same identity and must not block the grace window.
        if previous.get(field) != current.get(field):
            return False
    if min_interval_seconds < 0:
        raise ReminderError("min_interval_seconds cannot be negative")
    return (
        _parse_timestamp(current.get("observed_at"))
        - _parse_timestamp(previous.get("observed_at"))
        >= float(min_interval_seconds)
    )


def idle_observation(
    *,
    scope: str,
    subject: str,
    recipient: str | Mapping[str, Any],
    assignment: str,
    child_address: str,
    parent_address: str,
    core_host: str,
    core_instance: str,
    child_generation: int,
    parent_generation: int,
    observed_at: datetime | float | str,
    status: str = "idle",
    owned: bool = True,
    completion_verified: bool = False,
) -> dict[str, Any]:
    """Build an observation consumable by :func:`idle_transition_eligible`."""
    return {
        "scope": scope,
        "kind": "idle_child_check",
        "subject": subject,
        "recipient": recipient,
        "assignment": assignment,
        "child_address": child_address,
        "parent_address": parent_address,
        "core_host": core_host,
        "core_instance": core_instance,
        "child_generation": int(child_generation),
        "parent_generation": int(parent_generation),
        "observed_at": _iso_now(observed_at),
        "status": status,
        "owned": bool(owned),
        "completion_verified": bool(completion_verified),
    }


def build_idle_reminder_observation(
    *,
    scope: str,
    subject: str,
    recipient: str | Mapping[str, Any],
    assignment: str,
    child_address: str,
    parent_address: str,
    core_host: str,
    core_instance: str,
    child_generation: int,
    parent_generation: int,
    observed_at: datetime | float | str,
    status: str = "idle",
    owned: bool = True,
    completion_verified: bool = False,
    previous: Mapping[str, Any] | None = None,
    min_interval_seconds: float = IDLE_GRACE_SECONDS,
    telemetry: str = "authoritative",
    missing: bool = False,
) -> dict[str, Any]:
    """Build the ledger observation for an idle child only after the grace check.

    Observations that are not eligible carry an optional ``reason``; invalidating
    reasons supersede an active card for the slot, non-invalidating reasons
    change nothing, and an untagged ineligible observation keeps the legacy
    supersede.  This function performs no terminal I/O; callers must supply
    observations gathered from the exact Core parent/child identities.
    """
    current = idle_observation(
        scope=scope,
        subject=subject,
        recipient=recipient,
        assignment=assignment,
        child_address=child_address,
        parent_address=parent_address,
        core_host=core_host,
        core_instance=core_instance,
        child_generation=child_generation,
        parent_generation=parent_generation,
        observed_at=observed_at,
        status=status,
        owned=owned,
        completion_verified=completion_verified,
    )
    telemetry_ok = telemetry == "authoritative"
    replacement_fields = (
        "child_address",
        "child_generation",
        "parent_address",
        "parent_generation",
        "core_instance",
    )
    if not telemetry_ok:
        eligible, authoritative, reason = False, False, "telemetry_unavailable"
    elif missing:
        eligible, authoritative, reason = False, True, "missing"
    elif status == "unknown":
        eligible, authoritative, reason = False, True, "status_unknown"
    elif owned is not True:
        eligible, authoritative, reason = False, True, "unowned"
    elif completion_verified:
        eligible, authoritative, reason = False, True, "completion_verified"
    elif isinstance(previous, Mapping) and any(
        previous.get(field) != current.get(field) for field in replacement_fields
    ):
        eligible, authoritative, reason = False, True, "replaced"
    elif isinstance(previous, Mapping) and any(
        previous.get(field) != current.get(field)
        for field in ("assignment", "core_host")
    ):
        eligible, authoritative, reason = False, True, "identity_changed"
    elif status != "idle":
        eligible, authoritative, reason = False, True, "not_idle"
    elif idle_transition_eligible(
        previous, current, min_interval_seconds=min_interval_seconds
    ):
        eligible, authoritative, reason = True, True, None
    else:
        eligible, authoritative, reason = False, True, "grace_pending"
    revision = _canonical(
        {
            "assignment": assignment,
            "child_address": child_address,
            "parent_address": parent_address,
            "core_host": core_host,
            "core_instance": core_instance,
            "child_generation": int(child_generation),
            "parent_generation": int(parent_generation),
            "status": status,
            "owned": bool(owned),
            "completion_verified": bool(completion_verified),
        }
    )
    return {
        "scope": scope,
        "kind": "idle_child_check",
        "subject": subject,
        "recipient": recipient,
        "condition_revision": revision,
        "eligible": eligible,
        "authoritative": telemetry_ok,
        "reason": reason,
        "observations": {
            "current": current,
            "previous": dict(previous) if isinstance(previous, Mapping) else None,
        },
    }


def build_task_finished_observation(
    *,
    scope: str,
    run_id: str,
    recipient: str | Mapping[str, Any],
    completion_digest: str,
    owned_children: Iterable[str],
    completion_verified: bool,
    cleanup_remaining: bool = True,
) -> dict[str, Any]:
    """Create the post-reconciliation AiHead task-finished reminder observation.

    Completion is supplied only after the parent has verified the exact report.
    Task completion is not inferred from terminal exit, idle status, or the mere
    presence of a report artifact.
    """
    children = sorted({str(child) for child in owned_children if str(child).strip()})
    revision = _canonical(
        {
            "run_id": str(run_id),
            "completion_digest": str(completion_digest),
            "owned_children": children,
            "cleanup_remaining": bool(cleanup_remaining),
        }
    )
    task_generation = hashlib.sha256(
        _canonical({"run_id": str(run_id), "completion_digest": str(completion_digest)}).encode(
            "utf-8"
        )
    ).hexdigest()
    return {
        "scope": scope,
        "kind": "task_finished",
        "subject": f"task:{run_id}:{task_generation}",
        "recipient": recipient,
        "condition_revision": revision,
        "eligible": bool(completion_verified),
        "authoritative": True,
        "reason": None if completion_verified else "completion_unverified",
        "observations": {
            "run_id": str(run_id),
            "task_generation": task_generation,
            "completion_digest": str(completion_digest),
            "owned_children": children,
            "cleanup_remaining": bool(cleanup_remaining) and bool(children),
            "compact_suggestion": "manual",
        },
    }
