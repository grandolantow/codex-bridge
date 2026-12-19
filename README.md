<p align="center">
  <img src="assets/logo.svg" width="96" height="96" alt="Codex Bridge Logo" />
</p>

<h1 align="center">codex-bridge</h1>

<p align="center">
  <strong>Budget-guarded local MCP bridge connecting Gemini (Antigravity &amp; Gemini CLI) to OpenAI Codex <code>app-server</code>.</strong>
</p>

<p align="center">
  <a href="README.md">English</a> · <a href="README.zh-CN.md">简体中文</a>
</p>

---

## Why `codex-bridge`?

Pairing **Gemini** (strong long-context planning, diff auditing, and clear human communication) with **OpenAI Codex** (fast multi-file execution and self-fixing test loops) is a superpower — until naive `codex exec` wrappers silently burn through your weekly quota and paid credits overnight.

`codex-bridge` solves this at the protocol layer by talking directly to `codex app-server --stdio` over a **zero-dependency Python MCP server**:

- **Warm Persistent Threads (~95%–99% Prompt Cache Hit)**: Reuses live threads instead of cold-starting `codex exec` on every turn, and surfaces `reusable_threads` with 50-minute KV TTL guidance.
- **Hard Physical Circuit Breakers (Pre-Flight + Mid-Turn)**:
  - Locks `service_tier="default"` (prevents accidental `priority` / `ultrafast` multipliers).
  - Hard-blocks at configurable **weekly quota ceiling** (default `80%`) and **rolling 24h weekly quota delta** (default `+30%`).
  - **Zero Silent Paid-Credit Drain**: Blocks immediately on `100%` weekly/burst exhaustion, `ordinaryUsageAllowed=false`, `spendControlReached=true`, or any `credits.balance` drop `> 0.01`.
  - **Soft Wrap-Up Steer → Idempotent `turn/interrupt`**: Injects a graceful wrap-up notice before hitting step/tool/token ceilings, then interrupts cleanly while preserving the warm thread and Prompt Cache.
- **Step Checkpoints vs. Hard Budget Stops**: Distinguishes anti-loop `step_checkpoint` pauses (where Gemini can inspect progress and autonomously resume) from `hard_budget_stop` pauses (which require explicit user approval).
- **Pre-Expiration Warm Auto-Compact & 24h Auto-Archive Watchdog (0 LLM Orchestration Cost)**: Pure-Python timer that automatically runs `thread/compact/start` when a large thread (`>= 200K` context) has been idle for `40–52 min`, and automatically archives bridge-created threads after `24h` (next day, surviving restarts via read-only `state_5.sqlite` cross-check; never touches user-created Codex Desktop threads) while transparently auto-unarchiving on `codex_start` / `codex_fork_review`.
- **`/swarm` Single-Entry Coordinator Pattern & One-Liner Preset**: Bundled `hooks.json` + `scripts/pre_tool_guard.py` physically prevents Swarm Workers from invoking `codex_*` directly (routing escalations through `@coordinator` on the shared board) so Codex quota and shared locks stay centralized. Supports the one-liner `/swarm codex-bridge <task>` (or `/swarm @[plugin:codex-bridge] <task>`) to launch long/heavy Codex work and fast parallel `Gemini Helium (High)` workers concurrently on Turn 1.
- **Docs & Ordinary HTML Offload**: `AGENTS.md` and `SKILL.md` route ordinary HTML dashboards/reports and long Markdown docs to `Gemini Helium (High)` (with a strict data-lock guardrail so verified metrics never drift), while keeping presentation/slide-deck HTML drafting on the primary agent with optional final-pass polish.
- **Hardened P1 Event Bridge (Zero-Polling Async Wakeup + Full Untruncated Output)**:
  - Atomic turn event files (`<events_dir>/000001.json`) + bundled 0-token background watcher (`scripts/watch_codex_turn.py`) turn Codex completions, user-input prompts, and guard pauses into native push wakeups with zero LLM polling.
  - Full untruncated `agent_message` & `diff` persisted atomically to `<events_dir>/result.json` with SHA-256 checksum (`full_output_path`, `agent_message_truncated`), fail-closed terminal status allowlist (`protocol_error`), FIFO transactional `codex_respond(request_id=...)`, and background `interrupt_timeout` timer.
  - Concurrent `tools/call` stdio dispatch prevents a blocking `codex_wait` from head-of-line blocking `codex_poll`, `codex_status`, `codex_steer`, or `codex_interrupt`.
- **Dynamic Backoff `codex_wait`**: Escalates wait windows (`120s → 150s`, safely below 180s MCP hard timeouts) while waking instantaneously on completion, user-input prompt, or guardrail trigger.
- **Two-Way Interaction & Read-Only Forked Review**: Supports mid-turn `codex_steer`, `codex_respond` for approvals/questions, and `codex_fork_review` to fork a coding thread into a strictly `read-only` audit thread without polluting the parent thread.
- **Optional 0-Token Local Fleet Monitor (`npu-top` / GPU Cache)**: Opt-in `fleet_monitor` integrates with an existing `npu-top` daemon OR our bundled zero-dependency `scripts/fleet_monitor_server.py` (`GET /api/agent/servers` on `127.0.0.1:8788`, bypassing `HTTP_PROXY`), so agents check Ascend NPU / NVIDIA GPU cluster availability with 0 LLM tokens instead of spamming SSH `npu-smi`/`nvidia-smi` polls.
- **Zero Dependencies & Cross-Platform**: Python 3.10+ stdlib only. Works on **Windows** (with Win32 Job Object `KILL_ON_JOB_CLOSE` + unelevated sandbox + npm shim auto-resolution), **macOS**, and **Linux**.

---

## Architecture

```text
User  <--->  Gemini (Antigravity / Gemini CLI)
                │  Architect · Diff Auditor · Budget Gatekeeper
                │  (MCP stdio JSON-RPC 2.0)
                ▼
        server/codex_bridge_mcp.py   (0 external deps, concurrent stdio)
          ├── Quota / 24h Delta / Credit Drain Circuit Breakers
          ├── Step/Tool/Token Soft Steer & Mid-Turn turn/interrupt
          ├── Hardened P1 Event Bridge (.codex_bridge_events/ + result.json)
          ├── Warm Auto-Compact Watchdog (40–52m idle, >=200K ctx)
          └── Local Usage Ledger (.codex_bridge_ledger.jsonl)
                │  (JSON-RPC stdio)
                ▼
        codex app-server --stdio  (Warm Persistent Threads)
          ├── code role        (workspace-write, default: medium)
          └── review/brainstorm (read-only, default: high)
```

---

## Prerequisites

1. **Python 3.10+**
2. **OpenAI Codex CLI** installed and logged in:
   ```bash
   npm install -g @openai/codex
   codex login
   codex --version
   ```
3. **Antigravity** (native Plugin) or **Gemini CLI** (or any MCP-compatible client).

---

## Quick Start (Interactive Setup Recommended)

Clone the repository and run the interactive installer. It auto-detects Python and Codex CLI, **displays the recommended configuration**, lets you accept or customize every parameter, and installs directly into your chosen target:

### Windows (PowerShell)
```powershell
git clone https://github.com/grandolantow/codex-bridge.git
cd codex-bridge
.\install.ps1
```

### macOS / Linux
```bash
git clone https://github.com/grandolantow/codex-bridge.git
cd codex-bridge
chmod +x install.sh
./install.sh
```

Non-interactive installation (accept recommended defaults immediately — ideal for agent one-click install):
```bash
python3 scripts/setup.py --yes --target antigravity-global
# Other targets: antigravity-workspace, gemini-cli, in-place

# One-click install WITH local cached fleet monitor (auto-detects `npu-top` or sets up built-in `fleet_monitor_server.py`):
python3 scripts/setup.py --yes --target antigravity-global --enable-fleet-monitor --fleet-url http://127.0.0.1:8788
```

### Manual Installation Options

#### Option A: Antigravity Global Plugin (Recommended)
Clone directly into `~/.gemini/config/plugins/codex-bridge` (or run `install.ps1` / `install.sh` and choose target `1`):
```bash
git clone https://github.com/grandolantow/codex-bridge.git ~/.gemini/config/plugins/codex-bridge
```
Then open **Antigravity → Customizations → Plugins** and verify **Codex Bridge** is enabled.

> **Windows note**: The default committed `mcp_config.json` uses `"command": "python3"`. Running `.\install.ps1` automatically writes your exact Windows `python.exe` path into the installed plugin's `mcp_config.json`.

#### Option B: Antigravity Workspace Plugin (Per-Project)
Run `python3 scripts/setup.py --target antigravity-workspace --workspace /path/to/your/project` to install under `<project>/.agents/plugins/codex-bridge/`.

#### Option C: Gemini CLI
Run `python3 scripts/setup.py --target gemini-cli`, which registers `codex-bridge` in `~/.gemini/settings.json`.
Or manually add to `~/.gemini/settings.json`:
```json
{
  "mcpServers": {
    "codex-bridge": {
      "command": "python3",
      "args": ["-u", "/absolute/path/to/codex-bridge/server/codex_bridge_mcp.py"],
      "env": {
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1"
      }
    }
  }
}
```
You can also inspect `gemini-extension.json` if installing as a Gemini CLI extension.

### Verify Installation (0 Tokens)
Ask Gemini:
> "Check my Codex quota and active bridge config with `codex_status`."

---

## Recommended Configuration & Customization

Configuration precedence (highest to lowest):
1. Per-call MCP tool arguments
2. Environment variables (`CODEX_BRIDGE_*`)
3. `codex_bridge.config.json` (in `$CODEX_BRIDGE_CONFIG`, `$PLUGIN_DATA/codex_bridge.config.json`, or `<plugin_root>/codex_bridge.config.json`)
4. Built-in recommended defaults (see [`config.example.json`](config.example.json))

| Setting | Recommended Default | Env Override | Purpose |
| :--- | :--- | :--- | :--- |
| `roles.code.model` / `effort` | `"latest"` (auto-resolve newest via `model/list`) / `medium` | `CODEX_BRIDGE_CODE_MODEL` / `_EFFORT` | Primary heavy coding role (`workspace-write`); supports `latest:<family>` or explicit ID |
| `roles.review.model` / `effort` | `"latest"` / `high` | `CODEX_BRIDGE_REVIEW_MODEL` / `_EFFORT` | Forked `read-only` audit role |
| `roles.brainstorm.model` / `effort` | `"latest"` / `high` | `CODEX_BRIDGE_BRAINSTORM_MODEL` / `_EFFORT` | Targeted deep root-cause role (`read-only`) |
| `limits.max_weekly_quota_pct` | `80.0` | `CODEX_BRIDGE_MAX_WEEKLY_QUOTA_PCT` | Hard weekly quota stop (%) |
| `limits.max_weekly_delta_24h_pct` | `20.0` | `CODEX_BRIDGE_MAX_WEEKLY_DELTA_24H_PCT` | Rolling 24h weekly quota delta cap (%) |
| `limits.max_turn_blended_tokens` | `500000` | `CODEX_BRIDGE_MAX_TURN_BLENDED_TOKENS` | Per-turn uncached+output token ceiling |
| `limits.max_model_steps_by_role` | `code: 200`, `review/brainstorm: 120` | *(config JSON)* | Anti-loop step checkpoint |
| `limits.max_tool_calls_by_role` | `code: 300`, `review/brainstorm: 200` | *(config JSON)* | Anti-loop tool-call checkpoint |
| `limits.review_auto_xhigh` | `true` | `CODEX_BRIDGE_REVIEW_AUTO_XHIGH` | Allow `review`/`brainstorm` to escalate to `xhigh` on hard bugs |
| `disable_multi_agent` | `true` | `CODEX_BRIDGE_DISABLE_MULTI_AGENT` | Disable Codex internal nested subagents |
| `auto_compact.enabled` | `true` (`40–52m`, `>=200K`) | `CODEX_BRIDGE_AUTO_COMPACT` | Warm pre-expiration auto-compact watchdog |
| `fleet_monitor.enabled` / `url` | `false` / `http://127.0.0.1:8788` | `CODEX_BRIDGE_FLEET_URL` / `_ENABLED` | Optional 0-token local `npu-top` / GPU cache monitor (`GET /api/agent/servers`) |

#### Optional: 0-Token Cluster Fleet Monitor (`npu-top` / Built-in Server)

If you work on remote Ascend NPU or NVIDIA GPU servers and want to stop agents from burning tokens on repeated SSH `npu-smi` / `nvidia-smi` polls:

1. Run one-click setup with `--enable-fleet-monitor`:
   ```bash
   python3 scripts/setup.py --yes --target antigravity-global --enable-fleet-monitor
   ```
   The installer automatically detects if `npu-top` is already installed; otherwise it generates a ready-to-run launcher (`start_fleet_monitor.cmd` / `start_fleet_monitor.sh`) backed by the bundled zero-dependency [`scripts/fleet_monitor_server.py`](scripts/fleet_monitor_server.py) (edit `fleet_hosts.json` from [`fleet_hosts.example.json`](fleet_hosts.example.json)).
2. Start the background daemon (`./start_fleet_monitor.sh` or `start_fleet_monitor.cmd`).
3. `codex_status` now returns a compact `fleet_monitor` summary with 0 tokens (automatically bypassing `HTTP_PROXY` for `127.0.0.1`), and Codex receives efficiency instructions to prefer the cached monitor over raw SSH polling.

You can re-run `python3 scripts/setup.py` at any time — or simply ask Gemini *"Help me customize codex-bridge models and quota guardrails"* — to adjust these interactively.

---

## Exposed MCP Tools

| Tool | Cost | Description |
| :--- | :--- | :--- |
| `codex_status` | **0 tokens** | Live weekly/burst quota, paid credits balance, rolling 24h delta, active config, active threads, and `reusable_threads` KV TTL hints. |
| `codex_start` | Codex turn | Start or resume a warm persistent thread (`code` / `review` / `brainstorm`) with full pre-flight & mid-turn circuit breakers. |
| `codex_wait` | 0 tokens | Wait on an active turn with dynamic adaptive backoff (`120s → 150s`, strictly under 180s MCP hard timeout); wakes instantaneously on events. |
| `codex_poll` | **0 tokens** | Non-blocking authoritative state read (`minimal` or `full`, with stale `turn_id` detection and `full_output_path` to untruncated `result.json`). |
| `codex_steer` | Same turn | Inject mid-turn steering instructions without restarting the thread. |
| `codex_respond` | Same turn | Reply to pending approval or `requestUserInput` prompts from Codex (supports optional `request_id` and transactional delivery reporting). |
| `codex_fork_review` | Codex turn | Fork an existing warm thread into a strictly `read-only` review thread without polluting the parent thread. |
| `codex_interrupt` | 0 tokens | Idempotently interrupt a running turn while keeping the warm thread & Prompt Cache intact. |
| `codex_close` | 0 tokens | Unsubscribe and release a completed thread to free `app-server` memory. |

---

## Development & Testing

Run the full offline unit test suite (0 Codex tokens, cross-platform):

```bash
python3 tests/test_codex_bridge.py -v
python3 tests/test_event_bridge.py -v
```

---

## Troubleshooting

- **`Codex CLI ('codex') was not found on PATH`**: Install `@openai/codex` globally, or set `CODEX_BRIDGE_CMD_JSON` in `mcp_config.json` (e.g. `["/path/to/node", "/path/to/@openai/codex/bin/codex.js"]`). Running `scripts/setup.py` handles Windows `.cmd`/`.ps1` shims automatically.
- **`BLOCKED (Quota Unknown / Fail-Closed)`**: Run `codex login` in your terminal to ensure your Codex CLI session is authenticated, then re-check with `codex_status`.
- **Where is usage history stored?**: Locally in `$PLUGIN_DATA/codex_bridge_ledger.jsonl` (or `.codex_bridge_ledger.jsonl` inside the plugin directory, gitignored). Nothing is sent anywhere except your local `codex app-server`.

---

## License

[MIT](LICENSE)
