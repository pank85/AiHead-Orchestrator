---
id: config.stt
kind: config
targets:
  - src/herdr_master/core/config.py
model: STTConfig
---

# STTConfig specification

Speech-to-text settings for the Web Cockpit (`[stt]` in `.herdr-master.toml`).
API keys are rejected from TOML and must be supplied through environment
variables (`AIHEAD_STT_API_KEY` or `STT_API_KEY`) or the write-only Cockpit
secrets store (`stt_secrets.json`).

## Keys

| key | default | notes |
| --- | --- | --- |
| enabled | false | enable Web Cockpit voice input |
| provider | "auto" | `"auto"`, `"wyoming"`, or `"openai"` |
| uri | "tcp://127.0.0.1:10300" | `tcp://` Wyoming or `http(s)://` OpenAI-compatible endpoint |
| model | "whisper-1" | model identifier for OpenAI-compatible STT |
| language | "auto" | ISO language code or `"auto"` |
| allowed_languages | [] | optional language restriction list (Wyoming / ha-faster-whisper) |
| timeout_seconds | 60.0 | upstream transcription request timeout in seconds |
| max_seconds | 120 | maximum recording duration in seconds |
| auto_send | false | send transcript directly to active terminal instead of inserting |

## Environment overrides

`AIHEAD_STT_URI`, `AIHEAD_STT_MODEL`, `AIHEAD_STT_LANGUAGE` override the
corresponding runtime fields without mutating `.herdr-master.toml`.
`AIHEAD_STT_API_KEY` (with fallback `STT_API_KEY`) takes precedence over
`stt_secrets.json`.
