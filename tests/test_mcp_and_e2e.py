"""Verification suite for v0.4.0 FastMCP server & 3-node E2E pipeline."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastmcp import Client
from pydantic import ValidationError

import logistics_ops
from logistics_ops.customs import CustomsProductInput
from logistics_ops.mcp_server import (
    MCP_TOOL_NAMES,
    EndToEndOrderInput,
    create_mcp_server,
    run_end_to_end_order_pipeline,
)
from logistics_ops.models import (
    CargoClass,
    Money,
    OrderEvent,
    OrderState,
    PipelineNode,
    TempZone,
    VerificationVerdict,
)
from logistics_ops.routing import RouteProposal, ShipmentRoutingRequest
from logistics_ops.store import DuckDBAuditStore
from logistics_ops.warehouse import (
    ASNLine,
    BinAssignment,
    ReceivingLogLine,
    SKUSpec,
    SlottingProposal,
    WarehouseBin,
)

BASE_UTC = datetime(2026, 11, 25, 12, 0, 0, tzinfo=UTC)


def _deterministic_clock() -> Callable[[], datetime]:
    tick = 0

    def _next() -> datetime:
        nonlocal tick
        tick += 1
        return BASE_UTC + timedelta(seconds=tick)

    return _next


async def _call_tool_dict(
    client: Client[Any],
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Invoke an MCP tool over FastMCP Client and return parsed JSON dict."""
    result = await client.call_tool(tool_name, arguments)
    if isinstance(result.structured_content, dict):
        return dict(result.structured_content)
    if isinstance(result.data, dict):
        return dict(result.data)
    raise AssertionError(f"Expected dict payload from {tool_name}, got {result}")


def _make_webhook(
    event_id: str,
    target_state: OrderState,
    *,
    order_id: str,
    offset_sec: int,
) -> OrderEvent:
    return OrderEvent(
        event_id=event_id,
        order_id=order_id,
        target_state=target_state,
        occurred_at_utc=BASE_UTC + timedelta(seconds=offset_sec),
        source="carrier_partner_webhook",
        reason=f"Partner milestone {target_state.value}.",
    )


def _build_happy_e2e_input(
    *,
    order_id: str = "ORD-E2E-001",
    scanned_qty: int = 2,
    bin_temp_zone: TempZone = TempZone.DRY,
    customs_products: tuple[CustomsProductInput, ...] | None = None,
    max_budget_eur: Decimal = Decimal("25.00"),
    max_sla_hours: int = 24,
    webhook_events: tuple[OrderEvent, ...] = (),
    slotting_proposal: SlottingProposal | None = None,
    route_proposal: RouteProposal | None = None,
) -> EndToEndOrderInput:
    sku_catalog = (
        SKUSpec(
            sku_id="SKU-TSHIRT-01",
            name="Knitted Cotton T-Shirt",
            temp_zone=TempZone.DRY,
            cargo_class=CargoClass.GENERAL,
            unit_weight_kg=0.4,
            unit_volume_cm3=1200.0,
            fragile=False,
        ),
    )
    asn_lines = (
        ASNLine(sku_id="SKU-TSHIRT-01", expected_qty=2, lot_code="LOT-2026A"),
    )
    receiving_lines = (
        ReceivingLogLine(
            line_id="REC-01",
            raw_description="Knitted Cotton T-Shirt",
            scanned_qty=scanned_qty,
            scanned_sku_hint="SKU-TSHIRT-01",
        ),
    )
    warehouse_bins = (
        WarehouseBin(
            bin_id="BIN-DRY-A1",
            aisle=1,
            bay=1,
            temp_zone=bin_temp_zone,
            max_weight_kg=100.0,
            max_volume_cm3=500_000.0,
            allow_fragile=True,
        ),
    )
    products = (
        customs_products
        if customs_products is not None
        else (
            CustomsProductInput(
                line_id="CUS-01",
                sku_id="SKU-TSHIRT-01",
                raw_description="Knitted cotton jersey T-shirt 100% cotton",
                origin_country="CZ",
                destination_country="DE",
                quantity=2,
                unit_value=Money(amount=Decimal("25.00"), currency="EUR"),
                net_weight_kg=Decimal("0.40"),
            ),
        )
    )
    routing_request = ShipmentRoutingRequest(
        order_id=order_id,
        origin_hub="HUB-PRG",
        destination_country="DE",
        parcel_weight_kg=0.8,
        requires_cod=True,
        is_return=False,
        max_budget_eur=max_budget_eur,
        max_sla_hours=max_sla_hours,
    )
    return EndToEndOrderInput(
        order_id=order_id,
        sku_catalog=sku_catalog,
        asn_lines=asn_lines,
        receiving_lines=receiving_lines,
        warehouse_bins=warehouse_bins,
        customs_products=products,
        routing_request=routing_request,
        slotting_proposal=slotting_proposal,
        route_proposal=route_proposal,
        webhook_events=webhook_events,
    )


# ---------------------------------------------------------------------------
# Section 1: FastMCP Server Contract & All 7 Registered Tools (FEAT-008)
# ---------------------------------------------------------------------------


def test_v040_mcp_exports_present() -> None:
    expected = (
        "MCP_TOOL_NAMES",
        "EndToEndOrderInput",
        "EndToEndOrderReport",
        "create_mcp_server",
        "run_end_to_end_order_pipeline",
    )
    for symbol in expected:
        assert symbol in logistics_ops.__all__
        assert hasattr(logistics_ops, symbol)

    assert MCP_TOOL_NAMES == (
        "reconcile_inbound",
        "verify_slotting",
        "classify_customs",
        "plan_delivery_route",
        "apply_order_webhook",
        "query_audit_trail",
        "run_order_pipeline",
        "logistics_verify_warehouse_flow",
        "logistics_verify_expedition_manifest",
        "logistics_verify_scm_plan",
    )


async def test_mcp_server_registers_all_seven_tools() -> None:
    with DuckDBAuditStore(":memory:") as store:
        server = create_mcp_server(audit_store=store, clock=_deterministic_clock())
        server_tools = await server.list_tools()
        assert tuple(tool.name for tool in server_tools) == MCP_TOOL_NAMES

        async with Client(server) as client:
            client_tools = await client.list_tools()
            assert tuple(tool.name for tool in client_tools) == MCP_TOOL_NAMES
            for tool in client_tools:
                assert tool.description
                assert isinstance(tool.input_schema, dict)


async def test_mcp_tool_reconcile_inbound_and_verify_slotting() -> None:
    sample = _build_happy_e2e_input(order_id="ORD-MCP-NODE1")
    with DuckDBAuditStore(":memory:") as store:
        server = create_mcp_server(audit_store=store, clock=_deterministic_clock())
        async with Client(server) as client:
            # 1a. reconcile_inbound SAT
            recon_ok = await _call_tool_dict(
                client,
                "reconcile_inbound",
                {
                    "order_id": "ORD-MCP-NODE1",
                    "asn_lines": [x.model_dump(mode="json") for x in sample.asn_lines],
                    "receiving_lines": [
                        x.model_dump(mode="json") for x in sample.receiving_lines
                    ],
                    "sku_catalog": [
                        x.model_dump(mode="json") for x in sample.sku_catalog
                    ],
                },
            )
            assert recon_ok["verdict"] == "SAT"
            assert recon_ok["has_discrepancy"] is False
            assert recon_ok["unsat_core"] == []
            assert recon_ok["audit_trace_id"] is not None

            # 1b. reconcile_inbound UNSAT (shortage)
            short_line = ReceivingLogLine(
                line_id="REC-SHORT",
                raw_description="Knitted Cotton T-Shirt",
                scanned_qty=1,
                scanned_sku_hint="SKU-TSHIRT-01",
            )
            recon_bad = await _call_tool_dict(
                client,
                "reconcile_inbound",
                {
                    "order_id": "ORD-MCP-NODE1-BAD",
                    "asn_lines": [x.model_dump(mode="json") for x in sample.asn_lines],
                    "receiving_lines": [short_line.model_dump(mode="json")],
                    "sku_catalog": [
                        x.model_dump(mode="json") for x in sample.sku_catalog
                    ],
                },
            )
            assert recon_bad["verdict"] == "UNSAT"
            assert recon_bad["has_discrepancy"] is True
            assert "SHORTAGE:SKU-TSHIRT-01" in recon_bad["unsat_core"]

            # 2a. verify_slotting optimize mode -> SAT
            slot_opt = await _call_tool_dict(
                client,
                "verify_slotting",
                {
                    "order_id": "ORD-MCP-NODE1",
                    "skus": [x.model_dump(mode="json") for x in sample.sku_catalog],
                    "bins": [x.model_dump(mode="json") for x in sample.warehouse_bins],
                    "quantities": {"SKU-TSHIRT-01": 2},
                },
            )
            assert slot_opt["mode"] == "optimize"
            assert slot_opt["verdict"] == "SAT"
            assert slot_opt["proposal"] is not None
            assert slot_opt["audit_trace_id"] is not None

            # 2b. verify_slotting verify mode -> UNSAT on thermal mismatch
            frozen_bin = WarehouseBin(
                bin_id="BIN-FRZ-01",
                aisle=2,
                bay=1,
                temp_zone=TempZone.FROZEN,
                max_weight_kg=100.0,
                max_volume_cm3=500_000.0,
            )
            bad_prop = SlottingProposal(
                assignments=(
                    BinAssignment(sku_id="SKU-TSHIRT-01", bin_id="BIN-FRZ-01"),
                ),
            )
            slot_unsat = await _call_tool_dict(
                client,
                "verify_slotting",
                {
                    "order_id": "ORD-MCP-NODE1-BAD",
                    "skus": [x.model_dump(mode="json") for x in sample.sku_catalog],
                    "bins": [frozen_bin.model_dump(mode="json")],
                    "proposal": bad_prop.model_dump(mode="json"),
                },
            )
            assert slot_unsat["mode"] == "verify"
            assert slot_unsat["verdict"] == "UNSAT"
            assert slot_unsat["proposal"] is None
            assert len(slot_unsat["unsat_core"]) >= 1

        # Audit persistence verified in DuckDB
        ok_rows = store.get_by_order("ORD-MCP-NODE1")
        assert len(ok_rows) == 2
        assert all(r.node == PipelineNode.INBOUND_WAREHOUSE for r in ok_rows)
        assert all(r.verdict == VerificationVerdict.SAT for r in ok_rows)

        bad_rows = store.get_by_order("ORD-MCP-NODE1-BAD")
        assert len(bad_rows) == 2
        assert all(r.verdict == VerificationVerdict.UNSAT for r in bad_rows)


async def test_mcp_tool_classify_customs_and_plan_delivery_route() -> None:
    sample = _build_happy_e2e_input(order_id="ORD-MCP-N23")
    with DuckDBAuditStore(":memory:") as store:
        server = create_mcp_server(audit_store=store, clock=_deterministic_clock())
        async with Client(server) as client:
            # 3a. classify_customs SAT
            cus_sat = await _call_tool_dict(
                client,
                "classify_customs",
                {
                    "order_id": "ORD-MCP-N23",
                    "products": [
                        x.model_dump(mode="json") for x in sample.customs_products
                    ],
                },
            )
            assert cus_sat["verdict"] == "SAT"
            assert cus_sat["recommended_target_state"] == "CUSTOMS_CLEARED"
            assert cus_sat["unsat_core"] == []
            assert len(cus_sat["audit_trace_ids"]) >= 1

            # 3b. classify_customs UNSAT (lithium battery > 100Wh)
            haz_product = CustomsProductInput(
                line_id="CUS-BAT-01",
                sku_id="SKU-BAT-150",
                raw_description="Lithium-ion rechargeable power bank 150Wh UN3480",
                origin_country="CZ",
                destination_country="DE",
                quantity=1,
                unit_value=Money(amount=Decimal("80.00"), currency="EUR"),
                net_weight_kg=Decimal("1.20"),
            )
            cus_unsat = await _call_tool_dict(
                client,
                "classify_customs",
                {
                    "order_id": "ORD-MCP-N23-HAZ",
                    "products": [haz_product.model_dump(mode="json")],
                },
            )
            assert cus_unsat["verdict"] == "UNSAT"
            assert cus_unsat["recommended_target_state"] == "HOLD_CUSTOMS"
            assert len(cus_unsat["unsat_core"]) >= 1

            # 4a. plan_delivery_route optimize with carrier disruption override
            route_opt = await _call_tool_dict(
                client,
                "plan_delivery_route",
                {
                    "request": sample.routing_request.model_dump(mode="json"),
                    "disabled_carriers": ["NORDIC-LH"],
                    "priority_mode": "cost_first",
                },
            )
            assert route_opt["mode"] == "optimize"
            assert route_opt["verdict"] == "SAT"
            assert route_opt["unsat_core"] == []
            assert all("-H1" not in lid for lid in route_opt["selected_leg_ids"])
            assert route_opt["audit_trace_id"] is not None

            # 4b. plan_delivery_route verify mode UNSAT (disrupted carrier leg)
            bad_route = RouteProposal(
                selected_leg_ids=("LEG-PRG-LEJ-H1", "LEG-LEJ-BER-H1"),
                selected_pudo_id="PUDO-BER-001",
            )
            route_bad = await _call_tool_dict(
                client,
                "plan_delivery_route",
                {
                    "request": sample.routing_request.model_dump(mode="json"),
                    "proposal": bad_route.model_dump(mode="json"),
                    "disabled_carriers": ["NORDIC-LH"],
                },
            )
            assert route_bad["mode"] == "verify"
            assert route_bad["verdict"] == "UNSAT"
            assert "LEG_UNAVAILABLE:LEG-PRG-LEJ-H1" in route_bad["unsat_core"]

        n23_rows = store.get_by_order("ORD-MCP-N23")
        nodes = {r.node for r in n23_rows}
        assert nodes == {PipelineNode.CUSTOMS_TAXONOMY, PipelineNode.ROUTING_PUDO}


async def test_mcp_tool_apply_order_webhook_and_query_audit_trail() -> None:
    order_id = "ORD-MCP-WH-01"
    with DuckDBAuditStore(":memory:") as store:
        server = create_mcp_server(audit_store=store, clock=_deterministic_clock())
        async with Client(server) as client:
            # 5a. Initial webhook batch from CUSTOMS_CLEARED
            b1 = await _call_tool_dict(
                client,
                "apply_order_webhook",
                {
                    "order_id": order_id,
                    "initial_state": OrderState.CUSTOMS_CLEARED.value,
                    "events": [
                        _make_webhook(
                            "EV-1",
                            OrderState.LINEHAUL_IN_TRANSIT,
                            order_id=order_id,
                            offset_sec=1,
                        ).model_dump(mode="json"),
                        _make_webhook(
                            "EV-2",
                            OrderState.AT_PUDO,
                            order_id=order_id,
                            offset_sec=2,
                        ).model_dump(mode="json"),
                    ],
                },
            )
            assert b1["final_state"] == "AT_PUDO"
            assert b1["applied_count"] == 2
            assert b1["deduplicated_count"] == 0
            assert b1["audit_trace_id"] is not None

            # 5b. Continuation retains snapshot, deduplicates EV-2, applies EV-3
            b2 = await _call_tool_dict(
                client,
                "apply_order_webhook",
                {
                    "order_id": order_id,
                    "events": [
                        _make_webhook(
                            "EV-2",
                            OrderState.AT_PUDO,
                            order_id=order_id,
                            offset_sec=3,
                        ).model_dump(mode="json"),
                        _make_webhook(
                            "EV-3",
                            OrderState.COD_COLLECTED,
                            order_id=order_id,
                            offset_sec=4,
                        ).model_dump(mode="json"),
                    ],
                },
            )
            assert b2["final_state"] == "COD_COLLECTED"
            assert b2["applied_count"] == 1
            assert b2["deduplicated_count"] == 1

            # 5c. Reset snapshot allows clean replay from CREATED
            b3 = await _call_tool_dict(
                client,
                "apply_order_webhook",
                {
                    "order_id": order_id,
                    "initial_state": OrderState.CREATED.value,
                    "reset_snapshot": True,
                    "events": [
                        _make_webhook(
                            "EV-RST",
                            OrderState.ASN_RECEIVED,
                            order_id=order_id,
                            offset_sec=5,
                        ).model_dump(mode="json"),
                    ],
                },
            )
            assert b3["final_state"] == "ASN_RECEIVED"
            assert b3["applied_count"] == 1

            # 6. query_audit_trail by trace_id, order_id, and global
            by_trace = await _call_tool_dict(
                client,
                "query_audit_trail",
                {"trace_id": b1["audit_trace_id"]},
            )
            assert by_trace["count"] == 2

            by_order = await _call_tool_dict(
                client,
                "query_audit_trail",
                {"order_id": order_id},
            )
            assert by_order["count"] == 5

            all_audit = await _call_tool_dict(client, "query_audit_trail", {})
            assert all_audit["count"] == 5


async def test_mcp_tool_run_order_pipeline_deterministic_and_audited() -> None:
    order_id = "ORD-MCP-PIPE-01"
    webhooks = (
        _make_webhook(
            "EV-PIPE-PUDO",
            OrderState.AT_PUDO,
            order_id=order_id,
            offset_sec=10,
        ),
        _make_webhook(
            "EV-PIPE-COD",
            OrderState.COD_COLLECTED,
            order_id=order_id,
            offset_sec=20,
        ),
    )
    pipe_input = _build_happy_e2e_input(order_id=order_id, webhook_events=webhooks)

    with DuckDBAuditStore(":memory:") as store_a, DuckDBAuditStore(":memory:") as store_b:
        srv_a = create_mcp_server(audit_store=store_a, clock=_deterministic_clock())
        srv_b = create_mcp_server(audit_store=store_b, clock=_deterministic_clock())

        async with Client(srv_a) as client_a, Client(srv_b) as client_b:
            res_a = await _call_tool_dict(
                client_a,
                "run_order_pipeline",
                {"pipeline_input": pipe_input.model_dump(mode="json")},
            )
            res_b = await _call_tool_dict(
                client_b,
                "run_order_pipeline",
                {"pipeline_input": pipe_input.model_dump(mode="json")},
            )

            assert res_a == res_b
            assert res_a["completed"] is True
            assert res_a["halted_stage"] is None
            assert res_a["final_state"] == "COD_COLLECTED"

            audit_res = await _call_tool_dict(
                client_a,
                "query_audit_trail",
                {"order_id": order_id},
            )
            assert audit_res["count"] >= 5
            nodes = {rec["node"] for rec in audit_res["records"]}
            assert nodes == {
                PipelineNode.INBOUND_WAREHOUSE.value,
                PipelineNode.CUSTOMS_TAXONOMY.value,
                PipelineNode.ROUTING_PUDO.value,
            }


# ---------------------------------------------------------------------------
# Section 2: End-to-End 3-Node Pipeline (run_end_to_end_order_pipeline)
# ---------------------------------------------------------------------------


def test_e2e_pipeline_happy_path_forward_delivery_and_unified_audit() -> None:
    order_id = "ORD-E2E-FWD-01"
    webhooks = (
        _make_webhook(
            "WH-FWD-1",
            OrderState.AT_PUDO,
            order_id=order_id,
            offset_sec=10,
        ),
        _make_webhook(
            "WH-FWD-2",
            OrderState.COD_COLLECTED,
            order_id=order_id,
            offset_sec=20,
        ),
    )
    pipe_input = _build_happy_e2e_input(order_id=order_id, webhook_events=webhooks)

    with DuckDBAuditStore(":memory:") as store:
        report = run_end_to_end_order_pipeline(
            pipe_input,
            audit_store=store,
            occurred_at_utc=BASE_UTC,
            clock=_deterministic_clock(),
        )

        assert report.completed is True
        assert report.halted_stage is None
        assert report.final_state == OrderState.COD_COLLECTED
        assert report.reconciliation_report.has_discrepancy is False
        assert report.slotting_verdict is not None
        assert report.slotting_verdict.verdict == VerificationVerdict.SAT
        assert report.customs_report is not None
        assert report.customs_report.verdict.verdict == VerificationVerdict.SAT
        assert report.route_verdict is not None
        assert report.route_verdict.verdict == VerificationVerdict.SAT
        assert report.webhook_batch is not None
        assert report.webhook_batch.applied_count == 2
        assert report.webhook_batch.rejected_count == 0

        # Exact FSM state trajectory from CREATED through COD_COLLECTED
        state_path = tuple(evt.target_state for evt in report.snapshot.history)
        assert state_path == (
            OrderState.ASN_RECEIVED,
            OrderState.SLOTTED,
            OrderState.CUSTOMS_CLEARED,
            OrderState.LINEHAUL_IN_TRANSIT,
            OrderState.AT_PUDO,
            OrderState.COD_COLLECTED,
        )

        # Unified DuckDB audit trace verification across all 3 pipeline nodes
        assert len(report.audit_trace_ids) >= 5
        for tid in report.audit_trace_ids:
            assert len(store.get_trace(tid)) >= 1

        all_rows = store.get_by_order(order_id)
        assert len(all_rows) >= 6
        assert {row.node for row in all_rows} == {
            PipelineNode.INBOUND_WAREHOUSE,
            PipelineNode.CUSTOMS_TAXONOMY,
            PipelineNode.ROUTING_PUDO,
        }
        assert all(row.verdict == VerificationVerdict.SAT for row in all_rows)


def test_e2e_pipeline_happy_path_full_reverse_return_lifecycle() -> None:
    order_id = "ORD-E2E-RET-01"
    # First webhook is LINEHAUL_IN_TRANSIT -> pipeline skips auto-dispatch
    webhooks = (
        _make_webhook(
            "WH-R1",
            OrderState.LINEHAUL_IN_TRANSIT,
            order_id=order_id,
            offset_sec=10,
        ),
        _make_webhook("WH-R2", OrderState.AT_PUDO, order_id=order_id, offset_sec=20),
        _make_webhook(
            "WH-R3",
            OrderState.COD_COLLECTED,
            order_id=order_id,
            offset_sec=30,
        ),
        _make_webhook(
            "WH-R4",
            OrderState.RETURN_INITIATED,
            order_id=order_id,
            offset_sec=40,
        ),
        _make_webhook(
            "WH-R5",
            OrderState.RETURN_IN_TRANSIT,
            order_id=order_id,
            offset_sec=50,
        ),
        _make_webhook(
            "WH-R6",
            OrderState.RETURN_RECEIVED,
            order_id=order_id,
            offset_sec=60,
        ),
    )
    pipe_input = _build_happy_e2e_input(order_id=order_id, webhook_events=webhooks)

    with DuckDBAuditStore(":memory:") as store:
        report = run_end_to_end_order_pipeline(
            pipe_input,
            audit_store=store,
            occurred_at_utc=BASE_UTC,
            clock=_deterministic_clock(),
        )
        assert report.completed is True
        assert report.final_state == OrderState.RETURN_RECEIVED
        assert report.snapshot.is_terminal is True
        assert report.webhook_batch is not None
        assert report.webhook_batch.applied_count == 6
        assert report.webhook_batch.rejected_count == 0


def test_e2e_pipeline_fail_closed_node1_hold_discrepancy() -> None:
    # Case A: Inbound ASN shortage halts at inbound_reconciliation
    order_recon = "ORD-E2E-HOLD-RECON"
    in_recon = _build_happy_e2e_input(order_id=order_recon, scanned_qty=1)

    with DuckDBAuditStore(":memory:") as store:
        rep = run_end_to_end_order_pipeline(
            in_recon,
            audit_store=store,
            occurred_at_utc=BASE_UTC,
            clock=_deterministic_clock(),
        )
        assert rep.completed is False
        assert rep.halted_stage == "inbound_reconciliation"
        assert rep.final_state == OrderState.HOLD_DISCREPANCY
        assert rep.slotting_verdict is None
        assert rep.customs_report is None
        assert rep.route_verdict is None
        assert rep.webhook_batch is None

        rows = store.get_by_order(order_recon)
        assert len(rows) == 1
        assert rows[0].node == PipelineNode.INBOUND_WAREHOUSE
        assert rows[0].verdict == VerificationVerdict.UNSAT
        assert "SHORTAGE:SKU-TSHIRT-01" in json.loads(rows[0].unsat_core_json)

    # Case B: Thermal slotting violation halts at warehouse_slotting
    order_slot = "ORD-E2E-HOLD-SLOT"
    in_slot = _build_happy_e2e_input(
        order_id=order_slot,
        bin_temp_zone=TempZone.FROZEN,
    )

    with DuckDBAuditStore(":memory:") as store:
        rep_slot = run_end_to_end_order_pipeline(
            in_slot,
            audit_store=store,
            occurred_at_utc=BASE_UTC,
            clock=_deterministic_clock(),
        )
        assert rep_slot.completed is False
        assert rep_slot.halted_stage == "warehouse_slotting"
        assert rep_slot.final_state == OrderState.HOLD_DISCREPANCY
        assert rep_slot.slotting_verdict is not None
        assert rep_slot.slotting_verdict.verdict == VerificationVerdict.UNSAT
        assert rep_slot.customs_report is None
        assert rep_slot.route_verdict is None

        rows_slot = store.get_by_order(order_slot)
        assert len(rows_slot) == 2
        assert rows_slot[0].verdict == VerificationVerdict.SAT
        assert rows_slot[1].verdict == VerificationVerdict.UNSAT


def test_e2e_pipeline_fail_closed_node2_hold_customs() -> None:
    order_id = "ORD-E2E-HOLD-CUS"
    haz_product = CustomsProductInput(
        line_id="CUS-BAT-99",
        sku_id="SKU-TSHIRT-01",
        raw_description="Lithium-ion rechargeable power bank 150Wh UN3480",
        origin_country="CZ",
        destination_country="DE",
        quantity=1,
        unit_value=Money(amount=Decimal("80.00"), currency="EUR"),
        net_weight_kg=Decimal("0.80"),
    )
    pipe_input = _build_happy_e2e_input(
        order_id=order_id,
        customs_products=(haz_product,),
    )

    with DuckDBAuditStore(":memory:") as store:
        report = run_end_to_end_order_pipeline(
            pipe_input,
            audit_store=store,
            occurred_at_utc=BASE_UTC,
            clock=_deterministic_clock(),
        )
        assert report.completed is False
        assert report.halted_stage == "customs_clearance"
        assert report.final_state == OrderState.HOLD_CUSTOMS
        assert report.slotting_verdict is not None
        assert report.slotting_verdict.verdict == VerificationVerdict.SAT
        assert report.customs_report is not None
        assert report.customs_report.verdict.verdict == VerificationVerdict.UNSAT
        assert report.route_verdict is None
        assert report.webhook_batch is None

        rows = store.get_by_order(order_id)
        nodes = {r.node for r in rows}
        assert nodes == {
            PipelineNode.INBOUND_WAREHOUSE,
            PipelineNode.CUSTOMS_TAXONOMY,
        }
        cus_rows = [r for r in rows if r.node == PipelineNode.CUSTOMS_TAXONOMY]
        assert any(r.verdict == VerificationVerdict.UNSAT for r in cus_rows)


def test_e2e_pipeline_fail_closed_node3_routing_and_webhook_rejection() -> None:
    # Impossible routing budget halts at linehaul_routing (stays CUSTOMS_CLEARED)
    order_route = "ORD-E2E-HOLD-ROUTE"
    in_route = _build_happy_e2e_input(
        order_id=order_route,
        max_budget_eur=Decimal("1.00"),
    )
    with DuckDBAuditStore(":memory:") as store:
        rep_route = run_end_to_end_order_pipeline(
            in_route,
            audit_store=store,
            occurred_at_utc=BASE_UTC,
            clock=_deterministic_clock(),
        )
        assert rep_route.completed is False
        assert rep_route.halted_stage == "linehaul_routing"
        assert rep_route.final_state == OrderState.CUSTOMS_CLEARED
        assert rep_route.route_verdict is not None
        assert rep_route.route_verdict.verdict == VerificationVerdict.UNSAT
        assert "BUDGET_EXCEEDED" in rep_route.route_verdict.unsat_core

    # Out-of-order webhook halts with partner_webhooks failure flag
    order_wh = "ORD-E2E-BAD-WH"
    bad_wh = (
        _make_webhook(
            "WH-ILLEGAL",
            OrderState.RETURN_RECEIVED,
            order_id=order_wh,
            offset_sec=15,
        ),
    )
    in_wh = _build_happy_e2e_input(order_id=order_wh, webhook_events=bad_wh)
    with DuckDBAuditStore(":memory:") as store:
        rep_wh = run_end_to_end_order_pipeline(
            in_wh,
            audit_store=store,
            occurred_at_utc=BASE_UTC,
            clock=_deterministic_clock(),
        )
        assert rep_wh.completed is False
        assert rep_wh.halted_stage == "partner_webhooks"
        assert rep_wh.webhook_batch is not None
        assert rep_wh.webhook_batch.rejected_count == 1


def test_e2e_input_rejects_mismatched_routing_order_id() -> None:
    valid = _build_happy_e2e_input(order_id="ORD-ALIGN-1")
    bad_req = valid.routing_request.model_copy(update={"order_id": "ORD-OTHER"})
    with pytest.raises(ValidationError, match="routing_request.order_id"):
        EndToEndOrderInput(
            order_id="ORD-ALIGN-1",
            sku_catalog=valid.sku_catalog,
            asn_lines=valid.asn_lines,
            receiving_lines=valid.receiving_lines,
            warehouse_bins=valid.warehouse_bins,
            customs_products=valid.customs_products,
            routing_request=bad_req,
        )
