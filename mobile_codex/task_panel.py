"""A read-only, paginated QQ inbox. Never resolve an action by its position."""
from __future__ import annotations

import hashlib
import json
import re
import time

import desktop_relay
import quick_reply
import server
from task_labels import mobile_label

_ID = re.compile(r"C[0-9A-F]{6}")
_LABEL = re.compile(r"^【桌面 [0-9A-F]{5} · [^【】\n]{1,24}】")
_PAGE = 3


def _prepare(con):
    con.execute("""CREATE TABLE IF NOT EXISTS task_overview(
        owner TEXT PRIMARY KEY, items TEXT NOT NULL, expires REAL NOT NULL)""")
    con.execute("DELETE FROM task_overview WHERE expires<=?",(time.time(),))


def snapshot(con, owner, items):
    if not owner or not isinstance(items,list) or len(items)>24:
        raise desktop_relay.Rejected("invalid_overview")
    for item in items:
        if (not isinstance(item,list) or len(item)!=2 or type(item[1]) is not bool
                or not isinstance(item[0],str) or not _LABEL.fullmatch(item[0])
                or not re.fullmatch(r"【桌面 [A-F0-9]{5} · [\u3400-\u9fffA-Za-z0-9（）() +.…-]{1,24}】",item[0])
                or desktop_relay.SECRET.search(item[0])):
            raise desktop_relay.Rejected("invalid_overview")
    _prepare(con)
    con.execute("DELETE FROM task_overview WHERE owner=?",(owner,))
    if items:
        con.execute("INSERT INTO task_overview VALUES(?,?,?)",(owner,json.dumps(items),time.time()+120))
    return {"ok":True}


def _running(con, owner, exclude):
    _prepare(con)
    row=con.execute("SELECT items FROM task_overview WHERE owner=?",(owner,)).fetchone()
    if row:
        for label,stalled in json.loads(row[0]):
            if label not in exclude:
                yield label, "🟠 暂无进展" if stalled else "🟢 运行中"
    for job in con.execute("SELECT * FROM jobs WHERE state IN ('waiting','running') ORDER BY created"):
        label=mobile_label(job["id"],job["prompt"])
        if json.loads(job["route"]).get("owner")==owner and label not in exclude:
            yield label, "🟢 运行中" if job["state"]=="running" else "⚪ 排队中"


def _pending(con, owner):
    desktop_relay.ensure(con)
    data = con.execute("""
       SELECT d.qid, d.expires, n.body, n.route, n.created, 'desktop' AS kind,
              NULL AS id, NULL AS prompt, 0 AS permission, d.options
       FROM desktop_events d JOIN notices n ON n.token='result-desktop-'||d.event
       WHERE d.owner=? AND d.closed=0 AND d.answer IS NULL AND d.qid IS NOT NULL
       AND d.expires>? AND n.state IN ('queued','sent')
       UNION ALL
       SELECT q.qid, q.expires, n.body, n.route, n.created, 'mobile' AS kind,
              j.id,j.prompt,q.permission,q.options
       FROM questions q JOIN jobs j ON j.id=q.job JOIN notices n ON n.token='ask-'||q.job||'-'||q.qid
       WHERE j.state='running' AND q.closed=0 AND q.answer IS NULL AND q.expires>?
       AND n.state IN ('queued','sent')
       ORDER BY 2,5,1""", (owner,time.time(),time.time())).fetchall()
    for row in data:
        delivery = json.loads(row["route"])
        if (delivery.get("owner")!=owner or delivery.get("channel")!="qq"
                or not _ID.fullmatch(row["qid"])):
            continue
        menu = delivery.get("menu") or {}
        if menu and menu.get("qid")!=row["qid"]:
            continue
        body = row["body"]
        title = menu.get("title") or body.removeprefix("桌面问题 "+row["qid"]+"\n")
        if row["kind"]=="mobile" and not title.startswith("【手机 "+row["id"]+" · "):
            header=server.question_header(row,row["permission"],json.loads(row["options"]))+"\n"
            title=header+title
            body=header+body
            if menu:
                menu=dict(menu,title=title)
        lines = [s.strip() for s in title.splitlines() if s.strip()]
        if not lines:
            continue
        label = re.match(r"^【(?:桌面 [0-9A-F]{5}|手机 [0-9A-F]{6}) · [^【】\n]{1,24}】", lines[0])
        heading = label[0] if label else ("桌面任务" if row["kind"]=="desktop" else "手机任务")
        brief = (lines[1] if label and len(lines)>1 else lines[0])
        yield dict(qid=row["qid"],body=body,menu=menu,heading=heading,
                   brief=brief[:54]+("…" if len(brief)>54 else ""),
                   expires=row["expires"],permission=bool(menu.get("permission")))


def _activity(con, owner, exclude):
    recent=[]
    for row in con.execute("""SELECT j.* FROM jobs j ORDER BY j.created DESC LIMIT 20"""):
        if json.loads(row["route"]).get("owner")!=owner:
            continue
        label = mobile_label(row["id"],row["prompt"])
        recent.append((row["ended"] or row["started"] or row["created"],label,server.LABEL[row["state"]]))
    for row in con.execute("""SELECT d.kind,n.body,d.created FROM desktop_events d
            JOIN notices n ON n.token='result-desktop-'||d.event WHERE d.owner=?
            AND d.kind IN ('done','stalled','blocked') AND n.state='sent'
            ORDER BY d.created DESC LIMIT 80""",(owner,)):
        match = _LABEL.match(row["body"])
        if match:
            state={"done":"已完成","blocked":"需查看","stalled":"暂无进展"}[row["kind"]]
            recent.append((row["created"],match[0],state))
    seen=set(exclude)
    for stamp,label,state in sorted(recent,reverse=True):
        if stamp < time.time()-86400 or label in seen:
            continue
        seen.add(label)
        yield f"{label}{state}"


def _publish(con, key, route, text, menu=None):
    out=dict(route)
    out.pop("menu",None)
    if menu:
        out["menu"]=menu
    token=hashlib.sha256(key.encode()).hexdigest()[:28]
    server.notice(con,"ack-"+token,out,text)


def _open(con,key,route,item):
    # Always reuse the *original* validated options and qid. Opening is never an answer.
    menu = dict(item["menu"],panel_link=True) if item["menu"] else None
    qid = item["qid"]
    text = item["body"]
    if item["permission"]:
        hint=f"回复 {qid} 仅本次允许 或 回复 {qid} 拒绝"
    else:
        hint=f"回复 {qid} 你的答案"
    if not text.endswith(hint):
        text=text.rsplit("\n",1)[0] + "\n" + hint if "\n" in text else text+"\n"+hint
    _publish(con,key,route,text,menu)


def issue(con, key, route, page, *, show=None, single=False):
    owner=route["owner"]
    items=list(_pending(con,owner))
    if show or (single and len(items)==1):
        item=next((i for i in items if not show or i["qid"]==show),None)
        if item:
            _open(con,key,route,item)
            return
    pages=max(1,(len(items)+_PAGE-1)//_PAGE)
    page=max(0,min(99,page,pages-1))
    current=items[page*_PAGE:(page+1)*_PAGE]
    caption=f"任务面板　待答 {len(items)}"
    if pages>1:
        caption+=f"　{page+1}/{pages}"
    lines=[caption]
    if show:
        lines.append("原题已处理或失效，请查看当前列表。")
    if not items:
        lines.append("目前没有待回答的问题。")
    for idx,item in enumerate(current,1):
        mins=max(1,int((item['expires']-time.time()+59)//60))
        icon="🔐 审批" if item["permission"] else ("🟡 选择" if item["menu"] else "💬 回复")
        lines.append(f"\n{quick_reply.ordinal(idx)}、{item['heading']}\n{icon} · 剩 {mins} 分钟\n{item['brief']}")
    exclude={item["heading"] for item in items}
    running=list(_running(con,owner,exclude))
    if running:
        lines.append(f"\n进行中及排队　{len(running)}")
        for label,status in running[:8]:
            lines.append(f"{status}  {label}")
        if len(running)>8:
            lines.append(f"另有 {len(running)-8} 项")
        exclude.update(label for label,_ in running)
    recent=list(_activity(con,owner,exclude))[:(2 if items else 5)]
    if recent:
        lines.extend(["\n最近动态",*recent])
    if current:
        lines.append("\n点「查看」打开原题，不会替你作答。")
    body="\n".join(lines)
    qids=[item["qid"] for item in current]
    menu=dict(qid="panel",title=body,choices=qids,panel=True,page=page,
              more=page+1<pages and page<99)
    fallback=body
    if qids:
        fallback+="\n"+"\n".join(f"查看{quick_reply.ordinal(i)}  发 Codex 看题 {qid}" for i,qid in enumerate(qids,1))
    if menu["more"]:
        fallback+=f"\n下页  发 Codex 面板 {page+1}"
    _publish(con,key,route,fallback,menu)


def handle(con, key, command, route):
    cmd=command.strip()
    if cmd=="待答":
        issue(con,key,route,0,single=True)
    elif match:=re.fullmatch(r"(?:面板|任务面板|看板)(?:\s+([0-9]{1,2}))?",cmd):
        issue(con,key,route,int(match[1] or 0))
    elif match:=re.fullmatch(r"看题\s+(C[0-9a-fA-F]{6})",cmd,re.I):
        issue(con,key,route,0,show=match[1].upper())
    elif re.match(r"^(?:面板|看板|任务面板|看题|待答)(?:\s|$)",cmd):
        _publish(con,key,route,"请发「Codex 面板」查看当前任务。")
    else:
        return False
    return True
