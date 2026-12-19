import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import pre_tool_guard as guard


def _write_transcript(path: Path, steps: list[dict]) -> str:
    with path.open("w", encoding="utf-8") as f:
        for s in steps:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
    return str(path)


class TestPreToolGuardSwarmSingleEntry(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _codex_call(self, tool_name="codex_start", direct=False, server_name="codex-bridge_codex-bridge", transcript_path=None, last_user_input=""):
        if direct:
            tc = {"name": tool_name, "args": {"role": "code", "prompt": "hi", "cwd": "/tmp/repo"}}
        else:
            tc = {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": server_name,
                    "ToolName": tool_name,
                    "Arguments": {"role": "code", "prompt": "hi", "cwd": "/tmp/repo"},
                },
            }
        payload = {
            "conversationId": "test-conv-id",
            "modelName": "gemini-helium-high",
            "lastUserInput": last_user_input,
            "toolCall": tc,
        }
        if transcript_path is not None:
            payload["transcriptPath"] = transcript_path
        return payload

    def test_01_fresh_swarm_worker_blocked_from_codex_tools(self):
        tp = _write_transcript(
            self.tmp_dir / "worker.jsonl",
            [
                {
                    "step_index": 0,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "content": "[Message] sender=system content=[swarm] new board message #2",
                },
                {
                    "step_index": 1,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "content": "You have just started. Your assignment (recorded on the board as #2 for @helium-hi-worker): Do local edits.",
                },
            ],
        )
        for tool_name, direct, srv in [
            ("codex_start", False, "codex-bridge_codex-bridge"),
            ("codex_status", False, "codex_bridge_custom"),
            ("codex_poll", False, "codex-bridge_codex-bridge"),
            ("codex_fork_review", False, "codex-bridge_codex-bridge"),
            ("codex_start", True, ""),
            ("mcp_codex_start", True, ""),
        ]:
            res = guard.evaluate_hook(
                self._codex_call(tool_name=tool_name, direct=direct, server_name=srv, transcript_path=tp)
            )
            self.assertEqual(res["decision"], "deny", f"Expected deny for {tool_name} (direct={direct})")
            self.assertIn("@coordinator", res["reason"])

    def test_02_forked_swarm_worker_blocked_from_codex_tools(self):
        tp = _write_transcript(
            self.tmp_dir / "forked_worker.jsonl",
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "/swarm run tasks"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "starting swarm"},
                {
                    "step_index": 2,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "content": "You have just started. Your assignment (recorded on the board as #5 for @neon-xhi-auditor): Review spec.",
                },
            ],
        )
        res = guard.evaluate_hook(self._codex_call(tool_name="codex_start", transcript_path=tp))
        self.assertEqual(res["decision"], "deny")
        self.assertIn("Swarm Workers", res["reason"])

    def test_03_coordinator_and_compacted_coordinator_allowed(self):
        tp = _write_transcript(
            self.tmp_dir / "coordinator.jsonl",
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": "/swarm codex-bridge run tasks; You have just started. Your assignment (recorded on the board as #1",
                },
                {
                    "step_index": 1,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "content": "[Message] sender=system content=[swarm] new board message #2",
                },
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "content": "[swarm] new board message #2 — launching worker",
                },
            ],
        )
        for tool_name in ("codex_start", "codex_status", "codex_poll", "codex_close"):
            res = guard.evaluate_hook(self._codex_call(tool_name=tool_name, transcript_path=tp))
            self.assertEqual(res["decision"], "allow", f"Coordinator must be allowed to call {tool_name}")

        tp_compact = _write_transcript(
            self.tmp_dir / "coordinator_compacted.jsonl",
            [
                {
                    "step_index": 420,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "content": "[Message] sender=system content=[swarm] new board message #9",
                }
            ],
        )
        res_compact = guard.evaluate_hook(self._codex_call(tool_name="codex_start", transcript_path=tp_compact))
        self.assertEqual(res_compact["decision"], "allow")

    def test_04_regular_non_swarm_subagent_allowed(self):
        tp = _write_transcript(
            self.tmp_dir / "regular_subagent.jsonl",
            [
                {
                    "step_index": 0,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "content": "You are a delegated subagent for parent conversation abc.",
                }
            ],
        )
        res = guard.evaluate_hook(self._codex_call(tool_name="codex_status", transcript_path=tp))
        self.assertEqual(res["decision"], "allow")

    def test_05_explicit_worker_override_token_allowed(self):
        tp = _write_transcript(
            self.tmp_dir / "worker_override.jsonl",
            [
                {
                    "step_index": 0,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "content": "[swarm] new board message #3",
                },
                {
                    "step_index": 1,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "content": "You have just started. Your assignment (recorded on the board as #3 for @ded-remote): [ALLOW_SWARM_WORKER_CODEX] Run codex.",
                },
            ],
        )
        res = guard.evaluate_hook(self._codex_call(tool_name="codex_start", transcript_path=tp))
        self.assertEqual(res["decision"], "allow")

    def test_06_non_codex_tools_unaffected(self):
        tp = _write_transcript(
            self.tmp_dir / "worker_local.jsonl",
            [
                {
                    "step_index": 0,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "content": "[swarm] new board message #2",
                }
            ],
        )
        payload = {
            "conversationId": "w1",
            "transcriptPath": tp,
            "modelName": "gemini-helium-high",
            "lastUserInput": "",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
        }
        self.assertEqual(guard.evaluate_hook(payload)["decision"], "allow")


if __name__ == "__main__":
    unittest.main(verbosity=2)
