# Ergo Core Skill Resources

- `skills/ergo/backends/core.md` is the Core-specific overlay; `skills/ergo/SKILL.md` links to it without overriding the shared pipeline.
- `load_ergo_core_overlay()` reads `skills/` from a source checkout or `herdr_master/_skills/` in an installed wheel. Keep the wheel `force-include` destination aligned with that package-relative path.
- Core guidance is capability-gated: preflight failures must not trigger a legacy Herdr or native fallback. The current `aihead core ergo` instructions/status/preflight surface remains intentionally fail-closed.
- Verified the focused Core resource/CLI tests and wheel load. Full-suite `uv run --extra dev pytest -q` passes (`185 passed, 3 skipped, 0 failed`); `uv run ruff check` on all branch-owned files passes with 0 new findings.
