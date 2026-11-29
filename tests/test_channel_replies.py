import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from telethon.tl.types import PeerChannel

from bot import add_reply_parameters, send_channel_message


class ChannelReplyTests(unittest.TestCase):
    def test_explicit_parent_in_same_or_other_source(self):
        for peer, expected_source in ((None, -100), (PeerChannel(123), -1000000000123)):
            with self.subTest(peer=peer):
                conn = Mock()
                conn.execute.return_value.fetchone.return_value = (420,)
                event = SimpleNamespace(chat_id=-100, reply_to=SimpleNamespace(
                    reply_to_msg_id=17, reply_to_peer_id=peer))
                payload = {"chat_id": -200, "text": "Уточнення щодо роботи пункту обігріву"}
                add_reply_parameters(conn, payload, event)
                self.assertEqual(conn.execute.call_args.args[1], (expected_source, 17, -200))
                self.assertEqual(json.loads(payload["reply_parameters"]), {
                    "message_id": 420, "allow_sending_without_reply": True,
                })

    def test_missing_parent_is_published_separately(self):
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = None
        payload = {"chat_id": -200}
        event = SimpleNamespace(chat_id=-100, reply_to=SimpleNamespace(reply_to_msg_id=17))
        add_reply_parameters(conn, payload, event)
        self.assertNotIn("reply_parameters", payload)

    def test_no_explicit_reply_does_not_query_database(self):
        conn = Mock()
        payload = {"chat_id": -200}
        add_reply_parameters(conn, payload, SimpleNamespace(reply_to=None))
        conn.execute.assert_not_called()
        self.assertNotIn("reply_parameters", payload)

    def test_bot_api_response_supplies_publication_id(self):
        response = io.BytesIO(b'{"ok":true,"result":{"message_id":420}}')
        with patch("bot.urllib.request.urlopen", return_value=response):
            self.assertEqual(send_channel_message(object()), 420)


class ReplyRetentionTests(unittest.TestCase):
    def test_prune_preserves_dedup_records(self):
        import os

        import psycopg

        from bot import prune_reply_links

        dsn = os.getenv("INVITE_TEST_DSN")
        if not dsn:
            self.skipTest("requires isolated PostgreSQL")
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("""CREATE TEMP TABLE delivered_alerts (
                source_id BIGINT, message_id BIGINT, chat_id BIGINT,
                published_message_id BIGINT, reply_saved_at TIMESTAMPTZ,
                PRIMARY KEY (source_id, message_id, chat_id))""")
            conn.execute("""INSERT INTO delivered_alerts VALUES
                (-100, 1, -200, 101, NOW() - INTERVAL '31 days'),
                (-100, 2, -200, 102, NOW() - INTERVAL '29 days'),
                (-100, 3, -200, NULL, NULL)""")
            old = SimpleNamespace(chat_id=-100, reply_to=SimpleNamespace(reply_to_msg_id=1))
            payload = {"chat_id": -200}
            add_reply_parameters(conn, payload, old)
            self.assertNotIn("reply_parameters", payload)
            self.assertEqual(prune_reply_links(conn), 1)
            self.assertEqual(prune_reply_links(conn), 0)
            rows = conn.execute("""SELECT message_id, published_message_id
                FROM delivered_alerts ORDER BY message_id""").fetchall()
            self.assertEqual(rows, [(1, None), (2, 102), (3, None)])
