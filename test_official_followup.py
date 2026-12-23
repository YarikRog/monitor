import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

sys.modules.setdefault("psycopg", types.ModuleType("psycopg"))
notifications = types.ModuleType("admin_notifications")
notifications.notify_admin = Mock()
sys.modules.setdefault("admin_notifications", notifications)

import official_alerts as alerts


class FollowupTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 8, 20, tzinfo=timezone.utc)
        self.conn = Mock()
        self.publish = Mock()

    def dispatch(self, active, level):
        return alerts.maybe_publish_followup(
            self.conn, 123, active, level, self.now, self.publish)

    def test_approved_copy_only_color_changes(self):
        body = (
            "Повітряна тривога триває. За останні 10 хвилин у джерелах Обухівського монітора "
            "не було нових повідомлень про Обухівську громаду та околиці. "
            "Дочекайтеся офіційного відбою."
        )
        for level, color in (("yellow", "🟡"), ("red", "🔴")):
            with self.subTest(level=level):
                self.conn.execute.return_value.fetchone.side_effect = [(None,), (123,)]
                self.assertTrue(self.dispatch(True, level))
                self.publish.assert_called_with(f"{color} {body}")

    def test_clear_and_unknown_level_do_not_use_database_or_send(self):
        for active, level in ((False, None), (False, "red"), (True, None)):
            self.assertFalse(self.dispatch(active, level))
        self.conn.execute.assert_not_called()
        self.publish.assert_not_called()

    def test_claim_declined_or_already_claimed_does_not_send_again(self):
        self.conn.execute.return_value.fetchone.side_effect = [(None,), (123,), (None,), None, (None,), None]
        self.assertTrue(self.dispatch(True, "yellow"))
        self.assertFalse(self.dispatch(True, "yellow"))
        self.assertFalse(self.dispatch(True, "red"))
        self.publish.assert_called_once()

    def test_update_binds_ten_minute_window_and_latest_level(self):
        self.conn.execute.return_value.fetchone.return_value = None
        self.dispatch(True, "red")
        sql, args = self.conn.execute.call_args.args
        self.assertEqual(sql.count("%s"), len(args))
        self.assertEqual(args, (123, "red", self.now, 600, self.now, 780, 600, self.now))
        for clause in ("collector_caught_up", "NOT state.followup_claimed",
                       "d.published_message_id IS NOT NULL", "f.decision='matched'"):
            self.assertIn(clause, sql)

    def test_initial_active_status_records_start_and_level(self):
        self.conn.execute.return_value.fetchone.return_value = None
        alerts.apply_status(self.conn, 123, True, self.publish, "yellow", self.now)
        self.assertEqual(self.conn.execute.call_args_list[1].args[1],
                         (123, True, "yellow", self.now, None, self.now + timedelta(minutes=10)))
        self.publish.assert_called_once_with(True, "yellow", None)

    def test_level_change_preserves_start(self):
        start = self.now.replace(hour=19)
        self.conn.execute.return_value.fetchone.return_value = (
            True, "sent", "yellow", start, None)
        alerts.apply_status(self.conn, 123, True, self.publish, "red", self.now)
        self.assertEqual(self.conn.execute.call_args_list[1].args[1],
                         (123, True, "red", start, None, self.now + timedelta(minutes=10)))
        self.publish.assert_called_once_with(True, "red", None)

    def test_deliver_uses_current_official_state_before_followup(self):
        monitor = alerts.OfficialMonitor("api", "db", 123, "token")
        with patch.object(alerts, "apply_status") as apply, \
             patch.object(alerts, "maybe_publish_followup") as follow:
            monitor.deliver(self.conn, True, "red", self.now)
        self.assertEqual(apply.call_args.args[3:], (apply.call_args.args[3], "red", self.now))
        self.assertEqual(follow.call_args.args[:5], (self.conn, 123, True, "red", self.now))


if __name__ == "__main__":
    unittest.main()
