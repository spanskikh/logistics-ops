"""Formal Z3 verifier (LOG-WH-01..04) and DuckDB analytics for Warehouse."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import duckdb
import z3

from logistics_ops.core.models import DomainGateVerdict
from logistics_ops.core.solver import evaluate_tracked_constraints
from logistics_ops.domains.warehouse.models import WarehouseFlowInput
from logistics_ops.models import VerificationVerdict


def query_warehouse_duckdb_summary(flow: WarehouseFlowInput) -> dict[str, Any]:
    """Compute deterministic DuckDB bin utilization and expiry risk rollups."""
    con = duckdb.connect(":memory:")
    try:
        con.execute(
            "CREATE TABLE bins ("
            "bin_id VARCHAR, cap_mass BIGINT, occ_mass BIGINT, "
            "cap_vol BIGINT, occ_vol BIGINT, temp_mc INTEGER)"
        )
        con.executemany(
            "INSERT INTO bins VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    b.bin_id,
                    b.bounds.max_mass_mg,
                    b.occupied_mass_mg,
                    b.bounds.max_vol_ml,
                    b.occupied_vol_ml,
                    b.zone_temp_mc,
                )
                for b in flow.bins
            ],
        )
        con.execute(
            "CREATE TABLE lots ("
            "lot_id VARCHAR, sku_id VARCHAR, bin_id VARCHAR, "
            "qty INTEGER, expiry_ts BIGINT, dwell_sec INTEGER)"
        )
        con.executemany(
            "INSERT INTO lots VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    lot.lot_id,
                    lot.sku_id,
                    lot.bin_id,
                    lot.available_qty,
                    lot.expiry_ts,
                    lot.dwell_sec,
                )
                for lot in flow.lots
            ],
        )
        row = con.execute(
            "SELECT COUNT(*), "
            "COALESCE(ROUND(AVG(occ_mass * 100.0 / cap_mass), 2), 0.0), "
            "COALESCE(ROUND(AVG(occ_vol * 100.0 / cap_vol), 2), 0.0) "
            "FROM bins"
        ).fetchone()
        lot_row = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(qty), 0), COALESCE(MAX(dwell_sec), 0) "
            "FROM lots"
        ).fetchone()
        assert row is not None and lot_row is not None
        return {
            "facility_id": flow.facility_id,
            "bin_count": int(row[0]),
            "avg_mass_util_pct": float(row[1]),
            "avg_vol_util_pct": float(row[2]),
            "lot_count": int(lot_row[0]),
            "total_available_units": int(lot_row[1]),
            "max_dwell_sec": int(lot_row[2]),
            "pick_count": len(flow.picks),
            "tote_count": len(flow.totes),
        }
    finally:
        con.close()


def verify_warehouse_flow(flow: WarehouseFlowInput) -> DomainGateVerdict:
    """Verify Warehouse invariants LOG-WH-01..04 via Z3 + DuckDB."""
    assertions: list[tuple[str, z3.BoolRef]] = []
    bin_by_id = {b.bin_id: b for b in flow.bins}
    lot_by_id = {lot.lot_id: lot for lot in flow.lots}

    lot_mass_by_bin: dict[str, int] = defaultdict(int)
    lot_vol_by_bin: dict[str, int] = defaultdict(int)
    for lot in flow.lots:
        if lot.bin_id not in bin_by_id:
            assertions.append(
                (f"LOG-WH-01:MISSING_BIN:{lot.lot_id}", z3.BoolVal(False))
            )
            continue
        lot_mass_by_bin[lot.bin_id] += lot.available_qty * lot.unit_mass_mg
        lot_vol_by_bin[lot.bin_id] += lot.available_qty * lot.unit_vol_ml

    for b in flow.bins:
        occ_m = z3.IntVal(b.occupied_mass_mg)
        lot_m = z3.IntVal(lot_mass_by_bin[b.bin_id])
        cap_m = z3.IntVal(b.bounds.max_mass_mg)
        occ_v = z3.IntVal(b.occupied_vol_ml)
        lot_v = z3.IntVal(lot_vol_by_bin[b.bin_id])
        cap_v = z3.IntVal(b.bounds.max_vol_ml)
        assertions.append(
            (
                f"LOG-WH-01:BIN_CAPACITY:{b.bin_id}",
                z3.And(
                    occ_m <= cap_m,
                    lot_m <= cap_m,
                    occ_v <= cap_v,
                    lot_v <= cap_v,
                ),
            )
        )

    picked_qty_by_lot: dict[str, int] = defaultdict(int)
    for pick in flow.picks:
        if pick.lot_id not in lot_by_id:
            assertions.append(
                (f"LOG-WH-02:UNKNOWN_LOT:{pick.pick_id}", z3.BoolVal(False))
            )
            continue
        lot = lot_by_id[pick.lot_id]
        picked_qty_by_lot[lot.lot_id] += pick.pick_qty
        assertions.append(
            (
                f"LOG-WH-02:SKU_MATCH:{pick.pick_id}",
                z3.BoolVal(pick.sku_id == lot.sku_id and lot.pickable),
            )
        )

    for lot_id, req_qty in sorted(picked_qty_by_lot.items()):
        lot = lot_by_id[lot_id]
        assertions.append(
            (
                f"LOG-WH-02:STOCK_AVAILABLE:{lot_id}",
                z3.IntVal(req_qty) <= z3.IntVal(lot.available_qty),
            )
        )

    lots_by_sku: dict[str, list[str]] = defaultdict(list)
    for lot in flow.lots:
        lots_by_sku[lot.sku_id].append(lot.lot_id)

    for sku_id, sku_lot_ids in sorted(lots_by_sku.items()):
        for p_id in sku_lot_ids:
            if picked_qty_by_lot[p_id] == 0:
                continue
            p_lot = lot_by_id[p_id]
            for u_id in sku_lot_ids:
                if u_id == p_id:
                    continue
                u_lot = lot_by_id[u_id]
                rem_u = u_lot.available_qty - picked_qty_by_lot[u_id]
                if u_lot.pickable and rem_u > 0:
                    assertions.append(
                        (
                            f"LOG-WH-02:FEFO_ORDER:{sku_id}:{p_id}:{u_id}",
                            z3.IntVal(p_lot.expiry_ts)
                            <= z3.IntVal(u_lot.expiry_ts),
                        )
                    )

    for lot in flow.lots:
        if lot.bin_id not in bin_by_id:
            continue
        b = bin_by_id[lot.bin_id]
        t_bin = z3.IntVal(b.zone_temp_mc)
        t_min = z3.IntVal(lot.cold_band.min_temp_mc)
        t_max = z3.IntVal(lot.cold_band.max_temp_mc)
        dwell = z3.IntVal(lot.dwell_sec)
        max_dwell = z3.IntVal(lot.cold_band.max_dwell_sec)
        assertions.append(
            (
                f"LOG-WH-03:COLD_DWELL:{lot.lot_id}",
                z3.And(t_bin >= t_min, t_bin <= t_max, dwell <= max_dwell),
            )
        )

    for tote in flow.totes:
        low_m = z3.IntVal(tote.lower_layer_mass_mg)
        up_m = z3.IntVal(tote.upper_layer_mass_mg)
        tot_cap = z3.IntVal(tote.max_total_mass_mg)
        assertions.append(
            (
                f"LOG-WH-04:TOTE_BALANCE:{tote.tote_id}",
                z3.And(low_m + up_m <= tot_cap, up_m <= low_m),
            )
        )

    res = evaluate_tracked_constraints(assertions)
    summary = query_warehouse_duckdb_summary(flow)
    passed = res.verdict == VerificationVerdict.SAT
    return DomainGateVerdict(
        domain="warehouse",
        verdict=res.verdict,
        passed=passed,
        violated_invariants=res.unsat_core,
        unsat_core=res.unsat_core,
        diagnostics=res.diagnostics,
        duckdb_summary=summary,
    )
