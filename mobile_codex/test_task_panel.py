"""Cross-thread read-only navigation and task grouping, using synthetic data only."""
import json
import time

import pytest
import desktop_relay as relay
import qq_adapter
import server
import task_labels
import qq_menu


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    sent=[]
    monkeypatch.setattr(server,"ROOT",tmp_path/"queue")
    monkeypatch.setattr(qq_adapter,"pinned_owner",lambda:"mock-user")
    monkeypatch.setattr(qq_adapter,"deliver",lambda k,r,b:sent.append((r,b)) or "sent")
    def chat(cmd):
        key="qq:msg"+str(len(sent))
        server.on_message(key,cmd,dict(channel="qq",owner="mock-user",msg_id=key[3:],ts=time.time()))
        return sent[-1]
    return chat


def ask(n):
    return relay.exchange(dict(type="ask",thread=f"thread{n}",event=f"event{n}",
         text=f"【桌面 {n:05X} · 整理文档】等你选择\n要导出第 {n} 份吗？",
         options=["导出","稍后"],expires=time.time()+360+n*60))["qid"]


def test_stale_view_never_opens_another_task(inbox):
    a,b,c,d=[ask(i) for i in range(1,5)]
    route,fallback=inbox("面板")
    menu=route["menu"]
    assert menu["choices"]==[a,b,c] and menu["more"] and "最近动态" not in menu["title"]
    assert "看题 "+b in fallback and "第 2 份" in menu["title"]
    keyboard=qq_menu.panel_keyboard(menu["choices"],menu["page"],menu["more"])
    command=keyboard["content"]["rows"][0]["buttons"][1]["action"]["data"]
    assert command=="Codex 看题 "+b
    assert inbox("面板 1")[0]["menu"]["choices"]==[d]
    inbox("回复 "+a+" 1")
    reopened=inbox(command.removeprefix("Codex "))[0]["menu"]
    assert reopened["qid"]==b and reopened["panel_link"] and "第 2 份" in reopened["title"]
    assert relay.exchange(dict(type="poll",thread="thread2",event="event2"))["answer"] is None
    inbox("回复 "+b+" 2")
    stale=inbox("看题 "+b)[0]["menu"]
    assert stale["choices"]==[c,d] and "失效" in stale["title"]
    assert not server.report()["jobs"]
    inbox("看题 C000001 删除")
    inbox("面板 1234")
    assert not server.report()["jobs"]


def test_mobile_and_desktop_explicit_approval_only(inbox):
    inbox("整理会议纪要")
    who=dict(worker="b"*32)
    job=server.exchange(who)["job"]["id"]
    q=dict(qid="CAF0101",question="只允许本次修改文档？",options=["仅本次允许","拒绝"],
           permission=True,expires=time.time()+90)
    assert server.exchange(dict(who,busy=job,ask=q))=={"answer":None}
    server.flush()
    other=ask(2)
    menu=inbox("面板")[0]["menu"]
    assert set(menu["choices"])=={q["qid"],other}
    assert "审批" in menu["title"] and job in menu["title"]
    shown=inbox("看题 CAF0101")[0]["menu"]
    assert shown["permission"] and shown["choices"]==q["options"]
    inbox("回复 CAF0101 1")
    assert server.exchange(dict(who,busy=job,ask=q))=={"answer":None}
    assert relay.exchange(dict(type="poll",thread="thread2",event="event2"))["answer"] is None


def test_private_labels_and_file_identity(tmp_path):
    index=tmp_path/"index"
    index.write_text(json.dumps(dict(id="mock",thread_name="整理会议纪要"))+"\n","utf8")
    assert task_labels.desktop_label("f0d00","mock","work",index)=="【桌面 F0D00 · 整理会议纪要】"
    for prompt in ["登录和密码", "https://example.invalid", "路径 /home/example", "某人@example.invalid",
                   "secret=fixture", "第一行\n下一行"]:
        assert task_labels.mobile_label("123ABC",prompt)=="【手机 123ABC · 手机任务】"
    assert task_labels.mobile_label("123ABC","【周报】准备下周的工作")=="【手机 123ABC · 周报】"
    name=task_labels.attachment_name("报"*56+".pdf","桌面 123AB")
    assert name.startswith("【桌面 123AB】") and len(name.encode())<=180 and name.endswith(".pdf")


def test_transient_task_overview(inbox):
    label="【桌面 1CDAF · 排版检查】"
    req=dict(type="overview",tasks=[[label,False]])
    assert relay.exchange(req)=={"ok":True}
    assert not relay.exchange(dict(req,tasks=[["bad/path",False]]))["ok"]
    assert not relay.exchange(dict(req,owner="else"))["ok"]
    assert label in inbox("面板")[0]["menu"]["title"]
    assert not server.report()["jobs"]
    with server.database() as c:
        c.execute("UPDATE task_overview SET expires=0")
    assert label not in inbox("面板")[0]["menu"]["title"]
