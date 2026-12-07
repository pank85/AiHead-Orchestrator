"""Distinct fail-closed diagnostics for the local pin authority.

Codes are stable. None of them authorizes a launch, a pin grant from a file,
or a fallback to generated claims.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional


class AuthorityError(Exception):
    """Fail closed. The service does not launch, retry, or substitute a claim."""

    def __init__(self, code: str, message: str, *, details: Optional[Mapping[str, Any]] = None):
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "ok": False,
            "code": self.code,
            "message": self.message,
            "authority_launches": False,
            "claims_are_pin_authority": False,
            "bearer_receipt": None,
        }
        if self.details:
            body["details"] = self.details
        return body


def unsupported_platform() -> AuthorityError:
    return AuthorityError(
        "unsupported_platform",
        "Pin authority is Linux-only. Other platforms are unsupported and fail closed.",
    )


def isolation_not_configured(reason: str) -> AuthorityError:
    return AuthorityError(
        "isolation_not_configured",
        "Peer isolation is not configured. Pin-bearing managed dispatch stays disabled. " + reason,
    )


def peer_rejected(reason: str) -> AuthorityError:
    return AuthorityError(
        "peer_rejected",
        "Unix peer credentials do not match the endpoint principal. " + reason,
    )


def wrong_endpoint(op: str, endpoint: str) -> AuthorityError:
    return AuthorityError(
        "operation_not_on_endpoint",
        f"{op} is not available on the {endpoint} endpoint.",
        details={"op": op, "endpoint": endpoint},
    )


def malformed(message: str) -> AuthorityError:
    return AuthorityError("malformed_request", message)


def missing_record(message: str) -> AuthorityError:
    return AuthorityError("missing_record", message)


def corrupt_record(message: str) -> AuthorityError:
    return AuthorityError(
        "corrupt_record",
        message + " No automatic rebuild, backfill, or file fallback.",
    )


def revoked(message: str) -> AuthorityError:
    return AuthorityError("revoked", message)


def digest_mismatch(message: str) -> AuthorityError:
    return AuthorityError(
        "digest_mismatch",
        message + " A matching label is not a substitute.",
    )


def binding_mismatch(message: str) -> AuthorityError:
    return AuthorityError(
        "binding_mismatch",
        message + " The request fields are not the authority binding.",
    )


def approval_not_bound(message: str) -> AuthorityError:
    return AuthorityError("approval_not_bound", message)


def decision_not_displayed(message: str) -> AuthorityError:
    return AuthorityError("decision_not_displayed", message)


def stale_revision(message: str) -> AuthorityError:
    return AuthorityError(
        "stale_revision",
        message + " Approvals do not transfer to a new revision.",
    )


def not_grandfathered() -> AuthorityError:
    return AuthorityError(
        "not_grandfathered",
        "Old file-only runs are not pin authority. Re-enroll and approve. No backfill.",
    )


def unresolved_attempt(message: str) -> AuthorityError:
    return AuthorityError(
        "unresolved_attempt",
        message + " No duplicate reservation and no launch.",
    )


def ambiguous_held(message: str) -> AuthorityError:
    return AuthorityError(
        "ambiguous_attempt_held",
        message + " Held for operator intervention. The authority does not launch.",
    )


def uncertain_recovery(message: str) -> AuthorityError:
    return AuthorityError(
        "uncertain_recovery",
        message + " No automatic retry and no exactly-once claim.",
    )


def binding_unavailable(message: str) -> AuthorityError:
    return AuthorityError(
        "binding_unavailable",
        message
        + " Current legality can block a consumer, but this service will not alter the binding.",
    )


def does_not_launch(op: str) -> AuthorityError:
    return AuthorityError(
        "service_does_not_launch",
        (
            f"{op} is refused. This service does not launch workers, "
            "spawn agents, or execute commands."
        ),
        details={"op": op, "authority_launches": False},
    )


def generated_label_rejected(message: str) -> AuthorityError:
    return AuthorityError(
        "generated_label_rejected",
        (
            message
            + " A task assignment, serialized label, CLI flag, or approval digest is not a pin."
        ),
    )


def serialized_claim_rejected() -> AuthorityError:
    return AuthorityError(
        "serialized_claim_rejected",
        (
            "A serialized claim or matching digest is not pin authority. "
            "Look up the authority-owned record."
        ),
    )


def authority_unavailable(message: str) -> AuthorityError:
    return AuthorityError(
        "authority_unavailable",
        message + " No fallback to files, generated claims, or unpinned pin exceptions.",
    )
