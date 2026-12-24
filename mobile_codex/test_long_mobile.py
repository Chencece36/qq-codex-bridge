"""Check the outgoing QQ payload with no network, queue or disk writes."""
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import qq_adapter, quick_reply, suggestions
    with patch.dict(sys.modules, {"qq_adapter": qq_adapter, "quick_reply": quick_reply}):
        from . import qq_menu
else:
    import qq_menu
    import quick_reply
    import suggestions


PREFIX = "请按原顺序保留每条记录的完整说明，" * 6
LABELS = [PREFIX + end for end in ("简报", "附表", "复核清单")]
ORDINALS = "一二三四五六七八九十"


class LongMobileTest(unittest.TestCase):
    def packet(self, qid, title, labels, *, approval=False):
        sender = SimpleNamespace(proactive=True, allowed_openids={"offline"},
                                 _post=Mock(return_value={"code": 0}))
        menu = dict(qid=qid, title=title, choices=labels.copy())
        if qid.startswith("C"):
            menu["permission"] = approval
            menu["title"], text = quick_reply.render(title, labels, approval)
        else:
            menu["optional"] = True
            menu["draft"] = qid.startswith("D")
            text = title
        reply = dict(proactive=True, channel="qq", mobile_keyboard=menu,
                     reply=dict(target="user", user_openid="offline"),
                     bubbles=[dict(type="text", text=text)])
        with patch.dict(sys.modules, {"suggestions": suggestions}), \
                patch.object(suggestions, "catalog", return_value=dict.fromkeys(LABELS, "离线占位")), \
                patch.object(qq_menu, "pinned_owner", return_value="offline"), \
                patch.object(qq_menu, "log"):
            qq_menu.send(sender, reply)
        if approval and labels != ["仅本次允许", "拒绝"] and not sender._post.called:
            return None
        sender._post.assert_called_once()
        return sender._post.call_args.args[1]

    def numbered(self, qid, title, labels=LABELS):
        packet = self.packet(qid, title, labels)
        body = packet.get("markdown", packet)["content"]
        self.assertEqual(body.count(title), 1)
        lines = body.splitlines()
        offset = lines.index(title) + 1
        for n, label in enumerate(labels):
            self.assertEqual(body.count(label), 1)
            offset = lines.index(f"{ORDINALS[n]}、{label}", offset) + 1
        rows = packet["keyboard"]["content"]["rows"]
        self.assertEqual([len(row["buttons"]) for row in rows],
                         [len(labels[i:i + 3]) for i in range(0, len(labels), 3)])
        buttons = [b for row in rows for b in row["buttons"]]
        for n, button in enumerate(buttons):
            self.assertEqual(button["render_data"]["label"], "选项" + ORDINALS[n])
        return buttons

    def test_question_and_followup_preserve_callback_order(self):
        self.assertGreater(len(PREFIX), 80)
        for qid, prefix, title in [("C123456", "mc", "你希望用哪种交付形式？"),
                                   ("S0123456789AB", "next", "已完成内容整理。")]:
            with self.subTest(qid=qid):
                for n, button in enumerate(self.numbered(qid, title), 1):
                    self.assertEqual(button["id"], f"{prefix}{n}")
                    self.assertEqual(button["action"]["data"], f"{prefix}:{qid}:{n}")
                    self.assertEqual(button["action"]["type"], 1)

    def test_short_mixed_and_300_character_choices_are_shown_in_full(self):
        self.numbered("C123456", "你希望保留哪份？", ["初稿", "甲" * 300, "复核版", "定稿", "另存一份"])
        self.numbered("S0123456789AB", "成品已就绪。", ["导出PDF", "写逐页讲稿", "检查排版"])

    def test_draft_keeps_full_text_and_does_not_submit(self):
        buttons = self.numbered("D01234567", "结果已整理。")
        for button, label in zip(buttons, LABELS):
            action = button["action"]
            self.assertEqual(action["type"], 2)
            self.assertEqual(action["data"], f"请基于刚才的内容，帮我{label}。")
            self.assertIs(action["enter"], False)
            self.assertIs(action["reply"], False)

    def test_approval_never_uses_numbered_buttons(self):
        for labels in [["仅本次允许", "拒绝"], LABELS]:
            with self.subTest(ordinary_labels=labels != LABELS):
                packet = self.packet("C123456", "确认权限范围吗？", labels, approval=True)
                if packet and "keyboard" in packet:
                    displayed = [button["render_data"]["label"]
                                 for row in packet["keyboard"]["content"]["rows"]
                                 for button in row["buttons"]]
                    self.assertEqual(displayed, labels)


if __name__ == "__main__":
    unittest.main()
