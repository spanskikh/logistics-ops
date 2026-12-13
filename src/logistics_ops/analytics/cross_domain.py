"""Unified in-memory DuckDB analytical rollup across all three domains."""

from __future__ import annotations

from typing import Any

import duckdb

from logistics_ops.core.models import DomainGateVerdict


def build_cross_domain_rollup(
    verdicts: tuple[DomainGateVerdict, ...],
) -> dict[str, Any]:
    """Aggregate Warehouse, Expedition, and SCM verdicts via DuckDB."""
    con = duckdb.connect(":memory:")
    try:
        con.execute(
            "CREATE TABLE domain_gates ("
            "domain VARCHAR, passed BOOLEAN, violation_count INTEGER)"
        )
        con.executemany(
            "INSERT INTO domain_gates VALUES (?, ?, ?)",
            [
                (v.domain, v.passed, len(v.unsat_core))
                for v in verdicts
            ],
        )
        row = con.execute(
            "SELECT COUNT(*), "
            "COALESCE(SUM(CASE WHEN passed THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(violation_count), 0) "
            "FROM domain_gates"
        ).fetchone()
        assert row is not None
        total = int(row[0])
        passed_cnt = int(row[1])
        return {
            "domains_evaluated": total,
            "domains_passed": passed_cnt,
            "all_passed": total > 0 and total == passed_cnt,
            "total_violated_invariants": int(row[2]),
            "per_domain": {v.domain: v.passed for v in verdicts},
        }
    finally:
        con.close()
