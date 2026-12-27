# Cockpit Experts

**Experts** are reusable Markdown specialist profiles stored on your Herdr Core (`hc`) host. Each Expert bundles a role, workflow checklist, quality bar, and optional advisory launch defaults (`harness`, `model`, `effort`) so you can spin up a repeatable specialist session in one click—or let delegating skills discover and reuse it automatically.

- Capture Experts from completed work: [`/expertcreator` guide](skills/expertcreator.md)
- Web Cockpit setup: [Web Cockpit & Docker guide](web-cockpit.md)
- Technical specification: [`specs/experts.spec.md`](../specs/experts.spec.md)

---

## What Experts are (and are not)

- **Reusable specialists:** Plain UTF-8 Markdown files with YAML frontmatter (`name`, `id`, `description`, `tags`, optional `harness`/`model`/`effort`, and Markdown `instructions`).
- **Advisory defaults:** Saved `harness`, `model`, and `effort` pre-fill the launcher but remain editable on every launch.
- **Portable across all 8 harnesses:** Launch any Expert on `agy`, `pi`, `claude`, `opencode`, `codex`, `gemini`, `hermes`, or `kilo`—with or without an explicit model.
- **Separate from `persona-human-architect`:** Experts have their own storage, UI, API, and CLI; they never modify `~/.herdr-master/persona/` or `.herdr-master.toml`.
- **No secrets or permission bypasses:** Never store API keys, tokens, or credentials in Experts; Expert launches always keep `skip_permissions=False`.

---

## Automatic sharing across Docker, Windows, Android PWA & host CLI

Every Cockpit client connected to the same `hc` host shares **one single Experts library**:

```text
<host_home>/.herdr-master/cockpit/experts/<slug>.md
```

This matches the shared drop-box root used by Cockpit **Inbox** and **Plans** (`~/.herdr-master/cockpit/`):

| Client / environment | How it reads and writes Experts |
| :--- | :--- |
| **Docker Web Cockpit** (and **Android PWA** connected to it) | Reads/writes `<host_home>/.herdr-master/cockpit/experts/<slug>.md` directly on the connected `hc` host over `hc` (`file_read` / `file_write` / `machine_exec`). No extra volume mount required. |
| **Windows Desktop App** connected via **SSH** or **WSL2** | Reads/writes `<host_home>/.herdr-master/cockpit/experts/<slug>.md` on the selected remote/WSL `hc` host. Switching connections in the `hc` switcher automatically reloads that host's Experts. |
| **Local native Cockpit** (Linux, macOS, Windows) | Reads/writes `~/.herdr-master/cockpit/experts/<slug>.md` (`%USERPROFILE%\.herdr-master\cockpit\experts\` on Windows) with atomic writes and file locking. |
| **Host CLI (`aihead cockpit expert-*`)** | Uses the Cockpit HTTP API when `AIHEAD_COCKPIT_URL` and `AIHEAD_COCKPIT_TOKEN` are set, or reads/writes `~/.herdr-master/cockpit/experts/<slug>.md` directly when unset—so a harness on the host running `aihead cockpit expert-post` immediately appears in Docker, Windows Desktop, and Android PWA. |

> **Legacy migration:** If you previously saved Experts under `~/.config/aihead-cockpit/experts/` (Unix) or `%APPDATA%\aihead-cockpit\experts\` (Windows) and `~/.herdr-master/cockpit/experts/` is empty, Cockpit copies them non-destructively on first access while leaving the old files intact.

---

## Launching an Expert (`+` New → Expert)

1. Click **`+` (New terminal)** in the Fleet sidebar and set **Type** to **Expert**.
2. Pick an Expert from the dropdown (its description and saved defaults preview right below).
3. Choose the **Working folder** (or pick from favorites/recents/Browse) and an optional **Session name** (auto-suggested as `<expert-id>-<folder>`).
4. Keep or override the pre-filled **Harness**, **Model**, and **Effort** fields:
   - Leave **Model** on default to use the harness's configured default model.
   - **Effort** is enabled for both flag-based (`agy`, `pi`, `hermes`) and prompt-effort (`claude`, `opencode`, `kilo`) harnesses, and disabled for harnesses without effort support (`codex`, `gemini`).
5. Optionally enter an upfront **Task** (if left blank, the Expert confirms its instructions and asks what you want to work on).
6. Click **Launch**. Cockpit opens the live terminal labeled with `aihead.role=expert` and `aihead.expert=<id>`.

You can also click **Launch** on any card in **Settings → Experts** to open the dialog pre-selected to that Expert.

---

## Managing Experts (`Settings → Experts`)

Open the gear menu (**⚙**) in the Fleet footer and select **Experts** (or navigate directly to `#/experts`):

- **Search & filter:** Filter live by name, slug, description, harness, or tag chips.
- **Create / Edit:** Author or update an Expert's metadata, advisory `harness` / `model` / `effort` defaults, tags, and Markdown instructions. Slugs are auto-generated on creation (`^[a-z0-9][a-z0-9_-]{0,63}$`) and immutable afterward.
- **Duplicate:** Clone an existing Expert into a new draft with a suggested `<id>-copy` slug.
- **Delete:** Remove `<slug>.md` after confirmation.
- **Quick Launch:** Jump straight into **New → Expert** with that Expert selected.

---

## Export & Import (`.md` and `.json`)

Experts are easy to back up, version-control, or share with teammates:

- **Export single (`.md`):** Click **Export .md** on any Expert card (`GET /api/experts/export?ids=<slug>&format=md`) to download a standalone YAML-frontmatter + Markdown file (`<slug>.md`).
- **Export all (`.json`):** Click **Export All (.json)** (`GET /api/experts/export?format=json`) to download a `schema_version: 1` JSON bundle (`aihead-experts.json`).
- **Import (`.md` or `.json`):** Click **Import**, pick a `.md` / `.json` file or paste content, and choose a conflict strategy:
  - **`skip`** *(default)* — keep existing Experts untouched.
  - **`rename`** — import colliding slugs as `<slug>-2`, `<slug>-3`, etc.
  - **`overwrite`** — replace existing content while preserving the original `created_at`.
- Click **Preview Import** first (`dry_run: true`) to review every planned action (`create`, `overwrite`, `rename`, `skip`, `error`) before clicking **Confirm Import**.

---

## CLI Reference (`aihead cockpit expert-*`)

Agents and scripts can inspect and save Experts from any terminal:

```bash
# List saved Experts (compact table or JSON)
aihead cockpit expert-list
aihead cockpit expert-list --json
aihead cockpit expert-list --tag database --search postgres

# Show a single Expert including full Markdown instructions
aihead cockpit expert-show postgres-perf-reviewer
aihead cockpit expert-show postgres-perf-reviewer --json

# Create (or update with --overwrite) an Expert
aihead cockpit expert-post \
  --name "PostgreSQL Performance Reviewer" \
  --id postgres-perf-reviewer \
  --description "Audits SQL queries, indexes, and EXPLAIN plans." \
  --harness claude \
  --model claude-sonnet-4-6 \
  --effort high \
  --tag database --tag performance \
  --instructions-file ./reviewer.md \
  --json
```

Useful flags:
- `--body` / `--body-file` are aliases for `--instructions` / `--instructions-file`.
- `--overwrite` updates an existing slug instead of failing with a conflict error.
- `--experts-dir <path>` (or `AIHEAD_COCKPIT_EXPERTS_DIR`) overrides the local folder directly.

### Transport & token safety

- When `AIHEAD_COCKPIT_URL` and `AIHEAD_COCKPIT_TOKEN` are present in the environment (and `--experts-dir` is not given), the CLI calls the Cockpit REST API using the `X-Cockpit-Token` HTTP header (never in URLs, CLI arguments, or error output).
- When those environment variables are unset, the CLI reads and writes `~/.herdr-master/cockpit/experts/` directly—the exact same host folder read by Docker and Windows Cockpit via `hc`.

---

## Automatic discovery by harnesses and orchestration skills

All four orchestration skills include a lightweight, **fail-open** discovery hook:

- **`/aihead`** checks `aihead cockpit expert-list --json` during triage before delegating specialized tasks, pulling in a matching Expert's instructions via `expert-show <id> --json`.
- **`/ergo`** checks saved Experts when drafting specialist Coder personas, reusing matching instructions while keeping disjoint file ownership and manifest-driven models.
- **`/orchestration`** optionally embeds a matching Expert's instructions into native specialist Coder subagent prompts.
- **`/council`** optionally grounds a Council Member's review perspective with a matching Expert's checklist.
- **`/expertcreator`** lets you turn any successful session into a new Expert with one prompt—see [`docs/skills/expertcreator.md`](skills/expertcreator.md).

If no Experts exist or the CLI is unavailable in an environment, every skill proceeds normally without blocking.
