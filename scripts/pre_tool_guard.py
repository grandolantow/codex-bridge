#!/usr/bin/env python3
"""PreToolUse guard hook enforcing single-entry `codex-bridge` ownership during `/swarm`.

During an active `/swarm` session, the Coordinator is the sole `codex-bridge` caller so
Codex quota ceilings, per-wave user authorization, and shared compute/repo locks stay
centralized. Swarm Workers attempting to invoke `codex_*` directly are blocked and guided
to escalate via `@coordinator` on the shared message board.

Always fails open on malformed or unreadable input so normal local tools are never disrupted.
Zero third-party dependencies (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

# Antigravity system-injected markers in Swarm worker transcripts
_SWARM_BOARD_MSG0_MARKER = "[swarm] new board message #"
_SWARM_ASSIGNMENT_MARKER = "You have just started. Your assignment (recorded on the board as #"
_SWARM_ALLOW_CODEX_TOKEN = "[ALLOW_SWARM_WORKER_CODEX]"


def _extract_mcp_tool(tool_name: str, args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    if tool_name == "call_mcp_tool":
        t = str(args.get("ToolName") or args.get("toolName") or args.get("tool_name") or "").strip()
        sub_args = args.get("Arguments") or args.get("arguments") or {}
        if isinstance(sub_args, str):
            try:
                sub_args = json.loads(sub_args)
            except Exception:
                sub_args = {}
        return t, sub_args if isinstance(sub_args, dict) else {}
    return tool_name, args


def _is_codex_tool(tool_name: str, mcp_tool: str, args: Dict[str, Any]) -> bool:
    tl = tool_name.lower()
    ml = mcp_tool.lower()
    if tl.startswith("codex_") or tl.startswith("mcp_codex"):
        return True
    if ml.startswith("codex_") or ml.startswith("mcp_codex"):
        return True
    if tl == "call_mcp_tool":
        srv = str(args.get("ServerName") or args.get("serverName") or args.get("server_name") or "").lower()
        if "codex-bridge" in srv or "codex_bridge" in srv:
            return True
    return False


def _resolve_transcript_path(payload: Dict[str, Any]) -> Optional[Path]:
    tp = payload.get("transcriptPath")
    if isinstance(tp, str) and tp.strip():
        p = Path(tp.strip())
        if p.exists():
            return p
    conv_id = str(payload.get("conversationId") or "").strip()
    if conv_id and conv_id != "default":
        fallback = (
            Path.home()
            / ".gemini"
            / "antigravity"
            / "brain"
            / conv_id
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        if fallback.exists():
            return fallback
    return None


def _inspect_swarm_worker(payload: Dict[str, Any], last_user_input: str) -> Tuple[bool, bool]:
    """Returns (is_swarm_worker, explicit_allow_codex) from system-injected transcript lines."""
    tp = _resolve_transcript_path(payload)
    if tp is None:
        return False, False

    is_worker = False
    seen_user_input = False
    explicit_allow = _SWARM_ALLOW_CODEX_TOKEN in (last_user_input or "")
    try:
        with tp.open("r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f):
                if idx == 0 and '"USER_INPUT"' in line:
                    seen_user_input = True
                # Only treat a board notification at step_index==0 (before any USER_INPUT) as worker start;
                # Coordinators can receive later SYSTEM board notifications and must never be misclassified.
                check_head = (idx == 0) and (not seen_user_input) and (_SWARM_BOARD_MSG0_MARKER in line)
                check_assign = _SWARM_ASSIGNMENT_MARKER in line
                if not check_head and not check_assign:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("source") != "SYSTEM" or obj.get("type") != "SYSTEM_MESSAGE":
                    continue
                content = str(obj.get("content") or "")
                if check_head and obj.get("step_index") == 0 and _SWARM_BOARD_MSG0_MARKER in content:
                    is_worker = True
                if check_assign and _SWARM_ASSIGNMENT_MARKER in content:
                    is_worker = True
                    explicit_allow = (_SWARM_ALLOW_CODEX_TOKEN in content) or (
                        _SWARM_ALLOW_CODEX_TOKEN in (last_user_input or "")
                    )
    except Exception:
        return False, False
    return is_worker, explicit_allow


def evaluate_hook(payload: Dict[str, Any]) -> Dict[str, Any]:
    tool_call = payload.get("toolCall") or {}
    if not isinstance(tool_call, dict):
        return {"decision": "allow"}

    tool_name = str(tool_call.get("name") or "").strip()
    args = tool_call.get("args") or {}
    if not isinstance(args, dict):
        args = {}

    last_user_input = str(payload.get("lastUserInput") or "")
    mcp_tool, _ = _extract_mcp_tool(tool_name, args)

    if _is_codex_tool(tool_name, mcp_tool, args):
        is_worker, explicit_allow = _inspect_swarm_worker(payload, last_user_input)
        if is_worker and not explicit_allow:
            return {
                "decision": "deny",
                "reason": (
                    "[codex-bridge guard] Swarm Workers cannot invoke `codex_*` tools directly "
                    "(the Coordinator is the sole `codex-bridge` caller to centralize quota ceilings, "
                    "per-wave user authorization, and shared resource locks). Continue local work in your "
                    "isolated workspace, and post `@coordinator` on the shared board if Codex escalation is needed."
                ),
            }

    return {"decision": "allow"}


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        result = evaluate_hook(payload)
    except Exception:
        result = {"decision": "allow"}
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
