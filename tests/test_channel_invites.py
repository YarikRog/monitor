import io
import json
import os
import unittest
import urllib.error
import uuid
from unittest.mock import Mock, patch

import psycopg
from psycopg import sql

import channel_invites
import subscriber_bot


@unittest.skipUnless(os.environ.get("INVITE_TEST_DSN"), "requires isolated PostgreSQL")
class InviteTests(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg.connect(os.environ["INVITE_TEST_DSN"], autocommit=True)
        self.addCleanup(self.conn.close)
        schema = sql.Identifier("invite_test_" + uuid.uuid4().hex)
        self.conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addCleanup(self.conn.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
        self.conn.execute(sql.SQL("SET search_path TO {}").format(schema))
        subscriber_bot.initialize(self.conn)
        self.conn.execute("INSERT INTO subscribers(chat_id, active) VALUES (1,TRUE),(2,TRUE),(3,FALSE)")
        self.api = Mock()
        self.enterContext(patch.object(subscriber_bot, "api", self.api))
        self.enterContext(patch.dict(os.environ, {"ADMIN_ID": "99"}))

    def draft(self, user=99, kind="private"):
        subscriber_bot.process(self.conn, {
            "update_id": 17, "message": {"chat": {"id": user, "type": kind},
                                         "text": "/broadcast Запрошуємо до каналу!"}
        })

    def click(self, action="send", user=99):
        channel_invites.confirm(self.conn, self.api, {
            "id": "callback", "from": {"id": user}, "data": f"invite:{action}:17",
            "message": {"chat": {"type": "private", "id": user}}
        })

    def states(self):
        return dict(self.conn.execute("SELECT chat_id, state FROM channel_invite_recipients"))

    def test_admin_only_and_cancel(self):
        self.draft(1)
        self.draft(kind="group")
        self.api.assert_not_called()
        self.draft()
        self.assertEqual(self.api.call_args.args[1]["chat_id"], 99)
        self.click(user=1)
        self.assertEqual(self.conn.execute("SELECT state FROM channel_invites").fetchone()[0], "draft")
        self.click("cancel")
        self.click()
        self.assertFalse(channel_invites.deliver_batch(self.conn, self.api))
        self.assertEqual(self.states(), {})

    def test_double_confirmation_sends_once_to_active_subscribers(self):
        self.draft()
        self.click()
        self.click()
        self.api.reset_mock()
        channel_invites.deliver_batch(self.conn, self.api)
        channel_invites.deliver_batch(self.conn, self.api)
        messages = [call.args[1] for call in self.api.call_args_list]
        self.assertEqual([m["chat_id"] for m in messages], [1, 2, 99])
        self.assertEqual(messages[0]["text"], "Запрошуємо до каналу!")
        keyboard = json.loads(messages[0]["reply_markup"])["inline_keyboard"]
        self.assertEqual(keyboard, [[channel_invites.CHANNEL_BUTTON]])

    def test_one_unreachable_and_one_unconfirmed(self):
        self.draft()
        self.click()
        self.api.side_effect = [
            urllib.error.HTTPError("mock", 403, "Forbidden", {}, None), TimeoutError(), None
        ]
        channel_invites.deliver_batch(self.conn, self.api)
        self.assertEqual(self.states(), {1: "failed", 2: "uncertain"})
        self.assertFalse(channel_invites.deliver_batch(self.conn, self.api))
        self.assertEqual(self.api.call_count, 5)

    def test_rate_limit_resumes_without_resending_to_first_recipient(self):
        self.draft()
        self.click()
        self.api.reset_mock()
        self.api.side_effect = [None, urllib.error.HTTPError(
            "mock", 429, "rate limit", {}, io.BytesIO(b'{"parameters":{"retry_after":15}}')
        )]
        self.assertFalse(channel_invites.deliver_batch(self.conn, self.api))
        self.assertEqual(self.states(), {1: "sent", 2: "pending"})
        self.assertFalse(channel_invites.deliver_batch(self.conn, self.api))
        self.conn.execute("UPDATE channel_invites SET resume_at=NOW()")
        self.api.side_effect = None
        channel_invites.deliver_batch(self.conn, self.api)
        self.assertEqual([c.args[1]["chat_id"] for c in self.api.call_args_list], [1, 2, 2, 99])
