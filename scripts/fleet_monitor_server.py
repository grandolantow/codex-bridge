#!/usr/bin/env python3
"""Zero-dependency local HTTP cache monitor compatible with `npu-top` (`/api/agent/servers`).

Polls configured Ascend NPU (`npu-smi`) or NVIDIA GPU (`nvidia-smi`) SSH hosts in the background
and serves a compact JSON availability summary on `http://127.0.0.1:8788/api/agent/servers`
so Gemini / Antigravity and Codex can check cluster availability with 0 LLM tokens.

Usage:
    python scripts/fleet_monitor_server.py --hosts fleet_hosts.json --bind 127.0.0.1 --port 8788
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 8788
DEFAULT_POLL_INTERVAL = 30.0
DEFAULT_SSH_TIMEOUT = 8.0
DEFAULT_BUSY_MEM_MB = 2048

# Matches Ascend `npu-smi info` memory usage tokens like `1234 / 65536` (HBM-Usage MB)
_NPU_HBM_RE = re.compile(r"(\d+)\s*/\s*(\d+)\s*$")


def parse_nvidia_smi_csv(stdout: str, busy_mem_mb: int = DEFAULT_BUSY_MEM_MB) -> Tuple[int, int]:
    """Parses `nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits` -> (total, busy)."""
    total = 0
    busy = 0
    for line in stdout.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            used_mb = int(float(s.split(",")[0].strip()))
        except ValueError:
            continue
        total += 1
        if used_mb >= busy_mem_mb:
            busy += 1
    return total, busy


def parse_npu_smi_info(stdout: str, busy_mem_mb: int = DEFAULT_BUSY_MEM_MB) -> Tuple[int, int]:
    """Parses `npu-smi info` table -> (total_npus, busy_npus).

    Counts unique NPU rows via HBM-Usage (`used / total` MB) or Memory-Usage pairs.
    """
    total = 0
    busy = 0
    in_process_section = False
    for line in stdout.splitlines():
        low = line.lower()
        if "process id" in low or "process name" in low:
            in_process_section = True
            continue
        if in_process_section:
            continue
        if "|" not in line:
            continue
        cells = [c.strip() for c in line.split("|") if c.strip()]
        if not cells:
            continue
        # Look for memory ratio pairs like `0 / 65536` or `32000 / 65536` in the row
        mem_pairs = re.findall(r"(\d+)\s*/\s*(\d+)", line)
        if mem_pairs:
            # Prefer the largest total memory pair (HBM-Usage on Ascend 910B/910C is typically 32768 or 65536 MB)
            used_val, _tot_val = max(
                ((int(u), int(t)) for u, t in mem_pairs if int(t) >= 1024),
                key=lambda x: x[1],
                default=(-1, -1),
            )
            if used_val >= 0:
                total += 1
                if used_val >= busy_mem_mb:
                    busy += 1
    return total, busy


def load_hosts_inventory(hosts_file: Optional[Path]) -> Tuple[List[Dict[str, Any]], float, float, int]:
    """Loads either `fleet_hosts.json` format or MindIE coordinator `machines.json` format."""
    if hosts_file is None or not hosts_file.is_file():
        return [], DEFAULT_POLL_INTERVAL, DEFAULT_SSH_TIMEOUT, DEFAULT_BUSY_MEM_MB
    raw = json.loads(hosts_file.read_text(encoding="utf-8", errors="replace"))
    poll_s = float(raw.get("poll_interval_seconds", DEFAULT_POLL_INTERVAL)) if isinstance(raw, dict) else DEFAULT_POLL_INTERVAL
    timeout_s = float(raw.get("ssh_timeout_seconds", DEFAULT_SSH_TIMEOUT)) if isinstance(raw, dict) else DEFAULT_SSH_TIMEOUT
    busy_mb = int(raw.get("busy_memory_threshold_mb", DEFAULT_BUSY_MEM_MB)) if isinstance(raw, dict) else DEFAULT_BUSY_MEM_MB

    entries: List[Dict[str, Any]] = []
    if isinstance(raw, dict):
        if isinstance(raw.get("hosts"), list):
            entries = [x for x in raw["hosts"] if isinstance(x, dict)]
        elif isinstance(raw.get("machines"), dict):
            for alias, info in raw["machines"].items():
                if isinstance(info, dict):
                    item = dict(info)
                    item.setdefault("name", alias)
                    entries.append(item)
        elif isinstance(raw.get("machines"), list):
            entries = [x for x in raw["machines"] if isinstance(x, dict)]
    elif isinstance(raw, list):
        entries = [x for x in raw if isinstance(x, dict)]

    normalized: List[Dict[str, Any]] = []
    for e in entries:
        host = str(e.get("host") or e.get("ip") or e.get("hostname") or "").strip()
        if not host:
            continue
        name = str(e.get("name") or e.get("alias") or host).strip()
        user = str(e.get("user") or e.get("username") or "root").strip()
        port = int(e.get("port") or 22)
        accel = str(e.get("accelerator") or e.get("device") or "npu").strip().lower()
        identity = str(e.get("identity_file") or e.get("ssh_key") or "").strip()
        normalized.append(
            {
                "name": name,
                "host": host,
                "user": user,
                "port": port,
                "accelerator": accel,
                "identity_file": identity,
            }
        )
    return normalized, poll_s, timeout_s, busy_mb


def probe_single_host(entry: Dict[str, Any], ssh_timeout: float, busy_mem_mb: int) -> Dict[str, Any]:
    name = entry["name"]
    host = entry["host"]
    user = entry["user"]
    port = int(entry["port"])
    accel = entry["accelerator"]
    identity = entry.get("identity_file") or ""

    if accel == "gpu":
        remote_cmd = "nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits"
    else:
        remote_cmd = "npu-smi info"

    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        f"ConnectTimeout={max(2, int(ssh_timeout))}",
        "-p",
        str(port),
    ]
    if identity:
        cmd += ["-i", identity]
    cmd += [f"{user}@{host}", remote_cmd]

    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=ssh_timeout + 3.0,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or f"exit {res.returncode}").strip().splitlines()[0][:200]
            return {
                "name": name,
                "host": host,
                "status": "error",
                "accelerator": accel,
                "error": err,
            }
        if accel == "gpu":
            total, busy = parse_nvidia_smi_csv(res.stdout, busy_mem_mb=busy_mem_mb)
            return {
                "name": name,
                "host": host,
                "status": "online",
                "accelerator": "gpu",
                "gpu_count": total,
                "busy_gpu_count": busy,
                "npu_count": total,
                "busy_npu_count": busy,
            }
        total, busy = parse_npu_smi_info(res.stdout, busy_mem_mb=busy_mem_mb)
        return {
            "name": name,
            "host": host,
            "status": "online",
            "accelerator": "npu",
            "npu_count": total,
            "busy_npu_count": busy,
        }
    except Exception as exc:
        return {
            "name": name,
            "host": host,
            "status": "offline",
            "accelerator": accel,
            "error": str(exc)[:200],
        }


class FleetCache:
    def __init__(
        self,
        hosts: List[Dict[str, Any]],
        *,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        ssh_timeout: float = DEFAULT_SSH_TIMEOUT,
        busy_mem_mb: int = DEFAULT_BUSY_MEM_MB,
    ) -> None:
        self.hosts = hosts
        self.poll_interval = max(5.0, float(poll_interval))
        self.ssh_timeout = max(2.0, float(ssh_timeout))
        self.busy_mem_mb = max(1, int(busy_mem_mb))
        self._lock = threading.Lock()
        self._servers: List[Dict[str, Any]] = []
        self._updated_at: Optional[float] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def refresh_once(self) -> List[Dict[str, Any]]:
        if not self.hosts:
            results: List[Dict[str, Any]] = []
        else:
            max_workers = min(16, max(1, len(self.hosts)))
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
                results = list(
                    ex.map(lambda h: probe_single_host(h, self.ssh_timeout, self.busy_mem_mb), self.hosts)
                )
        with self._lock:
            self._servers = results
            self._updated_at = time.time()
        return results

    def start_background_polling(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()

        def _loop() -> None:
            while not self._stop.is_set():
                try:
                    self.refresh_once()
                except Exception:
                    pass
                self._stop.wait(self.poll_interval)

        t = threading.Thread(target=_loop, daemon=True, name="fleet-monitor-poller")
        self._thread = t
        t.start()

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            servers = list(self._servers)
            upd = self._updated_at
        age = round(max(0.0, time.time() - upd), 1) if upd is not None else None
        upd_iso = (
            datetime.datetime.fromtimestamp(upd, tz=datetime.timezone.utc).isoformat()
            if upd is not None
            else None
        )
        return {
            "observation": {
                "age_seconds": age,
                "updated_at_utc": upd_iso,
                "host_count": len(self.hosts),
            },
            "servers": servers,
        }


def build_http_server(bind: str, port: int, cache: FleetCache) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, obj: Dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                self._send_json(200, {"status": "ok"})
            elif path == "/api/agent/servers":
                self._send_json(200, cache.snapshot())
            else:
                self._send_json(404, {"error": f"Unknown endpoint: {path}"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/api/agent/refresh":
                cache.refresh_once()
                self._send_json(200, cache.snapshot())
            else:
                self._send_json(404, {"error": f"Unknown endpoint: {path}"})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Silence per-request stdout noise
            return

    return ThreadingHTTPServer((bind, port), Handler)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Local npu-top-compatible HTTP cache server for NPU/GPU SSH hosts (0 LLM tokens)."
    )
    parser.add_argument("--hosts", default=None, help="Path to fleet_hosts.json (or machines.json).")
    parser.add_argument("--bind", default=DEFAULT_BIND, help=f"Bind address (default {DEFAULT_BIND}).")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Listen port (default {DEFAULT_PORT}).")
    parser.add_argument("--poll-seconds", type=float, default=None, help="Override poll interval in seconds.")
    args = parser.parse_args(argv)

    hosts_path: Optional[Path] = None
    if args.hosts:
        hosts_path = Path(args.hosts).expanduser()
    elif os.environ.get("CODEX_BRIDGE_FLEET_HOSTS"):
        hosts_path = Path(os.environ["CODEX_BRIDGE_FLEET_HOSTS"]).expanduser()
    else:
        default_local = Path(__file__).resolve().parent.parent / "fleet_hosts.json"
        if default_local.is_file():
            hosts_path = default_local

    hosts, poll_s, timeout_s, busy_mb = load_hosts_inventory(hosts_path)
    if args.poll_seconds is not None:
        poll_s = float(args.poll_seconds)

    cache = FleetCache(hosts, poll_interval=poll_s, ssh_timeout=timeout_s, busy_mem_mb=busy_mb)
    cache.start_background_polling()
    server = build_http_server(args.bind, args.port, cache)
    sys.stderr.write(
        f"[fleet-monitor] Listening on http://{args.bind}:{args.port} "
        f"(hosts={len(hosts)}, poll={poll_s}s, endpoint=/api/agent/servers)\n"
    )
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        cache.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
