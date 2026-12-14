#!/usr/bin/env python3
"""Zero-dependency local turn-event watcher for codex-bridge P1 Event Bridge.

Intended to be launched as a background command (`run_command`, `WaitMsBeforeAsync=500`)
right after `codex_start(..., wait_seconds=3..10)` returns `status="in_progress"`.
Exits immediately with compact JSON on stdout as soon as codex-bridge atomically
publishes an event with `seq > after_seq`, converting Codex turn completion /
user-input / guard-pause / interrupt-timeout into a native push wakeup with ZERO
LLM polling.

Exit codes:
  0   - Observed a turn event (`completed`, `failed`, `interrupted`, `paused_by_guard`,
        `needs_user_response`, `interrupt_timeout`, `protocol_error`, `app_server_exited`)
  2   - Observed that `--bridge-pid` exited without publishing a new event (`bridge_exited`)
  3   - Invalid event or instance identity; reconcile via codex_poll
  124 - Timed out waiting for an event (`watch_timeout`)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

if os.name == "nt":
    import ctypes
    from ctypes import wintypes
else:
    ctypes = None  # type: ignore[assignment]
    wintypes = None  # type: ignore[assignment]

SEQ_FILE_RE = re.compile(r"^(\d+)\.json$")


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt" and ctypes is not None and wintypes is not None:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.GetLastError.argtypes = []
        kernel32.GetLastError.restype = wintypes.DWORD
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            # ERROR_ACCESS_DENIED (5) means process exists but we cannot query it
            return err == 5
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True


class _InvalidFile(Exception):
    def __init__(self, path: Path, seq: Optional[int], reason: str):
        super().__init__(reason)
        self.path = path
        self.seq = seq


def _check_instance(watch_dir: Path, instance_id: str, bridge_pid: Optional[int]) -> None:
    marker = watch_dir.parent / ".bridge_instance.json"
    try:
        info = json.loads(marker.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return  # Standalone / legacy event directories need no marker.
    except (OSError, ValueError, RecursionError) as exc:
        raise _InvalidFile(marker, None, str(exc)) from exc
    if (
        not isinstance(info, dict)
        or info.get("bridge_marker") != "codex-bridge-events"
        or info.get("instance_id") != instance_id
        or (bridge_pid is not None and info.get("bridge_pid") != bridge_pid)
    ):
        raise _InvalidFile(marker, None, "bridge instance or PID mismatch")


def _find_next_event(
    watch_dir: Path,
    after_seq: int,
    expected_watch_key: Optional[str] = None,
    instance_id: Optional[str] = None,
    thread_id: Optional[str] = None,
    turn_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    candidates = []
    try:
        for entry in watch_dir.iterdir():
            match = SEQ_FILE_RE.fullmatch(entry.name)
            if match and (seq := int(match.group(1))) > after_seq:
                candidates.append((seq, entry))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise _InvalidFile(watch_dir, None, str(exc)) from exc

    if not candidates:
        return None
    # Never skip a malformed earlier event to consume a later completion.
    seq, path = min(candidates)
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise _InvalidFile(path, seq, str(exc)) from exc
    if not isinstance(obj, dict):
        raise _InvalidFile(path, seq, "expected JSON object")
    if type(obj.get("schema")) is not int or obj["schema"] != 1:
        raise _InvalidFile(path, seq, "unsupported schema")
    if type(obj.get("seq")) is not int or obj["seq"] != seq:
        raise _InvalidFile(path, seq, "filename/seq mismatch")
    if not isinstance(obj.get("event"), str) or not obj["event"].strip():
        raise _InvalidFile(path, seq, "invalid event")
    for key, expected in (
        ("watch_key", expected_watch_key),
        ("instance_id", instance_id),
        ("thread_id", thread_id),
        ("turn_id", turn_id),
    ):
        if expected is not None and obj.get(key) != expected:
            raise _InvalidFile(path, seq, f"{key} mismatch")
    return obj


def watch_turn(
    *,
    watch_dir: Path,
    after_seq: int = 0,
    watch_key: Optional[str] = None,
    timeout: float = 2700.0,
    poll_interval: float = 0.25,
    bridge_pid: Optional[int] = None,
    instance_id: Optional[str] = None,
    thread_id: Optional[str] = None,
    turn_id: Optional[str] = None,
    max_corrupt_retries: int = 4,
) -> tuple[int, Dict[str, Any]]:
    t0 = time.monotonic()
    deadline = t0 + max(0.1, float(timeout))
    interval = max(0.05, min(float(poll_interval), 5.0))
    dead_checks = 0
    bad_path = None
    failures = 0

    def diagnostic(event: str) -> Dict[str, Any]:
        return {
            "event": event,
            "watch_dir": str(watch_dir),
            "watch_key": watch_key,
            "after_seq": after_seq,
            "elapsed_seconds": round(time.monotonic() - t0, 2),
        }

    while True:
        try:
            if instance_id is not None:
                _check_instance(watch_dir, instance_id, bridge_pid)
            ev = _find_next_event(watch_dir, after_seq, watch_key, instance_id, thread_id, turn_id)
            if ev is not None:
                return 0, ev
            bad_path = None
            failures = 0
            if bridge_pid is not None:
                dead_checks = 0 if _pid_is_alive(bridge_pid) else dead_checks + 1
                if dead_checks >= 2:
                    # One final scan closes the race between directory read and process exit.
                    ev = _find_next_event(watch_dir, after_seq, watch_key, instance_id, thread_id, turn_id)
                    if ev is not None:
                        return 0, ev
                    return 2, {**diagnostic("bridge_exited"), "bridge_pid": bridge_pid}
        except _InvalidFile as exc:
            failures = failures + 1 if bad_path == exc.path else 1
            bad_path = exc.path
            if failures >= max_corrupt_retries or time.monotonic() >= deadline:
                return 3, {
                    **diagnostic("reconciliation_required"),
                    "reason": str(exc),
                    "corrupt_file": str(exc.path),
                    "corrupt_seq": exc.seq,
                }

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 124, diagnostic("watch_timeout")
        time.sleep(min(interval, remaining))


def main(argv: Optional[list[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Watch codex-bridge atomic turn event files.")
    parser.add_argument("--watch-dir", required=True, help="Turn event directory from codex_start/codex_poll `events_dir`.")
    parser.add_argument("--watch-key", default=None, help="Optional watch_key to assert on observed events.")
    parser.add_argument("--instance-id")
    parser.add_argument("--thread-id")
    parser.add_argument("--turn-id")
    parser.add_argument("--after-seq", type=int, default=0, help="Wait for event seq strictly greater than this value.")
    parser.add_argument("--timeout", type=float, default=2700.0, help="Maximum seconds to wait before returning watch_timeout.")
    parser.add_argument("--poll-interval", type=float, default=0.25, help="Local directory check interval in seconds.")
    parser.add_argument("--bridge-pid", type=int, default=None, help="Optional bridge PID; exit cleanly if bridge process dies.")
    args = parser.parse_args(argv)

    rc, payload = watch_turn(
        watch_dir=Path(args.watch_dir),
        after_seq=args.after_seq,
        watch_key=args.watch_key,
        timeout=args.timeout,
        poll_interval=args.poll_interval,
        bridge_pid=args.bridge_pid,
        instance_id=args.instance_id,
        thread_id=args.thread_id,
        turn_id=args.turn_id,
    )
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
