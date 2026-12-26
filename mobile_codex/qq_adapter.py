"""Owner-only QQ commands and durable replies via the existing gateway."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from datetime import datetime, timezone


from bridge_config import owner as pinned_owner

_PREFIX = re.compile(r"^(?:/?codex|电脑任务)(?=\s|[:：]|$)\s*[:：]?\s*", re.I | re.ASCII)
_ANSWER = re.compile(r"^回复\s+C[0-9a-f]{6}(?:\s|$)",re.I)
_PUBLISH_LOCK = threading.Lock()


def intercept(event, data, ingress, proactive):
    """True consumes a reserved command. Normal messages follow the original route."""
    content = data.get("content")
    if not isinstance(content, str):
        return False
    content = content.strip()
    prefix = _PREFIX.match(content)
    reserved=bool(prefix or _ANSWER.match(content))
    if not reserved and (not content or data.get("attachments") or len(content)>2000):
        return False
    if (event != "C2C_MESSAGE_CREATE" or ingress is None
            or data.get("chat_type") not in (None, 2) or data.get("scene") not in (None, "c2c")
            or any(data.get(k) for k in ("group_openid", "guild_id", "group_member_openid", "channel_id"))):
        return reserved
    author = data.get("author") or {}
    if not isinstance(author, dict) or author.get("member_openid") or author.get("group_openid"):
        return reserved
    owner = author.get("user_openid") or author.get("id")
    mid = data.get("id")
    if not isinstance(mid, str) or not 0 < len(mid) <= 1024 or not ingress.owner(owner):
        return reserved
    if owner != pinned_owner():
        return reserved
    try:
        stamp = datetime.fromisoformat(str(data.get("timestamp")).replace("Z", "+00:00"))
        if stamp.tzinfo is None or not -120 <= time.time() - stamp.timestamp() <= 3300:
            return reserved
    except (TypeError, ValueError, OverflowError):
        return reserved
    route = {"channel": "qq", "msg_id": mid, "owner": owner,
             "ts": stamp.timestamp(), "proactive": proactive is True}
    if not reserved:
        from server import short_reply
        return short_reply("qq:"+mid,content,route)
    if data.get("attachments"):
        deliver("attachment:" + mid, route, "电脑任务只接收文字，未入队。请用纯文字描述任务。")
        return True
    from server import on_message
    # A database failure must propagate so QQFrontCore does not advance its cursor.
    on_message("qq:" + mid, content[prefix.end() if prefix else 0:].strip() or "帮助", route)
    return True


def _status(path):
    # The watcher only moves forward. Looking in this order avoids false negatives
    # when it claims or settles a file between two checks.
    if path.exists():
        return "queued"
    claim = path.with_name(path.name + ".sending")
    try:
        return "unknown" if time.time() - claim.stat().st_mtime > 300 else "queued"
    except FileNotFoundError:
        pass
    for folder in ("sent", "failed"):
        settled = path.parent / folder / path.name
        receipt = settled.with_name(settled.name + ".result.json")
        if receipt.exists():
            try:
                record = json.loads(receipt.read_text(encoding="utf-8"))
                if folder == "failed":
                    return "failed"
                return "sent" if record.get("ok") is True else "unknown"
            except (ValueError, AttributeError, OSError):
                return "unknown"
        if settled.exists():
            if folder == "failed":
                return "failed"
            return "queued" if time.time() - settled.stat().st_mtime < 300 else "unknown"
    return None


def _publish(path, payload):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".mobile-", delete=False,
                                     mode="w", encoding="utf-8") as f:
        temp = Path(f.name)
        try:
            json.dump(payload, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
        if os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        temp.unlink(missing_ok=True)


def deliver(token, route, text):
    """Idempotent against the live queue, in-flight claims and settled receipts."""
    owner = pinned_owner()
    if (route.get("channel") != "qq" or route.get("owner") != owner
            or not isinstance(token, str) or not token or not text.strip()):
        return "failed"
    mid, ts = route.get("msg_id"), route.get("ts")
    desktop = route.get("desktop") is True
    if desktop and (not token.startswith("result-desktop-") or route.get("proactive") is not True
                    or mid is not None or ts is not None):
        return "failed"
    desktop_file = desktop and ("file_parent" in route or "artifact" in route)
    if desktop_file:
        if (set(route) != {"channel", "owner", "desktop", "proactive", "file_parent", "artifact"}
                or not isinstance(route["file_parent"], str)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", route["file_parent"])
                or not re.fullmatch(r"result-desktop-[A-Za-z0-9_.:-]{1,160}", token)
                or token == "result-desktop-" + route["file_parent"]):
            return "failed"
        import artifacts
        try:
            artifacts._validate(route["artifact"])
        except (TypeError, ValueError):
            return "failed"
    if not desktop and (not isinstance(mid, str) or not 0 < len(mid) <= 1024
            or not isinstance(ts, (int, float)) or not math.isfinite(ts)
            or ts <= 0 or ts > time.time() + 120):
        return "failed"
    home = Path(os.environ.get("FRONT_HOME") or Path.home() / ".local" / "share" / "qq-codex-bridge")
    outbox = home / "outbox"
    outbox.mkdir(mode=0o700, exist_ok=True)
    key = "mobile-" + hashlib.sha256(token.encode()).hexdigest()
    path = outbox / ("qq-" + key + ".json")
    with _PUBLISH_LOCK, (home / ".mobile-publish.lock").open("ab") as lock:
        if os.name == "posix":
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        state = _status(path)
        if state:
            return state
        rb = {"target": "user", "user_openid": owner}
        value = {"version": 1, "channel": "qq", "idempotency_key": key,
                 "reply": rb, "created_at": datetime.now(timezone.utc).isoformat()}
        if route.get("proactive") is True and token.startswith(("result-","file-","ask-")):
            value["mobile_owner_delivery"]=True
        # Allow time for the existing sender to claim the file near the C2C cutoff.
        if desktop or time.time() - ts >= 3540:
            if route.get("proactive") is not True:
                return "failed"
            value["proactive"] = True
        else:
            rb.update(msg_id=mid, api_path="/v2/users/" + owner + "/messages")
            value["in_reply_to_enqueued_ts"] = ts
        if len(text) > 1600:
            text = text[:1550] + "\n…请发送「Codex 结果 编号 页码」查看完整结果。"
        value["bubbles"] = [{"type": "text", "text": text}]
        if route.get("menu"):
            value["mobile_keyboard"]=route["menu"]
        if desktop_file:
            # Reject missing, expired or mismatched originals terminally. Never
            # degrade to a public link or emit the internal placeholder text.
            try:
                original = artifacts.bubble(route["artifact"], home)
                if (original.get("type") != "file"
                        or original.get("filename") != route["artifact"]["filename"]
                        or original.get("upload_id") != route["artifact"]["upload_id"]
                        or set(original) != {"type", "filename", "upload_id"}):
                    return "failed"
                value["bubbles"] = [original]
            except Exception:
                return "failed"
            try:
                _publish(path, value)
            except OSError:
                # A directory fsync error can follow a successful atomic rename.
                return "unknown"
            return "queued"
        if route.get("artifact"):
            import artifacts
            try:
                value["bubbles"]=[artifacts.bubble(route["artifact"],home)]
            except (ValueError, TypeError, KeyError, FileNotFoundError):
                return "failed"
        _publish(path, value)
        return "queued"
