"""Formal Z3 verifier (LOG-SCM-01..04) and DuckDB analytics for SCM."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import duckdb
import z3

from logistics_ops.core.models import DomainGateVerdict
from logistics_ops.core.solver import evaluate_tracked_constraints
from logistics_ops.domains.scm.models import ScmPlanInput
from logistics_ops.models import VerificationVerdict


def query_scm_duckdb_summary(plan: ScmPlanInput) -> dict[str, Any]:
    """Compute deterministic DuckDB multi-echelon stock and OTIF rollups."""
    con = duckdb.connect(":memory:")
    try:
        con.execute(
            "CREATE TABLE echelons ("
            "echelon_id VARCHAR, sku_id VARCHAR, on_hand INTEGER, "
            "in_transit INTEGER, safety_stock INTEGER, forecast INTEGER)"
        )
        con.executemany(
            "INSERT INTO echelons VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    e.echelon_id,
                    e.sku_id,
                    e.on_hand_units,
                    e.in_transit_units,
                    e.safety_stock_units,
                    e.forecast_demand_units,
                )
                for e in plan.echelons
            ],
        )
        con.execute(
            "CREATE TABLE suppliers ("
            "supplier_id VARCHAR, otif_bps INTEGER, lead_h INTEGER)"
        )
        con.executemany(
            "INSERT INTO suppliers VALUES (?, ?, ?)",
            [
                (s.supplier_id, s.otif_bps, s.lead_time_hours)
                for s in plan.suppliers
            ],
        )
        ec_row = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(on_hand + in_transit), 0), "
            "COALESCE(SUM(safety_stock), 0) FROM echelons"
        ).fetchone()
        sup_row = con.execute(
            "SELECT COUNT(*), COALESCE(ROUND(AVG(otif_bps), 1), 0.0) "
            "FROM suppliers"
        ).fetchone()
        assert ec_row is not None and sup_row is not None
        return {
            "plan_id": plan.plan_id,
            "echelon_sku_count": int(ec_row[0]),
            "total_pipeline_units": int(ec_row[1]),
            "total_safety_stock_units": int(ec_row[2]),
            "supplier_count": int(sup_row[0]),
            "avg_supplier_otif_bps": float(sup_row[1]),
            "order_count": len(plan.orders),
            "total_ordered_units": sum(o.order_qty_units for o in plan.orders),
        }
    finally:
        con.close()


def verify_scm_plan(plan: ScmPlanInput) -> DomainGateVerdict:
    """Verify SCM invariants LOG-SCM-01..04 via Z3 + DuckDB."""
    assertions: list[tuple[str, z3.BoolRef]] = []
    echelon_map = {(e.echelon_id, e.sku_id): e for e in plan.echelons}
    supplier_map = {s.supplier_id: s for s in plan.suppliers}

    ordered_by_pair: dict[tuple[str, str], int] = defaultdict(int)
    for order in plan.orders:
        key = (order.echelon_id, order.sku_id)
        if key not in echelon_map:
            assertions.append(
                (f"LOG-SCM-04:UNKNOWN_ECHELON:{order.order_id}", z3.BoolVal(False))
            )
            continue
        if order.supplier_id not in supplier_map:
            assertions.append(
                (f"LOG-SCM-03:UNKNOWN_SUPPLIER:{order.order_id}", z3.BoolVal(False))
            )
            continue
        ordered_by_pair[key] += order.order_qty_units

        ec = echelon_map[key]
        sup = supplier_map[order.supplier_id]
        assertions.append(
            (
                f"LOG-SCM-03:SUPPLIER_SLA:{order.order_id}",
                z3.And(
                    z3.IntVal(sup.otif_bps)
                    >= z3.IntVal(ec.min_supplier_otif_bps),
                    z3.IntVal(sup.lead_time_hours)
                    <= z3.IntVal(sup.max_sla_lead_time_hours),
                ),
            )
        )

    for ec in plan.echelons:
        key = (ec.echelon_id, ec.sku_id)
        new_order = ordered_by_pair[key]
        inv_pos = (
            ec.on_hand_units + ec.in_transit_units - ec.backorder_units
        )
        post_pos = inv_pos + new_order

        assertions.append(
            (
                f"LOG-SCM-01:SAFETY_STOCK:{ec.echelon_id}:{ec.sku_id}",
                z3.IntVal(post_pos) >= z3.IntVal(ec.safety_stock_units),
            )
        )

        max_order = (
            ec.forecast_demand_units + ec.bullwhip_damping_cap_units
        )
        assertions.append(
            (
                f"LOG-SCM-02:BULLWHIP_CAP:{ec.echelon_id}:{ec.sku_id}",
                z3.IntVal(new_order) <= z3.IntVal(max_order),
            )
        )

        if new_order > 0:
            assertions.append(
                (
                    f"LOG-SCM-04:ROP_AND_MAX:{ec.echelon_id}:{ec.sku_id}",
                    z3.And(
                        z3.IntVal(inv_pos)
                        <= z3.IntVal(ec.reorder_point_units),
                        z3.IntVal(post_pos)
                        <= z3.IntVal(ec.max_stock_units),
                    ),
                )
            )
        else:
            assertions.append(
                (
                    f"LOG-SCM-04:MAX_STOCK:{ec.echelon_id}:{ec.sku_id}",
                    z3.IntVal(post_pos) <= z3.IntVal(ec.max_stock_units),
                )
            )

    res = evaluate_tracked_constraints(assertions)
    summary = query_scm_duckdb_summary(plan)
    passed = res.verdict == VerificationVerdict.SAT
    return DomainGateVerdict(
        domain="scm",
        verdict=res.verdict,
        passed=passed,
        violated_invariants=res.unsat_core,
        unsat_core=res.unsat_core,
        diagnostics=res.diagnostics,
        duckdb_summary=summary,
    )
