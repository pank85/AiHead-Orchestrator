# Proposal output contract

`aihead catalog proposal --from-json - --json` prints the composition AiHead intends to run,
before dispatch. `skills/aihead/SKILL.md` §2 makes it the required announcement surface.

Input is a `ProposalRequest` document:

```json
{"plan": { … RoutingPlan … },
 "planning_only": false,
 "trivial": false,
 "reasons": {"workflow": "…", "architect": "…"}}
```

Lexical lenience: a document without a `plan` key but with `workflow` is treated as a bare
`RoutingPlan` (`{"plan": doc}`), so an already-produced plan file can be reused unchanged.

## Output

```json
{
  "schema_version": 1,
  "workflow": "ergo",
  "workflow_source": "product_default",
  "mode": "herdr",
  "native_harness": null,
  "roles": [
    {"role": "scout", "harness": "opencode", "model": "opencode/beam-free",
     "effort": "medium", "source": "product_default"},
    {"role": "architect", "harness": "opencode", "model": "openai/gpt-6.1-sol",
     "effort": "high", "source": "override"},
    {"role": "reviewer", "harness": "opencode", "model": "openai/gpt-6.1-sol",
     "effort": "medium", "source": "project"}
  ],
  "workers": {
    "mode": "balanced",
    "source": "product_default",
    "allowed_coder_models": "…",
    "shortlist": [{"label": "…", "harness": "opencode", "model": "…",
                   "effort": null, "enabled": true}]
  },
  "deviations": [
    {"field": "architect", "default": "opencode:openai/gpt-6.1-sol:high",
     "chosen": "opencode:…:high", "source": "override",
     "reason": "cheap well-scoped refactor, Tier 2 meets the floor"}
  ],
  "gating": {"valid": true, "errors": [], "advisories": []}
}
```

## Fields

| Field | Meaning |
| :--- | :--- |
| `schema_version` | `1`. Bump on any breaking shape change. |
| `workflow` | `ergo`, `orchestration`, `council`, or `direct` (`herdr-master` passes through). Same literals as `RoutingPlan.workflow`, so skill text and runtime cannot drift. |
| `workflow_source` | `product_default` or whatever layer chose it. The product default is `ergo`. |
| `mode`, `native_harness` | `herdr` / `core`, and the host harness for a native (`orchestration`) run; `null` otherwise. |
| `roles[]` | One row per reported role: `role`, `harness`, `model`, `effort`, `source`. For the pipeline workflows (`ergo`, `orchestration`) these are the resolved squad's `scout`, `architect` and `reviewer` rows, sourced from the resolver. For `council`, `direct` and `herdr-master` they come straight from the plan with `source: "override"`: `coordinator`, `scout` and `council_member_N` for `council`; `direct_binding` — plus `direct_reviewer` when the plan names one — for `direct`; `coordinator` for `herdr-master`. An unresolved pipeline route (`gating.valid: false`) falls back to the plan's own role bindings, also `source: "override"`. |
| `roles[].source` | Source vocabulary, identical to `ResolvedSquad.to_dict()["sources"]`: `product_default`, `project`, `run_snapshot`, `override`. |
| `workers.mode` | `balanced`, `quality`, `fast`, or `frugal`. |
| `workers.source` | Pool-level only — the resolver tracks one source key for the whole worker pool, never per worker. |
| `workers.allowed_coder_models` | The coder allowlist the Architect may pick from, as resolved. |
| `workers.shortlist` | Worker rows verbatim: `label`, `harness`, `model`, `effort`, `enabled`. Empty for the `direct` route. |
| `deviations[]` | One row per difference from the configured defaults. |
| `gating.valid` | The single yes/no the orchestrator relays. |
| `gating.errors` | What the user is shown when a proposed change is not allowed. |
| `gating.advisories` | Non-blocking notes, e.g. an architect and reviewer from the same model family. |

## Deviations and reasons

`deviations[].field` is a pipeline role name (`scout`, `architect`, `reviewer`), `workers` for a
project- or run-snapshot-supplied worker pool, `workflow`, or `worker_mode`. `default` and `chosen`
are `harness:model:effort` slugs for role rows, a comma-separated list of them for `workers`, and
the plain literals for `workflow` / `worker_mode`. `source` uses the vocabulary above.

- Any `override`-sourced deviation — a non-default `workflow`, an overridden role binding or worker
  pool, a `worker_mode` other than `balanced` — **must** carry a caller-supplied `reason`.
- A **missing or empty reason is a validation error** — `valid: false` with an error naming the
  field — not a warning, and never a silently invented reason.
- `project` and `run_snapshot` deviations are auto-explained (`configured in <layer>`); those are
  the user's own configuration being reported back, not an AiHead decision.
- A `product_default` role is not a deviation.

## Gates the proposal re-uses, not re-implements

`ergo` and `orchestration` bindings are re-resolved through the real squad resolver, so
published/disabled-harness, allowlist, routability, native auto-qualification, the Tier 2 /
non-low-effort Architect floor and the frugal capability floor all apply exactly as at launch.
`council` is planning only: it requires `planning_only: true`, and its roles come from the plan
with `source: "override"`. `direct` requires `trivial: true` and reports the plan's own bindings,
all `source: "override"`: always `direct_binding`, and `direct_reviewer` too whenever the plan has
a review binding — every binding that gets gated is surfaced. It reports an empty worker shortlist
and still needs its `direct_binding` rated and routable at Tier ≥ 2 for `frugal`/`quality`. The CLI
exits 1 when `gating.valid` is false.

## Advisory — not enforced

The proposal **reports** gating; it does not gate. The launchers and
`aihead catalog validate-route` remain the enforcer; worker assignments also pass
`aihead catalog validate-worker` against the approved frozen run context, and a public squad
file, pin label, or `trusted_snapshot` field is not approval. A valid payload is not permission to skip
route preflight, and an invalid one does not by itself block a run the launcher accepts. Treat
`gating.valid` as AiHead's announcement to the user, not as an authorization token.

The proposal's role `source` and any `pinned` field are reporting labels, **not pin authority**:
the proposal resolves squad with `override_authority="stage2_output"`, so a Stage-2 plan cannot
turn its own output into a trusted pin. Only a CLI flag, an authorized run input, or project
configuration is a trusted pin source. Worker rows are the coder-scope-intersected shortlist; an
empty shortlist is reported as-is and blocks implementation unless an explicitly pinned eligible
worker exists.

The proposal never mutates configuration and never writes a run snapshot.
