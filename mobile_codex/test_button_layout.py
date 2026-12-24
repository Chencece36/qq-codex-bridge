"""Offline QQ phone layout contract. Only construct keyboards, never send."""
import sys
import unicodedata
import unittest
from unittest.mock import patch

if __package__:
    from . import qq_adapter, quick_reply, suggestions
    with patch.dict(sys.modules, {"qq_adapter": qq_adapter, "quick_reply": quick_reply}):
        from . import qq_menu
else:
    import qq_menu
    import suggestions


QUESTION = "C123456"
FOLLOWUP = "S0123456789AB"
NUMBERED = ["选项" + n for n in "一二三四五六七八九十"]


def display_width(text):
    """Measure labels in half-width cells independently of the production code."""
    return sum(2 if unicodedata.east_asian_width(c) in ("F", "W") else 1 for c in text)


class ButtonLayoutTest(unittest.TestCase):
    def check_rows(self, menu, labels, expected_columns):
        self.assertIsNotNone(menu)
        rows = [row["buttons"] for row in menu["content"]["rows"]]
        self.assertEqual([len(row) for row in rows], expected_columns)
        buttons = [button for row in rows for button in row]
        self.assertEqual([b["render_data"]["label"] for b in buttons], labels)
        for row in rows:
            limit = {3: 8, 2: 14, 1: 32}[len(row)]
            for button in row:
                # QQ marks every pressed button as visited, even after a rejected tap.
                self.assertEqual(button["render_data"]["visited_label"], button["render_data"]["label"])
                for field in ("label", "visited_label"):
                    text = button["render_data"][field]
                    self.assertTrue(text.strip())
                    self.assertNotIn("\n", text)
                    self.assertLessEqual(display_width(text), limit, (field, text, limit))
        return buttons

    def check_callbacks(self, qid, labels, columns, *, permission=False):
        menu = qq_menu.keyboard(qid, labels, permission=permission)
        expected = labels if permission else NUMBERED[:len(labels)]
        buttons = self.check_rows(menu, expected, columns)
        prefix = "next" if qid == FOLLOWUP else "mc"
        for number, button in enumerate(buttons, 1):
            self.assertEqual(button["id"], f"{prefix}{number}")
            self.assertEqual(button["group_id"], qid)
            self.assertEqual(button["action"]["type"], 1)
            self.assertEqual(button["action"]["data"], f"{prefix}:{qid}:{number}")
            self.assertEqual(button["action"]["click_limit"], 1)

    def check_drafts(self, labels, columns, drafts):
        with patch.dict(sys.modules, {"suggestions": suggestions}):
            menu = qq_menu.draft_keyboard(labels)
        buttons = self.check_rows(menu, NUMBERED[:len(labels)], columns)
        for index, (button, draft) in enumerate(zip(buttons, drafts), 1):
            self.assertEqual(button["id"], f"draft{index}")
            action = button["action"]
            self.assertEqual(action["type"], 2)
            self.assertEqual(action["data"], draft)
            self.assertIs(action["enter"], False)
            self.assertIs(action["reply"], False)

    def test_demo_fits_one_row_without_changing_commands(self):
        labels = ["举个例子", "电脑状态", "常用指令"]
        self.assertEqual(list(qq_menu.DEMO_DRAFTS), labels)
        self.check_drafts(labels, [3], ["Codex 示例", "Codex 状态", "Codex 帮助"])

    def test_all_ordinary_buttons_use_chinese_ordinals(self):
        for qid in [QUESTION, FOLLOWUP]:
            for labels in [
                ["苹果", "梨", "重新选择"],
                ["核对统计口径", "导出PDF", "PNG"],
                ["甲" * 300, "乙" * 300, "丙" * 300],
            ]:
                with self.subTest(qid=qid, first_length=len(labels[0])):
                    self.check_callbacks(qid, labels, [3])

    def test_three_per_row_with_unbroken_index_and_callback_order(self):
        labels = ["苹果", "梨", "重新选择", "核对统计口径", "设计回归用例",
                  "保留现有文件并另存副本", "甲", "乙", "丙", "丁"]
        for count, columns in [(1, [1]), (2, [2]), (4, [3, 1]), (5, [3, 2]),
                               (6, [3, 3]), (10, [3, 3, 3, 1])]:
            with self.subTest(count=count):
                self.check_callbacks(QUESTION, labels[:count], columns)

    def test_only_explicit_approvals_show_the_action_names(self):
        labels = ["仅本次允许", "拒绝"]
        self.check_callbacks(QUESTION, labels, [2], permission=True)
        self.check_callbacks(QUESTION, labels, [2])

    def test_chat_predictions_still_open_editable_drafts(self):
        labels = ["检查边界条件", "设计回归用例", "整理改动说明"]
        drafts = [f"请基于刚才的内容，帮我{label}。" for label in labels]
        self.check_drafts(labels, [3], drafts)

    def test_invalid_labels_fall_back_without_partial_menu(self):
        for qid in [QUESTION, FOLLOWUP]:
            for bad in ["跨\n行", "跨\r行", "保留", "   "]:
                with self.subTest(qid=qid, bad=bad):
                    self.assertIsNone(qq_menu.keyboard(qid, ["保留", bad, "取消"]))


if __name__ == "__main__":
    unittest.main()
