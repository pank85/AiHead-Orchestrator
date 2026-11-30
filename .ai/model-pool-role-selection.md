# Dynamic model-pool role selection (`select_dynamic_roles`)

Notes from the review-fix pass on `src/herdr_master/pipeline/squad.py`.

## Candidate sources

- `[models.available]` (or the native host allowlist) when configured.
- **Rated fallback**: when no allowlist is configured, candidates come straight from
  `[models.ratings]` (`supported_harnesses(mode="herdr")`, or just the native host).
  This mirrors `build_dynamic_coder_pool`'s `rated_fallback`.

## Role selection order (architect → reviewer → scout)

For each product-default role:

1. Preferred tiers from `MODE_ROLE_TIER_GUIDANCE`, avoiding models already used by another role.
2. **Tier fallback**: the mode's remaining `MODE_TIER_PREFERENCE` tiers, filtered through
   `worker_tier_allowed(..., very_hard=True, worker_mode=...)` so `frugal` never widens to Tier 3.
3. **Reuse fallback**: same tier order, ignoring models already used.
4. Otherwise the product default stays, except in `frugal`: the Architect requires a rated,
   available Tier 2 candidate with non-low supported effort (or fixed effort), and an
   ineligible default raises a `CatalogError`. A retained Tier 3 default also raises.

### Frugal Architect: registry capability evidence before cost

Price alone used to seat the Architect: a Tier 2 candidate rated coding/agentic 40 and
`cost_efficiency` 100 outranked one rated 90/90 with `cost_efficiency` 50 (73 versus 50.5 on
`worker_mode_rank_score`). Now, for the **product-default frugal Architect only**:

1. Candidates are route-validated and effort-checked first (`_role_slug`); low-only effort is
   rejected, fixed effort (`None`) is accepted.
2. Of those, only candidates where `derive_recommended_roles(rating)` includes `architect`
   (registry criterion: `intelligence >= 85` and `coding >= 80`) stay in the running.
   Evidence is derived from current ratings, never from stored `recommended_roles`, which can
   be stale.
3. Inside that evidence class the existing order applies unchanged — unused model first, then
   preferred tier, then the mode's cost-weighted score. So cost decides *among* capable
   candidates, not against them.
4. No eligible candidate at all → the existing "Tier 2 with non-low effort" error. Eligible
   candidates but none Architect-capable → `_FRUGAL_ARCHITECT_EVIDENCE_ERROR`, which asks for a
   suitable rated Tier 2 model or an explicit architect pin.

This is a role-suitability proxy, **not** a task-adequacy guarantee: it can reject a model that
would have sufficed for a simple task. An explicit `architect` pin (project config, run
snapshot, `--architect`/`--models architect=...`) still wins, and pinning is the escape hatch.
Other modes (`balanced`, `quality`, `fast`) and the frugal reviewer/scout paths are untouched.

Reviewer rows additionally prefer a family different from the architect. The comparison uses
`detect_model_family(kind, model)` (canonical families such as `openai`), **not**
`Squad.architect_model_family()` (prefix/kind heuristic, e.g. `openai-codex` or `pi`, which
never matches a `ModelRating.family`).

## Effort

Roles must carry an effort (`_finalize` validates them with `require_effort=True`). The selected
model gets `MODE_ROLE_EFFORT[profile][role]`, resolved through `infer_supported_efforts(...)` to
the closest supported level at or below the target — e.g. the agy flash base caps `max` at
`high`, and models with an encoded effort suffix (`-low`/`-medium`/…) stay effort-less. Every
candidate is validated with `ensure_herdr_routable(..., require_effort=True)` before it is
applied, so a role can never end up with `effort=None`.

For a frugal Architect the target is `medium`; if that resolves to `low`, selection falls
forward to the first supported non-low level. Candidates with only low effort are excluded;
fixed-effort model slugs remain eligible.

## Worker pool under `frugal`

`build_dynamic_coder_pool` tags an empty pool caused by the Tier 3 exclusion as
`frugal_excluded`; `resolve_squad` turns that into an actionable `CatalogError` rather than
keeping the product-default worker pool (which would dispatch a frontier model and fail
`validate_run_policy`, where the pool must be non-empty).

Inside each tier, `frugal` now sorts candidates whose **stored** `recommended_roles` include
`coder` ahead of the cost-weighted score, so `T1: 2` + backfill-to-3 can no longer let three
cheap 40-rated models crowd out a capable one. The same evidence rank is applied in
`preferred_coder_pool` and `eligible_coder_pool` for consistency; non-frugal modes keep their
previous ordering. Two deliberate limits:

- Empty `recommended_roles` means **unknown**, not inadequate: unknowns keep rank 1 (behind
  explicit `coder` evidence) and stay eligible.
- Coder evidence is never derived with `derive_recommended_roles`, because its fallback labels
  a 40-rated model `coder` when nothing else matches. Quotas, backfill, and the Tier 3
  exclusion are unchanged and still win over metadata.

Both the Architect and worker rules are bounded registry proxies; the Architect still receives
ratings plus task descriptions and makes the per-task call. Task-level guarantees would need
task requirements and measured outcomes passed into selection — a separate design.

## Known consequence (pre-existing)

A `frugal` routing profile plus a pinned Tier 3 role (e.g. `architect = "claude:opus:high"`)
fails resolution by design: `aihead catalog squad` reports the pinned-Tier-3 routing error until
the pin or the profile changes.

## Fallback and layering rules (reviewer findings, fixed)

`select_dynamic_roles` mirrors `build_dynamic_coder_pool` on when a scope counts as
*unrestricted*: `available is None`, `available.herdr is None` (herdr mode), or
`enabled_model_ids(...) is None` after the native→herdr retry (native mode; note agy without
swarm gets no herdr retry). Only an explicitly present (even empty) allowlist disables the
rated fallback. Previously `available is not None` alone blocked the fallback, so a config with
only `[models.native]` saved left roles unadapted.

`resolve_squad` applies layers in precedence order — project → run snapshot → overrides — and
derives the rated worker pool *last*, gated on `sources["workers"] == "product_default"`. That
keeps `--workers` / `--run-squad` authoritative and ensures the `frugal_excluded` CatalogError
never fires when the caller supplied workers. Role adaptation (`select_dynamic_roles`) still
runs after all layers, as before.

Verification: `uv run --extra dev pytest -q tests/test_ratings_and_triage.py tests/test_worker_dispatch.py` passed (50 passed in 0.55s); full suite `uv run --extra dev pytest -q` passed (215 passed, 3 skipped).

Regression tests: `tests/test_ratings_and_triage.py::test_select_dynamic_roles_uses_rated_fallback_without_herdr_allowlist`,
`::test_select_dynamic_roles_native_agy_uses_rated_fallback`,
`::test_resolve_squad_frugal_skips_rated_pool_when_workers_supplied`,
`::test_frugal_architect_prefers_registry_capability_evidence_over_cost` (fails pre-fix),
`::test_frugal_architect_without_registry_evidence_fails_with_actionable_error` (herdr + native,
fails pre-fix), `::test_frugal_architect_accepts_fixed_effort_models`,
`::test_frugal_worker_pool_keeps_coder_recommended_candidate_under_quota` (fails pre-fix),
`::test_frugal_worker_pool_keeps_unknown_coder_metadata_eligible`,
`::test_non_frugal_pool_ordering_ignores_coder_metadata`. Existing frugal fixtures needed
realistic Architect ratings (Tier 2 `intelligence` 82/84 → 86) — assertions were not weakened,
including `tests/test_worker_dispatch.py::_setup_worktree`.
