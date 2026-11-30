"""SQLite persistence layer.

One row in ``image`` (the base PNG) plus up to 32 rows in ``strokes``.
Revoked strokes are kept (``revoked = 1``): their stored samples and the
provenance bits of later strokes still reference them, and the history is
what makes "which pixels sampled from this stroke?" answerable after undo.
"""

from __future__ import annotations

import os
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS image (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    width       INTEGER NOT NULL,
    height      INTEGER NOT NULL,
    png         BLOB NOT NULL,
    uploaded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS strokes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    seq         INTEGER NOT NULL UNIQUE,          -- 0..31, provenance bit index
    sample_x    INTEGER NOT NULL,
    sample_y    INTEGER NOT NULL,
    patch_x     INTEGER NOT NULL,
    patch_y     INTEGER NOT NULL,
    w           INTEGER NOT NULL,
    h           INTEGER NOT NULL,
    sample_data BLOB NOT NULL,                    -- w*h bytes, pixels at stroke time
    sample_prov BLOB NOT NULL,                    -- w*h little-endian uint32, own bit included
    revoked     INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


class Store:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()  # serializes read-modify-write requests
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    # ---- base image -----------------------------------------------------

    def get_image(self) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute("SELECT * FROM image WHERE id = 1").fetchone()

    def replace_image(self, width: int, height: int, png: bytes) -> int:
        """Store a new base image and clear all strokes. Returns strokes cleared."""
        with self._connect() as conn:
            cleared = conn.execute("SELECT COUNT(*) AS c FROM strokes").fetchone()["c"]
            conn.execute("DELETE FROM strokes")
            conn.execute(
                "INSERT INTO image (id, width, height, png, uploaded_at)"
                " VALUES (1, ?, ?, ?, CURRENT_TIMESTAMP)"
                " ON CONFLICT(id) DO UPDATE SET"
                "   width=excluded.width, height=excluded.height,"
                "   png=excluded.png, uploaded_at=CURRENT_TIMESTAMP",
                (width, height, png),
            )
            return cleared

    # ---- strokes ----------------------------------------------------------

    def list_strokes(self, only_active: bool = False) -> list[sqlite3.Row]:
        query = "SELECT * FROM strokes"
        if only_active:
            query += " WHERE revoked = 0"
        query += " ORDER BY seq"
        with self._connect() as conn:
            return conn.execute(query).fetchall()

    def get_stroke(self, stroke_id: int) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM strokes WHERE id = ?", (stroke_id,)
            ).fetchone()

    def stroke_count(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) AS c FROM strokes").fetchone()["c"]

    def next_seq(self) -> int:
        with self._connect() as conn:
            return conn.execute(
                "SELECT COALESCE(MAX(seq) + 1, 0) AS s FROM strokes"
            ).fetchone()["s"]

    def add_stroke(
        self, seq: int, sx: int, sy: int, px: int, py: int,
        w: int, h: int, sample_data: bytes, sample_prov: bytes,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO strokes"
                " (seq, sample_x, sample_y, patch_x, patch_y, w, h, sample_data, sample_prov)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (seq, sx, sy, px, py, w, h, sample_data, sample_prov),
            )
            return cur.lastrowid

    def revoke(self, stroke_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE strokes SET revoked = 1 WHERE id = ?", (stroke_id,))
