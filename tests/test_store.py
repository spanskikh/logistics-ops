"""Persistence, monotonicity, async, and concurrency tests for DuckDBAuditStore."""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from logistics_ops.models import (
    AuditRecord,
    PipelineNode,
    VerificationVerdict,
    compute_payload_hash,
)
from logistics_ops.store import (
    AuditIntegrityError,
    AuditStoreError,
    DuckDBAuditStore,
)

BASE_UTC = datetime(2026, 9, 1, 10, 0, 0, tzinfo=UTC)


def _make_record(
    *,
    trace_id: str,
    order_id: str,
    iteration: int,
    verdict: VerificationVerdict = VerificationVerdict.SAT,
    unsat_core: tuple[str, ...] = (),
    node: PipelineNode = PipelineNode.CEGIS_GENERIC,
    offset_seconds: int = 0,
) -> AuditRecord:
    payload_seed = f"{trace_id}:{order_id}:{iteration}:{verdict.value}"
    return AuditRecord(
        trace_id=trace_id,
        order_id=order_id,
        node=node,
        iteration=iteration,
        verdict=verdict,
        unsat_core_json=json.dumps(list(unsat_core), separators=(",", ":")),
        payload_hash=compute_payload_hash(payload_seed),
        created_at_utc=BASE_UTC + timedelta(seconds=offset_seconds),
    )


def test_append_only_file_persistence_survives_reopen(tmp_path: Path) -> None:
    db_file = tmp_path / "nested" / "audit.duckdb"
    rec1 = _make_record(
        trace_id="trace-file-1",
        order_id="ORD-FILE-1",
        iteration=1,
        verdict=VerificationVerdict.UNSAT,
        unsat_core=("WEIGHT_CAP_EXCEEDED",),
        offset_seconds=1,
    )
    rec2 = _make_record(
        trace_id="trace-file-1",
        order_id="ORD-FILE-1",
        iteration=2,
        verdict=VerificationVerdict.SAT,
        offset_seconds=2,
    )

    with DuckDBAuditStore(db_file) as store:
        assert store.is_closed is False
        assert store.append(rec1) == rec1
        assert store.append(rec2) == rec2
        assert store.count() == 2

    assert store.is_closed is True
    # Closing twice is idempotent
    store.close()
    assert store.is_closed is True

    # Reopen file-backed DuckDB and confirm exact round-trip fidelity
    with DuckDBAuditStore(db_file) as reopened:
        assert reopened.count() == 2
        rows = reopened.get_trace("trace-file-1")
        assert rows == (rec1, rec2)
        assert all(row.created_at_utc.tzinfo == UTC for row in rows)


def test_operations_on_closed_store_raise_audit_store_error() -> None:
    store = DuckDBAuditStore(":memory:")
    store.close()
    assert store.is_closed is True

    rec = _make_record(trace_id="tr-closed", order_id="ORD-1", iteration=1)
    with pytest.raises(AuditStoreError):
        store.append(rec)
    with pytest.raises(AuditStoreError):
        store.get_trace("tr-closed")
    with pytest.raises(AuditStoreError):
        store.get_by_order("ORD-1")
    with pytest.raises(AuditStoreError):
        store.list_all()
    with pytest.raises(AuditStoreError):
        store.count()


def test_monotonic_iteration_enforcement_and_rollback() -> None:
    with DuckDBAuditStore(":memory:") as store:
        # Must start at iteration 1
        bad_start = _make_record(trace_id="tr-mono", order_id="ORD-1", iteration=2)
        with pytest.raises(AuditIntegrityError):
            store.append(bad_start)
        assert store.count() == 0

        r1 = _make_record(
            trace_id="tr-mono",
            order_id="ORD-1",
            iteration=1,
            verdict=VerificationVerdict.UNSAT,
            unsat_core=("RULE_A",),
            offset_seconds=1,
        )
        r2 = _make_record(
            trace_id="tr-mono",
            order_id="ORD-1",
            iteration=2,
            verdict=VerificationVerdict.SAT,
            offset_seconds=2,
        )
        store.append(r1)
        store.append(r2)

        # Duplicate iteration 2 rejected
        dup_r2 = _make_record(
            trace_id="tr-mono",
            order_id="ORD-1",
            iteration=2,
            verdict=VerificationVerdict.UNSAT,
            unsat_core=("RULE_B",),
            offset_seconds=3,
        )
        with pytest.raises(AuditIntegrityError):
            store.append(dup_r2)

        # Regressed iteration 1 rejected
        regressed = _make_record(
            trace_id="tr-mono",
            order_id="ORD-1",
            iteration=1,
            offset_seconds=4,
        )
        with pytest.raises(AuditIntegrityError):
            store.append(regressed)

        # Gapped iteration 4 (skipping 3) rejected
        gapped = _make_record(
            trace_id="tr-mono",
            order_id="ORD-1",
            iteration=4,
            offset_seconds=5,
        )
        with pytest.raises(AuditIntegrityError):
            store.append(gapped)

        # Prior rows remain untouched and append-only
        assert store.count() == 2
        assert store.get_trace("tr-mono") == (r1, r2)

        # Independent trace_id starts cleanly at iteration 1
        other = _make_record(
            trace_id="tr-other",
            order_id="ORD-1",
            iteration=1,
            offset_seconds=6,
        )
        store.append(other)
        assert store.count() == 3
        assert store.get_trace("tr-other") == (other,)


def test_query_filters_get_trace_get_by_order_and_list_all() -> None:
    with DuckDBAuditStore(":memory:") as store:
        assert store.get_trace("missing") == ()
        assert store.get_by_order("missing") == ()
        assert store.list_all() == ()
        assert store.count() == 0

        a1 = _make_record(
            trace_id="tr-b",
            order_id="ORD-A",
            iteration=1,
            node=PipelineNode.INBOUND_WAREHOUSE,
            offset_seconds=20,
        )
        a2 = _make_record(
            trace_id="tr-a",
            order_id="ORD-A",
            iteration=1,
            node=PipelineNode.CORE_FSM,
            offset_seconds=10,
        )
        a3 = _make_record(
            trace_id="tr-a",
            order_id="ORD-A",
            iteration=2,
            node=PipelineNode.CORE_FSM,
            offset_seconds=15,
        )
        b1 = _make_record(
            trace_id="tr-c",
            order_id="ORD-B",
            iteration=1,
            node=PipelineNode.ROUTING_PUDO,
            offset_seconds=12,
        )

        for rec in (a1, a2, b1, a3):
            store.append(rec)

        assert store.get_trace("tr-a") == (a2, a3)
        assert store.get_trace("tr-b") == (a1,)
        assert store.get_by_order("ORD-A") == (a2, a3, a1)
        assert store.get_by_order("ORD-B") == (b1,)
        assert store.list_all() == (a2, b1, a3, a1)
        assert store.count() == 4


async def test_async_wrappers_round_trip_and_concurrent_gather() -> None:
    store = DuckDBAuditStore(":memory:")
    try:
        r1 = _make_record(
            trace_id="tr-async-1",
            order_id="ORD-ASYNC",
            iteration=1,
            verdict=VerificationVerdict.UNSAT,
            unsat_core=("TEMP_ZONE_MISMATCH",),
            offset_seconds=1,
        )
        r2 = _make_record(
            trace_id="tr-async-1",
            order_id="ORD-ASYNC",
            iteration=2,
            verdict=VerificationVerdict.SAT,
            offset_seconds=2,
        )
        assert await store.append_async(r1) == r1
        assert await store.append_async(r2) == r2

        extra = [
            _make_record(
                trace_id=f"tr-gather-{idx}",
                order_id="ORD-GATHER",
                iteration=1,
                offset_seconds=10 + idx,
            )
            for idx in range(10)
        ]
        results = await asyncio.gather(*(store.append_async(rec) for rec in extra))
        assert len(results) == 10

        trace_rows = await store.get_trace_async("tr-async-1")
        assert trace_rows == (r1, r2)

        order_rows = await store.get_by_order_async("ORD-GATHER")
        assert len(order_rows) == 10

        all_rows = await store.list_all_async()
        assert len(all_rows) == 12
        assert await store.count_async() == 12
    finally:
        await store.close_async()
    assert store.is_closed is True


def test_twenty_worker_threadpool_concurrent_writes_zero_loss() -> None:
    num_workers = 20
    iters_per_worker = 10
    expected_total = num_workers * iters_per_worker
    barrier = threading.Barrier(num_workers)

    with DuckDBAuditStore(":memory:") as store:
        def worker(worker_id: int) -> list[AuditRecord]:
            trace_id = f"trace-w-{worker_id:02d}"
            order_id = f"ORD-GRP-{worker_id % 4}"
            written: list[AuditRecord] = []
            barrier.wait(timeout=10.0)
            for iteration in range(1, iters_per_worker + 1):
                rec = _make_record(
                    trace_id=trace_id,
                    order_id=order_id,
                    iteration=iteration,
                    verdict=(
                        VerificationVerdict.SAT
                        if iteration == iters_per_worker
                        else VerificationVerdict.UNSAT
                    ),
                    unsat_core=() if iteration == iters_per_worker else ("RETRY",),
                    offset_seconds=(worker_id * 100) + iteration,
                )
                store.append(rec)
                written.append(rec)
            return written

        with ThreadPoolExecutor(max_workers=num_workers) as pool:
            futures = [pool.submit(worker, wid) for wid in range(num_workers)]
            per_worker = [fut.result(timeout=30.0) for fut in futures]

        assert store.count() == expected_total
        assert len(store.list_all()) == expected_total

        for wid, expected_rows in enumerate(per_worker):
            trace_id = f"trace-w-{wid:02d}"
            actual = store.get_trace(trace_id)
            assert actual == tuple(expected_rows)
            assert [r.iteration for r in actual] == list(range(1, iters_per_worker + 1))

        for grp in range(4):
            grp_rows = store.get_by_order(f"ORD-GRP-{grp}")
            assert len(grp_rows) == (num_workers // 4) * iters_per_worker


def test_twenty_worker_same_key_race_allows_exactly_one_commit() -> None:
    num_workers = 20
    barrier = threading.Barrier(num_workers)

    with DuckDBAuditStore(":memory:") as store:
        def contender(worker_id: int) -> str:
            rec = _make_record(
                trace_id="trace-contended",
                order_id="ORD-RACE",
                iteration=1,
                offset_seconds=worker_id,
            )
            barrier.wait(timeout=10.0)
            try:
                store.append(rec)
            except AuditIntegrityError:
                return "rejected"
            return "committed"

        with ThreadPoolExecutor(max_workers=num_workers) as pool:
            outcomes = [
                fut.result(timeout=20.0)
                for fut in [pool.submit(contender, wid) for wid in range(num_workers)]
            ]

        assert outcomes.count("committed") == 1
        assert outcomes.count("rejected") == num_workers - 1
        assert store.count() == 1
        assert len(store.get_trace("trace-contended")) == 1
