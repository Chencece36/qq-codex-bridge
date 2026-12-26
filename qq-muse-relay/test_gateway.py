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

    def test_receipt_driven_batch_finishes_with_worker_disconnected(self):
        """A lost SSH response must neither repeat the job nor strand its files."""
        self.bot.proactive = True
        self.sender.max_replies = 3
        self.sender.proactive = True
        payloads = [f"measurement {i}".encode() for i in range(14)]
        items = []
        for i,data in enumerate(payloads):
            rec = store.stage(self.home / "outbox-media", f"file{i}.txt", io.BytesIO(data))
            items.append({k:rec[k] for k in ("filename", "size", "upload_id", "sha256")})
        def post(path,body):
            self.assertTrue(path.startswith("/v2/users/fixture/"))
            return {"file_info":"synthetic"} if path.endswith("/files") else {}
        self.sender._post.side_effect = post
        self.bot.dispatch("C2C_MESSAGE_CREATE", dict(self.msg, content="Codex 整理结果"))
        front.pump(self.sender)
        worker = "b" * 32
        jid = self.server.exchange({"worker":worker})["job"]["id"]
        msg = dict(worker=worker, complete=dict(id=jid,ok=True,text="整理完成",files=items+[items[1]]))
        self.assertEqual(self.server.exchange(msg),self.server.exchange(msg))
        self.server.flush()
        # The Windows worker makes no further calls.
        for _ in range(20):
            front.pump(self.sender)
        states=self.server.report()["notices"]
        self.assertEqual(states, {"sent":16})
        calls = [call.args for call in self.sender._post.call_args_list]
        uploads = [base64.b64decode(b["file_data"]) for path,b in calls if path.endswith("/files")]
        self.assertEqual(uploads,payloads)
        msgs = [b for path,b in calls if path.endswith("/messages")]
        self.assertEqual([m.get("msg_seq") for m in msgs[:3]], [1,2,3])
        self.assertTrue(all("msg_id" not in m and "msg_seq" not in m for m in msgs[3:]))
        self.assertFalse(list((self.home/"outbox").glob("qq-*.json")))

    def test_desktop_preview_and_text_are_delivered_to_owner_once(self):
        import desktop_relay as desk
        import desktop_watch as watch
        import desktop_files as files
        import artifacts
        from types import SimpleNamespace

        self.sender.proactive = True
        self.sender._post.side_effect = lambda path, body: (
            {"file_info":"synthetic"} if path.endswith("/files") else {})
        project = self.home / "project"
        project.mkdir()
        paths = [project / f"record{i}.txt" for i in range(5)]
        for i, path in enumerate(paths):
            path.write_text(f"series {i}",encoding="utf-8")
        body = ('**测量结束**\n:codex-annotation{index="1" id="sample"} 数据齐全。\n'
                + "\n".join(f"[下载]({p.as_posix()})" for p in paths))
        picked = files.select(project,body,time.time()-5,time.time()+2)
        self.assertEqual(len(picked),5)
        def upload(src):
            with src.open("rb") as f:
                return store.stage(self.home / "outbox-media", src.name, f)
        monitor = watch.Monitor(self.home/"local")
        q = files.Transfers()
        client = SimpleNamespace(request=desk.exchange)
        event = dict(kind="complete",session_id="session",turn_id="task",text=body,files=picked)
        try:
            with patch.dict(os.environ,CODEX_BRIDGE_ATTACHMENTS="1"), patch.object(artifacts,"_upload",upload):
                monitor.ingest([event])
                for _ in range(len(picked)+1):
                    q.tick(monitor.db, lambda _:None)
                    if q.active:
                        q.active[1].result(timeout=20)
                        q.tick(monitor.db, lambda _:None)
                    monitor.deliver(client,monitor.due())
                    front.pump(self.sender)
                    with monitor.db:
                        monitor.db.execute("UPDATE outgoing SET due=0")
                    monitor.deliver(client,monitor.due())
                monitor.ingest([event])
                self.assertIsNone(monitor.due())
                self.assertIsNone(monitor.db.execute("SELECT 1 FROM pending_files").fetchone())
        finally:
            q.pool.shutdown()
            monitor.db.close()
        calls = [call.args for call in self.sender._post.call_args_list]
        self.assertEqual(len(calls),11)
        text = calls[0][1]["content"]
        self.assertIn("测量结束\n数据齐全。", text)
        for raw in ("**","codex-annotation","sample",str(project),"未发送"):
            self.assertNotIn(raw,text)
        self.assertTrue(all(path.startswith("/v2/users/fixture/") and "msg_id" not in payload
                            for path,payload in calls))
        self.assertEqual([base64.b64decode(b["file_data"]) for path,b in calls if path.endswith("/files")],
                         [p.read_bytes() for p in paths])

    def test_native_media_and_opaque_file_handles(self):
        # A one-pixel PNG with a complete image header and trailer.
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        post = Mock(return_value={"file_info":"handle"})
        for name,body,kind in (("figure.png",png,1),("plain.txt",b"note",4),
                               ("clip.mp4",b"\x00\x00\x00\x18ftypisom",2)):
            record=store.stage(self.home/"outbox-media",name,io.BytesIO(body))
            bubble=dict(type="file",filename=name,upload_id=record["upload_id"])
            self.assertEqual(native.upload(post,"/v2/users/fixture",bubble),"handle")
            sent=post.call_args.args[1]
            self.assertEqual(sent["file_type"],kind)
            self.assertEqual(base64.b64decode(sent["file_data"]),body)
            self.assertEqual("file_name" in sent,kind==4)
        post.reset_mock()
        record=store.stage(self.home/"outbox-media","bad.png",io.BytesIO(b"wrong format"))
        with self.assertRaises(ValueError):
            native.upload(post,"/v2/users/fixture",dict(type="file",filename="bad.png",upload_id=record["upload_id"]))
        post.assert_not_called()
        self.assertEqual(native._media_type("large.png",31*1024**2,io.BytesIO(png)),4)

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
        receipt, = (self.home / "outbox/sent").glob("*.result.json")
        self.assertIsNone(json.loads(receipt.read_text())["ok"])
        source = self.home / "outbox" / receipt.name.removesuffix(".result.json")
        self.assertEqual(self.adapter._status(source), "unknown")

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
