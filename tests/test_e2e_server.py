import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

import aiohttp

from kv_cache_hud.__main__ import is_hud_instance_alive
from kv_cache_hud.config import default_antigravity_dir
from kv_cache_hud.server import HudEngine, start_hud_server
from kv_cache_hud.tray_icon import (
    NOTIFYICONDATAW,
    HudTrayIcon,
    default_icon_path,
    has_windows_shell_tray,
)


class TestE2EServer(unittest.TestCase):
    def test_live_http_and_websocket_pipeline(self) -> None:
        agy = default_antigravity_dir()
        if not (agy / "brain").exists():
            self.skipTest("Antigravity brain directory not present")

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                engine = HudEngine(
                    antigravity_dir=agy,
                    settings_path=tmp_dir / "_tmp_e2e_settings.json",
                    data_dir=tmp_dir,
                    enable_os_toast=False,
                )
                runner, port = await start_hud_server(engine, host="127.0.0.1", preferred_port=3385)
                base = f"http://127.0.0.1:{port}"
                try:
                    async with aiohttp.ClientSession() as client:
                        async with client.get(f"{base}/") as r:
                            self.assertEqual(r.status, 200)
                            html = await r.text()
                            self.assertIn("KenShield Defender", html)
                            self.assertIn("hud_logo.png", html)
                            self.assertIn("btnShutdownHud", html)

                        async with client.get(f"{base}/favicon.ico") as r:
                            self.assertEqual(r.status, 200)
                            ico_bytes = await r.read()
                            self.assertGreater(len(ico_bytes), 100)

                        async with client.get(f"{base}/api/state") as r:
                            self.assertEqual(r.status, 200)
                            state = await r.json()
                            self.assertIn("active_session", state)
                            self.assertIn("fsm", state)
                            self.assertIn("network", state)
                            self.assertIn("savings", state)
                            self.assertEqual(state["savings"]["run_live_steps"], 0)
                            self.assertLess(state["process"]["self_ram_mb"], 80.0)
                            act = state["active_session"]
                            self.assertIsNotNone(act)

                        self.assertTrue(await asyncio.to_thread(is_hud_instance_alive, "127.0.0.1", port))
                        self.assertFalse(await asyncio.to_thread(is_hud_instance_alive, "127.0.0.1", 3399))

                        async with client.post(
                            f"{base}/api/settings",
                            json={"guard_mode": "auto", "auto_guard_tokens": 50000, "sound_enabled": False},
                        ) as r:
                            self.assertEqual(r.status, 200)
                            sres = await r.json()
                            self.assertTrue(sres["ok"])
                            self.assertFalse(sres["settings"]["sound_enabled"])

                        async with client.post(
                            f"{base}/api/rename_session",
                            json={"session_id": act["session_id"], "alias": "Phiên Kiểm Thử E2E"},
                        ) as r:
                            self.assertEqual(r.status, 200)
                            rres = await r.json()
                            self.assertTrue(rres["ok"])

                        async with client.post(
                            f"{base}/api/select_session",
                            json={"session_id": act["session_id"], "auto_follow": True, "environment": "windows"},
                        ) as r:
                            self.assertEqual(r.status, 200)
                            selres = await r.json()
                            self.assertTrue(selres["ok"])

                        async with client.get(f"{base}/api/sessions") as r:
                            self.assertEqual(r.status, 200)
                            sess_data = await r.json()
                            self.assertGreater(len(sess_data["sessions"]), 0)

                        async with client.get(f"{base}/api/network_status") as r:
                            self.assertEqual(r.status, 200)
                            net_data = await r.json()
                            self.assertTrue(net_data["ok"])
                            self.assertIn("windows", net_data["keepalive"])

                        async with client.get(f"{base}/api/handoff?session_id={act['session_id']}&claim=1") as r:
                            self.assertEqual(r.status, 200)
                            hd = await r.json()
                            self.assertIn("Context Handoff", hd["markdown"])
                            self.assertIn("claimed_saved_tokens", hd)

                        async with client.post(f"{base}/api/reset_savings") as r:
                            self.assertEqual(r.status, 200)
                            rs = await r.json()
                            self.assertTrue(rs["ok"])
                            self.assertEqual(rs["savings"]["run_total_saved_tokens"], 0)
                            self.assertEqual(rs["savings"]["lifetime_saved_tokens"], 0)

                        async with client.get(f"{base}/api/export_json") as r:
                            self.assertEqual(r.status, 200)
                            exp = json.loads(await r.text())
                            self.assertIn("steps", exp)

                        async with client.post(f"{base}/api/test_alert") as r:
                            self.assertEqual(r.status, 200)
                            ta = await r.json()
                            self.assertTrue(ta["ok"])

                        async with client.post(
                            f"{base}/api/preflight_check",
                            json={"text": "Safe test prompt", "model_name": "claude-sonnet-4", "record_event": False},
                        ) as r:
                            self.assertEqual(r.status, 200)
                            pf_res = await r.json()
                            self.assertEqual(pf_res["decision"], "PASS")

                        async with client.get(f"{base}/api/customizations") as r:
                            self.assertEqual(r.status, 200)
                            c_res = await r.json()
                            self.assertTrue(c_res["ok"])
                            self.assertIn("hud_hook", c_res["customizations"])

                        async with client.ws_connect(f"ws://127.0.0.1:{port}/ws") as ws:
                            msgs = []
                            for _ in range(3):
                                msg = await asyncio.wait_for(ws.receive_str(), timeout=3.0)
                                msgs.append(json.loads(msg))
                            self.assertEqual(len(msgs), 3)
                            self.assertIn("fsm", msgs[-1])
                finally:
                    await runner.cleanup()

        asyncio.run(_run())

    def test_multi_session_scope_tag_and_delete_restore_api(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                agy = Path(tmp)
                for sid, cache_tok, fresh_tok in (("s-one", 20000, 5000), ("s-two", 30000, 10000)):
                    tpath = agy / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
                    tpath.parent.mkdir(parents=True, exist_ok=True)
                    tpath.write_text(
                        json.dumps(
                            {
                                "step_index": 1,
                                "type": "PLANNER_RESPONSE",
                                "status": "DONE",
                                "created_at": "2026-11-19T04:00:00Z",
                                "input_tokens": fresh_tok,
                                "cache_read_tokens": cache_tok,
                                "output_tokens": 500,
                            }
                        )
                        + "\n",
                        encoding="utf-8",
                    )

                settings_path = agy / "hud_settings.json"
                engine = HudEngine(antigravity_dir=agy, settings_path=settings_path, enable_os_toast=False)
                runner, port = await start_hud_server(engine, host="127.0.0.1", preferred_port=3387)
                base = f"http://127.0.0.1:{port}"
                try:
                    async with aiohttp.ClientSession() as client:
                        async with client.get(f"{base}/api/state") as r:
                            self.assertEqual(r.status, 200)
                            st = await r.json()
                            self.assertEqual(st["settings"]["view_scope"], "parallel")
                            self.assertEqual(st["scope_summary"]["session_count"], 2)
                            self.assertEqual(st["scope_summary"]["total_cache_read"], 50000)
                            self.assertEqual(st["scope_summary"]["total_fresh_input"], 15000)

                        async with client.post(
                            f"{base}/api/session_tag",
                            json={"session_id": "s-one", "tag": "Đang test"},
                        ) as r:
                            self.assertEqual(r.status, 200)
                            tres = await r.json()
                            self.assertEqual(tres["tag"], "Đang test")

                        async with client.post(
                            f"{base}/api/delete_sessions",
                            json={"session_ids": ["s-two"], "mode": "hide"},
                        ) as r:
                            self.assertEqual(r.status, 200)
                            dres = await r.json()
                            self.assertEqual(dres["deleted_ids"], ["s-two"])
                            self.assertEqual(dres["hidden_count"], 1)

                        async with client.get(f"{base}/api/state") as r:
                            st2 = await r.json()
                            self.assertEqual(len(st2["sessions"]), 1)
                            self.assertEqual(st2["hidden_count"], 1)

                        async with client.post(f"{base}/api/restore_hidden_sessions", json={}) as r:
                            self.assertEqual(r.status, 200)
                            rres = await r.json()
                            self.assertEqual(rres["restored_ids"], ["s-two"])
                            self.assertEqual(rres["hidden_count"], 0)
                finally:
                    await runner.cleanup()

        asyncio.run(_run())

    def test_shutdown_api_and_win32_tray_lifecycle(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                agy = Path(tmp)
                shutdown_triggered = asyncio.Event()
                engine = HudEngine(
                    antigravity_dir=agy,
                    settings_path=agy / "hud_settings.json",
                    enable_os_toast=False,
                )
                runner, port = await start_hud_server(
                    engine,
                    host="127.0.0.1",
                    preferred_port=3388,
                    on_shutdown=shutdown_triggered.set,
                )
                base = f"http://127.0.0.1:{port}"
                try:
                    async with aiohttp.ClientSession() as client:
                        async with client.post(f"{base}/api/shutdown") as r:
                            self.assertEqual(r.status, 200)
                            body = await r.json()
                            self.assertTrue(body["ok"])
                            self.assertTrue(body["shutting_down"])
                    await asyncio.wait_for(shutdown_triggered.wait(), timeout=2.0)
                    self.assertTrue(shutdown_triggered.is_set())
                finally:
                    await runner.cleanup()

        asyncio.run(_run())

        self.assertTrue(default_icon_path().exists())
        if sys.platform == "win32":
            import ctypes

            expected_nid_size = 976 if ctypes.sizeof(ctypes.c_void_p) == 8 else 956
            self.assertEqual(ctypes.sizeof(NOTIFYICONDATAW), expected_nid_size)

            tray = HudTrayIcon(url="http://127.0.0.1:3388", mode_label="TEST")
            started = tray.start(timeout=2.0)
            self.assertTrue(tray.is_running)
            if has_windows_shell_tray():
                self.assertTrue(started)
                self.assertTrue(tray.is_icon_registered)
            tray.stop(timeout=2.0)
            self.assertFalse(tray.is_running)


if __name__ == "__main__":
    unittest.main()
