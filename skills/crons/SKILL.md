---
name: crons
description: "Create, list, enable, disable, run, and delete AiHead Cockpit crons (scheduled prompts or shell commands) and inspect the Cockpit task list. Trigger on /crons or when the user asks to schedule, automate, run something every hour/day/night, or set up a recurring job."
argument-hint: "[list | create | run | enable | disable | delete]"
---

# `/crons` — Schedule Recurring Jobs in the AiHead Cockpit

Use `/crons` when the user wants something to run *on a schedule* ("every morning at 9", "nightly at 2am", "every 15 minutes") or asks what is scheduled. Crons live **cockpit-side** (not inside any one chat session), so they keep running after this session ends.

> [!WARNING]
> **Crons run with full Cockpit authority.** A `command` cron executes an arbitrary shell line on the target host as the Cockpit user; a `prompt` cron spawns an AI session that can use every tool the Cockpit grants. Only create crons the user explicitly asked for, show the exact schedule/command before saving, and never create a cron that reads or exfiltrates secrets.

## Authentication

Sessions spawned by the Cockpit (`/api/workers/launch`, `/api/aihead/ensure`, experts, cron runs) receive the token in their environment. Use it for every call:

```bash
# Header-style (preferred). AIHEAD_COCKPIT_TOKEN is the same value.
CURL="curl -sS -H X-Cockpit-Token:$X-Cockpit-Token -H Content-Type:application/json"
BASE="$AIHEAD_COCKPIT_URL"   # e.g. http://127.0.0.1:7420
```

If neither variable is set, you are not running inside the Cockpit — ask the user to launch the session from the Cockpit instead of guessing a token.

## Commands

### List (and check volatile mode)
```bash
$CURL "$BASE/api/crons"
# -> {"crons":[{...cron...}], "volatile": false}
```
`volatile: true` means the Cockpit runs in non-persistent mode: stored crons were discarded at startup and will be discarded again when the app closes. Tell the user this before creating anything.

### Create
```bash
# Schedule an AI prompt (runs as a fresh AiHead worker session)
$CURL -X POST "$BASE/api/crons" -d '{
  "name": "Nightly dependency report",
  "schedule": "0 2 * * *",
  "kind": "prompt",
  "prompt": "Check the project for outdated dependencies and post a short report.",
  "enabled": true,
  "source": "ai",
  "harness": "pi", "model": null, "effort": "medium",
  "cwd": "/home/user/projects/app", "on": "local", "timeout_s": 1800
}'

# Schedule a shell command
$CURL -X POST "$BASE/api/crons" -d '{
  "name": "Hourly backup", "schedule": "0 * * * *", "kind": "command",
  "line": "./scripts/backup.sh", "cwd": "/srv/app", "on": "local"
}'
```
Returns `201` with the cron (including its generated `id`). Validation errors return `400` with the reason.

### Inspect · Enable · Disable · Edit · Delete
```bash
$CURL "$BASE/api/crons/$ID"                                   # GET one cron
$CURL -X PATCH "$BASE/api/crons/$ID" -d '{"enabled": false}'  # disable
$CURL -X PATCH "$BASE/api/crons/$ID" -d '{"enabled": true}'   # enable
$CURL -X PATCH "$BASE/api/crons/$ID" -d '{"schedule": "*/30 * * * *"}'
$CURL -X DELETE "$BASE/api/crons/$ID"                         # -> {"deleted": "$ID"}
```
PATCH is a partial update: send only the fields to change. Unknown fields are rejected.

### Run now
```bash
$CURL -X POST "$BASE/api/crons/$ID/run" -d '{}'
# -> {"ok": true, "session_address": "<hc terminal id>"}   (409 if the previous run is still live)
```
The session address can be opened in the Cockpit (Tasks tab → Open session) or messaged with `hc send <address> "..."`.

### Tasks (what ran, what is running)
```bash
$CURL "$BASE/api/tasks"
# -> {"tasks":[{ "id", "objective", "status", "session_address", "origin", "host", "created_ms", "updated_ms" }]}
```
`status` is `running | done | failed | cancelled`; `origin` is `ai | cron | user | expert`. Newest first. Finished tasks older than 7 days are pruned automatically. Use this to report the outcome of a cron you just ran or scheduled.

## Field reference

| Field | Type | Notes |
|---|---|---|
| `name` | string | Optional; defaults to the first 60 chars of the prompt/line. |
| `schedule` | string | 5-field cron: `min hour day-of-month month day-of-week`. Validated with croniter. |
| `kind` | `prompt` \| `command` | `prompt` spawns an AI session; `command` runs a shell line. |
| `prompt` | string | Required for `kind=prompt`. |
| `line` | string | Required for `kind=command`. |
| `enabled` | bool | Default `true`. Disabled crons are never fired. |
| `on` | string | Target host; default `local`. Any configured Core host name. |
| `cwd` | string | Working directory for the run. |
| `harness` | string | Prompt kind only: `pi`, `claude`, `codex`, … (defaults to `pi`). |
| `model` / `effort` | string | Prompt kind only; `null` uses harness defaults. |
| `timeout_s` | int | Default `1800`. |
| `source` | `ai` \| `user` | Who created it. Set `ai` when you create it on the user's behalf. |
| `id`, `created_ms`, `last_run_ms`, `last_status`, `run_count` | — | Read-only; managed by the Cockpit. |

## Scheduling semantics

- The Cockpit scans every 30 seconds and fires a cron when its schedule matches (no catch-up: a fire missed while the Cockpit was closed or busy is **skipped** and logged).
- Only one run per cron at a time (`max_concurrent = 1`); an overlapping fire is skipped.
- Prompt runs spawn as standalone worker sessions labelled `aihead.cron=<id>` (no parent session to report to; check `/api/tasks` for the outcome). Each run also creates a Task entry with `origin: cron`.

## Workflow

1. Confirm the schedule in plain language with the user ("daily at 02:00 local time — correct?") before creating.
2. Create with `source: "ai"`. Reply with the `id`, the exact schedule, and the command/prompt that will run.
3. To stop a cron, disable it (`PATCH enabled=false`) rather than deleting unless the user asks to delete.
