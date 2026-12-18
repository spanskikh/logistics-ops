"""Red-phase tests for unified logistics_ops.reporting (CR-053 / AC-04)."""

from __future__ import annotations

import ast
import hashlib
import inspect
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pytest
from pydantic import ValidationError

from logistics_ops import reporting
from logistics_ops.reporting import (
    ClusterDomainReport,
    export_logistics_report,
)

_REF_DATE = date(2026, 12, 18)
_ROLLUP_REQUIRED_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "repo",
        "domain",
        "generated_at_utc",
        "status",
        "metrics",
        "alerts",
    }
)


def _sha256_file(path: Path) -> str:
    """Return hex SHA-256 digest of a file for read-only invariance checks.

    Args:
        path: Path to the file to hash.

    Returns:
        Lowercase 64-character SHA-256 hex digest.
    """
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _seed_logistics_duckdb(
    db_path: Path,
    *,
    warehouse_rows: list[tuple[Any, ...]] | None = None,
    expedition_rows: list[tuple[Any, ...]] | None = None,
) -> None:
    """Create a unified logistics DuckDB with warehouse and expedition tables.

    Args:
        db_path: Destination path for the temporary DuckDB database.
        warehouse_rows: Optional rows for warehouse_sku_ledger.
        expedition_rows: Optional rows for expedition_parcel_ledger.
    """
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "CREATE TABLE warehouse_sku_ledger ("
            "barcode VARCHAR, sku VARCHAR, status VARCHAR, "
            "category_id VARCHAR, supplier_id VARCHAR, shift_id VARCHAR, "
            "driver_id VARCHAR, quantity INTEGER, mhd_expiry_date DATE)"
        )
        con.execute(
            "CREATE TABLE expedition_parcel_ledger ("
            "parcel_barcode VARCHAR, order_id VARCHAR, status VARCHAR, "
            "carrier_substate VARCHAR, priority VARCHAR, pvz_id VARCHAR, "
            "shelf_location VARCHAR, cod_amount_cents INTEGER, "
            "cod_collected_cents INTEGER, sla_deadline_hours INTEGER, "
            "elapsed_hours INTEGER, clerk_id VARCHAR)"
        )
        if warehouse_rows:
            con.executemany(
                "INSERT INTO warehouse_sku_ledger VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                warehouse_rows,
            )
        if expedition_rows:
            con.executemany(
                "INSERT INTO expedition_parcel_ledger VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                expedition_rows,
            )
    finally:
        con.close()


@pytest.mark.ac("AC-04")
def test_cluster_domain_report_v1_strict_forbid_and_frozen() -> None:
    """Verify ClusterDomainReport v1.0.0 enforces extra=forbid and frozen."""
    report = ClusterDomainReport(
        repo="logistics-ops",
        domain="logistics_warehouse_expedition",
        generated_at_utc="2026-12-18T09:00:00Z",
        status="OK",
        metrics={"warehouse": {}, "expedition_pvz": {}},
        alerts=[],
    )
    assert report.schema_version == "1.0.0"
    assert report.repo == "logistics-ops"
    assert report.domain == "logistics_warehouse_expedition"

    # INVARIANT: serialized keys must match executive_rollup.py v1.0.0 schema.
    dumped = report.model_dump(mode="json")
    assert set(dumped.keys()) == _ROLLUP_REQUIRED_KEYS

    # INVARIANT: frozen=True forbids post-construction mutation.
    with pytest.raises(ValidationError):
        report.status = "ERROR"  # type: ignore[misc]

    # INVARIANT: extra="forbid" rejects unknown payload fields.
    with pytest.raises(ValidationError):
        ClusterDomainReport.model_validate(
            {
                "schema_version": "1.0.0",
                "repo": "logistics-ops",
                "domain": "logistics_warehouse_expedition",
                "generated_at_utc": "2026-12-18T09:00:00Z",
                "status": "OK",
                "metrics": {"warehouse": {}, "expedition_pvz": {}},
                "alerts": [],
                "rogue_key": "forbidden",
            }
        )


@pytest.mark.ac("AC-04")
def test_export_logistics_report_missing_and_empty_db_warn(
    tmp_path: Path,
) -> None:
    """Verify missing or empty DB returns WARN with zero file creation."""
    missing_db = tmp_path / "missing_logistics.duckdb"
    missing_rep = export_logistics_report(
        missing_db, reference_date=_REF_DATE
    )
    assert isinstance(missing_rep, ClusterDomainReport)
    assert missing_rep.schema_version == "1.0.0"
    assert missing_rep.repo == "logistics-ops"
    assert missing_rep.domain == "logistics_warehouse_expedition"
    assert missing_rep.status == "WARN"
    assert isinstance(missing_rep.metrics["warehouse"], dict)
    assert isinstance(missing_rep.metrics["expedition_pvz"], dict)
    assert len(missing_rep.alerts) >= 1
    # INVARIANT: missing DB read must never create a DuckDB file on disk.
    assert not missing_db.exists()

    empty_db = tmp_path / "empty_logistics.duckdb"
    _seed_logistics_duckdb(empty_db, warehouse_rows=[], expedition_rows=[])
    sha_before = _sha256_file(empty_db)
    empty_rep = export_logistics_report(empty_db, reference_date=_REF_DATE)
    assert _sha256_file(empty_db) == sha_before
    assert empty_rep.status == "WARN"
    assert isinstance(empty_rep.metrics["warehouse"], dict)
    assert isinstance(empty_rep.metrics["expedition_pvz"], dict)
    assert len(empty_rep.alerts) >= 1


@pytest.mark.ac("AC-04")
def test_export_logistics_report_healthy_nested_metrics_read_only(
    tmp_path: Path,
) -> None:
    """Verify healthy DB exports OK with nested metrics and SHA-256 parity."""
    db_path = tmp_path / "logistics_ok.duckdb"
    _seed_logistics_duckdb(
        db_path,
        warehouse_rows=[
            (
                "PLT-0001",
                "SKU-DAIRY-01",
                "inbound_store",
                "cat_dairy_milk",
                "SUP-ALPHA",
                "SHIFT-A",
                "DRV-01",
                40,
                date(2027, 3, 1),
            ),
            (
                "BIN-0002",
                "SKU-DRY-02",
                "autostore",
                "cat_dry_pasta",
                "SUP-BETA",
                "SHIFT-B",
                "DRV-02",
                60,
                date(2027, 6, 1),
            ),
        ],
        expedition_rows=[
            (
                "PCL-1001",
                "ORD-9001",
                "delivered",
                "out_for_pvz",
                "express",
                "PVZ-BER-01",
                "SHELF-A1",
                4500,
                4500,
                24,
                16,
                "CLK-07",
            ),
            (
                "PCL-1002",
                "ORD-9002",
                "in_parcelshop",
                "out_for_pvz",
                "standard",
                "PVZ-MUC-02",
                "SHELF-B1",
                2500,
                0,
                48,
                20,
                "CLK-11",
            ),
        ],
    )

    sha_before = _sha256_file(db_path)
    report = export_logistics_report(db_path, reference_date=_REF_DATE)
    sha_after = _sha256_file(db_path)

    # INVARIANT: read_only=True DuckDB connection must preserve file SHA-256.
    assert sha_before == sha_after
    assert report.schema_version == "1.0.0"
    assert report.repo == "logistics-ops"
    assert report.domain == "logistics_warehouse_expedition"
    assert report.status == "OK"
    assert report.alerts == []

    wh = report.metrics["warehouse"]
    exp = report.metrics["expedition_pvz"]
    assert isinstance(wh, dict)
    assert isinstance(exp, dict)
    assert wh["total_skus"] == 2
    assert wh["total_quantity"] == 100
    assert wh["mhd_expired_count"] == 0
    assert exp["total_parcels"] == 2
    assert exp["sla_breach_count"] == 0
    assert exp["cod_variance_cents"] == 0


@pytest.mark.ac("AC-04")
def test_export_logistics_report_sla_and_cod_breach_escalation(
    tmp_path: Path,
) -> None:
    """Verify SLA and COD breaches escalate status to WARN/ERROR with alerts."""
    db_sla = tmp_path / "logistics_sla_breach.duckdb"
    _seed_logistics_duckdb(
        db_sla,
        warehouse_rows=[
            (
                "PLT-0010",
                "SKU-DRY-10",
                "inbound_store",
                "cat_dry_pasta",
                "SUP-ALPHA",
                "SHIFT-A",
                "DRV-01",
                20,
                date(2027, 5, 1),
            ),
        ],
        expedition_rows=[
            (
                "PCL-2001",
                "ORD-9201",
                "in_parcelshop",
                "out_for_pvz",
                "express",
                "PVZ-BER-01",
                "SHELF-C2",
                3000,
                0,
                24,
                36,
                "CLK-02",
            ),
        ],
    )
    sha_sla_before = _sha256_file(db_sla)
    sla_rep = export_logistics_report(db_sla, reference_date=_REF_DATE)
    assert _sha256_file(db_sla) == sha_sla_before
    assert sla_rep.status in {"WARN", "ERROR"}
    assert sla_rep.metrics["expedition_pvz"]["sla_breach_count"] == 1
    assert any("SLA" in alert.upper() for alert in sla_rep.alerts)

    # Delivered parcel with COD shortfall + SLA breach escalates to ERROR.
    db_cod = tmp_path / "logistics_cod_breach.duckdb"
    _seed_logistics_duckdb(
        db_cod,
        warehouse_rows=[
            (
                "PLT-0011",
                "SKU-DRY-11",
                "inbound_store",
                "cat_dry_pasta",
                "SUP-ALPHA",
                "SHIFT-A",
                "DRV-01",
                10,
                date(2027, 5, 1),
            ),
        ],
        expedition_rows=[
            (
                "PCL-2002",
                "ORD-9202",
                "delivered",
                "out_for_pvz",
                "same_day",
                "PVZ-BER-01",
                "SHELF-C3",
                5000,
                4200,
                12,
                18,
                "CLK-02",
            ),
        ],
    )
    sha_cod_before = _sha256_file(db_cod)
    cod_rep = export_logistics_report(db_cod, reference_date=_REF_DATE)
    assert _sha256_file(db_cod) == sha_cod_before
    assert cod_rep.status == "ERROR"
    assert cod_rep.metrics["expedition_pvz"]["cod_variance_cents"] == 800
    assert cod_rep.metrics["expedition_pvz"]["sla_breach_count"] == 1
    assert any("COD" in alert.upper() for alert in cod_rep.alerts)
    assert any("SLA" in alert.upper() for alert in cod_rep.alerts)


@pytest.mark.ac("AC-04")
def test_export_logistics_report_accepts_in_memory_snapshots() -> None:
    """Verify snapshot mode combines warehouse and expedition dicts cleanly."""
    report = export_logistics_report(
        warehouse_snapshot={
            "total_skus": 4,
            "total_quantity": 120,
            "mhd_expired_count": 0,
        },
        expedition_snapshot={
            "total_parcels": 3,
            "sla_breach_count": 0,
            "cod_expected_cents": 6000,
            "cod_collected_cents": 6000,
            "cod_variance_cents": 0,
        },
    )
    assert report.schema_version == "1.0.0"
    assert report.repo == "logistics-ops"
    assert report.domain == "logistics_warehouse_expedition"
    assert report.status == "OK"
    assert report.metrics["warehouse"]["total_skus"] == 4
    assert report.metrics["expedition_pvz"]["total_parcels"] == 3


@pytest.mark.ac("AC-04")
def test_reporting_module_has_zero_sandbox_init_imports() -> None:
    """Verify AST of logistics_ops.reporting contains zero sandbox_init."""
    source = Path(inspect.getsourcefile(reporting) or "").read_text("utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("sandbox_init")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("sandbox_init")
