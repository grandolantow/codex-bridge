#!/usr/bin/env python3
"""Zero-dependency cross-platform Python stdio MCP Server bridging Gemini / Antigravity to `codex app-server`.

Design goals:
- Warm persistent threads (high Prompt Cache hit) via a single lazy-spawned `codex app-server --stdio`.
- Hard physical circuit breakers checked both pre-flight (`account/rateLimits/read`) and mid-turn
  (`item/started`, `thread/tokenUsage/updated`, `account/rateLimits/updated`):
    1. Service tier locked to "default" (never inherits `ultrafast`/`priority` unless explicitly approved).
    2. Weekly quota ceiling hard block (default >= 80%).
    3. Rolling 24h weekly quota delta hard block (default >= +30%, requires user confirmation).
    4. Zero silent paid-credit spend (blocks on 100% weekly/burst, `ordinaryUsageAllowed=false`,
       `spendControlReached=true`, `rateLimitReachedType!=null`, or any credits balance drop > 0.01).
    5. Per-turn soft wrap-up steer + hard anti-runaway `turn/interrupt` checkpoint/stop line
       (default: code 300 tools / 200 steps, review/brainstorm 200 tools / 120 steps, or 500K blended tokens),
       idempotent single-shot interrupt with grace timeout so Codex never burns unbounded tokens in a loop.
- Pre-expiration warm auto-compact watchdog (pure local Python timer, 0 LLM orchestration cost).
- Explicit sandbox + serviceTier (+ windows.sandbox="unelevated" on Windows) on every start/resume/fork/turn.
- Win32 Job Object (`KILL_ON_JOB_CLOSE`) on Windows so child process trees are cleaned up by the OS kernel.
"""

from __future__ import annotations

import collections
import concurrent.futures
import datetime
import hashlib
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

if sys.platform == "win32":
    import ctypes
    import ctypes.wintypes as wintypes
else:
    ctypes = None  # type: ignore[assignment]
    wintypes = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Constants & Recommended Defaults
# ---------------------------------------------------------------------------

SERVER_NAME = "codex-bridge"
SERVER_VERSION = "0.4.0"
MCP_PROTOCOL_VERSION = "2024-11-05"

DEFAULT_MAX_WEEKLY_QUOTA_PCT = 80.0
DEFAULT_MAX_WEEKLY_DELTA_24H_PCT = 30.0
DEFAULT_MAX_TOOL_CALLS_BY_ROLE: Dict[str, int] = {
    "code": 300,
    "review": 200,
    "brainstorm": 200,
}
DEFAULT_MAX_MODEL_STEPS_BY_ROLE: Dict[str, int] = {
    "code": 200,
    "review": 120,
    "brainstorm": 120,
}
DEFAULT_MAX_BLENDED_TOKENS_PER_TURN = 500_000
DEFAULT_MAX_XHIGH_24H = 3
DEFAULT_WAIT_SECONDS = 90.0
DEFAULT_WAIT_TOOL_SECONDS = 120.0
ADAPTIVE_WAIT_SCHEDULE: Tuple[float, ...] = (120.0, 150.0)
MIN_WAIT_TOOL_SECONDS = 60.0
MAX_WAIT_SECONDS = 150.0  # Strictly below Antigravity's 180s hard MCP tool-call timeout
INTERRUPT_GRACE_SECONDS = 10.0
DEFAULT_EVENTS_PRUNE_HOURS = 24.0
DEFAULT_WARM_KV_MINUTES = 50.0
DEFAULT_LARGE_CTX_TOKENS = 250_000
DEFAULT_MODEL_CACHE_TTL_SECONDS = 600.0

# Pre-expiration warm auto-compact watchdog (pure local Python timer, 0 LLM orchestration cost)
DEFAULT_AUTO_COMPACT_ENABLED = True
DEFAULT_AUTO_COMPACT_IDLE_MINUTES = 40.0
DEFAULT_AUTO_COMPACT_MAX_IDLE_MINUTES = 52.0  # Never auto-compact once KV cache may be expiring/expired
DEFAULT_AUTO_COMPACT_MIN_CONTEXT_TOKENS = 200_000
DEFAULT_AUTO_COMPACT_POLL_SECONDS = 60.0
DEFAULT_AUTO_COMPACT_WAIT_SECONDS = 90.0
DEFAULT_AUTO_ARCHIVE_ON_CLOSE = False
DEFAULT_AUTO_ARCHIVE_IDLE_MINUTES = 1440.0  # Auto-archive bridge-created threads after 24h (next day)
DEFAULT_AUTO_ARCHIVE_DB_SCAN_INTERVAL_SECONDS = 900.0  # Check state_5.sqlite at most every 15m

SOFT_WRAPUP_STEER_MESSAGE = (
    "[codex-bridge safety notice] You are approaching the per-turn safety ceiling. "
    "Stop opening new files or launching extra exploratory commands; wrap up cleanly and "
    "output your final structured conclusion / summary now."
)

DEFAULT_CODEX_DEVELOPER_INSTRUCTIONS = (
    "Efficiency & Execution Discipline:\n"
    "1. NEVER perform LLM-level busy-polling loops (e.g., repeated short-interval `wait(yield_time_ms=1000)` or "
    "repeated status/log tail calls). Wait with `yield_time_ms >= 15000` (15-60s) or block in-shell with a timeout, "
    "and bundle build + test/verification + concise pass/fail summary into a single command where practical.\n"
    "2. Keep edits strictly scoped to the task target; when diagnosing bugs or performance gaps, you may "
    "autonomously inspect related files, callers, and configs as needed to verify root causes.\n"
    "3. Do NOT spawn internal subagents or run nested agent wait/sleep loops; top-level orchestration is managed "
    "directly by the host agent."
)

_WIN_SHELL_PREFIX_RE = re.compile(
    r'^(?:"[^"]*(?:pwsh|powershell|cmd)\.exe"|[^\s]*(?:pwsh|powershell|cmd)\.exe)\s+'
    r'(?:(?:-NoProfile|-NonInteractive|-ExecutionPolicy\s+\S+)\s+)*'
    r'(?:-Command|/c)\s+',
    re.IGNORECASE,
)

# Default role presets: "latest" auto-resolves the newest visible default model from
# `codex app-server`'s `model/list` RPC (falling back to ~/.codex/config.toml if unavailable).
# Also supports "latest:<family>" (e.g. "latest:codex") or any explicit pinned model ID via
# `codex_bridge.config.json` (created by `scripts/setup.py`) or `CODEX_BRIDGE_*_MODEL` env vars.
ROLE_PRESETS: Dict[str, Dict[str, str]] = {
    "code": {"model": "latest", "effort": "medium", "sandbox": "workspace-write"},
    "review": {"model": "latest", "effort": "high", "sandbox": "read-only"},
    "brainstorm": {"model": "latest", "effort": "high", "sandbox": "read-only"},
}

_MODEL_VERSION_RE = re.compile(r"(?:^|[-_a-zA-Z])(\d+(?:\.\d+)*)(?:$|[-_])")


def extract_model_version_tuple(slug: str) -> Tuple[int, ...]:
    """Extracts the primary numeric version tuple from a model slug (e.g., 'gpt-5.10-codex' -> (5, 10))."""
    m = _MODEL_VERSION_RE.search(str(slug or ""))
    if not m:
        return ()
    try:
        return tuple(int(part) for part in m.group(1).split("."))
    except ValueError:
        return ()


def resolve_model_from_catalog(spec: str, models: List[Dict[str, Any]], fallback: str = "") -> str:
    """Resolves a model selector against `model/list` entries.

    Supported selectors:
      - "" / "latest" / "auto": picks the newest visible default model (following `.upgrade` if present).
      - "latest:<family>": picks the highest-version visible model matching `<family>` (e.g., "latest:codex").
      - Any explicit model ID: preserved as-is so callers can still pin a specific model when desired.
    """
    raw = str(spec or "").strip()
    low = raw.lower()
    is_dynamic = (low in ("", "latest", "auto")) or low.startswith("latest:")
    if not is_dynamic:
        return raw

    by_id: Dict[str, Dict[str, Any]] = {}
    visible: List[Dict[str, Any]] = []
    for idx, entry in enumerate(models or []):
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or entry.get("model") or "").strip()
        if not mid:
            continue
        norm = {
            "id": mid,
            "is_default": bool(entry.get("isDefault") or entry.get("is_default")),
            "hidden": bool(entry.get("hidden", False)),
            "upgrade": str(entry.get("upgrade") or "").strip() or None,
            "priority_index": int(entry.get("priority_index", idx)),
        }
        by_id[mid] = norm
        if not norm["hidden"]:
            visible.append(norm)

    def _follow_upgrade(model_id: str) -> str:
        seen = set()
        cur = model_id
        while cur and cur not in seen:
            seen.add(cur)
            nxt = (by_id.get(cur) or {}).get("upgrade")
            if not nxt:
                break
            cur = str(nxt).strip()
        return cur

    if not visible:
        return fallback

    def _pick_default_latest() -> str:
        for m in visible:
            if m["is_default"]:
                return _follow_upgrade(m["id"])
        return _follow_upgrade(visible[0]["id"])

    if low.startswith("latest:"):
        family = low.split(":", 1)[1].strip()
        if not family:
            return _pick_default_latest()
        exact_token = [
            m for m in visible if family in re.split(r"[-_./]+", m["id"].lower())
        ]
        candidates = exact_token or [m for m in visible if family in m["id"].lower()]
        if candidates:
            best = max(
                candidates,
                key=lambda m: (extract_model_version_tuple(m["id"]), -m["priority_index"]),
            )
            return _follow_upgrade(best["id"])
        return _pick_default_latest()

    return _pick_default_latest()

DEFAULT_REVIEW_AUTO_XHIGH = True
DEFAULT_DISABLE_MULTI_AGENT = True
DEFAULT_FLEET_MONITOR: Dict[str, Any] = {
    "enabled": False,
    "type": "npu-top",
    "url": "http://127.0.0.1:8788",
    "timeout_seconds": 1.5,
    "min_idle_highlight": 8,
}

TOOL_ITEM_TYPES = frozenset(
    {
        "commandExecution",
        "fileChange",
        "mcpToolCall",
        "dynamicToolCall",
        "collabAgentToolCall",
        "webSearch",
        "imageView",
        "imageGeneration",
    }
)

ELEVATED_EFFORTS = frozenset({"xhigh", "max", "ultra"})
ELEVATED_TIERS = frozenset({"priority", "ultrafast"})

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LEDGER_PATH = PLUGIN_ROOT / ".codex_bridge_ledger.jsonl"
DEFAULT_EVENTS_DIR = PLUGIN_ROOT / ".codex_bridge_events"


def resolve_default_ledger_path() -> Path:
    env_ledger = os.environ.get("CODEX_BRIDGE_LEDGER")
    if env_ledger:
        return Path(env_ledger).expanduser()
    plugin_data = os.environ.get("PLUGIN_DATA")
    if plugin_data:
        return Path(plugin_data).expanduser() / "codex_bridge_ledger.jsonl"
    return DEFAULT_LEDGER_PATH


def resolve_default_events_dir() -> Path:
    env_events = os.environ.get("CODEX_BRIDGE_EVENTS_DIR")
    if env_events:
        return Path(env_events).expanduser()
    plugin_data = os.environ.get("PLUGIN_DATA")
    if plugin_data:
        return Path(plugin_data).expanduser() / "codex_bridge_events"
    return DEFAULT_EVENTS_DIR


def resolve_config_path(explicit_path: Optional[Path] = None) -> Optional[Path]:
    if explicit_path is not None:
        return Path(explicit_path).expanduser()
    env_cfg = os.environ.get("CODEX_BRIDGE_CONFIG")
    if env_cfg:
        return Path(env_cfg).expanduser()
    candidates: List[Path] = []
    plugin_data = os.environ.get("PLUGIN_DATA")
    if plugin_data:
        candidates.append(Path(plugin_data).expanduser() / "codex_bridge.config.json")
    candidates.append(PLUGIN_ROOT / "codex_bridge.config.json")
    for p in candidates:
        if p.is_file():
            return p
    return None


def _parse_bool_env(val: Optional[str], default: bool) -> bool:
    if val is None:
        return default
    return val.strip().lower() not in ("0", "false", "no", "off", "")


def load_bridge_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """Loads bridge configuration with precedence: env vars > config JSON > built-in defaults."""
    cfg: Dict[str, Any] = {
        "config_path": None,
        "roles": {k: dict(v) for k, v in ROLE_PRESETS.items()},
        "max_weekly_quota_pct": DEFAULT_MAX_WEEKLY_QUOTA_PCT,
        "max_weekly_delta_24h_pct": DEFAULT_MAX_WEEKLY_DELTA_24H_PCT,
        "max_turn_blended_tokens": DEFAULT_MAX_BLENDED_TOKENS_PER_TURN,
        "max_tool_calls_by_role": dict(DEFAULT_MAX_TOOL_CALLS_BY_ROLE),
        "max_model_steps_by_role": dict(DEFAULT_MAX_MODEL_STEPS_BY_ROLE),
        "max_xhigh_24h": DEFAULT_MAX_XHIGH_24H,
        "review_auto_xhigh": DEFAULT_REVIEW_AUTO_XHIGH,
        "disable_multi_agent": DEFAULT_DISABLE_MULTI_AGENT,
        "developer_instructions": DEFAULT_CODEX_DEVELOPER_INSTRUCTIONS,
        "fleet_monitor": dict(DEFAULT_FLEET_MONITOR),
        "auto_compact": {
            "enabled": DEFAULT_AUTO_COMPACT_ENABLED,
            "idle_minutes": DEFAULT_AUTO_COMPACT_IDLE_MINUTES,
            "max_idle_minutes": DEFAULT_AUTO_COMPACT_MAX_IDLE_MINUTES,
            "min_context_tokens": DEFAULT_AUTO_COMPACT_MIN_CONTEXT_TOKENS,
            "poll_seconds": DEFAULT_AUTO_COMPACT_POLL_SECONDS,
        },
        "auto_archive": {
            "on_close": DEFAULT_AUTO_ARCHIVE_ON_CLOSE,
            "idle_minutes": DEFAULT_AUTO_ARCHIVE_IDLE_MINUTES,
        },
    }

    resolved_cfg = resolve_config_path(config_path)
    if resolved_cfg is not None and resolved_cfg.is_file():
        try:
            raw = json.loads(resolved_cfg.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, dict):
                cfg["config_path"] = str(resolved_cfg)
                if isinstance(raw.get("roles"), dict):
                    for role_name in ("code", "review", "brainstorm"):
                        r_over = raw["roles"].get(role_name)
                        if isinstance(r_over, dict):
                            for key in ("model", "effort", "sandbox"):
                                if key in r_over and r_over[key] is not None:
                                    cfg["roles"][role_name][key] = str(r_over[key])
                limits = raw.get("limits") if isinstance(raw.get("limits"), dict) else raw
                if "max_weekly_quota_pct" in limits:
                    cfg["max_weekly_quota_pct"] = float(limits["max_weekly_quota_pct"])
                if "max_weekly_delta_24h_pct" in limits:
                    cfg["max_weekly_delta_24h_pct"] = float(limits["max_weekly_delta_24h_pct"])
                if "max_turn_blended_tokens" in limits:
                    cfg["max_turn_blended_tokens"] = int(limits["max_turn_blended_tokens"])
                if "max_xhigh_24h" in limits:
                    cfg["max_xhigh_24h"] = int(limits["max_xhigh_24h"])
                if "review_auto_xhigh" in limits:
                    cfg["review_auto_xhigh"] = bool(limits["review_auto_xhigh"])
                if isinstance(limits.get("max_tool_calls_by_role"), dict):
                    for k, v in limits["max_tool_calls_by_role"].items():
                        if k in cfg["max_tool_calls_by_role"]:
                            cfg["max_tool_calls_by_role"][k] = int(v)
                if isinstance(limits.get("max_model_steps_by_role"), dict):
                    for k, v in limits["max_model_steps_by_role"].items():
                        if k in cfg["max_model_steps_by_role"]:
                            cfg["max_model_steps_by_role"][k] = int(v)
                if isinstance(raw.get("auto_compact"), dict):
                    ac = raw["auto_compact"]
                    if "enabled" in ac:
                        cfg["auto_compact"]["enabled"] = bool(ac["enabled"])
                    if "idle_minutes" in ac:
                        cfg["auto_compact"]["idle_minutes"] = float(ac["idle_minutes"])
                    if "max_idle_minutes" in ac:
                        cfg["auto_compact"]["max_idle_minutes"] = float(ac["max_idle_minutes"])
                    if "min_context_tokens" in ac:
                        cfg["auto_compact"]["min_context_tokens"] = int(ac["min_context_tokens"])
                    if "poll_seconds" in ac:
                        cfg["auto_compact"]["poll_seconds"] = float(ac["poll_seconds"])
                if isinstance(raw.get("auto_archive"), dict):
                    aa = raw["auto_archive"]
                    if "on_close" in aa:
                        cfg["auto_archive"]["on_close"] = bool(aa["on_close"])
                    if "idle_minutes" in aa:
                        cfg["auto_archive"]["idle_minutes"] = float(aa["idle_minutes"])
                if "disable_multi_agent" in raw:
                    cfg["disable_multi_agent"] = bool(raw["disable_multi_agent"])
                if isinstance(raw.get("developer_instructions"), str):
                    cfg["developer_instructions"] = raw["developer_instructions"]
                if isinstance(raw.get("fleet_monitor"), dict):
                    fm = raw["fleet_monitor"]
                    if "enabled" in fm:
                        cfg["fleet_monitor"]["enabled"] = bool(fm["enabled"])
                    if fm.get("type"):
                        cfg["fleet_monitor"]["type"] = str(fm["type"]).strip().lower()
                    if fm.get("url") is not None:
                        cfg["fleet_monitor"]["url"] = str(fm["url"]).strip()
                    if "timeout_seconds" in fm:
                        cfg["fleet_monitor"]["timeout_seconds"] = float(fm["timeout_seconds"])
                    if "min_idle_highlight" in fm:
                        cfg["fleet_monitor"]["min_idle_highlight"] = int(fm["min_idle_highlight"])
        except Exception as exc:
            log_err(f"Warning: failed to parse config {resolved_cfg}: {exc}")

    # Environment variable overrides (highest precedence before per-call tool args)
    for role_name in ("code", "review", "brainstorm"):
        prefix = f"CODEX_BRIDGE_{role_name.upper()}"
        if os.environ.get(f"{prefix}_MODEL") is not None:
            cfg["roles"][role_name]["model"] = os.environ[f"{prefix}_MODEL"].strip()
        if os.environ.get(f"{prefix}_EFFORT"):
            cfg["roles"][role_name]["effort"] = os.environ[f"{prefix}_EFFORT"].strip()

    if os.environ.get("CODEX_BRIDGE_MAX_WEEKLY_QUOTA_PCT"):
        cfg["max_weekly_quota_pct"] = float(os.environ["CODEX_BRIDGE_MAX_WEEKLY_QUOTA_PCT"])
    if os.environ.get("CODEX_BRIDGE_MAX_WEEKLY_DELTA_24H_PCT"):
        cfg["max_weekly_delta_24h_pct"] = float(os.environ["CODEX_BRIDGE_MAX_WEEKLY_DELTA_24H_PCT"])
    if os.environ.get("CODEX_BRIDGE_MAX_TURN_BLENDED_TOKENS"):
        cfg["max_turn_blended_tokens"] = int(os.environ["CODEX_BRIDGE_MAX_TURN_BLENDED_TOKENS"])
    if os.environ.get("CODEX_BRIDGE_MAX_XHIGH_24H"):
        cfg["max_xhigh_24h"] = int(os.environ["CODEX_BRIDGE_MAX_XHIGH_24H"])
    if os.environ.get("CODEX_BRIDGE_REVIEW_AUTO_XHIGH") is not None:
        cfg["review_auto_xhigh"] = _parse_bool_env(
            os.environ.get("CODEX_BRIDGE_REVIEW_AUTO_XHIGH"), cfg["review_auto_xhigh"]
        )
    if os.environ.get("CODEX_BRIDGE_DISABLE_MULTI_AGENT") is not None:
        cfg["disable_multi_agent"] = _parse_bool_env(
            os.environ.get("CODEX_BRIDGE_DISABLE_MULTI_AGENT"), cfg["disable_multi_agent"]
        )
    if os.environ.get("CODEX_BRIDGE_DEVELOPER_INSTRUCTIONS") is not None:
        cfg["developer_instructions"] = os.environ["CODEX_BRIDGE_DEVELOPER_INSTRUCTIONS"]

    fleet_url_env = os.environ.get("CODEX_BRIDGE_FLEET_URL") or os.environ.get("CODEX_BRIDGE_NPU_TOP_URL")
    if fleet_url_env:
        cfg["fleet_monitor"]["url"] = fleet_url_env.strip()
        if os.environ.get("CODEX_BRIDGE_FLEET_ENABLED") is None:
            cfg["fleet_monitor"]["enabled"] = True
    if os.environ.get("CODEX_BRIDGE_FLEET_ENABLED") is not None:
        cfg["fleet_monitor"]["enabled"] = _parse_bool_env(
            os.environ.get("CODEX_BRIDGE_FLEET_ENABLED"), bool(cfg["fleet_monitor"]["enabled"])
        )
    if os.environ.get("CODEX_BRIDGE_FLEET_TYPE"):
        cfg["fleet_monitor"]["type"] = os.environ["CODEX_BRIDGE_FLEET_TYPE"].strip().lower()

    return cfg


def log_err(msg: str) -> None:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%S")
    sys.stderr.write(f"[codex-bridge {ts}] {msg}\n")
    sys.stderr.flush()


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def utc_iso(dt: Optional[datetime.datetime] = None) -> str:
    return (dt or utc_now()).isoformat()


def format_reset_local(ts_unix: Optional[int]) -> str:
    if ts_unix is None:
        return "unknown"
    try:
        dt = datetime.datetime.fromtimestamp(int(ts_unix)).astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts_unix)


def sandbox_mode_to_policy(sandbox_mode: str, cwd: str) -> Dict[str, Any]:
    if sandbox_mode == "read-only":
        return {"type": "readOnly", "networkAccess": False}
    if sandbox_mode == "workspace-write":
        return {"type": "workspaceWrite", "writableRoots": [cwd], "networkAccess": False}
    if sandbox_mode == "danger-full-access":
        return {"type": "dangerFullAccess"}
    raise ValueError(f"Unsupported sandbox mode: {sandbox_mode}")


def fetch_fleet_monitor_summary(fleet_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Reads compact cached cluster availability from a local HTTP monitor (0 LLM tokens).

    Always bypasses HTTP_PROXY/HTTPS_PROXY for loopback/local HTTP cache queries.
    Supports:
    - type="npu-top": queries `<url>/api/agent/servers` (compatible with MindIE npu-top or GPU/NPU servers).
    - type="json": queries `<url>` directly and returns the parsed JSON payload.
    """
    mtype = str(fleet_cfg.get("type") or "npu-top").strip().lower()
    url = str(fleet_cfg.get("url") or "").strip().rstrip("/")
    timeout = float(fleet_cfg.get("timeout_seconds") or 1.5)
    min_idle_hi = int(fleet_cfg.get("min_idle_highlight") or 8)

    if not url:
        return {"status": "unconfigured", "type": mtype, "url": ""}

    target_url = f"{url}/api/agent/servers" if mtype == "npu-top" else url
    try:
        req = urllib.request.Request(target_url, method="GET")
        # Bypass system/env HTTP_PROXY for local loopback cache services
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        return {
            "status": "offline",
            "type": mtype,
            "url": url,
            "error": str(exc),
            "hint": "Start your local npu-top service or run: python scripts/fleet_monitor_server.py --bind 127.0.0.1 --port 8788",
        }

    if mtype != "npu-top":
        return {
            "status": "online",
            "type": mtype,
            "url": url,
            "data": data,
        }

    servers = data.get("servers") if isinstance(data, dict) else []
    if not isinstance(servers, list):
        servers = []
    hosts: Dict[str, str] = {}
    free_nodes: List[str] = []
    for s in servers:
        if not isinstance(s, dict):
            continue
        name = str(s.get("name") or s.get("host") or "unknown")
        host = str(s.get("host") or "")
        st = str(s.get("status") or "unknown")
        total = s.get("npu_count")
        busy = s.get("busy_npu_count")
        if total is None:
            total = s.get("gpu_count") if s.get("gpu_count") is not None else s.get("device_count")
        if busy is None:
            busy = s.get("busy_gpu_count") if s.get("busy_gpu_count") is not None else s.get("busy_device_count")
        if st == "online" and isinstance(total, int) and isinstance(busy, int):
            idle = max(0, total - busy)
            hosts[name] = f"{idle}/{total} free ({host})" if host else f"{idle}/{total} free"
            if idle >= min_idle_hi:
                free_nodes.append(name)
        else:
            hosts[name] = f"{st} ({host})" if host else st

    obs = data.get("observation") if isinstance(data, dict) else {}
    return {
        "status": "online",
        "type": mtype,
        "url": url,
        "age_seconds": obs.get("age_seconds") if isinstance(obs, dict) else None,
        "free_nodes": free_nodes,
        "hosts": hosts,
    }


def resolve_codex_base_cmd() -> List[str]:
    override = os.environ.get("CODEX_BRIDGE_CMD_JSON")
    if override:
        parsed = json.loads(override)
        if not isinstance(parsed, list) or not parsed:
            raise ValueError("CODEX_BRIDGE_CMD_JSON must be a non-empty JSON string array")
        return [str(x) for x in parsed]

    codex_path = shutil.which("codex")
    if not codex_path:
        raise RuntimeError("Codex CLI ('codex') was not found on PATH.")
    p = Path(codex_path)
    codex_js = p.parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    if p.suffix.lower() in (".ps1", ".cmd", ".bat") and codex_js.is_file():
        bundled_node = p.parent / "node.exe"
        node_exe = str(bundled_node) if bundled_node.is_file() else shutil.which("node")
        if not node_exe:
            raise RuntimeError("Node.js ('node') was not found for npm Codex CLI shim.")
        return [node_exe, str(codex_js)]
    return [str(p)]


# ---------------------------------------------------------------------------
# Win32 Job Object (guarantees zero orphaned child processes on Windows)
# ---------------------------------------------------------------------------

class WinJobObject:
    """Attaches child processes to a Win32 Job Object with KILL_ON_JOB_CLOSE."""

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JobObjectExtendedLimitInformation = 9

    def __init__(self) -> None:
        self._handle: Optional[int] = None
        if sys.platform != "win32":
            return
        try:
            k32 = ctypes.windll.kernel32
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            handle = k32.CreateJobObjectW(None, None)
            if not handle:
                return

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            k32.SetInformationJobObject.restype = wintypes.BOOL
            k32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            ok = k32.SetInformationJobObject(
                handle,
                self.JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if ok:
                self._handle = handle
            else:
                k32.CloseHandle(handle)
        except Exception as exc:
            log_err(f"WinJobObject init warning: {exc}")

    def assign(self, proc: subprocess.Popen[str]) -> bool:
        if sys.platform != "win32" or not self._handle:
            return False
        try:
            proc_handle = getattr(proc, "_handle", None)
            if not proc_handle:
                return False
            k32 = ctypes.windll.kernel32
            k32.AssignProcessToJobObject.restype = wintypes.BOOL
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            return bool(k32.AssignProcessToJobObject(self._handle, wintypes.HANDLE(int(proc_handle))))
        except Exception as exc:
            log_err(f"WinJobObject assign warning: {exc}")
            return False

    def close(self) -> None:
        if sys.platform == "win32" and self._handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None


# ---------------------------------------------------------------------------
# Quota Parsing & Rolling 24h Ledger
# ---------------------------------------------------------------------------

def parse_rate_limit_snapshot(raw_resp_or_rl: Dict[str, Any]) -> Dict[str, Any]:
    """Normalizes either GetAccountRateLimitsResponse or a bare RateLimitSnapshot."""
    ordinary_allowed = raw_resp_or_rl.get("ordinaryUsageAllowed")
    rl: Optional[Dict[str, Any]] = None

    by_id = raw_resp_or_rl.get("rateLimitsByLimitId")
    if isinstance(by_id, dict) and isinstance(by_id.get("codex"), dict):
        rl = by_id["codex"]
    elif isinstance(raw_resp_or_rl.get("rateLimits"), dict):
        cand = raw_resp_or_rl["rateLimits"]
        lid = cand.get("limitId")
        if lid in (None, "", "codex"):
            rl = cand
    elif "primary" in raw_resp_or_rl or "secondary" in raw_resp_or_rl or "credits" in raw_resp_or_rl:
        lid = raw_resp_or_rl.get("limitId")
        if lid in (None, "", "codex"):
            rl = raw_resp_or_rl

    if not isinstance(rl, dict):
        return {"valid": False}

    def norm_win(w: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(w, dict) or w.get("usedPercent") is None:
            return None
        return {
            "used_percent": float(w["usedPercent"]),
            "window_minutes": int(w.get("windowDurationMins") or w.get("window_minutes") or 0),
            "resets_at": int(w["resetsAt"]) if w.get("resetsAt") is not None else (
                int(w["resets_at"]) if w.get("resets_at") is not None else None
            ),
        }

    w_pri = norm_win(rl.get("primary"))
    w_sec = norm_win(rl.get("secondary"))
    weekly = None
    short = None
    if w_pri and w_sec:
        if w_pri["window_minutes"] == 10080:
            weekly, short = w_pri, w_sec
        elif w_sec["window_minutes"] == 10080:
            weekly, short = w_sec, w_pri
        elif w_pri["window_minutes"] >= w_sec["window_minutes"]:
            weekly, short = w_pri, w_sec
        else:
            weekly, short = w_sec, w_pri
    elif w_pri:
        weekly = w_pri
    elif w_sec:
        weekly = w_sec

    credits_balance: Optional[float] = None
    credits_obj = rl.get("credits")
    if isinstance(credits_obj, dict) and credits_obj.get("balance") is not None:
        try:
            credits_balance = float(str(credits_obj["balance"]))
        except ValueError:
            credits_balance = None

    return {
        "valid": weekly is not None or short is not None,
        "ordinary_usage_allowed": ordinary_allowed,
        "plan_type": rl.get("planType"),
        "weekly": weekly,
        "short": short,
        "credits_balance": credits_balance,
        "spend_control_reached": bool(rl.get("spendControlReached")),
        "rate_limit_reached_type": rl.get("rateLimitReachedType"),
    }


def compute_blended_tokens(breakdown: Optional[Dict[str, Any]]) -> Dict[str, int]:
    if not isinstance(breakdown, dict):
        return {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "uncached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_output_tokens": 0,
            "total_tokens": 0,
            "blended_tokens": 0,
        }
    inp = int(breakdown.get("inputTokens") or 0)
    cached = int(breakdown.get("cachedInputTokens") or 0)
    out = int(breakdown.get("outputTokens") or 0)
    reasoning = int(breakdown.get("reasoningOutputTokens") or 0)
    total = int(breakdown.get("totalTokens") or 0)
    uncached = max(0, inp - cached)
    return {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "uncached_input_tokens": uncached,
        "output_tokens": out,
        "reasoning_output_tokens": reasoning,
        "total_tokens": total,
        "blended_tokens": uncached + out,
    }


class UsageLedger:
    """Append-only JSONL ledger tracking 24h rolling weekly quota delta, credits, xhigh, and blended tokens."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def append(self, entry: Dict[str, Any]) -> None:
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def recent_entries(self, hours: float = 24.0) -> List[Dict[str, Any]]:
        cutoff = utc_now() - datetime.timedelta(hours=hours)
        out: List[Dict[str, Any]] = []
        with self._lock:
            if not self.path.is_file():
                return out
            try:
                lines = self.path.read_text(encoding="utf-8").splitlines()
            except Exception:
                return out
        for line in lines:
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
                ts_raw = obj.get("timestamp_utc")
                if not ts_raw:
                    continue
                ts = datetime.datetime.fromisoformat(str(ts_raw))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=datetime.timezone.utc)
                if ts >= cutoff:
                    out.append(obj)
            except Exception:
                continue
        return out

    def all_turn_thread_ids(self) -> set:
        tids = set()
        with self._lock:
            if not self.path.is_file():
                return tids
            try:
                lines = self.path.read_text(encoding="utf-8").splitlines()
            except Exception:
                return tids
        for line in lines:
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
                if obj.get("kind") == "turn" and obj.get("thread_id"):
                    tids.add(str(obj["thread_id"]))
            except Exception:
                continue
        return tids

    def summarize_24h(self, current_quota: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        entries = self.recent_entries(24.0)
        turn_entries = [e for e in entries if e.get("kind") == "turn"]
        xhigh_count = sum(1 for e in turn_entries if e.get("effort") in ELEVATED_EFFORTS)
        blended_24h = sum(int(e.get("delta_blended_tokens") or 0) for e in turn_entries)

        cur_weekly_pct: Optional[float] = None
        cur_resets_at: Optional[int] = None
        cur_credits: Optional[float] = None
        if current_quota and current_quota.get("valid"):
            w = current_quota.get("weekly")
            if w:
                cur_weekly_pct = w.get("used_percent")
                cur_resets_at = w.get("resets_at")
            cur_credits = current_quota.get("credits_balance")

        # Rolling 24h weekly quota baseline within the SAME resets_at window
        same_win_pcts: List[float] = []
        same_win_credits: List[float] = []
        for e in entries:
            e_reset = e.get("resets_at")
            if cur_resets_at is not None and e_reset is not None and int(e_reset) != int(cur_resets_at):
                continue
            if e.get("weekly_used_percent") is not None:
                same_win_pcts.append(float(e["weekly_used_percent"]))
            if e.get("credits_balance") is not None:
                same_win_credits.append(float(e["credits_balance"]))

        baseline_24h_pct: Optional[float] = None
        delta_24h_pct: Optional[float] = None
        if cur_weekly_pct is not None:
            if same_win_pcts:
                baseline_24h_pct = min(same_win_pcts)
            else:
                baseline_24h_pct = cur_weekly_pct
            delta_24h_pct = round(max(0.0, cur_weekly_pct - baseline_24h_pct), 2)

        max_credits_in_window: Optional[float] = None
        if same_win_credits:
            max_credits_in_window = max(same_win_credits)
        elif cur_credits is not None:
            max_credits_in_window = cur_credits

        return {
            "turns_24h": len(turn_entries),
            "xhigh_24h": xhigh_count,
            "blended_tokens_24h": blended_24h,
            "baseline_24h_weekly_pct": baseline_24h_pct,
            "current_weekly_pct": cur_weekly_pct,
            "delta_24h_weekly_pct": delta_24h_pct,
            "resets_at": cur_resets_at,
            "max_credits_in_window": max_credits_in_window,
            "current_credits": cur_credits,
        }

    def reusable_threads(
        self,
        *,
        warm_minutes: float = DEFAULT_WARM_KV_MINUTES,
        lookback_minutes: float = 120.0,
        large_ctx_tokens: int = DEFAULT_LARGE_CTX_TOKENS,
        in_progress_ids: Optional[set] = None,
    ) -> List[Dict[str, Any]]:
        """Lists recently active threads from the ledger with KV-cache reuse recommendations.

        Empirical server KV retention is ~60 min:
        - <= 50 min idle & < 250K ctx -> `reuse_warm` (prefer passing thread_id)
        - <= 50 min idle & >= 250K ctx -> `reuse_same_task_only_large_ctx`
        - > 50 min idle -> `kv_likely_expired_open_fresh` (fresh thread is cheaper than cold-resuming)
        """
        now = utc_now()
        entries = self.recent_entries(hours=lookback_minutes / 60.0)
        by_tid: Dict[str, Dict[str, Any]] = {}
        in_prog = in_progress_ids or set()

        for e in entries:
            kind = e.get("kind")
            if kind not in ("turn", "compact"):
                continue
            tid = e.get("thread_id")
            if not tid:
                continue
            ts_raw = e.get("timestamp_utc")
            try:
                ts = datetime.datetime.fromisoformat(str(ts_raw))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=datetime.timezone.utc)
            except Exception:
                continue

            if kind == "compact":
                if e.get("status") != "ok":
                    continue
                rec = by_tid.get(tid)
                if rec is not None and ts >= rec["_last_ts"]:
                    rec["compacted_at"] = ts_raw
                    rec["compacted_from_tokens"] = e.get("before_context_tokens")
                    rec["last_context_tokens"] = None
                continue

            rec = by_tid.get(tid)
            if rec is None:
                rec = {
                    "thread_id": tid,
                    "role": e.get("role"),
                    "model": e.get("model"),
                    "effort": e.get("effort"),
                    "cwd": e.get("cwd"),
                    "turns_in_window": 0,
                    "blended_tokens_in_window": 0,
                    "last_context_tokens": None,
                    "last_status": e.get("status"),
                    "compacted_at": None,
                    "compacted_from_tokens": None,
                    "_last_ts": ts,
                }
                by_tid[tid] = rec
            rec["turns_in_window"] += 1
            rec["blended_tokens_in_window"] += int(e.get("delta_blended_tokens") or 0)
            if ts >= rec["_last_ts"]:
                rec["_last_ts"] = ts
                rec["role"] = e.get("role") or rec["role"]
                rec["model"] = e.get("model") or rec["model"]
                rec["effort"] = e.get("effort") or rec["effort"]
                if e.get("cwd"):
                    rec["cwd"] = e.get("cwd")
                if e.get("last_context_tokens") is not None:
                    rec["last_context_tokens"] = int(e["last_context_tokens"])
                rec["last_status"] = e.get("status")
                rec["compacted_at"] = None
                rec["compacted_from_tokens"] = None

        out: List[Dict[str, Any]] = []
        for rec in by_tid.values():
            idle_min = round(max(0.0, (now - rec["_last_ts"]).total_seconds() / 60.0), 1)
            ctx = rec["last_context_tokens"]
            compacted = rec["compacted_at"] is not None
            if rec["thread_id"] in in_prog:
                advice = "in_progress"
            elif compacted:
                advice = "reuse_warm_compacted" if idle_min <= warm_minutes else "compacted_low_cold_resume_cost"
            elif idle_min <= warm_minutes:
                if ctx is not None and ctx >= large_ctx_tokens:
                    advice = "reuse_same_task_only_large_ctx"
                else:
                    advice = "reuse_warm"
            else:
                advice = "kv_likely_expired_open_fresh"

            out.append(
                {
                    "thread_id": rec["thread_id"],
                    "role": rec["role"],
                    "model": rec["model"],
                    "effort": rec["effort"],
                    "cwd": rec["cwd"],
                    "turns_in_window": rec["turns_in_window"],
                    "blended_tokens_in_window": rec["blended_tokens_in_window"],
                    "last_context_tokens": ctx,
                    "idle_minutes": idle_min,
                    "last_status": rec["last_status"],
                    "compacted_at": rec["compacted_at"],
                    "recommendation": advice,
                }
            )
        out.sort(key=lambda x: x["idle_minutes"])
        return out[:8]


# ---------------------------------------------------------------------------
# Active Turn & Thread State
# ---------------------------------------------------------------------------

class ActiveTurnState:
    def __init__(
        self,
        thread_id: str,
        turn_id: str,
        role: str,
        model: str,
        effort: str,
        sandbox: str,
        service_tier: str,
        max_tool_calls: int,
        max_model_steps: int,
        max_turn_blended_tokens: int,
        max_weekly_quota_pct: float,
        max_weekly_delta_24h_pct: float,
        override_quota: bool,
        override_24h_quota: bool,
        allow_credit_spend: bool,
        turn_start_blended: int,
        baseline_24h_pct: Optional[float],
        max_credits_in_window: Optional[float],
        expected_resets_at: Optional[int],
        watch_key: Optional[str] = None,
        events_dir: Optional[Path] = None,
    ) -> None:
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.role = role
        self.model = model
        self.effort = effort
        self.sandbox = sandbox
        self.service_tier = service_tier
        self.max_tool_calls = max_tool_calls
        self.max_model_steps = max_model_steps
        self.max_turn_blended_tokens = max_turn_blended_tokens
        self.max_weekly_quota_pct = max_weekly_quota_pct
        self.max_weekly_delta_24h_pct = max_weekly_delta_24h_pct
        self.override_quota = override_quota
        self.override_24h_quota = override_24h_quota
        self.allow_credit_spend = allow_credit_spend

        self.watch_key: str = watch_key or uuid.uuid4().hex
        self.events_dir: Optional[Path] = events_dir
        self.generated_seq = 0
        self.published_seq = 0
        self.last_publish_error: Optional[str] = None
        self.last_publish_attempt_at: Optional[str] = None
        self.last_published_monotonic: Optional[float] = None
        self.full_output_path: Optional[str] = None
        self.full_output_sha256: Optional[str] = None
        self.full_output_bytes: Optional[int] = None
        self.last_event_kind: Optional[str] = None

        self.started_utc = utc_iso()
        self.started_monotonic = time.monotonic()
        self.completed_monotonic: Optional[float] = None
        self.completed_utc: Optional[str] = None
        self.turn_start_blended = turn_start_blended
        self.turn_baseline_known = turn_start_blended >= 0
        self.current_total_blended = max(0, turn_start_blended)
        self.turn_blended_tokens = 0
        self.last_usage_breakdown: Dict[str, int] = compute_blended_tokens(None)
        self.model_steps = 0
        self.tool_calls = 0
        self.recent_actions: collections.deque[str] = collections.deque(maxlen=8)
        self.agent_chunks: List[str] = []
        self.final_agent_message: Optional[str] = None
        self.latest_diff: str = ""

        self.baseline_24h_pct = baseline_24h_pct
        self.max_credits_in_window = max_credits_in_window
        self.expected_resets_at = expected_resets_at
        self.latest_quota: Optional[Dict[str, Any]] = None

        self.status: str = "in_progress"
        self.guard_reason: Optional[str] = None
        self.interrupt_source: Optional[str] = None  # guard | manual | close
        self.interrupt_reason: Optional[str] = None
        self.interrupt_timer: Optional[threading.Timer] = None
        self.error_info: Optional[Any] = None
        self.wrapup_steer_sent: bool = False
        self.interrupt_sent: bool = False
        self.interrupt_sent_at: Optional[float] = None
        self._pending_requests: collections.OrderedDict[Any, Dict[str, Any]] = collections.OrderedDict()
        self.ledger_recorded: bool = False
        self.wait_poll_count: int = 0

    @property
    def pending_request(self) -> Optional[Dict[str, Any]]:
        return next(
            (r for r in self._pending_requests.values() if r["state"] in ("pending", "delivery_unknown")),
            None,
        )

    @property
    def event_seq(self) -> int:
        return self.published_seq

    def finish(self, status: str) -> None:
        if self.completed_monotonic is None:
            self.completed_monotonic = time.monotonic()
            self.completed_utc = utc_iso()
            self.status = status
            self._pending_requests.clear()

    def elapsed_seconds(self) -> float:
        end = self.completed_monotonic
        return round((end if end is not None else time.monotonic()) - self.started_monotonic, 2)

    def _publication_snapshot(self) -> Dict[str, Any]:
        latency = None
        if (
            self.completed_monotonic is not None
            and self.last_published_monotonic is not None
            and self.published_seq == self.generated_seq
        ):
            latency = round((self.last_published_monotonic - self.completed_monotonic) * 1000, 2)
        elapsed = self.elapsed_seconds()
        return {
            "instance_id": self.events_dir.parent.name if self.events_dir else None,
            "event_seq": self.published_seq,
            "generated_seq": self.generated_seq,
            "published_seq": self.published_seq,
            "last_publish_error": self.last_publish_error,
            "last_publish_attempt_at": self.last_publish_attempt_at,
            "full_output_path": self.full_output_path,
            "full_output_sha256": self.full_output_sha256,
            "full_output_bytes": self.full_output_bytes,
            "pending_requests_count": len(self._pending_requests),
            "pending_request_ids": list(self._pending_requests),
            "elapsed_seconds": elapsed,
            "timing": {
                "started_utc": self.started_utc,
                "completed_utc": self.completed_utc,
                "execution_seconds": elapsed,
                "publish_latency_ms": latency,
            },
        }

    def _message(self) -> str:
        return self.final_agent_message if self.final_agent_message is not None else "".join(self.agent_chunks)

    def terminal_result(self) -> Dict[str, Any]:
        return {
            "agent_message": self._message(),
            "diff": self.latest_diff,
            "status": self.effective_status(),
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "watch_key": self.watch_key,
            "elapsed_seconds": self.elapsed_seconds(),
            "model_steps": self.model_steps,
            "tool_calls": self.tool_calls,
            "turn_blended_tokens": self.turn_blended_tokens,
            "quota": self._quota_summary(),
            "error": self.error_info,
            "timestamp_utc": self.completed_utc,
        }

    def next_adaptive_wait_seconds(self) -> float:
        idx = min(self.wait_poll_count, len(ADAPTIVE_WAIT_SCHEDULE) - 1)
        return float(ADAPTIVE_WAIT_SCHEDULE[idx])

    def effective_status(self) -> str:
        eff_status = self.status
        if self.pending_request is not None and eff_status == "in_progress":
            return "needs_user_response"
        if self.guard_reason and eff_status in ("interrupted", "in_progress"):
            return "paused_by_guard" if self.status == "interrupted" else "interrupting_by_guard"
        if self.interrupt_source in ("manual", "close") and eff_status == "in_progress":
            return "interrupting"
        return eff_status

    def guard_classification(self) -> Tuple[Optional[str], Optional[str]]:
        if not self.guard_reason:
            return None, None
        if self.guard_reason.startswith(("model_steps_limit", "tool_calls_limit")):
            return (
                "step_checkpoint",
                (
                    "Step/tool checkpoint reached (NOT a quota/budget limit). Inspect recent_actions and local/remote state: "
                    "if Codex is making genuine forward progress (not stuck in a loop) and quota is healthy, "
                    "Gemini may autonomously continue on the same warm thread_id without waiting for user input."
                ),
            )
        return (
            "hard_budget_stop",
            "HARD BUDGET/QUOTA STOP. Report exact metrics to the user and wait for explicit approval before continuing.",
        )

    def minimal_snapshot(self) -> Dict[str, Any]:
        eff_status = self.effective_status()
        guard_kind, _ = self.guard_classification()
        return {
            "status": eff_status,
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "watch_key": self.watch_key,
            "events_dir": str(self.events_dir) if self.events_dir else None,
            **self._publication_snapshot(),
            "bridge_pid": os.getpid(),
            "last_event_kind": self.last_event_kind,
            "model_steps": self.model_steps,
            "max_model_steps": self.max_model_steps,
            "tool_calls": self.tool_calls,
            "max_tool_calls": self.max_tool_calls,
            "turn_blended_tokens": self.turn_blended_tokens,
            "guard_kind": guard_kind,
            "guard_reason": self.guard_reason,
            "interrupt_source": self.interrupt_source,
            "interrupt_reason": self.interrupt_reason,
            "has_pending_request": self.pending_request is not None,
            "recent_actions": list(self.recent_actions)[-3:],
        }

    def snapshot(self) -> Dict[str, Any]:
        eff_status = self.effective_status()

        diff_preview = self.latest_diff
        if len(diff_preview) > 4000:
            diff_preview = diff_preview[:4000] + f"\n... [truncated, total {len(self.latest_diff)} chars]"

        text = self._message()
        quota_summary = self._quota_summary()
        guard_kind, auto_resume_hint = self.guard_classification()

        return {
            "status": eff_status,
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "watch_key": self.watch_key,
            "events_dir": str(self.events_dir) if self.events_dir else None,
            **self._publication_snapshot(),
            "bridge_pid": os.getpid(),
            "role": self.role,
            "model": self.model,
            "effort": self.effort,
            "sandbox": self.sandbox,
            "service_tier": self.service_tier,
            "tool_calls": self.tool_calls,
            "max_tool_calls": self.max_tool_calls,
            "model_steps": self.model_steps,
            "max_model_steps": self.max_model_steps,
            "turn_blended_tokens": self.turn_blended_tokens,
            "max_turn_blended_tokens": self.max_turn_blended_tokens,
            "wrapup_steer_sent": self.wrapup_steer_sent,
            "guard_reason": self.guard_reason,
            "guard_kind": guard_kind,
            "interrupt_source": self.interrupt_source,
            "interrupt_reason": self.interrupt_reason,
            "auto_resume_hint": auto_resume_hint,
            "wait_poll_count": self.wait_poll_count,
            "next_adaptive_wait_seconds": self.next_adaptive_wait_seconds() if eff_status == "in_progress" else None,
            "recent_actions": list(self.recent_actions),
            "agent_message": text[:12000],
            "agent_message_truncated": len(text) > 12000,
            "agent_message_chars": len(text),
            "diff_preview": diff_preview,
            "pending_request": dict(self.pending_request) if self.pending_request else None,
            "quota": quota_summary,
            "error": self.error_info,
        }

    def _quota_summary(self) -> Optional[Dict[str, Any]]:
        quota_summary = None
        if self.latest_quota and self.latest_quota.get("valid"):
            w = self.latest_quota.get("weekly")
            w_pct = w.get("used_percent") if w else None
            delta_24h = None
            if w_pct is not None and self.baseline_24h_pct is not None:
                delta_24h = round(max(0.0, w_pct - self.baseline_24h_pct), 2)
            quota_summary = {
                "weekly_used_percent": w_pct,
                "delta_24h_weekly_pct": delta_24h,
                "credits_balance": self.latest_quota.get("credits_balance"),
                "resets_at_local": format_reset_local(w.get("resets_at")) if w else "unknown",
            }
        return quota_summary


# ---------------------------------------------------------------------------
# Core Codex App-Server Bridge Controller
# ---------------------------------------------------------------------------

BRIDGE_MARKER = "codex-bridge-events"


def _pid_definitely_dead(pid: int) -> bool:
    # Fail closed on access denied, invalid metadata or ambiguous process state.
    if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
        return False
    if os.name == "nt" and ctypes is not None and wintypes is not None:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER
        try:
            # Windows can retain a terminated process object while another handle is open.
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value != 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        pass
    return False


def _json_bytes(payload: Dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _atomic_write(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("xb") as stream:
            stream.write(data)
            stream.flush()
        os.replace(tmp, dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


class CodexBridge:
    def __init__(
        self,
        ledger_path: Optional[Path] = None,
        *,
        config_path: Optional[Path] = None,
        events_dir: Optional[Path] = None,
        event_publish_retry_delays: Tuple[float, ...] = (0.05, 0.2, 0.5, 1.0),
        interrupt_grace_seconds: Optional[float] = None,
        auto_compact_enabled: Optional[bool] = None,
        auto_compact_idle_minutes: Optional[float] = None,
        auto_compact_max_idle_minutes: Optional[float] = None,
        auto_compact_min_context_tokens: Optional[int] = None,
        auto_compact_poll_seconds: Optional[float] = None,
        auto_archive_on_close: Optional[bool] = None,
        auto_archive_idle_minutes: Optional[float] = None,
        state_db_path: Optional[Path] = None,
    ) -> None:
        self.config = load_bridge_config(config_path)
        self.role_presets: Dict[str, Dict[str, str]] = self.config["roles"]
        self.default_max_weekly_quota_pct: float = float(self.config["max_weekly_quota_pct"])
        self.default_max_weekly_delta_24h_pct: float = float(self.config["max_weekly_delta_24h_pct"])
        self.default_max_turn_blended_tokens: int = int(self.config["max_turn_blended_tokens"])
        self.default_max_tool_calls_by_role: Dict[str, int] = dict(self.config["max_tool_calls_by_role"])
        self.default_max_model_steps_by_role: Dict[str, int] = dict(self.config["max_model_steps_by_role"])
        self.default_max_xhigh_24h: int = int(self.config["max_xhigh_24h"])
        self.review_auto_xhigh: bool = bool(self.config["review_auto_xhigh"])
        self.disable_multi_agent: bool = bool(self.config["disable_multi_agent"])
        self.fleet_monitor: Dict[str, Any] = dict(self.config["fleet_monitor"])
        base_instr = str(self.config["developer_instructions"] or "").strip()
        if self.fleet_monitor.get("enabled") and self.fleet_monitor.get("url"):
            fleet_note = (
                f"\n4. To check cluster accelerator availability, query the local cached fleet monitor "
                f"(type={self.fleet_monitor.get('type', 'npu-top')}, url={self.fleet_monitor['url']} or via `codex_status`) "
                "instead of running raw `npu-smi` / `nvidia-smi` ASCII dumps repeatedly over SSH."
            )
            self.developer_instructions = (base_instr + fleet_note).strip()
        else:
            self.developer_instructions = base_instr

        self.ledger = UsageLedger(ledger_path or resolve_default_ledger_path())
        self._job = WinJobObject()
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)

        self.instance_id = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        events_base = Path(events_dir) if events_dir is not None else resolve_default_events_dir()
        try:
            events_base.mkdir(parents=True, exist_ok=True)
            events_base = events_base.resolve()
        except Exception:
            pass
        self.events_root = events_base / self.instance_id
        self._interrupt_grace_override = interrupt_grace_seconds
        self._started_utc = utc_iso()
        self._health_lock = threading.Lock()
        self._reader_thread: Optional[threading.Thread] = None
        self.event_publish_retry_delays = tuple(event_publish_retry_delays)
        self._event_writer_errors = 0
        self._last_writer_error: Optional[str] = None
        self._event_queue: queue.Queue = queue.Queue()
        self._event_writer_closed = False
        self._event_writer_thread = threading.Thread(
            target=self._event_writer_loop,
            daemon=True,
            name="codex-event-writer",
        )
        self._event_writer_thread.start()
        self._update_health()
        self._prune_old_event_dirs(events_base)

        self._proc: Optional[subprocess.Popen[str]] = None
        self._initialized = False
        self._next_rpc_id = 1
        self._pending_rpcs: Dict[int, Dict[str, Any]] = {}

        # State across warm threads
        self._threads: Dict[str, Dict[str, Any]] = {}  # thread_id -> metadata & cumulative blended tokens
        self._active_turns: Dict[str, ActiveTurnState] = {}  # thread_id -> latest ActiveTurnState
        self._latest_quota: Optional[Dict[str, Any]] = None

        # Pre-expiration idle warm auto-compact watchdog config & state
        ac_cfg = self.config["auto_compact"]
        env_en = os.environ.get("CODEX_BRIDGE_AUTO_COMPACT")
        if auto_compact_enabled is not None:
            self.auto_compact_enabled = bool(auto_compact_enabled)
        elif env_en is not None:
            self.auto_compact_enabled = _parse_bool_env(env_en, bool(ac_cfg["enabled"]))
        else:
            self.auto_compact_enabled = bool(ac_cfg["enabled"])

        self.auto_compact_idle_minutes = float(
            auto_compact_idle_minutes
            if auto_compact_idle_minutes is not None
            else os.environ.get("CODEX_BRIDGE_AUTO_COMPACT_IDLE_MIN", ac_cfg["idle_minutes"])
        )
        self.auto_compact_max_idle_minutes = float(
            auto_compact_max_idle_minutes
            if auto_compact_max_idle_minutes is not None
            else os.environ.get("CODEX_BRIDGE_AUTO_COMPACT_MAX_IDLE_MIN", ac_cfg["max_idle_minutes"])
        )
        self.auto_compact_min_context_tokens = int(
            auto_compact_min_context_tokens
            if auto_compact_min_context_tokens is not None
            else os.environ.get("CODEX_BRIDGE_AUTO_COMPACT_MIN_CTX", ac_cfg["min_context_tokens"])
        )
        self.auto_compact_poll_seconds = float(
            auto_compact_poll_seconds
            if auto_compact_poll_seconds is not None
            else os.environ.get("CODEX_BRIDGE_AUTO_COMPACT_POLL_SEC", ac_cfg["poll_seconds"])
        )
        aa_cfg = self.config["auto_archive"]
        env_arch = os.environ.get("CODEX_BRIDGE_AUTO_ARCHIVE_ON_CLOSE")
        if auto_archive_on_close is not None:
            self.auto_archive_on_close = bool(auto_archive_on_close)
        elif env_arch is not None:
            self.auto_archive_on_close = _parse_bool_env(env_arch, bool(aa_cfg["on_close"]))
        else:
            self.auto_archive_on_close = bool(aa_cfg["on_close"])
        self.auto_archive_idle_minutes = float(
            auto_archive_idle_minutes
            if auto_archive_idle_minutes is not None
            else os.environ.get("CODEX_BRIDGE_AUTO_ARCHIVE_IDLE_MIN", aa_cfg["idle_minutes"])
        )
        # Only attach CODEX_HOME/state_5.sqlite by default in production (ledger_path is None)
        # so isolated unit tests never touch real Codex Desktop state unless state_db_path is passed.
        if state_db_path is not None:
            self._state_db_path: Optional[Path] = Path(state_db_path)
        elif ledger_path is None:
            codex_home_env = os.environ.get("CODEX_HOME")
            codex_home = Path(codex_home_env).expanduser() if codex_home_env else (Path.home() / ".codex")
            self._state_db_path = codex_home / "state_5.sqlite"
        else:
            self._state_db_path = None
        self._last_archive_db_scan_at: float = 0.0
        self._watchdog_stop = threading.Event()
        self._watchdog_thread: Optional[threading.Thread] = None
        self._auto_compact_history: collections.deque[Dict[str, Any]] = collections.deque(maxlen=20)
        self._models_cache: List[Dict[str, Any]] = []
        self._models_cache_at: float = 0.0

    def _build_thread_config_overrides(self, service_tier: str) -> Dict[str, Any]:
        cfg_obj: Dict[str, Any] = {"service_tier": service_tier}
        if sys.platform == "win32":
            cfg_obj["windows"] = {"sandbox": "unelevated"}
        if self.disable_multi_agent:
            cfg_obj["features"] = {"multi_agent": False, "multi_agent_v2": False}
        return cfg_obj

    # ---- Atomic Turn Event Bridge (for zero-LLM-polling external watchers) ----

    def _update_health(self) -> None:
        # Serialize marker replacement separately from the turn/transport lock.
        with self._health_lock:
            reader = self._reader_thread
            health = {
                "schema": 1,
                "bridge_marker": BRIDGE_MARKER,
                "instance_id": self.instance_id,
                "bridge_pid": os.getpid(),
                "started_utc": self._started_utc,
                "heartbeat_utc": utc_iso(),
                "writer_alive": self._event_writer_thread.is_alive(),
                "reader_alive": reader is not None and reader.is_alive(),
                "writer_errors": self._event_writer_errors,
                "last_writer_error": self._last_writer_error,
            }
            try:
                _atomic_write(self.events_root / ".bridge_instance.json", _json_bytes(health))
            except OSError as exc:
                log_err(f"Bridge health write failed: {exc}")

    def _prune_old_event_dirs(self, events_base: Path) -> None:
        cutoff = time.time() - DEFAULT_EVENTS_PRUNE_HOURS * 3600.0
        try:
            for child in events_base.iterdir():
                try:
                    if (
                        child == self.events_root
                        or not child.is_dir()
                        or child.is_symlink()
                        or (hasattr(child, "is_junction") and child.is_junction())
                        or child.stat().st_mtime >= cutoff
                    ):
                        continue
                    marker = child / ".bridge_instance.json"
                    if marker.is_symlink() or not marker.is_file():
                        continue
                    info = json.loads(marker.read_text(encoding="utf-8"))
                    if (
                        isinstance(info, dict)
                        and info.get("bridge_marker") == BRIDGE_MARKER
                        and info.get("instance_id", child.name) == child.name
                        and _pid_definitely_dead(info.get("bridge_pid"))
                    ):
                        shutil.rmtree(child)
                except (OSError, ValueError, RecursionError):
                    continue
        except OSError:
            pass

    def _event_writer_loop(self) -> None:
        while True:
            item = self._event_queue.get()
            try:
                if item is None:
                    return
                turn, payload, result = item
                for delay in (0.0, *self.event_publish_retry_delays):
                    if delay:
                        time.sleep(delay)
                    with self._lock:
                        turn.last_publish_attempt_at = utc_iso()
                    try:
                        self._write_event(turn, payload, result)
                    except Exception as exc:
                        with self._lock:
                            self._event_writer_errors += 1
                            self._last_writer_error = turn.last_publish_error = f"{type(exc).__name__}: {exc}"
                            self._cond.notify_all()
                        log_err(f"Event writer error: {exc}")
                        if not isinstance(exc, OSError):
                            break
                    else:
                        with self._lock:
                            turn.published_seq = payload["seq"]
                            turn.last_published_monotonic = time.monotonic()
                            turn.last_publish_error = None
                            self._cond.notify_all()
                        break
                self._update_health()
            finally:
                self._event_queue.task_done()

    def _write_event(
        self,
        turn: ActiveTurnState,
        payload: Dict[str, Any],
        result: Optional[Dict[str, Any]],
    ) -> None:
        directory = turn.events_dir
        assert directory is not None
        if result is not None and "full_output_path" not in payload:
            data = _json_bytes(result)
            path = directory / "result.json"
            _atomic_write(path, data)
            digest = hashlib.sha256(data).hexdigest()
            with self._lock:
                turn.full_output_path = str(path)
                turn.full_output_sha256 = digest
                turn.full_output_bytes = len(data)
            payload.update(full_output_path=str(path), full_output_sha256=digest, full_output_bytes=len(data))
        _atomic_write(directory / f"{payload['seq']:06d}.json", _json_bytes(payload))

    def _publish_event_locked(self, turn: ActiveTurnState, kind: str) -> None:
        if self._event_writer_closed or turn.events_dir is None:
            return
        turn.generated_seq += 1
        turn.last_event_kind = kind
        eff_status = turn.effective_status()
        guard_kind, _ = turn.guard_classification()
        payload = {
            "schema": 1,
            "instance_id": self.instance_id,
            "bridge_pid": os.getpid(),
            "watch_key": turn.watch_key,
            "thread_id": turn.thread_id,
            "turn_id": turn.turn_id,
            "seq": turn.generated_seq,
            "event": kind,
            "status": eff_status,
            "guard_kind": guard_kind,
            "interrupt_source": turn.interrupt_source,
            "timestamp_utc": utc_iso(),
        }
        result = turn.terminal_result() if turn.completed_monotonic is not None else None
        self._event_queue.put_nowait((turn, payload, result))

    @staticmethod
    def _cancel_interrupt_timer_locked(turn: ActiveTurnState) -> None:
        timer = turn.interrupt_timer
        turn.interrupt_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def flush_events(self, timeout: float = 2.0) -> None:
        """Wait briefly for queued atomic event files to finish writing (useful for tests/shutdown)."""
        with self._event_queue.all_tasks_done:
            self._event_queue.all_tasks_done.wait_for(
                lambda: self._event_queue.unfinished_tasks == 0,
                timeout=max(0.05, timeout),
            )

    # ---- Subprocess & JSON-RPC Transport ----

    def ensure_started(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None and self._initialized:
                return
            self._shutdown_locked()

            base_cmd = resolve_codex_base_cmd()
            cmd = base_cmd + [
                "app-server",
                "--stdio",
                "-c",
                'service_tier="default"',
            ]
            if sys.platform == "win32":
                cmd += ["-c", 'windows.sandbox="unelevated"']
            if self.disable_multi_agent:
                cmd += [
                    "-c",
                    "features.multi_agent=false",
                    "-c",
                    "features.multi_agent_v2=false",
                ]
            log_err(f"Starting codex app-server: {cmd}")
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            self._job.assign(proc)
            self._proc = proc
            self._initialized = False

            t_out = threading.Thread(target=self._stdout_loop, args=(proc,), daemon=True, name="codex-stdout")
            t_err = threading.Thread(target=self._stderr_loop, args=(proc,), daemon=True, name="codex-stderr")
            self._reader_thread = t_out
            t_out.start()
            t_err.start()

        # Perform JSON-RPC handshake outside the lock
        resp = self._rpc_call(
            "initialize",
            {
                "clientInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "capabilities": {"experimentalApi": True},
            },
            timeout=20.0,
        )
        if "error" in resp and resp["error"]:
            self.shutdown()
            raise RuntimeError(f"codex app-server initialize failed: {resp['error']}")
        self._rpc_notify("initialized")
        with self._lock:
            self._initialized = True
            self._ensure_watchdog_started_locked()
        log_err("codex app-server initialized cleanly.")

    def _ensure_watchdog_started_locked(self) -> None:
        if (not self.auto_compact_enabled and self.auto_archive_idle_minutes <= 0) or self.auto_compact_poll_seconds <= 0:
            return
        if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
            return
        self._watchdog_stop.clear()
        t = threading.Thread(
            target=self._auto_compact_watchdog_loop,
            daemon=True,
            name="codex-auto-compact-watchdog",
        )
        self._watchdog_thread = t
        t.start()

    def shutdown(self) -> None:
        self._watchdog_stop.set()
        with self._lock:
            for t in self._active_turns.values():
                self._cancel_interrupt_timer_locked(t)
            self._shutdown_locked()
            if not self._event_writer_closed:
                self._event_writer_closed = True
                self._event_queue.put_nowait(None)
        if self._event_writer_thread.is_alive():
            self._event_writer_thread.join(timeout=2.0)
        self._update_health()
        self._job.close()

    def _shutdown_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream and not stream.closed:
                    stream.close()
            except Exception:
                pass
        # Fail any pending RPC calls
        for entry in self._pending_rpcs.values():
            entry["done"] = True
            entry["response"] = {"error": {"code": -32000, "message": "codex app-server disconnected"}}
        self._pending_rpcs.clear()
        self._cond.notify_all()

    def _send_raw_locked(self, payload: Dict[str, Any]) -> None:
        if self._proc is None or self._proc.poll() is not None or self._proc.stdin is None:
            raise RuntimeError("codex app-server process is not running")
        self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

    def _rpc_call(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 30.0) -> Dict[str, Any]:
        with self._lock:
            req_id = self._next_rpc_id
            self._next_rpc_id += 1
            waiter: Dict[str, Any] = {"done": False, "response": None}
            self._pending_rpcs[req_id] = waiter
            payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                payload["params"] = params
            self._send_raw_locked(payload)

            deadline = time.time() + timeout
            while not waiter["done"]:
                rem = deadline - time.time()
                if rem <= 0:
                    self._pending_rpcs.pop(req_id, None)
                    raise TimeoutError(f"codex app-server RPC '{method}' timed out after {timeout}s")
                self._cond.wait(timeout=rem)
            return waiter["response"]

    def _rpc_notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                payload["params"] = params
            self._send_raw_locked(payload)

    def _rpc_reply_server_request(self, req_id: Any, result: Dict[str, Any]) -> None:
        with self._lock:
            payload = {"jsonrpc": "2.0", "id": req_id, "result": result}
            self._send_raw_locked(payload)

    def _stderr_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            s = line.strip()
            if s:
                log_err(f"[app-server stderr] {s[:400]}")

    def _stdout_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                s = line.strip()
                if not s:
                    continue
                try:
                    msg = json.loads(s)
                except Exception:
                    log_err(f"[app-server non-json] {s[:200]}")
                    continue
                self._handle_message(msg)
        finally:
            with self._lock:
                if self._proc is proc:
                    log_err(f"codex app-server exited (rc={proc.poll()})")
                    for entry in self._pending_rpcs.values():
                        entry["done"] = True
                        entry["response"] = {"error": {"code": -32000, "message": "codex app-server exited unexpectedly"}}
                    self._pending_rpcs.clear()
                    for t in self._active_turns.values():
                        if t.status == "in_progress":
                            self._cancel_interrupt_timer_locked(t)
                            t.finish("failed")
                            t.error_info = "codex app-server exited unexpectedly"
                            self._record_turn_ledger_locked(t)
                            self._publish_event_locked(t, "app_server_exited")
                    for meta in self._threads.values():
                        if meta.get("compacting"):
                            meta["compacting"] = False
                            meta["compact_error"] = "codex app-server exited unexpectedly"
                            ev = meta.get("compact_done_event")
                            if ev is not None:
                                ev.set()
                    self._initialized = False
                    self._cond.notify_all()

    def _handle_message(self, msg: Dict[str, Any]) -> None:
        with self._lock:
            # 1. Response to one of our outgoing requests
            if "id" in msg and "method" not in msg:
                req_id = msg["id"]
                waiter = self._pending_rpcs.pop(req_id, None)
                if waiter is not None:
                    waiter["response"] = msg
                    waiter["done"] = True
                    self._cond.notify_all()
                return

            method = msg.get("method")
            params = msg.get("params") or {}

            # 2. Server-initiated request (approval / user input)
            if "id" in msg and method:
                tid = params.get("threadId")
                turn = self._active_turns.get(tid) if tid else None
                request_turn_id = params.get("turnId")
                if (
                    turn is not None
                    and turn.status == "in_progress"
                    and (request_turn_id is None or not turn.turn_id or str(request_turn_id) == turn.turn_id)
                ):
                    if msg["id"] in turn._pending_requests:
                        return
                    if not turn.turn_id and request_turn_id is not None:
                        turn.turn_id = str(request_turn_id)
                    turn._pending_requests[msg["id"]] = {
                        "thread_id": tid,
                        "turn_id": turn.turn_id,
                        "state": "pending",
                        "rpc_id": msg["id"],
                        "method": method,
                        "params": params,
                        "received_at": utc_iso(),
                    }
                    self._publish_event_locked(turn, "needs_user_response")
                    self._cond.notify_all()
                else:
                    # Unknown thread request: safely decline so app-server does not deadlock
                    log_err(f"Declining orphan server request {method} id={msg['id']}")
                    try:
                        self._rpc_reply_server_request(msg["id"], {"decision": "decline"})
                    except Exception:
                        pass
                return

            # 3. Server notifications
            if method == "account/rateLimits/updated":
                snap = parse_rate_limit_snapshot(params)
                if snap.get("valid"):
                    self._latest_quota = snap
                    for t in self._active_turns.values():
                        if t.status == "in_progress":
                            t.latest_quota = snap
                            self._evaluate_mid_turn_guards_locked(t)
                    self._cond.notify_all()
                return

            tid = params.get("threadId")
            meta = self._threads.get(tid) if tid else None
            if meta is not None and meta.get("compacting"):
                if method == "thread/compacted":
                    self._finish_compaction_locked(tid, meta, status="ok")
                elif method == "item/completed" and (params.get("item") or {}).get("type") == "contextCompaction":
                    self._finish_compaction_locked(tid, meta, status="ok")
                elif method == "turn/completed":
                    t_obj = params.get("turn") or {}
                    raw_status = t_obj.get("status") or "completed"
                    self._finish_compaction_locked(
                        tid,
                        meta,
                        status="ok" if raw_status == "completed" else f"failed:{raw_status}",
                        error=t_obj.get("error"),
                    )
                elif method == "error":
                    self._finish_compaction_locked(tid, meta, status="error", error=params)
                return

            turn = self._active_turns.get(tid) if tid else None
            if turn is None or turn.status != "in_progress":
                return

            # Ignore stale events from an older turn on the same thread; adopt turnId on early notifications
            ev_turn_id = params.get("turnId") or (params.get("turn") or {}).get("id")
            if ev_turn_id:
                if not turn.turn_id:
                    turn.turn_id = str(ev_turn_id)
                elif str(ev_turn_id) != turn.turn_id:
                    return

            if method == "thread/tokenUsage/updated":
                tu = params.get("tokenUsage") or {}
                tot = compute_blended_tokens(tu.get("total"))
                last = compute_blended_tokens(tu.get("last"))
                turn.last_usage_breakdown = last
                if not turn.turn_baseline_known:
                    turn.turn_start_blended = max(0, tot["blended_tokens"] - last["blended_tokens"])
                    turn.turn_baseline_known = True
                turn.current_total_blended = tot["blended_tokens"]
                turn.turn_blended_tokens = max(0, tot["blended_tokens"] - turn.turn_start_blended)
                turn.model_steps += 1
                if tid in self._threads:
                    self._threads[tid]["total_blended_tokens"] = tot["blended_tokens"]
                    if last["input_tokens"] > 0:
                        self._threads[tid]["last_context_tokens"] = last["input_tokens"]
                    self._threads[tid]["last_activity_at"] = time.time()
                self._evaluate_mid_turn_guards_locked(turn)
                self._cond.notify_all()

            elif method == "item/started":
                item = params.get("item") or {}
                itype = item.get("type")
                if itype in TOOL_ITEM_TYPES:
                    turn.tool_calls += 1
                    summary = self._summarize_item(item)
                    turn.recent_actions.append(f"#{turn.tool_calls} {summary}")
                    self._evaluate_mid_turn_guards_locked(turn)
                    self._cond.notify_all()

            elif method == "item/agentMessage/delta":
                delta = params.get("delta")
                if isinstance(delta, str):
                    turn.agent_chunks.append(delta)

            elif method == "item/completed":
                item = params.get("item") or {}
                if item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                    turn.final_agent_message = item["text"]

            elif method == "turn/diff/updated":
                diff = params.get("diff")
                if isinstance(diff, str):
                    turn.latest_diff = diff

            elif method == "turn/completed":
                t_obj = params.get("turn") or {}
                raw_status = t_obj.get("status")
                self._cancel_interrupt_timer_locked(turn)
                turn.error_info = t_obj.get("error")
                if raw_status in ("interrupted", "cancelled"):
                    turn.finish("interrupted")
                elif raw_status in ("failed", "error"):
                    turn.finish("failed")
                elif raw_status in ("completed", "complete", "succeeded", "success", "", None):
                    turn.finish("failed" if turn.error_info is not None else "completed")
                else:
                    turn.error_info = {
                        "raw_status": raw_status,
                        "reconciliation_required": True,
                        "error": turn.error_info,
                    }
                    turn.finish("protocol_error")
                if tid in self._threads:
                    self._threads[tid]["last_activity_at"] = time.time()
                self._record_turn_ledger_locked(turn)
                ev_kind = "paused_by_guard" if (turn.guard_reason and turn.status == "interrupted") else turn.status
                self._publish_event_locked(turn, ev_kind)
                self._cond.notify_all()

            elif method == "error":
                turn.error_info = params
                self._cond.notify_all()

    @staticmethod
    def _summarize_item(item: Dict[str, Any]) -> str:
        itype = item.get("type", "tool")
        if itype == "commandExecution":
            cmd = str(item.get("command") or "").strip()
            cmd = _WIN_SHELL_PREFIX_RE.sub("", cmd).strip()
            if len(cmd) >= 2 and cmd[0] == cmd[-1] and cmd[0] in ("'", '"'):
                cmd = cmd[1:-1].strip()
            cmd = " ".join(cmd.splitlines()).strip()
            return f"cmd: {cmd[:140]}"
        if itype == "fileChange":
            changes = item.get("changes") or []
            paths = []
            for c in changes[:4]:
                if isinstance(c, dict):
                    paths.append(str(c.get("path") or c.get("file") or ""))
            return f"fileChange: {', '.join(p for p in paths if p) or len(changes)}"
        if itype == "mcpToolCall":
            return f"mcp: {item.get('server')}/{item.get('tool')}"
        return itype

    # ---- Mid-Turn Circuit Breaker (Idempotent turn/interrupt) ----

    def _evaluate_mid_turn_guards_locked(self, turn: ActiveTurnState) -> None:
        if turn.status != "in_progress" or turn.interrupt_sent:
            return

        reason: Optional[str] = None

        # 1. Per-turn tool calls pause line
        if turn.max_tool_calls > 0 and turn.tool_calls >= turn.max_tool_calls:
            reason = f"tool_calls_limit ({turn.tool_calls}/{turn.max_tool_calls})"

        # 2. Per-turn LLM model steps pause line (bounds retry loops regardless of parallel tool fan-out)
        if reason is None and turn.max_model_steps > 0 and turn.model_steps >= turn.max_model_steps:
            reason = f"model_steps_limit ({turn.model_steps}/{turn.max_model_steps})"

        # 3. Per-turn blended token pause line
        if reason is None and turn.max_turn_blended_tokens > 0 and turn.turn_blended_tokens >= turn.max_turn_blended_tokens:
            reason = f"turn_blended_tokens_limit ({turn.turn_blended_tokens}/{turn.max_turn_blended_tokens})"

        # 3. Real-time server quota / 24h delta / paid-credit drain check
        if reason is None and turn.latest_quota and turn.latest_quota.get("valid"):
            q = turn.latest_quota
            now_unix = int(time.time())
            short_w = q.get("short")
            if short_w and (short_w.get("resets_at") is None or now_unix < short_w["resets_at"]):
                if (not turn.allow_credit_spend) and short_w["used_percent"] >= 100.0:
                    reason = f"burst_quota_exhausted ({short_w['used_percent']}%)"

            weekly_w = q.get("weekly")
            if reason is None and weekly_w and (weekly_w.get("resets_at") is None or now_unix < weekly_w["resets_at"]):
                w_pct = weekly_w["used_percent"]
                w_reset = weekly_w.get("resets_at")
                if (not turn.allow_credit_spend) and (
                    w_pct >= 100.0 or q.get("spend_control_reached") or q.get("rate_limit_reached_type")
                ):
                    reason = f"weekly_quota_exhausted ({w_pct}%)"
                elif (not turn.override_quota) and w_pct >= turn.max_weekly_quota_pct:
                    reason = f"weekly_quota_cap ({w_pct}% >= {turn.max_weekly_quota_pct}%)"
                elif (
                    (not turn.override_24h_quota)
                    and turn.baseline_24h_pct is not None
                    and (turn.expected_resets_at is None or w_reset is None or int(w_reset) == int(turn.expected_resets_at))
                    and (w_pct - turn.baseline_24h_pct) >= turn.max_weekly_delta_24h_pct
                ):
                    delta = round(w_pct - turn.baseline_24h_pct, 2)
                    reason = f"quota_24h_delta_cap (+{delta}% >= +{turn.max_weekly_delta_24h_pct}%)"
                elif (
                    (not turn.allow_credit_spend)
                    and q.get("credits_balance") is not None
                    and turn.max_credits_in_window is not None
                    and (turn.expected_resets_at is None or w_reset is None or int(w_reset) == int(turn.expected_resets_at))
                    and (turn.max_credits_in_window - q["credits_balance"]) > 0.01
                ):
                    reason = (
                        f"credit_drain_detected ({turn.max_credits_in_window} -> {q['credits_balance']})"
                    )

        if reason is not None:
            self._trigger_interrupt_locked(turn, reason)
            return

        # 4. Soft wrap-up warning (single idempotent turn/steer) so Codex finishes cleanly
        #    instead of being hard-cut before outputting its final conclusion.
        if not turn.wrapup_steer_sent and turn.turn_id:
            step_lead = 8 if turn.max_model_steps >= 20 else 3
            near_steps = turn.max_model_steps >= 5 and turn.model_steps >= (turn.max_model_steps - step_lead)
            near_tools = turn.max_tool_calls >= 10 and turn.tool_calls >= int(turn.max_tool_calls * 0.90)
            near_tokens = turn.max_turn_blended_tokens >= 20_000 and turn.turn_blended_tokens >= int(
                turn.max_turn_blended_tokens * 0.85
            )
            if near_steps or near_tools or near_tokens:
                self._trigger_soft_wrapup_locked(turn)

    def _trigger_soft_wrapup_locked(self, turn: ActiveTurnState) -> None:
        if turn.wrapup_steer_sent or turn.interrupt_sent or not turn.turn_id:
            return
        turn.wrapup_steer_sent = True
        log_err(
            f"Sending soft wrap-up steer to thread={turn.thread_id} turn={turn.turn_id} "
            f"(steps={turn.model_steps}/{turn.max_model_steps}, tools={turn.tool_calls}/{turn.max_tool_calls}, "
            f"blended={turn.turn_blended_tokens}/{turn.max_turn_blended_tokens})"
        )
        tid, turn_id = turn.thread_id, turn.turn_id
        threading.Thread(
            target=self._send_wrapup_steer_async,
            args=(tid, turn_id),
            daemon=True,
            name="codex-wrapup-steer",
        ).start()

    def _send_wrapup_steer_async(self, thread_id: str, turn_id: str) -> None:
        try:
            self._rpc_call(
                "turn/steer",
                {
                    "threadId": thread_id,
                    "expectedTurnId": turn_id,
                    "input": [{"type": "text", "text": SOFT_WRAPUP_STEER_MESSAGE}],
                },
                timeout=8.0,
            )
        except Exception as exc:
            log_err(f"Soft wrap-up turn/steer warning for {thread_id}/{turn_id}: {exc}")

    def _trigger_interrupt_locked(self, turn: ActiveTurnState, reason: str, *, source: str = "guard") -> None:
        """Idempotent single-shot turn/interrupt to avoid hanging app-server interrupt queues."""
        if turn.interrupt_sent:
            return
        turn.interrupt_sent = True
        turn.interrupt_sent_at = time.monotonic()
        turn.interrupt_source = source
        turn.interrupt_reason = reason
        if source == "guard":
            turn.guard_reason = reason
        log_err(f"Interrupting thread={turn.thread_id} turn={turn.turn_id} (source={source}): {reason}")
        # Schedule background grace timer so interrupt_timeout progresses even when caller never invokes codex_wait
        grace = (
            float(self._interrupt_grace_override)
            if self._interrupt_grace_override is not None
            else float(INTERRUPT_GRACE_SECONDS)
        )
        tid, turn_id = turn.thread_id, turn.turn_id
        timer = threading.Timer(
            max(0.05, grace),
            self._on_interrupt_grace_timeout,
            args=(turn, tid, turn_id),
        )
        timer.daemon = True
        turn.interrupt_timer = timer
        timer.start()
        # Send turn/interrupt asynchronously without blocking the stdout reader thread
        threading.Thread(
            target=self._send_interrupt_async,
            args=(tid, turn_id),
            daemon=True,
            name="codex-interrupt",
        ).start()
        self._cond.notify_all()

    def _on_interrupt_grace_timeout(
        self,
        expected_turn: ActiveTurnState,
        thread_id: str,
        expected_turn_id: str,
    ) -> None:
        with self._lock:
            cur = self._active_turns.get(thread_id)
            if cur is not expected_turn:
                return
            if cur.status != "in_progress" or not cur.interrupt_sent:
                return
            if expected_turn_id and cur.turn_id and cur.turn_id != expected_turn_id:
                return
            cur.interrupt_timer = None
            cur.finish("interrupt_timeout")
            log_err(
                f"Interrupt grace timeout for thread={thread_id} turn={cur.turn_id} "
                f"(source={cur.interrupt_source}, reason={cur.interrupt_reason})"
            )
            self._record_turn_ledger_locked(cur)
            self._publish_event_locked(cur, "interrupt_timeout")
            self._cond.notify_all()

    def _send_interrupt_async(self, thread_id: str, turn_id: str) -> None:
        try:
            self._rpc_call("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=8.0)
        except Exception as exc:
            log_err(f"turn/interrupt RPC error for {thread_id}/{turn_id}: {exc}")

    # ---- Pre-Expiration Idle Warm Auto-Compact Watchdog (0 LLM orchestration tokens) ----

    def _finish_compaction_locked(
        self,
        thread_id: str,
        meta: Dict[str, Any],
        *,
        status: str,
        error: Optional[Any] = None,
    ) -> None:
        if not meta.get("compacting"):
            return
        meta["compacting"] = False
        meta["compact_status"] = status
        meta["compact_error"] = error
        if status == "ok":
            before_ctx = int(meta.get("last_context_tokens") or 0)
            meta["last_compacted_at"] = time.time()
            meta["last_compacted_from_tokens"] = before_ctx
            meta["last_context_tokens"] = 0
            meta["compact_count"] = int(meta.get("compact_count") or 0) + 1
            meta["auto_compact_last_result"] = f"ok (from {before_ctx} tokens)"
        else:
            meta["auto_compact_last_result"] = f"{status}: {error}" if error else status
        ev = meta.get("compact_done_event")
        if ev is not None:
            ev.set()
        self._cond.notify_all()

    def _auto_compact_watchdog_loop(self) -> None:
        log_err(
            f"Auto-compact watchdog started (idle={self.auto_compact_idle_minutes}m.."
            f"{self.auto_compact_max_idle_minutes}m, min_ctx={self.auto_compact_min_context_tokens}, "
            f"poll={self.auto_compact_poll_seconds}s)"
        )
        while not self._watchdog_stop.wait(timeout=self.auto_compact_poll_seconds):
            try:
                self.run_auto_compact_sweep()
            except Exception as exc:
                log_err(f"Auto-compact watchdog sweep error: {exc}")
            try:
                self.run_auto_archive_sweep()
            except Exception as exc:
                log_err(f"Auto-archive watchdog sweep error: {exc}")

    def _collect_persistent_archive_candidates(
        self, cur_now: float, skip_tids: set
    ) -> List[Tuple[str, float, bool]]:
        """Finds >24h old bridge-created unarchived threads across restarts via ledger + state_5.sqlite (ro)."""
        db_path = self._state_db_path
        if db_path is None or not db_path.is_file():
            return []
        ledger_tids = {tid for tid in self.ledger.all_turn_thread_ids() if tid not in skip_tids}
        if not ledger_tids:
            return []

        cutoff_ts = cur_now - self.auto_archive_idle_minutes * 60.0
        out: List[Tuple[str, float, bool]] = []
        con: Optional[sqlite3.Connection] = None
        try:
            uri = f"file:{db_path.as_posix()}?mode=ro"
            con = sqlite3.connect(uri, uri=True, timeout=2.0)
            cur = con.cursor()
            tid_list = sorted(ledger_tids)
            for i in range(0, len(tid_list), 500):
                chunk = tid_list[i : i + 500]
                q = (
                    "SELECT id, updated_at FROM threads "
                    f"WHERE id IN ({','.join('?' * len(chunk))}) "
                    "AND archived = 0 AND thread_source IS NULL AND updated_at <= ?"
                )
                for tid, upd_at in cur.execute(q, chunk + [cutoff_ts]).fetchall():
                    if tid in skip_tids:
                        continue
                    idle_min = max(0.0, (cur_now - float(upd_at or 0.0)) / 60.0)
                    out.append((str(tid), idle_min, False))
        except Exception as exc:
            log_err(f"auto-archive persistent DB scan warning: {exc}")
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
        return out

    def run_auto_archive_sweep(
        self, now: Optional[float] = None, *, force_db_scan: bool = False
    ) -> List[Dict[str, Any]]:
        """Auto-archives bridge-created threads once idle past auto_archive_idle_minutes (default 24h).

        Scans both in-memory loaded threads and persisted ledger threads (cross-checked read-only
        against state_5.sqlite where thread_source IS NULL) so 24h next-day archiving survives
        codex_close and MCP restarts. Never archives user-created Codex Desktop threads.
        Archived threads remain on disk and auto-unarchive transparently on codex_start/codex_fork_review.
        """
        if self.auto_archive_idle_minutes <= 0:
            return []
        cur_now = float(now if now is not None else time.time())
        candidates: List[Tuple[str, float, bool]] = []
        skip_tids = set()

        with self._lock:
            if not self._initialized or self._proc is None or self._proc.poll() is not None:
                return []
            for tid, meta in list(self._threads.items()):
                t = self._active_turns.get(tid)
                is_active = (t is not None and t.status == "in_progress") or bool(meta.get("compacting"))
                if is_active or not meta.get("created_by_bridge"):
                    skip_tids.add(tid)
                    continue
                last_act = float(meta.get("last_activity_at") or 0.0)
                if last_act <= 0.0:
                    skip_tids.add(tid)
                    continue
                idle_min = (cur_now - last_act) / 60.0
                if idle_min >= self.auto_archive_idle_minutes:
                    candidates.append((tid, idle_min, True))
                    skip_tids.add(tid)
                else:
                    skip_tids.add(tid)
            for tid, t in list(self._active_turns.items()):
                if t.status == "in_progress":
                    skip_tids.add(tid)

            do_db_scan = (
                self._state_db_path is not None
                and (
                    force_db_scan
                    or self._last_archive_db_scan_at <= 0.0
                    or (cur_now - self._last_archive_db_scan_at) >= DEFAULT_AUTO_ARCHIVE_DB_SCAN_INTERVAL_SECONDS
                )
            )
            if do_db_scan:
                self._last_archive_db_scan_at = cur_now

        if do_db_scan:
            candidates.extend(self._collect_persistent_archive_candidates(cur_now, skip_tids))

        archived_events: List[Dict[str, Any]] = []
        for tid, idle_min, is_loaded in candidates:
            archived_ok = False
            err_msg: Optional[str] = None
            if is_loaded:
                try:
                    self._rpc_call("thread/unsubscribe", {"threadId": tid}, timeout=10.0)
                except Exception as exc:
                    log_err(f"auto-archive unsubscribe warning ({tid}): {exc}")
            try:
                a_resp = self._rpc_call("thread/archive", {"threadId": tid}, timeout=15.0)
                if "error" in a_resp and a_resp["error"]:
                    err_msg = str(a_resp["error"])
                    log_err(f"auto-archive error ({tid}): {err_msg}")
                else:
                    archived_ok = True
            except Exception as exc:
                err_msg = str(exc)
                log_err(f"auto-archive exception ({tid}): {exc}")
            if archived_ok:
                with self._lock:
                    self._threads.pop(tid, None)
                    self._active_turns.pop(tid, None)
            archived_events.append({
                "thread_id": tid,
                "idle_minutes": round(idle_min, 1),
                "archived": archived_ok,
                "error": err_msg,
            })
        return archived_events

    def run_auto_compact_sweep(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Scans bridge-owned loaded threads and warms-compacts idle >=200K threads before KV expiry.

        Pure Python local check (0 LLM tokens when no thread qualifies). Never touches Codex Desktop
        threads or threads past `auto_compact_max_idle_minutes` (where KV cache may already be cold).
        """
        if not self.auto_compact_enabled:
            return []
        cur_now = float(now if now is not None else time.time())
        candidates: List[Tuple[str, int, float]] = []
        skipped_events: List[Dict[str, Any]] = []

        with self._lock:
            if not self._initialized or self._proc is None or self._proc.poll() is not None:
                return []
            for tid, meta in list(self._threads.items()):
                if meta.get("compacting"):
                    continue
                t = self._active_turns.get(tid)
                if t is not None and t.status == "in_progress":
                    continue
                ctx = int(meta.get("last_context_tokens") or 0)
                if ctx < self.auto_compact_min_context_tokens:
                    continue
                last_act = float(meta.get("last_activity_at") or 0.0)
                if last_act <= 0.0:
                    continue
                last_cmp = float(meta.get("last_compacted_at") or 0.0)
                if last_cmp >= last_act:
                    continue
                idle_min = (cur_now - last_act) / 60.0
                if idle_min < self.auto_compact_idle_minutes:
                    continue
                if idle_min > self.auto_compact_max_idle_minutes:
                    if not meta.get("past_warm_skip_logged"):
                        meta["past_warm_skip_logged"] = True
                        reason = (
                            f"skipped_past_warm_window ({idle_min:.1f}m > "
                            f"{self.auto_compact_max_idle_minutes}m; avoid cold-compact)"
                        )
                        meta["auto_compact_last_result"] = reason
                        ev_rec = {
                            "timestamp_utc": utc_iso(),
                            "thread_id": tid,
                            "before_context_tokens": ctx,
                            "idle_minutes": round(idle_min, 1),
                            "status": "skipped_past_warm_window",
                            "reason": reason,
                        }
                        self._auto_compact_history.append(ev_rec)
                        skipped_events.append(ev_rec)
                    continue
                candidates.append((tid, ctx, idle_min))

        results: List[Dict[str, Any]] = list(skipped_events)
        for tid, ctx, idle_min in candidates:
            res = self._compact_thread_internal(
                tid,
                before_ctx=ctx,
                idle_min=idle_min,
                trigger="auto_idle_watchdog",
            )
            results.append(res)
        return results

    def _compact_thread_internal(
        self,
        thread_id: str,
        *,
        before_ctx: int,
        idle_min: float,
        trigger: str,
    ) -> Dict[str, Any]:
        # 1. Verify account-level quota & credit safety guards before compacting
        blocked, quota, _summary = self.check_preflight_guards(
            role="code",
            effort="medium",
            service_tier="default",
            allow_elevated_tier=False,
            allow_xhigh=False,
            max_weekly_quota_pct=self.default_max_weekly_quota_pct,
            max_weekly_delta_24h_pct=self.default_max_weekly_delta_24h_pct,
            max_xhigh_24h=self.default_max_xhigh_24h,
            override_quota=False,
            override_24h_quota=False,
            allow_credit_spend=False,
        )
        if blocked:
            with self._lock:
                meta = self._threads.get(thread_id)
                if meta is not None:
                    meta["auto_compact_last_result"] = f"skipped_quota_guard: {blocked}"
                    # Prevent retrying every minute during the same idle cycle when quota is blocked
                    meta["last_compacted_at"] = time.time()
            rec = {
                "timestamp_utc": utc_iso(),
                "thread_id": thread_id,
                "trigger": trigger,
                "before_context_tokens": before_ctx,
                "idle_minutes": round(idle_min, 1),
                "status": "skipped_quota_guard",
                "reason": blocked,
            }
            self._auto_compact_history.append(rec)
            log_err(f"Auto-compact skipped for {thread_id}: {blocked}")
            return rec

        # 2. Re-check thread idle state atomically and claim compaction lock
        done_ev = threading.Event()
        with self._lock:
            meta = self._threads.get(thread_id)
            t = self._active_turns.get(thread_id)
            if (
                meta is None
                or meta.get("compacting")
                or (t is not None and t.status == "in_progress")
                or int(meta.get("last_context_tokens") or 0) < self.auto_compact_min_context_tokens
            ):
                return {
                    "timestamp_utc": utc_iso(),
                    "thread_id": thread_id,
                    "trigger": trigger,
                    "status": "skipped_state_changed",
                }
            meta["compacting"] = True
            meta["compact_done_event"] = done_ev
            meta["compact_status"] = None
            meta["compact_error"] = None

        log_err(
            f"Triggering pre-expiry warm auto-compact for thread={thread_id} "
            f"(ctx={before_ctx}, idle={idle_min:.1f}m)"
        )

        # 3. Call official `thread/compact/start` RPC and await completion notification
        status = "ok"
        error_info: Optional[Any] = None
        try:
            resp = self._rpc_call("thread/compact/start", {"threadId": thread_id}, timeout=30.0)
            if "error" in resp and resp["error"]:
                status = "error"
                error_info = resp["error"]
                with self._lock:
                    meta = self._threads.get(thread_id)
                    if meta is not None:
                        self._finish_compaction_locked(thread_id, meta, status="error", error=error_info)
            else:
                finished = done_ev.wait(timeout=DEFAULT_AUTO_COMPACT_WAIT_SECONDS)
                with self._lock:
                    meta = self._threads.get(thread_id)
                    if not finished:
                        status = "timeout"
                        error_info = f"compaction notification timed out after {DEFAULT_AUTO_COMPACT_WAIT_SECONDS}s"
                        if meta is not None and meta.get("compacting"):
                            self._finish_compaction_locked(thread_id, meta, status="timeout", error=error_info)
                    elif meta is not None:
                        status = str(meta.get("compact_status") or "ok")
                        error_info = meta.get("compact_error")
        except Exception as exc:
            status = "error"
            error_info = str(exc)
            with self._lock:
                meta = self._threads.get(thread_id)
                if meta is not None and meta.get("compacting"):
                    self._finish_compaction_locked(thread_id, meta, status="error", error=error_info)

        w = quota.get("weekly") if (quota and quota.get("valid")) else None
        rec = {
            "timestamp_utc": utc_iso(),
            "kind": "compact",
            "thread_id": thread_id,
            "trigger": trigger,
            "before_context_tokens": before_ctx,
            "idle_minutes": round(idle_min, 1),
            "status": status,
            "error": error_info,
            "weekly_used_percent": w.get("used_percent") if w else None,
            "resets_at": w.get("resets_at") if w else None,
            "credits_balance": quota.get("credits_balance") if quota else None,
        }
        self._auto_compact_history.append(rec)
        self.ledger.append(rec)
        log_err(f"Auto-compact finished for thread={thread_id}: status={status} (from {before_ctx} tokens)")
        return rec

    def _record_turn_ledger_locked(self, turn: ActiveTurnState) -> None:
        if turn.ledger_recorded:
            return
        turn.ledger_recorded = True
        q = turn.latest_quota or self._latest_quota
        w = q.get("weekly") if (q and q.get("valid")) else None
        thread_meta = self._threads.get(turn.thread_id) or {}
        last_ctx = int(turn.last_usage_breakdown.get("input_tokens") or 0)
        self.ledger.append(
            {
                "timestamp_utc": utc_iso(),
                "kind": "turn",
                "thread_id": turn.thread_id,
                "turn_id": turn.turn_id,
                "role": turn.role,
                "model": turn.model,
                "effort": turn.effort,
                "sandbox": turn.sandbox,
                "cwd": thread_meta.get("cwd"),
                "service_tier": turn.service_tier,
                "status": turn.status,
                "guard_reason": turn.guard_reason,
                "tool_calls": turn.tool_calls,
                "model_steps": turn.model_steps,
                "delta_blended_tokens": turn.turn_blended_tokens,
                "last_context_tokens": last_ctx if last_ctx > 0 else None,
                "weekly_used_percent": w.get("used_percent") if w else None,
                "resets_at": w.get("resets_at") if w else None,
                "credits_balance": q.get("credits_balance") if q else None,
            }
        )

    # ---- Pre-Flight Quota & Policy Verification ----

    def fetch_live_quota(self, record_snapshot: bool = True) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        self.ensure_started()
        resp = self._rpc_call("account/rateLimits/read", {}, timeout=15.0)
        if "error" in resp and resp["error"]:
            raise RuntimeError(f"account/rateLimits/read failed: {resp['error']}")
        snap = parse_rate_limit_snapshot(resp.get("result") or {})
        with self._lock:
            if snap.get("valid"):
                self._latest_quota = snap
        summary = self.ledger.summarize_24h(snap if snap.get("valid") else None)
        if record_snapshot and snap.get("valid"):
            w = snap.get("weekly")
            self.ledger.append(
                {
                    "timestamp_utc": utc_iso(),
                    "kind": "snapshot",
                    "weekly_used_percent": w.get("used_percent") if w else None,
                    "resets_at": w.get("resets_at") if w else None,
                    "credits_balance": snap.get("credits_balance"),
                }
            )
        return (snap if snap.get("valid") else None), summary

    def fetch_available_models(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Fetches available Codex models via 0-token `model/list` RPC with short in-memory TTL cache."""
        now_ts = time.time()
        with self._lock:
            if (
                not force_refresh
                and self._models_cache
                and (now_ts - self._models_cache_at) < DEFAULT_MODEL_CACHE_TTL_SECONDS
            ):
                return list(self._models_cache)
        try:
            self.ensure_started()
            resp = self._rpc_call("model/list", {}, timeout=15.0)
            if "error" in resp and resp["error"]:
                return list(self._models_cache)
            res = resp.get("result") or {}
            raw_list = res.get("data") or res.get("models") or []
            parsed: List[Dict[str, Any]] = []
            for idx, item in enumerate(raw_list):
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("id") or item.get("model") or "").strip()
                if not mid:
                    continue
                parsed.append(
                    {
                        "id": mid,
                        "is_default": bool(item.get("isDefault") or item.get("is_default")),
                        "hidden": bool(item.get("hidden", False)),
                        "upgrade": str(item.get("upgrade") or "").strip() or None,
                        "priority_index": idx,
                    }
                )
            with self._lock:
                if parsed:
                    self._models_cache = parsed
                    self._models_cache_at = time.time()
                return list(self._models_cache)
        except Exception as exc:
            log_err(f"model/list warning: {exc}")
            with self._lock:
                return list(self._models_cache)

    def resolve_model(self, spec: str, *, fallback: str = "", force_refresh: bool = False) -> str:
        raw = str(spec or "").strip()
        low = raw.lower()
        if raw and low not in ("latest", "auto") and not low.startswith("latest:"):
            return raw
        catalog = self.fetch_available_models(force_refresh=force_refresh)
        return resolve_model_from_catalog(raw, catalog, fallback=fallback)

    def check_preflight_guards(
        self,
        *,
        role: str = "code",
        effort: str,
        service_tier: str,
        allow_elevated_tier: bool,
        allow_xhigh: bool,
        max_weekly_quota_pct: float,
        max_weekly_delta_24h_pct: float,
        max_xhigh_24h: int,
        override_quota: bool,
        override_24h_quota: bool,
        allow_credit_spend: bool,
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]], Dict[str, Any]]:
        if service_tier in ELEVATED_TIERS and not allow_elevated_tier:
            return (
                f"BLOCKED: service_tier='{service_tier}' incurs quota/credit multipliers. "
                "Use 'default' unless the user explicitly approves allow_elevated_tier=true.",
                None,
                {},
            )

        # Review / brainstorm roles may auto-escalate to xhigh without a 24h count cap when review_auto_xhigh=True
        # (policy: after 2 unsuccessful high-effort attempts; still guarded by weekly / 24h / credits / turn token caps).
        # Code role xhigh and max/ultra efforts still require explicit allow_xhigh=true and remain subject to max_xhigh_24h.
        review_auto_xhigh = self.review_auto_xhigh and (effort == "xhigh" and role in ("review", "brainstorm"))
        if effort in ELEVATED_EFFORTS and not allow_xhigh and not review_auto_xhigh:
            return (
                f"BLOCKED: effort='{effort}' for role='{role}' requires explicit user confirmation and allow_xhigh=true.",
                None,
                {},
            )

        quota, summary = self.fetch_live_quota(record_snapshot=True)

        if effort in ELEVATED_EFFORTS and not review_auto_xhigh and summary["xhigh_24h"] >= max_xhigh_24h:
            return (
                f"BLOCKED (xhigh Cap): {summary['xhigh_24h']}/{max_xhigh_24h} xhigh/max/ultra calls "
                "already used in the last 24h.",
                quota,
                summary,
            )

        if quota is None:
            if not override_quota:
                return (
                    "BLOCKED (Quota Unknown / Fail-Closed): Could not read live Codex rate limits. "
                    "Only pass override_quota=true with explicit user approval.",
                    None,
                    summary,
                )
            return None, None, summary

        now_unix = int(time.time())
        credits = quota.get("credits_balance")

        if (not allow_credit_spend) and quota.get("ordinary_usage_allowed") is False:
            return (
                f"BLOCKED (Ordinary Usage Disallowed / Credit Protection): ordinaryUsageAllowed=false "
                f"(credits={credits}). Ask the user before passing allow_credit_spend=true.",
                quota,
                summary,
            )

        short_w = quota.get("short")
        if short_w and (short_w.get("resets_at") is None or now_unix < short_w["resets_at"]):
            if (not allow_credit_spend) and short_w["used_percent"] >= 100.0:
                return (
                    f"BLOCKED (Burst Quota Exhausted): Short window ({short_w['window_minutes']}m) is at "
                    f"{short_w['used_percent']}% (resets {format_reset_local(short_w.get('resets_at'))}). "
                    f"Refusing to spill into paid credits (balance={credits}).",
                    quota,
                    summary,
                )

        weekly_w = quota.get("weekly")
        if weekly_w and (weekly_w.get("resets_at") is None or now_unix < weekly_w["resets_at"]):
            w_pct = weekly_w["used_percent"]
            reset_str = format_reset_local(weekly_w.get("resets_at"))

            if (not allow_credit_spend) and (
                w_pct >= 100.0 or quota.get("spend_control_reached") or quota.get("rate_limit_reached_type")
            ):
                return (
                    f"BLOCKED (Weekly Quota Exhausted / Credit Protection): Weekly quota is at {w_pct}% "
                    f"(resets {reset_str}; spend_control={quota.get('spend_control_reached')}; "
                    f"limit_type={quota.get('rate_limit_reached_type')}). Refusing to spend paid credits "
                    f"(balance={credits}).",
                    quota,
                    summary,
                )

            if (not allow_credit_spend) and credits is not None and summary.get("max_credits_in_window") is not None:
                if (summary["max_credits_in_window"] - credits) > 0.01:
                    return (
                        f"BLOCKED (Credit Drain Detected): Paid credits dropped from "
                        f"{summary['max_credits_in_window']} to {credits} in the active weekly window "
                        f"(resets {reset_str}). Ask the user before passing allow_credit_spend=true.",
                        quota,
                        summary,
                    )

            if (not override_quota) and w_pct >= max_weekly_quota_pct:
                return (
                    f"BLOCKED (Weekly Quota Cap): Weekly quota usage is {w_pct}% >= limit "
                    f"{max_weekly_quota_pct}% (resets {reset_str}). Ask the user before overriding.",
                    quota,
                    summary,
                )

            delta_24h = summary.get("delta_24h_weekly_pct")
            if (not override_24h_quota) and delta_24h is not None and delta_24h >= max_weekly_delta_24h_pct:
                return (
                    f"BLOCKED (24h Weekly Quota Delta Cap): Weekly quota rose by +{delta_24h}% in the "
                    f"last 24h (from {summary['baseline_24h_weekly_pct']}% to {w_pct}%, limit=+{max_weekly_delta_24h_pct}%). "
                    "Confirm with the user before continuing (raise max_weekly_delta_24h_pct or pass override_24h_quota=true).",
                    quota,
                    summary,
                )

        return None, quota, summary

    # ---- Waiting Loop (handles live progress, pending requests, & interrupt grace timeout) ----

    def wait_for_turn(self, thread_id: str, wait_seconds: float = DEFAULT_WAIT_SECONDS) -> Dict[str, Any]:
        wait_seconds = max(0.5, min(float(wait_seconds), MAX_WAIT_SECONDS))
        deadline = time.monotonic() + wait_seconds
        with self._lock:
            turn = self._active_turns.get(thread_id)
            if turn is None:
                return {"error": f"No tracked turn for thread_id={thread_id}"}

            while turn.status == "in_progress" and turn.pending_request is None:
                # Enforce grace timeout if an interrupt was already sent
                if turn.interrupt_sent and turn.interrupt_sent_at is not None:
                    grace = (
                        float(self._interrupt_grace_override)
                        if self._interrupt_grace_override is not None
                        else float(INTERRUPT_GRACE_SECONDS)
                    )
                    grace_rem = (turn.interrupt_sent_at + grace) - time.monotonic()
                    if grace_rem <= 0:
                        self._cancel_interrupt_timer_locked(turn)
                        turn.finish("interrupt_timeout")
                        self._record_turn_ledger_locked(turn)
                        self._publish_event_locked(turn, "interrupt_timeout")
                        break
                    rem = min(max(0.05, deadline - time.monotonic()), grace_rem)
                else:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                self._cond.wait(timeout=rem)

            # Give the initial terminal response a chance to carry the artifact.
            # Never wait for disk retries or extend the requested wait window.
            if turn.completed_monotonic is not None and turn.generated_seq > turn.published_seq:
                self._cond.wait_for(
                    lambda: turn.published_seq == turn.generated_seq or turn.last_publish_error is not None,
                    timeout=max(0.0, min(0.1, deadline - time.monotonic())),
                )
            return turn.snapshot()

    # ---- High-Level MCP Tool Operations ----

    def tool_status(self) -> Dict[str, Any]:
        quota, summary = self.fetch_live_quota(record_snapshot=True)
        models_catalog = self.fetch_available_models(force_refresh=True)
        resolved_role_models = {
            r: resolve_model_from_catalog(p["model"], models_catalog, fallback="") or "<inherit ~/.codex/config.toml>"
            for r, p in self.role_presets.items()
        }
        visible_models = [
            {"id": m["id"], "is_default": m["is_default"]}
            for m in models_catalog
            if not m.get("hidden")
        ]
        now_ts = time.time()
        with self._lock:
            threads_out = []
            in_prog_ids = set()
            for tid, meta in self._threads.items():
                t = self._active_turns.get(tid)
                if t and t.status == "in_progress":
                    in_prog_ids.add(tid)
                last_act = float(meta.get("last_activity_at") or 0.0)
                idle_min = round(max(0.0, (now_ts - last_act) / 60.0), 1) if last_act > 0 else None
                threads_out.append(
                    {
                        "thread_id": tid,
                        "role": meta.get("role"),
                        "model": meta.get("model"),
                        "sandbox": meta.get("sandbox"),
                        "cwd": meta.get("cwd"),
                        "total_blended_tokens": meta.get("total_blended_tokens", 0),
                        "last_context_tokens": meta.get("last_context_tokens", 0),
                        "idle_minutes": idle_min,
                        "compacting": bool(meta.get("compacting", False)),
                        "compact_count": int(meta.get("compact_count", 0)),
                        "last_compacted_at": (
                            datetime.datetime.fromtimestamp(
                                meta["last_compacted_at"], tz=datetime.timezone.utc
                            ).isoformat()
                            if meta.get("last_compacted_at")
                            else None
                        ),
                        "auto_compact_last_result": meta.get("auto_compact_last_result"),
                        "last_turn_status": t.status if t else None,
                        "effective_status": t.effective_status() if t else None,
                        "has_pending_request": bool(t and t.pending_request is not None),
                        "last_turn_id": t.turn_id if t else None,
                        "watch_key": t.watch_key if t else None,
                        "events_dir": str(t.events_dir) if (t and t.events_dir) else None,
                        "event_seq": t.event_seq if t else 0,
                        "tool_calls": t.tool_calls if t else 0,
                        "model_steps": t.model_steps if t else 0,
                    }
                )
            compact_hist = list(self._auto_compact_history)
        status_out: Dict[str, Any] = {
            "status": "ok",
            "live_quota": quota,
            "summary_24h": summary,
            "defaults": {
                "config_path": self.config.get("config_path"),
                "role_presets": self.role_presets,
                "resolved_role_models": resolved_role_models,
                "max_weekly_quota_pct": self.default_max_weekly_quota_pct,
                "max_weekly_delta_24h_pct": self.default_max_weekly_delta_24h_pct,
                "max_tool_calls_by_role": self.default_max_tool_calls_by_role,
                "max_model_steps_by_role": self.default_max_model_steps_by_role,
                "max_turn_blended_tokens": self.default_max_turn_blended_tokens,
                "max_xhigh_24h": self.default_max_xhigh_24h,
                "review_auto_xhigh": self.review_auto_xhigh,
                "review_xhigh_uncapped": self.review_auto_xhigh,
                "multi_agent_disabled": self.disable_multi_agent,
                "wait_seconds": DEFAULT_WAIT_SECONDS,
                "max_wait_seconds": MAX_WAIT_SECONDS,
                "adaptive_wait_schedule": list(ADAPTIVE_WAIT_SCHEDULE),
                "events_root": str(self.events_root),
                "bridge_pid": os.getpid(),
                "warm_kv_minutes": DEFAULT_WARM_KV_MINUTES,
                "large_ctx_tokens": DEFAULT_LARGE_CTX_TOKENS,
                "auto_compact": {
                    "enabled": self.auto_compact_enabled,
                    "idle_minutes": self.auto_compact_idle_minutes,
                    "max_idle_minutes": self.auto_compact_max_idle_minutes,
                    "min_context_tokens": self.auto_compact_min_context_tokens,
                    "poll_seconds": self.auto_compact_poll_seconds,
                },
                "auto_archive": {
                    "on_close": self.auto_archive_on_close,
                    "idle_minutes": self.auto_archive_idle_minutes,
                },
                "fleet_monitor": {
                    "enabled": bool(self.fleet_monitor.get("enabled", False)),
                    "type": self.fleet_monitor.get("type"),
                    "url": self.fleet_monitor.get("url") if self.fleet_monitor.get("enabled") else None,
                },
                "service_tier": "default",
            },
            "available_models": visible_models,
            "active_threads": threads_out,
            "reusable_threads": self.ledger.reusable_threads(in_progress_ids=in_prog_ids),
            "auto_compact_history": compact_hist,
        }
        if self.fleet_monitor.get("enabled"):
            status_out["fleet_monitor"] = fetch_fleet_monitor_summary(self.fleet_monitor)
        return status_out

    def tool_start(self, args: Dict[str, Any]) -> Dict[str, Any]:
        role = str(args.get("role") or "code")
        if role not in self.role_presets:
            return {"status": "error", "error": f"Invalid role '{role}'. Must be one of {list(self.role_presets)}."}
        preset = self.role_presets[role]

        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return {"status": "error", "error": "prompt is required and cannot be empty."}

        cwd = str(args.get("cwd") or os.getcwd())
        if not os.path.isdir(cwd):
            return {"status": "error", "error": f"cwd does not exist: {cwd}"}
        cwd = str(Path(cwd).resolve())

        explicit_model = args.get("model")
        model_spec = str(explicit_model if explicit_model is not None else preset["model"]).strip()
        effort = str(args.get("effort") or preset["effort"])
        sandbox = str(args.get("sandbox") or preset["sandbox"])
        service_tier = str(args.get("service_tier") or "default")
        approval_policy = str(args.get("approval_policy") or "never")
        thread_id = args.get("thread_id")
        if thread_id is not None:
            thread_id = str(thread_id).strip() or None

        max_tool_calls = int(args.get("max_tool_calls") or self.default_max_tool_calls_by_role[role])
        max_model_steps = int(args.get("max_model_steps") or self.default_max_model_steps_by_role[role])
        max_turn_blended = int(args.get("max_turn_blended_tokens") or self.default_max_turn_blended_tokens)
        max_weekly_pct = float(args.get("max_weekly_quota_pct") or self.default_max_weekly_quota_pct)
        max_delta_24h = float(args.get("max_weekly_delta_24h_pct") or self.default_max_weekly_delta_24h_pct)
        wait_seconds = float(args.get("wait_seconds") if args.get("wait_seconds") is not None else DEFAULT_WAIT_SECONDS)

        override_quota = bool(args.get("override_quota", False))
        override_24h_quota = bool(args.get("override_24h_quota", False))
        allow_credit_spend = bool(args.get("allow_credit_spend", False))
        allow_elevated_tier = bool(args.get("allow_elevated_tier", False))
        allow_xhigh = bool(args.get("allow_xhigh", False))

        # Guard against concurrent turn or active auto-compact on the same thread
        if thread_id:
            with self._lock:
                existing = self._active_turns.get(thread_id)
                if existing and existing.status == "in_progress":
                    return {
                        "status": "busy",
                        "error": f"Thread {thread_id} already has an in-progress turn ({existing.turn_id}). Use codex_wait, codex_steer, or codex_interrupt.",
                        "turn": existing.snapshot(),
                    }
                meta_existing = self._threads.get(thread_id)
                if meta_existing and meta_existing.get("compacting"):
                    deadline = time.time() + 15.0
                    while meta_existing.get("compacting") and time.time() < deadline:
                        self._cond.wait(timeout=max(0.05, deadline - time.time()))
                    if meta_existing.get("compacting"):
                        return {
                            "status": "busy",
                            "error": f"Thread {thread_id} is currently running warm compaction; retry shortly.",
                        }

        blocked, quota, summary = self.check_preflight_guards(
            role=role,
            effort=effort,
            service_tier=service_tier,
            allow_elevated_tier=allow_elevated_tier,
            allow_xhigh=allow_xhigh,
            max_weekly_quota_pct=max_weekly_pct,
            max_weekly_delta_24h_pct=max_delta_24h,
            max_xhigh_24h=self.default_max_xhigh_24h,
            override_quota=override_quota,
            override_24h_quota=override_24h_quota,
            allow_credit_spend=allow_credit_spend,
        )
        if blocked:
            return {"status": "blocked", "reason": blocked, "summary_24h": summary}

        self.ensure_started()

        if thread_id and explicit_model is None and thread_id in self._threads:
            existing_model = str((self._threads.get(thread_id) or {}).get("model") or "").strip()
            model = "" if existing_model == "default" else existing_model
        else:
            model = self.resolve_model(model_spec, fallback="")

        # Start or resume thread with explicit security/tier parameters
        if not thread_id:
            start_params: Dict[str, Any] = {
                "cwd": cwd,
                "approvalPolicy": approval_policy,
                "sandbox": sandbox,
                "serviceTier": service_tier,
                "ephemeral": False,
                "config": self._build_thread_config_overrides(service_tier),
            }
            if model:
                start_params["model"] = model
            if self.developer_instructions:
                start_params["developerInstructions"] = self.developer_instructions
            t_resp = self._rpc_call("thread/start", start_params, timeout=30.0)
            if "error" in t_resp and t_resp["error"]:
                return {"status": "error", "error": f"thread/start failed: {t_resp['error']}"}
            thread_obj = (t_resp.get("result") or {}).get("thread") or {}
            thread_id = thread_obj.get("id")
            resolved_model = model or str((t_resp.get("result") or {}).get("model") or thread_obj.get("model") or "default")
            if not thread_id:
                return {"status": "error", "error": f"thread/start did not return thread.id: {t_resp}"}
            with self._lock:
                self._threads[thread_id] = {
                    "role": role,
                    "model": resolved_model,
                    "sandbox": sandbox,
                    "cwd": cwd,
                    "created_by_bridge": True,
                    "total_blended_tokens": 0,
                    "last_context_tokens": 0,
                    "last_activity_at": time.time(),
                    "compacting": False,
                    "last_compacted_at": None,
                    "compact_count": 0,
                    "auto_compact_last_result": None,
                }
        else:
            # Ensure thread is loaded/resumed with explicit sandbox & serviceTier
            if thread_id not in self._threads:
                resume_params: Dict[str, Any] = {
                    "threadId": thread_id,
                    "cwd": cwd,
                    "approvalPolicy": approval_policy,
                    "sandbox": sandbox,
                    "serviceTier": service_tier,
                    "config": self._build_thread_config_overrides(service_tier),
                }
                if model:
                    resume_params["model"] = model
                if self.developer_instructions:
                    resume_params["developerInstructions"] = self.developer_instructions
                r_resp = self._rpc_call("thread/resume", resume_params, timeout=30.0)
                if "error" in r_resp and r_resp["error"] and "archived" in str(r_resp["error"]).lower():
                    log_err(f"Thread {thread_id} is archived; auto-unarchiving before resume.")
                    u_resp = self._rpc_call("thread/unarchive", {"threadId": thread_id}, timeout=15.0)
                    if "error" not in u_resp or not u_resp["error"]:
                        r_resp = self._rpc_call("thread/resume", resume_params, timeout=30.0)
                if "error" in r_resp and r_resp["error"]:
                    return {"status": "error", "error": f"thread/resume failed: {r_resp['error']}"}
                resumed_obj = (r_resp.get("result") or {}).get("thread") or {}
                resolved_model = model or str(resumed_obj.get("model") or "default")
                with self._lock:
                    self._threads[thread_id] = {
                        "role": role,
                        "model": resolved_model,
                        "sandbox": sandbox,
                        "cwd": cwd,
                        "created_by_bridge": False,
                        "total_blended_tokens": -1,  # unknown until first tokenUsage event (computed via total - last)
                        "last_context_tokens": 0,
                        "last_activity_at": time.time(),
                        "compacting": False,
                        "last_compacted_at": None,
                        "compact_count": 0,
                        "auto_compact_last_result": None,
                    }

        return self._launch_turn(
            thread_id=thread_id,
            prompt=prompt,
            cwd=cwd,
            role=role,
            model=model,
            effort=effort,
            sandbox=sandbox,
            service_tier=service_tier,
            approval_policy=approval_policy,
            max_tool_calls=max_tool_calls,
            max_model_steps=max_model_steps,
            max_turn_blended=max_turn_blended,
            max_weekly_pct=max_weekly_pct,
            max_delta_24h=max_delta_24h,
            override_quota=override_quota,
            override_24h_quota=override_24h_quota,
            allow_credit_spend=allow_credit_spend,
            quota=quota,
            summary=summary,
            wait_seconds=wait_seconds,
        )

    def _launch_turn(
        self,
        *,
        thread_id: str,
        prompt: str,
        cwd: str,
        role: str,
        model: str,
        effort: str,
        sandbox: str,
        service_tier: str,
        approval_policy: str,
        max_tool_calls: int,
        max_model_steps: int,
        max_turn_blended: int,
        max_weekly_pct: float,
        max_delta_24h: float,
        override_quota: bool,
        override_24h_quota: bool,
        allow_credit_spend: bool,
        quota: Optional[Dict[str, Any]],
        summary: Dict[str, Any],
        wait_seconds: float,
    ) -> Dict[str, Any]:
        with self._lock:
            t_meta = self._threads.get(thread_id)
            if t_meta is not None:
                t_meta["last_activity_at"] = time.time()
                t_meta["past_warm_skip_logged"] = False
            start_blended = int((t_meta or {}).get("total_blended_tokens", 0))
            watch_key = uuid.uuid4().hex
            placeholder = ActiveTurnState(
                thread_id=thread_id,
                turn_id="",
                role=role,
                model=model,
                effort=effort,
                sandbox=sandbox,
                service_tier=service_tier,
                max_tool_calls=max_tool_calls,
                max_model_steps=max_model_steps,
                max_turn_blended_tokens=max_turn_blended,
                max_weekly_quota_pct=max_weekly_pct,
                max_weekly_delta_24h_pct=max_delta_24h,
                override_quota=override_quota,
                override_24h_quota=override_24h_quota,
                allow_credit_spend=allow_credit_spend,
                turn_start_blended=start_blended,
                baseline_24h_pct=summary.get("baseline_24h_weekly_pct"),
                max_credits_in_window=summary.get("max_credits_in_window"),
                expected_resets_at=summary.get("resets_at"),
                watch_key=watch_key,
                events_dir=self.events_root / watch_key,
            )
            placeholder.latest_quota = quota
            self._active_turns[thread_id] = placeholder

        turn_params: Dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt}],
            "cwd": cwd,
            "approvalPolicy": approval_policy,
            "sandboxPolicy": sandbox_mode_to_policy(sandbox, cwd),
            "effort": effort,
            "serviceTier": service_tier,
            "serviceTierForTurn": service_tier,
        }
        if model:
            turn_params["model"] = model
        resp = self._rpc_call("turn/start", turn_params, timeout=30.0)
        if "error" in resp and resp["error"]:
            with self._lock:
                placeholder.finish("failed")
                placeholder.error_info = resp["error"]
                self._publish_event_locked(placeholder, "failed")
            return {"status": "error", "error": f"turn/start failed: {resp['error']}"}

        turn_id = (resp.get("result") or {}).get("turn", {}).get("id") or ""
        with self._lock:
            placeholder.turn_id = turn_id

        return self.wait_for_turn(thread_id, wait_seconds=wait_seconds)

    def tool_fork_review(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Forks an existing warm thread into a strictly read-only review thread."""
        source_thread_id = str(args.get("thread_id") or "").strip()
        if not source_thread_id:
            return {"status": "error", "error": "thread_id (source thread to fork/review) is required."}

        cwd = str(args.get("cwd") or (self._threads.get(source_thread_id) or {}).get("cwd") or os.getcwd())
        cwd = str(Path(cwd).resolve())
        model_spec = str(args.get("model") if args.get("model") is not None else self.role_presets["review"]["model"]).strip()
        effort = str(args.get("effort") or self.role_presets["review"]["effort"])
        service_tier = str(args.get("service_tier") or "default")
        sandbox = "read-only"  # Always strictly read-only for review

        max_tool_calls = int(args.get("max_tool_calls") or self.default_max_tool_calls_by_role["review"])
        max_model_steps = int(args.get("max_model_steps") or self.default_max_model_steps_by_role["review"])
        max_turn_blended = int(args.get("max_turn_blended_tokens") or self.default_max_turn_blended_tokens)
        max_weekly_pct = float(args.get("max_weekly_quota_pct") or self.default_max_weekly_quota_pct)
        max_delta_24h = float(args.get("max_weekly_delta_24h_pct") or self.default_max_weekly_delta_24h_pct)
        wait_seconds = float(args.get("wait_seconds") if args.get("wait_seconds") is not None else DEFAULT_WAIT_SECONDS)

        blocked, quota, summary = self.check_preflight_guards(
            role="review",
            effort=effort,
            service_tier=service_tier,
            allow_elevated_tier=bool(args.get("allow_elevated_tier", False)),
            allow_xhigh=bool(args.get("allow_xhigh", False)),
            max_weekly_quota_pct=max_weekly_pct,
            max_weekly_delta_24h_pct=max_delta_24h,
            max_xhigh_24h=self.default_max_xhigh_24h,
            override_quota=bool(args.get("override_quota", False)),
            override_24h_quota=bool(args.get("override_24h_quota", False)),
            allow_credit_spend=bool(args.get("allow_credit_spend", False)),
        )
        if blocked:
            return {"status": "blocked", "reason": blocked, "summary_24h": summary}

        self.ensure_started()
        model = self.resolve_model(model_spec, fallback="")

        # Always fork into a fresh read-only thread with explicit config so parent coding thread is never polluted
        fork_params: Dict[str, Any] = {
            "threadId": source_thread_id,
            "cwd": cwd,
            "approvalPolicy": "never",
            "sandbox": sandbox,
            "serviceTier": service_tier,
            "ephemeral": False,
            "config": self._build_thread_config_overrides(service_tier),
        }
        if model:
            fork_params["model"] = model
        if self.developer_instructions:
            fork_params["developerInstructions"] = self.developer_instructions
        f_resp = self._rpc_call("thread/fork", fork_params, timeout=30.0)
        if "error" in f_resp and f_resp["error"] and "archived" in str(f_resp["error"]).lower():
            log_err(f"Parent thread {source_thread_id} is archived; auto-unarchiving before fork.")
            u_resp = self._rpc_call("thread/unarchive", {"threadId": source_thread_id}, timeout=15.0)
            if "error" not in u_resp or not u_resp["error"]:
                f_resp = self._rpc_call("thread/fork", fork_params, timeout=30.0)
        if "error" in f_resp and f_resp["error"]:
            return {"status": "error", "error": f"thread/fork failed: {f_resp['error']}"}
        forked_obj = (f_resp.get("result") or {}).get("thread") or {}
        forked_id = forked_obj.get("id")
        resolved_model = model or str((f_resp.get("result") or {}).get("model") or forked_obj.get("model") or "default")
        if not forked_id:
            return {"status": "error", "error": f"thread/fork did not return thread.id: {f_resp}"}

        with self._lock:
            self._threads[forked_id] = {
                "role": "review",
                "model": resolved_model,
                "sandbox": sandbox,
                "cwd": cwd,
                "created_by_bridge": True,
                "total_blended_tokens": -1,  # forked thread may inherit parent total; baseline via total - last
                "last_context_tokens": 0,
                "last_activity_at": time.time(),
                "compacting": False,
                "last_compacted_at": None,
                "compact_count": 0,
                "auto_compact_last_result": None,
            }

        prompt = str(args.get("prompt") or "").strip() or (
            "Perform an independent read-only double-check review of the changes made in this thread. "
            "Report: (1) Verdict: PASS/FAIL, (2) Concrete bugs, edge-case gaps, or spec deviations with file/line refs, "
            "(3) Verification test results. Do not edit files."
        )

        return self._launch_turn(
            thread_id=forked_id,
            prompt=prompt,
            cwd=cwd,
            role="review",
            model=model,
            effort=effort,
            sandbox=sandbox,
            service_tier=service_tier,
            approval_policy="never",
            max_tool_calls=max_tool_calls,
            max_model_steps=max_model_steps,
            max_turn_blended=max_turn_blended,
            max_weekly_pct=max_weekly_pct,
            max_delta_24h=max_delta_24h,
            override_quota=bool(args.get("override_quota", False)),
            override_24h_quota=bool(args.get("override_24h_quota", False)),
            allow_credit_spend=bool(args.get("allow_credit_spend", False)),
            quota=quota,
            summary=summary,
            wait_seconds=wait_seconds,
        )

    def tool_poll(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Non-blocking, 0-token authoritative state read for a tracked Codex thread/turn."""
        thread_id = str(args.get("thread_id") or "").strip()
        if not thread_id:
            return {"status": "error", "error": "thread_id is required."}
        self._update_health()
        expected_turn_id = str(args.get("turn_id") or "").strip()
        detail = str(args.get("detail") or "minimal").strip().lower()
        if detail not in ("minimal", "full"):
            return {"status": "error", "error": "detail must be 'minimal' or 'full'."}
        with self._lock:
            turn = self._active_turns.get(thread_id)
            if turn is None:
                return {"status": "not_found", "thread_id": thread_id}
            if expected_turn_id and turn.turn_id and turn.turn_id != expected_turn_id:
                return {
                    "status": "stale_turn",
                    "thread_id": thread_id,
                    "expected_turn_id": expected_turn_id,
                    "actual_turn_id": turn.turn_id,
                    "actual_status": turn.effective_status(),
                }
            return turn.snapshot() if detail == "full" else turn.minimal_snapshot()

    def tool_wait(self, args: Dict[str, Any]) -> Dict[str, Any]:
        thread_id = str(args.get("thread_id") or "").strip()
        if not thread_id:
            return {"status": "error", "error": "thread_id is required."}
        raw_wait = args.get("wait_seconds")
        with self._lock:
            turn = self._active_turns.get(thread_id)
            if raw_wait is None:
                wait_seconds = turn.next_adaptive_wait_seconds() if turn else DEFAULT_WAIT_TOOL_SECONDS
            else:
                wait_seconds = max(MIN_WAIT_TOOL_SECONDS, float(raw_wait))
            if turn is not None and turn.status == "in_progress":
                turn.wait_poll_count += 1
        snap = self.wait_for_turn(thread_id, wait_seconds=wait_seconds)
        if isinstance(snap, dict) and snap.get("status") == "in_progress":
            snap["waited_window_seconds"] = min(float(wait_seconds), MAX_WAIT_SECONDS)
        return snap

    def tool_steer(self, args: Dict[str, Any]) -> Dict[str, Any]:
        thread_id = str(args.get("thread_id") or "").strip()
        instruction = str(args.get("instruction") or "").strip()
        if not thread_id or not instruction:
            return {"status": "error", "error": "thread_id and instruction are required."}
        with self._lock:
            turn = self._active_turns.get(thread_id)
            if turn is None or turn.status != "in_progress" or not turn.turn_id:
                return {"status": "error", "error": f"No active in-progress turn on thread {thread_id} to steer."}
            expected_turn_id = turn.turn_id
            turn.wait_poll_count = 0

        resp = self._rpc_call(
            "turn/steer",
            {
                "threadId": thread_id,
                "expectedTurnId": expected_turn_id,
                "input": [{"type": "text", "text": instruction}],
            },
            timeout=15.0,
        )
        if "error" in resp and resp["error"]:
            return {"status": "error", "error": f"turn/steer failed: {resp['error']}"}
        wait_seconds = float(args.get("wait_seconds") if args.get("wait_seconds") is not None else 15.0)
        return self.wait_for_turn(thread_id, wait_seconds=wait_seconds)

    def tool_respond(self, args: Dict[str, Any]) -> Dict[str, Any]:
        thread_id = str(args.get("thread_id") or "").strip()
        if not thread_id:
            return {"status": "error", "error": "thread_id is required."}
        with self._lock:
            turn = self._active_turns.get(thread_id)
            if turn is None or turn.pending_request is None:
                return {"status": "error", "error": f"No pending approval/input request on thread {thread_id}."}
            req = turn.pending_request
            if "request_id" in args:
                request_id = args["request_id"]
                if type(request_id) not in (str, int):
                    return {"status": "error", "error": "request_id must be a string or integer."}
                req = turn._pending_requests.get(request_id)
            if req is None or req["state"] not in ("pending", "delivery_unknown"):
                return {"status": "error", "error": "No matching pending request."}
            rpc_id = req["rpc_id"]
            method = req["method"]

            if method == "item/tool/requestUserInput":
                answers = args.get("answers")
                if not isinstance(answers, dict):
                    return {"status": "error", "error": "answers object ({question_id: {answers: [...]}}) is required."}
                reply_payload: Dict[str, Any] = {"answers": answers}
            else:
                decision = str(args.get("decision") or "decline")
                reply_payload = {"decision": decision}

            req["state"] = "sending"
            try:
                self._rpc_reply_server_request(rpc_id, reply_payload)
            except Exception as exc:
                req["state"] = "delivery_unknown"
                self._cond.notify_all()
                return {
                    **turn.snapshot(),
                    "status": "error",
                    "error": f"RPC {rpc_id} delivery_unknown: {exc}. Reconcile before retrying.",
                    "request_id": rpc_id,
                    "delivery_state": "delivery_unknown",
                }
            req["state"] = "sent"
            del turn._pending_requests[rpc_id]

        wait_seconds = float(args.get("wait_seconds") if args.get("wait_seconds") is not None else DEFAULT_WAIT_SECONDS)
        return self.wait_for_turn(thread_id, wait_seconds=wait_seconds)

    def tool_interrupt(self, args: Dict[str, Any]) -> Dict[str, Any]:
        thread_id = str(args.get("thread_id") or "").strip()
        if not thread_id:
            return {"status": "error", "error": "thread_id is required."}
        reason = str(args.get("reason") or "manual_interrupt")
        with self._lock:
            turn = self._active_turns.get(thread_id)
            if turn is None:
                return {"status": "error", "error": f"No tracked turn for thread {thread_id}."}
            if turn.status != "in_progress":
                return turn.snapshot()
            self._trigger_interrupt_locked(turn, reason, source="manual")
        return self.wait_for_turn(thread_id, wait_seconds=INTERRUPT_GRACE_SECONDS + 1.0)

    def tool_close(self, args: Dict[str, Any]) -> Dict[str, Any]:
        thread_id = str(args.get("thread_id") or "").strip()
        if not thread_id:
            return {"status": "error", "error": "thread_id is required."}
        # If an active turn is still running, interrupt it first
        with self._lock:
            meta = self._threads.get(thread_id) or {}
            created_by_bridge = bool(meta.get("created_by_bridge", False))
            turn = self._active_turns.get(thread_id)
            if turn and turn.status == "in_progress":
                self._trigger_interrupt_locked(turn, "closing_thread", source="close")
        if turn and turn.status == "in_progress":
            self.wait_for_turn(thread_id, wait_seconds=INTERRUPT_GRACE_SECONDS)

        archive_arg = args.get("archive")
        should_archive = (
            bool(archive_arg)
            if archive_arg is not None
            else (self.auto_archive_on_close and created_by_bridge)
        )
        archived_ok = False

        if self._initialized:
            try:
                self._rpc_call("thread/unsubscribe", {"threadId": thread_id}, timeout=10.0)
            except Exception as exc:
                log_err(f"thread/unsubscribe warning: {exc}")
            if should_archive:
                try:
                    a_resp = self._rpc_call("thread/archive", {"threadId": thread_id}, timeout=15.0)
                    if "error" in a_resp and a_resp["error"]:
                        log_err(f"thread/archive warning: {a_resp['error']}")
                    else:
                        archived_ok = True
                except Exception as exc:
                    log_err(f"thread/archive warning: {exc}")

        with self._lock:
            self._threads.pop(thread_id, None)
            self._active_turns.pop(thread_id, None)
        return {"status": "closed", "thread_id": thread_id, "archived": archived_ok}


# ---------------------------------------------------------------------------
# MCP Tool Schema Definitions & Stdio JSON-RPC 2.0 Server
# ---------------------------------------------------------------------------

MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "codex_status",
        "description": (
            "0-token status check: queries live Codex server weekly/burst quota, paid credits balance, "
            "rolling 24h weekly quota delta (default cap +30%), active role/guardrail defaults, "
            "active warm threads, and `reusable_threads` (recently active threads from the ledger with "
            "<=50m warm KV reuse vs >60m expired recommendations — check this before spawning a new thread)."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "codex_start",
        "description": (
            "Start a new persistent Codex thread or continue an existing thread_id with hard pre-flight "
            "and mid-turn circuit breakers (default tier, weekly<=80%, 24h delta<=+30%, zero credit drain, "
            "soft wrap-up steer + per-turn checkpoint pause at 300/200 tool calls, 200/120 model steps, "
            "or hard stop at 500K blended tokens). Returns final result or non-blocking progress/pause snapshot."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["role", "prompt", "cwd"],
            "properties": {
                "role": {"type": "string", "enum": ["code", "review", "brainstorm"]},
                "prompt": {"type": "string", "description": "Tight, scoped technical instructions naming exact files, line ranges, key signatures, and verification commands."},
                "cwd": {"type": "string", "description": "Absolute working directory path."},
                "thread_id": {"type": "string", "description": "Existing warm thread_id to reuse (preserves Prompt Cache)."},
                "model": {"type": "string", "description": "Optional model override. Defaults to 'latest' (auto-resolves newest available model via model/list, falling back to ~/.codex/config.toml). Also supports 'latest:<family>' or any explicit model ID."},
                "effort": {"type": "string", "enum": ["low", "medium", "high", "xhigh"]},
                "sandbox": {"type": "string", "enum": ["read-only", "workspace-write"]},
                "approval_policy": {"type": "string", "enum": ["never", "on-request", "untrusted"]},
                "service_tier": {"type": "string", "enum": ["default", "flex", "priority", "ultrafast"]},
                "max_tool_calls": {"type": "integer", "minimum": 1, "description": "Per-turn anti-loop tool-call checkpoint (default: code=300, review/brainstorm=200)."},
                "max_model_steps": {"type": "integer", "minimum": 1, "description": "Per-turn anti-loop LLM step checkpoint (default: code=200, review/brainstorm=120)."},
                "max_turn_blended_tokens": {"type": "integer", "minimum": 1000, "description": "Per-turn anti-runaway blended-token ceiling (default 500000)."},
                "max_weekly_delta_24h_pct": {"type": "number", "description": "24h rolling weekly quota delta cap (default 30.0)."},
                "wait_seconds": {"type": "number", "description": "Initial seconds to wait before returning a progress snapshot (default 90, min 0.5, max 150; pass 3-10 for non-blocking async dispatch with external watcher; wakes instantly on completion)."},
                "allow_xhigh": {"type": "boolean", "description": "Review/brainstorm roles may auto-escalate to xhigh when review_auto_xhigh=true (policy: after 2 unsuccessful high attempts); forbidden for code role or max/ultra unless user explicitly approves."},
                "allow_elevated_tier": {"type": "boolean", "description": "Forbidden unless user explicitly approves priority/ultrafast."},
                "override_24h_quota": {"type": "boolean", "description": "Forbidden unless user explicitly approves exceeding 24h delta cap."},
                "override_quota": {"type": "boolean", "description": "Forbidden unless user explicitly approves exceeding weekly cap."},
                "allow_credit_spend": {"type": "boolean", "description": "Forbidden unless user explicitly approves spending paid credits."},
            },
        },
    },
    {
        "name": "codex_wait",
        "description": "Continue waiting on an active Codex turn and return completion result or updated live progress/pause snapshot. Uses a dynamic adaptive window (120s -> 150s, safely under Antigravity's 180s MCP timeout) when wait_seconds is omitted, waking instantaneously on completion/input/guard.",
        "inputSchema": {
            "type": "object",
            "required": ["thread_id"],
            "properties": {
                "thread_id": {"type": "string"},
                "wait_seconds": {"type": "number", "description": "Omit to use dynamic adaptive window (120->150s). Explicit values clamped to [60, 150]."},
            },
        },
    },
    {
        "name": "codex_poll",
        "description": "Non-blocking 0-token authoritative state check for a tracked Codex thread/turn (never waits or runs network RPCs). Use after an external turn watcher wakes you, or to check status cleanly without blocking.",
        "inputSchema": {
            "type": "object",
            "required": ["thread_id"],
            "properties": {
                "thread_id": {"type": "string"},
                "turn_id": {"type": "string", "description": "Optional expected turn_id to detect stale turns on reused threads."},
                "detail": {"type": "string", "enum": ["minimal", "full"], "description": "minimal (default) for compact status/counters, full for complete snapshot including agent_message, diff_preview, and full_output_path."},
            },
        },
    },
    {
        "name": "codex_steer",
        "description": "Inject mid-turn steering instructions into a currently running Codex turn without restarting it.",
        "inputSchema": {
            "type": "object",
            "required": ["thread_id", "instruction"],
            "properties": {
                "thread_id": {"type": "string"},
                "instruction": {"type": "string"},
                "wait_seconds": {"type": "number"},
            },
        },
    },
    {
        "name": "codex_respond",
        "description": "Respond to a pending approval or requestUserInput prompt surfaced by Codex (status=needs_user_response).",
        "inputSchema": {
            "type": "object",
            "required": ["thread_id"],
            "properties": {
                "thread_id": {"type": "string"},
                "request_id": {"type": ["string", "integer"], "description": "Defaults to the oldest active request."},
                "decision": {"type": "string", "enum": ["accept", "acceptForSession", "decline", "cancel"]},
                "answers": {"type": "object", "description": "For requestUserInput: {question_id: {answers: [str]}}."},
                "wait_seconds": {"type": "number"},
            },
        },
    },
    {
        "name": "codex_fork_review",
        "description": "Fork an existing warm thread into an explicitly read-only review thread without polluting the parent coding thread.",
        "inputSchema": {
            "type": "object",
            "required": ["thread_id"],
            "properties": {
                "thread_id": {"type": "string", "description": "Parent thread_id to fork."},
                "cwd": {"type": "string"},
                "prompt": {"type": "string"},
                "model": {"type": "string"},
                "effort": {"type": "string", "enum": ["low", "medium", "high", "xhigh"]},
                "max_tool_calls": {"type": "integer"},
                "max_model_steps": {"type": "integer"},
                "max_turn_blended_tokens": {"type": "integer"},
                "wait_seconds": {"type": "number"},
                "allow_xhigh": {"type": "boolean"},
                "override_24h_quota": {"type": "boolean"},
                "override_quota": {"type": "boolean"},
                "allow_credit_spend": {"type": "boolean"},
            },
        },
    },
    {
        "name": "codex_interrupt",
        "description": "Idempotently interrupt an active Codex turn while preserving the warm thread and its Prompt Cache.",
        "inputSchema": {
            "type": "object",
            "required": ["thread_id"],
            "properties": {
                "thread_id": {"type": "string"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "codex_close",
        "description": (
            "Unsubscribe and release a warm Codex thread after a task finishes to free app-server memory. "
            "By default leaves threads unarchived until the 24h next-day auto-archive sweep; pass archive=true "
            "to archive immediately (recoverable transparently via thread/unarchive on resume/fork)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["thread_id"],
            "properties": {
                "thread_id": {"type": "string"},
                "archive": {
                    "type": "boolean",
                    "description": "Optional explicit override: archive immediately (true) or leave unarchived until 24h sweep (false).",
                },
            },
        },
    },
]


class MCPStdioServer:
    def __init__(self, bridge: CodexBridge) -> None:
        self.bridge = bridge
        self._out_lock = threading.Lock()

    def _write_json(self, obj: Dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        with self._out_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def _dispatch_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name == "codex_status":
            return self.bridge.tool_status()
        if name == "codex_start":
            return self.bridge.tool_start(args)
        if name == "codex_wait":
            return self.bridge.tool_wait(args)
        if name == "codex_poll":
            return self.bridge.tool_poll(args)
        if name == "codex_steer":
            return self.bridge.tool_steer(args)
        if name == "codex_respond":
            return self.bridge.tool_respond(args)
        if name == "codex_fork_review":
            return self.bridge.tool_fork_review(args)
        if name == "codex_interrupt":
            return self.bridge.tool_interrupt(args)
        if name == "codex_close":
            return self.bridge.tool_close(args)
        raise KeyError(f"Unknown tool: {name}")

    def handle_request(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        # Notifications (no id) require no response
        if req_id is None:
            return None

        try:
            if method == "initialize":
                client_proto = params.get("protocolVersion") or MCP_PROTOCOL_VERSION
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": client_proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    },
                }

            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}

            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

            if method == "tools/call":
                tool_name = str(params.get("name") or "")
                tool_args = params.get("arguments") or {}
                if not isinstance(tool_args, dict):
                    tool_args = {}
                result_obj = self._dispatch_tool(tool_name, tool_args)
                is_err = result_obj.get("status") in ("error", "blocked")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps(result_obj, ensure_ascii=False, indent=2)}
                        ],
                        "isError": is_err,
                    },
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:
            log_err(f"Error handling MCP method={method}: {exc}\n{traceback.format_exc()}")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": str(exc)},
            }

    def _handle_and_reply(self, msg: Dict[str, Any]) -> None:
        resp = self.handle_request(msg)
        if resp is not None:
            self._write_json(resp)

    def serve_forever(self) -> None:
        # Ensure UTF-8 streams on Windows
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="mcp-tool")
        try:
            for line in sys.stdin:
                s = line.strip()
                if not s:
                    continue
                try:
                    msg = json.loads(s)
                except Exception as exc:
                    log_err(f"Invalid JSON from MCP client: {exc}")
                    continue
                # Dispatch tools/call concurrently so a blocking codex_wait never causes head-of-line
                # blocking for codex_poll, codex_status, codex_steer, codex_interrupt, or codex_start.
                if msg.get("id") is not None and msg.get("method") == "tools/call":
                    pool.submit(self._handle_and_reply, msg)
                else:
                    self._handle_and_reply(msg)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            self.bridge.shutdown()


def main() -> None:
    ledger_path = resolve_default_ledger_path()
    bridge = CodexBridge(ledger_path=ledger_path)
    server = MCPStdioServer(bridge)
    server.serve_forever()


if __name__ == "__main__":
    main()
