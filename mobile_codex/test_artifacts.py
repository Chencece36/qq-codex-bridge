"""Temporary file fixtures only. No SSH, no QQ API, no real user data."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

import artifacts as a


JID = "1A2B3C"


def meta(name, payload):
    return dict(upload_id="a"*40, filename=name, sha256=hashlib.sha256(payload).hexdigest(),
                size=len(payload))


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "ROOT", tmp_path / "jobs")
    work = a.ROOT / JID
    work.mkdir(parents=True)
    calls = []

    def upload(path):
        assert not path.is_relative_to(work)
        calls.append(path)
        return dict(meta(path.name, path.read_bytes()), complete=True, expires=123)

    def run(answer, ok=True):
        (work / a.ANSWER).write_text(answer + "\n", "utf-8")
        return a.stage_results(JID, ok, answer)

    monkeypatch.setattr(a, "_upload", upload)
    return SimpleNamespace(work=work, calls=calls, run=run)


def test_only_explicit_named_deliverables(job):
    first = job.work / "报告 最终版 (1).docx"
    second = job.work / "成品" / "图表.png"
    second.parent.mkdir()
    files = [first, second, job.work / "另一个成品.txt", job.work / "不回传.csv"]
    for path in files:
        path.write_bytes(path.name.encode())
    answer = "成果 [下载](" + first.as_posix().replace(" ", "%20") + ")\n"
    answer += "「报告 最终版 (1).docx」\n成品/图表.png\n另一个成品.txt"
    assert job.run(answer) == [meta(p.name, p.name.encode()) for p in files[:3]]
    assert len(job.calls) == 3 and not any(p.exists() for p in job.calls)


def test_plain_path_and_nested_kept(job):
    p = job.work / "结果.xlsx"
    p.write_bytes(b"data")
    assert job.run("成品：" + str(p) + "。") == [meta(p.name, b"data")]


def test_external_link_display_name_does_not_send_local_file(job):
    (job.work / "report.pdf").write_bytes(b"private")
    assert job.run("[report.pdf](//example.invalid/report.pdf)\nother/report.pdf\n../report.pdf") == []
    assert job.calls == []


def test_reject_working_materials_and_credentials(job):
    names = ["AGENTS.md", "secret.pdf", "notes.py", "code.zip", "配置表.csv",
             "草稿.docx", "private.png", ".hidden.txt", "session.txt", "data.json",
             "中间结果.xlsx", "隐私报告.pptx", "密码.txt", "credential.txt", "report.txt"]
    for name in names:
        (job.work / name).write_bytes(b"plain")
    (job.work / "report.txt").write_bytes(b"Authorization: Bearer synthetic")
    assert job.run("\n".join([*names, a.ANSWER])) == []
    assert job.calls == []


def test_reject_hardlinks_and_oversized_results(job):
    target = job.work.parent / "external"
    target.write_bytes(b"external")
    (job.work / "result.pdf").hardlink_to(target)
    with (job.work / "too-big.mp4").open("wb") as f:
        f.truncate(a.LIMIT + 1)
    assert job.run("result.pdf\ntoo-big.mp4") == []
    assert job.calls == []


def test_reparse_flag_fails_closed(job, monkeypatch):
    original = Path.lstat
    p = job.work / "linked.txt"
    p.write_text("file")
    monkeypatch.setattr(Path, "lstat", lambda path: SimpleNamespace(st_file_attributes=0x400)
                        if path == p else original(path))
    assert job.run("linked.txt") == []
    assert job.calls == []


def test_verify_job_receipt(job):
    p = job.work / "file.txt"
    p.write_text("data")
    assert not a.stage_results(JID, True, p.name)
    assert not job.run(p.name, ok=False)
    assert not a.stage_results(JID, True, "注意 " + p.name)
    assert not a.stage_results("../ABC", True, p.name)
    later = (job.work / a.ANSWER).stat().st_mtime + 60
    os.utime(p, (later, later))
    assert not a.stage_results(JID, True, p.name)
    assert job.calls == []


def test_staging_failure_keeps_text(job, monkeypatch):
    (job.work / "file.txt").write_bytes(b"payload")
    def fail(path):
        raise subprocess.CalledProcessError(1, [])
    monkeypatch.setattr(a, "_upload", fail)
    assert not job.run("file.txt")
    monkeypatch.setattr(a, "_upload", lambda p: dict(meta(p.name, b"wrong"), complete=True))
    assert not job.run("file.txt")


def test_isolated_helper_receives_only_temp_copy(monkeypatch, tmp_path):
    script = tmp_path / "stage_qq_windows.py"
    monkeypatch.setattr(a, "REPO", tmp_path)
    source = tmp_path / "finished.txt"
    source.write_bytes(b"ok")
    with pytest.raises(ValueError):
        a._upload(source)
    script.write_bytes(b"test helper")

    def fake_run(cmd, **kwargs):
        assert cmd[1:] == ["-I", "-B", str(script), str(source)]
        assert kwargs["cwd"] == str(tmp_path)
        return SimpleNamespace(stdout=json.dumps({"complete": True}))

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert a._upload(source)["complete"]


def test_private_native_bubble(monkeypatch, tmp_path):
    item = meta("report.pdf", b"data")
    out = tmp_path / "outbox-media"
    def prepare(folder, entry, sniff, *, allow_path):
        assert folder == out and allow_path is False
        assert entry == {"kind": "file", "delivery": "native",
                         "filename": item["filename"], "upload_id": item["upload_id"]}
        return dict(type="file", filename=entry["filename"], upload_id=item["upload_id"])
    mod = SimpleNamespace(locked=contextlib.nullcontext,
                          meta=lambda folder, key: dict(item, complete=True),
                          prepare=prepare)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setitem(sys.modules, "qq_transfer", mod)
    assert a.bubble(item, tmp_path) == dict(type="file", filename="report.pdf", upload_id=item["upload_id"])
    for bad in ({"size": a.LIMIT + 1}, {"sha256": "0" * 64}, {"path": "x"},
                {"filename": "../private.txt"}, {"delivery": "link"}, {"upload_id": "../file"}):
        with pytest.raises(ValueError):
            a.bubble(dict(item, **bad), tmp_path)


@pytest.mark.parametrize("sample", [
    "不要发送 [图](report.pdf)",
    "这份 [文件](report.pdf) 不用回传",
    "示例：[文件](report.pdf)",
    "输入：[文件](report.pdf)",
    "[输入文件](report.pdf)",
    "输入文件：report.pdf",
    "do not send: report.pdf",
    "仅供参考 report.pdf",
    "执行 cat report.pdf",
    "\x60[下载](report.pdf)\x60",
    '\x60:codex-file-citation{purpose="output" path="report.pdf"}\x60',
    "    report.pdf",
    "~~~\nreport.pdf\n~~~",
    "\x60\x60\x60\x60md\n\x60\x60\x60\nreport.pdf\n\x60\x60\x60\x60",
    "[附件][item]\n~~~\n[item]: report.pdf\n~~~",
    "[report.pdf](https://example.org/different.pdf)",
])
def test_example_and_exclusion_never_stage(job, sample):
    (job.work / "report.pdf").write_bytes(b"synthetic")
    assert job.run(sample) == [] and not job.calls


def test_output_formats_and_fallback(job, monkeypatch):
    names = ["报告.png", "报告.pdf", "结果.xlsx", "清单.csv"]
    for name in names:
        (job.work/name).write_bytes(name.encode())
    answer = "报告.png\n报告.pdf\n结果.xlsx\n附件：\x60清单.csv\x60\n[清单](清单.csv)"
    assert [x["filename"] for x in job.run(answer)] == names[1:]
    failures = []
    def check(path, digest):
        if path.suffix == ".pdf":
            raise ValueError("rejected")
    sent = a.stage_results(JID, True, answer, verify_copy=check, on_error=lambda *f: failures.append(f))
    assert not failures
    assert [x["filename"] for x in sent] == [names[0], *names[2:]]
