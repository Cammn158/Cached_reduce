from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from install_plugin import install_plugin
from kv_cache_hud.analytics import compute_context_hygiene
from kv_cache_hud.ast_reader import build_repo_skeleton, code_outline, read_symbol
from kv_cache_hud.hook_gate import (
    process_antigravity_post_tool,
    process_antigravity_session_start,
    process_antigravity_stop,
)
from kv_cache_hud.mcp_server import KvCacheMcpAppServer
from kv_cache_hud.preflight_filter import PreflightFilter
from kv_cache_hud.server import HudEngine
from kv_cache_hud.transcript_watcher import SessionLedger, StepRecord


class TestKenShieldSprint2(unittest.TestCase):
    def test_ast_reader_python_cpp_markdown_and_symbol_slice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            py_file = root / "engine.py"
            py_file.write_text(
                "import os\n"
                "from pathlib import Path\n\n"
                "class Controller:\n"
                "    def start(self, port: int) -> bool:\n"
                "        return port > 0\n\n"
                "    def stop(self) -> None:\n"
                "        pass\n\n"
                "def helper(x: int) -> int:\n"
                "    return x * 2\n",
                encoding="utf-8",
            )
            out_py = code_outline(py_file)
            self.assertTrue(out_py["ok"])
            names = [s["qualified_name"] for s in out_py["symbols"]]
            self.assertEqual(names, ["Controller", "Controller.start", "Controller.stop", "helper"])

            sym = read_symbol(py_file, "Controller.start", include_imports=True)
            self.assertTrue(sym["ok"])
            self.assertIn("import os", sym["text"])
            self.assertIn("return port > 0", sym["text"])
            self.assertNotIn("def helper", sym["text"])

            cpp_file = root / "sensor.cpp"
            cpp_file.write_text(
                "#include <stdint.h>\n\n"
                "struct Reading {\n"
                "    int raw;\n"
                "};\n\n"
                "int calibrate_sensor(int offset) {\n"
                "    return offset + 42;\n"
                "}\n",
                encoding="utf-8",
            )
            out_cpp = code_outline(cpp_file)
            self.assertTrue(out_cpp["ok"])
            cpp_names = [s["name"] for s in out_cpp["symbols"]]
            self.assertIn("Reading", cpp_names)
            self.assertIn("calibrate_sensor", cpp_names)

            sym_cpp = read_symbol(cpp_file, "calibrate_sensor")
            self.assertTrue(sym_cpp["ok"])
            self.assertIn("#include <stdint.h>", sym_cpp["text"])
            self.assertIn("return offset + 42;", sym_cpp["text"])

            md_file = root / "guide.md"
            md_file.write_text("# Top\nintro\n## Section A\nbody a\n## Section B\nbody b\n", encoding="utf-8")
            out_md = code_outline(md_file)
            self.assertEqual([s["name"] for s in out_md["symbols"]], ["Top", "Section A", "Section B"])

    def test_mcp_exposes_exactly_four_model_visible_tools_and_executes_ast_tools(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy = root / "agy"
            (agy / "brain").mkdir(parents=True)
            html_file = root / "app.html"
            html_file.write_text("<!DOCTYPE html><html><body>OK</body></html>", encoding="utf-8")
            src_file = root / "sample.py"
            src_file.write_text("def greet(name):\n    return f'hi {name}'\n", encoding="utf-8")

            engine = HudEngine(antigravity_dir=agy, data_dir=root / "data", enable_os_toast=False, plugin_mode=True)
            srv = KvCacheMcpAppServer(engine=engine, app_html_path=html_file, allowed_roots=[root])

            tools_resp = srv.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert tools_resp is not None
            visible_to_model = [
                t["name"]
                for t in tools_resp["result"]["tools"]
                if (t.get("_meta") or {}).get("ui", {}).get("visibility") != ["app"]
            ]
            self.assertEqual(
                set(visible_to_model),
                {"open_hud", "get_cache_health", "code_outline", "read_symbol", "graph_map", "graph_impact"},
            )

            ol = srv.handle_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "code_outline", "arguments": {"path": str(src_file)}},
                }
            )
            assert ol is not None
            self.assertIn("def greet(name)", ol["result"]["content"][0]["text"])

            rs = srv.handle_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "read_symbol", "arguments": {"path": str(src_file), "symbol": "greet"}},
                }
            )
            assert rs is not None
            self.assertIn("return f'hi {name}'", rs["result"]["content"][0]["text"])

    def test_session_start_injects_static_repo_skeleton_skipping_noise(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "my_esp_app"
            (ws / "src").mkdir(parents=True)
            (ws / "node_modules" / "pkg").mkdir(parents=True)
            (ws / ".git").mkdir(parents=True)
            (ws / "platformio.ini").write_text("[env:esp32]\n", encoding="utf-8")
            (ws / "src" / "main.cpp").write_text("void setup() {}\n", encoding="utf-8")
            (ws / "node_modules" / "pkg" / "junk.js").write_text("x=1\n", encoding="utf-8")

            skel = build_repo_skeleton(ws)
            self.assertTrue(skel["ok"])
            self.assertIn("Embedded/ESP", skel["text"])
            self.assertIn("main.cpp", skel["text"])
            self.assertNotIn("node_modules", skel["text"])
            self.assertNotIn(".git", skel["text"])

            out = process_antigravity_session_start(
                {"conversationId": "c-start", "workspacePaths": [str(ws)]},
                data_dir=root / "data",
            )
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Static Workspace Skeleton", msg)
            self.assertIn("code_outline", msg)

    def test_stop_verification_gate_strict_continue_once_and_pass_after_tests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            code_file = root / "app.py"
            code_file.write_text("x = 1\n", encoding="utf-8")

            pf = PreflightFilter(config_path=data_dir / "filter_rules.json", log_path=data_dir / "filter_events.jsonl")
            pf.save_config({"stop_verify_strict_continue": True})

            # Edit code without running tests -> Stop requests continuation once.
            process_antigravity_post_tool(
                {
                    "conversationId": "c-ver",
                    "stepIdx": 2,
                    "toolCall": {"id": "e1", "name": "edit_file", "args": {"Path": str(code_file)}},
                },
                data_dir=data_dir,
            )
            stop1 = process_antigravity_stop(
                {"conversationId": "c-ver", "terminationReason": "NO_TOOL_CALL", "continuationActive": False},
                data_dir=data_dir,
            )
            self.assertEqual(stop1.get("decision"), "continue")
            self.assertIn("app.py", stop1.get("reason", ""))

            # Even if edited again while continuationActive=True, Stop never loops a second time.
            process_antigravity_post_tool(
                {
                    "conversationId": "c-ver",
                    "stepIdx": 3,
                    "toolCall": {"id": "e2", "name": "edit_file", "args": {"Path": str(code_file)}},
                },
                data_dir=data_dir,
            )
            stop_cont = process_antigravity_stop(
                {"conversationId": "c-ver", "terminationReason": "NO_TOOL_CALL", "continuationActive": True},
                data_dir=data_dir,
            )
            self.assertEqual(stop_cont, {})

            # Edit followed by passing pytest allows clean stop.
            process_antigravity_post_tool(
                {
                    "conversationId": "c-ver",
                    "stepIdx": 4,
                    "toolCall": {"id": "e3", "name": "edit_file", "args": {"Path": str(code_file)}},
                },
                data_dir=data_dir,
            )
            process_antigravity_post_tool(
                {
                    "conversationId": "c-ver",
                    "stepIdx": 5,
                    "toolCall": {"id": "cmd1", "name": "run_command", "args": {"CommandLine": "pytest -q"}},
                    "error": "",
                },
                data_dir=data_dir,
            )
            stop_ok = process_antigravity_stop(
                {"conversationId": "c-ver", "terminationReason": "NO_TOOL_CALL", "continuationActive": False},
                data_dir=data_dir,
            )
            self.assertEqual(stop_ok, {})

    def test_context_hygiene_score_detects_clean_vs_rotting(self) -> None:
        now = time.time()
        clean_ledger = SessionLedger(session_id="s-clean", transcript_path=Path("a.jsonl"))
        clean_ledger.steps.append(
            StepRecord(
                step_index=1, llm_step_num=1, created_at="", timestamp=now,
                input_tokens=3000, cache_read_tokens=20000, output_tokens=200,
                context_tokens=23000, cache_ratio=0.87, fresh_ratio=0.13,
                delta_context=3000, is_bloat=False, is_cache_miss=False,
                miss_reason="", model="G4 Neon", model_changed=False, gap_seconds=5.0,
            )
        )
        clean = compute_context_hygiene(clean_ledger)
        self.assertGreaterEqual(clean["score"], 85)
        self.assertEqual(clean["grade"], "CLEAN")
        self.assertFalse(clean["rot_warning"])

        rot_ledger = SessionLedger(session_id="s-rot", transcript_path=Path("b.jsonl"), cache_miss_count=3)
        for i in range(4):
            rot_ledger.steps.append(
                StepRecord(
                    step_index=i + 1, llm_step_num=i + 1, created_at="", timestamp=now + i,
                    input_tokens=45000, cache_read_tokens=10000, output_tokens=500,
                    context_tokens=260000, cache_ratio=0.2, fresh_ratio=0.8,
                    delta_context=45000, is_bloat=True, is_cache_miss=(i > 0),
                    miss_reason="TTL_TIMEOUT", model="G4 Neon", model_changed=False, gap_seconds=310.0,
                )
            )
        rot = compute_context_hygiene(rot_ledger, doom_loop_breaks=2, dup_read_blocks=2)
        self.assertLess(rot["score"], 40)
        self.assertEqual(rot["grade"], "ROTTING")
        self.assertTrue(rot["rot_warning"])

    def test_install_plugin_wires_session_start_hook(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_html = root / "app.html"
            fake_html.write_text("<!doctype html><html><body>OK</body></html>", encoding="utf-8")
            out_dir = install_plugin(target_dir=root / "kv-cache-hud", app_html_path=fake_html)
            hooks = json.loads((out_dir / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("SessionStart", hooks["kv-cache-hud-guard"])


if __name__ == "__main__":
    unittest.main()
