"""One self-closing, local + QQ question group for the current desktop turn."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
import time
import unicodedata

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
if __package__:
    from . import desktop_watch as watch
else:
    import desktop_watch as watch

# This surface is strictly ordinary choices. No login, approval or OS RPCs.
BLOCK = re.compile(
    r"审批|授权|放行|确认执行|是否允许|允许.{0,8}(?:访问|修改|执行|删除|发送|上传|联网)|"
    r"提权|管理员权限|永久权限|安全确认|登录|口令|密钥|密码|验证码|凭据|转账|支付|"
    r"approve|authorization|grant\s+access|sign.?in|log.?in|token\b|passcode|confirm\s+delet",
    re.I,
)
ID_PREFIX = "dualui_"


class NotAvailable(Exception):
    pass


def ordinary(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        return False
    if any(
        ch not in "\n\t" and unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp") for ch in value
    ):
        return False
    return not (
        BLOCK.search(value) or watch.SENSITIVE.search(value) or watch.APPROVAL.search(value.strip())
    )


def validate(obj):
    if not isinstance(obj, dict) or set(obj) != {"questions"}:
        raise NotAvailable("invalid_format")
    questions = obj["questions"]
    if not isinstance(questions, list) or not 1 <= len(questions) <= 10:
        raise NotAvailable("invalid_questions")
    result = []
    for item in questions:
        if not isinstance(item, dict) or set(item) - {"title", "options"}:
            raise NotAvailable("private_or_invalid")
        title = item.get("title")
        opts = item.get("options", [])
        if not ordinary(title, 1100) or not isinstance(opts, list) or len(opts) > 10:
            raise NotAvailable("private_or_invalid")
        if not all(ordinary(o, 320) and o == o.strip() and len(o.splitlines()) == 1 for o in opts):
            raise NotAvailable("private_or_invalid")
        if len({o.casefold() for o in opts}) != len(opts) or len(title) + sum(map(len, opts)) > 1200:
            raise NotAvailable("invalid_options")
        result.append(dict(title=title.strip(), options=opts.copy()))
    return result


class LinkedChoice:
    def __init__(self, monitor, sid, questions):
        self.monitor = monitor
        self.db = monitor.db
        self.sid = sid
        self.questions = validate(dict(questions=questions))
        self.call = ID_PREFIX + secrets.token_hex(16)
        self.started = time.time()
        self.end = self.started + 1800
        self.result = None
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            beat = db.execute("SELECT value FROM meta WHERE key='heartbeat'").fetchone()
            age = self.started - float(beat[0]) if beat else math.inf
            if not -5 <= age < 35:
                raise NotAvailable("offline")
            row = db.execute("SELECT turn,project FROM active WHERE session=?", (sid,)).fetchone()
            if not row or not row["turn"]:
                raise NotAvailable("no_active_turn")
            if db.execute(
                """SELECT 1 FROM local_questions WHERE session=? AND status IN ('pending','answered')
                             AND consumed=0 AND expires>?""",
                (sid, self.started),
            ).fetchone():
                raise NotAvailable("already_waiting")
            self.turn, self.label = row["turn"], row["project"]
            if not ordinary(self.label, 100):
                self.label = "桌面任务"
            self.monitor.question(
                dict(
                    session_id=sid,
                    turn_id=self.turn,
                    call_id=self.call,
                    questions=self.questions,
                    timestamp=self.started,
                ),
                self.label,
                self.started,
            )
            rows = self._rows()
            if not self._match(rows):
                raise NotAvailable("not_published")

    def _rows(self):
        return self.db.execute(
            """SELECT * FROM local_questions WHERE session=? AND turn=? AND call_id=?
                           ORDER BY idx""",
            (self.sid, self.turn, self.call),
        ).fetchall()

    def _match(self, rows):
        return len(rows) == len(self.questions) and all(
            r["idx"] == idx
            and r["title"] == self.questions[idx]["title"]
            and r["event"] == watch.key(self.sid, self.turn, self.call, idx)
            for idx, r in enumerate(rows)
        )

    def _live(self, rows, now):
        if now >= self.end or not self._match(rows):
            return False
        if not self.db.execute(
            "SELECT 1 FROM active WHERE session=? AND turn=?", (self.sid, self.turn)
        ).fetchone():
            return False
        return all(
            r["expires"] > now and not r["consumed"] and r["status"] in ("pending", "answered")
            for r in rows
        )

    def _end(self, rows, now):
        for row in rows:
            if row["status"] in ("pending", "answered"):
                self.monitor.end_question(row, "closed", now)
        self.db.execute(
            "UPDATE active SET last=? WHERE session=? AND turn=?", (now, self.sid, self.turn)
        )

    def submit(self, idx, value):
        if (
            self.result
            or type(idx) is not int
            or not 0 <= idx < len(self.questions)
            or not ordinary(value, 2000)
        ):
            return False
        now = time.time()
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            rows = self._rows()
            if not self._live(rows, now) or rows[idx]["status"] != "pending":
                return False
            row = rows[idx]
            changed = db.execute(
                """UPDATE local_questions SET answer=?,status='answered'
                         WHERE event=? AND status='pending' AND expires>?""",
                (value.strip(), row["event"], now),
            ).rowcount
            if changed:
                close = dict(type="close", thread=watch.key(self.sid), event=row["event"])
                db.execute(
                    "INSERT OR REPLACE INTO outgoing VALUES(?,?,?,?)",
                    (row["event"], json.dumps(close), now, now),
                )
            return bool(changed)

    def poll(self):
        if self.result:
            return {
                "status": self.result["status"],
                "answers": {a["idx"]: a["answer"] for a in self.result["answers"]},
            }
        now = time.time()
        response = None
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            rows = self._rows()
            got = {r["idx"]: r["answer"] for r in rows if r["status"] == "answered"}
            if not self._live(rows, now) or not all(ordinary(v, 2000) for v in got.values()):
                self._end(rows, now)
                response = {"status": "closed", "answers": []}
                got = {}
            elif len(got) == len(self.questions):
                response = {
                    "status": "done",
                    "answers": [
                        dict(idx=r["idx"], title=r["title"], answer=got[r["idx"]]) for r in rows
                    ],
                }
                db.execute(
                    """UPDATE local_questions SET consumed=1 WHERE session=? AND turn=? AND call_id=?""",
                    (self.sid, self.turn, self.call),
                )
                self._end(rows, now)
        self.result = response
        return {"status": response["status"] if response else "pending", "answers": got}

    def cancel(self):
        if not self.result:
            with self.db as db:
                db.execute("BEGIN IMMEDIATE")
                self._end(self._rows(), time.time())
            self.result = dict(status="closed", answers=[])


def wait_current(db, wake, timeout=5.0):
    # A just-started turn may not yet have replaced the last row for this session.
    # Wait outside any write transaction for a scan started after this request.
    requested = time.time()
    deadline = time.monotonic() + timeout
    wake.signal()
    while True:
        row = db.execute("SELECT value FROM meta WHERE key='heartbeat'").fetchone()
        if row and requested <= float(row[0]) <= time.time() + 1:
            return
        if time.monotonic() >= deadline:
            raise NotAvailable("offline")
        time.sleep(0.055)


def run(obj):
    sid = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID")
    if not sid or not sid.strip():
        raise NotAvailable("no_session")
    if not (watch.HOME / "desktop.db").is_file():
        raise NotAvailable("offline")
    questions = validate(obj)
    from desktop_card import run_card

    monitor = watch.Monitor(watch.HOME)
    group = None
    wake = watch.Wakeup(watch.HOME)
    try:
        wait_current(monitor.db, wake)
        group = LinkedChoice(monitor, sid, questions)
        wake.signal()
        try:
            run_card(group.label, group.questions, group.poll, group.submit, group.cancel)
            # A local final click destroys its own window before the next timed tick.
            if not group.result:
                group.poll()
        finally:
            group.cancel()
        return group.result
    finally:
        wake.signal()
        wake.close()
        monitor.db.close()


if __name__ == "__main__":
    try:
        if len(sys.argv) != 1:
            raise NotAvailable("invalid_format")
        request = json.loads(sys.stdin.buffer.read(65537).decode("utf-8-sig"))
        result = run(request)
    except NotAvailable as exc:
        result = dict(status=str(exc), answers=[])
    except Exception:
        result = dict(status="unavailable", answers=[])
    sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))
