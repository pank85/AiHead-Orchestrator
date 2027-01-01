# Cockpit Guide

A quick reference for day-to-day work in AiHead Cockpit (Web UI, Mobile PWA, or Windows Desktop App).

## Fleet

**Fleet** is the live overview of every running Herdr Core (`hc`) session across your local machine, WSL2, and remote SSH hosts.

- Parent (AiHead) and worker terminals are grouped so you can see who spawned what.
- Click a terminal to focus it, or open **Split View** to watch multiple sessions side by side.
- Use **Kill / Stop** when you need to abort a stuck session—these actions use the priority bypass lane in the [Effect Queue](architecture.md#durable-effect-queue-effect_queuepy) so they execute immediately.

## New Terminal Launcher

Click **+ New** to spawn a terminal or agent session:

- **Harness & Model** — pick a harness and model for the session.
- **Show all** — toggle between your configured TOML allowlist and all models available from the harness.
- **Refresh models** — re-query the harness directly to pick up newly added models.
- **Advanced `<details>`** — expand for less-common options like extra flags, environment settings, or launch overrides without cluttering the default form.

## Browse Folders (2-Pane Modal)

When choosing a working directory in the launcher, the **Browse Folders** modal uses a 2-pane layout:

- **Left rail** — quick jumps for **roots**, **favorites**, and **recent** project folders.
- **Right pane** — clickable **breadcrumbs** and a **live filter** box to narrow large directory trees immediately.

## Tasks / Jobs, Inline Diff & Checkpoints

The **Tasks / Jobs** view tracks active and completed work as a scannable card list:

- **Filter bar** — filter tasks by status or keyword.
- **Expandable details** — open any card to inspect logs, metadata, and actions.
- **Inline git diff** — review repository changes directly inside the task view (capped at 50 KiB per diff response for responsiveness).
- **Checkpoints & rollback** — optionally snapshot a repo before risky changes. Checkpoints are lightweight refs under `refs/aihead/checkpoints/` created via `git stash create`, so they never touch your active branch.

## Inbox & Notifications

When an agent pauses to ask a question or request approval (such as a plan or risky action), it appears in **Inbox** (and **Plans** for structured proposals).

- Enable **Browser / PWA notifications** in your browser or installed PWA to get alerted even when Cockpit is in the background.
- Responding in Inbox routes your answer straight back to the waiting terminal via `hc`.

## Crons

Schedule recurring prompts or maintenance checks directly from Cockpit. Crons run against your configured `hc` target and report results back through the normal terminal/task views.

## Experts

**Experts** are reusable Markdown specialist definitions that can be launched via **New → Expert**, exported/imported, or discovered automatically by AiHead. See [Cockpit Experts](experts.md) for the full guide and [Experts vs. Skills](centralized-skills.md#experts-vs-skills) for when to use a Skill versus an Expert.

## Vault

Use **Vault** to store environment secrets and credentials needed by your workflows (such as voice/STT keys) in one place rather than scattering them across shell profiles.
