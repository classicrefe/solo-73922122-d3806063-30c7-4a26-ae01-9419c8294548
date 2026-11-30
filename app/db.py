"""SQLite persistence layer.

One row in ``image`` (the base PNG plus its sealed-in review marks and the
current editing round) plus the full stroke history.  Revoked strokes are
kept (``revoked = 1``): their stored samples and the provenance bits of later
strokes still reference them, and the history is what makes "which pixels
sampled from this stroke?" answerable after undo.

Sealing (``Store.seal``) bakes the current composite into the base image and
advances ``image.round`` in a single UPDATE, so the new base, the review
marks and the fresh 32-stroke quota all take effect atomically — and a failed
seal leaves the old base, strokes and review state untouched.  Strokes carry
their ``round``; strokes of earlier rounds are sealed history and can no
longer be revoked.

Databases created by the previous schema version (no ``round``/``bit``/
``sample_marker``/``markers`` columns) are migrated in place on open.
"""

from __future__ import annotations

import os
import sqlite3
import threading

from . import engine

SCHEMA = """
CREATE TABLE IF NOT EXISTS image (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    width       INTEGER NOT NULL,
    height      INTEGER NOT NULL,
    png         BLOB NOT NULL,
    markers     BLOB,                            -- packed per-pixel review-mark masks
    round       INTEGER NOT NULL DEFAULT 0,      -- current editing round
    uploaded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS strokes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    seq           INTEGER NOT NULL,               -- global ordinal, keeps increasing
    bit           INTEGER,                        -- provenance bit index within its round (0..31)
    round         INTEGER NOT NULL DEFAULT 0,     -- editing round the stroke belongs to
    sample_x      INTEGER NOT NULL,
    sample_y      INTEGER NOT NULL,
    patch_x       INTEGER NOT NULL,
    patch_y       INTEGER NOT NULL,
    w             INTEGER NOT NULL,
    h             INTEGER NOT NULL,
    sample_data   BLOB NOT NULL,                  -- w*h bytes, pixels at stroke time
    sample_prov   BLOB NOT NULL,                  -- w*h little-endian uint32, own bit included
    sample_marker BLOB,                           -- packed w*h review-mark masks at stroke time
    revoked       INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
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
            self._migrate(conn)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Bring databases created by older schema versions up to date."""
        scols = {r["name"] for r in conn.execute("PRAGMA table_info(strokes)")}
        if "round" not in scols:
            conn.execute(
                "ALTER TABLE strokes ADD COLUMN round INTEGER NOT NULL DEFAULT 0"
            )
        if "bit" not in scols:
            conn.execute("ALTER TABLE strokes ADD COLUMN bit INTEGER")
            # legacy rows: provenance bit index was the per-round seq itself
            conn.execute("UPDATE strokes SET bit = seq WHERE bit IS NULL")
        if "sample_marker" not in scols:
            conn.execute("ALTER TABLE strokes ADD COLUMN sample_marker BLOB")
        icols = {r["name"] for r in conn.execute("PRAGMA table_info(image)")}
        if "markers" not in icols:
            conn.execute("ALTER TABLE image ADD COLUMN markers BLOB")
        if "round" not in icols:
            conn.execute(
                "ALTER TABLE image ADD COLUMN round INTEGER NOT NULL DEFAULT 0"
            )

    # ---- base image -----------------------------------------------------

    def get_image(self) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute("SELECT * FROM image WHERE id = 1").fetchone()

    def replace_image(self, width: int, height: int, png: bytes) -> tuple[int, bool]:
        """Store a new base image; clear all strokes and review marks.

        Returns (strokes cleared, whether any review marks were cleared).
        """
        with self._connect() as conn:
            cleared = conn.execute("SELECT COUNT(*) AS c FROM strokes").fetchone()["c"]
            old = conn.execute("SELECT markers FROM image WHERE id = 1").fetchone()
            had_markers = bool(old) and engine.has_markers(old["markers"])
            conn.execute("DELETE FROM strokes")
            conn.execute(
                "INSERT INTO image (id, width, height, png, markers, round, uploaded_at)"
                " VALUES (1, ?, ?, ?, NULL, 0, CURRENT_TIMESTAMP)"
                " ON CONFLICT(id) DO UPDATE SET"
                "   width=excluded.width, height=excluded.height, png=excluded.png,"
                "   markers=NULL, round=0, uploaded_at=CURRENT_TIMESTAMP",
                (width, height, png),
            )
            return cleared, had_markers

    def seal(self, png: bytes, markers: bytes) -> None:
        """Bake the composite into the base and open the next round, atomically.

        Single UPDATE: new base PNG, baked review marks and the round
        increment (which resets the stroke quota) commit or roll back as one.
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE image SET png = ?, markers = ?, round = round + 1,"
                " uploaded_at = CURRENT_TIMESTAMP WHERE id = 1",
                (png, markers),
            )

    # ---- strokes ----------------------------------------------------------

    def list_strokes(
        self, only_active: bool = False, only_round: int | None = None
    ) -> list[sqlite3.Row]:
        query = "SELECT * FROM strokes"
        clauses, args = [], []
        if only_active:
            clauses.append("revoked = 0")
        if only_round is not None:
            clauses.append("round = ?")
            args.append(only_round)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY seq"
        with self._connect() as conn:
            return conn.execute(query, args).fetchall()

    def get_stroke(self, stroke_id: int) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM strokes WHERE id = ?", (stroke_id,)
            ).fetchone()

    def round_stroke_count(self, round_no: int) -> int:
        """Strokes (including revoked) placed in the given editing round."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) AS c FROM strokes WHERE round = ?", (round_no,)
            ).fetchone()["c"]

    def next_seq(self) -> int:
        with self._connect() as conn:
            return conn.execute(
                "SELECT COALESCE(MAX(seq) + 1, 0) AS s FROM strokes"
            ).fetchone()["s"]

    def add_stroke(
        self, seq: int, bit: int, round_no: int, sx: int, sy: int, px: int, py: int,
        w: int, h: int, sample_data: bytes, sample_prov: bytes, sample_marker: bytes,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO strokes"
                " (seq, bit, round, sample_x, sample_y, patch_x, patch_y,"
                "  w, h, sample_data, sample_prov, sample_marker)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (seq, bit, round_no, sx, sy, px, py, w, h,
                 sample_data, sample_prov, sample_marker),
            )
            return cur.lastrowid

    def revoke(self, stroke_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE strokes SET revoked = 1 WHERE id = ?", (stroke_id,))
