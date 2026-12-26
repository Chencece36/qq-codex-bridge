"""Return explicitly named finished documents via the existing private QQ transport."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unicodedata

from bridge_config import ANSWER, JOBS as ROOT, REPO
LIMIT = 100 * 1024**2
FORMATS = {".docx", ".xlsx", ".pptx", ".pdf", ".odt", ".ods", ".odp", ".png",
           ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".mp3", ".wav", ".txt",
           ".md", ".csv", ".tsv"}
FOLDERS = {"成品", "交付", "交付物", "结果", "输出", "成果", "output", "outputs",
           "final", "deliverables", "result", "results"}
BLOCK = re.compile(
    r"密码|口令|秘钥|密钥|凭据|凭证|授权码|验证码|机密|保密|隐私|敏感|登录|令牌|个人信息|"
    r"原始|输入|材料|草稿|中间|临时|备份|日志|预览|样本|源码|代码|配置|调试|"
    r"secret|passw|passwd|credential|private|token|cookie|auth|login|session|api[-_ ]?key|"
    r"id_(?:rsa|ed25519)|ssh|\.env|\.pem|\.pfx|\.key|"
    r"(?:^|[._ -])(?:readme|agents|skill|tmp|temp|logs?|trace|debug|draft|backup|"
    r"input|source|raw|config|settings|manifest|preview|test|intermediate)(?:[._ -]|$)", re.I)
SECRET = re.compile(
    rb"-----BEGIN [\w ]*PRIVATE KEY-----|(?i:(?:api[-_ ]?key|access[-_ ]?token|"
    rb"password|client[-_ ]?secret|authorization)[\"']?\s*[:=]\s*\S)|"
    rb"\b(?:sk-[\w-]{20,}|gh[pousr]_[\w]{20,}|AKIA[A-Z0-9]{16})\b")
UNSAFE = (getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
          | getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 4)
          | getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 2))


_ORDER = (
    (".pdf",),
    (".png", ".jpg", ".jpeg", ".gif", ".webp"),
    (".docx", ".pptx", ".xlsx", ".ods", ".odt", ".odp"),
    (".md", ".txt"),
    (".csv", ".tsv"),
    (".mp4", ".mp3", ".wav"),
)


def delivery_priority(path):
    """Choose a single mobile version per basename, independent of link order."""
    return next((n for n, exts in enumerate(_ORDER) if path.suffix.lower() in exts), len(_ORDER))


def _name_ok(name):
    return (isinstance(name, str) and 0 < len(name.encode(errors="replace")) <= 180
            and name.strip(" .") == name and name.casefold() != ANSWER.casefold()
            and Path(name).suffix.lower() in FORMATS and not name.startswith(("~", "$"))
            and not any(c in '/\\:*?"<>|' or unicodedata.category(c).startswith("C") for c in name)
            and not BLOCK.search(unicodedata.normalize("NFKC", name)))


def _candidates(work, answer):
    from desktop_phone import outputs, target

    seen = set()
    for source in outputs(answer):
        token = target(source).replace("\\", "/")
        if not token or len(token) > 512 or ".." in token.split("/") or "//" in token:
            continue
        p = Path(token)
        if p.is_absolute():
            if not p.is_relative_to(work):
                continue
            p = p.relative_to(work)
        if (p.anchor or not 1 <= len(p.parts) <= 2 or not _name_ok(p.name)
                or (len(p.parts) == 2 and p.parts[0].casefold() not in FOLDERS)):
            continue
        if p not in seen:
            seen.add(p)
            yield work / p


def _checked(path, directory=False):
    info = path.lstat()
    if getattr(info, "st_file_attributes", 0) & UNSAFE or path.resolve(strict=True) != path.absolute():
        raise ValueError("redirected or hidden path")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("not a directory")
    elif not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= LIMIT):
        raise ValueError("unexpected artifact")
    return info


def _validate(item):
    if not (isinstance(item, dict) and set(item) == {"upload_id", "filename", "size", "sha256"}
            and _name_ok(item["filename"]) and type(item["size"]) is int and 0 < item["size"] <= LIMIT
            and isinstance(item["upload_id"], str) and re.fullmatch("[0-9a-f]{40}", item["upload_id"])
            and isinstance(item["sha256"], str) and re.fullmatch("[0-9a-f]{64}", item["sha256"])):
        raise ValueError("invalid attachment receipt")


def _upload(path):
    script = REPO / "stage_qq_windows.py"
    if not script.is_file() or script.resolve() != script:
        raise ValueError("staging helper missing or redirected")
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    result = subprocess.run(
        [str(python), "-I", "-B", str(script), str(path)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        cwd=str(script.parent),
        check=True, timeout=2150, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return json.loads(result.stdout)


def _stage(path, born, end, *, expected_stat=None, plain=False, tag="", verify_copy=None):
    _checked(path.parent, directory=True)
    info = _checked(path)
    if expected_stat is not None and expected_stat != [
            info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            getattr(info, "st_birthtime_ns", info.st_ctime_ns)]:
        raise ValueError("file replaced before staging")
    if not (born <= info.st_mtime_ns <= end and getattr(info, "st_birthtime_ns", born) >= born):
        raise ValueError("outside job lifetime")
    # Copy from the checked file handle so a path replacement cannot redirect SSH.
    # The standalone desktop collector need not have a mobile job workspace.
    with tempfile.TemporaryDirectory(prefix="qq-codex-upload-") as staging:
        _checked(Path(staging), directory=True)
        name = path.with_suffix(".txt").name if plain and path.suffix.lower() == ".md" else path.name
        if tag:
            from task_labels import attachment_name
            name = attachment_name(name, tag)
        if not _name_ok(name):
            raise ValueError("invalid file name")
        copy = Path(staging) / name
        sha = hashlib.sha256()
        remaining = info.st_size
        tail = b""
        with path.open("rb") as src, copy.open("xb") as dst:
            if not os.path.samestat(info, os.fstat(src.fileno())):
                raise ValueError("file replaced")
            while remaining:
                chunk = src.read(min(remaining, 1024**2))
                if not chunk or SECRET.search(tail + chunk):
                    raise ValueError("incomplete or protected file")
                tail = chunk[-192:]
                sha.update(chunk)
                dst.write(chunk)
                remaining -= len(chunk)
            after = os.fstat(src.fileno())
            if (info.st_mtime_ns != after.st_mtime_ns or after.st_size != info.st_size
                    or not os.path.samestat(info, _checked(path))):
                raise ValueError("file changed")
        if verify_copy:
            verify_copy(copy, sha.hexdigest())
        receipt = _upload(copy)
        expected = dict(upload_id=receipt["upload_id"], filename=copy.name,
                        sha256=sha.hexdigest(), size=info.st_size)
        _validate(expected)
        if receipt.get("complete") is not True or any(receipt.get(k) != v for k, v in expected.items()):
            raise ValueError("unexpected staging response")
        return expected


def stage_results(jid: str, ok: bool, answer: str, *, labeled=False, verify_copy=None, on_error=None) -> list[dict]:
    """Best effort. Missing files or a transport error must not discard the text answer."""
    if (ok is not True or not isinstance(jid, str) or not re.fullmatch("[0-9A-F]{6}", jid)
            or not isinstance(answer, str) or not answer.strip()):
        return []
    work = ROOT / jid
    try:
        _checked(ROOT, directory=True)
        job = _checked(work, directory=True)
        # runner creates a fresh directory and writes this receipt last with exclusive creation.
        marker = work / ANSWER
        final = _checked(marker)
        expected = (answer + "\n").replace("\n", os.linesep).encode("utf-8")
        if final.st_size > 2**20 or final.st_size != len(expected) or marker.read_bytes() != expected:
            return []
    except (OSError, RuntimeError, ValueError):
        return []
    results = []
    groups = {}
    for path in _candidates(work, answer):
        groups.setdefault(path.stem.casefold(), []).append(path)
    for variants in groups.values():
        first_failure = None
        for path in sorted(variants, key=delivery_priority):
            try:
                item = _stage(path, getattr(job, "st_birthtime_ns", 0), final.st_mtime_ns,
                              tag="手机 "+jid if labeled else "", verify_copy=verify_copy)
            except (KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                if first_failure is None:
                    first_failure = (path.name, exc)
                continue
            results.append(item)
            break
        else:
            if on_error and first_failure:
                on_error(*first_failure)
    return results


def bubble(item: dict, home: Path) -> dict:
    """Resolve a verified opaque upload into one native file. No URL or remote path input."""
    _validate(item)
    for library in ("qq-mcp", "qq-muse-relay"):
        folder = str(REPO / library)
        if folder not in sys.path:
            sys.path.insert(0, folder)
    import qq_transfer as qt
    out = home / "outbox-media"
    with qt.locked(out) as storage:
        meta = qt.meta(storage, item["upload_id"])
        if not meta.get("complete") or any(meta.get(k) != v for k, v in item.items()):
            raise ValueError("attachment mismatch")
    return qt.prepare(out, {"kind": "file", "delivery": "native", "upload_id": item["upload_id"],
                            "filename": item["filename"]}, None, allow_path=False)
