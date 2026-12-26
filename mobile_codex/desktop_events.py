"""Read new events from direct Codex sessions. No transport or transcript storage.

One Reader owns its state directory. poll() establishes an EOF baseline on first
use, then returns new records, including after a restart. All times are Unix
seconds. Questions have call_id and an ordered list of {title, options}. Answer
and cancellation events have a zero-based idx for each settled question. Never
offer remote input for sensitive=True. Receipt of an async call is not a reply.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from bridge_config import CODEX_HOME, JOBS, attachments_enabled
import time

if __package__:
    from . import desktop_files
    from .desktop_text import render
else:
    import desktop_files
    from desktop_text import render


_MAX_LINE = 4 * 1024 * 1024
_ID = re.compile(r"[a-zA-Z0-9_.:-]{1,160}")
_PRIVATE = re.compile(
    r"密码|口令|凭据|验证码|私钥|密钥|秘钥|身份证|银行卡|令牌|机密|保密|隐私|"
    r"\b(?:password|passphrase|passwd|bearer|cookie|authorization|credential|"
    r"private.key|api[_ -]?key|[a-z_]*token|secret|otp|mfa)\b|"
    r"(?:sk-|gh[pousr]_|github_pat_|AKIA)[\w-]{8,}|[a-z0-9_-]{40,}|"
    r"(?<!\d)1[3-9]\d{9}(?!\d)|(?<!\d)\d{15,19}(?!\d)|[\w.+-]{1,64}@[\w.-]{1,255}\.[a-z]{2,}|"
    r"[\u202a-\u202e\u2066-\u2069]|[\\/](?:\.ssh|\.env|id_(?:rsa|ed25519)|auth\.json)\b", re.I)
_BLOCKED = re.compile(
    r"无法继续|暂时无法完成|当前卡在|(?<!未)(?<!没有)(?<!不再)被阻塞|因.{1,40}(?:无法|未能)(?:执行|完成)|"
    r"(?:^|[，,：:；;])\s*(?:【需要回答】|"
    r"(?:现在|目前|这里|接下来|最后)?(?:我|这一步|下一步|本次任务|当前任务|任务)?"
    r"(?:还|仍|仍然|正在)?(?:请(?:你|您)?|需要(?:你|您)|等待(?:你|您)|麻烦(?:你|您))"
    r"(?:先|在(?:电脑上|原界面|手机上|网页上|客户端|浏览器中)|手动|重新|再|帮我|直接|继续|完成){0,3}"
    r"(?:提供|补充|确认|批准|授权|允许|登录|登陆|扫码|验证|上传|选择|回复|回答|"
    r"接管|点击|打开|指定|发给我|把.{1,30}(?:发给我|上传)|告诉我|操作|解锁)|"
    r"(?:需要|必须|只能由)(?:你|您|本人).{0,24}(?:才能继续|后再继续|后我再继续)|"
    r"(?:please|i need you to) (?:provide|confirm|approve|upload|sign in|choose|select|take over)\b)", re.I)
_OPTIONAL = re.compile(
    r"如果|如需|若(?:你|您)?(?:需|想)|有需要|可以选择|也可以|按需|if you(?:'d| would)? (?:want|like)|"
    r"^(?:示例|举例|样例|例如|比如|使用说明|说明|提示文案|消息模板|演示文案|example)\s*[：:,，]|"
    r"(?:例如|比如|示例|文案|模板|引用|提示语|提示词|提示消息|匹配规则)\s*[：:]|"
    r"(?:需要你|等待你|无法继续|被阻塞).{0,25}(?:时[，,]|时会|的情况下|的话[，,]|的场景|的提示)|"
    r"(?:之前|此前|原先|曾经).{0,20}(?:无法继续|被阻塞)|(?:问题|故障)(?:已|已经)(?:解决|修复)", re.I)
_QUOTED = re.compile(
    r"\x60+[^\x60]*\x60+|“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|"
    r'"[^"]*"|(?<!\w)\x27[^\x27]*\x27(?!\w)|!?\[[^\]]*\]\([^)]*\)')
_REPLY = re.compile(r"\s*<send_user_message_question_reply>\s*(.*?)\s*</send_user_message_question_reply>\s*", re.S)
_ASK = {"request_user_input_async", "request_user_input", "ask_user_question", "askuserquestion"}
_CANCEL = {"cancelled", "canceled", "aborted", "dismissed", "expired", "interrupted"}


def _decode(value):
    if isinstance(value, (bytes, str)):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return None
    return value


def _epoch(value):
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        if isinstance(value, (int, float)) and math.isfinite(value):
            return value / 1000 if value > 1e11 else float(value)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _identifier(value):
    return value if isinstance(value, str) and _ID.fullmatch(value) and not _PRIVATE.search(value) else ""


def _call_id(value):
    # Random hex can contain a run of digits that resembles private data.
    # This exception applies only to structured Desktop tool identifiers.
    if isinstance(value, str) and re.fullmatch(r"call_[0-9a-f]{32}", value):
        return value
    return _identifier(value)


def _header(stream):
    stream.seek(0)
    raw = stream.readline(_MAX_LINE)
    if not raw.endswith(b"\n"):
        return None
    record = _decode(raw)
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return {}
    meta = record.get("payload")
    if not isinstance(meta, dict):
        return {}
    sid = _identifier(meta.get("session_id") or meta.get("id"))
    cwd = str(meta.get("cwd") or "")
    source = meta.get("source")
    if cwd and Path(cwd).is_relative_to(JOBS):
        return {}
    # Subagents can contain an entire second, apparently valid parent header.
    if (not sid or source not in ("vscode", "cli", "desktop")
            or meta.get("thread_source") not in (None, "user")
            or meta.get("originator") not in (None, "Codex Desktop", "codex_cli_rs",
                                               "codex_vscode", "codex_cli", "codex_desktop")
            or any(meta.get(k) for k in ("parent_thread_id", "agent_path", "automation_id",
                                          "agent_nickname", "subagent_history_start_ordinal"))
            or re.search(r"(?:^|[\\/])(?:\.codex[\\/]automations)(?:[\\/]|$)", cwd, re.I)):
        return {}
    return {"session_id": sid, "cwd": "" if _PRIVATE.search(cwd) else cwd}


def _turn(p):
    attribution = p.get("turn_attribution")
    if isinstance(attribution, dict):
        trigger = str(attribution.get("turn_trigger", "")).lower()
        if (attribution.get("initiating_agent_path") or
                re.search(r"automat|schedul|cron|subagent|background|heartbeat|hook", trigger)):
            return ""
    return _identifier(p.get("turn_id") or p.get("root_turn_id"))


def _backwards(stream, end):
    """Bound memory even when a tool result is a multi-megabyte inline image."""
    carry = b""
    while end:
        size = min(end, 256 * 1024)
        end -= size
        stream.seek(end)
        parts = (stream.read(size) + carry).split(b"\n")
        carry = parts.pop(0) if end else b""
        if len(carry) > _MAX_LINE:
            carry = b""
        yield from reversed(parts)


def _previous_turn(stream, end):
    """On the first append only, find a live turn ID. Never emit old data."""
    for line in _backwards(stream, end):
        if b'"event_msg"' not in line or not any(t in line for t in
                (b'"task_started"', b'"task_complete"', b'"turn_aborted"', b'"error"')):
            continue
        rec = _decode(line)
        if not isinstance(rec, dict) or rec.get("type") != "event_msg":
            continue
        p = rec.get("payload")
        if isinstance(p, dict):
            if p.get("type") == "task_started":
                return _turn(p)
            if p.get("type") in ("task_complete", "turn_aborted", "error"):
                break
    return ""


def _summary(text):
    """A final answer is already user-visible. Preserve it for the bound owner."""
    return render(text)


def _diagnostic(text):
    # Transport errors and native interaction prompts are not final answers.
    # These can include private input, so keep those requests in the client.
    if isinstance(text, str) and _PRIVATE.search(text):
        return "请在电脑端处理这项系统请求。"
    return render(text)


def _prose(text):
    """Classify direct requests only. Keep Markdown intact for the actual reply."""
    fence = ""
    table = False
    rows = text.splitlines()
    for idx, raw in enumerate(rows):
        line = raw.strip()
        if fence:
            if line.startswith(fence) and not line.strip(fence[0]):
                fence = ""
            continue
        marker = re.match(r"\x60{3,}|~{3,}", line)
        if marker:
            fence = marker[0]
            continue
        if "|" not in line:
            table = False
        if not line or line.startswith(">") or raw.startswith(("    ", "\t")):
            continue
        line = _QUOTED.sub(" ", line)
        if "|" in line:
            if line.startswith("|") or line.endswith("|"):
                table = False
                continue
            if idx + 1 < len(rows) and re.fullmatch(r"[\s|:\-]+", rows[idx + 1]) and "|" in rows[idx + 1]:
                table = True  # Markdown table without outer pipes.
            if table:
                continue
        line = re.sub(r"^(?:#{1,6}|[-+*]|\d+[.)、])\s+", "", line.strip())
        line = line.replace("**", "").replace("__", "")
        for sentence in re.split(r"[。！？!?]|\.\s+", line):
            if sentence.strip():
                yield sentence.strip()


def _final(text):
    summary = _summary(text)
    if isinstance(text, str):
        for line in _prose(text):
            if line.startswith("【需要回答】") or (_BLOCKED.search(line) and not _OPTIONAL.search(line)):
                return "blocked", summary or "需要你在电脑上处理。"
    return "complete", summary


def _final_item(item):
    if (isinstance(item, dict) and item.get("phase") == "final_answer"
            and (item.get("role") == "assistant" or item.get("type") == "AgentMessage")):
        content = item.get("content")
        if isinstance(content, list):
            return "\n".join(it["text"] for it in content
                              if isinstance(it, dict) and isinstance(it.get("text"), str))
    return ""


def _questions(arguments):
    args = _decode(arguments)
    if not isinstance(args, dict):
        return [], False
    questions = args.get("questions", [args])
    if not isinstance(questions, list) or not 1 <= len(questions) <= 25:
        return [], False
    result, sensitive = [], False
    for q in questions:
        if not isinstance(q, dict):
            return [], False
        title = q.get("title") or q.get("question")
        opts = q.get("options") or q.get("choices") or []
        if not isinstance(title, str) or not title.strip() or not isinstance(opts, list):
            return [], False
        options = [o.get("label") if isinstance(o, dict) else o for o in opts]
        if any(not isinstance(s, str) or not s.strip() for s in options):
            return [], False
        sensitive |= bool(q.get("isSecret") or q.get("is_secret") or q.get("secret")
                          or _PRIVATE.search("\n".join([title, *options])))
        result.append({"title": title, "options": options})
    if sensitive:
        result = [{"title": "此问题涉及敏感信息，请在电脑上查看。", "options": []} for _ in result]
    return result, sensitive


def _reply_ids(item):
    """Read only identifiers and answer presence from the Desktop reply envelope."""
    content = item.get("content", [])
    for chunk in content if isinstance(content, list) else []:
        text = chunk.get("text") if isinstance(chunk, dict) else None
        match = _REPLY.fullmatch(text) if isinstance(text, str) else None
        if not match:
            continue
        replies = _decode(match[1])
        if isinstance(replies, dict):
            replies = [replies]
        for entry in replies if isinstance(replies, list) else []:
            if not isinstance(entry, dict):
                continue
            key = _decode(entry.get("questionItemId"))
            cid = key[1] if isinstance(key, list) and len(key) == 3 else entry.get("call_id")
            idx = key[2] if isinstance(key, list) and len(key) == 3 else entry.get("idx")
            if _call_id(cid) and (idx is None or type(idx) is int):
                ok = entry.get("answer") and not (entry.get("cancelled") or entry.get("canceled"))
                yield cid, "answered" if ok else "cancelled", idx


def _previous_answer(stream, offset):
    """Recover a final answer when the completion event omits the text."""
    if stream is None or type(offset) is not int or not 0 < offset < stream.tell():
        return ""
    pos = stream.tell()
    try:
        stream.seek(offset)
        rec = _decode(stream.readline(_MAX_LINE))
        p = rec.get("payload") if isinstance(rec,dict) else None
        if not isinstance(p,dict):
            return ""
        return _final_item(p.get("item") if p.get("type")=="item_completed" else p)
    finally:
        stream.seek(pos)


def _events(rec, state, identity, since, stream=None):
    if not isinstance(rec, dict) or not isinstance(rec.get("payload"), dict):
        return
    p, channel = rec["payload"], rec.get("type")
    kind = p.get("type")
    if channel not in ("event_msg", "response_item") or not isinstance(kind, str):
        return
    stamp = _epoch(rec.get("timestamp"))
    if stamp is not None and stamp < since:
        return
    if channel == "event_msg" and kind == "task_started":
        turn = _turn(p)
        if state.get("turn") == turn:
            return
        state.pop("final_offset",None)
        state.update(turn=turn, calls={}, blocked=False, started=stamp)
        if turn:
            yield dict(identity, kind="started", turn_id=turn, timestamp=stamp or time.time())
        return
    turn = state.get("turn")
    if not turn:
        return
    md = p.get("internal_chat_message_metadata_passthrough")
    ref = p.get("turn_id") or (md.get("turn_id") if isinstance(md, dict) else None)
    if ref and ref != turn:
        return
    base = dict(identity, turn_id=turn, timestamp=stamp or time.time())
    calls = state.setdefault("calls", {})
    if channel == "event_msg" and kind in ("task_complete", "turn_aborted", "error"):
        if kind == "task_complete":
            final = p.get("last_agent_message") or _previous_answer(stream, state.get("final_offset"))
            event, text = _final(final)
            if attachments_enabled() and isinstance(final, str) and final.strip():
                # Resolve references against the original answer before the phone
                # copy removes paths. A blocked task has no upload permission.
                files,notes = desktop_files.plan(identity.get("cwd"), final, state.get("started"),
                                                stamp, complete=event=="complete")
                if files:
                    base["files"] = files
                if notes:
                    base["file_notes"] = notes
            if not final and state.get("blocked"):
                event, text = "blocked", "需要你在电脑上处理。"
        elif kind == "error":
            event, text = "error", _diagnostic(p.get("message")) or "任务发生错误，请在电脑上查看。"
        else:
            event, text = "aborted", "回合已中止。"
        state.pop("final_offset",None)
        state.pop("started", None)
        state.update(turn="", calls={}, blocked=False)
        yield dict(base, kind=event, text=text)
        return

    if kind in ("message", "item_completed"):
        final = _final_item(p if kind == "message" else p.get("item"))
        if final:
            state["final_offset"] = state.get("offset")
            state["blocked"] = _final(final)[0] == "blocked"
    cid = _call_id(p.get("call_id"))
    if (channel == "response_item" and kind == "function_call" and cid
            and str(p.get("name")).split(".")[-1] == "send_message_to_user_async"):
        args = _decode(p.get("arguments"))
        message = args.get("message") if isinstance(args, dict) else None
        if isinstance(message, str) and _BLOCKED.search(message):
            yield dict(base, kind="attention", call_id=cid, text=_diagnostic(message))
            return
    if channel == "response_item" and kind == "function_call" and str(p.get("name")).split(".")[-1].lower() in _ASK:
        questions, sensitive = _questions(p.get("arguments"))
        if cid and cid not in calls and questions:
            calls[cid] = list(range(len(questions)))
            yield dict(base, kind="question", call_id=cid, questions=questions, sensitive=sensitive)
        return
    settled = []
    if channel == "response_item" and kind == "function_call_output" and calls.get(cid):
        out = _decode(p.get("output"))
        if isinstance(out, dict):
            status = str(out.get("status", "")).lower()
            if (out.get("accepted") is False or out.get("cancelled") or out.get("canceled")
                    or status in _CANCEL):
                settled.append((cid, "cancelled", None))
            elif "answers" in out or "answer" in out or status == "answered":
                settled.append((cid, "answered", None))
        elif str(p.get("output")).strip().lower() in _CANCEL:
            settled.append((cid, "cancelled", None))
    elif kind == "message" and p.get("role") == "user":
        settled.extend(_reply_ids(p))
    elif kind == "item_completed" and isinstance(p.get("item"), dict) and p["item"].get("type") == "UserMessage":
        settled.extend(_reply_ids(p["item"]))
    elif kind in ("user_input_cancelled", "request_user_input_cancelled", "user_input_answered"):
        settled.append((cid, "answered" if kind.endswith("answered") else "cancelled", p.get("idx")))
    for call_id, event, idx in settled:
        pending = calls.get(call_id, [])
        for index in pending.copy():
            if idx is None or (type(idx) is int and idx == index):
                pending.remove(index)
                yield dict(base, kind=event, call_id=call_id, idx=index)
    if not settled and kind not in ("token_count", "thread_settings_applied"):
        yield dict(base, kind="activity")


class Reader:
    """Single-consumer cursor. State contains file fingerprints, offsets and IDs only."""
    def __init__(self, state_dir, sessions_dir=None):
        self.sessions = Path(sessions_dir or CODEX_HOME / "sessions").resolve()
        directory = Path(state_dir).resolve()
        if directory == self.sessions or self.sessions in directory.parents:
            raise ValueError("Use a separate state directory")
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state_file = directory / "desktop_offsets.json"
        try:
            state = _decode(self.state_file.read_bytes())
        except FileNotFoundError:
            state = None
        self.state = state if (isinstance(state, dict) and state.get("version") == 1
                               and isinstance(state.get("files"), dict) and _epoch(state.get("since"))) else None
        self._pending = None

    def _save(self, data):
        with tempfile.NamedTemporaryFile("w", dir=self.state_file.parent, encoding="utf-8",
                                         delete=False) as f:
            tmp = Path(f.name)
            json.dump(data, f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        try:
            os.replace(tmp, self.state_file)
        finally:
            tmp.unlink(missing_ok=True)

    def _read(self, path, size, cursor, since):
        with path.open("rb") as stream:
            identity = _header(stream)
            if identity is None:
                return
            if not identity:
                cursor.update(skip=True, offset=size)
                return
            offset = cursor["offset"]
            if offset and "turn" not in cursor:
                cursor["turn"] = _previous_turn(stream, offset)
                stream.seek(offset - 1)
                cursor["partial"] = stream.read(1) != b"\n"
            stream.seek(offset)
            while stream.tell() < size:
                line = stream.readline(min(size - stream.tell(), _MAX_LINE))
                if not line:
                    break
                if not line.endswith(b"\n"):
                    if len(line) < _MAX_LINE:
                        break
                    cursor["partial"] = True
                elif not cursor.pop("partial", False):
                    yield from _events(_decode(line), cursor, identity, since, stream)
                cursor["offset"] = stream.tell()

    def commit(self):
        """Publish the latest successful poll after its consumer has persisted events."""
        if self._pending is not None:
            if self._pending != self.state:
                self._save(self._pending)
            self.state = self._pending
            self._pending = None

    def poll(self, commit=True) -> list[dict]:
        """Pass commit=False for at-least-once consumption, then call commit()."""
        self._pending = None
        baseline = self.state is None
        old = self.state or {"version": 1, "since": int(time.time() * 1000) / 1000, "files": {}}
        data = dict(old, files={})
        events, activity = [], {}
        # A Windows writer's mtime may stay unchanged until the file is closed.
        for path in self.sessions.glob("*/*/*/rollout-*.jsonl"):
            key = hashlib.blake2s(str(path).encode(), digest_size=16).hexdigest()
            previous = old["files"].get(key)
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                info = path.stat()
                size = info.st_size
                if baseline or (previous and (size < previous["offset"] or previous["ino"] != info.st_ino)):
                    cursor = {"offset": size, "ino": info.st_ino}
                elif previous and (previous.get("skip") or size == previous["offset"]):
                    cursor = previous
                else:
                    cursor = dict(previous or {"offset": 0, "ino": info.st_ino})
                    if "calls" in cursor:
                        cursor["calls"] = {k: v.copy() for k, v in cursor["calls"].items()}
                    for event in self._read(path, size, cursor, data["since"]):
                        turn_key = (event["session_id"], event["turn_id"])
                        if event["kind"] == "activity":
                            activity[turn_key] = event
                        else:
                            activity.pop(turn_key, None)
                            events.append(event)
                data["files"][key] = cursor
            except OSError:
                if previous:
                    data["files"][key] = previous
        self._pending = data
        if baseline or commit:
            self.commit()
        return events + list(activity.values())
