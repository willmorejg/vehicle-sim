"""
SQLite recorder.

Schema
------
  simulations  – one row per run (metadata, status)
  trips        – one row per OD pair routed
  positions    – one row per interpolated GPS ping

The positions table is designed for append-only writes (bulk INSERT) and
time-range / spatial queries.  Loading mod_spatialite is optional; if it is
present, geometry columns are added automatically.

Usage
-----

.. code-block:: python

    with Recorder(cfg) as rec:
        sim_id = rec.begin_simulation(label="union-county-100")
        trip_id = rec.begin_trip(sim_id, origin, dest, route)
        for pos in positions:
            rec.buffer_position(pos)
        rec.flush()
        rec.end_trip(trip_id, status="complete")
        rec.end_simulation(sim_id, status="complete")
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Generator

from .config import SimConfig
from .interpolator import SimPosition
from .router import Route

logger = logging.getLogger(__name__)

_DDL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous   = NORMAL;
PRAGMA foreign_keys  = ON;

CREATE TABLE IF NOT EXISTS simulations (
    id          TEXT PRIMARY KEY,
    label       TEXT,
    area_name   TEXT,
    costing     TEXT,
    dt_seconds  REAL,
    created_at  TEXT NOT NULL,
    finished_at TEXT,
    status      TEXT NOT NULL DEFAULT 'running'  -- running | complete | error
);

CREATE TABLE IF NOT EXISTS trips (
    id              TEXT PRIMARY KEY,
    simulation_id   TEXT NOT NULL REFERENCES simulations(id),
    origin_lat      REAL NOT NULL,
    origin_lon      REAL NOT NULL,
    dest_lat        REAL NOT NULL,
    dest_lon        REAL NOT NULL,
    route_length_m  REAL,
    route_duration_s REAL,
    route_source    TEXT,         -- 'valhalla' | 'networkx'
    position_count  INTEGER DEFAULT 0,
    created_at      TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'running'
);
CREATE INDEX IF NOT EXISTS idx_trips_sim ON trips(simulation_id);

CREATE TABLE IF NOT EXISTS positions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id     TEXT    NOT NULL REFERENCES trips(id),
    sim_time_s  REAL    NOT NULL,
    lat         REAL    NOT NULL,
    lon         REAL    NOT NULL,
    speed_ms    REAL,
    bearing_deg REAL,
    road_class  TEXT
);
CREATE INDEX IF NOT EXISTS idx_pos_trip     ON positions(trip_id);
CREATE INDEX IF NOT EXISTS idx_pos_triptime ON positions(trip_id, sim_time_s);
"""

_INSERT_SIM = """
INSERT INTO simulations (id, label, area_name, costing, dt_seconds, created_at, status)
VALUES (?, ?, ?, ?, ?, ?, 'running')
"""

_INSERT_TRIP = """
INSERT INTO trips (id, simulation_id, origin_lat, origin_lon, dest_lat, dest_lon,
                   route_length_m, route_duration_s, route_source, created_at, status)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running')
"""

_INSERT_POS = """
INSERT INTO positions (trip_id, sim_time_s, lat, lon, speed_ms, bearing_deg, road_class)
VALUES (?, ?, ?, ?, ?, ?, ?)
"""

_NOT_OPENED = "Recorder not opened"


class Recorder:
    """
    Context-manager that owns a SQLite connection and a write buffer.

    Thread safety: a single Recorder instance should only be used from one
    thread.  For multi-threaded simulations, create one Recorder per thread
    (each opens its own connection to the same database file — WAL mode
    allows concurrent readers + one writer).
    """

    def __init__(self, cfg: SimConfig) -> None:
        self.cfg = cfg
        self._conn: sqlite3.Connection | None = None
        self._buffer: list[tuple] = []

    # ── Context manager ───────────────────────────────────────────────────────

    def __enter__(self) -> "Recorder":
        self.open()
        return self

    def __exit__(self, exc_type, *_) -> None:
        try:
            self.flush()
        finally:
            self.close()

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def open(self) -> None:
        """Open the SQLite connection and apply the DDL."""
        self.cfg.ensure_dirs()
        self._conn = sqlite3.connect(
            str(self.cfg.db_path),
            check_same_thread=False,
            isolation_level=None,  # autocommit; we manage transactions manually
        )
        self._conn.executescript(_DDL)
        logger.debug("Recorder opened: %s", self.cfg.db_path)

    def close(self) -> None:
        """Close the SQLite connection."""
        if self._conn:
            self._conn.close()
            self._conn = None

    # ── Simulation lifecycle ──────────────────────────────────────────────────

    def begin_simulation(self, label: str = "") -> str:
        """Insert a simulation row and return its UUID."""
        sim_id = _new_id()
        self._exec(
            _INSERT_SIM,
            (
                sim_id,
                label,
                self.cfg.area_name,
                self.cfg.valhalla_costing,
                self.cfg.dt_seconds,
                _now(),
            ),
        )
        return sim_id

    def end_simulation(self, sim_id: str, status: str = "complete") -> None:
        """Mark a simulation as finished."""
        self._exec(
            "UPDATE simulations SET status=?, finished_at=? WHERE id=?",
            (status, _now(), sim_id),
        )

    # ── Trip lifecycle ────────────────────────────────────────────────────────

    def begin_trip(
        self,
        sim_id: str,
        origin: tuple[float, float],
        dest: tuple[float, float],
        route: Route,
    ) -> str:
        """Insert a trip row linked to sim_id and return its UUID."""
        trip_id = _new_id()
        self._exec(
            _INSERT_TRIP,
            (
                trip_id,
                sim_id,
                origin[0],
                origin[1],
                dest[0],
                dest[1],
                route.length_m,
                route.duration_s,
                route.source,
                _now(),
            ),
        )
        return trip_id

    def end_trip(
        self, trip_id: str, position_count: int, status: str = "complete"
    ) -> None:
        """Mark a trip as finished and record its position count."""
        self._exec(
            "UPDATE trips SET status=?, position_count=? WHERE id=?",
            (status, position_count, trip_id),
        )

    # ── Position writes ───────────────────────────────────────────────────────

    def buffer_position(self, pos: SimPosition) -> None:
        """Add one position to the write buffer."""
        self._buffer.append(
            (
                pos.trip_id,
                pos.sim_time_s,
                pos.lat,
                pos.lon,
                pos.speed_ms,
                pos.bearing_deg,
                pos.road_class,
            )
        )
        if len(self._buffer) >= self.cfg.batch_size:
            self.flush()

    def flush(self) -> int:
        """Write buffered positions to DB.  Returns number of rows written."""
        if not self._buffer:
            return 0
        n = len(self._buffer)
        assert self._conn is not None, _NOT_OPENED
        with self._transaction():
            self._conn.executemany(_INSERT_POS, self._buffer)
        self._buffer.clear()
        return n

    # ── Query helpers ─────────────────────────────────────────────────────────

    def simulation_summary(self, sim_id: str) -> dict:
        """Return aggregate stats for one simulation, or {} if not found."""
        assert self._conn is not None, _NOT_OPENED
        cur = self._conn.execute(
            """
            SELECT s.label, s.status, s.created_at, s.finished_at,
                   COUNT(DISTINCT t.id)   AS trip_count,
                   SUM(t.position_count)  AS total_positions,
                   SUM(t.route_length_m)  AS total_distance_m
            FROM simulations s
            LEFT JOIN trips t ON t.simulation_id = s.id
            WHERE s.id = ?
            GROUP BY s.id
            """,
            (sim_id,),
        )
        row = cur.fetchone()
        if not row:
            return {}
        cols = [d[0] for d in cur.description]
        return dict(zip(cols, row))

    def list_simulations(self) -> list[dict]:
        """Return all simulations ordered by creation time (newest first)."""
        assert self._conn is not None, _NOT_OPENED
        cur = self._conn.execute(
            """
            SELECT s.id, s.label, s.area_name, s.status, s.created_at,
                   COUNT(t.id) AS trips
            FROM simulations s
            LEFT JOIN trips t ON t.simulation_id = s.id
            GROUP BY s.id
            ORDER BY s.created_at DESC
            """
        )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    # ── Internal ──────────────────────────────────────────────────────────────

    def _exec(self, sql: str, params: tuple = ()) -> None:
        """Execute a single SQL statement with positional parameters."""
        assert self._conn is not None, _NOT_OPENED
        self._conn.execute(sql, params)

    @contextmanager
    def _transaction(self) -> Generator[None, None, None]:
        """Context manager for an explicit BEGIN / COMMIT / ROLLBACK block."""
        assert self._conn is not None
        self._conn.execute("BEGIN")
        try:
            yield
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise


def _new_id() -> str:
    """Return a new random UUID string."""
    return str(uuid.uuid4())


def _now() -> str:
    """Return the current UTC timestamp as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()
