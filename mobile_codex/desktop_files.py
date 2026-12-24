"""Private desktop deliverables. Source paths stay in the local pending queue."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from bridge_config import JOBS, STATE

if __package__:
    from . import artifacts
else:
    import artifacts

_CITE = re.compile(r':{0,2}codex-file-citation\{([^}\r\n]*)\}')
_SKIP = re.compile(r'(?i)(?:^|[._ -])(?:node_modules|\.git|venv|dist|cache|fixtures?|tests?|'
                   r'license|changelog|examples?|samples?|dependencies|history|transcript|'
                   r'security)(?:[._ -]|$)|mobile[-_]codex|[\\/:<>?*"\x00-\x1f]')
_ORDER = ((".pdf",), (".docx", ".pptx", ".xlsx", ".ods", ".odt", ".odp"),
          (".png", ".jpg", ".jpeg", ".webp", ".gif"), (".md", ".txt"),
          (".csv", ".tsv"), (".mp4", ".mp3", ".wav"))


def _targets(text):
    for match in _CITE.finditer(text):
        attrs = dict(re.findall(r'(\w+)="([^"]+)"', match[1]))
        if attrs.get("purpose") == "output":
            yield attrs.get("path", "").replace("\\", "/")
    yield from artifacts._mentions(_CITE.sub("", text))


def _fingerprint(root, path, born, end):
    parts = path.relative_to(root).parts
    if (not root.is_absolute() or not root.name or root == Path.home()
            or any(path.is_relative_to(folder) for folder in (JOBS, STATE))
            or str(root).startswith(("//", "\\\\")) or ".." in root.parts
            or not 1 <= len(parts) <= 12 or not artifacts._name_ok(path.name)
            or any(not p or p.strip(" .") != p or p.startswith(("~", "$"))
                   or _SKIP.search(p) or artifacts.BLOCK.search(p) for p in parts)):
        raise ValueError("untrusted source")
    artifacts._checked(root, True)
    for folder in path.relative_to(root).parents:
        if folder.parts:
            artifacts._checked(root / folder, True)
    info = artifacts._checked(path)
    created = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
    if not (born <= created <= end and born <= info.st_mtime_ns <= end):
        raise ValueError("outside turn")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, created]


def select(cwd, final, start, finish):
    """Only consider files explicitly referenced by this turn's final answer."""
    if not (cwd and isinstance(final, str) and start and finish
            and math.isfinite(start) and math.isfinite(finish) and 0 < start <= finish):
        return []
    root = Path(cwd)
    born, end = int(start * 1e9), int(finish * 1e9) + 999999
    choices = {}
    for token in _targets(final[:80000]):
        if not token or len(token) > 512 or "//" in token or "\x00" in token:
            continue
        if re.match(r"^/[A-Za-z]:/", token):
            token = token[1:]
        target = Path(token)
        if target.anchor and not target.is_absolute():
            continue
        path = root / target
        ext = path.suffix.lower()
        if ext not in artifacts.FORMATS or path in choices:
            continue
        try:
            fp = _fingerprint(root, path, born, end)
        except (ValueError, OSError, RuntimeError):
            continue
        rank = next((i for i, exts in enumerate(_ORDER) if ext in exts), len(_ORDER))
        choices[path] = (rank, dict(root=str(root), path=str(path), born=born, end=end, fp=fp))
    picked = {}
    for _, item in sorted(choices.values(), key=lambda pair: pair[0]):
        picked.setdefault(Path(item["path"]).stem.casefold(), item)
    return list(picked.values())[:2]


def _transfer(item):
    path = Path(item["path"])
    fp = _fingerprint(Path(item["root"]), path, item["born"], item["end"])
    if fp != item["fp"]:
        raise ValueError("source changed")
    return artifacts._stage(path, item["born"], item["end"], expected_stat=fp, plain=True,
                            tag=item.get("tag",""))


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS pending_files(
        event TEXT PRIMARY KEY, parent TEXT, thread TEXT, after_event TEXT,
        source TEXT, attempts INTEGER, due REAL, created REAL)""")


def schedule(db, parent, thread, last, items, now):
    for item in items[:2]:
        if re.fullmatch(r"[0-9a-f]{64}", parent):
            item = dict(item, tag="桌面 " + parent[:5].upper())
        token = hashlib.sha256(f"{parent}/file/{item['path']}".encode()).hexdigest()
        db.execute("""INSERT OR IGNORE INTO pending_files
            SELECT ?,?,?,?,?,0,?,? WHERE NOT EXISTS (SELECT 1 FROM settled WHERE event=?)
            AND NOT EXISTS (SELECT 1 FROM outgoing WHERE event=?)""",
            (token, parent, thread, last, json.dumps(item), now, now, token, token))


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
                    if isinstance(error, (subprocess.SubprocessError, ConnectionError, TimeoutError)) and attempt < 4:
                        db.execute("UPDATE pending_files SET attempts=?,due=? WHERE event=?",
                                   (attempt, now + 30 * 3**(attempt-1), token))
                        log("file retry " + token[:8])
                        self.active = None
                        return
                    db.execute("INSERT OR IGNORE INTO settled VALUES(?, 'file', 'skipped', ?)", (token, now))
                    log("file skipped " + type(error).__name__ + " " + token[:8])
                else:
                    msg = dict(type="file", thread=row["thread"], event=token,
                               parent=row["parent"], artifact=receipt)
                    db.execute("INSERT OR IGNORE INTO outgoing VALUES(?,?,?,?)",
                               (token, json.dumps(msg), now, now))
                db.execute("DELETE FROM pending_files WHERE event=?", (token,))
            self.active = None
        with db:
            db.execute("""DELETE FROM pending_files WHERE created<? OR EXISTS(
                SELECT 1 FROM settled s WHERE s.event IN (parent,after_event) AND s.delivery!='sent')""",
                (now-86400,))
        row = db.execute("""SELECT p.* FROM pending_files p
            JOIN settled first ON p.parent=first.event AND first.delivery='sent'
            JOIN settled last ON p.after_event=last.event AND last.delivery='sent'
            WHERE p.due<=? ORDER BY p.rowid LIMIT 1""", (now,)).fetchone()
        if row:
            self.active = (row, self.pool.submit(_transfer, json.loads(row["source"])))
