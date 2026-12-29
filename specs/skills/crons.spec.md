---
id: skill.crons
kind: skill
targets:
  - skills/crons/SKILL.md
---

# Crons (`/crons`) specification

## Purpose

`/crons` lets a session schedule recurring work **cockpit-side**: a five-field
cron schedule that either spawns a fresh AiHead worker session (`prompt`) or
runs a shell line (`command`) on a target Core host. Crons outlive the chat
session that created them; every run is tracked in the Cockpit task list.

## Roles

| Role | Kind | Main output |
| --- | --- | --- |
| Session (this chat) | caller | `POST/PATCH/DELETE /api/crons` via the Cockpit API |
| Cockpit scheduler | cockpit | fires due crons, one run per cron at a time |
| Cron run | standalone worker or shell | task entry with `origin: cron` |

## Requirements

### CRONS-1 Cockpit-side, survives the session

Crons are stored and fired by the Cockpit, not by any one chat session, so they
keep running after the creating session ends.

evidence: "Crons live **cockpit-side** (not inside any one chat session), so they keep running after this session ends."

### CRONS-2 Authenticate with the Cockpit token

Every call uses the token the Cockpit injected into the session environment.
If it is absent, the session must ask the user to launch from the Cockpit
rather than guess a token.

evidence: "AIHEAD_COCKPIT_TOKEN is the same value."
evidence: "ask the user to launch the session from the Cockpit instead of guessing a token."

### CRONS-3 Full-authority warning before creating

A `command` cron runs an arbitrary shell line and a `prompt` cron gets every
tool the Cockpit grants; the skill must surface this and only create crons the
user explicitly asked for, showing the exact schedule and command first.

evidence: "**Crons run with full Cockpit authority.**"
evidence: "Only create crons the user explicitly asked for, show the exact schedule/command before saving, and never create a cron that reads or exfiltrates secrets."

### CRONS-4 Two kinds: prompt or command

A cron is either `kind: prompt` (a fresh AiHead worker session) or
`kind: command` (a shell line), each with its own required field.

evidence: "`prompt` spawns an AI session; `command` runs a shell line."
evidence: "Required for `kind=prompt`."
evidence: "Required for `kind=command`."

### CRONS-5 Five-field schedule

The schedule is a standard five-field cron expression validated with
croniter; the Cockpit returns `400` with the reason on validation errors.

evidence: "5-field cron: `min hour day-of-month month day-of-week`. Validated with croniter."
evidence: "Validation errors return `400` with the reason."

### CRONS-6 Create defaults and prompt-only fields

Document the fields the API accepts: `name`, `enabled` (default true), `on`
(target host, default local), `cwd`, and for prompt crons `harness`,
`model`/`effort`, plus `timeout_s` (default 1800).

evidence: "Prompt kind only: `pi`, `claude`, `codex`, … (defaults to `pi`)."
evidence: "Prompt kind only; `null` uses harness defaults."
evidence: "Target host; default `local`. Any configured Core host name."
evidence: "Default `1800`."

### CRONS-7 Partial PATCH, no unknown fields

Editing is a partial update: send only the fields to change; unknown fields
are rejected and `id` is read-only.

evidence: "PATCH is a partial update: send only the fields to change. Unknown fields are rejected."
evidence: "Read-only; managed by the Cockpit."

### CRONS-8 Run now returns the session address

Running a cron immediately returns the spawned session address, which can be
opened in the Cockpit or messaged with `hc send`; a still-live previous run
yields `409`.

evidence: "(409 if the previous run is still live)"
evidence: "The session address can be opened in the Cockpit (Tasks tab → Open session) or messaged with `hc send <address>"

### CRONS-9 No catch-up, one run per cron

The Cockpit scans every 30 seconds, skips a fire missed while it was closed
or busy, and never overlaps runs of the same cron.

evidence: "The Cockpit scans every 30 seconds and fires a cron when its schedule matches (no catch-up: a fire missed while the Cockpit was closed or busy is **skipped** and logged)."
evidence: "Only one run per cron at a time (`max_concurrent = 1`); an overlapping fire is skipped."

### CRONS-10 Standalone prompt runs, tracked as cron tasks

Prompt runs are standalone worker sessions labelled `aihead.cron=<id>` with no
parent session to report to; each run creates a Task entry with `origin: cron`
and the outcome is read from `/api/tasks`.

evidence: "Prompt runs spawn as standalone worker sessions labelled `aihead.cron=<id>` (no parent session to report to; check `/api/tasks` for the outcome). Each run also creates a Task entry with `origin: cron`."

### CRONS-11 Task list semantics

`/api/tasks` lists tasks newest-first with `status` in
`running | done | failed | cancelled` and `origin` in `ai | cron | user | expert`;
finished tasks older than 7 days are pruned.

evidence: "`status` is `running | done | failed | cancelled`; `origin` is `ai | cron | user | expert`. Newest first. Finished tasks older than 7 days are pruned automatically."

### CRONS-12 Volatile mode is disclosed

When the Cockpit reports `volatile: true`, stored crons were discarded at
startup and will be again on close; the user must be told before creating one.

evidence: "`volatile: true` means the Cockpit runs in non-persistent mode: stored crons were discarded at startup and will be discarded again when the app closes. Tell the user this before creating anything."

### CRONS-13 Confirm, create as `ai`, prefer disable over delete

Confirm the schedule in plain language first, create with `source: "ai"` and
reply with the id, exact schedule and command/prompt; to stop a cron, disable
it unless the user asks to delete.

evidence: "Create with `source: "ai"`. Reply with the `id`, the exact schedule, and the command/prompt that will run."
evidence: "To stop a cron, disable it (`PATCH enabled=false`) rather than deleting unless the user asks to delete."

## Non-goals

- The skill does not run crons inside the chat session or catch up missed fires.
- It does not create crons on the user's behalf without an explicit request.
