import asyncio
import unittest
from unittest.mock import Mock

from monitor_notices import MAX_POST_AGE_SECONDS, MonitorNotices, source_label


class MonitorNoticesTest(unittest.TestCase):
    def setUp(self):
        self.clock = Mock(return_value=0)
        self.notices = MonitorNotices(Mock(), self.clock)

    def pull(self):
        return self.notices.queue.get_nowait()

    def assert_empty(self):
        self.assertTrue(self.notices.queue.empty())

    def test_read_failure_and_recovery_are_per_source_and_timed(self):
        self.notices.source_failed("@example", "read", TimeoutError())
        self.notices.source_failed("@example", "read", TimeoutError())
        self.assertIn("прочитати джерело @example", self.pull())
        self.notices.source_ok("@different", "read")
        self.notices.source_ok("@example", "database")
        self.assert_empty()
        self.clock.return_value = 65
        self.notices.source_ok("@example", "read")
        self.assertIn("1 хв 5 с", self.pull())
        self.notices.source_ok("@example", "read")
        self.assert_empty()

    def test_normal_send_and_empty_source_are_silent(self):
        self.notices.send_ok((1, 1), 0)
        self.notices.source_ok("@example", "read")
        self.assert_empty()

    def test_telegram_failure_never_claims_non_delivery(self):
        self.notices.send_failed((1, 1), "@example", TimeoutError())
        self.notices.send_failed((1, 1), "@example", TimeoutError())
        self.assertIn("підтвердження надсилання", self.pull())
        self.assertTrue(self.notices.pending((1, 1)))
        self.notices.send_ok((1, 2), 10)
        self.assert_empty()
        self.notices.send_ok((1, 1), 10)
        self.assertIn("10 с після публікації", self.pull())
        self.assertFalse(self.notices.pending((1, 1)))

    def test_expiration_only_alerts_for_a_pending_post(self):
        self.notices.expired((1, 2), MAX_POST_AGE_SECONDS)
        self.assert_empty()
        self.notices.send_failed((1, 1), "@example", TimeoutError())
        self.pull()
        self.notices.expired((1, 1), MAX_POST_AGE_SECONDS)
        self.assertIn("минуло 5 хв", self.pull())
        self.notices.expired((1, 1), 400)
        self.assert_empty()

    def test_share_only_safe_source_labels(self):
        self.assertEqual(source_label("https://t.me/example"), "@example")
        self.assertNotIn("not-for-sharing", source_label("https://t.me/+not-for-sharing"))


class QueueTest(unittest.IsolatedAsyncioTestCase):
    async def test_private_notices_are_forwarded_in_order(self):
        notify = Mock()
        notices = MonitorNotices(notify)
        task = asyncio.create_task(notices.run())
        try:
            notices.send_failed((1, 1), "@example", TimeoutError())
            notices.send_ok((1, 1), 10)
            await asyncio.wait_for(notices.queue.join(), timeout=2)
            messages = [args.args[0] for args in notify.call_args_list]
            self.assertEqual(len(messages), 2)
            self.assertIn("⚠️", messages[0])
            self.assertIn("✅", messages[1])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
