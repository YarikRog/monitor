from datetime import datetime, timedelta, timezone
import os
import unittest
import urllib.error
from unittest.mock import Mock, patch

import psycopg

from bot import get_sources
from official_alerts import OfficialMonitor, air_status, apply_status, resolve_scope


def catalog():
    community = {"regionId": "3", "regionType": "Community",
                 "regionName": "м. Обухів та Обухівська територіальна громада"}
    district = {"regionId": "2", "regionType": "District", "regionName": "Обухівський район",
                "regionChildIds": [community]}
    return {"states": [{"regionId": "1", "regionType": "State", "regionName": "Київська область",
                        "regionChildIds": [district]}]}


class OfficialTests(unittest.TestCase):
    def test_scope_and_ancestors(self):
        scope = resolve_scope(catalog())
        self.assertEqual(scope, {"1", "2", "3"})
        for region in scope:
            self.assertTrue(air_status([{"activeAlerts": [{"regionId": region, "type": "AIR"}]}], scope)[0])
        self.assertFalse(air_status([{"activeAlerts": [{"regionId": "4", "type": "AIR"}]}], scope)[0])
        self.assertFalse(air_status([], scope)[0])

    def test_startup_uses_one_api_call(self):
        monitor = OfficialMonitor("mock", "unused", 10, "mock")
        with patch.object(monitor, "fetch", return_value=catalog()) as fetch:
            monitor.poll()
        fetch.assert_called_once_with("regions")
        self.assertEqual(monitor.scope, {"1", "2", "3"})

    def test_ambiguous_catalog_is_rejected(self):
        data = catalog()
        data["states"] *= 2
        with self.assertRaises(ValueError):
            resolve_scope(data)

    def test_highest_official_level(self):
        alerts = [{"regionId": "1", "type": "AIR", "activeAlertLevels": [{"alertLevel": "Yellow"}]},
                  {"regionId": "2", "type": "AIR", "activeAlertLevels": [{"alertLevel": "Red"}]}]
        self.assertEqual(air_status([{"activeAlerts": alerts}], {"1", "2"}), (True, "red"))
        self.assertEqual(air_status([{"activeAlerts": alerts}], {"1"}), (True, "yellow"))

    def test_bad_snapshot_does_not_clear(self):
        for data in ({}, [{}], [{"activeAlerts": None}], [{"activeAlerts": [{"type": "AIR"}]}]):
            with self.assertRaises((ValueError, KeyError)):
                air_status(data, {"1"})

    def test_forward_all_setting_is_ignored(self):
        with patch.dict(os.environ, {"FORWARD_ALL_CHANNEL": "old"}, clear=True):
            self.assertEqual(get_sources({"telegram": {"channel_sources": ["normal"]}}), ["normal"])


@unittest.skipUnless(os.getenv("INVITE_TEST_DSN"), "requires isolated PostgreSQL")
class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg.connect(os.environ["INVITE_TEST_DSN"], autocommit=True)
        self.addCleanup(self.conn.close)
        self.conn.execute("""CREATE TEMP TABLE official_air_state
            (channel_id BIGINT PRIMARY KEY, active BOOLEAN NOT NULL, delivery TEXT NOT NULL, alert_level TEXT, started_at TIMESTAMPTZ, duration_seconds BIGINT)""")
        self.publish = Mock()

    def apply(self, active):
        apply_status(self.conn, 10, active, self.publish)

    def test_baseline_start_repeat_and_clear(self):
        for value in (False, True, True, False, False):
            self.apply(value)
        self.assertEqual([c.args[0] for c in self.publish.call_args_list], [True, False])

    def test_level_change_and_repeat(self):
        for level in ("yellow", "yellow", "red", "red", "yellow"):
            apply_status(self.conn, 10, True, self.publish, level)
        self.assertEqual([c.args for c in self.publish.call_args_list],
                         [(True, "yellow", None), (True, "red", None), (True, "yellow", None)])

    def test_clear_duration_includes_both_levels(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.apply(False)
        apply_status(self.conn, 10, True, self.publish, "yellow", start)
        apply_status(self.conn, 10, True, self.publish, "red", start + timedelta(minutes=12))
        apply_status(self.conn, 10, False, self.publish, observed_at=start + timedelta(minutes=47))
        self.publish.assert_called_with(False, None, 47 * 60)

    def test_active_on_start_and_uncertain_delivery(self):
        self.publish.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.apply(True)
        self.apply(True)
        self.assertEqual(self.publish.call_count, 1)

    def test_definite_rejection_can_retry(self):
        self.publish.side_effect = urllib.error.HTTPError("mock", 429, "limited", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            self.apply(True)
        self.publish.side_effect = None
        self.apply(True)
        self.assertEqual(self.publish.call_count, 2)

    def test_channel_and_private_lifecycle(self):
        self.conn.execute("CREATE TEMP TABLE subscribers (chat_id BIGINT, active BOOLEAN)")
        self.conn.execute("INSERT INTO subscribers VALUES (11, TRUE), (12, TRUE), (13, FALSE)")
        monitor = OfficialMonitor("mock", "", -100, "mock")
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        received = []

        def publish(token, chat_id, active, level, duration):
            if chat_id == 11:
                raise urllib.error.HTTPError("mock", 403, "blocked", {}, None)
            received.append((chat_id, active, level, duration))

        with patch("official_alerts.post_status", side_effect=publish) as post:
            monitor.deliver(self.conn, False, None, start)
            monitor.deliver(self.conn, True, "yellow", start)
            monitor.deliver(self.conn, True, "yellow", start)
            monitor.deliver(self.conn, True, "red", start + timedelta(minutes=10))
            monitor.deliver(self.conn, False, None, start + timedelta(minutes=20))

        self.assertEqual([c.args[1] for c in post.call_args_list].count(11), 3)
        self.assertEqual(received, [
            (chat_id, active, level, duration)
            for active, level, duration in ((True, "yellow", None), (True, "red", None), (False, None, 1200))
            for chat_id in (-100, 12)
        ])
