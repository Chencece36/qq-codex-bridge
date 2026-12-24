"""Render desktop answers as readable, bounded QQ private messages."""
from __future__ import annotations

from pathlib import PureWindowsPath
import re
from urllib.parse import unquote


# Body limit in desktop_relay is 1350 characters, including the heading and page count.
_BODY = 1200
_FENCE = re.compile(r"(?ms)^[ \t]*(\x60{3,}|~{3,})[^\n]*\n.*?(?:^[ \t]*\1[ \t]*$|\Z)")
_CITATION = re.compile(r":{1,2}codex-file-citation\{([^\n}]*)\}")
_PATH = re.compile(r"""\bpath\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_LINK = re.compile(r"!?\[([^\]\n]*)\]\((<[^>\n]+>|(?:[^()\n]|\([^()\n]*\))+)\)")
_INLINE = re.compile(r"\x60([^\x60\n]+)\x60")
_LOCAL = re.compile(r"(?i)^(?:[a-z]:[/\\]|/|\\\\|file:|sandbox:)")
_RAW_PATH = re.compile(r"(?i)(?:https?://|file:/+|sandbox:/|[a-z]:[\\/]|\\\\|(?<!\S)/)[^\s，。；！？、）]+")
_IPV4 = re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)")
_SEP = re.compile(r":?-{3,}:?")
_PIPE = re.compile(r"(?<!\\)\|")


def _filename(path):
    # Plain basenames only. Do not forward absolute directories or URL parameters.
    path = unquote(path.strip("<> ").split("?",1)[0].split("#",1)[0])
    name = PureWindowsPath(path).name
    if not name or name.startswith(".") or "." not in name or not name.isprintable():
        return ""
    return name


def _link(m):
    label, dest = m.group(1), m.group(2).strip("<> ")
    name = _filename(dest) if _LOCAL.match(dest) else ""
    if not label or _LOCAL.match(label) or _RAW_PATH.search(label):
        return name or "链接见电脑"
    if name and name not in label:
        return f"{label}（{name}）"
    return label


def _citation(m):
    attr = _PATH.search(m[1])
    name = _filename(attr[1] or attr[2]) if attr else ""
    return "文件 " + name if name else "文件见电脑"


def _cells(line):
    raw = line.strip().strip("|")
    return [cell.strip().replace(r"\|","|") for cell in _PIPE.split(raw)]


def _rows(lines):
    i = 0
    while i < len(lines):
        line = lines[i]
        if "|" in line and i+1 < len(lines) and "|" in lines[i+1]:
            sep = _cells(lines[i+1])
            heads = _cells(line)
            if len(heads)==len(sep)>1 and all(_SEP.fullmatch(s) for s in sep):
                yield " / ".join(heads)
                i += 2
                while i < len(lines) and "|" in lines[i]:
                    cells = _cells(lines[i])
                    if len(cells)!=len(heads): break
                    if len(cells)==2:
                        yield "• "+" — ".join(cells)
                    else:
                        info = "，".join(f"{h}为{value}" if h else value for h,value in zip(heads[1:],cells[1:]))
                        yield f"• {cells[0]} — {info}"
                    i += 1
                continue
        yield line
        i += 1


def render(text):
    """Convert presentation markup before pagination, preserving scientific values."""
    text = text.replace("\r\n","\n").replace("\r","\n")
    text = _FENCE.sub("代码块请在电脑查看。", text)
    text = _CITATION.sub(_citation,text)
    text = _LINK.sub(_link,text)
    text = re.sub(r"(?m)^#{1,6}[ \t]+","",text)
    text = re.sub(r"(?m)^[ \t]*[-*+][ \t]+","• ",text)
    text = _INLINE.sub(r"\1",text)
    text = re.sub(r"\*\*([^\n]+?)\*\*", r"\1", text)
    text = re.sub(r"(?m)^[ \t]*>{1,3}[ \t]?", "", text)
    text = _RAW_PATH.sub("（位置见电脑）",text)
    text = _IPV4.sub("（地址见电脑）",text)
    # Malformed references must not leak their implementation fields.
    text = re.sub(r":{1,2}codex-[\w-]+\{[^\n}]*\}?", "（引用见电脑）", text)
    lines = (line.strip() for line in _rows(text.splitlines()))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def messages(heading, body):
    """Prefer whole paragraphs, lines and sentences. Never drop the remaining suffix."""
    if not body:
        return [heading]
    limit = min(_BODY, 1350-len(heading)-20)
    if limit<=0:
        raise ValueError("heading too long")
    chunks = []
    while len(body)>limit:
        cut = limit
        for pattern in (r"\n\n",r"\n",r"[。；！？!?]",r"[，、, ]"):
            matches = list(re.finditer(pattern,body[limit//2:limit]))
            if matches:
                cut = limit//2+matches[-1].end()
                break
        chunks.append(body[:cut].rstrip())
        body = body[cut:].lstrip()
    if body: chunks.append(body)
    if len(chunks)==1:
        return [heading+"\n"+chunks[0]]
    return [f"{heading}（{i}/{len(chunks)}）\n{part}" for i,part in enumerate(chunks,1)]
