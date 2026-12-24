# CLI, Local Install & Configuration Reference

## Local CLI Install (Without Docker)

```bash
git clone https://github.com/pank85/AiHead-Orchestrator.git
cd AiHead-Orchestrator

# Install editable via uv (recommended)
uv venv
source .venv/bin/activate
uv pip install -e .

# Install all 5 canonical skills (/aihead, /ergo, /orchestration, /council, /herdr-master)
# across detected harnesses (agy, pi, claude, opencode, hermes, codex, kilo)
aihead install

# Open the unified interactive setup TUI
aihead --setup
```

Inside `aihead --setup`:
- **`[6] Available`**: Toggle the models you want to allow per harness (`agy` effort variants are grouped into one row per base model), set each harness's **Billing Tier** (`api` / `subscription` / `free`), press **`T`** on a model to assign its worker tier (Cheap/Fast, Everyday, Frontier, or Auto), press **`E`** to evaluate all unrated models live, and press **`V`** on any model to inspect its full rating breakdown.
- **`[1] aihead`**: Enable **Automode = true** and choose your default **Routing Profile** (`balanced` | `quality` | `fast` | `frugal`).
- **`[2] ergo` / `[3] orchestration`**: Choose **Worker Mode** (`inherit` | `balanced` | `quality` | `fast` | `frugal`) — no manual worker lists required.
- **`[7] Harnesses`**: See every supported harness with its `[installed]` / `[not installed]` status and switch it **on/off** (`[models.harnesses]`); disabled harnesses are excluded from model and worker selection, route validation, and controlled dispatch.
- Press **`S`** to save atomically to the config file shown in the header (saving keeps the TUI open); press **`Q`** to quit.

### 3. Evaluate Models & Test Smart Routing from CLI

See [model evaluation and routing](model-evaluation.md).

### 4. Launch Autonomous AiHead

```bash
# Attach to an existing AiHead or launch in a Herdr workspace
aihead

# Launch with an immediate objective and force automode on for this session
aihead --automode --task "Refactor auth token refresh and add integration tests"
```

## Web Cockpit (Optional, Herdr Core)

The Web Cockpit is completely optional: AiHead-Orchestrator works standalone via CLI, Herdr Core, or Ovis without it, and the cockpit requires zero extra Python or Node dependencies. Its six browser tabs are Terminals (with xterm.js and image paste), Inbox, Plans, Skills, Settings, and Persona.

For a quick local launch, run `aihead cockpit`. For a permanent service with Bitwarden TOTP and an Nginx HTTPS reverse proxy, install the package as above, verify `hc server status`, and configure authentication before starting the loopback-only service:

```bash
aihead cockpit auth setup-totp
aihead cockpit service install --host 127.0.0.1 --port 7420 --public-origin https://cockpit.example.com
aihead cockpit service start
```

Replace the origin with your HTTPS address.

See the [Docker quick start](../README.md#install-with-docker).

## CLI Reference

### Core AiHead Entrypoints
> **Breaking change — Core-only backend:** The legacy non-Core Herdr TUI backend (`--backend herdr`, `--backend legacy`, `launch_ai_head`, and subcommands `head`, `pipeline`, `tui`, `workspace`, `aihead-cli`, `setup`, `aihead-setup`) has been removed. `--backend` defaults to and must be `core` (via `hc`). The `herdr_master` package name, `~/.herdr-master/` state directory, and `models.available.herdr` / `models.harnesses.herdr` allowlist keys remain unchanged.

```bash
aihead                                    # Ensure/launch Core AiHead via hc (default --backend core)
aihead --task "<objective>"               # Launch Core AiHead with an initial objective
aihead --automode / --no-automode         # Launch-time override of ai_head.automode
aihead --merge-requests / --no-merge-requests  # Launch-time override of ai_head.use_merge_requests
aihead --backend core ergo "<intent>"     # Dispatch /ergo via Herdr Core (supports role pins)
aihead --ergo "<intent>"                  # Dispatch /ergo via Herdr Core
aihead --orchestration "<intent>"         # Dispatch /orchestration (native-capable hosts)
aihead --council "<intent>"               # Dispatch /council deliberation via Herdr Core
aihead --herdr-master                     # Dispatch /herdr-master multi-job coordinator via Herdr Core
aihead triage --task "<req>" [--profile balanced|quality|fast|frugal] [--dry-run] [--json]
```

### Catalog, Evaluation & Routing Commands
```bash
# Incremental model evaluation & rating management
aihead catalog evaluate [--project PATH] [--harness KIND] [--refresh] [--force] [--max-age DAYS] [--probe] [--no-llm] [--evaluator SLUG] [--dry-run] [--json]
aihead catalog ratings  [--project PATH] [--harness KIND] [--json]
aihead catalog rate     --binding <harness:model> [--intelligence N] [--coding N] [--agentic N] [--speed N] [--cost-efficiency N] [--context-handling N] [--billing-tier free|subscription|api] [--worker-tier 1|2|3 | --clear-worker-tier-override] [--clear-override] [--notes TEXT]

# Allowlist inspection (includes ratings & unrated_models)
aihead catalog available [--project PATH] [--json]

# Two-stage triage & deterministic route validation
aihead catalog triage-models  [--harness HOST] [--project PATH] [--profile MODE] [--json]
aihead catalog validate-route --from-json <PATH|-> [--project PATH] [--backend core] [--json]
aihead catalog validate-worker --from-json <PATH|-> [--project PATH] [--json]   # worker preflight; launch only its descriptor

# Squad & agent launch resolution (with dynamic rated worker pool)
aihead catalog squad [--mode core|native] [--harness HOST] [--worker-mode inherit|balanced|quality|fast|frugal] [--project PATH] [--models "..."] [--write-snapshot /abs/squad.toml] [--json]
aihead catalog agent --binding <harness:model[:effort]> --role <role> [--mode core|native] [--json]
aihead catalog show [--json]
```

### Skill Management
```bash
aihead install          # Alias for `aihead skills install`
aihead skills list      # Inspect symlink/composed status across all harnesses
aihead skills remove    # Cleanly remove managed skill links
```

---

## Configuration Reference (`.herdr-master.toml`)

```toml
[general]
default_session = "default"
target_integration_branch = "develop"
create_develop_if_missing = true
disallow_hard_reset = true

[ai_head]
enabled = true
automode = true                         # Enable autonomous triage & rated squad composition
use_merge_requests = true               # Default: MR/PR only; false permits an authorized, reviewed merge
routing_profile = "balanced"            # balanced | quality | fast | frugal
autonomy = "routine"                    # routine (autonomous) | ask (confirm before dispatch)
brief_before_action = true
split = true
dangerously_skip_permissions = true
lesson_paths = ["~/.herdr-master/lessons"]

[ai_head.binding]
kind = "pi"
model = "openai/gpt-6.1-sol"
effort = "high"

[models.available.herdr]
agy = ["gemini-4-hydrogen-low", "gemini-4-neon-medium", "gemini-4-neon-high", "claude-opus-5-5-high"]
pi = ["openai/gpt-6.1-sol", "xai/grok-4.7", "openai/gpt-6-luna"]
claude = ["opus", "sonnet", "haiku"]
kilo = ["kilo/kilo-auto/free", "openai/gpt-6.1-terra"]

[models.available.native]
agy = ["flash_lite", "flash", "pro"]

[models.evaluation]
cache_ttl_hours = 24
max_age_days = 30

[models.evaluation.billing]
agy = "subscription"
claude = "subscription"
pi = "api"
kilo = "free"

# Populated automatically by `aihead catalog evaluate` (inherited from ~/.herdr-master.toml)
[models.ratings.pi."openai/gpt-6.1-sol"]
intelligence = 93
coding = 94
agentic = 93
speed = 74
cost_efficiency = 73
context_handling = 96
family = "openai"
billing_tier = "api"
context_window = 1050000
supports_reasoning = true
supported_efforts = ["low", "medium", "high", "max"]
recommended_roles = ["scout", "direct", "coder", "architect", "reviewer", "council", "router"]
source = "models_dev+harness_eval"
confidence = "medium"
manual_override = false

[ergo]
coordinator = "agy:gemini-4-neon-low"
worker_mode = "inherit"                 # inherit | balanced | quality | fast | frugal

[orchestration]
harness = "agy"
agy_mode = "swarm"                      # subagents (tier IDs) | swarm (exact agy slugs)
worker_mode = "inherit"                 # Architect picks workers from active harness Available models only
scout_model = "gemini-4-hydrogen-low"
architect_model = "gemini-4-neon-high"
reviewer_model = "claude-opus-5-5-high"

[council]
coordinator = "pi:openai/gpt-6.1-sol:high"
scout = "agy:gemini-4-hydrogen-low"

[[council.members]]
label = "council-1"
binding = "pi:openai/gpt-6.1-sol:high"
enabled = true

[[council.members]]
label = "council-2"
binding = "agy:claude-opus-5-5-high"
enabled = true
```

---

## Testing & Verification

```bash
# Lint with Ruff
uv run ruff check .

# Run Web Cockpit tests
uv run --extra dev pytest tests/test_cockpit_*.py

# Run Model Evaluation, Dynamic Worker, and Triage test suites
uv run --extra dev pytest tests/test_ratings_and_triage.py tests/test_core_triage_and_squad.py

# Run full test suite
uv run --extra dev pytest
```

[Back to documentation index](../README.md#documentation-index)
