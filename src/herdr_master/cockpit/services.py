"""Project-scoped cockpit operations and read-only orchestration artifacts."""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import asdict
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from herdr_master.core import skill_resources
from herdr_master.core.catalog import (
    CANONICAL_SKILLS,
    HarnessKind,
    catalog_document,
    core_capability_matrix,
    default_squad_data,
)
from herdr_master.core.config import (
    load_effective_models_state,
    load_effective_project_config,
    load_project_config,
    save_project_config,
    validate_routing_profile,
)
from herdr_master.core.model_ratings import find_unrated_models
from herdr_master.core.models import HarnessBinding
from herdr_master.herdr.core_aihead import ensure_core_aihead
from herdr_master.herdr.core_delegation import delegate_core_task, launch_core_workflow
from herdr_master.pipeline.proposal import ProposalRequest, build_proposal
from herdr_master.pipeline.squad import resolve_squad
from herdr_master.pipeline.triage import RoutingPlan, validate_route

from .core_bridge import CockpitError, CoreBridge

MAX_ARTIFACT_BYTES = 1024 * 1024
_SKILLS = ("aihead", "ergo", "council", "orchestration", "herdr-master")


class CockpitServices:
    def __init__(
        self,
        *,
        project_root: Path,
        bridge: CoreBridge,
        config_path: Path | None = None,
        executable: str = "hc",
    ) -> None:
        self.project_root = Path(project_root).resolve()
        self.bridge = bridge
        self.config_path = (
            Path(config_path).resolve() if config_path else self.project_root / ".herdr-master.toml"
        )
        self.executable = executable
        self.digest = hashlib.sha256(str(self.project_root).encode()).hexdigest()

    async def workspace_summary(self) -> dict[str, Any]:
        listing = await self.bridge.list_terminals(all_terminals=True)
        terminals = listing.get("terminals", [])
        head = None
        inspectors = []
        for term in terminals:
            labels = term.get("labels") or {}
            if (
                term.get("state") == "live"
                and term.get("name") == f"aihead-{self.digest[:24]}"
                and labels.get("aihead.role") == "head"
                and labels.get("aihead.project") == self.digest
            ):
                head = term
            if labels.get("herdr.role") == "inspector" or labels.get("aihead.view"):
                inspectors.append(term)
        return {
            "project_root": str(self.project_root),
            "project_digest": self.digest,
            "config_path": str(self.config_path),
            "core_socket": str(self.bridge.socket_path),
            "aihead_terminal": head,
            "inspectors": inspectors,
        }

    async def get_aihead_status(self):
        workspace = await self.workspace_summary()
        cfg = load_effective_project_config(self.project_root)
        state = load_effective_models_state(self.project_root)
        available = state.available.model_dump(mode="json") if state.available else None
        models = state.available.core if state.available and state.available.core else {}
        return {
            "running": workspace["aihead_terminal"] is not None,
            "terminal": workspace["aihead_terminal"],
            "automode": cfg.ai_head.automode,
            "autonomy": cfg.ai_head.autonomy,
            "routing_profile": cfg.ai_head.routing_profile,
            "binding": cfg.ai_head.binding.model_dump(mode="json"),
            "available_models": available,
            "disabled_harnesses": sorted(state.disabled_harnesses),
            "unrated_models": find_unrated_models(models, state.ratings),
            "ratings_count": sum(len(v) for v in state.ratings.values()),
            "inspectors": workspace["inspectors"],
        }

    # The existing launch helpers resolve their own hc endpoint from the process environment;
    # an explicitly pinned bridge socket is not propagated by those helpers.
    async def ensure_aihead(self, *, kind=None, model=None, effort=None, task=None, automode=None):
        result = await ensure_core_aihead(
            backend="core",
            config_path=self.config_path,
            cwd=self.project_root,
            kind=kind,
            model=model,
            effort=effort,
            task=task,
            automode=automode,
            executable=self.executable,
        )
        return asdict(result)

    async def send_aihead_objective(self, text, *, force=False):
        terminal = (await self.workspace_summary())["aihead_terminal"]
        if terminal is None:
            raise CockpitError("AiHead not found", status_code=404, code="not_found")
        return await self.bridge.send_terminal(terminal["address"], text, force=force)

    async def update_aihead_settings(self, *, automode=None, routing_profile=None):
        try:
            profile = (
                validate_routing_profile(routing_profile) if routing_profile is not None else None
            )
        except ValueError as exc:
            raise CockpitError(str(exc), code="bad_request") from exc
        cfg = load_project_config(self.config_path)
        if automode is not None:
            cfg.ai_head.automode = automode
        if profile is not None:
            cfg.ai_head.routing_profile = profile
        save_project_config(cfg, self.config_path)
        return await self.get_aihead_status()

    def list_skills(self):
        cfg = load_effective_project_config(self.project_root)
        bindings = {
            "aihead": getattr(cfg.ai_head, "binding", None),
            "ergo": getattr(cfg.ergo, "coordinator", None)
            or (getattr(cfg.models, "default_squad", None) or {}).get("scout"),
            "council": getattr(cfg.council, "coordinator", None),
            "orchestration": getattr(cfg.orchestration, "default_harness", None)
            or getattr(cfg.orchestration, "harness", None),
            "herdr-master": getattr(cfg, "master_coordinator", None),
        }
        if not bindings["ergo"]:
            scout = default_squad_data()["scout"]
            bindings["ergo"] = HarnessBinding(**scout)
            ergo_source = "catalog"
        else:
            ergo_source = "config"
        skills = []
        for name in _SKILLS:
            binding = bindings[name]
            if isinstance(binding, str) and ":" in binding:
                try:
                    binding = HarnessBinding.from_slug(binding)
                except ValueError:
                    binding = None
            def value(item):
                return getattr(item, "value", item) or None

            harness = value(getattr(binding, "kind", binding if isinstance(binding, str) else None))
            source = "config"
            if name == "ergo":
                source = ergo_source
            elif name in ("aihead", "council"):
                section = cfg.ai_head if name == "aihead" else cfg.council
                field = "binding" if name == "aihead" else "coordinator"
                if field not in getattr(section, "model_fields_set", {field}):
                    source = "catalog"
            elif name == "orchestration" and "orchestration" not in getattr(
                cfg, "model_fields_set", {"orchestration"}
            ):
                source = "catalog"
            default_binding = {
                "harness": harness,
                "model": value(getattr(binding, "model", None)),
                "effort": value(getattr(binding, "effort", None)),
                "source": source if binding else "unset",
            }
            if name == "orchestration":
                default_binding["model"] = value(getattr(cfg.orchestration, "model", None))
                default_binding["effort"] = value(getattr(cfg.orchestration, "effort", None))
            detail = self.get_skill_detail(name)
            source = skill_resources.get_skill_source(name).read_text(encoding="utf-8")
            description = next(
                (
                    line.split(":", 1)[1].strip()
                    for line in source.splitlines()
                    if line.startswith("description:")
                ),
                "",
            )
            skills.append(
                {
                    "name": name,
                    "default_binding": default_binding,
                    "title": name,
                    "description": description,
                    "has_core_overlay": bool(detail["core_overlay"]),
                    "harness_overlays": detail["harness_overlays"],
                    "launchable_workflow": name != "aihead",
                    "line_count": len(detail["body"].splitlines()),
                }
            )
        return {"skills": skills}

    def get_skill_detail(self, name, *, harness=None):
        if name not in CANONICAL_SKILLS:
            raise CockpitError("Unknown skill", status_code=404, code="not_found")
        body = skill_resources.load_skill_body(name)
        try:
            core = skill_resources.load_core_backend_overlay(name)
        except skill_resources.SkillResourceError:
            core = ""
        overlays = [
            h.value for h in HarnessKind if skill_resources.get_harness_overlay(name, h.value)
        ]
        if harness is not None and harness not in [h.value for h in HarnessKind]:
            raise CockpitError("Unknown harness", code="bad_request")
        overlay_path = skill_resources.get_harness_overlay(name, harness) if harness else None
        overlay = overlay_path.read_text(encoding="utf-8") if overlay_path else ""
        refs = skill_resources.get_skill_source(name).parent / "references"
        references = (
            sorted(p.name for p in refs.glob("*.md") if p.is_file() and not p.is_symlink())
            if name == "aihead" and not refs.is_symlink()
            else []
        )
        return {
            "name": name,
            "body": body,
            "core_overlay": core,
            "harness_overlay": overlay,
            "rendered": "\n\n".join(part for part in (body, core, overlay) if part),
            "harness_overlays": overlays,
            "references": references,
        }

    async def launch_workflow(
        self,
        *,
        skill,
        intent,
        harness=None,
        model=None,
        effort=None,
        parent=None,
        allow_standalone=True,
    ):
        result = await launch_core_workflow(
            skill,
            intent,
            cwd=self.project_root,
            config_path=self.config_path,
            harness=harness,
            model=model,
            effort=effort,
            parent=parent,
            allow_standalone=allow_standalone,
            executable=self.executable,
        )
        return {**asdict(result), "skill": skill}

    async def launch_worker(
        self, *, objective, harness="pi", model=None, effort=None, name=None, parent
    ):
        result = await delegate_core_task(
            objective,
            cwd=self.project_root,
            harness=harness,
            model=model,
            effort=effort,
            config_path=self.config_path,
            name=name,
            parent=parent,
            executable=self.executable,
        )
        return asdict(result)

    def get_catalog(self):
        return {"catalog": catalog_document(), "core_capabilities": core_capability_matrix()}

    def get_squad_preview(self, *, mode="core", worker_mode=None):
        squad = resolve_squad(self.project_root, mode=mode, worker_mode=worker_mode)
        result = squad.to_dict()
        result["worker_pool"] = result["squad"]["worker_pool"]
        result["effective_profile"] = squad.worker_mode
        return result

    def evaluate_proposal(self, payload):
        try:
            req = ProposalRequest.model_validate(payload)
        except ValidationError as exc:
            raise CockpitError(str(exc), code="bad_request") from exc
        state = load_effective_models_state(self.project_root)
        return build_proposal(
            req,
            project_path=self.project_root,
            available=state.available,
            ratings=state.ratings,
            backend="core",
            disabled_harnesses=state.disabled_harnesses,
        )

    def validate_route_plan(self, payload):
        try:
            plan = RoutingPlan.model_validate(payload)
        except ValidationError as exc:
            raise CockpitError(str(exc), code="bad_request") from exc
        state = load_effective_models_state(self.project_root)
        result = validate_route(
            plan,
            project_path=self.project_root,
            available=state.available,
            ratings=state.ratings,
            backend="core",
            disabled_harnesses=state.disabled_harnesses,
        )
        return {"valid": result.valid, "errors": result.errors, "advisories": result.advisories}

    def _safe_orchestration_path(self, relative_path):
        root = self.project_root / ".orchestration"
        parts = Path(relative_path).parts
        if (
            not relative_path
            or not parts
            or "\x00" in relative_path
            or Path(relative_path).is_absolute()
            or ".." in parts
            or root.is_symlink()
        ):
            raise CockpitError("Forbidden artifact path", status_code=403, code="path_forbidden")
        path = root
        for part in parts:
            path = path / part
            if path.is_symlink():
                raise CockpitError(
                    "Forbidden artifact path", status_code=403, code="path_forbidden"
                )
        if not path.resolve().is_relative_to(root.resolve()):
            raise CockpitError("Forbidden artifact path", status_code=403, code="path_forbidden")
        return path

    def list_runs(self):
        root = self.project_root / ".orchestration"
        if root.is_symlink():
            raise CockpitError("Forbidden artifact path", status_code=403, code="path_forbidden")
        if not root.is_dir():
            return {"runs": []}
        runs = []
        for path in root.iterdir():
            if path.is_symlink() or not path.is_dir():
                continue
            files = sorted(p.name for p in path.iterdir() if p.is_file() and not p.is_symlink())
            runs.append(
                {
                    "run_id": path.name,
                    "modified_ms": int(path.stat().st_mtime * 1000),
                    "files": files,
                    **{
                        f"has_{k}": any(k in f.lower() for f in files)
                        for k in ("plan", "scout", "review", "final_plan", "state")
                    },
                }
            )
        return {"runs": sorted(runs, key=lambda x: x["modified_ms"], reverse=True)}

    def read_artifact(self, relative_path):
        self._safe_orchestration_path(relative_path)
        root = self.project_root / ".orchestration"
        flags = os.O_RDONLY | os.O_NOFOLLOW
        fds = []
        try:
            fd = os.open(root, flags | os.O_DIRECTORY)
            fds.append(fd)
            parts = Path(relative_path).parts
            for i, part in enumerate(parts):
                fd = os.open(part, flags | (os.O_DIRECTORY if i < len(parts) - 1 else 0), dir_fd=fd)
                fds.append(fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise CockpitError("Not a regular file", code="bad_request")
            if info.st_size > MAX_ARTIFACT_BYTES:
                raise CockpitError(
                    f"Artifact too large: size_bytes={info.st_size}, "
                    f"max_bytes={MAX_ARTIFACT_BYTES}",
                    status_code=413,
                    code="artifact_too_large",
                )
            data = os.read(fd, MAX_ARTIFACT_BYTES + 1)
            if len(data) > MAX_ARTIFACT_BYTES:
                raise CockpitError(
                    f"Artifact too large: size_bytes={len(data)}, max_bytes={MAX_ARTIFACT_BYTES}",
                    status_code=413,
                    code="artifact_too_large",
                )
            return {
                "path": relative_path,
                "size_bytes": len(data),
                "modified_ms": int(info.st_mtime * 1000),
                "content": data.decode("utf-8", errors="replace"),
            }
        except FileNotFoundError as exc:
            raise CockpitError("Artifact not found", status_code=404, code="not_found") from exc
        except OSError as exc:
            raise CockpitError(
                "Forbidden artifact path", status_code=403, code="path_forbidden"
            ) from exc
        finally:
            for fd in reversed(fds):
                os.close(fd)
