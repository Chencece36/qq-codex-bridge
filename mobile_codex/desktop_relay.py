"""Private JSON lines over the pinned SSH transport. No listener or execution API."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
if __name__ == "__main__":
    from bridge_config import check_worker_config
    check_worker_config()

import qq_adapter
import quick_reply
import server


PREFIX = "result-desktop-"
KEY = re.compile(r"[A-Za-z0-9_.:-]{1,160}")
SECRET = re.compile(
    r"-----BEGIN [^\n]*PRIVATE KEY|(?:sk|ghp|gho|github_pat|xox[baprs])[-_][\w-]{12,}|"
    r"bearer\s+[A-Za-z0-9._~+/=-]{8,}|(?:password|access[_-]?token|api[_-]?key|"
    r"authorization|client[_-]?secret|cookie|密码|密钥|验证码|口令)\s*['\"]?\s*[:=：]|"
    r"(?:输入|填写|提供|回复).{0,12}(?:密码|密钥|验证码|口令)|"
    r"(?:\\|/)(?:\.ssh|\.sandbox-secrets)(?:\\|/)|(?:auth\.json|id_(?:rsa|ed25519))\b|"
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\u202a-\u202e\u2066-\u2069]", re.I)
AUTH = re.compile(
    r"仅本次允许|始终允许|永久允许|允许一次|批准执行|授予权限|确认授权|授权执行|"
    r"requestApproval|allow[- ]?(?:once|always)|acceptForSession|"
    r"^(?:允许|批准|同意授权|授权|approve|allow|accept|yes to all)$", re.I)


class Rejected(Exception):
    pass


def ensure(con):
    # All hooks run inside the caller's BEGIN IMMEDIATE. executescript would commit it.
    con.execute("""CREATE TABLE IF NOT EXISTS desktop_events (
        event TEXT PRIMARY KEY, thread TEXT NOT NULL, kind TEXT NOT NULL,
        fingerprint TEXT NOT NULL, owner TEXT NOT NULL, created REAL NOT NULL,
        qid TEXT UNIQUE, options TEXT NOT NULL, expires REAL NOT NULL,
        answer TEXT, source TEXT, closed INTEGER NOT NULL DEFAULT 0)""")
    con.execute("""CREATE INDEX IF NOT EXISTS desktop_live ON desktop_events(owner,expires)
        WHERE qid IS NOT NULL AND closed=0 AND answer IS NULL""")
    con.execute("""CREATE TABLE IF NOT EXISTS desktop_files (
        event TEXT PRIMARY KEY, parent TEXT NOT NULL, sha256 TEXT NOT NULL,
        UNIQUE(parent,sha256))""")


def _mark(kind, value):
    return hashlib.sha256(("desktop:" + kind + ":" + value).encode()).hexdigest()


def cleanup(con):
    ensure(con)
    cutoff = time.time() - 30 * 86400
    con.execute("""DELETE FROM notices WHERE created<? AND token LIKE 'result-desktop-%'
                AND state NOT IN ('queued','new')""", (cutoff,))
    con.execute("DELETE FROM desktop_events WHERE created<?", (cutoff,))
    con.execute("DELETE FROM desktop_files WHERE event NOT IN (SELECT event FROM desktop_events)")


def reserved(con, qid):
    ensure(con)
    return bool(con.execute("SELECT 1 FROM seen WHERE key=?", (_mark("qid", qid),)).fetchone())


def _collides(con, qid):
    return con.execute("""SELECT 1 FROM questions WHERE qid=?
        UNION ALL SELECT 1 FROM previews WHERE qid=? LIMIT 1""", (qid, qid)).fetchone()


def _new_qid(con, now):
    for _ in range(32):
        qid = "C" + secrets.token_hex(3).upper()
        if not _collides(con, qid) and not reserved(con, qid):
            con.execute("INSERT INTO seen VALUES(?,?)", (_mark("qid", qid), now))
            return qid
    raise Rejected("question_id_busy")


def _check_text(value, limit, asking=False):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or SECRET.search(value) or (asking and AUTH.search(value.strip()))):
        raise Rejected("unsafe_or_invalid_text")
    value.encode("utf8")
    return value.strip()


def _validate(msg):
    if not isinstance(msg, dict):
        raise Rejected("invalid_request")
    kind = msg.get("type")
    if kind not in ("done", "blocked", "stalled", "ask", "file", "close", "poll"):
        raise Rejected("unknown_type")
    for field in ("thread", "event"):
        if not isinstance(msg.get(field), str) or not KEY.fullmatch(msg[field]):
            raise Rejected("invalid_key")
    fields = {"type", "event", "thread"}
    if kind == "file":
        import artifacts
        fields.update(("parent", "artifact"))
        parent = msg.get("parent")
        if not isinstance(parent, str) or not KEY.fullmatch(parent) or parent == msg["event"]:
            raise Rejected("invalid_parent")
        try:
            artifacts._validate(msg.get("artifact"))
        except (ValueError, TypeError):
            raise Rejected("invalid_artifact") from None
    elif kind not in ("close", "poll"):
        fields.add("text")
        _check_text(msg.get("text"), 1350, kind == "ask")
    if kind == "ask":
        fields.update(("options", "expires"))
        choices = msg.get("options", [])
        if not isinstance(choices, list) or len(choices) > 10:
            raise Rejected("invalid_options")
        for label in choices:
            if _check_text(label, 320, True) != label or len(label.splitlines()) != 1:
                raise Rejected("invalid_options")
        if len({s.casefold() for s in choices}) != len(choices):
            raise Rejected("invalid_options")
        if "expires" in msg:
            value = msg["expires"]
            if type(value) not in (float, int) or not math.isfinite(value):
                raise Rejected("invalid_expiry")
    if set(msg) - fields:
        raise Rejected("unexpected_fields")
    return kind, msg["event"], msg["thread"]


def _file_route(con, msg, route):
    """Reserve the hash and a file slot in the same transaction as its one notice."""
    parent, item = msg["parent"], msg["artifact"]
    row = con.execute("""SELECT n.route,n.state FROM desktop_events d
        JOIN notices n ON n.token='result-desktop-'||d.event
        WHERE d.event=? AND d.thread=? AND d.owner=? AND d.closed=0
          AND d.kind IN ('done','blocked')""", (parent, msg["thread"], route["owner"])).fetchone()
    if not row or json.loads(row["route"]) != route:
        raise Rejected("invalid_parent")
    if row["state"] in ("new", "queued"):
        raise Rejected("parent_pending")
    if row["state"] != "sent":
        raise Rejected("parent_not_delivered")
    files = con.execute("SELECT sha256 FROM desktop_files WHERE parent=?", (parent,)).fetchall()
    if any(f["sha256"] == item["sha256"] for f in files):
        raise Rejected("duplicate_artifact")
    if len(files) >= 2:
        raise Rejected("artifact_limit")
    con.execute("INSERT INTO desktop_files VALUES(?,?,?)", (msg["event"], parent, item["sha256"]))
    route.update(file_parent=parent, artifact=item)


def _add(con, msg, owner, fingerprint, now):
    event, kind = msg["event"], msg["type"]
    if not con.execute("INSERT OR IGNORE INTO seen VALUES(?,?)",
                       (_mark("event", event), now)).rowcount:
        raise Rejected("retired_event")
    route = dict(channel="qq", owner=owner, proactive=True, desktop=True)
    body, qid, expires = msg.get("text"), None, 0
    choices = msg.get("options", [])
    if kind == "file":
        _file_route(con, msg, route)
        body = "桌面任务成品"
    elif kind == "ask":
        expires = min(msg.get("expires", now + 1800), now + 86400)
        if expires <= now:
            raise Rejected("expired")
        qid = _new_qid(con, now)
        title, body = quick_reply.render(body, choices)
        body = body.rsplit("\n", 1)[0]
        other = con.execute("""SELECT 1 FROM desktop_events WHERE owner=? AND qid IS NOT NULL
                 AND closed=0 AND answer IS NULL AND expires>?
                 UNION ALL SELECT 1 FROM questions WHERE closed=0 AND answer IS NULL AND expires>?
                 LIMIT 1""", (owner, now, now)).fetchone()
        if choices:
            route["menu"] = dict(qid=qid, choices=choices, title=title, permission=False)
            if other:
                route["menu"]["panel_link"] = True
            body = f"桌面问题 {qid}\n{body}\n回复 {qid} 序号或文字"
        elif other:
            body = f"桌面问题 {qid}\n{body}\n回复 {qid} 你的答案"
        else:
            body += "\n请发「答 你的想法」。"
        if len(body) > 1550:
            raise Rejected("question_too_long")
    con.execute("""INSERT INTO desktop_events
        (event,thread,kind,fingerprint,owner,created,qid,options,expires)
        VALUES(?,?,?,?,?,?,?,?,?)""",
        (event, msg["thread"], kind, fingerprint, owner, now, qid, server.encode(choices), expires))
    server.notice(con, PREFIX + event, route, body)


_JOIN = """SELECT d.*, n.state AS delivery, n.body FROM desktop_events d
        LEFT JOIN notices n ON n.token='result-desktop-'||d.event """


def _request(msg):
    kind, event, thread = _validate(msg)
    owner = qq_adapter.pinned_owner()
    if not owner or owner in event or owner in thread:
        raise Rejected("invalid_key")
    now = time.time()
    with server.database() as con:
        ensure(con)
        row = con.execute("SELECT * FROM desktop_events WHERE event=?", (event,)).fetchone()
        if row and (row["thread"] != thread or row["owner"] != owner):
            raise Rejected("event_mismatch")
        if kind in ("poll", "close"):
            if row is None:
                raise Rejected("not_found")
            if kind == "close":
                con.execute("UPDATE desktop_events SET closed=1 WHERE event=?", (event,))
                con.execute("UPDATE notices SET state='failed' WHERE token=? AND state='new'",
                            (PREFIX + event,))
        else:
            # Replay must not change a question's options or extend its deadline.
            if kind == "file":
                content = [kind, thread, msg["parent"], sorted(msg["artifact"].items())]
            else:
                content = [kind, thread, msg["text"], msg.get("options", [])]
            fingerprint = hashlib.sha256(server.encode(content).encode()).hexdigest()
            if row is None:
                _add(con, msg, owner, fingerprint, now)
            elif row["fingerprint"] != fingerprint:
                raise Rejected("event_mismatch")
    server.try_flush()
    with server.database() as con:
        row = con.execute(_JOIN + "WHERE d.event=? AND d.thread=? AND d.owner=?",
                          (event, thread, owner)).fetchone()
        if not row:
            raise Rejected("not_found")
        closed = bool(row["closed"] or not row["qid"] or row["expires"] <= time.time())
        return dict(ok=True, event=event, qid=row["qid"], closed=closed,
                    answer=None if closed else row["answer"], source=None if closed else row["source"],
                    delivery=row["delivery"] or "unknown")


def exchange(msg):
    try:
        if isinstance(msg,dict) and msg.get("type")=="overview":
            import task_panel
            if set(msg)!={"type","tasks"}:
                raise Rejected("invalid_overview")
            with server.database() as con:
                return task_panel.snapshot(con,qq_adapter.pinned_owner(),msg["tasks"])
        return _request(msg)
    except Rejected as exc:
        return dict(ok=False, error=str(exc))
    except Exception:
        # No routes, payloads, paths or traceback in the transport.
        return dict(ok=False, error="relay_unavailable")


def _get(con, qid):
    ensure(con)
    return con.execute(_JOIN + "WHERE d.qid=?", (qid,)).fetchone()


def _authorized(con, row, user, now, *, repeated=False):
    return (row["owner"] == user and user == qq_adapter.pinned_owner()
            and not _collides(con, row["qid"]) and row["expires"] > now
            and (not row["closed"] or repeated)
            and row["delivery"] in ("sent", "queued"))


def _record(con, row, value, source):
    try:
        value = _check_text(value, 2000, True)
    except Rejected:
        return False
    return bool(con.execute("""UPDATE desktop_events SET answer=?,source=?
        WHERE qid=? AND owner=? AND closed=0 AND answer IS NULL AND expires>?""",
        (value, source, row["qid"], row["owner"], time.time())).rowcount)


def click_result(con, qid, n, user, now):
    row = _get(con, qid)
    if row is None:
        return server.ClickResult.INVALID if reserved(con, qid) else None
    options = json.loads(row["options"])
    if (not _authorized(con, row, user, now, repeated=row["answer"] is not None)
            or type(n) is not int or not 1 <= n <= len(options)):
        return server.ClickResult.INVALID
    if row["answer"] is not None:
        return server.ClickResult.REPEAT
    if _record(con, row, options[n-1], "button"):
        return server.ClickResult.RECORDED
    return server.ClickResult.INVALID


def _valid_reply(con, row, route):
    stamp = route.get("ts")
    return (route.get("channel") == "qq" and type(stamp) in (float, int)
            and int(row["created"]) <= stamp <= time.time() + 120
            and _authorized(con, row, route.get("owner"), time.time())
            and row["answer"] is None)


_LABEL = re.compile(r"(【桌面 [0-9A-F]{5} · [\u3400-\u9fffA-Za-z0-9（）() +.…-]{1,15}】) *等你(?:选择|回复)")
_AMBIGUOUS = re.compile(
    r"(?:[1-9１-９]|[1１][0-9０-９]|[2２][0-5０-５]|[一二三四五六七八九两]"
    r"|十[一二三四五六七八九]?|二十[一二三四五]?|答(?:[ \t]+|[:：][ \t]*)\S[^\r\n]*)")


def _topic(row):
    """Only trust the generated first line, never use a title as an identifier."""
    body = (row["body"] or "").removeprefix("桌面问题 " + row["qid"] + "\n")
    question = body.rsplit("\n", 1)[0]
    first, _, rest = question.partition("\n")
    match = _LABEL.fullmatch(first)
    return (match[1], rest) if match else ("【桌面】", question)


def answer(con, qid, value, route):
    row = _get(con, qid)
    if row is None and not reserved(con, qid):
        return None
    if row is None or not _valid_reply(con, row, route):
        return "该桌面问题已回答或已失效。请发 Codex 待答"
    prefix = _topic(row)[0] + " " + qid + " "
    options = json.loads(row["options"])
    if options and re.fullmatch(r"\d+", value):
        value = quick_reply.parse(value, options)
        if not value:
            return prefix + "选项序号不符。请发 Codex 待答"
    if not _record(con, row, value, "text"):
        return prefix + "未提交答案。请在电脑上处理敏感输入或授权。"
    if value in options:
        return prefix + f"已选择第 {options.index(value) + 1} 项。"
    return prefix + "已收到你的回答。"


def _live(con, user, limit):
    ensure(con)
    return con.execute(_JOIN + """WHERE d.owner=? AND d.closed=0 AND d.answer IS NULL
        AND d.qid IS NOT NULL AND d.expires>? AND n.state IN ('sent','queued')
        ORDER BY d.created DESC LIMIT ?""", (user, time.time(), limit)).fetchall()


def short_reply(con, text, route, has_mobile, key=None):
    rows = _live(con, route.get("owner"), 2)
    if not rows:
        return None
    if has_mobile or len(rows) != 1:
        # No answer is stored. The panel is queued in the same transaction as
        # the inbound message id, so a duplicate cannot answer a later question.
        if (key and _AMBIGUOUS.fullmatch(text.strip())
                and any(_valid_reply(con, candidate, route) for candidate in rows)):
            import task_panel
            task_panel.issue(con, key, route, 0)
            return True
        return False
    if not _valid_reply(con, rows[0], route):
        return False
    row = rows[0]
    options = json.loads(row["options"])
    # Free-form chat must not become an answer to a background desktop task.
    if not options and not re.match(r"^答(?:\s|[:：])", text.strip()):
        return False
    value = quick_reply.parse(text, options)
    return bool(value and _record(con, row, value, "text"))


def pending(con, user):
    rows = _live(con, user, 9)
    if not rows or user != qq_adapter.pinned_owner():
        return ""
    if len(rows) == 1:
        row = rows[0]
        label, question = _topic(row)
        hint = "序号或文字" if json.loads(row["options"]) else "你的答案"
        return f"{label} {row['qid']}\n{question}\n回复 {row['qid']} {hint}"
    lines = ["桌面有多条待答，请点原题按钮或发「回复 题号 序号或文字」。"]
    for row in rows[:8]:
        label, question = _topic(row)
        summary = f"{label} {row['qid']} " + " ".join(question.split())
        lines.append(summary if len(summary) <= 125 else summary[:124] + "…")
    if len(rows) > 8:
        lines.append("这里只列出最近 8 题，请从待答面板查看更多。")
    return "\n".join(lines)


def serve(reader, writer):
    limit = 32768
    while line := reader.readline(limit + 1):
        if len(line) > limit:
            while line and not line.endswith(b"\n"):
                line = reader.readline(limit + 1)
            result = dict(ok=False, error="too_large")
        else:
            try:
                result = exchange(json.loads(line))
            except (ValueError, RecursionError):
                result = dict(ok=False, error="invalid_json")
        writer.write(server.encode(result).encode() + b"\n")
        writer.flush()


if __name__ == "__main__":
    os.umask(0o077)
    serve(sys.stdin.buffer, sys.stdout.buffer)
