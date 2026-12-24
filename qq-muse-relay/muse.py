"""Optional pull interface for a separate assistant. No model or HTTP listener."""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unicodedata

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO), str(REPO / "qq-mcp"), str(REPO / "mobile_codex")]
import qq_transfer as store
from public_config import verify_home


def numbered_reply(text, choices):
    from qq_menu import numbered
    if (not isinstance(choices, list) or not 2 <= len(choices) <= 10
            or any(not isinstance(c, str) or not 1 <= len(c) <= 100 or c.strip() != c
                   or c.splitlines() != [c] or any(unicodedata.category(ch).startswith("C") for ch in c)
                   for c in choices)
            or len(set(choices)) != len(choices)):
        raise ValueError("Expected 2 to 10 distinct single-line choices")
    result = numbered(text.rstrip() + "\n\n请回复序号，点选后可编辑。", choices)
    if len(result) > 1450:
        raise ValueError("Numbered reply too long")
    return result


def keyboard(menu):
    """Reuse only the layout. A button can fill a number, never invoke a callback."""
    from qq_menu import _layout, ordinal
    if (not isinstance(menu, dict) or set(menu) != {"muse_choices"}
            or type(menu["muse_choices"]) is not int or not 2 <= menu["muse_choices"] <= 10):
        raise ValueError("Invalid Muse keyboard")
    buttons = []
    for n in range(1, menu["muse_choices"] + 1):
        label = "选项" + ordinal(n)
        buttons.append({"id": f"muse{n}", "render_data": {
            "label": label, "visited_label": label, "style": 1},
            "action": {"type": 2, "permission": {"type": 2},
                       "data": str(n), "enter": False, "reply": False}})
    return _layout(buttons)


@contextmanager
def database():
    folder = store.home()
    folder.mkdir(mode=0o700, exist_ok=True, parents=True)
    with closing(sqlite3.connect(folder / "inbound.sqlite3", timeout=6)) as con, con:
        con.row_factory = sqlite3.Row
        con.execute("""CREATE TABLE IF NOT EXISTS incoming(
          id TEXT PRIMARY KEY, owner TEXT, mid TEXT, stamp REAL, body TEXT, files TEXT,
          media TEXT, enabled INTEGER, lease REAL DEFAULT 0, replied INTEGER DEFAULT 0)""")
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM incoming WHERE stamp < ?", (time.time() - store.TTL,))
        yield con


def enqueue(owner, event, stamp):
    """Called after the gateway has checked the private owner and handled reserved commands."""
    enabled = os.environ.get("QQ_MUSE_ENABLED") == "1"
    attachments = event.get("attachments") or []
    if not enabled and not attachments:
        return
    mid = event["id"]
    key = hashlib.sha256((owner + ":" + mid).encode()).hexdigest()
    files = []
    for a in attachments[:4]:
        if isinstance(a, dict):
            files.append({k: a[k] for k in ("filename", "file_name", "size", "url") if k in a})
    body = (event.get("content") or "") if enabled else ""
    with database() as con:
        con.execute("""INSERT OR IGNORE INTO incoming
           (id,owner,mid,stamp,body,files,media,enabled) VALUES(?,?,?,?,?,?,?,?)""",
                    (key, owner, mid, stamp, body, json.dumps(files), None if files else "[]", enabled))


def download_one(owner, download):
    """Run outside the WebSocket loop. Never pass expiring CDN URLs to a client."""
    with database() as con:
        row = con.execute("""SELECT id,files FROM incoming WHERE owner=? AND media IS NULL
                             ORDER BY stamp LIMIT 1""", (owner,)).fetchone()
    if not row:
        return False
    files = []
    for attachment in json.loads(row["files"]):
        try:
            files.append(download(attachment))
        except Exception:
            files.append({"error": "attachment_unavailable"})
    with database() as con:
        con.execute("UPDATE incoming SET files='[]',media=? WHERE id=?", (json.dumps(files), row["id"]))
    return True


def exchange(request):
    import qq_adapter
    if os.environ.get("QQ_MUSE_ENABLED") != "1":
        raise ValueError("optional relay disabled")
    verify_home()
    owner = qq_adapter.pinned_owner()
    now = time.time()
    with database() as con:
        if request == {"op": "poll"}:
            row = con.execute("""SELECT id,body,stamp,media FROM incoming
                WHERE owner=? AND enabled=1 AND replied=0 AND media IS NOT NULL AND lease<=?
                ORDER BY stamp,rowid LIMIT 1""", (owner, now)).fetchone()
            if not row:
                return {"message": None}
            con.execute("UPDATE incoming SET lease=? WHERE id=?", (now + 600, row["id"]))
            return {"message": {"id": row["id"], "text": row["body"], "timestamp": row["stamp"],
                                "attachments": json.loads(row["media"])}}
        text = request.get("text")
        if (request["op"] != "reply" or set(request) - {"op", "text", "id", "choices"}
                or not isinstance(text, str) or not text.strip() or len(text) > 1600):
            raise ValueError("expect one nonempty private text reply")
        row = con.execute("""SELECT * FROM incoming WHERE id=? AND owner=? AND enabled=1
                          AND replied=0 AND lease>?""", (request["id"], owner, now)).fetchone()
        if not row:
            return {"status": "unavailable"}
        route = dict(channel="qq", owner=owner, msg_id=row["mid"], ts=row["stamp"],
                     proactive=os.environ.get("QQ_PROACTIVE") == "1")
        if "choices" in request:
            text = numbered_reply(text, request["choices"])
            route["menu"] = {"muse_choices": len(request["choices"])}
        receipt = qq_adapter.deliver("muse-" + row["id"], route, text)
        con.execute("UPDATE incoming SET replied=1 WHERE id=?", (row["id"],))
        return {"status": receipt}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("op", choices=("poll", "reply", "serve"))
    parser.add_argument("id", nargs="?")
    parser.add_argument("--choice", action="append", help="repeat for each ordinary chat option")
    args = parser.parse_args()
    if args.op != "reply" and (args.choice or args.id):
        parser.error("id and --choice are for replies only")
    if args.op == "serve":
        from public_config import load_env
        load_env()
        result = exchange(json.loads(sys.stdin.buffer.readline(32768)))
    else:
        from stage_qq_windows import exchange as remote
        request = {"op": args.op}
        if args.op == "reply":
            if not args.id:
                parser.error("expected the message id returned by poll")
            request.update(id=args.id, text=sys.stdin.buffer.read(8193).decode("utf8"))
            if args.choice:
                request["choices"] = args.choice
        with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as dst:
            src.write(json.dumps(request).encode() + b"\n")
            remote("muse", src, dst)
            result = json.load(dst)
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except Exception:
        sys.exit("Relay unavailable. Check the SSH alias, service configuration and input.")
