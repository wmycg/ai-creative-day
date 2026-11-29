"""Synchronous local state for the Unreal build and GPU queues."""

import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager


_BUILD_FIELDS = ("id", "status", "node", "lease", "entry", "sha256", "phase")
_SESSION_FIELDS = ("id", "status", "node", "lease", "build_id")


class State:
    GPU_LEASE = 30
    START_TIMEOUT = 120
    IDLE_TIMEOUT = 60
    QUEUE_TIMEOUT = 300
    SESSION_TIMEOUT = 1800

    def __init__(self, db, clock=time.time):
        self._clock = clock
        self._lock = threading.RLock()
        self._db = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS builds (
                seq INTEGER PRIMARY KEY,
                id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                node TEXT,
                lease TEXT,
                lease_until REAL,
                entry TEXT,
                sha256 TEXT,
                phase TEXT
            );
            CREATE TABLE IF NOT EXISTS sessions (
                seq INTEGER PRIMARY KEY,
                id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                node TEXT,
                lease TEXT,
                lease_until REAL,
                deadline REAL,
                build_id TEXT NOT NULL REFERENCES builds(id),
                candidate INTEGER NOT NULL
            );
            UPDATE builds SET status = 'failed', phase = 'retired',
                node = NULL, lease = NULL, lease_until = NULL
            WHERE status IN ('queued', 'building');
            DROP INDEX IF EXISTS build_queue;
            DROP INDEX IF EXISTS build_slot;
            CREATE INDEX IF NOT EXISTS session_queue ON sessions(status, seq);
            CREATE UNIQUE INDEX IF NOT EXISTS gpu_slot ON sessions(node)
                WHERE status IN ('starting', 'ready', 'cleanup');
            COMMIT;
        """)
        if 'hard_deadline' not in {row['name'] for row in self._db.execute('PRAGMA table_info(sessions)')}:
            self._db.execute('ALTER TABLE sessions ADD COLUMN hard_deadline REAL')

        if 'project' not in {row['name'] for row in self._db.execute('PRAGMA table_info(builds)')}:
            self._db.execute('ALTER TABLE builds ADD COLUMN project TEXT')

    def close(self):
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                now = self._clock()
                self._db.execute("""
                    UPDATE sessions SET status = 'cleanup', lease_until = NULL, deadline = NULL
                    WHERE status IN ('starting', 'ready') AND (lease_until <= ? OR deadline <= ? OR hard_deadline <= ?)
                """, (now, now, now))
                self._db.execute("UPDATE sessions SET status = 'ended' WHERE status = 'queued' AND deadline <= ?", (now,))
                # Persist expiry even if the requested operation is rejected.
                self._db.execute("SAVEPOINT operation")
                try:
                    yield now
                except ValueError:
                    self._db.execute("ROLLBACK TO operation")
                    self._db.commit()
                    raise
                self._db.commit()
            except BaseException:
                if self._db.in_transaction:
                    self._db.rollback()
                raise

    def _one(self, sql, *params):
        return self._db.execute(sql, params).fetchone()

    @staticmethod
    def _text(value, name):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a nonempty string")

    @staticmethod
    def _result(row, fields):
        return None if row is None else {field: row[field] for field in fields}

    def _build_row(self, id):
        self._text(id, "id")
        return self._one("SELECT * FROM builds WHERE id = ?", id)

    def _session_row(self, id):
        self._text(id, "id")
        return self._one("""
            SELECT s.*, b.entry, b.sha256 FROM sessions s JOIN builds b ON b.id = s.build_id
            WHERE s.id = ?
        """, id)

    def _session_result(self, row):
        result = self._result(row, _SESSION_FIELDS + ("entry", "sha256"))
        if result is not None:
            result["candidate"] = bool(row["candidate"])
            if row['status'] == 'queued':
                result['position'] = self._one("SELECT count(*) AS n FROM sessions WHERE status = 'queued' AND seq <= ?", row['seq'])['n']
        return result

    def _active_row(self):
        return self._one("SELECT * FROM builds WHERE status = 'published' ORDER BY seq DESC LIMIT 1")

    def _busy(self, node):
        self._text(node, "node")
        return self._one("""
            SELECT 1 FROM sessions WHERE node = ? AND status IN ('starting', 'ready', 'cleanup')
            LIMIT 1
        """, node) is not None

    @staticmethod
    def _owned(row, node, lease, *statuses):
        if (row is None or row["status"] not in statuses or not lease
                or row["node"] != node or row["lease"] != lease):
            raise ValueError("invalid task state, node, or lease")

    def create_candidate(self, id, entry, sha256, *, project=None):
        self._text(entry, 'entry')
        self._text(sha256, 'sha256')
        with self._transaction():
            if self._build_row(id) is not None:
                raise ValueError('build id already exists')
            self._db.execute("""
                INSERT INTO builds(id, status, phase, entry, sha256, project)
                VALUES (?, 'candidate', 'imported', ?, ?, ?)
            """, (id, entry, sha256, project))
            return self._result(self._build_row(id), _BUILD_FIELDS)

    def list_builds(self):
        with self._transaction():
            active = self._active_row()
            return [dict(self._result(row, _BUILD_FIELDS),
                         active=active is not None and row["id"] == active["id"])
                    for row in self._db.execute("SELECT * FROM builds ORDER BY seq")]

    def build(self, id):
        with self._transaction():
            return self._result(self._build_row(id), _BUILD_FIELDS)

    def active(self):
        with self._transaction():
            return self._result(self._active_row(), _BUILD_FIELDS)

    def enqueue(self, build_id=None, *, published_build_id=None):
        with self._transaction() as now:
            candidate = build_id is not None
            if candidate and published_build_id is not None:
                raise ValueError("specify only one build selection")
            if candidate:
                build = self._build_row(build_id)
            elif published_build_id is not None:
                build = self._build_row(published_build_id)
            else:
                build = self._active_row()
            if build is None or build["status"] != ("candidate" if candidate else "published"):
                raise ValueError("no eligible build for this session")
            id = uuid.uuid4().hex
            self._db.execute("""
                INSERT INTO sessions(id, status, build_id, candidate, deadline) VALUES (?, 'queued', ?, ?, ?)
            """, (id, build["id"], candidate, now + self.QUEUE_TIMEOUT))
            return self._session_result(self._session_row(id))

    def session(self, id):
        with self._transaction():
            return self._session_result(self._session_row(id))

    def claim_gpu(self, node):
        with self._transaction() as now:
            if self._busy(node):
                return None
            row = self._one("SELECT id FROM sessions WHERE status = 'queued' ORDER BY seq LIMIT 1")
            if row is None:
                return None
            id = row["id"]
            self._db.execute("""
                UPDATE sessions SET status = 'starting', node = ?, lease = ?, lease_until = ?, deadline = ?
                WHERE id = ?
            """, (node, secrets.token_urlsafe(24), now + self.GPU_LEASE, now + self.START_TIMEOUT, id))
            return self._session_result(self._session_row(id))

    def gpu_heartbeat(self, node, id, lease):
        with self._transaction() as now:
            row = self._session_row(id)
            self._owned(row, node, lease, "starting", "ready", "cleanup")
            if row['status'] != 'cleanup':
                self._db.execute("UPDATE sessions SET lease_until = ? WHERE id = ?", (now + self.GPU_LEASE, id))
            return self._session_result(row)

    def gpu_ready(self, node, id, lease):
        with self._transaction() as now:
            self._owned(self._session_row(id), node, lease, "starting")
            self._db.execute("UPDATE sessions SET status = 'ready', deadline = ?, hard_deadline = ? WHERE id = ?",
                             (now + self.IDLE_TIMEOUT, now + self.SESSION_TIMEOUT, id))
            return self._session_result(self._session_row(id))

    def gpu_clean(self, node, id, lease, ok):
        with self._transaction():
            row = self._session_row(id)
            self._owned(row, node, lease, "starting", "ready", "cleanup")
            if not isinstance(ok, bool):
                raise ValueError("ok must be a boolean")
            if ok:
                self._db.execute("UPDATE sessions SET status = 'ended', lease = NULL, lease_until = NULL, deadline = NULL WHERE id = ?", (id,))
            else:
                self._db.execute("UPDATE sessions SET status = 'cleanup', lease_until = NULL, deadline = NULL WHERE id = ?", (id,))
            return self._session_result(self._session_row(id))

    def touch(self, id):
        with self._transaction() as now:
            row = self._session_row(id)
            if row is None or row["status"] not in ("queued", "starting", "ready"):
                raise ValueError("session cannot be touched")
            if row["status"] == "ready":
                self._db.execute("UPDATE sessions SET deadline = ? WHERE id = ?", (now + self.IDLE_TIMEOUT, id))
            return self._session_result(row)

    def end(self, id):
        with self._transaction():
            row = self._session_row(id)
            if row is None:
                raise ValueError("unknown session")
            if row["status"] in ("queued", "starting", "ready"):
                status = "ended" if row["status"] == "queued" else "cleanup"
                self._db.execute("""
                    UPDATE sessions SET status = ?, lease_until = NULL, deadline = NULL WHERE id = ?
                """, (status, id))
                row = self._session_row(id)
            return self._session_result(row)

    def confirm(self, id):
        """Publish after the API has verified administrator interaction and video."""
        with self._transaction():
            session = self._session_row(id)
            if session is None or not session["candidate"] or session["status"] != "ready":
                raise ValueError("publication requires a ready candidate session")
            build = self._build_row(session["build_id"])
            active = self._one("SELECT seq FROM builds WHERE status='published' AND project IS ? ORDER BY seq DESC LIMIT 1",
                               build['project'])
            if build["status"] != "candidate" or (active is not None and build["seq"] <= active["seq"]):
                raise ValueError("build is not a newer candidate")
            self._db.execute("UPDATE builds SET status = 'published' WHERE id = ?", (build["id"],))
            return self._result(self._build_row(build["id"]), _BUILD_FIELDS)
