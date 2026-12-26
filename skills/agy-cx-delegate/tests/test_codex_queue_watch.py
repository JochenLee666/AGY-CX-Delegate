"""Regression tests for codex_queue_watch.py (Windows ReadDirectoryChangesW live thread relay)."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "codex_queue_watch.py"
spec = importlib.util.spec_from_file_location("codex_queue_watch", SCRIPT)
qw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qw)


def _jsonl(*objs: dict) -> bytes:
    return "".join(json.dumps(o, ensure_ascii=False) + "\n" for o in objs).encode("utf-8")


class QueueWatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="v34-qwatch-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sessions = self.root / "sessions" / "2026" / "12" / "21"
        self.sessions.mkdir(parents=True)

    def test_find_rollout_escapes_glob_and_supports_session_name(self):
        special_id = "tid-[abc]-1"
        p1 = self.sessions / f"rollout-2026-12-21-{special_id}.jsonl"
        p1.write_bytes(_jsonl({"type": "session_meta", "payload": {"id": special_id}}))
        # A sibling rollout matching glob `[abc]` must not match literal `[abc]`.
        decoy = self.sessions / "rollout-2026-12-21-tid-a-1.jsonl"
        decoy.write_bytes(_jsonl({"type": "session_meta", "payload": {"id": "tid-a-1"}}))
        os.utime(decoy, (time.time() + 10, time.time() + 10))
        self.assertEqual(Path(qw.find_rollout(special_id, str(self.root))), p1)

        named = self.sessions / "rollout-2026-12-21-uuid-9999.jsonl"
        named.write_bytes(_jsonl({"type": "session_meta", "payload": {"id": "uuid-9999", "thread_name": "my-feature"}}))
        self.assertEqual(Path(qw.find_rollout("my-feature", str(self.root))), named)

    def test_read_new_records_resets_after_truncation(self):
        rollout = self.sessions / "rollout-trunc.jsonl"
        rollout.write_bytes(_jsonl({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}}) * 5)
        off, recs = qw.read_new_records(str(rollout), 0)
        self.assertEqual(len(recs), 5)
        self.assertGreater(off, 100)
        # Simulate in-place compaction/truncation smaller than previous offset.
        rollout.write_bytes(_jsonl({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t2"}}))
        new_off, new_recs = qw.read_new_records(str(rollout), off)
        self.assertEqual(len(new_recs), 1)
        self.assertEqual(new_recs[0]["payload"]["turn_id"], "t2")
        self.assertEqual(new_off, rollout.stat().st_size)

    def test_detect_inflight_turn_id_beyond_64kb(self):
        rollout = self.sessions / "rollout-inflight.jsonl"
        big_padding = {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "P" * 40000}]}}
        rollout.write_bytes(
            _jsonl(
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t2"}},
                big_padding,
                big_padding,
            )
        )
        self.assertGreater(rollout.stat().st_size, 80000)
        self.assertEqual(qw._detect_inflight_turn_id(str(rollout), rollout.stat().st_size), "t2")
        with open(rollout, "ab") as f:
            f.write(_jsonl({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t2"}}))
        self.assertIsNone(qw._detect_inflight_turn_id(str(rollout), rollout.stat().st_size))

    def test_queue_message_honors_timeout(self):
        blocker = self.root / "hang_queue.py"
        blocker.write_text("import time; time.sleep(20)\n", encoding="utf-8")
        if os.name == "nt":
            wrapper = self.root / "fake_q.cmd"
            wrapper.write_text(f'@echo off\n"{sys.executable}" "{blocker}" %*\n', encoding="utf-8")
        else:
            wrapper = self.root / "fake_q"
            wrapper.write_text(f"#!{sys.executable}\nimport time; time.sleep(20)\n", encoding="utf-8")
            wrapper.chmod(0o755)
        t0 = time.monotonic()
        with self.assertRaises(TimeoutError):
            qw.queue_message(str(wrapper), "t1", "hello", timeout_sec=1.0)
        self.assertLess(time.monotonic() - t0, 6.0)

    def test_queue_message_guards_windows_cli_limits(self):
        with self.assertRaises(ValueError):
            qw.queue_message("codex.cmd", "t1", "line1\nline2")
        with self.assertRaises(ValueError):
            qw.queue_message("codex.cmd", "t1", "a" * 6001)
        with self.assertRaises(ValueError):
            qw.queue_message("codex.exe", "t1", "a" * 28001)

    @unittest.skipUnless(os.name == "nt", "Win32 ReadDirectoryChangesW test")
    def test_watch_rollout_skips_inflight_turn_and_returns_new_turn(self):
        rollout = self.sessions / "rollout-live-tid-123.jsonl"
        rollout.write_bytes(
            _jsonl(
                {"type": "session_meta", "payload": {"id": "tid-123"}},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "old-turn"}},
            )
        )

        def writer():
            time.sleep(0.12)
            with open(rollout, "ab") as f:
                f.write(
                    _jsonl(
                        {
                            "type": "event_msg",
                            "payload": {"type": "task_complete", "turn_id": "old-turn", "last_agent_message": "old reply"},
                        }
                    )
                )
                f.flush()
            time.sleep(0.12)
            with open(rollout, "ab") as f:
                f.write(
                    _jsonl(
                        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "new-turn"}},
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "new reply ✅"}],
                            },
                        },
                        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "new-turn"}},
                    )
                )
                f.flush()

        t = threading.Thread(target=writer, daemon=True)
        result = qw.watch_rollout(
            str(rollout),
            start_offset=None,
            timeout_sec=5.0,
            probe_ms=0,
            on_armed=lambda: (t.start(), {"queued": True})[1],
            wait_for_new_turn=True,
        )
        t.join(timeout=2.0)
        self.assertEqual(result["status"], "task_complete")
        self.assertEqual(result["turn_id"], "new-turn")
        self.assertEqual(result["last_agent_message"], "new reply ✅")
        self.assertTrue(any("skipped_inflight:task_complete:old-turn" in ev for ev in result["events_trace"]))

    @unittest.skipUnless(os.name == "nt", "Win32 ReadDirectoryChangesW test")
    def test_watch_rollout_skips_other_queued_turns_until_expected_message(self):
        rollout = self.sessions / "rollout-abc-tid.jsonl"
        rollout.write_bytes(
            _jsonl(
                {"type": "session_meta", "payload": {"id": "tid-abc"}},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-A"}},
            )
        )

        def writer():
            time.sleep(0.08)
            with open(rollout, "ab") as f:
                f.write(
                    _jsonl(
                        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-A", "last_agent_message": "reply A"}},
                        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-B"}},
                        {"type": "event_msg", "payload": {"type": "user_message", "message": "other queued prompt B"}},
                        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-B", "last_agent_message": "reply B"}},
                    )
                )
                f.flush()
            time.sleep(0.08)
            with open(rollout, "ab") as f:
                f.write(
                    _jsonl(
                        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-C"}},
                        {"type": "event_msg", "payload": {"type": "user_message", "message": "my target prompt C"}},
                        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-C", "last_agent_message": "reply C"}},
                    )
                )
                f.flush()

        t = threading.Thread(target=writer, daemon=True)
        seen_rem = []

        def on_armed(rem_sec):
            seen_rem.append(rem_sec)
            t.start()
            return {"queued": True}

        result = qw.watch_rollout(
            str(rollout),
            start_offset=None,
            timeout_sec=5.0,
            probe_ms=0,
            on_armed=on_armed,
            wait_for_new_turn=True,
            expected_user_message="my target prompt C",
        )
        t.join(timeout=2.0)
        self.assertEqual(len(seen_rem), 1)
        self.assertGreater(seen_rem[0], 0)
        self.assertLessEqual(seen_rem[0], 5.0)
        self.assertEqual(result["turn_id"], "turn-C")
        self.assertEqual(result["last_agent_message"], "reply C")
        self.assertTrue(any("skipped_other_queued_turn:task_complete:turn-B" in ev for ev in result["events_trace"]))

    @unittest.skipUnless(os.name == "nt", "Win32 ReadDirectoryChangesW test")
    def test_watch_rollout_does_not_queue_when_budget_exhausted(self):
        rollout = self.sessions / "rollout-budget.jsonl"
        rollout.write_bytes(_jsonl({"type": "session_meta", "payload": {"id": "tid-budget"}}))
        called = []
        result = qw.watch_rollout(
            str(rollout),
            start_offset=None,
            timeout_sec=0.0,
            probe_ms=0,
            on_armed=lambda rem: called.append(rem),
        )
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(called, [])

    @unittest.skipUnless(os.name == "nt", "Win32 CLI UTF-8 output test")
    def test_cli_watch_handles_utf8_emoji_without_pythonutf8(self):
        rollout = self.sessions / "rollout-cli-tid-utf8.jsonl"
        rollout.write_bytes(
            _jsonl(
                {"type": "session_meta", "payload": {"id": "tid-utf8"}},
                {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t9", "last_agent_message": "完成 ✅"}},
            )
        )
        out_file = self.root / "reply.txt"
        clean_env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
        proc = subprocess.run(
            [
                sys.executable, str(SCRIPT), "watch", "--thread", "tid-utf8",
                "--codex-home", str(self.root), "--start-offset", "0", "--timeout", "5", "--out-file", str(out_file),
            ],
            env=clean_env,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        payload = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(payload["last_agent_message"], "完成 ✅")
        self.assertEqual(out_file.read_text("utf-8"), "完成 ✅")


if __name__ == "__main__":
    unittest.main(verbosity=2)
