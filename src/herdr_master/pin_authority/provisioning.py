"""Deployment assumptions. This module does not create users, units, or sockets.

Nothing here is applied by import. Staging must name the real accounts and
prove operator and runtime callers are disjoint before dispatch is enabled.
"""

from __future__ import annotations

from typing import Any

SERVICE_USER = "aihead-pin-authority"
OPERATOR_GROUP = "aihead-pin-operator"
RUNTIME_GROUP = "aihead-pin-runtime"
SERVICE_GROUP = "aihead-pin-authority"

LIBEXEC_DIR = "/usr/libexec/aihead-pin-authority"
INSTALLED_EXECUTABLE = "/usr/libexec/aihead-pin-authority/aihead-pin-authority"
UNIT_DIR = "/etc/systemd/system"
STATE_DIR = "/var/lib/aihead-pin-authority"
RUNTIME_DIR = "/run/aihead-pin-authority"
CONTROL_SOCKET_NAME = "control.sock"
RUNTIME_SOCKET_NAME = "runtime.sock"
LEDGER_NAME = "ledger.sqlite"

STATE_DIR_MODE = 0o700
LEDGER_MODE = 0o600
SOCKET_MODE = 0o660

PROTOCOL_VERSION = 1
ENROLLMENT_SCHEMA = 1

REFUSED_OPS = frozenset(
    {
        "launch",
        "spawn",
        "exec",
        "execute",
        "shell",
        "checkout",
        "git_checkout",
        "start_worker",
        "dispatch",
        "backfill",
        "import_file",
        "import_legacy",
        "grandfather",
        "approve_from_digest",
        "mint_from_claim",
    }
)


def deployment_assumptions() -> dict[str, Any]:
    """Precise assumptions for reviewers. Not a provisioning procedure to run."""
    return {
        "platform": "linux",
        "other_platforms": "unsupported_until_explicitly_designed",
        "applied_by_this_package": False,
        "creates_accounts": False,
        "starts_service": False,
        "listens_tcp": False,
        "executes_commands": False,
        "launches_workers": False,
        "principals": {
            "service_user": SERVICE_USER,
            "service_user_login": False,
            "operator_group": OPERATOR_GROUP,
            "operator_group_controller": "human",
            "runtime_group": RUNTIME_GROUP,
            "caller_groups_must_be_disjoint": True,
            "service_supplementary_groups": [OPERATOR_GROUP, RUNTIME_GROUP],
            "root_is_not_operator": True,
            "sudo_to_root_is_not_control": True,
            "peer_credential_not_approval_record_name": True,
        },
        "paths": {
            "code": LIBEXEC_DIR,
            "code_must_not_be_agent_writable_checkout": True,
            "units": UNIT_DIR,
            "state": STATE_DIR,
            "state_mode": oct(STATE_DIR_MODE),
            "ledger": f"{STATE_DIR}/{LEDGER_NAME}",
            "ledger_mode": oct(LEDGER_MODE),
            "runtime": RUNTIME_DIR,
            "runtime_mode": "0o711",
            "control_socket": f"{RUNTIME_DIR}/{CONTROL_SOCKET_NAME}",
            "runtime_socket": f"{RUNTIME_DIR}/{RUNTIME_SOCKET_NAME}",
            "socket_mode": oct(SOCKET_MODE),
        },
        "sockets": {
            "family": "AF_UNIX",
            "control_operations": [
                "enroll",
                "revise_enrollment",
                "approval_preview",
                "approval_commit",
                "revoke",
                "confirm_non_launch",
                "query",
                "recovery_status",
            ],
            "runtime_operations": [
                "query_contract",
                "verify_reserve",
                "verify_approved_task",
                "observe_backend_identity",
                "report_ambiguous",
            ],
            "runtime_has_control_operations": False,
            "per_request_peer_uid_check": True,
            "service_owned_listeners": True,
            "socket_activation": False,
        },
        "systemd": {
            "NoNewPrivileges": True,
            "RestrictAddressFamilies": "AF_UNIX",
            "writable_paths": [STATE_DIR, RUNTIME_DIR],
            "provider_secrets": False,
            "sudo_grant": False,
        },
        "ledger": {
            "engine": "sqlite",
            "synchronous": "FULL",
            "ack_after_commit": True,
            "reservation_is_launch": False,
            "exactly_once_across_ambiguous_external_effect": False,
            "corrupt_or_missing_record_fallback": False,
            "grandfather_file_runs": False,
        },
        "trust": {
            "ordinary_approval_create_output_is_identity": False,
            "digest_is_pin_authority": False,
            "claims_are_pin_authority": False,
            "list_pin_affects_effort": False,
            "bearer_receipt": None,
            "in_process_evidence_constructor": (
                "herdr_master.pipeline.squad.establish_verified_authority_evidence"
            ),
            "wire_payload_is_live_evidence": False,
            "consumers_must_query_this_authority": True,
        },
        "staging_must_confirm": [
            "actual account and group names and memberships",
            "operator and runtime callers are disjoint; service UID is denied as caller",
            (
                "workers cannot act as the operator via sudo, agent credentials, "
                "a writable launcher, or a delegated control channel"
            ),
            "installed artifact hashes and paths",
            "unit enablement is a separate approval",
            "if isolation is not achievable, do not enable pin-bearing managed dispatch",
        ],
    }
