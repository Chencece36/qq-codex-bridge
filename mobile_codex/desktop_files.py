"""Private desktop deliverables. Source paths stay in the local pending queue."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from bridge_config import JOBS, STATE, CODEX_HOME

if __package__:
    from . import artifacts, desktop_media, desktop_phone
else:
    import artifacts, desktop_media, desktop_phone

_SKIP = re.compile(
    r"(?i)(?:^|[._ -])(?:node_modules|\.git|venv|dist|cache|fixtures?|tests?|"
    r"license|changelog|examples?|samples?|dependencies|history|transcript|"
    r'security)(?:[._ -]|$)|mobile[-_]codex|[\\/:<>?*"\x00-\x1f]'
)


def _fingerprint(root, path, born, end):
    parts = path.relative_to(root).parts
    if (
        not root.is_absolute()
        or not root.name
        or root == Path.home()
        or any(path.is_relative_to(folder) for folder in (JOBS, STATE, CODEX_HOME))
        or str(root).startswith(("//", "\\\\"))
        or ".." in root.parts
        or not 1 <= len(parts) <= 12
        or not artifacts._name_ok(path.name)
        or any(
            not p
            or p.strip(" .") != p
            or p.startswith(("~", "$", "."))
            or _SKIP.search(p)
            or artifacts.BLOCK.search(p)
            for p in parts
        )
    ):
        raise ValueError("untrusted source")
    artifacts._checked(root, True)
    for folder in path.relative_to(root).parents:
        if folder.parts:
            artifacts._checked(root / folder, True)
    size = path.lstat().st_size
    if size > artifacts.LIMIT:
        raise ValueError("limit")
    if not size:
        raise ValueError("empty")
    info = artifacts._checked(path)
    created = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
    if not (born <= created <= end and born <= info.st_mtime_ns <= end):
        raise ValueError("outside turn")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, created]


_REASONS = {
    "missing": "找不到原件",
    "sandbox": "当前电脑无法读取这份沙盒原件",
    "outside": "文件不在本任务的项目内",
    "turn": "无法核实是本回合生成的成品",
    "scope": "该文件不在允许自动发送的范围内",
    "type": "此格式不支持自动发送",
    "limit": "文件超过 100 MiB",
    "empty": "文件为空",
    "read": "读取文件失败",
    "blocked": "本回合尚待处理，未自动发送附件",
}


def _reason(err):
    if isinstance(err, FileNotFoundError):
        return "missing"
    if isinstance(err, PermissionError):
        return "read"
    if str(err) == "outside turn":
        return "turn"
    if str(err) in ("limit", "empty"):
        return str(err)
    return "scope"


def _file(root, ref, born, end):
    if ref.lower().startswith("sandbox:") or re.match(r"(?i)^/mnt/data(?:/|$)", ref):
        return "sandbox"
    if not root or not born or not end:
        return "turn"
    if (
        not root.is_absolute()
        or not ref
        or len(ref) > 512
        or "\x00" in ref
        or ref.startswith(("//", "\\", "~", "$", "%"))
        or re.search(r"(?i)^[a-z]{2,}:", ref)
        or "//" in ref
        or ".." in Path(ref).parts
    ):
        return "outside"
    target = Path(ref)
    if target.anchor and not target.is_absolute():
        return "outside"
    path = root / target
    if not path.is_relative_to(root):
        return "outside"
    if path.suffix.lower() not in artifacts.FORMATS:
        return "type"
    try:
        fp = _fingerprint(root, path, born, end)
    except (ValueError, OSError, RuntimeError) as exc:
        return _reason(exc)
    return dict(root=str(root), path=str(path), born=born, end=end, fp=fp)


def plan(cwd, final, start, finish, *, complete=True):
    """Keep raw, authorized sources local. Only a name and reason can go on the wire."""
    if not isinstance(final, str) or not final.strip():
        return [], []
    born = end = None
    if (
        isinstance(start, (int, float))
        and isinstance(finish, (int, float))
        and math.isfinite(start)
        and math.isfinite(finish)
        and 0 < start <= finish < 1e12
    ):
        born, end = int(start * 1e9), int(finish * 1e9) + 999999
    root = Path(cwd) if cwd else None
    choices = {}
    failures = {}
    seen = set()
    for raw in desktop_phone.outputs(final):
        ref = desktop_phone.target(raw)
        if not ref or len(ref) > 2048 or "\x00" in ref:
            continue
        name = desktop_phone.filename(raw)
        if not name and not (
            re.search(r"\.[a-zA-Z][a-zA-Z0-9]{0,10}$", ref) and desktop_phone._UNSAFE_NAME.search(ref)
        ):
            continue
        marker = ref.replace("\\", "/").casefold()
        if marker in seen:
            continue
        seen.add(marker)
        name = name or "受保护的文件"
        result = _file(root, ref, born, end) if complete else "blocked"
        if isinstance(result, str):
            failures.setdefault(name.casefold(), (name, result))
            continue
        path = Path(result["path"])
        score = artifacts.delivery_priority(path)
        choices.setdefault(path, (score, result))
    picked = {}
    for path, (_, item) in sorted(choices.items(), key=lambda pair: pair[1][0]):
        name = desktop_phone.filename(path.name) or "受保护的文件"
        failures.pop(name.casefold(), None)
        picked.setdefault(path.stem.casefold(), item)
    notes = [f"{name} 未发送，{_REASONS[why]}。" for name, why in failures.values()]
    return list(picked.values()), notes


def select(cwd, final, start, finish):
    return plan(cwd, final, start, finish)[0]


def _transfer(item):
    path = Path(item["path"])
    fp = _fingerprint(Path(item["root"]), path, item["born"], item["end"])
    if fp != item["fp"]:
        raise ValueError("source changed")
    return artifacts._stage(
        path,
        item["born"],
        item["end"],
        expected_stat=fp,
        plain=True,
        tag=item.get("tag", ""),
        verify_copy=desktop_media.validate,
    )


def install(db):
    db.execute(
        """CREATE TABLE IF NOT EXISTS pending_files(
        event TEXT PRIMARY KEY, parent TEXT, thread TEXT, after_event TEXT,
        source TEXT, attempts INTEGER, due REAL, created REAL)"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS pending_by_parent ON pending_files(parent)")


def schedule(db, parent, thread, last, items, now):
    for item in items:
        if re.fullmatch(r"[0-9a-f]{64}", parent):
            item = dict(item, tag="桌面 " + parent[:5].upper())
        token = hashlib.sha256(f"{parent}/file/{item['path']}".encode()).hexdigest()
        db.execute(
            """INSERT OR IGNORE INTO pending_files
            SELECT ?,?,?,?,?,0,?,? WHERE NOT EXISTS (SELECT 1 FROM settled WHERE event=?)
            AND NOT EXISTS (SELECT 1 FROM outgoing WHERE event=?)""",
            (token, parent, thread, last, json.dumps(item), now, now, token, token),
        )


_STAGE_ERRORS = {
    "outside turn": "文件的修改时间与任务不符",
    "outside job lifetime": "文件的修改时间与任务不符",
    "unexpected artifact": "文件为空、超过 100 MiB 或不是独立的普通文件",
    "source changed": "生成后文件已变化",
    "file changed": "上传前文件已变化",
    "file replaced before staging": "上传前文件已被替换",
    "file replaced": "上传前文件已被替换",
    "incomplete or protected file": "文件不完整或含受保护的凭据",
    "unexpected staging response": "上传校验值或文件名不一致",
    "staging helper missing or redirected": "上传组件校验失败",
    "invalid file name": "文件名不符合发送要求",
    "untrusted source": "无法核实文件属于本任务",
    "limit": "文件超过 100 MiB",
    "empty": "文件为空",
}


def _stage_reason(error):
    if isinstance(error, desktop_media.Invalid):
        return desktop_media.REASONS.get(error.code, "文件校验失败")
    if isinstance(error, FileNotFoundError):
        return "读取原件时文件已不存在"
    if isinstance(error, PermissionError):
        return "读取文件的权限不足"
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        return "向中继上传超时"
    if isinstance(error, (subprocess.SubprocessError, ConnectionError)):
        return "未能向中继上传完整文件"
    if isinstance(error, OSError):
        return "读取或复制原件失败"
    return _STAGE_ERRORS.get(str(error), "未通过发送前的文件校验")


def _explain(db, row, reason, now, uncertain=False):
    # This event has no authority to launch work. One stable status per file.
    source = json.loads(row["source"])
    name = desktop_phone.filename(Path(source["path"]).name) or "附件"
    tag = source.get("tag", "桌面")
    state = "发送状态未确认" if uncertain else "未发送"
    text = f"【{tag}】{name} {state}，{reason}。"
    event = hashlib.sha256((row["event"] + "/notice").encode()).hexdigest()
    msg = dict(type="done", event=event, thread=row["thread"], text=text)
    db.execute(
        """INSERT OR IGNORE INTO outgoing SELECT ?,?,?,?
                  WHERE NOT EXISTS (SELECT 1 FROM settled WHERE event=?)""",
        (event, json.dumps(msg), now, now, event),
    )


def finish(db, event, delivery, reply, now):
    # During poll the outgoing request no longer contains the artifact. The
    # private local row survives a restart until the receipt is terminal.
    row = db.execute("SELECT * FROM pending_files WHERE event=?", (event,)).fetchone()
    if not row:
        return
    if delivery != "sent":
        error = reply.get("error", "")
        reason = {
            "invalid_artifact": "中继未通过文件校验",
            "duplicate_artifact": "同一份文件已提交，已去重",
        }.get(error)
        if delivery == "unknown":
            reason = "没有收到确定回执，未自动重发"
        if delivery == "failed":
            reason = "中继或 QQ 返回文件发送失败"
        # A failure of the binding, parent or recipient must not open a new route.
        if reason:
            _explain(db, row, reason, now, delivery == "unknown")
    db.execute("DELETE FROM pending_files WHERE event=?", (event,))


class Transfers:
    """A single background uploader. Only the monitor thread writes to SQLite."""

    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="deliverable")
        self.active = None

    def tick(self, db, log, now=None):
        now = time.time() if now is None else now
        if self.active:
            row, future = self.active
            if not future.done():
                return
            token = row["event"]
            with db:
                try:
                    receipt = future.result()
                except Exception as error:
                    attempt = row["attempts"] + 1
                    if (
                        isinstance(error, (subprocess.SubprocessError, ConnectionError, TimeoutError))
                        and attempt < 4
                    ):
                        db.execute(
                            "UPDATE pending_files SET attempts=?,due=? WHERE event=?",
                            (attempt, now + 30 * 3 ** (attempt - 1), token),
                        )
                        log("file retry " + token[:8])
                        self.active = None
                        return
                    db.execute(
                        "INSERT OR IGNORE INTO settled VALUES(?, 'file', 'skipped', ?)", (token, now)
                    )
                    _explain(db, row, _stage_reason(error), now)
                    db.execute("DELETE FROM pending_files WHERE event=?", (token,))
                    log("file skipped " + type(error).__name__ + " " + token[:8])
                else:
                    msg = dict(
                        type="file",
                        thread=row["thread"],
                        event=token,
                        parent=row["parent"],
                        artifact=receipt,
                    )
                    db.execute(
                        "INSERT OR IGNORE INTO outgoing VALUES(?,?,?,?)", (token, json.dumps(msg), now, now)
                    )
            self.active = None
        with db:
            db.execute(
                """DELETE FROM pending_files WHERE
                (created<? AND event NOT IN (SELECT event FROM outgoing)) OR EXISTS(
                SELECT 1 FROM settled s WHERE s.event IN (parent,after_event) AND s.delivery!='sent')""",
                (now - 86400,),
            )
        row = db.execute(
            """SELECT p.* FROM pending_files p
            JOIN settled first ON p.parent=first.event AND first.delivery='sent'
            JOIN settled last ON p.after_event=last.event AND last.delivery='sent'
            WHERE p.due<=? AND NOT EXISTS(SELECT 1 FROM outgoing o WHERE o.event=p.event)
            AND NOT EXISTS(SELECT 1 FROM pending_files older
                           WHERE older.parent=p.parent AND older.rowid<p.rowid)
            ORDER BY p.rowid LIMIT 1""",
            (now,),
        ).fetchone()
        if row:
            self.active = (row, self.pool.submit(_transfer, json.loads(row["source"])))
