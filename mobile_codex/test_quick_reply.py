"""Offline checks for the QQ quick-answer grammar and text fallback."""
import unittest

if __package__:
    from .quick_reply import parse, render
else:
    from quick_reply import parse, render


FRUIT = ["苹果", "梨"]
PERMISSION = ["仅本次允许", "拒绝"]


class QuickReplyTest(unittest.TestCase):
    def test_ordinary_shortcuts(self):
        for text in ["1", "苹果", "选第一个", "A", "序号。1", "第 1 项", "选项A", "我选苹果。",
                     " １。 ", "一", "选 1", "序号：１", "a", "Ａ", "答 1", "答：苹果"]:
            with self.subTest(text=text):
                self.assertEqual(parse(text, FRUIT), "苹果")
        for text in ["2", "梨", "我选择梨", "第二个", "Ｂ", "选 b", "选项 2", "编号 2"]:
            with self.subTest(text=text):
                self.assertEqual(parse(text, FRUIT), "梨")
        many = [f"选项{i}" for i in range(1, 26)]
        for text in ["第 二十五 项", "25", "Y"]:
            self.assertEqual(parse(text, many), many[-1])
        self.assertEqual(parse("pdf", ["Word", "PDF"]), "PDF")
        self.assertEqual(parse("选择性保存", ["选择性保存", "性保存"]), "选择性保存")

    def test_dont_capture_unrelated_chat_or_multi_answers(self):
        for text in ["", " ", "0", "3", "三", "第零项", "C", "1月", "1.5", ".1", "一一",
                     "A 和 B", "A/B", "苹果还是梨", "选苹果吗", "苹果？", "我选苹果了",
                     "选择困难", "我选第一个还是第二个", "1\n2", "今天天气怎么样", "答应他",
                     "答 ", "答：", "Codex 状态", "回复 C123456 1", "好", "答 " + "长" * 2000]:
            with self.subTest(text=text):
                self.assertIsNone(parse(text, FRUIT))
        self.assertIsNone(parse("pdf", ["PDF", "pdf"]))

    def test_free_answers_require_intent_when_choices_exist(self):
        self.assertEqual(parse("答 我想要香蕉", FRUIT), "我想要香蕉")
        self.assertEqual(parse("答：用自定义路径 relative/data", FRUIT), "用自定义路径 relative/data")
        self.assertIsNone(parse("我想要香蕉", FRUIT))
        self.assertEqual(parse(" 直接保存一份 ", []), "直接保存一份")
        self.assertIsNone(parse(" ", []))
        self.assertIsNone(parse("长" * 257, []))
        self.assertEqual(parse("答 " + "长" * 257, []), "长" * 257)

    def test_permission_has_no_shortcuts(self):
        for text in PERMISSION:
            self.assertEqual(parse(text, PERMISSION, True), text)
        for text in ["1", "２", "A", "B", "选第一个", "选第二个", "序号。1", "同意", "允许",
                     "允许一次", "答 仅本次允许", "选拒绝", "仅本次允许。", "拒绝！",
                     "仅本次允许\n拒绝", "仅本次允许并继续", "仅本次允\u200b许", ""]:
            with self.subTest(text=text):
                self.assertIsNone(parse(text, PERMISSION, True))
        self.assertIsNone(parse("仅本次允许", ["拒绝"], True))

    def test_collapse_common_write_without_hiding_destination(self):
        title = "你选苹果还是梨？\n· 苹果（将“苹果”写入测试.txt。）\n· 梨（将“梨”写入测试.txt。）"
        buttons, fallback = render(title, FRUIT)
        self.assertEqual(buttons, "你选苹果还是梨？\n将所选内容写入测试.txt。\n一、苹果\n二、梨")
        self.assertEqual(fallback.count("测试.txt"), 1)
        self.assertIn("1. 苹果\n2. 梨", fallback)
        self.assertNotIn("题号", fallback)
        self.assertNotIn("任务号", fallback)

    def test_keep_differences_and_risks(self):
        title = "写到哪里？\n· 苹果（将“苹果”写入旧文件，会覆盖。）\n· 梨（将“梨”写入副本。）"
        for display in render(title, FRUIT):
            self.assertIn("苹果（将“苹果”写入旧文件，会覆盖。）", display)
            self.assertIn("梨（将“梨”写入副本。）", display)
        self.assertEqual(render("请选择\n· 苹果（选择苹果。）\n· 梨（选择梨。）", FRUIT)[0], "请选择\n一、苹果\n二、梨")
        self.assertEqual(render("保留原件吗？\n· 别删除备份", ["是", "否"])[0],
                         "保留原件吗？\n· 别删除备份\n一、是\n二、否")

    def test_permission_and_open_question_format(self):
        risk = "本回合将写入文件\n· 允许（更改配置）\n位置 relative/data"
        buttons, fallback = render(risk, PERMISSION, True)
        self.assertEqual(buttons, risk)
        self.assertTrue(fallback.startswith(risk))
        self.assertNotIn("序号", fallback)
        for label in PERMISSION:
            self.assertIn(label, fallback)
        self.assertEqual(render("新文件名？", [])[0], "新文件名？")


if __name__ == "__main__":
    unittest.main()
