"""Single-owner QQ C2C gateway. Launch one instance per Linux account and bot."""
from contextlib import closing
from datetime import datetime
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / name) for name in
                ("qq-mcp", "qq-muse-relay", "qq-muse-relay/front", "mobile_codex")]
from public_config import load_env, verify_home
import muse
import native
import qq_transfer as store

API = "https://api.sgroup.qq.com"
AUTH = "https://bots.qq.com/app/getAppAccessToken"


class QQError(Exception):
    def __init__(self, status, code=None):
        self.status, self.code = status, code
        super().__init__("QQ API rejected the request")


class Http:
    def _call(self, method, url, body=None, token=None):
        store.check(url.startswith(API + "/") or (url == AUTH and not token))
        endpoint = urlsplit(url)
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "QQBot " + token
        with closing(http.client.HTTPSConnection(endpoint.hostname, timeout=20)) as conn:
            conn.request(method, endpoint.path, data, headers)
            with conn.getresponse() as reply:
                raw = reply.read(2 * 1024**2)
                try:
                    result = json.loads(raw or b"{}")
                except ValueError:
                    raise QQError(reply.status) from None
                code = result.get("code", result.get("err_code"))
                if not 200 <= reply.status < 300 or code not in (0, "0", None):
                    raise QQError(reply.status, int(code) if str(code).isdigit() else None)
                return result


class Tokens:
    def __init__(self, http):
        self.http = http
        self.lock = threading.Lock()
        self.expires = 0.0

    def get(self):
        with self.lock:
            if time.monotonic() >= self.expires:
                body = {"appId": os.environ["QQ_APP_ID"], "clientSecret": os.environ["QQ_APP_SECRET"]}
                data = self.http._call("POST", AUTH, body=body)
                self.token = data["access_token"]
                self.expires = time.monotonic() + max(1, int(data["expires_in"]) - 90)
            return self.token


class Ledger:
    def __init__(self, home):
        self.path = home / "sequence.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS seq(mid TEXT PRIMARY KEY, n INTEGER, stamp REAL)")
            db.execute("DELETE FROM seq WHERE stamp<?", (time.time() - 86400,))
            db.commit()

    def used(self, mid):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT n FROM seq WHERE mid=?", (mid,)).fetchone()
            return row[0] if row else 0

    def reserve(self, mid):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT INTO seq VALUES (?,1,?)
                          ON CONFLICT(mid) DO UPDATE SET n=n+1""", (mid, time.time()))
            n = db.execute("SELECT n FROM seq WHERE mid=?", (mid,)).fetchone()[0]
            store.check(n <= 4)
            return n


class Sender:
    max_replies = 4
    chunk_chars = 1600

    def __init__(self, gateway):
        self.core = gateway
        self.proactive = gateway.proactive
        self.allowed_openids = {gateway.owner_id}
        self.ledger = Ledger(store.home())

    def _post(self, path, body):
        return self.core.http._call("POST", API + path, body, self.core.tokens.get())

    def check_window(self, block, stamp):
        store.check(isinstance(block.get("msg_id"), str) and block["msg_id"]
                    and isinstance(stamp, (int, float)) and -120 <= time.time() - stamp < 3585)

    def send(self, packet):
        rb = packet["reply"]
        store.check(packet["channel"] == "qq" and rb.get("target") == "user"
                    and rb.get("user_openid") == self.core.owner_id)
        if self.core.muse_only:
            store.check(not packet.get("mobile_owner_delivery") and
                        len(packet["bubbles"]) == 1 and packet["bubbles"][0]["type"] == "text")
        else:
            import qq_menu
            result = qq_menu.send(self, packet)
            if result is not None:
                return
        base = "/v2/users/" + self.core.owner_id
        proactive = packet.get("proactive") is True
        if proactive:
            store.check(self.proactive)
        else:
            self.check_window(rb, packet.get("in_reply_to_enqueued_ts"))
            store.check(self.ledger.used(rb["msg_id"]) < self.max_replies)
        bubble, = packet["bubbles"]
        if bubble["type"] == "text":
            text = bubble["text"]
            store.check(isinstance(text, str) and 0 < len(text) <= self.chunk_chars)
            body = dict(msg_type=0, content=text)
            if self.core.muse_only and "mobile_keyboard" in packet:
                keyboard = muse.keyboard(packet["mobile_keyboard"])
                if proactive or self.ledger.used(rb["msg_id"]) < self.max_replies - 1:
                    body["keyboard"] = keyboard
        else:
            info = native.upload(self._post, base, bubble)
            body = dict(msg_type=7, content=" ", media={"file_info": info})
        if not proactive:
            self.check_window(rb, packet["in_reply_to_enqueued_ts"])
            body.update(msg_id=rb["msg_id"], msg_seq=self.ledger.reserve(rb["msg_id"]))
        try:
            self._post(base + "/messages", body)
        except QQError as exc:
            # A platform rejection permits one plain-text fallback. Never repeat
            # an ambiguous send, including a network disconnect or timeout.
            if "keyboard" not in body or exc.status not in (400, 403, 422):
                raise
            plain = dict(body)
            del plain["keyboard"]
            if not proactive:
                self.check_window(rb, packet["in_reply_to_enqueued_ts"])
                plain["msg_seq"] = self.ledger.reserve(rb["msg_id"])
            self._post(base + "/messages", plain)


def _settle(active, folder, name, ok):
    # The adapter checks .sending before receipts. Publish and fsync the receipt
    # first, so a concurrent duplicate can never see a missing delivery record.
    import qq_adapter
    folder.mkdir(mode=0o700, exist_ok=True)
    receipt = folder / (name + ".result.json")
    if not receipt.exists():
        qq_adapter._publish(receipt, {"ok": ok})
    active.unlink(missing_ok=True)


def cleanup():
    out = store.home() / "outbox"
    for directory in ("sent", "failed"):
        for path in (out / directory).glob("qq-mobile-*.json"):
            if re.fullmatch(r"qq-mobile-[a-f0-9]{64}\.json", path.name):
                _settle(path, path.parent, path.name, False if directory == "failed" else None)
    for path in out.glob("qq-mobile-*.json.sending"):
        if not re.fullmatch(r"qq-mobile-[a-f0-9]{64}\.json\.sending", path.name):
            continue
        name = path.name.removesuffix(".sending")
        if any((out / d / (name + ".result.json")).exists() for d in ("sent", "failed")):
            path.unlink(missing_ok=True)
        elif path.exists() and time.time() - path.lstat().st_mtime >= store.TTL:
            # Unknown is a durable tombstone too. Never retry a potentially delivered message.
            _settle(path, out / "sent", name, None)
    store.cleanup()


def drain(sender):
    processed = False
    out = store.home() / "outbox"
    out.mkdir(mode=0o700, exist_ok=True)
    for source in sorted(out.glob("qq-*.json"), key=lambda p: p.lstat().st_mtime_ns):
        # A .sending item after a crash has ambiguous delivery. Do not blindly replay.
        active = source.with_suffix(".json.sending")
        if active.exists():
            continue
        # Refresh before claiming. The cleanup thread must not mistake a
        # just-claimed packet queued during downtime for an old crashed send.
        if not source.is_symlink():
            os.utime(source)
        source.rename(active)
        try:
            store.check(not active.is_symlink() and active.stat().st_size <= 128 * 1024)
            sender.send(json.loads(active.read_bytes()))
            ok = True
        except (OSError, http.client.HTTPException) as exc:
            # The remote end may already have accepted the message. An unknown
            # receipt is durable and never retried, even after a process restart.
            print("QQ delivery unconfirmed", type(exc).__name__, file=sys.stderr)
            ok = None
        except Exception as exc:
            print("QQ delivery failed", type(exc).__name__, file=sys.stderr)
            ok = False
        _settle(active, out / ("failed" if ok is False else "sent"), source.name, ok)
        processed = True
    return processed


def pump(sender):
    """Advance ordered jobs after a receipt even if the worker went offline."""
    if drain(sender) and not sender.core.muse_only:
        import server
        server.try_flush(receipts=True)
        # The next attachment only becomes eligible after the receipt is committed.
        server.try_flush()


class Gateway:
    def __init__(self):
        import qq_adapter
        verify_home()
        self.owner_id = qq_adapter.pinned_owner()
        self.large_ingress = self
        self.proactive = os.environ.get("QQ_PROACTIVE") == "1"
        self.muse_only = os.environ.get("QQ_MUSE_ENABLED") == "1"
        self.http = Http()
        self.tokens = Tokens(self.http)
        self.seq = self.session = None

    def owner(self, value):
        return value == self.owner_id

    def dispatch(self, event, data):
        if (not isinstance(data, dict) or data.get("scene") not in (None, "c2c")
                or data.get("chat_type") not in (None, 2) or any(data.get(k) for k in
                ("group_openid", "guild_id", "group_member_openid", "channel_id"))):
            return
        if event == "INTERACTION_CREATE" and not self.muse_only:
            import qq_menu
            qq_menu.handle(self, data)
            return
        if event != "C2C_MESSAGE_CREATE":
            return
        author = data.get("author") or {}
        if (not isinstance(author, dict) or author.get("member_openid") or author.get("group_openid")
                or not self.owner(author.get("user_openid") or author.get("id"))
                or not isinstance(data.get("id"), str) or not 1 <= len(data["id"]) <= 1024):
            return
        try:
            date = datetime.fromisoformat(str(data.get("timestamp")).replace("Z", "+00:00"))
            if not date.tzinfo or not -120 <= time.time() - date.timestamp() <= 3300:
                return
        except (ValueError, OverflowError, OSError):
            return
        if not self.muse_only:
            import qq_adapter
            if qq_adapter.intercept(event, data, self, self.proactive):
                return
        muse.enqueue(self.owner_id, data, date.timestamp())

    def identify(self, token):
        payload = {"token": "QQBot " + token}
        if self.session and self.seq is not None:
            return {"op": 6, "d": dict(payload, session_id=self.session, seq=self.seq)}
        intents = 1 << 25
        if not self.muse_only:
            intents |= 1 << 26
        return {"op": 2, "d": dict(payload, intents=intents, shard=[0, 1])}

    def connect(self):
        import websocket
        token = self.tokens.get()
        url = self.http._call("GET", API + "/gateway", token=token)["url"]
        dest = urlsplit(url)
        store.check(dest.scheme == "wss" and dest.hostname and dest.hostname.endswith(".qq.com")
                    and not dest.username and dest.port in (None, 443))
        with closing(websocket.create_connection(url, timeout=20, redirect_limit=0)) as sock:
            hello = json.loads(sock.recv())
            store.check(hello["op"] == 10)
            interval = max(1, float(hello["d"]["heartbeat_interval"]) / 1000)
            sock.send(json.dumps(self.identify(token)))
            due, ack = time.monotonic() + interval, True
            while True:
                if time.monotonic() >= due:
                    if not ack:
                        raise ConnectionError("heartbeat lost")
                    sock.send(json.dumps({"op": 1, "d": self.seq}))
                    due, ack = time.monotonic() + interval, False
                sock.settimeout(max(.1, due - time.monotonic()))
                try:
                    frame = json.loads(sock.recv())
                except websocket.WebSocketTimeoutException:
                    continue
                if frame["op"] == 11:
                    ack = True
                elif frame["op"] in (7, 9):
                    if frame["op"] == 9:
                        self.session = self.seq = None
                    return
                elif frame["op"] == 0:
                    if frame["t"] == "READY":
                        self.session = frame["d"]["session_id"]
                    else:
                        self.dispatch(frame["t"], frame["d"])
                    self.seq = frame["s"]


def loop(action, delay):
    while True:
        try:
            action()
        except Exception as exc:
            # Exception strings can contain signed URLs or private event payloads.
            print("Background operation failed", type(exc).__name__, file=sys.stderr)
        time.sleep(delay)


def main():
    import fcntl
    os.umask(0o077)
    load_env(gateway=True)
    if not os.environ.get("QQ_APP_ID") or not os.environ.get("QQ_APP_SECRET"):
        sys.exit("Missing QQ application credentials.")
    import websocket  # fail at startup if the optional transport is missing
    if not hasattr(websocket, "create_connection"):
        sys.exit("Install websocket-client in the gateway's Python environment.")
    home = store.home()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    store.check(home.resolve() == home and home.stat().st_uid == os.getuid()
                and not home.stat().st_mode & 0o077)
    core = Gateway()
    with (home / "gateway.lock").open("ab") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        sender = Sender(core)
        actions = [(cleanup, 300), (lambda: pump(sender), .4),
                   (lambda: muse.download_one(core.owner_id, native.download), 1)]
        if not core.muse_only:
            import server
            actions.append((server.maintenance, 60))
        for action, delay in actions:
            threading.Thread(target=loop, args=(action, delay), daemon=True).start()
        retries = 0
        while True:
            start = time.monotonic()
            try:
                core.connect()
            except Exception as exc:
                print("QQ gateway reconnecting", type(exc).__name__, file=sys.stderr)
            retries = 1 if time.monotonic() - start > 60 else retries + 1
            if retries >= 3:
                core.session = core.seq = None
            time.sleep(min(60, 2 ** min(retries, 6)))


if __name__ == "__main__":
    main()
