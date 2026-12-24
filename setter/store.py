"""SQLite storage: the webhook inbox, the conversation, the callback queue, the cost ledger and the audit trail."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (
  key TEXT PRIMARY KEY, source TEXT, payload TEXT, status TEXT DEFAULT 'new', attempts INTEGER DEFAULT 0,
  error TEXT, received_at TEXT, next_try_at TEXT);
CREATE TABLE IF NOT EXISTS turns (
  id INTEGER PRIMARY KEY AUTOINCREMENT, contact_id TEXT, channel TEXT, role TEXT, text TEXT, at TEXT,
  ext_id TEXT UNIQUE, interrupted INTEGER DEFAULT 0, answered INTEGER DEFAULT 1);
CREATE INDEX IF NOT EXISTS turns_contact ON turns(contact_id, id);
CREATE TABLE IF NOT EXISTS callbacks (
  id TEXT PRIMARY KEY, contact_id TEXT, phone TEXT, due_at TEXT, reason TEXT, status TEXT DEFAULT 'queued',
  attempts INTEGER DEFAULT 0, call_id TEXT, known_appointment TEXT, stop_reason TEXT, stopped_by TEXT, created_at TEXT, updated_at TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_callback ON callbacks(contact_id) WHERE status IN ('queued','dialing');
CREATE TABLE IF NOT EXISTS contacts (
  contact_id TEXT PRIMARY KEY, name TEXT, phone TEXT, opted_out INTEGER DEFAULT 0, paused INTEGER DEFAULT 0,
  updated_at TEXT);
CREATE TABLE IF NOT EXISTS costs (
  ref TEXT PRIMARY KEY, contact_id TEXT, kind TEXT, quantity REAL, unit TEXT, usd REAL, estimated INTEGER, at TEXT);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, contact_id TEXT, event TEXT, detail TEXT, data TEXT, at TEXT);
"""


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


class Store:
    def __init__(self, path: Path | str, clock=now_utc):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def _now(self) -> str:
        return self.clock().astimezone(timezone.utc).isoformat(timespec="seconds")

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

    def rows(self, sql: str, *args: Any) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def one(self, sql: str, *args: Any) -> dict | None:
        found = self.rows(sql, *args)
        return found[0] if found else None

    # ------------------------------------------------- webhook inbox

    def receive(self, key: str, source: str, payload: dict) -> bool:
        """Save a webhook before answering 200. False means it was already received."""
        with self.tx() as db:
            cur = db.execute("INSERT OR IGNORE INTO inbox(key,source,payload,received_at,next_try_at) VALUES(?,?,?,?,?)",
                             (key, source, json.dumps(payload), self._now(), self._now()))
            return cur.rowcount == 1

    def claim_event(self) -> dict | None:
        with self.tx() as db:
            row = db.execute("SELECT * FROM inbox WHERE status='new' AND next_try_at<=? ORDER BY received_at, rowid LIMIT 1",
                             (self._now(),)).fetchone()
            if row is None:
                return None
            db.execute("UPDATE inbox SET status='working', attempts=attempts+1 WHERE key=?", (row["key"],))
            return {**dict(row), "attempts": row["attempts"] + 1, "payload": json.loads(row["payload"])}

    def finish_event(self, key: str, error: str | None = None, retry_in: int | None = None) -> None:
        status = "done" if error is None else ("new" if retry_in is not None else "failed")
        later = (self.clock() + timedelta(seconds=retry_in or 0)).astimezone(timezone.utc).isoformat(timespec="seconds")
        with self.tx() as db:
            db.execute("UPDATE inbox SET status=?, error=?, next_try_at=? WHERE key=?", (status, error, later, key))

    def retry_event(self, key: str) -> bool:
        with self.tx() as db:
            return db.execute("UPDATE inbox SET status='new', attempts=0, next_try_at=? WHERE key=? AND status='failed'",
                              (self._now(), key)).rowcount == 1

    def recover(self) -> None:
        """After a crash: events go back in the inbox. Calls that were being placed are NOT dialled again."""
        with self.tx() as db:
            db.execute("UPDATE inbox SET status='new' WHERE status='working'")
            db.execute("UPDATE callbacks SET status='failed', stop_reason='The app restarted while placing this call. "
                       "Not dialled again, to avoid a double call.', stopped_by='restart', updated_at=? "
                       "WHERE status='dialing' AND call_id IS NULL", (self._now(),))

    # --------------------------------------------------- conversation

    def add_turn(self, contact_id: str, channel: str, role: str, text: str, ext_id: str | None = None,
                 interrupted: bool = False, at: str | None = None, answered: bool = True) -> int | None:
        with self.tx() as db:
            cur = db.execute("INSERT OR IGNORE INTO turns(contact_id,channel,role,text,at,ext_id,interrupted,answered) "
                             "VALUES(?,?,?,?,?,?,?,?)",
                             (contact_id, channel, role, text, at or self._now(), ext_id or uuid.uuid4().hex, int(interrupted), int(answered)))
            return cur.lastrowid if cur.rowcount else None

    def turns(self, contact_id: str, limit: int = 60) -> list[dict]:
        return self.rows("SELECT * FROM (SELECT * FROM turns WHERE contact_id=? ORDER BY id DESC LIMIT ?) ORDER BY id",
                         contact_id, limit)

    def unanswered(self, contact_id: str) -> list[dict]:
        return self.rows("SELECT * FROM turns WHERE contact_id=? AND role='lead' AND answered=0 ORDER BY id", contact_id)

    def mark_answered(self, ids: list[int]) -> None:
        with self.tx() as db:
            db.executemany("UPDATE turns SET answered=1 WHERE id=?", [(i,) for i in ids])

    # ------------------------------------------------------- contacts

    def contact(self, contact_id: str) -> dict:
        with self.tx() as db:
            db.execute("INSERT OR IGNORE INTO contacts(contact_id,updated_at) VALUES(?,?)", (contact_id, self._now()))
        return self.one("SELECT * FROM contacts WHERE contact_id=?", contact_id)

    def set_contact(self, contact_id: str, **values: Any) -> None:
        allowed = {"name", "phone", "opted_out", "paused"}
        assert set(values) <= allowed
        self.contact(contact_id)
        sets = ", ".join(f"{k}=?" for k in values)
        with self.tx() as db:
            db.execute(f"UPDATE contacts SET {sets}, updated_at=? WHERE contact_id=?", (*values.values(), self._now(), contact_id))

    # ------------------------------------------------------ callbacks

    def queue_callback(self, contact_id: str, phone: str, due_at: datetime, reason: str,
                       known_appointment: str | None = None) -> dict:
        """One open callback per contact. Asking again moves the existing one."""
        due = due_at.astimezone(timezone.utc).isoformat(timespec="seconds")
        with self.tx() as db:
            open_ = db.execute("SELECT * FROM callbacks WHERE contact_id=? AND status IN ('queued','dialing')", (contact_id,)).fetchone()
            if open_ and open_["status"] == "dialing":
                return dict(open_)
            if open_:
                db.execute("UPDATE callbacks SET due_at=?, reason=?, known_appointment=?, updated_at=? WHERE id=?",
                           (due, reason, known_appointment, self._now(), open_["id"]))
                cid = open_["id"]
            else:
                cid = "cb_" + uuid.uuid4().hex[:10]
                db.execute("INSERT INTO callbacks(id,contact_id,phone,due_at,reason,known_appointment,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                           (cid, contact_id, phone, due, reason, known_appointment, self._now(), self._now()))
            return dict(db.execute("SELECT * FROM callbacks WHERE id=?", (cid,)).fetchone())

    def due_callbacks(self) -> list[dict]:
        return self.rows("SELECT * FROM callbacks WHERE status='queued' AND due_at<=? ORDER BY due_at", self._now())

    def claim_callback(self, cid: str) -> bool:
        with self.tx() as db:
            return db.execute("UPDATE callbacks SET status='dialing', attempts=attempts+1, updated_at=? WHERE id=? AND status='queued'",
                              (self._now(), cid)).rowcount == 1

    def update_callback(self, cid: str, status: str, reason: str | None = None, by: str | None = None,
                        call_id: str | None = None, due_at: datetime | None = None) -> None:
        with self.tx() as db:
            db.execute("UPDATE callbacks SET status=?, stop_reason=COALESCE(?,stop_reason), stopped_by=COALESCE(?,stopped_by), "
                       "call_id=COALESCE(?,call_id), due_at=COALESCE(?,due_at), updated_at=? WHERE id=?",
                       (status, reason, by, call_id, due_at.astimezone(timezone.utc).isoformat(timespec="seconds") if due_at else None,
                        self._now(), cid))

    def stop_callbacks(self, contact_id: str, reason: str, by: str) -> list[str]:
        """Cancel whatever is still queued. Atomic, so it can't race with claim_callback."""
        with self.tx() as db:
            ids = [r["id"] for r in db.execute("SELECT id FROM callbacks WHERE contact_id=? AND status='queued'", (contact_id,))]
            db.executemany("UPDATE callbacks SET status='cancelled', stop_reason=?, stopped_by=?, updated_at=? WHERE id=?",
                           [(reason, by, self._now(), i) for i in ids])
            return ids

    # ---------------------------------------------------------- costs

    def add_cost(self, ref: str, contact_id: str, kind: str, quantity: float, unit: str, usd: float, estimated: bool) -> None:
        with self.tx() as db:
            db.execute("INSERT INTO costs(ref,contact_id,kind,quantity,unit,usd,estimated,at) VALUES(?,?,?,?,?,?,?,?) "
                       "ON CONFLICT(ref) DO UPDATE SET quantity=excluded.quantity, usd=excluded.usd, estimated=excluded.estimated",
                       (ref, contact_id, kind, quantity, unit, usd, int(estimated), self._now()))

    def cost_summary(self, contact_id: str) -> dict:
        rows = self.rows("SELECT kind, unit, SUM(quantity) quantity, SUM(usd) usd, MAX(estimated) estimated FROM costs "
                         "WHERE contact_id=? GROUP BY kind, unit ORDER BY kind", contact_id)
        return {"lines": rows, "total_usd": round(sum(r["usd"] for r in rows), 5)}

    # ---------------------------------------------------------- audit

    def log(self, contact_id: str | None, event: str, detail: str, **data: Any) -> None:
        with self.tx() as db:
            db.execute("INSERT INTO audit(contact_id,event,detail,data,at) VALUES(?,?,?,?,?)",
                       (contact_id, event, detail, json.dumps(data), self._now()))

    def audit(self, contact_id: str) -> list[dict]:
        return self.rows("SELECT * FROM audit WHERE contact_id=? ORDER BY id", contact_id)
