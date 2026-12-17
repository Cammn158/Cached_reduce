import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from kv_cache_hud import network_tuner
from kv_cache_hud.analytics import build_cost_analytics, compute_context_hygiene
from kv_cache_hud.config import HudSettings
from kv_cache_hud.hook_gate import (
    process_antigravity_pre_invocation,
    process_antigravity_pre_tool,
)
from kv_cache_hud.hook_ipc import (
    HookEventTailer,
    _estimate_effective_read_end,
    _norm_path_key,
    _prune_conv_shards,
    append_hook_event,
    check_duplicate_read,
    invalidate_all_cached_reads,
    mark_pre_invocation_evaluated,
    record_successful_read,
    reset_task_budget_if_new_turn,
    try_trip_cold_cache_circuit_breaker,
)
from kv_cache_hud.mcp_server import KvCacheMcpAppServer
from kv_cache_hud.net_probe_wsl import parse_ss_tin_output, parse_wsl_list_output
from kv_cache_hud.preflight_filter import PreflightFilter
from kv_cache_hud.prompt_compiler import compile_prompt
from kv_cache_hud.quota_guardian import (
    QuotaGuardian,
    SavingsTracker,
    diagnose_network_health,
    send_windows_toast,
)
from kv_cache_hud.server import HudEngine
from kv_cache_hud.step_fsm import (
    PHASE_IDLE,
    PHASE_THINKING,
    PHASE_TOOL,
    PHASE_UPLOAD_TTFB,
    StepLifecycleFSM,
)
from kv_cache_hud.tier_advisor import LIGHT_TOOLS, classify_model_tier, evaluate_tier_advice
from kv_cache_hud.transcript_watcher import SessionLedger, StepRecord, TranscriptWatcher


def _step(
    idx: int,
    ts: float,
    fresh: int,
    cache: int,
    delta: int,
    model: str = "Gemini 4 Neon",
    tools: list[str] | None = None,
    touched: list[str] | None = None,
    bloat: bool = False,
    miss: bool = False,
    llm_num: int | None = None,
    out_tok: int = 200,
) -> StepRecord:
    ctx = cache + fresh
    return StepRecord(
        step_index=idx,
        llm_step_num=llm_num if llm_num is not None else idx,
        created_at="2026-12-01T00:00:00Z",
        timestamp=ts,
        input_tokens=fresh,
        cache_read_tokens=cache,
        output_tokens=out_tok,
        context_tokens=ctx,
        cache_ratio=(cache / ctx) if ctx else 0.0,
        fresh_ratio=(fresh / ctx) if ctx else 0.0,
        delta_context=delta,
        is_bloat=bloat,
        is_cache_miss=miss,
        miss_reason="TTL_TIMEOUT" if miss else "",
        model=model,
        model_changed=False,
        gap_seconds=10.0,
        tool_calls=list(tools or []),
        touched_files=list(touched or []),
    )


class TestWave2AccountingAndAnalytics(unittest.TestCase):
    def test_savings_tracker_source_tagging_shrink_guard_and_handoff_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            settings_path = root / "hud_settings.json"
            settings = HudSettings(guard_mode="auto", auto_guard_tokens=40_000)
            guardian = QuotaGuardian(enable_os_toast=False)
            tracker = SavingsTracker(started_ts=1000.0)

            ledger = SessionLedger(
                session_id="s-acct",
                transcript_path=root / "t.jsonl",
                last_touch_ts=1000.0,
                current_model="Gemini 4 Neon",
            )
            s1 = _step(1, 1000.0, fresh=45_000, cache=0, delta=45_000)
            s2 = _step(2, 1020.0, fresh=1_500, cache=45_000, delta=1_500)
            ledger.steps.extend([s1, s2])

            tracker.record_live_updates({"s-acct": ledger}, {"s-acct": [s1, s2]}, guardian, settings)
            # Re-delivering identical steps (e.g., after transcript truncation/reload) must not double-count.
            changed = tracker.record_live_updates({"s-acct": ledger}, {"s-acct": [s1, s2]}, guardian, settings)
            self.assertFalse(changed)

            snap = tracker.to_dict(settings, dup_read_saved_tokens=300, cmd_diet_saved_tokens=500)
            self.assertEqual(snap["observed_cache_read_tokens"]["run"], 45_000)
            self.assertFalse(snap["observed_cache_read_tokens"]["claimed_as_kenshield_savings"])
            # Unwarned provider cache_read must NOT inflate run_total_saved_tokens or lifetime_saved_tokens.
            self.assertEqual(snap["run_total_saved_tokens"], 0)
            self.assertEqual(snap["lifetime_saved_tokens"], 0)
            self.assertEqual(snap["guard_event_metrics"]["dup_read_blocked_est_tokens"]["tokens"], 300)
            self.assertEqual(snap["guard_event_metrics"]["cmd_diet_compressed_est_tokens"]["tokens"], 500)

            # Expired session handoff: confirmed=False previews without mutating lifetime counters.
            ledger.last_touch_ts = 1020.0
            handoff_md = "a" * 2000  # est = 500 tok
            preview = tracker.record_handoff_rescue(
                ledger, handoff_md, 1500.0, 300.0, settings, shadow_tax_tokens=2000, confirmed=False
            )
            self.assertEqual(preview, 46_500 - 500 - 2000)
            self.assertEqual(settings.lifetime_modeled_handoff_tokens, 0)

            claimed = tracker.record_handoff_rescue(
                ledger, handoff_md, 1500.0, 300.0, settings, shadow_tax_tokens=2000, confirmed=True
            )
            self.assertEqual(claimed, 44_000)
            settings.save(settings_path)

            # Reload in new process/run cannot re-claim the same cycle.
            reloaded = HudSettings.load(settings_path)
            tracker2 = SavingsTracker(started_ts=2000.0)
            dup_claim = tracker2.record_handoff_rescue(
                ledger, handoff_md, 1600.0, 300.0, reloaded, shadow_tax_tokens=2000, confirmed=True
            )
            self.assertEqual(dup_claim, 0)
            self.assertEqual(reloaded.lifetime_modeled_handoff_tokens, 44_000)

    def test_causal_analytics_days_window_cold_step1_and_post_compaction_hygiene(self) -> None:
        now = 2_000_000.0
        ledger = SessionLedger(session_id="s-causal", transcript_path=Path("dummy.jsonl"), project_name="Demo")
        # Step 1 (old, outside 7d window): should be excluded when days=7.
        old_step = _step(1, now - 10 * 86400.0, fresh=90_000, cache=0, delta=90_000, model="Gemini 4 Carbon", llm_num=1)
        # Step 2 (in window, cold step): initial cold prompt reading file A in step 2; step 3 bears A's delta.
        s2 = _step(
            2,
            now - 100.0,
            fresh=30_000,
            cache=0,
            delta=30_000,
            model="Gemini 4 Neon",
            tools=["read_file"],
            touched=["src/old_cold.py"],
            llm_num=1,
        )
        s3 = _step(
            3,
            now - 90.0,
            fresh=12_000,
            cache=30_000,
            delta=12_000,
            model="Gemini 4 Neon",
            tools=["code_outline"],
            touched=["src/app.py"],
            bloat=False,
            llm_num=2,
        )
        s4 = _step(
            4,
            now - 80.0,
            fresh=3_000,
            cache=42_000,
            delta=3_000,
            model="Gemini 4 Hydrogen",
            tools=[],
            touched=[],
            bloat=False,
            llm_num=3,
        )
        ledger.steps.extend([old_step, s2, s3, s4])

        ana = build_cost_analytics([ledger], now=now, days=7)
        self.assertEqual(ana["attribution_method"], "causal_prev_step_even_split_heuristic")
        # Old 10-day-old Carbon step must NOT appear in tier_burn when days=7.
        tiers = {r["tier"]: r for r in ana["tier_burn"]}
        self.assertNotIn("HEAVY", tiers)
        # Cold step 1 prompts (30_000) excluded from median_warm_fresh_per_step -> median of [3_000, 12_000] = 12_000 or 3_000 (upper mid len 2 -> idx 1 = 12_000).
        self.assertIn(ana["median_warm_fresh_per_step"], (3_000, 12_000))
        self.assertNotEqual(ana["median_warm_fresh_per_step"], 30_000)
        # Causal attribution: old_cold.py from s2 got s3's 12_000 delta; src/app.py from s3 got s4's 3_000 delta.
        files_by_name = {f["name"]: f for f in ana["top_files"]}
        self.assertEqual(files_by_name["old_cold.py"]["total_delta"], 12_000)
        self.assertEqual(files_by_name["app.py"]["total_delta"], 3_000)

        # Post-compaction hygiene resets noise_ratio_pct cleanly instead of reporting 100%.
        comp_ledger = SessionLedger(session_id="s-comp", transcript_path=Path("c.jsonl"), cache_miss_count=2)
        comp_ledger.steps = [
            _step(1, now - 50, fresh=120_000, cache=0, delta=120_000, bloat=True, llm_num=1),
            _step(2, now - 40, fresh=80_000, cache=120_000, delta=80_000, bloat=True, llm_num=2),
            # Compaction boundary: delta < -25_000 drops context from 200k -> 30k.
            StepRecord(
                step_index=3, llm_step_num=3, created_at="", timestamp=now - 20,
                input_tokens=5_000, cache_read_tokens=25_000, output_tokens=200,
                context_tokens=30_000, cache_ratio=0.83, fresh_ratio=0.17,
                delta_context=-170_000, is_bloat=False, is_cache_miss=True,
                miss_reason="CONTEXT_TRUNCATION_OR_RESET", model="Gemini 4 Neon",
                model_changed=False, gap_seconds=20.0,
            ),
            _step(4, now - 10, fresh=2_000, cache=30_000, delta=2_000, bloat=False, llm_num=4),
        ]
        hyg = compute_context_hygiene(comp_ledger)
        self.assertTrue(hyg["factors"]["compaction_detected"])
        self.assertEqual(hyg["noise_ratio_pct"], 0.0)
        self.assertGreaterEqual(hyg["score"], 85)
        self.assertNotIn("Context Rot", hyg["recommendation"])

    def test_prompt_compiler_shadow_tax_recent_file_and_cold_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo"
            ws.mkdir()
            (ws / "old.py").write_text("def old_fn():\n    return 1\n", encoding="utf-8")
            (ws / "newest.py").write_text("def newest_fn():\n    return 2\n", encoding="utf-8")
            pf = PreflightFilter(config_path=root / "rules.json", log_path=root / "ev.jsonl")
            pf.save_config({"cold_cache_min_tokens": 120_000})

            ledger = SessionLedger(
                session_id="s-pc",
                transcript_path=root / "t.jsonl",
                workspace_path=str(ws),
                recent_files=[str(ws / "old.py"), str(ws / "newest.py")],
            )
            ledger.steps.append(_step(1, time.time(), fresh=90_000, cache=0, delta=90_000))

            res = compile_prompt(
                draft="Fix newest_fn bug",
                preflight=pf,
                ledger=ledger,
                workspace_path=str(ws),
                ttl_remaining_s=0.0,
                shadow_tax_tokens=3200,
                data_dir=root / "data",
            )
            self.assertTrue(res["ok"])
            # Honors cold_cache_min_tokens=120_000 (90k < 120k -> not flagged as cold-cache handoff).
            self.assertFalse(res["cold_cache_risk"])
            self.assertEqual(res["shadow_tax_baseline_tokens"], 3200)
            self.assertEqual(len(res["predicted_fresh_new_session_range"]), 2)
            self.assertIn("newest.py", res["compiled_prompt"])

    def test_tier_advisor_model_family_order_and_read_edit_read(self) -> None:
        self.assertEqual(classify_model_tier("Gemini 4 Neon (xhigh)"), "MID")
        self.assertEqual(classify_model_tier("Gemini 4 Carbon (Low)"), "HEAVY")
        self.assertEqual(classify_model_tier("Gemini 4 Hydrogen (High)"), "LIGHT")
        self.assertEqual(classify_model_tier("Completely Custom FooBar-9"), "UNKNOWN")
        self.assertIn("code_outline", LIGHT_TOOLS)
        self.assertIn("read_symbol", LIGHT_TOOLS)

        # read -> edit -> read on same target must NOT trigger false UPGRADE
        ledger = SessionLedger(
            session_id="s-rer",
            transcript_path=Path("d.jsonl"),
            current_model="Gemini 4 Neon",
            project_name="Demo",
        )
        ledger.steps.append(_step(1, 1000.0, fresh=3000, cache=10_000, delta=3000, tools=["read_file", "edit_file"]))
        ledger.recent_actions.extend(
            [
                {"step_index": 1, "tool": "read_file", "verb": "Đọc", "target": "app.py"},
                {"step_index": 2, "tool": "edit_file", "verb": "Sửa", "target": "app.py"},
                {"step_index": 3, "tool": "read_file", "verb": "Đọc", "target": "app.py"},
            ]
        )
        adv = evaluate_tier_advice(ledger, {"ttl_remaining_s": 200.0}, {"s-rer": ledger})
        self.assertEqual(adv["action"], "KEEP")


class TestWave2ConcurrencyAndDuplicateReads(unittest.TestCase):
    def test_ipc_8_worker_concurrency_and_tailer_seed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            pf = PreflightFilter(config_path=data_dir / "rules.json", log_path=data_dir / "filter_events.jsonl")

            breaker_wins = []
            lock = threading.Lock()
            errors: list[Exception] = []

            def _worker(idx: int) -> None:
                try:
                    won = try_trip_cold_cache_circuit_breaker(
                        data_dir,
                        conv_id="conv-race",
                        touch_ts=1000.0,
                        user_step_idx=5,
                        prompt_hash="abc123",
                        now=2000.0,
                    )
                    with lock:
                        breaker_wins.append(won)
                    mark_pre_invocation_evaluated(data_dir, "conv-race", f"h-{idx % 2}", 5, now=2000.0 + idx)
                    reset_task_budget_if_new_turn(data_dir, "conv-race", "prompt", session_total_fresh=1000, now=2000.0)
                    append_hook_event(data_dir, {"kind": "dup_read_block", "conversation_id": "conv-race", "est_tokens": 100})
                    pf._append_event({"ts": 2000.0 + idx, "source": "race", "decision": "WARN", "rule_ids": ["T"], "labels": ["ok"]})
                except Exception as exc:
                    with lock:
                        errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)

            self.assertEqual(errors, [])
            # Exactly one worker may win the atomic circuit breaker race!
            self.assertEqual(sum(1 for w in breaker_wins if w), 1)

            # New HookEventTailer seeds existing events on initial poll.
            tailer = HookEventTailer(data_dir)
            tailer.poll(time.time())
            self.assertEqual(len(tailer.dup_read_blocks), 8)
            self.assertEqual(tailer.dup_read_saved_tokens, 800)

            # filter_events.jsonl has 8 valid JSON lines without corruption.
            ev_lines = [ln for ln in (data_dir / "filter_events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(ev_lines), 8)
            for ln in ev_lines:
                self.assertIsInstance(json.loads(ln), dict)

            # Stale .tmp and .lock cleanup in _prune_conv_shards.
            shard_dir = data_dir / "conv_state"
            stale_tmp = shard_dir / "cold_cache_deadbeef.tmp"
            stale_lock = shard_dir / "cold_cache_deadbeef.lock"
            stale_tmp.write_text("leftover", encoding="utf-8")
            stale_lock.write_text("0", encoding="utf-8")
            old_ts = time.time() - 700.0
            os.utime(stale_tmp, (old_ts, old_ts))
            os.utime(stale_lock, (old_ts, old_ts))
            _prune_conv_shards(shard_dir, "cold_cache")
            self.assertFalse(stale_tmp.exists())
            self.assertFalse(stale_lock.exists())

    def test_duplicate_read_line_prefix_binary_casing_compaction_and_reread(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            # Large file whose raw bytes fit <46080 for 650 lines, but adding "123: " line-number prefix shrinks fit range slightly.
            dense = root / "dense.txt"
            dense.write_text("\n".join(("A" * 70) for _ in range(700)), encoding="utf-8")
            eff_end = _estimate_effective_read_end(dense, 1, 999_999_999, dense.stat().st_size)
            # 70 chars + \n (71B) vs + "600: " (76B): 46080 // 71 = 649 lines, with prefix ~606 lines.
            self.assertLess(eff_end, 640)
            self.assertGreater(eff_end, 500)

            # Binary file skipped completely
            bin_file = root / "image.png"
            bin_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            record_successful_read(data_dir, "c1", bin_file, 1, 100, step_idx=1)
            self.assertIsNone(check_duplicate_read(data_dir, "c1", bin_file, 1, 10))

            # POSIX vs Windows key casing
            p_mixed = root / "CaseFile.PY"
            p_mixed.write_text("x = 1\n", encoding="utf-8")
            key = _norm_path_key(p_mixed)
            if os.name == "nt":
                self.assertEqual(key, key.lower())
            else:
                self.assertIn("CaseFile.PY", key)

            # Key casing preservation in evaluate_bloat_shield
            big = root / "huge.py"
            big.write_text("x = 1\n" * 20_000, encoding="utf-8")
            pf = PreflightFilter(config_path=data_dir / "filter_rules.json", log_path=data_dir / "filter_events.jsonl")
            ov_pascal = pf.evaluate_bloat_shield("read_file", {"Path": str(big)})
            assert ov_pascal is not None
            self.assertIn("EndLine", ov_pascal["overwrite"])
            ov_snake = pf.evaluate_bloat_shield("read_file", {"file_path": str(big)})
            assert ov_snake is not None
            self.assertIn("end_line", ov_snake["overwrite"])

            # !reread invalidates cached read immediately via hook
            record_successful_read(data_dir, "c-reread", p_mixed, 1, 10, step_idx=2)
            self.assertIsNotNone(check_duplicate_read(data_dir, "c-reread", p_mixed, 1, 1))
            process_antigravity_pre_invocation(
                {"lastUserInput": "Please !reread the config", "conversationId": "c-reread"},
                data_dir=data_dir,
            )
            self.assertIsNone(check_duplicate_read(data_dir, "c-reread", p_mixed, 1, 1))

            # Compaction invalidation helper
            record_successful_read(data_dir, "c-comp", p_mixed, 1, 10, step_idx=3)
            self.assertEqual(invalidate_all_cached_reads(data_dir, "c-comp", compaction_step_idx=4), 1)
            self.assertIsNone(check_duplicate_read(data_dir, "c-comp", p_mixed, 1, 1))

    def test_snapshot_no_30_cap_and_external_settings_reload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy = root / "agy"
            data_dir = root / "data"
            for i in range(35):
                tpath = agy / "brain" / f"sess-{i:02d}" / ".system_generated" / "logs" / "transcript.jsonl"
                tpath.parent.mkdir(parents=True)
                tpath.write_text(
                    json.dumps(
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "model": "Gemini 4 Neon",
                            "created_at": "2026-12-01T00:00:10Z",
                            "input_tokens": 2000,
                            "cache_read_tokens": 8000,
                            "output_tokens": 100,
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )

            engine = HudEngine(antigravity_dir=agy, data_dir=data_dir, enable_os_toast=False)
            srv = KvCacheMcpAppServer(engine=engine)
            with mock.patch("kv_cache_hud.server.read_windows_keepalive", return_value={"label": "mock", "is_default": True}):
                engine.tick_once(force_all=True)

            snap = json.loads((data_dir / "hud_snapshot.json").read_text(encoding="utf-8"))
            self.assertEqual(len(snap["sessions"]), 35)

            # External settings edit picked up on next tick
            ext_settings = HudSettings(guard_mode="on", ttl_seconds=180.0)
            ext_settings.save(engine.settings_path)
            # Bump mtime explicitly by +2s to guarantee different mtime_ns even on coarse FS timers.
            st = engine.settings_path.stat()
            os.utime(engine.settings_path, (st.st_atime, st.st_mtime + 2.0))
            state, _ = engine.tick_once(force_all=False)
            self.assertEqual(state["settings"]["guard_mode"], "on")
            self.assertEqual(state["settings"]["ttl_seconds"], 180.0)

            # RLock check via MCP handler calling save_settings + tick_once
            res = srv.call_tool("hud_control", {"action": "update_settings", "payload": {"guard_mode": "auto"}})
            self.assertTrue(res["structuredContent"]["ok"])


class TestWave2FsmGuardianTunerAndWsl(unittest.TestCase):
    def test_fsm_user_mode_ack_multisession_isolation_latency_and_tool_timeout(self) -> None:
        fsm = StepLifecycleFSM(ttl_seconds=300.0, slow_tpu_seconds=90.0)
        s1 = SessionLedger(
            session_id="s1",
            transcript_path=Path("s1.jsonl"),
            not_fully_idle=True,
            db_status="CASCADE_RUN_STATUS_RUNNING",
            last_touch_ts=1000.0,
            pending_hint="WAITING_TPU",
            pending_hint_ts=1000.0,
        )
        # User mode (estats_enabled=False): ack_confirmed must stay False even after >0.25s.
        out = fsm.update(
            1005.0,
            s1,
            [],
            {"delta_out_bytes": 4096, "delta_in_bytes": 0, "delta_acked_bytes": 0, "estats_enabled": False},
            {"active_tool_procs": []},
        )
        self.assertEqual(out["phase"], PHASE_UPLOAD_TTFB)
        self.assertFalse(out["ack_confirmed"])
        self.assertEqual(out["inferred_network_phase"], "unavailable")

        # Franken-latency prevention on step commit from PHASE_UPLOAD_TTFB:
        # transcript wall_s placed 15.0s in thinking_gen_s; ttfb_elapsed was 5.0s -> gen_s becomes 10.0s so sum=15.0s, not 20.0s.
        rec = StepRecord(
            step_index=1, llm_step_num=1, created_at="", timestamp=1015.0,
            input_tokens=1000, cache_read_tokens=0, output_tokens=300, context_tokens=1000,
            cache_ratio=0.0, fresh_ratio=1.0, delta_context=1000, is_bloat=False,
            is_cache_miss=False, miss_reason="", model="Gemini 4 Neon", model_changed=False,
            gap_seconds=15.0, ttfb_s=0.0, thinking_gen_s=15.0, total_latency_s=15.0,
        )
        s1.pending_hint = "IDLE"
        s1.not_fully_idle = False
        s1.db_status = "CASCADE_RUN_STATUS_IDLE"
        fsm.update(1015.1, s1, [rec], {"estats_enabled": False}, {"active_tool_procs": []})
        self.assertAlmostEqual(rec.ttfb_s + rec.thinking_gen_s, 15.0, places=1)

        # Multi-session running isolates global net_snap and tags ambiguous_multi_session.
        s2 = SessionLedger(
            session_id="s2", transcript_path=Path("s2.jsonl"),
            not_fully_idle=True, db_status="CASCADE_RUN_STATUS_RUNNING", pending_hint="WAITING_TPU", pending_hint_ts=2000.0
        )
        s3 = SessionLedger(
            session_id="s3", transcript_path=Path("s3.jsonl"),
            not_fully_idle=True, db_status="CASCADE_RUN_STATUS_RUNNING", pending_hint="WAITING_TPU", pending_hint_ts=2000.0
        )
        multi = fsm.update_all(
            2005.0,
            {"s2": s2, "s3": s3},
            {},
            {"delta_out_bytes": 5000, "delta_in_bytes": 2000, "delta_acked_bytes": 5000, "estats_enabled": True, "ack_pending": False},
            {"active_tool_procs": []},
            active_sid="s2",
        )
        self.assertEqual(multi["s2"]["net_attribution"], "ambiguous_multi_session")
        self.assertEqual(multi["s2"]["phase"], PHASE_UPLOAD_TTFB)  # did NOT jump to PHASE_THINKING from unowned delta_in

        # PHASE_TOOL idle timeout returns cleanly to PHASE_IDLE after 30s when session stops running.
        fsm_tool = StepLifecycleFSM()
        st_tool = SessionLedger(
            session_id="stool", transcript_path=Path("t.jsonl"),
            not_fully_idle=True, db_status="CASCADE_RUN_STATUS_RUNNING", pending_hint="TOOL_LOCAL", pending_hint_ts=3000.0
        )
        fsm_tool.update(3001.0, st_tool, [], {"estats_enabled": False}, {"active_tool_procs": ["cmd.exe"]})
        st_tool.not_fully_idle = False
        st_tool.db_status = "CASCADE_RUN_STATUS_IDLE"
        st_tool.pending_hint = "IDLE"
        out_timeout = fsm_tool.update(3035.0, st_tool, [], {"estats_enabled": False}, {"active_tool_procs": []})
        self.assertEqual(out_timeout["phase"], PHASE_IDLE)

    def test_guardian_startup_silence_retrans_window_and_win10_toast(self) -> None:
        guardian = QuotaGuardian(enable_os_toast=False)
        settings = HudSettings(guard_mode="auto", auto_guard_tokens=50_000, ttl_seconds=300.0)
        expired_old = SessionLedger(session_id="s-old", transcript_path=Path("o.jsonl"), last_touch_ts=1000.0)
        expired_old.steps.append(_step(1, 1000.0, fresh=60_000, cache=0, delta=60_000))
        res_start = guardian.evaluate_all(
            1350.0,
            {"s-old": expired_old},
            {"s-old": {"ttl_remaining_s": 0.0, "phase": PHASE_IDLE, "total_tpu_wait_s": 0.0}},
            "s-old",
            {"estats_enabled": False},
            settings,
        )
        self.assertEqual(res_start["triggered_alerts"], [])
        self.assertEqual(res_start["ttl_basis"], "configurable_heuristic_not_tpu_hbm_telemetry")

        # Sliding 10s retrans window triggers NETWORK_STALL_SUSPECTED even when single-tick retrans_delta < 5.
        diag = diagnose_network_health(
            PHASE_THINKING,
            60.0,
            {"estats_enabled": True, "established_count": 2, "stalled_socket_count": 0, "retrans_delta": 1, "retrans_window_10s": 5, "smoothed_rtt_ms": 30.0},
        )
        self.assertEqual(diag["status"], "NETWORK_STALL_SUSPECTED")

        # Windows 10 toast AUMID + XML escaping (mocked Popen, platform win32)
        with mock.patch("kv_cache_hud.quota_guardian.sys.platform", "win32"), mock.patch(
            "kv_cache_hud.quota_guardian.subprocess.Popen"
        ) as m_popen:
            ok = send_windows_toast("Test <Tag>", "It's a 'test' & more")
            self.assertTrue(ok)
            cmd_arg = m_popen.call_args[0][0][-1]
            self.assertIn("1AC14E77-02E7-4E5D-B744-2EB1AE5198B7", cmd_arg)
            self.assertIn("&lt;Tag&gt;", cmd_arg)
            self.assertIn("&amp; more", cmd_arg)

    def test_network_tuner_custom_backup_restore_and_uac_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            fake_reg: dict[str, int] = {"KeepAliveTime": 60_000, "KeepAliveInterval": 2_000}

            class _FakeKey:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            def _open_key(_root, _subkey, _res=0, _sam=0):
                return _FakeKey()

            def _query_val(_key, name):
                if name not in fake_reg:
                    raise FileNotFoundError(name)
                return fake_reg[name], 4

            def _set_val(_key, name, _res, _typ, val):
                fake_reg[name] = int(val)

            def _del_val(_key, name):
                if name not in fake_reg:
                    raise FileNotFoundError(name)
                del fake_reg[name]

            fake_winreg = types.SimpleNamespace(
                HKEY_LOCAL_MACHINE=object(),
                KEY_READ=1,
                KEY_SET_VALUE=2,
                REG_DWORD=4,
                OpenKey=_open_key,
                QueryValueEx=_query_val,
                SetValueEx=_set_val,
                DeleteValue=_del_val,
            )

            with mock.patch.object(network_tuner, "winreg", fake_winreg), mock.patch.object(
                network_tuner, "is_user_admin", return_value=True
            ):
                pre = network_tuner.read_windows_keepalive()
                self.assertEqual(pre["raw_interval_ms"], 2_000)
                self.assertTrue(pre["requires_reboot"])
                self.assertTrue(len(pre["caveats"]) >= 2)

                en = network_tuner.apply_keepalive_15s(elevate_uac=False, data_dir=data_dir)
                self.assertTrue(en["ok"])
                self.assertEqual(fake_reg["KeepAliveTime"], 15_000)
                self.assertEqual(fake_reg["KeepAliveInterval"], 5_000)
                self.assertTrue((data_dir / "keepalive_backup.json").is_file())

                # Exact restore recovers custom 60000 / 2000 values instead of blindly deleting them.
                rs = network_tuner.restore_keepalive_default(elevate_uac=False, data_dir=data_dir)
                self.assertTrue(rs["ok"])
                self.assertTrue(rs["restored_from_backup"])
                self.assertEqual(fake_reg["KeepAliveTime"], 60_000)
                self.assertEqual(fake_reg["KeepAliveInterval"], 2_000)

            # UAC cancel returns non-zero (1223) in PowerShell wrapper -> (False, msg)
            with mock.patch.object(network_tuner, "winreg", fake_winreg), mock.patch.object(
                network_tuner, "is_user_admin", return_value=False
            ), mock.patch("kv_cache_hud.network_tuner.subprocess.run") as m_run:
                m_run.return_value = types.SimpleNamespace(returncode=1223, stdout="", stderr="The operation was canceled by the user.")
                ok_uac, msg = network_tuner._run_elevated_powershell("Write-Host ok")
                self.assertFalse(ok_uac)
                self.assertIn("canceled", msg)
                wrapper_cmd = m_run.call_args[0][0][-1]
                self.assertIn("1223", wrapper_cmd)
                self.assertIn("-EncodedCommand", wrapper_cmd)

    def test_net_probe_wsl_bom_back_to_back_sockets_and_ipv6_brackets(self) -> None:
        raw_utf16 = ("\ufeff  NAME            STATE           VERSION\n* Ubuntu-22.04    Running         2\n").encode("utf-16-le")
        distros = parse_wsl_list_output(raw_utf16)
        self.assertEqual(len(distros), 1)
        self.assertEqual(distros[0].name, "Ubuntu-22.04")
        self.assertTrue(distros[0].is_default)

        ss_out = "\n".join(
            [
                "ESTAB 0 0 10.0.0.2:41000 142.250.1.1:443",
                "ESTAB 0 0 [2001:db8::2]:41001 [2001:4860:4860::8888]:443",
                "\t cubic wscale:7,7 rtt:24.5/2.0 bytes_acked:5000 bytes_received:12000 retrans:0/2",
            ]
        )
        sockets = parse_ss_tin_output(ss_out)
        self.assertEqual(len(sockets), 2)
        self.assertEqual(sockets[0]["local_port"], 41000)
        self.assertEqual(sockets[1]["remote_ip"], "2001:4860:4860::8888")
        self.assertAlmostEqual(sockets[1]["rtt_ms"], 24.5)
        self.assertEqual(sockets[1]["retrans"], 2)


if __name__ == "__main__":
    unittest.main()
