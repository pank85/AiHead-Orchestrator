---
id: config.ergo
kind: config
targets:
  - src/herdr_master/core/config.py
model: ErgoConfig
---

# ErgoConfig specification

Bindings for the multi-harness `/ergo` pipeline.

## Keys

| key | default | notes |
| --- | --- | --- |
| coordinator | null | coordinator pane binding; falls back to the Scout binding when unset |
| worker_mode | "inherit" | worker pool mode (`inherit`, `balanced`, `quality`, `fast`, `frugal`) |
