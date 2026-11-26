from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from kv_cache_hud.hook_gate import (
    process_antigravity_post_tool,
    process_antigravity_pre_invocation,
    process_antigravity_pre_tool,
    process_antigravity_stop,
)
from kv_cache_hud.hook_ipc import HookEventTailer, write_hud_snapshot
from kv_cache_hud.mcp_server import APP_MIME, APP_URI, KvCacheMcpAppServer
from kv_cache_hud.server import HudEngine
from kv_cache_hud.step_fsm import PHASE_TOOL, PHASE_UPLOAD_TTFB, StepLifecycleFSM
from kv_cache_hud.transcript_watcher import SessionLedger


class TestMcpPluginAndBloatShield(unittest.TestCase):
    def test_mcp_app_protocol_metadata_and_tools(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy_dir = root / "agy"
            (agy_dir / "brain").mkdir(parents=True)
            data_dir = root / "plugin_data"
            html_file = root / "app.html"
            html_file.write_text("<!DOCTYPE html><html><body>OK</body></html>", encoding="utf-8")

            engine = HudEngine(
                antigravity_dir=agy_dir,
                data_dir=data_dir,
                enable_os_toast=False,
                plugin_mode=True,
            )
            srv = KvCacheMcpAppServer(engine=engine, app_html_path=html_file)

            init_resp = srv.handle_jsonrpc(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
            )
            assert init_resp is not None
            self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
            self.assertIn("tools", init_resp["result"]["capabilities"])
            self.assertIn("resources", init_resp["result"]["capabilities"])

            tools_resp = srv.handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert tools_resp is not None
            tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
            self.assertIn("open_hud", tools)
            self.assertIn("get_cache_health", tools)

            open_meta = tools["open_hud"]["_meta"]
            self.assertEqual(open_meta["ui"]["resourceUri"], APP_URI)
            ep_types = {e["type"] for e in open_meta["com.google.antigravity/ui"]["entrypoints"]}
            self.assertEqual(ep_types, {"aux_pane", "global"})

            # App-only tools must stay hidden from model context.
            for app_tool in ("hud_poll_state", "hud_control", "hud_handoff", "hud_preflight"):
                self.assertEqual(tools[app_tool]["_meta"]["ui"]["visibility"], ["app"])

            res_read = srv.handle_jsonrpc(
                {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": APP_URI}}
            )
            assert res_read is not None
            content = res_read["result"]["contents"][0]
            self.assertEqual(content["mimeType"], APP_MIME)
            self.assertIn("<body>OK</body>", content["text"])

            # Entrypoint launch calls open_hud with empty args `{}`.
            open_res = srv.handle_jsonrpc(
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "open_hud", "arguments": {}}}
            )
            assert open_res is not None
            self.assertTrue(open_res["result"]["structuredContent"]["plugin_mode"])

            # Preflight save_rules persists Bloat Shield config cleanly.
            save_res = srv.handle_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "hud_preflight",
                        "arguments": {
                            "action": "save_rules",
                            "payload": {"bloat_shield_enabled": True, "bloat_file_kb_threshold": 64, "bloat_read_max_lines": 300},
                        },
                    },
                }
            )
            assert save_res is not None
            cfg = save_res["result"]["structuredContent"]["config"]
            self.assertEqual(cfg["bloat_file_kb_threshold"], 64)
            self.assertEqual(cfg["bloat_read_max_lines"], 300)

    def test_zero_port_hook_ipc_and_active_bloat_shield(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            big_file = root / "huge_log.txt"
            big_file.write_text("line of verbose log output\n" * 4500, encoding="utf-8")  # > 110 KB

            # Snapshot written by HudEngine feeds PreInvocation without HTTP port.
            write_hud_snapshot(data_dir, {"ts": time.time(), "tier_inline_hint": "💡 Gợi ý hạ tầng Hydrogen"})
            pre_out = process_antigravity_pre_invocation(
                {"lastUserInput": "Chạy test giúp mình", "modelName": "Gemini 4 Neon", "conversationId": "c1"},
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(pre_out["injectSteps"][0]["systemMessage"]["systemMessage"], "")
            self.assertIn("Hydrogen", pre_out["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

            # Active Bloat Shield caps unbounded read_file on large files.
            tailer = HookEventTailer(data_dir)
            tailer.poll(time.time())  # initialize offset

            pre_tool_out = process_antigravity_pre_tool(
                {
                    "conversationId": "c1",
                    "toolCall": {"id": "tc1", "name": "read_file", "args": {"Path": str(big_file)}},
                    "cwd": str(root),
                },
                data_dir=data_dir,
            )
            self.assertEqual(pre_tool_out["decision"], "allow")
            self.assertEqual(pre_tool_out["overwrite"], {"StartLine": 1, "EndLine": 450})

            # Bounded read_file passes without overwrite.
            bounded_out = process_antigravity_pre_tool(
                {
                    "conversationId": "c1",
                    "toolCall": {
                        "id": "tc2",
                        "name": "read_file",
                        "args": {"Path": str(big_file), "StartLine": 1, "EndLine": 100},
                    },
                    "cwd": str(root),
                },
                data_dir=data_dir,
            )
            self.assertEqual(bounded_out, {"decision": "allow"})

            # Hook events drive StepLifecycleFSM instantaneously.
            now = time.time()
            tailer.poll(now)
            self.assertEqual(len(tailer.bloat_shield_events), 1)
            sig = tailer.signals_for_session("c1")
            self.assertIn("read_file", sig["active_hook_tools"])

            fsm = StepLifecycleFSM()
            ledger = SessionLedger(session_id="c1", transcript_path=root / "t.jsonl")
            zero_net = {"delta_out_bytes": 0, "delta_in_bytes": 0, "delta_acked_bytes": 0}
            out1 = fsm.update(now, ledger, [], zero_net, {"active_tool_procs": []}, hook_signals=sig)
            self.assertEqual(out1["phase"], PHASE_TOOL)

            # PostToolUse transitions immediately from TOOL_LOCAL to UPLOAD_WAIT_TTFB.
            process_antigravity_post_tool(
                {"conversationId": "c1", "toolCall": {"id": "tc1", "name": "read_file"}, "stepIdx": 3},
                data_dir=data_dir,
            )
            process_antigravity_post_tool(
                {"conversationId": "c1", "toolCall": {"id": "tc2", "name": "read_file"}, "stepIdx": 4},
                data_dir=data_dir,
            )
            now2 = now + 0.25
            tailer.poll(now2)
            sig2 = tailer.signals_for_session("c1")
            out2 = fsm.update(now2, ledger, [], zero_net, {"active_tool_procs": []}, hook_signals=sig2)
            self.assertEqual(out2["phase"], PHASE_UPLOAD_TTFB)

            stop_out = process_antigravity_stop(
                {"conversationId": "c1", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True},
                data_dir=data_dir,
            )
            self.assertEqual(stop_out, {})

    def test_stdio_subprocess_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            html_file = root / "app.html"
            html_file.write_text("<!DOCTYPE html><html><body>MCP-STDIO-OK</body></html>", encoding="utf-8")

            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "kv_cache_hud.mcp_server",
                    "--data-dir",
                    str(root / "data"),
                    "--app-html",
                    str(html_file),
                    "--no-toast",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(Path(__file__).resolve().parent.parent),
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None
                reqs = [
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                    {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": APP_URI}},
                ]
                for r in reqs:
                    proc.stdin.write((json.dumps(r) + "\n").encode("utf-8"))
                proc.stdin.flush()
                proc.stdin.close()

                lines = [ln.decode("utf-8").strip() for ln in proc.stdout.readlines() if ln.strip()]
                replies = [json.loads(ln) for ln in lines]
                self.assertEqual([r["id"] for r in replies], [1, 2, 3])
                self.assertIn("MCP-STDIO-OK", replies[2]["result"]["contents"][0]["text"])
            finally:
                proc.kill()
                proc.wait(timeout=5)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
