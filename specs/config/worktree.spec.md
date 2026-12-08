---
id: config.worktree
kind: config
targets:
  - src/herdr_master/core/config.py
model: WorktreeConfig
---

# WorktreeConfig specification

Where and how job worktrees are created.

## Keys

| key | default | notes |
| --- | --- | --- |
| base_directory | ".herdr-worktrees" | directory holding isolated worktrees |
| naming_template | "herdm/{job_name}-{timestamp}" | worktree/branch naming pattern |
| auto_clean_on_success | true | remove the worktree after a successful job lands |
