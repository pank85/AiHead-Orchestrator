"""Tests for full `aihead --setup` parity in the Web Cockpit Settings API and UI."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from herdr_master.cli.setup_catalog import ChoiceOption
from herdr_master.cockpit.core_bridge import CockpitError
from herdr_master.cockpit.server import CockpitConfig, CockpitServer
from herdr_master.cockpit.services import CockpitServices
from herdr_master.core.config import load_effective_models_state, load_project_config
from herdr_master.core.model_ratings import ModelRating
from herdr_master.pipeline.model_evaluator import EvaluationResult


class _FakeBridge:
    socket_path = Path("/tmp/test-core.sock")

    async def start(self):
        return None

    async def stop(self):
        return None

    async def list_terminals(self, *, all_terminals=False):
        return {"terminals": []}


async def _http_request(server, path, *, method="GET", body=b"", headers=None):
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    hdrs = {
        "Host": f"127.0.0.1:{server.port}",
        "Content-Length": str(len(body)),
        **(headers or {}),
    }
    raw = (
        f"{method} {path} HTTP/1.1\r\n"
        + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
        + "\r\n"
    ).encode() + body
    writer.write(raw)
    await writer.drain()
    head = await reader.readuntil(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    resp_headers = {
        k.lower(): v.strip() for line in lines[1:] if ":" in line for k, v in [line.split(":", 1)]
    }
    resp_body = await reader.readexactly(int(resp_headers.get("content-length", "0")))
    writer.close()
    await writer.wait_closed()
    return status, resp_headers, resp_body


def _make_services(project_root: Path, *, config_path: Path | None = None) -> CockpitServices:
    return CockpitServices(
        project_root=project_root,
        bridge=_FakeBridge(),
        config_path=config_path,
        persona_dir=project_root / ".persona",
        dropbox_dir=project_root / ".dropbox",
    )


async def test_settings_resolves_ancestor_config_like_setup(tmp_path: Path):
    ancestor_cfg = tmp_path / ".herdr-master.toml"
    ancestor_cfg.write_text(
        '[ai_head]\nautomode = true\nrouting_profile = "fast"\n',
        encoding="utf-8",
    )
    project = tmp_path / "workspace" / "repo"
    project.mkdir(parents=True)

    services = _make_services(project)
    snap = services.get_settings()

    assert Path(snap["config_path"]) == ancestor_cfg.resolve()
    assert snap["config_exists"] is True
    assert snap["values"]["aihead"]["automode"] is True
    assert snap["values"]["aihead"]["routing_profile"] == "fast"
    assert snap["revision"]


async def test_settings_full_roundtrip_and_unrelated_key_preservation(tmp_path: Path):
    cfg_path = tmp_path / ".herdr-master.toml"
    cfg_path.write_text(
        """
custom_top_flag = "keep-me"

[general]
default_session = "my-custom-session"
target_integration_branch = "staging"

[worktree]
base_directory = ".custom-wt"

[tui]
theme = "light"

[projects]
default_folder = "/srv/repos"

[[projects.favorites]]
name = "demo"
path = "/srv/repos/demo"

[ai_head]
soul = "Custom Soul Text"
cwd = "/srv/repos/demo"
lesson_paths = ["~/custom-lessons"]
automode = false
routing_profile = "balanced"
""",
        encoding="utf-8",
    )

    services = _make_services(tmp_path, config_path=cfg_path)
    initial = services.get_settings()

    payload = {
        "expected_revision": initial["revision"],
        "values": {
            "aihead": {
                "binding": {"kind": "claude", "model": "claude-sonnet-4-6", "effort": "high"},
                "enabled": True,
                "mode": "cli",
                "autonomy": "ask",
                "brief_before_action": False,
                "dangerously_skip_permissions": False,
                "automode": True,
                "use_merge_requests": False,
                "routing_profile": "quality",
            },
            "delegation": {
                "kind": "pi",
                "model": "anthropic/claude-3-5-sonnet",
                "effort": "medium",
            },
            "ergo": {
                "custom_coordinator": True,
                "coordinator": {"kind": "claude", "model": "claude-opus-4-6", "effort": "high"},
                "scout": {"kind": "opencode", "model": "opencode/beam-free", "effort": "low"},
                "architect": {"kind": "claude", "model": "claude-opus-4-6", "effort": "high"},
                "reviewer": {"kind": "claude", "model": "claude-sonnet-4-6", "effort": "medium"},
                "worker_mode": "frugal",
            },
            "orchestration": {
                "harness": "claude",
                "agy_mode": "subagents",
                "worker_mode": "fast",
            },
            "council": {
                "coordinator": {"kind": "claude", "model": "claude-opus-4-6", "effort": "high"},
                "scout": {"kind": "opencode", "model": "opencode/beam-free", "effort": "medium"},
                "members": [
                    {
                        "label": "alpha",
                        "kind": "claude",
                        "model": "claude-opus-4-6",
                        "effort": "high",
                        "enabled": True,
                    },
                    {
                        "label": "beta",
                        "kind": "pi",
                        "model": "openai-codex/gpt-6.1-sol",
                        "effort": "medium",
                        "enabled": True,
                    },
                    {
                        "label": "gamma",
                        "kind": "opencode",
                        "model": "opencode/beam-free",
                        "effort": "low",
                        "enabled": False,
                    },
                ],
            },
            "herdr_master": {
                "custom_coordinator": True,
                "coordinator": {
                    "kind": "pi",
                    "model": "openai-codex/gpt-6.1-sol",
                    "effort": "high",
                },
            },
            "available": {
                "herdr": {"claude": ["claude-opus-4-6", "claude-sonnet-4-6"]},
                "coders": {"herdr": {"claude": ["claude-sonnet-4-6"]}},
            },
            "evaluation": {"billing": {"claude": "subscription", "opencode": "free"}},
            "worker_tier_overrides": [
                {
                    "harness": "claude",
                    "model_id": "claude-sonnet-4-6",
                    "tier": 2,
                    "mode": "herdr",
                }
            ],
            "harnesses": {"codex": False, "claude": True},
        },
    }

    updated = await services.save_settings(payload)
    assert updated["revision"] != initial["revision"]

    # Verify persisted TOML contents directly and via load_project_config
    raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert raw["custom_top_flag"] == "keep-me"
    assert raw["general"]["default_session"] == "my-custom-session"
    assert raw["general"]["target_integration_branch"] == "staging"
    assert raw["worktree"]["base_directory"] == ".custom-wt"
    assert raw["tui"]["theme"] == "light"
    assert raw["projects"]["default_folder"] == "/srv/repos"
    assert raw["projects"]["favorites"][0]["name"] == "demo"
    assert raw["ai_head"]["soul"] == "Custom Soul Text"
    assert raw["ai_head"]["cwd"] == "/srv/repos/demo"
    assert raw["ai_head"]["lesson_paths"] == ["~/custom-lessons"]

    loaded = load_project_config(cfg_path)
    assert loaded.ai_head.enabled is True
    assert loaded.ai_head.mode == "cli"
    assert loaded.ai_head.autonomy == "ask"
    assert loaded.ai_head.brief_before_action is False
    assert loaded.ai_head.dangerously_skip_permissions is False
    assert loaded.ai_head.automode is True
    assert loaded.ai_head.use_merge_requests is False
    assert loaded.ai_head.routing_profile == "quality"
    assert loaded.delegation.model == "anthropic/claude-3-5-sonnet"
    assert loaded.ergo is not None and loaded.ergo.worker_mode == "frugal"
    assert loaded.ergo.coordinator is not None
    assert loaded.ergo.coordinator.model == "claude-opus-4-6"
    assert loaded.orchestration.harness.value == "claude"
    assert loaded.orchestration.worker_mode == "fast"
    assert loaded.orchestration.worker_models == []
    assert len(loaded.council.members) == 3
    assert loaded.council.members[2].enabled is False
    assert loaded.master_coordinator is not None
    assert loaded.master_coordinator.model == "openai-codex/gpt-6.1-sol"
    assert loaded.models.worker_pool is None
    assert loaded.models.available is not None
    assert loaded.models.available.herdr == {"claude": ["claude-opus-4-6", "claude-sonnet-4-6"]}
    assert loaded.models.available.coders is not None
    assert loaded.models.available.coders.herdr == {"claude": ["claude-sonnet-4-6"]}
    assert loaded.models.evaluation is not None
    assert loaded.models.evaluation.billing["claude"] == "subscription"
    assert loaded.models.harnesses["codex"] is False
    assert loaded.models.ratings is not None
    assert loaded.models.ratings["claude"]["claude-sonnet-4-6"].worker_tier == 2
    assert loaded.models.ratings["claude"]["claude-sonnet-4-6"].worker_tier_override is True


async def test_settings_ancestor_isolation_does_not_copy_available_when_untouched(tmp_path: Path):
    ancestor_cfg = tmp_path / ".herdr-master.toml"
    ancestor_cfg.write_text(
        '[models.available.herdr]\npi = ["openai-codex/gpt-6.1-sol"]\n',
        encoding="utf-8",
    )
    child_dir = tmp_path / "child"
    child_dir.mkdir()
    child_cfg = child_dir / ".herdr-master.toml"
    child_cfg.write_text('[ai_head]\nautomode = false\n', encoding="utf-8")

    services = _make_services(child_dir, config_path=child_cfg)
    snap = services.get_settings()
    assert snap["values"]["available"]["local"] is None
    assert snap["values"]["available"]["effective"]["herdr"]["pi"] == ["openai-codex/gpt-6.1-sol"]
    assert "inherited from" in snap["values"]["available"]["source"]

    # Save without "available" key -> child file must NOT copy ancestor available
    await services.save_settings(
        {"expected_revision": snap["revision"], "values": {"aihead": {"automode": True}}}
    )
    reloaded = load_project_config(child_cfg)
    assert reloaded.ai_head.automode is True
    assert reloaded.models.available is None


async def test_settings_revision_conflict_returns_409(tmp_path: Path):
    cfg_path = tmp_path / ".herdr-master.toml"
    cfg_path.write_text('[ai_head]\nautomode = false\n', encoding="utf-8")
    services = _make_services(tmp_path, config_path=cfg_path)
    snap = services.get_settings()

    # Simulate external modification (e.g. CLI aihead --setup)
    cfg_path.write_text('[ai_head]\nautomode = true\n', encoding="utf-8")

    with pytest.raises(CockpitError) as exc_info:
        await services.save_settings(
            {"expected_revision": snap["revision"], "values": {"aihead": {"automode": False}}}
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "conflict"
    assert load_project_config(cfg_path).ai_head.automode is True


async def test_settings_validation_rejects_bad_council_and_preserves_file(tmp_path: Path):
    cfg_path = tmp_path / ".herdr-master.toml"
    original_text = '[ai_head]\nautomode = false\n'
    cfg_path.write_text(original_text, encoding="utf-8")
    services = _make_services(tmp_path, config_path=cfg_path)

    with pytest.raises(CockpitError) as exc_info:
        await services.save_settings(
            {
                "values": {
                    "council": {
                        "members": [
                            {
                                "label": "only-one",
                                "kind": "claude",
                                "model": "claude-opus-4-6",
                                "effort": "high",
                                "enabled": True,
                            }
                        ]
                    }
                }
            }
        )
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "validation_error"
    assert exc_info.value.field_errors and "council.members" in exc_info.value.field_errors
    assert cfg_path.read_text(encoding="utf-8") == original_text


async def test_settings_discover_evaluate_and_coder_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg_path = tmp_path / ".herdr-master.toml"
    cfg_path.write_text('[ai_head]\nautomode = false\n', encoding="utf-8")
    services = _make_services(tmp_path, config_path=cfg_path)

    monkeypatch.setattr(
        "herdr_master.cockpit.services.discover_harness_models",
        lambda kind: [ChoiceOption("custom/live-1", "custom/live-1", "live")],
    )
    disc = await services.discover_settings_models(harness="pi")
    assert disc["harness"] == "pi"
    assert disc["live_count"] == 1
    assert any(m["value"] == "custom/live-1" for m in disc["herdr_models"])

    sample_rating = ModelRating(
        intelligence=88,
        coding=90,
        agentic=85,
        speed=78,
        cost_efficiency=80,
        context_handling=84,
        family="claude",
        billing_tier="api",
        worker_tier=2,
        source="benchmark",
        confidence="high",
    )
    monkeypatch.setattr(
        "herdr_master.cockpit.services.evaluate_available_models",
        lambda **kwargs: EvaluationResult(
            evaluated={"pi": {"custom/live-1": sample_rating}},
        ),
    )
    ev = await services.evaluate_settings_models({})
    assert ev["evaluated_count"] == 1
    assert ev["evaluated"]["pi"]["custom/live-1"]["effective_worker_tier"] == 2

    preview = services.preview_coder_scope(
        {
            "mode": "herdr",
            "harness": "pi",
            "available": {"coders": {"herdr": {"pi": []}}},
            "harnesses": {"pi": True},
        }
    )
    assert preview["saved_key"] == []
    assert preview["effective"] == []
    assert preview["blocks_implementation"] is True
    assert preview["advisories"]


async def test_patch_aihead_settings_backward_compatible(tmp_path: Path):
    ancestor_cfg = tmp_path / ".herdr-master.toml"
    ancestor_raw = '[general]\ndefault_session = "keep"\n[ai_head]\nautomode = false\n'
    ancestor_cfg.write_text(ancestor_raw, encoding="utf-8")
    project = tmp_path / "subproject"
    project.mkdir()
    local_cfg = project / ".herdr-master.toml"

    services = _make_services(project)
    status = await services.update_aihead_settings(automode=True, routing_profile="frugal")
    assert status["automode"] is True
    assert status["routing_profile"] == "frugal"
    # Must write project-local config and NEVER mutate sparse ancestor config
    assert local_cfg.is_file()
    assert ancestor_cfg.read_text(encoding="utf-8") == ancestor_raw
    loaded_local = load_project_config(local_cfg)
    assert loaded_local.ai_head.automode is True
    assert loaded_local.ai_head.routing_profile == "frugal"


async def test_settings_harnesses_do_not_shadow_ancestor_disables(tmp_path: Path):
    ancestor_cfg = tmp_path / ".herdr-master.toml"
    ancestor_cfg.write_text(
        "[models.harnesses]\ncodex = false\n",
        encoding="utf-8",
    )
    child_dir = tmp_path / "child"
    child_dir.mkdir()
    child_cfg = child_dir / ".herdr-master.toml"
    child_cfg.write_text("[ai_head]\nautomode = false\n", encoding="utf-8")

    services = _make_services(child_dir, config_path=child_cfg)
    snap = services.get_settings()

    # Local harnesses must stay sparse (no unset harnesses expanded to True)
    assert snap["values"]["harnesses"] == {}
    assert snap["values"]["effective_harnesses"]["codex"] is False
    assert snap["values"]["effective_harnesses"]["pi"] is True

    # Saving an unrelated change or toggling a different harness must NOT write codex = true
    await services.save_settings(
        {
            "expected_revision": snap["revision"],
            "values": {"aihead": {"automode": True}, "harnesses": {"gemini": False}},
        }
    )
    reloaded = load_project_config(child_cfg)
    assert reloaded.models.harnesses == {"gemini": False}
    assert "codex" not in reloaded.models.harnesses
    assert "pi" not in reloaded.models.harnesses

    effective = load_effective_models_state(child_cfg)
    assert "codex" in effective.disabled_harnesses
    assert "gemini" in effective.disabled_harnesses


@pytest.mark.parametrize(
    ("bad_aihead", "expected_field"),
    [
        ({"mode": "herdr"}, "aihead.mode"),
        ({"split": True}, "aihead.split"),
        ({"close_foreign_tabs": True}, "aihead.close_foreign_tabs"),
    ],
)
async def test_settings_rejects_legacy_herdr_aihead_fields(
    tmp_path: Path, bad_aihead: dict[str, object], expected_field: str
):
    cfg_path = tmp_path / ".herdr-master.toml"
    cfg_path.write_text("[ai_head]\nautomode = false\n", encoding="utf-8")
    services = _make_services(tmp_path, config_path=cfg_path)
    snap = services.get_settings()

    assert "mode" not in snap["values"]["aihead"]
    assert "split" not in snap["values"]["aihead"]
    assert "close_foreign_tabs" not in snap["values"]["aihead"]

    with pytest.raises(CockpitError) as exc_info:
        await services.save_settings(
            {
                "expected_revision": snap["revision"],
                "values": {"aihead": bad_aihead},
            }
        )
    assert exc_info.value.status_code == 400
    assert expected_field in exc_info.value.field_errors


async def test_squad_preview_rejects_legacy_herdr_mode(tmp_path: Path):
    services = _make_services(tmp_path)
    with pytest.raises(CockpitError) as exc_info:
        services.get_squad_preview(mode="herdr")
    assert exc_info.value.status_code == 400


async def test_settings_http_auth_csrf_and_validation_error_payload(tmp_path: Path):
    cfg_path = tmp_path / ".herdr-master.toml"
    cfg_path.write_text('[ai_head]\nautomode = false\n', encoding="utf-8")
    services = _make_services(tmp_path, config_path=cfg_path)
    server = CockpitServer(
        CockpitConfig(port=0, token="secret", project_root=tmp_path),
        bridge=_FakeBridge(),
        services=services,
    )
    await server.start()
    try:
        # 1. Auth required
        unauth = await _http_request(server, "/api/settings")
        assert unauth[0] == 401

        # 2. Cross-origin CSRF blocked on PUT /api/settings and POST /api/settings/discover-models
        csrf_put = await _http_request(
            server,
            "/api/settings",
            method="PUT",
            body=b'{"values":{}}',
            headers={"X-Cockpit-Token": "secret", "Origin": "https://evil.example"},
        )
        assert csrf_put[0] == 403

        csrf_post = await _http_request(
            server,
            "/api/settings/discover-models",
            method="POST",
            body=b'{"harness":"pi"}',
            headers={"X-Cockpit-Token": "secret", "Origin": "https://evil.example"},
        )
        assert csrf_post[0] == 403

        # 3. Authenticated GET + validation error includes field_errors
        ok_get = await _http_request(
            server, "/api/settings", headers={"X-Cockpit-Token": "secret"}
        )
        assert ok_get[0] == 200
        get_data = json.loads(ok_get[2])
        assert get_data["config_path"] == str(cfg_path.resolve())

        bad_put = await _http_request(
            server,
            "/api/settings",
            method="PUT",
            body=json.dumps(
                {
                    "expected_revision": get_data["revision"],
                    "values": {"orchestration": {"harness": "codex"}},
                }
            ).encode(),
            headers={"X-Cockpit-Token": "secret"},
        )
        assert bad_put[0] == 400
        err = json.loads(bad_put[2])["error"]
        assert err["code"] == "validation_error"
        assert "orchestration.harness" in err["field_errors"]

        # 4. Static assets include new settings.js and expected DOM IDs
        html_resp = await _http_request(server, "/", headers={"X-Cockpit-Token": "secret"})
        assert html_resp[0] == 200
        for marker in (
            b'id="settings-tabs"',
            b'id="settings-save-bar"',
            b'id="rating-inspector-dialog"',
            b'id="view-system"',
            b'id="tab-system"',
            b'id="system-tabs"',
            b'id="host-harnesses-card"',
            b'id="system-refresh-all-models"',
            b'id="system-refresh-harness-models"',
            b'id="system-evaluate-models"',
            b'id="system-coder-diagnostics"',
            b'id="system-stt-api-key"',
            b'id="system-stt-test-btn"',
            b'id="devices-card"',
            b'id="system-aihead-status-slot"',
            b'id="system-orch-profile"',
        ):
            assert marker in html_resp[2]
        for removed_marker in (
            b'id="settings-dest-system"',
            b'id="settings-system-selector"',
            b'id="host-harnesses-refresh-models"',
            b'id="settings-aihead-status-slot"',
            b'id="settings-models-catalog-slot"',
            b'id="host-harnesses-goto-models"',
            b'id="diag-goto-aihead"',
            b'id="diag-goto-persona-launch"',
        ):
            assert removed_marker not in html_resp[2]

        js_resp = await _http_request(
            server, "/static/settings.js", headers={"X-Cockpit-Token": "secret"}
        )
        assert js_resp[0] == 200
        assert b"createSettingsController" in js_resp[2]
    finally:
        await server.stop()


def test_settings_js_helpers_and_controller_state_machine():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to test settings.js")

    settings_js = (
        Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/settings.js"
    )
    script = f"""
import assert from 'node:assert/strict';
import {{
  splitEffortSuffix,
  herdrEffortSeparate,
  allowedEffortsFor,
  groupAvailableModels,
  mergeAvailablePreview,
  createSettingsController,
}} from {json.dumps(settings_js.as_uri())};

// 1. Effort & grouping helpers
assert.deepEqual(
  splitEffortSuffix('gemini-3.8-flash-high'),
  {{base: 'gemini-3.8-flash', effort: 'high'}},
);
assert.deepEqual(splitEffortSuffix('claude-opus-4-6'), {{base: 'claude-opus-4-6', effort: null}});

const catalog = {{
  flash_base: 'gemini-3-flash',
  encoded_effort_suffixes: ['-low', '-medium', '-high', '-max', '-xhigh'],
  efforts_by_harness: {{
    agy: {{herdr: ['low', 'medium', 'high'], flash_base: ['low', 'medium', 'high']}},
    claude: {{herdr: ['low', 'medium', 'high', 'max']}},
  }},
}};
assert.equal(herdrEffortSeparate('agy', 'gemini-3.8-flash-high', catalog), false);
assert.equal(herdrEffortSeparate('agy', 'gemini-3-flash', catalog), true);
assert.equal(herdrEffortSeparate('claude', 'claude-opus-4-6', catalog), true);
assert.deepEqual(allowedEffortsFor('agy', 'gemini-3-flash', catalog), ['low', 'medium', 'high']);

const grouped = groupAvailableModels(
  [
    {{value: 'gemini-3.8-flash-low', label: 'gemini-3.8-flash-low'}},
    {{value: 'gemini-3.8-flash-high', label: 'gemini-3.8-flash-high'}},
    {{value: 'claude-opus-5-5-medium', label: 'claude-opus-5-5-medium'}},
  ],
  'agy',
  'herdr',
  catalog,
);
assert.equal(grouped.length, 2);
assert.equal(grouped[0].label, 'gemini-3.8-flash');
assert.deepEqual(grouped[0].ids, ['gemini-3.8-flash-low', 'gemini-3.8-flash-high']);

// 2. Controller load -> sparse harnesses, scoped available edit, and reload confirm
const calls = [];
let modelRefreshCallbacks = 0;
let harnessChangedCallbacks = 0;
const listeners = {{}};
const reloadBtn = {{
  addEventListener: (ev, fn) => {{ listeners[`reload:${{ev}}`] = fn; }},
}};
globalThis.document = {{
  querySelector: sel => (sel === '#settings-reload-btn' ? reloadBtn : null),
  addEventListener: () => {{}},
}};

const sampleSnap = {{
  config_path: '/tmp/child/.herdr-master.toml',
  config_exists: true,
  inherited_paths: ['/tmp/.herdr-master.toml'],
  revision: 'rev-1',
  values: {{
    aihead: {{
      binding: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'high'}},
      enabled: false, mode: null, split: true, autonomy: 'routine',
      brief_before_action: true, close_foreign_tabs: false,
      dangerously_skip_permissions: true, automode: false,
      use_merge_requests: true, routing_profile: 'balanced',
    }},
    delegation: {{kind: 'pi', model: '', effort: null}},
    ergo: {{
      custom_coordinator: false,
      coordinator: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'medium'}},
      scout: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'medium'}},
      architect: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'high'}},
      reviewer: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'medium'}},
      worker_mode: 'inherit',
    }},
    orchestration: {{
      harness: 'agy', agy_mode: 'subagents', worker_mode: 'inherit', profiles: {{}},
    }},
    council: {{
      coordinator: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'high'}},
      scout: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'medium'}},
      members: [
        {{
          label: 'council-1', kind: 'pi', model: 'openai/gpt-6.1-sol',
          effort: 'high', enabled: true, order: 0,
        }},
        {{
          label: 'council-2', kind: 'pi', model: 'openai/gpt-6.1-sol',
          effort: 'medium', enabled: true, order: 1,
        }},
      ],
    }},
    herdr_master: {{
      custom_coordinator: false,
      coordinator: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'medium'}},
    }},
    available: {{
      local: null,
      effective: {{
        herdr: {{pi: ['openai/gpt-6.1-sol']}},
        coders: {{herdr: {{pi: ['openai/gpt-6.1-sol']}}}},
      }},
      source: 'inherited from /tmp/.herdr-master.toml',
    }},
    evaluation: {{billing: {{}}, effective_billing: {{pi: 'api'}}}},
    ratings: {{effective: {{}}}},
    stt: {{
      enabled: true,
      provider: 'wyoming',
      uri: 'tcp://10.0.0.5:10300',
      model: 'ancestor-model',
      language: 'el',
      allowed_languages: ['el', 'en'],
      timeout_seconds: 30,
      max_seconds: 90,
      auto_send: true,
      api_key_set: false,
      api_key_source: 'none',
      env_overrides: ['uri', 'model'],
    }},
    harnesses: {{}},
    effective_harnesses: {{pi: true, codex: false, claude: true}},
  }},
  catalog: {{
    ...catalog,
    herdr_harnesses: [
      {{value: 'pi', label: 'Pi'}},
      {{value: 'codex', label: 'Codex'}},
      {{value: 'claude', label: 'Claude'}},
    ],
    native_harnesses: [{{value: 'agy', label: 'Antigravity'}}],
    herdr_models: {{
      pi: [{{value: 'openai/gpt-6.1-sol', label: 'openai/gpt-6.1-sol'}}],
      claude: [
        {{value: 'claude-opus-4-6', label: 'claude-opus-4-6'}},
        {{value: 'claude-sonnet-4-6', label: 'claude-sonnet-4-6'}},
      ],
    }},
    native_models: {{agy: [{{value: 'flash', label: 'flash'}}]}},
    default_orchestration_models: {{}},
    worker_tier_labels: {{'1': 'T1 Cheap/Fast'}},
    billing_tiers: ['api', 'subscription', 'free'],
    routing_profiles: ['balanced', 'quality', 'fast', 'frugal'],
    worker_modes: ['inherit', 'balanced', 'quality', 'fast', 'frugal'],
  }},
}};

const ctrl = createSettingsController({{
  api: async (url, method = 'GET', body = undefined) => {{
    calls.push({{url, method, body}});
    if (url === '/api/settings/discover-models' && method === 'POST') {{
      if (body?.harness === 'pi') {{
        return {{
          harness: 'pi',
          live_count: 1,
          herdr_models: [
            {{value: 'openai/gpt-6.1-sol', label: 'openai/gpt-6.1-sol'}},
            {{value: 'pi/fresh-live', label: 'pi/fresh-live'}},
          ],
          native_models: [],
          results: {{
            pi: {{
              live_count: 1,
              status: 'ok',
              error: null,
              herdr_models: [
                {{value: 'openai/gpt-6.1-sol', label: 'openai/gpt-6.1-sol'}},
                {{value: 'pi/fresh-live', label: 'pi/fresh-live'}},
              ],
              native_models: [],
              refreshed_at: 1700000100,
            }},
          }},
          total_live_count: 1,
          refreshed_at: 1700000100,
        }};
      }}
      if (body?.all === true) {{
        return {{
          results: {{
            pi: {{
              live_count: 2,
              status: 'ok',
              error: null,
              herdr_models: [
                {{value: 'openai/gpt-6.1-sol', label: 'openai/gpt-6.1-sol'}},
                {{value: 'pi/all-live', label: 'pi/all-live'}},
              ],
              native_models: [],
              refreshed_at: 1700000200,
            }},
            claude: {{
              live_count: 0,
              status: 'catalog_fallback',
              error: null,
              herdr_models: [{{value: 'claude-opus-4-6', label: 'claude-opus-4-6'}}],
              native_models: [],
              refreshed_at: 1700000200,
            }},
          }},
          total_live_count: 2,
          refreshed_at: 1700000200,
        }};
      }}
    }}
    if (method === 'PUT') {{
      return {{
        ...sampleSnap,
        revision: 'rev-2',
        values: {{
          ...sampleSnap.values,
          harnesses: body.values.harnesses ?? sampleSnap.values.harnesses,
          available: {{
            ...sampleSnap.values.available,
            local: body.values.available ?? sampleSnap.values.available.local,
          }},
        }},
      }};
    }}
    return sampleSnap;
  }},
  notice: () => {{}},
  onModelsRefreshed: () => {{ modelRefreshCallbacks += 1; }},
  onHarnessesChanged: () => {{ harnessChangedCallbacks += 1; }},
}});

ctrl.init();
await ctrl.load();
assert.equal(ctrl.isDirty(), false);
// Legacy Herdr launch fields are never sent by the settings UI payload
const initialAiheadPayload = ctrl.buildSavePayload().values.aihead;
assert.equal('mode' in initialAiheadPayload, false);
assert.equal('split' in initialAiheadPayload, false);
assert.equal('close_foreign_tabs' in initialAiheadPayload, false);
// Finding (2): inherits ancestor disable without local override
assert.equal(ctrl.isHarnessEnabled('codex'), false);
assert.equal(ctrl.isHarnessEnabled('pi'), true);
assert.equal('harnesses' in ctrl.buildSavePayload().values, false);

// Toggle ONLY claude -> payload must NOT include unset pi or ancestor codex
ctrl.setHarnessEnabled('claude', false);
assert.equal(ctrl.isDirty(), true);
assert.deepEqual(ctrl.buildSavePayload().values.harnesses, {{claude: false}});

// Finding (3): toggle ONLY claude allowlist -> must NOT copy inherited pi or coders
ctrl.toggleAvailableModels({{
  scope: 'roles',
  mode: 'herdr',
  harness: 'claude',
  modelIds: ['claude-sonnet-4-6'],
  enabled: false,
  discovered: ['claude-opus-4-6', 'claude-sonnet-4-6'],
}});
assert.deepEqual(
  ctrl.buildSavePayload().values.available,
  {{herdr: {{claude: ['claude-opus-4-6']}}}},
);
// Effective preview still merges inherited pi alongside local claude
const merged = mergeAvailablePreview(
  sampleSnap.values.available.effective,
  ctrl.buildSavePayload().values.available,
);
assert.deepEqual(merged.herdr.pi, ['openai/gpt-6.1-sol']);
assert.deepEqual(merged.herdr.claude, ['claude-opus-4-6']);

// Finding (4): reload while dirty prompts confirm; cancel preserves dirty state
let confirmCount = 0;
globalThis.confirm = () => {{ confirmCount += 1; return false; }};
await listeners['reload:click']();
assert.equal(confirmCount, 1);
assert.equal(ctrl.isDirty(), true);
assert.equal(calls.length, 1);

// Confirming reload discards dirty draft and reloads from disk
globalThis.confirm = () => {{ confirmCount += 1; return true; }};
await listeners['reload:click']();
assert.equal(confirmCount, 2);
assert.equal(ctrl.isDirty(), false);
assert.equal(calls.length, 2);

// Save after toggling claude harness sends only claude
ctrl.setHarnessEnabled('claude', false);
const saved = await ctrl.save();
assert.equal(saved, true);
assert.equal(ctrl.isDirty(), false);
assert.equal(calls[2].method, 'PUT');
assert.equal(calls[2].body.expected_revision, 'rev-1');
assert.deepEqual(calls[2].body.values.harnesses, {{claude: false}});
assert.equal('available' in calls[2].body.values, false);

// 3. STT TOML save is a sparse per-field diff against the loaded snapshot:
// inherited ancestor/env values must never be pinned into the child TOML.
const sttState = ctrl.getState();
sttState.draft.stt.model = 'child-model';
sttState.draft.stt.timeout_seconds = 45;
sttState.draft.stt.allowed_languages = ['el', 'en', 'de'];
sttState.sttDirty = true;
sttState.sttTomlDirty = true;
assert.deepEqual(ctrl.buildSavePayload().values.stt, {{
  model: 'child-model',
  allowed_languages: ['el', 'en', 'de'],
  timeout_seconds: 45,
}});

// Reverting a field back to the snapshot value drops it from the payload.
sttState.draft.stt.timeout_seconds = 30;
assert.deepEqual(ctrl.buildSavePayload().values.stt, {{
  model: 'child-model',
  allowed_languages: ['el', 'en', 'de'],
}});

// API key write/clear still rides along with the sparse diff.
sttState.sttApiKeyDraft = '  sk-test-key  ';
assert.equal(ctrl.buildSavePayload().values.stt.api_key, 'sk-test-key');
sttState.sttApiKeyDraft = '';
sttState.sttClearApiKey = true;
assert.equal(ctrl.buildSavePayload().values.stt.clear_api_key, true);

// 4. Refresh models (single harness + all) updates catalog and invokes callbacks
const prevCbCount = modelRefreshCallbacks;
const singleRes = await ctrl.refreshModels({{harness: 'pi'}});
assert.equal(singleRes.live_count, 1);
assert.equal(ctrl.isRefreshingModels('pi'), false);
assert.equal(ctrl.isRefreshingAllModels(), false);
assert.equal(modelRefreshCallbacks, prevCbCount + 1);
assert.equal(
  ctrl.getState().snapshot.catalog.herdr_models.pi.some(m => m.value === 'pi/fresh-live'),
  true,
);
assert.equal(ctrl.getState().modelRefreshedByHarness.pi, 1700000100);
assert.match(ctrl.getState().modelRefreshStatus, /Refreshed pi: 1 live model/);

const allRes = await ctrl.refreshModels({{all: true}});
assert.equal(allRes.total_live_count, 2);
assert.equal(ctrl.isRefreshingAllModels(), false);
assert.equal(modelRefreshCallbacks, prevCbCount + 2);
assert.equal(
  ctrl.getState().snapshot.catalog.herdr_models.pi.some(m => m.value === 'pi/all-live'),
  true,
);
assert.match(
  ctrl.getState().modelRefreshStatus,
  /Refreshed 2 harness\\(es\\): 2 live model\\(s\\)/,
);
assert.match(ctrl.getState().modelRefreshStatus, /1 catalog fallback/);
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


async def test_settings_stt_roundtrip_no_secret_leak_and_sparse_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import os
    import stat

    monkeypatch.delenv("AIHEAD_STT_API_KEY", raising=False)
    monkeypatch.delenv("STT_API_KEY", raising=False)
    monkeypatch.delenv("AIHEAD_STT_URI", raising=False)
    monkeypatch.delenv("AIHEAD_STT_MODEL", raising=False)
    monkeypatch.delenv("AIHEAD_STT_LANGUAGE", raising=False)

    ancestor_cfg = tmp_path / ".herdr-master.toml"
    ancestor_cfg.write_text(
        '[stt]\nenabled = true\nuri = "tcp://10.0.0.5:10300"\nlanguage = "el"\n',
        encoding="utf-8",
    )
    child_dir = tmp_path / "child"
    child_dir.mkdir()
    child_cfg = child_dir / ".herdr-master.toml"
    child_cfg.write_text("[ai_head]\nautomode = false\n", encoding="utf-8")

    auth_dir = tmp_path / "auth"
    services = CockpitServices(
        project_root=child_dir,
        bridge=_FakeBridge(),
        config_path=child_cfg,
        persona_dir=child_dir / ".persona",
        dropbox_dir=child_dir / ".dropbox",
        auth_dir=auth_dir,
    )

    # 1. Inherits ancestor [stt] without writing [stt] on unrelated save
    snap = services.get_settings()
    assert snap["values"]["stt"]["enabled"] is True
    assert snap["values"]["stt"]["uri"] == "tcp://10.0.0.5:10300"
    assert snap["values"]["stt"]["language"] == "el"
    assert snap["values"]["stt"]["api_key_set"] is False
    assert snap["values"]["stt"]["api_key_source"] == "none"

    await services.save_settings(
        {
            "expected_revision": snap["revision"],
            "values": {"aihead": {"automode": True}},
        }
    )
    raw_child = tomllib.loads(child_cfg.read_text(encoding="utf-8"))
    assert "stt" not in raw_child

    # 2. Save extra key in child [stt], then round-trip non-secret + write-only api_key
    child_cfg.write_text(
        child_cfg.read_text(encoding="utf-8") + '\n[stt]\ncustom_stt_flag = "keep-me"\n',
        encoding="utf-8",
    )
    snap2 = services.get_settings()
    secret_key = "sk-cockpit-top-secret-999"
    updated = await services.save_settings(
        {
            "expected_revision": snap2["revision"],
            "values": {
                "stt": {
                    "enabled": True,
                    "provider": "openai",
                    "uri": "https://api.openai.com/v1",
                    "model": "whisper-1",
                    "language": "en",
                    "allowed_languages": ["en", "el"],
                    "timeout_seconds": 45.0,
                    "max_seconds": 90,
                    "auto_send": True,
                    "api_key": secret_key,
                }
            },
        }
    )

    # Secret must NEVER leak in response or TOML
    assert secret_key not in json.dumps(updated)
    toml_text = child_cfg.read_text(encoding="utf-8")
    assert secret_key not in toml_text
    assert "api_key" not in toml_text

    # Extra key preserved + non-secret fields persisted
    raw_after = tomllib.loads(toml_text)
    assert raw_after["stt"]["custom_stt_flag"] == "keep-me"
    assert raw_after["stt"]["provider"] == "openai"
    assert raw_after["stt"]["auto_send"] is True
    assert raw_after["stt"]["allowed_languages"] == ["en", "el"]

    # Secrets file created with mode 0600 and reported safely
    secrets_file = auth_dir / "stt_secrets.json"
    assert secrets_file.is_file()
    assert stat.S_IMODE(os.stat(secrets_file).st_mode) == 0o600
    assert updated["values"]["stt"]["api_key_set"] is True
    assert updated["values"]["stt"]["api_key_source"] == "stored"

    # 3. Clear API key via PUT /api/settings
    cleared = await services.save_settings(
        {
            "expected_revision": updated["revision"],
            "values": {"stt": {"clear_api_key": True}},
        }
    )
    assert cleared["values"]["stt"]["api_key_set"] is False
    assert cleared["values"]["stt"]["api_key_source"] == "none"
    assert not secrets_file.exists()


async def test_discover_models_single_multi_all_validation_and_error_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg_path = tmp_path / ".herdr-master.toml"
    cfg_path.write_text(
        "[ai_head]\nautomode = false\n[models.harnesses]\ncodex = false\n",
        encoding="utf-8",
    )
    services = _make_services(tmp_path, config_path=cfg_path)

    def _fake_probe(kind: str):
        if kind == "pi":
            return [ChoiceOption("pi/live-model", "pi/live-model", "pi live")]
        if kind == "opencode":
            raise RuntimeError("opencode CLI crashed")
        if kind == "codex":
            return [ChoiceOption("codex-live", "codex-live", "codex live")]
        return []

    monkeypatch.setattr("herdr_master.cockpit.services.discover_harness_models", _fake_probe)

    # 1. Single harness preserves backward-compatible top-level fields + structured results
    single = await services.discover_settings_models(harness="pi")
    assert single["harness"] == "pi"
    assert single["live_count"] == 1
    assert single["total_live_count"] == 1
    assert isinstance(single["refreshed_at"], int)
    assert single["results"]["pi"]["status"] == "ok"
    assert single["results"]["pi"]["error"] is None
    assert any(m["value"] == "pi/live-model" for m in single["herdr_models"])

    # 2. Multi-harness list isolates per-harness errors and reports catalog_fallback cleanly
    multi = await services.discover_settings_models(harnesses=["pi", "opencode", "claude"])
    assert "harness" not in multi
    assert multi["total_live_count"] == 1
    assert multi["results"]["pi"]["status"] == "ok"
    assert multi["results"]["opencode"]["status"] == "error"
    assert "opencode CLI crashed" in multi["results"]["opencode"]["error"]
    assert multi["results"]["claude"]["status"] == "catalog_fallback"
    assert multi["results"]["claude"]["error"] is None

    # 3. all=True respects disabled_harnesses by default, and include_disabled=True includes them
    all_enabled = await services.discover_settings_models(all_harnesses=True)
    assert "codex" not in all_enabled["results"]
    assert "pi" in all_enabled["results"]
    assert "claude" in all_enabled["results"]
    assert all_enabled["results"]["claude"]["status"] == "catalog_fallback"

    all_including_disabled = await services.discover_settings_models(
        all_harnesses=True, include_disabled=True
    )
    assert "codex" in all_including_disabled["results"]
    assert all_including_disabled["results"]["codex"]["status"] == "ok"

    # 4. Strict validation rejects invalid harness, empty list, missing mode, or conflicting modes
    for kwargs in (
        {},
        {"harness": "unknown-cli"},
        {"harnesses": []},
        {"harnesses": ["pi", "unknown-cli"]},
        {"harness": "pi", "all_harnesses": True},
    ):
        with pytest.raises(CockpitError) as exc_info:
            await services.discover_settings_models(**kwargs)
        assert exc_info.value.status_code == 400


async def test_discover_models_cache_persists_into_settings_known_models_and_evaluate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg_path = tmp_path / ".herdr-master.toml"
    cfg_path.write_text("[ai_head]\nautomode = false\n", encoding="utf-8")
    services = _make_services(tmp_path, config_path=cfg_path)

    monkeypatch.setattr(
        "herdr_master.cockpit.services.discover_harness_models",
        lambda kind: (
            [ChoiceOption("pi/cached-live-9", "pi/cached-live-9", "pi live")]
            if kind == "pi"
            else []
        ),
    )
    await services.discover_settings_models(harness="pi")

    # 1. get_settings() merges cached live models and exposes refreshed timestamp
    snap = services.get_settings()
    assert any(
        m["value"] == "pi/cached-live-9" for m in snap["catalog"]["herdr_models"]["pi"]
    )
    assert isinstance(snap["catalog"]["live_models_refreshed_at"]["pi"], int)

    # 2. get_aihead_status() exposes cached live models in known_harness_models & harness_models
    status = await services.get_aihead_status()
    assert "pi/cached-live-9" in status["known_harness_models"]["pi"]
    assert "pi/cached-live-9" in status["harness_models"]["pi"]

    # 3. evaluate_settings_models() receives catalog merged with cached live models
    seen_catalog_values: list[str] = []

    def _fake_eval(**kwargs):
        cat = kwargs["catalog"]
        seen_catalog_values.extend(opt.value for opt in cat.models("pi", mode="herdr"))
        return EvaluationResult()

    monkeypatch.setattr("herdr_master.cockpit.services.evaluate_available_models", _fake_eval)
    await services.evaluate_settings_models({})
    assert "pi/cached-live-9" in seen_catalog_values

    # 4. A subsequent failing probe does NOT wipe the previously cached live models
    def _failing_probe(_kind: str):
        raise RuntimeError("transient timeout")

    monkeypatch.setattr("herdr_master.cockpit.services.discover_harness_models", _failing_probe)
    failed = await services.discover_settings_models(harness="pi")
    assert failed["results"]["pi"]["status"] == "error"
    snap_after_fail = services.get_settings()
    assert any(
        m["value"] == "pi/cached-live-9"
        for m in snap_after_fail["catalog"]["herdr_models"]["pi"]
    )


async def test_discover_models_http_modes_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg_path = tmp_path / ".herdr-master.toml"
    cfg_path.write_text(
        "[ai_head]\nautomode = false\n[models.harnesses]\ngemini = false\n",
        encoding="utf-8",
    )
    services = _make_services(tmp_path, config_path=cfg_path)
    monkeypatch.setattr(
        "herdr_master.cockpit.services.discover_harness_models",
        lambda kind: (
            [ChoiceOption(f"{kind}/http-live", f"{kind}/http-live", "live")]
            if kind in ("pi", "agy")
            else []
        ),
    )
    server = CockpitServer(
        CockpitConfig(port=0, token="secret", project_root=tmp_path),
        bridge=_FakeBridge(),
        services=services,
    )
    await server.start()
    try:
        headers = {"X-Cockpit-Token": "secret"}

        # Empty body -> 400
        bad_empty = await _http_request(
            server, "/api/settings/discover-models", method="POST", body=b"{}", headers=headers
        )
        assert bad_empty[0] == 400

        # Invalid harness -> 400
        bad_kind = await _http_request(
            server,
            "/api/settings/discover-models",
            method="POST",
            body=b'{"harness":"not-valid"}',
            headers=headers,
        )
        assert bad_kind[0] == 400

        # Conflicting modes -> 400
        bad_conflict = await _http_request(
            server,
            "/api/settings/discover-models",
            method="POST",
            body=b'{"harness":"pi","all":true}',
            headers=headers,
        )
        assert bad_conflict[0] == 400

        # Harnesses list -> 200
        ok_list = await _http_request(
            server,
            "/api/settings/discover-models",
            method="POST",
            body=b'{"harnesses":["pi","claude"]}',
            headers=headers,
        )
        assert ok_list[0] == 200
        list_data = json.loads(ok_list[2])
        assert set(list_data["results"].keys()) == {"pi", "claude"}
        assert list_data["results"]["pi"]["live_count"] == 1
        assert list_data["results"]["claude"]["status"] == "catalog_fallback"

        # All enabled -> 200 (excludes disabled gemini)
        ok_all = await _http_request(
            server,
            "/api/settings/discover-models",
            method="POST",
            body=b'{"all":true}',
            headers=headers,
        )
        assert ok_all[0] == 200
        all_data = json.loads(ok_all[2])
        assert "gemini" not in all_data["results"]
        assert "pi" in all_data["results"]
        assert "agy" in all_data["results"]
    finally:
        await server.stop()


async def test_probe_harness_models_via_host_nonzero_exit_raises_and_sets_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg_path = tmp_path / ".herdr-master.toml"
    cfg_path.write_text("[ai_head]\nautomode = false\n", encoding="utf-8")

    class _ProbeBridge(_FakeBridge):
        def __init__(self) -> None:
            self.calls: list[tuple[list[str], float]] = []
            self.response: dict[str, object] = {}

        async def exec_probe(self, argv: list[str], *, timeout: float = 10.0):
            self.calls.append((argv, timeout))
            return self.response

    bridge = _ProbeBridge()
    services = CockpitServices(
        project_root=tmp_path,
        bridge=bridge,
        config_path=cfg_path,
        persona_dir=tmp_path / ".persona",
        dropbox_dir=tmp_path / ".dropbox",
    )

    # 1. Non-zero marker rc with noise/output text must raise instead of parsing fake model IDs
    bridge.response = {
        "text": (
            "__AIHEAD_MODELS_START__\n"
            "sh: 1: opencode: not found\n"
            "__AIHEAD_MODELS_END__:127\n"
        ),
        "exit_code": 0,
    }
    with pytest.raises(RuntimeError, match="exited with 127"):
        await services._probe_harness_models_via_host("opencode")
    assert len(bridge.calls) == 1
    assert "2>/dev/null" in bridge.calls[0][0][-1]

    # 2. Non-zero exit with empty output must also raise
    bridge.response = {
        "text": "__AIHEAD_MODELS_START__\n\n__AIHEAD_MODELS_END__:1\n",
        "exit_code": 1,
    }
    with pytest.raises(RuntimeError, match="exited with 1"):
        await services._probe_harness_models_via_host("opencode")

    # 3. Fallback non-zero exit_code without end marker must raise even when output lines exist
    bridge.response = {
        "text": "__AIHEAD_MODELS_START__\npartial/output-line\n",
        "exit_code": 2,
    }
    with pytest.raises(RuntimeError, match="exited with 2"):
        await services._probe_harness_models_via_host("opencode")

    # 4. Via discover_settings_models in Docker mode, non-zero exit yields status='error'
    #    and never injects stderr/noise text as fake model IDs
    monkeypatch.setattr("herdr_master.cockpit.services._in_docker", lambda: True)
    bridge.response = {
        "text": (
            "__AIHEAD_MODELS_START__\n"
            "sh: 1: opencode: not found\n"
            "__AIHEAD_MODELS_END__:127\n"
        ),
        "exit_code": 127,
    }
    disc = await services.discover_settings_models(harness="opencode")
    assert disc["results"]["opencode"]["status"] == "error"
    assert disc["results"]["opencode"]["live_count"] == 0
    assert "127" in (disc["results"]["opencode"]["error"] or "")
    assert not any(
        "not found" in m["value"] for m in disc["results"]["opencode"]["herdr_models"]
    )

    # 5. Zero exit parses valid models normally
    bridge.response = {
        "text": (
            "__AIHEAD_MODELS_START__\n"
            "opencode/live-model\n"
            "__AIHEAD_MODELS_END__:0\n"
        ),
        "exit_code": 0,
    }
    ok_models = await services._probe_harness_models_via_host("opencode")
    assert [m.value for m in ok_models] == ["opencode/live-model"]


def test_settings_toml_only_and_system_view_separation():
    """Verify #view-settings is strictly 4 TOML-only tabs and tools live in #view-system."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to test settings.js DOM rendering")

    static_dir = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static"
    settings_js = static_dir / "settings.js"
    app_js = (static_dir / "app.js").read_text(encoding="utf-8")
    index_html = (static_dir / "index.html").read_text(encoding="utf-8")

    # Extract #view-settings and #view-system slices from index.html
    settings_start = index_html.index('<section id="view-settings"')
    system_start = index_html.index('<section id="view-system"')
    persona_start = index_html.index('<section id="view-persona"')
    settings_html = index_html[settings_start:system_start]
    system_html = index_html[system_start:persona_start]

    for required_in_settings in (
        'id="settings-tabs"',
        'id="settings-save-bar"',
        'id="settings-dest-aihead"',
        'id="settings-dest-workflows"',
        'id="settings-dest-models"',
        'id="settings-dest-voice"',
        'id="settings-panel-aihead"',
        'id="settings-panel-ergo"',
        'id="settings-panel-orchestration"',
        'id="settings-panel-council"',
        'id="settings-panel-herdr-master"',
        'id="settings-panel-delegation"',
        'id="settings-panel-available"',
        'id="settings-panel-stt"',
    ):
        assert required_in_settings in settings_html

    for forbidden_in_settings in (
        'id="settings-dest-system"',
        'id="settings-system-selector"',
        'id="settings-panel-harnesses"',
        'id="settings-panel-devices"',
        'id="settings-panel-diagnostics"',
        'id="settings-aihead-status-slot"',
        'id="aihead-status"',
        'id="settings-models-catalog-slot"',
        'id="host-harnesses-refresh-models"',
        'id="host-harnesses-card"',
        'id="devices-card"',
        "Test Connection",
        "stt_secrets.json",
        "Evaluate Unrated",
    ):
        assert forbidden_in_settings not in settings_html, f"Unexpected in #view-settings: {forbidden_in_settings}"

    for required_in_system in (
        'id="system-tabs"',
        'id="system-panel-harnesses"',
        'id="system-panel-catalog"',
        'id="system-panel-voice"',
        'id="system-panel-devices"',
        'id="system-panel-diagnostics"',
        'id="host-harnesses-card"',
        'id="host-harnesses-refresh"',
        'id="host-harness-sync-btn"',
        'id="system-refresh-all-models"',
        'id="system-refresh-harness-models"',
        'id="system-evaluate-models"',
        'id="system-coder-diagnostics"',
        'id="system-models-summary-slot"',
        'id="system-ratings-body"',
        'id="system-stt-api-key"',
        'id="system-stt-key-status"',
        'id="system-stt-key-set"',
        'id="system-stt-key-clear"',
        'id="system-stt-test-btn"',
        'id="devices-card"',
        'id="totp-status"',
        'id="devices-list"',
        'id="pair-code-generate"',
        'id="auth-logout"',
        'id="system-aihead-status-slot"',
        'id="system-orch-profile"',
        'id="system-grid"',
    ):
        assert required_in_system in system_html, f"Missing in #view-system: {required_in_system}"

    for forbidden_in_system in (
        'id="settings-save-bar"',
        'id="settings-save-btn"',
        'id="host-harnesses-goto-models"',
        'id="diag-goto-aihead"',
        'id="diag-goto-persona-launch"',
    ):
        assert forbidden_in_system not in system_html, f"Unexpected in #view-system: {forbidden_in_system}"

    # Verify switchView('settings') does not eagerly call host/device/aihead/skills loaders
    assert (
        "if(name==='settings') {settingsController.load().catch(e=>notice(e.message));}"
        in app_js
    )
    assert "if(name==='system')" in app_js
    assert "Open Saved Reports" not in app_js

    script = f"""
import assert from 'node:assert/strict';
import {{createSettingsController}} from {json.dumps(settings_js.as_uri())};

class FakeNode {{
  constructor(tag, id = '') {{
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.children = [];
    this.parentNode = null;
    this.attrs = {{}};
    this.dataset = {{}};
    this.listeners = {{}};
    this.textContent = '';
    this.className = '';
    this.value = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
  }}
  setAttribute(k, v) {{
    this.attrs[k] = String(v);
    if (k === 'id') this.id = String(v);
    if (k.startsWith('data-')) {{
      const prop = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      this.dataset[prop] = String(v);
    }}
  }}
  getAttribute(k) {{ return this.attrs[k] ?? null; }}
  removeAttribute(k) {{ delete this.attrs[k]; }}
  addEventListener(ev, fn) {{ (this.listeners[ev] ??= []).push(fn); }}
  append(...nodes) {{
    for (const child of nodes) {{
      if (child === null || child === undefined || child === false) continue;
      if (typeof child === 'string') {{
        const tn = new FakeNode('#text');
        tn.textContent = child;
        this.children.push(tn);
        continue;
      }}
      if (child.parentNode) {{
        child.parentNode.children = child.parentNode.children.filter(c => c !== child);
      }}
      child.parentNode = this;
      this.children.push(child);
    }}
  }}
  replaceChildren(...nodes) {{
    for (const c of this.children) c.parentNode = null;
    this.children = [];
    this.append(...nodes);
  }}
  querySelector(sel) {{
    if (sel.startsWith('#')) {{
      const target = sel.slice(1);
      const walk = node => {{
        for (const c of node.children) {{
          if (c.id === target) return c;
          const found = walk(c);
          if (found) return found;
        }}
        return null;
      }};
      return walk(this);
    }}
    return null;
  }}
  querySelectorAll(sel) {{
    const out = [];
    const walk = node => {{
      for (const c of node.children) {{
        if (sel === '[role="tab"]' && c.attrs.role === 'tab') out.push(c);
        if (sel === '[data-settings-tab]' && c.dataset.settingsTab) out.push(c);
        walk(c);
      }}
    }};
    walk(this);
    return out;
  }}
}}

function collectText(node, out = []) {{
  if (!node) return out;
  if (node.textContent) out.push(String(node.textContent));
  for (const child of node.children || []) collectText(child, out);
  return out;
}}

const root = new FakeNode('body');
const viewSettings = new FakeNode('section', 'view-settings');
const settingsTabs = new FakeNode('div', 'settings-tabs');
const panelAihead = new FakeNode('div', 'settings-panel-aihead');
const panelErgo = new FakeNode('div', 'settings-panel-ergo');
const panelOrch = new FakeNode('div', 'settings-panel-orchestration');
const panelCouncil = new FakeNode('div', 'settings-panel-council');
const panelMaster = new FakeNode('div', 'settings-panel-herdr-master');
const panelDeleg = new FakeNode('div', 'settings-panel-delegation');
const panelAvail = new FakeNode('div', 'settings-panel-available');
const panelStt = new FakeNode('div', 'settings-panel-stt');
const harnessesList = new FakeNode('div', 'settings-harnesses-config-list');
viewSettings.append(
  settingsTabs,
  panelAihead,
  panelErgo,
  panelOrch,
  panelCouncil,
  panelMaster,
  panelDeleg,
  panelAvail,
  panelStt,
  harnessesList,
);

const systemSlot = new FakeNode('div', 'system-aihead-status-slot');
const aiheadStatus = new FakeNode('div', 'aihead-status');
systemSlot.append(aiheadStatus);
root.append(viewSettings, systemSlot);

globalThis.document = {{
  createElement: tag => new FakeNode(tag),
  createTextNode: txt => String(txt),
  querySelector: sel => root.querySelector(sel),
  querySelectorAll: sel => root.querySelectorAll(sel),
  addEventListener: () => {{}},
}};

const sampleSnap = {{
  config_path: '/tmp/.herdr-master.toml',
  config_exists: true,
  inherited_paths: [],
  revision: 'rev-1',
  values: {{
    aihead: {{
      binding: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'high'}},
      enabled: true, mode: null, split: true, autonomy: 'routine',
      brief_before_action: true, close_foreign_tabs: false,
      dangerously_skip_permissions: false, automode: false,
      use_merge_requests: true, routing_profile: 'balanced',
    }},
    delegation: {{kind: 'pi', model: '', effort: null}},
    ergo: {{
      custom_coordinator: false,
      coordinator: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'medium'}},
      scout: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'medium'}},
      architect: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'high'}},
      reviewer: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'medium'}},
      worker_mode: 'inherit',
    }},
    orchestration: {{
      harness: 'agy', agy_mode: 'subagents', worker_mode: 'inherit', profiles: {{}},
    }},
    council: {{
      coordinator: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'high'}},
      scout: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'medium'}},
      members: [
        {{
          label: 'council-1', kind: 'pi', model: 'openai/gpt-6.1-sol',
          effort: 'high', enabled: true, order: 0,
        }},
        {{
          label: 'council-2', kind: 'agy', model: 'gemini-3.8-flash-high',
          effort: null, enabled: true, order: 1,
        }},
      ],
    }},
    herdr_master: {{
      custom_coordinator: false,
      coordinator: {{kind: 'pi', model: 'openai/gpt-6.1-sol', effort: 'medium'}},
    }},
    available: {{
      local: null,
      effective: {{herdr: {{}}, native: {{}}, coders: {{}}}},
      source: 'none',
    }},
    evaluation: {{billing: {{}}, effective_billing: {{pi: 'api', agy: 'subscription'}}}},
    ratings: {{effective: {{}}, local: {{}}}},
    harnesses: {{}},
    effective_harnesses: {{pi: true, agy: true}},
    stt: {{
      enabled: true, provider: 'openai', uri: 'https://api.openai.com/v1',
      model: 'whisper-1', language: 'auto', allowed_languages: [],
      timeout_seconds: 60, max_seconds: 120, auto_send: false,
      api_key_set: false, api_key_source: 'none', env_overrides: ['uri'],
    }},
  }},
  catalog: {{
    herdr_harnesses: [{{value: 'pi', label: 'Pi'}}, {{value: 'agy', label: 'Antigravity'}}],
    native_harnesses: [{{value: 'agy', label: 'Antigravity'}}],
    herdr_models: {{
      pi: [{{value: 'openai/gpt-6.1-sol', label: 'openai/gpt-6.1-sol'}}],
      agy: [{{value: 'gemini-3.8-flash-high', label: 'gemini-3.8-flash-high'}}],
    }},
    native_models: {{agy: [{{value: 'pro', label: 'pro'}}]}},
    efforts_by_harness: {{
      pi: {{herdr: ['low', 'medium', 'high']}},
      agy: {{herdr: ['low', 'medium', 'high'], flash_base: ['low', 'medium', 'high']}},
    }},
    flash_base: 'gemini-3-flash',
    encoded_effort_suffixes: ['-low', '-medium', '-high', '-max', '-xhigh'],
    routing_profiles: ['balanced', 'quality', 'fast', 'frugal'],
    worker_modes: ['inherit', 'balanced', 'quality', 'fast', 'frugal'],
    billing_tiers: ['api', 'subscription', 'free'],
    default_orchestration_models: {{}},
  }},
}};

const openedSystem = [];
const apiCalls = [];
const ctrl = createSettingsController({{
  api: async (url, method = 'GET', body) => {{
    apiCalls.push({{url, method, body}});
    if (url === '/api/settings' && method === 'GET') return JSON.parse(JSON.stringify(sampleSnap));
    if (url === '/api/settings' && method === 'PUT') {{
      const next = JSON.parse(JSON.stringify(sampleSnap));
      next.revision = 'rev-2';
      next.values.stt.api_key_set = Boolean(body?.values?.stt?.api_key);
      next.values.stt.api_key_source = body?.values?.stt?.api_key ? 'stored' : 'none';
      return next;
    }}
    return {{}};
  }},
  notice: () => {{}},
  onOpenSystem: subtab => openedSystem.push(subtab),
}});

ctrl.init();
await ctrl.load();

// 1. Strictly 4 TOML tabs
assert.deepEqual(
  settingsTabs.children.map(b => b.dataset.settingsTab),
  ['aihead', 'workflows', 'models', 'voice'],
);

// 2. Legacy system tab IDs delegate to #view-system
for (const [legacy, expected] of [
  ['system', 'harnesses'],
  ['harnesses', 'harnesses'],
  ['devices', 'devices'],
  ['diagnostics', 'diagnostics'],
]) {{
  ctrl.switchTab(legacy);
  assert.equal(openedSystem.at(-1), expected);
}}

// 3. AiHead tab has no Runtime Status card & no legacy launch controls
const aiheadText = collectText(panelAihead).join(' ');
assert.equal(aiheadText.includes('Runtime Status'), false);
assert.equal(aiheadText.includes('Execution Mode'), false);
assert.equal(aiheadText.includes('Split Pane'), false);
assert.equal(aiheadText.includes('Close Foreign Tabs'), false);
assert.equal(document.querySelector('#aihead-status').parentNode, systemSlot);

// 4. Workflows tabs strip duplicate nav, verbose Worker Pool boxes, and read-only role profile
const ergoText = collectText(panelErgo).join(' ');
assert.equal(ergoText.includes('Manage Models & Ratings'), false);
assert.equal(ergoText.includes('Worker Pool: Dynamic'), false);
const orchText = collectText(panelOrch).join(' ');
assert.equal(orchText.includes('Worker Pool: Dynamic'), false);
assert.equal(orchText.includes('Read-only active role profile'), false);

// 5. Models tab strips refresh buttons, Evaluate Unrated, diagnostics, and Inspect buttons
const availText = collectText(panelAvail).join(' ');
assert.equal(availText.includes('Refresh All Models'), false);
assert.equal(availText.includes('Evaluate Unrated'), false);
assert.equal(availText.includes('Last refreshed'), false);
assert.equal(availText.includes('Coder scope diagnostics'), false);
assert.equal(availText.includes('Inspect'), false);

// 6. Voice tab keeps 1-line env override warning and removes API Key & Test Connection
const sttText = collectText(panelStt).join(' ');
assert.equal(sttText.includes('Environment overrides active'), true);
assert.equal(sttText.includes('API Key'), false);
assert.equal(sttText.includes('stt_secrets.json'), false);
assert.equal(sttText.includes('Test Connection'), false);

// 7. saveSttSecret sends secret-only PUT and preserves dirty draft state
ctrl.setHarnessEnabled('agy', false);
assert.equal(ctrl.isDirty(), true);
await ctrl.saveSttSecret({{apiKey: 'sk-sys-secret'}});
const putCall = apiCalls.find(c => c.method === 'PUT');
assert.deepEqual(putCall.body, {{
  expected_revision: 'rev-1',
  values: {{stt: {{api_key: 'sk-sys-secret'}}}},
}});
assert.equal(ctrl.isDirty(), true);
assert.equal(ctrl.getSttStatus().api_key_source, 'stored');
assert.equal(ctrl.getState().snapshot.revision, 'rev-2');
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"

