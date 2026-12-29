# Supported Harnesses & Herdr Core Capability Matrix

> **Core-only runtime (breaking change):** Legacy non-Core Herdr TUI launching has been removed; all harness execution runs through Herdr Core (`hc`) or host-native subagents where supported (`supports_native=True`).

## Supported Harnesses & Skill Install Destinations

| Harness | Herdr Core | Native Subagents (`/orchestration` & Triage) | Skill Install Destination |
| :--- | :---: | :---: | :--- |
| **Antigravity (`agy`)** | ✅ | ✅ (`invoke_subagent` / `swarm`) | `~/.gemini/antigravity-cli/skills/<skill>/SKILL.md` |
| **Pi (`pi`)** | ✅ | ✅ (`subagent`) | `~/.pi/agent/skills/<skill>/SKILL.md` |
| **Claude Code (`claude`)** | ✅ | ✅ (`Agent`) | `~/.claude/commands/<skill>.md` |
| **OpenCode (`opencode`)** | ✅ | ✅ (`subagent`) | `~/.config/opencode/skills/<skill>/SKILL.md` & `commands/<skill>.md` |
| **Hermes (`hermes`)** | ✅ | Headless triage fallback (`aihead triage`) | `~/.hermes/skills/<skill>/SKILL.md` |
| **Codex (`codex`)** | ✅ | Headless triage fallback (`aihead triage`) | `~/.agents/skills/<skill>/SKILL.md` |
| **Gemini (`gemini`)** | ✅ | Headless triage fallback (`aihead triage`) | `~/.gemini/skills/<skill>/SKILL.md` |
| **Kilo (`kilo`)** | ✅ | Headless triage fallback (`aihead triage`) | `~/.config/kilo/skills/<skill>/SKILL.md` |

When running the Web Cockpit in Docker, all canonical skills and per-harness overlays are bundled inside the image and can be synced directly onto the connected `hc` host from **Skills → Host harnesses & skill sync → Install / Sync Skills to Host**.

---

## Herdr Core Backend & Harness Capability Matrix

| Harness | Core Head & Worker | Prompt Delivery & Visibility | Effort Flag / Prefix | Native `/orchestration` | Simulated Verification | Live-Agent Verification |
| :--- | :---: | :--- | :--- | :---: | :--- | :--- |
| `agy` | ✅ | `--prompt-interactive` (`argv`) | `--effort` | ✅ | ✅ (`FakeCore` + fake exe) | ⏳ Pending (`route_verified=false`) |
| `pi` | ✅ | `--` positional (`argv`) | `--thinking` | ✅ | ✅ (`FakeCore` + fake exe) | ⏳ Pending (`route_verified=false`) |
| `claude` | ✅ | `--` positional (`argv`) | Prompt prefix | ✅ | ✅ (`FakeCore` + fake exe) | ⏳ Pending (`route_verified=false`) |
| `opencode` | ✅ | `--prompt` (`argv`) | Prompt prefix | ✅ | ✅ (`FakeCore` + fake exe) | ⏳ Pending (`route_verified=false`) |
| `codex` | ✅ | `--` positional (`argv`) | — | ❌ | ✅ (`FakeCore` + fake exe) | ⏳ Pending (`route_verified=false`) |
| `gemini` | ✅ | `--prompt-interactive` (`argv`) | — | ❌ | ✅ (`FakeCore` + fake exe) | ⏳ Pending (`route_verified=false`) |
| `hermes` | ✅ | `--query-file` (mode-`0600` file, `query_file`) | `--reasoning` | ❌ | ✅ (`FakeCore` + fake exe) | ⏳ Pending (`route_verified=false`) |
| `kilo` | ✅ | `--` positional (`argv`) | Prompt prefix | ❌ | ✅ (`FakeCore` + fake exe) | ⏳ Pending (`route_verified=false`) |

> **Prompt visibility & verification note**: In Core terminal metadata, `argv`-delivered prompts are visible in `terminal.list`/`terminal.get` `argv`, whereas `hermes` writes prompts to a private mode-`0600` file inside a mode-`0700` directory (`prompt_visibility="query_file"`). All 8 harnesses are verified against an isolated `FakeCore` Unix-socket server and fake executables; `route_verified` remains `false` until live-agent interactive verification is completed.

> **Pi LiteLLM proxy alias effort policy**: For Pi Core/CLI routes, LiteLLM proxy aliases are accepted via the standard `--thinking <low|medium|high|max>` flag (`--provider litellm --model <alias> --thinking <effort>`). This is CLI acceptance only: `certifies_bound` denotes the chosen CLI routing policy, not proof of proxy-side effort behavior; proxy-side effort behavior is unverified, `proxy_behavior_verified` remains `false`, and `route_verified=false` until live verification. Native Pi proxy aliases and non-Pi harnesses remain opaque/unverifiable for effort control.

[Back to documentation index](../README.md#documentation-index)
