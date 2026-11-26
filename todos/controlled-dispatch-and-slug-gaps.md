# Product gaps found during Core/frugal runs (2026-11-26)

Both found while running real AiHead jobs; both block legitimate use, so they are
product bugs, not operator mistakes.

## 1. Controlled dispatch hard-injects `--dangerously-skip-permissions`

- `src/herdr_master/pipeline/worker_dispatch.py:483` calls
  `describe_herdr_agent(task.kind, task.model, task.effort, "worker")`, which inherits
  `skip_permissions=True` (`core/catalog.py:713`).
- Every `agy`/`claude` task approved through `aihead worker dispatch` therefore gets a
  permission-bypass flag, with no manifest field or CLI flag to opt out. The only compliant
  option today is to skip controlled dispatch entirely, which also skips the digest gate.
- Same file already uses `build_agent_args(..., skip_permissions=False)` at lines 625 and
  714, so the fix is to thread an explicit `skip_permissions` (default `False`) through the
  dispatch descriptor and expose it in the manifest schema.
- Repro: approve any agy/claude manifest, run `aihead worker dispatch`, inspect the launched
  argv — the bypass flag is present.

## 2. Dynamic selection can pick a model id the slug parser rejects

- With an invalid/unset `[ergo]` section in a hand-written run squad, dynamic role selection
  produced `hermes:custom:litellm/hermes-flash:medium`; `parse_slug_components` rejects the
  extra colon, so the run dies at launch instead of resolving.
- Fix: either sanitise/normalise provider ids containing `:` when composing slugs, or have
  dynamic selection validate the composed slug before it becomes a candidate (skip it the
  same way disabled/unrated routes are skipped).

## 3. `aihead catalog agent` refuses `pi:litellm/*` (design question, not confirmed a bug)

- Any LiteLLM-backed Pi route (`pi:litellm/coding-pro`) is rejected with "Refusing LiteLLM
  route … Use the native provider". If that refusal is deliberate it needs to be documented
  in the catalog docs and surfaced as a routing advisory before a run starts, so a user who
  does route OpenAI models through LiteLLM is not surprised at launch time.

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
