"""Private, temporary SQLite fixtures. Never touch live desktop questions."""
import concurrent.futures
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

if __package__:
    from . import desktop_answer as app
else:
    import desktop_answer as app


class DesktopAnswerTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.db = Path(td.name) / "desktop.db"
        p = patch.object(app, "DB", self.db)
        p.start()
        self.addCleanup(p.stop)
        env = patch.dict(os.environ, CODEX_THREAD_ID="mine", CODEX_SESSION_ID="other")
        env.start()
        self.addCleanup(env.stop)
        self.con = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(self.con.close)
        self.con.executescript("""
            CREATE TABLE local_questions(event TEXT PRIMARY KEY,session TEXT,turn TEXT,
              call_id TEXT,idx INTEGER,title TEXT,status TEXT,answer TEXT,expires REAL,
              created REAL,consumed INTEGER DEFAULT 0);
            CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
        """)
        self.con.execute("INSERT INTO meta VALUES ('heartbeat',?)", (str(time.time()),))

    def add(self, event, *, session="mine", turn="t", call="a", idx=0, status="answered",
            answer="梨", age=0, expires=300):
        now = time.time()
        self.con.execute("INSERT INTO local_questions VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                         (event, session, turn, call, idx, "题" + str(idx), status, answer,
                          now + expires, now - age))

    def read(self):
        return app.wait_for_answer(0)

    def test_deliver_once_in_order_preserving_values(self):
        self.add("b", idx=1, answer="  仅本次允许\n& $(noop)  ")
        self.add("a", idx=0)
        self.add("c", idx=2, status="pending", answer=None)
        self.assertEqual(self.read(), {"status": "partial", "pending": 1, "answers": [
            {"idx": 0, "title": "题0", "answer": "梨"},
            {"idx": 1, "title": "题1", "answer": "  仅本次允许\n& $(noop)  "}]})
        self.assertEqual(self.read()["status"], "pending")
        self.con.execute("UPDATE local_questions SET status='answered',answer='好' WHERE event='c'")
        self.assertEqual([a["idx"] for a in self.read()["answers"]], [2])
        self.assertEqual(self.read()["status"], "consumed")

    def test_thread_precedence_fallback_and_missing(self):
        self.add("other", session="other", answer="隔离")
        self.assertEqual(self.read()["status"], "no_question")
        del os.environ["CODEX_THREAD_ID"]
        self.assertEqual(self.read()["answers"][0]["answer"], "隔离")
        del os.environ["CODEX_SESSION_ID"]
        self.assertEqual(self.read()["status"], "no_session")

    def test_never_revive_old_call_or_prior_turn(self):
        self.add("old", age=20, answer="旧")
        self.add("past", turn="old", call="b", age=10, answer="上轮")
        self.add("new", call="b", status="closed")
        self.assertEqual(self.read()["status"], "closed")
        self.con.execute("UPDATE local_questions SET status='local' WHERE event='new'")
        self.assertEqual(self.read()["status"], "local")
        self.con.execute("UPDATE local_questions SET status='answered',expires=0 WHERE event='new'")
        self.assertEqual(self.read()["status"], "expired")
        self.assertEqual(self.con.execute("SELECT sum(consumed) FROM local_questions").fetchone()[0], 0)

    def test_offline_heartbeat_and_collector_grace(self):
        with patch.object(app.time, "sleep", side_effect=lambda _: self.add("delayed")) as sleep:
            self.assertEqual(app.wait_for_answer(10)["status"], "answered")
            sleep.assert_called_once()
        self.add("wait", call="b", status="pending", answer=None)
        self.con.execute("UPDATE meta SET value=?", (str(time.time() - 36),))
        with patch.object(app.time, "sleep") as sleep:
            self.assertEqual(app.wait_for_answer(120)["status"], "offline")
            sleep.assert_not_called()

    def test_concurrent_readers_never_duplicate(self):
        self.add("q")
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(app.wait_for_answer, [0, 0]))
        self.assertEqual(sorted(x["status"] for x in replies), ["answered", "consumed"])

    def test_missing_db_never_created_and_invalid_wait(self):
        with patch.object(app, "DB", self.db.with_name("absent.db")):
            self.assertEqual(self.read()["status"], "unavailable")
            self.assertFalse(app.DB.exists())
        for value in (-1, 121, True):
            self.assertEqual(app.wait_for_answer(value)["status"], "invalid_arguments")

    def test_cli_isolated_no_thread_argument(self):
        env = dict(os.environ)
        env.pop("CODEX_THREAD_ID", None)
        env.pop("CODEX_SESSION_ID", None)
        cmd = [sys.executable, "-I", "-B", app.__file__, "--wait", "0"]
        result = subprocess.run(cmd, capture_output=True, env=env, check=True)
        self.assertEqual(json.loads(result.stdout.decode("utf8"))["status"], "no_session")
        invalid = subprocess.run(cmd + ["--thread", "other"], capture_output=True, env=env)
        self.assertNotEqual(invalid.returncode, 0)


if __name__ == "__main__":
    unittest.main()
