# Spec: AiHead squad proposal, skill/route selection, and single-agent delegation

Requested by the user 2026-11-26. Product behaviour, so it lands in the repository
(`skills/aihead/SKILL.md` + runtime), not in personal config.

## 1. Show the proposed composition before work starts

For every non-trivial job, AiHead presents the composition it intends to run as a
per-job **proposal** — not a silent decision:

- the chosen workflow (`ergo`, `orchestration`, or `council`),
- each role and its binding (harness:model:effort), with the source of each binding
  (`product_default` / `project` / `run_snapshot` / `override`),
- the worker shortlist and its mode,
- one line per deviation from the defaults, with the reason.

The proposal is reviewable: the user can accept it, or change any role/model/workflow.

## 2. Defaults are the pre-selection

**Default state = the configured defaults.** AiHead does not change models just because
it can. It changes a binding only when it can state a reason, and it always informs the
user what changed and why.

- Very easy, well-scoped task → `frugal` squad is a legitimate deviation, including a
  cheaper Architect — but the frugal capability floor still applies (§ frugal rules).
- No plan needed at all (trivial, mechanical) → no multi-role pipeline; delegate directly
  to a single model/harness without a workflow skill.
- Anything that needs a plan, review, or several files → `ergo`.

## 3. AiHead selects the workflow skill

| Situation | Route |
| :--- | :--- |
| Plan + implementation + review, multiple concerns | `ergo` |
| Cohesive work inside one harness's own subagents | `orchestration` |
| Only a plan is needed (no implementation to dispatch) | `council` |
| Trivial mechanical change in one file, no design | one model/harness, no skill |

`council` is a planning-only route here — it produces the plan; implementation then goes
through `ergo`/`orchestration` or is done directly.

## 4. Overrides are allowed, informed, and bounded

- AiHead **may** override configured or pinned role models (scout, architect, reviewer,
  workers) and may change them between runs.
- Every override is reported to the user with the reason; a pin is never changed silently.
- Overrides never bypass catalog/policy gating, the capability floors, or permission
  constraints: a cheaper binding still has to be rated, available, routable, and adequate.
- `frugal` means cheapest among sufficiently capable candidates, with the Architect held to
  its Tier 2 + non-low-effort floor.

## 5. Acceptance

- Skill text describes proposal → (accept / change) → run, defaults pre-selected, and the
  single-agent no-skill route.
- Runtime/CLI surfaces the proposal in a machine-readable form the orchestrator can relay.
- Tests cover: defaults chosen when the task is ordinary; deviation requires a reason;
  `council` chosen only for planning-only work; single-agent route for trivial work;
  overrides reported and gated.
