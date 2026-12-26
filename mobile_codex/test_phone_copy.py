"""Only synthetic texts and temporary state, with no account or bot dependency."""

import json
from types import SimpleNamespace

import pytest

import artifacts
import desktop_answer
import desktop_choice
import desktop_media
import desktop_phone as phone
import desktop_relay
import desktop_watch
import worker


BADGE = ':codex-annotation{index="1" id="example-badge"}'


@pytest.mark.parametrize(
    "source, expected",
    [
        (BADGE + " **测量完成**", "测量完成"),
        ("第一段。\n\n" + BADGE + " 第二段。", "第一段。\n\n第二段。"),
        ("甲 " + BADGE + " 乙", "甲 乙"),
        ("**" + BADGE + " 结论**", "结论"),
        ('::codex-annotation{index="1"}\n已完成。', "已完成。"),
        (':codex-annotation{index="2"\n    id="sample"} 第二项', "第二项"),
        (":codex-annotation{ id = 'sample' index = '2' } 说明", "说明"),
        ("**正文**\n\n" + BADGE + "\n\n结论", "正文\n\n结论"),
        ("**链接 https://example.org/docs**", "链接 https://example.org/docs"),
        ("**可见 \x60x**2\x60 示例**", "可见 \x60x**2\x60 示例"),
        ("**[说明](https://example.org/docs)**", "[说明](https://example.org/docs)"),
    ],
)
def test_render(source, expected):
    assert phone.present(source) == expected


@pytest.mark.parametrize(
    "text",
    [
        "2**3**2 = 512，a**b**c，a ** b ** c",
        "print(**kwargs) 与 func(**other)",
        "原样展示 \x60" + BADGE + "\x60 和 \x60**文本**\x60",
        "\x60\x60\x60python\nprint('**样例**')\nprint('" + BADGE + "')\n\x60\x60\x60",
        "~~~txt\n" + BADGE + "\n**保留**\n~~~",
        "    **保留缩进**",
        "https://example.org/a/**folder**/b?x=42",
        "网页 [资料](https://example.org/docs?q=28)",
        "隐私设置已生效。校验值 " + "abc012ef" * 8,
        "Δn = 0.0023，4/3 πr³，7 V/m",
        "| 项目 | 值 |\n| --- | --- |\n| A | 1e-5 |",
    ],
)
def test_meaning_preserved(text):
    assert phone.present(text) == text


@pytest.mark.parametrize(
    "raw, hidden",
    [
        ("[下载](sandbox:/mnt/data/report.pdf)", "sandbox:"),
        ("输出 D:/work/study/report.pdf", "D:/work"),
        ("[资料](file:///D:/work/report.pdf)", "D:/work"),
        ("请看 https://example.org/help?token=mock-only", "mock-only"),
        ("Authorization: Bearer synthetic-example", "synthetic-example"),
        ("Authorization: Basic dummy-credential", "dummy-credential"),
        ("api-key: https://example.org/value", "example.org"),
        ("密码：中文样例。", "中文样例"),
        ("access_token: q", "q"),
        ("password=sk-" + "a" * 24, "sk-"),
        ("auth.json", "auth.json"),
        ("链接 https://example.org/.ssh/id_rsa", "id_rsa"),
        ("Cookie: demo=value", "value"),
        ("password=demo-only", "demo-only"),
        ("联系方式 demo@example.org", "demo@example.org"),
        ("电话 13800000000", "13800000000"),
        ("验证码：123456", "123456"),
        ("\x60\x60\x60python\nfile = 'D:/work/project/input.txt'\n\x60\x60\x60", "D:/work"),
    ],
)
def test_private_values_do_not_erase_conclusion(raw, hidden):
    body = phone.present("实验完成。\n" + raw + "\n结论 0.25。")
    assert hidden not in body and "实验完成。" in body and body.endswith("结论 0.25。")
    desktop_relay._validate(dict(type="done", event="result", thread="demo", text=body))


def test_pre_pagination_and_replay(tmp_path):
    mon = desktop_watch.Monitor(tmp_path / "local")
    try:
        source = ("**本轮结果**\n" + BADGE + " 保留说明和 0.125。\n\n") * 110
        item = dict(session_id="sample", turn_id="turn", kind="complete", text=source)
        mon.ingest([item, item])
        pages = []

        def receipt(msg):
            desktop_relay._validate(msg)
            assert len(msg["text"]) <= 1350
            assert "annotation" not in msg["text"]
            pages.append(msg["text"].split("\n", 1)[1])
            return dict(ok=True, closed=True, delivery="sent", event=msg["event"])

        while row := mon.due():
            mon.deliver(SimpleNamespace(request=receipt), row)
        assert len(pages) > 1
        assert "".join(pages) == ("本轮结果\n保留说明和 0.125。\n\n" * 110).rstrip()
        mon.ingest([item])
        assert mon.due() is None
    finally:
        mon.db.close()


def test_worker_uses_exact_answer_for_staging(tmp_path, monkeypatch):
    original = BADGE + " **完成**\n[报告](D:/project/report.pdf)"
    seen = []

    def stage(jid, ok, answer, *, labeled, verify_copy, on_error):
        assert labeled and ok and verify_copy is desktop_media.validate
        seen.append(answer)
        return []

    monkeypatch.setattr(worker, "STATE", tmp_path)
    monkeypatch.setenv("CODEX_BRIDGE_ATTACHMENTS", "1")
    monkeypatch.setattr(artifacts, "stage_results", stage)
    job = dict(id="ABC123", prompt="交付")
    result = worker.execute(job, lambda *_: (True, original))
    assert seen == [original] and result["text"] == "完成\n报告"
    assert worker.execute(job, lambda *_: pytest.fail("replayed")) == result


def test_linked_card_accepts_first_answer_once(tmp_path):
    m = desktop_watch.Monitor(tmp_path)
    try:
        m.ingest([dict(kind="started", session_id="s", turn_id="t")])
        q = desktop_choice.LinkedChoice(m, "s", [{"title": "选择格式", "options": ["图", "表"]}])

        def reply(msg):
            return dict(ok=True, event=msg["event"], answer="图", delivery="sent", closed=False)

        m.deliver(SimpleNamespace(request=reply), m.due())
        assert desktop_answer._snapshot(tmp_path / "desktop.db", "s")["status"] == "linked_card"
        assert not q.submit(0, "表")
        assert q.poll() == {"status": "done", "answers": {0: "图"}}
        assert json.loads(m.due()["request"])["type"] == "close"
    finally:
        m.db.close()


def test_linked_card_local_close_wins_late_network_response(tmp_path):
    m = desktop_watch.Monitor(tmp_path)
    try:
        m.ingest([dict(kind="started", session_id="s", turn_id="t")])
        q = desktop_choice.LinkedChoice(m, "s", [{"title": "选择文件", "options": ["甲", "乙"]}])

        def delayed(msg):
            assert q.submit(0, "乙")
            return dict(ok=True, event=msg["event"], answer="甲", delivery="sent", closed=False)

        m.deliver(SimpleNamespace(request=delayed), m.due())
        assert q.poll()["answers"] == {0: "乙"}
        assert json.loads(m.due()["request"])["type"] == "close"
    finally:
        m.db.close()


@pytest.mark.parametrize(
    "title", ["请提供验证码", "确认授权", "是否允许执行操作", "登录密码", "approve"]
)
def test_card_does_not_handle_approvals(title):
    with pytest.raises(desktop_choice.NotAvailable):
        desktop_choice.validate({"questions": [{"title": title}]})


def test_worker_retains_result_and_safe_reason_on_failure(tmp_path, monkeypatch):
    root = tmp_path / "jobs"
    jid = "ABC124"
    (root / jid).mkdir(parents=True)
    monkeypatch.setattr(worker, "STATE", tmp_path)
    monkeypatch.setattr(artifacts, "ROOT", root)
    monkeypatch.setenv("CODEX_BRIDGE_ATTACHMENTS", "1")
    monkeypatch.setattr(artifacts, "_upload", lambda *_: pytest.fail("did not validate"))

    def run(*args):
        folder = root / jid
        p = folder / "report.txt"
        p.write_bytes(b"password=only-test-data")
        result = "成功统计 5 项。\n[文件](" + p.as_posix() + ")\nmissing.pdf"
        (folder / artifacts.ANSWER).write_text(result + "\n", "utf8")
        return True, result

    result = worker.execute(dict(id=jid, prompt="生成文件"), run)
    assert result["ok"] and result["files"] == []
    text = result["text"]
    assert "成功统计 5 项" in text and "report.txt 未发送" in text and "受保护的凭据" in text
    assert "missing.pdf 未发送" in text and "已不存在" in text
    assert "only-test-data" not in text and root.as_posix() not in text
    assert "password" not in text
