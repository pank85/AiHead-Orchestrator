## Claude Code (`claude`) Harness Notes

- **Async background `Bash`**: Never run a foreground blocking `hc wait`; use `Bash` with `run_in_background: true` when waiting, or end the turn and rely on reactive `<hc from="...">` wakeups.
- **Native `Agent` tool**: Native triage and `/orchestration` use the `Agent` tool (`run_in_background: true` for non-blocking work).
- **Prompt-prefix effort**: `claude` has no CLI `--effort` flag (`--` positional `argv` prompt delivery); effort is encoded as a prompt prefix (`think` / `think hard` / `think harder` / `ultrathink`).
