"""Owner QQ commands, transactional queue and private stdio protocol over SSH."""
import contextlib
from enum import Enum
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quick_reply
import suggestions
from task_labels import mobile_label

from bridge_config import check_worker_config, front_home

if __name__ == "__main__":
    check_worker_config()
ROOT = front_home() / "mobile_codex"
PAGE = 1050
LIMIT = 80000
HELP = """本机 Codex · 仅限本人 QQ 私聊
Codex 帮我写一份项目计划
Codex 状态
Codex 面板（点选任务查看待答问题）
Codex 结果 编号 [页码]
Codex 取消 编号
Codex 待答
Codex 继续 你的要求
Codex 关闭建议 / Codex 开启建议
结果下方的建议可直接点，也可以忽略。
有选项时直接点按钮或回数字。需要其他答案，发「答 你的想法」。
关机时自动排队，电脑接入后逐个处理。请把要求写在同一条文字消息里。"""
LABEL = dict(waiting="排队中", running="处理中", done="已完成", failed="未完成", cancelled="已取消")

def encode(x):
    return json.dumps(x, ensure_ascii=False, separators=(',', ':'))

@contextlib.contextmanager
def database():
    from qq_adapter import pinned_owner
    owner_key = hashlib.sha256(pinned_owner().encode()).hexdigest()
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    con = sqlite3.connect(ROOT / "queue.db", timeout=6)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA synchronous=FULL")
        con.executescript("""
        CREATE TABLE IF NOT EXISTS jobs (
          id TEXT PRIMARY KEY, prompt TEXT NOT NULL, route TEXT NOT NULL, state TEXT NOT NULL,
          created REAL NOT NULL, started REAL, ended REAL, result TEXT);
        CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY, created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS notices (
          token TEXT PRIMARY KEY, route TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL,
          created REAL NOT NULL, updated REAL NOT NULL, job TEXT);
        CREATE INDEX IF NOT EXISTS pending ON notices(state, updated);
        CREATE TABLE IF NOT EXISTS client (id INTEGER PRIMARY KEY, worker TEXT, last REAL);
        CREATE TABLE IF NOT EXISTS questions (
          qid TEXT PRIMARY KEY, job TEXT, body TEXT, options TEXT, permission INTEGER,
          expires REAL, answer TEXT, closed INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS previews (
          qid TEXT PRIMARY KEY, owner TEXT, expires REAL, picked INTEGER);
        CREATE TABLE IF NOT EXISTS next_steps (
          sid TEXT PRIMARY KEY, parent TEXT UNIQUE NOT NULL, labels TEXT NOT NULL,
          expires REAL NOT NULL, child TEXT);
        CREATE TABLE IF NOT EXISTS continuations (
          child TEXT PRIMARY KEY, parent TEXT NOT NULL, task TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS preferences (name TEXT PRIMARY KEY, value TEXT);
        """)
        con.execute("BEGIN IMMEDIATE")
        con.execute("INSERT OR IGNORE INTO preferences VALUES('owner', ?)", (owner_key,))
        if con.execute("SELECT value FROM preferences WHERE name='owner'").fetchone()[0] != owner_key:
            raise PermissionError("Use a separate FRONT_HOME for each owner")
        yield con
        con.commit()
    finally:
        con.close()

def online(con):
    row = con.execute("SELECT last FROM client WHERE id=1").fetchone()
    return row is not None and time.time()-row["last"] < 45

def enabled(con):
    return not con.execute("SELECT 1 FROM preferences WHERE name='suggestions' AND value='off'").fetchone()

def next_menu(con,job,completion,body):
    """Never turn a suggestion into a waiting question, or block a task on a prediction."""
    if job["state"]!="done" or len(job["result"])>PAGE or not enabled(con): return None
    if con.execute("SELECT 1 FROM questions WHERE job=? AND permission=1",(job["id"],)).fetchone():
        return None
    items=suggestions.predict(job["prompt"],job["result"],completion.get("files",[]))
    labels=[item["label"] for item in items if item["label"] in suggestions.catalog()]
    if not labels: return None
    rank=completion.get("rank")
    if isinstance(rank,list):
        labels.sort(key=lambda s:rank.index(s) if s in rank else len(rank))
    sid="S"+secrets.token_hex(6).upper()
    con.execute("INSERT INTO next_steps VALUES(?,?,?,?,NULL)",
                (sid,job["id"],encode(labels),time.time()+86400))
    return dict(qid=sid,choices=labels,title=body,optional=True)

def enqueue(con,cmd,route):
    if con.execute("SELECT count(*) FROM jobs WHERE state='waiting'").fetchone()[0]>=100:
        return None
    while True:
        jid=secrets.token_hex(3).upper()
        if not con.execute("SELECT 1 FROM jobs WHERE id=?",(jid,)).fetchone(): break
    con.execute("INSERT INTO jobs (id,prompt,route,state,created) VALUES (?,?,?,'waiting',?)",
                (jid,cmd,encode(route),time.time()))
    return jid

def continue_job(con,parent,route,label,task):
    child=enqueue(con,label,route)
    if child:
        con.execute("INSERT INTO continuations VALUES(?,?,?)",(child,parent,task))
        con.execute("UPDATE next_steps SET child=? WHERE parent=? AND child IS NULL",(child,parent))
    return child

class ClickResult(Enum):
    """QQ callback results. A repeat is acknowledged without changing the decision."""
    RECORDED = 0
    INVALID = 1
    REPEAT = 3

def choose_next(sid,n,uid,user):
    return next_result(sid,n,uid,user) is ClickResult.RECORDED

def next_result(sid,n,uid,user):
    """The callback only supplies an index. The task comes from the server catalog."""
    if not re.fullmatch(r"S[0-9A-F]{12}",sid) or not uid or not user: return ClickResult.INVALID
    digest=hashlib.sha256(encode(["suggestion",user,sid,n,uid]).encode()).hexdigest()
    with database() as con:
        if con.execute("SELECT 1 FROM seen WHERE key=?",(digest,)).fetchone(): return ClickResult.RECORDED
        if not enabled(con): return ClickResult.INVALID
        row=con.execute("""SELECT s.*,j.route FROM next_steps s JOIN jobs j ON j.id=s.parent
            JOIN notices n ON n.token='result-'||j.id
            WHERE s.sid=? AND s.expires>? AND j.state='done'
              AND n.state IN ('queued','sent')""",(sid,time.time())).fetchone()
        if not row: return ClickResult.INVALID
        route=json.loads(row["route"])
        if route.get("channel")!="qq" or route.get("owner")!=user: return ClickResult.INVALID
        labels=json.loads(row["labels"])
        if not 1<=n<=len(labels): return ClickResult.INVALID
        if row["child"] is not None: return ClickResult.REPEAT
        label=labels[n-1]
        task=suggestions.catalog().get(label)
        if not task or not continue_job(con,row["parent"],route,label,task): return ClickResult.INVALID
        con.execute("INSERT INTO seen VALUES(?,?)",(digest,time.time()))
        return ClickResult.RECORDED

def job_payload(con,job):
    out={"id":job["id"],"prompt":job["prompt"]}
    old=con.execute("SELECT parent,task FROM continuations WHERE child=?",(job["id"],)).fetchone()
    if old:
        parent=old["parent"]
        if not re.fullmatch(r"[A-F0-9]{6}",parent): raise ValueError("invalid parent")
        out["parent"]=parent
        out["prompt"]=old["task"]
    return out

def notice(con, token, route, text, job=None, *, state="new"):
    now = time.time()
    con.execute("INSERT OR IGNORE INTO notices VALUES(?,?,?,?,?,?,?)",
                (token, encode(route), text, state, now, now, job))

def flush(*, receipts=False):
    from qq_adapter import deliver
    # Serialize file publication with SQL state updates. Delivery is idempotent by token.
    with database() as con:
        now = time.time()
        since = now + 1 if receipts else now - 3
        # The gateway processes hashed filenames, so expose just the next file of
        # each job once the previous text/file has a terminal receipt. Insertion
        # order is the worker's order even across restarts or two concurrent flushes.
        for row in con.execute("""SELECT * FROM notices
            WHERE state='new' OR (state='queued' AND updated<?)
            OR (state='queued' AND updated<? AND
                (token GLOB 'file-*' OR token GLOB 'result-desktop-*'))
            OR (state='waiting_file' AND rowid IN (
                SELECT min(rowid) FROM notices
                WHERE state IN ('new','queued','waiting_file') AND job IS NOT NULL
                  AND (token='result-'||job OR token GLOB 'file-'||job||'-*')
                GROUP BY job))
            ORDER BY created,rowid LIMIT 12""", (since,now-0.75)).fetchall():
            try:
                state = deliver(row["token"], json.loads(row["route"]), row["body"])
            except Exception as exc:
                print("mobile delivery", type(exc).__name__, file=sys.stderr, flush=True)
                if now-row["created"] < 600:
                    continue
                state = "failed"
            if state not in ("queued", "sent", "failed", "unknown"):
                raise RuntimeError("invalid delivery status")
            if state == 'queued' and now-row['created'] > 86400:
                state = 'unknown'
            con.execute("UPDATE notices SET state=?,updated=? WHERE token=?",
                        (state, now, row["token"]))

def try_flush(*, receipts=False):
    try:
        flush(receipts=receipts)
    except Exception as exc:
        print("mobile outbox",type(exc).__name__,file=sys.stderr,flush=True)

def _header(job, state):
    return mobile_label(job["id"], job["prompt"]) + state

def question_header(job, permission, choices):
    state = "需要审批" if permission else ("待选择" if choices else "待回答")
    return _header(job, state)

def page(row, num=1):
    jid, state = row["id"], row["state"]
    header = _header(row, LABEL[state])
    if not row['result']:
        return header
    body = row['result']
    pages = (len(body)+PAGE-1)//PAGE
    if num < 1 or num > pages:
        return header + f"\n共 {pages} 页。请发 Codex 结果 {jid} 1"
    if pages>1:
        header += f"（{num}/{pages}）"
    tail = f"\n下一页请发 Codex 结果 {jid} {num+1}" if num<pages else ""
    return header + "\n" + body[(num-1)*PAGE:num*PAGE] + tail

def status(con):
    active=online(con)
    entries = ['电脑 Codex · '+('在线' if active else '离线，任务会保留')]
    num=con.execute("SELECT count(*) FROM jobs WHERE state='waiting'").fetchone()[0]
    entries.append(f"等待 {num} 项，最近任务")
    pending={q["job"]:q for q in con.execute("""SELECT job,permission,options FROM questions
        WHERE answer IS NULL AND closed=0 AND expires>?""",(time.time(),))}
    if pending: entries.append("发 Codex 面板 查看待答问题")
    for row in con.execute("""SELECT *, (SELECT state FROM notices n WHERE n.job=jobs.id
          ORDER BY created DESC LIMIT 1) AS delivery FROM jobs
          ORDER BY (state='running') DESC,(state='waiting') DESC,created DESC LIMIT 8"""):
        entry=_header(row,LABEL[row["state"]])
        if not active and row["state"]=="running":
            entry=_header(row,"执行端断线，待核对")
        elif row["state"]=="running" and row["id"] in pending:
            question=pending[row["id"]]
            entry=question_header(row,question["permission"],json.loads(question["options"]))
        if row["delivery"] in ("failed","unknown"):
            entry+="，回传未确认"
        entries.append(entry)
    entries.append("查看完整答复请发 Codex 结果 编号")
    return "\n".join(entries)

def _record(con,row,value,route=None):
    con.execute("UPDATE questions SET answer=? WHERE qid=? AND answer IS NULL",(value,row["qid"]))
    if route:
        con.execute("UPDATE jobs SET route=? WHERE id=?",(encode(route),row["job"]))

def short_reply(key,text,route):
    """Only match one pending, unexpired question across desktop and mobile."""
    import desktop_relay
    if not (ROOT/"queue.db").is_file(): return False
    digest=hashlib.sha256(key.encode("utf8")).hexdigest()
    with database() as con:
        if con.execute("SELECT 1 FROM seen WHERE key=?",(digest,)).fetchone(): return True
        rows=con.execute("""SELECT q.*,j.route,n.created FROM questions q
          JOIN jobs j ON j.id=q.job JOIN notices n ON n.token='ask-'||q.job||'-'||q.qid
          WHERE q.answer IS NULL AND q.closed=0 AND q.expires>? AND j.state='running'
          AND n.state IN ('queued','sent') LIMIT 2""",(time.time(),)).fetchall()
        desktop=desktop_relay.short_reply(con,text,route,bool(rows),key)
        if desktop is False: return False
        if desktop is None:
            if len(rows)!=1: return False
            row=rows[0]
            if (route.get("owner")!=json.loads(row["route"])["owner"]
                or route.get("ts",0)<int(row["created"]) or route.get("channel")!="qq"): return False
            value=quick_reply.parse(text,json.loads(row["options"]),bool(row["permission"]))
            if value is None: return False
            _record(con,row,value,route)
        con.execute("INSERT INTO seen VALUES(?,?)",(digest,time.time()))
    if desktop:
        try_flush()
    return True

def click(qid,n,uid,user):
    return click_result(qid,n,uid,user) is ClickResult.RECORDED

def click_result(qid,n,uid,user):
    """One owner, one live question, one decision. Stale buttons never target another job."""
    import desktop_relay
    now=time.time()
    digest=hashlib.sha256(encode(["click",user,qid,n,uid]).encode("utf8")).hexdigest()
    with database() as con:
        if con.execute("SELECT 1 FROM seen WHERE key=?",(digest,)).fetchone(): return ClickResult.RECORDED
        desktop=desktop_relay.click_result(con,qid,n,user,now)
        if desktop is not None:
            if desktop is ClickResult.RECORDED:
                con.execute("INSERT INTO seen VALUES(?,?)",(digest,now))
            return desktop
        row=con.execute("""SELECT q.*,j.route,j.state FROM questions q JOIN jobs j ON j.id=q.job
            WHERE q.qid=?""",(qid,)).fetchone()
        if row is None:
            # A preview has one row of up to three buttons. It never starts a job.
            preview=con.execute("SELECT picked FROM previews WHERE qid=? AND owner=? AND expires>?",
                                (qid,user,now)).fetchone()
            if n not in (1,2,3) or not preview: return ClickResult.INVALID
            if preview["picked"] is not None: return ClickResult.REPEAT
            con.execute("UPDATE previews SET picked=? WHERE qid=? AND picked IS NULL",(n,qid))
        else:
            if json.loads(row["route"])["owner"]!=user or row["expires"]<=now: return ClickResult.INVALID
            options=json.loads(row["options"])
            if not 1<=n<=len(options): return ClickResult.INVALID
            if row["answer"] is not None: return ClickResult.REPEAT
            if row["closed"] or row["state"]!="running": return ClickResult.INVALID
            _record(con,row,options[n-1])
        con.execute("INSERT INTO seen VALUES(?,?)",(digest,now))
        return ClickResult.RECORDED

def answer(con, cmd, route):
    import desktop_relay
    m=re.fullmatch(r"回复\s+(C[0-9A-F]{6})\s+(.{1,2000})",cmd,re.I|re.S)
    if not m: return "请发「回复 C题号 选项序号或文字」。发 Codex 待答 查看原题。"
    qid,value=m[1].upper(),m[2].strip()
    desktop=desktop_relay.answer(con,qid,value,route)
    if desktop is not None: return desktop or None
    row=con.execute("""SELECT q.*,j.id,j.prompt,j.state,j.route FROM questions q
        JOIN jobs j ON j.id=q.job WHERE qid=?""",(qid,)).fetchone()
    if not row or json.loads(row["route"]).get("owner")!=route.get("owner"):
        return "该题已答、已失效或题号不符。请发 Codex 待答"
    if row["answer"] is not None or row["closed"] or row["state"]!="running" or row["expires"]<=time.time():
        return _header(row, "该题已答或已失效") + "\n请发 Codex 待答"
    options=json.loads(row["options"])
    if row["permission"]:
        value=quick_reply.parse(value,options,True)
    elif options and re.fullmatch(r"[0-9]+",value):
        n=int(value)
        if not 1<=n<=len(options):
            return _header(row, "没有该选项") + f"\n请核对题号 {qid} 和序号后再回复。"
        value=options[n-1]
    if not value or (row["permission"] and value not in options):
        return _header(row, "未作决定") + "\n权限请求只能使用列出的选项。"
    _record(con,row,value,route)
    return _header(row, "已收到审批决定" if row["permission"] else "已收到回答")

def ask(con, job, q, now):
    import desktop_relay
    qid=q["qid"]
    if not re.fullmatch("C[0-9A-F]{6}",qid): raise ValueError("bad question id")
    if desktop_relay.reserved(con,qid): return {"expired":True}
    existing=con.execute("SELECT * FROM questions WHERE qid=?",(qid,)).fetchone()
    if existing:
        if existing["job"]!=job["id"] or existing["closed"] or existing["expires"]<=now:
            return {"expired":True}
        return {"answer":existing["answer"]}
    choices=q["options"]
    if not isinstance(choices,list) or len(choices)>25: raise ValueError("bad choices")
    permission=bool(q.get("permission"))
    expires=min(float(q["expires"]),now+(600 if permission else 1800))
    if expires<=now: return {"expired":True}
    title,text=quick_reply.render(q["question"],choices,permission)
    heading=question_header(job,permission,choices)+"\n"
    if len(text)>1550: return {"expired":True}
    route=json.loads(job["route"])
    mixed=bool(desktop_relay.pending(con,route["owner"]))
    fallback=text
    if mixed:
        # The unqualified shortcut in the normal fallback is ambiguous here.
        hint=(f"请发「回复 {qid} 仅本次允许」或「回复 {qid} 拒绝」。" if permission
              else f"请发「回复 {qid} 序号或文字」。")
        fallback=text.rsplit("\n",1)[0]+"\n"+hint
    if len(heading+fallback)>1600: return {"expired":True}
    con.execute("UPDATE questions SET closed=1 WHERE job=?",(job["id"],))
    con.execute("INSERT INTO questions VALUES(?,?,?,?,?,?,NULL,0)",
                (qid,job["id"],text,encode(choices),permission,expires))
    if choices:
        route["menu"]=dict(qid=qid,choices=choices,title=heading+title,permission=permission)
        if mixed: route["menu"]["panel_link"]=True
    notice(con,"ask-"+job["id"]+"-"+qid,route,heading+fallback)
    return {"answer":None}

def command_reply(con, command, route):
    cmd=command.strip()
    lc=cmd.casefold()
    if lc in ("","?","？","帮助","help"):
        return HELP
    if lc in ("例子","举个例子","示例"):
        return ("例如「Codex 写一份活动策划书」。"
                "生成后可选择「精简成短版」或「导出PDF」，也可以发「Codex 继续 补充预算表」。")
    if lc in ("状态","进度","队列","status","list"):
        return status(con)
    if lc in ("关闭建议","开启建议","打开建议","关闭预测","开启预测"):
        off=lc.startswith("关闭")
        con.execute("INSERT OR REPLACE INTO preferences VALUES('suggestions',?)",('off' if off else 'on',))
        if off:
            con.execute("DELETE FROM next_steps WHERE child IS NULL")
            return "已关掉建议。需要你确认的问题仍会照常显示。"
        return "已开启建议，有合适的下一步时会显示按钮。"
    if lc in ("待答","问题","选择","pending"):
        import desktop_relay
        rows=con.execute("""SELECT q.*,j.id,j.prompt FROM questions q JOIN jobs j ON j.id=q.job
            WHERE q.closed=0 AND q.answer IS NULL AND q.expires>? AND j.state='running'
            ORDER BY q.rowid DESC LIMIT 8""",(time.time(),)).fetchall()
        desktop=desktop_relay.pending(con,route.get("owner"))
        if not rows: return desktop or "目前没有待回答的问题。"
        entries=[]
        for row in rows:
            heading=question_header(row,row["permission"],json.loads(row["options"]))
            if len(rows)==1 and not desktop: return heading+"\n"+row["body"]
            summary=row["body"].split("\n",1)[0][:80]
            entries.append(f'{heading}\n{row["qid"]} {summary}')
        if desktop: entries.append(desktop[:max(120,1450-sum(map(len,entries)))])
        entries.append("请点原消息的按钮，或发「回复 题号 答案」。发 Codex 面板 可看原题。")
        return "\n\n".join(entries)
    if re.match(r"^回复(\s|$)",cmd):
        return answer(con,cmd,route)
    match=re.fullmatch(r"(结果|查看|result|取消|cancel)\s+([0-9a-fA-F]{6})(?:\s+([0-9]{1,5}))?",cmd,re.I)
    if match:
        action,jid,num=match.groups()
        jid=jid.upper()
        row=con.execute("SELECT * FROM jobs WHERE id=?",(jid,)).fetchone()
        if not row:
            return "找不到该编号。请发 Codex 状态"
        if action.lower() in ("取消","cancel"):
            if num: return HELP
            if row["state"] != "waiting":
                return _header(row, LABEL[row["state"]]) + "\n只能取消排队中的任务。"
            con.execute("UPDATE jobs SET state='cancelled', ended=? WHERE id=?",(time.time(),jid))
            return _header(row, LABEL["cancelled"])
        return page(row,int(num or 1))
    if re.match(r"^(取消|结果|查看|cancel|result|status|状态)(\s|$)",cmd,re.I):
        return HELP
    if len(cmd)>8000 or "\0" in cmd:
        return "任务未入队。请发送 8000 字以内的纯文字。"
    follow=re.fullmatch(r"继续(?:\s+|[:：]\s*)(.+)",cmd,re.S)
    if follow:
        task=follow[1].strip()
        if not task or len(task)>7400: return "请写明你想接着做什么，限 7400 字。"
        parent=con.execute("SELECT id,route FROM jobs WHERE state='done' ORDER BY ended DESC LIMIT 1").fetchone()
        if not parent or json.loads(parent["route"]).get("owner")!=route.get("owner"):
            return "还没有可接着处理的结果。请发 Codex 加上任务内容。"
        jid=continue_job(con,parent["id"],route,task,task)
    elif cmd=="继续":
        return "请加上你想继续做的事，例如「Codex 继续 把报告缩成一页」。"
    else:
        jid=enqueue(con,cmd,route)
    if not jid: return "队列已满，未添加任务。请发 Codex 状态"
    header=mobile_label(jid, task if follow else cmd) + LABEL["waiting"]
    return header if online(con) else header + "\n电脑离线，上线后自动开始。"

def on_message(key,command,route):
    from qq_adapter import pinned_owner
    if not key.startswith("qq:") or len(key)<=3 or route.get("channel")!="qq" or route.get("owner")!=pinned_owner():
        raise ValueError("invalid QQ route")
    digest=hashlib.sha256(key.encode("utf8")).hexdigest()
    with database() as con:
        new=con.execute("INSERT OR IGNORE INTO seen VALUES(?,?)",(digest,time.time())).rowcount
        if new:
            import task_panel
            if not task_panel.handle(con, key, command, route):
                text=command_reply(con,command,route)
                if text: notice(con,"ack-"+digest[:28],route,text)
    try_flush()
    return True

def exchange(msg):
    worker=msg.get("worker","")
    if not re.fullmatch(r"[0-9a-f]{32}",worker):
        raise ValueError("bad worker")
    now=time.time()
    with database() as con:
        client=con.execute("SELECT worker FROM client WHERE id=1").fetchone()
        if client and client[0]!=worker:
            raise PermissionError("different worker")
        con.execute("INSERT OR REPLACE INTO client VALUES(1,?,?)",(worker,now))
        if msg.get("complete"):
            x=msg["complete"]
            jid=x["id"]
            row=con.execute("SELECT * FROM jobs WHERE id=?",(jid,)).fetchone()
            if not row or row["state"] not in ("running","done","failed"):
                raise ValueError("invalid completion")
            if row["state"]=="running":
                con.execute("UPDATE questions SET closed=1 WHERE job=?",(jid,))
                body=x["text"].strip() or "执行器没有返回文字。"
                if len(body)>LIMIT:
                    body=body[:LIMIT]+"\n完整内容保存在本机任务目录。"
                state="done" if x["ok"] is True else "failed"
                con.execute("UPDATE jobs SET result=?,state=?,ended=? WHERE id=?",(body,state,now,jid))
                updated=con.execute("SELECT * FROM jobs WHERE id=?",(jid,)).fetchone()
                route=json.loads(row["route"])
                outgoing=route
                text=page(updated)
                if state=="done" and x.get("files") and route.get("proactive") is not True:
                    text+="\n未启用主动私聊，附件可能受本条消息回复额度限制。"
                try:
                    menu=next_menu(con,updated,x,text)
                    if menu: outgoing=dict(route,menu=menu)
                except (ValueError,TypeError,KeyError,AttributeError,sqlite3.IntegrityError):
                    pass
                notice(con,"result-"+jid,outgoing,text,jid)
                # Results without a valid successful completion never authorize attachments.
                if state=="done" and isinstance(x.get("files"),list):
                    import artifacts
                    seen=set()
                    for i,item in enumerate(x["files"]):
                        try:
                            artifacts._validate(item)
                        except (TypeError,ValueError):
                            continue
                        digest=item["sha256"]
                        if digest in seen:
                            continue
                        seen.add(digest)
                        notice(con,"file-"+jid+"-"+str(i),dict(route,artifact=item),"文件",jid,
                               state="waiting_file")
            return {"accepted":jid}
        # A disconnected worker reclaims only its own running job. The client keeps
        # a durable execution marker, so a lost response never replays a task.
        row=con.execute("SELECT * FROM jobs WHERE state='running' LIMIT 1").fetchone()
        if msg.get("busy"):
            if not row or row["id"]!=msg["busy"]: raise ValueError("job mismatch")
            if msg.get("ask"): return ask(con,row,msg["ask"],now)
            if msg.get("stalled") is True:
                notice(con,"result-stall-"+row["id"],json.loads(row["route"]),
                       _header(row, "暂无新进展") + "\n任务仍在运行。发「Codex 状态」可查看进度。")
            con.execute("UPDATE questions SET closed=1 WHERE job=? AND closed=0",(row["id"],))
            return {"busy":row["id"]}
        if not row:
            row=con.execute("SELECT * FROM jobs WHERE state='waiting' ORDER BY created,rowid LIMIT 1").fetchone()
            if row:
                con.execute("UPDATE jobs SET state='running',started=? WHERE id=?",(now,row["id"]))
        return {"job":job_payload(con,row) if row else None}

def _requests(reader):
    # Large completions arrive as a header and one receipt per bounded frame.
    # Nothing becomes visible until the complete transaction can be committed.
    def frame():
        line=reader.readline(1500001)
        if len(line)>1500000: raise ValueError("oversized request")
        return line
    while line:=frame():
        msg=json.loads(line)
        if "complete_head" in msg:
            import artifacts
            if set(msg)!={"worker","complete_head","file_frames"}:
                raise ValueError("invalid header")
            count=msg.pop("file_frames")
            complete=msg.pop("complete_head")
            if type(count) is not int or count<=0 or not isinstance(complete,dict) or "files" in complete:
                raise ValueError("invalid file frames")
            items=[]
            for _ in range(count):
                raw=frame()
                if not raw: raise EOFError("incomplete file receipts")
                item=json.loads(raw)
                artifacts._validate(item)
                items.append(item)
            msg["complete"]=dict(complete,files=items)
        yield msg

def serve():
    for msg in _requests(sys.stdin.buffer):
        result=exchange(msg)
        sys.stdout.buffer.write(encode(result).encode("utf8")+b"\n")
        sys.stdout.buffer.flush()
        try_flush()

def maintenance():
    import desktop_relay
    try_flush()
    with database() as con:
        desktop_relay.cleanup(con)
        cutoff=time.time()-30*86400
        con.execute("DELETE FROM notices WHERE created<? AND state NOT IN ('new','queued','waiting_file')",(cutoff,))
        con.execute("DELETE FROM jobs WHERE ended<?",(cutoff,))
        con.execute("DELETE FROM questions WHERE expires<?",(cutoff,))
        con.execute("DELETE FROM previews WHERE expires<?",(time.time(),))
        con.execute("DELETE FROM next_steps WHERE expires<?",(time.time(),))
        con.execute("DELETE FROM continuations WHERE child NOT IN (SELECT id FROM jobs)")
        # Retain only one-way event identifiers to prevent historical replay.

def report():
    with database() as con:
        return {"online":online(con),
         "jobs":dict(con.execute("SELECT state,count(*) FROM jobs GROUP BY state")),
         "notices":dict(con.execute("SELECT state,count(*) FROM notices GROUP BY state"))}

if __name__=="__main__":
    os.umask(0o077)
    if sys.argv[1:]==["serve"]: serve()
    elif sys.argv[1:]==["maintenance"]: maintenance()
    elif sys.argv[1:]==["status"]: print(encode(report()))
    else: raise SystemExit("Expected serve, status or maintenance")
