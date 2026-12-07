"""Local Linux pin authority.

The socket response is not live pin evidence and not a bearer receipt. D and E
query this process; they do not promote the JSON with
``establish_verified_authority_evidence``. That constructor runs only after this
process reads its own ledger row.
"""

from herdr_master.pin_authority.errors import AuthorityError
from herdr_master.pin_authority.operations import (
    CONTROL_OPS,
    RUNTIME_OPS,
    PinAuthority,
    refuse_serialized_claim,
    task_binding,
)
from herdr_master.pin_authority.provisioning import (
    PROTOCOL_VERSION,
    deployment_assumptions,
)
from herdr_master.pipeline.squad import frozen_content_serialization_contract

__all__ = [
    "AuthorityError",
    "CONTROL_OPS",
    "PROTOCOL_VERSION",
    "PinAuthority",
    "RUNTIME_OPS",
    "deployment_assumptions",
    "published_interface",
    "refuse_serialized_claim",
    "task_binding",
]


def published_interface() -> dict:
    """Names and assumptions for D, E, and F. This call does not enroll or listen."""
    assumptions = deployment_assumptions()
    return {
        "protocol_version": PROTOCOL_VERSION,
        "transport": "AF_UNIX",
        "control_socket": assumptions["paths"]["control_socket"],
        "runtime_socket": assumptions["paths"]["runtime_socket"],
        "control_ops": sorted(CONTROL_OPS),
        "runtime_ops": sorted(RUNTIME_OPS),
        "refused": [
            "launch",
            "spawn",
            "exec",
            "grandfather",
            "mint_from_claim",
        ],
        "request": {"op": "string", "payload": "object"},
        "response_flags": {
            "authority_launches": False,
            "bearer_receipt": None,
            "wire_payload_is_live_evidence": False,
            "reservation_is_launch": False,
            "exactly_once_across_ambiguous_external_effect": False,
        },
        "in_process_lookup": "herdr_master.pin_authority.PinAuthority.lookup_evidence",
        "serialized_refusal": "herdr_master.pin_authority.refuse_serialized_claim",
        "comparison_serialization": frozen_content_serialization_contract()["canonical_json"],
        "consumers": {
            "must_query_authority": True,
            "must_use_returned_binding": True,
            "must_not_copy_proposed_task_fields": True,
            "must_not_pass_socket_json_to_establish": True,
        },
        "assumptions": assumptions,
    }
