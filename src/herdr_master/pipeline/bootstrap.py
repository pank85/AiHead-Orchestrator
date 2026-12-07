"""Canonical skill handoff. Python loads the skill body and appends context.

This module does not copy Scout, Architect, Coder, or Reviewer briefs and does
not claim that later pipeline phases have already run. Absent ``worktree`` and
``run_dir`` mean the skill performs its normal isolation step.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from herdr_master.core.skill_resources import load_skill_body

BOOTSTRAP_VERSION = 1
BOOTSTRAP_SENTINEL = "HERDR_MASTER_BOOTSTRAP_V1"

_REQUIRED = (
    "entrypoint",
    "intent",
    "origin_cwd",
    "session",
    "socket",
    "workspace_id",
    "owns_workspace",
)
_OPTIONAL = (
    "pane_id",
    "tab_id",
    "parent_pane_id",
    "squad",
    "allowed_coder_models",
    "models",
    "native_harness",
    "dangerously_skip_permissions",
    "worktree",
    "run_dir",
    "council",
    "ai_head",
    "config_path",
    "worker_mode",
    "ratings",
    "agy_mode",
    "selected_harness",
    "default_harness",
    # Frozen launch contract. Optional so older handoffs still load.
    # policy_digest is intentionally absent: it is task evidence, and
    # omitting it must not be read as permission to launch.
    "run_squad_path",
    "pin_provenance",
    "effort_pins",
    "policy",
    "effective_profile",
    "frozen_content",
    "frozen_content_digest",
    "pool_representation",
    "pool_digest",
    "provenance_payload",
    "provenance_digest",
    "operator_boundary_digest",
    "pin_authority",
    "claims_are_pin_authority",
    "boundary_claims",
    "assignment_contract",
    "worker_fixed_evidence",
    "role_launch",
    "trusted_snapshot",
    "external_approval",
    # One enrolled run reference. A digest or CLI flag is not this object.
    "frozen_run_reference",
    "enrolled_run_id",
    "enrolled_revision",
    "contract_digest",
    "downstream_handoff",
    "ordinary_cli_is_operator",
    "core_resolves_independently",
    "pin_exception_granted",
)


def _binding_dict(binding: Any) -> dict[str, Any]:
    if hasattr(binding, "model_dump"):
        d = binding.model_dump()
        if hasattr(d.get("kind"), "value"):
            d["kind"] = d["kind"].value
        if hasattr(d.get("effort"), "value"):
            d["effort"] = d["effort"].value
        return d
    elif isinstance(binding, dict):
        return dict(binding)
    return {"model": str(binding)}


def _format_council_data(council: Any) -> dict[str, Any]:
    """Format CouncilConfig for the bootstrap document.

    Formats member identities, bindings, and hard maximum of 5 rounds.
    """
    if hasattr(council, "coordinator") and hasattr(council, "members"):
        members = [_binding_dict(m) for m in council.members]
        coord = _binding_dict(council.coordinator)
        scout = _binding_dict(council.scout)
        return {
            "coordinator": coord,
            "scout": scout,
            "members": members,
            "max_rounds": 5,
        }
    elif isinstance(council, dict):
        res = dict(council)
        res.setdefault("max_rounds", 5)
        return res
    return council


_AI_HEAD_READY_INSTRUCTIONS = (
    "AiHead is available for autonomous technical decisions within delegated scope. "
    "Technical consultation uses correlated requests and structured JSON responses; discovery "
    "does not define an escalation route. A root asks the user for required approvals."
)
_AI_HEAD_BUSY_INSTRUCTIONS = (
    "AiHead is currently busy or unavailable. Do not consult AiHead; "
    "escalate decisions directly to the user."
)
_AI_HEAD_PARENT_INSTRUCTIONS = (
    "Discovery is informational. For questions, approvals, decisions, blockers and completion, "
    "contact only the exact direct parent from the first prompt. "
    "Never substitute an alternate route."
)


def _normalize_ai_head(
    ai_head: Any,
    *,
    parent_pane_id: str | None = None,
) -> dict[str, Any] | None:
    """Normalize AiHead (dict or model) into a block with readiness-aware instructions.

    Returns None when AiHead is absent or disabled.
    When ``parent_pane_id`` matches ``ai_head.pane_id``, the caller IS AiHead
    (whose status in Herdr is temporarily 'working' during the launch call),
    so AiHead is treated as ready/available and never marked busy/unavailable.
    """
    if ai_head is None:
        return None
    if isinstance(ai_head, dict):
        if not ai_head.get("enabled", False):
            return None
        res = dict(ai_head)
    else:
        if not getattr(ai_head, "enabled", False):
            return None
        res = ai_head.model_dump() if hasattr(ai_head, "model_dump") else dict(ai_head)

    head_pane = res.get("pane_id")
    if parent_pane_id and head_pane and str(head_pane) == str(parent_pane_id):
        res["status"] = "ready"
        res["busy"] = False
        res["reconciled"] = True

    unavailable = (
        res.get("status") in ("busy", "pending", "unavailable")
        or res.get("busy") is True
        or res.get("reconciled") is False
    )
    if parent_pane_id:
        res["instructions"] = _AI_HEAD_PARENT_INSTRUCTIONS
        if head_pane == parent_pane_id:
            res["instructions"] = (
                "AiHead is available for autonomous technical decisions as your direct parent. "
                + res["instructions"]
            )
    else:
        res["instructions"] = (
            _AI_HEAD_BUSY_INSTRUCTIONS if unavailable else _AI_HEAD_READY_INSTRUCTIONS
        )
    return res


def _format_ai_head_data(
    ai_head: Any,
    *,
    parent_pane_id: str | None = None,
) -> dict[str, Any] | None:
    """Format AiHead discovery block when enabled; return None when disabled/None."""
    return _normalize_ai_head(ai_head, parent_pane_id=parent_pane_id)


@dataclass(frozen=True)
class FrozenRunReference:
    """Identifier of one authority enrollment. Not live pin evidence.

    Matching ``contract_digest`` or ``frozen_content_digest`` grants nothing.
    An ordinary or generated CLI call cannot construct an operator pin by
    filling these fields.
    """

    run_id: str
    revision: int
    contract_digest: str
    frozen_content_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "revision": self.revision,
            "contract_digest": self.contract_digest,
            "frozen_content_digest": self.frozen_content_digest,
            "reference_is_live_evidence": False,
            "grants_pin_exception": False,
            "ordinary_cli_is_operator": False,
            "wire_payload_is_live_evidence": False,
            "bearer_receipt": None,
        }


def downstream_handoff_contract() -> dict[str, Any]:
    """Contract E consumes. Publishing it does not enroll, approve, or launch."""
    return {
        "schema": 1,
        "frozen_run_reference_fields": [
            "run_id",
            "revision",
            "contract_digest",
            "frozen_content_digest",
        ],
        "reference_is_live_evidence": False,
        "wire_payload_is_live_evidence": False,
        "bearer_receipt": None,
        "digest_is_pin_authority": False,
        "claims_are_pin_authority": False,
        "ordinary_cli_is_operator": False,
        "generated_cli_is_operator": False,
        "core_resolves_independently": False,
        "core_calls_resolve_squad": False,
        "enrollment_caller": "operator_control",
        "enrollment_op": "enroll",
        "enrollment_endpoint": "control",
        "runtime_may_enroll": False,
        "runtime_query_op": "query_contract",
        "runtime_query_endpoint": "runtime",
        "frozen_eligibility_source": "authenticated authority query or approved task decision",
        "frozen_eligibility_fields": [
            "schema",
            "mode",
            "native_harness",
            "agy_mode",
            "profile",
            "available",
            "ratings",
            "harnesses",
        ],
        "eligibility_digest_algorithm": "sha256 canonical sorted compact utf8 json",
        "approval_binds": ["eligibility_digest", "frozen_content_digest", "snapshot_digest"],
        "snapshot_digest_is_frozen_content_digest": False,
        "eligibility_is_pin_authority": False,
        "missing_eligibility": "fail_closed_never_repick",
        "consume_binding": "authority query comparison, not proposed CLI fields",
        "must_not_pass_socket_json_to_establish": True,
        "must_not_call_establish_from_launcher": True,
        "lookup_evidence": "herdr_master.pin_authority.PinAuthority.lookup_evidence",
        "lookup_evidence_runs_in": "authority_process_only",
        "replay_is_not_authority_consume": True,
        "reservation_is_launch": False,
        "authority_launches": False,
    }


def _hex64(value: Any, label: str) -> str:
    ok = isinstance(value, str) and len(value) == 64
    ok = ok and all(ch in "0123456789abcdef" for ch in value)
    if not ok:
        raise ValueError(f"{label} must be a lowercase SHA-256 hex digest. A match grants nothing.")
    return value


def parse_frozen_run_reference(raw: Mapping[str, Any] | FrozenRunReference) -> FrozenRunReference:
    """Accept only an identifier. Reject a dict that claims to be evidence."""
    if isinstance(raw, FrozenRunReference):
        raw = raw.to_dict()
    if not isinstance(raw, Mapping):
        raise ValueError("A frozen run reference must be the enrolled identifier, not a claim.")
    live_claim = raw.get("reference_is_live_evidence") is True
    wire_claim = raw.get("wire_payload_is_live_evidence") is True
    if live_claim or wire_claim:
        raise ValueError("Socket JSON and serialized claims are not a frozen run reference.")
    if raw.get("grants_pin_exception") is True or raw.get("ordinary_cli_is_operator") is True:
        raise ValueError("A carried reference does not grant a pin and is not an operator call.")
    if raw.get("bearer_receipt") not in (None,):
        raise ValueError("There is no bearer receipt with pin-granting power.")
    run_id = raw.get("run_id")
    hex_ok = isinstance(run_id, str) and len(run_id) == 64
    hex_ok = hex_ok and all(ch in "0123456789abcdef" for ch in run_id)
    if not hex_ok:
        raise ValueError(
            "run_id must be the authority-generated 32-byte hex token. Callers cannot choose it."
        )
    revision = raw.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise ValueError("revision must be the enrolled positive integer.")
    return FrozenRunReference(
        run_id=run_id,
        revision=revision,
        contract_digest=_hex64(raw.get("contract_digest"), "contract_digest"),
        frozen_content_digest=_hex64(raw.get("frozen_content_digest"), "frozen_content_digest"),
    )


def _bootstrap_document(context: dict[str, Any]) -> dict[str, Any]:
    if context.get("ordinary_cli_is_operator") is True:
        raise ValueError("An ordinary or generated CLI call is not the operator.")
    if context.get("core_resolves_independently") is True:
        raise ValueError("Core must not independently resolve selection.")
    if context.get("pin_exception_granted") is True:
        raise ValueError("Bootstrap cannot grant a pin exception.")
    missing = [key for key in _REQUIRED if key not in context]
    if missing:
        names = ", ".join(missing)
        raise ValueError(f"Bootstrap context missing: {names}.")
    origin = context["origin_cwd"]
    if not isinstance(origin, str) or not Path(origin).is_absolute():
        raise ValueError("origin_cwd must be an absolute path.")
    if not isinstance(context["owns_workspace"], bool):
        raise ValueError("owns_workspace must be a bool.")
    if not isinstance(context["entrypoint"], str) or not context["entrypoint"]:
        raise ValueError("entrypoint must be a non-empty string.")
    if not isinstance(context["session"], str) or not context["session"]:
        raise ValueError("session must be a non-empty string.")
    if not isinstance(context["socket"], str) or not context["socket"]:
        raise ValueError("socket must be a non-empty string.")
    intent = context["intent"]
    if intent is not None and not isinstance(intent, str):
        raise ValueError("intent must be a string or null.")
    document: dict[str, Any] = {
        "bootstrap_version": BOOTSTRAP_VERSION,
        "entrypoint": context["entrypoint"],
        "intent": intent,
        "origin_cwd": origin,
        "session": context["session"],
        "socket": context["socket"],
        "workspace_id": context["workspace_id"],
        "owns_workspace": context["owns_workspace"],
    }
    for key in _OPTIONAL:
        if key == "council":
            if "council" in context and context["council"] is not None:
                document["council"] = _format_council_data(context["council"])
        elif key == "ai_head":
            if "ai_head" in context and context["ai_head"] is not None:
                formatted_head = _format_ai_head_data(
                    context["ai_head"],
                    parent_pane_id=context.get("parent_pane_id"),
                )
                if formatted_head is not None:
                    document["ai_head"] = formatted_head
        elif key == "config_path":
            if "config_path" in context and context["config_path"] is not None:
                document["config_path"] = str(context["config_path"])
        else:
            if key not in context:
                continue
            if context[key] is None and key not in {
                "frozen_run_reference",
                "enrolled_run_id",
                "enrolled_revision",
                "contract_digest",
            }:
                continue
            document[key] = context[key]
    return document


def build_bootstrap_prompt(
    skill_name: str,
    context: dict[str, Any],
    *,
    council: Any = None,
    ai_head: Any = None,
    config_path: Path | str | None = None,
) -> str:
    """Return the canonical skill body plus a version-1 JSON bootstrap context.

    ``context`` is data. Intent is JSON-encoded and is not interpolated into a
    shell command. The skill body is loaded through the resource helper.
    """
    ctx = dict(context)
    if council is not None:
        ctx["council"] = council
    if ai_head is not None:
        ctx["ai_head"] = ai_head
    if config_path is not None:
        ctx["config_path"] = str(config_path)
    document = _bootstrap_document(ctx)
    try:
        encoded = json.dumps(document, indent=2, ensure_ascii=False)
    except TypeError as err:
        raise ValueError("Bootstrap context must be JSON-serializable.") from err
    body = load_skill_body(skill_name).rstrip("\n")
    return f"{body}\n\n{BOOTSTRAP_SENTINEL}\n```json\n{encoded}\n```\n"
