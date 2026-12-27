---
id: feature.experts
kind: feature
status: draft
targets:
  - src/herdr_master/cockpit/experts.py
  - src/herdr_master/cockpit/server.py
  - src/herdr_master/cockpit/services.py
  - src/herdr_master/cli/cockpit.py
  - src/herdr_master/core/catalog.py
  - src/herdr_master/herdr/core_delegation.py
  - src/herdr_master/cockpit/static/index.html
  - src/herdr_master/cockpit/static/app.js
  - src/herdr_master/cockpit/static/styles.css
---

# Experts Feature Specification

## 1. Goal & Non-Goals

### Goal

Provide a first-class, user-owned **Experts** library in AiHead Cockpit: reusable Markdown role/workflow specialists with optional proposed launch defaults (`harness`, `model`, `effort`). Users can author, organize, import/export, and launch Experts across all 8 Herdr Core harnesses—locally or on remote SSH/WSL/peer machines—from the Cockpit UI, REST API, or CLI, and delegating skills can discover and reuse them.

### Non-Goals

- **Separate from `persona-human-architect`**: Experts are completely independent from the singleton read-only review gate in `src/herdr_master/core/persona.py` (`~/.herdr-master/persona/`, `/api/persona*`, `aihead persona`). Experts do not share storage, schemas, APIs, or UI views with `persona-human-architect`.
- **Not a project config section**: Experts are stored on the connected Herdr Core (`hc`) host under `<host_home>/.herdr-master/cockpit/experts/`, not in `.herdr-master.toml`. They never mutate project TOML files.
- **Not a secret store**: Expert files must never store API keys, tokens, passwords, or private credentials.
- **Not a permission bypass**: Expert launches always keep `skip_permissions=False` in `build_core_argv` and never emit bypass flags (`CORE_BYPASS_FLAGS`).
- **Advisory defaults, not hard locks**: Saved `harness`, `model`, and `effort` values are proposed defaults that remain editable at launch time; launch-time validation still checks catalog/harness validity.

---

## 2. Storage & File Schema

### Location

Experts are stored in the shared Cockpit host directory alongside Inbox and Plans so that Docker Web UI, Windows Desktop (SSH/WSL/local), Android PWA, and host CLI (`aihead cockpit expert-post`) all read and write the exact same library:

- **Shared host path (Unix & Windows)**: `<host_home>/.herdr-master/cockpit/experts/<slug>.md`
  - **Local native Cockpit & host CLI**: `~/.herdr-master/cockpit/experts/<slug>.md` (`%USERPROFILE%\.herdr-master\cockpit\experts\<slug>.md` on Windows).
  - **Docker & remote SSH/WSL Cockpit connections**: accessed over `hc` (`CoreBridge.probe_host_profile`, `machine_exec`, `file_read`, `file_write`) using `PurePosixPath` on POSIX hosts and `PureWindowsPath` on Windows hosts, resolving `<host_home>` on the target `hc` host.
- **Legacy migration (non-destructive)**: When the local default `~/.herdr-master/cockpit/experts/` directory is empty or not yet created and valid `.md` files exist in the previous per-client path (`~/.config/aihead-cockpit/experts/` on Unix, `%APPDATA%\aihead-cockpit\experts\` on Windows), `ExpertStore` copies them non-destructively on first access without modifying or deleting the originals.
- **Override**: `CockpitConfig.experts_dir` / `AIHEAD_COCKPIT_EXPERTS_DIR` (or `<connections_dir>/experts` / `<auth_dir>/experts` when explicitly configured for local/test isolation).

### Slug / ID Contract

- `id` (slug) MUST match `^[a-z0-9][a-z0-9_-]{0,63}$` (matching `_ID_RE` in `connections.py`).
- Filename MUST be `<id>.md` directly inside the experts directory.
- Reject path separators, `..`, NUL/control characters, and any symlinked experts directory or target file.

### File Format (YAML Frontmatter + Markdown Body)

Each `<slug>.md` file contains a UTF-8 YAML frontmatter block followed by a Markdown body holding the reusable instructions:

```markdown
---
schema_version: 1
id: postgres-perf-reviewer
name: PostgreSQL Performance Reviewer
description: Audits SQL queries, indexes, and EXPLAIN plans for regressions.
harness: claude
model: claude-sonnet-4-6
effort: high
tags:
  - database
  - performance
created_at: "2026-12-26T20:00:00Z"
updated_at: "2026-12-26T20:00:00Z"
---

# Role

You are a PostgreSQL performance specialist...
```

| Field | Type | Required | Constraints / Defaults |
| --- | --- | --- | --- |
| `schema_version` | `int` | Yes | Must be `1` (`type(v) is int`). |
| `id` | `str` | Yes | Slug `^[a-z0-9][a-z0-9_-]{0,63}$`; must match filename stem. |
| `name` | `str` | Yes | Non-empty trimmed string, max 120 chars, no `\x00`/`\r`/`\n`. |
| `description` | `str` | No | Default `""`; trimmed single-line summary, max 500 chars. |
| `harness` | `str \| null` | No | Default `null`; if set, must be a valid `HarnessKind` (`agy`, `pi`, `claude`, `opencode`, `codex`, `gemini`, `hermes`, `kilo`). |
| `model` | `str \| null` | No | Default `null`; if set, non-empty trimmed string without control chars or bypass flags. |
| `effort` | `str \| null` | No | Default `null`; if set, normalized via `normalize_effort()` (`low`, `medium`, `high`, `max`; `xhigh` -> `max`). |
| `tags` | `list[str]` | No | Default `[]`; deduplicated lowercase strings (`^[a-z0-9][a-z0-9_-]{0,31}$`), max 20 tags. |
| `created_at` | `str` | Yes | ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`), set on creation, preserved on update. |
| `updated_at` | `str` | Yes | ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`), updated on every write. |
| Markdown body (`instructions`) | `str` | Yes | Non-empty Markdown text, UTF-8, max 256 KiB, normalized to `\n` with trailing newline. |

### Durability, Locking & Permissions

- Serialize reads/writes with `herdr_master.cockpit.fs_lock.file_lock(experts_dir / ".lock")` (shared lock for reads where supported, exclusive lock for mutations; works via `fcntl.flock` on POSIX and `msvcrt.locking` on Windows).
- Create `experts_dir` with mode `0o700` on POSIX (`os.chmod` enforced unless `EPERM`/`EROFS`).
- Refuse operations if `experts_dir`, its parent, or target `<slug>.md` is a symlink.
- Atomic writes: create temp file via `tempfile.mkstemp(dir=experts_dir, prefix=".expert-")`, set mode `0o600` (`os.fchmod` / `os.chmod` on POSIX), write UTF-8 content, `flush()` + `os.fsync()`, then `os.replace(tmp, target)`. Clean up temp file in `finally` on any error.
- Use `ruamel.yaml` (safe loader/dumper, already a project dependency) for frontmatter parsing and deterministic serialization.

---

## 3. REST API Contract

All `/api/experts*` endpoints require standard Cockpit authentication (`X-Cockpit-Token` header or `aihead_cockpit_session` cookie) and existing Host/Origin checks in `CockpitServer`.

### Connection-Scoped CRUD, Export & Import Endpoints

All `/api/experts*` endpoints accept an optional `?conn=<conn_id>` query parameter and default to the active connection when `?conn=` is omitted (so existing callers without `?conn=` keep working cleanly). When the target connection uses a remote or Docker `hc` host (`_uses_remote_experts_fs()`), operations read and write `<host_home>/.herdr-master/cockpit/experts/<slug>.md` over `hc`; otherwise they use the local `ExpertStore`:

| Method & Path | Purpose | Status Codes |
| --- | --- | --- |
| `GET /api/experts` | List experts. Query params: `q` (substring match on `id`, `name`, `description`, `tags`), `tag` (exact tag filter), `include_instructions=true\|false` (default `false`). Returns `{"experts": [...]}` sorted by `name` (case-insensitive) then `id`. | `200`, `400` |
| `POST /api/experts` | Create expert from JSON body `{id?, name, description?, harness?, model?, effort?, tags?, instructions}`. If `id` is omitted, derive slug from `name`. Returns created expert object (including `instructions`). | `201`, `400`, `409` (slug exists) |
| `GET /api/experts/<id>` | Return single expert JSON object including `instructions`. | `200`, `400`, `404` |
| `PUT /api/experts/<id>` | Update an existing expert. Body accepts `{name?, description?, harness?, model?, effort?, tags?, instructions?}` (unknown keys rejected with `400`; `id` and `created_at` are immutable). Returns updated expert object. | `200`, `400`, `404` |
| `DELETE /api/experts/<id>` | Delete `<id>.md`. Returns `{"deleted": "<id>"}`. | `200`, `400`, `404` |
| `GET /api/experts/export` | Export experts. Query params: `ids` (optional comma-separated slugs; omit for all) and `format=json\|md` (default `json`). `format=md` requires exactly one matching expert (returns `400` if multiple, `404` if unknown) and responds with `Content-Type: text/markdown; charset=utf-8` + `Content-Disposition: attachment; filename="<slug>.md"`. `format=json` responds with `application/json` bundle `{"schema_version": 1, "exported_at": "...", "experts": [...]}` + `Content-Disposition: attachment; filename="aihead-experts.json"`. | `200`, `400`, `404` |
| `POST /api/experts/import` | Import a single `.md` expert or a JSON bundle. Accepts either: (a) `Content-Type: application/json` with `{format?: "json"\|"md", content?: "<md text>", experts?: [...], expert?: {...}, conflict?: "skip"\|"rename"\|"overwrite", dry_run?: bool}` (also accepts raw exported JSON bundle directly with query params `?conflict=...&dry_run=...`), or (b) `Content-Type: text/markdown` raw body with query params `?conflict=...&dry_run=...`. | `200`, `400`, `413` |

#### Import Conflict & Dry-Run Semantics

- `conflict`:
  - `skip` (default): leave existing expert untouched; item action is `"skip"`.
  - `rename`: allocate first unused slug `<base>-2`, `<base>-3`, ... (respecting 64-char limit); item action is `"rename"` with `resolved_id`.
  - `overwrite`: replace existing expert while preserving original `created_at` and refreshing `updated_at`; item action is `"overwrite"`.
- `dry_run` (default `false`): when `true`, validate all items and compute planned actions without acquiring write mutations or modifying disk.
- Response payload (`200`):

```json
{
  "dry_run": true,
  "conflict": "skip",
  "summary": {"create": 1, "overwrite": 0, "rename": 0, "skip": 1, "error": 0},
  "items": [
    {"id": "sql-auditor", "resolved_id": "sql-auditor", "name": "SQL Auditor", "action": "create", "error": null},
    {"id": "code-reviewer", "resolved_id": "code-reviewer", "name": "Code Reviewer", "action": "skip", "error": null}
  ]
}
```

### Connection-Scoped Launch Endpoint

Dispatched **after** `_resolve_target(query)` and `_parse_on(query, data)`:

- **`POST /api/experts/<id>/launch?conn=<conn_id>&on=<machine>`**
- Request body (JSON, all fields optional):
  - `harness`: `str | null` — override Expert's proposed harness
  - `model`: `str | null` — override Expert's proposed model (explicit `""` clears saved model to use harness default)
  - `effort`: `str | null` — override Expert's proposed effort (explicit `""` clears saved effort)
  - `cwd`: `str | null` — working directory on target host (falls back to Cockpit connection/project default)
  - `name`: `str | null` — terminal display name (defaults to `<expert-id>` or `<expert-id>-<folder-basename>`)
  - `task`: `str | null` — optional upfront user task appended to the Expert prompt
  - `on`: `str | null` — optional machine/peer target (same precedence as `_parse_on(query, data)`)
- Resolution precedence: request override > Expert frontmatter default > effective project/Cockpit default (`harness` falls back to `load_effective_project_config(project_root).ai_head.binding.kind`).
- Labels attached to spawned terminal: `{"aihead.role": "expert", "aihead.expert": expert.id, "aihead.harness": effective_harness}` (plus custom name via `terminal.run` / `_label_custom_name`).
- Returns `201`:

```json
{
  "address": "t42a",
  "state": "live",
  "expert_id": "postgres-perf-reviewer",
  "harness": "claude",
  "model": "claude-sonnet-4-6",
  "effort": "high",
  "cwd": "/path/to/repo",
  "name": "postgres-perf-reviewer"
}
```

---

## 4. 8-Harness Prompt Injection & Effort Support

Expert launch MUST reuse `build_core_argv()` (`src/herdr_master/core/catalog.py`) and `_build_core_launch_argv()` / `_build_core_launch_argv_async()` (`src/herdr_master/herdr/core_delegation.py`) rather than duplicating per-harness CLI logic.

### Optional Model in `build_core_argv`

Extend `build_core_argv(kind, model: str | None = None, effort=None, *, executable, prompt_text=None, query_path=None, skip_permissions=False)` and `_build_core_launch_argv*`:

- When `model` is non-empty: keep existing validation and `build_agent_args(spec.kind, model, effort_key, skip_permissions=False)` behavior unchanged.
- When `model` is `None` or `""`:
  - Omit model selection flags so the harness uses its own default model.
  - Still validate `effort` via `normalize_effort()` and append `[policy.effort_flag, effort_key]` when `policy.effort_flag` is defined.
  - Still prepend `effort_phrase(effort_key)` when `policy.prompt_effort` is `True` and `prompt_text` is provided.
  - Still enforce `skip_permissions=False` and reject `CORE_BYPASS_FLAGS`.

### Prompt Assembly

Every Expert launch produces a non-empty prompt combining an Expert instructions preamble and the optional user task:

```text
# Expert: <Expert Name> (<expert-id>)

Follow the Expert instructions below for this session.

<Expert Markdown instructions>

---
Task:
<user task>
```

When `task` is omitted or blank, replace the `Task:` section with:

```text
---
Confirm you have loaded these Expert instructions in 1-2 short sentences and ask the user what they would like to work on.
```

### Delivery Matrix Across All 8 Harnesses

| Harness | `prompt_delivery` | Prompt Injection | Effort Mechanism |
| --- | --- | --- | --- |
| `agy` | `flag` | `--prompt-interactive <prompt>` | Flag `--effort <level>` |
| `pi` | `positional_sep` | `-- <prompt>` | Flag `--thinking <level>` |
| `claude` | `positional_sep` | `-- <prompt>` | Prompt phrase (`prompt_effort=True`) |
| `opencode` | `flag` | `--prompt <prompt>` | Prompt phrase (`prompt_effort=True`) |
| `hermes` | `query_file` | `chat --query-file <path>` (`write_private_core_query_file` local / `write_remote_core_query_file` remote via `bridge.file_write`) | Flag `--reasoning <level>` |
| `codex` | `positional_sep` | `-- <prompt>` | None (reject explicit effort with `400`) |
| `gemini` | `flag` | `--prompt-interactive <prompt>` | None (reject explicit effort with `400`) |
| `kilo` | `positional_sep` | `-- <prompt>` | Prompt phrase (`prompt_effort=True`) |

- Because Expert launches always include a prompt, `prompt_effort=True` harnesses (`claude`, `opencode`, `kilo`) support `effort` seamlessly even without a workflow skill.
- For `hermes`, remote SSH/WSL connections and peer `on=<machine>` targets MUST write the private query file on the target host via `write_remote_core_query_file(bridge, prompt, prefix=f"expert-{expert.id}", on=on)` inside `_build_core_launch_argv_async()`.

---

## 5. Remote Harness Access (CLI) & Token Safety

Add three subcommands under `aihead cockpit` in `src/herdr_master/cli/cockpit.py`:

- **`aihead cockpit expert-list [--json] [--tag <tag>] [--search <query>] [--experts-dir <path>]`**
  - Lists all experts (compact table by default; full JSON `{"experts": [...]}` with `--json`).
- **`aihead cockpit expert-show <id> [--json] [--experts-dir <path>]`**
  - Prints full expert details + Markdown instructions (or JSON object with `--json`); exits non-zero if not found.
- **`aihead cockpit expert-post --name <name> [--id <slug>] [--description <desc>] [--harness <h>] [--model <m>] [--effort <e>] [--tag <t> ...] (--body <text> | --body-file <path>) [--overwrite] [--json] [--experts-dir <path>]`**
  - Creates a new expert (or updates an existing slug when `--overwrite` is explicitly passed; otherwise fails with a clear conflict error). Prints saved expert summary (or JSON with `--json`).

### Transport Resolution (Single Authoritative Library)

1. **Remote / Cockpit HTTP mode (preferred)**: If `AIHEAD_COCKPIT_URL` is set (and `--experts-dir` is not explicitly given), the CLI calls the Cockpit host's REST API (`/api/experts`, `/api/experts/<id>`) so harnesses running over SSH, WSL, or remote peers read and write the Cockpit host's single library instead of creating split local copies.
   - Authenticates via HTTP header `X-Cockpit-Token: <AIHEAD_COCKPIT_TOKEN>` (read from `AIHEAD_COCKPIT_TOKEN` env var).
   - Validates `AIHEAD_COCKPIT_URL` uses `http://` or `https://` scheme; enforces explicit timeout (e.g. 10s).
   - Never passes the token in URL query parameters or subprocess `argv`.
   - Never logs or echoes the token in stdout/stderr on errors.
2. **Local fallback mode**: If `AIHEAD_COCKPIT_URL` is unset (or `--experts-dir` is explicitly provided), the CLI reads/writes the shared local Cockpit experts directory (`~/.herdr-master/cockpit/experts/`, or `AIHEAD_COCKPIT_EXPERTS_DIR` / `--experts-dir`) directly through `herdr_master.cockpit.experts` with `file_lock`. Because this is the exact same folder Docker and Windows Cockpit read over `hc`, host CLI writes are immediately visible in every Cockpit client connected to that host.

### Safe Auto-Propagation of `AIHEAD_COCKPIT_URL` / `AIHEAD_COCKPIT_TOKEN`

When Cockpit spawns a terminal (Expert, Harness, Workflow, or AiHead):

- **Local target (same host as Cockpit, loopback bind)**: Cockpit MAY inject `AIHEAD_COCKPIT_URL=http://127.0.0.1:<port>` and `AIHEAD_COCKPIT_TOKEN=<token>` via the terminal's `env` map (`terminal.run` `env` parameter).
- **Remote SSH / WSL / peer (`on=<machine>`) targets**:
  - Do **NOT** pass a loopback `127.0.0.1` / `localhost` / `::1` URL to a remote machine where loopback resolves to the wrong host.
  - Inject `AIHEAD_COCKPIT_URL` + `AIHEAD_COCKPIT_TOKEN` to remote targets **only** when a reachable non-loopback origin is explicitly configured (`CockpitConfig.public_origin`, or `--allow-remote` with a non-loopback bind address / explicit `AIHEAD_COCKPIT_ADVERTISE_URL`).
  - Tokens MUST only travel via process `env`, never in `argv`, query files, or terminal labels.

---

## 6. Cockpit UI

### 6.1 New Terminal Menu (`#spawn-dialog`)

Extend `select[name="terminal_type"]` in `src/herdr_master/cockpit/static/index.html` and `app.js`:

- Options: **Shell** (`shell`) | **Harness** (`agent`) | **Expert** (`expert`).
- Selecting **Expert** displays:
  1. **Expert selector**: dropdown populated from `GET /api/experts` showing `<name>` (with harness/model summary if set) and a short description preview; includes an empty-state hint linking to **Settings -> Experts**.
  2. **Working folder (`#spawn-folder`)**: existing folder input, Browse button, and favorite/recent folder chips.
  3. **Session name (`#spawn-name`)**: optional, auto-suggested from `<expert-id>-<folder>` until manually edited.
  4. **Harness / Model / Effort overrides**: pre-filled from the selected Expert's saved `harness`, `model`, and `effort` whenever the Expert changes; all three remain editable.
     - Effort enablement rule: `effort` is enabled when `effectiveHarness.effort_flag || effectiveHarness.prompt_effort` (enabling effort for `claude`, `opencode`, `kilo` in addition to `agy`, `pi`, `hermes`), and disabled with a clear hint only when the effective harness supports neither (`codex`, `gemini`).
  5. **Task (optional)**: multiline `<textarea name="task">` for an optional initial task/context.
- Submit calls `POST /api/experts/<id>/launch?conn=<activeConn>&on=<activePeer>` and opens the spawned terminal.

### 6.2 Dedicated Settings -> Experts Page

Add a dedicated **Experts** page accessible from the Settings gear menu (`#fleet-settings-menu` -> `#tab-experts` -> `#view-experts`), keeping it cleanly separate from `.herdr-master.toml`'s revisioned save bar in `#view-settings` (mirroring `#tab-persona` and `#tab-system`).

Capabilities:

- **List & Search**: live filter input (matches name, slug, description, tags, harness) + tag filter chips. Shows each Expert's name, slug, description, default `harness` / `model` / `effort` badges, tags, and updated timestamp.
- **Create / Edit**: form/drawer with `name`, `id` (auto-slugified on create, read-only on edit), `description`, `harness` (dropdown of all 8 catalog harnesses + "Default"), `model` (catalog model picker + custom model input), `effort` (`low|medium|high|max` + "Auto", enabled when `effort_flag || prompt_effort`), `tags` (comma-separated chips), and a monospace Markdown `instructions` editor.
- **Duplicate**: clones an existing Expert's fields and instructions into the Create form with a unique suggested slug (`<id>-copy`).
- **Delete**: confirms via `#confirm-dialog` before calling `DELETE /api/experts/<id>`.
- **Quick Launch**: button on every Expert item that opens `#spawn-dialog` pre-switched to `Expert` with that Expert pre-selected and its defaults pre-filled.
- **Export**:
  - Per-item **Export `.md`** action (`GET /api/experts/export?ids=<id>&format=md`).
  - Page-level **Export All (`.json`)** action (`GET /api/experts/export?format=json`).
- **Import (`.md` or `.json`)**:
  - File picker (`.md`, `.json`) or paste box + conflict mode selector (`skip` | `rename` | `overwrite`).
  - Step 1 (**Preview**): calls `POST /api/experts/import` with `dry_run: true` and renders the per-item action table (`create`, `overwrite`, `rename -> <new-id>`, `skip`, `error`).
  - Step 2 (**Confirm Import**): calls `POST /api/experts/import` with `dry_run: false`, refreshes the list, and reports summary counts.

---

## 7. Phased Implementation Plan

### Phase A — Store, REST CRUD + Export/Import, and CLI

1. Add `src/herdr_master/cockpit/experts.py`: schema validation, YAML frontmatter + Markdown parser/serializer, `default_experts_dir()`, `file_lock` + atomic `0700`/`0600` writes, CRUD, export (`json`/`md`), and import (`skip|rename|overwrite`, `dry_run`).
2. Wire connection-independent `/api/experts*` routes in `src/herdr_master/cockpit/server.py` (before `_resolve_target`).
3. Add `expert-list`, `expert-show`, and `expert-post` commands to `src/herdr_master/cli/cockpit.py` with HTTP (`AIHEAD_COCKPIT_URL` + `X-Cockpit-Token`) and local-store fallback.
4. Update `tests/test_specs.py` (if needed to recognize `kind: feature` specs) and add thorough unit/API/CLI tests.

### Phase B — 8-Harness Launch & Cockpit UI

1. Allow optional `model: str | None = None` in `build_core_argv()` (`core/catalog.py`) and `_build_core_launch_argv*()` (`herdr/core_delegation.py`), plus Expert prompt builder helper.
2. Implement `CockpitServices.launch_expert()` and connection-scoped `POST /api/experts/<id>/launch?conn=<id>&on=<machine>` (including remote `write_remote_core_query_file` for Hermes and safe `AIHEAD_COCKPIT_URL`/`TOKEN` env propagation).
3. Update Cockpit UI (`index.html`, `app.js`, `styles.css`):
   - `#spawn-dialog`: `Shell | Harness | Expert` with pre-filled editable overrides and `prompt_effort` effort enablement.
   - Dedicated Settings -> Experts page (`#tab-experts` / `#view-experts`) with list/search, create/edit/duplicate/delete, Quick Launch, Export single/all, and Import preview + conflict handling.
4. Add tests for all 8 harnesses (flag, positional_sep, local & remote query_file, optional model, prompt_effort), launch overrides, env token safety, and Cockpit UI JS behavior.

### Phase C — `expertcreator` Skill, Existing Skill Hooks & Packaging

1. Implement `skills/expertcreator/SKILL.md` conforming to [specs/skills/expertcreator.spec.md](skills/expertcreator.spec.md).
2. Add minimal Expert discovery/selection hooks to `skills/{aihead,orchestration,ergo,council}/SKILL.md`.
3. Register `"expertcreator"` in `CANONICAL_SKILLS` (`src/herdr_master/core/catalog.py`), `[tool.hatch.build.targets.wheel.force-include]` (`pyproject.toml`), and `_SKILL_FILES` (`desktop/sidecar/aihead-cockpit.spec`).
4. Verify `pytest tests/test_specs.py`, `aihead skills install`, and full regression suite.

---

## 8. Acceptance Criteria

### Phase A
- [ ] Experts persist as UTF-8 YAML-frontmatter + Markdown files under `<host_home>/.herdr-master/cockpit/experts/<slug>.md` (shared over `hc` for Docker and remote SSH/WSL connections, and locally via `ExpertStore` with `0700`/`0600` permissions, `file_lock`, atomic `os.replace`, symlink rejection, and non-destructive legacy migration from `~/.config/aihead-cockpit/experts/` or `%APPDATA%\aihead-cockpit\experts\`).
- [ ] `GET/POST /api/experts`, `GET/PUT/DELETE /api/experts/<id>`, `GET /api/experts/export`, and `POST /api/experts/import` resolve `?conn=<id>` (defaulting to the active connection), route to the connected `hc` host when remote/Docker, fall back to the local `ExpertStore` otherwise, and enforce Cockpit token/cookie auth.
- [ ] Export supports single `.md` and all/filtered `.json`; Import supports `.md` and `.json` with `dry_run=true` preview and `skip` / `rename` / `overwrite` conflict modes.
- [ ] `aihead cockpit expert-list`, `expert-show`, and `expert-post` use `AIHEAD_COCKPIT_URL` + `X-Cockpit-Token` header when configured and fall back to the local Cockpit experts dir otherwise; tokens never appear in `argv` or error logs.
- [ ] `core/persona.py` (`persona-human-architect`) behavior and storage remain completely untouched.

### Phase B
- [ ] `POST /api/experts/<id>/launch?conn=<id>&on=<machine>` launches on all 8 harnesses (`agy`, `pi`, `claude`, `opencode`, `hermes`, `codex`, `gemini`, `kilo`) with or without an explicit model, applying overrides (`harness`, `model`, `effort`, `cwd`, `name`, `task`) and never emitting `CORE_BYPASS_FLAGS`.
- [ ] Hermes remote SSH/WSL/peer launches write the prompt via `write_remote_core_query_file` on the target host.
- [ ] `prompt_effort=True` harnesses (`claude`, `opencode`, `kilo`) prepend the effort phrase on Expert launch and have the Effort selector enabled in `#spawn-dialog`.
- [ ] `#spawn-dialog` supports `Shell | Harness | Expert` with pre-filled editable `harness`/`model`/`effort`, folder, optional name, and optional task.
- [ ] Settings -> Experts page supports list/search, create/edit/duplicate/delete, Quick Launch, Export single (`.md`) / all (`.json`), and Import (`.md`/`.json`) with dry-run preview and conflict resolution.
- [ ] `AIHEAD_COCKPIT_URL` / `AIHEAD_COCKPIT_TOKEN` are never passed as `127.0.0.1` to remote SSH/WSL/peer hosts and never placed in `argv`.

### Phase C
- [ ] `skills/expertcreator/SKILL.md` satisfies all requirements and evidence anchors in `specs/skills/expertcreator.spec.md`, and `pytest tests/test_specs.py` passes.
- [ ] `skills/{aihead,orchestration,ergo,council}/SKILL.md` include minimal, fail-open `aihead cockpit expert-list --json` discovery hooks.
- [ ] `"expertcreator"` is bundled in `CANONICAL_SKILLS`, `pyproject.toml`, and `desktop/sidecar/aihead-cockpit.spec`, and installed by `aihead skills install`.
