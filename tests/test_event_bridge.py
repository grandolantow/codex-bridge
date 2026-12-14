#!/usr/bin/env python3
"""Comprehensive 0-token unit & integration tests for codex-bridge P1 Event Bridge,
150s MCP timeout cap, concurrent stdio tools/call dispatch, interrupt source separation,
background interrupt_timeout timer, codex_poll, and watch_codex_turn.py.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import uuid
from unittest import mock
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = TESTS_DIR.parent
SERVER_DIR = PLUGIN_DIR / "server"
WATCHER_SCRIPT = PLUGIN_DIR / "scripts" / "watch_codex_turn.py"

sys.path.insert(0, str(SERVER_DIR))
sys.path.insert(0, str(PLUGIN_DIR / "scripts"))
import codex_bridge_mcp as cbm  # noqa: E402
import watch_codex_turn as wct  # noqa: E402


EVENT_MOCK_APP_SERVER = textwrap.dedent(
    r'''
    import json, os, sys, threading, time

    state = json.loads(os.environ.get("MOCK_STATE_JSON", "{}"))
    lock = threading.Lock()
    thread_seq = 0
    turn_seq = 0
    pending_replies = {}
    reply_cond = threading.Condition(lock)
    interrupted_turns = set()

    def send(obj):
        with lock:
            sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    def run_turn(thread_id, turn_id, prompt):
        scenario = state.get("scenario", "delayed_complete")
        time.sleep(0.05)

        if scenario == "delayed_complete":
            delay = float(state.get("delay_sec", 0.35))
            send({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "commandExecution", "command": "echo hi"}}})
            time.sleep(delay)
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "agentMessage", "id": "m1", "text": f"DONE:{prompt}"}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}}})

        elif scenario == "needs_input_then_complete":
            time.sleep(0.15)
            req_id = f"srv-{turn_id}"
            send({
                "jsonrpc": "2.0", "id": req_id, "method": "item/tool/requestUserInput",
                "params": {"threadId": thread_id, "turnId": turn_id, "questions": [{"id": "q1", "question": "Proceed?"}]}
            })
            with lock:
                while req_id not in pending_replies:
                    reply_cond.wait(timeout=0.05)
                ans = pending_replies.pop(req_id)
            time.sleep(0.15)
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "agentMessage", "id": "m2", "text": f"RESUMED:{ans}"}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}}})

        elif scenario == "guard_step_checkpoint":
            for i in range(1, 5):
                send({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "commandExecution", "command": f"step_{i}"}}})
                time.sleep(0.03)
            deadline = time.time() + 2.0
            while time.time() < deadline:
                with lock:
                    if turn_id in interrupted_turns:
                        break
                time.sleep(0.02)
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "interrupted"}}})

        elif scenario == "manual_interrupt_ack":
            deadline = time.time() + 5.0
            while time.time() < deadline:
                with lock:
                    if turn_id in interrupted_turns:
                        break
                time.sleep(0.02)
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "interrupted"}}})

        elif scenario == "interrupt_no_ack":
            # Never emit turn/completed after interrupt -> forces background interrupt_timeout
            time.sleep(5.0)

        elif scenario == "crash_mid_turn":
            time.sleep(0.15)
            os._exit(9)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        if "id" in msg and "method" not in msg:
            with lock:
                pending_replies[msg["id"]] = msg.get("result")
                reply_cond.notify_all()
            continue
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"userAgent": "mock-event-test"}})
        elif method == "initialized":
            pass
        elif method == "model/list":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"data": [{"id": "gpt-5.4-codex", "isDefault": True, "hidden": False}]}})
        elif method == "account/rateLimits/read":
            send({"jsonrpc": "2.0", "id": req_id, "result": {
                "rateLimits": {
                    "planType": "pro",
                    "primary": {"usedPercent": 2, "windowDurationMins": 300, "resetsAt": int(time.time()) + 3600},
                    "secondary": {"usedPercent": 4, "windowDurationMins": 10080, "resetsAt": int(time.time()) + 500000},
                    "credits": {"hasCredits": True, "unlimited": False, "balance": "80124.28"},
                }
            }})
        elif method == "thread/start":
            thread_seq += 1
            send({"jsonrpc": "2.0", "id": req_id, "result": {"thread": {"id": f"thr-{thread_seq}"}}})
        elif method == "turn/start":
            turn_seq += 1
            tid = params["threadId"]
            turn_id = f"turn-{turn_seq}"
            prompt = (params.get("input") or [{}])[0].get("text", "")
            send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": turn_id, "status": "inProgress"}}})
            threading.Thread(target=run_turn, args=(tid, turn_id, prompt), daemon=True).start()
        elif method == "turn/interrupt":
            with lock:
                interrupted_turns.add(params.get("turnId"))
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "thread/unsubscribe":
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif req_id is not None:
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    '''
)


class EventBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        # Inherit the sandbox's temp ACL. Python 3.14's Windows mode 0700
        # can exclude the restricted token that created the directory.
        self.tmp_dir = Path(tempfile.gettempdir()) / f"bridge-test-{uuid.uuid4().hex}"
        self.tmp_dir.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp_dir)
        self.mock_script = self.tmp_dir / "mock_event_server.py"
        self.mock_script.write_text(EVENT_MOCK_APP_SERVER, encoding="utf-8")
        self.orig_resolve = cbm.resolve_codex_base_cmd
        self.orig_env = os.environ.get("MOCK_STATE_JSON")
        self.bridges: list[cbm.CodexBridge] = []

    def tearDown(self) -> None:
        for b in self.bridges:
            try:
                b.shutdown()
            except Exception:
                pass
        cbm.resolve_codex_base_cmd = self.orig_resolve
        if self.orig_env is None:
            os.environ.pop("MOCK_STATE_JSON", None)
        else:
            os.environ["MOCK_STATE_JSON"] = self.orig_env

    def make_bridge(self, state: dict, *, interrupt_grace: float = 0.35) -> cbm.CodexBridge:
        os.environ["MOCK_STATE_JSON"] = json.dumps(state)
        cbm.resolve_codex_base_cmd = lambda: [sys.executable, "-u", str(self.mock_script)]
        b = cbm.CodexBridge(
            ledger_path=self.tmp_dir / f"ledger_{len(self.bridges)}.jsonl",
            events_dir=self.tmp_dir / "events",
            interrupt_grace_seconds=interrupt_grace,
            auto_compact_enabled=False,
        )
        self.bridges.append(b)
        return b

    def test_01_wait_cap_under_180s_mcp_timeout(self) -> None:
        self.assertLessEqual(cbm.MAX_WAIT_SECONDS, 150.0)
        self.assertEqual(cbm.ADAPTIVE_WAIT_SCHEDULE, (120.0, 150.0))
        b = self.make_bridge({"scenario": "delayed_complete", "delay_sec": 0.1})
        st = b.tool_status()
        self.assertEqual(st["defaults"]["max_wait_seconds"], 150.0)
        self.assertEqual(st["defaults"]["adaptive_wait_schedule"], [120.0, 150.0])
        self.assertIn("events_root", st["defaults"])
        self.assertEqual(st["defaults"]["bridge_pid"], os.getpid())

    def test_02_fast_dispatch_watcher_zero_poll_and_codex_poll(self) -> None:
        b = self.make_bridge({"scenario": "delayed_complete", "delay_sec": 0.45})
        # Start with very short wait so we immediately get in_progress + watch_key/events_dir
        r0 = b.tool_start({"role": "code", "prompt": "async-work", "cwd": str(self.tmp_dir), "wait_seconds": 0.1})
        # wait_for_turn floors at 0.5s; verify with delay > 0.6s in next assertion
        self.assertIn("watch_key", r0)
        self.assertTrue(r0["events_dir"])

        b2 = self.make_bridge({"scenario": "delayed_complete", "delay_sec": 0.9})
        r1 = b2.tool_start({"role": "code", "prompt": "overlap", "cwd": str(self.tmp_dir), "wait_seconds": 0.5})
        self.assertEqual(r1["status"], "in_progress")
        self.assertEqual(r1["event_seq"], 0)
        self.assertEqual(r1["published_seq"], 0)
        self.assertEqual(r1["generated_seq"], 0)

        # Mid-turn minimal poll is non-blocking
        t0 = time.monotonic()
        p_mid = b2.tool_poll({"thread_id": r1["thread_id"], "turn_id": r1["turn_id"], "detail": "minimal"})
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertEqual(p_mid["status"], "in_progress")
        self.assertEqual(p_mid["watch_key"], r1["watch_key"])
        health = json.loads((b2.events_root / ".bridge_instance.json").read_bytes())
        self.assertTrue(health["reader_alive"])

        # External CLI watcher exits 0 as soon as completion event is published
        proc = subprocess.run(
            [
                sys.executable, "-B", str(WATCHER_SCRIPT),
                "--watch-dir", r1["events_dir"],
                "--watch-key", r1["watch_key"],
                "--after-seq", str(r1["event_seq"]),
                "--instance-id", r1["instance_id"],
                "--thread-id", r1["thread_id"],
                "--turn-id", r1["turn_id"],
                "--timeout", "5",
                "--poll-interval", "0.05",
                "--bridge-pid", str(os.getpid()),
            ],
            capture_output=True, text=True, encoding="utf-8", timeout=8,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        ev = json.loads(proc.stdout.strip())
        self.assertEqual(ev["event"], "completed")
        self.assertEqual(ev["seq"], 1)
        self.assertEqual(ev["thread_id"], r1["thread_id"])
        self.assertEqual(ev["turn_id"], r1["turn_id"])
        # Confirm no sensitive payload leaked into event file
        for forbidden in ("prompt", "agent_message", "diff_preview"):
            self.assertNotIn(forbidden, ev)

        b2.flush_events()
        # Full poll returns complete result instantaneously without blocking
        p_done = b2.tool_poll({"thread_id": r1["thread_id"], "turn_id": r1["turn_id"], "detail": "full"})
        self.assertEqual(p_done["status"], "completed")
        self.assertEqual(p_done["agent_message"], "DONE:overlap")
        self.assertEqual(p_done["event_seq"], 1)

    def test_03_delayed_watcher_startup_and_thread_reuse_isolation(self) -> None:
        b = self.make_bridge({"scenario": "delayed_complete", "delay_sec": 0.05})
        r1 = b.tool_start({"role": "code", "prompt": "turn-one", "cwd": str(self.tmp_dir), "wait_seconds": 3})
        self.assertEqual(r1["status"], "completed")
        b.flush_events()

        # Watcher started AFTER turn already completed still receives seq=1 immediately
        rc, ev1 = wct.watch_turn(
            watch_dir=Path(r1["events_dir"]),
            after_seq=0,
            watch_key=r1["watch_key"],
            timeout=2.0,
            poll_interval=0.05,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(ev1["event"], "completed")
        self.assertEqual(ev1["turn_id"], r1["turn_id"])

        # Second turn on SAME thread_id gets a fresh watch_key and isolated events_dir
        r2 = b.tool_start({
            "role": "code", "prompt": "turn-two", "cwd": str(self.tmp_dir),
            "thread_id": r1["thread_id"], "wait_seconds": 3,
        })
        self.assertEqual(r2["status"], "completed")
        self.assertNotEqual(r2["watch_key"], r1["watch_key"])
        self.assertNotEqual(r2["events_dir"], r1["events_dir"])

        # Polling with old turn_id reports stale_turn
        stale = b.tool_poll({"thread_id": r1["thread_id"], "turn_id": r1["turn_id"]})
        self.assertEqual(stale["status"], "stale_turn")
        self.assertEqual(stale["actual_turn_id"], r2["turn_id"])

    def test_04_multi_seq_needs_user_response_then_completed(self) -> None:
        b = self.make_bridge({"scenario": "needs_input_then_complete"})
        r1 = b.tool_start({"role": "code", "prompt": "ask", "cwd": str(self.tmp_dir), "wait_seconds": 3})
        self.assertEqual(r1["status"], "needs_user_response")
        self.assertEqual(r1["generated_seq"], 1)
        b.flush_events()
        self.assertEqual(b.tool_poll({"thread_id": r1["thread_id"]})["event_seq"], 1)

        # Verify codex_status also exposes effective_status=needs_user_response & has_pending_request=True
        st = b.tool_status()
        t_entry = next(x for x in st["active_threads"] if x["thread_id"] == r1["thread_id"])
        self.assertEqual(t_entry["effective_status"], "needs_user_response")
        self.assertTrue(t_entry["has_pending_request"])
        self.assertEqual(t_entry["event_seq"], 1)

        rc1, ev1 = wct.watch_turn(watch_dir=Path(r1["events_dir"]), after_seq=0, watch_key=r1["watch_key"], timeout=2.0)
        self.assertEqual(rc1, 0)
        self.assertEqual(ev1["event"], "needs_user_response")
        self.assertEqual(ev1["seq"], 1)

        # Respond and watch strictly after seq=1 for seq=2 completion
        r2 = b.tool_respond({"thread_id": r1["thread_id"], "answers": {"q1": {"answers": ["Go"]}}, "wait_seconds": 3})
        self.assertEqual(r2["status"], "completed")
        self.assertEqual(r2["generated_seq"], 2)
        b.flush_events()
        self.assertEqual(b.tool_poll({"thread_id": r2["thread_id"]})["event_seq"], 2)

        rc2, ev2 = wct.watch_turn(watch_dir=Path(r1["events_dir"]), after_seq=1, watch_key=r1["watch_key"], timeout=2.0)
        self.assertEqual(rc2, 0)
        self.assertEqual(ev2["event"], "completed")
        self.assertEqual(ev2["seq"], 2)

    def test_05_guard_pause_vs_manual_interrupt_distinction(self) -> None:
        # 1. Step checkpoint guard -> paused_by_guard + guard_kind=step_checkpoint + interrupt_source=guard
        b1 = self.make_bridge({"scenario": "guard_step_checkpoint"})
        r1 = b1.tool_start({"role": "code", "prompt": "loop", "cwd": str(self.tmp_dir), "max_tool_calls": 2, "wait_seconds": 3})
        self.assertEqual(r1["status"], "paused_by_guard")
        self.assertEqual(r1["guard_kind"], "step_checkpoint")
        self.assertEqual(r1["interrupt_source"], "guard")
        b1.flush_events()
        rc1, ev1 = wct.watch_turn(watch_dir=Path(r1["events_dir"]), after_seq=0, timeout=2.0)
        self.assertEqual(rc1, 0)
        self.assertEqual(ev1["event"], "paused_by_guard")
        self.assertEqual(ev1["guard_kind"], "step_checkpoint")
        self.assertEqual(ev1["interrupt_source"], "guard")

        # 2. Manual interrupt -> status=interrupted, guard_reason=None, guard_kind=None, interrupt_source=manual
        b2 = self.make_bridge({"scenario": "manual_interrupt_ack"})
        r2 = b2.tool_start({"role": "code", "prompt": "cancel", "cwd": str(self.tmp_dir), "wait_seconds": 0.5})
        self.assertEqual(r2["status"], "in_progress")
        r_int = b2.tool_interrupt({"thread_id": r2["thread_id"], "reason": "user_cancelled"})
        self.assertEqual(r_int["status"], "interrupted")
        self.assertIsNone(r_int["guard_reason"])
        self.assertIsNone(r_int["guard_kind"])
        self.assertEqual(r_int["interrupt_source"], "manual")
        self.assertEqual(r_int["interrupt_reason"], "user_cancelled")
        b2.flush_events()
        rc2, ev2 = wct.watch_turn(watch_dir=Path(r2["events_dir"]), after_seq=0, timeout=2.0)
        self.assertEqual(rc2, 0)
        self.assertEqual(ev2["event"], "interrupted")
        self.assertIsNone(ev2["guard_kind"])
        self.assertEqual(ev2["interrupt_source"], "manual")

    def test_06_background_interrupt_timeout_without_codex_wait(self) -> None:
        """Even if caller NEVER calls codex_wait, background timer must advance turn to interrupt_timeout and publish event."""
        b = self.make_bridge({"scenario": "interrupt_no_ack"}, interrupt_grace=0.3)
        r1 = b.tool_start({"role": "code", "prompt": "stuck", "cwd": str(self.tmp_dir), "wait_seconds": 0.5})
        self.assertEqual(r1["status"], "in_progress")

        # Trigger guard interrupt directly without calling wait_for_turn
        with b._lock:
            turn = b._active_turns[r1["thread_id"]]
            b._trigger_interrupt_locked(turn, "model_steps_limit (200/200)", source="guard")

        # Watcher (NOT codex_wait!) must wake up with interrupt_timeout shortly after 0.3s
        rc, ev = wct.watch_turn(watch_dir=Path(r1["events_dir"]), after_seq=0, timeout=3.0, poll_interval=0.05)
        self.assertEqual(rc, 0)
        self.assertEqual(ev["event"], "interrupt_timeout")
        self.assertEqual(ev["status"], "interrupt_timeout")
        p = b.tool_poll({"thread_id": r1["thread_id"]})
        self.assertEqual(p["status"], "interrupt_timeout")

    def test_07_app_server_unexpected_exit_publishes_event(self) -> None:
        b = self.make_bridge({"scenario": "crash_mid_turn"})
        r1 = b.tool_start({"role": "code", "prompt": "crash", "cwd": str(self.tmp_dir), "wait_seconds": 3})
        self.assertEqual(r1["status"], "failed")
        b.flush_events()
        rc, ev = wct.watch_turn(watch_dir=Path(r1["events_dir"]), after_seq=0, timeout=2.0)
        self.assertEqual(rc, 0)
        self.assertEqual(ev["event"], "app_server_exited")

    def test_08_concurrent_two_threads_and_no_stdio_head_of_line_blocking(self) -> None:
        """Verifies a blocking codex_wait does NOT block codex_poll on the MCP stdio server."""
        b = self.make_bridge({"scenario": "delayed_complete", "delay_sec": 1.2})
        r1 = b.tool_start({"role": "code", "prompt": "long-task", "cwd": str(self.tmp_dir), "wait_seconds": 0.5})
        self.assertEqual(r1["status"], "in_progress")

        # Test MCPStdioServer concurrent dispatch directly with piped responses
        srv = cbm.MCPStdioServer(b)
        responses: dict[int, tuple[float, dict]] = {}
        resp_ev = threading.Event()

        def capture_write(obj: dict) -> None:
            responses[obj["id"]] = (time.monotonic(), obj)
            if len(responses) == 2:
                resp_ev.set()

        srv._write_json = capture_write  # type: ignore[method-assign]

        t_start = time.monotonic()
        t_wait = threading.Thread(
            target=srv._handle_and_reply,
            args=({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "codex_wait", "arguments": {"thread_id": r1["thread_id"], "wait_seconds": 60}}},),
        )
        t_wait.start()
        time.sleep(0.05)
        t_poll = threading.Thread(
            target=srv._handle_and_reply,
            args=({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "codex_poll", "arguments": {"thread_id": r1["thread_id"]}}},),
        )
        t_poll.start()

        self.assertTrue(resp_ev.wait(timeout=5.0))
        t_wait.join(timeout=2.0)
        t_poll.join(timeout=2.0)

        poll_ts, poll_resp = responses[11]
        wait_ts, wait_resp = responses[10]
        # codex_poll MUST finish well before the ~1.2s codex_wait finishes!
        self.assertLess(poll_ts - t_start, 0.4)
        self.assertLess(poll_ts, wait_ts)
        poll_body = json.loads(poll_resp["result"]["content"][0]["text"])
        wait_body = json.loads(wait_resp["result"]["content"][0]["text"])
        self.assertEqual(poll_body["status"], "in_progress")
        self.assertEqual(wait_body["status"], "completed")

    def test_09_watcher_detects_dead_bridge_pid_and_ignores_tmp_files(self) -> None:
        wdir = self.tmp_dir / "dead_bridge_test"
        wdir.mkdir(parents=True, exist_ok=True)
        # Drop an incomplete .tmp file that watcher must ignore
        (wdir / "000001.abc.tmp").write_text("{partial", encoding="utf-8")

        # Spawn and immediately exit a dummy child process to get a guaranteed dead PID
        dummy = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = dummy.pid
        dummy.wait(timeout=5)

        rc, payload = wct.watch_turn(
            watch_dir=wdir,
            after_seq=0,
            timeout=5.0,
            poll_interval=0.05,
            bridge_pid=dead_pid,
        )
        self.assertEqual(rc, 2)
        self.assertEqual(payload["event"], "bridge_exited")

    def active(self, bridge):
        key = uuid.uuid4().hex
        turn = cbm.ActiveTurnState(
            thread_id="thread", turn_id="turn", role="code", model="test", effort="medium",
            sandbox="read-only", service_tier="default", max_tool_calls=10, max_model_steps=10,
            max_turn_blended_tokens=1000, max_weekly_quota_pct=80, max_weekly_delta_24h_pct=20,
            override_quota=False, override_24h_quota=False, allow_credit_spend=False,
            turn_start_blended=0, baseline_24h_pct=None, max_credits_in_window=None,
            expected_resets_at=None, watch_key=key, events_dir=bridge.events_root / key,
        )
        bridge._active_turns[turn.thread_id] = turn
        return turn

    @staticmethod
    def complete(bridge, **fields):
        bridge._handle_message({"method": "turn/completed", "params": {
            "threadId": "thread", "turn": {"id": "turn", **fields},
        }})

    @staticmethod
    def request(bridge, rpc_id, turn_id="turn"):
        bridge._handle_message({"method": "item/tool/requestUserInput", "id": rpc_id,
                                "params": {"threadId": "thread", "turnId": turn_id}})

    def test_10_unknown_terminal_status_requires_reconciliation(self):
        b = self.make_bridge({})
        for raw in ("inProgress", "unknown", " ", False, 0):
            with self.subTest(raw=raw):
                t = self.active(b)
                self.complete(b, status=raw)
                self.complete(b, status="completed")  # late duplicate cannot undo a terminal state
                b.flush_events()
                snap = t.snapshot()
                self.assertEqual(snap["status"], "protocol_error")
                self.assertEqual(snap["error"]["raw_status"], raw)
                self.assertIs(snap["error"]["reconciliation_required"], True)
                self.assertEqual(snap["generated_seq"], 1)
                rc, event = wct.watch_turn(watch_dir=t.events_dir, timeout=1)
                self.assertEqual((rc, event["event"]), (0, "protocol_error"))

    def test_11_terminal_aliases_and_missing_status(self):
        b = self.make_bridge({})
        for expected, values in [
            ("completed", ("success", "succeeded", "completed", "complete", "", None)),
            ("failed", ("failed", "error")), ("interrupted", ("cancelled", "interrupted")),
        ]:
            for value in values:
                with self.subTest(raw=value):
                    t = self.active(b)
                    self.complete(b, status=value)
                    self.assertEqual(t.status, expected)
                    self.assertIsNotNone(t.completed_monotonic)
        for fields, expected in [({}, "completed"), ({"error": {"message": "failed"}}, "failed")]:
            t = self.active(b)
            self.complete(b, **fields)
            self.assertEqual(t.status, expected)
        b.flush_events()

    def test_12_transient_replace_retries_and_health(self):
        b = self.make_bridge({})
        b.event_publish_retry_delays = (0.001, 0.002)
        t = self.active(b)
        marker = b.events_root / ".bridge_instance.json"
        initial = json.loads(marker.read_bytes())
        self.assertTrue(initial["writer_alive"])
        self.assertFalse(initial["reader_alive"])
        self.assertEqual(initial["bridge_marker"], "codex-bridge-events")
        replace = os.replace
        attempts = []

        def flaky(src, dest):
            if dest.name == "000001.json":
                attempts.append(t.event_seq)
                if len(attempts) <= 2:
                    raise PermissionError("locked event")
            replace(src, dest)

        with mock.patch.object(cbm.os, "replace", side_effect=flaky), mock.patch.object(cbm.time, "sleep") as sleep:
            with b._lock:
                self.complete(b, status="completed")
                self.assertEqual((t.generated_seq, t.event_seq), (1, 0))
            b.flush_events()
            self.assertEqual(sleep.call_args_list, [mock.call(0.001), mock.call(0.002)])
        self.assertEqual(attempts, [0, 0, 0])
        for snap in (t.minimal_snapshot(), t.snapshot()):
            self.assertEqual([snap[k] for k in ("event_seq", "generated_seq", "published_seq")], [1, 1, 1])
            self.assertIsNone(snap["last_publish_error"])
            self.assertTrue(snap["last_publish_attempt_at"])
        self.assertFalse(list(t.events_dir.glob("*.tmp")))
        self.assertEqual(b._event_writer_errors, 2)
        self.assertIn("locked event", b._last_writer_error)
        b.tool_poll({"thread_id": "thread"})
        info = json.loads(marker.read_bytes())
        self.assertEqual(info["writer_errors"], 2)
        self.assertEqual(info["instance_id"], b.instance_id)
        self.assertEqual(info["bridge_pid"], os.getpid())
        self.assertGreaterEqual(info["heartbeat_utc"], initial["heartbeat_utc"])
        b.shutdown()
        self.assertFalse(json.loads(marker.read_bytes())["writer_alive"])

    def test_13_persistent_failure_no_false_cursor_then_recovery(self):
        b = self.make_bridge({})
        b.event_publish_retry_delays = (0, 0)
        t = self.active(b)
        replace = os.replace

        def blocked(src, dest):
            if dest.name == "000001.json":
                raise OSError("permanent")
            replace(src, dest)

        with mock.patch.object(cbm.os, "replace", side_effect=blocked):
            self.request(b, 1)
            b.flush_events()
        snap = b.tool_poll({"thread_id": "thread"})
        self.assertEqual(snap["generated_seq"], 1)
        self.assertEqual(snap["event_seq"], 0)
        self.assertEqual(snap["published_seq"], 0)
        self.assertIn("permanent", snap["last_publish_error"])
        self.assertEqual(b._event_writer_errors, 3)
        self.assertFalse(list(t.events_dir.iterdir()))
        self.complete(b, status="failed")
        b.flush_events()
        self.assertIsNone(t.last_publish_error)
        self.assertEqual(t.published_seq, 2)

    def test_14_result_failure_suppresses_terminal_file(self):
        b = self.make_bridge({})
        b.event_publish_retry_delays = (0,)
        t = self.active(b)
        original = Path.open

        def fail_open(path, *args, **kwargs):
            if path.name.startswith("result.") and path.suffix == ".tmp":
                raise PermissionError("result unavailable")
            return original(path, *args, **kwargs)

        with mock.patch.object(Path, "open", fail_open):
            self.complete(b, status="completed")
            b.flush_events()
        self.assertIn("result unavailable", t.last_publish_error)
        self.assertEqual(t.event_seq, 0)
        self.assertIsNone(t.full_output_path)
        self.assertFalse(list(t.events_dir.iterdir()))

    def test_15_full_multilingual_result_precedes_event(self):
        b = self.make_bridge({})
        t = self.active(b)
        message = "\u6d4b\u8bd5 Arabic \u0645\u0631\u062d\u0628\u0627 \U0001f680\r\n" * 8000
        diff = "+\u66f4\u65b0\n" * 2000
        for method, params in [("item/completed", {"item": {"type": "agentMessage", "text": message}}),
                               ("turn/diff/updated", {"diff": diff})]:
            b._handle_message({"method": method, "params": {"threadId": "thread", "turnId": "turn", **params}})
        replace = os.replace
        order = []

        def observe(src, dest):
            if dest.parent == t.events_dir:
                order.append(dest.name)
            replace(src, dest)

        with mock.patch.object(cbm.os, "replace", side_effect=observe):
            self.complete(b, status="completed")
            b.flush_events()
        self.assertEqual(order, ["result.json", "000001.json"])
        snap = b.tool_poll({"thread_id": "thread", "detail": "full"})
        self.assertTrue(snap["agent_message_truncated"])
        self.assertEqual(snap["agent_message"], message[:12000])
        self.assertEqual(snap["agent_message_chars"], len(message))
        data = (t.events_dir / "result.json").read_bytes()
        self.assertGreater(len(data), 100 * 1024)
        result = json.loads(data.decode("utf-8"))
        self.assertEqual(result["agent_message"], message)
        self.assertEqual(result["diff"], diff)
        for key in ("status", "thread_id", "turn_id", "watch_key", "elapsed_seconds", "model_steps",
                    "tool_calls", "turn_blended_tokens", "quota", "error"):
            self.assertEqual(result[key], snap[key])
        self.assertEqual(result["timestamp_utc"], snap["timing"]["completed_utc"])
        event = json.loads((t.events_dir / "000001.json").read_bytes())
        for obj in (snap, event):
            self.assertEqual(obj["full_output_sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(obj["full_output_bytes"], len(data))
            self.assertEqual(Path(obj["full_output_path"]), t.events_dir / "result.json")
        self.assertNotIn("agent_message", event)

    def test_16_frozen_poll_timing_and_short_message(self):
        b = self.make_bridge({})
        t = self.active(b)
        t.agent_chunks.extend(["a", "b"])
        t.started_monotonic -= 5
        self.complete(b, status="cancelled")
        b.flush_events()
        first = b.tool_poll({"thread_id": "thread", "detail": "full"})
        time.sleep(0.04)
        second = b.tool_poll({"thread_id": "thread"})
        self.assertEqual(first["elapsed_seconds"], second["elapsed_seconds"])
        self.assertGreaterEqual(first["elapsed_seconds"], 5)
        self.assertEqual(first["timing"], second["timing"])
        self.assertEqual(first["timing"]["execution_seconds"], first["elapsed_seconds"])
        self.assertGreaterEqual(first["timing"]["publish_latency_ms"], 0)
        self.assertFalse(first["agent_message_truncated"])
        self.assertEqual(first["agent_message_chars"], 2)

    def test_17_pending_fifo_targeting_stale_and_duplicate_requests(self):
        b = self.make_bridge({})
        t = self.active(b)
        with mock.patch.object(b, "_rpc_reply_server_request") as reply:
            self.request(b, "stale", "old-turn")
            reply.assert_called_once_with("stale", {"decision": "decline"})
            self.assertEqual(t.generated_seq, 0)
            self.request(b, 0)
            self.request(b, "two")
            self.request(b, 0)
            self.assertEqual(t.generated_seq, 2)
            snap = t.snapshot()
            self.assertEqual(snap["pending_requests_count"], 2)
            self.assertEqual(snap["pending_request_ids"], [0, "two"])
            self.assertEqual(snap["pending_request"]["rpc_id"], 0)
            self.assertEqual(snap["pending_request"]["thread_id"], "thread")
            self.assertEqual(snap["pending_request"]["turn_id"], "turn")
            args = {"thread_id": "thread", "answers": {}}
            self.assertEqual(b.tool_respond({**args, "request_id": "missing"})["status"], "error")
            remaining = b.tool_respond({**args, "request_id": "two"})
            reply.assert_called_with("two", {"answers": {}})
            self.assertEqual(remaining["pending_request_ids"], [0])
            self.request(b, 3)
            remaining = b.tool_respond(args)
            reply.assert_called_with(0, {"answers": {}})
            self.assertEqual(remaining["pending_request_ids"], [3])
            self.assertEqual(snap["pending_request"]["state"], "pending")
        b.flush_events()

    def test_18_rpc_write_and_flush_failures_preserve_request(self):
        b = self.make_bridge({})
        t = self.active(b)
        self.request(b, "first")
        self.request(b, "next")
        req = t.pending_request
        proc = mock.Mock()
        proc.poll.return_value = None
        with mock.patch.object(b, "_proc", proc):
            for op in ("write", "flush"):
                with self.subTest(op=op):
                    def fail(*args):
                        self.assertEqual(req["state"], "sending")
                        raise BrokenPipeError(op)
                    with mock.patch.object(proc.stdin, op, side_effect=fail):
                        response = b.tool_respond({"thread_id": "thread", "answers": {}})
                    self.assertIn("delivery_unknown", response["error"])
                    self.assertIn(op, response["error"])
                    self.assertEqual(response["pending_request_ids"], ["first", "next"])
                    self.assertEqual(t.pending_request["state"], "delivery_unknown")
            response = b.tool_respond({"thread_id": "thread", "request_id": "first", "answers": {}})
            self.assertEqual(req["state"], "sent")
            self.assertEqual(response["pending_request_ids"], ["next"])
            self.assertEqual(response["status"], "needs_user_response")
        b.flush_events()

    def test_19_corrupt_head_never_skipped(self):
        directory = self.tmp_dir / "watch"
        directory.mkdir()
        first = directory / "000001.json"
        valid = {"schema": 1, "watch_key": "key", "seq": 2, "event": "completed"}
        (directory / "000002.json").write_text(json.dumps(valid))
        for bad in (b"{broken", b"\xff", b"null"):
            with self.subTest(bad=bad):
                first.write_bytes(bad)
                with mock.patch.object(wct.time, "sleep") as sleep:
                    rc, event = wct.watch_turn(watch_dir=directory, watch_key="key", max_corrupt_retries=4, timeout=1)
                self.assertEqual(sleep.call_count, 3)
                self.assertEqual(rc, 3)
                self.assertEqual(event["event"], "reconciliation_required")
                self.assertEqual(event["corrupt_seq"], 1)
                self.assertEqual(event["corrupt_file"], str(first))
                self.assertEqual(event["watch_dir"], str(directory))
                self.assertEqual(event["watch_key"], "key")
                self.assertEqual(event["after_seq"], 0)
                self.assertTrue(event["reason"])
                self.assertIn("elapsed_seconds", event)
        self.assertEqual(wct.watch_turn(watch_dir=directory, after_seq=1, timeout=1), (0, valid))

    def test_20_schema_sequence_and_identity_validation(self):
        directory = self.tmp_dir / "watch"
        directory.mkdir()
        path = directory / "000001.json"
        ids = dict(watch_key="key", instance_id="i", thread_id="t", turn_id="u")
        valid = dict(schema=1, seq=1, event="completed", **ids)
        for bad in ({"schema": 2}, {"schema": True}, {"seq": "1"}, {"seq": True}, {"seq": 2},
                    {"event": "   "}, {"event": 1}, *({key: "wrong"} for key in ids)):
            with self.subTest(bad=bad):
                path.write_text(json.dumps({**valid, **bad}))
                rc, obj = wct.watch_turn(watch_dir=directory, max_corrupt_retries=1, timeout=1, **ids)
                self.assertEqual(rc, 3)
                self.assertIn(next(iter(bad)), obj["reason"])
        path.write_text(json.dumps(valid))
        self.assertEqual(wct.watch_turn(watch_dir=directory, timeout=1, **ids), (0, valid))

    def test_21_read_lock_recovery_and_exhaustion(self):
        directory = self.tmp_dir / "watch"
        directory.mkdir()
        (directory / "000001.json").touch()
        (directory / "000002.json").write_text('{"schema":1,"seq":2,"event":"completed"}')
        valid = '{"schema":1,"seq":1,"event":"needs_user_response"}'
        with mock.patch.object(Path, "read_text", side_effect=[PermissionError("busy"), valid]):
            rc, obj = wct.watch_turn(watch_dir=directory, timeout=1, poll_interval=0.05)
            self.assertEqual((rc, obj["seq"]), (0, 1))
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("busy")) as read:
            rc, obj = wct.watch_turn(watch_dir=directory, timeout=1, poll_interval=0.05, max_corrupt_retries=2)
            self.assertEqual(read.call_count, 2)
            self.assertEqual((rc, obj["corrupt_seq"]), (3, 1))

    def test_22_pid_reuse_marker_mismatch(self):
        directory = self.tmp_dir / "watch"
        directory.mkdir()
        marker = self.tmp_dir / ".bridge_instance.json"
        info = dict(bridge_marker="codex-bridge-events", instance_id="i", bridge_pid=os.getpid())
        for mismatch in [{"instance_id": "old"}, {"bridge_pid": os.getpid()+1}, {"bridge_marker": "other"}]:
            with self.subTest(mismatch=mismatch):
                marker.write_text(json.dumps({**info, **mismatch}))
                rc, obj = wct.watch_turn(watch_dir=directory, bridge_pid=os.getpid(), instance_id="i",
                                         max_corrupt_retries=1, timeout=1)
                self.assertEqual((rc, obj["corrupt_file"]), (3, str(marker)))

    def test_23_death_checks_must_be_consecutive(self):
        with mock.patch.object(wct, "_pid_is_alive", side_effect=[False, True, False, False]) as alive:
            rc, obj = wct.watch_turn(watch_dir=self.tmp_dir, bridge_pid=123, timeout=2, poll_interval=0.05)
        self.assertEqual(alive.call_count, 4)
        self.assertEqual((rc, obj["event"]), (2, "bridge_exited"))

    @unittest.skipUnless(os.name == "nt", "Windows process handles")
    def test_24_windows_handle_width_and_access_denied(self):
        self.assertTrue(wct._pid_is_alive(os.getpid()))
        kernel = mock.Mock()
        kernel.OpenProcess.return_value = 2**40
        kernel.GetExitCodeProcess.return_value = False
        with mock.patch.object(wct.ctypes, "WinDLL", return_value=kernel) as dll:
            self.assertFalse(wct._pid_is_alive(42))
            dll.assert_called_once_with("kernel32", use_last_error=True)
            self.assertIs(kernel.OpenProcess.restype, wct.wintypes.HANDLE)
            self.assertIs(kernel.GetExitCodeProcess.argtypes[0], wct.wintypes.HANDLE)
            kernel.CloseHandle.assert_called_once_with(2**40)
            kernel.OpenProcess.return_value = None
            with mock.patch.object(wct.ctypes, "get_last_error", return_value=5):
                self.assertTrue(wct._pid_is_alive(42))

    def test_25_prune_only_marked_dead_expired_instances(self):
        b = self.make_bridge({})
        root = b.events_root.parent
        with subprocess.Popen([sys.executable, "-B", "-c", "pass"]) as child:
            child.wait(timeout=5)
            dead = child.pid
        old = time.time() - (cbm.DEFAULT_EVENTS_PRUNE_HOURS + 1) * 3600
        info = dict(bridge_marker="codex-bridge-events", bridge_pid=dead)
        cases = {"unmarked": None, "wrong": {**info, "bridge_marker": "other"},
                 "invalid": {**info, "bridge_pid": None}, "live": {**info, "bridge_pid": os.getpid()},
                 "fresh": info, "dead": info}
        for name, data in cases.items():
            directory = root / name
            directory.mkdir()
            if data:
                (directory / ".bridge_instance.json").write_text(json.dumps(data))
            if name != "fresh":
                os.utime(directory, (old, old))
        b._prune_old_event_dirs(root)
        for name in cases:
            self.assertEqual((root / name).exists(), name != "dead", name)

    def test_26_steer_targets_active_turn_then_delayed_watch(self):
        b = self.make_bridge({"scenario": "manual_interrupt_ack"})
        snap = b.tool_start({"role": "code", "prompt": "steer", "cwd": str(self.tmp_dir), "wait_seconds": 0.5})
        self.assertEqual(snap["status"], "in_progress")
        with mock.patch.object(b, "_rpc_call", wraps=b._rpc_call) as rpc:
            result = b.tool_steer({"thread_id": snap["thread_id"], "instruction": "adjust", "wait_seconds": 0.5})
            rpc.assert_called_once_with("turn/steer", {
                "threadId": snap["thread_id"], "expectedTurnId": snap["turn_id"],
                "input": [{"type": "text", "text": "adjust"}],
            }, timeout=15.0)
        self.assertEqual(result["turn_id"], snap["turn_id"])
        b.tool_interrupt({"thread_id": snap["thread_id"]})
        b.flush_events()
        rc, event = wct.watch_turn(watch_dir=Path(snap["events_dir"]), after_seq=snap["event_seq"],
                                   **{k: snap[k] for k in ("thread_id", "turn_id", "instance_id", "watch_key")},
                                   timeout=1)
        self.assertEqual((rc, event["event"]), (0, "interrupted"))

    def test_27_cli_corrupt_event_returns_structured_exit_three(self):
        directory = self.tmp_dir / "watch"
        directory.mkdir()
        (directory / "000001.json").write_text("{", encoding="utf-8")
        (directory / "000002.json").write_text('{"schema":1,"seq":2,"event":"completed"}', encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-B", str(WATCHER_SCRIPT), "--watch-dir", str(directory),
             "--poll-interval", "0.05", "--timeout", "3"],
            capture_output=True, text=True, encoding="utf-8", timeout=5,
        )
        self.assertEqual(proc.returncode, 3, proc.stderr)
        event = json.loads(proc.stdout)
        self.assertEqual(event["event"], "reconciliation_required")
        self.assertEqual(event["corrupt_seq"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
