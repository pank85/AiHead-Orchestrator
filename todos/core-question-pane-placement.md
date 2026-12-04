# Core questions stay in the conversation

## Finding

The generated gpui-shell 0.7.1 contract has no command that places an already-running inspector beside the hc attach shell or the AiHead pane. `terminal.keep` accepts `{terminal, place?}` only. `place: "right"` follows the focused model pane or fails when `pane` and `shown` are null. `pane.split` and `terminal.show` accept a model pane id, but `run()` returns null and `terminal.show` replaces the named pane. That is not an explicit beside-this-pane placement. Do not guess from focus, space, tab, or machine.

The question stays in the current conversation. Do not install the cockpit change.

## Current State

- The worktree cockpit no longer calls `terminal.keep`.
- `aihead core ask` starts `scripts/herdr-ask.sh --display-only` against a private snapshot and pins the parent `created_ms`. It does not place a pane and does not relay a typed answer.
- `herdr-app` is not installed on this host, and `hc machine ls` has no machine to query.

## Work

- [x] Record that explicit beside-pane placement is unsupported.
- [x] Leave the question in the conversation instead of splitting a focused pane.
- [ ] Do not install, commit, or revert the dirty checkout as part of this note.

## Verification

- [x] An unsupported target produces no pane change.
- [ ] Review evidence exists before any cockpit install.

Remove this todo only after that review accepts the result and the remaining checkout constraint is settled.
