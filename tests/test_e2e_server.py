import json
import tempfile
import unittest
from pathlib import Path

from kv_cache_hud import __version__
from kv_cache_hud.mcp_server import KvCacheMcpAppServer
from kv_cache_hud.server import HudEngine


def _seed_transcript(agy_dir: Path, sid: str, records: list[dict]) -> Path:
    tpath = agy_dir / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    with tpath.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return tpath


class TestE2EMcpEngine(unittest.TestCase):
    def test_engine_and_mcp_control_pipeline_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agy = root / "agy"
            data_dir = root / "plugin_data"
            html_file = root / "app.html"
            html_file.write_text("<!doctype html><html><body>KenShield Defender</body></html>", encoding="utf-8")

            _seed_transcript(
                agy,
                "sess-e2e-main",
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-11-19T04:00:00Z",
                        "content": "<USER_REQUEST>\nAudit KV cache pipeline\n</USER_REQUEST>",
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-11-19T04:00:10Z",
                        "input_tokens": 12000,
                        "cache_read_tokens": 38000,
                        "output_tokens": 600,
                        "tool_calls": [{"name": "read_file", "args": {"Path": "d:/demo/app.py"}}],
                    },
                ],
            )

            engine = HudEngine(
                antigravity_dir=agy,
                settings_path=data_dir / "hud_settings.json",
                data_dir=data_dir,
                enable_os_toast=False,
                plugin_mode=True,
            )
            srv = KvCacheMcpAppServer(engine=engine, app_html_path=html_file)

            init_resp = srv.handle_jsonrpc(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
            )
            assert init_resp is not None
            self.assertEqual(init_resp["result"]["serverInfo"]["version"], __version__)

            poll_res = srv.call_tool("hud_poll_state", {"include_miss_reasons": True})
            state = poll_res["structuredContent"]
            self.assertIn("active_session", state)
            self.assertIn("fsm", state)
            self.assertIn("network", state)
            self.assertIn("savings", state)
            self.assertEqual(state["savings"]["run_live_steps"], 0)
            self.assertTrue(state["plugin_mode"])
            act = state["active_session"]
            self.assertIsNotNone(act)
            self.assertEqual(act["session_id"], "sess-e2e-main")

            sres = srv.call_tool(
                "hud_control",
                {
                    "action": "update_settings",
                    "payload": {"guard_mode": "auto", "auto_guard_tokens": 50000, "sound_enabled": False},
                },
            )["structuredContent"]
            self.assertTrue(sres["ok"])
            self.assertFalse(sres["settings"]["sound_enabled"])

            rres = srv.call_tool(
                "hud_control",
                {"action": "rename_session", "payload": {"session_id": act["session_id"], "alias": "Phiên Kiểm Thử E2E"}},
            )["structuredContent"]
            self.assertTrue(rres["ok"])

            selres = srv.call_tool(
                "hud_control",
                {
                    "action": "select_session",
                    "payload": {"session_id": act["session_id"], "auto_follow": True, "environment": "windows"},
                },
            )["structuredContent"]
            self.assertTrue(selres["ok"])

            sess_data = srv.call_tool("hud_control", {"action": "sessions_summary"})["structuredContent"]
            self.assertEqual(len(sess_data["sessions"]), 1)

            net_data = srv.call_tool("hud_control", {"action": "network_status"})["structuredContent"]
            self.assertTrue(net_data["ok"])
            self.assertIn("windows", net_data["keepalive"])

            hd = srv.call_tool(
                "hud_handoff",
                {"session_id": act["session_id"], "claim": True},
            )["structuredContent"]
            self.assertTrue(hd["ok"])
            self.assertIn("Context Handoff", hd["markdown"])
            self.assertIn("claimed_saved_tokens", hd)

            rs = srv.call_tool("hud_control", {"action": "reset_savings"})["structuredContent"]
            self.assertTrue(rs["ok"])
            self.assertEqual(rs["savings"]["run_total_saved_tokens"], 0)
            self.assertEqual(rs["savings"]["lifetime_saved_tokens"], 0)

            exp_res = srv.call_tool(
                "hud_control",
                {"action": "export_json", "payload": {"session_id": act["session_id"]}},
            )["structuredContent"]
            self.assertTrue(exp_res["ok"])
            exp = json.loads(exp_res["json_text"])
            self.assertIn("steps", exp)
            self.assertEqual(len(exp["steps"]), 1)

            ta = srv.call_tool("hud_control", {"action": "test_alert"})["structuredContent"]
            self.assertTrue(ta["ok"])

            pf_res = srv.call_tool(
                "hud_preflight",
                {
                    "action": "check",
                    "payload": {"text": "Safe test prompt", "model_name": "claude-sonnet-4", "record_event": False},
                },
            )["structuredContent"]
            self.assertEqual(pf_res["decision"], "PASS")

            c_res = srv.call_tool("hud_control", {"action": "rescan_customizations"})["structuredContent"]
            self.assertTrue(c_res["ok"])
            self.assertIn("hud_hook", c_res["customizations"])

    def test_multi_session_scope_tag_and_delete_restore_via_mcp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agy = root / "agy"
            data_dir = root / "data"
            html_file = root / "app.html"
            html_file.write_text("<!doctype html><html><body>OK</body></html>", encoding="utf-8")

            for sid, cache_tok, fresh_tok in (("s-one", 20000, 5000), ("s-two", 30000, 10000)):
                _seed_transcript(
                    agy,
                    sid,
                    [
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": "2026-11-19T04:00:00Z",
                            "input_tokens": fresh_tok,
                            "cache_read_tokens": cache_tok,
                            "output_tokens": 500,
                        }
                    ],
                )

            engine = HudEngine(
                antigravity_dir=agy,
                settings_path=data_dir / "hud_settings.json",
                data_dir=data_dir,
                enable_os_toast=False,
                plugin_mode=True,
            )
            srv = KvCacheMcpAppServer(engine=engine, app_html_path=html_file)

            st = srv.call_tool("hud_poll_state", {})["structuredContent"]
            self.assertEqual(st["settings"]["view_scope"], "parallel")
            self.assertEqual(st["scope_summary"]["session_count"], 2)
            self.assertEqual(st["scope_summary"]["total_cache_read"], 50000)
            self.assertEqual(st["scope_summary"]["total_fresh_input"], 15000)

            tres = srv.call_tool(
                "hud_control",
                {"action": "session_tag", "payload": {"session_id": "s-one", "tag": "Đang test"}},
            )["structuredContent"]
            self.assertTrue(tres["ok"])
            self.assertEqual(engine.settings.session_tags["s-one"], "Đang test")

            dres = srv.call_tool(
                "hud_control",
                {"action": "delete_sessions", "payload": {"session_ids": ["s-two"], "mode": "hide"}},
            )["structuredContent"]
            self.assertEqual(dres["deleted_ids"], ["s-two"])
            self.assertEqual(dres["hidden_count"], 1)

            st2 = srv.call_tool("hud_poll_state", {})["structuredContent"]
            self.assertEqual(len(st2["sessions"]), 1)
            self.assertEqual(st2["hidden_count"], 1)

            rres = srv.call_tool(
                "hud_control",
                {"action": "restore_hidden_sessions", "payload": {}},
            )["structuredContent"]
            self.assertEqual(rres["restored_ids"], ["s-two"])
            self.assertEqual(rres["hidden_count"], 0)


if __name__ == "__main__":
    unittest.main()
