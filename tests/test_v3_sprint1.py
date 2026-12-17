from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

from install_plugin import install_plugin
from kv_cache_hud.cmd_filter import compress_command_output, is_noisy_command, run_filtered_command
from kv_cache_hud.customization_scanner import scan_customizations
from kv_cache_hud.hook_gate import (
    process_antigravity_post_tool,
    process_antigravity_pre_invocation,
    process_antigravity_pre_tool,
    process_antigravity_stop,
)
from kv_cache_hud.hook_ipc import HookEventTailer, write_hud_snapshot
from kv_cache_hud.preflight_filter import PreflightFilter


class TestKenShieldSprint1(unittest.TestCase):
    def test_cmd_filter_strips_ansi_progress_and_preserves_errors_and_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            noisy_lines = ["\x1b[32mCompiling project...\x1b[0m"]
            noisy_lines.append("Downloading 10%\rDownloading 50%\rDownloading 100%")
            noisy_lines.extend([f"warning: unused variable x{i} in foo.c" for i in range(40)])
            noisy_lines.extend([f"info: compiling module_{i}.o" for i in range(180)])
            noisy_lines.append("src/main.c:42: error: undefined reference to `init_sensor`")
            noisy_lines.append("FAILED: build stopped due to 1 error")
            raw = "\n".join(noisy_lines)

            log_path = root / "cmd_logs" / "sample.log"
            res = compress_command_output(raw, max_lines=60, log_path=log_path)
            self.assertTrue(res["compressed"])
            self.assertLessEqual(res["kept_lines"], 70)
            self.assertGreater(res["saved_tokens"], 200)
            self.assertNotIn("\x1b[32m", res["text"])
            self.assertIn("Downloading 100%", res["text"])
            self.assertNotIn("Downloading 10%", res["text"])
            self.assertIn("undefined reference to `init_sensor`", res["text"])
            self.assertIn("KenShield Output Diet", res["text"])
            self.assertTrue(log_path.is_file())

            # Non-zero exit code is preserved end-to-end.
            code = run_filtered_command(
                f'"{sys.executable}" -c "import sys; print(\'FAIL_MARKER\'); sys.exit(3)"',
                max_lines=40,
                data_dir=root,
                conv_id="c-exit",
            )
            self.assertEqual(code, 3)

    def test_pre_tool_wraps_noisy_commands_only(self) -> None:
        self.assertTrue(is_noisy_command("pytest tests/"))
        self.assertTrue(is_noisy_command("pio run -e esp32"))
        self.assertTrue(is_noisy_command("cargo test"))
        self.assertFalse(is_noisy_command("pytest tests/ | Select-Object -First 20"))
        self.assertFalse(is_noisy_command("echo hello"))

        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            out = process_antigravity_pre_tool(
                {
                    "conversationId": "c-diet",
                    "toolCall": {"id": "1", "name": "run_command", "args": {"CommandLine": "pytest tests/"}},
                },
                data_dir=data_dir,
            )
            self.assertEqual(out["decision"], "allow")
            self.assertIn("kv_cache_hud.cmd_filter", out["overwrite"]["CommandLine"])

    def test_duplicate_read_interceptor_blocks_unchanged_and_resets_on_edit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            target = root / "module.py"
            target.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 300)), encoding="utf-8")

            tailer = HookEventTailer(data_dir)
            tailer.poll(time.time())

            # First read succeeds and PostToolUse records it.
            r1 = process_antigravity_pre_tool(
                {
                    "conversationId": "c-dup",
                    "toolCall": {"id": "r1", "name": "read_file", "args": {"Path": str(target), "StartLine": 1, "EndLine": 120}},
                },
                data_dir=data_dir,
            )
            self.assertEqual(r1["decision"], "allow")
            process_antigravity_post_tool(
                {
                    "conversationId": "c-dup",
                    "stepIdx": 7,
                    "toolCall": {"id": "r1", "name": "read_file", "args": {"Path": str(target), "StartLine": 1, "EndLine": 120}},
                },
                data_dir=data_dir,
            )

            # Covered sub-range on unchanged file is blocked with deny.
            r2 = process_antigravity_pre_tool(
                {
                    "conversationId": "c-dup",
                    "toolCall": {"id": "r2", "name": "read_file", "args": {"Path": str(target), "StartLine": 10, "EndLine": 80}},
                },
                data_dir=data_dir,
            )
            self.assertEqual(r2["decision"], "deny")
            self.assertIn("Duplicate-Read Guard", r2["reason"])
            self.assertIn("#7", r2["reason"])

            tailer.poll(time.time())
            self.assertEqual(len(tailer.dup_read_blocks), 1)
            self.assertGreater(tailer.dup_read_saved_tokens, 0)

            # Non-overlapping range is allowed.
            r3 = process_antigravity_pre_tool(
                {
                    "conversationId": "c-dup",
                    "toolCall": {"id": "r3", "name": "read_file", "args": {"Path": str(target), "StartLine": 121, "EndLine": 220}},
                },
                data_dir=data_dir,
            )
            self.assertEqual(r3["decision"], "allow")

            # After edit_file PostToolUse invalidates cache, re-reading lines 1-120 is allowed again.
            process_antigravity_post_tool(
                {
                    "conversationId": "c-dup",
                    "stepIdx": 9,
                    "toolCall": {"id": "e1", "name": "edit_file", "args": {"Path": str(target)}},
                },
                data_dir=data_dir,
            )
            r4 = process_antigravity_pre_tool(
                {
                    "conversationId": "c-dup",
                    "toolCall": {"id": "r4", "name": "read_file", "args": {"Path": str(target), "StartLine": 1, "EndLine": 120}},
                },
                data_dir=data_dir,
            )
            self.assertEqual(r4["decision"], "allow")

    def test_task_spend_cap_by_tool_calls_and_fresh_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            pf = PreflightFilter(config_path=data_dir / "filter_rules.json", log_path=data_dir / "filter_events.jsonl")
            pf.save_config({"task_max_tool_calls": 5, "task_max_fresh_tokens": 50_000})

            now = time.time()
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "sessions": {"c-cap": {"total_fresh_input": 10_000, "current_context": 20_000, "last_touch_ts": now}},
                },
            )
            process_antigravity_pre_invocation(
                {"conversationId": "c-cap", "lastUserInput": "Refactor module A", "modelName": "Gemini 4 Neon"},
                data_dir=data_dir,
            )

            for i in range(5):
                res = process_antigravity_pre_tool(
                    {"conversationId": "c-cap", "toolCall": {"id": f"t{i}", "name": "grep_search", "args": {"Query": f"q{i}"}}},
                    data_dir=data_dir,
                )
                self.assertEqual(res["decision"], "allow")

            # 6th tool call breaches max_tool_calls=5 -> force_ask.
            hit = process_antigravity_pre_tool(
                {"conversationId": "c-cap", "toolCall": {"id": "t6", "name": "grep_search", "args": {"Query": "q6"}}},
                data_dir=data_dir,
            )
            self.assertEqual(hit["decision"], "force_ask")
            self.assertIn("Task Spend Cap", hit["reason"])

            # Stop closes turn; next PreInvocation resets budget cleanly, then Fresh Input cap triggers.
            process_antigravity_stop({"conversationId": "c-cap", "terminationReason": "NO_TOOL_CALL"}, data_dir=data_dir)
            process_antigravity_pre_invocation(
                {"conversationId": "c-cap", "lastUserInput": "Second turn", "modelName": "Gemini 4 Neon"},
                data_dir=data_dir,
            )
            write_hud_snapshot(
                data_dir,
                {
                    "ts": time.time(),
                    "sessions": {"c-cap": {"total_fresh_input": 75_000, "current_context": 75_000, "last_touch_ts": time.time()}},
                },
            )
            fresh_hit = process_antigravity_pre_tool(
                {"conversationId": "c-cap", "toolCall": {"id": "t7", "name": "grep_search", "args": {"Query": "q7"}}},
                data_dir=data_dir,
            )
            self.assertEqual(fresh_hit["decision"], "force_ask")
            self.assertIn("Fresh Input", fresh_hit["reason"])

    def test_shadow_tax_auditor_measures_mcp_schemas_and_rule_risks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = root / "config"
            agy = root / "agy"
            ws = root / "ws"
            (cfg / "plugins" / "demo-plugin" / "rules").mkdir(parents=True)
            (agy / "mcp" / "heavy_server").mkdir(parents=True)
            ws.mkdir()

            # Heavy always_on rule + volatile date template
            (ws / "GEMINI.md").write_text(
                "Today is {{date}}\n" + ("Keep code modular and concise. " * 250),
                encoding="utf-8",
            )
            (cfg / "plugins" / "demo-plugin" / "rules" / "AGENTS.md").write_text(
                "# Plugin rule\nShort static guidance.\n",
                encoding="utf-8",
            )
            for idx in range(10):
                (agy / "mcp" / "heavy_server" / f"tool_{idx}.json").write_text(
                    json.dumps({"name": f"tool_{idx}", "description": "x" * 700}),
                    encoding="utf-8",
                )

            scan = scan_customizations(workspace_path=ws, config_dir=cfg, antigravity_dir=agy)
            tax = scan["shadow_tax"]
            # Lazy MCP JSON schemas stay on disk; only compact tool-name listings count as per-turn overhead.
            self.assertGreater(tax["mcp_lazy_disk_tokens"], 1500)
            self.assertLess(tax["mcp_schema_tokens"], 300)
            self.assertGreater(tax["always_on_rules_tokens"], 1200)
            self.assertEqual(tax["total_shadow_tax_tokens"], tax["always_on_rules_tokens"] + tax["skill_meta_tokens"] + tax["mcp_schema_tokens"])
            codes = {f["code"] for f in tax["findings"]}
            self.assertIn("RULE_BLOAT", codes)
            self.assertIn("DYNAMIC_PREFIX_RISK", codes)
            self.assertIn("MCP_SCHEMA_TAX", codes)
            self.assertTrue(any(r["scope"] == "plugin:demo-plugin" for r in scan["rules"]))

    def test_spend_cap_seeds_baseline_when_pre_invocation_had_no_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            pf = PreflightFilter(config_path=data_dir / "filter_rules.json", log_path=data_dir / "filter_events.jsonl")
            pf.save_config({"task_max_tool_calls": 25, "task_max_fresh_tokens": 180_000})

            # PreInvocation runs before snapshot has total_fresh_input (baseline unknown).
            process_antigravity_pre_invocation(
                {"conversationId": "c-hist", "lastUserInput": "Continue work", "modelName": "Gemini 4 Neon"},
                data_dir=data_dir,
            )
            now = time.time()
            # Existing session already has 450k historical total_fresh_input.
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "sessions": {"c-hist": {"total_fresh_input": 450_000, "current_context": 90_000, "last_touch_ts": now}},
                },
            )
            first_call = process_antigravity_pre_tool(
                {"conversationId": "c-hist", "toolCall": {"id": "t1", "name": "grep_search", "args": {"Query": "x"}}},
                data_dir=data_dir,
            )
            self.assertEqual(first_call["decision"], "allow")

    def test_goal_mode_bypasses_task_spend_cap_limits_and_rearms_next_turn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            pf = PreflightFilter(config_path=data_dir / "filter_rules.json", log_path=data_dir / "filter_events.jsonl")
            pf.save_config({"task_max_tool_calls": 25, "task_max_fresh_tokens": 180_000})

            now = time.time()
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "sessions": {"c-goal": {"total_fresh_input": 10_000, "current_context": 20_000, "last_touch_ts": now}},
                },
            )
            # Goal slash command at end/newline of prompt.
            process_antigravity_pre_invocation(
                {"conversationId": "c-goal", "lastUserInput": "Triển khai toàn bộ tính năng\n/goal ", "modelName": "Gemini 4 Neon"},
                data_dir=data_dir,
            )

            # Exceed both 25 tool calls and 180k fresh input without hitting cap.
            write_hud_snapshot(
                data_dir,
                {
                    "ts": time.time(),
                    "sessions": {"c-goal": {"total_fresh_input": 420_000, "current_context": 120_000, "last_touch_ts": time.time()}},
                },
            )
            for i in range(30):
                res = process_antigravity_pre_tool(
                    {"conversationId": "c-goal", "toolCall": {"id": f"g{i}", "name": "grep_search", "args": {"Query": f"q{i}"}}},
                    data_dir=data_dir,
                )
                self.assertEqual(res["decision"], "allow")

            # Forced continuation Stop must keep goal_mode intact.
            process_antigravity_stop(
                {"conversationId": "c-goal", "terminationReason": "NO_TOOL_CALL", "continuationActive": True},
                data_dir=data_dir,
            )
            res_cont = process_antigravity_pre_tool(
                {"conversationId": "c-goal", "toolCall": {"id": "g31", "name": "grep_search", "args": {"Query": "q31"}}},
                data_dir=data_dir,
            )
            self.assertEqual(res_cont["decision"], "allow")

            # Final Stop + normal turn (even mentioning file path src/goal/app.py) re-arms cap.
            process_antigravity_stop(
                {"conversationId": "c-goal", "terminationReason": "NO_TOOL_CALL", "continuationActive": False},
                data_dir=data_dir,
            )
            pf.save_config({"task_max_tool_calls": 5, "task_max_fresh_tokens": 50_000})
            process_antigravity_pre_invocation(
                {"conversationId": "c-goal", "lastUserInput": "Kiểm tra file src/goal/app.py", "modelName": "Gemini 4 Neon"},
                data_dir=data_dir,
            )
            for i in range(5):
                r = process_antigravity_pre_tool(
                    {"conversationId": "c-goal", "toolCall": {"id": f"n{i}", "name": "grep_search", "args": {"Query": f"n{i}"}}},
                    data_dir=data_dir,
                )
                self.assertEqual(r["decision"], "allow")
            hit = process_antigravity_pre_tool(
                {"conversationId": "c-goal", "toolCall": {"id": "n6", "name": "grep_search", "args": {"Query": "n6"}}},
                data_dir=data_dir,
            )
            self.assertEqual(hit["decision"], "force_ask")
            self.assertIn("Task Spend Cap", hit["reason"])

    def test_workspace_scope_switches_active_and_live_sessions_and_backfills_project(self) -> None:
        from kv_cache_hud.server import HudEngine
        from kv_cache_hud.transcript_watcher import SessionLedger

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy = root / "agy"
            (agy / "brain").mkdir(parents=True)
            data_dir = root / "data"
            engine = HudEngine(antigravity_dir=agy, data_dir=data_dir, enable_os_toast=False, plugin_mode=True)
            engine.tick_once(force_all=True)  # initialize hook tailer offset

            now = time.time()
            s_old = SessionLedger(
                session_id="old-proj-a",
                transcript_path=root / "a.jsonl",
                project_name="ProjA",
                workspace_path="d:/work/ProjA",
                file_mtime=now - 1000,
            )
            s_other = SessionLedger(
                session_id="live-proj-b",
                transcript_path=root / "b.jsonl",
                project_name="Chưa gắn dự án",
                workspace_path="",
                file_mtime=now,
                db_status="CASCADE_RUN_STATUS_RUNNING",
            )
            engine.transcript.sessions = {"old-proj-a": s_old, "live-proj-b": s_other}
            engine.settings.auto_follow = False
            engine.settings.pinned_session_id = "old-proj-a"
            engine.settings.view_scope = "workspace"
            engine.settings.selected_workspace = "ProjB"

            # Hook PreInvocation delivers real workspacePaths for live-proj-b.
            process_antigravity_pre_invocation(
                {
                    "conversationId": "live-proj-b",
                    "lastUserInput": "Check ProjB",
                    "workspacePaths": ["d:/work/ProjB"],
                    "modelName": "Gemini 4 Neon",
                },
                data_dir=data_dir,
            )
            state, _ = engine.tick_once(force_all=True)
            self.assertEqual(engine.transcript.sessions["live-proj-b"].project_name, "ProjB")
            self.assertEqual(state["active_session"]["session_id"], "live-proj-b")
            self.assertEqual([s["session_id"] for s in state["live_sessions"]], ["live-proj-b"])

    def test_master_toggle_off_bypasses_all_shields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            pf = PreflightFilter(config_path=data_dir / "filter_rules.json", log_path=data_dir / "filter_events.jsonl")
            pf.save_config({"master_enabled": False})

            fake_key = "sk-" + "ant-api03-" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
            pre_inv = process_antigravity_pre_invocation(
                {"conversationId": "c-off", "lastUserInput": f"Use {fake_key}", "modelName": "claude-sonnet"},
                data_dir=data_dir,
            )
            self.assertEqual(pre_inv, {})

            pre_tool = process_antigravity_pre_tool(
                {"conversationId": "c-off", "toolCall": {"id": "1", "name": "run_command", "args": {"CommandLine": "pytest tests/"}}},
                data_dir=data_dir,
            )
            self.assertEqual(pre_tool, {"decision": "allow"})

    def test_install_plugin_generates_kenshield_defender_v3_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_html = root / "app.html"
            fake_html.write_text("<!doctype html><html><body>OK</body></html>", encoding="utf-8")
            dest = root / "kv-cache-hud"
            out_dir = install_plugin(target_dir=dest, app_html_path=fake_html)
            pjson = json.loads((out_dir / "plugin.json").read_text(encoding="utf-8"))
            self.assertEqual(pjson["name"], "kv-cache-hud")
            self.assertEqual(pjson["displayName"], "KenShield Defender")
            self.assertEqual(pjson["version"], "3.1.0")
            self.assertEqual(pjson.get("logo"), "assets/logo.png")
            self.assertTrue((out_dir / "assets" / "logo.png").is_file())
            rules_path = out_dir / "rules" / "AGENTS.md"
            self.assertTrue(rules_path.is_file())
            self.assertLessEqual(len(rules_path.read_text(encoding="utf-8")) // 4, 220)


if __name__ == "__main__":
    unittest.main()
