# Multi-Model Collaboration & Codex Bridge Discipline

1. **Explicit Authorization Gate for Codex**:
   - Only invoke `codex_start` / `codex_fork_review` when the user explicitly requests Codex / GPT assistance, or after asking the user and receiving explicit confirmation.
   - Never invoke Codex unprompted or in unattended overnight / multi-wave loops. (0-token `codex_status` checks are always safe.)

2. **Four-Role Division of Labor**:
   - **Default to Latest Model Versions**: Always default to the latest available version of each model family — both for Gemini (primary session, subagents, `/swarm`) and for Codex (`codex-bridge` defaults to `"latest"`, auto-resolving the newest available model via `codex app-server` `model/list` and following `.upgrade` pointers; supports `"latest:<family>"`). Only pin an older model version when the user explicitly asks to compare or reproduce on a specific version.
   - **Primary Gemini Session (Architect, Auditor & Sole Orchestrator)**: Owns user communication, architecture & root-cause planning, cross-turn invariants, line-by-line diff audits, summaries, and targeted 1–3 file core edits.
   - **Fast / Flash Subagents (`Model="flash"` / lightweight workers)**: Own parallel read-only exploration, log/benchmark parsing, test execution, and **low-risk code** (criterion: fails fast locally, ~1 min to fix — scripts, pure unit tests/mocks, configs, logging, docs). Do not assign high-coupling core state machines or low-level hot paths to lightweight subagents, and do not delegate routine chores to `inherit` flagship subagents.
   - **Gemini Subagent Naming Must Label Model & Effort**: Whenever spawning a Gemini subagent (`invoke_subagent` `Role`, `define_subagent` `Name`, or `/swarm` worker `name`), prefix its name with `<Model> <Effort> <Task Role>` so cost and tier are visible at a glance — e.g., `Flash Default Log Auditor`, `Pro High Independent Auditor`, `Pro XHigh Core Planner` (or compact hyphenated slugs like `flash-def-audit` / `pro-high-audit` where identifiers are restricted to `a-z0-9-_` ≤ 24 chars; when the tool has no separate effort argument, label `Default` or the inherited session effort such as `High` / `XHigh`).
   - **Codex `code` Role (Default `medium` effort via `codex-bridge`)**: Heavy multi-file refactors (3+ files), low-level systems/kernel coding, and long 20–80 step self-fixing coding+test loops inside warm persistent threads (`multi_agent=false` enforced so Codex never spawns hidden nested subagents). Escalate `code` effort to `high` only for genuinely hard low-level algorithms or high-risk concurrency state machines with tightly defined scope.
   - **Codex `review` / `brainstorm` Role (`high` default; escalate to `xhigh` if 2 `high` attempts fail)**: Do not run after every routine edit. Reserve for **targeted hard-problem breakthroughs** — when measured gains clearly miss expectations or a tricky bug has Gemini stalled. Provide a crisp starting brief (symptoms, metrics, key files) while allowing Codex to autonomously inspect related files/callers.

3. **Warm Thread Reuse & User-Pinned Thread Priority**:
   - **User-Pinned Threads Always Stay Together**: If the user created or explicitly pointed to an existing Codex `thread_id`, **always reuse that exact `thread_id`** rather than spawning a new thread, so all history stays in one place.
   - **Agent-Created Worker Threads (50m KV TTL / 250K Context)**: Before opening a new worker thread, inspect `codex_status` → `reusable_threads`. For related work in the same directory with `idle_minutes <= 50` (`reuse_warm`), pass the existing `thread_id` to preserve ~95%–99% Prompt Cache hits. If `idle_minutes > 60` (`kv_likely_expired_open_fresh`) or `last_context_tokens >= 250K` when pivoting to an unrelated topic, start a fresh thread.

4. **Step Checkpoints vs. Hard Budget Guardrails**:
   - When `codex_start` / `codex_wait` returns `status="paused_by_guard"`:
     - **`guard_kind == "step_checkpoint"`** (`model_steps_limit` / `tool_calls_limit`, default `code: 200 steps / 300 tools`, `review/brainstorm: 120 steps / 200 tools`): Inspect `recent_actions` and repo state to judge whether Codex is making genuine forward progress or looping. If progressing cleanly and quota is healthy, **autonomously continue on the same warm `thread_id`** without stalling for user input; if looping, stop and report.
     - **`guard_kind == "hard_budget_stop"`** (weekly quota >= 80%, rolling 24h delta >= +20%, paid-credit drain protection, burst exhaustion, or >= 500K blended tokens/turn): **Hard stop** — report exact numbers to the user and never pass override flags without explicit user approval.

5. **Dynamic Backoff Waiting & Long-Context Hygiene**:
   - Always call `codex_wait(thread_id=...)` **omitting `wait_seconds`** so the bridge uses its adaptive window (`120s → 180s → 240s → 300s`, waking instantly on completion/input/guard). Never busy-poll every `10s–30s`.
   - When the primary Gemini session approaches ~350K+ context tokens, recommend `/compact` before starting the next large task.
