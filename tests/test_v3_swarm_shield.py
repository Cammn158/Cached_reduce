from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from kv_cache_hud.config import HudSettings
from kv_cache_hud.hook_gate import (
    _detect_execution_context,
    _inspect_transcript_tail,
    process_antigravity_post_tool,
    process_antigravity_pre_invocation,
    process_antigravity_pre_tool,
    process_antigravity_session_start,
    process_antigravity_stop,
)
from kv_cache_hud.hook_ipc import (
    HookEventTailer,
    check_cold_cache_circuit_breaker,
    check_doom_loop_streak,
    check_duplicate_read,
    compute_prompt_hash,
    consume_unverified_edits,
    mark_post_invocation_seen,
    read_hud_snapshot,
    record_cold_cache_block,
    write_hud_snapshot,
)
from kv_cache_hud.preflight_filter import FilterConfig, PreflightFilter
from kv_cache_hud.quota_guardian import QuotaGuardian
from kv_cache_hud.server import HudEngine
from kv_cache_hud.step_fsm import PHASE_IDLE, PHASE_THINKING, PHASE_UPLOAD_TTFB
from kv_cache_hud.transcript_watcher import SessionLedger, StepRecord


def _write_transcript(path: Path, entries: list[dict], crlf: bool = False) -> None:
    sep = "\r\n" if crlf else "\n"
    path.write_text(sep.join(json.dumps(e, ensure_ascii=False) for e in entries) + sep, encoding="utf-8")


def _make_step(step_index: int, ts: float, ctx: int = 120_000, fresh: int = 10_000, tools: list[str] | None = None) -> StepRecord:
    cache_read = max(0, ctx - fresh)
    return StepRecord(
        step_index=step_index,
        llm_step_num=step_index,
        created_at="2026-11-24T12:00:00Z",
        timestamp=ts,
        input_tokens=fresh,
        cache_read_tokens=cache_read,
        output_tokens=300,
        context_tokens=ctx,
        cache_ratio=cache_read / ctx if ctx else 0.0,
        fresh_ratio=fresh / ctx if ctx else 0.0,
        delta_context=fresh,
        is_bloat=False,
        is_cache_miss=False,
        miss_reason="",
        model="G4 Neon",
        model_changed=False,
        gap_seconds=5.0,
        tool_calls=list(tools or []),
    )


class TestV3SwarmAndLongThinkingShield(unittest.TestCase):
    def test_swarm_livelock_repro_zero_terminations_and_single_warn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            transcript = root / "transcript.jsonl"
            now = time.time()
            _write_transcript(
                transcript,
                [
                    {"type": "USER_INPUT", "step_index": 10, "content": "/goal /swarm implement upgrade"},
                    {"type": "PLANNER_RESPONSE", "step_index": 11, "status": "DONE", "tool_calls": [{"name": "swarm_wait"}]},
                    {"type": "GENERIC", "step_index": 12, "content": "swarm_wait completed after 340s"},
                    {"type": "SYSTEM_MESSAGE", "step_index": 13, "content": "[board] new messages call on you"},
                ],
                crlf=True,
            )
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {
                        "conv-coord": {
                            "title": "Swarm Coordinator",
                            "model": "Gemini 4 Carbon",
                            "current_context": 155_000,
                            "total_fresh_input": 220_000,
                            "ttl_remaining_s": 0.0,
                            "last_touch_ts": now - 360.0,
                            "cache_pct": 85.0,
                            "has_swarm_tools": True,
                            "active_children_count": 2,
                            "total_children_count": 3,
                            "not_fully_idle": True,
                        }
                    },
                },
            )

            # Simulate 20 rapid reactive wakeups + Stop continuation hooks -> 0 terminations.
            warn_count = 0
            for idx in range(20):
                out = process_antigravity_pre_invocation(
                    {
                        "conversationId": "conv-coord",
                        "lastUserInput": "/goal /swarm implement upgrade",
                        "modelName": "Gemini 4 Carbon",
                        "transcriptPath": str(transcript),
                        "invocationNum": 1,
                    },
                    port=0,
                    data_dir=data_dir,
                )
                self.assertNotEqual(out.get("terminationBehavior"), "terminate")
                if out.get("injectSteps"):
                    warn_count += 1
                    step = out["injectSteps"][0]["systemMessage"]
                    self.assertEqual(step["systemMessage"], "")
                    self.assertIn("Cold-Cache Notice", step["metadata"]["user_markdown"])
                if idx == 0:
                    process_antigravity_stop(
                        {"conversationId": "conv-coord", "terminationReason": "TERMINAL_CUSTOM_HOOK"},
                        data_dir=data_dir,
                    )
            self.assertEqual(warn_count, 1)

            # In bypass policy, even the single non-blocking notice is suppressed.
            pf = PreflightFilter(config_path=data_dir / "filter_rules.json", log_path=data_dir / "filter_events.jsonl")
            pf.save_config({"cold_cache_autonomous_policy": "bypass"})
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {
                        "conv-coord": {
                            "title": "Swarm Coordinator",
                            "model": "Gemini 4 Carbon",
                            "current_context": 155_000,
                            "ttl_remaining_s": 0.0,
                            "last_touch_ts": now - 350.0,
                            "has_swarm_tools": True,
                            "active_children_count": 1,
                        }
                    },
                },
            )
            out_bypass = process_antigravity_pre_invocation(
                {
                    "conversationId": "conv-coord",
                    "lastUserInput": "/goal /swarm implement upgrade",
                    "modelName": "Gemini 4 Carbon",
                    "transcriptPath": str(transcript),
                    "invocationNum": 1,
                },
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(out_bypass, {})

    def test_mid_turn_long_thinking_never_blocked_and_no_event_spam(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            pf = PreflightFilter(config_path=data_dir / "filter_rules.json", log_path=data_dir / "filter_events.jsonl")
            pf.save_config({"cold_cache_autonomous_policy": "bypass"})

            now = time.time()
            # Step 1 (fresh turn, warm cache): triggers WARN + tier_hint once.
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "tier_inline_hint": "💡 Gợi ý tối ưu tầng",
                    "sessions": {
                        "conv-think": {
                            "title": "Long Think",
                            "model": "Gemini 4 Neon",
                            "current_context": 150_000,
                            "ttl_remaining_s": 240.0,
                            "last_touch_ts": now - 60.0,
                        }
                    },
                },
            )
            r1 = process_antigravity_pre_invocation(
                {
                    "conversationId": "conv-think",
                    "lastUserInput": "Explain how reverse shell detection works",
                    "modelName": "Gemini 4 Neon",
                    "invocationNum": 1,
                },
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(r1.get("terminationBehavior"), "")
            self.assertIn("Gợi ý tối ưu tầng", r1["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])
            self.assertEqual(len(pf.recent_events()), 1)

            # Step 2 (mid-turn invocationNum=2 after 6m thinking -> TTL expired): NEVER blocked, NO duplicate WARN/tier_hint.
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "tier_inline_hint": "💡 Gợi ý tối ưu tầng",
                    "sessions": {
                        "conv-think": {
                            "title": "Long Think",
                            "model": "Gemini 4 Neon",
                            "current_context": 150_000,
                            "ttl_remaining_s": 0.0,
                            "last_touch_ts": now - 380.0,
                        }
                    },
                },
            )
            r2 = process_antigravity_pre_invocation(
                {
                    "conversationId": "conv-think",
                    "lastUserInput": "Explain how reverse shell detection works",
                    "modelName": "Gemini 4 Neon",
                    "invocationNum": 2,
                },
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(r2, {})
            self.assertEqual(len(pf.recent_events()), 1)

            # Hard secret DLP still blocks even on invocationNum=2.
            fake_key = "sk-" + "ant-api03-" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
            r_secret = process_antigravity_pre_invocation(
                {
                    "conversationId": "conv-think",
                    "lastUserInput": f"Use {fake_key}",
                    "modelName": "claude-sonnet-4",
                    "invocationNum": 2,
                },
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(r_secret.get("terminationBehavior"), "terminate")

    def test_circuit_breaker_blocks_at_most_once_without_transcript_and_locks_on_terminal_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            now = time.time()
            touch_ts = now - 420.0
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {
                        "conv-cb": {
                            "title": "Idle Heavy",
                            "model": "Gemini 4 Neon",
                            "current_context": 140_000,
                            "ttl_remaining_s": 0.0,
                            "last_touch_ts": touch_ts,
                        }
                    },
                },
            )

            # First call hard-blocks.
            first = process_antigravity_pre_invocation(
                {"conversationId": "conv-cb", "lastUserInput": "sửa lỗi A", "modelName": "Gemini 4 Neon"},
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(first.get("terminationBehavior"), "terminate")

            # TERMINAL_CUSTOM_HOOK stop reinforces lock.
            process_antigravity_stop(
                {"conversationId": "conv-cb", "terminationReason": "TERMINAL_CUSTOM_HOOK"},
                data_dir=data_dir,
            )

            # Second call with same (conv_id, touch_ts) and NO transcriptPath MUST NOT terminate again.
            second = process_antigravity_pre_invocation(
                {"conversationId": "conv-cb", "lastUserInput": "sửa lỗi B", "modelName": "Gemini 4 Neon"},
                port=0,
                data_dir=data_dir,
            )
            self.assertNotEqual(second.get("terminationBehavior"), "terminate")
            self.assertIn("Circuit Breaker", second["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

            # Third call degrades silently.
            third = process_antigravity_pre_invocation(
                {"conversationId": "conv-cb", "lastUserInput": "sửa lỗi C", "modelName": "Gemini 4 Neon"},
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(third, {})

            # Once a real step advances last_touch_ts past the terminal stop and later expires again, guard re-arms.
            from kv_cache_hud.hook_ipc import record_terminal_hook_stop

            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {
                        "conv-cb-unlock": {
                            "title": "Unlock Test",
                            "model": "Gemini 4 Neon",
                            "current_context": 140_000,
                            "ttl_remaining_s": 0.0,
                            "last_touch_ts": now - 900.0,
                        }
                    },
                },
            )
            record_terminal_hook_stop(data_dir, "conv-cb-unlock", now=now - 500.0)
            # Simulate a subsequent turn completing at now - 350 (after stop) and now expired again.
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {
                        "conv-cb-unlock": {
                            "title": "Unlock Test",
                            "model": "Gemini 4 Neon",
                            "current_context": 140_000,
                            "ttl_remaining_s": 0.0,
                            "last_touch_ts": now - 350.0,
                        }
                    },
                },
            )
            rearmed = process_antigravity_pre_invocation(
                {"conversationId": "conv-cb-unlock", "lastUserInput": "chạy tiếp", "modelName": "Gemini 4 Neon"},
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(rearmed.get("terminationBehavior"), "terminate")

    def test_pre_swarm_hygiene_gate_blocks_once_allows_bypass_and_skips_active_coordinator(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            now = time.time()
            # Warm session (TTL 250s!) with 95k context >= 60k threshold.
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {
                        "conv-heavy-warm": {
                            "title": "Warm Heavy",
                            "model": "Gemini 4 Neon",
                            "current_context": 95_000,
                            "ttl_remaining_s": 250.0,
                            "last_touch_ts": now - 50.0,
                            "has_swarm_tools": False,
                            "active_children_count": 0,
                        },
                        "conv-active-coord": {
                            "title": "Active Coord",
                            "model": "Gemini 4 Neon",
                            "current_context": 120_000,
                            "ttl_remaining_s": 250.0,
                            "last_touch_ts": now - 50.0,
                            "has_swarm_tools": True,
                            "active_children_count": 2,
                        },
                    },
                },
            )

            # 1. Triggers once on /swarm even when TTL is warm.
            blocked = process_antigravity_pre_invocation(
                {"conversationId": "conv-heavy-warm", "lastUserInput": "/swarm build feature X", "modelName": "Gemini 4 Neon"},
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(blocked.get("terminationBehavior"), "terminate")
            self.assertIn("Pre-Swarm Hygiene Gate", blocked["injectSteps"][0]["errorMessage"]["userMessage"])

            # 2. Same call immediately repeated -> circuit breaker prevents loop.
            retry = process_antigravity_pre_invocation(
                {"conversationId": "conv-heavy-warm", "lastUserInput": "/swarm build feature X", "modelName": "Gemini 4 Neon"},
                port=0,
                data_dir=data_dir,
            )
            self.assertNotEqual(retry.get("terminationBehavior"), "terminate")

            # 3. !go /swarm bypasses cleanly on a fresh heavy session.
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {
                        "conv-go": {
                            "title": "Go Swarm",
                            "model": "Gemini 4 Neon",
                            "current_context": 110_000,
                            "ttl_remaining_s": 250.0,
                            "last_touch_ts": now - 50.0,
                        }
                    },
                },
            )
            go_res = process_antigravity_pre_invocation(
                {"conversationId": "conv-go", "lastUserInput": "!go /swarm build feature X", "modelName": "Gemini 4 Neon"},
                port=0,
                data_dir=data_dir,
            )
            self.assertNotEqual(go_res.get("terminationBehavior"), "terminate")

            # 4. Already active Swarm coordinator never re-triggers Pre-Swarm Hygiene Gate.
            coord_res = process_antigravity_pre_invocation(
                {"conversationId": "conv-active-coord", "lastUserInput": "/swarm status check", "modelName": "Gemini 4 Neon"},
                port=0,
                data_dir=data_dir,
            )
            self.assertNotEqual(coord_res.get("terminationBehavior"), "terminate")

    def test_worker_handling_cold_cache_spend_cap_doom_loop_and_preserved_shields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            pf = PreflightFilter(config_path=data_dir / "filter_rules.json", log_path=data_dir / "filter_events.jsonl")
            pf.save_config(
                {
                    "task_max_tool_calls": 5,
                    "task_max_fresh_tokens": 50_000,
                    "cold_cache_autonomous_policy": "warn_only",
                }
            )
            now = time.time()
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {
                        "conv-worker": {
                            "title": "Worker-1",
                            "model": "Gemini 4 Hydrogen",
                            "current_context": 110_000,
                            "total_fresh_input": 200_000,
                            "ttl_remaining_s": 0.0,
                            "last_touch_ts": now - 400.0,
                            "parent_session_id": "conv-coord",
                            "nesting_depth": 1,
                            "agent_name": "shield-optimizer",
                        }
                    },
                },
            )

            # 1. Cold-Cache Guard NEVER terminates worker.
            pre = process_antigravity_pre_invocation(
                {"conversationId": "conv-worker", "lastUserInput": "Run assigned task", "modelName": "Gemini 4 Hydrogen"},
                port=0,
                data_dir=data_dir,
            )
            self.assertNotEqual(pre.get("terminationBehavior"), "terminate")

            # 2. Task Spend Cap treats worker as autonomous (no force_ask even after >5 tool calls).
            for i in range(8):
                r = process_antigravity_pre_tool(
                    {"conversationId": "conv-worker", "toolCall": {"id": f"w{i}", "name": "grep_search", "args": {"Query": f"q{i}"}}},
                    data_dir=data_dir,
                )
                self.assertEqual(r["decision"], "allow")

            # 3. Doom-Loop Breaker returns 'deny' (not 'force_ask') for worker.
            bad_tool = {"id": "d1", "name": "run_command", "args": {"CommandLine": "python broken.py"}}
            for step in range(3):
                process_antigravity_post_tool(
                    {"conversationId": "conv-worker", "toolCall": bad_tool, "stepIdx": step + 1, "error": "exit 1"},
                    data_dir=data_dir,
                )
            doom_out = process_antigravity_pre_tool(
                {"conversationId": "conv-worker", "toolCall": bad_tool, "modelName": "Gemini 4 Hydrogen"},
                data_dir=data_dir,
            )
            self.assertEqual(doom_out["decision"], "deny")
            self.assertIn("Worker", doom_out["reason"])

            # 4. Duplicate-Read Guard, Bloat Shield, and Output Diet remain active on worker!
            sample = root / "mod.py"
            sample.write_text("x = 1\n" * 200, encoding="utf-8")
            process_antigravity_post_tool(
                {
                    "conversationId": "conv-worker",
                    "stepIdx": 5,
                    "toolCall": {"id": "r1", "name": "read_file", "args": {"Path": str(sample), "StartLine": 1, "EndLine": 100}},
                },
                data_dir=data_dir,
            )
            dup_out = process_antigravity_pre_tool(
                {
                    "conversationId": "conv-worker",
                    "toolCall": {"id": "r2", "name": "read_file", "args": {"Path": str(sample), "StartLine": 1, "EndLine": 80}},
                },
                data_dir=data_dir,
            )
            self.assertEqual(dup_out["decision"], "deny")
            self.assertIn("Duplicate-Read Guard", dup_out["reason"])

            big_file = root / "huge.log"
            big_file.write_text("verbose log line\n" * 6000, encoding="utf-8")
            bloat_out = process_antigravity_pre_tool(
                {
                    "conversationId": "conv-worker",
                    "toolCall": {"id": "b1", "name": "read_file", "args": {"Path": str(big_file)}},
                },
                data_dir=data_dir,
            )
            self.assertEqual(bloat_out["decision"], "allow")
            self.assertEqual(bloat_out["overwrite"], {"StartLine": 1, "EndLine": 450})

            diet_out = process_antigravity_pre_tool(
                {
                    "conversationId": "conv-worker",
                    "toolCall": {"id": "c1", "name": "run_command", "args": {"CommandLine": "pytest tests/"}},
                },
                data_dir=data_dir,
            )
            self.assertEqual(diet_out["decision"], "allow")
            self.assertIn("kv_cache_hud.cmd_filter", diet_out["overwrite"]["CommandLine"])

    def test_quota_guardian_suppresses_tpu_worker_active_swarm_and_resumes_when_idle(self) -> None:
        guardian = QuotaGuardian(enable_os_toast=False)
        settings = HudSettings(guard_mode="auto", auto_guard_tokens=50_000)
        now = 1280.0

        coord = SessionLedger(
            session_id="s-coord",
            transcript_path=Path("coord.jsonl"),
            title="Coordinator",
            last_touch_ts=1000.0,
            not_fully_idle=True,
            pending_hint="IDLE",
        )
        coord.steps.append(_make_step(1, 1000.0, ctx=140_000, tools=["swarm_wait"]))

        worker = SessionLedger(
            session_id="s-worker",
            transcript_path=Path("worker.jsonl"),
            title="Worker",
            parent_session_id="s-coord",
            nesting_depth=1,
            last_touch_ts=1000.0,
            db_status="CASCADE_RUN_STATUS_RUNNING",
            pending_hint="WAITING_TPU",
        )
        worker.steps.append(_make_step(1, 1000.0, ctx=90_000))

        thinking_user = SessionLedger(
            session_id="s-think",
            transcript_path=Path("think.jsonl"),
            title="Long Thinker",
            last_touch_ts=1000.0,
            pending_hint="WAITING_TPU",
        )
        thinking_user.steps.append(_make_step(1, 1000.0, ctx=110_000))

        sessions = {"s-coord": coord, "s-worker": worker, "s-think": thinking_user}
        fsm_by_sid = {
            "s-coord": {"ttl_remaining_s": 20.0, "phase": PHASE_IDLE, "total_tpu_wait_s": 0.0},
            "s-worker": {"ttl_remaining_s": 20.0, "phase": PHASE_THINKING, "total_tpu_wait_s": 40.0},
            "s-think": {"ttl_remaining_s": 20.0, "phase": PHASE_UPLOAD_TTFB, "total_tpu_wait_s": 30.0},
        }

        # All 3 suppressed (active coordinator, worker, WAITING_TPU).
        out_busy = guardian.evaluate_all(now, sessions, fsm_by_sid, "s-coord", {}, settings)
        self.assertEqual(out_busy["triggered_alerts"], [])
        self.assertIsNone(out_busy["triggered_alert"])

        # Workers finish & coordinator returns idle -> normal protection resumes immediately!
        worker.db_status = "CASCADE_RUN_STATUS_IDLE"
        worker.not_fully_idle = False
        worker.pending_hint = "IDLE"
        coord.not_fully_idle = False
        coord.pending_hint = "IDLE"
        thinking_user.pending_hint = "IDLE"
        fsm_by_sid["s-worker"]["phase"] = PHASE_IDLE
        fsm_by_sid["s-think"]["phase"] = PHASE_IDLE

        out_idle = guardian.evaluate_all(now + 2.0, sessions, fsm_by_sid, "s-coord", {}, settings)
        alerted_sids = {a["session_id"] for a in out_idle["triggered_alerts"]}
        self.assertIn("s-coord", alerted_sids)
        self.assertIn("s-think", alerted_sids)
        # Worker remains suppressed even when idle (nesting_depth > 0).
        self.assertNotIn("s-worker", alerted_sids)

    def test_server_snapshot_and_summary_include_swarm_metadata_and_totals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy = root / "agy"
            (agy / "brain").mkdir(parents=True)
            data_dir = root / "data"
            engine = HudEngine(antigravity_dir=agy, data_dir=data_dir, enable_os_toast=False, plugin_mode=True)
            now = time.time()

            coord = SessionLedger(
                session_id="coord-1",
                transcript_path=root / "c.jsonl",
                title="Swarm Boss",
                file_mtime=now,
                last_touch_ts=now - 10.0,
                total_fresh_input=50_000,
                not_fully_idle=True,
                pending_hint="TOOL_LOCAL",
            )
            coord.steps.append(_make_step(1, now - 10.0, ctx=80_000, fresh=50_000, tools=["swarm"]))

            w_active = SessionLedger(
                session_id="w-1",
                transcript_path=root / "w1.jsonl",
                title="Worker Active",
                parent_session_id="coord-1",
                nesting_depth=1,
                agent_name="shield-optimizer",
                file_mtime=now - 5.0,
                last_touch_ts=now - 5.0,
                total_fresh_input=30_000,
                db_status="CASCADE_RUN_STATUS_RUNNING",
            )
            w_active.steps.append(_make_step(1, now - 5.0, ctx=40_000, fresh=30_000))

            w_old = SessionLedger(
                session_id="w-2",
                transcript_path=root / "w2.jsonl",
                title="Worker Done",
                parent_session_id="coord-1",
                nesting_depth=1,
                agent_name="bug-hunter",
                file_mtime=now - 600.0,
                last_touch_ts=now - 600.0,
                total_fresh_input=20_000,
            )
            w_old.steps.append(_make_step(1, now - 600.0, ctx=30_000, fresh=20_000))

            engine.transcript.sessions = {"coord-1": coord, "w-1": w_active, "w-2": w_old}
            state, _ = engine.tick_once(force_all=True)

            by_sid = {s["session_id"]: s for s in state["sessions"]}
            self.assertTrue(by_sid["coord-1"]["is_swarm_coordinator"])
            self.assertFalse(by_sid["coord-1"]["is_worker"])
            self.assertEqual(by_sid["coord-1"]["active_children_count"], 1)
            self.assertEqual(by_sid["coord-1"]["total_children_count"], 2)
            self.assertEqual(by_sid["coord-1"]["swarm_total_fresh"], 100_000)

            self.assertTrue(by_sid["w-1"]["is_worker"])
            self.assertFalse(by_sid["w-1"]["is_swarm_coordinator"])

            snap = read_hud_snapshot(data_dir, max_age_s=30.0)
            assert snap is not None
            snap_coord = snap["sessions"]["coord-1"]
            self.assertTrue(snap_coord["has_swarm_tools"])
            self.assertEqual(snap_coord["active_children_count"], 1)
            self.assertEqual(snap_coord["total_children_count"], 2)
            self.assertTrue(snap_coord["not_fully_idle"])
            self.assertEqual(snap_coord["pending_hint"], "TOOL_LOCAL")

            snap_w1 = snap["sessions"]["w-1"]
            self.assertEqual(snap_w1["parent_session_id"], "coord-1")
            self.assertEqual(snap_w1["nesting_depth"], 1)
            self.assertEqual(snap_w1["agent_name"], "shield-optimizer")
            self.assertTrue(snap_w1["is_running"])

    def test_filter_config_backward_compat_and_transcript_tail_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            legacy_path = root / "legacy_rules.json"
            legacy_path.write_text(
                json.dumps({"mode": "standard", "cold_cache_min_tokens": 90000}),
                encoding="utf-8",
            )
            cfg = FilterConfig.load(legacy_path)
            self.assertEqual(cfg.cold_cache_autonomous_policy, "warn_only")
            self.assertTrue(cfg.pre_swarm_hygiene_enabled)
            self.assertEqual(cfg.pre_swarm_hygiene_tokens, 60000)
            self.assertEqual(cfg.cold_cache_min_tokens, 90000)

            pf = PreflightFilter(config_path=legacy_path, log_path=root / "events.jsonl")
            pf.save_config(
                {
                    "cold_cache_autonomous_policy": "bypass",
                    "pre_swarm_hygiene_enabled": False,
                    "pre_swarm_hygiene_tokens": 120000,
                }
            )
            reloaded = FilterConfig.load(legacy_path)
            self.assertEqual(reloaded.cold_cache_autonomous_policy, "bypass")
            self.assertFalse(reloaded.pre_swarm_hygiene_enabled)
            self.assertEqual(reloaded.pre_swarm_hygiene_tokens, 120000)

            # Missing, empty, and >8KB tail lines are handled safely without raising.
            self.assertFalse(_inspect_transcript_tail(str(root / "missing.jsonl"))["available"])
            empty_f = root / "empty.jsonl"
            empty_f.write_text("", encoding="utf-8")
            self.assertFalse(_inspect_transcript_tail(str(empty_f))["available"])

            huge_f = root / "huge.jsonl"
            _write_transcript(
                huge_f,
                [
                    {"type": "USER_INPUT", "step_index": 5, "content": "start task"},
                    {"type": "GENERIC", "step_index": 6, "content": "x" * 12000},
                ],
                crlf=True,
            )
            tail = _inspect_transcript_tail(str(huge_f))
            self.assertTrue(tail["available"])
            self.assertEqual(tail["last_type"], "GENERIC")
            self.assertEqual(tail["last_step_index"], 6)
            self.assertEqual(tail["last_user_step_index"], 5)

    def test_p0_1_and_p1_1_idle_historical_swarm_rearms_and_no_ghost_active_children(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy = root / "agy"
            (agy / "brain").mkdir(parents=True)
            data_dir = root / "data"
            engine = HudEngine(antigravity_dir=agy, data_dir=data_dir, enable_os_toast=False, plugin_mode=True)
            now = time.time()

            # Coordinator finished Swarm earlier; all workers are now IDLE (even though updated 10s ago & warm TTL).
            coord = SessionLedger(
                session_id="coord-idle",
                transcript_path=root / "c.jsonl",
                title="Done Swarm",
                file_mtime=now - 400.0,
                last_touch_ts=now - 400.0,
                not_fully_idle=False,
                db_status="CASCADE_RUN_STATUS_IDLE",
                pending_hint="IDLE",
            )
            coord.steps.append(_make_step(1, now - 400.0, ctx=140_000, tools=["swarm_wait"]))

            w_just_finished = SessionLedger(
                session_id="w-done-recent",
                transcript_path=root / "w.jsonl",
                title="Worker Finished 10s Ago",
                parent_session_id="coord-idle",
                nesting_depth=1,
                file_mtime=now - 10.0,
                last_touch_ts=now - 10.0,
                not_fully_idle=False,
                db_status="CASCADE_RUN_STATUS_IDLE",
                pending_hint="IDLE",
            )
            w_just_finished.steps.append(_make_step(1, now - 10.0, ctx=30_000))

            engine.transcript.sessions = {"coord-idle": coord, "w-done-recent": w_just_finished}
            state, _ = engine.tick_once(force_all=True)

            # P1-1: IDLE worker updated 10s ago MUST NOT count as active child.
            by_sid = {s["session_id"]: s for s in state["sessions"]}
            self.assertEqual(by_sid["coord-idle"]["active_children_count"], 0)
            self.assertEqual(by_sid["coord-idle"]["total_children_count"], 1)

            # P0-1: Idle coordinator with historical has_swarm_tools=True MUST re-engage Cold-Cache Guard.
            blocked = process_antigravity_pre_invocation(
                {"conversationId": "coord-idle", "lastUserInput": "làm tiếp task mới", "modelName": "Gemini 4 Neon"},
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(blocked.get("terminationBehavior"), "terminate")
            self.assertIn("Cold-Cache Guard", blocked["injectSteps"][0]["errorMessage"]["userMessage"])

    def test_p0_2_eight_concurrent_worker_processes_zero_lost_updates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            sample_file = root / "shared.py"
            sample_file.write_text("a = 1\n" * 100, encoding="utf-8")
            repo_root = Path(__file__).resolve().parent.parent

            worker_code = "\n".join(
                [
                    "import sys",
                    "from pathlib import Path",
                    "from kv_cache_hud.hook_ipc import (",
                    "    append_hook_event, check_and_increment_task_budget, mark_post_invocation_seen,",
                    "    record_code_edit, record_cold_cache_block, record_doom_loop_outcome, record_successful_read,",
                    ")",
                    "data_dir, cid, target = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])",
                    "for _ in range(4):",
                    "    record_doom_loop_outcome(data_dir, cid, 'run_command:fail', True)",
                    "record_successful_read(data_dir, cid, target, 1, 50, step_idx=2)",
                    "check_and_increment_task_budget(data_dir, cid, max_tool_calls=25, current_total_fresh=1000)",
                    "record_code_edit(data_dir, cid, target)",
                    "mark_post_invocation_seen(data_dir, cid, 'k1')",
                    "record_cold_cache_block(data_dir, cid, 1000.0, 1, 'h1')",
                    "append_hook_event(data_dir, {'kind': 'pre_swarm_hygiene', 'conversation_id': cid})",
                ]
            )

            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", worker_code, str(data_dir), f"worker-proc-{idx}", str(sample_file)],
                    cwd=str(repo_root),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                for idx in range(8)
            ]
            try:
                for p in procs:
                    _, stderr = p.communicate(timeout=20)
                    self.assertEqual(p.returncode, 0, msg=stderr.decode("utf-8", errors="replace"))
            finally:
                for p in procs:
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    if p.stdout is not None:
                        p.stdout.close()
                    if p.stderr is not None:
                        p.stderr.close()

            # Verify 100% (8/8) per-conversation shard states persisted with zero lost writes.
            for idx in range(8):
                cid = f"worker-proc-{idx}"
                self.assertEqual(check_doom_loop_streak(data_dir, cid, "run_command:fail", threshold=3), 4)
                self.assertIsNotNone(check_duplicate_read(data_dir, cid, sample_file, 1, 50))
                self.assertEqual(consume_unverified_edits(data_dir, cid, clear=False), ["shared.py"])
                self.assertFalse(mark_post_invocation_seen(data_dir, cid, "k1"))
                self.assertFalse(check_cold_cache_circuit_breaker(data_dir, cid, 1000.0, 1, "h1"))

            lines = [ln for ln in (data_dir / "hook_events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 8)

    def test_p0_3_malformed_numeric_payload_and_config_never_crash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            data_dir.mkdir()
            (data_dir / "filter_rules.json").write_text(
                json.dumps(
                    {
                        "cold_cache_min_tokens": "not_a_number",
                        "pre_swarm_hygiene_tokens": None,
                        "doom_loop_threshold": True,
                        "task_max_tool_calls": "abc",
                        "cold_cache_autonomous_policy": "invalid_policy",
                    }
                ),
                encoding="utf-8",
            )
            cfg = FilterConfig.load(data_dir / "filter_rules.json")
            self.assertEqual(cfg.cold_cache_min_tokens, 80000)
            self.assertEqual(cfg.pre_swarm_hygiene_tokens, 60000)
            self.assertEqual(cfg.doom_loop_threshold, 3)
            self.assertEqual(cfg.task_max_tool_calls, 25)
            self.assertEqual(cfg.cold_cache_autonomous_policy, "warn_only")

            pf = PreflightFilter(config_path=data_dir / "filter_rules.json", log_path=data_dir / "events.jsonl")
            pf.save_config({"pre_swarm_hygiene_tokens": "broken", "cold_cache_min_tokens": False})
            self.assertEqual(pf.config.pre_swarm_hygiene_tokens, 60000)
            self.assertEqual(pf.config.cold_cache_min_tokens, 80000)

            out_pre = process_antigravity_pre_invocation(
                {
                    "conversationId": "c-bad",
                    "lastUserInput": "hello",
                    "invocationNum": "bad",
                    "nestingDepth": "nope",
                },
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(out_pre, {})
            out_post = process_antigravity_post_tool(
                {
                    "conversationId": "c-bad",
                    "stepIdx": "not_int",
                    "toolCall": {"id": "1", "name": "grep_search", "args": {}},
                },
                data_dir=data_dir,
            )
            self.assertEqual(out_post, {})

    def test_p1_2_transcript_tail_huge_line_system_msg_and_unflushed_user_input(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            now = time.time()

            # 1. Giant >270KB truncated trailing line -> repeated prompt MUST NOT be treated as fresh turn.
            giant = root / "giant.jsonl"
            _write_transcript(
                giant,
                [
                    {"type": "USER_INPUT", "step_index": 1, "content": "analyze huge dump"},
                    {"type": "GENERIC", "step_index": 2, "content": "A" * 280_000},
                ],
            )
            tail_giant = _inspect_transcript_tail(str(giant))
            self.assertTrue(tail_giant["tail_truncated"])
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {"c-giant": {"current_context": 150_000, "last_touch_ts": now - 50.0}},
                },
            )
            # Initial evaluation records prompt hash while warm.
            process_antigravity_pre_invocation(
                {"conversationId": "c-giant", "lastUserInput": "analyze huge dump", "modelName": "G4"},
                port=0,
                data_dir=data_dir,
            )
            # Now TTL expires during huge tool output; same prompt + truncated tail -> NOT terminated.
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {"c-giant": {"current_context": 150_000, "last_touch_ts": now - 400.0}},
                },
            )
            out_giant = process_antigravity_pre_invocation(
                {
                    "conversationId": "c-giant",
                    "lastUserInput": "analyze huge dump",
                    "modelName": "G4",
                    "transcriptPath": str(giant),
                    "invocationNum": 1,
                },
                port=0,
                data_dir=data_dir,
            )
            self.assertNotEqual(out_giant.get("terminationBehavior"), "terminate")

            # 2. Benign SYSTEM_MESSAGE right after USER_INPUT -> fresh turn (blocks on expired heavy session).
            benign_tr = root / "benign.jsonl"
            _write_transcript(
                benign_tr,
                [
                    {"type": "USER_INPUT", "step_index": 5, "content": "fix bug"},
                    {"type": "SYSTEM_MESSAGE", "step_index": 6, "content": "Repository skeleton loaded."},
                ],
            )
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {"c-benign": {"current_context": 130_000, "last_touch_ts": now - 400.0}},
                },
            )
            out_benign = process_antigravity_pre_invocation(
                {
                    "conversationId": "c-benign",
                    "lastUserInput": "fix bug",
                    "modelName": "G4",
                    "transcriptPath": str(benign_tr),
                    "invocationNum": 1,
                },
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(out_benign.get("terminationBehavior"), "terminate")

            # Wakeup SYSTEM_MESSAGE right after USER_INPUT -> NOT fresh turn.
            wakeup_tr = root / "wakeup.jsonl"
            _write_transcript(
                wakeup_tr,
                [
                    {"type": "USER_INPUT", "step_index": 5, "content": "fix bug"},
                    {"type": "SYSTEM_MESSAGE", "step_index": 6, "content": "Stop hook blocked termination: [board] ping"},
                ],
            )
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {"c-wake": {"current_context": 130_000, "last_touch_ts": now - 400.0}},
                },
            )
            out_wake = process_antigravity_pre_invocation(
                {
                    "conversationId": "c-wake",
                    "lastUserInput": "fix bug",
                    "modelName": "G4",
                    "transcriptPath": str(wakeup_tr),
                    "invocationNum": 1,
                },
                port=0,
                data_dir=data_dir,
            )
            self.assertNotEqual(out_wake.get("terminationBehavior"), "terminate")

            # 3. Unflushed USER_INPUT lag (tail ends with PLANNER_RESPONSE):
            #    new prompt -> fresh (blocks); repeated prompt -> not fresh (passes).
            lag_tr = root / "lag.jsonl"
            _write_transcript(
                lag_tr,
                [
                    {"type": "USER_INPUT", "step_index": 1, "content": "first prompt"},
                    {"type": "PLANNER_RESPONSE", "step_index": 2, "status": "DONE"},
                ],
            )
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {"c-lag": {"current_context": 130_000, "last_touch_ts": now - 50.0}},
                },
            )
            process_antigravity_pre_invocation(
                {"conversationId": "c-lag", "lastUserInput": "first prompt", "modelName": "G4"},
                port=0,
                data_dir=data_dir,
            )
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {"c-lag": {"current_context": 130_000, "last_touch_ts": now - 400.0}},
                },
            )
            # Same prompt with PLANNER_RESPONSE tail -> NOT fresh.
            out_same = process_antigravity_pre_invocation(
                {
                    "conversationId": "c-lag",
                    "lastUserInput": "first prompt",
                    "modelName": "G4",
                    "transcriptPath": str(lag_tr),
                    "invocationNum": 1,
                },
                port=0,
                data_dir=data_dir,
            )
            self.assertNotEqual(out_same.get("terminationBehavior"), "terminate")

            # Genuinely NEW prompt with PLANNER_RESPONSE tail -> fresh -> Cold-Cache Guard triggers!
            out_new = process_antigravity_pre_invocation(
                {
                    "conversationId": "c-lag",
                    "lastUserInput": "brand new second prompt",
                    "modelName": "G4",
                    "transcriptPath": str(lag_tr),
                    "invocationNum": 1,
                },
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(out_new.get("terminationBehavior"), "terminate")

    def test_p1_3_circuit_breaker_rearms_repeated_prompt_in_later_expired_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            p_hash = compute_prompt_hash("tiếp tục")
            # Cycle 1 blocked at touch_ts=1000.0
            record_cold_cache_block(data_dir, "c-repeat", touch_ts=1000.0, user_step_idx=0, prompt_hash=p_hash, now=1400.0)
            # Same cycle (touch_ts=1000.0) -> tripped (False)
            self.assertFalse(check_cold_cache_circuit_breaker(data_dir, "c-repeat", 1000.0, 0, p_hash, now=1401.0))
            # Later cycle after a PLANNER_RESPONSE advanced touch_ts to 1450.0 -> re-armed (True) even for same prompt!
            self.assertTrue(check_cold_cache_circuit_breaker(data_dir, "c-repeat", 1450.0, 0, p_hash, now=1850.0))

    def test_p1_4_slash_command_anchors_reject_prose_false_positives(self) -> None:
        prose_swarm = {"lastUserInput": "Please fix the regex for /swarm and /teamwork in hook_gate.py"}
        prose_goal = {"lastUserInput": "Check why /goal mode failed on line 50"}
        self.assertFalse(_detect_execution_context(prose_swarm, None)["is_swarm_prompt"])
        self.assertFalse(_detect_execution_context(prose_goal, None)["is_goal_mode"])

        leading_both = {"lastUserInput": "/goal /swarm implement phase 2"}
        ctx_both = _detect_execution_context(leading_both, None)
        self.assertTrue(ctx_both["is_goal_mode"])
        self.assertTrue(ctx_both["is_swarm_prompt"])

        go_swarm = {"lastUserInput": "!go /swarm run audit"}
        self.assertTrue(_detect_execution_context(go_swarm, None)["is_swarm_prompt"])

        trailing_line_goal = {"lastUserInput": "Implement feature X\n/goal "}
        self.assertTrue(_detect_execution_context(trailing_line_goal, None)["is_goal_mode"])

    def test_p1_5_p1_6_p2_3_worker_stale_topology_session_start_stop_and_cont_active(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            ws = root / "repo"
            ws.mkdir()
            (ws / "main.py").write_text("print('ok')\n", encoding="utf-8")

            # Write a STALE snapshot (1 hour old!) containing worker topology.
            stale_ts = time.time() - 3600.0
            write_hud_snapshot(
                data_dir,
                {
                    "ts": stale_ts,
                    "ttl_seconds": 300.0,
                    "sessions": {
                        "w-stale": {
                            "parent_session_id": "coord-1",
                            "nesting_depth": 1,
                            "agent_name": "bug-hunter",
                            "current_context": 90_000,
                            "total_fresh_input": 500_000,
                            "last_touch_ts": stale_ts,
                        }
                    },
                },
            )

            # P1-5 & P1-6: SessionStart skips repo skeleton for worker even with stale snapshot.
            ss_worker = process_antigravity_session_start(
                {"conversationId": "w-stale", "workspacePaths": [str(ws)]},
                data_dir=data_dir,
            )
            self.assertEqual(ss_worker, {})

            # Main user session still gets repo skeleton.
            ss_main = process_antigravity_session_start(
                {"conversationId": "main-1", "workspacePaths": [str(ws)]},
                data_dir=data_dir,
            )
            self.assertIn("injectSteps", ss_main)

            # P1-6: PreToolUse Doom-Loop still recognizes worker from stale snapshot -> 'deny' (not 'force_ask').
            bad_cmd = {"id": "t1", "name": "run_command", "args": {"CommandLine": "python fail.py"}}
            for i in range(3):
                process_antigravity_post_tool(
                    {"conversationId": "w-stale", "toolCall": bad_cmd, "stepIdx": i + 1, "error": "err"},
                    data_dir=data_dir,
                )
            doom = process_antigravity_pre_tool(
                {"conversationId": "w-stale", "toolCall": bad_cmd, "modelName": "G4"},
                data_dir=data_dir,
            )
            self.assertEqual(doom["decision"], "deny")

            # P1-5: Stop verification gate is skipped on workers even in strict mode.
            pf = PreflightFilter(config_path=data_dir / "filter_rules.json", log_path=data_dir / "events.jsonl")
            pf.save_config({"stop_verify_strict_continue": True})
            process_antigravity_post_tool(
                {"conversationId": "w-stale", "toolCall": {"id": "e1", "name": "edit_file", "args": {"Path": str(ws / "main.py")}}},
                data_dir=data_dir,
            )
            stop_worker = process_antigravity_stop(
                {"conversationId": "w-stale", "terminationReason": "NO_TOOL_CALL", "continuationActive": False},
                data_dir=data_dir,
            )
            self.assertEqual(stop_worker, {})

            # P2-3: Non-worker continuationActive=True Stop MUST NOT wipe unverified edits prematurely.
            process_antigravity_post_tool(
                {"conversationId": "main-1", "toolCall": {"id": "e2", "name": "edit_file", "args": {"Path": str(ws / "main.py")}}},
                data_dir=data_dir,
            )
            stop_cont = process_antigravity_stop(
                {"conversationId": "main-1", "terminationReason": "NO_TOOL_CALL", "continuationActive": True},
                data_dir=data_dir,
            )
            self.assertEqual(stop_cont, {})
            # Final Stop afterwards still catches main.py and forces verify continue!
            stop_final = process_antigravity_stop(
                {"conversationId": "main-1", "terminationReason": "NO_TOOL_CALL", "continuationActive": False},
                data_dir=data_dir,
            )
            self.assertEqual(stop_final.get("decision"), "continue")

    def test_p1_7_p1_8_p2_1_p2_2_focus_dock_sorting_swarm_tools_block_audit_and_tailer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy = root / "agy"
            (agy / "brain").mkdir(parents=True)
            data_dir = root / "data"
            engine = HudEngine(antigravity_dir=agy, data_dir=data_dir, enable_os_toast=False, plugin_mode=True)
            engine.tick_once(force_all=True)  # initialize tailer offset

            now = time.time()
            coord = SessionLedger(
                session_id="top-coord",
                transcript_path=root / "coord.jsonl",
                title="Top Coordinator",
                file_mtime=now - 30.0,
                last_touch_ts=now - 30.0,
            )
            coord.steps.append(_make_step(1, now - 30.0, ctx=90_000, tools=["define_subagent"]))
            engine.transcript.sessions["top-coord"] = coord

            for idx in range(7):
                w = SessionLedger(
                    session_id=f"w-{idx}",
                    transcript_path=root / f"w{idx}.jsonl",
                    title=f"Worker {idx}",
                    parent_session_id="top-coord",
                    nesting_depth=1,
                    file_mtime=now - idx,
                    last_touch_ts=now - idx,
                    db_status="CASCADE_RUN_STATUS_RUNNING",
                )
                w.steps.append(_make_step(1, now - idx, ctx=20_000, tools=["send_message"]))
                engine.transcript.sessions[w.session_id] = w

            # Worker fires hook event -> P1-7: _active_ledger resolves up to top-coord!
            process_antigravity_pre_tool(
                {"conversationId": "w-0", "toolCall": {"id": "t1", "name": "grep_search", "args": {"Query": "x"}}},
                data_dir=data_dir,
            )
            # Trigger Pre-Swarm Hygiene event -> P2-2: tracked in pre_swarm_hygiene_blocks_count!
            write_hud_snapshot(
                data_dir,
                {
                    "ts": now,
                    "ttl_seconds": 300.0,
                    "sessions": {"c-hyg": {"current_context": 90_000, "last_touch_ts": now - 10.0}},
                },
            )
            process_antigravity_pre_invocation(
                {"conversationId": "c-hyg", "lastUserInput": "/swarm run workers", "modelName": "G4"},
                port=0,
                data_dir=data_dir,
            )

            state, _ = engine.tick_once(force_all=True)
            # P1-7: Active session stays anchored on top-coord, and live_sessions puts top-coord first ahead of workers.
            self.assertEqual(state["active_session"]["session_id"], "top-coord")
            self.assertEqual(state["live_sessions"][0]["session_id"], "top-coord")
            # P1-8: define_subagent detected as Swarm tool.
            self.assertTrue(state["active_session"]["has_swarm_tools"])
            # P2-2: pre_swarm_hygiene counter surfaced in state["preflight"].
            self.assertEqual(state["preflight"]["pre_swarm_hygiene_blocks_count"], 1)

            # P2-1: Mid-turn (invocationNum=2) hard BLOCK still writes masked audit event to filter_events.jsonl.
            pf = PreflightFilter(config_path=data_dir / "filter_rules.json", log_path=data_dir / "filter_events.jsonl")
            pf.clear_events()
            fake_key = "sk-" + "ant-api03-" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
            blk = process_antigravity_pre_invocation(
                {
                    "conversationId": "c-mid-blk",
                    "lastUserInput": f"Leak {fake_key}",
                    "modelName": "claude-sonnet-4",
                    "invocationNum": 2,
                },
                port=0,
                data_dir=data_dir,
            )
            self.assertEqual(blk.get("terminationBehavior"), "terminate")
            events = pf.recent_events()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["decision"], "BLOCK")
            self.assertNotIn(fake_key, events[0]["snippet"])


if __name__ == "__main__":
    unittest.main()
