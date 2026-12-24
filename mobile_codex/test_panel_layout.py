"""Offline tests for the QQ pending panel, with no real owner or messages."""
from copy import deepcopy
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import qq_adapter, quick_reply
    with patch.dict(sys.modules, {"qq_adapter": qq_adapter, "quick_reply": quick_reply}):
        from . import qq_menu
else:
    import qq_menu


IDS = ["CABCDEF", "C000001", "C9F9F9F"]
TITLE = "待答\n一、颜色\n二、版式\n三、篇幅"


def panel(**changes):
    return {**dict(qid="panel", title=TITLE, panel=True, choices=IDS.copy(),
                   page=0, more=False), **changes}


class PanelTest(unittest.TestCase):
    def send(self, menu, *, rejected=False, fallback=False):
        sender = SimpleNamespace(allowed_openids={"fixture"}, proactive=True,
                                 _post=Mock(return_value={"code": 403 if rejected else 0}))
        packet = dict(channel="qq", proactive=True, mobile_keyboard=menu,
                      reply=dict(target="user", user_openid="fixture"),
                      bubbles=[dict(type="text", text="文字降级\nCodex 面板")])
        before = deepcopy(packet)
        with patch.object(qq_menu, "pinned_owner", return_value="fixture"), patch.object(qq_menu, "log"):
            result = qq_menu.send(sender, packet)
        self.assertEqual(packet, before)
        if rejected or fallback:
            self.assertIsNone(result)
            if not rejected:
                sender._post.assert_not_called()
            else:
                self.assertEqual(sender._post.call_count, 2)
            return
        sender._post.assert_called_once()
        body = sender._post.call_args.args[1]
        self.assertEqual(body.get("markdown", body)["content"].splitlines(), menu["title"].splitlines())
        return [row["buttons"] for row in body["keyboard"]["content"]["rows"]]

    def readonly(self, button, label, command):
        self.assertEqual(button["render_data"]["label"], label)
        self.assertEqual(button["render_data"]["visited_label"], label)
        self.assertNotIn("group_id", button)
        self.assertEqual(button["action"], {"type": 2, "permission": {"type": 2},
                                            "data": command, "enter": True, "reply": False})

    def test_view_rows_and_paging_are_independent(self):
        for size in range(4):
            with self.subTest(size=size):
                rows = self.send(panel(choices=IDS[:size], page=7, more=True))
                self.assertEqual([len(r) for r in rows], [size, 3] if size else [3])
                if size:
                    for i, b in enumerate(rows[0]):
                        self.readonly(b, "查看" + "一二三"[i], "Codex 看题 " + IDS[i])
                for b, label, p in zip(rows[-1], ("上页", "刷新", "下页"), (6, 7, 8)):
                    self.readonly(b, label, f"Codex 面板 {p}")

    def test_empty_first_page_and_last_page(self):
        rows = self.send(panel(choices=[], title="暂无待答"))
        self.assertEqual([len(r) for r in rows], [1])
        self.readonly(rows[0][0], "刷新", "Codex 面板 0")
        _, nav = self.send(panel(more=True))
        self.assertEqual(len(nav), 2)
        self.readonly(nav[-1], "下页", "Codex 面板 1")
        for page, more in [(4, False), (99, True)]:
            _, nav = self.send(panel(page=page, more=more))
            self.assertEqual(len(nav), 2)
            self.readonly(nav[0], "上页", f"Codex 面板 {page-1}")
            self.readonly(nav[1], "刷新", f"Codex 面板 {page}")

    def test_invalid_metadata_never_becomes_a_command(self):
        bad = [dict(page=x) for x in (-1, 100, False, 0.0, "0", None)]
        bad += [dict(choices=x) for x in (None, "C123456", IDS + ["C111111"], IDS[:1]*2,
                                         [None], [{}], ["Cabcdef"], ["C000001\nCodex 继续"],
                                         ["Codex 删除"], ["C１２３４５６"])]
        bad += [dict(more=1), dict(panel=1), dict(qid=IDS[0]), dict(optional=True),
                dict(permission=True), dict(draft=True), dict(title="文"*1451)]
        for changes in bad:
            with self.subTest(changes=changes):
                self.send(panel(**changes), fallback=True)
        for command in ("Codex 继续", "Codex 面板 100", "Codex 看题 C000001\n", "仅本次允许"):
            with self.assertRaises(ValueError):
                qq_menu._panel_button("x", "查看", command)

    def test_panel_link_never_changes_answers_or_approvals(self):
        for approval, labels in [(False, []), (False, ["甲", "乙"]),
                                 (False, list("ABCDEFGHIJ")), (True, ["仅本次允许", "拒绝"])]:
            rows = self.send(dict(qid=IDS[0], title="请选择", choices=labels,
                                  panel_link=True, permission=approval))
            self.assertEqual(len(rows[-1]), 1)
            self.readonly(rows[-1][0], "全部待答", "Codex 面板")
            if labels:
                original = qq_menu.keyboard(IDS[0], labels, permission=approval)
                self.assertEqual(rows[:-1], [row["buttons"] for row in original["content"]["rows"]])
            self.assertLessEqual(len(rows), 5)
        self.assertIsNone(qq_menu.keyboard(IDS[0], [], permission=True, panel_link=True))
        self.assertIsNone(qq_menu.keyboard(IDS[0], [], panel_link=1))

    def test_keyboard_rejection_preserves_text_fallback(self):
        self.send(panel(), rejected=True)


if __name__ == "__main__":
    unittest.main()
