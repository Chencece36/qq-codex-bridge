"""Paginate original desktop replies on the private QQ route."""
from __future__ import annotations

import re

# Includes the desktop task heading and optional page labels.
_MAX = 1350
_BODY = 1200
# Quote transport control characters without discarding the surrounding text.
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


def render(text):
    """Keep links, file paths, code, identifiers and ordinary Markdown intact."""
    if not isinstance(text, str) or not text.strip():
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROLS.sub(lambda m: f"\\u{ord(m[0]):04x}", text).strip("\n")


def messages(heading, body):
    """Keep each page inside the relay limit. Preserve whitespace inside code."""
    if not body:
        return [heading]
    if len(heading) + 1 + len(body) <= _MAX:
        return [heading + "\n" + body]
    limit = min(_BODY, _MAX - len(heading) - 20)
    if limit <= 0:
        raise ValueError("heading too long")
    chunks = []
    pos = 0
    while len(body) - pos > limit:
        end = pos + limit
        # Break just before whitespace so QQ's outer trim cannot remove it.
        for pattern in (r"\n\n", r"\n", r"[。；！？!?]", r"[，、, ]"):
            window = pos + limit // 2
            found = list(re.finditer(pattern, body[window:end]))
            if found:
                m = found[-1]
                end = window + (m.start() if m[0].isspace() else m.end())
                break
        while end > pos + 1 and body[end-1].isspace():
            end -= 1
        if end == pos + 1 and body[pos].isspace():
            end = pos + limit
        chunks.append(body[pos:end])
        pos = end
    chunks.append(body[pos:])
    return [f"{heading}（{i}/{len(chunks)}）\n{part}" for i,part in enumerate(chunks,1)]
