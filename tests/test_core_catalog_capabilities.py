"""Unit tests for the Herdr Core harness capability matrix and Core argv builders."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from herdr_master.cli.catalog import catalog_app
from herdr_master.core.catalog import (
    CORE_BYPASS_FLAGS,
    CatalogError,
    CorePolicy,
    HarnessKind,
    adapter_effort_evidence,
    build_agent_args,
    build_core_argv,
    catalog_document,
    core_capability_matrix,
    describe_core_agent,
    get_harness,
    qualify_binding_slug,
    supported_harnesses,
    worker_route_note,
)
from herdr_master.core.selection_policy import resolve_effort
from herdr_master.pipeline.ergo_core_transport import (
    CoreTransportError,
    _core_argv,
    descriptor_for,
)

ALL_HARNESSES = ("agy", "pi", "claude", "opencode", "codex", "gemini", "hermes", "kilo")
BYPASS_FLAGS = ("--yolo", "--dangerously-skip-permissions", "--auto", "--print", "--oneshot")

EXPECTED_POLICIES = {
    "pi": ("positional_sep", None, "--", "--thinking", False, "argv"),
    "agy": ("flag", "--prompt-interactive", "--prompt-interactive", "--effort", False, "argv"),
    "claude": ("positional_sep", None, "--", None, True, "argv"),
    "opencode": ("flag", "--prompt", "--prompt", None, True, "argv"),
    "hermes": ("query_file", "--query-file", "--query-file", "--reasoning", False, "query_file"),
    "codex": ("positional_sep", None, "--", "-c", False, "argv"),
    "gemini": ("flag", "--prompt-interactive", "--prompt-interactive", None, False, "argv"),
    "kilo": ("positional_sep", None, "--", None, True, "argv"),
}


@pytest.mark.parametrize("kind", ALL_HARNESSES)
def test_harness_spec_core_policy_contract(kind: str) -> None:
    spec = get_harness(kind)
    assert spec.supports_core is True
    assert isinstance(spec.core, CorePolicy)
    delivery, flag, sep, effort_flag, prompt_effort, visibility = EXPECTED_POLICIES[kind]
    assert spec.core.prompt_delivery == delivery
    assert spec.core.prompt_flag == flag
    assert spec.core.prompt_separator == sep
    assert spec.core.effort_flag == effort_flag
    assert spec.core.prompt_effort is prompt_effort
    assert spec.core.prompt_visibility == visibility
    assert spec.core.interactive is True
    assert spec.core.head_supported is True
    assert spec.core.worker_supported is True
    assert spec.core.route_verified is False


def test_supported_harnesses_core_derived_from_specs() -> None:
    expected = [member.value for member in HarnessKind]
    assert supported_harnesses(mode="core") == expected
    assert len(expected) == 8


ROUTE_NOTE_MODELS = {
    "agy": "gemini-3.8-flash-medium",
    "pi": "openai-codex/gpt-6.1-sol",
    "claude": "claude-sonnet",
    "opencode": "openai/gpt",
    "codex": "gpt-6",
    "gemini": "gemini-3.8-flash",
    "hermes": "openai/gpt",
    "kilo": "claude-sonnet",
}


@pytest.mark.parametrize("mode", ["herdr", "core", "native"])
def test_worker_route_note_never_teaches_permission_bypass(mode: str) -> None:
    for kind in ALL_HARNESSES:
        note = worker_route_note(kind, ROUTE_NOTE_MODELS[kind], mode=mode)
        assert not set(note.split()) & CORE_BYPASS_FLAGS, (mode, kind, note)


@pytest.mark.parametrize(
    ("kind", "model", "effort", "expected"),
    [
        (
            "pi",
            "openai-codex/gpt-6.1-sol",
            "high",
            ["/bin/pi", "--provider", "openai-codex", "--model", "gpt-6.1-sol", "--thinking", "high", "--", "hello"],
        ),
        (
            "agy",
            "gemini-3.8-flash-medium",
            None,
            ["/bin/agy", "--model", "gemini-3.8-flash-medium", "--effort", "medium", "--prompt-interactive", "hello"],
        ),
        (
            "claude",
            "claude-sonnet",
            "high",
            ["/bin/claude", "--model", "claude-sonnet", "--", "think harder\n\nhello"],
        ),
        (
            "opencode",
            "openai-codex/gpt-5",
            "low",
            ["/bin/opencode", "mini", "--model", "openai/gpt-5", "--prompt", "think\n\nhello"],
        ),
        (
            "codex",
            "o3",
            None,
            ["/bin/codex", "--model", "o3", "--", "hello"],
        ),
        (
            "gemini",
            "gemini-2.5-pro",
            None,
            ["/bin/gemini", "--model", "gemini-2.5-pro", "--prompt-interactive", "hello"],
        ),
        (
            "kilo",
            "kilo/kilo-auto/free",
            "max",
            ["/bin/kilo", "--model", "kilo/kilo-auto/free", "--", "ultrathink\n\nhello"],
        ),
    ],
)
def test_build_core_argv_prompt_harnesses(
    kind: str, model: str, effort: str | None, expected: list[str]
) -> None:
    argv = build_core_argv(
        kind,
        model,
        effort,
        executable=f"/bin/{kind}",
        prompt_text="hello",
        skip_permissions=False,
    )
    assert argv == expected
    for flag in BYPASS_FLAGS:
        assert flag not in argv


def test_build_core_argv_hermes_query_file_and_guards() -> None:
    argv = build_core_argv(
        "hermes",
        "openai/gpt-5",
        "medium",
        executable="/bin/hermes",
        query_path="/tmp/hermes-query-1",
        skip_permissions=False,
    )
    assert argv == [
        "/bin/hermes",
        "chat",
        "--provider",
        "openai",
        "--model",
        "gpt-5",
        "--reasoning",
        "medium",
        "--query-file",
        "/tmp/hermes-query-1",
    ]
    assert "--yolo" not in argv

    interactive_only = build_core_argv(
        "hermes",
        "openai/gpt-5",
        None,
        executable="/bin/hermes",
        skip_permissions=False,
    )
    assert interactive_only == ["/bin/hermes", "chat", "--provider", "openai", "--model", "gpt-5"]

    with pytest.raises(CatalogError, match="--query-file"):
        build_core_argv("hermes", "openai/gpt-5", None, executable="/bin/hermes", prompt_text="hi")

    with pytest.raises(CatalogError, match="query_path"):
        build_core_argv("pi", "openai/gpt-5", None, executable="/bin/pi", query_path="/tmp/q")

    with pytest.raises(CatalogError, match="non-empty executable"):
        build_core_argv("pi", "openai/gpt-5", None, executable="   ")


def test_build_core_argv_does_not_double_prefix_effort_phrase() -> None:
    argv = build_core_argv(
        "claude",
        "claude-sonnet",
        "high",
        executable="/bin/claude",
        prompt_text="think harder\n\nalready prefixed",
        skip_permissions=False,
    )
    assert argv[-1] == "think harder\n\nalready prefixed"


@pytest.mark.parametrize(
    ("kind", "model", "effort", "expected_prefix"),
    [
        ("agy", "gemini-3.8-flash-medium", None, None),
        ("pi", "xai/grok-4.7", "high", None),
        ("claude", "claude-sonnet", "medium", "think hard"),
        ("opencode", "openai/gpt-5", "low", "think"),
        ("codex", "o3", None, None),
        ("gemini", "gemini-2.5-pro", None, None),
        ("hermes", "openai/gpt-5", "max", None),
        ("kilo", "kilo/kilo-auto/free", "high", "think harder"),
    ],
)
def test_describe_core_agent_all_harnesses(
    kind: str, model: str, effort: str | None, expected_prefix: str | None
) -> None:
    desc = describe_core_agent(kind, model, effort, "coder")
    assert desc["mode"] == "core"
    assert desc["kind"] == kind
    assert desc["role"] == "coder"
    assert desc["route_verified"] is False
    assert desc["interactive"] is True
    assert desc["prompt_prefix"] == expected_prefix
    assert desc["prompt_delivery"] == EXPECTED_POLICIES[kind][0]
    assert desc["prompt_separator"] == EXPECTED_POLICIES[kind][2]
    assert desc["prompt_visibility"] == EXPECTED_POLICIES[kind][5]
    for flag in BYPASS_FLAGS:
        assert flag not in desc["argv"]


def test_describe_core_agent_rejects_watcher() -> None:
    with pytest.raises(CatalogError, match="watcher"):
        describe_core_agent("pi", "xai/grok-4.7", "high", "watcher")


def test_core_capability_matrix_and_catalog_document() -> None:
    matrix = core_capability_matrix()
    assert matrix["supported_harnesses"] == list(ALL_HARNESSES)
    assert matrix["all_routes_verified"] is False
    assert set(matrix["harnesses"].keys()) == set(ALL_HARNESSES)
    for kind, entry in matrix["harnesses"].items():
        assert entry["supports_core"] is True
        assert entry["route_verified"] is False
        assert entry["prompt_delivery"] == EXPECTED_POLICIES[kind][0]

    doc = catalog_document()
    assert doc["core_capabilities"] == matrix


def test_cli_catalog_agent_mode_core_and_show_json() -> None:
    runner = CliRunner()

    show_result = runner.invoke(catalog_app, ["show", "--json"])
    assert show_result.exit_code == 0, show_result.output
    show_payload = json.loads(show_result.stdout)
    assert show_payload["core_capabilities"]["supported_harnesses"] == list(ALL_HARNESSES)
    assert show_payload["core_capabilities"]["all_routes_verified"] is False

    agent_result = runner.invoke(
        catalog_app,
        ["agent", "--mode", "core", "--binding", "kilo:kilo/kilo-auto/free:high", "--role", "coder", "--json"],
    )
    assert agent_result.exit_code == 0, agent_result.output
    agent_payload = json.loads(agent_result.stdout)
    assert agent_payload["mode"] == "core"
    assert agent_payload["kind"] == "kilo"
    assert agent_payload["route_verified"] is False
    assert agent_payload["prompt_prefix"] == "think harder"
    assert "--auto" not in agent_payload["argv"]

    with pytest.raises(CatalogError, match="Core binding"):
        qualify_binding_slug("o3", mode="core", native_harness=None)


@pytest.mark.parametrize(
    "model",
    ["-rf", "--dangerously-skip-permissions", "claude sonnet", "openai\n/gpt-5"],
)
def test_argv_builders_reject_injectable_model_identifiers(model: str) -> None:
    """Finding 1: a model is one argv token, so flag/space/control shapes never build."""
    with pytest.raises(CatalogError):
        build_core_argv(
            "pi", model, None, executable="/bin/pi", prompt_text="hi", skip_permissions=False
        )
    with pytest.raises(CatalogError):
        build_agent_args("pi", model, None, skip_permissions=False)


def test_argv_builders_reject_injectable_model_segments() -> None:
    """Finding 1: the provider and model halves of ``provider/model`` are validated too."""
    for model in ("openai/-rf", "x/--auto", "-x/gpt-5", "openai/gpt\t5"):
        with pytest.raises(CatalogError):
            build_agent_args("pi", model, None, skip_permissions=False)


def test_argv_builders_accept_normal_slugs() -> None:
    argv = build_core_argv(
        "pi", "xai/grok-4.7", "high", executable="/bin/pi", prompt_text="hi", skip_permissions=False
    )
    assert argv[:5] == ["/bin/pi", "--provider", "xai", "--model", "grok-4.7"]
    assert build_agent_args("pi", "xai/grok-4.7", "high", skip_permissions=False) == [
        "--provider",
        "xai",
        "--model",
        "grok-4.7",
        "--thinking",
        "high",
    ]


def test_core_argv_rejects_shell_wrapper_and_bypass_flags() -> None:
    with pytest.raises(CatalogError, match="permission-bypass"):
        build_core_argv("codex", "--yolo", None, executable="/bin/codex", skip_permissions=False)

    descriptor = descriptor_for("codex")
    with pytest.raises(CoreTransportError) as shell_err:
        _core_argv(
            descriptor=descriptor,
            executable="sh",
            model="o3",
            effort=None,
            role="coder",
            brief_path="/tmp/brief.txt",
            query_path=None,
        )
    assert shell_err.value.code == "permission_bypass"

    with pytest.raises(CoreTransportError) as bypass_err:
        _core_argv(
            descriptor=descriptor,
            executable="/bin/codex",
            model="--yolo",
            effort=None,
            role="coder",
            brief_path="/tmp/brief.txt",
            query_path=None,
        )
    assert bypass_err.value.code == "permission_bypass"


@pytest.mark.parametrize("mode", ["core", "herdr"])
def test_pi_litellm_proxy_alias_explicit_effort_is_cli_accepted_only(mode: str) -> None:
    ev = adapter_effort_evidence("pi", "litellm/hermes-flash", "high", mode=mode)
    assert ev.launch_legal is True
    assert ev.classification == "configurable"
    assert ev.control == "flag"
    assert ev.effective_effort == "high"
    assert ev.applied_effort == "high"
    assert ev.certifies_bound is True
    assert ev.emitted_model == "litellm/hermes-flash"
    assert ev.cli_flag_accepted is True
    assert ev.proxy_behavior_verified is False
    assert "Pi CLI accepts --thinking for LiteLLM proxy aliases" in ev.reason
    assert (
        "certifies_bound denotes the chosen Pi CLI --thinking routing policy, not proof of "
        "proxy-side effort behavior"
    ) in ev.reason
    assert "Proxy-side effort behavior is not verified." in ev.reason


@pytest.mark.parametrize("mode", ["core", "herdr"])
def test_pi_litellm_proxy_alias_omitted_effort_does_not_certify_bound(mode: str) -> None:
    ev = adapter_effort_evidence("pi", "litellm/hermes-flash", None, mode=mode)
    assert ev.classification == "configurable"
    assert ev.control == "flag"
    assert ev.effective_effort is None
    assert ev.applied_effort is None
    assert ev.certifies_bound is False
    assert ev.cli_flag_accepted is True
    assert ev.proxy_behavior_verified is False
    assert "omitted effort cannot certify a bound" in ev.reason
    assert (
        "certifies_bound denotes the chosen Pi CLI --thinking routing policy, not proof of "
        "proxy-side effort behavior"
    ) in ev.reason
    assert "Proxy-side effort behavior is not verified." in ev.reason


def test_resolve_effort_pi_litellm_proxy_alias_paths() -> None:
    approved = resolve_effort(
        "pi",
        "litellm/hermes-flash",
        role="coder",
        profile="quality",
        mode="core",
        approved_effort="high",
    )
    assert approved.legal is True
    assert approved.applied_effort == "high"
    assert approved.cli_flag_accepted is True
    assert approved.proxy_behavior_verified is False
    assert approved.to_dict()["cli_flag_accepted"] is True
    assert approved.to_dict()["proxy_behavior_verified"] is False

    pinned = resolve_effort(
        "pi",
        "litellm/hermes-flash",
        role="coder",
        profile="balanced",
        mode="core",
        pin_source="cli",
        pinned_effort="high",
    )
    assert pinned.legal is True
    assert pinned.preserved_pin is True
    assert pinned.applied_effort == "high"
    assert pinned.proxy_behavior_verified is False
    assert (
        "certifies_bound denotes the chosen Pi CLI --thinking routing policy, not proof of "
        "proxy-side effort behavior; proxy-side effort behavior is not verified."
    ) in pinned.reason

    automatic = resolve_effort(
        "pi",
        "litellm/hermes-flash",
        role="coder",
        profile="balanced",
        mode="core",
    )
    assert automatic.legal is True
    assert automatic.applied_effort in ("low", "medium")
    assert automatic.emitted_model == "litellm/hermes-flash"
    assert automatic.above_ceiling is False


def test_describe_core_agent_pi_litellm_proxy_alias_argv_without_trailing_separator() -> None:
    desc = describe_core_agent("pi", "litellm/chatgpt-6.2-sol", "high", "architect")
    assert desc["argv"] == [
        "pi",
        "--provider",
        "litellm",
        "--model",
        "chatgpt-6.2-sol",
        "--thinking",
        "high",
    ]
    assert desc["route_verified"] is False

    with_prompt = build_core_argv(
        "pi",
        "litellm/chatgpt-6.2-sol",
        "high",
        executable="pi",
        prompt_text="hi",
        skip_permissions=False,
    )
    assert with_prompt == [
        "pi",
        "--provider",
        "litellm",
        "--model",
        "chatgpt-6.2-sol",
        "--thinking",
        "high",
        "--",
        "hi",
    ]


@pytest.mark.parametrize("mode", ["core", "herdr"])
def test_non_pi_proxy_alias_remains_opaque_and_unverified(mode: str) -> None:
    ev = adapter_effort_evidence("hermes", "litellm/hermes-flash", "high", mode=mode)
    assert ev.classification == "opaque"
    assert ev.control == "unverifiable"
    assert ev.cli_flag_accepted is False
    assert ev.certifies_bound is False

    decision = resolve_effort(
        "hermes",
        "litellm/hermes-flash",
        role="coder",
        profile="quality",
        mode=mode,
        approved_effort="high",
    )
    assert decision.legal is False
    assert decision.diagnostics[0].code in {"opaque_unverified", "launch_illegal"}


def test_pi_native_proxy_alias_remains_opaque_and_unverified() -> None:
    ev = adapter_effort_evidence("pi", "litellm/hermes-flash", "high", mode="native")
    assert ev.classification == "opaque"
    assert ev.control == "unverifiable"
    assert ev.certifies_bound is False
    assert ev.cli_flag_accepted is False
    assert ev.proxy_behavior_verified is False


def test_pi_litellm_policy_wording_and_descriptor_honesty() -> None:
    summary = get_harness("pi").summary
    assert "LiteLLM is refused" not in summary
    assert "--thinking" in summary
    assert "certifies_bound" in summary
    assert "NOT proof of proxy-side effort behavior" in summary
    assert "unverified" in summary

    desc = describe_core_agent("pi", "litellm/chatgpt-6.2-sol", "high", "coder")
    assert desc["route_verified"] is False
    decision = resolve_effort(
        "pi",
        "litellm/chatgpt-6.2-sol",
        role="coder",
        profile="balanced",
        mode="core",
        approved_effort="medium",
    )
    assert decision.to_dict()["cli_flag_accepted"] is True
    assert decision.to_dict()["proxy_behavior_verified"] is False
