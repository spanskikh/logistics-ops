"""Unified read-only ClusterDomainReport exporter for logistics-ops."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import duckdb
from pydantic import BaseModel, ConfigDict, Field

from logistics_ops.warehouse_workflow import classify_mhd_risk_band

ReportStatus = Literal["OK", "WARN", "ERROR"]

_RETURN_STATUSES: frozenset[str] = frozenset(
    {"customer_return", "carrier_pickup", "returned"}
)


class ClusterDomainReport(BaseModel):
    """Repo-local v1.0.0 ClusterDomainReport schema (extra=forbid, frozen)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0.0"] = "1.0.0"
    repo: str = "logistics-ops"
    domain: str = "logistics_warehouse_expedition"
    generated_at_utc: str = Field(min_length=1)
    status: ReportStatus
    metrics: dict[str, Any]
    alerts: list[str] = Field(default_factory=list)


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _empty_warehouse_metrics(ref_date: date) -> dict[str, Any]:
    """Return zero-initialized warehouse metrics dictionary."""
    return {
        "reference_date": ref_date.isoformat(),
        "total_skus": 0,
        "total_quantity": 0,
        "mhd_expired_count": 0,
        "mhd_risk_counts": {
            "OK": 0,
            "WARNING": 0,
            "CRITICAL": 0,
            "EXPIRED": 0,
        },
        "by_status": {},
        "by_category": {},
        "by_supplier": {},
        "by_shift": {},
        "by_driver": {},
    }


def _empty_expedition_metrics() -> dict[str, Any]:
    """Return zero-initialized expedition and PVZ metrics dictionary."""
    return {
        "total_parcels": 0,
        "by_status": {},
        "by_priority": {},
        "by_pvz": {},
        "sla_breach_count": 0,
        "cod_expected_cents": 0,
        "cod_collected_cents": 0,
        "cod_variance_cents": 0,
        "return_rate_pct": 0.0,
    }


def _read_warehouse_metrics(
    con: duckdb.DuckDBPyConnection,
    ref_date: date,
) -> dict[str, Any]:
    """Aggregate warehouse_sku_ledger metrics over a read-only connection."""
    cursor = con.execute(
        "SELECT barcode, sku, status, category_id, supplier_id, "
        "shift_id, driver_id, quantity, mhd_expiry_date "
        "FROM warehouse_sku_ledger"
    )
    rows = cursor.fetchall()
    by_status: dict[str, int] = defaultdict(int)
    by_category: dict[str, int] = defaultdict(int)
    by_supplier: dict[str, int] = defaultdict(int)
    by_shift: dict[str, int] = defaultdict(int)
    by_driver: dict[str, int] = defaultdict(int)
    mhd_risk_counts: dict[str, int] = {
        "OK": 0,
        "WARNING": 0,
        "CRITICAL": 0,
        "EXPIRED": 0,
    }
    total_quantity = 0

    for row in rows:
        qty = int(row[7])
        total_quantity += qty
        by_status[str(row[2])] += qty
        by_category[str(row[3])] += qty
        by_supplier[str(row[4])] += qty
        by_shift[str(row[5])] += qty
        by_driver[str(row[6])] += qty
        raw_expiry = row[8]
        exp_date = (
            date.fromisoformat(raw_expiry)
            if isinstance(raw_expiry, str)
            else raw_expiry
        )
        band = classify_mhd_risk_band((exp_date - ref_date).days)
        mhd_risk_counts[band] += 1

    return {
        "reference_date": ref_date.isoformat(),
        "total_skus": len(rows),
        "total_quantity": total_quantity,
        "mhd_expired_count": mhd_risk_counts["EXPIRED"],
        "mhd_risk_counts": mhd_risk_counts,
        "by_status": dict(by_status),
        "by_category": dict(by_category),
        "by_supplier": dict(by_supplier),
        "by_shift": dict(by_shift),
        "by_driver": dict(by_driver),
    }


def _read_expedition_metrics(
    con: duckdb.DuckDBPyConnection,
) -> dict[str, Any]:
    """Aggregate expedition_parcel_ledger over a read-only connection."""
    cursor = con.execute(
        "SELECT parcel_barcode, order_id, status, carrier_substate, "
        "priority, pvz_id, shelf_location, cod_amount_cents, "
        "cod_collected_cents, sla_deadline_hours, elapsed_hours, "
        "clerk_id FROM expedition_parcel_ledger"
    )
    rows = cursor.fetchall()
    by_status: dict[str, int] = defaultdict(int)
    by_priority: dict[str, int] = defaultdict(int)
    by_pvz: dict[str, int] = defaultdict(int)
    sla_breach_count = 0
    cod_expected_cents = 0
    cod_collected_cents = 0
    cod_variance_cents = 0
    returned_count = 0

    for row in rows:
        status = str(row[2])
        by_status[status] += 1
        by_priority[str(row[4])] += 1
        by_pvz[str(row[5])] += 1
        if int(row[10]) > int(row[9]):
            sla_breach_count += 1
        if status == "delivered":
            exp_cod = int(row[7])
            col_cod = int(row[8])
            cod_expected_cents += exp_cod
            cod_collected_cents += col_cod
            cod_variance_cents += abs(exp_cod - col_cod)
        if status in _RETURN_STATUSES:
            returned_count += 1

    total_parcels = len(rows)
    return_rate_pct = (
        round(100.0 * returned_count / total_parcels, 2)
        if total_parcels > 0
        else 0.0
    )

    return {
        "total_parcels": total_parcels,
        "by_status": dict(by_status),
        "by_priority": dict(by_priority),
        "by_pvz": dict(by_pvz),
        "sla_breach_count": sla_breach_count,
        "cod_expected_cents": cod_expected_cents,
        "cod_collected_cents": cod_collected_cents,
        "cod_variance_cents": cod_variance_cents,
        "return_rate_pct": return_rate_pct,
    }


def _evaluate_alerts(
    wh_metrics: dict[str, Any],
    exp_metrics: dict[str, Any],
) -> tuple[ReportStatus, list[str]]:
    """Evaluate operational breaches and return escalated status and alerts."""
    alerts: list[str] = []
    status: ReportStatus = "OK"

    mhd_expired = int(wh_metrics.get("mhd_expired_count", 0))
    if mhd_expired > 0:
        alerts.append(
            f"MHD_EXPIRED: {mhd_expired} warehouse SKU(s) expired"
        )
        status = "ERROR"

    cod_variance = int(exp_metrics.get("cod_variance_cents", 0))
    if cod_variance != 0:
        alerts.append(
            f"COD_VARIANCE: {cod_variance} cents unsettled on delivered"
        )
        status = "ERROR"

    sla_breaches = int(exp_metrics.get("sla_breach_count", 0))
    if sla_breaches > 0:
        alerts.append(
            f"SLA_BREACH: {sla_breaches} parcel(s) exceeded SLA deadline"
        )
        if status == "OK":
            status = "WARN"

    return status, alerts


def export_logistics_report(
    db_path: Path | str | None = None,
    *,
    reference_date: date | None = None,
    warehouse_snapshot: dict[str, Any] | None = None,
    expedition_snapshot: dict[str, Any] | None = None,
) -> ClusterDomainReport:
    """Export unified warehouse + expedition ClusterDomainReport v1.0.0."""
    ref_date = reference_date if reference_date is not None else date.today()
    generated_at = _utc_now_iso()

    if warehouse_snapshot is not None or expedition_snapshot is not None:
        wh_metrics = (
            dict(warehouse_snapshot)
            if warehouse_snapshot is not None
            else _empty_warehouse_metrics(ref_date)
        )
        exp_metrics = (
            dict(expedition_snapshot)
            if expedition_snapshot is not None
            else _empty_expedition_metrics()
        )
        status, alerts = _evaluate_alerts(wh_metrics, exp_metrics)
        return ClusterDomainReport(
            repo="logistics-ops",
            domain="logistics_warehouse_expedition",
            generated_at_utc=generated_at,
            status=status,
            metrics={
                "warehouse": wh_metrics,
                "expedition_pvz": exp_metrics,
            },
            alerts=alerts,
        )

    resolved_path = Path(db_path) if db_path is not None else None
    if resolved_path is None or not resolved_path.is_file():
        return ClusterDomainReport(
            repo="logistics-ops",
            domain="logistics_warehouse_expedition",
            generated_at_utc=generated_at,
            status="WARN",
            metrics={
                "warehouse": _empty_warehouse_metrics(ref_date),
                "expedition_pvz": _empty_expedition_metrics(),
            },
            alerts=[
                "DB_MISSING: logistics DuckDB file not found; zero rows read"
            ],
        )

    con = duckdb.connect(str(resolved_path), read_only=True)
    try:
        tables = {
            str(row[0])
            for row in con.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'main'"
            ).fetchall()
        }
        wh_metrics = (
            _read_warehouse_metrics(con, ref_date)
            if "warehouse_sku_ledger" in tables
            else _empty_warehouse_metrics(ref_date)
        )
        exp_metrics = (
            _read_expedition_metrics(con)
            if "expedition_parcel_ledger" in tables
            else _empty_expedition_metrics()
        )
    finally:
        con.close()

    total_skus = int(wh_metrics.get("total_skus", 0))
    total_parcels = int(exp_metrics.get("total_parcels", 0))
    if total_skus == 0 and total_parcels == 0:
        return ClusterDomainReport(
            repo="logistics-ops",
            domain="logistics_warehouse_expedition",
            generated_at_utc=generated_at,
            status="WARN",
            metrics={
                "warehouse": wh_metrics,
                "expedition_pvz": exp_metrics,
            },
            alerts=[
                "DB_EMPTY: warehouse and expedition ledgers have zero rows"
            ],
        )

    status, alerts = _evaluate_alerts(wh_metrics, exp_metrics)
    return ClusterDomainReport(
        repo="logistics-ops",
        domain="logistics_warehouse_expedition",
        generated_at_utc=generated_at,
        status=status,
        metrics={
            "warehouse": wh_metrics,
            "expedition_pvz": exp_metrics,
        },
        alerts=alerts,
    )


__all__ = [
    "ClusterDomainReport",
    "ReportStatus",
    "export_logistics_report",
]
