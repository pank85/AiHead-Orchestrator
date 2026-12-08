---
id: config.general
kind: config
targets:
  - src/herdr_master/core/config.py
model: GeneralConfig
---

# GeneralConfig specification

Top-level session and integration behavior.

## Keys

| key | default | notes |
| --- | --- | --- |
| default_session | "default" | Herdr session used for new workspaces; never create isolated sessions |
| target_integration_branch | "develop" | branch the master integrates into |
| create_develop_if_missing | true | create the integration branch when absent |
| disallow_hard_reset | true | `git reset --hard` is forbidden while this is on |
