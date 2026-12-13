"""Formal Z3 verifier (LOG-EXP-01..04) and DuckDB analytics for Expedition."""

from __future__ import annotations

from typing import Any

import duckdb
import z3

from logistics_ops.core.models import DomainGateVerdict
from logistics_ops.core.solver import evaluate_tracked_constraints
from logistics_ops.domains.expedition.models import (
    AdrHazardClass,
    ExpeditionManifestInput,
    ShipmentSsccUnit,
)
from logistics_ops.models import VerificationVerdict


def _units_compatible(a: ShipmentSsccUnit, b: ShipmentSsccUnit) -> bool:
    """Return True if two units can share an unpartitioned compartment."""
    if a.temp_zone != b.temp_zone:
        return False
    has_hazmat = (
        a.adr_class != AdrHazardClass.NONE
        or b.adr_class != AdrHazardClass.NONE
    )
    has_food = a.is_food_grade or b.is_food_grade
    if has_hazmat and has_food:
        return False
    if (
        a.adr_class != AdrHazardClass.NONE
        and b.adr_class != AdrHazardClass.NONE
        and a.adr_class != b.adr_class
    ):
        return False
    return True


def query_expedition_duckdb_summary(
    manifest: ExpeditionManifestInput,
) -> dict[str, Any]:
    """Compute deterministic DuckDB payload and stop rollups for Expedition."""
    con = duckdb.connect(":memory:")
    try:
        con.execute(
            "CREATE TABLE units ("
            "sscc VARCHAR, comp INTEGER, axle VARCHAR, "
            "mass_mg BIGINT, temp_zone VARCHAR, adr VARCHAR)"
        )
        con.executemany(
            "INSERT INTO units VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    u.sscc,
                    u.compartment_index,
                    u.axle_position,
                    u.gross_mass_mg,
                    u.temp_zone.value,
                    u.adr_class.value,
                )
                for u in manifest.units
            ],
        )
        row = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(mass_mg), 0), "
            "COALESCE(SUM(CASE WHEN axle = 'front' THEN mass_mg ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN axle = 'rear' THEN mass_mg ELSE 0 END), 0) "
            "FROM units"
        ).fetchone()
        assert row is not None
        total_mass = int(row[1])
        util_pct = round(
            (total_mass * 100.0) / manifest.vehicle.max_payload_mg, 2
        )
        return {
            "route_id": manifest.route_id,
            "vehicle_id": manifest.vehicle.vehicle_id,
            "loaded_unit_count": int(row[0]),
            "total_payload_mg": total_mass,
            "front_axle_mg": int(row[2]),
            "rear_axle_mg": int(row[3]),
            "payload_util_pct": util_pct,
            "stop_count": len(manifest.stops),
            "cutoff_slack_sec": manifest.cutoff_ts - manifest.depart_ts,
        }
    finally:
        con.close()


def verify_expedition_manifest(
    manifest: ExpeditionManifestInput,
) -> DomainGateVerdict:
    """Verify Expedition invariants LOG-EXP-01..04 via Z3 + DuckDB."""
    assertions: list[tuple[str, z3.BoolRef]] = []

    assertions.append(
        (
            "LOG-EXP-01:ROUTE_CUTOFF",
            z3.IntVal(manifest.depart_ts) <= z3.IntVal(manifest.cutoff_ts),
        )
    )
    for stop in manifest.stops:
        eta = z3.IntVal(stop.eta_ts)
        w_start = z3.IntVal(stop.window_start_ts)
        w_end = z3.IntVal(stop.window_end_ts)
        assertions.append(
            (
                f"LOG-EXP-01:STOP_WINDOW:{stop.stop_id}",
                z3.And(eta >= w_start, eta <= w_end),
            )
        )

    total_mass = sum(u.gross_mass_mg for u in manifest.units)
    front_mass = sum(
        u.gross_mass_mg for u in manifest.units if u.axle_position == "front"
    )
    rear_mass = sum(
        u.gross_mass_mg for u in manifest.units if u.axle_position == "rear"
    )
    assertions.append(
        (
            "LOG-EXP-02:AXLE_AND_PAYLOAD",
            z3.And(
                z3.IntVal(total_mass)
                <= z3.IntVal(manifest.vehicle.max_payload_mg),
                z3.IntVal(front_mass)
                <= z3.IntVal(manifest.vehicle.max_front_axle_mg),
                z3.IntVal(rear_mass)
                <= z3.IntVal(manifest.vehicle.max_rear_axle_mg),
            ),
        )
    )

    for u in manifest.units:
        assertions.append(
            (
                f"LOG-EXP-03:COMPARTMENT_INDEX:{u.sscc}",
                z3.IntVal(u.compartment_index)
                < z3.IntVal(manifest.vehicle.compartment_count),
            )
        )

    units = manifest.units
    for i in range(len(units)):
        for j in range(i + 1, len(units)):
            if units[i].compartment_index == units[j].compartment_index:
                compat = _units_compatible(units[i], units[j])
                assertions.append(
                    (
                        f"LOG-EXP-03:SEGREGATION:{units[i].sscc}:{units[j].sscc}",
                        z3.BoolVal(compat),
                    )
                )

    distinct_sscc = len({u.sscc for u in units})
    assertions.append(
        (
            "LOG-EXP-04:UNIQUE_SSCC",
            z3.IntVal(distinct_sscc) == z3.IntVal(len(units)),
        )
    )
    running = z3.IntVal(len(units))
    for idx, stop in enumerate(
        sorted(manifest.stops, key=lambda s: s.sequence)
    ):
        running = (
            running
            - z3.IntVal(stop.delivered_units)
            + z3.IntVal(stop.pickup_units)
        )
        assertions.append(
            (
                f"LOG-EXP-04:NON_NEGATIVE_LOAD:{stop.stop_id}:{idx}",
                running >= z3.IntVal(0),
            )
        )
    assertions.append(
        (
            "LOG-EXP-04:TERMINAL_CONSERVATION",
            running == z3.IntVal(manifest.terminal_units),
        )
    )

    res = evaluate_tracked_constraints(assertions)
    summary = query_expedition_duckdb_summary(manifest)
    passed = res.verdict == VerificationVerdict.SAT
    return DomainGateVerdict(
        domain="expedition",
        verdict=res.verdict,
        passed=passed,
        violated_invariants=res.unsat_core,
        unsat_core=res.unsat_core,
        diagnostics=res.diagnostics,
        duckdb_summary=summary,
    )
