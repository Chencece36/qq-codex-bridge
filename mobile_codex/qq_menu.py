"""Native QQ C2C keyboard for the existing gateway. No additional listener."""
import os
import re
import secrets
import time
import urllib.parse
from pathlib import Path
from qq_adapter import pinned_owner
from quick_reply import numbered, ordinal

API="https://api.sgroup.qq.com"
DATA=re.compile(r"mc:(C[0-9A-F]{6}):([1-9]|1[0-5])")
NEXT=re.compile(r"next:(S[0-9A-F]{12}):([1-3])")
DEMO_DRAFTS={"举个例子":"Codex 示例","电脑状态":"Codex 状态","常用指令":"Codex 帮助"}

def _layout(buttons):
    return {"content":{"rows":[{"buttons":buttons[i:i+3]} for i in range(0,len(buttons),3)]}}

def _valid_labels(labels):
    return (all(isinstance(s,str) and s.strip() and s.splitlines()==[s] for s in labels)
            and len(set(labels))==len(labels))

def log(event):
    try:
        root=Path(os.environ.get("FRONT_HOME") or Path.home()/".local"/"share"/"qq-codex-bridge")/"mobile_codex"
        with (root/"buttons.log").open('a',encoding='utf8') as f:
            f.write(str(int(time.time()))+" "+event+"\n")
    except OSError: pass

def _panel_button(key, label, command):
    # These buttons submit a message. Only allow the two read-only commands.
    if not re.fullmatch(r"Codex (?:看题 C[0-9A-F]{6}|面板(?: (?:0|[1-9][0-9]?))?)", command):
        raise ValueError("invalid panel command")
    return {"id":key, "render_data":{"label":label, "visited_label":label, "style":1},
            "action":{"type":2, "permission":{"type":2}, "data":command, "enter":True, "reply":False}}

def panel_keyboard(choices, page, more):
    if (not isinstance(choices, list) or len(choices)>3
            or any(not isinstance(q, str) or not re.fullmatch(r"C[0-9A-F]{6}", q) for q in choices)
            or len(set(choices))!=len(choices) or type(page) is not int or not 0<=page<=99
            or type(more) is not bool):
        return None
    views=[_panel_button(f"view{i}", "查看"+ordinal(i), "Codex 看题 "+qid)
           for i,qid in enumerate(choices,1)]
    nav=[]
    if page:
        nav.append(_panel_button("prev", "上页", f"Codex 面板 {page-1}"))
    nav.append(_panel_button("refresh", "刷新", f"Codex 面板 {page}"))
    if more and page<99:
        nav.append(_panel_button("nextpage", "下页", f"Codex 面板 {page+1}"))
    layout=_layout(views)
    layout["content"]["rows"].append({"buttons":nav})
    return layout

def keyboard(qid,options,permission=False,panel_link=False):
    if not isinstance(qid,str) or not isinstance(options,(list,tuple)):
        return None
    optional=bool(re.fullmatch(r"S[0-9A-F]{12}",qid))
    link=panel_link is True and not optional
    if (not (optional or re.fullmatch(r"C[0-9A-F]{6}",qid)) or len(options)>(3 if optional else 10)
            or (not options and not link)):
        return None
    if not _valid_labels(options):
        return None
    if permission and (optional or list(options)!=["仅本次允许","拒绝"]):
        return None
    buttons=[]
    prefix="next" if optional else "mc"
    for n,title in enumerate(options,1):
        label=title if permission else "选项"+ordinal(n)
        buttons.append({"id":f"{prefix}{n}","group_id":qid,
          "render_data":{"label":label,"visited_label":label,"style":1},
          "action":{"type":1,"permission":{"type":2},"data":f"{prefix}:{qid}:{n}","click_limit":1}})
    layout=_layout(buttons)
    if link:
        layout["content"]["rows"].append({"buttons":[_panel_button("all", "全部待答", "Codex 面板")]})
    return layout

def draft_keyboard(labels):
    """Plain private chat. Open the editable composer without synthesizing a user event."""
    import suggestions
    if not 1<=len(labels)<=3 or not _valid_labels(labels): return None
    catalog=suggestions.catalog()
    buttons=[]
    for i,label in enumerate(labels,1):
        if label not in catalog and label not in DEMO_DRAFTS: return None
        draft=DEMO_DRAFTS.get(label,"请基于刚才的内容，帮我"+label+"。")
        caption="选项"+ordinal(i)
        buttons.append({"id":f"draft{i}","render_data":{"label":caption,"visited_label":caption,"style":1},
            "action":{"type":2,"permission":{"type":2},"data":draft,"enter":False,"reply":False}})
    return _layout(buttons)

def chat_suggestions(sender,reply):
    """Only a single ordinary private text bubble with the original routing key."""
    rb=reply.get("reply") or {}
    bubbles=reply.get("bubbles") or []
    key=reply.get("idempotency_key","")
    if (not isinstance(key,str) or not key or key.startswith("mobile-") or
        reply.get("channel")!="qq" or rb.get("target")!="user" or
        len(bubbles)!=1 or bubbles[0].get("type")!="text"): return None
    if reply.get("proactive"):
        if not key.startswith("qq-sync-") or not sender.proactive: return None
    elif rb.get("msg_id")!=key or sender.ledger.used(key)>=sender.max_replies-1:
        return None
    text=bubbles[0].get("text","")
    if (not isinstance(text,str) or not 12<=len(text)<=min(950,sender.chunk_chars)
        or text.rstrip().endswith(("?","？")) or re.search(r"已排队|正在|稍等|进行中|我会先|请稍候|待处理|需要你",text)):
        return None
    import suggestions
    predictions=suggestions.predict("刚才的内容",text,[])
    if not predictions or rb.get("user_openid") not in sender.allowed_openids or rb["user_openid"]!=pinned_owner():
        return None
    from server import database,enabled
    with database() as con:
        if not enabled(con) or con.execute("SELECT 1 FROM questions WHERE closed=0 AND answer IS NULL AND expires>?",(time.time(),)).fetchone():
            return None
    return dict(title=text,choices=[o["label"] for o in predictions],draft=True,
                qid="D"+secrets.token_hex(4),optional=True)

def select_route(sender,reply):
    """Decide the route before making any send. Never resend on a send error."""
    if not reply.get('mobile_owner_delivery') or reply.get("proactive"): return
    rb=reply["reply"]
    owner=pinned_owner()
    if (not sender.proactive or rb.get("target")!="user" or rb.get("user_openid")!=owner
        or owner not in sender.allowed_openids): return
    left=sender.max_replies-sender.ledger.used(rb["msg_id"])
    if left<1 or (left==1 and reply.get('mobile_keyboard') and not reply["mobile_keyboard"].get("optional")):
        reply["reply"]=dict(target="user",user_openid=owner)
        reply["proactive"]=True

def send(sender,reply):
    """Use the same sender, window and sequence ledger. No retry on ambiguous HTTP results."""
    select_route(sender,reply)
    menu=reply.get("mobile_keyboard")
    if not menu:
        try:
            menu=chat_suggestions(sender,reply)
        except Exception:
            return None
    if not menu: return None
    rb=reply["reply"]
    owner=pinned_owner()
    proactive=reply.get("proactive") is True
    if rb.get("target")!="user" or rb.get("user_openid")!=owner or owner not in sender.allowed_openids:
        raise ValueError("not owner")
    if proactive and not sender.proactive: raise ValueError("proactive disabled")
    if not proactive: sender.check_window(rb,reply.get("in_reply_to_enqueued_ts"))
    dest="/v2/users/"+owner+"/messages"
    qid,options=menu.get("qid"),menu.get("choices")
    if qid=="panel" or menu.get("panel"):
        if (qid!="panel" or menu.get("panel") is not True or menu.get("draft")
                or menu.get("permission") or menu.get("optional")):
            return None
        kb=panel_keyboard(options,menu.get("page"),menu.get("more"))
    elif menu.get("draft"):
        kb=draft_keyboard(options)
    else:
        kb=keyboard(qid,options,menu.get("permission",False),menu.get("panel_link",False))
    body=menu.get("title")
    if not kb or not isinstance(body,str) or not body.strip(): return None
    if menu.get("optional"):
        if reply.get("bubbles")!=[{"type":"text","text":body}]: return None
        hint="点选后可编辑" if menu.get("draft") else "点选后会新建任务"
        body=numbered(body+"\n\n"+hint, options)
    if len(body)>1450: return None
    # Keep commands literal, with no Markdown rendering of links or embedded syntax.
    plain_only=any(ch in body for ch in "<>*[]\x60#~\\")
    forms=["text"] if plain_only else ["markdown","text"]
    if menu.get("optional"): forms=forms[:1]
    for form in forms:
        ref={}
        if not proactive:
            mid=rb["msg_id"]
            if sender.ledger.used(mid)>=sender.max_replies-1: break
            ref={"msg_id":mid,"msg_seq":sender.ledger.reserve(mid)}
        value={"msg_type":2,"markdown":{"content":body.replace("\n","\r")}} if form=="markdown" else {"msg_type":0,"content":body}
        try:
            response=sender._post(dest,dict(value,keyboard=kb,**ref))
            if isinstance(response,dict) and response.get("code") not in (0,None):
                log(f"{qid} {form} rejected code={str(response['code'])[:10]}")
                continue
        except Exception as exc:
            status=getattr(exc,'status',None)
            code=re.search(r'"code"\s*:\s*(\d+)',str(exc))
            log(f"{qid} {form} http={status} code={code[1] if code else '-'}")
            if status not in (400,403,422): raise
            continue
        log(f"{qid} {form} accepted")
        return {"messages_sent":1,"uploads":0,"inline_keyboard":form}
    log(f"{qid} text fallback")
    return None

def handle(core,d):
    from server import click_result, next_result
    ingress=getattr(core,"large_ingress",None)
    user=d.get('user_openid')
    if (not ingress or d.get("group_openid") or d.get('guild_id') or d.get("group_member_openid") or d.get("channel_id")
         or d.get('chat_type') not in (None,2) or d.get('scene') not in (None,'c2c')
         or not user or not ingress.owner(user) or user!=pinned_owner()):
        log("interaction ignored: identity")
        return
    resolved=(d.get('data') or {}).get('resolved') or {}
    value=resolved.get("button_data")
    suggestion=NEXT.fullmatch(value) if isinstance(value,str) else None
    match=suggestion or (DATA.fullmatch(value) if isinstance(value,str) else None)
    uid=d.get("id")
    if not match or not isinstance(uid,str) or not 1<=len(uid)<=512:
        log("interaction ignored: format")
        return
    qid,n=match[1],int(match[2])
    if suggestion:
        if resolved.get("button_id")!="next"+str(n): return
        result=next_result(qid,n,uid,user)
    else:
        if resolved.get("button_id") not in (None,"mc"+str(n)): return
        result=click_result(qid,n,uid,user)
    log(f"{qid} click {result.name.lower()}")
    try:
        path=API+"/interactions/"+urllib.parse.quote(uid,safe="")
        core.http._call("PUT",path,body={"code":result.value},token=core.tokens.get())
        log(f"{qid} ack code={result.value}")
    except Exception as exc:
        log(f"{qid} ack failed {getattr(exc,'status',None)}")
