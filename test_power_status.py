import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from power_status import is_power_source, relay_batch, status_text


class PowerStatusTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)

    def test_source_matches_only_exact_handle(self):
        for value in ("@svitlobot_obukhiv", "https://t.me/SVITLOBOT_OBUKHIV/", "svitlobot_obukhiv"):
            self.assertTrue(is_power_source(value))
        for value in ("@another", "https://t.me/svitlobot_obukhiv_fake", "", None):
            self.assertFalse(is_power_source(value))

    def test_valid_posts_keep_original_lines(self):
        for raw in ("🔴 08:27 Світло зникло\n🕓 Воно було 2д 7год 1хв",
                    "🟢 13:22 Світло з'явилося\n🕓 Його не було 4год 54хв",
                    "🟢 13:22 Світло зʼявилось", "13:22 Світло з’явилося"):
            output = status_text(raw, 42, self.now, self.now)
            self.assertTrue(output.startswith("💡 Обухів · СвітлоБот • група 5.2\n\n"))
            self.assertIn(raw, output)
            self.assertTrue(output.endswith(
                '📢 <a href="https://t.me/svitlobot_obukhiv/42">СвітлоБот ⚡️ Обухів</a>'
            ))
            self.assertNotIn("Джерело:", output)

    def test_status_body_is_escaped_for_telegram_html(self):
        output = status_text("🔴 08:27 Світло зникло\nA & <B>", 42, self.now, self.now)
        self.assertIn("A &amp; &lt;B&gt;", output)

    def test_schedule_stats_and_unrelated_text_are_ignored(self):
        for raw in ("графік сьогодні, 14.12.2026\n08:00 - 12:30",
                    "📊 Тижневий графік, 14.12 - 20.12 #week",
                    "Останнє оновлення: 14.12\n🔴 08:27 Світло зникло",
                    "🔴 18:47 Світло зникло за розкладом завтра", "28:00 Світло зникло",
                    "Де зникло світло?", ""):
            self.assertIsNone(status_text(raw, 42, self.now, self.now), raw)

    def test_stale_and_undated_posts_not_replayed(self):
        for date in (None, self.now - timedelta(minutes=5), self.now + timedelta(minutes=2)):
            self.assertIsNone(status_text("🔴 08:27 Світло зникло", 42, date, self.now))

    def test_batch_order_deduplication_and_no_schedule_delivery(self):
        def message(id, text):
            return SimpleNamespace(id=id, raw_text=text, date=self.now)
        cursor = Mock()
        seen = set()

        def claim(id):
            if id in seen:
                return False
            seen.add(id)
            return True

        cursor.claim.side_effect = claim
        send, notices = Mock(), Mock()
        batch = [message(3, "🟢 08:44 Світло з’явилося"),
                 message(2, "📊 Тижневий графік"),
                 message(1, "🔴 08:32 Світло зникло")]
        async def run():
            await relay_batch(batch, cursor, send, notices)
            await relay_batch(batch, cursor, send, notices)
        asyncio.run(run())
        self.assertEqual(send.call_count, 2)
        self.assertIn("08:32", send.call_args_list[0].args[0])
        self.assertIn("08:44", send.call_args_list[1].args[0])
        notices.send_failed.assert_not_called()

    def test_failed_send_is_not_repeated(self):
        cursor = Mock()
        cursor.claim.side_effect = [True, False]
        send, notices = Mock(side_effect=TimeoutError), Mock()
        msg = SimpleNamespace(id=1, raw_text="🔴 08:32 Світло зникло", date=self.now)
        async def run():
            await relay_batch([msg], cursor, send, notices)
            await relay_batch([msg], cursor, send, notices)
        asyncio.run(run())
        send.assert_called_once()
        notices.send_failed.assert_called_once()
