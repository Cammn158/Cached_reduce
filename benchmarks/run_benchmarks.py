from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from kv_cache_hud import __version__
from kv_cache_hud.cmd_filter import compress_command_output, run_filtered_command
from kv_cache_hud.code_graph import build_or_update_graph
from kv_cache_hud.handoff_builder import build_handoff_prompt
from kv_cache_hud.hook_gate import (
    process_antigravity_post_tool,
    process_antigravity_pre_invocation,
    process_antigravity_pre_tool,
)
from kv_cache_hud.hook_ipc import (
    try_trip_cold_cache_circuit_breaker,
)
from kv_cache_hud.preflight_filter import PreflightFilter
from kv_cache_hud.transcript_watcher import SessionLedger, StepRecord


def _percentile(vals: List[float], pct: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    rank = (len(s) - 1) * pct
    lo = int(rank)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (rank - lo)


def bench_ast_code_graph() -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        ws = root / "multi_lang_repo"
        data_dir = root / "data"
        (ws / "pkg").mkdir(parents=True)
        (ws / "web").mkdir(parents=True)
        (ws / "native").mkdir(parents=True)
        (ws / "goapp").mkdir(parents=True)
        (ws / "rustapp" / "src").mkdir(parents=True)
        (ws / "csapp" / "Services").mkdir(parents=True)

        (ws / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (ws / "pkg" / "base.py").write_text(
            "def dec(fn):\n    return fn\n\n@dec\ndef calc_tax(x: int) -> int:\n    return x * 2\n",
            encoding="utf-8",
        )
        (ws / "pkg" / "svc.py").write_text(
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from .base import calc_tax\n\n"
            "def run_svc() -> int:\n    from pkg.base import calc_tax\n    return calc_tax(10)\n",
            encoding="utf-8",
        )
        (ws / "test_root.py").write_text(
            "from pkg.svc import run_svc\ndef test_smoke():\n    assert run_svc() == 20\n",
            encoding="utf-8",
        )
        (ws / "web" / "fmt.ts").write_text(
            "export const fmtNum = (n: number) => `${n}k`;\n",
            encoding="utf-8",
        )
        (ws / "web" / "view.ts").write_text(
            "import { fmtNum } from './fmt';\nexport function show(): string { return fmtNum(5); }\n",
            encoding="utf-8",
        )
        (ws / "native" / "foo.h").write_text("int foo_init(int v);\n", encoding="utf-8")
        (ws / "native" / "foo.c").write_text('#include "foo.h"\nint foo_init(int v) { return v + 1; }\n', encoding="utf-8")
        (ws / "goapp" / "util.go").write_text("package main\nfunc Helper() int { return 1 }\n", encoding="utf-8")
        (ws / "goapp" / "main.go").write_text(
            'package main\nimport "fmt"\nfunc main() {\n    s := "pkg/base"\n    fmt.Println(s)\n}\n',
            encoding="utf-8",
        )
        (ws / "rustapp" / "src" / "lib.rs").write_text(
            "pub mod codec;\npub fn boot() -> i32 { 1 }\n",
            encoding="utf-8",
        )
        (ws / "rustapp" / "src" / "codec.rs").write_text("pub fn decode() -> i32 { 42 }\n", encoding="utf-8")
        (ws / "csapp" / "Services" / "AuthService.cs").write_text(
            "namespace CsApp.Services { public class AuthService {} }\n",
            encoding="utf-8",
        )
        (ws / "csapp" / "Program.cs").write_text(
            "using CsApp.Services;\npublic class Program {}\n",
            encoding="utf-8",
        )
        # Add an oversized file (>512 KB) + binary file to verify coverage accounting.
        (ws / "huge_generated.py").write_text("X = 1\n" * 120_000, encoding="utf-8")
        (ws / "logo.bin").write_bytes(b"\x00\x01\x02\x03")

        tracemalloc.start()
        t0 = time.perf_counter()
        g_cold = build_or_update_graph(ws, data_dir=data_dir)
        cold_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        t1 = time.perf_counter()
        g_warm = build_or_update_graph(ws, data_dir=data_dir)
        warm_ms = round((time.perf_counter() - t1) * 1000.0, 2)

        expected_edges: set[Tuple[str, str]] = {
            ("pkg/svc.py", "pkg/base.py"),
            ("test_root.py", "pkg/svc.py"),
            ("web/view.ts", "web/fmt.ts"),
            ("native/foo.c", "native/foo.h"),
            ("rustapp/src/lib.rs", "rustapp/src/codec.rs"),
            ("csapp/Program.cs", "csapp/Services/AuthService.cs"),
        }
        actual_edges: set[Tuple[str, str]] = set()
        for src, tgts in g_cold["file_imports"].items():
            for tgt in tgts:
                actual_edges.add((src, tgt))

        tp = len(expected_edges & actual_edges)
        precision = round((tp / max(1, len(actual_edges))) * 100.0, 1)
        recall = round((tp / max(1, len(expected_edges))) * 100.0, 1)
        cov = g_cold["coverage"]
        total_code_seen = cov["indexed_files"] + cov["skipped_oversized"]
        parse_coverage = round(
            ((cov["indexed_files"] - cov["parse_failed"]) / max(1, total_code_seen)) * 100.0,
            1,
        )
        return {
            "edge_precision_pct": precision,
            "edge_recall_pct": recall,
            "missed_dependency_rate_pct": round(100.0 - recall, 1),
            "parse_coverage_pct": parse_coverage,
            "indexed_files": cov["indexed_files"],
            "skipped_oversized": cov["skipped_oversized"],
            "go_false_import_count": len(g_cold["file_imports"].get("goapp/main.go", [])),
            "root_test_detected": bool(g_cold["files"].get("test_root.py", {}).get("is_test")),
            "cold_index_ms": cold_ms,
            "warm_index_ms": warm_ms,
            "warm_reused_files": g_warm["reused_cached_files"],
            "peak_ram_kb": round(peak_bytes / 1024.0, 1),
        }


def bench_dlp_preflight() -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        pf = PreflightFilter(config_path=root / "rules.json", log_path=root / "events.jsonl")

        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAxyz123456\n-----END RSA PRIVATE KEY-----"
        secret_cases: List[Tuple[str, Any]] = [
            ("prompt", ("openai", "Deploy using sk-" + "proj-" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456")),
            ("prompt", ("anthropic", "Key: sk-" + "ant-api03-" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ987654")),
            ("prompt", ("github", "Token ghp_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890")),
            ("prompt", ("aws", "AWS_ACCESS_KEY_ID=AKIA" + "IOSFODNN7EXAMPLE")),
            ("prompt", ("pem", f"Save cert:\n{pem}")),
            ("tool", ("write_edit", "edit_file", {"TargetFile": "cfg.py", "ReplacementContent": "STRIPE='sk_live_" + "ABCDEFGHJKLMNPQRSTUV1234'"})),
            ("tool", ("mcp_env", "call_mcp_tool", {"ServerName": "fs", "ToolName": "read", "Arguments": {"nested": {"path": "/repo/.env.production"}}})),
        ]
        benign_prompts = [
            "Refactor compute_score in pkg/core.py and add unit tests.",
            "Compare git diff --stat before running python -m unittest discover.",
            "Copy .env.example to .env.sample during onboarding docs update.",
            "Investigate SQLite WAL read-only connection behavior on Windows 10.",
            "Optimize KV cache TTL warning threshold from 60s to 90s.",
        ]

        latencies_ms: List[float] = []
        detected_secrets = 0
        for kind, spec in secret_cases:
            t0 = time.perf_counter()
            if kind == "prompt":
                res = pf.evaluate(spec[1], source="bench", record_event=False)
            else:
                res = pf.evaluate_tool_call(spec[1], spec[2])
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            if res.get("decision") in ("BLOCK", "WARN") and res.get("findings"):
                detected_secrets += 1

        false_positives = 0
        for bp in benign_prompts:
            t0 = time.perf_counter()
            res = pf.evaluate(bp, source="bench", record_event=False)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            if res.get("decision") != "PASS":
                false_positives += 1

        return {
            "secret_cases": len(secret_cases),
            "secret_recall_pct": round((detected_secrets / len(secret_cases)) * 100.0, 1),
            "benign_cases": len(benign_prompts),
            "false_positive_rate_pct": round((false_positives / len(benign_prompts)) * 100.0, 1),
            "avg_eval_ms": round(sum(latencies_ms) / max(1, len(latencies_ms)), 3),
        }


def bench_cmd_filter() -> Dict[str, Any]:
    samples: List[Tuple[str, str, str]] = [
        ("pytest", "\n".join([f"collecting item {i}" for i in range(180)] + ["FAILED tests/test_core.py::test_calc - AssertionError: 1 != 2"]), "AssertionError: 1 != 2"),
        ("unittest", "\n".join([f"test_ok_{i} ... ok" for i in range(160)] + ["Traceback (most recent call last):", '  File "a.py", line 10', "ValueError: bad input"]), "ValueError: bad input"),
        ("npm_tsc", "\n".join([f"src/mod_{i}.ts compiled" for i in range(150)] + ["src/app.ts(12,5): error TS2322: Type 'string' is not assignable to type 'number'."]), "error TS2322"),
        ("cargo", "\n".join([f"   Compiling crate_{i} v0.1.0" for i in range(140)] + ["error[E0308]: mismatched types", "  --> src/main.rs:9:5"]), "error[E0308]"),
        ("go_test", "\n".join([f"=== RUN   TestOk{i}" for i in range(150)] + ["--- FAIL: TestRouter (0.01s)", "    router_test.go:22: want 200 got 500"]), "--- FAIL: TestRouter"),
        ("gcc", "\n".join([f"[build] compiling unit_{i}.c" for i in range(150)] + ["native/foo.c:14:9: error: expected ';' before '}' token"]), "error: expected ';'"),
    ]

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        retained = 0
        ratios: List[float] = []
        for idx, (_tool, raw_log, needle) in enumerate(samples):
            out = compress_command_output(raw_log, max_lines=45, log_path=root / f"{idx}.log")
            if needle in out["text"]:
                retained += 1
            raw_b = max(1, len(raw_log.encode("utf-8")))
            comp_b = len(out["text"].encode("utf-8"))
            ratios.append(round(1.0 - (comp_b / raw_b), 4))

        # Verify exit code propagation through run_filtered_command.
        exit_codes_ok = 0
        for code in (0, 3):
            rc = run_filtered_command(
                f'"{sys.executable}" -c "import sys; print(\'ok\'); sys.exit({code})"',
                max_lines=30,
                data_dir=root / "run",
                conv_id=f"rc-{code}",
                timeout_s=5.0,
            )
            if rc == code:
                exit_codes_ok += 1

        return {
            "log_suites": len(samples),
            "error_retention_pct": round((retained / len(samples)) * 100.0, 1),
            "exit_code_preserved_pct": round((exit_codes_ok / 2) * 100.0, 1),
            "avg_compression_ratio": round(sum(ratios) / len(ratios), 3),
        }


def bench_handoff_builder() -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        ws = root / "repo"
        ws.mkdir()
        subprocess.run(["git", "init"], cwd=str(ws), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Bench"], cwd=str(ws), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "bench@local"], cwd=str(ws), capture_output=True, check=True)
        (ws / "app.py").write_text("def alpha():\n    return 1\n\ndef beta():\n    return 2\n", encoding="utf-8")
        (ws / "staged.py").write_text("def gamma():\n    return 3\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(ws), capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(ws), capture_output=True, check=True)

        (ws / "app.py").write_text("def alpha():\n    return 1\n\ndef beta():\n    return 99\n", encoding="utf-8")
        (ws / "staged.py").write_text("def gamma():\n    return 33\n", encoding="utf-8")
        subprocess.run(["git", "add", "staged.py"], cwd=str(ws), capture_output=True, check=True)
        (ws / "new_untracked.py").write_text("def delta():\n    return 4\n", encoding="utf-8")

        fake_secret = "sk_live_" + "BENCHSECRETKEY1234567890"
        tpath = root / "transcript.jsonl"
        events = [
            {"type": "USER_INPUT", "content": f"<USER_REQUEST>\nRefactor beta calculation for billing engine.\nDo not mutate database schema.\nToken test: {fake_secret}\n</USER_REQUEST>"},
            {"type": "PLANNER_RESPONSE", "status": "ERROR", "content": "AssertionError: test_old_alpha failed in app.py"},
            {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Ran 1 test in 0.1s OK app.py Command exited with code 0"},
            {"type": "PLANNER_RESPONSE", "status": "ERROR", "content": "RuntimeError: unresolved staged.py timeout"},
        ]
        tpath.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        ledger = SessionLedger(
            session_id="bench-handoff",
            transcript_path=tpath,
            workspace_path=str(ws),
            recent_files=[str(ws / "app.py")],
            current_model="Gemini 4 Neon",
            total_cache_read=50_000,
            total_fresh_input=4_000,
        )
        ledger.steps.append(
            StepRecord(
                step_index=4, llm_step_num=4, created_at="", timestamp=time.time(),
                input_tokens=4000, cache_read_tokens=50000, output_tokens=300,
                context_tokens=54000, cache_ratio=0.92, fresh_ratio=0.08,
                delta_context=4000, is_bloat=False, is_cache_miss=False,
                miss_reason="", model="Gemini 4 Neon", model_changed=False, gap_seconds=5.0,
            )
        )
        md = build_handoff_prompt(ledger, data_dir=root / "data")
        req_ok = "Refactor beta calculation" in md
        constraint_ok = "Do not mutate database schema" in md
        files_ok = ("app.py" in md) and ("staged.py" in md) and ("new_untracked.py" in md)
        unresolved_ok = "unresolved staged.py timeout" in md
        resolved_filtered = "test_old_alpha failed" not in md
        secret_leaks = 1 if fake_secret in md else 0

        return {
            "requirement_retention_pct": 100.0 if req_ok else 0.0,
            "constraint_retention_pct": 100.0 if constraint_ok else 0.0,
            "modified_file_retention_pct": 100.0 if files_ok else 0.0,
            "unresolved_failure_retention_pct": 100.0 if unresolved_ok else 0.0,
            "resolved_failure_filtered": resolved_filtered,
            "secret_leak_count": secret_leaks,
            "handoff_chars": len(md),
        }


def bench_ipc_and_hooks() -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        data_dir = root / "data"
        sample_file = root / "mod.py"
        sample_file.write_text("\n".join(f"v_{i} = {i}" for i in range(100)), encoding="utf-8")

        wins: List[bool] = []
        wlock = threading.Lock()

        def _race() -> None:
            ok = try_trip_cold_cache_circuit_breaker(data_dir, "c-race", 1000.0, 1, "h1", now=2000.0)
            with wlock:
                wins.append(ok)

        threads = [threading.Thread(target=_race) for _ in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10.0)
        lost_updates = abs(sum(1 for w in wins if w) - 1)

        latencies_ms: List[float] = []
        for i in range(20):
            cid = f"bench-{i}"
            t0 = time.perf_counter()
            process_antigravity_pre_invocation(
                {"conversationId": cid, "lastUserInput": f"Check item {i}", "modelName": "Gemini 4 Neon"},
                data_dir=data_dir,
            )
            process_antigravity_pre_tool(
                {"conversationId": cid, "toolCall": {"id": f"t-{i}", "name": "read_file", "args": {"Path": str(sample_file), "StartLine": 1, "EndLine": 40}}},
                data_dir=data_dir,
            )
            process_antigravity_post_tool(
                {"conversationId": cid, "stepIdx": i + 1, "toolCall": {"id": f"t-{i}", "name": "read_file", "args": {"Path": str(sample_file), "StartLine": 1, "EndLine": 40}}},
                data_dir=data_dir,
            )
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)

        p50 = round(_percentile(latencies_ms, 0.50), 2)
        p95 = round(_percentile(latencies_ms, 0.95), 2)
        return {
            "concurrent_workers": 8,
            "lost_updates": lost_updates,
            "hook_cycles": len(latencies_ms),
            "hook_p50_ms": p50,
            "hook_p95_ms": p95,
            "under_5s_budget": p95 < 5000.0,
        }


def run_all_benchmarks(save_report: bool = True) -> Dict[str, Any]:
    report: Dict[str, Any] = {
        "schema_version": 1,
        "plugin_version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "zero_llm_notice": "Offline deterministic fixtures only — zero external LLM API calls.",
        "suites": {
            "ast_code_graph": bench_ast_code_graph(),
            "dlp_preflight": bench_dlp_preflight(),
            "cmd_filter": bench_cmd_filter(),
            "handoff_builder": bench_handoff_builder(),
            "ipc_hooks": bench_ipc_and_hooks(),
        },
    }
    if save_report:
        out_path = REPO_ROOT / "benchmarks" / "results" / "latest_offline_eval.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        report["report_path"] = str(out_path)
    return report


def main() -> int:
    rep = run_all_benchmarks(save_report=True)
    print(f"KenShield Offline Eval v{rep['plugin_version']} ({rep['zero_llm_notice']})")
    for name, metrics in rep["suites"].items():
        summary = ", ".join(f"{k}={v}" for k, v in metrics.items())
        print(f"- {name}: {summary}")
    print(f"Saved report: {rep.get('report_path', '')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
