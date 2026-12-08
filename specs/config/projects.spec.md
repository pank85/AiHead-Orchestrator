---
id: config.projects
kind: config
targets:
  - src/herdr_master/core/config.py
model: ProjectsConfig
---

# ProjectsConfig specification

Project discovery and favorites for the workspace UI.

## Keys

| key | default | notes |
| --- | --- | --- |
| default_folder | null | default project folder when none is selected |
| favorites | - | list of favorite project entries (nested `FavoriteProject` list) |
