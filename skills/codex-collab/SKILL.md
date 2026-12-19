---
name: codex-collab
description: >-
  Proxy-mode multi-model collaboration pairing Gemini / Antigravity (user-facing architect,
  decision owner, and budget gatekeeper) with OpenAI Codex via the local `codex-bridge` MCP
  server (`codex app-server`) and hardened P1 Event Bridge. ONLY invoke Codex when the user
  explicitly requests GPT/Codex assistance, OR after asking the user and receiving explicit
  confirmation. Never call Codex unprompted or in unattended overnight/multi-wave loops.
---

# Codex Proxy Collaboration (`codex-collab` via `codex-bridge` MCP)

## Operating Model: User ↔ Gemini (Proxy) ↔ Codex (Execution Engine)

- **Gemini (Primary Session — Slim Control Plane, Sole Decision Maker, Auditor & Budget Gatekeeper)** owns human communication, architecture & planning, cross-wave invariants, line-by-line diff & receipt audits, concise summaries, and quick synchronous lookups/edits on `<= 1–2` small files without large reads/logs. Minimize unnecessary whole-file `read_file` and verbose `run_command` output in the primary session (prefer `git diff --stat`, targeted line ranges, and receipts; read full files when needed for architecture/correctness judgment).
- **Docs & Ordinary HTML Offload (`Gemini Helium (High)`)**: Delegate ordinary HTML (dashboards, interactive reports, visualizations) and long Markdown/summary docs directly to `Gemini Helium (High)` once raw numbers/receipts are locked; for slide-deck / presentation HTML, keep initial drafting on the primary agent and optionally use `Gemini Helium (High)` for a final-pass phrasing/layout polish. Always enforce a strict **Data-Lock Guardrail** (never alter, round, or invent verified numbers, SHAs, paths, or measured-vs-projected labels) and spot-check diffs.
- **Flash Subagents (`Model="flash"`, Strictly Gated `<= 5 min` Fast Path)** are restricted to closed-scope, read-only literal extraction, log grep, and fixed-schema mechanical checks (`<= 300s` total, `<= 30 lines` output, verifiable in `<= 30s`). Never let Flash subagents render correctness/sync/race verdicts, bottleneck attribution, or deployment control; circuit-break Flash for ~30 min after 2 consecutive failures. **Always prefix every Gemini subagent `Role`/`Name`/worker name with `<Model> <Effort>`** (e.g., `Flash Default Log Extractor`, `Pro High Independent Auditor`), and **always default to the latest available version** of each model family unless the user pins an older version.
- **Codex (`codex-bridge` MCP — Warm Persistent Threads + P1 Event Bridge)** handles multi-file engineering (`code` default `medium`, hardcore systems/concurrency `high`, mechanical follow-ups `warm low`) and targeted read-only audits (`review`/`brainstorm` `high` → `xhigh` after 2 inconclusive `high` passes) with internal nested subagents disabled (`multi_agent=false`). By default, `codex-bridge` resolves `"latest"` (or `"latest:<family>"`) dynamically via `model/list` (0 tokens).
- **Never dump raw, cryptic Codex logs onto the user.** Always inspect the actual diffs, `full_output_path` (`result.json` when truncated), and verification output, then report clearly in the user's language: what changed, what was verified, token/quota spent, and any decision needed.

---

## Interactive Configuration Helper (First-Run or On Request)

When the user asks to **configure, tune, or inspect `codex-bridge`** (or before their first Codex run if they want to customize settings):

1. Call `codex_status` (0 tokens) to inspect active `defaults` (`role_presets`, `resolved_role_models`, `max_weekly_quota_pct`, `max_weekly_delta_24h_pct`, `max_turn_blended_tokens`, `max_tool_calls_by_role`, `max_model_steps_by_role`, `max_wait_seconds`, `events_root`, `bridge_pid`, `auto_compact`, `config_path`).
2. Present the **recommended defaults** clearly in a compact table and ask the user whether to keep them or customize:
   - **Models & Effort**: `code` (`latest`, `medium`), `review` (`latest`, `high`), `brainstorm` (`latest`, `high`) — auto-resolves the newest available model from `model/list` (supports `latest:<family>` or any explicit pinned model ID)
   - **Quota & Budget Guardrails**: Weekly hard stop `80%`, rolling 24h delta cap `+30%`, per-turn blended ceiling `500,000`, zero silent paid-credit spend
   - **Anti-Loop Checkpoints**: `code` `200 steps / 300 tools`, `review/brainstorm` `120 steps / 200 tools`
   - **P1 Event Bridge & Timeout Safety**: Concurrent stdio `tools/call` dispatch, atomic `<events_dir>/000001.json` + untruncated `result.json` (SHA-256 verified), `codex_wait` capped at `150s` (safely under 180s MCP hard timeout)
   - **Warm Auto-Compact & 24h Auto-Archive Watchdog**: Auto-compact enabled (`40–52 min` idle window, `>= 200K` context tokens, 0 LLM orchestration tokens); next-day auto-archive (`1440 min` idle, `on_close=false`) keeps Codex Desktop sidebars clean for bridge-created threads while auto-unarchiving transparently on resume/fork (never touches user-created threads)
   - **Optional Local Fleet Monitor (`npu-top` / GPU cache)**: Disabled by default; enable for 0-token cluster availability in `codex_status` (`http://127.0.0.1:8788/api/agent/servers`) via `python scripts/setup.py --yes --enable-fleet-monitor`.
3. To apply user changes cleanly, either edit `codex_bridge.config.json` in the plugin root (or `$PLUGIN_DATA/codex_bridge.config.json`) or guide the user to run `python scripts/setup.py` (`./install.ps1` / `./install.sh`), then reload the plugin.

---

## Activation Gate & Anti-Burn Rules (Mandatory)

**Never invoke Codex silently, by default, or in unattended loops.**

1. **Per-Task / Per-Milestone Explicit Authorization**:
   - Invoke `codex_start` / `codex_fork_review` ONLY when the user explicitly requests Codex/GPT help, or after proposing it and getting explicit confirmation.
   - Never treat one approval as a blank check for unattended overnight or multi-wave loops.
2. **Hard Circuit Breakers (Physically Enforced Inside `codex-bridge` MCP)**:
   - **Service Tier Locked**: Always `"default"` (blocks `priority` / `ultrafast` multipliers unless explicitly approved).
   - **Weekly Quota Ceiling**: Hard stop at `>= 80%` (configurable).
   - **Rolling 24h Weekly Quota Delta Cap**: Hard stop at `>= +30%` within 24h (configurable).
   - **Zero Silent Paid-Credit Spend**: Hard stop on `100%` weekly/burst, `ordinaryUsageAllowed=false`, `spendControlReached=true`, or any `credits.balance` drop `> 0.01` within the same weekly window.
   - **Soft Wrap-Up Steer → Idempotent `turn/interrupt`**: Approaching per-turn ceilings (8 steps before cap, 90% tools, or 85% tokens), `codex-bridge` injects a single soft `turn/steer` asking Codex to wrap up cleanly. If still exceeded, it fires `turn/interrupt` (with a background grace timer advancing to `interrupt_timeout` even if nobody calls `codex_wait`), preserving the warm thread & Prompt Cache and returning `status="paused_by_guard"` with `guard_kind`:
     - **`guard_kind == "step_checkpoint"`**: Inspect `recent_actions` and repo state. If Codex is making genuine forward progress (not looping) and quota is healthy, **autonomously resume on the same warm `thread_id`** without blocking on user input. If looping, stop and report.
     - **`guard_kind == "hard_budget_stop"`**: Hard stop — report exact metrics to the user and require explicit approval before continuing.
3. **Forbidden Self-Bypass Flags**:
   - Unless the user explicitly requests that specific override in plain words, NEVER pass:
     - `override_24h_quota: true` (or raising `max_weekly_delta_24h_pct`)
     - `override_quota: true`
     - `allow_credit_spend: true`
     - `allow_elevated_tier: true`
     - `allow_xhigh: true` (`review`/`brainstorm` may auto-escalate to `xhigh` after 2 unsuccessful `high` attempts when `review_auto_xhigh=true`, still protected by quota/credit/token guards; `code` `xhigh` and `max`/`ultra` remain blocked without explicit user approval).

---

## Standard Proxy Workflow (Hardened P1 Event Bridge)

1. **Align with User (3–5 Plain Bullets)**:
   - Confirm goal, target files, chosen role/effort (`code`: `medium` default; `high` for hardcore low-level/concurrency/5+ file refactors; `warm low` for mechanical follow-ups), and optionally check quota via `codex_status` (0 tokens).
2. **Start or Reuse a Warm Thread (`codex_start`)**:
   - **User-Pinned Thread Priority**: If the user provided or created a `thread_id`, **always reuse that exact `thread_id`**.
   - **Agent Worker Threads**: Check `codex_status` → `reusable_threads`:
     - Same `cwd` / related work & `idle_minutes <= 50` (`reuse_warm`): **pass the existing `thread_id`** to preserve Prompt Cache.
     - `idle_minutes > 60` (`kv_likely_expired_open_fresh`) or `last_context_tokens >= 250K` when pivoting topics: **start a fresh thread**.
     - Idle threads at `40–52 min` with `>= 200K` context are automatically compacted while warm by the local Python watchdog (`thread/compact/start`, 0 LLM orchestration cost).
   - **High-Precision Brief**: Include exact file paths, line ranges, key signatures, invariants, verification commands, and a default `<= 30`-line return summary contract (write long analysis/logs to disk for on-demand reading) so Codex owns `Implement → Run → Verify → Self-Fix` end-to-end.
3. **Zero-Polling Async Wakeup (Recommended for Long Turns)**:
   - Pass `wait_seconds=5` to `codex_start` to return quickly with `thread_id`, `turn_id`, `watch_key`, `events_dir`, `instance_id`, `bridge_pid`, and `event_seq`.
   - If `status == "in_progress"`, spawn the 0-token local watcher as a background command (`WaitMsBeforeAsync=500`):
     ```bash
     python -B <plugin_root>/scripts/watch_codex_turn.py \
       --watch-dir <events_dir> --watch-key <watch_key> \
       --instance-id <instance_id> --thread-id <thread_id> --turn-id <turn_id> \
       --after-seq <event_seq> --bridge-pid <bridge_pid>
     ```
   - End your turn and sleep cleanly until notified (do not invent fake parallel chores just to stay busy).
   - On wakeup, verify exit code (`0` = event delivered, `2` = `bridge_exited`, `3` = `reconciliation_required`, `124` = `watch_timeout`) and call `codex_poll(thread_id=..., turn_id=..., detail="full")` for the authoritative state. If `agent_message_truncated=true`, read the complete untruncated `result.json` at `full_output_path`.
4. **Synchronous Waiting & Two-Way Interactions**:
   - If waiting synchronously with `codex_wait(thread_id=...)`, **omit `wait_seconds`** so the adaptive window (`120s → 150s`, safely under 180s MCP timeouts) applies automatically.
   - `codex_steer` injects mid-turn corrections without restarting the thread.
   - `status == "needs_user_response"` → translate Codex's question/approval request clearly for the user, then forward their decision via `codex_respond` (supports optional `request_id` for queued requests and reports `delivery_unknown` on transport failure so you can reconcile before retrying).
   - `status == "protocol_error"` → inspect `error.raw_status` and reconcile via `codex_poll` / repo state before continuing.
   - `status == "paused_by_guard"` → handle `step_checkpoint` vs `hard_budget_stop` per the rules above.
   - `status == "blocked"` → report the exact circuit-breaker reason and stop.
5. **Diff Audit & Targeted Second Opinion**:
   - Handle routine diff reviews and summaries directly in Gemini.
   - Use `codex_fork_review` (strictly `read-only`, preserves parent coding thread) or `codex_start(role="brainstorm", ...)` specifically for **targeted hard-problem breakthroughs** (start at `high`; escalate to `xhigh` if 2 `high` attempts do not converge).
6. **Close Completed Threads (`codex_close`)**:
   - Call `codex_close(thread_id=...)` when a task is completely finished and verified to release `app-server` memory (by default leaves bridge-created threads visible for 24h until the next-day auto-archive sweep; pass `archive=true` to archive immediately).

---

## Swarm + Codex Bridge Integration (Single-Entry Coordinator Pattern)

**One-Liner Preset — `/swarm codex-bridge <task>` or `/swarm @[plugin:codex-bridge] <task>`**:
When the user starts a message with `/swarm codex-bridge <task>` or `/swarm @[plugin:codex-bridge] <task>`, treat it as explicit activation of `/swarm` **AND explicit per-wave authorization to invoke Codex** (no extra confirmation round needed). Launch both lanes in parallel on turn 1:
- **Long-horizon / remote / build-debug mainline** → Coordinator dispatches Codex **`medium`** (auto-escalate to **`high`** for hardcore low-level/concurrency/root-cause) via P1 Event Bridge.
- **Short-range / local parallelizable subtasks** → Coordinator spawns **`Gemini Helium (High)`** Swarm workers (`workspace: "share"` for single-repo roots; `workspace: "inherit"` + explicit subdir/`git worktree` for multi-repo roots; optionally 1 read-only flagship worker for adversarial review).
- After verification & merge, automatically `kill` temporary workers, `codex_close` ephemeral threads, post `[done]` on the board, and summarize for the user.

| Layer | Role | Ownership & Guardrails |
| :--- | :--- | :--- |
| **Coordinator** (sole `codex-bridge` caller) | Primary Gemini session | Sole caller of `codex_*`; enforces weekly/24h quota caps (`80%` / `+30%`), per-wave authorization, shared compute locks, and final merge/acceptance. |
| **Swarm Workers** (`codex_*` blocked by `scripts/pre_tool_guard.py`) | `Gemini Helium (High)` (parallel local coding/UTs/docs) or flagship read-only reviewer | Stay in isolated workspace (`share` or explicit subdir/worktree); include in every worker `brief`: `"Do NOT call codex_* tools directly; post @coordinator on the board if Codex escalation is needed."` |

---

## Default Role Presets

| Role | Default Model | Default Effort | Sandbox | Typical Use |
| :--- | :--- | :--- | :--- | :--- |
| `code` | `latest` (auto-resolved via `model/list`, fallback `~/.codex/config.toml`) | `medium` (`high` for hardcore low-level/concurrency; `warm low` for mechanical follow-ups) | `workspace-write` | Heavy multi-file implementation & self-fixing test loops |
| `review` | `latest` (auto-resolved via `model/list`, fallback `~/.codex/config.toml`) | `high` (`xhigh` after 2 failed `high` attempts) | `read-only` | Forked read-only audit via `codex_fork_review` |
| `brainstorm` | `latest` (auto-resolved via `model/list`, fallback `~/.codex/config.toml`) | `high` (`xhigh` after 2 failed `high` attempts) | `read-only` | Deep root-cause analysis on hard bugs or perf gaps |
