# Project orientation

Start with the repository `README.md` for the project purpose, setup, architecture, and verification commands. Inspect the relevant code and existing tests before changing behavior. Follow any more-specific `AGENTS.md` instructions in the affected directories.

## Runtime Backend (Core-Only)

This repository targets **Herdr Core (`hc`) only**. The legacy non-Core Herdr TUI backend (`HerdrPolicy`, `describe_herdr_agent`, `--backend herdr` / `--backend legacy`, and `launch_ai_head`) has been removed as a breaking change; `--backend` must be `core` (the default). Retain the `herdr_master` package/import name, `~/.herdr-master/` state/config directory, `hc`/Core transport, and `ModelsConfig.harnesses.herdr` / `available.herdr` allowlist identifiers.
