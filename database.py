"""SQLite persistence layer for the Smart Traffic Signal Control and Monitoring System."""

from __future__ import annotations

import csv
import io
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


class TrafficDatabase:
    """Thread-safe SQLite storage for telemetry snapshots, control logs, and alerts."""

    def __init__(self, db_path: str | Path = "traffic_data.db") -> None:
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                PRAGMA journal_mode=WAL;

                CREATE TABLE IF NOT EXISTS telemetry_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    intersection_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    total_queue INTEGER NOT NULL,
                    avg_wait_sec REAL NOT NULL,
                    throughput_per_min REAL NOT NULL,
                    congestion_index REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_telemetry_int_ts
                    ON telemetry_history (intersection_id, timestamp DESC);

                CREATE TABLE IF NOT EXISTS control_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    intersection_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    details TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_events_ts
                    ON control_events (timestamp DESC);

                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    intersection_id TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    category TEXT NOT NULL,
                    message TEXT NOT NULL,
                    resolved INTEGER NOT NULL DEFAULT 0,
                    resolved_at REAL
                );

                CREATE INDEX IF NOT EXISTS idx_alerts_active
                    ON alerts (resolved, timestamp DESC);
                """
            )
            self._conn.commit()

    def record_telemetry(
        self,
        intersection_id: str,
        mode: str,
        phase: str,
        total_queue: int,
        avg_wait_sec: float,
        throughput_per_min: float,
        congestion_index: float,
        timestamp: float | None = None,
    ) -> None:
        ts = timestamp if timestamp is not None else time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO telemetry_history (
                    timestamp, intersection_id, mode, phase,
                    total_queue, avg_wait_sec, throughput_per_min, congestion_index
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    intersection_id,
                    mode,
                    phase,
                    total_queue,
                    round(avg_wait_sec, 2),
                    round(throughput_per_min, 2),
                    round(congestion_index, 1),
                ),
            )
            # Keep history bounded to recent 5000 rows so the DB stays fast.
            self._conn.execute(
                """
                DELETE FROM telemetry_history
                WHERE id NOT IN (
                    SELECT id FROM telemetry_history ORDER BY id DESC LIMIT 5000
                )
                """
            )
            self._conn.commit()

    def log_event(
        self,
        intersection_id: str,
        event_type: str,
        details: str,
        actor: str = "SYSTEM",
        timestamp: float | None = None,
    ) -> int:
        ts = timestamp if timestamp is not None else time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO control_events (timestamp, intersection_id, event_type, actor, details)
                VALUES (?, ?, ?, ?, ?)
                """,
                (ts, intersection_id, event_type, actor, details),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def create_alert(
        self,
        intersection_id: str,
        severity: str,
        category: str,
        message: str,
        timestamp: float | None = None,
    ) -> int | None:
        """Insert an alert unless an unresolved alert with the same intersection & category exists."""
        ts = timestamp if timestamp is not None else time.time()
        with self._lock:
            existing = self._conn.execute(
                """
                SELECT id FROM alerts
                WHERE intersection_id = ? AND category = ? AND resolved = 0
                LIMIT 1
                """,
                (intersection_id, category),
            ).fetchone()
            if existing:
                return None
            cur = self._conn.execute(
                """
                INSERT INTO alerts (timestamp, intersection_id, severity, category, message, resolved)
                VALUES (?, ?, ?, ?, ?, 0)
                """,
                (ts, intersection_id, severity, category, message),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def resolve_alerts(self, intersection_id: str, category: str) -> None:
        ts = time.time()
        with self._lock:
            self._conn.execute(
                """
                UPDATE alerts
                SET resolved = 1, resolved_at = ?
                WHERE intersection_id = ? AND category = ? AND resolved = 0
                """,
                (ts, intersection_id, category),
            )
            self._conn.commit()

    def resolve_alert_by_id(self, alert_id: int) -> bool:
        ts = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE alerts
                SET resolved = 1, resolved_at = ?
                WHERE id = ? AND resolved = 0
                """,
                (ts, alert_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def get_telemetry(self, intersection_id: str, limit: int = 60) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT timestamp, intersection_id, mode, phase,
                       total_queue, avg_wait_sec, throughput_per_min, congestion_index
                FROM telemetry_history
                WHERE intersection_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (intersection_id, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def get_events(self, limit: int = 50, intersection_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if intersection_id:
                rows = self._conn.execute(
                    """
                    SELECT id, timestamp, intersection_id, event_type, actor, details
                    FROM control_events
                    WHERE intersection_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (intersection_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, timestamp, intersection_id, event_type, actor, details
                    FROM control_events
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        return [dict(row) for row in rows]

    def get_alerts(self, include_resolved: bool = False, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            if include_resolved:
                rows = self._conn.execute(
                    """
                    SELECT id, timestamp, intersection_id, severity, category, message, resolved, resolved_at
                    FROM alerts
                    ORDER BY resolved ASC, id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, timestamp, intersection_id, severity, category, message, resolved, resolved_at
                    FROM alerts
                    WHERE resolved = 0
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        return [dict(row) for row in rows]

    def export_telemetry_csv(self, intersection_id: str | None = None, limit: int = 500) -> str:
        with self._lock:
            if intersection_id:
                rows = self._conn.execute(
                    """
                    SELECT timestamp, intersection_id, mode, phase,
                           total_queue, avg_wait_sec, throughput_per_min, congestion_index
                    FROM telemetry_history
                    WHERE intersection_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (intersection_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT timestamp, intersection_id, mode, phase,
                           total_queue, avg_wait_sec, throughput_per_min, congestion_index
                    FROM telemetry_history
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "timestamp",
                "intersection_id",
                "mode",
                "phase",
                "total_queue",
                "avg_wait_sec",
                "throughput_per_min",
                "congestion_index",
            ]
        )
        for row in reversed(rows):
            writer.writerow(
                [
                    row["timestamp"],
                    row["intersection_id"],
                    row["mode"],
                    row["phase"],
                    row["total_queue"],
                    row["avg_wait_sec"],
                    row["throughput_per_min"],
                    row["congestion_index"],
                ]
            )
        return output.getvalue()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
