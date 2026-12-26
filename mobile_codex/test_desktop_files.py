"""Offline tests. No service, real credentials, or user transcripts."""
import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest
import desktop_events as events
import desktop_files as files
import desktop_watch as watch


def new(root, name="plan.pdf", data=b"report"):
    p = root / name
    p.parent.mkdir(exist_ok=True, parents=True)
    p.write_bytes(data)
    return p


def select(root, body):
    return files.select(root, body, time.time()-30, time.time()+2)


def test_ranking_and_eligibility(tmp_path):
    paths = [new(tmp_path, "project/outputs/" + name) for name in
             ("memo.md", "handbook.docx", "handbook.pdf", "slide.pptx", "draft.pdf", "example.zip")]
    body = " ".join("[open](%s)" % p.as_posix() for p in paths)
    assert [Path(x["path"]) for x in select(tmp_path, body)] == [paths[2], paths[3], paths[0]]
    assert not files.select(tmp_path, body, time.time()+1, time.time()+3)
    assert not files.select(tmp_path, body, None, time.time()+3)
    for p in paths[-2:]:
        assert not select(tmp_path, p.as_posix())
    for bad in ("private/one.pdf", ".env/memo.md", ".git/plan.pdf", "work/credentials.txt",
                "report.py", "logs/out.txt", "tests/hello.txt"):
        assert not select(tmp_path, new(tmp_path, bad).as_posix())


def test_citation_and_confinement(tmp_path):
    root = tmp_path / "work"
    pdf = new(root, "chapter A/report.pdf")
    out = new(tmp_path, "outside.pdf")
    expr = ':codex-file-citation{path="%s" purpose="%%s"}' % pdf.as_posix()
    assert len(select(root, expr % "output")) == 1
    assert not select(root, expr % "input")
    for token in ("../outside.pdf", out.as_posix(), "https://host/plan.pdf", "//other/plan.pdf"):
        assert not select(root, "[report](%s)" % token)
    assert not select(root, "[report](https://example.invalid/report.pdf)")


def test_turn_and_parent_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_BRIDGE_ATTACHMENTS","1")
    root = tmp_path / "work"
    p = new(root, "report.md")
    stamp = time.time()
    state = {}
    def feed(kind, t, **extra):
        rec = dict(type="event_msg", timestamp=t,
                   payload=dict(turn_id="turn", type=kind, **extra))
        return list(events._events(rec, state, dict(session_id="thread", cwd=str(root)), 0))
    feed("task_started",stamp-5)
    answer = "[report](%s)" % p.as_posix()
    complete = feed("task_complete",stamp+1,last_agent_message=answer)
    assert len(complete[0]["files"]) == 1 and "path" not in json.dumps(state)
    mon = watch.Monitor(tmp_path/"local")
    mon.ingest(complete, stamp)
    uploader = files.Transfers()
    monkeypatch.setattr(files.artifacts,"_upload",lambda x:dict(
        complete=True,filename=x.name,upload_id="a"*40,size=x.stat().st_size,
        sha256=files.hashlib.sha256(x.read_bytes()).hexdigest()))
    uploader.tick(mon.db, print, stamp)
    assert uploader.active is None
    peer = SimpleNamespace(request=lambda r:dict(ok=True,closed=True,delivery="sent",event=r["event"]))
    mon.deliver(peer,mon.due())
    uploader.tick(mon.db, print, stamp+1)
    uploader.active[1].result(timeout=4)
    uploader.tick(mon.db, print, stamp+2)
    row = mon.db.execute("SELECT * FROM outgoing").fetchone()
    msg = json.loads(row["request"])
    assert msg["type"]=="file" and msg["parent"]==watch.key("thread","turn","end")
    code=watch.key("thread","turn","end")[:5].upper()
    assert msg["artifact"]["filename"]==f"【桌面 {code}】report.txt" and p.is_file()
    assert str(root) not in str(msg)
    mon.deliver(peer,row)
    mon.ingest(complete,stamp+5)
    assert not mon.db.execute("SELECT * FROM pending_files").fetchall()
    assert not mon.db.execute("SELECT * FROM outgoing").fetchall()
    uploader.pool.shutdown()
    mon.db.close()


def test_changed_and_sensitive_never_uploaded(tmp_path, monkeypatch):
    monkeypatch.setattr(files.artifacts,"_upload",lambda x:pytest.fail("must not upload"))
    p = new(tmp_path, "report.txt")
    first = select(tmp_path,p.as_posix())[0]
    p.write_bytes(b"updated")
    with pytest.raises(ValueError):
        files._transfer(first)
    p.write_bytes(b"password=fixture")
    with pytest.raises(ValueError):
        files._transfer(select(tmp_path,p.as_posix())[0])


def test_failure_stops_upload(tmp_path):
    mon = watch.Monitor(tmp_path/"local")
    now = time.time()
    candidate = select(tmp_path, new(tmp_path).as_posix())
    with mon.db:
        files.schedule(mon.db,"parent","thread","last",candidate,now)
        mon.db.execute("INSERT INTO settled VALUES('parent','poll','failed',?)",(now,))
    q = files.Transfers()
    q.tick(mon.db, print, now)
    assert not q.active and not mon.db.execute("SELECT * FROM pending_files").fetchall()
    q.pool.shutdown()
    mon.db.close()


def test_no_files_when_disabled_or_private(tmp_path, monkeypatch):
    item = select(tmp_path, new(tmp_path).as_posix())
    assert item
    mon = watch.Monitor(tmp_path/"local")
    event = dict(session_id="thread", kind="complete", turn_id="turn", text="OK", files=item)
    monkeypatch.delenv("CODEX_BRIDGE_ATTACHMENTS", raising=False)
    mon.ingest([event])
    monkeypatch.setenv("CODEX_BRIDGE_ATTACHMENTS","1")
    mon.ingest([dict(event, turn_id="next", text="password")])
    assert not mon.db.execute("SELECT * FROM pending_files").fetchall()
    mon.db.close()
