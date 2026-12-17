from __future__ import annotations

import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from kv_cache_hud.analytics import build_cost_analytics
from kv_cache_hud.handoff_builder import build_handoff_prompt
from kv_cache_hud.hook_gate import (
    process_antigravity_post_invocation,
    process_antigravity_post_tool,
    process_antigravity_pre_invocation,
    process_antigravity_pre_tool,
)
from kv_cache_hud.hook_ipc import write_hud_snapshot
from kv_cache_hud.transcript_watcher import SessionLedger, StepRecord


class TestV2BreakthroughFeatures(unittest.TestCase):
    def test_cold_cache_guard_blocks_expired_heavy_and_allows_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            now = time.time()
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {
                        "conv-heavy": {
                            "title": "Heavy Refactor",
                            "model": "Gemini 4 Neon",
                            "current_context": 165_000,
                            "ttl_remaining_s": 0.0,
                            "last_touch_ts": now - 420.0,  # expired 7 min ago
                            "cache_pct": 88.0,
                        }
                    },
                },
            )

            blocked = process_antigravity_pre_invocation(
                {"conversationId": "conv-heavy", "lastUserInput": "sửa nút bấm giúp", "modelName": "Gemini 4 Neon"},
                data_dir=data_dir,
            )
            self.assertEqual(blocked.get("terminationBehavior"), "terminate")
            self.assertIn("Cold-Cache Guard", blocked["injectSteps"][0]["errorMessage"]["userMessage"])

            # Explicit !go bypass proceeds cleanly without termination.
            bypassed = process_antigravity_pre_invocation(
                {"conversationId": "conv-heavy", "lastUserInput": "!go tiếp tục phiên cũ", "modelName": "Gemini 4 Neon"},
                data_dir=data_dir,
            )
            self.assertNotEqual(bypassed.get("terminationBehavior"), "terminate")

    def test_doom_loop_circuit_breaker_triggers_force_ask_and_resets_on_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            tool_call = {"id": "t1", "name": "run_command", "args": {"CommandLine": "pytest tests/test_fail.py"}}

            for i in range(3):
                process_antigravity_post_tool(
                    {"conversationId": "conv-loop", "toolCall": tool_call, "stepIdx": i + 1, "error": "exit status 1"},
                    data_dir=data_dir,
                )

            out = process_antigravity_pre_tool(
                {"conversationId": "conv-loop", "toolCall": tool_call, "modelName": "Gemini 4 Neon"},
                data_dir=data_dir,
            )
            self.assertEqual(out["decision"], "force_ask")
            self.assertIn("Doom-Loop Breaker", out["reason"])

            # A successful run resets the failure streak cleanly.
            process_antigravity_post_tool(
                {"conversationId": "conv-loop", "toolCall": tool_call, "stepIdx": 4, "error": ""},
                data_dir=data_dir,
            )
            out_after = process_antigravity_pre_tool(
                {"conversationId": "conv-loop", "toolCall": tool_call, "modelName": "Gemini 4 Neon"},
                data_dir=data_dir,
            )
            self.assertEqual(out_after["decision"], "allow")

    def test_bloat_shield_v2_rewrites_unbounded_commands_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"

            # Unbounded git log -> capped with -n 30 --oneline
            r1 = process_antigravity_pre_tool(
                {
                    "conversationId": "c-cmd",
                    "toolCall": {"id": "1", "name": "run_command", "args": {"CommandLine": "git log"}},
                    "cwd": str(root),
                },
                data_dir=data_dir,
            )
            self.assertEqual(r1["decision"], "allow")
            self.assertIn("-n 30", r1["overwrite"]["CommandLine"])

            # Already bounded git log -> untouched
            r2 = process_antigravity_pre_tool(
                {
                    "conversationId": "c-cmd",
                    "toolCall": {"id": "2", "name": "run_command", "args": {"CommandLine": "git log -n 5"}},
                    "cwd": str(root),
                },
                data_dir=data_dir,
            )
            self.assertNotIn("overwrite", r2)

            # Unbounded recursive Get-ChildItem without -Exclude/-Depth -> capped
            r3 = process_antigravity_pre_tool(
                {
                    "conversationId": "c-cmd",
                    "toolCall": {"id": "3", "name": "run_command", "args": {"CommandLine": "Get-ChildItem -Recurse"}},
                    "cwd": str(root),
                },
                data_dir=data_dir,
            )
            self.assertIn("overwrite", r3)
            self.assertIn("160", r3["overwrite"]["CommandLine"])

    def test_post_invocation_zero_token_summary_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            now = time.time()
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "sessions": {
                        "conv-post": {
                            "current_context": 120_000,
                            "cache_pct": 76.5,
                            "ttl_remaining_s": 295.0,
                            "last_step_index": 18,
                            "last_step_fresh": 24_000,
                            "last_step_delta": 22_500,
                            "last_step_miss": False,
                            "last_step_bloat": True,
                            "last_miss_reason": "",
                        }
                    },
                },
            )
            first = process_antigravity_post_invocation({"conversationId": "conv-post"}, data_dir=data_dir)
            step = first["injectSteps"][0]["systemMessage"]
            self.assertEqual(step["systemMessage"], "")  # strictly 0 tokens to LLM
            self.assertIn("Bloat +22.5k", step["metadata"]["user_markdown"])

            # Repeating on same step_index is deduplicated to avoid spam.
            second = process_antigravity_post_invocation({"conversationId": "conv-post"}, data_dir=data_dir)
            self.assertEqual(second, {})

    def test_smart_handoff_v2_includes_git_diff_and_checklist(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            ws.mkdir()
            subprocess.run(["git", "init"], cwd=str(ws), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(ws), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(ws), capture_output=True, check=True)
            f = ws / "app.py"
            f.write_text("print('v1')\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(ws), capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(ws), capture_output=True, check=True)
            f.write_text("print('v2')\nprint('more')\n", encoding="utf-8")
            (ws / "task.md").write_text("- [x] Done step\n- [ ] Finish v2 tests\n", encoding="utf-8")

            ledger = SessionLedger(
                session_id="s-git",
                transcript_path=Path(td) / "transcript.jsonl",
                workspace_path=str(ws),
                project_name="repo",
                first_user_prompt="Upgrade feature",
            )
            ledger.steps.append(
                StepRecord(
                    step_index=5,
                    llm_step_num=1,
                    created_at="2026-11-24T08:00:00Z",
                    timestamp=time.time(),
                    input_tokens=2000,
                    cache_read_tokens=40000,
                    output_tokens=300,
                    context_tokens=42000,
                    cache_ratio=0.95,
                    fresh_ratio=0.05,
                    delta_context=2000,
                    is_bloat=False,
                    is_cache_miss=False,
                    miss_reason="",
                    model="G4 Neon",
                    model_changed=False,
                    gap_seconds=5.0,
                    tool_calls=["edit_file"],
                )
            )
            md = build_handoff_prompt(ledger, include_git=True, data_dir=Path(td) / "data")
            self.assertIn("Git Branch:", md)
            self.assertIn("app.py", md)
            self.assertIn("Finish v2 tests", md)

    def test_burn_rate_and_file_tool_cost_analytics(self) -> None:
        now = time.time()
        ledger = SessionLedger(
            session_id="s-ana",
            transcript_path=Path("dummy.jsonl"),
            project_name="demo",
        )
        ledger.steps.extend(
            [
                StepRecord(
                    step_index=1,
                    llm_step_num=1,
                    created_at="2026-11-24T08:00:00Z",
                    timestamp=now - 60,
                    input_tokens=18000,
                    cache_read_tokens=40000,
                    output_tokens=400,
                    context_tokens=58000,
                    cache_ratio=0.69,
                    fresh_ratio=0.31,
                    delta_context=20000,
                    is_bloat=True,
                    is_cache_miss=False,
                    miss_reason="",
                    model="Gemini 4 Neon",
                    model_changed=False,
                    gap_seconds=10.0,
                    tool_calls=["read_file"],
                ),
                StepRecord(
                    step_index=2,
                    llm_step_num=2,
                    created_at="2026-11-24T08:01:00Z",
                    timestamp=now - 10,
                    input_tokens=2000,
                    cache_read_tokens=58000,
                    output_tokens=150,
                    context_tokens=60000,
                    cache_ratio=0.96,
                    fresh_ratio=0.04,
                    delta_context=2000,
                    is_bloat=False,
                    is_cache_miss=False,
                    miss_reason="",
                    model="Gemini 4 Hydrogen",
                    model_changed=False,
                    gap_seconds=50.0,
                    tool_calls=["run_command"],
                ),
            ]
        )
        ledger.recent_actions.append(
            {"ts": now - 60, "step_index": 1, "tool": "read_file", "verb": "Đọc", "target": "big.log", "file_path": "d:/demo/big.log"}
        )
        ana = build_cost_analytics([ledger], now=now, days=7)
        self.assertEqual(len(ana["daily_burn"]), 1)
        self.assertEqual(ana["daily_burn"][0]["fresh_tokens"], 20000)
        # Causal attribution: big.log requested in step 1 receives step 2's delta_context (2000).
        self.assertEqual(ana["top_files"][0]["name"], "big.log")
        self.assertEqual(ana["top_files"][0]["total_delta"], 2000)
        self.assertEqual(ana["top_tools"][0]["tool"], "read_file")


if __name__ == "__main__":
    unittest.main()
