---
id: config.models
kind: config
targets:
  - src/herdr_master/core/config.py
model: ModelsConfig
---

# ModelsConfig specification

Model discovery, allowlists, ratings, and evaluation settings. Empty values mean
"fall back to catalog defaults", except an explicit empty allowlist which means
"no model permitted".

## Keys

| key | default | notes |
| --- | --- | --- |
| default_squad | null | saved squad; overrides catalog defaults when set |
| worker_pool | null | explicit worker shortlist override |
| available | null | per-mode/per-harness allowlists (`[models.available.herdr]`, `[models.available.core]`) |
| evaluation | null | evaluation toggles for new models |
| ratings | null | per-model capability/cost ratings |
| harnesses | - | per-harness enable/disable switches from `aihead --setup` |
