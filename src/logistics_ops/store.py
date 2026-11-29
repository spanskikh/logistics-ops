"""Thread-safe append-only DuckDB audit store."""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any

import duckdb

from logistics_ops.models import (
    AuditRecord,
    PipelineNode,
    VerificationVerdict,
)

_DDL_TABLE = "\n".join(
    (
        "CREATE TABLE IF NOT EXISTS audit_events (",
        "    trace_id VARCHAR NOT NULL,",
        "    order_id VARCHAR NOT NULL,",
        "    node VARCHAR NOT NULL,",
        "    iteration INTEGER NOT NULL CHECK (iteration >= 1),",
        "    verdict VARCHAR NOT NULL,",
        "    unsat_core_json VARCHAR NOT NULL,",
        "    payload_hash VARCHAR NOT NULL,",
        "    created_at_utc TIMESTAMPTZ NOT NULL,",
        "    PRIMARY KEY (trace_id, iteration)",
        ")",
    )
)

_DDL_INDEX = " ".join(
    (
        "CREATE INDEX IF NOT EXISTS idx_audit_order_id",
        "ON audit_events (order_id)",
    )
)

_SQL_MAX_ITER = " ".join(
    (
        "SELECT COALESCE(MAX(iteration), 0)",
        "FROM audit_events",
        "WHERE trace_id = ?",
    )
)

_SQL_INSERT = " ".join(
    (
        "INSERT INTO audit_events (",
        "trace_id, order_id, node, iteration,",
        "verdict, unsat_core_json, payload_hash, created_at_utc",
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
    )
)

_SELECT_COLUMNS = " ".join(
    (
        "SELECT trace_id, order_id, node, iteration,",
        "verdict, unsat_core_json, payload_hash, created_at_utc",
        "FROM audit_events",
    )
)

_SQL_BY_TRACE = " ".join(
    (
        _SELECT_COLUMNS,
        "WHERE trace_id = ?",
        "ORDER BY iteration ASC",
    )
)

_SQL_BY_ORDER = " ".join(
    (
        _SELECT_COLUMNS,
        "WHERE order_id = ?",
        "ORDER BY created_at_utc ASC, trace_id ASC, iteration ASC",
    )
)

_SQL_LIST_ALL = " ".join(
    (
        _SELECT_COLUMNS,
        "ORDER BY created_at_utc ASC, trace_id ASC, iteration ASC",
    )
)

_SQL_COUNT = "SELECT COUNT(*) FROM audit_events"


class AuditStoreError(Exception):
    """Base error raised by DuckDBAuditStore operations."""


class AuditIntegrityError(AuditStoreError):
    """Raised when append-only or monotonic iteration rules are violated."""


def _row_to_record(row: tuple[Any, ...]) -> AuditRecord:
    """Convert a DuckDB result tuple into an immutable AuditRecord."""
    raw_ts = row[7]
    if not isinstance(raw_ts, datetime):
        raise AuditStoreError("Unexpected timestamp type returned by DuckDB.")
    ts_utc = (
        raw_ts.replace(tzinfo=UTC)
        if raw_ts.tzinfo is None
        else raw_ts.astimezone(UTC)
    )
    return AuditRecord(
        trace_id=str(row[0]),
        order_id=str(row[1]),
        node=PipelineNode(str(row[2])),
        iteration=int(row[3]),
        verdict=VerificationVerdict(str(row[4])),
        unsat_core_json=str(row[5]),
        payload_hash=str(row[6]),
        created_at_utc=ts_utc,
    )


class DuckDBAuditStore:
    """Thread-safe append-only DuckDB persistence for verification traces."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_target = str(db_path)
        if self._db_target != ":memory:":
            Path(self._db_target).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._closed = False
        self._conn = duckdb.connect(self._db_target)
        self._initialize_schema()

    def _initialize_schema(self) -> None:
        with self._lock:
            self._conn.execute(_DDL_TABLE)
            self._conn.execute(_DDL_INDEX)

    def _ensure_open(self) -> None:
        if self._closed:
            raise AuditStoreError("DuckDBAuditStore connection is closed.")

    @property
    def is_closed(self) -> bool:
        """Return True once the underlying connection has been closed."""
        return self._closed

    def append(self, record: AuditRecord) -> AuditRecord:
        """Append one AuditRecord atomically with monotonic iteration check."""
        with self._lock:
            self._ensure_open()
            self._conn.execute("BEGIN TRANSACTION")
            try:
                max_row = self._conn.execute(
                    _SQL_MAX_ITER,
                    [record.trace_id],
                ).fetchone()
                max_iter = int(max_row[0]) if max_row is not None else 0
                expected = max_iter + 1
                if record.iteration <= max_iter:
                    raise AuditIntegrityError(
                        "Duplicate or regressed iteration rejected by append-only store."
                    )
                if record.iteration != expected:
                    raise AuditIntegrityError(
                        f"Non-monotonic iteration {record.iteration}; expected {expected}."
                    )
                self._conn.execute(
                    _SQL_INSERT,
                    [
                        record.trace_id,
                        record.order_id,
                        record.node.value,
                        record.iteration,
                        record.verdict.value,
                        record.unsat_core_json,
                        record.payload_hash,
                        record.created_at_utc,
                    ],
                )
                self._conn.execute("COMMIT")
            except AuditStoreError:
                self._conn.execute("ROLLBACK")
                raise
            except duckdb.Error as exc:
                self._conn.execute("ROLLBACK")
                raise AuditIntegrityError(f"DuckDB write failed: {exc}") from exc
        return record

    def get_trace(self, trace_id: str) -> tuple[AuditRecord, ...]:
        """Fetch all audit iterations for a trace_id in ascending order."""
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(_SQL_BY_TRACE, [trace_id]).fetchall()
        return tuple(_row_to_record(row) for row in rows)

    def get_by_order(self, order_id: str) -> tuple[AuditRecord, ...]:
        """Fetch all audit records for an order_id ordered chronologically."""
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(_SQL_BY_ORDER, [order_id]).fetchall()
        return tuple(_row_to_record(row) for row in rows)

    def list_all(self) -> tuple[AuditRecord, ...]:
        """Fetch every audit record in chronological order."""
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(_SQL_LIST_ALL).fetchall()
        return tuple(_row_to_record(row) for row in rows)

    def count(self) -> int:
        """Return the total number of persisted audit rows."""
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(_SQL_COUNT).fetchone()
        return int(row[0]) if row is not None else 0

    def close(self) -> None:
        """Close the DuckDB connection safely and idempotently."""
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    async def append_async(self, record: AuditRecord) -> AuditRecord:
        """Asynchronously append an AuditRecord via asyncio.to_thread."""
        return await asyncio.to_thread(self.append, record)

    async def get_trace_async(self, trace_id: str) -> tuple[AuditRecord, ...]:
        """Asynchronously fetch audit rows for trace_id."""
        return await asyncio.to_thread(self.get_trace, trace_id)

    async def get_by_order_async(self, order_id: str) -> tuple[AuditRecord, ...]:
        """Asynchronously fetch audit rows for order_id."""
        return await asyncio.to_thread(self.get_by_order, order_id)

    async def list_all_async(self) -> tuple[AuditRecord, ...]:
        """Asynchronously fetch all audit rows."""
        return await asyncio.to_thread(self.list_all)

    async def count_async(self) -> int:
        """Asynchronously return total audit row count."""
        return await asyncio.to_thread(self.count)

    async def close_async(self) -> None:
        """Asynchronously close the store."""
        await asyncio.to_thread(self.close)

    def __enter__(self) -> DuckDBAuditStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()
