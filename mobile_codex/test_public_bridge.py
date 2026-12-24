"""Exercise the public gateway contract using only a temporary outbox and mocks."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import bridge_config as config
import qq_adapter
import runner
import server
import suggestions
import worker


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("QQ_APP_ID", "mock-app")
    monkeypatch.delenv("QQ_APP_SECRET", raising=False)
    monkeypatch.setenv("QQ_OWNER_OPENID", "mock-user")
    monkeypatch.setenv("FRONT_HOME", str(tmp_path))
    monkeypatch.setenv("QQ_MUSE_ENABLED", "0")
    monkeypatch.setenv("QQ_PROACTIVE", "1")
    monkeypatch.setattr(server, "ROOT", tmp_path / "mobile_codex")
    monkeypatch.setattr(worker, "STATE", tmp_path / "state")
    monkeypatch.setattr(worker, "JOBS", tmp_path / "jobs")
    return tmp_path


def inbound(**extra):
    message = dict(id="fixture", author={"user_openid": "mock-user"}, content="Codex 起草会议纪要",
                   timestamp=datetime.now(timezone.utc).isoformat())
    return {**message, **extra}


def test_config_requires_one_owner_and_rejects_shared_data(local, monkeypatch):
    server.report()
    monkeypatch.setenv("QQ_OWNER_OPENID", "another-user")
    with pytest.raises(PermissionError):
        server.report()
    for value in ("", "x y", "user1,user2", "../name"):
        monkeypatch.setenv("QQ_OWNER_OPENID", value)
        with pytest.raises(ValueError):
            config.owner()
    monkeypatch.setenv("QQ_MUSE_ENABLED", "1")
    with pytest.raises(SystemExit):
        config.check_worker_config()


def test_import_does_not_read_local_settings(local, monkeypatch):
    import runpy

    fake = SimpleNamespace(load_env=Mock(side_effect=AssertionError("unexpected config read")))
    monkeypatch.setitem(sys.modules, "public_config", fake)
    runpy.run_path(str(config.REPO / "mobile_codex" / "bridge_config.py"))
    fake.load_env.assert_not_called()


def test_worker_requires_prebound_app_and_owner(local, monkeypatch):
    monkeypatch.syspath_prepend(str(config.REPO / "qq-mcp"))
    import public_config

    home = local / "gateway"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("FRONT_HOME", str(home))
    with pytest.raises(PermissionError):
        config.check_worker_config()
    public_config.verify_home(initialize=True)
    config.check_worker_config()
    for key in ["QQ_OWNER_OPENID", "QQ_APP_ID"]:
        with monkeypatch.context() as patch:
            patch.setenv(key, "switch")
            with pytest.raises(PermissionError):
                config.check_worker_config()


def test_fixed_alias_and_remote_scripts(local, monkeypatch):
    monkeypatch.setenv("SystemRoot", str(local))
    monkeypatch.delenv("CODEX_BRIDGE_REMOTE_DIR", raising=False)
    for alias in ("", "-oTest", "user@example", "multi word", "bad;cmd"):
        monkeypatch.setenv("CODEX_BRIDGE_SSH", alias)
        with pytest.raises(ValueError):
            worker.ssh()
    monkeypatch.setenv("CODEX_BRIDGE_SSH", "test-host")
    args = worker.ssh()
    assert "StrictHostKeyChecking=yes" in args
    assert args[-2] == "test-host" and args[-1].endswith("server.py serve")
    for location in ("../folder", "/root/../other", "~/bad;cmd", "/abc\nxyz", "relative"):
        monkeypatch.setenv("CODEX_BRIDGE_REMOTE_DIR", location)
        with pytest.raises(ValueError):
            worker.ssh("desktop")


@pytest.mark.parametrize("message", [
    {"group_openid": "group"}, {"guild_id": "group"}, {"channel_id": "channel"},
    {"group_member_openid": "group"}, {"scene": "group"}, {"chat_type": 1},
    {"author": {"user_openid": "other"}}, {"author": {"member_openid": "mock-user"}},
    {"author": {"id": "mock-user", "group_openid": "group"}}, {"timestamp": None},
])
def test_no_cross_chat_entry(local, message):
    ingress = SimpleNamespace(owner=lambda _: True)
    assert qq_adapter.intercept("C2C_MESSAGE_CREATE", inbound(**message), ingress, True)
    assert not (server.ROOT / "queue.db").exists()


def test_gateway_private_message_to_queue_and_receipt(local, monkeypatch):
    monkeypatch.syspath_prepend(str(config.REPO / "qq-muse-relay" / "front"))
    monkeypatch.setattr(sys, "path", sys.path.copy())
    import qq_front
    import public_config

    public_config.verify_home(initialize=True)
    gateway = qq_front.Gateway()
    gateway.http = Mock()
    gateway.tokens = Mock()
    gateway.http._call.return_value = {}
    sender = qq_front.Sender(gateway)
    gateway.dispatch("GROUP_AT_MESSAGE_CREATE", inbound())
    assert not (server.ROOT / "queue.db").exists()
    gateway.dispatch("C2C_MESSAGE_CREATE", inbound())
    gateway.dispatch("C2C_MESSAGE_CREATE", inbound())
    assert server.report()["jobs"] == {"waiting": 1}
    qq_front.drain(sender)
    gateway.http._call.assert_called_once()
    assert gateway.http._call.call_args.args[1].endswith("/users/mock-user/messages")
    job = server.exchange({"worker": "1"*32})["job"]
    assert job["prompt"] == "起草会议纪要"
    assert set(job) == {"id", "prompt"}


def test_followup_only_resolves_a_validated_local_job(local):
    (worker.JOBS / "ABCDEF").mkdir(parents=True)
    assert str(worker.JOBS / "ABCDEF") in worker.task_prompt(dict(prompt="summary", parent="ABCDEF"))
    for parent in ("../outside", "ABCDEF/child", "FFFFFF", 1234):
        with pytest.raises(ValueError):
            worker.task_prompt(dict(prompt="summary", parent=parent))
    items = suggestions.predict("整理", "已整理会议纪要。", [{"filename": "summary.docx"}])
    assert all(i["instruction"] == suggestions.catalog()[i["label"]] for i in items)
    assert 1 <= len(items) <= 3
    assert suggestions.predict("整理", "缺少资料。", [{"filename": "summary.docx"}]) == []


def test_worker_environment_excludes_bridge_and_bot_secrets(local, monkeypatch):
    monkeypatch.setenv("CODEX_BRIDGE_SSH", "not-for-the-child")
    monkeypatch.setenv("QQ_APP_SECRET", "mock")
    monkeypatch.setenv("CODEX_BRIDGE_CLI", "relative/codex.exe")
    assert not runner.ready()
    assert not {"QQ_APP_SECRET", "CODEX_BRIDGE_SSH", "QQ_OWNER_OPENID"} & runner._environment().keys()
    with pytest.raises(ValueError):
        config._directory("CODEX_BRIDGE_CLI", Path(local))


def test_desktop_excludes_mobile_and_state_subtrees(local, monkeypatch):
    import desktop_files
    import time

    start = time.time() - 1
    for setting in ["JOBS", "STATE"]:
        root = local / setting.lower()
        monkeypatch.setattr(desktop_files, setting, root)
        root.mkdir()
        report = root / "report.txt"
        report.write_text("fixture", encoding="utf8")
        end = time.time() + 1
        assert desktop_files.select(str(local), report.as_posix(), start, end) == []
        assert desktop_files.select(str(root), report.name, start, end) == []
