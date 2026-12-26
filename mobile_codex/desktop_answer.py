"""Receive an ordinary QQ choice for this desktop thread. No network or approvals."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import time


sys.path.insert(0, str(Path(__file__).resolve().parent))
from bridge_config import STATE
DB = STATE / "desktop.db"
GRACE_SECONDS = 8
STALE_SECONDS = 35


def _result(status, answers=None, pending=0):
    return {"status": status, "answers": answers or [], "pending": pending}


def _snapshot(db, session):
    # Do not auto-create a database if the desktop collector has not started.
    with closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True,
                                 timeout=0.2, isolation_level=None)) as con:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA trusted_schema=OFF")
        # Serialize the read/consume step with other readers and the local collector.
        # The transaction ends before sleeping or writing to stdout.
        con.execute("BEGIN IMMEDIATE")
        now = time.time()
        heartbeat = con.execute("SELECT value FROM meta WHERE key='heartbeat'").fetchone()
        try:
            stamp = float(heartbeat[0]) if heartbeat else 0.0
        except (TypeError, ValueError):
            stamp = 0.0
        online = math.isfinite(stamp) and -5 <= now - stamp < STALE_SECONDS
        # Choose the newest call *before* examining status, expiry or consumption.
        # A closed call must never expose an older, unanswered or unconsumed group.
        rows = con.execute("""
            WITH latest AS (
                SELECT call_id, turn FROM local_questions WHERE session=?
                ORDER BY created DESC, rowid DESC LIMIT 1
            )
            SELECT q.event, q.call_id, q.idx, q.title, q.status, q.answer, q.expires, q.consumed
            FROM local_questions AS q JOIN latest AS l
              ON q.call_id=l.call_id AND q.turn IS l.turn
            WHERE q.session=? ORDER BY q.idx, q.rowid
        """, (session, session)).fetchall()
        if not rows:
            return _result("no_question" if online else "offline")
        if str(rows[0]["call_id"]).startswith("dualui_"):
            return _result("linked_card")
        live = [row for row in rows if row["status"] != "closed" and row["expires"] > now]
        if not live:
            return _result("closed" if all(r["status"] == "closed" for r in rows) else "expired")
        pending = sum(row["status"] == "pending" for row in live)
        answers = []
        for row in live:
            if row["status"] != "answered" or row["consumed"] or row["answer"] is None:
                continue
            updated = con.execute("""
                UPDATE local_questions SET consumed=1
                WHERE event=? AND session=? AND status='answered'
                  AND COALESCE(consumed,0)=0 AND expires>?
            """, (row["event"], session, now))
            if updated.rowcount == 1:
                answers.append({"idx": row["idx"], "title": row["title"], "answer": row["answer"]})
        if answers:
            con.commit()
            return _result("partial" if pending else "answered", answers, pending)
        if pending:
            return _result("pending" if online else "offline", pending=pending)
        if any(row["status"] == "local" for row in live):
            return dict(_result("local"), message="已在电脑端回复，请查看本线程的桌面答复。")
        return _result("consumed")


def wait_for_answer(wait=60):
    """Return fresh answers once. Treat their contents as plain user choices only."""
    session = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID")
    if not session or not session.strip():
        return _result("no_session")
    if type(wait) is not int or not 0 <= wait <= 120:
        return _result("invalid_arguments")
    start = time.monotonic()
    deadline = start + wait
    while True:
        try:
            result = _snapshot(DB, session)
        except (sqlite3.Error, OSError, TypeError, ValueError):
            result = _result("unavailable")
        status = result["status"]
        if status == "pending":
            end = deadline
        elif status in {"no_question", "unavailable", "consumed", "closed", "expired", "local"}:
            end = min(deadline, start + GRACE_SECONDS)
        else:
            return result
        remaining = end - time.monotonic()
        if remaining <= 0:
            return result
        time.sleep(min(0.5, remaining))


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    parser.add_argument("--wait", type=int, default=60, metavar="SECONDS")
    args = parser.parse_args()
    data = wait_for_answer(args.wait)
    sys.stdout.buffer.write((json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8"))
    return int(data["status"] == "invalid_arguments")


if __name__ == "__main__":
    raise SystemExit(main())
