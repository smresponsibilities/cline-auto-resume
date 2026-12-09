import os
from pathlib import Path
import tempfile
import unittest
from supervisor import HeartbeatWriter, read_heartbeat, restart_decision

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
if __name__ == "__main__":
    unittest.main()
