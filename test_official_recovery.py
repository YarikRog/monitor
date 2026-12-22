"""Official-only recovery regression tests; no live network."""
import sqlite3
import unittest
import urllib.error
from datetime import datetime, timezone
from unittest.mock import patch, Mock
from official_alerts import OfficialMonitor, apply_status, recovery_text

class Conn:
    def __init__(self):
        sqlite3.register_adapter(datetime, lambda v: v.isoformat())
        sqlite3.register_converter("TIMESTAMPTZ", lambda v: datetime.fromisoformat(v.decode()))
        self.db=sqlite3.connect(":memory:",detect_types=sqlite3.PARSE_DECLTYPES)
        self.db.execute("""CREATE TABLE official_air_state (channel_id INTEGER PRIMARY KEY,
          active BOOLEAN, delivery TEXT, alert_level TEXT, started_at TIMESTAMPTZ,
          duration_seconds INTEGER, followup_claimed BOOLEAN DEFAULT FALSE)""")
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
        self.assertEqual(self.apply(recovery=True),"recovered")
        self.assertEqual(self.apply(),"unchanged")
        self.p.assert_called_once()
        self.r.assert_called_once_with(recovery_text(True,"red"))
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
    def test_no_alert_recovery_reports_status_not_new_allclear(self):
        self.apply(False,None)
        self.assertEqual(self.apply(False,None,True),"recovered")
        self.p.assert_not_called()
        self.assertIn("наразі не діє",self.r.call_args.args[0])
        self.assertNotIn("відбій",self.r.call_args.args[0])
    def test_initial_clear_after_api_failure(self):
        self.assertEqual(self.apply(False,None,True),"recovered")
        self.p.assert_not_called()
        self.r.assert_called_once()
    def test_ambiguous_recovery_not_replayed(self):
        self.apply()
        self.r.side_effect=urllib.error.URLError("fixture")
        with self.assertRaises(urllib.error.URLError): self.apply(recovery=True)
        self.assertEqual(self.state(),"recovery_uncertain")
        self.assertEqual(self.apply(),"unconfirmed")
        self.r.assert_called_once()
        self.r.side_effect=None
        self.assertEqual(self.apply(False,None),"sent")
        self.assertEqual(self.state(),"sent")
    def test_recovery_definite_rejection_preserves_retry(self):
        self.apply()
        self.r.side_effect=urllib.error.HTTPError("fixture",429,"limited",{},None)
        with self.assertRaises(urllib.error.HTTPError): self.apply(recovery=True)
        self.assertEqual(self.state(),"sent")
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
        status.assert_called_once_with("fixture",-100,recovery_text(True,"yellow"))

if __name__=="__main__": unittest.main()
