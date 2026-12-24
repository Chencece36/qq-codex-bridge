"""No real sessions, network, model, or desktop calls. All fixtures are synthetic."""
from datetime import datetime, timezone
import json
from pathlib import Path
from bridge_config import JOBS
import tempfile
import unittest

if __package__:
    from .desktop_events import Reader, _final, _summary
else:
    from desktop_events import Reader, _final, _summary


def record(channel, payload, *, old=False):
    stamp = "2001-01-01T00:00:00Z" if old else datetime.now(timezone.utc).isoformat()
    return (json.dumps(dict(timestamp=stamp, type=channel, payload=payload), ensure_ascii=False) + "\n").encode()


def header(**changes):
    meta = dict(id="session-01", thread_source="user", source="vscode", originator="Codex Desktop",
                cwd="/mock/project")
    return record("session_meta", {**meta, **changes})


def event(kind, turn="turn-1", old=False, **extra):
    return record("event_msg", dict(type=kind, turn_id=turn, **extra), old=old)


def item(kind, **extra):
    return record("response_item", dict(type=kind, **extra))


def question(cid="call_q", title="请选择项目方向", name="request_user_input_async"):
    args = {"questions": [{"title": title, "options": ["文字", "插图"]},
                          {"question": "选择文件类型", "options": [{"label": "表格"}]}]}
    return item("function_call", name=name, call_id=cid, arguments=json.dumps(args))


def reply(*indices, cid="call_q", cancel=False, completed=False):
    values = [dict(questionItemId=json.dumps(["item", cid, idx]), question="未转发原题",
                   answer="" if cancel else "永不落盘的答复") for idx in indices]
    text = "<send_user_message_question_reply>\n" + json.dumps(values) + "\n</send_user_message_question_reply>"
    content = [dict(type="input_text", text=text)]
    if completed:
        return event("item_completed", item=dict(type="UserMessage", content=content))
    return item("message", role="user", content=content)


class DesktopEventsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.sessions = self.base / "sessions"
        self.folder = self.sessions / "2000" / "01" / "01"
        self.folder.mkdir(parents=True)
        self.path = self.folder / "rollout-one.jsonl"
        self.state = self.base / "local-state"
        self.reader = Reader(self.state, self.sessions)

    def append(self, *lines):
        with self.path.open("ab") as stream:
            stream.writelines(lines)

    def reopen(self):
        self.reader = Reader(self.state, self.sessions)

    def kinds(self):
        return [entry["kind"] for entry in self.reader.poll()]

    def test_first_scan_only_baselines_and_recovers_a_live_turn_on_append(self):
        self.append(header(), event("task_started"), question(), event("task_complete"),
                    event("task_started", "live"), item("message", role="user", content=[]))
        self.assertEqual(self.kinds(), [])
        self.reopen()
        self.append(event("item_completed", "live"), event("item_completed", "live"))
        self.assertEqual(self.kinds(), ["activity"])
        self.append(event("task_complete", "live", last_agent_message="已完成校对。"))
        done, = self.reader.poll()
        self.assertEqual((done["kind"], done["turn_id"], done["text"]), ("complete", "live", "已完成校对。"))
        self.assertEqual(done["cwd"], "/mock/project")
        self.assertIsInstance(done["timestamp"], float)
        self.assertEqual(self.kinds(), [])

    def test_new_file_torn_lines_malformed_rows_and_mixed_turns(self):
        self.reader.poll()
        chunk = question()
        self.append(header(), event("task_started"), b"{malformed\n", chunk[:37])
        self.assertEqual(self.kinds(), ["started"])
        self.reopen()
        self.append(chunk[37:], event("task_complete", "other"), question())
        q, = self.reader.poll()
        self.assertEqual(q["kind"], "question")
        self.assertEqual(q["call_id"], "call_q")
        self.assertEqual(q["questions"], [{"title": "请选择项目方向", "options": ["文字", "插图"]},
                                         {"title": "选择文件类型", "options": ["表格"]}])
        self.assertEqual(self.kinds(), [])

    def test_no_replay_on_old_file_import_truncation_or_damaged_cursor(self):
        self.reader.poll()
        self.append(header(), event("task_started", old=True), event("task_complete", old=True))
        self.assertEqual(self.kinds(), [])
        self.path.write_bytes(header())
        self.assertEqual(self.kinds(), [])
        self.append(event("task_started"), question())
        self.reader.state_file.write_text("{}", encoding="utf8")
        self.reopen()
        self.assertEqual(self.kinds(), [])

    def test_subagent_history_worker_and_scheduler_are_not_user_activity(self):
        self.reader.poll()
        for i, meta in enumerate([dict(source={"subagent": {}}), dict(parent_thread_id="t"),
                                  dict(thread_source="automation"), dict(originator="mobile_tasks"),
                                  dict(cwd=str(JOBS / "123ABC")), dict(source="exec"),
                                  dict(automation_id="abc")]):
            (self.folder / f"rollout-{i}.jsonl").write_bytes(
                header(**meta) + header() + event("task_started") + question() + event("task_complete"))
        self.append(header(), event("task_started", turn_attribution={"turn_trigger": "scheduled_automation"}),
                    question(), event("task_complete"))
        self.assertEqual(self.kinds(), [])
        self.append(event("task_started", "manual", turn_attribution={"turn_trigger": "composer"}))
        self.assertEqual(self.kinds(), ["started"])

    def test_call_receipt_is_not_an_answer_and_duplicates_are_coalesced(self):
        self.reader.poll()
        self.append(header(), event("task_started"), question(),
                    item("function_call_output", call_id="call_q", output='{"accepted":true}'))
        self.assertEqual(self.kinds(), ["started", "question", "activity"])
        self.append(reply(0), reply(0, completed=True), reply(1, cid="call_unrelated"))
        answer, = self.reader.poll()
        self.assertEqual((answer["kind"], answer["idx"], answer["call_id"]), ("answered", 0, "call_q"))
        self.reopen()
        self.append(reply(1, cancel=True, completed=True), reply(1, cancel=True), question())
        cancel, = self.reader.poll()
        self.assertEqual((cancel["kind"], cancel["idx"]), ("cancelled", 1))
        saved = self.reader.state_file.read_text(encoding="utf8")
        for field in ("请选择项目方向", "永不落盘的答复", "未转发原题", "/mock", "content", "title"):
            self.assertNotIn(field, json.dumps(json.loads(saved), ensure_ascii=False))

    def test_desktop_tool_id_with_long_digit_run_is_matched_only_as_metadata(self):
        cid = "call_" + "a" * 8 + "1" * 15 + "b" * 9
        self.reader.poll()
        self.append(header(), event("task_started"), question(cid), question(cid),
                    item("function_call_output", call_id=cid, output='{"accepted":true}'))
        records = self.reader.poll()
        self.assertEqual([e["kind"] for e in records], ["started", "question", "activity"])
        self.assertEqual(records[1]["call_id"], cid)
        self.assertFalse(records[1]["sensitive"])
        self.reopen()
        self.append(reply(0, cid=cid), reply(0, cid=cid, completed=True),
                    item("function_call_output", call_id=cid, output='{"cancelled":true}'))
        self.assertEqual([(e["kind"], e["idx"]) for e in self.reader.poll()],
                         [("answered", 0), ("cancelled", 1)])
        self.append(question(cid + "f"), question("call_other", title=cid))
        private, = self.reader.poll()
        self.assertTrue(private["sensitive"])
        self.assertNotIn(cid, repr(private))

    def test_deferred_commit_for_crash_recovery(self):
        self.reader.poll(commit=False)
        self.append(header(), event("task_started"), question())
        batch = self.reader.poll(commit=False)
        self.assertEqual(len(batch), 2)
        self.reopen()
        self.assertEqual(self.reader.poll(commit=False), batch)
        self.reader.commit()
        self.append(reply(0, 1))
        answers = self.reader.poll(commit=False)
        self.assertEqual([q["idx"] for q in answers], [0, 1])
        self.assertEqual(self.reader.poll(commit=False), answers)
        self.reader.commit()
        self.reopen()
        self.assertEqual(self.kinds(), [])

    def test_cli_questions_errors_and_cancelled_tool(self):
        self.reader.poll()
        self.append(header(source="cli", originator="codex_cli_rs"), event("task_started"),
                    question(name="ask_user_question"),
                    item("function_call_output", call_id="call_q", output='{"status":"cancelled"}'),
                    event("error", message="password=DO_NOT_SHARE"), event("task_complete"),
                    event("task_started", "next"), event("turn_aborted", "next"))
        records = self.reader.poll()
        self.assertEqual([e["kind"] for e in records],
                         ["started", "question", "cancelled", "cancelled", "error", "started", "aborted"])
        self.assertNotIn("DO_NOT_SHARE", repr(records))

    def test_blocked_final_only_and_sensitive_questions(self):
        self.reader.poll()
        self.append(header(), event("task_started"), question(title="请输入验证码"),
                    item("message", role="assistant", phase="commentary", content=[dict(text="请你确认。")]),
                    event("task_complete", last_agent_message="请你上传原图，我才能继续。"),
                    event("task_started", "later"), event("task_complete", "later",
                          last_agent_message="已完成。如需另一个版本，请告诉我。"))
        results = self.reader.poll()
        self.assertEqual([e["kind"] for e in results], ["started", "question", "blocked", "started", "complete"])
        self.assertTrue(results[1]["sensitive"])
        self.assertNotIn("验证码", repr(results))
        self.assertIn("请你上传原图", results[2]["text"])

    def test_no_state_in_session_tree(self):
        with self.assertRaises(ValueError):
            Reader(self.sessions / "cursor", self.sessions)

    def test_documented_conditions_do_not_turn_a_completed_reply_into_a_request(self):
        for sample in [
                "| 需要你补充信息 | 提醒你回复 |",
                "| 状态 | 通知 |\n|---|---|\n| 需要你补充信息 | 提醒你回复 |",
                "状态 | 操作\n:--- | ---:\n需要你确认 | 等待你选择\n被阻塞 | 提醒本人",
                "使用说明：需要你补充信息时，会有单独提醒。",
                "例如：请你登录后再继续。",
                "不需要你确认，也不需要你提供额外信息。",
                "原来的问题已解决。任务没有被阻塞。",
                "如需再次处理，请你上传原图。",
                "> 请你确认方案。\n> 【需要回答】补充参数。",
                "说明里的提示为“请你补充信息”，示例为「暂时无法完成」。",
                "示例内容为『请你授权』或 'Please approve'。",
                "\x60请你确认\x60 和 \x60【需要回答】\x60 是测试样例。",
                "\x60\x60\x60text\n请上传缺失文字。\n被阻塞\n\x60\x60\x60",
                "~~~\n【需要回答】请选择。\n~~~",
                "    请你确认目录。"]:
            with self.subTest(sample=sample):
                text = "今天的设置已完成。\n" + sample + "\n以上为说明。"
                self.assertEqual(_final(text), ("complete", _summary(text)))

    def test_direct_intervention_keeps_entire_sanitized_reply(self):
        for request in [
                "请你上传原图，我才能继续。",
                "还需要你补充文件路径。",
                "下一步需要你在电脑上登录。",
                "1. **请你确认**页码范围。",
                "【需要回答】如果有多组记录，要用哪组？",
                "无法继续，当前文件缺少关键列。",
                "请你选择 A|B。",
                "Please provide the source file."]:
            with self.subTest(request=request):
                text = ("已生成前两页。\n| 状态 | 说明 |\n|---|---|\n| 完成 | 已排版 |\n"
                        + request + "\n第三页将沿用原有版式。")
                self.assertEqual(_final(text), ("blocked", _summary(text)))
        text = "请你确认密码。"
        self.assertEqual(_final(text), ("blocked", _summary(text) or "需要你在电脑上处理。"))

    def test_long_live_turn_and_final_answer_without_completion_preview(self):
        self.append(header(), event("task_started"),
                    item("function_call_output", call_id="old_tool", output="x" * (5 * 1024 ** 2)))
        self.assertEqual(self.kinds(), [])
        self.append(item("message", role="assistant", phase="final_answer",
                         content=[dict(text="请你补充资料批次。")]))
        self.assertEqual(self.kinds(), ["activity"])
        self.assertNotIn("资料批次", json.dumps(json.loads(self.reader.state_file.read_bytes()), ensure_ascii=False))
        self.reopen()
        self.append(event("task_complete"))
        self.assertEqual(self.kinds(), ["blocked"])


if __name__ == "__main__":
    unittest.main()
