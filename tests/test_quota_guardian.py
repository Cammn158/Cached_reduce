import time
import unittest
from pathlib import Path

from kv_cache_hud.config import HudSettings
from kv_cache_hud.handoff_builder import build_handoff_prompt
from kv_cache_hud.network_tuner import read_windows_keepalive
from kv_cache_hud.quota_guardian import (
    QuotaGuardian,
    SavingsTracker,
    classify_cache_miss,
    diagnose_network_health,
)
from kv_cache_hud.step_fsm import PHASE_THINKING
from kv_cache_hud.transcript_watcher import SessionLedger, StepRecord


class TestQuotaGuardian(unittest.TestCase):
    def test_classify_4_cache_miss_causes(self) -> None:
        self.assertEqual(classify_cache_miss(50000, 48000, 10.0, False, False), "")
        self.assertEqual(classify_cache_miss(50000, 0, 10.0, True, False), "MODEL_CHANGE")
        self.assertEqual(classify_cache_miss(50000, 0, 305.0, False, False), "TTL_TIMEOUT")
        self.assertEqual(classify_cache_miss(50000, 0, 40.0, False, True), "SOCKET_ENDPOINT_SWITCH")
        self.assertEqual(classify_cache_miss(50000, 0, 40.0, False, False), "CONTEXT_TRUNCATION_OR_RESET")

    def test_network_diagnosis_blackhole_vs_healthy(self) -> None:
        unavail = diagnose_network_health(
            PHASE_THINKING, 65.0, {"estats_enabled": False, "established_count": 0, "stalled_socket_count": 0}
        )
        self.assertEqual(unavail["status"], "UNAVAILABLE_USER_MODE")

        stall = diagnose_network_health(
            PHASE_THINKING,
            65.0,
            {"estats_enabled": True, "established_count": 1, "stalled_socket_count": 0, "retrans_delta": 6, "smoothed_rtt_ms": 40},
        )
        self.assertEqual(stall["status"], "NETWORK_STALL_SUSPECTED")

        healthy = diagnose_network_health(
            PHASE_THINKING,
            120.0,
            {"estats_enabled": True, "established_count": 3, "stalled_socket_count": 0, "retrans_delta": 0, "smoothed_rtt_ms": 25},
        )
        self.assertEqual(healthy["status"], "HEALTHY_TPU_THINKING")

    def test_auto_guard_threshold_and_milestone_dedup(self) -> None:
        guardian = QuotaGuardian(enable_os_toast=False)
        settings = HudSettings(guard_mode="auto", auto_guard_tokens=50000)
        ledger = SessionLedger(
            session_id="s-guard",
            transcript_path=Path("dummy.jsonl"),
            last_touch_ts=1000.0,
            current_model="G4 Carbon",
            first_user_prompt="Fix KV cache pipeline",
            recent_files=["kv_cache_hud/step_fsm.py"],
        )
        small_step = StepRecord(
            step_index=1, llm_step_num=1, created_at="", timestamp=1000.0,
            input_tokens=20000, cache_read_tokens=0, output_tokens=500,
            context_tokens=20000, cache_ratio=0.0, fresh_ratio=1.0,
            delta_context=20000, is_bloat=False, is_cache_miss=False,
            miss_reason="", model="G4 Carbon", model_changed=False, gap_seconds=0.0,
        )
        ledger.steps.append(small_step)

        res_standby = guardian.evaluate(1280.0, ledger, {"ttl_remaining_s": 20.0}, {}, settings)
        self.assertFalse(res_standby["guard_active"])
        self.assertIsNone(res_standby["triggered_alert"])

        # Cross 50k threshold -> auto guard activates and fires 30s milestone once
        big_step = StepRecord(
            step_index=2, llm_step_num=2, created_at="", timestamp=1000.0,
            input_tokens=40000, cache_read_tokens=20000, output_tokens=800,
            context_tokens=60000, cache_ratio=0.33, fresh_ratio=0.67,
            delta_context=40000, is_bloat=True, is_cache_miss=False,
            miss_reason="", model="G4 Carbon", model_changed=False, gap_seconds=10.0,
        )
        ledger.steps.append(big_step)

        res_warn1 = guardian.evaluate(1275.0, ledger, {"ttl_remaining_s": 25.0}, {}, settings)
        self.assertTrue(res_warn1["guard_active"])
        self.assertIsNotNone(res_warn1["triggered_alert"])
        self.assertEqual(res_warn1["triggered_alert"]["milestone"], 30)

        # Same milestone in same cycle must NOT fire again
        res_warn2 = guardian.evaluate(1276.0, ledger, {"ttl_remaining_s": 24.0}, {}, settings)
        self.assertIsNone(res_warn2["triggered_alert"])

        # Crossing 0s fires CRITICAL milestone
        res_crit = guardian.evaluate(1301.0, ledger, {"ttl_remaining_s": 0.0}, {}, settings)
        self.assertIsNotNone(res_crit["triggered_alert"])
        self.assertEqual(res_crit["triggered_alert"]["milestone"], 0)
        self.assertEqual(res_crit["break_even_loss_tokens"], 60000)

        handoff = build_handoff_prompt(ledger)
        self.assertIn("Fix KV cache pipeline", handoff)
        self.assertIn("kv_cache_hud/step_fsm.py", handoff)

    def test_read_windows_keepalive_no_error(self) -> None:
        status = read_windows_keepalive()
        self.assertIn("effective_keepalive_ms", status)
        self.assertGreater(status["effective_keepalive_ms"], 0)

    def test_savings_tracker_live_rescue_and_handoff_no_double_count(self) -> None:
        guardian = QuotaGuardian(enable_os_toast=False)
        settings = HudSettings(guard_mode="auto", auto_guard_tokens=50000)
        tracker = SavingsTracker(started_ts=1000.0)
        ledger = SessionLedger(
            session_id="s-save",
            transcript_path=Path("dummy.jsonl"),
            last_touch_ts=1000.0,
            current_model="G4 Carbon",
        )
        s1 = StepRecord(
            step_index=1, llm_step_num=1, created_at="", timestamp=1000.0,
            input_tokens=50000, cache_read_tokens=0, output_tokens=400,
            context_tokens=50000, cache_ratio=0.0, fresh_ratio=1.0,
            delta_context=50000, is_bloat=False, is_cache_miss=False,
            miss_reason="", model="G4 Carbon", model_changed=False, gap_seconds=0.0,
        )
        ledger.steps.append(s1)

        # Trigger 30s TTL warning on cycle 1000.0
        guard_res = guardian.evaluate(1275.0, ledger, {"ttl_remaining_s": 25.0}, {}, settings)
        self.assertIsNotNone(guard_res["triggered_alert"])

        # Step 2 hits cache after warning -> counted once in live cache and attributed to guard rescue
        s2 = StepRecord(
            step_index=2, llm_step_num=2, created_at="", timestamp=1285.0,
            input_tokens=2000, cache_read_tokens=48000, output_tokens=300,
            context_tokens=50000, cache_ratio=0.96, fresh_ratio=0.04,
            delta_context=0, is_bloat=False, is_cache_miss=False,
            miss_reason="", model="G4 Carbon", model_changed=False, gap_seconds=285.0,
        )
        ledger.steps.append(s2)
        ledger.last_touch_ts = 1285.0
        tracker.record_live_updates({"s-save": ledger}, {"s-save": [s2]}, guardian, settings)
        snap = tracker.to_dict(settings)
        self.assertEqual(snap["observed_cache_read_tokens"]["run"], 48000)
        self.assertFalse(snap["observed_cache_read_tokens"]["claimed_as_kenshield_savings"])
        self.assertEqual(snap["run_guard_rescued_tokens"], 48000)
        self.assertEqual(snap["guard_event_metrics"]["ttl_warning_followup_tokens"]["tokens"], 48000)
        self.assertEqual(snap["run_total_saved_tokens"], 48000)
        self.assertEqual(snap["lifetime_saved_tokens"], 48000)

        # Expired session + copy handoff claims modeled cut-loss once (subtracting shadow tax) and persists cycle key.
        handoff_md = "x" * 1600
        claimed1 = tracker.record_handoff_rescue(
            ledger, handoff_md, 1600.0, 300.0, settings, shadow_tax_tokens=1200, confirmed=True
        )
        claimed2 = tracker.record_handoff_rescue(
            ledger, handoff_md, 1605.0, 300.0, settings, shadow_tax_tokens=1200, confirmed=True
        )
        expected_handoff = 50000 - 400 - 1200
        self.assertEqual(claimed1, expected_handoff)
        self.assertEqual(claimed2, 0)
        snap_after = tracker.to_dict(settings)
        self.assertEqual(snap_after["modeled_handoff_opportunity_tokens"]["lifetime"], expected_handoff)
        self.assertEqual(snap_after["run_total_saved_tokens"], 48000 + expected_handoff)
        self.assertIn("s-save:1285", settings.claimed_handoff_cycles)

        tracker.reset(1610.0, settings)
        snap_reset = tracker.to_dict(settings)
        self.assertEqual(snap_reset["run_total_saved_tokens"], 0)
        self.assertEqual(snap_reset["lifetime_saved_tokens"], 0)
        self.assertEqual(settings.claimed_handoff_cycles, [])

    def test_evaluate_all_alerts_background_warm_session_and_skips_ancient(self) -> None:
        guardian = QuotaGuardian(enable_os_toast=False)
        settings = HudSettings(guard_mode="auto", auto_guard_tokens=50000)

        active_small = SessionLedger(
            session_id="s-active",
            transcript_path=Path("a.jsonl"),
            title="Active Small",
            project_name="esp_nghich",
            last_touch_ts=1290.0,
        )
        active_small.steps.append(
            StepRecord(
                step_index=1, llm_step_num=1, created_at="", timestamp=1290.0,
                input_tokens=10000, cache_read_tokens=0, output_tokens=200,
                context_tokens=10000, cache_ratio=0.0, fresh_ratio=1.0,
                delta_context=10000, is_bloat=False, is_cache_miss=False,
                miss_reason="", model="G4 Neon", model_changed=False, gap_seconds=0.0,
            )
        )

        bg_warm = SessionLedger(
            session_id="s-bg-warm",
            transcript_path=Path("b.jsonl"),
            title="Big Parallel",
            project_name="Tool_bayba",
            last_touch_ts=1000.0,
        )
        bg_warm.steps.append(
            StepRecord(
                step_index=1, llm_step_num=1, created_at="", timestamp=1000.0,
                input_tokens=20000, cache_read_tokens=100000, output_tokens=300,
                context_tokens=120000, cache_ratio=0.83, fresh_ratio=0.17,
                delta_context=20000, is_bloat=False, is_cache_miss=False,
                miss_reason="", model="G4 Carbon", model_changed=False, gap_seconds=10.0,
            )
        )

        ancient = SessionLedger(
            session_id="s-ancient",
            transcript_path=Path("c.jsonl"),
            title="Old Week Ago",
            project_name="old_proj",
            last_touch_ts=100.0,
        )
        ancient.steps.append(
            StepRecord(
                step_index=1, llm_step_num=1, created_at="", timestamp=100.0,
                input_tokens=90000, cache_read_tokens=0, output_tokens=300,
                context_tokens=90000, cache_ratio=0.0, fresh_ratio=1.0,
                delta_context=90000, is_bloat=False, is_cache_miss=False,
                miss_reason="", model="G4 Carbon", model_changed=False, gap_seconds=0.0,
            )
        )

        sessions = {"s-active": active_small, "s-bg-warm": bg_warm, "s-ancient": ancient}
        fsm_by_sid = {
            "s-active": {"ttl_remaining_s": 290.0, "phase": "IDLE_COOLING", "total_tpu_wait_s": 0.0},
            "s-bg-warm": {"ttl_remaining_s": 25.0, "phase": "IDLE_COOLING", "total_tpu_wait_s": 0.0},
            "s-ancient": {"ttl_remaining_s": 0.0, "phase": "IDLE_COOLING", "total_tpu_wait_s": 0.0},
        }
        out = guardian.evaluate_all(1275.0, sessions, fsm_by_sid, "s-active", {}, settings)
        self.assertTrue(out["guard_active"])
        self.assertEqual(out["guarded_warm_count"], 1)
        self.assertEqual(len(out["triggered_alerts"]), 1)
        self.assertEqual(out["triggered_alert"]["session_id"], "s-bg-warm")
        self.assertEqual(out["triggered_alert"]["milestone"], 30)
        self.assertIn("Tool_bayba", out["triggered_alert"]["title"])


if __name__ == "__main__":
    unittest.main()
