"""Minimal durable idempotency ledger that never stores passenger details."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from collections.abc import Iterator


class BookingRegistry:
    """Persist order outcome metadata so a retry cannot blindly create another hold."""

    def __init__(self, path: str | None = None) -> None:
        self.path: str = path if path is not None else (os.getenv("ENCHANT_STATE_DB") or ".enchant/bookings.sqlite3")

    def _connect(self) -> sqlite3.Connection:
        if self.path != ":memory:":
            Path(self.path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute(
            """CREATE TABLE IF NOT EXISTS booking_attempts (
                fingerprint TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                order_id TEXT,
                booking_reference TEXT,
                total_amount TEXT,
                total_currency TEXT,
                live_mode INTEGER,
                updated_at TEXT NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS cancellation_attempts (
                cancellation_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                order_id TEXT,
                refund_amount TEXT,
                refund_currency TEXT,
                confirmed_at TEXT,
                updated_at TEXT NOT NULL
            )"""
        )
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _serialize(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def get(self, fingerprint: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM booking_attempts WHERE fingerprint = ?", (fingerprint,)
            ).fetchone()
        return self._serialize(row)

    def reserve(self, fingerprint: str) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM booking_attempts WHERE fingerprint = ?", (fingerprint,)
            ).fetchone()
            created = row is None
            if created:
                connection.execute(
                    "INSERT INTO booking_attempts (fingerprint, status, updated_at) VALUES (?, ?, ?)",
                    (fingerprint, "in_progress", now),
                )
                row = connection.execute(
                    "SELECT * FROM booking_attempts WHERE fingerprint = ?", (fingerprint,)
                ).fetchone()
            result = self._serialize(row) or {}
            result["_new"] = created
            return result

    def update(
        self,
        fingerprint: str,
        status: str,
        *,
        order_id: str | None = None,
        booking_reference: str | None = None,
        total_amount: str | None = None,
        total_currency: str | None = None,
        live_mode: bool | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute(
                """UPDATE booking_attempts SET status=?, order_id=?, booking_reference=?,
                   total_amount=?, total_currency=?, live_mode=?, updated_at=? WHERE fingerprint=?""",
                (status, order_id, booking_reference, total_amount, total_currency,
                 None if live_mode is None else int(live_mode), now, fingerprint),
            )

    def get_cancellation(self, cancellation_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM cancellation_attempts WHERE cancellation_id = ?", (cancellation_id,)
            ).fetchone()
        return self._serialize(row)

    def reserve_cancellation(self, cancellation_id: str, order_id: str) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM cancellation_attempts WHERE cancellation_id = ?", (cancellation_id,)
            ).fetchone()
            created = row is None
            if created:
                connection.execute(
                    "INSERT INTO cancellation_attempts (cancellation_id, status, order_id, updated_at) VALUES (?, ?, ?, ?)",
                    (cancellation_id, "in_progress", order_id, now),
                )
                row = connection.execute(
                    "SELECT * FROM cancellation_attempts WHERE cancellation_id = ?", (cancellation_id,)
                ).fetchone()
            result = self._serialize(row) or {}
            result["_new"] = created
            return result

    def update_cancellation(
        self, cancellation_id: str, status: str, *, order_id: str | None = None,
        refund_amount: str | None = None, refund_currency: str | None = None,
        confirmed_at: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute(
                """UPDATE cancellation_attempts SET status=?, order_id=?, refund_amount=?,
                   refund_currency=?, confirmed_at=?, updated_at=? WHERE cancellation_id=?""",
                (status, order_id, refund_amount, refund_currency, confirmed_at, now, cancellation_id),
            )
