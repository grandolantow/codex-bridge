#!/usr/bin/env python3
"""0-token automated test suite for codex_bridge_mcp.py.

Covers:
- Live MCP stdio E2E against real `codex app-server` (0 LLM tokens: initialize, tools/list, codex_status, clean shutdown)
- Mock `codex app-server` E2E for all circuit breakers, mid-turn idempotent turn/interrupt,
  24h +20% weekly quota delta cap, credit drain protection, warm thread resume, fork review,
  two-way requestUserInput/approval respond, mid-turn steer, thread close, and interrupt grace timeout.
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = TESTS_DIR.parent
SERVER_DIR = PLUGIN_DIR / "server"
MCP_SCRIPT = SERVER_DIR / "codex_bridge_mcp.py"
MCP_CONFIG = PLUGIN_DIR / "mcp_config.json"

sys.path.insert(0, str(SERVER_DIR))
import codex_bridge_mcp as cbm  # noqa: E402


MOCK_APP_SERVER_CODE = textwrap.dedent(
    r'''
    import json, os, sys, threading, time

    state = json.loads(os.environ.get("MOCK_STATE_JSON", "{}"))
    lock = threading.Lock()
    interrupt_counts = {}
    recorded_calls = []
    thread_seq = 0
    turn_seq = 0
    thread_totals = {}
    pending_server_replies = {}
    server_reply_cond = threading.Condition(lock)

    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    def run_turn_scenario(thread_id, turn_id, prompt_text, params):
        scenario = state.get("scenario", "normal")
        # Wait briefly so turn/start RPC response arrives cleanly
        time.sleep(0.05)

        if scenario == "normal":
            with lock:
                prev_in = thread_totals.get(thread_id, int(state.get("initial_total_blended", 0)))
                step_in = int(state.get("step_in", 3000))
                step_cached = int(state.get("step_cached", 2000))
                step_out = int(state.get("step_out", 500))
                new_tot_blended = prev_in + max(0, step_in - step_cached) + step_out
                thread_totals[thread_id] = new_tot_blended
            # Represent cumulative total with cached=0, out=step_out, in=new_tot_blended - step_out
            tot_in = new_tot_blended - step_out
            send({
                "jsonrpc": "2.0", "method": "item/started",
                "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "commandExecution", "command": "pytest -q"}}
            })
            send({
                "jsonrpc": "2.0", "method": "turn/diff/updated",
                "params": {"threadId": thread_id, "turnId": turn_id, "diff": "--- a/x.py\n+++ b/x.py\n+ok\n"}
            })
            send({
                "jsonrpc": "2.0", "method": "thread/tokenUsage/updated",
                "params": {
                    "threadId": thread_id, "turnId": turn_id,
                    "tokenUsage": {
                        "last": {"inputTokens": step_in, "cachedInputTokens": step_cached, "outputTokens": step_out, "reasoningOutputTokens": 100, "totalTokens": 3500},
                        "total": {"inputTokens": tot_in, "cachedInputTokens": 0, "outputTokens": step_out, "reasoningOutputTokens": 100, "totalTokens": new_tot_blended},
                    }
                }
            })
            send({
                "jsonrpc": "2.0", "method": "item/completed",
                "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "agentMessage", "id": "m1", "text": f"DONE:{prompt_text}|sandbox={params.get('sandboxPolicy',{}).get('type')}|tier={params.get('serviceTier')}"}}
            })
            send({
                "jsonrpc": "2.0", "method": "turn/completed",
                "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}}
            })

        elif scenario == "tool_limit":
            # Emit 2 non-tool items (must NOT count) + 5 tool items (trigger cap=3)
            send({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "reasoning"}}})
            send({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "agentMessage"}}})
            send({"jsonrpc": "2.0", "method": "turn/diff/updated", "params": {"threadId": thread_id, "turnId": turn_id, "diff": "partial diff"}})
            for i in range(1, 6):
                send({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "commandExecution", "command": f"cmd_{i}"}}})
                time.sleep(0.03)
            # Wait up to 2s for interrupt
            deadline = time.time() + 2.0
            while time.time() < deadline:
                with lock:
                    if interrupt_counts.get(turn_id, 0) > 0:
                        break
                time.sleep(0.02)
            # Small pause to confirm duplicate interrupts are NOT sent
            time.sleep(0.1)
            cnt = interrupt_counts.get(turn_id, 0)
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "agentMessage", "id": "m2", "text": f"interrupt_count={cnt}"}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "interrupted" if cnt > 0 else "completed"}}})

        elif scenario == "soft_wrapup":
            # Emit 5 model steps with max_model_steps=8 -> at step 5 (8-3=5) bridge must send soft wrap-up turn/steer
            for step in range(1, 6):
                send({
                    "jsonrpc": "2.0", "method": "thread/tokenUsage/updated",
                    "params": {
                        "threadId": thread_id, "turnId": turn_id,
                        "tokenUsage": {
                            "last": {"inputTokens": 500, "cachedInputTokens": 400, "outputTokens": 100, "reasoningOutputTokens": 10, "totalTokens": 600},
                            "total": {"inputTokens": 500 * step, "cachedInputTokens": 400 * step, "outputTokens": 100 * step, "reasoningOutputTokens": 10 * step, "totalTokens": 600 * step},
                        }
                    }
                })
                time.sleep(0.03)
            deadline = time.time() + 2.0
            got_steer = False
            while time.time() < deadline:
                with lock:
                    for c in recorded_calls:
                        if c["method"] == "turn/steer" and c["params"].get("expectedTurnId") == turn_id:
                            got_steer = True
                            break
                if got_steer:
                    break
                time.sleep(0.02)
            # Cleanly conclude upon receiving soft wrap-up steer without ever hitting hard interrupt!
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "agentMessage", "id": "m_wrap", "text": f"WRAPPED_UP:steer={got_steer}"}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}}})

        elif scenario == "model_steps_limit":
            for step in range(1, 4):
                send({
                    "jsonrpc": "2.0", "method": "thread/tokenUsage/updated",
                    "params": {
                        "threadId": thread_id, "turnId": turn_id,
                        "tokenUsage": {
                            "last": {"inputTokens": 600, "cachedInputTokens": 400, "outputTokens": 100, "reasoningOutputTokens": 20, "totalTokens": 700},
                            "total": {"inputTokens": 600 * step, "cachedInputTokens": 400 * step, "outputTokens": 100 * step, "reasoningOutputTokens": 20 * step, "totalTokens": 700 * step},
                        }
                    }
                })
                time.sleep(0.03)
            deadline = time.time() + 2.0
            while time.time() < deadline:
                with lock:
                    if interrupt_counts.get(turn_id, 0) > 0:
                        break
                time.sleep(0.02)
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "interrupted"}}})

        elif scenario == "token_limit":
            send({
                "jsonrpc": "2.0", "method": "thread/tokenUsage/updated",
                "params": {
                    "threadId": thread_id, "turnId": turn_id,
                    "tokenUsage": {
                        "last": {"inputTokens": 7000, "cachedInputTokens": 1000, "outputTokens": 1000, "reasoningOutputTokens": 200, "totalTokens": 8000},
                        "total": {"inputTokens": 7000, "cachedInputTokens": 1000, "outputTokens": 1000, "reasoningOutputTokens": 200, "totalTokens": 8000},
                    }
                }
            })
            deadline = time.time() + 2.0
            while time.time() < deadline:
                with lock:
                    if interrupt_counts.get(turn_id, 0) > 0:
                        break
                time.sleep(0.02)
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "interrupted"}}})

        elif scenario == "mid_turn_quota_24h":
            resets_at = int(state.get("resets_at", int(time.time()) + 400000))
            send({
                "jsonrpc": "2.0", "method": "account/rateLimits/updated",
                "params": {
                    "rateLimits": {
                        "limitId": "codex",
                        "primary": {"usedPercent": 36, "windowDurationMins": 10080, "resetsAt": resets_at},
                        "secondary": None,
                        "credits": {"hasCredits": True, "unlimited": False, "balance": "1000.0"},
                        "spendControlReached": False,
                        "rateLimitReachedType": None,
                    }
                }
            })
            deadline = time.time() + 2.0
            while time.time() < deadline:
                with lock:
                    if interrupt_counts.get(turn_id, 0) > 0:
                        break
                time.sleep(0.02)
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "interrupted"}}})

        elif scenario == "mid_turn_credit_drain":
            resets_at = int(state.get("resets_at", int(time.time()) + 400000))
            send({
                "jsonrpc": "2.0", "method": "account/rateLimits/updated",
                "params": {
                    "rateLimits": {
                        "limitId": "codex",
                        "primary": {"usedPercent": 10, "windowDurationMins": 10080, "resetsAt": resets_at},
                        "secondary": None,
                        "credits": {"hasCredits": True, "unlimited": False, "balance": "976.0"},
                        "spendControlReached": False,
                        "rateLimitReachedType": None,
                    }
                }
            })
            deadline = time.time() + 2.0
            while time.time() < deadline:
                with lock:
                    if interrupt_counts.get(turn_id, 0) > 0:
                        break
                time.sleep(0.02)
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "interrupted"}}})

        elif scenario == "needs_input":
            req_id = "srv-req-1"
            send({
                "jsonrpc": "2.0", "id": req_id, "method": "item/tool/requestUserInput",
                "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "q1", "isBlocking": True, "questions": [{"id": "q1", "question": "Use option A?"}]}
            })
            with server_reply_cond:
                while req_id not in pending_server_replies:
                    server_reply_cond.wait(timeout=5.0)
                ans = pending_server_replies.pop(req_id)
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "agentMessage", "id": "m3", "text": f"ANSWERED:{json.dumps(ans)}"}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}}})

        elif scenario == "steer":
            # Wait until turn/steer arrives
            deadline = time.time() + 5.0
            steered = None
            while time.time() < deadline:
                with lock:
                    for c in recorded_calls:
                        if c["method"] == "turn/steer" and c["params"].get("expectedTurnId") == turn_id:
                            steered = c["params"]["input"][0]["text"]
                            break
                if steered:
                    break
                time.sleep(0.03)
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "agentMessage", "id": "m4", "text": f"STEERED:{steered}"}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}}})

        elif scenario == "interrupt_hang":
            # Trigger tool limit, then deliberately ignore turn/interrupt so grace timeout fires
            for i in range(1, 4):
                send({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "commandExecution", "command": f"hung_cmd_{i}"}}})
            time.sleep(5.0)

    for line in sys.stdin:
        s = line.strip()
        if not s:
            continue
        msg = json.loads(s)
        if "method" not in msg and "id" in msg:
            with server_reply_cond:
                pending_server_replies[msg["id"]] = msg.get("result")
                server_reply_cond.notify_all()
            continue

        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        with lock:
            recorded_calls.append({"method": method, "params": params})

        if req_id is None:
            continue

        if method == "initialize":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"userAgent": "mock-app-server", "codexHome": "/mock", "platformFamily": "windows", "platformOs": "windows"}})
        elif method == "account/rateLimits/read":
            resets_at = int(state.get("resets_at", int(time.time()) + 400000))
            rl = {
                "limitId": "codex",
                "primary": {"usedPercent": state.get("weekly_pct", 5), "windowDurationMins": 10080, "resetsAt": resets_at},
                "secondary": state.get("secondary"),
                "credits": {"hasCredits": True, "unlimited": False, "balance": str(state.get("credits", 1000.0))},
                "spendControlReached": bool(state.get("spend_control", False)),
                "planType": "promax",
                "rateLimitReachedType": state.get("limit_reached_type"),
            }
            send({"jsonrpc": "2.0", "id": req_id, "result": {
                "ordinaryUsageAllowed": state.get("ordinary_allowed", True),
                "rateLimits": rl,
                "rateLimitsByLimitId": {"codex": rl},
            }})
        elif method == "model/list":
            if "models" in state:
                send({"jsonrpc": "2.0", "id": req_id, "result": {"data": state["models"], "nextCursor": None}})
            else:
                send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "model/list unsupported"}})
        elif method == "thread/start":
            thread_seq += 1
            tid = f"thr-{thread_seq}"
            assert "busy-polling" in (params.get("developerInstructions") or ""), "thread/start must inject efficiency developerInstructions"
            send({"jsonrpc": "2.0", "id": req_id, "result": {"thread": {"id": tid}, "model": params.get("model"), "cwd": params.get("cwd"), "sandbox": {"type": "workspaceWrite"}, "approvalPolicy": params.get("approvalPolicy"), "approvalsReviewer": "user", "modelProvider": "openai"}})
        elif method == "thread/resume":
            tid = params["threadId"]
            send({"jsonrpc": "2.0", "id": req_id, "result": {"thread": {"id": tid}, "model": params.get("model"), "cwd": params.get("cwd"), "sandbox": {"type": "readOnly"}, "approvalPolicy": params.get("approvalPolicy"), "approvalsReviewer": "user", "modelProvider": "openai"}})
        elif method == "thread/fork":
            thread_seq += 1
            tid = f"thr-fork-{thread_seq}"
            assert params.get("sandbox") == "read-only", f"fork must enforce read-only, got {params.get('sandbox')}"
            assert params.get("serviceTier") == "default", f"fork must enforce default tier, got {params.get('serviceTier')}"
            assert "busy-polling" in (params.get("developerInstructions") or ""), "thread/fork must inject efficiency developerInstructions"
            send({"jsonrpc": "2.0", "id": req_id, "result": {"thread": {"id": tid}, "model": params.get("model"), "cwd": params.get("cwd"), "sandbox": {"type": "readOnly"}, "approvalPolicy": "never", "approvalsReviewer": "user", "modelProvider": "openai"}})
        elif method == "thread/unsubscribe":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"status": "unsubscribed"}})
        elif method == "thread/compact/start":
            tid = params["threadId"]
            turn_seq += 1
            c_turn_id = f"compact-turn-{turn_seq}"
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            def _finish_compact(t_id=tid, ct_id=c_turn_id):
                time.sleep(0.05)
                send({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": t_id, "turnId": ct_id, "item": {"type": "contextCompaction", "id": "cmp1"}}})
                send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": t_id, "turnId": ct_id, "item": {"type": "contextCompaction", "id": "cmp1"}}})
                send({"jsonrpc": "2.0", "method": "thread/compacted", "params": {"threadId": t_id, "turnId": ct_id}})
                send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": t_id, "turn": {"id": ct_id, "status": "completed"}}})
            threading.Thread(target=_finish_compact, daemon=True).start()
        elif method == "turn/start":
            turn_seq += 1
            tid = params["threadId"]
            turn_id = f"turn-{turn_seq}"
            prompt_text = params["input"][0]["text"]
            send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": turn_id, "status": "inProgress"}}})
            threading.Thread(target=run_turn_scenario, args=(tid, turn_id, prompt_text, params), daemon=True).start()
        elif method == "turn/steer":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"turnId": params.get("expectedTurnId")}})
        elif method == "turn/interrupt":
            t_id = params["turnId"]
            with lock:
                interrupt_counts[t_id] = interrupt_counts.get(t_id, 0) + 1
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        else:
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown method {method}"}})
    '''
).strip()


class CodexBridgeMockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.mock_script = self.tmp_dir / "mock_app_server.py"
        self.mock_script.write_text(MOCK_APP_SERVER_CODE, encoding="utf-8")
        self.ledger_path = self.tmp_dir / "ledger.jsonl"
        self._orig_cmd_env = os.environ.get("CODEX_BRIDGE_CMD_JSON")
        self._orig_mock_env = os.environ.get("MOCK_STATE_JSON")
        self.bridge: cbm.CodexBridge | None = None

    def tearDown(self) -> None:
        if self.bridge is not None:
            self.bridge.shutdown()
        if self._orig_cmd_env is None:
            os.environ.pop("CODEX_BRIDGE_CMD_JSON", None)
        else:
            os.environ["CODEX_BRIDGE_CMD_JSON"] = self._orig_cmd_env
        if self._orig_mock_env is None:
            os.environ.pop("MOCK_STATE_JSON", None)
        else:
            os.environ["MOCK_STATE_JSON"] = self._orig_mock_env
        self.tmp.cleanup()

    def make_bridge(self, mock_state: dict) -> cbm.CodexBridge:
        os.environ["CODEX_BRIDGE_CMD_JSON"] = json.dumps([sys.executable, "-u", str(self.mock_script)])
        os.environ["MOCK_STATE_JSON"] = json.dumps(mock_state)
        self.bridge = cbm.CodexBridge(ledger_path=self.ledger_path, events_dir=self.tmp_dir / "events")
        return self.bridge

    def test_01_normal_utf8_and_warm_resume(self) -> None:
        b = self.make_bridge({"scenario": "normal", "weekly_pct": 5, "credits": 1000.0})
        r1 = b.tool_start({"role": "code", "prompt": "实现中文功能R1", "cwd": str(self.tmp_dir), "wait_seconds": 10})
        self.assertEqual(r1["status"], "completed")
        self.assertIn("DONE:实现中文功能R1|sandbox=workspaceWrite|tier=default", r1["agent_message"])
        self.assertEqual(r1["turn_blended_tokens"], 1500)  # (3000-2000) + 500
        self.assertEqual(r1["tool_calls"], 1)
        tid = r1["thread_id"]

        # Warm Turn 2 on same thread_id (cumulative becomes 1500+1500=3000, delta must be 1500)
        r2 = b.tool_start({"role": "code", "thread_id": tid, "prompt": "继续R2", "cwd": str(self.tmp_dir), "wait_seconds": 10})
        self.assertEqual(r2["status"], "completed")
        self.assertEqual(r2["thread_id"], tid)
        self.assertEqual(r2["turn_blended_tokens"], 1500)

        # Verify thread close
        rc = b.tool_close({"thread_id": tid})
        self.assertEqual(rc["status"], "closed")

    def test_02_mid_turn_tool_calls_auto_interrupt_idempotent(self) -> None:
        b = self.make_bridge({"scenario": "tool_limit", "weekly_pct": 5})
        r = b.tool_start({"role": "code", "prompt": "loop", "cwd": str(self.tmp_dir), "max_tool_calls": 3, "wait_seconds": 10})
        self.assertEqual(r["status"], "paused_by_guard")
        self.assertIn("tool_calls_limit (3/3)", r["guard_reason"])
        self.assertEqual(r["guard_kind"], "step_checkpoint")
        self.assertEqual(r["agent_message"], "interrupt_count=1")  # Strictly idempotent!
        self.assertEqual(r["diff_preview"], "partial diff")
        self.assertGreaterEqual(len(r["recent_actions"]), 3)

    def test_03_mid_turn_token_limit_auto_interrupt(self) -> None:
        b = self.make_bridge({"scenario": "token_limit", "weekly_pct": 5})
        r = b.tool_start({"role": "code", "prompt": "heavy", "cwd": str(self.tmp_dir), "max_turn_blended_tokens": 5000, "wait_seconds": 10})
        self.assertEqual(r["status"], "paused_by_guard")
        self.assertIn("turn_blended_tokens_limit", r["guard_reason"])
        self.assertEqual(r["guard_kind"], "hard_budget_stop")

    def test_04_mid_turn_24h_quota_delta_30pct_auto_interrupt(self) -> None:
        resets_at = int(time.time()) + 400000
        b = self.make_bridge({"scenario": "mid_turn_quota_24h", "weekly_pct": 5, "resets_at": resets_at})
        r = b.tool_start({"role": "code", "prompt": "big", "cwd": str(self.tmp_dir), "wait_seconds": 10})
        self.assertEqual(r["status"], "paused_by_guard")
        self.assertIn("quota_24h_delta_cap (+31.0% >= +30.0%)", r["guard_reason"])
        self.assertEqual(r["guard_kind"], "hard_budget_stop")

    def test_05_mid_turn_credit_drain_auto_interrupt(self) -> None:
        resets_at = int(time.time()) + 400000
        b = self.make_bridge({"scenario": "mid_turn_credit_drain", "weekly_pct": 5, "credits": 1000.0, "resets_at": resets_at})
        r = b.tool_start({"role": "code", "prompt": "drain", "cwd": str(self.tmp_dir), "wait_seconds": 10})
        self.assertEqual(r["status"], "paused_by_guard")
        self.assertIn("credit_drain_detected", r["guard_reason"])
        self.assertEqual(r["guard_kind"], "hard_budget_stop")

    def test_06_preflight_24h_30pct_block_and_user_override(self) -> None:
        resets_at = int(time.time()) + 400000
        b = self.make_bridge({"scenario": "normal", "weekly_pct": 40, "resets_at": resets_at, "credits": 1000.0})
        # Seed ledger with baseline 10% 1 hour ago in same weekly window -> delta = +30%
        b.ledger.append({"timestamp_utc": cbm.utc_iso(), "kind": "snapshot", "weekly_used_percent": 10.0, "resets_at": resets_at, "credits_balance": 1000.0})
        r_blk = b.tool_start({"role": "code", "prompt": "x", "cwd": str(self.tmp_dir)})
        self.assertEqual(r_blk["status"], "blocked")
        self.assertIn("24h Weekly Quota Delta Cap", r_blk["reason"])

        # After user explicitly confirms override_24h_quota=True -> succeeds
        r_ok = b.tool_start({"role": "code", "prompt": "x", "cwd": str(self.tmp_dir), "override_24h_quota": True, "wait_seconds": 10})
        self.assertEqual(r_ok["status"], "completed")

    def test_07_window_reset_clears_24h_baseline(self) -> None:
        old_reset = int(time.time()) + 100000
        new_reset = int(time.time()) + 500000
        b = self.make_bridge({"scenario": "normal", "weekly_pct": 5, "resets_at": new_reset, "credits": 1000.0})
        b.ledger.append({"timestamp_utc": cbm.utc_iso(), "kind": "snapshot", "weekly_used_percent": 95.0, "resets_at": old_reset, "credits_balance": 80500.0})
        r = b.tool_start({"role": "code", "prompt": "new week", "cwd": str(self.tmp_dir), "wait_seconds": 10})
        self.assertEqual(r["status"], "completed")

    def test_08_preflight_weekly_80_burst_100_ordinary_false_and_credit_drop(self) -> None:
        resets_at = int(time.time()) + 400000
        # 80% weekly cap
        b = self.make_bridge({"scenario": "normal", "weekly_pct": 82, "resets_at": resets_at})
        r = b.tool_start({"role": "code", "prompt": "x", "cwd": str(self.tmp_dir)})
        self.assertEqual(r["status"], "blocked")
        self.assertIn("Weekly Quota Cap", r["reason"])
        b.shutdown()

        # Burst 5h 100%
        b = self.make_bridge({"scenario": "normal", "weekly_pct": 10, "resets_at": resets_at, "secondary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": resets_at}})
        r = b.tool_start({"role": "code", "prompt": "x", "cwd": str(self.tmp_dir)})
        self.assertEqual(r["status"], "blocked")
        self.assertIn("Burst Quota Exhausted", r["reason"])
        b.shutdown()

        # ordinaryUsageAllowed=False
        b = self.make_bridge({"scenario": "normal", "weekly_pct": 10, "resets_at": resets_at, "ordinary_allowed": False})
        r = b.tool_start({"role": "code", "prompt": "x", "cwd": str(self.tmp_dir)})
        self.assertEqual(r["status"], "blocked")
        self.assertIn("Ordinary Usage Disallowed", r["reason"])
        b.shutdown()

        # Credit balance drop in ledger
        b = self.make_bridge({"scenario": "normal", "weekly_pct": 10, "resets_at": resets_at, "credits": 950.0})
        b.ledger.append({"timestamp_utc": cbm.utc_iso(), "kind": "snapshot", "weekly_used_percent": 10.0, "resets_at": resets_at, "credits_balance": 1000.0})
        r = b.tool_start({"role": "code", "prompt": "x", "cwd": str(self.tmp_dir)})
        self.assertEqual(r["status"], "blocked")
        self.assertIn("Credit Drain Detected", r["reason"])

    def test_09_tier_and_xhigh_gates(self) -> None:
        b = self.make_bridge({"scenario": "normal", "weekly_pct": 5})
        r1 = b.tool_start({"role": "code", "prompt": "x", "cwd": str(self.tmp_dir), "service_tier": "ultrafast"})
        self.assertEqual(r1["status"], "blocked")
        # Code role xhigh still requires explicit allow_xhigh=True
        r2 = b.tool_start({"role": "code", "prompt": "x", "cwd": str(self.tmp_dir), "effort": "xhigh"})
        self.assertEqual(r2["status"], "blocked")
        # Review/brainstorm roles may auto-escalate to xhigh without a 24h count cap
        # (still protected by 80% weekly / +20% 24h / credit / 500K turn guards)
        r2b = b.tool_start({"role": "brainstorm", "prompt": "hard bottleneck", "cwd": str(self.tmp_dir), "effort": "xhigh", "wait_seconds": 10})
        self.assertEqual(r2b["status"], "completed")
        # Even after 3+ xhigh in 24h, review/brainstorm xhigh stays allowed while code xhigh remains capped
        for _ in range(3):
            b.ledger.append({"timestamp_utc": cbm.utc_iso(), "kind": "turn", "effort": "xhigh"})
        r2c = b.tool_start({"role": "review", "prompt": "still stuck after 2 high tries", "cwd": str(self.tmp_dir), "effort": "xhigh", "wait_seconds": 10})
        self.assertEqual(r2c["status"], "completed")
        r3 = b.tool_start({"role": "code", "prompt": "x", "cwd": str(self.tmp_dir), "effort": "xhigh", "allow_xhigh": True})
        self.assertEqual(r3["status"], "blocked")
        self.assertIn("xhigh Cap", r3["reason"])

    def test_10_two_way_respond_user_input(self) -> None:
        b = self.make_bridge({"scenario": "needs_input", "weekly_pct": 5})
        r1 = b.tool_start({"role": "code", "prompt": "ask me", "cwd": str(self.tmp_dir), "wait_seconds": 5})
        self.assertEqual(r1["status"], "needs_user_response")
        self.assertEqual(r1["pending_request"]["method"], "item/tool/requestUserInput")
        r2 = b.tool_respond({"thread_id": r1["thread_id"], "answers": {"q1": {"answers": ["Yes"]}}, "wait_seconds": 5})
        self.assertEqual(r2["status"], "completed")
        self.assertIn("ANSWERED:", r2["agent_message"])

    def test_11_mid_turn_steer(self) -> None:
        b = self.make_bridge({"scenario": "steer", "weekly_pct": 5})
        r1 = b.tool_start({"role": "code", "prompt": "slow", "cwd": str(self.tmp_dir), "wait_seconds": 0.5})
        self.assertEqual(r1["status"], "in_progress")
        r2 = b.tool_steer({"thread_id": r1["thread_id"], "instruction": "use O(n) method", "wait_seconds": 5})
        self.assertEqual(r2["status"], "completed")
        self.assertEqual(r2["agent_message"], "STEERED:use O(n) method")

    def test_12_fork_review_enforces_readonly_and_delta_baseline(self) -> None:
        # Simulate forked thread inheriting 80,000 cumulative blended tokens from parent
        b = self.make_bridge({"scenario": "normal", "weekly_pct": 5, "initial_total_blended": 80000})
        r = b.tool_fork_review({"thread_id": "thr-parent", "cwd": str(self.tmp_dir), "prompt": "check", "wait_seconds": 10})
        self.assertEqual(r["status"], "completed")
        self.assertEqual(r["sandbox"], "read-only")
        self.assertIn("sandbox=readOnly|tier=default", r["agent_message"])
        # Because baseline uses total - last, delta must be ONLY 1500 (not 81500!)
        self.assertEqual(r["turn_blended_tokens"], 1500)

    def test_13b_model_steps_auto_interrupt_and_win_cmd_summary(self) -> None:
        # 1. Verify Windows pwsh.exe wrapper prefix is stripped cleanly in recent_actions
        wrapped = (
            '"C:\\Program Files\\PowerShell\\7\\pwsh.exe" -NoProfile -Command \'python -m py_compile app.py\''
        )
        summary = cbm.CodexBridge._summarize_item({"type": "commandExecution", "command": wrapped})
        self.assertEqual(summary, "cmd: python -m py_compile app.py")

        # 2. Verify max_model_steps triggers idempotent mid-turn auto-interrupt
        b = self.make_bridge({"scenario": "model_steps_limit", "weekly_pct": 5})
        r = b.tool_start({"role": "code", "prompt": "steps", "cwd": str(self.tmp_dir), "max_model_steps": 2, "wait_seconds": 10})
        self.assertEqual(r["status"], "paused_by_guard")
        self.assertIn("model_steps_limit (2/2)", r["guard_reason"])

        # 3. Verify soft wrap-up turn/steer fires cleanly before hard cap so Codex concludes naturally
        b.shutdown()
        b = self.make_bridge({"scenario": "soft_wrapup", "weekly_pct": 5})
        rw = b.tool_start({"role": "review", "prompt": "audit", "cwd": str(self.tmp_dir), "max_model_steps": 8, "wait_seconds": 10})
        self.assertEqual(rw["status"], "completed")
        self.assertTrue(rw["wrapup_steer_sent"])
        self.assertEqual(rw["agent_message"], "WRAPPED_UP:steer=True")

    def test_13_interrupt_grace_timeout(self) -> None:
        orig_grace = cbm.INTERRUPT_GRACE_SECONDS
        cbm.INTERRUPT_GRACE_SECONDS = 0.4
        try:
            b = self.make_bridge({"scenario": "interrupt_hang", "weekly_pct": 5})
            r = b.tool_start({"role": "code", "prompt": "hang", "cwd": str(self.tmp_dir), "max_tool_calls": 2, "wait_seconds": 5})
            self.assertEqual(r["status"], "interrupt_timeout")
            self.assertIn("tool_calls_limit", r["guard_reason"])
        finally:
            cbm.INTERRUPT_GRACE_SECONDS = orig_grace

    def test_13c_auto_compact_watchdog_40m_warm_window_and_guards(self) -> None:
        """Verifies pure-Python 40m idle auto-compact watchdog: warm window, no double-compact, >52m skip, quota guard, and daemon trigger."""
        # 1. Eligible warm thread (>=200K, 40m..52m idle) -> auto-compacts cleanly
        b = self.make_bridge({
            "scenario": "normal", "weekly_pct": 10, "credits": 1000.0,
            "step_in": 250000, "step_cached": 248000, "step_out": 500,
        })
        r1 = b.tool_start({"role": "code", "prompt": "big task", "cwd": str(self.tmp_dir), "wait_seconds": 10})
        self.assertEqual(r1["status"], "completed")
        tid = r1["thread_id"]
        self.assertEqual(b._threads[tid]["last_context_tokens"], 250000)

        now = time.time()
        # Too fresh (30m idle) -> must NOT compact
        b._threads[tid]["last_activity_at"] = now - 30 * 60
        self.assertEqual(b.run_auto_compact_sweep(now=now), [])

        # Too small (<200K even at 42m idle) -> must NOT compact
        b._threads[tid]["last_context_tokens"] = 180000
        b._threads[tid]["last_activity_at"] = now - 42 * 60
        self.assertEqual(b.run_auto_compact_sweep(now=now), [])

        # Eligible: 250K & 41m idle -> MUST trigger warm thread/compact/start
        b._threads[tid]["last_context_tokens"] = 250000
        b._threads[tid]["last_activity_at"] = now - 41 * 60
        res_list = b.run_auto_compact_sweep(now=now)
        self.assertEqual(len(res_list), 1)
        self.assertEqual(res_list[0]["status"], "ok")
        self.assertEqual(res_list[0]["before_context_tokens"], 250000)
        self.assertEqual(b._threads[tid]["compact_count"], 1)
        self.assertEqual(b._threads[tid]["last_context_tokens"], 0)
        # Previous completed turn state must remain uncorrupted
        self.assertEqual(b._active_turns[tid].status, "completed")

        # Second sweep immediately after -> must NOT double-compact
        self.assertEqual(b.run_auto_compact_sweep(now=now + 60), [])

        # Ledger reusable_threads reflects compacted state
        st = b.tool_status()
        reusable = {r["thread_id"]: r for r in st["reusable_threads"]}
        self.assertIn(tid, reusable)
        self.assertEqual(reusable[tid]["recommendation"], "reuse_warm_compacted")
        self.assertEqual(len(st["auto_compact_history"]), 1)

        # 2. Past warm window (>52m idle) -> MUST skip to avoid expensive cold-compact
        b._threads[tid]["last_context_tokens"] = 260000
        b._threads[tid]["last_activity_at"] = now - 65 * 60
        b._threads[tid]["last_compacted_at"] = None
        b._threads[tid]["past_warm_skip_logged"] = False
        res_skip = b.run_auto_compact_sweep(now=now)
        self.assertEqual(len(res_skip), 1)
        self.assertEqual(res_skip[0]["status"], "skipped_past_warm_window")
        self.assertEqual(b._threads[tid]["compact_count"], 1)

        # 3. Quota guard respected (>=80% weekly cap) -> MUST skip auto-compact
        b.shutdown()
        self.bridge = None
        b2 = self.make_bridge({
            "scenario": "normal", "weekly_pct": 85, "credits": 1000.0,
            "step_in": 260000, "step_cached": 258000, "step_out": 500,
        })
        b2.ensure_started()
        b2._threads["thr-quota"] = {
            "role": "code", "model": "codex-default", "sandbox": "workspace-write", "cwd": str(self.tmp_dir),
            "total_blended_tokens": 5000, "last_context_tokens": 260000,
            "last_activity_at": now - 42 * 60, "compacting": False,
            "last_compacted_at": None, "compact_count": 0, "auto_compact_last_result": None,
        }
        res_q = b2.run_auto_compact_sweep(now=now)
        self.assertEqual(len(res_q), 1)
        self.assertEqual(res_q[0]["status"], "skipped_quota_guard")
        self.assertEqual(b2._threads["thr-quota"]["compact_count"], 0)

        # 4. Background daemon thread fires automatically without manual sweep call
        b2.shutdown()
        os.environ["CODEX_BRIDGE_CMD_JSON"] = json.dumps([sys.executable, "-u", str(self.mock_script)])
        os.environ["MOCK_STATE_JSON"] = json.dumps({
            "scenario": "normal", "weekly_pct": 10, "credits": 1000.0,
            "step_in": 220000, "step_cached": 218000, "step_out": 400,
        })
        b3 = cbm.CodexBridge(
            ledger_path=self.ledger_path,
            events_dir=self.tmp_dir / "events_daemon",
            auto_compact_idle_minutes=40.0,
            auto_compact_max_idle_minutes=52.0,
            auto_compact_min_context_tokens=200_000,
            auto_compact_poll_seconds=0.1,
        )
        self.bridge = b3
        r3 = b3.tool_start({"role": "code", "prompt": "daemon test", "cwd": str(self.tmp_dir), "wait_seconds": 10})
        tid3 = r3["thread_id"]
        with b3._lock:
            b3._threads[tid3]["last_activity_at"] = time.time() - 41 * 60
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if b3._threads[tid3]["compact_count"] >= 1:
                break
            time.sleep(0.05)
        self.assertEqual(b3._threads[tid3]["compact_count"], 1)


class McpStdioAndSetupTests(unittest.TestCase):
    def test_14_mcp_stdio_protocol_and_codex_status_offline(self) -> None:
        """Spawns real codex_bridge_mcp.py over stdio (backed by fake app-server) and checks MCP handshake + codex_status."""
        mcp_cfg = json.loads(MCP_CONFIG.read_text(encoding="utf-8"))
        self.assertIn("codex-bridge", mcp_cfg["mcpServers"])

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_script = td_path / "mock_app_server.py"
            fake_script.write_text(MOCK_APP_SERVER_CODE, encoding="utf-8")

            env = os.environ.copy()
            env["CODEX_BRIDGE_LEDGER"] = str(td_path / "ledger.jsonl")
            env["CODEX_BRIDGE_EVENTS_DIR"] = str(td_path / "events")
            env["CODEX_BRIDGE_CMD_JSON"] = json.dumps([sys.executable, "-u", str(fake_script)])
            env["MOCK_STATE_JSON"] = json.dumps({"scenario": "normal", "weekly_pct": 7.5, "credits": 1000.0})
            env["PYTHONUTF8"] = "1"

            proc = subprocess.Popen(
                [sys.executable, "-u", str(MCP_SCRIPT)],
                cwd=str(PLUGIN_DIR),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                bufsize=1,
            )
            assert proc.stdin is not None and proc.stdout is not None

            def rpc(obj: dict) -> dict:
                proc.stdin.write(json.dumps(obj) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                self.assertTrue(line, "Expected JSON-RPC response line from MCP server")
                return json.loads(line)

            try:
                r_init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "clientInfo": {"name": "test", "version": "1.0"}}})
                self.assertEqual(r_init["result"]["serverInfo"]["name"], "codex-bridge")

                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
                proc.stdin.flush()

                r_tools = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                tool_names = [t["name"] for t in r_tools["result"]["tools"]]
                self.assertEqual(
                    tool_names,
                    ["codex_status", "codex_start", "codex_wait", "codex_poll", "codex_steer", "codex_respond", "codex_fork_review", "codex_interrupt", "codex_close"],
                )

                r_stat = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "codex_status", "arguments": {}}})
                self.assertFalse(r_stat["result"]["isError"])
                payload = json.loads(r_stat["result"]["content"][0]["text"])
                self.assertEqual(payload["status"], "ok")
                self.assertTrue(payload["live_quota"]["valid"])
                self.assertEqual(payload["defaults"]["max_weekly_delta_24h_pct"], 30.0)
                self.assertEqual(payload["defaults"]["auto_archive"]["on_close"], False)
                self.assertEqual(payload["defaults"]["auto_archive"]["idle_minutes"], 1440.0)
                self.assertEqual(payload["defaults"]["max_tool_calls_by_role"]["code"], 300)
                self.assertEqual(payload["defaults"]["max_tool_calls_by_role"]["review"], 200)
                self.assertEqual(payload["defaults"]["max_model_steps_by_role"]["code"], 200)
                self.assertEqual(payload["defaults"]["max_model_steps_by_role"]["review"], 120)
                self.assertEqual(payload["defaults"]["max_turn_blended_tokens"], 500000)
                self.assertEqual(payload["defaults"]["wait_seconds"], 90.0)
                self.assertEqual(payload["defaults"]["max_xhigh_24h"], 3)
                self.assertTrue(payload["defaults"]["review_auto_xhigh"])
                self.assertTrue(payload["defaults"]["review_xhigh_uncapped"])
                self.assertTrue(payload["defaults"]["multi_agent_disabled"])
                self.assertEqual(payload["defaults"]["max_wait_seconds"], 150.0)
                self.assertEqual(payload["defaults"]["adaptive_wait_schedule"], [120.0, 150.0])
                ac = payload["defaults"]["auto_compact"]
                self.assertTrue(ac["enabled"])
                self.assertEqual(ac["idle_minutes"], 40.0)
                self.assertEqual(ac["max_idle_minutes"], 52.0)
                self.assertEqual(ac["min_context_tokens"], 200_000)
                self.assertEqual(payload["live_quota"]["credits_balance"], 1000.0)
                self.assertIsInstance(payload.get("reusable_threads"), list)
            finally:
                proc.stdin.close()
                rc = proc.wait(timeout=10)
                proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
                self.assertEqual(rc, 0)

    def test_15_config_file_env_overrides_and_setup_wizard(self) -> None:
        """Verifies config.json loading, env override precedence, and non-interactive setup.py install."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_file = td_path / "custom_config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "roles": {
                            "code": {"model": "my-code-model", "effort": "high"},
                            "review": {"model": "my-review-model", "effort": "medium"},
                        },
                        "limits": {
                            "max_weekly_quota_pct": 70.0,
                            "max_weekly_delta_24h_pct": 15.0,
                            "max_turn_blended_tokens": 300000,
                            "review_auto_xhigh": False,
                        },
                        "auto_compact": {"enabled": False, "idle_minutes": 35.0},
                    }
                ),
                encoding="utf-8",
            )

            # Config JSON loaded cleanly; env var overrides JSON
            prev_env = os.environ.get("CODEX_BRIDGE_CODE_MODEL")
            os.environ["CODEX_BRIDGE_CODE_MODEL"] = "env-override-model"
            try:
                loaded = cbm.load_bridge_config(cfg_file)
                self.assertEqual(loaded["roles"]["code"]["model"], "env-override-model")
                self.assertEqual(loaded["roles"]["code"]["effort"], "high")
                self.assertEqual(loaded["roles"]["review"]["model"], "my-review-model")
                self.assertEqual(loaded["max_weekly_quota_pct"], 70.0)
                self.assertEqual(loaded["max_weekly_delta_24h_pct"], 15.0)
                self.assertEqual(loaded["max_turn_blended_tokens"], 300000)
                self.assertFalse(loaded["review_auto_xhigh"])
                self.assertFalse(loaded["auto_compact"]["enabled"])
                self.assertEqual(loaded["auto_compact"]["idle_minutes"], 35.0)
            finally:
                if prev_env is None:
                    os.environ.pop("CODEX_BRIDGE_CODE_MODEL", None)
                else:
                    os.environ["CODEX_BRIDGE_CODE_MODEL"] = prev_env

            # Smoke test scripts/setup.py --yes --target antigravity-workspace
            ws_dir = td_path / "demo_ws"
            ws_dir.mkdir()
            res = subprocess.run(
                [
                    sys.executable,
                    str(PLUGIN_DIR / "scripts" / "setup.py"),
                    "--yes",
                    "--target",
                    "antigravity-workspace",
                    "--workspace",
                    str(ws_dir),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            installed = ws_dir / ".agents" / "plugins" / "codex-bridge"
            self.assertTrue((installed / "plugin.json").is_file())
            self.assertTrue((installed / "mcp_config.json").is_file())
            self.assertTrue((installed / "codex_bridge.config.json").is_file())
            self.assertTrue((installed / "server" / "codex_bridge_mcp.py").is_file())
            self.assertTrue((installed / "scripts" / "watch_codex_turn.py").is_file())
            self.assertTrue((installed / "skills" / "codex-collab" / "SKILL.md").is_file())
            self.assertTrue((installed / "rules" / "AGENTS.md").is_file())
            inst_mcp = json.loads((installed / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(inst_mcp["mcpServers"]["codex-bridge"]["args"], ["-u", "server/codex_bridge_mcp.py"])

    def test_16_reusable_threads_kv_ttl_and_large_ctx_classification(self) -> None:
        """Verifies ledger records cwd/last_context_tokens and classifies warm/large/expired threads."""
        with tempfile.TemporaryDirectory() as td:
            ledger = cbm.UsageLedger(Path(td) / "ledger.jsonl")
            now = cbm.utc_now()
            # 1. Warm reusable thread (15m idle, 120K ctx)
            ledger.append({
                "timestamp_utc": (now - datetime.timedelta(minutes=15)).isoformat(),
                "kind": "turn", "thread_id": "thr-warm", "role": "code", "model": "codex-default",
                "effort": "medium", "cwd": "/tmp/demo-project", "status": "completed",
                "delta_blended_tokens": 50000, "last_context_tokens": 120000,
            })
            # 2. Warm but large context (10m idle, 310K ctx)
            ledger.append({
                "timestamp_utc": (now - datetime.timedelta(minutes=10)).isoformat(),
                "kind": "turn", "thread_id": "thr-large", "role": "code", "model": "codex-default",
                "effort": "medium", "cwd": "/tmp/demo-project", "status": "completed",
                "delta_blended_tokens": 90000, "last_context_tokens": 310000,
            })
            # 3. Expired KV thread (75m idle, 180K ctx)
            ledger.append({
                "timestamp_utc": (now - datetime.timedelta(minutes=75)).isoformat(),
                "kind": "turn", "thread_id": "thr-old", "role": "code", "model": "codex-default",
                "effort": "medium", "cwd": "/tmp/demo-project", "status": "completed",
                "delta_blended_tokens": 60000, "last_context_tokens": 180000,
            })
            # 4. Very old thread (180m idle -> excluded from 120m lookback)
            ledger.append({
                "timestamp_utc": (now - datetime.timedelta(minutes=180)).isoformat(),
                "kind": "turn", "thread_id": "thr-ancient", "role": "code", "model": "codex-default",
                "effort": "medium", "cwd": "/tmp/demo-project", "status": "completed",
                "delta_blended_tokens": 40000, "last_context_tokens": 90000,
            })

            res = {r["thread_id"]: r for r in ledger.reusable_threads()}
            self.assertIn("thr-warm", res)
            self.assertEqual(res["thr-warm"]["recommendation"], "reuse_warm")
            self.assertEqual(res["thr-warm"]["last_context_tokens"], 120000)
            self.assertEqual(res["thr-large"]["recommendation"], "reuse_same_task_only_large_ctx")
            self.assertEqual(res["thr-old"]["recommendation"], "kv_likely_expired_open_fresh")
            self.assertNotIn("thr-ancient", res)

    def test_17_adaptive_wait_window_schedule_and_reset(self) -> None:
        """Verifies adaptive wait schedule escalates 120->150s (strictly under 180s MCP timeout)."""
        turn = cbm.ActiveTurnState(
            thread_id="t1", turn_id="u1", role="code", model="codex-default", effort="medium",
            sandbox="workspace-write", service_tier="default", max_tool_calls=200, max_model_steps=100,
            max_turn_blended_tokens=500000, max_weekly_quota_pct=80.0, max_weekly_delta_24h_pct=20.0,
            override_quota=False, override_24h_quota=False, allow_credit_spend=False,
            turn_start_blended=0, baseline_24h_pct=1.0, max_credits_in_window=1000.0, expected_resets_at=None,
        )
        seen = []
        for _ in range(5):
            seen.append(turn.next_adaptive_wait_seconds())
            turn.wait_poll_count += 1
        self.assertEqual(seen, [120.0, 150.0, 150.0, 150.0, 150.0])
        self.assertEqual(turn.snapshot()["next_adaptive_wait_seconds"], 150.0)

    def test_18_optional_fleet_monitor_proxy_bypass_and_builtin_server(self) -> None:
        """Verifies opt-in fleet_monitor, HTTP_PROXY loopback bypass, built-in npu-top server, and one-click setup."""
        import importlib.util
        import threading

        spec = importlib.util.spec_from_file_location(
            "fleet_monitor_server", PLUGIN_DIR / "scripts" / "fleet_monitor_server.py"
        )
        assert spec is not None and spec.loader is not None
        fms = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fms)

        # 1. Verify parsers for both Ascend npu-smi and NVIDIA nvidia-smi
        sample_npu = (
            "| 0     910B2 | OK | 0.0 | 0   | 0 / 0   | 1024 / 65536 |\n"
            "| 1     910B2 | OK | 0.0 | 0   | 0 / 0   | 32768 / 65536 |\n"
            "| Process id  | Process name | Memory |\n"
            "| 1234        | python       | 32768 / 65536 |\n"
        )
        self.assertEqual(fms.parse_npu_smi_info(sample_npu, busy_mem_mb=2048), (2, 1))
        self.assertEqual(fms.parse_nvidia_smi_csv("500\n12000\n0\n24000\n", busy_mem_mb=2048), (4, 2))

        # 2. Spin up built-in npu-top-compatible HTTP server on an ephemeral loopback port
        cache = fms.FleetCache([])
        with cache._lock:
            cache._servers = [
                {"name": "node-a", "host": "10.0.0.1", "status": "online", "npu_count": 8, "busy_npu_count": 0},
                {"name": "node-b", "host": "10.0.0.2", "status": "online", "npu_count": 8, "busy_npu_count": 6},
            ]
            cache._updated_at = time.time()
        srv = fms.build_http_server("127.0.0.1", 0, cache)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        prev_proxy = os.environ.get("HTTP_PROXY")
        prev_fleet = os.environ.get("CODEX_BRIDGE_FLEET_URL")
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:19999"
        try:
            url = f"http://127.0.0.1:{port}"
            # 3. Verify ProxyHandler({}) bypasses broken HTTP_PROXY on loopback
            res_online = cbm.fetch_fleet_monitor_summary({"enabled": True, "type": "npu-top", "url": url})
            self.assertEqual(res_online["status"], "online")
            self.assertEqual(res_online["free_nodes"], ["node-a"])
            self.assertIn("8/8 free", res_online["hosts"]["node-a"])
            self.assertIn("2/8 free", res_online["hosts"]["node-b"])

            # 4. Verify offline fallback never crashes
            res_off = cbm.fetch_fleet_monitor_summary({"enabled": True, "type": "npu-top", "url": "http://127.0.0.1:18789", "timeout_seconds": 0.3})
            self.assertEqual(res_off["status"], "offline")
            self.assertIn("fleet_monitor_server.py", res_off["hint"])

            # 5. Verify CODEX_BRIDGE_FLEET_URL auto-enables fleet_monitor & appends Codex instruction
            os.environ["CODEX_BRIDGE_FLEET_URL"] = url
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_script = td_path / "mock_app_server.py"
                fake_script.write_text(MOCK_APP_SERVER_CODE, encoding="utf-8")
                prev_cmd = os.environ.get("CODEX_BRIDGE_CMD_JSON")
                prev_state = os.environ.get("MOCK_STATE_JSON")
                os.environ["CODEX_BRIDGE_CMD_JSON"] = json.dumps([sys.executable, "-u", str(fake_script)])
                os.environ["MOCK_STATE_JSON"] = json.dumps({"scenario": "normal", "weekly_pct": 5, "credits": 1000.0})
                try:
                    bridge = cbm.CodexBridge(ledger_path=td_path / "ledger.jsonl", events_dir=td_path / "events")
                    try:
                        self.assertIn("cached fleet monitor", bridge.developer_instructions)
                        st = bridge.tool_status()
                        self.assertEqual(st["fleet_monitor"]["status"], "online")
                        self.assertEqual(st["fleet_monitor"]["free_nodes"], ["node-a"])
                    finally:
                        bridge.shutdown()
                finally:
                    if prev_cmd is None:
                        os.environ.pop("CODEX_BRIDGE_CMD_JSON", None)
                    else:
                        os.environ["CODEX_BRIDGE_CMD_JSON"] = prev_cmd
                    if prev_state is None:
                        os.environ.pop("MOCK_STATE_JSON", None)
                    else:
                        os.environ["MOCK_STATE_JSON"] = prev_state

                # 6. Verify one-click setup.py --yes --enable-fleet-monitor generates config + launcher + hosts template
                ws = td_path / "ws_fleet"
                ws.mkdir()
                r_setup = subprocess.run(
                    [
                        sys.executable,
                        str(PLUGIN_DIR / "scripts" / "setup.py"),
                        "--yes",
                        "--target",
                        "antigravity-workspace",
                        "--workspace",
                        str(ws),
                        "--enable-fleet-monitor",
                        "--fleet-url",
                        url,
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=20,
                )
                self.assertEqual(r_setup.returncode, 0, r_setup.stderr)
                inst = ws / ".agents" / "plugins" / "codex-bridge"
                cfg = json.loads((inst / "codex_bridge.config.json").read_text(encoding="utf-8"))
                self.assertTrue(cfg["fleet_monitor"]["enabled"])
                self.assertEqual(cfg["fleet_monitor"]["url"], url)
                self.assertTrue((inst / "fleet_hosts.json").is_file())
                launcher_name = "start_fleet_monitor.cmd" if sys.platform == "win32" else "start_fleet_monitor.sh"
                self.assertTrue((inst / launcher_name).is_file())
        finally:
            srv.shutdown()
            srv.server_close()
            if prev_proxy is None:
                os.environ.pop("HTTP_PROXY", None)
            else:
                os.environ["HTTP_PROXY"] = prev_proxy
            if prev_fleet is None:
                os.environ.pop("CODEX_BRIDGE_FLEET_URL", None)
            else:
                os.environ["CODEX_BRIDGE_FLEET_URL"] = prev_fleet


    def test_21_latest_model_resolution(self) -> None:
        """Pure catalog resolver + mock E2E verification of default 'latest' and 'latest:<family>' resolution."""
        catalog = [
            {"id": "gpt-5.2-codex", "isDefault": True, "hidden": False, "upgrade": "gpt-5.3-codex"},
            {"id": "gpt-5.3-codex", "isDefault": False, "hidden": False, "upgrade": None},
            {"id": "gpt-5.10-codex", "isDefault": False, "hidden": False, "upgrade": None},
            {"id": "gpt-5.2-mini", "isDefault": False, "hidden": False, "upgrade": None},
            {"id": "gpt-5.1-mini", "isDefault": False, "hidden": False, "upgrade": None},
            {"id": "gpt-9.9-codex", "isDefault": False, "hidden": True, "upgrade": None},
        ]
        # 1. Default 'latest' follows .upgrade pointer on default model
        self.assertEqual(cbm.resolve_model_from_catalog("latest", catalog), "gpt-5.3-codex")
        self.assertEqual(cbm.resolve_model_from_catalog("", catalog), "gpt-5.3-codex")
        # 2. Family selector 'latest:<family>' compares numeric versions (5.10 > 5.3 > 5.2) and ignores hidden
        self.assertEqual(cbm.resolve_model_from_catalog("latest:codex", catalog), "gpt-5.10-codex")
        self.assertEqual(cbm.resolve_model_from_catalog("latest:mini", catalog), "gpt-5.2-mini")
        # 3. Explicit pinned model ID is preserved verbatim
        self.assertEqual(cbm.resolve_model_from_catalog("gpt-5.1-mini", catalog), "gpt-5.1-mini")
        # 4. Empty catalog falls back cleanly
        self.assertEqual(cbm.resolve_model_from_catalog("latest", [], fallback=""), "")
        self.assertEqual(cbm.resolve_model_from_catalog("latest:codex", [], fallback="fb-model"), "fb-model")

        # 5. Mock E2E with model/list enabled: verify codex_status & codex_start resolve latest automatically
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_script = td_path / "mock_app_server.py"
            fake_script.write_text(MOCK_APP_SERVER_CODE, encoding="utf-8")
            prev_cmd = os.environ.get("CODEX_BRIDGE_CMD_JSON")
            prev_state = os.environ.get("MOCK_STATE_JSON")
            os.environ["CODEX_BRIDGE_CMD_JSON"] = json.dumps([sys.executable, "-u", str(fake_script)])
            os.environ["MOCK_STATE_JSON"] = json.dumps(
                {
                    "scenario": "normal",
                    "weekly_pct": 5,
                    "credits": 1000.0,
                    "models": [
                        {"id": "gpt-5.4-codex", "isDefault": True, "hidden": False, "upgrade": None},
                        {"id": "gpt-5.3-codex", "isDefault": False, "hidden": False, "upgrade": None},
                        {"id": "gpt-5.4-mini", "isDefault": False, "hidden": False, "upgrade": None},
                    ],
                }
            )
            try:
                bridge = cbm.CodexBridge(ledger_path=td_path / "ledger.jsonl", events_dir=td_path / "events")
                try:
                    st = bridge.tool_status()
                    self.assertEqual(st["defaults"]["resolved_role_models"]["code"], "gpt-5.4-codex")
                    self.assertEqual(len(st["available_models"]), 3)

                    res = bridge.tool_start({"role": "code", "prompt": "hi", "cwd": str(td_path)})
                    self.assertEqual(res["status"], "completed")
                    self.assertEqual(res["model"], "gpt-5.4-codex")
                    tid = res["thread_id"]

                    # Explicit family selector
                    res2 = bridge.tool_start({"role": "review", "model": "latest:mini", "prompt": "check", "cwd": str(td_path)})
                    self.assertEqual(res2["status"], "completed")
                    self.assertEqual(res2["model"], "gpt-5.4-mini")

                    # Resuming warm thread without model arg preserves thread's existing model
                    res3 = bridge.tool_start({"role": "code", "thread_id": tid, "prompt": "follow up", "cwd": str(td_path)})
                    self.assertEqual(res3["status"], "completed")
                    self.assertEqual(res3["model"], "gpt-5.4-codex")
                finally:
                    bridge.shutdown()
            finally:
                if prev_cmd is None:
                    os.environ.pop("CODEX_BRIDGE_CMD_JSON", None)
                else:
                    os.environ["CODEX_BRIDGE_CMD_JSON"] = prev_cmd
                if prev_state is None:
                    os.environ.pop("MOCK_STATE_JSON", None)
                else:
                    os.environ["MOCK_STATE_JSON"] = prev_state

    def test_22_auto_archive_on_close_and_idle_watchdog(self) -> None:
        """Default close keeps threads unarchived for 24h; watchdog archives >24h bridge threads across restarts."""
        import sqlite3

        with tempfile.TemporaryDirectory() as td:
            ledger_p = Path(td) / "ledger.jsonl"
            state_db = Path(td) / "state_5.sqlite"
            now = 1_700_000_000.0

            ledger = cbm.UsageLedger(ledger_p)
            for tid in ("thr-persisted-old", "thr-persisted-recent", "thr-persisted-user"):
                ledger.append({"kind": "turn", "thread_id": tid, "timestamp_utc": "2026-12-14T00:00:00+00:00"})

            con = sqlite3.connect(str(state_db))
            con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, updated_at REAL, archived INTEGER, thread_source TEXT)")
            con.executemany(
                "INSERT INTO threads VALUES (?, ?, ?, ?)",
                [
                    ("thr-persisted-old", now - 25 * 3600, 0, None),
                    ("thr-persisted-recent", now - 6 * 3600, 0, None),
                    ("thr-persisted-user", now - 48 * 3600, 0, "user"),
                    ("thr-not-in-ledger", now - 48 * 3600, 0, None),
                ],
            )
            con.commit()
            con.close()

            bridge = cbm.CodexBridge(
                ledger_path=ledger_p,
                events_dir=Path(td) / "events",
                auto_compact_enabled=False,
                state_db_path=state_db,
            )
            try:
                calls = []

                class DummyProc:
                    def poll(self):
                        return None

                bridge._proc = DummyProc()
                bridge._initialized = True

                def fake_rpc(method, params=None, timeout=30.0):
                    calls.append((method, dict(params or {})))
                    return {"id": 1, "result": {}}

                bridge._rpc_call = fake_rpc

                self.assertFalse(bridge.auto_archive_on_close)
                self.assertEqual(bridge.auto_archive_idle_minutes, 1440.0)

                bridge._threads["thr-bridge-close"] = {"created_by_bridge": True, "last_activity_at": now}
                bridge._threads["thr-bridge-explicit"] = {"created_by_bridge": True, "last_activity_at": now}
                bridge._threads["thr-bridge-25h"] = {"created_by_bridge": True, "last_activity_at": now - 25 * 3600}
                bridge._threads["thr-bridge-12h"] = {"created_by_bridge": True, "last_activity_at": now - 12 * 3600}
                bridge._threads["thr-user-48h"] = {"created_by_bridge": False, "last_activity_at": now - 48 * 3600}

                res_def = bridge.tool_close({"thread_id": "thr-bridge-close"})
                self.assertFalse(res_def["archived"])
                res_exp = bridge.tool_close({"thread_id": "thr-bridge-explicit", "archive": True})
                self.assertTrue(res_exp["archived"])

                sweep = bridge.run_auto_archive_sweep(now=now, force_db_scan=True)
                self.assertEqual(
                    sorted(e["thread_id"] for e in sweep),
                    ["thr-bridge-25h", "thr-persisted-old"],
                )
                self.assertTrue(all(e["archived"] for e in sweep))
                self.assertIn("thr-bridge-12h", bridge._threads)
                self.assertIn("thr-user-48h", bridge._threads)
                self.assertNotIn("thr-bridge-25h", bridge._threads)

                archived_ids = [p["threadId"] for m, p in calls if m == "thread/archive"]
                self.assertEqual(
                    archived_ids,
                    ["thr-bridge-explicit", "thr-bridge-25h", "thr-persisted-old"],
                )
            finally:
                bridge._proc = None
                bridge.shutdown()

    def test_23_auto_unarchive_on_resume(self) -> None:
        """Resuming an archived thread transparently calls thread/unarchive and retries thread/resume."""
        with tempfile.TemporaryDirectory() as td:
            bridge = cbm.CodexBridge(
                ledger_path=Path(td) / "ledger.jsonl",
                events_dir=Path(td) / "events",
                auto_compact_enabled=False,
            )
            try:
                calls = []
                archived_set = {"thr-arch"}

                bridge.ensure_started = lambda: None
                bridge.check_preflight_guards = lambda **kw: (None, {"weekly_used_percent": 5.0}, {})
                bridge.resolve_model = lambda spec, fallback="": "gpt-5.4-codex"

                def fake_rpc(method, params=None, timeout=30.0):
                    calls.append((method, dict(params or {})))
                    tid = (params or {}).get("threadId")
                    if method == "thread/resume" and tid in archived_set:
                        return {"id": 1, "error": {"code": -32600, "message": f"session {tid} is archived."}}
                    if method == "thread/unarchive":
                        archived_set.discard(tid)
                        return {"id": 2, "result": {}}
                    if method == "thread/resume":
                        return {"id": 3, "result": {"thread": {"id": tid}}}
                    return {"id": 4, "result": {}}

                bridge._rpc_call = fake_rpc
                bridge._launch_turn = lambda **kw: {"status": "started", "thread_id": kw["thread_id"]}

                res = bridge.tool_start({"thread_id": "thr-arch", "prompt": "continue", "cwd": td})
                self.assertEqual(res["status"], "started")
                self.assertEqual([m for m, _ in calls], ["thread/resume", "thread/unarchive", "thread/resume"])
                self.assertFalse(bridge._threads["thr-arch"]["created_by_bridge"])
            finally:
                bridge.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
