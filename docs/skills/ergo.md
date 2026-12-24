# `/ergo` — user guide

> **Breaking change — Core-only backend:** The legacy non-Core Herdr TUI backend (`--backend herdr`, `--backend legacy`, `herdr workspace`/`tab`/`pane` launches) has been removed. Ergo runs via **Herdr Core (`hc`)** or explicit `--native` host subagents.

Phased pipeline for **one major job**, run inside Herdr Core as cross-harness agent terminals (or via `--native` host subagents):
Scout → Architect → parallel specialist Coders → blind Reviewer → single squash commit.

- Skill source: [`skills/ergo/SKILL.md`](../../skills/ergo/SKILL.md)
- Related: [`/herdr-master`](herdr-master.md) · [`/orchestration`](orchestration.md)

---

## When to use it

| Use `/ergo` | Use something else |
| :--- | :--- |
| One large feature or migration, multiple files | Several parallel jobs → [`/herdr-master`](herdr-master.md) |
| You want a different model per role (cross-harness) | No Herdr installed → [`/orchestration`](orchestration.md) |
| You want a plan you approve before code is written | A one-line fix → plain agent prompt |

## Prerequisites

| Dependency | Default mode (Herdr cross-harness) | `--native` mode |
| :--- | :--- | :--- |
| `aihead` CLI | **required** (squad resolution) | **required** (squad resolution) |
| Herdr | **required** — roles launch as Herdr agent tabs | not used |
| git repo with clean tree | required | required |

Without `aihead` the skill stops with an installation error; it never falls back to a hardcoded
model table. If you do not want Herdr **or** `aihead`, use [`/orchestration`](orchestration.md).

The run happens in a `git worktree` on branch `ergo/<run-id>`.

## Invoke

```
/ergo Implement Redis rate limiting middleware
/ergo --models "scout:<binding> architect:<binding> reviewer:<binding>" "Add WebSocket notifications"
/ergo --native "Refactor the invoice calculator"
```

CLI equivalent:

```bash
aihead ergo "Implement Redis rate limiting middleware"
aihead ergo "Add WebSocket notifications" \
  --scout agy:gemini-3.8-flash-medium:medium \
  --architect pi:openai-codex/gpt-6.1-sol:max \
  --workers agy:gemini-3.8-flash,pi:xai/grok-4.7 \
  --reviewer pi:xai/grok-4.7:high
```

Useful flags: `--models` (compact `role:binding` list), `--scout` / `--architect` / `--workers`
(`--coders` alias) / `--reviewer` (individual flags win over `--models`), `--run-squad <path>`
(pinned snapshot), `--label`, `--session`, `--attach/--no-attach`.

## Execution modes

- **Default — Herdr Core cross-harness (`--backend core`).** Read `skills/ergo/backends/core.md` or run
  `aihead core ergo instructions`. For a Core launch with inline role pins, use
  `aihead --backend core ergo "<intent>" --architect <harness:model[:effort]>`
  (optionally `--worker-mode balanced`; the root `--ergo` form does not accept role pins).
  Use Core-only commands; `aihead core ergo preflight` requires `--project` and `--squad` and fails closed when required Core controls are incomplete.
  The legacy non-Core Herdr TUI workspace backend has been removed and must not be used as a fallback.
- **`--native` — host subagents.** Roles run through the parent harness's own subagent tool
  (`invoke_subagent` in agy, `subagent` in pi/opencode, `Agent` in claude). Because the product
  squad mixes agy and Pi, `--native` requires compatible role overrides or a run snapshot; an
  incompatible inherited binding is rejected rather than rewritten.

If you want the pipeline with no Herdr at all and no overrides to manage, use
[`/orchestration`](orchestration.md) instead.

## Manifest-driven model selection

Model composition is not a fixed table — it is resolved per run from the models that are actually
available and rated, then frozen, approved, and enforced.

1. **Roles.** For every role not explicitly pinned, AiHead resolves Scout, Architect, and Reviewer
   from `[models.available]` + `[models.ratings]` under the active routing profile, in the order
   architect → reviewer → scout. The Reviewer prefers a different model family from the Architect.
2. **Worker shortlist.** The run's worker pool is a bounded shortlist of **at most 3 rated models**,
   bucketed and labelled `fast-worker-N`, `all-rounder-worker-N`, `frontier-worker-N`.
   The Architect picks one shortlisted model plus an effort per task — the coordinator never does.
3. **Pins win.** Anything from `--models`/`--scout`/`--architect`/`--workers`/`--reviewer`,
   `--run-squad`, or `.herdr-master.toml` (including a pinned worker list) is kept verbatim;
   dynamic selection only touches `product_default` roles. `aihead catalog squad --json` reports the
   source per role (`override`, `run_snapshot`, `project`, `dynamic`, or `product_default`).
4. **Conflicts are loud.** See the mode table below and the troubleshooting rows.

Shortlist composition (Tier 1 = fast/cheap, Tier 2 = all-rounder, Tier 3 = frontier):

| `worker_mode` | fast | all-rounder | frontier | order |
| :--- | :--- | :--- | :--- | :--- |
| `frugal` | 2 | 1 | **0** | T1 → T2 |
| `balanced` | 1 | 1 | 1 | T2 → T1 → T3 |
| `quality` | 1 | 1 | 1 | T3 → T2 → T1 |
| `fast` | 1 | 1 | 1 | T1 → T2 → T3 |

- Missing quota is backfilled from the other eligible tiers in that order, capped at 3, never with a
  frontier model in `frugal`.
- `frugal` excludes the frontier tier even for very hard tasks; a pinned Tier 3 role in `frugal`
  fails with a routing error, and a `frugal` run whose rated models are all Tier 3 fails squad
  resolution with a `CatalogError` (non-zero exit) instead of returning an empty pool plus an
  advisory or quietly dispatching a frontier model.
- Dynamic selection skips disabled, unroutable, and unrated entries silently, with no advisory or
  report — they never become a candidate.
- Unrated models are used only when the run has no rated candidate at all (cap 3).

## The controlled dispatch gate

Every Coder launch goes through the controlled helper, not a direct agent start:

| Step | Command | What it binds |
| :--- | :--- | :--- |
| 1. Snapshot | `aihead worker snapshot --worktree "$WORKTREE" --output "$RUN_DIR/policy_snapshot.json"` | effective available models, harnesses, ratings |
| 2. Run policy | `aihead worker run-policy create … --output "$RUN_DIR/run_policy.json"` | run id, worktree, mode, resolved worker pool, override provenance |
| 3. Manifest | Architect writes `RUN_DIR/worker_manifest.json` | `snapshot_digest`, `run_policy_path`/`run_policy_digest`, `worker_mode`, tasks with model/effort and strict difficulty facts |
| 4. Validate | `aihead worker manifest validate --manifest …` | recomputed digests + task eligibility (preflight, **not** approval) |
| 5. Approval | `aihead worker approval create … --manifest-digest … --snapshot-digest … --confirm-approved` | the exact manifest and snapshot digests the approver saw |
| 6. Dispatch | `aihead worker dispatch --manifest … --task-id … --approval …` | re-derives the policy snapshot and compares all digests |

The digests are SHA-256 over canonical JSON, so they are real drift detectors: change the available
models, the ratings, the run policy, or the manifest after approval and dispatch refuses with
`approval_mismatch` (`run_policy_unbound` for a policy mismatch) — no Coder starts. Re-approve; never
bypass or switch modes.

## Binding resolution order

Highest priority first — earlier sources win:

1. Inline flags (`--models`, `--scout`, `--architect`, `--workers`, `--reviewer`)
2. Run snapshot (`--run-squad <path>`)
3. Project config (`.herdr-master.toml` in the repo root)
4. Product default squad — only here does per-run selection apply: AiHead adapts unpinned roles and
   builds the bounded worker shortlist (above) instead of using the static defaults verbatim.

Query the authority rather than trusting tables in docs:

```bash
aihead catalog squad --json
aihead catalog agent --mode herdr --binding agy:gemini-3.8-flash-medium:medium --role scout --json
```

Base product defaults (used only as the starting point for unpinned roles):

| Role | Binding |
| :--- | :--- |
| Scout | `agy:gemini-3.8-flash-medium` (effort `medium`) |
| Architect | `pi:openai-codex/gpt-6.1-sol:max` |
| Reviewer | `pi:xai/grok-4.7:high` |
| Workers | bounded ≤3-model shortlist resolved per run, effort chosen per task |

## The pipeline

1. **Isolation** — clean tree required, `git worktree add` on `ergo/<run-id>`, `RUN_DIR` created,
   squad resolved and frozen to `RUN_DIR/squad.toml`.
2. **Scout** (read-only) — answers 3–5 targeted questions with `file:line` evidence into
   `RUN_DIR/context.md`.
3. **Architect** (read-only) — writes `RUN_DIR/plan.md`: per task, disjoint files, dependency,
   mandatory Expert Persona, and a coder model picked from the run's `ALLOWED CODER MODELS`
   shortlist plus a per-task effort.
4. **Plan validation** — the orchestrator rejects any task missing a persona/model, naming a model
   outside the shortlist, or overlapping another task's files.
5. **Approval gate** — you see the plan and **must approve**; no Coder starts before that. The
   approved composition is then frozen by digest through the controlled dispatch gate above.
6. **Parallel Coders** — one specialist per task, confined to its files, each writing
   `RUN_DIR/coder_<N>_summary.md`.
7. **Blind Reviewer** — a fresh agent reviews the combined diff against the plan and returns
   `APPROVED` or `NEEDS FIXES` in `RUN_DIR/review.md`, with `fixes_<N>.md` per coder. Fix loop is
   scoped and capped (3–5 cycles).
8. **Land** — one commit on `ergo/<run-id>`, sync the target branch (`develop` > `main` >
   `master`) into it, then `git merge --squash` in the canonical checkout. Cleanup follows, and
   `carryover.md` records the outcome.

Everything the run produces is under `RUN_DIR` — inspect those files if a stage looks wrong.

## Guardrails

- Never skips Scout, the approval gate, or the Reviewer.
- Never codes in the orchestrator; coders never spawn subagents.
- Never invents a model: every role gets a binding resolved by AiHead from the rated catalog (or
  your explicit pin), and every task names a model from that run's bounded shortlist.
- `frugal` never dispatches a frontier-tier worker, and a Tier 3 pin that conflicts with it fails
  loudly instead of being silently downgraded.
- Never `git reset --hard`; conflicts are resolved by a Coder and re-checked by the Reviewer.
- Never pushes and never opens a PR unless asked.

## Troubleshooting

| Symptom | Cause | Fix |
| :--- | :--- | :--- |
| "actionable installation prerequisite error" | `aihead` not found | Install/activate the package, then re-run |
| Binding rejected in `--native` | Product squad mixes harnesses | Pass compatible `--scout/--architect/--reviewer/--workers` or use Core cross-harness mode |
| Plan sent back | Missing persona, overlap, or a model outside the shortlist | Let the Architect fix it — do not hand-edit `plan.md` |
| "Pinned … is Tier 3, which conflicts with frugal mode" | An explicit role pin outranks `frugal`'s frontier exclusion | Pin a Tier 1/Tier 2 binding, or switch `worker_mode` |
| "Frugal mode excludes Tier 3 models and no Tier 1 or Tier 2 coder model is rated." (`CatalogError`, non-zero exit) | The rated catalog only has frontier models, so `aihead catalog squad` fails instead of returning a pool | Rate or enable a Tier 1/Tier 2 model, or use `balanced`/`quality` |
| Dispatch rejects with `approval_mismatch` / `run_policy_unbound` | Available models, ratings, run policy, or manifest changed after approval | Re-validate, then re-approve with the fresh digests — never bypass |
| Fix loop caps out | Critical findings unresolved | Worktree and branch are preserved; inspect `review.md` |
| Dirty tree refusal | Uncommitted changes | Commit or stash, then re-run |

## See also

- [`/orchestration`](orchestration.md) — same pipeline on host subagents only
- [`/herdr-master`](herdr-master.md) — many jobs, one worktree each
- [Orchestration pipeline spec](../../ai_docs/03_ORCHESTRATION_AND_ERGO_PIPELINE.md)
