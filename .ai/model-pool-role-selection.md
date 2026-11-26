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
4. Otherwise the product default stays — and in `frugal` a retained Tier 3 default raises a
   `CatalogError` instead of silently leaking a frontier model.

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

## Worker pool under `frugal`

`build_dynamic_coder_pool` tags an empty pool caused by the Tier 3 exclusion as
`frugal_excluded`; `resolve_squad` turns that into an actionable `CatalogError` rather than
keeping the product-default worker pool (which would dispatch a frontier model and fail
`validate_run_policy`, where the pool must be non-empty).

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

Regression tests: `tests/test_ratings_and_triage.py::test_select_dynamic_roles_uses_rated_fallback_without_herdr_allowlist`,
`::test_select_dynamic_roles_native_agy_uses_rated_fallback`,
`::test_resolve_squad_frugal_skips_rated_pool_when_workers_supplied`.
