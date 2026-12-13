"""Deterministic Z3, DuckDB, MCP, and Hypothesis tests for v2.0.0 domains."""

from __future__ import annotations

import asyncio

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from logistics_ops.analytics import build_cross_domain_rollup
from logistics_ops.core import (
    ColdBandSpec,
    FixedPointBounds,
    compute_gs1_check_digit,
    validate_gtin14,
    validate_sscc18,
)
from logistics_ops.domains.expedition import (
    AdrHazardClass,
    ExpeditionManifestInput,
    ShipmentSsccUnit,
    StopSchedule,
    VehicleAxleSpec,
    verify_expedition_manifest,
)
from logistics_ops.domains.scm import (
    EchelonStockState,
    ReplenishmentProposal,
    ScmPlanInput,
    SupplierSlaSpec,
    verify_scm_plan,
)
from logistics_ops.domains.warehouse import (
    InventoryLot,
    PickDirective,
    ToteLayerLoad,
    WarehouseBinState,
    WarehouseFlowInput,
    verify_warehouse_flow,
)
from logistics_ops.mcp_server import MCP_TOOL_NAMES, create_mcp_server
from logistics_ops.models import TempZone, VerificationVerdict


def _make_sscc(body17: str) -> str:
    return f"{body17}{compute_gs1_check_digit(body17)}"


def _sample_warehouse_sat() -> WarehouseFlowInput:
    chilled = ColdBandSpec(
        zone=TempZone.CHILLED,
        min_temp_mc=2_000,
        max_temp_mc=6_000,
        max_dwell_sec=7_200,
    )
    return WarehouseFlowInput(
        facility_id="FAC-MUC-01",
        bins=(
            WarehouseBinState(
                bin_id="BIN-CHILL-01",
                zone_temp_mc=4_000,
                bounds=FixedPointBounds(
                    max_mass_mg=500_000_000,
                    max_vol_ml=1_000_000,
                ),
                occupied_mass_mg=100_000_000,
                occupied_vol_ml=200_000,
            ),
        ),
        lots=(
            InventoryLot(
                lot_id="LOT-EARLY",
                sku_id="SKU-MILK-01",
                bin_id="BIN-CHILL-01",
                available_qty=10,
                unit_mass_mg=1_000_000,
                unit_vol_ml=1_000,
                expiry_ts=1_797_000_000,
                dwell_sec=1_800,
                cold_band=chilled,
            ),
            InventoryLot(
                lot_id="LOT-LATE",
                sku_id="SKU-MILK-01",
                bin_id="BIN-CHILL-01",
                available_qty=10,
                unit_mass_mg=1_000_000,
                unit_vol_ml=1_000,
                expiry_ts=1_797_500_000,
                dwell_sec=900,
                cold_band=chilled,
            ),
        ),
        picks=(
            PickDirective(
                pick_id="PICK-01",
                lot_id="LOT-EARLY",
                sku_id="SKU-MILK-01",
                pick_qty=4,
            ),
        ),
        totes=(
            ToteLayerLoad(
                tote_id="TOTE-01",
                max_total_mass_mg=25_000_000,
                lower_layer_mass_mg=12_000_000,
                upper_layer_mass_mg=6_000_000,
            ),
        ),
    )


def _sample_expedition_sat() -> ExpeditionManifestInput:
    sscc1 = _make_sscc("34012345000000001")
    sscc2 = _make_sscc("34012345000000002")
    return ExpeditionManifestInput(
        route_id="RTE-DE-801",
        depart_ts=1_797_100_000,
        cutoff_ts=1_797_103_600,
        vehicle=VehicleAxleSpec(
            vehicle_id="VAN-SPRINTER-01",
            max_payload_mg=1_200_000_000,
            max_front_axle_mg=600_000_000,
            max_rear_axle_mg=800_000_000,
            compartment_count=2,
        ),
        stops=(
            StopSchedule(
                stop_id="STOP-01",
                sequence=1,
                eta_ts=1_797_105_000,
                window_start_ts=1_797_104_000,
                window_end_ts=1_797_108_000,
                delivered_units=1,
                pickup_units=0,
            ),
            StopSchedule(
                stop_id="STOP-02",
                sequence=2,
                eta_ts=1_797_110_000,
                window_start_ts=1_797_109_000,
                window_end_ts=1_797_114_000,
                delivered_units=1,
                pickup_units=1,
            ),
        ),
        units=(
            ShipmentSsccUnit(
                sscc=sscc1,
                compartment_index=0,
                axle_position="front",
                gross_mass_mg=250_000_000,
                temp_zone=TempZone.CHILLED,
                adr_class=AdrHazardClass.NONE,
                is_food_grade=True,
            ),
            ShipmentSsccUnit(
                sscc=sscc2,
                compartment_index=1,
                axle_position="rear",
                gross_mass_mg=150_000_000,
                temp_zone=TempZone.DRY,
                adr_class=AdrHazardClass.CLASS_9_LITHIUM,
                is_food_grade=False,
            ),
        ),
        terminal_units=1,
    )


def _sample_scm_sat() -> ScmPlanInput:
    return ScmPlanInput(
        plan_id="SCM-PLAN-2026W50",
        echelons=(
            EchelonStockState(
                echelon_id="HUB-MUC",
                sku_id="SKU-MILK-01",
                on_hand_units=80,
                in_transit_units=40,
                backorder_units=10,
                safety_stock_units=120,
                reorder_point_units=130,
                max_stock_units=300,
                forecast_demand_units=90,
                bullwhip_damping_cap_units=30,
                min_supplier_otif_bps=9500,
            ),
        ),
        suppliers=(
            SupplierSlaSpec(
                supplier_id="SUP-DAIRY-BY",
                otif_bps=9850,
                lead_time_hours=12,
                max_sla_lead_time_hours=24,
            ),
        ),
        orders=(
            ReplenishmentProposal(
                order_id="PO-9001",
                echelon_id="HUB-MUC",
                sku_id="SKU-MILK-01",
                supplier_id="SUP-DAIRY-BY",
                order_qty_units=100,
            ),
        ),
    )


def test_gs1_sscc_and_gtin_check_digits() -> None:
    sscc = _make_sscc("34012345000000099")
    assert validate_sscc18(sscc) == sscc
    bad_sscc = f"{sscc[:17]}{(int(sscc[17]) + 1) % 10}"
    with pytest.raises(ValueError, match="SSCC-18"):
        validate_sscc18(bad_sscc)

    gtin = f"0401234500001{compute_gs1_check_digit('0401234500001')}"
    assert validate_gtin14(gtin) == gtin


def test_warehouse_domain_sat_and_unsat_cores() -> None:
    sat_flow = _sample_warehouse_sat()
    sat_res = verify_warehouse_flow(sat_flow)
    assert sat_res.passed
    assert sat_res.verdict == VerificationVerdict.SAT
    assert sat_res.unsat_core == ()
    assert sat_res.duckdb_summary["bin_count"] == 1

    fefo_bad = sat_flow.model_copy(
        update={
            "picks": (
                PickDirective(
                    pick_id="PICK-BAD-FEFO",
                    lot_id="LOT-LATE",
                    sku_id="SKU-MILK-01",
                    pick_qty=2,
                ),
            )
        }
    )
    fefo_res = verify_warehouse_flow(fefo_bad)
    assert not fefo_res.passed
    assert any("LOG-WH-02:FEFO_ORDER" in c for c in fefo_res.unsat_core)

    dwell_bad = sat_flow.model_copy(
        update={
            "lots": (
                sat_flow.lots[0].model_copy(update={"dwell_sec": 9_999}),
                sat_flow.lots[1],
            ),
        }
    )
    dwell_res = verify_warehouse_flow(dwell_bad)
    assert not dwell_res.passed
    assert any("LOG-WH-03:COLD_DWELL" in c for c in dwell_res.unsat_core)

    tote_bad = sat_flow.model_copy(
        update={
            "totes": (
                ToteLayerLoad(
                    tote_id="TOTE-UNSTABLE",
                    max_total_mass_mg=25_000_000,
                    lower_layer_mass_mg=4_000_000,
                    upper_layer_mass_mg=10_000_000,
                ),
            ),
        }
    )
    tote_res = verify_warehouse_flow(tote_bad)
    assert not tote_res.passed
    assert any("LOG-WH-04:TOTE_BALANCE" in c for c in tote_res.unsat_core)


def test_expedition_domain_sat_and_unsat_cores() -> None:
    sat_manifest = _sample_expedition_sat()
    sat_res = verify_expedition_manifest(sat_manifest)
    assert sat_res.passed
    assert sat_res.verdict == VerificationVerdict.SAT
    assert sat_res.duckdb_summary["loaded_unit_count"] == 2

    bad_unit_2 = sat_manifest.units[1].model_copy(
        update={"compartment_index": 0}
    )
    seg_manifest = sat_manifest.model_copy(
        update={"units": (sat_manifest.units[0], bad_unit_2)}
    )
    seg_res = verify_expedition_manifest(seg_manifest)
    assert not seg_res.passed
    assert any("LOG-EXP-03:SEGREGATION" in c for c in seg_res.unsat_core)

    cons_manifest = sat_manifest.model_copy(update={"terminal_units": 99})
    cons_res = verify_expedition_manifest(cons_manifest)
    assert not cons_res.passed
    assert "LOG-EXP-04:TERMINAL_CONSERVATION" in cons_res.unsat_core


def test_scm_domain_sat_and_unsat_cores() -> None:
    sat_plan = _sample_scm_sat()
    sat_res = verify_scm_plan(sat_plan)
    assert sat_res.passed
    assert sat_res.verdict == VerificationVerdict.SAT
    assert sat_res.duckdb_summary["total_ordered_units"] == 100

    bw_plan = sat_plan.model_copy(
        update={
            "orders": (
                sat_plan.orders[0].model_copy(update={"order_qty_units": 180}),
            ),
        }
    )
    bw_res = verify_scm_plan(bw_plan)
    assert not bw_res.passed
    assert any("LOG-SCM-02:BULLWHIP_CAP" in c for c in bw_res.unsat_core)

    sla_plan = sat_plan.model_copy(
        update={
            "suppliers": (
                sat_plan.suppliers[0].model_copy(update={"otif_bps": 8000}),
            ),
        }
    )
    sla_res = verify_scm_plan(sla_plan)
    assert not sla_res.passed
    assert any("LOG-SCM-03:SUPPLIER_SLA" in c for c in sla_res.unsat_core)


def test_cross_domain_duckdb_rollup_and_mcp_tools() -> None:
    wh_v = verify_warehouse_flow(_sample_warehouse_sat())
    exp_v = verify_expedition_manifest(_sample_expedition_sat())
    scm_v = verify_scm_plan(_sample_scm_sat())
    rollup = build_cross_domain_rollup((wh_v, exp_v, scm_v))
    assert rollup["all_passed"] is True
    assert rollup["domains_evaluated"] == 3
    assert rollup["total_violated_invariants"] == 0

    assert len(MCP_TOOL_NAMES) == 10
    server = create_mcp_server()
    tools = asyncio.run(server.list_tools())
    registered = {t.name for t in tools}
    assert set(MCP_TOOL_NAMES).issubset(registered)


def test_strict_models_reject_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        VehicleAxleSpec(
            vehicle_id="VAN-01",
            max_payload_mg=1000,
            max_front_axle_mg=600,
            max_rear_axle_mg=600,
            compartment_count=1,
            unexpected_field=True,  # type: ignore[call-arg]
        )


@given(
    body=st.from_regex(r"^[0-9]{17}$", fullmatch=True),
    lower_kg=st.integers(min_value=1, max_value=500),
    upper_kg=st.integers(min_value=1, max_value=500),
)
def test_hypothesis_sscc_and_tote_balance_invariants(
    body: str, lower_kg: int, upper_kg: int
) -> None:
    sscc = _make_sscc(body)
    assert validate_sscc18(sscc) == sscc

    chilled = ColdBandSpec(
        zone=TempZone.CHILLED,
        min_temp_mc=2_000,
        max_temp_mc=6_000,
        max_dwell_sec=3_600,
    )
    flow = WarehouseFlowInput(
        facility_id="FAC-PROP",
        bins=(
            WarehouseBinState(
                bin_id="BIN-1",
                zone_temp_mc=4_000,
                bounds=FixedPointBounds(
                    max_mass_mg=10_000_000_000,
                    max_vol_ml=10_000_000_000,
                ),
            ),
        ),
        lots=(
            InventoryLot(
                lot_id="LOT-1",
                sku_id="SKU-1",
                bin_id="BIN-1",
                available_qty=1,
                unit_mass_mg=1_000,
                unit_vol_ml=1_000,
                expiry_ts=1_800_000_000,
                dwell_sec=60,
                cold_band=chilled,
            ),
        ),
        totes=(
            ToteLayerLoad(
                tote_id="TOTE-PROP",
                max_total_mass_mg=2_000_000_000,
                lower_layer_mass_mg=lower_kg * 1_000_000,
                upper_layer_mass_mg=upper_kg * 1_000_000,
            ),
        ),
    )
    verdict = verify_warehouse_flow(flow)
    assert verdict.passed == (upper_kg <= lower_kg)
