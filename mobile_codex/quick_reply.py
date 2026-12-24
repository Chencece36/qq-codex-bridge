"""Pure formatting and parsing for a single open QQ question.

The caller checks the owner, delivery time and question identity before parsing.
"""
from __future__ import annotations

import re


_PERMISSION = ("仅本次允许", "拒绝")
_EXPLICIT = re.compile(r"答(?:[：:]\s*|\s+)(.+)")
_PICK = re.compile(r"^(?:选项|我?选(?:择)?)\s*[:。.]?\s*")
_ORDER = re.compile(r"(?:(?:序号|编号|第)\s*[:。.]?\s*)?"
                    r"([1-9][0-9]?|[a-z]|[一二三四五六七八九十两]{1,3})\s*(?:个|项|号)?")
_WIDTH = {i: i - 0xFEE0 for i in range(0xFF01, 0xFF5F)}
_NUM = "一二三四五六七八九"
_CHINESE = [*_NUM, "十", *("十" + n for n in _NUM), "二十", *("二十" + n for n in _NUM)]
_ENDS = " 。.、!！"


def _index(token: str) -> int:
    if token.isascii():
        return int(token) - 1 if token.isdecimal() else ord(token) - ord("a")
    if token == "两":
        return 1
    return _CHINESE.index(token) if token in _CHINESE else -1


def parse(value: str, choices: list[str], permission: bool = False) -> str | None:
    """Return the original label, an explicit free answer, or None to pass through."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if permission:
        return text if text in _PERMISSION and text in choices else None
    if not text or len(text) > 2000 or len(text.splitlines()) != 1:
        return None
    explicit = _EXPLICIT.fullmatch(text)
    if explicit:
        text = explicit[1].strip()
    if not choices:
        return text if explicit or len(text) <= 256 else None

    # Never search for an option inside a sentence. Only strip an answer verb
    # if the whole remainder matches a label or a valid ordinal.
    raw = text.translate(_WIDTH).casefold()
    labels = [label.strip().translate(_WIDTH).casefold() for label in choices]
    picked = _PICK.sub("", raw)
    for token in (raw, raw.rstrip(_ENDS), picked, picked.rstrip(_ENDS)):
        if token and token in labels:
            return choices[labels.index(token)] if labels.count(token) == 1 else None
    match = _ORDER.fullmatch(picked.rstrip(_ENDS))
    if match:
        index = _index(match[1])
        if 0 <= index < len(choices):
            return choices[index]
    return text if explicit else None


def _details(question: str, choices: list[str]) -> tuple[str, dict[str, str]]:
    """Parse only the trailing lines emitted by interactive._questions."""
    lines = question.split("\n")
    descriptions = {}
    while len(lines) > 1 and lines[-1].startswith("· ") and lines[-1].endswith("）"):
        labels = [label for label in choices if lines[-1].startswith(f"· {label}（")]
        if len(labels) != 1 or labels[0] in descriptions:
            break
        label = labels[0]
        descriptions[label] = lines.pop()[len(label) + 3:-1]
    body = "\n".join(lines).strip()
    if not body or not descriptions:
        return question, {}

    # Keep side effects (including the exact filename). Only collapse writes
    # when every choice names the same destination and the same operation.
    if len(descriptions) == len(choices) and len(choices) > 1:
        common = set()
        for label, desc in descriptions.items():
            prefix = f"将“{label}”写入"
            common.add("将所选内容写入" + desc[len(prefix):] if desc.startswith(prefix) else desc)
        if len(common) == 1:
            note = common.pop()
            return body if note == body else body + "\n" + note, {}
    return body, {k: v for k, v in descriptions.items()
                  if v.rstrip("。") not in {k, "选择" + k, f"选择“{k}”"}}


def ordinal(number: int) -> str:
    return _CHINESE[number - 1]


def numbered(title: str, lines: list[str]) -> str:
    """Put the unabridged choices in the wrapping QQ message, above the buttons."""
    return "\n".join([title, *(f"{ordinal(i)}、{line}" for i, line in enumerate(lines, 1))])


def render(question: str, choices: list[str], permission: bool = False) -> tuple[str, str]:
    """Return button text and a self-contained fallback for text-only clients."""
    title = question.strip()
    if permission:
        return title, title + "\n请完整回复「仅本次允许」或「拒绝」。"
    if not choices:
        return title, title + "\n直接回复答案即可。"

    body, notes = _details(title, choices)
    lines = []
    fallback = [body]
    for number, label in enumerate(choices, 1):
        line = label
        if notes.get(label):
            line += f"（{notes[label]}）"
        lines.append(line)
        fallback.append(f"{number}. {line}")
    fallback.append("回复序号或选项，其他答案请发「答 内容」。")
    return numbered(body, lines), "\n".join(fallback)
