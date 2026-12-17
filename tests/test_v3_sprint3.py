from __future__ import annotations

import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from kv_cache_hud.handoff_builder import build_handoff_prompt, collect_failed_attempts
from kv_cache_hud.mcp_server import KvCacheMcpAppServer
from kv_cache_hud.preflight_filter import PreflightFilter
from kv_cache_hud.prompt_compiler import compile_prompt
from kv_cache_hud.server import HudEngine
from kv_cache_hud.transcript_watcher import SessionLedger, StepRecord


class TestKenShieldSprint3(unittest.TestCase):
    def test_handoff_v3_extracts_failed_attempts_symbols_and_hygiene(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo"
            ws.mkdir()
            src = ws / "worker.py"
            src.write_text(
                "def process_batch(items):\n"
                "    return [x * 2 for x in items]\n\n"
                "class Runner:\n"
                "    def run(self):\n"
                "        return process_batch([1, 2])\n",
                encoding="utf-8",
            )
            tpath = root / "transcript.jsonl"
            tpath.write_text(
                "\n".join(
                    [
                        json.dumps({"status": "DONE", "content": "Command exited with code 0\nAll OK"}),
                        json.dumps({"status": "ERROR", "content": "Command exited with code 1\nAssertionError: expected 42 got 0"}),
                        json.dumps({"status": "ERROR", "content": "PermissionError: [WinError 32] file in use"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            ledger = SessionLedger(
                session_id="s-v3",
                transcript_path=tpath,
                workspace_path=str(ws),
                project_name="repo",
                first_user_prompt="Fix worker batch processing",
                recent_files=[str(src)],
            )
            ledger.steps.append(
                StepRecord(
                    step_index=12, llm_step_num=3, created_at="", timestamp=time.time(),
                    input_tokens=4000, cache_read_tokens=50000, output_tokens=300,
                    context_tokens=54000, cache_ratio=0.92, fresh_ratio=0.08,
                    delta_context=4000, is_bloat=False, is_cache_miss=False,
                    miss_reason="", model="G4 Neon", model_changed=False, gap_seconds=8.0,
                    tool_calls=["edit_file"],
                )
            )

            failed = collect_failed_attempts(ledger)
            self.assertEqual(len(failed), 2)
            self.assertTrue(any("AssertionError" in f for f in failed))
            self.assertTrue(any("WinError 32" in f for f in failed))

            md = build_handoff_prompt(
                ledger,
                include_git=False,
                hygiene={"score": 52, "grade": "NOISY"},
                data_dir=root / "data",
            )
            self.assertIn("KenShield Context Handoff v3", md)
            self.assertIn("52/100 (NOISY)", md)
            self.assertIn("`process_batch`", md)
            self.assertIn("Negative Memory", md)
            self.assertIn("AssertionError: expected 42 got 0", md)

    def test_prompt_compiler_attaches_git_symbols_masks_secrets_and_forecasts_cold_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "proj"
            ws.mkdir()
            subprocess.run(["git", "init"], cwd=str(ws), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(ws), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(ws), capture_output=True, check=True)
            f = ws / "calc.py"
            f.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            subprocess.run(["git", "add", "calc.py"], cwd=str(ws), capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(ws), capture_output=True, check=True)
            f.write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")

            ledger = SessionLedger(
                session_id="s-cold",
                transcript_path=root / "t.jsonl",
                workspace_path=str(ws),
                project_name="proj",
            )
            ledger.steps.append(
                StepRecord(
                    step_index=5, llm_step_num=5, created_at="", timestamp=time.time(),
                    input_tokens=3000, cache_read_tokens=140000, output_tokens=200,
                    context_tokens=143000, cache_ratio=0.98, fresh_ratio=0.02,
                    delta_context=3000, is_bloat=False, is_cache_miss=False,
                    miss_reason="", model="G4 Neon", model_changed=False, gap_seconds=400.0,
                )
            )
            pf = PreflightFilter(config_path=root / "rules.json", log_path=root / "ev.jsonl")
            fake_key = "sk-" + "ant-api03-" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"

            res = compile_prompt(
                draft=f"Fix off-by-one in add using key {fake_key}",
                preflight=pf,
                ledger=ledger,
                ttl_remaining_s=0.0,
                attach_git_status=True,
                attach_symbols=True,
                diet_mode="diff_only",
                data_dir=root / "data",
            )
            self.assertFalse(res["ok"])
            self.assertTrue(res["blocked"])
            self.assertEqual(res["compiled_prompt"], "")
            self.assertEqual(res["preflight_decision"], "BLOCK")
            self.assertEqual(res["redacted_count"], 1)
            self.assertNotIn(fake_key, res["masked_preview"])
            self.assertIn("[REDACTED:SECRET_ANTHROPIC_KEY]", res["masked_preview"])
            self.assertIn("calc.py", res["masked_preview"])
            self.assertIn("`add`", res["masked_preview"])
            self.assertTrue(res["cold_cache_risk"])
            self.assertEqual(res["recommended_target"], "new")
            self.assertGreater(res["predicted_fresh_same_session"], 140_000)

    def test_mcp_compile_prompt_action_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy = root / "agy"
            (agy / "brain").mkdir(parents=True)
            html_file = root / "app.html"
            html_file.write_text("<!DOCTYPE html><html><body>OK</body></html>", encoding="utf-8")

            engine = HudEngine(antigravity_dir=agy, data_dir=root / "data", enable_os_toast=False, plugin_mode=True)
            srv = KvCacheMcpAppServer(engine=engine, app_html_path=html_file)
            resp = srv.handle_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "hud_preflight",
                        "arguments": {
                            "action": "compile_prompt",
                            "payload": {"draft": "Check unit tests", "diet_mode": "verify_strict"},
                        },
                    },
                }
            )
            assert resp is not None
            sc = resp["result"]["structuredContent"]
            self.assertTrue(sc["ok"])
            self.assertIn("Check unit tests", sc["compiled_prompt"])
            self.assertIn("verify_strict", sc["compiled_prompt"])


if __name__ == "__main__":
    unittest.main()
