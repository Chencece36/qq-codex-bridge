"""Offline stdio fixtures for the local Codex mobile adapter."""
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

if __package__:
    from . import interactive as core
else:
    import interactive as core


WORK = Path.cwd()
THREAD = {"thread": {"id": "t"}, "cwd": str(WORK), "approvalPolicy": "on-request",
          "approvalsReviewer": "user", "sandbox": {"type": "workspaceWrite", "networkAccess": False,
             "excludeTmpdirEnvVar": True, "excludeSlashTmp": True, "writableRoots": []}}
CONFIG = {"sandbox_mode": "workspace-write", "approval_policy": "on-request"}
START = [{"id": "init", "result": {}}, {"id": "cfg", "result": {"config": CONFIG}},
         {"id": "thread", "result": THREAD}, {"id": "turn", "result": {"turn": {"id": "z"}}}]
QUESTION = {"id": "fruit", "question": "选哪个？", "options": [
            {"label": "苹果", "description": "红色"}, {"label": "梨", "description": "黄色"}]}


def event(method, **params):
    return {"method": method, "params": {"threadId": "t", "turnId": "z", **params}}


def finish(text):
    return [event("item/completed", item={"type": "agentMessage", "phase": "final_answer",
                                          "text": text, "id": "m"}),
            event("turn/completed", turn={"id": "z", "status": "completed"})]


def session(events):
    return SimpleNamespace(stdin=BytesIO(), poll=lambda: None, stdout=BytesIO(b"".join(
        (json.dumps(m) + "\n").encode() for m in START + events)))


class InteractiveTest(unittest.TestCase):
    def test_private_question_blocks_whole_group_before_any_send(self):
        for flag in ("isSecret", "is_secret", "secret"):
            for surface in ("native", "attached"):
                with self.subTest(flag=flag, surface=surface):
                    ask = Mock()
                    if surface == "native":
                        packet = dict(event("item/tool/requestUserInput", questions=[
                            QUESTION, {"id": "next", "question": "第二项", flag: True}]), id=7)
                    else:
                        packet = event("item/completed", item={"type": "agentMessage",
                            "questions": [{"title": "第一项"}, {"title": "第二项", flag: True}]})
                    proc = session([packet] + finish("结束"))
                    with self.assertRaises(core._Stop):
                        core._session(proc, WORK, "离线测试", ask)
                    ask.assert_not_called()
                    self.assertNotIn(b'"id":7', proc.stdin.getvalue())

    def test_group_preflight_also_rejects_private_option_and_late_sensitive_text(self):
        ask = Mock()
        for tail in [
                {"id": "q", "question": "第二项", "options": [{"label": "选项", "secret": True}]},
                {"id": "q", "question": "请输入验证码"}]:
            with self.assertRaises(core._Stop):
                core._questions(ask, [QUESTION, tail])
        with self.assertRaises(core._Stop):
            core._request(ask, "item/tool/requestUserInput", {"secret": True, "questions": [QUESTION]}, {})
        ask.assert_not_called()

    def test_public_attached_questions_keep_options(self):
        attach = event("item/completed", item={"type": "agentMessage", "questions": [
            {"title": "选一种格式", "options": ["甲", "乙"], "is_secret": False}]})
        proc = session([attach] + finish("结束") +
                       [{"id": "turn", "result": {"turn": {"id": "z"}}}] + finish("已完成"))
        ask = Mock(return_value="乙")
        self.assertEqual(core._session(proc, WORK, "任务", ask), (True, "已完成"))
        ask.assert_called_once_with("选一种格式", ["甲", "乙"], False)

    def test_native_questions_wait_for_answers(self):
        proc = session([dict(event("item/tool/requestUserInput",
                    questions=[QUESTION, {"id": "note", "question": "备注"}]), id=0)] + finish("梨"))
        ask = Mock(side_effect=["梨", "检查后保存"])
        self.assertEqual(core._session(proc, WORK, "测试", ask), (True, "梨"))
        reply = json.loads(proc.stdin.getvalue().splitlines()[-1])
        self.assertEqual(reply, {"id": 0, "result": {"answers": {
            "fruit": {"answers": ["梨"]}, "note": {"answers": ["检查后保存"]}}}})
        self.assertEqual(ask.call_count, 2)

    def test_clarification_continues_same_thread(self):
        proc = session(finish("【需要回答】需要哪些列？") +
                       [{"id": "turn", "result": {"turn": {"id": "z"}}}] + finish("已完成"))
        self.assertEqual(core._session(proc, WORK, "测试", Mock(return_value="第 1 列")), (True, "已完成"))
        sent = [json.loads(x) for x in proc.stdin.getvalue().splitlines()]
        self.assertEqual(sum(x.get("method") == "thread/start" for x in sent), 1)
        self.assertEqual(sent[-1]["params"]["threadId"], "t")
        self.assertIn("第 1 列", sent[-1]["params"]["input"][0]["text"])

    def test_approval_values_are_exact_no_permanent_allow(self):
        for value, decision in [(core.ALLOW, "accept"), (core.DENY, "decline"),
                                ("yes", "decline"), ("acceptForSession", "decline")]:
            ask = Mock(return_value=value)
            command = core._request(ask, "item/commandExecution/requestApproval",
                                    {"command": "Get-Date", "cwd": "project"}, {})
            self.assertEqual(command, {"decision": decision})
            self.assertEqual(ask.call_args.args[1:], ([core.ALLOW, core.DENY], True))
            files = core._request(ask, "item/fileChange/requestApproval",
                                  {"itemId": "a"}, {"a": [{"path": "a.txt", "diff": "+a"}]})
            self.assertEqual(files, command)
            perms = {"fileSystem": {"write": ["project"]}}
            response = core._request(ask, "item/permissions/requestApproval", {"permissions": perms}, {})
            self.assertEqual(response, {"scope": "turn",
                                        "permissions": perms if decision == "accept" else {}})

    def test_fail_closed_on_unsupported_secrets_and_scope(self):
        ask = Mock()
        for method, params in [
            ("mcpServer/elicitation/request", {"mode": "openai/userVerification"}),
            ("item/tool/requestUserInput", {"questions": [{**QUESTION, "isSecret": True}]}),
            ("item/fileChange/requestApproval", {"itemId": "x", "grantRoot": "../"}),
            ("item/commandExecution/requestApproval", {"command": "Set-Content -Value 'API_KEY=demo'"}),
            ("item/commandExecution/requestApproval", {"command": "a" * 1301}),
            ("item/commandExecution/requestApproval", {"command": "whoami", "availableDecisions": ["cancel"]}),
        ]:
            with self.assertRaises(core._Stop):
                core._request(ask, method, params, {})
        ask.assert_not_called()

    def test_wrong_turn_or_timeout_never_sends_approval(self):
        for turn, error in [("wrong", core._Stop), ("z", TimeoutError)]:
            proc = session([dict(event("item/commandExecution/requestApproval", turnId=turn,
                                       command="Get-Date"), id=43)])
            with self.assertRaises(error):
                core._session(proc, WORK, "测试", Mock(side_effect=TimeoutError))
            self.assertNotIn(b'"id":43', proc.stdin.getvalue())

    def test_dangerous_server_defaults_rejected(self):
        for extra in [{"mcp_servers": {"third": {"enabled": True}}}, {"notify": ["program"]},
                      {"shell_environment_policy": {"set": {"key": "dummy"}}}]:
            with self.assertRaises(core._Stop):
                core._check_config(dict(CONFIG, **extra))
        for extra in [{"type": "dangerFullAccess"}, {"networkAccess": True}, {"writableRoots": ["../"]}]:
            with self.assertRaises(core._Stop):
                core._check_thread(dict(THREAD, sandbox=dict(THREAD["sandbox"], **extra)), WORK)


if __name__ == "__main__":
    unittest.main()
