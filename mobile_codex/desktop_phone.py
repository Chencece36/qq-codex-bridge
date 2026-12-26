"""Present the desktop result on a phone without publishing local references."""

from __future__ import annotations

import re
from urllib.parse import unquote

# Keep public URLs, file selection, code, ordinary numbers and the surrounding prose.
_CITE = re.compile(r":{0,2}codex-file-citation\{([^}\r\n]*)\}")
_MD = re.compile(
    r"!?\[([^\]\n]{0,1000})\]\([ \t]*(<[^>\n]{1,2048}>|"
    r"(?:[^()\r\n]|\((?:[^()\r\n]|\([^()\r\n]*\))*\))+)\)"
)
_WEB = re.compile(r'https?://[^\s<>"\x60，。！？；【】]+', re.I)
_CRED = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)|"
    r"(?<![a-z0-9_])(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[\w-]{12,}|\bAKIA[A-Z0-9]{16}\b|"
    r"\beyJ[\w-]{8,}\.eyJ[\w-]{4,}\.[\w-]{8,}|"
    r"\bBearer[ \t]+[a-zA-Z0-9._~+/=-]{6,}",
    re.I,
)
_ASSIGN = re.compile(
    r"""(?i)(?<![a-z0-9_])((?:api[-_ ]?key|access[-_ ]?token|refresh[-_ ]?token|client[-_ ]?secret|"""
    r"""token|otp|passcode|pass(?:word|wd|phrase)|authorization|secret|私钥|密钥|口令|密码|验证码)"""
    r"""["']?[ \t]*[:=：][ \t]*)(?:(?:Basic|Bearer)[ \t]+)?(?:"[^"\r\n]*"|'[^'\r\n]*'|"""
    r"""（凭据已隐藏）|\x01\d+\x02|[^\s，。；,;]+)?"""
)
_COOKIE = re.compile(r"""(?im)(\b(?:set-)?cookie["']?[ \t]*[:=：][ \t]*)[^\r\n]*""")
_PROTECTED_FILE = re.compile(
    r"(?i)(?:auth\.json|id_(?:rsa|ed25519))\b|[/\\](?:\.ssh|\.sandbox-secrets)[/\\][^\s，。；]*"
)
_URL_SECRET = re.compile(
    r"(?i)(?:https?://[^/?#\s]*@|[?&#](?:token|access_token|api[_-]?key|sig(?:nature)?|"
    r"x-amz-signature|password|auth(?:orization)?|secret|credential|code_verifier)=|"
    r"[?&#][^=&]*=(?:[a-z]:[/\\]|file:|sandbox:|/mnt/data/))"
)
# Absolute references, UNC shares, and the environment aliases used by Codex.
_START = (
    r"(?i:(?<![a-z0-9_.])(?:sandbox:|file:(?=/|[a-z]:)|attachment://|vscode(?:-insiders)?://file/|smb://)|"
    r"(?<![a-z0-9])/?[a-z][:：](?:[\\/]|%2f|%5c)|\\\\(?:[?.]\\)?|(?<![:/\w])//(?=[a-z0-9_.-]+/)|"
    r"(?:~|\.\.?|\$HOME|\$\{HOME\}|\$env:\w+|%(?:userprofile|appdata|localappdata|temp|tmp|homepath|programfiles)%)[\\/]|"
    r"(?<![a-z0-9:/])/(?!api/|v\d+/)(?=[^/\s,，。]+/(?:[^<>\r\n，。；！？\x60]{0,360})\.[a-z]{2,10}\b)|"
    r"[/\\](?:mnt|home|root|Users|private|tmp|var|workspace|workspaces|workspace-data|data|Volumes|opt|srv|etc|usr|run|media|app|storage|proc|sandbox)(?:[/\\]|(?=[\s，。；、]|$)))"
)
_ABS = re.compile(_START)
_STOP = r"""\r\n\x60<>"'，。；、！？：|【】「」“”‘’,;!?*"""
_SUFFIX = r"\.[a-zA-Z][a-zA-Z0-9]{0,11}(?=$|[^\w./\\]|[\u3400-\u9fff]|\.(?=\s|$))"
# Spaces in paths and Chinese file names are common. Avoid consuming a full
# line of prose beyond the filename or a directory delimiter.
_LOOSE = re.compile(
    _START
    + r"(?:[^"
    + _STOP
    + r"]{0,720}?"
    + _SUFFIX
    + r"(?:#L\d+(?:C\d+)?|:\d+(?::\d+)?)?|[^"
    + _STOP
    + r"()\[\]]{0,590}[/\\][^\s"
    + _STOP
    + r"()\[\]]{1,130}|[^\s"
    + _STOP
    + r"()\[\]]{0,720})"
)
_ENCODED = re.compile(
    r'(?i)(?:[a-z]%3a(?:%5c|%2f)|(?:file|sandbox)%3a|%2fmnt%2fdata%2f)[^\s<>"\x60，。；、\]\)]+'
)
_QUOTE = re.compile(r"""(\x60|"|'|「|“|<)([^\x60"'\r\n<>「」“”]{1,1400})(\x60|"|'|」|”|>)""")
_REL = re.compile(
    r"(?<![\w.:/\\-])(?:[\w.-]{1,140}[/\\]){1,10}[\w.-]{1,140}\.[a-zA-Z0-9]{1,10}(?![a-zA-Z0-9._/\\-])"
)
_PLAIN_FILE = re.compile(r'^[^/\\:*?"<>|#\r\n]+\.[A-Za-z][A-Za-z0-9]{0,11}$')
_UNSAFE_NAME = re.compile(
    r"(?i)^\.|id_(?:ed25519|rsa)|\.env\b|(?:secret|password|credential|private[_ -]?key|token|cookie|auth\.json|私钥|口令|密钥|密码|验证码)|\.(?:key|pem|ppk|pfx|p12)$"
)
_INPUT = re.compile(
    r"(?i)原始(?:文件|资料|数据)|源(?:文件|数据|材料|图|表|码)|(?:参考|示例|输入|原始|日志|草稿|模板|中间|其他任务|上次)(?:文件|数据|材料|目录|路径|图|链接)?|(?:尚)?未(?:提供|生成|交付)|\b(?:example|input|source|draft|log|reference)\b"
)
_EXPLICIT = re.compile(
    r"(?i)交付|成品|附件|文件路径|路径|下载|生成|导出|输出|保存(?:为|在|到)?|结果|报告|文件|图表|原件|预览|已完成|请查收|\b(?:result|output|saved|download|attached|exported|deliverable)\b"
)


# QQ text bubbles cannot render a Codex annotation badge. Match complete
# directives and literal spans in one pass so a code example stays literal.
_QQ_MARKUP = re.compile(
    r"(?m)^ {0,3}(?P<fence>\x60{3,}(?!\x60)|~{3,}(?!~))[^\n]*\n(?s:.*?)"
    r"(?:^ {0,3}(?P=fence)[\x60~]*[ \t]*(?=\r?$)|\Z)"
    r"|^(?:    |\t)[^\n]*"
    r"|(?<!\x60)(?P<ticks>\x60+)(?!\x60)[^\n]*?(?<!\x60)(?P=ticks)(?!\x60)"
    r"|(?P<url>(?i:" + _WEB.pattern + r"))"
    r"|(?P<badge>(?P<leading>^[ \t]*)?:{1,2}codex-annotation[ \t]*\{"
    r"""(?:\s*(?:index|id)\s*=\s*(?:"[\w.-]+"|'[\w.-]+'|[\w.-]+))+\s*\}"""
    r"(?P<gap>[ \t]*)(?(leading)(?:\r?\n){0,2}))"
)
_STRONG = re.compile(
    r"(?<![\\*a-zA-Z0-9_])\*\*(?=[^\s*])((?:(?!\*\*)[^\r\n])+?)"
    r"(?<![\\\s*])\*\*(?![*a-zA-Z0-9_])"
)


def plain_qq(text):
    """Strip display markup before QQ pagination. Preserve URLs and literal syntax."""
    if ":codex-annotation" not in text and "**" not in text:
        return text
    saved = []

    def replace(m):
        if m["badge"]:
            if m["leading"] is not None or m.string[m.start() - 1].isspace():
                return ""
            if m.string.endswith("**", 0, m.start()):
                return ""
            return m["gap"]
        # Shield code and links from emphasis handling only. Path and credential
        # checks in clean() must still see the unmasked content.
        value, suffix = m[0], ""
        if m["url"] and value.endswith("**") and value.count("**") % 2:
            value, suffix = value[:-2], "**"
        saved.append(value)
        return "\x00" + str(len(saved) - 1) + "\x00" + suffix

    text = _QQ_MARKUP.sub(replace, text.replace("\x00", "\\u0000"))
    text = _STRONG.sub(r"\1", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: saved[int(m[1])], text)


# Match actual contact/identity values in plain text. A general discussion of
# privacy or a long SHA-256 value should not suppress the rest of a result.
_CONTACT = re.compile(
    r"(?<!\w)[\w.+-]{1,64}@[\w.-]{1,255}\.[a-zA-Z]{2,}|"
    r"(?<!\d)1[3-9]\d{9}(?!\d)|(?<![0-9a-zA-Z])\d{15,19}[xX]?(?![0-9a-zA-Z])"
)
_PROMPT_SECRET = re.compile(r"(?:输入|填写|提供|回复).{0,12}(?:密码|密钥|验证码|口令)")


def attr(blob):
    return dict(re.findall(r'(\w+)="([^"]+)"', blob))


def target(raw):
    """Decode a link once. Never infer a workstation path from a sandbox name."""
    raw = raw.strip()
    if raw.startswith("<") and raw.endswith(">"):
        raw = raw[1:-1]
    raw = re.sub(r"""\s+["'][^"'\n]*["']$""", "", raw)
    raw = unquote(re.sub(r"\\([()])", r"\1", raw)).strip()
    if not re.match(r"(?i)^(?:https?|mailto|tel|ftp):", raw):
        raw = re.sub(r"\?(?:raw|download)=1$", "", raw)
        raw = re.sub(r"#(?:page=\d+|slide=\d+)$", "", raw, flags=re.I)
    if raw.lower().startswith("file:///"):
        raw = raw[7:]
    if re.match(r"^/[a-z]:[/\\]", raw, re.I):
        raw = raw[1:]
    return re.sub(r"(?:#L\d+(?:C\d+)?|:\d+(?::\d+)?)$", "", raw)


def local(raw):
    v = target(raw)
    return not re.match(r"(?i)^(?:https?|mailto|tel|ftp):|^#", v) and bool(
        _ABS.match(v)
        or v.startswith(("/", "\\"))
        or _PLAIN_FILE.fullmatch(v)
        or _REL.fullmatch(v)
        or re.match(r"(?i)^(?:sandbox|file|vscode):", v)
    )


def filename(raw):
    value = target(raw).replace("\\", "/").rsplit("/", 1)[-1].strip()
    if (
        not _PLAIN_FILE.fullmatch(value)
        or _UNSAFE_NAME.search(value)
        or _CRED.search(value)
        or _ASSIGN.search(value)
        or _COOKIE.search(value)
        or re.search(r"[\x00-\x1f\u202a-\u202e\u2066-\u2069]", value)
    ):
        return ""
    if len(value) > 96:
        return value[:52] + "…" + value[-34:]
    return value


_REFDEF = re.compile(r"(?m)^[ \t]{0,3}\[([^\]\r\n]{1,120})\]:[ \t]*(.+?)\s*$", re.MULTILINE)
_REFUSE = re.compile(r"(!?\[([^\]\n]{0,250})\])\[([^\]\n]{0,120})\]")
_HTML_IMAGE = re.compile(r"""<img\b[^>\r\n]{0,1200}?\bsrc=["']([^"'<>]+)["'][^>\r\n]*>""", re.I)
_HTML_LINK = re.compile(
    r"""<a\b[^>\r\n]{0,1200}?\bhref=["']([^"'<>]+)["'][^>\r\n]*>([^<\n]*)</a>""", re.I
)


def _inline(text):
    # Only local targets are rewritten. External references keep their original Markdown.
    refs = {m[1].strip().casefold(): m[2].strip() for m in _REFDEF.finditer(text) if local(m[2])}

    def inline(m):
        name = (m[3] or m[2]).strip().casefold()
        return f"{m[1]}({refs[name]})" if name in refs else m[0]

    if refs:
        text = _REFUSE.sub(inline, text)
        text = _REFDEF.sub(lambda m: "" if m[1].strip().casefold() in refs else m[0], text)
    text = _HTML_IMAGE.sub(lambda m: f"![]({m[1]})" if local(m[1]) else m[0], text)
    return _HTML_LINK.sub(lambda m: f"[{m[2]}]({m[1]})" if local(m[1]) else m[0], text)


_FENCE = re.compile(r"^(\x60{3,}|~{3,})")
_LITERAL = re.compile(r"(?<!\x60)(\x60+)(?!\x60)(.+?)(?<!\x60)\1(?!\x60)")
_NEGATIVE = re.compile(
    r"(?i)勿发|不(?:要|会|是|用|必|能|可)?(?:发送?|交付|分享|回传|上传)|禁止(?:发送?|回传|上传)|\bdo not (?:send|upload)\b"
)


def _code_lines(text):
    fence = ""
    for line in text.splitlines():
        stripped = line.lstrip()
        if fence:
            if stripped.startswith(fence) and not stripped[len(fence) :].strip(fence[0] + " \t"):
                fence = ""
            continue
        opening = _FENCE.match(stripped)
        if opening:
            fence = opening[1]
            continue
        if not line.startswith(("    ", "\t")):
            yield line


def _literal(match):
    # An explicitly labelled path such as "附件：\x60report.pdf\x60" is common.
    # Do not interpret markup, example commands or directives inside a code span.
    if (
        _EXPLICIT.search(match.string[: match.start()])
        and local(match[2])
        and not re.search(r"\[|\]|\{|\}|[<>]|\x60|[=;]", match[2])
    ):
        return "「" + match[2] + "」"
    return " "


def outputs(text):
    """Use only explicit links, output citations or separate delivery lines."""
    # Ignore code *before* resolving reference links, so a sample definition
    # inside a fenced block cannot supply the target for a real link.
    prose = "\n".join(_LITERAL.sub(_literal, line) for line in _code_lines(plain_qq(text)))
    for line in _inline(prose).splitlines():
        if _NEGATIVE.search(line) or re.match(
            r"(?i)^\s*(?:[-*•]\s*)?(?:示例|例子|举例|代码示例|example|sample)\s*[:：]", line
        ):
            continue
        for m in _CITE.finditer(line):
            data = attr(m[1])
            if (
                data.get("purpose") == "output"
                and data.get("path")
                and not _INPUT.search(line[: m.start()])
            ):
                yield data["path"]
        line = _CITE.sub(" ", line)
        for m in _MD.finditer(line):
            before = re.split(
                r"[，；。、！？，:：]|\]\([^)]*\)",
                line[max(0, m.start() - 150) : m.start()].rstrip(" ：:"),
            )[-1].strip()
            if local(m[2]) and not _INPUT.search(m[1]) and not _INPUT.search(before[-22:]):
                yield m[2]
        # Neither a link label nor a URL is a second file.
        line = _WEB.sub(" ", _MD.sub(" ", line)).strip().strip("-*• ").strip()
        if (
            not line
            or _INPUT.search(line)
            or re.search(r"(?:^|\s)(?:cd|cp|mv|cat|copy|type|python|pwsh|open|start|git)\s", line, re.I)
        ):
            continue
        if re.search(r"(?:^|\s)(?:[a-zA-Z_]\w*)\s*=|[();{}]", line) and not _EXPLICIT.search(line):
            continue
        value = line.rstrip("。")
        quoted = _QUOTE.fullmatch(value)
        if quoted:
            value = quoted[2]
        if (
            (_ABS.match(value) and local(value))
            or _REL.fullmatch(value)
            or (
                _PLAIN_FILE.fullmatch(value)
                and (quoted or not re.search(r"[\s：，。；、「」“”]", value))
            )
        ):
            yield value
            continue
        if _EXPLICIT.search(line):
            for m in _QUOTE.finditer(line):
                if local(m[2]):
                    yield m[2]
            rest = _QUOTE.sub(" ", line)
            for m in _LOOSE.finditer(rest):
                yield m[0]
            simple = re.split(r"[:：]\s*", rest, maxsplit=1)
            if len(simple) == 2 and (_PLAIN_FILE.fullmatch(simple[1]) or _REL.fullmatch(simple[1])):
                yield simple[1]


def _clean_label(raw):
    label = raw.strip()
    if not label or _ABS.search(label) or "/" in label or "\\" in label or _UNSAFE_NAME.search(label):
        return ""
    label = re.sub(
        r"^(?:(?:点击|点此|点开|查看|打开|获取|下载|预览|访问|这里|此处|原图|直达|链接|附件|原件|读取|领取|去看|取回)\s*)+",
        "",
        label,
    ).strip(" ·：:-")
    if re.fullmatch(
        r"(?i)pdf|word|pptx?|docx?|excel|xlsx?|zip|png|jpg|txt|file|here|open|download|image|link|报告文件",
        label,
    ):
        return ""
    return label


def _placeholder(value):
    return filename(value) or "本机目录"


def present(text, notes=()):
    body = clean(text)
    if (_ABS.search(text) or notes) and re.search(r"(?:发送?|传)(?:到|至|给)", text):
        # A generated reply cannot know whether QQ has already accepted the file.
        body = re.sub(
            r"(?m)(?:我)?(?:已经|已)?(?:把|将)[ \t]*([^，。\n]{1,155}?)[ \t]*(?:发送?|传)(?:到|至|给)(?:你(?:的)?)?[ \t]*(?:手机|QQ)(?:上)?[。]?",
            r"\1",
            body,
        )
        body = re.sub(
            r"(?m)(?:这个文档|文件|附件|成品|图片|文档|报告)?(?:已经|已)(?:成功)?(?:发送?|传)(?:到|至|给)(?:你(?:的)?)?[ \t]*(?:QQ|手机)(?:上)?[ ：:。]*",
            "",
            body,
        )
    if not notes:
        return body
    # A file-only link needs just one explanation, never a second empty label.
    names = {v.split(" 未发送，", 1)[0] for v in notes}
    lines = []
    for line in body.split("\n"):
        label = re.sub(r"^(?:附件|成品|输出文件|下载文件|文件)[：:]\s*", "", line.strip("-* \t"))
        if label.strip("\x60「」。，") not in names:
            lines.append(line)
    return "\n".join(filter(None, ["\n".join(lines).strip("\n"), *notes]))


def clean(text):
    """Format a phone copy only. Never use the result for file selection."""
    if not text:
        return ""
    saved = []

    def hold(value):
        saved.append(value)
        return "\x01" + str(len(saved) - 1) + "\x02"

    def url(m):
        v = m[0]
        # The link text stays readable even when its bearer parameters cannot travel.
        if _URL_SECRET.search(unquote(v)) or _CRED.search(v) or _PROTECTED_FILE.search(unquote(v)):
            trail = v[len(v.rstrip(")】]。.,;")) :]
            return hold("受保护的链接" + trail)
        return hold(v)

    def link(m):
        label, ref = m[1], m[2]
        if not local(ref):
            return m[0]
        name = filename(ref)
        label = _clean_label(label)
        return label or name or "本机文件"

    def cite(m):
        a = attr(m[1])
        return filename(a.get("path", "")) if a.get("purpose") == "output" else ""

    def quote(m):
        v = m[2]
        if _ABS.match(v) or _REL.fullmatch(v):
            return m[1] + _placeholder(v) + m[3]
        return m[0]

    text = text.replace("\x01", "\\u0001").replace("\x02", "\\u0002")
    text = _CITE.sub(cite, _inline(plain_qq(text)))
    text = _MD.sub(link, text)
    text = _WEB.sub(url, text)
    text = _CRED.sub("（凭据已隐藏）", text)
    text = _COOKIE.sub("（凭据已隐藏）", text)
    text = _ASSIGN.sub("（凭据已隐藏）", text)
    text = _CONTACT.sub("（个人信息已隐藏）", text)
    text = _PROMPT_SECRET.sub("在原客户端完成验证", text)
    text = _ENCODED.sub(lambda m: _placeholder(m[0]), text)
    text = _QUOTE.sub(quote, text)
    text = _LOOSE.sub(lambda m: _placeholder(m[0]), text)
    text = _REL.sub(lambda m: _placeholder(m[0]), text)
    text = _PROTECTED_FILE.sub("受保护的文件", text)
    # Drop orphaned path-only instructions. Preserve other lines and code indent.
    text = re.sub(
        r"(?m)^[ \t]*(?:[-*•]\s*)?(?:(?:输出|保存|项目|工作|本地|文件|所在|成品|结果|下载)*(?:目录|路径|位置|文件夹)[：: \t]*)?[\x60「“]?本机目录[\x60」”]?[。.]?[ \t]*(?:\n|$)",
        "",
        text,
    )
    text = re.sub(
        r"(?m)^([ \t]*)(?:[^\s\n]{1,5}已)?(?:保存至|保存到|保存在|输出至|存放在|放在|输出目录为|已保存到|已存放在|文件路径为)\s*本机目录[。.]?[ \t]*(?:\n|$)",
        "",
        text,
    )
    text = re.sub(
        r"(?m)^([ \t]*(?:[-*•][ \t]*)?)(?:本地|文件|下载|保存|输出|附件)*路径[：:][ \t]*", r"\1", text
    )
    text = re.sub(r"\x01(\d+)\x02", lambda m: saved[int(m[1])], text)
    return text.strip("\n")
