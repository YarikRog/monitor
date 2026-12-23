"""Official-only recovery regression tests; no live network."""
import sqlite3
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest.mock import patch, Mock
from official_alerts import OfficialMonitor, apply_status, recovery_text, maybe_publish_level_followup, official_level_text

class Conn:
    def __init__(self):
        sqlite3.register_adapter(datetime, lambda v: v.isoformat())
        sqlite3.register_converter("TIMESTAMPTZ", lambda v: datetime.fromisoformat(v.decode()))
        self.db=sqlite3.connect(":memory:",detect_types=sqlite3.PARSE_DECLTYPES)
        self.db.execute("""CREATE TABLE official_air_state (channel_id INTEGER PRIMARY KEY,
          active BOOLEAN, delivery TEXT, alert_level TEXT, started_at TIMESTAMPTZ,
          duration_seconds INTEGER, followup_claimed BOOLEAN DEFAULT FALSE, level_followup_at TIMESTAMPTZ)""")
    def execute(self, sql, args=()):
        return self.db.execute(sql.replace("%s","?"),args)
    def close(self):
        self.db.close()

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.conn=Conn()
        self.addCleanup(self.conn.close)
        self.p=Mock()
        self.r=Mock()
        self.t=datetime(2026,12,22,tzinfo=timezone.utc)
    def apply(self,active=True,level="red",recovery=False):
        return apply_status(self.conn,1,active,self.p,level,self.t,
                            recovery=recovery,publish_recovery=self.r)
    def state(self):
        return self.conn.execute("SELECT delivery FROM official_air_state").fetchone()[0]
    def test_unchanged_active_recovery(self):
        self.apply()
        self.assertEqual(self.apply(recovery=True),"unchanged")
        self.assertEqual(self.apply(),"unchanged")
        self.p.assert_called_once()
        self.r.assert_not_called()

    def test_unchanged_yellow_restart_is_silent(self):
        self.apply(True,"yellow")
        self.assertEqual(self.apply(True,"yellow",True),"unchanged")
        self.p.assert_called_once()
        self.r.assert_not_called()

    def test_level_transition_on_recovery_still_sent(self):
        self.apply(True,"red")
        self.assertEqual(self.apply(True,"yellow",True),"sent")
        self.assertEqual(self.p.call_count,2)
        self.r.assert_not_called()
    def test_lost_alert_resyncs_after_restart(self):
        self.p.side_effect=urllib.error.URLError("fixture")
        with self.assertRaises(urllib.error.URLError): self.apply()
        self.assertEqual(self.state(),"uncertain")
        self.assertEqual(self.apply(),"recovered")
        self.assertEqual(self.state(),"sent")
        self.assertEqual(self.apply(),"unchanged")
        self.r.assert_called_once()
    def test_transition_on_recovery_sent_only_once(self):
        self.apply(False,None)
        self.assertEqual(self.apply(recovery=True),"sent")
        self.p.assert_called_once()
        self.r.assert_not_called()
    def test_no_alert_recovery_is_private_only(self):
        self.apply(False,None)
        self.assertEqual(self.apply(False,None,True),"unchanged")
        self.p.assert_not_called()
        self.r.assert_not_called()

    def test_normal_allclear_on_recovery_still_sent(self):
        self.apply(True,"red")
        self.assertEqual(self.apply(False,None,True),"sent")
        self.assertFalse(self.p.call_args.args[0])
        self.r.assert_not_called()

    def test_uncertain_allclear_not_replayed_as_recovery(self):
        self.apply(True,"red")
        self.p.side_effect=urllib.error.URLError("fixture")
        with self.assertRaises(urllib.error.URLError):
            self.apply(False,None)
        self.assertEqual(self.apply(False,None,True),"unconfirmed")
        self.r.assert_not_called()
        self.assertEqual(self.state(),"uncertain")
    def test_initial_clear_after_api_failure(self):
        self.assertEqual(self.apply(False,None,True),"unchanged")
        self.p.assert_not_called()
        self.r.assert_not_called()
    def test_ambiguous_recovery_not_replayed(self):
        self.p.side_effect=urllib.error.URLError("fixture")
        with self.assertRaises(urllib.error.URLError): self.apply()
        self.p.side_effect=None
        self.r.side_effect=urllib.error.URLError("fixture")
        with self.assertRaises(urllib.error.URLError): self.apply(recovery=True)
        self.assertEqual(self.state(),"recovery_uncertain")
        self.assertEqual(self.apply(),"unconfirmed")
        self.assertEqual(self.apply(recovery=True),"unconfirmed")
        self.r.assert_called_once()
        self.r.side_effect=None
        self.assertEqual(self.apply(False,None),"sent")
        self.assertEqual(self.state(),"sent")
    def test_recovery_definite_rejection_preserves_retry(self):
        self.p.side_effect=urllib.error.URLError("fixture")
        with self.assertRaises(urllib.error.URLError): self.apply()
        self.p.side_effect=None
        self.r.side_effect=urllib.error.HTTPError("fixture",429,"limited",{},None)
        with self.assertRaises(urllib.error.HTTPError): self.apply(recovery=True)
        self.assertEqual(self.state(),"uncertain")
        self.r.side_effect=None
        self.assertEqual(self.apply(recovery=True),"recovered")
        self.assertEqual(self.state(),"sent")
    def test_deliver_uses_only_current_official_status(self):
        m=OfficialMonitor("fixture","unused",-100,"fixture")
        with patch("official_alerts.post_status") as post, patch("official_alerts.post_alert_message") as status, patch("official_alerts.maybe_publish_followup"):
            m.deliver(self.conn,True,"yellow",self.t)
            m.deliver(self.conn,True,"yellow",self.t,recovery=True)
            m.deliver(self.conn,False,None,self.t,recovery=True)
        self.assertEqual([c.args[2] for c in post.call_args_list],[True,False])
        status.assert_not_called()

    def test_unconfirmed_public_status_has_no_technical_recovery_text(self):
        for level in ("red", "yellow"):
            self.assertNotIn("відновлено", recovery_text(True,level))
            self.assertNotIn("UkraineAlarm", recovery_text(True,level))
            self.assertIn("Дочекайтеся офіційного відбою", recovery_text(True,level))


    def shift(self, active, level, minutes):
        now = self.t + timedelta(minutes=minutes)
        return apply_status(self.conn,1,active,self.p,level,now,publish_recovery=self.r)

    def remind(self, active, level, minutes, suppress=False):
        now = self.t + timedelta(minutes=minutes)
        return maybe_publish_level_followup(self.conn,1,active,level,now,None if suppress else self.r)

    def test_level_changes_arm_and_reset_both_directions(self):
        self.shift(True,"yellow",0)
        self.assertIsNone(self.remind(True,"yellow",10))
        self.shift(True,"red",11)
        self.assertFalse(self.remind(True,"red",20))
        self.assertTrue(self.remind(True,"red",21))
        self.assertFalse(self.remind(True,"red",22))
        self.shift(True,"yellow",24)
        self.assertFalse(self.remind(True,"yellow",33))
        self.assertTrue(self.remind(True,"yellow",34))
        self.assertFalse(self.remind(True,"yellow",40))
        self.assertEqual([c.args[0] for c in self.r.call_args_list],
                         [official_level_text("red"), official_level_text("yellow")])

    def test_level_change_before_due_cancels_old_timer(self):
        self.shift(True,"yellow",0)
        self.shift(True,"red",4)
        self.shift(True,"yellow",8)
        self.assertFalse(self.remind(True,"yellow",14))
        self.assertTrue(self.remind(True,"yellow",18))
        self.r.assert_called_once_with(official_level_text("yellow"))

    def test_allclear_cancels_and_next_start_has_no_level_timer(self):
        self.shift(True,"red",0)
        self.shift(True,"yellow",1)
        self.shift(False,None,5)
        self.assertIsNone(self.remind(False,None,20))
        self.shift(True,"yellow",25)
        self.assertIsNone(self.remind(True,"yellow",35))
        self.r.assert_not_called()

    def test_duration_preserved_when_level_changes_and_confirmed_recovery_covers_due(self):
        self.shift(True,"yellow",0)
        self.shift(True,"red",12)
        self.assertTrue(self.remind(True,"red",25,suppress=True))
        self.assertFalse(self.remind(True,"red",26))
        self.shift(False,None,30)
        self.p.assert_called_with(False,None,1800)
        self.r.assert_not_called()

if __name__=="__main__": unittest.main()
