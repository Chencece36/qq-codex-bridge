"""Offline tests of the mobile app-server progress clock."""
from concurrent.futures import Future
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import interactive, worker
    from .test_interactive import WORK, event, finish, session
else:
    import interactive
    import worker
    from test_interactive import WORK, event, finish, session


class StallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.settings = self.home / "state" / "stall-minutes.txt"
        self.settings.parent.mkdir(parents=True)
        self.clock = 0
        clock = SimpleNamespace(monotonic=lambda: self.clock, time=time.time)
        for p in (patch.object(worker, "time", clock), patch.object(worker, "STATE", self.settings.parent)):
            p.start()
            self.addCleanup(p.stop)
        self.transport = SimpleNamespace(request=Mock(return_value={}))
        self.q = worker.Questions()

    def sync(self):
        self.q.sync(self.transport, "AA00AA")
        return self.transport.request.call_args.args[0]

    def test_strict_interval_and_ssh_keepalives(self):
        normal = {"busy": "AA00AA", "ask": None}
        for self.clock in (0, 120, 400, 899, 900):
            self.assertEqual(self.sync(), normal)
        for self.clock in (901, 1000):
            self.assertEqual(self.sync(), dict(normal, stalled=True))
        self.q.progress()
        self.assertEqual(self.sync(), normal)
        self.clock += 901
        self.assertTrue(self.sync()["stalled"])

    def test_threshold_file_is_validated_and_reread(self):
        self.clock = 400
        self.assertNotIn("stalled", self.sync())
        for raw, expected in [(b"5\n", 300), (b"120", 7200), (b"4", 900), (b"121", 900),
                              (b"1.5", 900), (b"5+5", 900), (b"-10", 900), (b"", 900),
                              (b"\xff", 900), (b"\xef\xbb\xbf10\r\n", 600)]:
            self.settings.write_bytes(raw)
            self.assertEqual(self.q.stall_seconds(), expected)
            self.assertEqual(bool(self.sync().get("stalled")), self.clock > expected)

    def test_question_wait_does_not_count_and_reply_resets_clock(self):
        self.clock = 950

        def answer_during_wait(predicate, timeout):
            self.clock += 1200
            self.transport.request.return_value = {"answer": "苹果"}
            request = self.sync()
            self.assertNotIn("stalled", request)
            self.assertEqual(request["ask"]["question"], "水果？")
            return predicate()

        with patch.object(self.q.lock, "wait_for", side_effect=answer_during_wait):
            self.assertEqual(self.q("水果？", ["苹果", "梨"]), "苹果")
        self.assertNotIn("stalled", self.sync())
        self.clock += 901
        self.assertTrue(self.sync()["stalled"])

    def test_job_claim_starts_new_clock_and_run_receives_progress_callback(self):
        pool = SimpleNamespace(submit=Mock(return_value=Future()))
        run = Mock()
        worker_instance = worker.Worker(pool, run, lambda: True)
        self.clock = 2000
        self.transport.request.return_value = {"job": {"id": "AA00AA", "prompt": "测试"}}
        worker_instance.step(self.transport)
        self.q = worker_instance.questions
        self.assertNotIn("stalled", self.sync())
        pool.submit.call_args.args[2]("AA00AA", "测试")
        handler = run.call_args.args[2]
        self.assertTrue(callable(handler))
        self.clock += 901
        self.assertTrue(self.sync()["stalled"])
        handler.progress()
        self.assertNotIn("stalled", self.sync())

    def test_progress_events_are_scoped_and_content_free(self):
        proc = session([
            event("account/rateLimits/updated"),
            event("thread/status/changed"),
            event("item/agentMessage/delta", threadId="wrong", delta="ignore"),
            event("item/commandExecution/outputDelta", turnId="wrong", delta="ignore"),
            event("item/commandExecution/outputDelta", delta="not relayed"),
            event("item/agentMessage/delta", delta="not relayed"),
            event("turn/plan/updated"),
            event("thread/tokenUsage/updated"),
        ] + finish("完成"))
        self.clock = 901
        self.assertTrue(self.sync()["stalled"])
        with patch.object(self.q, "progress", wraps=self.q.progress) as tick:
            self.assertEqual(interactive._session(proc, WORK, "测试", self.q), (True, "完成"))
            self.assertEqual(tick.call_count, 6)  # Four progress events and the final item/turn.
            self.assertTrue(all(not c.args and not c.kwargs for c in tick.call_args_list))
        self.assertNotIn("stalled", self.sync())


if __name__ == "__main__":
    unittest.main()
