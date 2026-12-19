#!/usr/bin/env python3
"""Interactive setup & installer wizard for codex-bridge.

Supports:
1. Antigravity Global Plugin  (~/.gemini/config/plugins/codex-bridge)
2. Antigravity Workspace Plugin (<project>/.agents/plugins/codex-bridge)
3. Gemini CLI MCP Server      (~/.gemini/settings.json)
4. Configure current repo in place (generate codex_bridge.config.json & mcp_config.json)

Shows recommended defaults first and allows customizing every model/effort/budget guardrail.
Zero third-party dependencies (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent

# Files/directories copied when installing into a target plugin folder
PLUGIN_COPY_ITEMS = [
    "plugin.json",
    "gemini-extension.json",
    "hooks.json",
    "config.example.json",
    "fleet_hosts.example.json",
    "LICENSE",
    "README.md",
    "README.zh-CN.md",
    "assets",
    "rules",
    "skills",
    "server",
    "scripts",
]

RECOMMENDED_CONFIG: Dict[str, Any] = {
    "roles": {
        "code": {"model": "latest", "effort": "medium", "sandbox": "workspace-write"},
        "review": {"model": "latest", "effort": "high", "sandbox": "read-only"},
        "brainstorm": {"model": "latest", "effort": "high", "sandbox": "read-only"},
    },
    "limits": {
        "max_weekly_quota_pct": 80.0,
        "max_weekly_delta_24h_pct": 30.0,
        "max_turn_blended_tokens": 500000,
        "max_tool_calls_by_role": {"code": 300, "review": 200, "brainstorm": 200},
        "max_model_steps_by_role": {"code": 200, "review": 120, "brainstorm": 120},
        "max_xhigh_24h": 3,
        "review_auto_xhigh": True,
    },
    "auto_compact": {
        "enabled": True,
        "idle_minutes": 40.0,
        "max_idle_minutes": 52.0,
        "min_context_tokens": 200000,
        "poll_seconds": 60.0,
    },
    "auto_archive": {
        "on_close": False,
        "idle_minutes": 1440.0,
    },
    "fleet_monitor": {
        "enabled": False,
        "type": "npu-top",
        "url": "http://127.0.0.1:8788",
    },
    "disable_multi_agent": True,
}


def _detect_codex() -> Tuple[Optional[List[str]], Optional[str]]:
    """Auto-detects Codex CLI command (resolving Windows npm shims) and version string."""
    codex_path = shutil.which("codex")
    if not codex_path:
        return None, None
    p = Path(codex_path)
    cmd: List[str] = [str(p)]
    codex_js = p.parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    if p.suffix.lower() in (".ps1", ".cmd", ".bat") and codex_js.is_file():
        bundled_node = p.parent / "node.exe"
        node_exe = str(bundled_node) if bundled_node.is_file() else shutil.which("node")
        if node_exe:
            cmd = [node_exe, str(codex_js)]
    version: Optional[str] = None
    try:
        proc = subprocess.run(
            cmd + ["--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode == 0 and out:
            version = out.splitlines()[0]
    except Exception:
        pass
    return cmd, version


def _prompt(label: str, default: str) -> str:
    suffix = f" [{default}]" if default != "" else " [inherit ~/.codex/config.toml]"
    try:
        raw = input(f"  {label}{suffix}: ").strip()
    except EOFError:
        return default
    return raw if raw != "" else default


def _prompt_bool(label: str, default: bool) -> bool:
    hint = "Y/n" if default else "y/N"
    try:
        raw = input(f"  {label} [{hint}]: ").strip().lower()
    except EOFError:
        return default
    if not raw:
        return default
    return raw in ("y", "yes", "1", "true", "on")


def _prompt_float(label: str, default: float) -> float:
    while True:
        raw = _prompt(label, str(default))
        try:
            return float(raw)
        except ValueError:
            print("    Invalid number, please try again.")


def _prompt_int(label: str, default: int) -> int:
    while True:
        raw = _prompt(label, str(default))
        try:
            return int(raw)
        except ValueError:
            print("    Invalid integer, please try again.")


def _print_summary(cfg: Dict[str, Any], python_cmd: str, codex_home: str, codex_cmd: Optional[List[str]]) -> None:
    roles = cfg["roles"]
    limits = cfg["limits"]
    ac = cfg["auto_compact"]

    def _fmt_model(m: str) -> str:
        if not m or m.lower() == "latest":
            return "latest (auto-resolve via model/list, fallback ~/.codex/config.toml)"
        return m

    print("\n================ Recommended / Selected Configuration ================")
    print(f"  Python executable      : {python_cmd}")
    print(f"  Codex CLI command      : {json.dumps(codex_cmd) if codex_cmd else '<auto-detect from PATH>'}")
    print(f"  CODEX_HOME             : {codex_home or '<default ~/.codex>'}")
    print("  --- Roles ---")
    print(f"  code       model/effort: {_fmt_model(roles['code']['model'])} / {roles['code']['effort']} (sandbox={roles['code']['sandbox']})")
    print(f"  review     model/effort: {_fmt_model(roles['review']['model'])} / {roles['review']['effort']} (sandbox={roles['review']['sandbox']})")
    print(f"  brainstorm model/effort: {_fmt_model(roles['brainstorm']['model'])} / {roles['brainstorm']['effort']} (sandbox={roles['brainstorm']['sandbox']})")
    print("  --- Budget & Safety Guardrails ---")
    print(f"  Weekly quota hard cap  : {limits['max_weekly_quota_pct']}%")
    print(f"  Rolling 24h delta cap  : +{limits['max_weekly_delta_24h_pct']}%")
    print(f"  Per-turn blended cap   : {limits['max_turn_blended_tokens']:,} tokens")
    print(
        f"  Step/tool checkpoints  : code={limits['max_model_steps_by_role']['code']} steps / "
        f"{limits['max_tool_calls_by_role']['code']} tools; "
        f"review={limits['max_model_steps_by_role']['review']} steps / "
        f"{limits['max_tool_calls_by_role']['review']} tools"
    )
    print(f"  Review auto-xhigh      : {limits['review_auto_xhigh']} (code xhigh 24h cap={limits['max_xhigh_24h']})")
    print(f"  Disable nested agents  : {cfg['disable_multi_agent']}")
    print(
        f"  Warm auto-compact      : enabled={ac['enabled']} "
        f"(idle {ac['idle_minutes']}-{ac['max_idle_minutes']}m, ctx >= {ac['min_context_tokens']:,})"
    )
    fm = cfg.get("fleet_monitor") or {}
    fm_desc = f"enabled (type={fm.get('type')}, url={fm.get('url')})" if fm.get("enabled") else "disabled (opt-in)"
    print(f"  Fleet monitor (0-tok)  : {fm_desc}")
    print("======================================================================\n")


def _interactive_configure(
    base_cfg: Dict[str, Any],
    python_cmd: str,
    codex_home: str,
    codex_cmd: Optional[List[str]],
) -> Tuple[Dict[str, Any], str, str, Optional[List[str]]]:
    cfg = json.loads(json.dumps(base_cfg))
    _print_summary(cfg, python_cmd, codex_home, codex_cmd)

    if _prompt_bool("Use the recommended configuration above?", default=True):
        return cfg, python_cmd, codex_home, codex_cmd

    print("\n--- Step 1: Runtime & Paths ---")
    python_cmd = _prompt("Python executable for MCP server", python_cmd)
    codex_home = _prompt("Custom CODEX_HOME (leave empty for default ~/.codex)", codex_home)
    if codex_cmd:
        if not _prompt_bool(f"Use detected Codex command {json.dumps(codex_cmd)}?", default=True):
            raw_cmd = _prompt("Codex CLI command (JSON array or single path, empty=auto-detect)", "")
            if not raw_cmd:
                codex_cmd = None
            elif raw_cmd.startswith("["):
                codex_cmd = [str(x) for x in json.loads(raw_cmd)]
            else:
                codex_cmd = [raw_cmd]

    print("\n--- Step 2: Role Model & Reasoning Effort Presets ---")
    print("  Tip: 'latest' auto-resolves the newest available model via `model/list` (supports 'latest:<family>' or explicit model ID).")
    for role in ("code", "review", "brainstorm"):
        r = cfg["roles"][role]
        r["model"] = _prompt(f"{role} model", r["model"])
        effort = _prompt(f"{role} effort (low/medium/high/xhigh)", r["effort"]).lower()
        if effort in ("low", "medium", "high", "xhigh"):
            r["effort"] = effort

    print("\n--- Step 3: Quota & Anti-Runaway Guardrails ---")
    lim = cfg["limits"]
    lim["max_weekly_quota_pct"] = _prompt_float("Weekly quota hard stop (%)", float(lim["max_weekly_quota_pct"]))
    lim["max_weekly_delta_24h_pct"] = _prompt_float(
        "Rolling 24h weekly quota delta cap (%)", float(lim["max_weekly_delta_24h_pct"])
    )
    lim["max_turn_blended_tokens"] = _prompt_int(
        "Per-turn blended token hard ceiling", int(lim["max_turn_blended_tokens"])
    )
    lim["max_model_steps_by_role"]["code"] = _prompt_int(
        "Code role step checkpoint", int(lim["max_model_steps_by_role"]["code"])
    )
    lim["max_tool_calls_by_role"]["code"] = _prompt_int(
        "Code role tool-call checkpoint", int(lim["max_tool_calls_by_role"]["code"])
    )
    lim["max_model_steps_by_role"]["review"] = _prompt_int(
        "Review/brainstorm step checkpoint", int(lim["max_model_steps_by_role"]["review"])
    )
    lim["max_tool_calls_by_role"]["review"] = _prompt_int(
        "Review/brainstorm tool-call checkpoint", int(lim["max_tool_calls_by_role"]["review"])
    )
    lim["max_model_steps_by_role"]["brainstorm"] = lim["max_model_steps_by_role"]["review"]
    lim["max_tool_calls_by_role"]["brainstorm"] = lim["max_tool_calls_by_role"]["review"]
    lim["review_auto_xhigh"] = _prompt_bool(
        "Allow review/brainstorm roles to auto-escalate to xhigh on hard bugs?",
        bool(lim["review_auto_xhigh"]),
    )
    cfg["disable_multi_agent"] = _prompt_bool(
        "Disable Codex internal nested subagents (recommended to avoid hidden token spikes)?",
        bool(cfg["disable_multi_agent"]),
    )

    print("\n--- Step 4: Pre-Expiration Warm Auto-Compact Watchdog ---")
    ac = cfg["auto_compact"]
    ac["enabled"] = _prompt_bool("Enable warm auto-compact watchdog (0 LLM orchestration cost)?", bool(ac["enabled"]))
    if ac["enabled"]:
        ac["idle_minutes"] = _prompt_float("Trigger after idle minutes", float(ac["idle_minutes"]))
        ac["max_idle_minutes"] = _prompt_float(
            "Skip auto-compact if idle exceeds minutes (avoid cold compact)", float(ac["max_idle_minutes"])
        )
        ac["min_context_tokens"] = _prompt_int(
            "Minimum context tokens to auto-compact", int(ac["min_context_tokens"])
        )

    print("\n--- Step 5: Optional Local Fleet Monitor (e.g. npu-top / GPU cache) ---")
    fm = cfg.setdefault("fleet_monitor", {"enabled": False, "type": "npu-top", "url": "http://127.0.0.1:8788"})
    fm["enabled"] = _prompt_bool(
        "Enable local cached fleet monitor (0-token cluster availability in codex_status)?",
        bool(fm.get("enabled", False)),
    )
    if fm["enabled"]:
        fm_type = _prompt("Monitor type (npu-top / json)", str(fm.get("type") or "npu-top")).lower()
        if fm_type in ("npu-top", "json"):
            fm["type"] = fm_type
        fm["url"] = _prompt("Local monitor base URL", str(fm.get("url") or "http://127.0.0.1:8788"))

    _print_summary(cfg, python_cmd, codex_home, codex_cmd)
    return cfg, python_cmd, codex_home, codex_cmd


def _copy_plugin_tree(src: Path, dst: Path) -> None:
    if src.resolve() == dst.resolve():
        return
    dst.mkdir(parents=True, exist_ok=True)
    for name in PLUGIN_COPY_ITEMS:
        s = src / name
        d = dst / name
        if not s.exists():
            continue
        if s.is_dir():
            if d.exists():
                shutil.rmtree(d)
            shutil.copytree(
                s,
                d,
                ignore=shutil.ignore_patterns(
                    "__pycache__", "*.pyc", ".codex_bridge_ledger.jsonl", ".codex_bridge_events"
                ),
            )
        else:
            shutil.copy2(s, d)


def _build_mcp_server_entry(
    python_cmd: str,
    server_script_arg: str,
    codex_home: str,
    codex_cmd: Optional[List[str]],
    config_file: Optional[Path] = None,
) -> Dict[str, Any]:
    env: Dict[str, str] = {
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if codex_home:
        env["CODEX_HOME"] = codex_home
    if codex_cmd:
        env["CODEX_BRIDGE_CMD_JSON"] = json.dumps(codex_cmd)
    if config_file is not None:
        env["CODEX_BRIDGE_CONFIG"] = str(config_file)
    return {
        "command": python_cmd,
        "args": ["-u", server_script_arg],
        "env": env,
    }


def _detect_local_npu_top(python_cmd: str) -> Optional[List[str]]:
    """Checks whether `npu_top` Python package is already importable in the current environment."""
    try:
        res = subprocess.run(
            [python_cmd, "-c", "import npu_top"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            return [python_cmd, "-m", "npu_top", "serve"]
    except Exception:
        pass
    exe = shutil.which("npu-top")
    if exe:
        return [exe, "serve"]
    return None


def _write_fleet_monitor_launcher(
    target_dir: Path,
    python_cmd: str,
    fleet_cfg: Dict[str, Any],
    hosts_file: Optional[Path] = None,
) -> Optional[Path]:
    """Generates a ready-to-run local fleet monitor launcher (prefers installed `npu-top`, falls back to built-in server)."""
    if not fleet_cfg.get("enabled"):
        return None
    url = str(fleet_cfg.get("url") or "http://127.0.0.1:8788").strip()
    bind = "127.0.0.1"
    port = 8788
    try:
        without_scheme = url.split("://", 1)[-1].split("/", 1)[0]
        if ":" in without_scheme:
            b, p = without_scheme.rsplit(":", 1)
            bind = b or bind
            port = int(p)
    except Exception:
        pass

    dest_hosts = target_dir / "fleet_hosts.json"
    if hosts_file is not None and hosts_file.is_file():
        if hosts_file.resolve() != dest_hosts.resolve():
            shutil.copy2(hosts_file, dest_hosts)
    elif not dest_hosts.exists():
        example = target_dir / "fleet_hosts.example.json"
        if example.is_file():
            shutil.copy2(example, dest_hosts)

    npu_top_cmd = _detect_local_npu_top(python_cmd)
    builtin_server = (target_dir / "scripts" / "fleet_monitor_server.py").resolve()

    if sys.platform == "win32":
        launcher = target_dir / "start_fleet_monitor.cmd"
        if npu_top_cmd:
            cmdline = " ".join(f'"{c}"' if " " in c else c for c in npu_top_cmd)
            body = f'@echo off\r\n{cmdline} --bind {bind} --port {port}\r\n'
        else:
            body = (
                "@echo off\r\n"
                f'"{python_cmd}" -u "{builtin_server}" --hosts "{dest_hosts.resolve()}" --bind {bind} --port {port}\r\n'
            )
        launcher.write_text(body, encoding="utf-8")
    else:
        launcher = target_dir / "start_fleet_monitor.sh"
        if npu_top_cmd:
            cmdline = " ".join(f'"{c}"' if " " in c else c for c in npu_top_cmd)
            body = f"#!/usr/bin/env bash\nset -euo pipefail\nexec {cmdline} --bind {bind} --port {port}\n"
        else:
            body = (
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                f'exec "{python_cmd}" -u "{builtin_server}" --hosts "{dest_hosts.resolve()}" --bind {bind} --port {port}\n'
            )
        launcher.write_text(body, encoding="utf-8")
        try:
            launcher.chmod(0o755)
        except Exception:
            pass
    mode_label = "external npu-top" if npu_top_cmd else "built-in fleet_monitor_server.py"
    print(f"  [OK] Generated fleet monitor launcher ({mode_label}): {launcher}")
    return launcher


def _write_plugin_configs(
    plugin_dir: Path,
    cfg: Dict[str, Any],
    python_cmd: str,
    codex_home: str,
    codex_cmd: Optional[List[str]],
    hosts_file: Optional[Path] = None,
) -> None:
    cfg_path = plugin_dir / "codex_bridge.config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Use relative script path inside plugin (Antigravity sets cwd = plugin root)
    mcp_cfg = {
        "mcpServers": {
            "codex-bridge": _build_mcp_server_entry(
                python_cmd=python_cmd,
                server_script_arg="server/codex_bridge_mcp.py",
                codex_home=codex_home,
                codex_cmd=codex_cmd,
            )
        }
    }
    mcp_path = plugin_dir / "mcp_config.json"
    mcp_path.write_text(json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    hooks_cmd = f'"{python_cmd}" -B -X utf8 ./scripts/pre_tool_guard.py' if " " in python_cmd else f"{python_cmd} -B -X utf8 ./scripts/pre_tool_guard.py"
    hooks_cfg = {
        "codex-bridge-swarm-guard": {
            "PreToolUse": [
                {
                    "matcher": "call_mcp_tool|mcp_codex.*|codex_.*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": hooks_cmd,
                            "timeout": 10,
                        }
                    ],
                }
            ]
        }
    }
    hooks_path = plugin_dir / "hooks.json"
    hooks_path.write_text(json.dumps(hooks_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"  [OK] Wrote {cfg_path}")
    print(f"  [OK] Wrote {mcp_path}")
    print(f"  [OK] Wrote {hooks_path}")
    _write_fleet_monitor_launcher(plugin_dir, python_cmd, cfg.get("fleet_monitor") or {}, hosts_file=hosts_file)


def _install_gemini_cli_settings(
    settings_path: Path,
    server_dir: Path,
    cfg: Dict[str, Any],
    python_cmd: str,
    codex_home: str,
    codex_cmd: Optional[List[str]],
    hosts_file: Optional[Path] = None,
) -> None:
    cfg_path = server_dir / "codex_bridge.config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    settings_path.parent.mkdir(parents=True, exist_ok=True)
    data: Dict[str, Any] = {}
    if settings_path.is_file():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
            if not isinstance(data, dict):
                data = {}
        except Exception as exc:
            raise RuntimeError(f"Existing {settings_path} is not valid JSON: {exc}") from exc

    mcp_servers = data.setdefault("mcpServers", {})
    if not isinstance(mcp_servers, dict):
        mcp_servers = {}
        data["mcpServers"] = mcp_servers

    mcp_servers["codex-bridge"] = _build_mcp_server_entry(
        python_cmd=python_cmd,
        server_script_arg=str((server_dir / "server" / "codex_bridge_mcp.py").resolve()),
        codex_home=codex_home,
        codex_cmd=codex_cmd,
        config_file=cfg_path.resolve(),
    )
    settings_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"  [OK] Wrote {cfg_path}")
    print(f"  [OK] Updated Gemini CLI MCP config in {settings_path}")
    _write_fleet_monitor_launcher(server_dir, python_cmd, cfg.get("fleet_monitor") or {}, hosts_file=hosts_file)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Interactive installer & configurator for codex-bridge.")
    parser.add_argument(
        "--target",
        choices=["antigravity-global", "antigravity-workspace", "gemini-cli", "in-place"],
        default=None,
        help="Install target (prompted interactively if omitted).",
    )
    parser.add_argument(
        "--workspace",
        default=None,
        help="Target workspace path when --target=antigravity-workspace.",
    )
    parser.add_argument(
        "--enable-fleet-monitor",
        action="store_true",
        help="Enable local cached fleet_monitor (npu-top compatible) and generate launcher.",
    )
    parser.add_argument(
        "--fleet-type",
        choices=["npu-top", "json"],
        default="npu-top",
        help="Fleet monitor API type (default: npu-top).",
    )
    parser.add_argument(
        "--fleet-url",
        default="http://127.0.0.1:8788",
        help="Local fleet monitor base URL (default: http://127.0.0.1:8788).",
    )
    parser.add_argument(
        "--fleet-hosts-file",
        default=None,
        help="Optional path to fleet_hosts.json (or machines.json) for built-in fleet monitor.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Non-interactive mode: accept recommended defaults without prompting.",
    )
    args = parser.parse_args(argv)

    print("=== codex-bridge Setup & Installer ===")
    if sys.version_info < (3, 10):
        print(f"[ERROR] Python 3.10+ is required (found {sys.version.split()[0]}).", file=sys.stderr)
        return 1

    python_cmd = sys.executable
    codex_cmd, codex_ver = _detect_codex()
    codex_home = os.environ.get("CODEX_HOME", "").strip()

    print(f"  Detected Python : {python_cmd} (v{sys.version.split()[0]})")
    if codex_cmd:
        print(f"  Detected Codex  : {codex_ver or 'found'} ({json.dumps(codex_cmd)})")
    else:
        print("  [WARN] 'codex' CLI not found on PATH. Install with `npm i -g @openai/codex` and run `codex login`.")

    # Select target
    target = args.target
    if not target:
        if args.yes:
            target = "antigravity-global"
        else:
            print("\nSelect install target:")
            print("  1) Antigravity Global Plugin    (~/.gemini/config/plugins/codex-bridge) [Recommended]")
            print("  2) Antigravity Workspace Plugin (<project>/.agents/plugins/codex-bridge)")
            print("  3) Gemini CLI MCP Server        (~/.gemini/settings.json)")
            print("  4) Configure current folder in place")
            choice = _prompt("Target [1-4]", "1")
            mapping = {
                "1": "antigravity-global",
                "2": "antigravity-workspace",
                "3": "gemini-cli",
                "4": "in-place",
            }
            target = mapping.get(choice, "antigravity-global")

    cfg = json.loads(json.dumps(RECOMMENDED_CONFIG))
    if args.enable_fleet_monitor:
        cfg["fleet_monitor"] = {
            "enabled": True,
            "type": args.fleet_type,
            "url": args.fleet_url,
        }
    hosts_file = Path(args.fleet_hosts_file).expanduser() if args.fleet_hosts_file else None

    if not args.yes:
        cfg, python_cmd, codex_home, codex_cmd = _interactive_configure(
            cfg, python_cmd, codex_home, codex_cmd
        )
    else:
        _print_summary(cfg, python_cmd, codex_home, codex_cmd)

    if target == "antigravity-global":
        dst = Path.home() / ".gemini" / "config" / "plugins" / "codex-bridge"
        print(f"Installing Antigravity global plugin to {dst} ...")
        _copy_plugin_tree(REPO_ROOT, dst)
        _write_plugin_configs(dst, cfg, python_cmd, codex_home, codex_cmd, hosts_file=hosts_file)
        print("\nDone! Open Antigravity -> Customizations -> Plugins to verify 'Codex Bridge' is enabled.")
        print("Test with 0 tokens by asking Antigravity: 'Check my Codex quota with codex_status'.")
    elif target == "antigravity-workspace":
        ws = args.workspace
        if not ws:
            ws = _prompt("Target workspace directory", str(Path.cwd()))
        dst = Path(ws).expanduser().resolve() / ".agents" / "plugins" / "codex-bridge"
        print(f"Installing Antigravity workspace plugin to {dst} ...")
        _copy_plugin_tree(REPO_ROOT, dst)
        _write_plugin_configs(dst, cfg, python_cmd, codex_home, codex_cmd, hosts_file=hosts_file)
        print("\nDone! Open that workspace in Antigravity to activate the plugin.")
    elif target == "gemini-cli":
        settings_path = Path.home() / ".gemini" / "settings.json"
        print(f"Registering codex-bridge MCP server in {settings_path} ...")
        _install_gemini_cli_settings(
            settings_path, REPO_ROOT, cfg, python_cmd, codex_home, codex_cmd, hosts_file=hosts_file
        )
        print("\nDone! Launch `gemini` and run `/mcp` to verify `codex-bridge` tools are connected.")
    elif target == "in-place":
        print(f"Configuring repository in place at {REPO_ROOT} ...")
        _write_plugin_configs(REPO_ROOT, cfg, python_cmd, codex_home, codex_cmd, hosts_file=hosts_file)
        print("\nDone! Point Antigravity or your MCP client to this folder.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
