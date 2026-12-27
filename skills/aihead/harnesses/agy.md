## Antigravity (`agy`) Harness Notes

- **Async background `run_command`**: Unlike sync-shell harnesses, `run_command` supports backgrounding (`WaitMsBeforeAsync=500`) so `hc wait` can run asynchronously without blocking the turn (alongside reactive `<hc from="...">` wakeups). Never block synchronously with a long wait.
- **Native subagents vs Core slugs**: Native `invoke_subagent` accepts tier IDs only (`flash_lite`, `flash`, `pro`) with `EnableWriteTools: false` for read-only roles — never raw CLI slugs (check `[orchestration].agy_mode` for `subagents` vs `swarm`). Core delegation (`aihead core work --harness agy`) uses exact model slugs via `--prompt-interactive` (`argv`) and `--effort`; the Flash base expands to `gemini-3.8-flash-<effort>`.
