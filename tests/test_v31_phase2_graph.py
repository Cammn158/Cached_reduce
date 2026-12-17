from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from install_plugin import install_plugin
from kv_cache_hud.code_graph import build_or_update_graph, query_graph_impact, render_graph_map
from kv_cache_hud.mcp_server import KvCacheMcpAppServer
from kv_cache_hud.prompt_compiler import compile_prompt
from kv_cache_hud.server import HudEngine


class TestPhase2CodeGraph(unittest.TestCase):
    def _create_sample_repo(self, root: Path) -> Path:
        ws = root / "sample_repo"
        (ws / "pkg").mkdir(parents=True)
        (ws / "tests").mkdir(parents=True)
        (ws / "web").mkdir(parents=True)

        (ws / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (ws / "pkg" / "core.py").write_text(
            "def compute_score(x: int) -> int:\n    return x * 2\n",
            encoding="utf-8",
        )
        (ws / "pkg" / "service.py").write_text(
            "from .core import compute_score\n\ndef run_pipeline(v: int) -> int:\n    return compute_score(v) + 1\n",
            encoding="utf-8",
        )
        (ws / "pkg" / "api.py").write_text(
            "from pkg.service import run_pipeline\n\ndef handle_req() -> int:\n    return run_pipeline(5)\n",
            encoding="utf-8",
        )
        (ws / "tests" / "test_service.py").write_text(
            "from pkg.service import run_pipeline\n\ndef test_run():\n    assert run_pipeline(3) == 7\n",
            encoding="utf-8",
        )
        (ws / "web" / "utils.ts").write_text(
            "export function formatTok(n: number) { return `${n}k`; }\n",
            encoding="utf-8",
        )
        (ws / "web" / "app.ts").write_text(
            "import { formatTok } from './utils';\nexport function renderCard() { return formatTok(10); }\n",
            encoding="utf-8",
        )
        return ws

    def test_incremental_graph_and_god_nodes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = self._create_sample_repo(root)
            data_dir = root / "data"

            g1 = build_or_update_graph(ws, data_dir=data_dir)
            self.assertTrue(g1["ok"])
            self.assertEqual(g1["reused_cached_files"], 0)
            self.assertGreaterEqual(g1["reparsed_files"], 6)

            # Second run must reuse cached entries without re-parsing.
            g2 = build_or_update_graph(ws, data_dir=data_dir)
            self.assertEqual(g2["reparsed_files"], 0)
            self.assertEqual(g2["reused_cached_files"], g1["file_count"])

            gmap = render_graph_map(ws, data_dir=data_dir)
            self.assertTrue(gmap["ok"])
            self.assertIn("Module Clusters", gmap["text"])
            self.assertIn("pkg/service.py", gmap["text"])

    def test_graph_impact_traces_callers_hops_and_related_tests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = self._create_sample_repo(root)
            data_dir = root / "data"

            imp_sym = query_graph_impact(ws, "compute_score", data_dir=data_dir, max_hops=2)
            self.assertTrue(imp_sym["ok"])
            self.assertEqual(imp_sym["matched_file"], "pkg/core.py")
            dep_files = {d["file"] for d in imp_sym["dependents"]}
            self.assertIn("pkg/service.py", dep_files)
            self.assertIn("pkg/api.py", dep_files)
            self.assertIn("tests/test_service.py", imp_sym["related_tests"])
            self.assertTrue(any(c["file"] == "pkg/service.py" for c in imp_sym["symbol_callers"]))

            # TypeScript relative import impact check.
            imp_ts = query_graph_impact(ws, "formatTok", data_dir=data_dir, max_hops=1)
            self.assertTrue(imp_ts["ok"])
            self.assertEqual(imp_ts["matched_file"], "web/utils.ts")
            self.assertTrue(any(d["file"] == "web/app.ts" for d in imp_ts["dependents"]))

    def test_mcp_graph_tools_and_prompt_compiler_attach_impact(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = self._create_sample_repo(root)
            agy = root / "agy"
            (agy / "brain").mkdir(parents=True)
            html_file = root / "app.html"
            html_file.write_text("<html></html>", encoding="utf-8")

            engine = HudEngine(antigravity_dir=agy, data_dir=root / "data", plugin_mode=True, enable_os_toast=False)
            srv = KvCacheMcpAppServer(engine=engine, app_html_path=html_file)

            m_res = srv.call_tool("graph_map", {"workspace_path": str(ws)})
            self.assertFalse(m_res.get("isError", False))
            self.assertIn("Code Graph Map", m_res["content"][0]["text"])

            i_res = srv.call_tool("graph_impact", {"workspace_path": str(ws), "target": "pkg/core.py"})
            self.assertFalse(i_res.get("isError", False))
            self.assertIn("tests/test_service.py", i_res["content"][0]["text"])

            compiled = compile_prompt(
                draft="Refactor compute_score safely",
                workspace_path=str(ws),
                attach_git_status=False,
                attach_symbols=True,
                target_files=[str(ws / "pkg" / "core.py")],
                data_dir=root / "data",
            )
            self.assertTrue(compiled["ok"])
            self.assertIn("Impact callers", compiled["compiled_prompt"])
            self.assertIn("tests/test_service.py", compiled["compiled_prompt"])

    def test_install_plugin_includes_debugging_lite_skill(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_html = root / "app.html"
            fake_html.write_text("<!doctype html><html><body>OK</body></html>", encoding="utf-8")
            dest = root / "plugin_out"
            install_plugin(target_dir=dest, app_html_path=fake_html)
            dbg_skill = dest / "skills" / "systematic-debugging-lite" / "SKILL.md"
            self.assertTrue(dbg_skill.is_file())
            txt = dbg_skill.read_text(encoding="utf-8")
            self.assertIn("graph_impact", txt)
            ops_txt = (dest / "skills" / "kv-cache-ops" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("promptlab", ops_txt)
            self.assertIn("graph_map", ops_txt)


if __name__ == "__main__":
    unittest.main()
