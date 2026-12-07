"""Control and runtime operations. No worker launch and no command execution.

Wire JSON is a descriptor. It is not ``VerifiedAuthorityEvidence``. Only a row
this process read from its own ledger may be passed to
``establish_verified_authority_evidence``.
"""

from __future__ import annotations

import json
import secrets
import threading
from typing import Any, Mapping, Optional, Sequence

from herdr_master.core.catalog import CatalogError
from herdr_master.core.selection_policy import NON_PIN_AUTHORITIES, is_trusted_pin_source
from herdr_master.pin_authority.errors import (
    ambiguous_held,
    approval_not_bound,
    binding_mismatch,
    binding_unavailable,
    corrupt_record,
    decision_not_displayed,
    digest_mismatch,
    does_not_launch,
    generated_label_rejected,
    malformed,
    missing_record,
    not_grandfathered,
    revoked,
    stale_revision,
    uncertain_recovery,
    unresolved_attempt,
)
from herdr_master.pin_authority.ledger import (
    Ledger,
    audit,
    fetch_enrollment,
    latest_revision,
    unresolved_attempts,
    utc_now,
)
from herdr_master.pin_authority.peer import PeerPrincipal, reject_if_not_principal
from herdr_master.pin_authority.provisioning import ENROLLMENT_SCHEMA, REFUSED_OPS
from herdr_master.pipeline.squad import (
    EffortPinRecord,
    WorkerFixedRecord,
    authority_assignment_evidence,
    authority_comparison_payload,
    authority_evidence_from_serialized_claim,
    canonical_contract_digest,
    canonical_contract_json,
    establish_verified_authority_evidence,
    validated_frozen_eligibility,
)

_ROLES = ("scout", "architect", "reviewer")
_TASK_ROLES = _ROLES + ("worker",)
_HEX = frozenset("0123456789abcdef")

CONTROL_OPS = frozenset(
    {
        "enroll",
        "revise_enrollment",
        "approval_preview",
        "approval_commit",
        "revoke",
        "confirm_non_launch",
        "record_backend_identity",
        "query",
        "recovery_status",
    }
)
RUNTIME_OPS = frozenset(
    {
        "query_contract",
        "verify_reserve",
        "verify_approved_task",
        "observe_backend_identity",
        "report_ambiguous",
    }
)


class PinAuthority:
    """Ledger-backed API. The lock covers the transaction, then the caller acks."""

    def __init__(self, ledger: Ledger):
        self.ledger = ledger
        self._lock = threading.Lock()

    def handle(
        self,
        endpoint: str,
        peer: PeerPrincipal,
        request: Mapping[str, Any],
    ) -> dict[str, Any]:
        reject_if_not_principal(peer)
        if not isinstance(request, Mapping):
            raise malformed("Request must be an object.")
        op = request.get("op")
        if not isinstance(op, str) or not op:
            raise malformed("Request op must be a string.")
        if op in REFUSED_OPS:
            raise does_not_launch(op)
        payload = request.get("payload", {})
        if not isinstance(payload, Mapping):
            raise malformed("Request payload must be an object.")
        self._require_endpoint(endpoint, op)
        with self._lock:
            self.ledger.require_healthy()
            if op == "enroll":
                return self._enroll(peer, payload, supersedes=None)
            if op == "revise_enrollment":
                return self._revise(peer, payload)
            if op == "approval_preview":
                return self._preview(peer, payload)
            if op == "approval_commit":
                return self._commit(peer, payload)
            if op == "revoke":
                return self._revoke(peer, payload)
            if op == "confirm_non_launch":
                return self._confirm_non_launch(peer, payload)
            if op == "record_backend_identity":
                return self._record_identity(peer, payload, control=True)
            if op == "query":
                return self._query(payload, runtime=False)
            if op == "recovery_status":
                return self._recovery_status()
            if op == "query_contract":
                return self._query(payload, runtime=True)
            if op == "verify_reserve":
                return self._reserve(peer, payload)
            if op == "verify_approved_task":
                return self._verify_approved_task(payload)
            if op == "observe_backend_identity":
                return self._record_identity(peer, payload, control=False)
            if op == "report_ambiguous":
                return self._report_ambiguous(peer, payload)
        raise malformed(f"Unknown operation {op}.")

    def lookup_evidence(self, run_id: str, revision: int) -> Any:
        """In-process ledger lookup. Do not pass a socket payload to this."""
        with self._lock:
            self.ledger.require_healthy()
            row = self._owned_row(run_id, revision)
            return self._evidence_from_owned_row(row)

    def _require_endpoint(self, endpoint: str, op: str) -> None:
        from herdr_master.pin_authority.errors import wrong_endpoint

        if endpoint == "control" and op in CONTROL_OPS:
            return
        if endpoint == "runtime" and op in RUNTIME_OPS:
            return
        raise wrong_endpoint(op, endpoint)

    def _enroll(
        self,
        peer: PeerPrincipal,
        payload: Mapping[str, Any],
        *,
        supersedes: Optional[tuple[str, int]],
    ) -> dict[str, Any]:
        if payload.get("grandfather") or payload.get("backfill") or payload.get("import_legacy"):
            raise not_grandfathered()
        if "run_id" in payload or "approval_digest" in payload:
            raise generated_label_rejected(
                "Enrollment does not accept a caller run id or approval digest."
            )
        run_id = secrets.token_hex(32)
        revision = 1
        if supersedes is not None:
            run_id, previous = supersedes
            revision = previous + 1
        evidence, stored = _validate_enrollment(run_id, payload)
        comparison = authority_comparison_payload(evidence)
        stored["comparison"] = comparison
        text = canonical_contract_json(stored)
        digest = canonical_contract_digest(comparison)
        now = utc_now()
        with self.ledger.transaction() as conn:
            if supersedes is not None:
                self._supersede(conn, run_id, revision - 1, peer.uid)
            conn.execute(
                """
                INSERT INTO enrollments(
                    run_id, revision, payload_json, contract_digest, state, peer_uid, created_at
                ) VALUES (?, ?, ?, ?, 'active', ?, ?)
                """,
                (run_id, revision, text, digest, peer.uid, now),
            )
            audit(conn, "enroll", canonical_contract_json({"run_id": run_id, "revision": revision}))
        return {
            "ok": True,
            "code": "enrolled",
            "run_id": run_id,
            "revision": revision,
            "contract_digest": digest,
            "frozen_content_digest": evidence.frozen_content_digest,
            "authority_launches": False,
            "approval_bound": False,
            "wire_payload_is_live_evidence": False,
            "bearer_receipt": None,
        }

    def _revise(self, peer: PeerPrincipal, payload: Mapping[str, Any]) -> dict[str, Any]:
        run_id = _token(payload.get("run_id"), "run_id")
        previous = _int(payload.get("expected_revision"), "expected_revision")
        body = payload.get("enrollment")
        if not isinstance(body, Mapping):
            raise malformed("revise_enrollment requires an enrollment object.")
        with self.ledger.transaction() as conn:
            row = fetch_enrollment(conn, run_id, previous)
            if row is None:
                raise missing_record(f"No enrollment {run_id} revision {previous}.")
            if row["state"] != "active":
                raise stale_revision(f"Revision {previous} is {row['state']}.")
            latest = latest_revision(conn, run_id)
            if latest != previous:
                raise stale_revision(f"Latest revision is {latest}, not {previous}.")
        return self._enroll(peer, body, supersedes=(run_id, previous))

    def _preview(self, peer: PeerPrincipal, payload: Mapping[str, Any]) -> dict[str, Any]:
        del peer
        run_id = _token(payload.get("run_id"), "run_id")
        revision = _int(payload.get("revision"), "revision")
        digests = _approval_digests(payload)
        tasks = payload.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            raise malformed("Approval preview requires the exact task list to display.")
        attestation = payload.get("external_attestation_ref")
        if attestation is not None and not isinstance(attestation, str):
            raise malformed("external_attestation_ref must be a string when present.")
        with self.ledger.transaction() as conn:
            row = self._owned_row_tx(conn, run_id, revision)
            evidence = self._evidence_from_owned_row(row)
            eligibility = _row_eligibility(row, evidence)
            display_tasks = [_checked_task(evidence, item) for item in tasks]
            if len({item["task_id"] for item in display_tasks}) != len(display_tasks):
                raise malformed("Approval task IDs must be unique.")
            display = _display(evidence, display_tasks, digests, attestation)
            display["eligibility_digest"] = canonical_contract_digest(eligibility)
            display["frozen_content_digest"] = evidence.frozen_content_digest
            display_json = canonical_contract_json(display)
            preview_id = secrets.token_hex(16)
            conn.execute(
                """
                INSERT INTO approval_previews(
                    preview_id, run_id, revision, display_json, display_digest,
                    request_json, state, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    preview_id,
                    run_id,
                    revision,
                    display_json,
                    canonical_contract_digest(display),
                    canonical_contract_json(
                        {
                            "tasks": display_tasks,
                            "digests": digests,
                            "external_attestation_ref": attestation,
                        }
                    ),
                    utc_now(),
                ),
            )
            audit(conn, "approval_preview", canonical_contract_json({"preview_id": preview_id}))
        return {
            "ok": True,
            "code": "decision_displayed",
            "preview_id": preview_id,
            "display": json.loads(display_json),
            "display_digest": canonical_contract_digest(display),
            "recorded": False,
            "external_attestation_is_identity": False,
            "authority_launches": False,
            "bearer_receipt": None,
        }

    def _commit(self, peer: PeerPrincipal, payload: Mapping[str, Any]) -> dict[str, Any]:
        preview_id = _token(payload.get("preview_id"), "preview_id")
        seen = _digest(payload.get("display_digest"), "display_digest")
        with self.ledger.transaction() as conn:
            preview = conn.execute(
                "SELECT * FROM approval_previews WHERE preview_id = ?",
                (preview_id,),
            ).fetchone()
            if preview is None:
                raise decision_not_displayed("No preview exists for this commit.")
            if preview["state"] != "pending":
                raise decision_not_displayed(f"Preview is {preview['state']}, not pending.")
            if preview["display_digest"] != seen:
                raise decision_not_displayed(
                    "Commit digest does not match the displayed decision. Not recorded."
                )
            row = self._owned_row_tx(conn, preview["run_id"], int(preview["revision"]))
            evidence = self._evidence_from_owned_row(row)
            eligibility = _row_eligibility(row, evidence)
            preview_display = json.loads(preview["display_json"])
            if (
                canonical_contract_digest(preview_display) != seen
                or preview_display.get("eligibility_digest")
                != canonical_contract_digest(eligibility)
                or preview_display.get("frozen_content_digest") != evidence.frozen_content_digest
            ):
                raise digest_mismatch("Approval preview does not bind enrolled eligibility.")
            if row["state"] != "active":
                raise stale_revision("Enrollment changed after display. Preview is stale.")
            approval_id = secrets.token_hex(16)
            request = json.loads(preview["request_json"])
            digests = request["digests"]
            conn.execute(
                """
                INSERT INTO approvals(
                    approval_id, run_id, revision, preview_id, manifest_digest,
                    snapshot_digest, run_policy_digest, display_digest, display_json,
                    external_attestation_ref, state, peer_uid, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'bound', ?, ?)
                """,
                (
                    approval_id,
                    preview["run_id"],
                    preview["revision"],
                    preview_id,
                    digests["manifest_digest"],
                    digests["snapshot_digest"],
                    digests["run_policy_digest"],
                    preview["display_digest"],
                    preview["display_json"],
                    request.get("external_attestation_ref"),
                    peer.uid,
                    utc_now(),
                ),
            )
            conn.execute(
                "UPDATE approval_previews SET state = 'committed' WHERE preview_id = ?",
                (preview_id,),
            )
            audit(conn, "approval_commit", canonical_contract_json({"approval_id": approval_id}))
        return {
            "ok": True,
            "code": "approval_bound",
            "approval_id": approval_id,
            "run_id": preview["run_id"],
            "revision": int(preview["revision"]),
            "transfers_to_other_revisions": False,
            "external_attestation_is_identity": False,
            "authority_launches": False,
            "bearer_receipt": None,
        }

    def _revoke(self, peer: PeerPrincipal, payload: Mapping[str, Any]) -> dict[str, Any]:
        run_id = _token(payload.get("run_id"), "run_id")
        revision = _int(payload.get("revision"), "revision")
        with self.ledger.transaction() as conn:
            row = fetch_enrollment(conn, run_id, revision)
            if row is None:
                raise missing_record(f"No enrollment {run_id} revision {revision}.")
            if row["state"] == "revoked":
                raise revoked("Enrollment revision is already revoked.")
            conn.execute(
                "UPDATE enrollments SET state = 'revoked' WHERE run_id = ? AND revision = ?",
                (run_id, revision),
            )
            conn.execute(
                """
                UPDATE approvals SET state = 'revoked'
                WHERE run_id = ? AND revision = ? AND state = 'bound'
                """,
                (run_id, revision),
            )
            conn.execute(
                """
                UPDATE approval_previews SET state = 'invalidated'
                WHERE run_id = ? AND revision = ? AND state = 'pending'
                """,
                (run_id, revision),
            )
            self._hold_open_attempts(conn, run_id, revision, peer.uid)
            audit(conn, "revoke", canonical_contract_json({"run_id": run_id, "revision": revision}))
        return {
            "ok": True,
            "code": "revoked",
            "run_id": run_id,
            "revision": revision,
            "authority_launches": False,
            "ledger_deleted": False,
        }

    def _reserve(self, peer: PeerPrincipal, payload: Mapping[str, Any]) -> dict[str, Any]:
        run_id = _token(payload.get("run_id"), "run_id")
        revision = _int(payload.get("revision"), "revision")
        task_id = _token(payload.get("task_id"), "task_id")
        task_digest = _digest(payload.get("task_digest"), "task_digest")
        requested = _match_fields(payload)
        with self.ledger.transaction() as conn:
            approval, task = self._verify_task_tx(
                conn, payload, run_id, revision, task_id, task_digest, requested
            )
            prior = conn.execute(
                "SELECT * FROM attempts WHERE run_id = ? AND task_id = ? "
                "AND revision != ? AND state != 'confirmed_non_launch'",
                (run_id, task_id, revision),
            ).fetchall()
            if prior:
                raise uncertain_recovery(
                    "A prior revision has an unresolved or accepted external effect. "
                    "Control reconciliation is required; no new reservation. "
                    f"Attempt {prior[0]['attempt_id']}."
                )
            existing = conn.execute(
                "SELECT * FROM attempts WHERE run_id = ? AND revision = ? "
                "AND task_id = ? AND state != 'confirmed_non_launch' ORDER BY created_at",
                (run_id, revision, task_id),
            ).fetchall()
            known = {
                "reserved",
                "held_ambiguous",
                "uncertain",
                "accepted_observed",
                "superseded_hold",
                "invalidated",
            }
            if any(row["state"] not in known for row in existing):
                raise uncertain_recovery("Unknown attempt state; reservation refused.")
            for attempt in existing:
                if (
                    attempt["task_digest"] != task_digest
                    or attempt["approval_id"] != approval["approval_id"]
                    or json.loads(attempt["binding_json"]) != task["binding"]
                ):
                    raise uncertain_recovery(
                        "Existing attempt belongs to a different approval or binding. Held."
                    )
            resume = _existing_attempt_decision(existing)
            if resume is not None:
                resume.update(
                    {
                        "worker_list_eligibility": task["worker_list_eligibility"],
                        "pin_exceptions": task["pin_exceptions"],
                        "applied_effort": task["applied_effort"],
                        "frozen_eligibility": task["frozen_eligibility"],
                        "eligibility_digest": task["eligibility_digest"],
                    }
                )
                return resume
            attempt_id = secrets.token_hex(16)
            now = utc_now()
            binding = canonical_contract_json(task["binding"])
            conn.execute(
                """
                INSERT INTO attempts(
                    attempt_id, run_id, revision, task_id, task_digest, approval_id,
                    binding_json, state, backend_identity, peer_uid, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'reserved', NULL, ?, ?, ?)
                """,
                (
                    attempt_id,
                    run_id,
                    revision,
                    task_id,
                    task_digest,
                    approval["approval_id"],
                    binding,
                    peer.uid,
                    now,
                    now,
                ),
            )
            audit(conn, "reserve", canonical_contract_json({"attempt_id": attempt_id}))
        return {
            "ok": True,
            "code": "reserved",
            "attempt_id": attempt_id,
            "reservation_is_launch": False,
            "authority_launches": False,
            "action": "do_not_treat_as_launch",
            "binding": task["binding"],
            "pin_exceptions": task["pin_exceptions"],
            "worker_list_eligibility": task["worker_list_eligibility"],
            "applied_effort": task["applied_effort"],
            "frozen_eligibility": task["frozen_eligibility"],
            "eligibility_digest": task["eligibility_digest"],
            "binding_source": "authority_approval_row",
            "exception_source": "authority_approval_row",
            "request_fields_are_not_the_binding": True,
            "bearer_receipt": None,
            "exactly_once": False,
        }

    def _verify_task_tx(
        self,
        conn: Any,
        payload: Mapping[str, Any],
        run_id: str,
        revision: int,
        task_id: str,
        task_digest: str,
        requested: Mapping[str, str],
    ) -> tuple[Any, dict[str, Any]]:
        row = self._owned_row_tx(conn, run_id, revision)
        evidence = self._evidence_from_owned_row(row)
        eligibility = _row_eligibility(row, evidence)
        _match_enrollment(evidence, requested)
        if canonical_contract_digest(task_binding(payload)) != task_digest:
            raise digest_mismatch("task_digest does not match canonical task binding.")
        approval, task = self._bound_task(conn, run_id, revision, task_id, task_digest, requested)
        if canonical_contract_digest(task_binding(task)) != task_digest:
            raise corrupt_record("Approved task digest does not match its stored binding.")
        display = json.loads(approval["display_json"])
        if (
            display.get("eligibility_digest") != canonical_contract_digest(eligibility)
            or display.get("frozen_content_digest") != evidence.frozen_content_digest
        ):
            raise digest_mismatch("Approval does not bind enrolled eligibility.")
        task["frozen_eligibility"] = eligibility
        task["eligibility_digest"] = canonical_contract_digest(eligibility)
        return approval, task

    def _verify_approved_task(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        run_id = _token(payload.get("run_id"), "run_id")
        revision = _int(payload.get("revision"), "revision")
        task_id = _token(payload.get("task_id"), "task_id")
        task_digest = _digest(payload.get("task_digest"), "task_digest")
        requested = _match_fields(payload)
        with self.ledger.transaction() as conn:
            _, task = self._verify_task_tx(
                conn, payload, run_id, revision, task_id, task_digest, requested
            )
        return {
            "ok": True,
            "code": "approved_task_verified",
            "binding": task["binding"],
            "applied_effort": task["applied_effort"],
            "worker_list_eligibility": task["worker_list_eligibility"],
            "pin_exceptions": task["pin_exceptions"],
            "frozen_eligibility": task["frozen_eligibility"],
            "eligibility_digest": task["eligibility_digest"],
            "attempt_mutated": False,
            "reservation_is_launch": False,
            "bearer_receipt": None,
        }

    def _record_identity(
        self,
        peer: PeerPrincipal,
        payload: Mapping[str, Any],
        *,
        control: bool,
    ) -> dict[str, Any]:
        attempt_id = _token(payload.get("attempt_id"), "attempt_id")
        identity = _token(payload.get("backend_identity"), "backend_identity")
        with self.ledger.transaction() as conn:
            attempt = self._attempt(conn, attempt_id)
            if attempt["state"] == "accepted_observed":
                if attempt["backend_identity"] == identity:
                    return _resume_body(attempt)
                self._mark(conn, attempt_id, "uncertain", peer.uid, attempt["backend_identity"])
                raise uncertain_recovery(
                    "Backend identity conflicts with the accepted observation. Held."
                )
            if attempt["state"] != "reserved" and not (
                control
                and attempt["state"]
                in {"held_ambiguous", "uncertain", "superseded_hold", "invalidated"}
            ):
                raise uncertain_recovery(
                    (
                        f"Attempt is {attempt['state']}. Identity was not recorded "
                        "and nothing was launched."
                    )
                )
            if attempt["backend_identity"] is not None and attempt["backend_identity"] != identity:
                raise uncertain_recovery("Backend identity conflicts with the recorded identity.")
            enrollment = fetch_enrollment(conn, attempt["run_id"], attempt["revision"])
            active = enrollment is not None and enrollment["state"] == "active"
            state = "accepted_observed" if active else "superseded_hold"
            self._mark(conn, attempt_id, state, peer.uid, identity)
            audit(
                conn,
                "observe_identity",
                canonical_contract_json({"attempt_id": attempt_id, "control": control}),
            )
        return {
            "ok": True,
            "code": "identity_recorded",
            "attempt_id": attempt_id,
            "action": "resume_existing" if active else "hold_prior_revision",
            "backend_identity": identity,
            "authority_launches": False,
            "reservation_is_launch": False,
            "bearer_receipt": None,
        }

    def _report_ambiguous(self, peer: PeerPrincipal, payload: Mapping[str, Any]) -> dict[str, Any]:
        attempt_id = _token(payload.get("attempt_id"), "attempt_id")
        with self.ledger.transaction() as conn:
            attempt = self._attempt(conn, attempt_id)
            if attempt["state"] == "held_ambiguous":
                raise ambiguous_held("Attempt is already held. No duplicate reservation.")
            if attempt["state"] != "reserved":
                raise uncertain_recovery(
                    f"Attempt is {attempt['state']}. Ambiguous report did not change it."
                )
            self._mark(conn, attempt_id, "held_ambiguous", peer.uid, None)
        return {
            "ok": True,
            "code": "ambiguous_attempt_held",
            "attempt_id": attempt_id,
            "authority_launches": False,
            "retry_permitted": False,
        }

    def _confirm_non_launch(
        self, peer: PeerPrincipal, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        attempt_id = _token(payload.get("attempt_id"), "attempt_id")
        with self.ledger.transaction() as conn:
            attempt = self._attempt(conn, attempt_id)
            if attempt["state"] == "accepted_observed":
                raise ambiguous_held(
                    "A backend identity is already recorded. Confirming non-launch would hide it."
                )
            if attempt["backend_identity"] is not None:
                raise ambiguous_held("A backend identity exists; non-launch cannot be confirmed.")
            if attempt["state"] not in {
                "reserved",
                "held_ambiguous",
                "superseded_hold",
                "invalidated",
                "uncertain",
            }:
                raise uncertain_recovery(
                    f"Attempt is {attempt['state']}. Non-launch was not confirmed."
                )
            self._mark(conn, attempt_id, "confirmed_non_launch", peer.uid, None)
            audit(conn, "confirm_non_launch", canonical_contract_json({"attempt_id": attempt_id}))
        return {
            "ok": True,
            "code": "non_launch_confirmed",
            "attempt_id": attempt_id,
            "authority_launches": False,
            "new_attempt_permitted": False,
            "action": "recheck_all_attempts_and_approval",
            "this_call_did_not_reserve": True,
        }

    def _query(self, payload: Mapping[str, Any], *, runtime: bool) -> dict[str, Any]:
        run_id = _token(payload.get("run_id"), "run_id")
        revision = payload.get("revision")
        with self.ledger.transaction() as conn:
            if revision is None:
                revision = latest_revision(conn, run_id)
                if revision is None:
                    raise missing_record(f"No enrollment {run_id}.")
            else:
                revision = _int(revision, "revision")
            row = self._owned_row_tx(conn, run_id, revision)
            evidence = self._evidence_from_owned_row(row)
            eligibility = _row_eligibility(row, evidence)
            comparison = authority_comparison_payload(evidence)
            open_rows = conn.execute(
                """
                SELECT attempt_id, task_id, state FROM attempts
                WHERE run_id = ? AND revision = ? AND state IN (
                    'reserved', 'held_ambiguous', 'uncertain', 'superseded_hold', 'invalidated'
                )
                """,
                (run_id, revision),
            ).fetchall()
        return {
            "ok": True,
            "code": "contract",
            "runtime_may_enroll": False,
            "runtime_query": runtime,
            "comparison": comparison,
            "frozen_eligibility": eligibility,
            "eligibility_digest": canonical_contract_digest(eligibility),
            "frozen_content_digest": evidence.frozen_content_digest,
            "unresolved_attempts": [dict(row) for row in open_rows],
            "wire_payload_is_live_evidence": False,
            "do_not_call_establish_with_this_payload": True,
            "claims_are_pin_authority": False,
            "digest_is_pin_authority": False,
            "list_pin_affects_effort": False,
            "bearer_receipt": None,
            "authority_launches": False,
        }

    def _recovery_status(self) -> dict[str, Any]:
        with self.ledger.transaction() as conn:
            rows = list(unresolved_attempts(conn))
        return {
            "ok": True,
            "code": "recovery_status",
            "healthy": self.ledger.healthy,
            "unresolved_attempts": [_attempt_view(row) for row in rows],
            "automatic_retry": False,
            "authority_launches": False,
            "exactly_once_across_ambiguous_external_effect": False,
        }

    def _owned_row(self, run_id: str, revision: int) -> Any:
        with self.ledger.transaction() as conn:
            return self._owned_row_tx(conn, run_id, revision)

    def _owned_row_tx(self, conn: Any, run_id: str, revision: int) -> Any:
        row = fetch_enrollment(conn, run_id, revision)
        if row is None:
            raise missing_record(f"No enrollment {run_id} revision {revision}.")
        if row["state"] == "revoked":
            raise revoked(f"Enrollment {run_id} revision {revision} is revoked.")
        if row["state"] != "active":
            raise stale_revision(f"Enrollment {run_id} revision {revision} is {row['state']}.")
        return row

    def _evidence_from_owned_row(self, row: Any) -> Any:
        if row is None or "payload_json" not in row.keys():
            raise corrupt_record("Enrollment row is not an authority-owned ledger row.")
        try:
            stored = json.loads(row["payload_json"])
        except json.JSONDecodeError as exc:
            raise corrupt_record("Enrollment payload is not JSON.") from exc
        if not isinstance(stored, dict) or stored.get("enrollment_schema") != ENROLLMENT_SCHEMA:
            raise corrupt_record("Enrollment payload schema is not owned by this authority.")
        evidence = _establish_from_stored(stored)
        comparison = authority_comparison_payload(evidence)
        if canonical_contract_digest(comparison) != row["contract_digest"]:
            raise corrupt_record("Stored contract digest does not match the enrolled payload.")
        if evidence.frozen_content_digest != canonical_contract_digest(stored["frozen_content"]):
            raise corrupt_record("Stored frozen content does not match its enrolled digest.")
        _row_eligibility(row, evidence)
        return evidence

    def _bound_task(
        self,
        conn: Any,
        run_id: str,
        revision: int,
        task_id: str,
        task_digest: str,
        requested: Mapping[str, str],
    ) -> tuple[Any, dict[str, Any]]:
        approval = conn.execute(
            """
            SELECT * FROM approvals
            WHERE run_id = ? AND revision = ? AND state = 'bound'
            ORDER BY created_at DESC LIMIT 1
            """,
            (run_id, revision),
        ).fetchone()
        if approval is None:
            raise approval_not_bound(
                "This revision has no bound approval. Reservations are refused."
            )
        for key in ("manifest_digest", "snapshot_digest", "run_policy_digest"):
            if requested[key] != approval[key]:
                raise digest_mismatch(f"{key} does not match the bound approval.")
        display = json.loads(approval["display_json"])
        if canonical_contract_digest(display) != approval["display_digest"]:
            raise corrupt_record("Approval display digest does not match stored content.")
        task = next((item for item in display["tasks"] if item["task_id"] == task_id), None)
        if task is None:
            raise missing_record(
                "Task is not on the bound approval. Not resolved from the request."
            )
        if task["task_digest"] != task_digest:
            raise digest_mismatch("task_digest does not match the bound approval.")
        binding = task["binding"]
        if requested["kind"] != binding["kind"] or requested["model"] != binding["model"]:
            raise binding_mismatch("Requested kind or model does not match the approved binding.")
        if requested["role"] != task["role"]:
            raise binding_mismatch("Requested role does not match the approved task.")
        return approval, task

    def _attempt(self, conn: Any, attempt_id: str) -> Any:
        row = conn.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
        if row is None:
            raise missing_record(f"No attempt {attempt_id}.")
        return row

    def _mark(
        self,
        conn: Any,
        attempt_id: str,
        state: str,
        peer_uid: int,
        identity: Optional[str],
    ) -> None:
        conn.execute(
            """
            UPDATE attempts
            SET state = ?, backend_identity = ?, peer_uid = ?, updated_at = ?
            WHERE attempt_id = ?
            """,
            (state, identity, peer_uid, utc_now(), attempt_id),
        )

    def _supersede(self, conn: Any, run_id: str, revision: int, peer_uid: int) -> None:
        conn.execute(
            "UPDATE enrollments SET state = 'superseded' WHERE run_id = ? AND revision = ?",
            (run_id, revision),
        )
        conn.execute(
            """
            UPDATE approval_previews SET state = 'invalidated'
            WHERE run_id = ? AND revision = ? AND state = 'pending'
            """,
            (run_id, revision),
        )
        conn.execute(
            """
            UPDATE approvals SET state = 'superseded'
            WHERE run_id = ? AND revision = ? AND state = 'bound'
            """,
            (run_id, revision),
        )
        self._hold_open_attempts(conn, run_id, revision, peer_uid)

    def _hold_open_attempts(self, conn: Any, run_id: str, revision: int, peer_uid: int) -> None:
        conn.execute(
            """
            UPDATE attempts SET state = 'superseded_hold', updated_at = ?
            WHERE run_id = ? AND revision = ? AND state = 'reserved'
            """,
            (utc_now(), run_id, revision),
        )
        conn.execute(
            """
            UPDATE attempts SET state = 'superseded_hold', peer_uid = ?, updated_at = ?
            WHERE run_id = ? AND revision = ? AND state IN (
                'accepted_observed', 'held_ambiguous', 'uncertain'
            )
            """,
            (peer_uid, utc_now(), run_id, revision),
        )


def refuse_serialized_claim(claim: Any) -> None:
    """Published refusal. Socket JSON must not be promoted to live evidence."""
    authority_evidence_from_serialized_claim(claim)


def _row_eligibility(row: Any, evidence: Any) -> dict[str, Any]:
    try:
        stored = json.loads(row["payload_json"])
        content = stored["frozen_content"]
        eligibility = validated_frozen_eligibility(content)
        if (
            canonical_contract_digest(content) != evidence.frozen_content_digest
            or eligibility["mode"] != evidence.backend
            or (evidence.backend == "native" and eligibility["native_harness"] != evidence.host)
            or eligibility["agy_mode"] != evidence.agy_mode
            or eligibility["profile"] != evidence.profile
        ):
            raise ValueError("Eligibility does not match enrolled context or content.")
        return eligibility
    except (CatalogError, KeyError, TypeError, ValueError) as exc:
        raise corrupt_record(f"Invalid enrolled eligibility: {exc}") from exc


def _validate_enrollment(run_id: str, payload: Mapping[str, Any]) -> tuple[Any, dict[str, Any]]:
    frozen = payload.get("frozen_content")
    if not isinstance(frozen, Mapping):
        raise malformed("Enrollment requires frozen_content. A digest alone is not content.")
    try:
        eligibility = validated_frozen_eligibility(frozen)
        if (
            eligibility["mode"] != payload.get("backend")
            or (
                payload.get("backend") == "native"
                and eligibility["native_harness"] != _host(payload)
            )
            or eligibility["agy_mode"] != payload.get("agy_mode")
            or eligibility["profile"] != payload.get("profile")
        ):
            raise CatalogError("Frozen eligibility does not match enrollment context.")
    except CatalogError as exc:
        raise malformed(str(exc)) from exc
    frozen_digest = canonical_contract_digest(frozen)
    supplied = payload.get("frozen_content_digest")
    if supplied is not None and supplied != frozen_digest:
        raise digest_mismatch("Supplied frozen_content_digest does not match frozen_content.")
    effort_records = _effort_records(payload.get("effort_records"))
    fixed_variants = _fixed_variants(payload.get("fixed_variants"))
    model_pins = _model_pins(payload.get("model_pins"))
    try:
        evidence = establish_verified_authority_evidence(
            run_id=run_id,
            repository=_text(payload.get("repository"), "repository"),
            worktree=_text(payload.get("worktree"), "worktree"),
            backend=_text(payload.get("backend"), "backend"),
            host=_host(payload),
            agy_mode=_text(payload.get("agy_mode"), "agy_mode"),
            profile=_text(payload.get("profile"), "profile"),
            role_bindings=_role_bindings(payload.get("role_bindings")),
            worker_bindings=_worker_bindings(payload.get("worker_bindings")),
            pool_enabled=_pool_flags(payload.get("pool_enabled"), payload.get("worker_bindings")),
            frozen_content_digest=frozen_digest,
            model_pins=model_pins,
            effort_records=effort_records,
            fixed_variants=fixed_variants,
        )
    except CatalogError as exc:
        raise generated_label_rejected(str(exc)) from exc
    stored = {
        "enrollment_schema": ENROLLMENT_SCHEMA,
        "run_id": evidence.run_id,
        "repository": evidence.repository,
        "worktree": evidence.worktree,
        "backend": evidence.backend,
        "host": evidence.host,
        "agy_mode": evidence.agy_mode,
        "profile": evidence.profile,
        "role_bindings": {
            role: {"kind": kind, "model": model} for role, kind, model in evidence.role_bindings
        },
        "worker_bindings": [
            {"kind": kind, "model": model, "enabled": enabled, "order": order}
            for kind, model, enabled, order in evidence.worker_bindings
        ],
        "pool_enabled": list(evidence.pool_enabled),
        "frozen_content": frozen,
        "frozen_content_digest": evidence.frozen_content_digest,
        "model_pins": dict(evidence.model_pins),
        "effort_records": {
            role: {"source": source, "effort": effort}
            for role, source, effort in evidence.effort_records
        },
        "fixed_variants": [row.to_dict() for row in evidence.fixed_variants],
        "provenance_derived_from": "enrollment_inputs_only",
        "claims_are_pin_authority": False,
    }
    return evidence, stored


def _establish_from_stored(stored: Mapping[str, Any]) -> Any:
    efforts = {
        role: EffortPinRecord(item["source"], item["effort"])
        for role, item in stored.get("effort_records", {}).items()
    }
    fixed = tuple(
        WorkerFixedRecord(
            source=item["source"],
            kind=item["kind"],
            model=item["model"],
            encoded_fixed=bool(item["encoded_fixed"]),
            explicit_effort=item.get("explicit_effort"),
        )
        for item in stored.get("fixed_variants", ())
    )
    try:
        return establish_verified_authority_evidence(
            run_id=stored["run_id"],
            repository=stored["repository"],
            worktree=stored["worktree"],
            backend=stored["backend"],
            host=_host(stored),
            agy_mode=stored["agy_mode"],
            profile=stored["profile"],
            role_bindings=stored["role_bindings"],
            worker_bindings=stored["worker_bindings"],
            pool_enabled=stored["pool_enabled"],
            frozen_content_digest=stored["frozen_content_digest"],
            model_pins=stored.get("model_pins") or {},
            effort_records=efforts,
            fixed_variants=fixed,
        )
    except (CatalogError, KeyError, TypeError) as exc:
        raise corrupt_record(f"Owned enrollment cannot be reconstructed: {exc}") from exc


def _effort_records(raw: Any) -> dict[str, EffortPinRecord]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise malformed("effort_records must be an object of typed source and effort.")
    records: dict[str, EffortPinRecord] = {}
    for role, item in raw.items():
        if role not in _ROLES and role != "workers":
            raise generated_label_rejected(f"Unknown effort role {role}.")
        if not isinstance(item, Mapping):
            raise generated_label_rejected(f"{role} effort is not a typed record.")
        source = item.get("source")
        effort = item.get("effort")
        if not is_trusted_pin_source(source if isinstance(source, str) else None):
            raise generated_label_rejected(f"{role} effort source is not an operator/config pin.")
        if source in NON_PIN_AUTHORITIES:
            raise generated_label_rejected(f"{role} effort source is not pin authority.")
        if not isinstance(effort, str) or not effort:
            raise malformed(f"{role} effort is missing.")
        records[str(role)] = EffortPinRecord(source, effort)
    return records


def _fixed_variants(raw: Any) -> tuple[WorkerFixedRecord, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise malformed("fixed_variants must be a list.")
    rows: list[WorkerFixedRecord] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise generated_label_rejected("Fixed-variant evidence must be an object.")
        source = item.get("source")
        if not is_trusted_pin_source(source if isinstance(source, str) else None):
            raise generated_label_rejected("Fixed-variant source is not an operator/config pin.")
        if source in NON_PIN_AUTHORITIES:
            raise generated_label_rejected("Fixed-variant source is not pin authority.")
        encoded = item.get("encoded_fixed")
        effort = item.get("explicit_effort")
        if not isinstance(encoded, bool):
            raise malformed("encoded_fixed must be a boolean.")
        if effort is not None and not isinstance(effort, str):
            raise malformed("explicit_effort must be a string or null.")
        rows.append(
            WorkerFixedRecord(
                source=source,
                kind=_text(item.get("kind"), "fixed.kind"),
                model=_text(item.get("model"), "fixed.model"),
                encoded_fixed=encoded,
                explicit_effort=effort,
            )
        )
    return tuple(rows)


def _model_pins(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise malformed("model_pins must be an object.")
    pins: dict[str, str] = {}
    for key, source in raw.items():
        if not is_trusted_pin_source(source if isinstance(source, str) else None):
            raise generated_label_rejected(
                f"Model-list pin {key} is not an operator/config source."
            )
        if source in NON_PIN_AUTHORITIES:
            raise generated_label_rejected(f"Model-list pin {key} is not pin authority.")
        pins[str(key)] = source
    return pins


def _role_bindings(raw: Any) -> dict[str, dict[str, str]]:
    if not isinstance(raw, Mapping):
        raise malformed("role_bindings must be an object.")
    return {role: dict(raw[role]) for role in raw}


def _worker_bindings(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise malformed("worker_bindings must be a list.")
    return [dict(item) for item in raw]


def _pool_flags(raw: Any, workers: Any) -> list[bool]:
    if not isinstance(raw, list) or not all(isinstance(item, bool) for item in raw):
        raise malformed("pool_enabled must be a list of booleans of the same length as workers.")
    if not isinstance(workers, list) or len(raw) != len(workers):
        raise malformed("pool_enabled length must match worker_bindings.")
    return list(raw)


def _checked_task(evidence: Any, item: Any) -> dict[str, Any]:
    if not isinstance(item, Mapping):
        raise malformed("Each task must be an object.")
    role = item.get("role")
    if role not in _TASK_ROLES:
        raise malformed("Task role must be scout, architect, reviewer, or worker.")
    kind = _text(item.get("kind"), "task.kind")
    model = _text(item.get("model"), "task.model")
    task_id = _token(item.get("task_id"), "task_id")
    if "applied_effort" not in item:
        raise malformed("applied_effort must be explicitly present, including null.")
    applied = item.get("applied_effort")
    if applied is not None and not isinstance(applied, str):
        raise malformed("applied_effort must be a string or null.")
    task_digest = canonical_contract_digest(task_binding(item))
    supplied = item.get("task_digest")
    if supplied is not None and _digest(supplied, "task_digest") != task_digest:
        raise digest_mismatch("task_digest does not match canonical task binding.")
    if role == "worker":
        match = next(
            (row for row in evidence.worker_bindings if row[0] == kind and row[1] == model),
            None,
        )
        if match is None:
            raise binding_mismatch("Task worker binding is not in the enrollment.")
        if not match[2]:
            raise binding_unavailable(
                "Enrolled worker pool flag is disabled. Binding was not altered."
            )
        exemption = authority_assignment_evidence(evidence, kind=kind, model=model)
    else:
        match = next(
            (
                row
                for row in evidence.role_bindings
                if row[0] == role and row[1] == kind and row[2] == model
            ),
            None,
        )
        if match is None:
            raise binding_mismatch("Task role binding is not the enrolled binding.")
        exemption = {
            "encoded_fixed": False,
            "explicit_effort": None,
            "preserves_above_cap": False,
            "list_pin_affects_effort": False,
        }
    effort_key = role if role != "worker" else "workers"
    enrolled_effort = dict(evidence.effort_record_map()).get(effort_key)
    if enrolled_effort is not None and applied != enrolled_effort.effort:
        raise binding_mismatch("Displayed applied effort does not match the enrolled effort.")
    claimed = item.get("pin_exceptions") or {}
    if claimed and not isinstance(claimed, Mapping):
        raise malformed("pin_exceptions must be an object when present.")
    if claimed:
        _reject_unearned_exception(claimed, exemption, enrolled_effort)
    return {
        "task_id": task_id,
        "task_digest": task_digest,
        "role": role,
        "applied_effort": applied,
        "effort_exemption": bool(
            exemption.get("preserves_above_cap") or enrolled_effort is not None
        ),
        "list_pin_affects_effort": False,
        "worker_list_eligibility": {
            "pinned": role == "worker" and exemption.get("worker_list_pin") is not None,
            "source": exemption.get("worker_list_pin") if role == "worker" else None,
            "affects_effort": False,
        },
        "binding": {"kind": kind, "model": model},
        "pin_exceptions": {
            "worker_list_pin_affects_effort": False,
            "encoded_fixed": bool(exemption.get("encoded_fixed")),
            "explicit_effort": exemption.get("explicit_effort"),
            "enrolled_effort": None if enrolled_effort is None else enrolled_effort.effort,
        },
    }


def _reject_unearned_exception(
    claimed: Mapping[str, Any],
    exemption: Mapping[str, Any],
    enrolled_effort: Optional[EffortPinRecord],
) -> None:
    if claimed.get("list_pin_affects_effort") or claimed.get("worker_list_pin_affects_effort"):
        raise generated_label_rejected("A worker-list pin does not exempt effort.")
    if claimed.get("preserves_above_cap") and not exemption.get("preserves_above_cap"):
        raise generated_label_rejected("Claimed effort exemption is not enrolled.")
    claimed_effort = claimed.get("explicit_effort")
    if claimed_effort is not None and claimed_effort != exemption.get("explicit_effort"):
        raise generated_label_rejected("Claimed explicit effort is not the enrolled effort.")
    if claimed.get("effort") and (
        enrolled_effort is None or claimed.get("effort") != enrolled_effort.effort
    ):
        raise generated_label_rejected("Claimed role effort is not the enrolled effort.")


def _display(
    evidence: Any,
    tasks: list[dict[str, Any]],
    digests: Mapping[str, str],
    attestation: Optional[str],
) -> dict[str, Any]:
    return {
        "run_id": evidence.run_id,
        "revision_binding": "exact",
        "repository": evidence.repository,
        "worktree": evidence.worktree,
        "backend": evidence.backend,
        "host": evidence.host,
        "agy_mode": evidence.agy_mode,
        "profile": evidence.profile,
        "authority_owned_pins": {
            "model_list": evidence.model_pin_map(),
            "effort": {
                role: {"source": source, "effort": effort}
                for role, source, effort in evidence.effort_records
            },
            "fixed_variants": [row.to_dict() for row in evidence.fixed_variants],
            "list_pin_affects_effort": False,
        },
        "tasks": tasks,
        "manifest_digest": digests["manifest_digest"],
        "snapshot_digest": digests["snapshot_digest"],
        "run_policy_digest": digests["run_policy_digest"],
        "external_attestation_ref": attestation,
        "external_attestation_is_identity": False,
        "this_display_is_not_approval": True,
        "claims_are_pin_authority": False,
    }


def _existing_attempt_decision(rows: Sequence[Any]) -> Optional[dict[str, Any]]:
    for row in rows:
        if row["state"] == "held_ambiguous":
            raise ambiguous_held(f"Attempt {row['attempt_id']} is held. No duplicate reservation.")
        if row["state"] in {"uncertain", "superseded_hold", "invalidated"}:
            raise uncertain_recovery(
                f"Attempt {row['attempt_id']} is {row['state']}. No duplicate reservation."
            )
    accepted = [row for row in rows if row["state"] == "accepted_observed"]
    if accepted:
        return _resume_body(accepted[0])
    reserved = [row for row in rows if row["state"] == "reserved"]
    if reserved:
        raise unresolved_attempt(
            f"Attempt {reserved[0]['attempt_id']} is reserved and has no backend identity."
        )
    return None


def _resume_body(row: Any) -> dict[str, Any]:
    return {
        "ok": True,
        "code": "resume_existing",
        "attempt_id": row["attempt_id"],
        "action": "resume_existing",
        "backend_identity": row["backend_identity"],
        "binding": json.loads(row["binding_json"]),
        "binding_source": "authority_attempt_row",
        "authority_launches": False,
        "reservation_is_launch": False,
        "new_attempt_created": False,
        "bearer_receipt": None,
        "exactly_once": False,
    }


def _attempt_view(row: Any) -> dict[str, Any]:
    return {
        "attempt_id": row["attempt_id"],
        "run_id": row["run_id"],
        "revision": row["revision"],
        "task_id": row["task_id"],
        "state": row["state"],
        "backend_identity": row["backend_identity"],
    }


def _host(payload: Mapping[str, Any]) -> str:
    if "host" not in payload or not isinstance(payload["host"], str):
        raise malformed(
            "host must be explicitly present as a string; use empty only for non-native backends."
        )
    host = payload["host"]
    if host != host.strip() or (not host and payload.get("backend") == "native"):
        raise malformed("host must be normalized and native host must not be empty.")
    return host


def task_binding(item: Mapping[str, Any]) -> dict[str, Any]:
    if "applied_effort" not in item:
        raise malformed("applied_effort must be explicitly present, including null.")
    effort = item["applied_effort"]
    if effort is not None:
        effort = _text(effort, "applied_effort")
    binding = item.get("binding")
    source = binding if isinstance(binding, Mapping) else item
    return {
        "schema": 1,
        "task_id": _token(item.get("task_id"), "task_id"),
        "role": _text(item.get("role"), "role"),
        "kind": _text(source.get("kind"), "kind"),
        "model": _text(source.get("model"), "model"),
        "applied_effort": effort,
    }


def _match_enrollment(evidence: Any, requested: Mapping[str, str]) -> None:
    pairs = {
        "repository": evidence.repository,
        "worktree": evidence.worktree,
        "backend": evidence.backend,
        "host": evidence.host,
        "profile": evidence.profile,
        "agy_mode": evidence.agy_mode,
    }
    for key, expected in pairs.items():
        if requested[key] != expected:
            raise binding_mismatch(f"{key} does not match the enrolled record.")


def _match_fields(payload: Mapping[str, Any]) -> dict[str, str]:
    fields = {}
    for key in (
        "repository",
        "worktree",
        "backend",
        "host",
        "profile",
        "agy_mode",
        "kind",
        "model",
        "role",
    ):
        fields[key] = _host(payload) if key == "host" else _text(payload.get(key), key)
    for key in ("manifest_digest", "snapshot_digest", "run_policy_digest"):
        fields[key] = _digest(payload.get(key), key)
    return fields


def _approval_digests(payload: Mapping[str, Any]) -> dict[str, str]:
    return {
        key: _digest(payload.get(key), key)
        for key in ("manifest_digest", "snapshot_digest", "run_policy_digest")
    }


def _token(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(ch.isspace() for ch in value):
        raise malformed(f"{label} must be a non-empty token without whitespace.")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or value != value.strip() or not value.strip():
        raise malformed(f"{label} must be a non-empty string.")
    return value


def _int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise malformed(f"{label} must be an integer.")
    if value < 1:
        raise malformed(f"{label} must be positive.")
    return value


def _digest(value: Any, label: str) -> str:
    if not isinstance(value, str) or len(value) != 64 or any(ch not in _HEX for ch in value):
        raise digest_mismatch(f"{label} must be a lowercase SHA-256 hex digest.")
    return value
