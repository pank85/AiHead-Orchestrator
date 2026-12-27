# Product gaps found during Core/frugal runs (2026-11-26)

Both found while running real AiHead jobs; both block legitimate use, so they are
product bugs, not operator mistakes.

## 1. Controlled dispatch hard-injects `--dangerously-skip-permissions` — FIXED (cd0898f)

- Was: `worker_dispatch.py` inherited `skip_permissions=True` from
  `describe_herdr_agent`, so every `agy`/`claude` task approved through
  `aihead worker dispatch` carried a bypass flag with no way to opt out.
- Now: dispatch passes `skip_permissions=False`, refuses any descriptor whose argv carries
  a flag from the shared `CORE_BYPASS_FLAGS` (typed `permission_bypass_refused`, checked
  before an attempt is reserved), and the worker route note no longer teaches the flag for
  any harness in any mode. Deliberate choice: no manifest opt-in — controlled dispatch
  never grants a bypass.
- Still open (separate change, by design for now): `describe_herdr_agent` /
  `build_agent_args` default to `skip_permissions=True` for direct human/Ralph launches;
  `aihead catalog agent` still prints the flag. Changing that default needs its own review.

## 2. Dynamic selection can pick a model id the slug parser rejects — FIXED (cd0898f)

- Was: a model id containing `:` (`hermes:custom:litellm/hermes-flash`) composed a slug the
  parser rejected (crash at launch), or — worse — one it parsed as a *different* triple
  (`codex:vendor:low` → model `vendor`, effort `low`), which could bind an unrated model and
  invent an effort that satisfied the frugal Architect floor.
- Now: the composed slug is round-tripped and rejected unless the parsed kind, model and
  effort match the intended candidate exactly; such candidates are skipped like any other
  unusable route, with no id rewriting, and the existing per-mode failures are unchanged.

## 3. `pi:litellm/*` effort handling — CLI acceptance implemented; proxy-behavior verification open

- Historical: LiteLLM-backed Pi routes (`pi:litellm/coding-pro`) were refused as opaque.
- Current: Pi Core/CLI LiteLLM proxy aliases are accepted with the standard `--thinking
  <low|medium|high|max>` flag as the chosen CLI routing policy (`--provider litellm --model
  <alias> --thinking <effort>`). `certifies_bound` denotes the chosen CLI routing policy, NOT
  proof of proxy-side effort behavior; `proxy_behavior_verified` and `route_verified` remain
  `false`.
- Still open: proxy-side effort behavior is not verified. Native Pi proxy aliases and non-Pi
  harnesses remain opaque/unverifiable for effort control. Live proxy-behavior verification
  is a separate follow-up.

## 4. Known limitations accepted after the 2026-11-26 security review

- **Core delegation inherits the harness permission model.** Containing it needs OS-level
  sandboxing (tool allowlists plus filesystem/network/credential isolation) — a product
  decision with its own budget, not a code defect. The project never passes permission-bypass
  flags.
- **Delegation objectives travel in argv.** These harness CLIs take the task as an argument;
  the Core AiHead path already uses a private 0600 prompt file. Private delivery per harness is
  a follow-up.
- **Hardening note (non-blocking):** C1 control characters and surrogates pass the identifier
  regex; no in-repo exploit path exists, but tightening the identifier class further is cheap
  when that code is next touched.
