import json
import tempfile
import unittest
from pathlib import Path

from kv_cache_hud.customization_scanner import (
    HUD_HOOK_KEY,
    install_or_toggle_hud_hooks,
    scan_customizations,
    write_workspace_model_strategy_rule,
)
from kv_cache_hud.tier_advisor import evaluate_tier_advice
from kv_cache_hud.transcript_watcher import SessionLedger, StepRecord


def _make_step(idx: int, model: str, cache: int, fresh: int, out_tok: int, tools: list[str]) -> StepRecord:
    ctx = cache + fresh
    return StepRecord(
        step_index=idx,
        llm_step_num=idx,
        created_at="2026-11-23T04:00:00Z",
        timestamp=1700000000.0 + idx * 10,
        input_tokens=fresh,
        cache_read_tokens=cache,
        output_tokens=out_tok,
        context_tokens=ctx,
        cache_ratio=(cache / ctx) if ctx else 0.0,
        fresh_ratio=(fresh / ctx) if ctx else 0.0,
        delta_context=fresh,
        is_bloat=False,
        is_cache_miss=False,
        miss_reason="",
        model=model,
        model_changed=False,
        gap_seconds=10.0,
        tool_calls=tools,
    )


class TestTierAdvisorAndCustomizations(unittest.TestCase):
    def test_customization_scan_hook_install_and_rule_gen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            ws_dir = root / "my_repo"
            (cfg_dir / "skills" / "model-strategy").mkdir(parents=True)
            (cfg_dir / "GEMINI.md").write_text("# Global Rules\nShort rule.\n", encoding="utf-8")
            (cfg_dir / "skills" / "model-strategy" / "SKILL.md").write_text(
                "---\nname: model-strategy\ndescription: Test skill\n---\n# Body\n",
                encoding="utf-8",
            )
            ws_dir.mkdir(parents=True)
            (ws_dir / "requirements.txt").write_text("aiohttp>=3.10\n", encoding="utf-8")

            hooks_file = cfg_dir / "hooks.json"
            hooks_file.write_text(json.dumps({"existing-user-hook": {"enabled": True}}), encoding="utf-8")

            res = install_or_toggle_hud_hooks(enabled=True, include_tool_guard=True, hooks_path=hooks_file)
            self.assertTrue(res["ok"])
            self.assertTrue(hooks_file.with_suffix(".json.bak").exists())

            saved = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertIn("existing-user-hook", saved)
            self.assertIn(HUD_HOOK_KEY, saved)
            self.assertIn("PreInvocation", saved[HUD_HOOK_KEY])
            self.assertIn("PreToolUse", saved[HUD_HOOK_KEY])

            rule_res = write_workspace_model_strategy_rule(ws_dir, project_name="MyRepo")
            self.assertTrue(rule_res["ok"])
            self.assertLessEqual(len(rule_res["content"].splitlines()), 30)

            scanned = scan_customizations(workspace_path=ws_dir, config_dir=cfg_dir)
            self.assertTrue(scanned["has_model_strategy_skill"])
            self.assertTrue(scanned["has_workspace_model_rule"])
            self.assertTrue(scanned["hud_hook"]["installed"])
            self.assertTrue(scanned["hud_hook"]["enabled"])
            self.assertGreater(scanned["always_on_tokens"], 0)

    def test_tier_advisor_cache_aware_downgrade_and_upgrade(self) -> None:
        ledger = SessionLedger(
            session_id="sess-heavy",
            transcript_path=Path("dummy.jsonl"),
            current_model="Gemini 4 Carbon (High)",
            project_name="DemoProj",
        )
        for i in range(1, 5):
            ledger.steps.append(_make_step(i, "Gemini 4 Carbon (High)", 45000, 5000, 400, ["run_command"]))

        warm = evaluate_tier_advice(ledger, {"ttl_remaining_s": 210.0}, {"sess-heavy": ledger})
        self.assertEqual(warm["action"], "DOWNGRADE")
        self.assertFalse(warm["cache_switch_safe"])

        cold = evaluate_tier_advice(ledger, {"ttl_remaining_s": 0.0}, {"sess-heavy": ledger})
        self.assertEqual(cold["action"], "DOWNGRADE")
        self.assertTrue(cold["cache_switch_safe"])

        stuck = SessionLedger(
            session_id="sess-light",
            transcript_path=Path("dummy2.jsonl"),
            current_model="Gemini 4 Hydrogen (Low)",
            project_name="DemoProj",
        )
        stuck.steps.append(_make_step(1, "Gemini 4 Hydrogen (Low)", 10000, 2000, 600, ["edit_file"]))
        for idx in (1, 2, 3):
            stuck.recent_actions.append({"step_index": idx, "tool": "edit_file", "verb": "Sửa", "target": "buggy.py"})
        up = evaluate_tier_advice(stuck, {"ttl_remaining_s": 120.0}, {"sess-light": stuck})
        self.assertEqual(up["action"], "UPGRADE")


if __name__ == "__main__":
    unittest.main()
