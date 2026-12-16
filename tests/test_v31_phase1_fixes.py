from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from kv_cache_hud.ast_reader import build_repo_skeleton
from kv_cache_hud.cmd_filter import build_wrapped_command, run_filtered_command
from kv_cache_hud.hook_gate import (
    _extract_tool_failure,
    _is_verify_command,
    process_antigravity_post_tool,
    process_antigravity_pre_invocation,
    process_antigravity_pre_tool,
    process_antigravity_session_start,
    process_antigravity_stop,
)
from kv_cache_hud.hook_ipc import (
    check_cold_cache_circuit_breaker,
    check_duplicate_read,
    consume_unverified_edits,
    normalize_tool_signature,
    record_successful_read,
    write_hud_snapshot,
)
from kv_cache_hud.mcp_server import KvCacheMcpAppServer
from kv_cache_hud.preflight_filter import PreflightFilter
from kv_cache_hud.server import HudEngine
from kv_cache_hud.transcript_watcher import SessionLedger, StepRecord


class TestPhase1Fixes(unittest.TestCase):
    def _make_engine_with_session(self, tmp_path: Path) -> tuple[HudEngine, KvCacheMcpAppServer, str]:
        agy = tmp_path / "agy"
        sid = "sess-phase1-001"
        tpath = agy / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        tpath.write_text("", encoding="utf-8")

        engine = HudEngine(antigravity_dir=agy, data_dir=tmp_path / "data", plugin_mode=True, enable_os_toast=False)
        ledger = SessionLedger(
            session_id=sid,
            transcript_path=tpath,
            title="Phase 1 Session",
            current_model="Gemini 4 Neon",
            total_cache_read=90_000,
            total_fresh_input=10_000,
            cache_miss_count=3,
            last_touch_ts=time.time() - 400.0,
            file_mtime=time.time(),
            steps=[
                StepRecord(
                    step_index=1,
                    llm_step_num=1,
                    created_at="2026-12-16T15:00:00Z",
                    timestamp=time.time() - 400.0,
                    input_tokens=10_000,
                    cache_read_tokens=90_000,
                    output_tokens=500,
                    context_tokens=100_000,
                    cache_ratio=90.0,
                    fresh_ratio=10.0,
                    delta_context=100_000,
                    is_bloat=False,
                    is_cache_miss=False,
                    miss_reason="",
                    model="Gemini 4 Neon",
                    model_changed=False,
                    gap_seconds=0.0,
                )
            ],
        )
        engine.transcript.sessions[sid] = ledger
        engine._initial_scan_done = True
        engine.tick_once(force_all=True)
        app_html = tmp_path / "app.html"
        app_html.write_text("<html></html>", encoding="utf-8")
        srv = KvCacheMcpAppServer(engine=engine, app_html_path=app_html)
        return engine, srv, sid

    def test_c1_get_cache_health_live_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, srv, sid = self._make_engine_with_session(Path(td))
            res = srv.call_tool("get_cache_health", {"session_id": sid, "include_handoff_hint": True})
            self.assertFalse(res.get("isError", False))
            sc = res["structuredContent"]
            self.assertTrue(sc["ok"])
            self.assertEqual(sc["model"], "Gemini 4 Neon")
            self.assertEqual(sc["miss_count"], 3)
            self.assertEqual(sc["recommended_action"], "HANDOFF_NOW")
            self.assertIn("handoff_markdown", sc)

    def test_c2_mcp_delete_and_restore_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, srv, sid = self._make_engine_with_session(Path(td))
            del_res = srv.call_tool(
                "hud_control",
                {"action": "delete_sessions", "payload": {"session_ids": [sid], "mode": "hide"}},
            )
            self.assertFalse(del_res.get("isError", False))
            self.assertEqual(del_res["structuredContent"]["deleted_ids"], [sid])
            self.assertEqual(del_res["structuredContent"]["hidden_count"], 1)

            rst_res = srv.call_tool(
                "hud_control",
                {"action": "restore_hidden_sessions", "payload": {"session_ids": [sid]}},
            )
            self.assertFalse(rst_res.get("isError", False))
            self.assertEqual(rst_res["structuredContent"]["restored_ids"], [sid])
            self.assertEqual(rst_res["structuredContent"]["restored_count"], 1)

    def test_c3_dup_read_allows_pagination_beyond_800_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            big_file = root / "large_module.py"
            big_file.write_text("\n".join(f"x_{i} = {i}" for i in range(1, 951)) + "\n", encoding="utf-8")

            # Simulate read_file without EndLine (Antigravity truncates at line 800).
            record_successful_read(data_dir, "conv-c3", big_file, 1, 999_999_999, step_idx=10)

            # Reading lines 801..950 MUST be allowed.
            self.assertIsNone(check_duplicate_read(data_dir, "conv-c3", big_file, 801, 950))
            self.assertIsNone(check_duplicate_read(data_dir, "conv-c3", big_file, 801, 999_999_999))

            # Re-reading already fetched lines 1..400 MUST still be blocked.
            dup = check_duplicate_read(data_dir, "conv-c3", big_file, 1, 400)
            self.assertIsNotNone(dup)

    def test_c4_post_tool_detects_nonzero_exit_and_blocks_false_verify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            py_file = root / "app.py"
            py_file.write_text("print(1)\n", encoding="utf-8")

            # Edit code -> marks unverified.
            process_antigravity_post_tool(
                {
                    "conversationId": "conv-c4",
                    "toolCall": {"id": "t1", "name": "edit_file", "args": {"Path": str(py_file)}},
                    "error": "",
                    "stepIdx": 1,
                },
                data_dir=data_dir,
            )

            # Failed pytest with empty payload.error (real Antigravity behavior).
            fail_payload = {
                "conversationId": "conv-c4",
                "toolCall": {"id": "t2", "name": "run_command", "args": {"CommandLine": "pytest tests/test_a.py"}},
                "error": "",
                "toolResponse": {"output": "Command exited with code 1\nFAILED (failures=1)"},
                "stepIdx": 2,
            }
            failed, reason = _extract_tool_failure("run_command", fail_payload)
            self.assertTrue(failed)
            self.assertIn("code 1", reason)

            process_antigravity_post_tool(fail_payload, data_dir=data_dir)
            # Unverified edit MUST still remain unverified after failed test.
            self.assertEqual(consume_unverified_edits(data_dir, "conv-c4", clear=False), ["app.py"])

            # Non-verify grep command must NOT clear verify state.
            self.assertFalse(_is_verify_command("grep pytest README.md"))
            self.assertTrue(_is_verify_command("python -m unittest discover -s tests"))

            # Successful pytest clears verify state.
            process_antigravity_post_tool(
                {
                    "conversationId": "conv-c4",
                    "toolCall": {"id": "t3", "name": "run_command", "args": {"CommandLine": "pytest tests/test_a.py"}},
                    "error": "",
                    "toolResponse": {"output": "Command exited with code 0\n3 passed"},
                    "stepIdx": 3,
                },
                data_dir=data_dir,
            )
            self.assertEqual(consume_unverified_edits(data_dir, "conv-c4", clear=False), [])

    def test_h1_cmd_filter_preserves_powershell_and_git_log_dashdash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pf = PreflightFilter(config_path=root / "filter_rules.json", log_path=root / "filter_events.jsonl")
            bloat = pf.evaluate_bloat_shield("run_command", {"CommandLine": "git log -- kv_cache_hud/server.py"})
            self.assertIsNotNone(bloat)
            self.assertEqual(bloat["overwrite"]["CommandLine"], "git log -n 30 --oneline -- kv_cache_hud/server.py")

            wrapped = build_wrapped_command("pytest -k 'foo bar'", "python.exe", max_lines=80)
            self.assertIn("PYTHONPATH", wrapped)
            rc = run_filtered_command("Write-Output 'hello world'" if __import__("os").name == "nt" else "echo 'hello world'", max_lines=20, data_dir=root)
            self.assertEqual(rc, 0)

    def test_h3_bfs_skeleton_balances_top_level_and_skips_noise(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            a_dir = root / "aaa_heavy"
            b_dir = root / "zzz_important"
            a_dir.mkdir()
            b_dir.mkdir()
            for i in range(40):
                (a_dir / f"f_{i:02d}.py").write_text("pass\n", encoding="utf-8")
            (a_dir / "logo.png").write_bytes(b"PNG")
            (a_dir / "package-lock.json").write_text("{}", encoding="utf-8")
            (b_dir / "main.py").write_text("pass\n", encoding="utf-8")

            skel = build_repo_skeleton(root, max_depth=3, max_entries=20)
            self.assertTrue(skel["ok"])
            self.assertIn("zzz_important/", skel["text"])
            self.assertNotIn("logo.png", skel["text"])
            self.assertNotIn("package-lock.json", skel["text"])

            # Subagent payload must not receive skeleton.
            sub_out = process_antigravity_session_start(
                {"conversationId": "sub-1", "isSubagent": True, "cwd": str(root)},
                data_dir=root / "data",
            )
            self.assertEqual(sub_out, {})

    def test_h5_dlp_block_does_not_trip_cold_cache_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            conv_id = "conv-h5"
            touch_ts = time.time() - 500.0
            write_hud_snapshot(
                data_dir,
                {
                    "ts": time.time(),
                    "sessions": {
                        conv_id: {
                            "current_context": 120_000,
                            "ttl_remaining_s": 0.0,
                            "last_touch_ts": touch_ts,
                        }
                    },
                },
            )
            # Trigger DLP block with a fake OpenAI key pattern.
            fake_openai = "sk-" + "1234567890abcdef" + "1234567890abcdef12345678"
            dlp_res = process_antigravity_pre_invocation(
                {"conversationId": conv_id, "lastUserInput": f"key={fake_openai}"},
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(dlp_res.get("terminationBehavior"), "terminate")
            process_antigravity_stop(
                {"conversationId": conv_id, "terminationReason": "TERMINAL_CUSTOM_HOOK"},
                data_dir=data_dir,
            )
            # Cold-cache guard circuit breaker must STILL be armed.
            self.assertTrue(check_cold_cache_circuit_breaker(data_dir, conv_id, touch_ts, 0, "clean-hash"))

    def test_m1_m2_m3_signature_master_off_and_write_dlp(self) -> None:
        sig1 = normalize_tool_signature("call_mcp_tool", {"ServerName": "hud", "ToolName": "code_outline", "Arguments": {"path": "a.py"}})
        sig2 = normalize_tool_signature("call_mcp_tool", {"ServerName": "hud", "ToolName": "read_symbol", "Arguments": {"path": "b.py"}})
        self.assertNotEqual(sig1, sig2)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pf = PreflightFilter(config_path=root / "filter_rules.json", log_path=root / "filter_events.jsonl")
            fake_gh = "ghp_" + "1234567890abcdef" + "1234567890abcdef1234"
            w_res = pf.evaluate_tool_call(
                "write_file",
                {"Path": "cfg.py", "Content": f"API = '{fake_gh}'"},
            )
            self.assertEqual(w_res["decision"], "BLOCK")

            # Turning master_enabled off stops PostToolUse from mutating read_cache/verify_state.
            pf.save_config({"master_enabled": False})
            py_file = root / "off.py"
            py_file.write_text("x = 1\n", encoding="utf-8")
            process_antigravity_post_tool(
                {
                    "conversationId": "conv-off",
                    "toolCall": {"id": "x1", "name": "edit_file", "args": {"Path": str(py_file)}},
                    "error": "",
                },
                data_dir=root,
            )
            self.assertEqual(consume_unverified_edits(root, "conv-off", clear=False), [])


if __name__ == "__main__":
    unittest.main()
