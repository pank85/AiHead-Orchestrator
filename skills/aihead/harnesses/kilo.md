## Kilo (`kilo`) Harness Notes

- **Synchronous shell — never block on `hc wait`**: End your turn after delegating and rely on reactive `<hc from="...">` wakeups (inspect on demand with `hc get` / `hc read`).
- **No native subagent tool (`supports_native=False`)**: Fail closed on `/orchestration`; use headless `aihead triage` for two-stage triage and `aihead core work` / Core workflows for all delegation.
- **Prompt-prefix effort**: `kilo` has no CLI `--effort` flag (`--` positional `argv` prompt delivery); effort is encoded as a prompt prefix (`think` / `think hard` / `think harder` / `ultrathink`).
