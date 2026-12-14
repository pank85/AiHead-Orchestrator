"""Project-scoped cockpit operations and read-only orchestration artifacts."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
import time
import uuid
from dataclasses import asdict
from datetime import date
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
        persona_dir: Path | None = None,
    ) -> None:
        self.project_root = Path(project_root).resolve()
        self.bridge = bridge
        self.config_path = (
            Path(config_path).resolve() if config_path else self.project_root / ".herdr-master.toml"
        )
        self.executable = executable
        self.persona_dir = Path(persona_dir) if persona_dir is not None else (
            Path.home() / ".herdr-master" / "persona"
        )
        self.digest = hashlib.sha256(str(self.project_root).encode()).hexdigest()

    def get_persona(self) -> dict[str, Any]:
        default_path = Path(__file__).resolve().parent / "personas" / "human-architect.md"
        prompt_path = self.persona_dir / "human-architect.md"
        decisions_path = self.persona_dir / "decisions.md"
        default_prompt = default_path.read_text(encoding="utf-8")
        is_custom = prompt_path.is_file()
        return {
            "name": "persona-human-architect",
            "prompt": prompt_path.read_text(encoding="utf-8") if is_custom else default_prompt,
            "default_prompt": default_prompt,
            "is_custom": is_custom,
            "prompt_path": str(prompt_path),
            "decisions": (
                decisions_path.read_text(encoding="utf-8") if decisions_path.is_file() else ""
            ),
            "decisions_path": str(decisions_path),
        }

    def _write_persona_file(self, name: str, content: str) -> None:
        self.persona_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.persona_dir, 0o700)
        fd, temporary = tempfile.mkstemp(prefix=".persona-", dir=self.persona_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
            os.replace(temporary, self.persona_dir / name)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def save_persona(self, *, prompt: str | None = None, decisions: str | None = None) -> dict:
        if prompt is not None and not isinstance(prompt, str):
            raise ValueError("prompt must be a string")
        if decisions is not None and not isinstance(decisions, str):
            raise ValueError("decisions must be a string")
        if prompt is not None:
            self._write_persona_file("human-architect.md", prompt)
        if decisions is not None:
            self._write_persona_file("decisions.md", decisions)
        return self.get_persona()

    def reset_persona(self) -> dict:
        (self.persona_dir / "human-architect.md").unlink(missing_ok=True)
        return self.get_persona()

    def append_persona_decision(
        self, *, topic: str, decision: str, rationale: str = ""
    ) -> dict:
        if not isinstance(topic, str) or not topic.strip():
            raise ValueError("topic must be non-empty")
        if not isinstance(decision, str) or not decision.strip():
            raise ValueError("decision must be non-empty")
        if not isinstance(rationale, str):
            raise ValueError("rationale must be a string")
        existing = self.get_persona()["decisions"]
        separator = "\n" if existing and not existing.endswith("\n") else ""
        block = (f"## [{date.today().isoformat()}] {topic.strip()}\n"
                 f"- **Decision:** {decision.strip()}\n"
                 f"- **Rationale:** {rationale.strip()}\n")
        self._write_persona_file("decisions.md", existing + separator + block)
        return self.get_persona()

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

    async def list_folders(self) -> dict[str, Any]:
        cfg = load_effective_project_config(self.project_root)
        default = cfg.projects.default_folder
        favorites = list(
            dict.fromkeys(str(Path(f.path).expanduser()) for f in cfg.projects.favorites)
        )
        listing = await self.bridge.list_terminals(all_terminals=False)
        recent = list(dict.fromkeys(t["cwd"] for t in listing.get("terminals", []) if t.get("cwd")))
        return {
            "default_folder": (
                str(Path(default).expanduser()) if default else str(self.project_root)
            ),
            "favorites": favorites,
            "recent": recent,
        }

    def _launch_cwd(self, cwd: str | None) -> Path:
        if not cwd:
            return self.project_root
        try:
            folder = Path(cwd).expanduser().resolve()
            if folder.is_dir():
                return folder
        except (OSError, RuntimeError, ValueError):
            pass
        raise CockpitError("Working directory does not exist", status_code=400, code="bad_request")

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
    async def ensure_aihead(
        self, *, kind=None, model=None, effort=None, task=None, automode=None,
        cwd: str | None = None,
    ):
        result = await ensure_core_aihead(
            backend="core",
            config_path=self.config_path,
            cwd=self._launch_cwd(cwd),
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
        cwd: str | None = None,
    ):
        result = await launch_core_workflow(
            skill,
            intent,
            cwd=self._launch_cwd(cwd),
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

    def _store(self):
        root = self.project_root / ".orchestration"
        path = root / "cockpit_inbox.json"
        if root.is_symlink() or path.is_symlink():
            raise CockpitError("Forbidden store path", status_code=403, code="path_forbidden")
        try:
            with path.open(encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    def _save_store(self, store):
        root = self.project_root / ".orchestration"
        if root.is_symlink():
            raise CockpitError("Forbidden store path", status_code=403, code="path_forbidden")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix=".cockpit-", dir=root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(store, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(path, root / "cockpit_inbox.json")
        finally:
            if os.path.exists(path):
                os.unlink(path)

    @staticmethod
    def _now():
        return int(time.time() * 1000)

    async def list_inbox(self, *, internal=False):
        store = self._store()
        items = list(store.get("inbox", []))
        listing = await self.bridge.list_terminals(all_terminals=False)
        for term in listing.get("terminals", []):
            if term.get("state", "live") != "live":
                continue
            labels = term.get("labels") or {}
            status = term.get("status") or {}
            if not isinstance(status, dict):
                status = {}
            view = labels.get("aihead.view")
            blocked = status.get("state") == "blocked" and status.get("kind") in {
                "question",
                "permission",
                "auth",
            }
            if view == "plan" or not (
                blocked
                or view in {"question", "update", "info"}
                or labels.get("herdr.role") == "inspector"
            ):
                continue
            addr = term.get("address")
            if not addr:
                continue
            turn = status.get("turn", term.get("turn"))
            if addr in store.get("dismissed_live", {}):
                if store["dismissed_live"][addr] == turn:
                    continue
            state = store.get("live_states", {}).get(addr, {})
            if state.get("turn") != turn:
                state = {}
            items.append(
                {
                    "id": f"live:{addr}",
                    "kind": "question" if blocked or view == "question" else "update",
                    "status": state.get("status", "pending"),
                    "title": term.get("name") or addr,
                    "body": status.get("message") or "",
                    "source_terminal": addr,
                    "source_role": "inspector"
                    if labels.get("herdr.role") == "inspector"
                    else ("aihead" if labels.get("aihead.role") else "worker"),
                    "source_name": term.get("name") or addr,
                    "created_ms": term.get("created_ms") or status.get("updated_ms") or 0,
                    "reply": state.get("reply"),
                    "replied_ms": state.get("replied_ms"),
                    "_turn": turn,
                }
            )
        items.sort(key=lambda i: i.get("created_ms") or 0, reverse=True)
        if not internal:
            for item in items:
                item.pop("_turn", None)
        return {"unread_count": sum(i["status"] == "pending" for i in items), "items": items}

    def create_inbox(self, data):
        if data.get("kind") not in {"question", "update", "blocker"}:
            raise ValueError("Invalid inbox kind")
        if not all(isinstance(data.get(k), str) and data[k].strip() for k in ("title", "body")):
            raise ValueError("title and body are required")
        if data.get("source_role", "aihead") not in {"aihead", "herdr-master", "worker"}:
            raise ValueError("Invalid source role")
        item = {
            "id": str(uuid.uuid4()),
            "kind": data["kind"],
            "status": "pending",
            "title": data["title"],
            "body": data["body"],
            "source_role": data.get("source_role", "aihead"),
            "source_terminal": data.get("source_terminal"),
            "source_name": data.get("source_name", ""),
            "created_ms": self._now(),
            "reply": None,
            "replied_ms": None,
        }
        store = self._store()
        store.setdefault("inbox", []).append(item)
        self._save_store(store)
        return item

    async def _find_inbox(self, item_id):
        if not item_id.startswith("live:"):
            for item in self._store().get("inbox", []):
                if item["id"] == item_id:
                    return item
        else:
            for item in (await self.list_inbox(internal=True))["items"]:
                if item["id"] == item_id:
                    return item
        raise CockpitError("Inbox item not found", status_code=404, code="not_found")

    def _update_inbox(self, item, **updates):
        store = self._store()
        if item["id"].startswith("live:"):
            store.setdefault("live_states", {})[item["source_terminal"]] = {
                "turn": item.get("_turn"),
                **updates,
            }
        else:
            for saved in store.get("inbox", []):
                if saved["id"] == item["id"]:
                    saved.update(updates)
                    break
        self._save_store(store)
        item.update(updates)
        item.pop("_turn", None)
        return item

    async def _deliver(self, terminal, text, force=False):
        if not terminal:
            return {"sent": False, "error": "No source terminal"}
        try:
            result = await self.bridge.send_terminal(terminal, text, force=force)
            if isinstance(result, dict) and (result.get("sent") is False or result.get("error")):
                return {"sent": False, "error": str(result.get("error", "Delivery failed"))}
            return {"sent": True}
        except Exception as exc:
            return {"sent": False, "error": str(exc)}

    async def reply_inbox(self, item_id, text, force=False):
        if not isinstance(text, str) or not text.strip() or not isinstance(force, bool):
            raise ValueError("text must be non-empty and force must be a boolean")
        item = await self._find_inbox(item_id)
        delivery = await self._deliver(
            item.get("source_terminal"), f"Inbox reply ({item['title']}): {text}", force
        )
        if item_id.startswith("live:") and not delivery["sent"]:
            raise CockpitError(delivery["error"], status_code=502, code="delivery_failed")
        item = self._update_inbox(item, status="answered", reply=text, replied_ms=self._now())
        return {"item": item, "delivered": delivery["sent"], "delivery": delivery}

    async def dismiss_inbox(self, item_id):
        return {"item": self._update_inbox(await self._find_inbox(item_id), status="dismissed")}

    async def delete_inbox_item(self, item_id):
        item = await self._find_inbox(item_id)
        store = self._store()
        if item_id.startswith("live:"):
            addr = item["source_terminal"]
            store.setdefault("dismissed_live", {})[addr] = item.get("_turn")
            store.get("live_states", {}).pop(addr, None)
        else:
            store["inbox"] = [i for i in store.get("inbox", []) if i["id"] != item_id]
        self._save_store(store)
        return {"deleted": item_id}

    async def clear_non_pending_inbox(self):
        store = self._store()
        items = store.get("inbox", [])
        kept = [item for item in items if item["status"] == "pending"]
        store["inbox"] = kept
        self._save_store(store)
        listing = await self.list_inbox()
        return {"deleted_count": len(items) - len(kept), "unread_count": listing["unread_count"]}

    @staticmethod
    def _views(plan, summary, spec, prompt, paths=None):
        titles = ("Plan", "AiHead Summary & Decisions", "Spec", "Original Prompt (User Request)")
        return {
            key: {"title": title, "content": content or "", "path": path}
            for key, title, content, path in zip(
                ("plan", "summary", "spec", "prompt"),
                titles,
                (plan, summary, spec, prompt),
                paths or [None] * 4,
                strict=False,
            )
        }

    def _run_plan(self, run_id):
        if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
            return None
        root = self._safe_orchestration_path(run_id)
        if not root.is_dir():
            return None

        def artifact(names):
            for name in names:
                relative = f"{run_id}/{name}"
                try:
                    return self.read_artifact(relative)["content"], relative
                except CockpitError as exc:
                    if exc.status_code not in (403, 404):
                        raise
            return "", None

        plan, pp = artifact(["plan.md", "final_plan.md"])
        summary, sp = artifact(["summary.md", "handoff.md", "review_report.md"])
        spec, xp = artifact(["spec.md"])
        prompt, up = artifact(["prompt.md", "briefs/scout.md", "briefs/architect.md", "brief.md"])
        _, handoff_path = artifact(["handoff.md"])
        if not (pp or xp or handoff_path):
            return None
        if not summary:
            summary, sp = artifact(["scout_report.md"])
            summary = summary or f"# Run summary\n\nOrchestration run: {run_id}"
        decision = self._store().get("plan_decisions", {}).get(f"run:{run_id}", {})
        _, progressed_path = artifact(["handoff.md", "review_report.md", "final_plan.md"])
        briefs = root / "briefs"
        brief_progress = False
        if briefs.is_dir() and not briefs.is_symlink():
            brief_progress = any(
                p.is_file() and not p.is_symlink()
                and (p.name == "integrator.md" or p.match("coder-*.md"))
                for p in briefs.iterdir()
            )
        metadata, _ = artifact(["approval.json"])
        try:
            approval = json.loads(metadata) if metadata else {}
        except (ValueError, TypeError):
            approval = {}
        ai_approved = isinstance(approval, dict) and (
            approval.get("status") == "approved_by_ai"
            or approval.get("approved_by") in ("ai", "aihead")
            or approval.get("auto_approved") is True
        )
        inferred_status = (
            "approved_by_ai" if progressed_path or brief_progress or ai_approved else "pending"
        )
        return {
            "id": f"run:{run_id}",
            "title": run_id,
            "status": decision.get("status", inferred_status),
            "source_role": "aihead",
            "source_terminal": None,
            "source_name": run_id,
            "created_ms": int(root.stat().st_mtime * 1000),
            "decision_note": decision.get("decision_note"),
            "views": self._views(plan, summary, spec, prompt, [pp, sp, xp, up]),
            "artifacts": [
                {"name": Path(p).name, "path": p}
                for p in dict.fromkeys(p for p in (pp, sp, xp, up) if p)
            ],
        }

    def list_plans(self):
        plans = list(self._store().get("plans", []))
        for run in self.list_runs()["runs"]:
            plan = self._run_plan(run["run_id"])
            if plan:
                plans.append(plan)
        plans.sort(key=lambda p: p.get("created_ms") or 0, reverse=True)
        rows = []
        for plan in plans:
            row = {k: v for k, v in plan.items() if k not in {"views", "artifacts"}}
            row.update({f"has_{k}": bool(v.get("content")) for k, v in plan["views"].items()})
            rows.append(row)
        return {"pending_count": sum(p["status"] == "pending" for p in plans), "plans": rows}

    def get_plan(self, plan_id):
        if plan_id.startswith("run:"):
            plan = self._run_plan(plan_id[4:])
            if plan:
                return plan
        else:
            for plan in self._store().get("plans", []):
                if plan["id"] == plan_id:
                    return plan
        raise CockpitError("Plan not found", status_code=404, code="not_found")

    def delete_plan(self, plan_id):
        store = self._store()
        plans = store.get("plans", [])
        if any(plan["id"] == plan_id for plan in plans):
            store["plans"] = [plan for plan in plans if plan["id"] != plan_id]
            self._save_store(store)
            return {"deleted": plan_id}
        if plan_id.startswith("run:"):
            run_id = plan_id[4:]
            root = self.project_root / ".orchestration"
            if (not run_id or run_id == "." or "/" in run_id or ".." in run_id or "\x00" in run_id
                    or run_id == "cockpit_inbox.json" or root.is_symlink()):
                raise CockpitError("Forbidden plan path", status_code=403, code="path_forbidden")
            target = root / run_id
            if (target.is_symlink() or target.resolve() == root.resolve()
                    or not target.resolve().is_relative_to(root.resolve())):
                raise CockpitError("Forbidden plan path", status_code=403, code="path_forbidden")
            if target.is_dir() and self._run_plan(run_id):
                shutil.rmtree(target)
                store.get("plan_decisions", {}).pop(plan_id, None)
                self._save_store(store)
                return {"deleted": plan_id}
        raise CockpitError("Plan not found", status_code=404, code="not_found")

    def clear_non_pending_plans(self):
        listing = self.list_plans()
        ids = [p["id"] for p in listing["plans"] if p["status"] != "pending"]
        for plan_id in ids:
            self.delete_plan(plan_id)
        return {"deleted_count": len(ids), "pending_count": self.list_plans()["pending_count"]}

    def create_plan(self, data):
        if not all(isinstance(data.get(k), str) and data[k].strip() for k in ("title", "plan")):
            raise ValueError("title and plan are required")
        if data.get("source_role", "aihead") not in {"aihead", "herdr-master", "ergo", "council"}:
            raise ValueError("Invalid source role")
        if data.get("status", "pending") not in {"pending", "approved_by_ai"}:
            raise ValueError("Invalid initial status")
        if not all(isinstance(data.get(k, ""), str) for k in ("summary", "spec", "prompt")):
            raise ValueError("Plan views must be strings")
        plan = {
            "id": str(uuid.uuid4()),
            "title": data["title"],
            "status": data.get("status", "pending"),
            "source_role": data.get("source_role", "aihead"),
            "source_terminal": data.get("source_terminal"),
            "source_name": data.get("source_name", ""),
            "created_ms": self._now(),
            "decision_note": None,
            "views": self._views(
                data["plan"], data.get("summary"), data.get("spec"), data.get("prompt")
            ),
            "artifacts": [],
        }
        store = self._store()
        store.setdefault("plans", []).append(plan)
        self._save_store(store)
        return plan

    async def decide_plan(self, plan_id, decision, note=""):
        statuses = {
            "approve": "approved",
            "request_changes": "changes_requested",
            "archive": "archived",
        }
        if decision not in statuses or not isinstance(note, str):
            raise ValueError("Invalid decision or note")
        plan = self.get_plan(plan_id)
        plan.update(status=statuses[decision], decision_note=note)
        store = self._store()
        if plan_id.startswith("run:"):
            store.setdefault("plan_decisions", {})[plan_id] = {
                "status": plan["status"],
                "decision_note": note,
            }
        else:
            for index, saved in enumerate(store.get("plans", [])):
                if saved["id"] == plan_id:
                    store["plans"][index] = plan
                    break
        self._save_store(store)
        delivery = {"sent": False}
        if decision != "archive" and plan.get("source_terminal"):
            prefix = "APPROVED" if decision == "approve" else "REVISE"
            delivery = await self._deliver(plan["source_terminal"], f"{prefix}: {note}")
        return {"plan": plan, "delivered": delivery["sent"]}
