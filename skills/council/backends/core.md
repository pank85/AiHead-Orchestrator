## Council Core Backend Notes

Use these notes only when `HC_TERMINAL_ID` is set or `--backend core` is selected. Outside Core, follow the legacy Herdr TUI Council workflow in `SKILL.md`.

- Core Council is capability-gated across all 8 catalog harnesses (`agy`, `pi`, `claude`, `opencode`, `hermes`, `codex`, `gemini`, `kilo`), subject to allowlist and `route_verified` honesty (`route_verified=False` until live-verified).
- Track Council phases, member turns, and consensus/voting state with `aihead council-state` and Core terminal identities. Do not create or inspect legacy Herdr workspaces, tabs, or panes.
- Route member prompts, cross-review feedback, blockers, and completion through the verified direct-parent channel (`hc send <direct-parent-terminal-id>` using `$HC_TERMINAL_ID`). Never contact other unrelated sessions or guess terminal IDs.
- Keep coordination non-blocking and inspect Core terminal state before retrying any ambiguous spawn or send.
- Clean up only Council member terminals owned by the current run (`hc kill` on owned terminals only); never sweep unrelated terminals or persist config/permission-bypass flags.
