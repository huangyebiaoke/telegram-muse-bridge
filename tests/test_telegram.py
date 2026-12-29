#!/usr/bin/env python3
"""Offline tests for telegram.py — mocked HTTP, no network, no real token."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import telegram as tg  # noqa: E402


def make_update(update_id, user_id=111, chat_id=111, text="hi",
                chat_type="private", message_id=None, **msg_extra):
    message = {
        "message_id": message_id if message_id is not None else update_id,
        "date": 1700000000,
        "chat": {"id": chat_id, "type": chat_type},
        "from": {"id": user_id, "username": f"u{user_id}", "first_name": "U"},
    }
    if text is not None:
        message["text"] = text
    message.update(msg_extra)
    return {"update_id": update_id, "message": message}


class FakeClient(tg.TelegramClient):
    def __init__(self, updates_batches=None):
        super().__init__("000000:FAKE-TOKEN-FOR-TESTS")
        self.batches = list(updates_batches or [])
        self.sent = []
        self.media_sent = []
        self.fail_send = None  # exception instance to raise on send

    def get_updates(self, offset=None, timeout=25):
        return self.batches.pop(0) if self.batches else []

    def send_message(self, chat_id, text, options=None):
        if self.fail_send:
            raise self.fail_send
        self.sent.append((chat_id, text, options))
        return {"message_id": len(self.sent)}

    def send_chat_action(self, chat_id, action="typing"):
        self.typing = getattr(self, "typing", [])
        self.typing.append((chat_id, action))
        return True

    def answer_callback_query(self, callback_query_id):
        self.answered = getattr(self, "answered", [])
        self.answered.append(callback_query_id)
        return True

    def send_media(self, kind, chat_id, path, caption=None):
        if self.fail_send:
            raise self.fail_send
        self.media_sent.append((kind, chat_id, str(path), caption))
        return {"message_id": 99}

    def download_file(self, file_id, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"fake-media")
        return dest


class BridgeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {
            "TELEGRAM_BRIDGE_DATA_DIR": str(root / "data"),
            "TELEGRAM_HOOK_STATE_DIR": str(root / "state"),
        })
        self.env.start()
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        (root / "data").mkdir(parents=True)
        (root / "state").mkdir(parents=True)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def bind_owner(self, owner_id=111):
        tg.write_json_atomic(tg.owner_file(),
                             {"owner_id": owner_id, "owner_ids": [owner_id]})

    def queue_messages(self):
        if not tg.pending_path().exists():
            return []
        return tg.read_queue(tg.pending_path())["messages"]


class TestAllowlistAndBind(BridgeTestCase):
    def test_unbound_denies_everyone(self):
        client = FakeClient([[make_update(1, user_id=999)]])
        result = tg.poll_once(client)
        self.assertEqual(result["queued"], 0)
        self.assertEqual(result["dropped_unknown"], 1)
        self.assertEqual(self.queue_messages(), [])

    def test_unknown_sender_dropped_and_recorded(self):
        self.bind_owner(111)
        client = FakeClient([[make_update(1, user_id=999),
                              make_update(2, user_id=111, text="mine")]])
        result = tg.poll_once(client)
        self.assertEqual(result["queued"], 1)
        self.assertEqual(result["dropped_unknown"], 1)
        msgs = self.queue_messages()
        self.assertEqual([m["text"] for m in msgs], ["mine"])
        unknown = tg.read_json(tg.unknown_file(), {})
        self.assertIn("999", unknown)
        self.assertEqual(unknown["999"]["count"], 1)

    def test_bind_first_private_sender_becomes_owner(self):
        client = FakeClient([[
            make_update(1, user_id=555, chat_id=-100, chat_type="group"),
            make_update(2, user_id=777, chat_id=777),
        ]])
        result = tg.bind(client, window_secs=30, poll_timeout=1)
        self.assertEqual(result["status"], "BIND_OK")
        self.assertEqual(result["owner_id"], 777)
        self.assertEqual(tg.owner_ids(), [777])
        self.assertTrue(client.sent)  # welcome message
        # second bind is a no-op
        self.assertEqual(tg.bind(client)["status"], "ALREADY_BOUND")

    def test_bind_timeout(self):
        client = FakeClient([[], []])
        result = tg.bind(client, window_secs=1, poll_timeout=1)
        self.assertEqual(result["status"], "BIND_TIMEOUT")
        self.assertEqual(tg.owner_ids(), [])

    def test_approve_adds_and_clears_unknown(self):
        self.bind_owner(111)
        tg.record_unknown({"id": 999, "username": "x"}, 999)
        tg.approve_sender(999)
        self.assertIn(999, tg.owner_ids())
        self.assertNotIn("999", tg.read_json(tg.unknown_file(), {}))
        client = FakeClient([[make_update(5, user_id=999, chat_id=999)]])
        self.assertEqual(tg.poll_once(client)["queued"], 1)


class TestPollQueueOffset(BridgeTestCase):
    def test_dedupe_by_update_and_message(self):
        self.bind_owner()
        batch = [make_update(1), make_update(1),  # same update twice
                 make_update(2, message_id=1)]    # same message, new update
        client = FakeClient([batch, [make_update(1)]])  # redelivery later
        r1 = tg.poll_once(client)
        self.assertEqual(r1["queued"], 1)
        r2 = tg.poll_once(client)
        self.assertEqual(r2["queued"], 0)
        self.assertEqual(len(self.queue_messages()), 1)

    def test_offset_committed_after_queue_write(self):
        self.bind_owner()
        client = FakeClient([[make_update(10), make_update(11)]])
        tg.poll_once(client)
        self.assertEqual(tg.load_offset(), 12)
        self.assertEqual(len(self.queue_messages()), 2)

    def test_offset_not_committed_when_queue_write_fails(self):
        self.bind_owner()
        client = FakeClient([[make_update(10)]])
        with mock.patch.object(tg, "merge_into_queue",
                               side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                tg.poll_once(client)
        self.assertIsNone(tg.load_offset())  # will be redelivered

    def test_queue_merge_appends_across_polls(self):
        self.bind_owner()
        client = FakeClient([[make_update(1, text="a")],
                             [make_update(2, text="b")]])
        tg.poll_once(client)
        tg.poll_once(client)
        self.assertEqual([m["text"] for m in self.queue_messages()],
                         ["a", "b"])

    def test_reply_quote_and_media_entry(self):
        self.bind_owner()
        upd = make_update(
            1, text=None, caption="look",
            photo=[{"file_id": "small", "file_size": 10},
                   {"file_id": "big", "file_size": 999}],
            reply_to_message={"message_id": 42, "text": "original"})
        client = FakeClient([[upd]])
        tg.poll_once(client)
        (entry,) = self.queue_messages()
        self.assertEqual(entry["kind"], "photo")
        self.assertEqual(entry["media_file_id"], "big")
        self.assertEqual(entry["media_status"], "ready")
        self.assertTrue(Path(entry["media_path"]).exists())
        self.assertEqual(entry["reply_to_text"], "original")

    def test_oversize_media_marked_failed_not_downloaded(self):
        self.bind_owner()
        upd = make_update(1, text=None,
                          document={"file_id": "f", "file_size": 10**9,
                                    "file_name": "big.zip"})
        client = FakeClient([[upd]])
        tg.poll_once(client)
        (entry,) = self.queue_messages()
        self.assertEqual(entry["media_status"], "failed")
        self.assertIn("too large", entry["media_error"])


class TestSendLedger(BridgeTestCase):
    def test_idempotent_resend_suppressed(self):
        client = FakeClient()
        s1, _ = tg.send_text(client, 111, "hello", key="k1")
        s2, _ = tg.send_text(client, 111, "hello", key="k1")
        self.assertEqual(s1, "SENT")
        self.assertEqual(s2, "SEND_ALREADY_SENT")
        self.assertEqual(len(client.sent), 1)

    def test_key_binding_mismatch_refused(self):
        client = FakeClient()
        tg.send_text(client, 111, "hello", key="k1")
        with self.assertRaises(tg.BridgeError):
            tg.send_text(client, 111, "different", key="k1")
        self.assertEqual(len(client.sent), 1)

    def test_uncertain_send_recorded_and_never_retried(self):
        client = FakeClient()
        client.fail_send = tg.UncertainError("connection reset")
        with self.assertRaises(tg.UncertainError):
            tg.send_text(client, 111, "hello", key="k1")
        ledger = tg.load_ledger()
        self.assertEqual(ledger["k1"]["status"], "uncertain")
        client.fail_send = None
        status, _ = tg.send_text(client, 111, "hello", key="k1")
        self.assertEqual(status, "SEND_ALREADY_SENT")
        self.assertEqual(client.sent, [])  # not resent

    def test_definite_failure_burns_key(self):
        client = FakeClient()
        client.fail_send = tg.TelegramError(403, "bot was blocked")
        with self.assertRaises(tg.TelegramError):
            tg.send_text(client, 111, "hello", key="k1")
        self.assertEqual(tg.load_ledger()["k1"]["status"], "failed")

    def test_empty_and_flag_like_text_refused(self):
        client = FakeClient()
        with self.assertRaises(tg.BridgeError):
            tg.send_text(client, 111, "   ", key="k1")
        with self.assertRaises(tg.BridgeError):
            tg.send_text(client, 111, "--key", key="k2")
        self.assertEqual(client.sent, [])


class TestSplitting(unittest.TestCase):
    def test_short_text_unchanged(self):
        self.assertEqual(tg.split_text("hi"), ["hi"])

    def test_long_text_split_under_limit(self):
        text = ("word " * 3000).strip()
        chunks = tg.split_text(text)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 4096 for c in chunks))
        self.assertEqual(" ".join(chunks).split(), text.split())

    def test_split_prefers_newline(self):
        text = "a" * 4000 + "\n" + "b" * 4000
        chunks = tg.split_text(text)
        self.assertEqual(chunks[0], "a" * 4000)
        self.assertEqual(chunks[1], "b" * 4000)

    def test_long_send_uses_subkeys(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ,
                                 {"TELEGRAM_BRIDGE_DATA_DIR": tmp}):
                client = FakeClient()
                status, _ = tg.send_text(client, 111, "x" * 9000, key="big")
                self.assertEqual(status, "SENT")
                self.assertEqual(len(client.sent), 3)
                self.assertIn("big#1", tg.load_ledger())


class TestTokenAndRedaction(BridgeTestCase):
    def test_token_from_file_and_env_priority(self):
        token_file = tg.data_dir() / "token"
        token_file.write_text("111:fromfile\n")
        os.chmod(token_file, 0o600)
        self.assertEqual(tg.load_token(), "111:fromfile")
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "222:fromenv"}):
            self.assertEqual(tg.load_token(), "222:fromenv")

    def test_missing_token_raises(self):
        with self.assertRaises(tg.BridgeError):
            tg.load_token()

    def test_redact_scrubs_token_from_urls(self):
        url = "https://api.telegram.org/bot123456:SECRET-abc/sendMessage"
        self.assertNotIn("SECRET", tg.redact(url))
        self.assertNotIn("SECRET", tg.redact("err 123456:SECRET-abc",
                                             "123456:SECRET-abc"))


class TestClientTransport(unittest.TestCase):
    def test_api_error_envelope_and_retry_after(self):
        def transport(method, params, files, timeout):
            raise tg._api_error({"error_code": 429, "description": "slow down",
                                 "parameters": {"retry_after": 7}})
        client = tg.TelegramClient("0:fake", transport=transport)
        with self.assertRaises(tg.TelegramError) as ctx:
            client.get_updates()
        self.assertEqual(ctx.exception.retry_after, 7)

    def test_multipart_body_shape(self):
        body, ctype = tg._multipart_body(
            {"chat_id": "1"}, {"photo": ("a.jpg", b"\xff\xd8", "image/jpeg")})
        self.assertIn(b'name="chat_id"', body)
        self.assertIn(b'filename="a.jpg"', body)
        self.assertTrue(ctype.startswith("multipart/form-data; boundary="))


def make_callback(update_id, user_id=111, chat_id=111, data="好",
                  query_id="q1", button_message_id=50):
    return {"update_id": update_id, "callback_query": {
        "id": query_id,
        "from": {"id": user_id, "username": f"u{user_id}"},
        "data": data,
        "message": {"message_id": button_message_id, "date": 1700000000,
                    "chat": {"id": chat_id, "type": "private"},
                    "text": "选一个"},
    }}


class TestInlineOptions(BridgeTestCase):
    def test_send_with_options_passes_labels(self):
        self.bind_owner()
        client = FakeClient()
        tg.send_text(client, 111, "选一个", key="k1", options=["好", "不用"])
        self.assertEqual(client.sent[0][2], ["好", "不用"])

    def test_option_too_long_rejected(self):
        client = FakeClient()
        with self.assertRaises(tg.BridgeError):
            tg.send_text(client, 111, "x", options=["选" * 30])

    def test_callback_tap_queued_and_answered(self):
        self.bind_owner()
        client = FakeClient([[make_callback(7, data="好")]])
        result = tg.poll_once(client)
        self.assertEqual(result["queued"], 1)
        entry = self.queue_messages()[0]
        self.assertEqual(entry["kind"], "callback")
        self.assertEqual(entry["text"], "好")
        self.assertEqual(entry["button_message_text"], "选一个")
        self.assertEqual(client.answered, ["q1"])

    def test_auto_typing_on_queued_message(self):
        self.bind_owner()
        client = FakeClient([[make_update(9, text="hi")]])
        tg.poll_once(client)
        self.assertEqual(client.typing, [(111, "typing")])

    def test_callback_from_unknown_dropped(self):
        self.bind_owner()
        client = FakeClient([[make_callback(8, user_id=999)]])
        result = tg.poll_once(client)
        self.assertEqual(result["queued"], 0)
        self.assertEqual(result["dropped_unknown"], 1)


class TestHealthStats(BridgeTestCase):
    def test_health_offline_unbound_warns(self):
        report, code = tg.health(offline=True)
        self.assertEqual(report["token"], "missing")
        self.assertEqual(code, 2)

    def test_health_ok_when_bound_with_token(self):
        self.bind_owner()
        token_file = tg.data_dir() / "token"
        token_file.write_text("111:x")
        os.chmod(token_file, 0o600)
        report, code = tg.health(offline=True)
        self.assertEqual((report["verdict"], code), ("OK", 0))
        self.assertEqual(tg.stats()["owner_count"], 1)


if __name__ == "__main__":
    unittest.main()
