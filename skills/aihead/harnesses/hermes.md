## Hermes (`hermes`) Harness Notes

- **Synchronous shell — never block on `hc wait`**: End your turn after delegating and rely on reactive `<hc from="...">` wakeups (inspect on demand with `hc get` / `hc read`).
- **No native subagent tool (`supports_native=False`)**: Fail closed on `/orchestration`; use headless `aihead triage` for two-stage triage and `aihead core work` / Core workflows for all delegation.
- **Private `--query-file` & `--reasoning`**: Core launches pass prompts via a private mode-`0600` `--query-file` (not visible in Core argv metadata) and split `--provider` / `--model` with `--reasoning <low|medium|high|max>`.
- **Symlink preservation**: Never edit installed skill symlinks via `skill_manage(patch/write)` (atomic `os.replace` detaches symlinks); edit canonical repository files only.
