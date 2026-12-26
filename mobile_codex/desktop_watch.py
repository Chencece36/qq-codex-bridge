"""Mirror desktop turns to the private QQ relay. No UI control or Codex history writes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import worker
from desktop_text import messages
import desktop_files
import desktop_phone
import subprocess
from task_labels import desktop_label
from bridge_config import attachments_enabled

HOME = worker.STATE
from bridge_config import CODEX_HOME
TITLE_INDEX = CODEX_HOME/"session_index.jsonl"
REMOTE = "desktop"
SENSITIVE = re.compile(
    r"(?i)-----BEGIN |(?:sk|ghp|gho|github_pat|xox[baprs])[-_][\w-]{12,}|"
    r"bearer\s+\S+|password|passphrase|access[_-]?token|api[_-]?key|authorization|"
    r"client[_-]?secret|cookie|验证码|密码|密钥|口令|私钥|助记词|动态码|身份证|银行卡|"
    r"[\w.-]+@[\w.-]+\.[a-z]{2,}|\b1[3-9]\d{9}\b|[a-z0-9_+/=-]{40,}|"
    r"[\\/](?:\.ssh|\.sandbox-secrets)[\\/]|auth\.json|id_(?:rsa|ed25519)|"
    r"[\x00-\x08\x0b-\x0c\x0e-\x1f\u202a-\u202e\u2066-\u2069]")
APPROVAL = re.compile(
    r"(?i)仅本次允许|始终允许|允许一次|永久允许|授权执行|授予权限|同意授权|"
    r"确认授权|批准执行|requestApproval|allow[- ]?(?:once|always)|acceptForSession|"
    r"^(?:允许|批准|授权|approve|allow|accept|yes to all)$")


def key(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def project(cwd):
    name = PureWindowsPath(str(cwd or "")).name
    return "电脑 Codex" if not name or SENSITIVE.search(name) or name.lower()=="codex" else "Codex · "+name[:30]


def minutes(root):
    try:
        n = int((root/"stall-minutes.txt").read_text("utf-8-sig").strip())
        if 5<=n<=120:
            return n
    except (OSError, ValueError):
        pass
    return 15


def log(root, msg):
    try:
        path=root/"desktop.log"
        if path.exists() and path.stat().st_size>250000:
            path.replace(root/"desktop-previous.log")
        with path.open("a",encoding="utf8") as file:
            file.write(time.strftime("%Y-%m-%d %H:%M:%S ")+msg+"\n")
    except OSError:
        pass


class Wakeup:
    """A process-local-session Windows event. It carries no data or authority."""
    def __init__(self, root):
        self.handle=None
        if sys.platform!="win32":
            return
        import ctypes
        from ctypes import wintypes as w
        k=ctypes.WinDLL("kernel32",use_last_error=True)
        k.CreateEventW.argtypes=[w.LPVOID,w.BOOL,w.BOOL,w.LPCWSTR]
        k.CreateEventW.restype=w.HANDLE
        k.WaitForSingleObject.argtypes=[w.HANDLE,w.DWORD]
        k.WaitForSingleObject.restype=w.DWORD
        for fn in (k.CloseHandle,k.SetEvent):
            fn.argtypes=[w.HANDLE]
            fn.restype=w.BOOL
        self.kernel=k
        name="Local\\CodexQQ."+key(str(Path(root).resolve()).casefold())[:24]
        self.handle=k.CreateEventW(None,False,False,name)

    def signal(self):
        return bool(self.handle and self.kernel.SetEvent(self.handle))

    def wait(self,seconds):
        if self.handle:
            rc=self.kernel.WaitForSingleObject(self.handle,int(seconds*1000))
            if rc in (0,258):
                return rc==0
        time.sleep(seconds)
        return False

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle=None


class Monitor:
    def __init__(self, root):
        self.root=Path(root)
        self.root.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(self.root/"desktop.db",timeout=4)
        self.db.row_factory=sqlite3.Row
        self.db.executescript("""
          PRAGMA journal_mode=WAL;
          PRAGMA synchronous=FULL;
          PRAGMA trusted_schema=OFF;
          CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
          CREATE TABLE IF NOT EXISTS active(session TEXT PRIMARY KEY,turn TEXT,project TEXT,
              last REAL,stalled INTEGER DEFAULT 0);
          CREATE TABLE IF NOT EXISTS local_questions(event TEXT PRIMARY KEY,session TEXT,turn TEXT,
              call_id TEXT,idx INTEGER,title TEXT,status TEXT,answer TEXT,expires REAL,created REAL,
              consumed INTEGER DEFAULT 0);
          CREATE INDEX IF NOT EXISTS latest_call ON local_questions(session,created);
          CREATE TABLE IF NOT EXISTS outgoing(event TEXT PRIMARY KEY,request TEXT,due REAL,created REAL);
          CREATE TABLE IF NOT EXISTS page_order(event TEXT PRIMARY KEY,previous TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS settled(event TEXT PRIMARY KEY,kind TEXT,delivery TEXT,stamp REAL);
        """)
        desktop_files.install(self.db)
        self.last_gc=0

    def enqueue(self, kind, event, sid, now, **payload):
        if self.db.execute("SELECT 1 FROM settled WHERE event=?", (event,)).fetchone():
            return
        msg=dict(type=kind, event=event, thread=key(sid), **payload)
        self.db.execute("INSERT OR IGNORE INTO outgoing VALUES(?,?,?,?)",
                        (event,json.dumps(msg,ensure_ascii=False),now,now))

    def report(self, kind, event, sid, now, heading, body, notes=()):
        # Apply this only to the owner notification, before ordered pagination.
        body=desktop_phone.present(body or "",notes)
        previous=None
        for number,text in enumerate(messages(heading,body),1):
            token=event if number==1 else key(event,"page",number)
            self.enqueue(kind,token,sid,now,text=text)
            if previous:
                self.db.execute("""INSERT OR IGNORE INTO page_order
                    SELECT event,? FROM outgoing WHERE event=?""",(previous,token))
            previous=token
        return previous

    def end_question(self, row, status, now):
        event=row["event"]
        self.db.execute("UPDATE local_questions SET status=?,answer=NULL WHERE event=?",(status,event))
        msg=dict(type="close",thread=key(row["session"]),event=event)
        self.db.execute("INSERT OR REPLACE INTO outgoing VALUES(?,?,?,?)",
                        (event,json.dumps(msg),now,now))

    def finish_group(self, sid, turn, now):
        for row in self.db.execute("""SELECT * FROM local_questions WHERE session=? AND turn=?
                                   AND status IN ('pending','answered')""",(sid,turn)).fetchall():
            self.end_question(row,"closed",now)
        self.db.execute("DELETE FROM active WHERE session=? AND turn=?",(sid,turn))

    def question(self, e, label, now):
        sid,turn,call=e["session_id"],e["turn_id"],e.get("call_id")
        if not call: return
        expires=min(e.get("timestamp",now),now)+1800
        if expires<=now: return
        questions=e.get("questions",[])
        if e.get("sensitive") or any(SENSITIVE.search(v) or APPROVAL.search(v.strip())
                                    for q in questions for v in [q["title"],*q["options"]]):
            self.enqueue("blocked",key(sid,turn,call,"private"),sid,now,
                         text=label+" 等你确认，请在电脑查看原始请求。")
            return
        for idx,q in enumerate(questions):
            event=key(sid,turn,call,idx)
            title=q.get("title","").strip()
            options=q.get("options") or []
            parts=[title,*options]
            if (not title or len(options)>10 or
                sum(map(len,parts))>1250 or any(len(o)>320 or len(o.splitlines())!=1 for o in options)
                or len({o.casefold() for o in options})!=len(options)):
                self.enqueue("blocked",event,sid,now,text=label+" 等你确认，请在电脑查看原始请求。")
                continue
            new=self.db.execute("""INSERT OR IGNORE INTO local_questions
               (event,session,turn,call_id,idx,title,status,expires,created)
               VALUES(?,?,?,?,?,?,'pending',?,?)""",(event,sid,turn,call,idx,title,expires,now))
            if new.rowcount:
                self.enqueue("ask",event,sid,now,text=label+" 等你选择\n"+title if options else
                             label+" 等你回复\n"+title,options=options,expires=expires)

    def event(self, e, now):
        sid,turn,kind=e["session_id"],e["turn_id"],e["kind"]
        if not sid or not turn: return
        current=self.db.execute("SELECT * FROM active WHERE session=?",(sid,)).fetchone()
        if current and current["turn"]==turn and current["project"].startswith("【桌面 "):
            label=current["project"]
        else:
            label=desktop_label(key(sid,turn,"end")[:5],sid,
                PureWindowsPath(str(e.get("cwd") or "")).name, TITLE_INDEX)
        if kind in ("started","question","activity","attention"):
            if current and current["turn"]!=turn:
                self.finish_group(sid,current["turn"],now)
            self.db.execute("DELETE FROM outgoing WHERE event=?",(key(sid,turn,"stalled"),))
            self.db.execute("""INSERT INTO active(session,turn,project,last) VALUES(?,?,?,?)
                ON CONFLICT(session) DO UPDATE SET last=excluded.last,project=excluded.project""",(sid,turn,label,now))
            if kind=="question": self.question(e,label,now)
            if kind=="attention":
                self.report("blocked",key(sid,turn,e["call_id"],"attention"),sid,now,
                            label+" · 需要你处理",e.get("text") or "请回到电脑查看。")
        elif kind in ("answered","cancelled"):
            self.db.execute("UPDATE active SET last=? WHERE session=? AND turn=?",(now,sid,turn))
            for row in self.db.execute("""SELECT * FROM local_questions WHERE session=? AND turn=?
                    AND call_id=? AND status='pending'""",(sid,turn,e.get("call_id"))).fetchall():
                if e.get("idx") in (None,row["idx"]):
                    self.end_question(row,"local" if kind=="answered" else "closed",now)
        elif kind in ("complete","blocked","error","aborted"):
            self.finish_group(sid,turn,now)
            self.db.execute("DELETE FROM outgoing WHERE event=?",(key(sid,turn,"stalled"),))
            status={"complete":"已完成","blocked":"需要你处理","error":"执行出错","aborted":"已中断"}[kind]
            parent=key(sid,turn,"end")
            last=self.report("done" if kind=="complete" else "blocked",parent,
                             sid,now,f"{label} · {status}",e.get("text"),e.get("file_notes",()))
            if (attachments_enabled() and kind=="complete" and e.get("files") and last
                    and e.get("text") and not desktop_phone._ASSIGN.search(e["text"])
                    and not desktop_phone._CRED.search(e["text"])
                    and not SENSITIVE.fullmatch(e["text"].strip())):
                desktop_files.schedule(self.db,parent,key(sid),last,e["files"],now)

    def ingest(self, events, now=None):
        now=time.time() if now is None else now
        after=minutes(self.root)
        with self.db as c:
            for e in events: self.event(e,now)
            for row in c.execute("""SELECT * FROM local_questions WHERE (expires<=? OR consumed=1)
                        AND status IN ('pending','answered')""",(now,)).fetchall():
                self.end_question(row,"closed",now)
                if row["status"]=="pending":
                    c.execute("UPDATE active SET last=? WHERE session=? AND turn=?",
                              (now,row["session"],row["turn"]))
            for row in c.execute("""SELECT * FROM active a WHERE stalled=0 AND last<=?
                    AND NOT EXISTS (SELECT 1 FROM local_questions q WHERE q.session=a.session
                    AND q.turn=a.turn AND q.status='pending')""",(now-60*after,)).fetchall():
                c.execute("UPDATE active SET stalled=1 WHERE session=?",(row["session"],))
                self.enqueue("stalled",key(row["session"],row["turn"],"stalled"),row["session"],now,
                             text=f"{row['project']} 已有 {after} 分钟没有新进展，可能在运行耗时操作。请查看电脑。")
            if now-self.last_gc>3600:
                c.execute("DELETE FROM local_questions WHERE expires<?",(now-86400,))
                c.execute("DELETE FROM settled WHERE stamp<?",(now-30*86400,))
                c.execute("DELETE FROM active WHERE last<?",(now-2*86400,))
                self.last_gc=now
            c.execute("INSERT OR REPLACE INTO meta VALUES('heartbeat',?)",(str(now),))

    def due(self):
        # The relay sorts queued files by name. Publish the next page only after the
        # preceding receipt settles. A question in another thread need not wait.
        return self.db.execute("""SELECT o.* FROM outgoing o
                               LEFT JOIN page_order p ON p.event=o.event
                               LEFT JOIN outgoing prior ON prior.event=p.previous
                               WHERE o.due<=? AND prior.event IS NULL
                               ORDER BY o.due,o.rowid LIMIT 1""",
                               (time.time(),)).fetchone()

    def deliver(self, conn, row):
        request=json.loads(row["request"])
        event,kind=request["event"],request["type"]
        if kind=="file" and not attachments_enabled():
            with self.db as db:
                db.execute("DELETE FROM outgoing WHERE event=?", (event,))
                db.execute("DELETE FROM pending_files WHERE event=?", (event,))
                db.execute("INSERT OR IGNORE INTO settled VALUES(?, 'file', 'disabled', ?)", (event,time.time()))
            return
        response=conn.request(request)
        now=time.time()
        if response.get("ok") and response.get("event")!=event:
            raise ValueError("relay event mismatch")
        if response.get("error") in ("relay_unavailable","parent_pending"):
            raise ConnectionError("relay unavailable")
        with self.db as db:
            # The desktop may have closed this question while the poll was in
            # flight. Never let that stale response replace the close request.
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            live=db.execute("SELECT request FROM outgoing WHERE event=?",(event,)).fetchone()
            if live is None or live["request"]!=row["request"]:
                return
            code=response.get("delivery") if response.get("ok") else "invalid"
            if kind=="close":
                code="closed"
            elif not response.get("ok") or code in ("unknown","failed"):
                db.execute("UPDATE local_questions SET status='closed' WHERE event=? AND status='pending'",(event,))
                if kind=="ask" and not response.get("ok"):
                    self.enqueue("blocked",key(event,"fallback"),request["thread"],now,
                                 text="电脑 Codex 有一道问题无法完整显示，请在电脑上回答。")
                log(self.root,"relay "+str(response.get("error") or code)[:42])
            elif response.get("answer") is not None:
                answer=response["answer"]
                if not isinstance(answer,str) or not answer.strip() or len(answer)>2000:
                    raise ValueError("invalid answer")
                cur=db.execute("""UPDATE local_questions SET status='answered',answer=?
                              WHERE event=? AND status='pending' AND expires>?""",(answer,event,now))
                if cur.rowcount:
                    db.execute("""UPDATE active SET last=? WHERE session=(
                                    SELECT session FROM local_questions WHERE event=?)""",(now,event))
                code="answered"
            elif not response.get("closed") or code in ("queued","new"):
                poll={"event":event,"type":"poll","thread":request["thread"]}
                fast = db.execute(
                    "SELECT 1 FROM local_questions WHERE event=? AND substr(call_id,1,7)='dualui_'",
                    (event,)).fetchone() or db.execute(
                    "SELECT 1 FROM pending_files WHERE event=? OR parent=? LIMIT 1",
                    (event,event)).fetchone()
                db.execute("UPDATE outgoing SET request=?,due=? WHERE event=?",
                           (json.dumps(poll),now+(0.85 if fast else 2),event))
                if kind!="poll": log(self.root,kind+" queued "+event[:8])
                return
            else:
                db.execute("UPDATE local_questions SET status='closed' WHERE event=? AND status='pending'",(event,))
            db.execute("DELETE FROM outgoing WHERE event=?",(event,))
            db.execute("DELETE FROM page_order WHERE event=?",(event,))
            db.execute("INSERT OR REPLACE INTO settled VALUES(?,?,?,?)",(event,kind,code,now))
            if kind in ("file","poll"):
                desktop_files.finish(db,event,code,response,now)
            log(self.root,f"{kind} {code} {event[:8]}")


def overview(db):
    """No transcripts, raw session IDs or paths. The relay expires this snapshot."""
    rows=db.execute("""SELECT project, stalled FROM active WHERE last>?
                       ORDER BY project LIMIT 24""",(time.time()-86400,)).fetchall()
    return [[r["project"],bool(r["stalled"])] for r in rows if
            r["project"].startswith("【桌面 ") and not SENSITIVE.search(r["project"])]


def _disconnect(root, connection):
    # An SSH process can still be winding down after kill(). The durable queue
    # keeps the original event ID until a fresh connection sees its receipt.
    try:
        connection.close()
    except (subprocess.TimeoutExpired, OSError) as exc:
        log(root, "ssh close " + type(exc).__name__)


def run(root=HOME):
    from desktop_events import Reader
    monitor=Monitor(root)
    transfers=desktop_files.Transfers() if attachments_enabled() else None
    if not transfers:
        with monitor.db as db:
            db.execute("DELETE FROM pending_files")
    reader=Reader(root)
    wake=Wakeup(root)
    connection=None
    retry=busy_retry=last_send=0
    snapshot=None
    refresh=0
    backoff=2
    log(root,"started")
    while True:
        scan_started=time.time()
        events=reader.poll(commit=False)
        monitor.ingest(events,scan_started)
        reader.commit()
        if transfers:
            transfers.tick(monitor.db,lambda msg: log(root,msg))
        now=time.monotonic()
        # A notification arriving during a long, idle reconnect delay should
        # not have to wait for the next task panel refresh.
        if now>=retry or (now>=busy_retry and monitor.due() is not None):
            retry=busy_retry=0
            try:
                for _ in range(8):
                    row=monitor.due()
                    if row is None: break
                    if connection is None: connection=worker.Session(None,REMOTE)
                    monitor.deliver(connection,row)
                    last_send=time.monotonic()
                    backoff=2
                current=overview(monitor.db)
                if current!=snapshot or (current and now>=refresh):
                    if connection is None: connection=worker.Session(None,REMOTE)
                    response=connection.request(dict(type="overview",tasks=current))
                    if not response.get("ok"):
                        log(root,"overview unavailable")
                    if response.get("ok"): backoff=2
                    snapshot=current
                    refresh=now+45
                    last_send=time.monotonic()
                if connection and now-last_send>90:
                    _disconnect(root, connection)
                    connection=None
            except Exception as exc:
                log(root,"retry "+type(exc).__name__)
                if connection: _disconnect(root, connection)
                connection=None
                failed_at=time.monotonic()
                retry=failed_at+backoff
                busy_retry=failed_at+10
                backoff=min(60,2*backoff)
        # Keep idle costs unchanged. Wake more promptly while a linked card is open.
        pending=monitor.db.execute("""SELECT 1 FROM local_questions WHERE status='pending'
                                   AND expires>? AND substr(call_id,1,7)='dualui_' LIMIT 1""",(time.time(),)).fetchone()
        # Only poll more promptly while there is actionable attachment work.
        sending=transfers and (transfers.active or monitor.db.execute(
            "SELECT 1 FROM pending_files WHERE due<=? LIMIT 1",(time.time(),)).fetchone())
        wake.wait(0.45 if pending or sending else 2)


def main():
    import msvcrt
    HOME.mkdir(parents=True,exist_ok=True)
    with (HOME/"monitor.lock").open("a+b") as lock:
        try: msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError: return
        run()


if __name__=="__main__":
    try: main()
    except Exception as err:
        log(HOME,"fatal "+type(err).__name__)
        raise
