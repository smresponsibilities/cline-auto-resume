import os
import sqlite3
from pathlib import Path
import tempfile
import unittest
from supervisor import HeartbeatWriter, read_heartbeat, restart_decision, RestartBudget, supervisor_owner, restart_delay, PanelLaunchJournal

class SupervisorTests(unittest.TestCase):
    def test_decisions(self):
        self.assertEqual(restart_decision(0,None,100,True),"exit")
        self.assertEqual(restart_decision(1,None,0,False),"restart")
        self.assertEqual(restart_decision(None,"closing",100,True),"wait_close")
        self.assertEqual(restart_decision(None,"stalled",0,True),"restart")
        self.assertEqual(restart_decision(None,None,59,False),"wait")
        self.assertEqual(restart_decision(None,None,60,False),"restart")
        self.assertEqual(restart_decision(None,None,30,True),"restart")
        self.assertEqual(restart_decision(None,"alive",100,True),"wait")
    def test_heartbeat_identity_and_age(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"beat.json"
            writer=HeartbeatWriter(path,"token",clock=lambda:100)
            writer.write("alive",force=True)
            self.assertEqual(read_heartbeat(path,"token",os.getpid(),101),"alive")
            self.assertIsNone(read_heartbeat(path,"wrong",os.getpid(),101))
            self.assertIsNone(read_heartbeat(path,"token",os.getpid()+1,101))
            self.assertIsNone(read_heartbeat(path,"token",os.getpid(),131))
            writer.write("closing",force=True)
            self.assertEqual(read_heartbeat(path,"token",os.getpid(),101),"closing")
    def test_missing_or_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"beat.json"
            self.assertIsNone(read_heartbeat(path,"token",os.getpid(),1))
            path.write_text("{oops",encoding="utf-8")
            self.assertIsNone(read_heartbeat(path,"token",os.getpid(),1))
    def test_durable_restart_budget_and_clock_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"budget.sqlite"
            for now in (100,101,102):
                self.assertTrue(RestartBudget(path,clock=lambda:now).reserve())
            self.assertFalse(RestartBudget(path,clock=lambda:103).reserve())
            self.assertFalse(RestartBudget(path,clock=lambda:99).reserve())
            self.assertTrue(RestartBudget(path,clock=lambda:1901).reserve())
    def test_supervisor_exclusive_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"owner.sqlite"
            with supervisor_owner(path):
                with self.assertRaises(sqlite3.OperationalError):
                    with supervisor_owner(path):
                        self.fail("second supervisor acquired ownership")
            with supervisor_owner(path):
                pass
    def test_bounded_exponential_jitter(self):
        self.assertEqual(restart_delay(0,0),4)
        self.assertEqual(restart_delay(1,0.5),10)
        self.assertAlmostEqual(restart_delay(2,1),24)
        self.assertEqual(restart_delay(99,1),30)
        with self.assertRaises(ValueError):
            restart_delay(-1,0.5)
    def test_panel_launch_journal_survives_supervisor_restart(self):
        class Child:
            def __init__(self, code):
                self.code = code
            def poll(self):
                return self.code
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "panel.sqlite"
            self.assertTrue(PanelLaunchJournal(path).reserve("original"))
            reopened = PanelLaunchJournal(path)
            self.assertFalse(reopened.reserve("replacement"))
            self.assertFalse(reopened.settle("original", Child(None)))
            self.assertFalse(reopened.settle("wrong", Child(0)))
            self.assertFalse(reopened.reserve("replacement"))
            self.assertTrue(reopened.settle("original", Child(0)))
            self.assertTrue(reopened.reserve("replacement"))
if __name__ == "__main__":
    unittest.main()
