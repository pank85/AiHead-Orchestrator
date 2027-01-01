# Centralized Skills

**Tired of reinstalling skills and MCPs on every harness? Be harness-free.** AiHead Cockpit keeps **one central skill library** so you can switch harnesses and find all your skills and experts already there. Wire each harness once to Cockpit's `/mcp` endpoint (with REST and CLI fallbacks for tools without MCP), and stop manually copying third-party skills into every harness directory on every machine.

## Experts vs. Skills

| Concept | What it defines | Portability | Examples |
| :--- | :--- | :--- | :--- |
| **Skill** | **How** to do something (runbooks, procedures, domain knowledge, scripts) | Portable via MCP (`skills_list` / `skills_read`), REST, and CLI across connected harnesses | `ergo`, `council`, custom deployment runbook |
| **Expert** | **Who** you launch (reusable persona with default harness, model, and effort) | Launched via Cockpit (`New → Expert`), shared/exported as Markdown | "Backend Reviewer", "Fast Scout" |

**Best combo:** keep heavy runbooks, checklists, and reference files inside a **Skill** (using progressive disclosure in `references/`), and create a slim **Expert** that sets the preferred harness/model/effort and points to that skill.

## Canonical vs. Third-Party Skills

| Type | Examples | Storage | Editable / Deletable |
| :--- | :--- | :--- | :--- |
| **Canonical (built-in)** | `aihead`, `ergo`, `orchestration`, `council`, `expertcreator` | Bundled with `herdr_master` | Protected (read-only in third-party store; HTTP 403 `canonical_protected`) |
| **Third-Party** | Custom team playbooks, domain skills, community packs | `<state_dir>/skills/installed/<name>/` | Yes — import, update, tag, sync, or delete |

Legacy AiHead skill directory aliases (such as `herdr-master`) are also treated as AiHead-owned so uninstalling never removes unrelated user skills.

## Registry Layout

```text
<state_dir>/skills/
  registry.json          # Metadata, source info, commit/SHA-256 pins, tags
  .registry.lock         # Cross-process file lock for atomic updates
  installed/
    <skill-name>/
      SKILL.md           # Entry point (YAML frontmatter + instructions)
      references/        # Optional progressive-disclosure docs
      assets/            # Optional static assets
      templates/         # Optional templates
      scripts/           # Optional helper scripts
      backends/          # Optional backend overlays
      harnesses/         # Optional per-harness overlays
```

Only allowlisted subdirectories (`references`, `assets`, `templates`, `scripts`, `backends`, `harnesses`) are imported.

## Import Modes

Third-party skills can be imported in four ways:

1. **Inline** — paste or submit `SKILL.md` content directly in Cockpit or via the API/CLI.
2. **Local folder** — import from a local directory on the host.
3. **Git repository** — clone via `https://`, `http://`, `ssh://`, `git://`, or `git@` using a **hookless** clone (`60s` timeout). Records the pinned commit SHA.
4. **Archive (zip / tar)** — upload a `.zip` or `.tar*` archive. Extracted under strict safety bounds (5 MiB per file, 20 MiB total, 200 files max) with SHA-256 pinning.

See [Security](security.md) for the full list of validation and sandboxing rules.

## Progressive Disclosure

To keep agent context windows small, skills can split bulky material into `references/` (and related allowlisted subdirectories):

- Harnesses first discover lightweight metadata (`name`, `description`, `tags`) via `skills_list`.
- When a task needs a skill, the harness calls `skills_read` to fetch `SKILL.md` and only the specific reference files it needs.

## Sync & Push-to-Host

- **Cockpit → Harnesses (MCP)** — Connected harnesses automatically read the latest canonical and third-party skills directly from Cockpit's `/mcp` endpoint with zero manual copying.
- **Optional Push-to-Host** — From **Skills → Host harnesses & skill sync**, you can explicitly push skills into local harness directories (e.g., `~/.claude/skills`, `~/.pi/agent/skills`, `~/.agents/skills`, `~/.hermes/skills`, `~/.config/opencode/skills`, `~/.config/kilo/skills`, `~/.gemini/config/skills`, `~/.gemini/antigravity-cli/skills`) when a tool needs files on disk.

## MCP, REST & CLI Usage

### MCP Tools

When a harness is wired to Cockpit's MCP server (`AIHEAD_COCKPIT_MCP_URL` + `AIHEAD_COCKPIT_MCP_TOKEN`), it has access to:

- **`skills_list`** — list available canonical and third-party skills with descriptions and tags.
- **`skills_read`** — read a skill's `SKILL.md` or a safe relative file inside its allowlisted subdirectories.

Resources are also exposed under `cockpit://skills/<name>/SKILL.md` and `cockpit://experts/<name>`.

### REST & CLI Fallback

If a harness cannot use MCP, it can fall back to Cockpit's authenticated REST endpoints under `/api/skills/*` or the `aihead` CLI. See [CLI & Config Reference](cli-and-config.md) for command details.
