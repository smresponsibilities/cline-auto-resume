import os
import tempfile
import unittest
from campaign_budget import CampaignBudget, BudgetBlocked

class CampaignTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "budget.sqlite")
        self.now = 1000
        self.clock = lambda: self.now
    def tearDown(self):
        self.tmp.cleanup()
    def budget(self, name="test"):
        return CampaignBudget(self.path, name, self.clock)
    def test_restart_does_not_reset(self):
        b = self.budget()
        self.assertEqual(b.begin(10, 2, 1)["deadline"], 1600)
        self.assertEqual(b.reserve(), 1)
        b.settle()
        self.now += 30
        r = self.budget()
        row = r.begin(100, 500, 10)
        self.assertEqual((row["deadline"],row["cap"],row["sends"]), (1600,2,1))
        self.assertEqual(r.reserve(),2)
        r.settle()
        with self.assertRaises(BudgetBlocked):
            self.budget().begin(10,500,10)
    def test_uncertainty_survives_restart(self):
        b = self.budget()
        b.begin(10, 2, 2)
        b.reserve()
        with self.assertRaises(BudgetBlocked):
            self.budget().begin(10,2,2)
        with self.assertRaises(BudgetBlocked):
            self.budget().reserve()
        self.assertEqual(b.settle(), 1)
    def test_known_prewrite_refunded(self):
        b = self.budget()
        b.begin(10,2,2)
        b.reserve()
        self.assertEqual(b.settle(no_write=True),0)
        self.assertEqual(self.budget().begin(10,2,2)["sends"],0)
    def test_handover_and_deadline(self):
        b = self.budget()
        b.begin(1,2,1)
        self.assertEqual(b.reserve_handover(),1)
        with self.assertRaises(BudgetBlocked):
            b.reserve_handover()
        self.now = 1060
        with self.assertRaises(BudgetBlocked):
            b.reserve()
    def test_clock_rollback_and_campaign_isolation(self):
        b = self.budget()
        b.begin(10,2,1)
        self.now = 900
        with self.assertRaises(BudgetBlocked):
            b.reserve()
        self.assertEqual(self.budget("new").begin(10,2,1)["sends"],0)

if __name__ == "__main__":
    unittest.main()
