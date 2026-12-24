## Herdr-Master Core Backend Notes

Herdr-Master is **Core-only** (`HC_TERMINAL_ID` / `--backend core`). The legacy non-Core Herdr TUI backend has been removed as a breaking change.

- Core Herdr-Master is capability-gated across all 8 catalog harnesses (`agy`, `pi`, `claude`, `opencode`, `hermes`, `codex`, `gemini`, `kilo`), keeping `route_verified=False` until live-verified.
- Run each delegated job in an isolated git worktree and launch Core child terminals with direct-parent `$HC_TERMINAL_ID` reporting. Do not invoke legacy `herdr workspace` or `herdr tab` commands.
- Coordinate children with `hc send` and `hc wait`, inspecting terminal state before retrying any ambiguous spawn or send.
- Enforce the Master Final Review Gate and serial squash-merge into `develop` (or the configured target branch) before cleanup.
- Clean up only owned child terminals with `hc kill`; never sweep unrelated Core terminals or persist config/permission-bypass flags.
