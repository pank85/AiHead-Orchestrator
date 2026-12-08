---
id: config.tui
kind: config
targets:
  - src/herdr_master/core/config.py
model: TUIConfig
---

# TUIConfig specification

Rendering settings for the interactive interface.

## Keys

| key | default | notes |
| --- | --- | --- |
| refresh_rate_ms | 250 | screen refresh interval in milliseconds |
| theme | "dark" | color theme name |
| stream_buffer_lines | 1000 | retained output lines per stream |
