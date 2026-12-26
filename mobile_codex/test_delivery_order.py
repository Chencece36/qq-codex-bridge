"""Exercise submission, restart and receipt order using synthetic artifacts."""

import io
import json
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

import artifacts
import desktop_files as files
import desktop_watch as watch
import server
import worker
from test_queue import queue as queue


def receipt(i):
    return dict(upload_id=f"{i:040x}", filename=f"series{i}.txt", size=32, sha256=f"{i:064x}")


def test_large_message_and_truncated_stream():
    files = [receipt(i) for i in range(9000)]
    message = dict(complete=dict(id="ABC123", ok=True, text="已生成", files=files))
    session = worker.Session.__new__(worker.Session)
    session.identity = "2" * 32
    wire = io.BytesIO()
    session.proc = SimpleNamespace(stdin=wire)
    session.responses = SimpleNamespace(get=lambda **kw: b'{"accepted":"ABC123"}\n')
    assert session.request(message) == {"accepted": "ABC123"}
    raw = wire.getvalue()
    assert len(raw) > 1500000 and all(len(row) <= 1500000 for row in raw.splitlines(True))
    assert list(server._requests(io.BytesIO(raw))) == [dict(message, worker=session.identity)]
    with pytest.raises(EOFError):
        next(server._requests(io.BytesIO(raw.splitlines(True)[0])))
    with pytest.raises(ValueError):
        next(server._requests(io.BytesIO(b"a" * 1500001)))


def test_frame_limit_includes_newline():
    session = worker.Session.__new__(worker.Session)
    session.identity = "3" * 32
    wire = io.BytesIO()
    session.proc = SimpleNamespace(stdin=wire)
    session.responses = SimpleNamespace(get=lambda **kw: b'{"accepted":"ABC123"}\n')
    entries = [receipt(i) for i in range(1470000 // (len(json.dumps(receipt(1000))) + 2))]
    message = dict(complete=dict(id="ABC123", ok=True, text="", files=entries))
    expected = dict(message, worker=session.identity)
    padding = 1500000 - len(json.dumps(expected).encode())
    assert 0 < padding <= 80000
    message["complete"]["text"] = "x" * padding
    assert session.request(message) == {"accepted": "ABC123"}
    assert list(server._requests(io.BytesIO(wire.getvalue()))) == [expected]


def test_passive_only_result_explains_reply_quota(queue):
    _, sent, rpc = queue
    route = dict(channel="qq", owner="owner", msg_id="synthetic", ts=time.time(), proactive=False)
    server.on_message("qq:synthetic", "生成结果", route)
    jid = rpc()["job"]["id"]
    rpc(dict(complete=dict(id=jid, ok=True, text="统计完成", files=[receipt(1)])))
    assert "回复额度" in sent["result-" + jid] and "统计完成" in sent["result-" + jid]


def test_worker_replay_and_held_files(queue):
    post, sent, rpc = queue
    post("导出结果")
    jid = rpc()["job"]["id"]
    items = [receipt(i) for i in range(27)]
    data = dict(complete=dict(id=jid, ok=True, text="已完成", files=items + [items[0], {"path": "no"}]))
    for _ in range(32):
        assert rpc(data) == {"accepted": jid}
    assert [k for k in sent if k.startswith("file-")] == [f"file-{jid}-{i}" for i in range(27)]
    assert not any(state in server.report()["notices"] for state in ("queued", "new", "waiting_file"))


def test_failed_completion_cannot_queue_files(queue):
    post, sent, rpc = queue
    post("整理")
    job = rpc()["job"]["id"]
    rpc(dict(complete=dict(id=job, ok=False, text="未生成", files=[receipt(1)])))
    assert not [k for k in sent if k.startswith("file-")]


def test_257_files_one_preferred_version_and_no_queue_replay(tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    paths = [folder / f"result{i:03d}.csv" for i in range(257)]
    first, other = folder / "report.pdf", folder / "report.png"
    for index, path in enumerate([first, other, *paths]):
        path.write_text(f"x,y\n{index},{index + 1}\n", encoding="utf8")
    body = "\n".join(f"[下载]({p.as_posix()})" for p in [other, *paths, first, *paths[::-1]])
    selected, notes = files.plan(folder, body, time.time() - 120, time.time() + 1)
    assert not notes
    assert [Path(x["path"]) for x in selected] == [first, *paths]
    m = watch.Monitor(tmp_path / "local")
    try:
        for _ in range(2):
            files.schedule(m.db, "parent", "thread", "parent", selected, time.time())
        queued = m.db.execute("SELECT source FROM pending_files ORDER BY rowid")
        assert [Path(json.loads(row[0])["path"]) for row in queued] == [first, *paths]
    finally:
        m.db.close()


def test_unsettled_upload_holds_next_across_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_BRIDGE_ATTACHMENTS", "1")
    folder = tmp_path / "project"
    folder.mkdir()
    expected = [folder / f"result{i}.txt" for i in range(5)]
    for i, p in enumerate(expected):
        p.write_text(str(i), encoding="utf8")
    text = "\n".join(p.as_posix() for p in expected)
    sources = files.select(folder, text, time.time() - 5, time.time() + 2)
    assert len(sources) == len(expected)
    uploads = []

    def transfer(entry):
        uploads.append(Path(entry["path"]))
        return receipt(len(uploads))

    monkeypatch.setattr(files, "_transfer", transfer)
    folder = tmp_path / "monitor"
    m = watch.Monitor(folder)
    q = files.Transfers()

    def answer(state):
        def deliver(req):
            return dict(ok=True, event=req["event"], closed=True, delivery=state)

        return SimpleNamespace(request=deliver)

    try:
        with m.db as db:
            db.execute("INSERT INTO settled VALUES('parent','poll','sent',?)", (time.time(),))
            files.schedule(db, "parent", "thread", "parent", sources, time.time())
        for i, p in enumerate(expected):
            q.tick(m.db, print)
            q.active[1].result(timeout=5)
            q.tick(m.db, print)
            assert q.active is None and uploads == expected[: i + 1]
            m.deliver(answer("queued"), m.due())
            m.db.close()
            m = watch.Monitor(folder)
            q.tick(m.db, print)
            assert not q.active and len(uploads) == i + 1
            with m.db:
                m.db.execute("UPDATE outgoing SET due=0")
            result = {1: "unknown", 2: "failed"}.get(i, "sent")
            m.deliver(answer(result), m.due())
            if result != "sent":
                msg = json.loads(m.due()["request"])
                assert p.name in msg["text"] and str(p) not in msg["text"]
                assert ("未确认" in msg["text"]) == (result == "unknown")
                m.deliver(answer("sent"), m.due())
        assert not m.due() and not m.db.execute("select 1 from pending_files").fetchone()
        assert uploads == expected
    finally:
        q.pool.shutdown()
        m.db.close()


@pytest.mark.parametrize("directory", ["STATE", "JOBS", "CODEX_HOME"])
def test_protected_runtime_directories(tmp_path, monkeypatch, directory):
    root = tmp_path / "work"
    sub = root / "settings"
    sub.mkdir(parents=True)
    p = sub / "report.txt"
    p.write_text("sample", encoding="utf8")
    monkeypatch.setattr(files, directory, sub)
    assert not files.select(root, p.as_posix(), time.time() - 5, time.time() + 1)


def test_no_new_upload_when_feature_is_disabled(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_BRIDGE_ATTACHMENTS", raising=False)
    monkeypatch.setattr(worker, "STATE", tmp_path)
    monkeypatch.setattr(artifacts, "_upload", lambda *_: pytest.fail("upload disabled"))
    job = {"id": "ABCDE1", "prompt": "生成结果"}
    marker = tmp_path / "ABCDE1.json"
    worker.save(marker, dict(id=job["id"], ok=True, text="完成", files=[receipt(3)]))
    assert "files" not in worker.execute(job, lambda *_: pytest.fail("replayed"))
    m = watch.Monitor(tmp_path / "local")
    try:
        m.enqueue("file", "event", "s", time.time(), artifact=receipt(1), parent="parent")
        m.deliver(SimpleNamespace(request=lambda *_: pytest.fail("file disabled")), m.due())
        assert m.due() is None
    finally:
        m.db.close()
