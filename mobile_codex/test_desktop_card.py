"""No-display tests. Never instantiate a real Tk application."""

import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

import desktop_card as card


class CardTests(unittest.TestCase):
    def setUp(self):
        self.poll = Mock(return_value={"status": "pending", "answers": {}})
        self.submit = Mock(return_value=True)
        self.cancel = Mock()
        self.group = card._Group(2, self.poll, self.submit, self.cancel)
        self.questions = [
            {"title": "材料", "options": ["长选项" * 60, "第二项"]},
            {"title": "其他", "options": []},
        ]

    def test_partial_and_full_remote(self):
        self.poll.return_value["answers"] = {1: "外部选择"}
        self.group.refresh()
        self.assertEqual(self.group.remaining, {0})
        self.poll.return_value["answers"] = {0: "另一项"}
        self.group.refresh()
        self.assertFalse(self.group.remaining)
        self.submit.assert_not_called()
        self.cancel.assert_not_called()

    def test_never_double_submit_or_override_remote(self):
        self.poll.return_value["answers"] = {0: "来自 QQ"}
        self.group.choose(0, "第二项")
        self.group.choose(1, "  ")
        self.submit.assert_not_called()
        self.group.choose(1, "  自定义  ")
        self.group.choose(1, "重复提交")
        self.submit.assert_called_once_with(1, "  自定义  ")
        self.assertFalse(self.group.remaining)

    def test_transient_failure_never_auto_submits(self):
        self.poll.side_effect = OSError()
        self.group.choose(1, "文字")
        self.submit.assert_not_called()
        self.poll.side_effect = None
        self.submit.return_value = False
        self.group.choose(1, "文字")
        self.group.refresh()
        self.assertEqual(self.group.remaining, {0, 1})
        self.submit.assert_called_once_with(1, "文字")

    def test_terminal_no_window(self):
        fake = MagicMock()
        with patch.dict(sys.modules, {"tkinter": fake}):
            for status in ("done", "closed"):
                self.poll.return_value = {"status": status, "answers": {}}
                card.run_card("模拟", self.questions, self.poll, self.submit, self.cancel)
        fake.Tk.assert_not_called()

    def test_minimize_then_remote_close(self):
        fake = MagicMock()
        root = fake.Tk.return_value
        with patch.dict(sys.modules, {"tkinter": fake}), patch.object(card, "_show"):
            card.run_card("模拟", self.questions, self.poll, self.submit, self.cancel)
            root.protocol.assert_called_once_with("WM_DELETE_WINDOW", root.iconify)
            root.protocol.call_args.args[1]()
            root.iconify.assert_called_once()
            root.destroy.assert_not_called()
            self.assertEqual(root.after.call_args.args[0], 350)
            self.poll.return_value = {"status": "closed", "answers": {}}
            root.after.call_args.args[1]()
            root.destroy.assert_called_once()
            self.cancel.assert_not_called()
            self.submit.assert_not_called()

    def test_explicit_cancel_only_once(self):
        self.group.close()
        self.group.close()
        self.cancel.assert_called_once()
        self.assertFalse(self.group.remaining)
        self.submit.assert_not_called()

    def test_mocked_widgets_keep_correct_indices_and_exact_text(self):
        fake = MagicMock()
        root = fake.Tk.return_value
        with patch.dict(sys.modules, {"tkinter": fake}), patch.object(card, "_show"):
            card.run_card("模拟", self.questions, self.poll, self.submit, self.cancel)
            self.submit.assert_not_called()
            first = fake.Button.call_args_list[0].kwargs
            self.assertGreater(first["wraplength"], 0)
            first["command"]()
            self.submit.assert_called_once_with(0, self.questions[0]["options"][0])
            root.destroy.assert_not_called()
            fake.ttk.Entry.return_value.get.return_value = "自由文本"
            fake.ttk.Button.call_args_list[-1].kwargs["command"]()
            self.submit.assert_called_with(1, "自由文本")
            root.destroy.assert_called_once()
            self.cancel.assert_not_called()


if __name__ == "__main__":
    unittest.main()
