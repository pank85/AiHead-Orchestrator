# Pi model discovery

- Setup probes `pi --list-models` lazily and parses its whitespace-delimited table. The Pi parser excludes the `litellm` provider deliberately.
- On 2026-11-26, Pi listed 117 models locally; `discover_harness_models("pi")` returned 81 after filtering LiteLLM.
- Restricted model-picker scopes skip live discovery; the Available screen triggers discovery for the selected harness. A failed probe is cached for the rest of the setup session.
