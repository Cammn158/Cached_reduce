import json
import tempfile
import time
import unittest
from pathlib import Path

from kv_cache_hud.transcript_watcher import (
    TranscriptWatcher,
    parse_iso_timestamp,
    parse_workspace_uri,
    simplify_model_name,
)


def _write_jsonl(path: Path, records: list[dict], append: bool = False) -> None:
    mode = "a" if append else "w"
    with path.open(mode, encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


class TestTranscriptWatcher(unittest.TestCase):
    def test_parse_iso_with_7_digit_fraction(self) -> None:
        ts = parse_iso_timestamp("2026-11-14 05:13:34.8470131+00:00")
        self.assertIsNotNone(ts)
        self.assertGreater(ts, 1700000000.0)
        self.assertEqual(simplify_model_name("Gemini 4 Carbon (Medium)"), "G4 Carbon (Medium)")

    def test_incremental_parsing_miss_and_bloat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            agy = Path(tmp)
            sid = "conv-test-001"
            tpath = agy / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
            tpath.parent.mkdir(parents=True, exist_ok=True)

            _write_jsonl(
                tpath,
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-11-14T04:00:00Z",
                        "content": (
                            "<USER_REQUEST>\nBuild HUD\n</USER_REQUEST>\n"
                            "<USER_SETTINGS_CHANGE>\n"
                            "The user changed setting `Model Selection` from None to Gemini 4 Hydrogen (Medium)."
                        ),
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-11-14T04:00:10Z",
                        "input_tokens": 12000,
                        "cache_read_tokens": 0,
                        "output_tokens": 800,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "dir"}}],
                    },
                    {
                        "step_index": 2,
                        "type": "GENERIC",
                        "status": "DONE",
                        "created_at": "2026-11-14T04:00:15Z",
                        "content": "Created At: 2026-11-14T11:00:11+07:00\nCompleted At: 2026-11-14T11:00:15+07:00\nOK",
                    },
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-11-14T04:00:30Z",
                        "input_tokens": 20000,
                        "cache_read_tokens": 12000,
                        "output_tokens": 1200,
                    },
                ],
            )

            watcher = TranscriptWatcher(agy, ttl_seconds=300.0, bloat_threshold=15000)
            updates = watcher.poll(time.time(), force_db=True)
            self.assertIn(sid, updates)
            self.assertEqual(len(updates[sid]), 2)

            ledger = watcher.sessions[sid]
            self.assertEqual(ledger.current_model, "G4 Hydrogen (Medium)")
            self.assertEqual(ledger.total_cache_read, 12000)
            self.assertEqual(ledger.total_fresh_input, 32000)
            self.assertEqual(ledger.bloat_count, 1)
            self.assertTrue(ledger.steps[1].is_bloat)
            self.assertFalse(ledger.steps[1].is_cache_miss)
            self.assertAlmostEqual(ledger.steps[1].tool_local_s, 4.0, places=2)

            # Append model switch + TTL timeout -> verify incremental tail & miss classification
            _write_jsonl(
                tpath,
                [
                    {
                        "step_index": 4,
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-11-14T04:06:00Z",
                        "content": (
                            "<USER_REQUEST>\nContinue\n</USER_REQUEST>\n"
                            "<USER_SETTINGS_CHANGE>\n"
                            "The user changed setting `Model Selection` from Gemini 4 Hydrogen (Medium) to Gemini 4 Carbon (Medium)."
                        ),
                    },
                    {
                        "step_index": 5,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-11-14T04:06:15Z",
                        "input_tokens": 33000,
                        "cache_read_tokens": 0,
                        "output_tokens": 500,
                    },
                ],
                append=True,
            )

            updates2 = watcher.poll(time.time())
            self.assertIn(sid, updates2)
            self.assertEqual(len(updates2[sid]), 1)
            self.assertEqual(ledger.cache_miss_count, 1)
            self.assertTrue(ledger.steps[2].is_cache_miss)
            self.assertEqual(ledger.steps[2].miss_reason, "MODEL_CHANGE")

    def test_synthetic_multi_turn_token_accounting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            agy = Path(tmp)
            sid = "synthetic-multi-turn-001"
            tpath = agy / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
            tpath.parent.mkdir(parents=True, exist_ok=True)
            _write_jsonl(
                tpath,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-11-19T04:00:00Z",
                        "input_tokens": 10000,
                        "cache_read_tokens": 0,
                        "output_tokens": 400,
                    },
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-11-19T04:00:25Z",
                        "input_tokens": 2500,
                        "cache_read_tokens": 10400,
                        "output_tokens": 600,
                    },
                    {
                        "step_index": 7,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-11-19T04:07:00Z",
                        "input_tokens": 27538,
                        "cache_read_tokens": 0,
                        "output_tokens": 2589,
                    },
                ],
            )
            watcher = TranscriptWatcher(agy, ttl_seconds=300.0)
            watcher.poll(time.time(), force_db=True)
            self.assertIn(sid, watcher.sessions)
            cur = watcher.sessions[sid]
            self.assertEqual(len(cur.steps), 3)
            step7 = next((s for s in cur.steps if s.step_index == 7), None)
            self.assertIsNotNone(step7)
            assert step7 is not None
            self.assertEqual(step7.input_tokens, 27538)
            self.assertEqual(step7.cache_read_tokens, 0)
            self.assertEqual(step7.output_tokens, 2589)
            self.assertTrue(step7.is_cache_miss)
            self.assertEqual(step7.miss_reason, "TTL_TIMEOUT")

    def test_workspace_parse_subagent_checklist_and_safe_delete(self) -> None:
        ws_path, proj = parse_workspace_uri('["file:///d%3A/01_Workspace/Personal_Dev/Tool_bayba"]')
        self.assertEqual(ws_path, "d:/01_Workspace/Personal_Dev/Tool_bayba")
        self.assertEqual(proj, "Tool_bayba")

        with tempfile.TemporaryDirectory() as tmp:
            agy = Path(tmp)
            parent_id = "sess-parent"
            child_id = "sess-child"
            running_id = "sess-running"

            for sid in (parent_id, child_id, running_id):
                tpath = agy / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
                tpath.parent.mkdir(parents=True, exist_ok=True)
                _write_jsonl(
                    tpath,
                    [
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": "2026-11-19T04:00:00Z",
                            "input_tokens": 5000,
                            "cache_read_tokens": 1000,
                            "output_tokens": 200,
                            "tool_calls": [{"name": "edit_file", "args": {"Path": "d:/demo/app.py"}}],
                        }
                    ],
                )

            # Create checklist markdown artifact inside parent brain dir
            (agy / "brain" / parent_id / "task.md").write_text(
                "- [x] Step 1\n- [x] Step 2\n- [ ] Step 3\n",
                encoding="utf-8",
            )

            watcher = TranscriptWatcher(agy)
            watcher.poll(time.time(), force_db=True)
            watcher.sessions[child_id].parent_session_id = parent_id
            watcher.sessions[running_id].db_status = "CASCADE_RUN_STATUS_RUNNING"

            self.assertEqual(watcher.get_descendant_ids(parent_id), [child_id])
            self.assertEqual(watcher.sessions[parent_id].checklist_done, 2)
            self.assertEqual(watcher.sessions[parent_id].checklist_total, 3)
            self.assertEqual(watcher.sessions[parent_id].recent_actions[-1]["verb"], "Sửa")

            # Hide must skip running session and hide idle parent
            res_hide = watcher.hide_sessions([parent_id, running_id])
            self.assertEqual(res_hide["deleted_ids"], [parent_id])
            self.assertEqual(res_hide["skipped_running"], [running_id])
            self.assertNotIn(parent_id, watcher.sessions)
            self.assertIn(running_id, watcher.sessions)

            # Restore brings hidden parent back on next poll
            restored = watcher.restore_hidden_sessions()
            self.assertEqual(restored, [parent_id])
            watcher.poll(time.time(), force_db=True)
            self.assertIn(parent_id, watcher.sessions)

            # Purge disk deletes idle folder safely and refuses running session
            res_purge = watcher.purge_sessions_disk([child_id, running_id, "../escape"])
            self.assertEqual(res_purge["deleted_ids"], [child_id])
            self.assertEqual(res_purge["skipped_running"], [running_id])
            self.assertEqual(len(res_purge["errors"]), 1)
            self.assertFalse((agy / "brain" / child_id).exists())
            self.assertTrue((agy / "brain" / running_id).exists())


if __name__ == "__main__":
    unittest.main()
