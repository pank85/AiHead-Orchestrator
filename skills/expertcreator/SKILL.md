---
name: expertcreator
description: "Capture a completed task, review, or repeatable workflow as a reusable Cockpit Expert. Trigger on /expertcreator or when the user says 'this job was great, create an expert for it', 'save this as an expert', or asks to preserve a workflow as an Expert."
argument-hint: "[optional expert name or focus]"
---

# `/expertcreator` — Capture a Repeatable Workflow as a Cockpit Expert

Use `/expertcreator` (or activate naturally whenever the user says things like *"this job was great, create an expert for it"* or *"save this as an expert"*) to distill a successful task, review, debugging procedure, or specialist workflow into a reusable **Cockpit Expert** saved in the user's Cockpit library.

---

## Workflow

### 1. Reflect on the completed task
- Review the session's completed work, user corrections, key decisions, verification steps, and pitfalls avoided.
- Extract the repeatable procedure, domain expertise, quality bar, and output format that made the run succeed — not the one-off task content.
- If the user provided a focus argument (`${@:-$ARGUMENTS}`) or wants to capture a workflow not yet executed in this session, scope the reflection to that request and ask a brief clarifying question only if essential detail is missing.

### 2. Check the existing Cockpit Experts library
Before proposing a slug, inspect saved Experts so you do not duplicate an existing Expert or overwrite one accidentally:

```bash
aihead cockpit expert-list --json
```

- If a similar slug already exists, inspect it with `aihead cockpit expert-show <id> --json` to see whether updating it or creating a distinct slug makes more sense.
- If `expert-list` returns an empty list, proceed normally.

### 3. Draft the Expert specification
Draft every field cleanly before showing the proposal to the user:

- **`name`**: Clear, concise display name (max 120 chars, single line).
- **`id`**: URL-safe slug matching `^[a-z0-9][a-z0-9_-]{0,63}$` (derived from `name`, lowercase).
- **`description`**: Single-line summary of when to use this Expert (max 500 chars).
- **`tags`**: Optional concise lowercase tags matching `^[a-z0-9][a-z0-9_-]{0,31}$` (e.g. `database`, `review`, `security`).
- **`instructions`**: Clean, **reusable Markdown instructions** structured around:
  - `# Role` — clear specialist identity and scope.
  - `## Workflow` — ordered, repeatable steps and discovery checks.
  - `## Quality Bar & Constraints` — invariants, edge cases, and verification checks.
  - `## Output Expectations` — concise format of deliverables or reports.

**Mandatory authoring rules:**
- **Never include secrets, credentials, or repo-specific ephemera**: omit API keys, tokens, passwords, private endpoints, personal paths, one-off branch/PR/ticket IDs, and temporary workspace paths. Generalize repository-specific details into discovery steps (e.g. "inspect the project's test runner and config files first") or explicit placeholders.
- **Harness-agnostic instructions**: keep saved Markdown instructions portable across all 8 Herdr Core harnesses (`agy`, `pi`, `claude`, `opencode`, `codex`, `gemini`, `hermes`, `kilo`). Avoid single-harness CLI flags, vendor-only tool names, or host-specific slash-command internals unless explicitly requested by the user.

### 4. Propose default harness, model, and effort
Proactively propose advisory launch defaults suited to this Expert's workload and **briefly explain why** each choice fits:

- **`harness`**: One of the 8 valid catalog harnesses (`agy`, `pi`, `claude`, `opencode`, `codex`, `gemini`, `hermes`, `kilo`), or unset (`Default`) if any harness works equally well.
- **`model`**: A catalog-appropriate model ID for the proposed harness (check available models if relevant), or unset (`Default`) to use the harness's configured default model.
- **`effort`**: One of `low`, `medium`, `high`, or `max` (or unset/`Auto`). Note that `codex` and `gemini` do not accept an explicit effort flag — leave `effort` unset when proposing those harnesses.

Remind the user that saved defaults are advisory and remain editable at launch time.

### 5. Mandatory confirmation and overwrite check
Present the complete draft to the user in a readable block:
- `name`, `id`, `description`, `tags`
- Proposed `harness`, `model`, `effort` (with brief rationale)
- Full drafted Markdown `instructions`

Then:
- **Ask the user to confirm or adjust** any field (name, slug, description, tags, harness, model, effort, or instructions) before saving.
- **Collision guard**: If `id` already exists in `aihead cockpit expert-list --json`, clearly warn the user and **confirm before overwriting an existing expert slug** (ask whether to overwrite with `--overwrite` or pick a new slug).
- **Never save without explicit user confirmation.** Do not run `expert-post` until the user explicitly approves the draft (and any overwrite).

### 6. Save via `aihead cockpit expert-post`
Only after explicit user confirmation, write the confirmed Markdown instructions to a temporary file and persist the Expert with `aihead cockpit expert-post`:

```bash
TMP_MD="$(mktemp /tmp/expert-XXXXXX.md)"
cat <<'EOF' > "$TMP_MD"
<confirmed reusable Markdown instructions>
EOF

aihead cockpit expert-post \
  --name "<confirmed name>" \
  --id "<confirmed slug>" \
  --description "<confirmed description>" \
  [--harness "<harness>"] \
  [--model "<model>"] \
  [--effort "<low|medium|high|max>"] \
  [--tag "<tag>" ...] \
  --instructions-file "$TMP_MD" \
  [--overwrite] \
  --json

rm -f "$TMP_MD"
```

- Always prefer `--instructions-file` (alias `--body-file`) for multi-line Markdown instructions; `--instructions` (alias `--body`) is only for short single-line text.
- Pass `--overwrite` **only** when the user explicitly confirmed replacing an existing Expert slug.
- Clean up the temporary file immediately after `expert-post` completes.
- Confirm to the user that the Expert was saved (report `id`, `name`, and proposed defaults) and is now ready to launch from Cockpit (**New -> Expert**), edit in **Settings -> Experts**, or inspect via `aihead cockpit expert-show <id>`.

---

## Remote Cockpit & Token Safety

- `aihead cockpit expert-list`, `expert-show`, and `expert-post` automatically target the Cockpit host's single library over HTTP whenever `AIHEAD_COCKPIT_URL` and `AIHEAD_COCKPIT_TOKEN` are present in the environment (including remote SSH/WSL/peer terminals), and fall back to the local Cockpit experts directory (`~/.config/aihead-cockpit/experts/` on Unix, `%APPDATA%\aihead-cockpit\experts\` on Windows) otherwise.
- **Never** print, echo, log, pass on the command line, or embed `AIHEAD_COCKPIT_TOKEN` (or any other credential) in responses, shell arguments, or Expert instructions.

---

## Non-Goals

- Do not edit, manage, or replace `persona-human-architect` (`~/.herdr-master/persona/`). Experts are a separate user-owned library.
- Do not spawn terminals, implement repository changes, or perform bulk import/export (handled by Cockpit Settings -> Experts UI and REST API).
