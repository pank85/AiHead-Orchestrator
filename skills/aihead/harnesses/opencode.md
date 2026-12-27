## OpenCode (`opencode`) Harness Notes

- **Synchronous shell — never block on `hc wait`**: End your turn after delegating and rely on reactive `<hc from="...">` wakeups (inspect on demand with `hc get` / `hc read`).
- **CLI recipe & prompt-prefix effort**: `opencode` has no CLI `--effort` flag (`--prompt` `argv` delivery); effort is encoded as a prompt prefix (`think` / `think hard` / `think harder` / `ultrathink`). Core delegation launches `opencode mini --model <provider/model>` via `aihead core work`.
- **Native `subagent` tool**: Native triage and `/orchestration` use `subagent`; smoke-test selected `provider/model` routes before a run.
