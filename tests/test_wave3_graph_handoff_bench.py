import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from benchmarks.run_benchmarks import run_all_benchmarks
from kv_cache_hud.ast_reader import MAX_AST_READ_BYTES, code_outline, read_symbol
from kv_cache_hud.code_graph import _discover_code_files, build_or_update_graph, query_graph_impact
from kv_cache_hud.handoff_builder import (
    _parse_git_status_line,
    build_handoff_prompt,
    collect_checklist_snapshot,
    collect_failed_attempts,
    collect_session_intent,
)
from kv_cache_hud.transcript_watcher import SessionLedger, StepRecord


class TestWave3AstReaderAndCodeGraph(unittest.TestCase):
    def test_ast_reader_size_cap_decorators_markdown_fence_templates_and_multiline_imports(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Oversized file (>2 MiB) refused cleanly before reading
            huge = root / "huge.py"
            huge.write_bytes(b"x = 1\n" * ((MAX_AST_READ_BYTES // 6) + 50))
            ol_huge = code_outline(huge)
            self.assertFalse(ol_huge["ok"])
            self.assertEqual(ol_huge["reason"], "oversized")
            rs_huge = read_symbol(huge, "x")
            self.assertFalse(rs_huge["ok"])
            self.assertEqual(rs_huge["reason"], "oversized")

            # 2. Python decorators + multi-line imports included in read_symbol
            py_f = root / "mod.py"
            py_f.write_text(
                "from pkg.alpha import (\n"
                "    one,\n"
                "    two,\n"
                ")\n\n"
                "def deco(fn):\n"
                "    return fn\n\n"
                "@deco\n"
                "def target_fn(x: int) -> int:\n"
                "    return x + one() + two()\n",
                encoding="utf-8",
            )
            sym_res = read_symbol(py_f, "target_fn")
            self.assertTrue(sym_res["ok"])
            self.assertIn("@deco", sym_res["text"])
            self.assertIn("two,", sym_res["text"])

            # 3. Markdown fenced code blocks (# inside python block ignored)
            md_f = root / "notes.md"
            md_f.write_text(
                "# Top Title\n"
                "```python\n"
                "# comment inside fence should not be a heading\n"
                "print(1)\n"
                "```\n"
                "## Real Sub\n"
                "Body\n",
                encoding="utf-8",
            )
            ol_md = code_outline(md_f)
            names = [s["name"] for s in ol_md["symbols"]]
            self.assertEqual(names, ["Top Title", "Real Sub"])

            # 4. JS/TS template literal ${...} and /* */ block comments do not confuse brace end
            ts_f = root / "view.ts"
            ts_f.write_text(
                "/* class FakeCommentClass { ignored() {} } */\n"
                "export const renderBox = (x: number) => {\n"
                "  /* } fake closing brace inside block comment */\n"
                "  const s = `val=${x > 0 ? `{ok}` : 'no'}`;\n"
                "  return s;\n"
                "};\n"
                "export function afterFn<T>(v: T): T { return v; }\n",
                encoding="utf-8",
            )
            ol_ts = code_outline(ts_f)
            ts_names = [s["name"] for s in ol_ts["symbols"]]
            self.assertNotIn("FakeCommentClass", ts_names)
            self.assertIn("renderBox", ts_names)
            self.assertIn("afterFn", ts_names)
            rb = read_symbol(ts_f, "renderBox")
            self.assertTrue(rb["ok"])
            self.assertIn("return s;", rb["text"])

            # 5. Truncated vs not_found distinction
            ol_trunc = code_outline(ts_f, max_symbols=1)
            self.assertTrue(ol_trunc["truncated"])
            miss = read_symbol(ts_f, "does_not_exist")
            self.assertFalse(miss["ok"])
            self.assertEqual(miss["reason"], "not_found")

    def test_code_graph_coverage_provenance_same_stem_multidef_and_symlink_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo"
            data_dir = root / "data"
            (ws / "pkg").mkdir(parents=True)
            (ws / "csrc").mkdir(parents=True)
            (ws / "goapp").mkdir(parents=True)
            (ws / "cs").mkdir(parents=True)

            # Root test file must be flagged is_test=True
            (ws / "test_root.py").write_text(
                "from pkg.worker import do_work\ndef test_w():\n    return do_work()\n",
                encoding="utf-8",
            )
            # TYPE_CHECKING + lazy local import via ast.walk
            (ws / "pkg" / "__init__.py").write_text("", encoding="utf-8")
            (ws / "pkg" / "worker.py").write_text(
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n"
                "    from .mod import helper_a\n\n"
                "def do_work():\n"
                "    return helper_a()\n",
                encoding="utf-8",
            )
            # Same stem mod.py vs mod/__init__.py + broken syntax file (parse_failed)
            (ws / "pkg" / "mod.py").write_text("def helper_a():\n    return 1\n", encoding="utf-8")
            (ws / "pkg" / "mod_pkg").mkdir()
            (ws / "pkg" / "mod_pkg" / "__init__.py").write_text("def shared_op():\n    return 2\n", encoding="utf-8")
            (ws / "pkg" / "caller2.py").write_text("def shared_op():\n    return 3\n", encoding="utf-8")
            (ws / "pkg" / "unimported_caller.py").write_text(
                "def unique_name_target():\n    return 9\n", encoding="utf-8"
            )
            (ws / "pkg" / "caller_only_by_name.py").write_text(
                "def invoke():\n    return unique_name_target()\n", encoding="utf-8"
            )

            # C/C++ foo.h vs foo.c stem collision
            (ws / "csrc" / "foo.h").write_text("int foo_api(int x);\n", encoding="utf-8")
            (ws / "csrc" / "foo.c").write_text('#include "foo.h"\nint foo_api(int x) { return x; }\n', encoding="utf-8")

            # Go string literal inside function must NOT produce false import edge
            (ws / "goapp" / "main.go").write_text(
                'package main\nimport "fmt"\nfunc main() { s := "pkg/worker"; fmt.Println(s) }\n',
                encoding="utf-8",
            )

            # C# using import
            (ws / "cs" / "Core" / "Engine.cs").parent.mkdir(parents=True)
            (ws / "cs" / "Core" / "Engine.cs").write_text("namespace MyApp.Core { public class Engine {} }\n", encoding="utf-8")
            (ws / "cs" / "App.cs").write_text("using MyApp.Core;\npublic class App {}\n", encoding="utf-8")

            g = build_or_update_graph(ws, data_dir=data_dir)
            self.assertTrue(g["ok"])
            self.assertIn("coverage", g)
            self.assertTrue(g["files"]["test_root.py"]["is_test"])
            self.assertIn("pkg/mod.py", g["file_imports"]["pkg/worker.py"])
            self.assertIn("csrc/foo.h", g["file_imports"]["csrc/foo.c"])
            self.assertEqual(g["file_imports"].get("goapp/main.go", []), [])
            self.assertIn("cs/Core/Engine.cs", g["file_imports"]["cs/App.cs"])

            # Unverified name_match call must stay in symbol_callers with confidence, NEVER pollute file_imports!
            self.assertNotIn(
                "pkg/unimported_caller.py",
                g["file_imports"].get("pkg/caller_only_by_name.py", []),
            )
            uc = g["symbol_callers"].get("pkg/unimported_caller.py::unique_name_target") or []
            self.assertEqual(len(uc), 1)
            self.assertEqual(uc[0]["confidence"], "name_match_heuristic")

            # Multi-definition symbol query gathers all matching files
            imp_multi = query_graph_impact(ws, "shared_op", data_dir=data_dir)
            self.assertTrue(imp_multi["ok"])
            self.assertEqual(len(imp_multi["matched_symbols"]), 2)

            # Partial scan (max_files=2) must NOT poison persisted cache and must avoid "Isolated leaf node" on truncated scan.
            g_partial = build_or_update_graph(ws, data_dir=data_dir, max_files=2)
            self.assertTrue(g_partial["coverage"]["limit_truncated"])
            g_after_full = build_or_update_graph(ws, data_dir=data_dir)
            self.assertEqual(g_after_full["file_count"], g["file_count"])

            # Symlink cycle protection via mocked (dev, ino) collision on Windows without admin symlink privs
            fake_inode = type("FakeStat", (), {"st_dev": 99, "st_ino": 12345, "st_size": 100})()
            real_stat = Path.stat

            def _loop_stat(p_self: Path, *args, **kwargs):
                if p_self.name == "pkg":
                    return root.stat()  # collides with root's (dev, ino) when ino != 0
                return real_stat(p_self, *args, **kwargs)

            with mock.patch.object(Path, "stat", _loop_stat):
                discovered, _ = _discover_code_files(ws, max_files=50)
                self.assertIsInstance(discovered, list)

            # Incomplete coverage due to parse_failed suppresses "Isolated leaf node" claim
            ws_broken = root / "broken_ws"
            ws_broken.mkdir()
            (ws_broken / "leaf.py").write_text("def lone_fn():\n    return 1\n", encoding="utf-8")
            (ws_broken / "bad.py").write_text("def broken(:\n", encoding="utf-8")
            imp_inc = query_graph_impact(ws_broken, "leaf.py", data_dir=data_dir)
            self.assertNotIn("Isolated leaf node", imp_inc["text"])
            self.assertIn("Scan incomplete", imp_inc["text"])


class TestWave3HandoffAndBenchmarks(unittest.TestCase):
    def test_handoff_intent_git_staged_rename_checklists_and_resolved_failures(self) -> None:
        self.assertEqual(_parse_git_status_line(" M pkg/core.py"), (" M", "pkg/core.py"))
        self.assertEqual(_parse_git_status_line("R  old.py -> new_name.py"), ("R ", "new_name.py"))
        self.assertEqual(_parse_git_status_line('?? "dir/file with spaces.py"'), ("??", "dir/file with spaces.py"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo"
            ws.mkdir()
            subprocess.run(["git", "init"], cwd=str(ws), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "W3"], cwd=str(ws), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "w3@local"], cwd=str(ws), capture_output=True, check=True)
            (ws / "calc.py").write_text("def stay():\n    return 1\n\ndef edited_target():\n    return 2\n", encoding="utf-8")
            (ws / "staged_mod.py").write_text("def sfn():\n    return 3\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(ws), capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(ws), capture_output=True, check=True)

            # Modify second function + stage staged_mod.py + add untracked note + task.md
            (ws / "calc.py").write_text("def stay():\n    return 1\n\ndef edited_target():\n    return 42\n", encoding="utf-8")
            (ws / "staged_mod.py").write_text("def sfn():\n    return 99\n", encoding="utf-8")
            subprocess.run(["git", "add", "staged_mod.py"], cwd=str(ws), capture_output=True, check=True)
            (ws / "scratch_new.py").write_text("x = 1\n", encoding="utf-8")
            (ws / "task.md").write_text(
                "- [x] Set up base module\n- [/] Refactor calc logic\n- [ ] Write integration test\n",
                encoding="utf-8",
            )

            tpath = root / "transcript.jsonl"
            lines = [
                {"type": "USER_INPUT", "content": "<USER_REQUEST>\nUpdate edited_target return value carefully.\nDo not touch database migrations.\n</USER_REQUEST>"},
                {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Decided to keep backward compatible return type in calc.py."},
                {"type": "PLANNER_RESPONSE", "status": "ERROR", "content": "AssertionError: old unittest calc.py failure"},
                {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Ran 3 tests in 0.1s OK calc.py Command exited with code 0"},
                {"type": "PLANNER_RESPONSE", "status": "ERROR", "content": "RuntimeError: active unresolved failure in staged_mod.py"},
            ]
            tpath.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

            ledger = SessionLedger(
                session_id="s-w3",
                transcript_path=tpath,
                workspace_path=str(ws),
                recent_files=[str(ws / "calc.py")],
                current_model="Gemini 4 Neon",
            )
            ledger.steps.append(
                StepRecord(
                    step_index=5, llm_step_num=5, created_at="", timestamp=1000.0,
                    input_tokens=2000, cache_read_tokens=20000, output_tokens=200,
                    context_tokens=22000, cache_ratio=0.9, fresh_ratio=0.1,
                    delta_context=2000, is_bloat=False, is_cache_miss=False,
                    miss_reason="", model="Gemini 4 Neon", model_changed=False, gap_seconds=5.0,
                )
            )

            intent = collect_session_intent(ledger)
            self.assertTrue(any("edited_target return value" in r for r in intent["requirements"]))
            self.assertTrue(any("database migrations" in c for c in intent["negative_constraints"]))

            chk = collect_checklist_snapshot(ledger)
            self.assertEqual(chk["in_progress"], ["Refactor calc logic"])
            self.assertEqual(chk["completed"], ["Set up base module"])

            fails = collect_failed_attempts(ledger)
            self.assertEqual(len(fails), 1)
            self.assertIn("active unresolved failure", fails[0])

            md = build_handoff_prompt(ledger, data_dir=root / "data")
            self.assertIn("Do not touch database migrations", md)
            self.assertIn("Git Staged Diff", md)
            self.assertIn("scratch_new.py", md)
            self.assertIn("edited_target", md)
            self.assertIn("[modified]", md)
            self.assertNotIn("1-hop graph", md)

            capped = build_handoff_prompt(ledger, data_dir=root / "data", max_chars=450)
            self.assertLessEqual(len(capped), 460)
            self.assertIn("truncated at output size cap", capped)

    def test_offline_benchmark_runner_smoke(self) -> None:
        rep = run_all_benchmarks(save_report=False)
        suites = rep["suites"]
        self.assertGreaterEqual(suites["ast_code_graph"]["edge_precision_pct"], 90.0)
        self.assertEqual(suites["ast_code_graph"]["go_false_import_count"], 0)
        self.assertTrue(suites["ast_code_graph"]["root_test_detected"])
        self.assertEqual(suites["dlp_preflight"]["secret_recall_pct"], 100.0)
        self.assertEqual(suites["dlp_preflight"]["false_positive_rate_pct"], 0.0)
        self.assertEqual(suites["cmd_filter"]["error_retention_pct"], 100.0)
        self.assertEqual(suites["cmd_filter"]["exit_code_preserved_pct"], 100.0)
        self.assertEqual(suites["handoff_builder"]["secret_leak_count"], 0)
        self.assertTrue(suites["handoff_builder"]["resolved_failure_filtered"])
        self.assertEqual(suites["ipc_hooks"]["lost_updates"], 0)
        self.assertTrue(suites["ipc_hooks"]["under_5s_budget"])


if __name__ == "__main__":
    unittest.main()
