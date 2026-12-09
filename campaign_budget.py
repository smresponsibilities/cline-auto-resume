"""Opt-in durable campaign limits. Stores only counters, hash and intent flag."""
import hashlib
import math
import sqlite3
import time
from contextlib import contextmanager


class BudgetBlocked(RuntimeError):
    pass


def campaign_key(name):
    name = name.strip()
    if not name or len(name) > 128:
        raise BudgetBlocked("Campaign ID must be 1–128 characters")
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


class CampaignBudget:
    def __init__(self, path, name, clock=time.time):
        self.path = path
        self.key = campaign_key(name)
        self.clock = clock

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            db.execute("CREATE TABLE IF NOT EXISTS campaign_budget (id TEXT PRIMARY KEY, deadline REAL NOT NULL, cap INTEGER NOT NULL, handover_cap INTEGER NOT NULL, sends INTEGER NOT NULL DEFAULT 0, handovers INTEGER NOT NULL DEFAULT 0, pending INTEGER NOT NULL DEFAULT 0, last_time REAL NOT NULL)")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _row(self, db):
        row = db.execute("SELECT * FROM campaign_budget WHERE id=?", (self.key,)).fetchone()
        if row is None:
            raise BudgetBlocked("Campaign is not initialized")
        return row

    def _now(self, row=None):
        now = self.clock()
        if not math.isfinite(now) or (row is not None and now < row["last_time"] - 2):
            raise BudgetBlocked("Clock moved backwards; inspect campaign limits")
        return now

    def begin(self, minutes, cap, handover_cap):
        if not all(type(x) is int and x > 0 for x in (minutes, cap, handover_cap)):
            raise BudgetBlocked("Invalid campaign limits")
        with self._transaction() as db:
            now = self._now()
            db.execute("INSERT OR IGNORE INTO campaign_budget(id,deadline,cap,handover_cap,last_time) VALUES(?,?,?,?,?)", (self.key, now + minutes*60, cap, handover_cap, now))
            row = self._row(db)
            self._now(row)
            if row["pending"]:
                raise BudgetBlocked("Previous send is uncertain; inspect and reconcile it before restart")
            if now >= row["deadline"] or row["sends"] >= min(cap, row["cap"]):
                raise BudgetBlocked("Campaign runtime or send allowance exhausted")
            # Restart/settings can tighten the original allowance but never enlarge it.
            db.execute("UPDATE campaign_budget SET cap=MIN(cap,?),handover_cap=MIN(handover_cap,?),deadline=MIN(deadline,?),last_time=MAX(last_time,?) WHERE id=?", (cap, handover_cap, now+minutes*60, now,self.key))
            row = self._row(db)
            return dict(row)

    def reserve(self):
        with self._transaction() as db:
            row = self._row(db)
            now = self._now(row)
            if row["pending"] or now >= row["deadline"] or row["sends"] >= row["cap"]:
                raise BudgetBlocked("Campaign blocked by pending send, deadline or cap")
            db.execute("UPDATE campaign_budget SET sends=sends+1,pending=1,last_time=MAX(last_time,?) WHERE id=?", (now,self.key))
            return row["sends"]+1

    def settle(self, no_write=False):
        with self._transaction() as db:
            row = self._row(db)
            if not row["pending"]:
                raise BudgetBlocked("No pending campaign send")
            now = self._now(row)
            sends = row["sends"] - int(no_write)
            db.execute("UPDATE campaign_budget SET sends=?,pending=0,last_time=MAX(last_time,?) WHERE id=?", (sends,now,self.key))
            return sends

    def reserve_handover(self):
        with self._transaction() as db:
            row = self._row(db)
            now = self._now(row)
            if row["pending"] or now >= row["deadline"] or row["handovers"] >= row["handover_cap"] or row["sends"] >= row["cap"]:
                raise BudgetBlocked("Campaign handover allowance exhausted or pending send")
            db.execute("UPDATE campaign_budget SET handovers=handovers+1,last_time=MAX(last_time,?) WHERE id=?", (now,self.key))
            return row["handovers"]+1
