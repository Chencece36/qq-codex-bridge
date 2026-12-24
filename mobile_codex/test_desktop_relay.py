"""Synthetic events, a temporary SQLite DB, and no running QQ or SSH services."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import re
import contextlib
import sys
import time
from types import SimpleNamespace

import pytest

import desktop_relay as desk
import qq_adapter
import server


OWNER = "fake-private-recipient"
LOCAL_OUTBOX = qq_adapter.deliver


@pytest.fixture(autouse=True)
def notices(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "ROOT", tmp_path / "queue")
    monkeypatch.setenv("FRONT_HOME", str(tmp_path))
    monkeypatch.setattr(qq_adapter, "pinned_owner", lambda: OWNER)
    posted = []

    def fake_send(token, route, body):
        posted.append((token, route, body))
        return "sent"

    monkeypatch.setattr(qq_adapter, "deliver", fake_send)
    return posted


def route():
    return dict(channel="qq", owner=OWNER, ts=time.time(), msg_id="inbound")


def event(kind="ask", key="k", thread="a", **kwargs):
    msg = dict(type=kind, event=key, thread=thread)
    if kind not in ("close", "poll"):
        msg["text"] = "测试项目，导出哪种格式？"
    if kind == "ask":
        msg["options"] = ["PDF", "Word"]
    msg.update(kwargs)
    return msg


def send(*args, **kwargs):
    return desk.exchange(event(*args, **kwargs))


@pytest.mark.parametrize("kind", ["done", "stalled", "blocked"])
def test_exact_owner_proactive_without_job(kind, notices):
    result = send(kind)
    assert result["ok"] and result["delivery"] == "sent" and result["qid"] is None
    assert send(kind) == result
    assert notices == [("result-desktop-k",
                        dict(channel="qq", owner=OWNER, proactive=True, desktop=True),
                        event(kind)["text"])]
    assert not server.report()["jobs"]
    assert OWNER not in server.encode(result)
    assert not send(kind, thread="different")["ok"]
    assert not send(kind, text="changed")["ok"]
    assert not send("ask")["ok"]
    assert len(notices) == 1


def test_concurrent_event_and_answer(notices):
    with ThreadPoolExecutor(max_workers=5) as pool:
        responses = list(pool.map(lambda _: send(), range(10)))
    assert len(notices) == 1 and all(r["ok"] for r in responses)
    qid = responses[0]["qid"]
    assert re.fullmatch("C[0-9A-F]{6}", qid)
    assert all(r["qid"] == qid for r in responses)
    _, callback, body = notices[0]
    assert callback["menu"]["permission"] is False and callback["menu"]["choices"] == ["PDF","Word"]
    assert qid in body and qid not in callback["menu"]["title"]
    assert callback["menu"]["title"] == event()["text"] + "\n一、PDF\n二、Word"

    def click(n, user=OWNER):
        with server.database() as con:
            return desk.click_result(con, qid, n, user, time.time())

    assert click(1, "stranger") is server.ClickResult.INVALID
    assert click(0) is server.ClickResult.INVALID
    assert click(3) is server.ClickResult.INVALID
    with ThreadPoolExecutor(max_workers=4) as pool:
        decisions = list(pool.map(click, [1,2,1,2]))
    assert decisions.count(server.ClickResult.RECORDED) == 1
    assert decisions.count(server.ClickResult.REPEAT) == 3
    reply = send("poll")
    assert reply["answer"] in ("PDF","Word") and reply["source"] == "button"
    assert send() == reply
    assert not send("poll", thread="other")["ok"]
    assert send("close")["closed"] and send("poll")["answer"] is None
    assert click(2) is server.ClickResult.REPEAT
    assert not server.report()["jobs"] and len(notices) == 1


def test_threads_and_mobile_do_not_cross(notices):
    first = send()["qid"]
    with server.database() as con:
        assert desk.short_reply(con, "1", route(), True) is False
        assert desk.short_reply(con, "普通寒暄", route(), False) is False
        assert desk.short_reply(con, "1", dict(route(), ts=1), False) is False
        assert desk.answer(con, first, "2", dict(route(), owner="other"))
    second = send("ask", "k2", "b")["qid"]
    with server.database() as con:
        pending = desk.pending(con, OWNER)
        assert first in pending and second in pending and not desk.pending(con, "other")
        assert not desk.short_reply(con, "2", route(), False)
        assert desk.answer(con, first, "3", route())
        assert desk.answer(con, second, "2", route()) == f"【桌面】 {second} 已选择第 2 项。"
        assert desk.answer(con, second, "1", route())
        assert desk.answer(con, "C1234567", "1", route()) is None
        assert desk.click_result(con, "C1234567", 1, OWNER, time.time()) is None
    assert send("poll")["answer"] is None
    r = send("poll", "k2", "b")
    assert r["answer"] == "Word" and r["source"] == "text"
    with server.database() as con:
        assert desk.short_reply(con, "选第一个", route(), False) is True
        assert desk.short_reply(con, "2", route(), False) is None
    assert send("poll")["answer"] == "PDF"
    assert len(notices) == 2 and not server.report()["jobs"]


def test_explicit_free_text_only(notices):
    qid = send(options=[])["qid"]
    assert qid not in notices[0][2] and "答 你的想法" in notices[0][2]
    with server.database() as con:
        assert qid in desk.pending(con, OWNER)
        assert not desk.short_reply(con, "普通消息", route(), False)
        assert not desk.short_reply(con, "答 仅本次允许", route(), False)
        assert desk.answer(con, qid, "password=blocked", route())
        assert desk.short_reply(con, "答 用中文", route(), False)
    assert send("poll")["answer"] == "用中文"


def test_second_free_text_shows_number(notices):
    first = send(options=[])["qid"]
    second = send("ask", "k2", "b", options=[])["qid"]
    assert second in notices[1][2]
    with server.database() as con:
        listing = desk.pending(con, OWNER)
        assert first in listing and second in listing
        assert not desk.short_reply(con, "答 使用中文", route(), False)


def test_task_label_on_explicit_answers_and_pending_list(notices):
    first = "【桌面 11ABC · 归档】"
    second = "【桌面 22ABC · 排版】"
    one = send(text=first + " 等你选择\n文件格式？")["qid"]
    assert "panel_link" not in notices[-1][1]["menu"]
    two = send("ask", "next", "other", text=second + "等你选择\n文件格式？")["qid"]
    assert notices[-1][1]["menu"]["panel_link"] is True
    with server.database() as con:
        pending = desk.pending(con, OWNER)
        assert f"{first} {one} 文件格式？" in pending
        assert f"{second} {two} 文件格式？" in pending
        assert desk.answer(con, two, "2", route()) == f"{second} {two} 已选择第 2 项。"
        assert desk.pending(con, OWNER).startswith(f"{first} {one}\n文件格式？")
        assert first not in desk.answer(con, one, "1", dict(route(), owner="someone-else"))
        assert desk.answer(con, one, "9", route()).startswith(f"{first} {one} ")
    assert send("poll")["answer"] is None
    assert send("poll", "next", "other")["answer"] == "Word"
    three = send("ask", "free", "other", text=second + " 等你回复\n用什么语言？", options=[])["qid"]
    assert "menu" not in notices[-1][1]
    with server.database() as con:
        assert desk.answer(con, three, "使用中文", route()) == f"{second} {three} 已收到你的回答。"
    assert send("poll", "free", "other")["answer"] == "使用中文"


@pytest.mark.parametrize("mobile", [False, True])
def test_ambiguous_short_answer_opens_panel_without_choosing(mobile, monkeypatch, notices):
    issued = []
    panel = SimpleNamespace(issue=lambda *args: issued.append(args))
    monkeypatch.setitem(sys.modules, "task_panel", panel)
    if mobile:
        with server.database() as con:
            con.execute("INSERT INTO questions VALUES(?,?,?,?,?,?,NULL,0)",
                        ("C012345","job","mobile","[]",0,time.time()+90))
    else:
        send("ask", "other", "other-thread")
    send()
    assert notices[-1][1]["menu"]["panel_link"] is True
    current = route()
    with server.database() as con:
        for text in ["普通聊天", "1 份文件", "答应", "PDF", "我们选第一个", "2\n更多文字"]:
            assert not desk.short_reply(con, text, current, mobile, "qq:chat")
        assert not desk.short_reply(con, "1", dict(current, ts=1), mobile, "qq:old")
        assert not desk.short_reply(con, "1", dict(current, owner="other"), mobile, "qq:other")
        assert not desk.short_reply(con, "1", current, mobile)
        assert not issued
        for n, text in enumerate(["1", "２", "二", "答 选这个", "答：中文"]):
            key = f"qq:test-{n}"
            assert desk.short_reply(con, text, current, mobile, key) is True
            assert issued[-1] == (con, key, current, 0)
        assert len(issued) == 5
        assert not con.execute("SELECT 1 FROM desktop_events WHERE answer IS NOT NULL").fetchone()
        assert not con.execute("SELECT 1 FROM questions WHERE answer IS NOT NULL").fetchone()


def test_short_answer_one_choice_is_silent_and_pending_list_is_bounded(notices):
    send()
    with server.database() as con:
        assert desk.short_reply(con, "1", route(), False, "qq:ok") is True
    assert send("poll")["answer"] == "PDF" and len(notices) == 1
    qids = [send("ask", f"q{i}", text=f"【桌面 A000{i} · 项目】 等你选择\n" + "字" * 250)["qid"]
            for i in range(9)]
    with server.database() as con:
        text = desk.pending(con, OWNER)
        assert len(text) <= 1100 and "最近 8 题" in text
        assert sum(qid in text for qid in qids) == 8


def test_replayed_panel_request_cannot_answer_remaining_question(monkeypatch, notices):
    issued = []
    panel = SimpleNamespace(issue=lambda *args: issued.append(args[1]))
    monkeypatch.setitem(sys.modules, "task_panel", panel)
    first = send()["qid"]
    send("ask", "other", "thread-2")
    message = route()
    assert server.short_reply("qq:duplicate", "1", message)
    assert server.click_result(first, 2, "click", OWNER) is server.ClickResult.RECORDED
    assert server.short_reply("qq:duplicate", "1", message)
    assert issued == ["qq:duplicate"]
    assert send("poll")["answer"] == "Word"
    assert send("poll", "other", "thread-2")["answer"] is None
    assert server.short_reply("qq:fresh", "1", route())
    assert send("poll", "other", "thread-2")["answer"] == "PDF"


def test_mixed_permission_and_desktop_panel_is_read_only(notices):
    now = time.time()
    with server.database() as con:
        job = server.enqueue(con, "整理表格", route())
        con.execute("UPDATE jobs SET state='running' WHERE id=?", (job,))
        current = con.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        question = dict(qid="C135790", question="需要审批", options=["仅本次允许", "拒绝"],
                        permission=True, expires=now + 500)
        assert server.ask(con, current, question, now) == {"answer": None}
    server.try_flush()
    desktop = send(text="【桌面 A12B3 · 会议记录】 等你选择\n导出哪种格式？")["qid"]
    assert server.short_reply("qq:mixed", "1", route())
    _, panel, text = notices[-1]
    assert panel["menu"]["panel"] is True
    assert set(panel["menu"]["choices"]) == {desktop, question["qid"]}
    assert f"【手机 {job}" in text and "【桌面 A12B3 · 会议记录】" in text
    assert send("poll")["answer"] is None
    with server.database() as con:
        assert con.execute("SELECT answer FROM questions").fetchone()[0] is None
        assert desktop in desk.answer(con, desktop, "2", route())
        assert con.execute("SELECT answer FROM questions").fetchone()[0] is None
    assert send("poll")["answer"] == "Word"


@pytest.mark.parametrize("fields", [
    {"type":"approve"}, {"type":"run"}, {"route":{"channel":"qq"}}, {"owner":"unknown"},
    {"permission":True}, {"options":["仅本次允许", "拒绝"]}, {"text":"请输入验证码"},
    {"text":"api_key=not-for-qq"}, {"options":["x","X"]}, {"options":["a\nb"]},
    {"expires":1}, {"expires":float("nan")}, {"event":"../file"}, {"text":"a"*1351},
])
def test_invalid_fields_not_queued(fields, notices):
    request = event()
    request.update(fields)
    assert not desk.exchange(request)["ok"]
    assert not notices


def test_non_reusable_qid_and_retention(monkeypatch, notices):
    with server.database() as con:
        con.execute("INSERT INTO previews VALUES(?,?,?,NULL)", ("C123456", OWNER, time.time()+90))
        con.execute("INSERT INTO questions VALUES(?,?,?,?,?,?,NULL,0)",
                    ("C234567","job","text","[]",0,time.time()+90))
    ids = iter(["123456", "234567", "345678"])
    monkeypatch.setattr(desk.secrets, "token_hex", lambda n: next(ids))
    assert send()["qid"] == "C345678"
    with server.database() as con:
        con.execute("UPDATE desktop_events SET expires=1")
        assert desk.click_result(con, "C345678", 1, OWNER, time.time()) is server.ClickResult.INVALID
        assert desk.short_reply(con, "1", route(), False) is None
        con.execute("UPDATE desktop_events SET created=1")
        con.execute("UPDATE notices SET created=1")
        desk.cleanup(con)
        assert desk.reserved(con, "C345678")
        assert not con.execute("SELECT 1 FROM notices").fetchone()
    assert send()["error"] == "retired_event"
    assert len(notices) == 1


def test_line_protocol(notices):
    data = b"bad\n" + b"x"*40000 + b"\n" + server.encode(event()).encode() + b"\n"
    out = io.BytesIO()
    desk.serve(io.BytesIO(data), out)
    bad, huge, good = map(json.loads, out.getvalue().splitlines())
    assert bad["error"] == "invalid_json" and huge["error"] == "too_large"
    assert good["delivery"] == "sent"
    assert OWNER.encode() not in out.getvalue() and len(notices) == 1


def test_merged_server_hooks_and_private_outbox(tmp_path, monkeypatch):
    # The actual transport ends at a temporary directory with no front watching it.
    monkeypatch.setattr(qq_adapter, "deliver", LOCAL_OUTBOX)
    first = send()
    assert first["delivery"] == "queued"
    [out] = (tmp_path / "outbox").glob("*.json")
    doc = json.loads(out.read_bytes())
    assert doc["proactive"] is True and doc["reply"] == {"target":"user", "user_openid":OWNER}
    assert "in_reply_to_enqueued_ts" not in doc
    one = first["qid"]
    assert one == doc["mobile_keyboard"]["qid"]
    two = send("ask", "b", "thread-2")["qid"]
    assert server.short_reply("qq:1", "1", route())
    assert send("poll")["answer"] is None
    assert send("poll", "b", "thread-2")["answer"] is None
    with server.database() as con:
        assert two in server.command_reply(con, "待答", route())
        assert server.answer(con, f"回复 {two} 1", route()) == f"【桌面】 {two} 已选择第 1 项。"
    assert send("poll", "b", "thread-2")["answer"] == "PDF"
    assert server.click_result(one, 2, "evt1", OWNER) is server.ClickResult.RECORDED
    assert send("poll")["answer"] == "Word"
    assert send("close")["closed"]
    assert server.click_result(one, 2, "evt1", OWNER) is server.ClickResult.RECORDED
    assert server.click_result(one, 1, "evt2", OWNER) is server.ClickResult.REPEAT
    assert send("ask", "c")["ok"]
    assert server.short_reply("qq:3", "选第一个", route())
    assert send("poll", "c")["answer"] == "PDF"
    assert not server.report()["jobs"]


def file_event(name="out", parent="k", letter="a", **extra):
    item = dict(upload_id=letter * 40, filename="成品.pdf", size=257, sha256=letter * 64)
    return dict(dict(type="file", thread="a", event=name, parent=parent, artifact=item), **extra)


@pytest.mark.parametrize("kind", ["done", "blocked"])
def test_file_parent_and_dedup(kind, notices):
    req = file_event()
    assert desk.exchange(req)["error"] == "invalid_parent"
    send(kind)
    assert desk.exchange(dict(req, thread="b"))["error"] == "invalid_parent"
    first = desk.exchange(req)
    assert first["ok"] and first["delivery"] == "sent"
    assert desk.exchange(dict(req, artifact=dict(reversed(list(req["artifact"].items()))))) == first
    assert desk.exchange(file_event(letter="b"))["error"] == "event_mismatch"
    assert desk.exchange(file_event("copy"))["error"] == "duplicate_artifact"
    assert desk.exchange(file_event("out2", letter="b"))["delivery"] == "sent"
    assert desk.exchange(file_event("out3", letter="c"))["error"] == "artifact_limit"
    assert desk.exchange(file_event("nested", parent="out"))["error"] == "invalid_parent"
    assert len(notices) == 3 and not server.report()["jobs"]
    assert notices[1][1] == dict(channel="qq", owner=OWNER, proactive=True, desktop=True,
                                 file_parent="k", artifact=req["artifact"])


def test_concurrent_file_slots(notices):
    send("done")
    with ThreadPoolExecutor(max_workers=5) as pool:
        responses = list(pool.map(desk.exchange,
            [file_event(str(n), letter=x) for n,x in enumerate("aaabbbccc")]))
    assert sum(r["ok"] for r in responses) == 2
    assert len({item[1]["artifact"]["sha256"] for item in notices[1:]}) == 2
    assert len(notices) == 3


@pytest.mark.parametrize("fields", [
    {"delivery":"link"}, {"path":"../file.pdf"}, {"url":"invalid-scheme"},
    {"filename":"../result.pdf"}, {"filename":"credential.txt"}, {"filename":"notes.py"},
    {"size":100*1024**2+1}, {"size":True}, {"upload_id":"x"}, {"sha256":"not-hex"},
])
def test_file_reject_invalid_fields(fields, notices):
    send("done")
    req = file_event()
    req["artifact"].update(fields)
    assert desk.exchange(req)["error"] == "invalid_artifact"
    assert len(notices) == 1


def test_file_reject_wrong_origin(monkeypatch, notices):
    send("ask")
    assert desk.exchange(file_event())["error"] == "invalid_parent"
    send("done", "done")
    for field in ("owner", "route", "text", "url", "path", "target"):
        assert desk.exchange(file_event(parent="done", **{field:"bad"}))["error"] == "unexpected_fields"
    monkeypatch.setattr(qq_adapter, "pinned_owner", lambda: "wrong-user")
    # The entire database is bound to its owner before any parent lookup.
    assert desk.exchange(file_event(parent="done"))["error"] == "relay_unavailable"
    monkeypatch.setattr(qq_adapter, "pinned_owner", lambda: OWNER)
    with server.database() as con:
        con.execute("UPDATE notices SET route='{}'")
    assert desk.exchange(file_event(parent="done"))["error"] == "invalid_parent"
    assert len(notices) == 2


def test_wait_until_parent_receipt(notices):
    send("done")
    for state, expected in [("queued","parent_pending"), ("failed","parent_not_delivered"),
                            ("unknown","parent_not_delivered")]:
        with server.database() as con:
            con.execute("UPDATE notices SET state=?", (state,))
        assert desk.exchange(file_event())["error"] == expected
    with server.database() as con:
        con.execute("UPDATE notices SET state='sent'")
    assert desk.exchange(file_event())["delivery"] == "sent"
    assert len(notices) == 2


@pytest.mark.parametrize("mode", ["queued", "expired", "wrong_hash", "unknown"])
def test_private_file_bubble(mode, monkeypatch, tmp_path):
    send("done")
    req = file_event()
    item = req["artifact"]
    calls = []

    def metadata(root, upload_id):
        calls.append(upload_id)
        if mode == "expired":
            raise ValueError("expired")
        return dict(item, complete=True, sha256="b" * 64 if mode == "wrong_hash" else item["sha256"])

    def prepare(out, entry, sniff, *, allow_path):
        assert entry == dict(kind="file", delivery="native", upload_id=item["upload_id"],
                             filename=item["filename"])
        assert out == tmp_path / "outbox-media" and not allow_path
        return dict(type="file", filename=item["filename"], upload_id=item["upload_id"])

    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setitem(sys.modules, "qq_transfer", SimpleNamespace(locked=contextlib.nullcontext,
                        meta=metadata, prepare=prepare))
    monkeypatch.setattr(qq_adapter, "deliver", LOCAL_OUTBOX)
    if mode == "unknown":
        def fail_after_publish(*args):
            raise OSError("simulated uncertain write")
        monkeypatch.setattr(qq_adapter, "_publish", fail_after_publish)
    response = desk.exchange(req)
    expected = mode if mode in ("queued", "unknown") else "failed"
    assert response["delivery"] == expected
    assert desk.exchange(req) == response and send("poll", "out") == response
    assert calls == [item["upload_id"]]
    paths = list((tmp_path / "outbox").glob("*.json"))
    if mode == "queued":
        [path] = paths
        doc = json.loads(path.read_bytes())
        assert doc["reply"] == {"target":"user", "user_openid":OWNER}
        assert doc["proactive"] and "mobile_keyboard" not in doc
        assert [b["type"] for b in doc["bubbles"]] == ["file"]
        assert doc["bubbles"][0]["filename"] == item["filename"]
    else:
        assert not paths
