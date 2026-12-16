# Autonomous AiHead & Execution Workflows

**AiHead** is an autonomous AI Technical Director that sits above your coding agent harnesses—**Antigravity (`agy`)**, **Pi (`pi`)**, **Claude Code (`claude`)**, **OpenCode (`opencode`)**, **Hermes (`hermes`)**, **Codex (`codex`)**, **Gemini (`gemini`)**, and **Kilo (`kilo`)**—and runs engineering work end-to-end without tying up your main chat or asking you to manually wire models for every task.

Instead of relying on static hardcoded squads or guessing from model names, AiHead combines **three tightly integrated autonomous systems**:

1. **Incremental Model Evaluation Registry (`[models.ratings]`)** — Scores every enabled model across 6 normalized dimensions (`intelligence`, `coding`, `agentic`, `speed`, `cost_efficiency`, `context_handling`) plus billing tier (`free` / `subscription` / `api`), context window, family, and effort support using zero-auth public benchmarks + a batched harness evaluator fallback for preview/custom models.
2. **Two-Stage Read-Only Smart Triage (`Mini-Scout → Strong Router → Validation Gate`)** — Automatically surveys the codebase with a cheap, fast model, decides the optimal workflow (`/ergo`, `/council`, `/orchestration`, `/herdr-master`, or `direct`), harnesses, models, and effort levels with a strong reasoning model, and deterministically validates every binding before dispatching.
3. **Dynamic Rated Architect Worker Selection** — Static worker-pool settings are gone from Ergo and Orchestration. The Architect receives a live, rated `ALLOWED CODER MODELS` pool ranked by your active optimization profile (`balanced` | `quality` | `fast` | `frugal`) and assigns the best model and effort per task dynamically.

## Fully Autonomous Mode Architecture

When `ai_head.automode = true` (or launched with `aihead --automode`), every incoming engineering request flows through a deterministic, context-preserving autonomous loop:

```mermaid
flowchart TD
    Req["User Engineering Request"] --> Fast{"Pure Q&A, Status,<br/>or Explicit Pinned Cmd?"}
    Fast -- "Yes" --> Bypass["Fast-Path Execution<br/>(zero triage overhead)"]
    Fast -- "No" --> EvalCheck["Preflight: Check unrated_models<br/>(aihead catalog available --json)"]

    subgraph EvalLayer ["1. Incremental Model Evaluation Registry"]
        EvalCheck -- "Unrated models exist" --> ZeroAuth["Zero-Auth Sources (24h Cache)<br/>models.dev · OpenRouter · SWE-bench · Aider · LiveBench"]
        ZeroAuth --> Calib["Base-Model Grouping · Billing Tiers<br/>Effort-Delta Calibration (-low/-med/-high/-xhigh)"]
        Calib --> Layer3["Unmatched / Preview Models?<br/>Batched Layer-3 Harness Evaluator (+ opt-in --probe)"]
        Layer3 --> Store["Atomic Save to [models.ratings]<br/>(inherits ~/.herdr-master.toml across repos)"]
    end

    EvalCheck -- "All rated" --> Picker["2. Deterministic Triage Picker<br/>(aihead catalog triage-models)"]
    Store --> Picker

    subgraph TriageLayer ["2. Two-Stage Read-Only Triage"]
        Picker --> Adapter{"Host Harness<br/>Native Subagents?"}
        Adapter -- "agy / pi / claude / opencode" --> Native["Same-Harness Native Subagents"]
        Adapter -- "kilo / codex / hermes / gemini" --> Headless["aihead triage Headless CLI Fallback"]
        Native --> S1["Stage 1: Cheap Mini-Scout<br/>(Read-Only · Low Effort · Fastest Model)"]
        Headless --> S1
        S1 --> ScoutJSON["TriageScoutReport JSON<br/>(scope, files, ambiguity, risk, multi-job)"]
        ScoutJSON --> S2["Stage 2: Strong Routing Decider<br/>(Request + Scout + Rated Models + routing_profile)"]
        Store --> S2
    end

    S2 --> Gate["3. Deterministic Validation Gate<br/>(aihead catalog validate-route)"]
    Gate -- "Invalid (max 1 self-repair retry)" --> S2
    Gate -- "Valid RoutingPlan" --> Dispatch["4. Background Dispatch & Dynamic Architect Workers"]

    subgraph Pipelines ["Execution Workflows"]
        Dispatch --> Direct["Direct Agent<br/>(1-2 file atomic fix)"]
        Dispatch --> Orch["/orchestration<br/>(Single-harness native · same-harness rated workers)"]
        Dispatch --> Ergo["/ergo<br/>(Cross-harness Herdr · all-harness rated workers)"]
        Dispatch --> Council["/council<br/>(Multi-family consensus planning only)"]
        Dispatch --> Master["/herdr-master<br/>(Parallel multi-job coordinator)"]
    end
```

---

## Two-Stage Smart Triage & Deterministic Validation

Instead of having AiHead scan files in its main conversation or guess a workflow from one sentence:

1. **Deterministic Triage Picker (`aihead catalog triage-models`)**:
   - Picks the fastest/cheapest rated model (`intelligence >= 45`, `effort = low`) on your host harness for **Stage-1 Mini-Scout**, and the strongest reasoning model for **Stage-2 Router**.
   - On native-subagent hosts (`agy`, `pi`, `claude`, `opencode`), AiHead runs them directly as read-only same-harness subagents (respecting `agy_mode = "subagents"` tier IDs vs `"swarm"` exact slugs).
   - On non-native hosts (`kilo`, `codex`, `hermes`, `gemini`), AiHead seamlessly invokes `aihead triage` to run the exact same two-stage pipeline via verified headless CLI runners.
2. **Stage-1 Mini-Scout (Read-Only)**:
   - Surveys git status, touched modules, coupling, test framework, ambiguity, and multi-job structure, outputting a compact `TriageScoutReport` JSON.
3. **Stage-2 Strong Routing Decider (Read-Only)**:
   - Combines your request, `TriageScoutReport`, the compact rated-models table, and `ai_head.routing_profile` into a `RoutingPlan` JSON selecting:
     - **Workflow**: `direct` | `orchestration` | `ergo` | `council` | `herdr-master`
     - **Role bindings & efforts**: strictly from `[models.available]`, resolved by the shared selection policy within the profile's hard effort ceilings (a desired effort that is not legal falls to the nearest legal lower effort that meets the floor, else the least higher within the ceiling; no fallback relaxes a hard bound)
     - **Worker selection mode**: `balanced` | `quality` | `fast` | `frugal`
4. **Deterministic Validation Gate (`aihead catalog validate-route`)**:
   - Verifies every binding against `[models.available]` (zero hallucinated IDs), `core/catalog.py` legality, single-harness `/orchestration`, Herdr Core boundaries, and cross-family Architect/Reviewer diversity.
   - If validation fails, feeds the exact error back to Stage-2 for at most **1 bounded self-repair retry**, failing closed otherwise. A green route is not permission to skip the per-assignment worker preflight.

---

## Dynamic Architect Worker Selection & Shared Modes

You no longer need to maintain redundant static worker lists (`[models.worker_pool]` or `[orchestration] worker_models`) in `aihead --setup`:

- **Ergo (`/ergo`)**: `aihead catalog squad` builds a rated `ALLOWED CODER MODELS` block from **all enabled Herdr harnesses** in `[models.available.herdr]` + `[models.ratings]`. The Architect reads the ratings and assigns the optimal harness, model, and effort per task in `plan.md`.
- **Orchestration (`/orchestration`)**: Builds `ALLOWED CODER MODELS` strictly from **the active native harness only** (`[models.available.native].<harness>`, or the agy swarm table in `swarm` mode). Both are intersected with `[models.available.coders]` for the mode/harness: a missing field/mode/harness or `{}` inherits ordinary eligibility, `[]` means intentionally no automatic coder, and an explicit coder entry never enables a disabled or unavailable model.
- **Shared Optimization Modes**: AiHead (`ai_head.routing_profile`), Ergo (`ergo.worker_mode`), and Orchestration (`orchestration.worker_mode`) share the exact same four presets:

| Mode | Behavior |
| :--- | :--- |
| **`frugal`** | Choose sufficient capability for the task first, then minimize cost within T1–T2; T3 is excluded. Scout T1 · Architect T2 that the registry rates Architect-capable, with appropriate non-low supported effort (or fixed effort) · Reviewer T1–T2 (cross-family) · Workers T1, else T2, preferring stored `coder` recommendations. |
| **`balanced`** *(default)* | **Best value** in the task's tier. Scout T1 (cheapest) · Reviewer T2 (best value, cross-family) · Architect a mid/value T3 (low/medium effort, or T2 for simple tasks) · Workers T2/T1 per task, T3 only for very hard work. |
| **`quality`** | **Best capability** in the tier. Scout T2 · Architect top T3 · Reviewer top T3 (cross-family) · Workers T3/T2 per task. |
| **`fast`** | **Fastest** model in T1/T2 with low effort. |
| **`inherit`** *(Ergo & Orchestration default)* | Follows `ai_head.routing_profile` when dispatched by AiHead, or `balanced` standalone. |

Tier 1 = **Cheap/Fast**, Tier 2 = **Everyday/All-rounder**, Tier 3 = **Frontier**. Set each model's tier in `aihead --setup` → `[6] Available` (`T`); built-in provider presets seed the initial tiers (Claude haiku/sonnet/opus, GPT luna/terra/sol, Gemini hydrogen/neon/carbon+argon). `cost_efficiency` counts even on subscription models because expensive models burn quota faster. **The Architect is never Tier 1 in any mode** (`validate-route` rejects it). These modes are a baseline: AiHead and the Architect make the final decision per task. Thinking effort is guidance, not a one-to-one lock. **Enforced vs advisory:** the proposal, this mode outline, and the tier labels are advisory. The enforced checks are `aihead catalog validate-route` (route/plan legality, tiers, floors, ceilings, pins), the launcher (it resolves and freezes the squad before allocation), and `aihead catalog validate-worker` per worker assignment (the approved frozen run context: managed native requires absolute manifest/approval paths and a task id, plus exact task model/effort, worker mode, four strict difficulty facts, an existing absolute worktree, and native host; launch only the returned descriptor's `binding.model` and `binding.applied_effort`). A validator is a preflight, not an approval (`approved` and `launched` are always false), and it does not intercept arbitrary native tool calls or grant permissions. A public squad file, `trusted_snapshot` field, pin label, caller pool, or self-reported digest is not approval. A direct agent launch is not intercepted, so every non-controlled spawn must still resolve from the catalog and validate route and worker legality before launching.

In `frugal`, the deterministic picks use the rating registry as a coarse capability signal, ahead of price: the default Architect must be a Tier 2 model that the registry's own role derivation calls Architect-capable (`intelligence` ≥ 85 and `coding` ≥ 80) — otherwise squad resolution fails with an actionable error instead of seating a cheap but unsuitable model. Tier is still chosen first, so cost only decides *among* capable candidates. The bounded worker pool keeps candidates whose stored `recommended_roles` explicitly include `coder` ahead of cheaper unproven ones inside the same tier; a model with no stored roles counts as unknown (kept, never labelled unsuitable). Both are registry proxies, not proof of task-specific adequacy — pin `architect = "..."` explicitly to override, and let the Architect make the per-task call from the rated pool.

## Execution Workflows

| Workflow | When AiHead Selects It | Isolation & Execution | Review & Integration |
| :--- | :--- | :--- | :--- |
| **`direct`** | Atomic 1–2 file mechanical change, low ambiguity, no design needed. | Single background Herdr job workspace. | Optional cross-family lightweight reviewer. |
| [**`/orchestration`**](../skills/orchestration/README.md) | Cohesive small–medium task where one native harness covers all roles strongly. | 100% single-harness native subagents (`agy`, `pi`, `claude`, `opencode`); Architect picks same-harness rated workers. | Blind reviewer gate; parent integrates. |
| [**`/ergo`**](../skills/ergo/README.md) | Complex feature, cross-module refactor, or high-rigor work benefiting from cross-harness diversity. | Isolated Git worktree & Herdr workspace; Architect picks rated workers across all enabled harnesses. | Plan Approval Gate + up to 3 adversarial Reviewer fix loops + squash-merge. |
| [**`/council`**](../skills/council/README.md) | High ambiguity, major RFC, or architectural trade-offs needing consensus before coding. | Coordinator + Scout + ≥2 Council Members from distinct model families (max 5 cycles). | Produces `final_plan.md` only; zero code edits. |
| [**`/herdr-master`**](../skills/herdr-master/README.md) | Multiple decoupled tasks or parallel workstreams across repos/folders. | One Herdr job workspace per workstream + async watchers. | Serial final review and squash-merge into `develop`. |

---

## Core Operating Invariants

The first task prompt binds the actual immediate supervisor. A Herdr child receives that coordinator's concrete pane ID and sends every question, decision request, blocker, and completion only there; environment/bootstrap values corroborate the route. A missing delegated route stops before spawn. Only an intentional root handles user decisions directly.

Only AiHead acting within its authorized scope or the human can approve a gated exact plan version. A delegated coordinator sends that plan and its run/version to its direct parent and waits for explicit approval. Intermediaries can relay the original decision with provenance, but neither they nor the coordinator can self-approve. Standalone coordinators use enabled AiHead where supported, or ask the human and wait. A routine automode update outside a gate is not approval.

Automode handles routine reversible work without waiting for the user. Batch materially consequential choices into a plan checkpoint; keep non-automode and explicit gates. A technical `APPROVED` is not permission to bypass security or irreversibly destroy state. Those actions need explicit user approval for the specific target and action, relayed through the direct chain. Trust prompts and silence never grant it.

After the first confirmed child is registered, the spawning coordinator starts one detached `python -m herdr_master.pipeline.child_watch --run-dir "$RUN_DIR" --parent-pane "$PARENT"` process for its private mode-700 run directory, in the verified session (pin `--parent-generation` for detached handoff). It checks confirmed child identities every 600 seconds and reports verified loss only to that coordinator, not to the user. Idle or blocked is not dead; RPC uncertainty is unknown. This is separate from startup checks and completion callbacks; files alone do not establish success and no child is automatically retried. Stop with `touch "$RUN_DIR/child-watch.stop"`; never reuse the run directory or kill by watcher PID. No monitor agent or pane is created. Native workers use only the invoking supervisor's return/message channel, even when the coordinator itself has a Herdr parent. A blocking tool's terminal result/error is its supervision; background launches require queryable exact native run IDs and one run-scoped 600-second health watcher. Stop on teardown or all children terminal. Without the adapter, do not dispatch in the background. Health alerts do not replace result callbacks.
- **Main chat stays always free**: AiHead never edits files or blocks in polling loops—every job runs in a background Herdr workspace with push notifications (`herdr agent prompt`) one level up.
- **User-facing inspection tabs**: Approved plans (`Plan: <short>`), completion summaries (`Update: <short>`), escalations (`Info: <short>`), and blocking questions (`Q: <short>`) open in interactive tabs in the coordinator workspace.
- **Zero fabricated models**: Every automated routing decision passes through `validate_route()` against `[models.available]` and `core/catalog.py`.
- **Mandatory MR/PR delivery & cleanup**: Completed feature branches are delivered as an MR/PR targeting `develop` (or the explicit base) once review and tests pass, with the spec summary/link and handoff in the body. AiHead never auto-merges. The source branch is preserved until merged; owned worktrees, agents, and tabs are cleaned up after delivery.
- **Herdr Core (`--backend core`)**: Implemented and simulated-verified (isolated `FakeCore` + fake executables) across all 8 catalog harnesses (`agy`, `pi`, `claude`, `opencode`, `codex`, `gemini`, `hermes`, `kilo`) for Core AiHead, `aihead core capabilities`, `aihead core work`, and Core workflow dispatch (`--ergo`, `--council`, `--orchestration` on native-capable hosts, `--herdr-master`). Live-agent verification is still pending: `route_verified=false` for every harness until a real interactive launch is confirmed.

[Back to documentation index](../README.md#documentation-index)
