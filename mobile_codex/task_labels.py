"""Short display labels only. Decisions always use the original full identifiers."""
from __future__ import annotations

import json
from pathlib import Path
import re

_RISK = re.compile(
    r"(?i)[\\/<>@=|\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]|https?:|(?:\d+\.){3}\d+|"
    r"[\d -]{7,}|[a-z0-9_-]{20,}|(?:sk|ghp|gho|github_pat|xox[baprs])[-_]|"
    r"登录|身份|验证|私密|隐私|敏感|保密|机密|密码|密钥|秘钥|私钥|口令|令牌|助记词|"
    r"个人信息|银行卡|地址|姓名|手机号|电话号码|联系方式|邮箱|凭据|凭证|工号|学号|病历|"
    r"token|oauth|bearer|cookie|passw|passwd|secret|api[-_ ]?key|authorization|credential|\.env")
_OPENING = re.compile(r"^(?:(?:麻烦|请你?|能否|我想让你|能不能|帮我|你帮我|你看一下|看一下|"
                      r"能不能帮我|给我|我的|请帮我|能帮我|请将|把|将|一下|帮忙|可以)\s*)+")


def title(value, fallback=""):
    if not isinstance(value, str) or len(value)>8000 or _RISK.search(value):
        return fallback
    explicit = re.match(r"^【([^【】]{1,18})】", value.strip())
    clean = explicit[1] if explicit else _OPENING.sub("", value.strip())
    clean = re.split(r"[，。！？：；,!?;]", clean, maxsplit=1)[0]
    clean = " ".join(re.sub(r"[^\u3400-\u9fffA-Za-z0-9（）() +.-]", " ", clean).split())
    if len(clean)<2 or clean.lower() in ("codex","desktop","home","users","workspace"):
        return fallback
    return clean[:14].rstrip() + ("…" if len(clean)>14 else "")


def mobile_label(jid, prompt):
    return f"【手机 {jid} · {title(prompt,'手机任务')}】"


def desktop_label(code, sid, project, index):
    fallback = title(project, "桌面任务")
    name = None
    try:
        # Read only the tail of the title index. Never copy prompts or chat records.
        with Path(index).open("rb") as f:
            f.seek(max(0, f.seek(0, 2)-1024*1024))
            for line in reversed(f.read().splitlines()):
                if sid.encode() not in line or len(line)>16384:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("id")==sid:
                    name = row.get("thread_name")
                    break
    except OSError:
        pass
    return f"【桌面 {code.upper()} · {title(name,fallback)}】"


def attachment_name(name, tag):
    """Keep the local original unchanged, including for filenames near the byte limit."""
    if not tag:
        return name
    if not re.fullmatch(r"(?:桌面 [0-9A-F]{5}|手机 [0-9A-F]{6})", tag):
        raise ValueError("bad task label")
    ext = Path(name).suffix
    prefix = f"【{tag}】"
    stem = name[:-len(ext)]
    while stem and len((prefix+stem+ext).encode())>180:
        stem = stem[:-1]
    if not stem:
        raise ValueError("empty attachment name")
    return prefix + stem + ext
