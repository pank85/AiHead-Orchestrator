# Model Evaluation Registry & Controlled Worker Dispatch

AiHead never guesses model capabilities from slug strings. Every model enabled in `[models.available]` is evaluated **incrementally**—already-rated models are skipped, and manual overrides (`manual_override = true`) are protected unless `--force` is passed.

---

## Six Normalized 0–100 Dimensions + Routing Metadata

| Dimension / Field | What It Measures | How AiHead & Architects Use It |
| :--- | :--- | :--- |
| **`intelligence`** | Reasoning, planning, ambiguity resolution | Selects **Architect**, **Council Members**, and **Stage-2 Router**. |
| **`coding`** | Multi-file editing, debugging, code synthesis | Selects **Coders**, **Reviewer**, and **Direct** implementation agents. |
| **`agentic`** | Tool use, iterative test/fix loops, repo navigation | Distinguishes strong autonomous coding models from chat-only models. |
| **`speed`** | Generation throughput & responsiveness | Selects **Stage-1 Mini-Scout**, pipeline **Scout**, and fast fixes. |
| **`cost_efficiency`** | Value relative to `billing_tier` (`free` / `subscription` / `api`) | Balances API $/token, subscription quota burn, and `:free` routes. |
| **`context_handling`** | Context window size (`200k`, `1M`, etc.) & long-context fit | Routes large-repo surveys and cross-module refactors. |
| **`family` & `supported_efforts`** | Lineage (`openai`, `anthropic`, `google`, `xai`, ...) & effort flags | Enforces **cross-family Architect vs Reviewer** and valid effort flags (recognizing effort-encoded slugs like `gemini-4-neon-high`). |

---

## Zero-Auth Multi-Source Pipeline (Zero API Keys Required)

1. **Layer 1 & 2 — Zero-Auth Public Benchmarks (24h Disk Cache in `~/.cache/herdr-master/model-eval-sources/`)**:
   - [`models.dev`](https://models.dev/api.json) — Specs, pricing, context windows, reasoning options, descriptions, and release dates.
   - [`OpenRouter /api/v1/models`](https://openrouter.ai/api/v1/models) — Cross-provider pricing, context limits, and relative throughput ordering.
   - **SWE-bench** (`Verified`, `Multilingual`, `Lite`) — Real-world multi-file issue resolution.
   - **Aider Polyglot** — Multi-language code editing accuracy.
   - **LiveBench** — Contamination-free reasoning and coding scores.
2. **Base-Model Grouping & Effort-Delta Calibration**:
   - Effort-encoded sibling slugs (e.g., `gemini-4-neon-low`, `-medium`, `-high`, `-xhigh`) are evaluated **once** as a base model and calibrated monotonically so `-low` is always faster/cheaper and `-high`/`-xhigh` is always stronger.
3. **Layer 3 — Batched Harness Evaluator + Opt-In Live Probe**:
   - For brand-new preview models, proxy aliases (`litellm/coding-pro`), or free routers not yet on public leaderboards, a single batched call to a headless harness evaluator scores **only the unmatched models** while preserving hard Layer-1 pricing/context facts.
   - Pass `--probe` to run a bounded live latency/health micro-probe, or `--no-llm` for purely deterministic zero-token runs.
4. **Ancestor Config Inheritance**:
   - Store `[models.available]` and `[models.ratings]` once in `~/.herdr-master.toml`. Project repositories under `$HOME` automatically inherit your home ratings, billing tiers, and (when absent locally) allowlists—while still allowing project-local overrides.

---

## Evaluating & Rating Models from CLI

```bash
# Incrementally evaluate any unrated available models (zero-auth sources + Layer-3 fallback)
aihead catalog evaluate --project ~/.herdr-master.toml

# Inspect stored ratings across harnesses
aihead catalog ratings --project ~/.herdr-master.toml

# Manually override a model's score (locks manual_override=true against auto-refresh)
aihead catalog rate --binding pi:openai/gpt-6.1-sol --coding 96 --billing-tier api

# Lock or explicitly unlock the independent worker routing tier (1, 2 or 3)
aihead catalog rate --binding pi:openai/gpt-6.1-sol --worker-tier 2
aihead catalog rate --binding pi:openai/gpt-6.1-sol --clear-worker-tier-override

# Preview a full two-stage triage decision without dispatching
aihead triage --task "Add rate-limiting middleware and tests" --project ~/.herdr-master.toml --dry-run
```

Worker tiers are separate from `billing_tier`. Tier-only changes do not lock scores;
`--clear-worker-tier-override` recomputes the tier locally without clearing the score
lock. Conversely, `--clear-override` unlocks score refresh without clearing a tier
lock. Set and clear of the worker tier cannot be combined; score edits may be
combined with either. In TOML, `worker_tier = 1` (or 2/3) and
`worker_tier_override = true` explicitly lock a tier; `false` marks it automatic.
Legacy ratings without a tier derive one lazily.

## Controlled Worker Dispatch

For controlled worker dispatch, resolve a run-policy record using the **exact actual**
run inputs and capture the effective ratings/allowlist snapshot. Bind both in the
versioned manifest and validate against current policy:

```bash
aihead worker run-policy create --run-id RUN_ID --worktree /absolute/project --mode herdr \
  --output /tmp/run-policy.json
# Include --run-squad /absolute/squad.toml and --workers EXACT_OVERRIDE if actually used.
aihead worker snapshot --worktree /absolute/project --output /tmp/policy.json
aihead worker manifest schema  # exact required fields and versioned task facts
# Write the manifest with returned snapshot_digest, absolute run_policy_path,
# returned run_policy_digest and all exact task facts.
aihead worker manifest validate --manifest /tmp/manifest.json
# Only after the human or AiHead has reviewed and approved BOTH printed digests:
aihead worker approval create --manifest /tmp/manifest.json \
  --manifest-digest APPROVED_MANIFEST_SHA256 --snapshot-digest APPROVED_POLICY_SHA256 \
  --approver-type human --approver NAME --confirm-approved --output /tmp/approval.json
aihead worker dispatch --manifest /tmp/manifest.json --task-id TASK_ID --approval /tmp/approval.json
```

Validation is not approval. The approval command records an operator's attestation
of prior approval; it does **not** authenticate the named approver or provide a
cryptographic identity. Run inputs are caller-supplied, not independently authenticated;
the caller must pass the real inputs. Missing or changed run-policy bindings fail closed,
and policy drift requires a new snapshot, manifest and external approval. Artifacts are
never overwritten. Unmediated launches outside the controlled path are outside this
application-level guarantee; this is not a sandbox.

### Core local approval

For controlled schema-v2 Core dispatch, `worker approval create` and `worker dispatch`
accept an explicit `--local-approval` option. Use it on both commands, without
`--frozen-reference`, only for a manifest containing exactly one task and after a human
has reviewed and approved the exact manifest and snapshot digests, including the task,
selected startup worker pool, model, effort,
run, parent and attempt. The approval file must be in the private run directory. The
local path permits those exact selected pins even when automatic tier or effort choices
would differ; it still checks the frozen and current harness state, selected enabled
pool, launch legality, fingerprint, policy and live parent. The existing service-backed
path remains available with `--frozen-reference` and is never silently downgraded.

This is self-reported local human approval, not authenticated identity or an external
pin authority. CoreRunState reserves an attempt only within that run; it does not
prevent cross-run duplicates or same-UID tampering. An ambiguous launch requires manual
reconciliation, not an automatic retry. A launch does not prove proxy-applied effort.
Unmanaged Pi-native calls are not intercepted by this controlled Core path.

[Back to documentation index](../README.md#documentation-index)
