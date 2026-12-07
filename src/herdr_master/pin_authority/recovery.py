"""Fail-closed recovery scan. This does not launch, retry, or repair a ledger."""

from __future__ import annotations

import json
from typing import Any

from herdr_master.pin_authority.ledger import Ledger, audit, unresolved_attempts, utc_now
from herdr_master.pin_authority.provisioning import deployment_assumptions


def scan(ledger: Ledger) -> dict[str, Any]:
    """Record that restart saw unresolved attempts. Do not change their state.

    A reserved attempt without a backend identity stays unresolved. An ambiguous
    attempt stays held. Nothing here is a launch.
    """
    if not ledger.healthy:
        return {
            "ok": False,
            "code": "corrupt_record",
            "message": ledger.recovery_note,
            "automatic_retry": False,
            "file_replaced": False,
            "authority_launches": False,
        }
    with ledger.transaction() as conn:
        rows = list(unresolved_attempts(conn))
        audit(
            conn,
            "recovery_scan",
            json.dumps(
                {
                    "at": utc_now(),
                    "unresolved": len(rows),
                    "automatic_retry": False,
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
    return {
        "ok": True,
        "code": "recovery_scan",
        "unresolved_attempts": len(rows),
        "automatic_retry": False,
        "reapproval_of_unchanged_run": False,
        "authority_launches": False,
        "exactly_once_across_ambiguous_external_effect": False,
        "assumptions": {
            "grandfather_file_runs": deployment_assumptions()["ledger"]["grandfather_file_runs"],
        },
    }
