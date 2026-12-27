# `/expertcreator` — user guide

Capture a successful task, review, debugging session, or repeatable workflow as a reusable **Cockpit Expert** saved to your shared Cockpit library.

- Skill source: [`skills/expertcreator/SKILL.md`](../../skills/expertcreator/SKILL.md)
- Specification: [`specs/skills/expertcreator.spec.md`](../../specs/skills/expertcreator.spec.md)
- Related: [Cockpit Experts guide](../experts.md)

---

## When to use it

| Use `/expertcreator` | Use something else |
| :--- | :--- |
| A session went great and you want to repeat the workflow later | Bulk import/export of existing Experts → **Settings → Experts** in Cockpit |
| You want to distill domain checks, pitfalls, and output format into a specialist | Running a one-off multi-file implementation pipeline → [`/ergo`](ergo.md) or [`/orchestration`](orchestration.md) |
| You want an Expert ready in Cockpit (**New → Expert**) and discoverable by `/aihead` | Changing the singleton human review gate → `persona-human-architect` (**Settings → Persona**) |

## Prerequisites

- `aihead` CLI installed (`aihead cockpit expert-list` / `expert-show` / `expert-post`).
- Installed skills via `aihead skills install` (or **Skills → Host harnesses & skill sync** in Cockpit).
- No Herdr session is strictly required: `/expertcreator` works in any supported harness. When `AIHEAD_COCKPIT_URL` and `AIHEAD_COCKPIT_TOKEN` are set, it saves over HTTP; otherwise it writes straight to `~/.herdr-master/cockpit/experts/<slug>.md`, which Docker, Windows Desktop, and Android PWA read automatically via `hc`.

## Invoke

Trigger it explicitly with the slash command or naturally at the end of a good run:

```text
/expertcreator
/expertcreator PostgreSQL Performance Reviewer
```

Natural triggers work too:
- *"This job was great, create an expert for it."*
- *"Save this workflow as an expert."*

Install or sync it like the other canonical skills:

```bash
aihead skills install     # installs /expertcreator alongside /aihead, /ergo, /council, /orchestration
aihead skills list        # confirm each harness shows Active
```

## How it works

1. **Reflect on the task** — reviews the session's completed steps, corrections, verification checks, and pitfalls avoided, distilling only the reusable procedure (never one-off branch names or ticket ephemera).
2. **Check existing Experts** — runs `aihead cockpit expert-list --json` (and `expert-show <id> --json` if a close match exists) to avoid duplicate slugs or accidental overwrites.
3. **Draft the Expert** — prepares:
   - `name`, URL-safe `id` slug (`^[a-z0-9][a-z0-9_-]{0,63}$`), single-line `description`, and lowercase `tags`
   - Portable, harness-agnostic Markdown `instructions` (`# Role`, `## Workflow`, `## Quality Bar & Constraints`, `## Output Expectations`)
   - Advisory launch defaults (`harness`, `model`, `effort`) with a brief rationale for each choice (leaving `effort` unset for `codex` and `gemini`)
4. **Confirm with you** — presents the full draft and waits for your explicit approval or edits. If the slug already exists, it warns you and asks whether to overwrite (`--overwrite`) or choose a new slug. It **never** saves silently.
5. **Save via CLI** — writes the confirmed Markdown to a temporary file, runs `aihead cockpit expert-post --instructions-file <tmp> ... --json`, cleans up the temp file, and reports the saved slug.

## Guardrails

- **No silent saves:** Never runs `expert-post` until you explicitly confirm the draft (and any `--overwrite`).
- **No secrets or repo ephemera:** Strips API keys, tokens, passwords, private endpoints, personal absolute paths, and one-off PR/ticket IDs; generalizes project specifics into discovery steps.
- **Harness-agnostic:** Keeps instructions portable across all 8 Herdr Core harnesses (`agy`, `pi`, `claude`, `opencode`, `codex`, `gemini`, `hermes`, `kilo`).
- **Token safety:** Never prints, echoes, or passes `AIHEAD_COCKPIT_TOKEN` in shell arguments or Expert content.
- **Independent of `persona-human-architect`:** Never edits `~/.herdr-master/persona/`.

## Troubleshooting

| Symptom | Cause | Fix |
| :--- | :--- | :--- |
| Expert saved locally doesn't show in Cockpit | Cockpit is connected to a different `hc` host or uses a custom `AIHEAD_COCKPIT_EXPERTS_DIR` | Check the active host in Cockpit's `hc` switcher; both host CLI and Cockpit default to `<host_home>/.herdr-master/cockpit/experts/` |
| `Expert '<slug>' already exists` | Slug collision without `--overwrite` | Re-run with a new `--id` or explicitly confirm overwriting with `--overwrite` |
| Validation error on `effort` with `codex`/`gemini` | Those harnesses do not accept an explicit effort flag | Leave `--effort` unset when proposing `codex` or `gemini` |
| `/expertcreator` not recognized by harness | Skills not installed or synced yet | Run `aihead skills install` or click **Install / Sync Skills to Host** in Cockpit |

## See also

- [Cockpit Experts guide](../experts.md) — shared host storage, UI, Export/Import, and CLI reference
- [`/ergo`](ergo.md) · [`/orchestration`](orchestration.md) — workflows that auto-discover saved Experts
