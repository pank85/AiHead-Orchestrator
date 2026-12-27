## Gemini (`gemini`) Harness Notes

- **Synchronous shell — never block on `hc wait`**: End your turn after delegating and rely on reactive `<hc from="...">` wakeups (inspect on demand with `hc get` / `hc read`).
- **No native subagent tool (`supports_native=False`)**: Fail closed on `/orchestration`; use headless `aihead triage` for two-stage triage and `aihead core work` / Core workflows for all delegation.
- **No effort control or skill install target**: `gemini` has neither a CLI effort flag nor prompt-effort encoding (`--prompt-interactive` `argv` prompt delivery); omit `--effort` when targeting `gemini`. Core AiHead injects these notes at launch because `gemini` has no `aihead skills install` target.
