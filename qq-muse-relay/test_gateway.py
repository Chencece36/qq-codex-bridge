"""Synthetic transport fixtures. No bot, subprocess, DNS lookup or network required."""
import base64
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "front"))
import qq_front as front
import muse
import native
import qq_transfer as store
import stage_qq_windows as stage
import public_config


def fake_ssh(op, src, dst):
    src.seek(0)
    store.serve(op, src, dst)
    dst.seek(0)


class GatewayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        for ctx in [
            patch.dict(os.environ, FRONT_HOME=str(self.home), QQ_OWNER_OPENID="fixture",
                       QQ_APP_ID="fixture-app",
                       QQ_PROACTIVE="0", QQ_MUSE_ENABLED="0", CODEX_BRIDGE_SSH="example",
                       CODEX_BRIDGE_REMOTE_DIR="~/qq-codex-bridge"),
            patch.object(Path, "home", return_value=self.home),
            patch.object(stage, "exchange", side_effect=fake_ssh),
            patch.object(front.Http, "_call", side_effect=AssertionError("unexpected network")),
        ]:
            ctx.start()
            self.addCleanup(ctx.stop)
        public_config.verify_home(initialize=True)
        import qq_adapter
        import server
        self.adapter = qq_adapter
        root = patch.object(server, "ROOT", self.home / "mobile_codex")
        root.start()
        self.addCleanup(root.stop)
        self.server = server
        self.bot = front.Gateway()
        self.bot.tokens = Mock()
        self.bot.http = Mock()
        self.sender = front.Sender(self.bot)
        self.sender._post = Mock(return_value={})
        self.msg = {"id": "synthetic", "content": "Codex 状态", "author": {"user_openid": "fixture"},
                    "timestamp": datetime.now(timezone.utc).isoformat()}

    def test_private_queue_and_duplicate_ingress(self):
        self.bot.dispatch("GROUP_AT_MESSAGE_CREATE", self.msg)
        self.bot.dispatch("C2C_MESSAGE_CREATE", dict(self.msg, author={"user_openid": "stranger"}))
        self.bot.dispatch("C2C_MESSAGE_CREATE", dict(self.msg, group_openid="group"))
        self.assertFalse((self.home / "outbox").exists())
        for _ in range(2):
            self.bot.dispatch("C2C_MESSAGE_CREATE", self.msg)
        front.drain(self.sender)
        front.drain(self.sender)
        self.sender._post.assert_called_once()
        path, payload = self.sender._post.call_args.args
        self.assertEqual(path, "/v2/users/fixture/messages")
        self.assertEqual(payload["msg_seq"], 1)
        self.assertEqual(payload["msg_id"], self.msg["id"])
        self.assertEqual(len(list((self.home / "outbox/sent").glob("*.result.json"))), 1)

    def test_reject_unknown_target_and_proactive(self):
        packet = dict(channel="qq", reply=dict(target="user", user_openid="fixture"),
                      proactive=True, bubbles=[dict(type="text", text="hello")])
        with self.assertRaises(ValueError):
            self.sender.send(packet)
        packet["reply"]["user_openid"] = "other"
        self.sender.proactive = True
        with self.assertRaises(ValueError):
            self.sender.send(packet)
        self.sender._post.assert_not_called()

    def test_ambiguous_send_never_repeated(self):
        self.sender._post.side_effect = TimeoutError
        self.bot.dispatch("C2C_MESSAGE_CREATE", self.msg)
        front.drain(self.sender)
        front.drain(self.sender)
        self.sender._post.assert_called_once()
        self.assertEqual(len(list((self.home / "outbox/failed").glob("*.result.json"))), 1)

    def test_muse_is_separate(self):
        with self.assertRaises(ValueError):
            muse.exchange({"op": "poll"})
        with patch.dict(os.environ, QQ_MUSE_ENABLED="1", FRONT_HOME=str(self.home / "muse")):
            public_config.verify_home(initialize=True)
            bot = front.Gateway()
            self.assertNotEqual(bot.identify("test")["d"]["intents"],
                                self.bot.identify("test")["d"]["intents"])
            with patch.object(self.adapter, "intercept") as intercept:
                bot.dispatch("C2C_MESSAGE_CREATE", self.msg)
                bot.dispatch("C2C_MESSAGE_CREATE", self.msg)
                intercept.assert_not_called()
            incoming = muse.exchange({"op": "poll"})["message"]
            self.assertEqual(incoming["text"], self.msg["content"])
            self.assertIsNone(muse.exchange({"op": "poll"})["message"])
            reply = dict(op="reply", id=incoming["id"], text="ok")
            self.assertEqual(muse.exchange(reply)["status"], "queued")
            self.assertEqual(muse.exchange(reply)["status"], "unavailable")
            with patch.dict(os.environ, QQ_MUSE_ENABLED="0"), self.assertRaises(PermissionError):
                public_config.load_env()

    def test_storage_pin_requires_gateway_and_matches_owner_app_and_role(self):
        handle = store.stage(self.home / "inbox-media", "sample.pdf", io.BytesIO(b"fixture"))
        self.assertRegex((self.home / ".identity").read_text(), r"^[0-9a-f]{64}$")
        for changes in [{"QQ_APP_ID": "another"}, {"QQ_OWNER_OPENID": "other"}, {"QQ_MUSE_ENABLED": "1"}]:
            with self.subTest(changes=changes), patch.dict(os.environ, **changes):
                with self.assertRaises(PermissionError):
                    front.Gateway()
                with self.assertRaises(PermissionError):
                    public_config.verify_home(initialize=True)
                for mode in ("list", "get", "put"):
                    with self.assertRaises(PermissionError):
                        store.serve(mode, io.BytesIO(json.dumps(handle).encode()), io.BytesIO())
                if changes.get("QQ_MUSE_ENABLED"):
                    with self.assertRaises(PermissionError):
                        muse.exchange({"op": "poll"})
        self.assertEqual(stage.retrieve(), [handle])
        new = self.home / "new"
        new.mkdir(mode=0o700)
        with patch.dict(os.environ, FRONT_HOME=str(new), QQ_APP_SECRET="synthetic-only"):
            with self.assertRaises(PermissionError):
                store.serve("list", io.BytesIO(), io.BytesIO())
            legacy = new / "existing"
            legacy.touch()
            with self.assertRaises(PermissionError):
                public_config.load_env(gateway=True)
            legacy.unlink()
            public_config.load_env(gateway=True)
            self.assertEqual(public_config.verify_home(), new)

    def test_mixed_chat_metadata_never_reaches_handlers(self):
        with patch.dict(os.environ, QQ_MUSE_ENABLED="1", FRONT_HOME=str(self.home / "muse")):
            public_config.verify_home(initialize=True)
            dedicated = front.Gateway()
        import qq_menu
        with patch.object(muse, "enqueue") as enqueue, patch.object(self.adapter, "intercept") as intercept, \
                patch.object(qq_menu, "handle") as handle:
            for bot in (self.bot, dedicated):
                for extra in (dict(chat_type=1), dict(scene="group"), dict(group_openid="other"),
                              dict(guild_id="other"), dict(channel_id="other"), dict(group_member_openid="other")):
                    wrong = dict(self.msg, attachments=[{"filename": "document.pdf"}], **extra)
                    bot.dispatch("C2C_MESSAGE_CREATE", wrong)
                    bot.dispatch("INTERACTION_CREATE", wrong)
            enqueue.assert_not_called()
            intercept.assert_not_called()
            handle.assert_not_called()

    def test_muse_numbered_choices_are_editable_plain_replies(self):
        import qq_menu
        with patch.dict(os.environ, QQ_MUSE_ENABLED="1", FRONT_HOME=str(self.home / "muse")), \
                patch.object(self.adapter, "intercept") as intercept, patch.object(qq_menu, "handle") as handle:
            public_config.verify_home(initialize=True)
            bot = front.Gateway()
            sender = front.Sender(bot)
            sender._post = Mock(return_value={})
            bot.dispatch("C2C_MESSAGE_CREATE", self.msg)
            incoming = muse.exchange({"op": "poll"})["message"]
            reply = dict(op="reply", id=incoming["id"], text="选择一个主题")
            for choices in (["A"], ["A", "A"], ["A", "B\nC"], ["A", {"action": "exec"}]):
                with self.assertRaises(ValueError):
                    muse.exchange(dict(reply, choices=choices))
            with self.assertRaises(ValueError):
                muse.exchange(dict(reply, permission=True))
            self.assertEqual(muse.exchange(dict(reply, choices=["A", "B"]))["status"], "queued")
            front.drain(sender)
            payload = sender._post.call_args.args[1]
            self.assertIn("一、A\n二、B", payload["content"])
            actions = [b["action"] for b in payload["keyboard"]["content"]["rows"][0]["buttons"]]
            self.assertEqual(actions, [dict(type=2, permission={"type": 2}, data=d, enter=False, reply=False)
                                       for d in ("1", "2")])
            bot.dispatch("INTERACTION_CREATE", {"id": "ignored", "user_openid": "fixture"})
            bot.dispatch("C2C_MESSAGE_CREATE", dict(self.msg, id="second", content="2"))
            self.assertEqual(muse.exchange({"op": "poll"})["message"]["text"], "2")
            intercept.assert_not_called()
            handle.assert_not_called()

    def test_muse_menu_fallback_only_after_definite_rejection(self):
        with patch.dict(os.environ, QQ_MUSE_ENABLED="1", FRONT_HOME=str(self.home / "muse")):
            public_config.verify_home(initialize=True)
            sender = front.Sender(front.Gateway())
            packet = dict(channel="qq", reply=dict(target="user", user_openid="fixture", msg_id="q1"),
                          in_reply_to_enqueued_ts=time.time(), mobile_keyboard={"muse_choices": 2},
                          bubbles=[dict(type="text", text="numbered")])
            sender._post = Mock(side_effect=[front.QQError(403), {}])
            sender.send(packet)
            first, second = sender._post.call_args_list
            self.assertIn("keyboard", first.args[1])
            self.assertNotIn("keyboard", second.args[1])
            self.assertEqual(second.args[1]["msg_seq"], 2)
            sender._post = Mock(side_effect=TimeoutError)
            with self.assertRaises(TimeoutError):
                sender.send(packet)
            sender._post.assert_called_once()
            with self.assertRaises(ValueError):
                sender.send(dict(packet, mobile_keyboard={"qid": "C123456", "choices": ["A"]}))
            with self.assertRaises(ValueError):
                sender.send(dict(packet, bubbles=[{"type": "file"}]))

    def test_idle_gateway_sweeps_expired_files_and_old_delivery_claims(self):
        areas = [self.home / name for name in ("inbox-media", "outbox-media")]
        for area in areas:
            store.stage(area, "sample.txt", io.BytesIO(b"contents"))
        self.bot.dispatch("C2C_MESSAGE_CREATE", self.msg)
        out = self.home / "outbox"
        source, = out.glob("qq-*.json")
        active = source.with_suffix(".json.sending")
        source.rename(active)
        front.cleanup()
        self.assertTrue(active.exists())
        for area in areas:
            self.assertEqual(len(list((area / "originals").iterdir())), 2)
        with patch.object(time, "time", return_value=time.time() + store.TTL + 10):
            front.cleanup()
        for area in areas:
            self.assertFalse(any((area / "originals").iterdir()))
        self.assertFalse(active.exists())
        self.assertEqual(self.adapter._status(source), "unknown")
        front.drain(self.sender)
        self.sender._post.assert_not_called()

    def test_terminal_outbox_retains_only_receipts(self):
        route = dict(channel="qq", owner="fixture", msg_id="test", ts=time.time())
        for token, success in (("good", True), ("bad", False)):
            text = "SYNTHETIC BODY"
            self.assertEqual(self.adapter.deliver(token, route, text), "queued")
            out = self.home / "outbox"
            source, = out.glob("qq-*.json")
            self.sender._post.side_effect = None if success else front.QQError(400)
            front.drain(self.sender)
            status = "sent" if success else "failed"
            self.assertEqual(self.adapter.deliver(token, route, text), status)
            self.assertEqual(self.adapter._status(source), status)
            folder = out / status
            receipt, = folder.iterdir()
            self.assertEqual(json.loads(receipt.read_text()), {"ok": success})
            self.assertFalse(source.exists() or source.with_suffix(".json.sending").exists())
            # Scrub packets left beside receipts by an older gateway, too.
            legacy = folder / source.name
            legacy.write_text(text, encoding="utf-8")
            front.cleanup()
            self.assertFalse(legacy.exists())
            self.assertEqual(self.adapter._status(source), status)

    def test_attachment_round_trip_and_no_overwrite(self):
        data = "合成附件".encode("utf-8")
        incoming = store.stage(self.home / "inbox-media", "输入.txt", io.BytesIO(data))
        self.assertEqual(stage.retrieve(), [incoming])
        dest = self.home / "结果.txt"
        stage.retrieve(incoming["upload_id"], dest)
        self.assertEqual(dest.read_bytes(), data)
        with self.assertRaises(FileExistsError):
            stage.retrieve(incoming["upload_id"], dest)
        receipt = stage.put(dest)
        import artifacts
        bubble = artifacts.bubble({k: receipt[k] for k in ("filename", "size", "sha256", "upload_id")},
                                  self.home)
        self.sender._post.side_effect = [{"file_info": "example"}, {}]
        self.sender.send(dict(channel="qq", reply=dict(target="user", user_openid="fixture", msg_id="x"),
                              bubbles=[bubble], in_reply_to_enqueued_ts=time.time()))
        first, second = self.sender._post.call_args_list
        self.assertFalse(first.args[1]["srv_send_msg"])
        self.assertEqual(base64.b64decode(first.args[1]["file_data"]), data)
        self.assertEqual(second.args[1]["media"], {"file_info": "example"})
        self.assertNotIn("path", bubble)

    def test_private_incoming_file_and_redirect_filter(self):
        class Response(io.BytesIO):
            status = 200

            def getheader(self, key):
                return "https://example.invalid/file" if key == "Location" else "4"

        entry = dict(filename="report.pdf", url="https://media.qq.com/file", size=4)
        event = dict(self.msg, content="", attachments=[entry])
        self.bot.dispatch("C2C_MESSAGE_CREATE", event)
        self.bot.dispatch("C2C_MESSAGE_CREATE", event)
        with patch.object(native, "_HTTPS") as http:
            http.return_value.getresponse.return_value = Response(b"demo")
            self.assertTrue(muse.download_one("fixture", native.download))
            self.assertFalse(muse.download_one("fixture", native.download))
            self.assertEqual(stage.retrieve()[0]["filename"], "report.pdf")
            redirect = Response()
            redirect.status = 302
            http.return_value.getresponse.return_value = redirect
            with self.assertRaises(ValueError):
                native.download(entry)
            self.assertEqual(http.call_count, 2)

    def test_multipart_wire_protocol(self):
        post = Mock(side_effect=[{"upload_id": "u", "block_size": "3", "parts": [
            {"index": "2", "presigned_url": "second"}, {"index": 1, "presigned_url": "first"}]},
            {}, {}, {"file_info": "uploaded"}])
        with patch.object(native, "_part", return_value="digest") as put:
            info = native._multipart(post, "/v2/users/fixture", io.BytesIO(b"12345"), 5, "a.pdf")
        self.assertEqual([call.args[0] for call in put.call_args_list], ["first", "second"])
        self.assertEqual([call.args[2] for call in put.call_args_list], [3, 2])
        self.assertEqual(post.call_args.args[1], {"upload_id": "u"})
        self.assertEqual(info["file_info"], "uploaded")

    def test_reject_arbitrary_paths_and_untrusted_hosts(self):
        for bad in ["../escape", ".env", "CON.txt", "x/key", "x\n.bin"]:
            with self.assertRaises(ValueError):
                store.safe_name(bad)
        for url in ["https://qq.com.example.invalid/f", "https://user@cdn.qq.com/file",
                    "http://cdn.qq.com/file", "https://cdn.qq.com:1234/file"]:
            with self.assertRaises(ValueError):
                native.target(url, native.CDN)
        for bad in ["-option", "a;exit", "a b"]:
            with patch.dict(os.environ, CODEX_BRIDGE_SSH=bad), self.assertRaises(ValueError):
                stage.ssh_args("get")
        with self.assertRaises(ValueError):
            store.stage(self.home / "outbox-media", "a.pdf", io.BytesIO(b"x"), 2)
        with self.assertRaises(ValueError):
            store.prepare(self.home / "outbox-media", {"path": "input"})


if __name__ == "__main__":
    unittest.main()
