"""Verification suites for v0.2.0 Node 1 (Knuspr) ASN reconciliation & Z3 slotting."""

from __future__ import annotations

import itertools
import json
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from hypothesis import given, seed, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from logistics_ops.cegis import CEGISConfig, OllamaProposalClient
from logistics_ops.fsm import FSMTransitionError, OrderLifecycleFSM
from logistics_ops.models import (
    CargoClass,
    CEGISStatus,
    FSMErrorCode,
    OrderEvent,
    OrderState,
    PipelineNode,
    TempZone,
    VerificationVerdict,
)
from logistics_ops.store import DuckDBAuditStore
from logistics_ops.warehouse import (
    HEAVY_ITEM_THRESHOLD_KG,
    ASNLine,
    BinAssignment,
    ReceivingLogLine,
    ReconciliationLineResult,
    ReconciliationReport,
    ReconciliationStatus,
    SKUSpec,
    SlottingProposal,
    SlottingSynthesisResult,
    SlottingVerdict,
    WarehouseBin,
    WarehouseCargoClass,
    apply_reconciliation_event,
    build_slotting_prompt,
    levenshtein_distance,
    levenshtein_ratio,
    normalize_text,
    reconcile_receiving_asn,
    reconcile_receiving_asn_deterministic,
    run_slotting_cegis,
    score_sku_match,
    synthesize_optimal_slotting,
    synthesize_slotting_event,
    verify_slotting_z3,
)

BASE_UTC = datetime(2026, 11, 1, 9, 0, 0, tzinfo=UTC)


def _deterministic_clock() -> Callable[[], datetime]:
    tick = 0

    def _next() -> datetime:
        nonlocal tick
        tick += 1
        return BASE_UTC + timedelta(seconds=tick)

    return _next


def _make_mock_transport(
    responses: Sequence[httpx.Response],
    captured_bodies: list[dict[str, Any]],
) -> httpx.MockTransport:
    index = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal index
        assert request.method == "POST"
        assert request.url.path == "/api/generate"
        payload = json.loads(request.content.decode("utf-8"))
        assert isinstance(payload, dict)
        captured_bodies.append(payload)
        resp = responses[index]
        index += 1
        return resp

    return httpx.MockTransport(handler)


def _ollama_ok(raw_response: str | dict[str, Any]) -> httpx.Response:
    return httpx.Response(status_code=200, json={"response": raw_response})


def _sample_catalog() -> tuple[SKUSpec, ...]:
    return (
        SKUSpec(
            sku_id="SKU-MILK-1L",
            name="Organic Whole Milk 1L",
            temp_zone=TempZone.CHILLED,
            cargo_class=WarehouseCargoClass.FOOD,
            unit_weight_kg=1.05,
            unit_volume_cm3=1050.0,
            co_occurrence_group="GRP-DAIRY",
        ),
        SKUSpec(
            sku_id="SKU-BREAD-LOAF",
            name="Sourdough Bread Loaf",
            temp_zone=TempZone.DRY,
            cargo_class=WarehouseCargoClass.FOOD,
            unit_weight_kg=0.8,
            unit_volume_cm3=2200.0,
            co_occurrence_group="GRP-BREAKFAST",
        ),
        SKUSpec(
            sku_id="SKU-BLEACH-2L",
            name="Bleach Cleaner 2L",
            temp_zone=TempZone.DRY,
            cargo_class=WarehouseCargoClass.CHEMICAL,
            unit_weight_kg=2.2,
            unit_volume_cm3=2100.0,
        ),
        SKUSpec(
            sku_id="SKU-GLASS-JAR",
            name="Artisan Glass Honey Jar",
            temp_zone=TempZone.DRY,
            cargo_class=WarehouseCargoClass.FRAGILE,
            unit_weight_kg=0.9,
            unit_volume_cm3=800.0,
            fragile=True,
            co_occurrence_group="GRP-BREAKFAST",
        ),
        SKUSpec(
            sku_id="SKU-FLOUR-BAG",
            name="Bulk Wheat Flour Sack 15kg",
            temp_zone=TempZone.DRY,
            cargo_class=WarehouseCargoClass.HEAVY,
            unit_weight_kg=15.0,
            unit_volume_cm3=18000.0,
        ),
        SKUSpec(
            sku_id="SKU-BERRY-FRZ",
            name="Frozen Wild Berries 500g",
            temp_zone=TempZone.FROZEN,
            cargo_class=WarehouseCargoClass.FOOD,
            unit_weight_kg=0.5,
            unit_volume_cm3=900.0,
        ),
    )


def _sample_bins() -> tuple[WarehouseBin, ...]:
    return (
        WarehouseBin(
            bin_id="BIN-DRY-A1",
            aisle=1,
            bay=1,
            temp_zone=TempZone.DRY,
            max_weight_kg=50.0,
            max_volume_cm3=50000.0,
            allow_fragile=True,
        ),
        WarehouseBin(
            bin_id="BIN-DRY-A2",
            aisle=1,
            bay=2,
            temp_zone=TempZone.DRY,
            max_weight_kg=50.0,
            max_volume_cm3=50000.0,
            allow_fragile=True,
        ),
        WarehouseBin(
            bin_id="BIN-DRY-B1",
            aisle=2,
            bay=1,
            temp_zone=TempZone.DRY,
            max_weight_kg=80.0,
            max_volume_cm3=80000.0,
            allow_fragile=False,
        ),
        WarehouseBin(
            bin_id="BIN-CHILL-A1",
            aisle=1,
            bay=3,
            temp_zone=TempZone.CHILLED,
            max_weight_kg=40.0,
            max_volume_cm3=40000.0,
            allow_fragile=True,
        ),
        WarehouseBin(
            bin_id="BIN-FRZ-A1",
            aisle=1,
            bay=4,
            temp_zone=TempZone.FROZEN,
            max_weight_kg=30.0,
            max_volume_cm3=30000.0,
            allow_fragile=False,
        ),
    )


def _independent_slotting_oracle(
    skus: Sequence[SKUSpec],
    bins: Sequence[WarehouseBin],
    proposal: SlottingProposal,
    quantities: Mapping[str, int] | None = None,
) -> set[str]:
    """Pure-Python independent invariant checker for Z3 soundness testing."""
    violations: set[str] = set()
    sku_map = {sku.sku_id: sku for sku in skus}
    bin_map = {bin_obj.bin_id: bin_obj for bin_obj in bins}

    seen_skus: dict[str, int] = defaultdict(int)
    sku_bin_qty: dict[str, tuple[str, int]] = {}
    bin_skus: dict[str, list[tuple[SKUSpec, int]]] = defaultdict(list)

    for item in proposal.assignments:
        seen_skus[item.sku_id] += 1
        if item.sku_id not in sku_map:
            violations.add("UNKNOWN_SKU")
            continue
        if item.bin_id not in bin_map:
            violations.add("UNKNOWN_BIN")
            continue
        sku_bin_qty[item.sku_id] = (item.bin_id, item.quantity)
        bin_skus[item.bin_id].append((sku_map[item.sku_id], item.quantity))

    for sku_id, count in seen_skus.items():
        if count > 1 and sku_id in sku_map:
            violations.add("DUPLICATE_SKU")

    for sku in skus:
        if seen_skus.get(sku.sku_id, 0) != 1 or sku.sku_id not in sku_bin_qty:
            violations.add("EXACTLY_ONE_BIN")
            continue
        bin_id, qty = sku_bin_qty[sku.sku_id]
        if quantities is not None and qty != quantities.get(sku.sku_id, 1):
            violations.add("QUANTITY_MISMATCH")
        bin_obj = bin_map[bin_id]
        if sku.temp_zone != bin_obj.temp_zone:
            violations.add("TEMP_ZONE_MISMATCH")
        if sku.is_fragile and not bin_obj.allow_fragile:
            violations.add("FRAGILE_BIN_FORBIDDEN")

    for bin_id, entries in bin_skus.items():
        bin_obj = bin_map[bin_id]
        total_w = Decimal(str(bin_obj.current_weight_kg))
        total_v = Decimal(str(bin_obj.current_volume_cm3))
        for sku, qty in entries:
            total_w += Decimal(str(sku.unit_weight_kg)) * qty
            total_v += Decimal(str(sku.unit_volume_cm3)) * qty
        if total_w > Decimal(str(bin_obj.max_weight_kg)):
            violations.add("WEIGHT_CAP_EXCEEDED")
        if total_v > Decimal(str(bin_obj.max_volume_cm3)):
            violations.add("VOLUME_CAP_EXCEEDED")

        has_chem = any(s.is_chemical_or_hazmat for s, _ in entries)
        has_food = any(s.is_food for s, _ in entries)
        if has_chem and has_food:
            violations.add("SEGREGATION_CHEM_FOOD")

        for i, (sku_i, _) in enumerate(entries):
            for j, (sku_j, _) in enumerate(entries):
                if i == j or sku_i.sku_id == sku_j.sku_id:
                    continue
                if sku_i.is_fragile and sku_j.is_heavy:
                    violations.add("SEGREGATION_HEAVY_FRAGILE")

    return violations


# ---------------------------------------------------------------------------
# FEAT-003: ASN Receiving Reconciliation
# ---------------------------------------------------------------------------


def test_normalize_text_and_levenshtein_metrics() -> None:
    assert normalize_text("  Organic--Whole_Milk (1L)!! ") == "organic whole milk 1l"
    assert normalize_text("   ---   ") == ""

    assert levenshtein_distance("milk", "milk") == 0
    assert levenshtein_distance("", "abc") == 3
    assert levenshtein_distance("abc", "") == 3
    assert levenshtein_distance("kitten", "sitting") == 3
    assert levenshtein_distance("sitting", "kitten") == 3

    assert levenshtein_ratio("", "") == 1.0
    assert levenshtein_ratio("milk", "milk") == 1.0
    assert levenshtein_ratio("abc", "xyz") == 0.0
    assert 0.5 < levenshtein_ratio("orgnc", "organic") < 1.0

    milk = _sample_catalog()[0]
    assert score_sku_match("anything", milk, scanned_sku_hint="sku-milk-1l") == 1.0
    typo_score = score_sku_match("1L Milk Organc Whole!", milk)
    assert typo_score >= 0.72
    fuzzy_hint_score = score_sku_match("dairy bottle", milk, scanned_sku_hint="SKU-MILK-1")
    plain_score = score_sku_match("dairy bottle", milk)
    assert fuzzy_hint_score > plain_score


def test_reconcile_exact_match_synthesizes_slotted_event() -> None:
    catalog = _sample_catalog()
    asn = (
        ASNLine(sku_id="SKU-MILK-1L", expected_qty=10, lot_code="LOT-M1"),
        ASNLine(sku_id="SKU-MILK-1L", expected_qty=2, lot_code="LOT-M2"),
        ASNLine(sku_id="SKU-BREAD-LOAF", expected_qty=6),
    )
    receiving = (
        ReceivingLogLine(
            line_id="REC-1",
            raw_description="Organic Whole Milk 1L",
            scanned_qty=7,
        ),
        ReceivingLogLine(
            line_id="REC-2",
            raw_description="dairy pallet box",
            scanned_qty=5,
            scanned_sku_hint="sku-milk-1l",
        ),
        ReceivingLogLine(
            line_id="REC-3",
            raw_description="Sourdough Bread Loaf",
            scanned_qty=6,
        ),
    )

    report = reconcile_receiving_asn_deterministic(
        order_id="ORD-REC-MATCH",
        asn_lines=asn,
        receiving_lines=receiving,
        sku_catalog=catalog,
        occurred_at_utc=BASE_UTC,
    )

    assert report.order_id == "ORD-REC-MATCH"
    assert report.has_discrepancy is False
    assert report.recommended_target_state == OrderState.SLOTTED
    assert report.synthesized_event.target_state == OrderState.SLOTTED
    assert report.synthesized_event.event_id.startswith("EVT-RECON-")
    assert report.total_expected_qty == 18
    assert report.total_received_qty == 18
    assert report.total_variance_qty == 0
    assert report.unrecognized_count == 0
    assert report.used_semantic_fallback is False
    assert report.audit_trace_ids == ()

    by_sku = {line.sku_id: line for line in report.lines}
    assert by_sku["SKU-MILK-1L"].status == ReconciliationStatus.MATCHED
    assert by_sku["SKU-MILK-1L"].received_qty == 12
    assert by_sku["SKU-MILK-1L"].match_method == "hybrid"
    assert by_sku["SKU-MILK-1L"].matched_line_ids == ("REC-1", "REC-2")
    assert by_sku["SKU-BREAD-LOAF"].status == ReconciliationStatus.MATCHED


def test_reconcile_shortage_synthesizes_hold_discrepancy() -> None:
    catalog = _sample_catalog()
    asn = (
        ASNLine(sku_id="SKU-MILK-1L", expected_qty=10),
        ASNLine(sku_id="SKU-BREAD-LOAF", expected_qty=4),
    )
    receiving = (
        ReceivingLogLine(
            line_id="REC-S1",
            raw_description="Organic Whole Milk 1L",
            scanned_qty=7,
        ),
    )

    report = reconcile_receiving_asn_deterministic(
        order_id="ORD-REC-SHORT",
        asn_lines=asn,
        receiving_lines=receiving,
        sku_catalog=catalog,
        occurred_at_utc=BASE_UTC,
    )

    assert report.has_discrepancy is True
    assert report.recommended_target_state == OrderState.HOLD_DISCREPANCY
    assert report.synthesized_event.target_state == OrderState.HOLD_DISCREPANCY
    assert report.total_expected_qty == 14
    assert report.total_received_qty == 7
    assert report.total_variance_qty == -7

    by_sku = {line.sku_id: line for line in report.lines}
    assert by_sku["SKU-MILK-1L"].status == ReconciliationStatus.SHORTAGE
    assert by_sku["SKU-MILK-1L"].variance_qty == -3
    assert by_sku["SKU-BREAD-LOAF"].status == ReconciliationStatus.SHORTAGE
    assert by_sku["SKU-BREAD-LOAF"].received_qty == 0
    assert by_sku["SKU-BREAD-LOAF"].variance_qty == -4
    assert by_sku["SKU-BREAD-LOAF"].match_method == "asn_missing"


def test_reconcile_overage_synthesizes_hold_discrepancy() -> None:
    catalog = _sample_catalog()
    asn = (ASNLine(sku_id="SKU-MILK-1L", expected_qty=5),)
    receiving = (
        ReceivingLogLine(
            line_id="REC-O1",
            raw_description="Organic Whole Milk 1L",
            scanned_qty=8,
        ),
        ReceivingLogLine(
            line_id="REC-O2",
            raw_description="Bleach Cleaner 2L",
            scanned_qty=2,
        ),
    )

    report = reconcile_receiving_asn_deterministic(
        order_id="ORD-REC-OVER",
        asn_lines=asn,
        receiving_lines=receiving,
        sku_catalog=catalog,
        occurred_at_utc=BASE_UTC,
    )

    assert report.has_discrepancy is True
    assert report.recommended_target_state == OrderState.HOLD_DISCREPANCY
    assert report.total_expected_qty == 5
    assert report.total_received_qty == 10
    assert report.total_variance_qty == 5

    by_sku = {line.sku_id: line for line in report.lines}
    assert by_sku["SKU-MILK-1L"].status == ReconciliationStatus.OVERAGE
    assert by_sku["SKU-MILK-1L"].variance_qty == 3
    assert by_sku["SKU-BLEACH-2L"].status == ReconciliationStatus.OVERAGE
    assert by_sku["SKU-BLEACH-2L"].expected_qty == 0
    assert by_sku["SKU-BLEACH-2L"].variance_qty == 2


def test_reconcile_unrecognized_item_synthesizes_hold_discrepancy() -> None:
    catalog = _sample_catalog()
    asn = (ASNLine(sku_id="SKU-MILK-1L", expected_qty=4),)
    receiving = (
        ReceivingLogLine(
            line_id="REC-U1",
            raw_description="Organic Whole Milk 1L",
            scanned_qty=4,
        ),
        ReceivingLogLine(
            line_id="REC-U2",
            raw_description="Mystery Titanium Sprocket X99",
            scanned_qty=3,
        ),
    )

    report = reconcile_receiving_asn_deterministic(
        order_id="ORD-REC-UNREC",
        asn_lines=asn,
        receiving_lines=receiving,
        sku_catalog=catalog,
        occurred_at_utc=BASE_UTC,
    )

    assert report.has_discrepancy is True
    assert report.recommended_target_state == OrderState.HOLD_DISCREPANCY
    assert report.unrecognized_count == 1
    assert report.total_expected_qty == 4
    assert report.total_received_qty == 7
    assert report.total_variance_qty == 3

    unrec = [
        line for line in report.lines if line.status == ReconciliationStatus.UNRECOGNIZED
    ]
    assert len(unrec) == 1
    assert unrec[0].sku_id is None
    assert unrec[0].expected_qty == 0
    assert unrec[0].received_qty == 3
    assert unrec[0].variance_qty == 3
    assert unrec[0].matched_line_ids == ("REC-U2",)
    assert unrec[0].match_method == "unmatched"


def test_reconcile_messy_typo_descriptions_resolved_deterministically() -> None:
    catalog = _sample_catalog()
    asn = (
        ASNLine(sku_id="SKU-MILK-1L", expected_qty=6),
        ASNLine(sku_id="SKU-BREAD-LOAF", expected_qty=3),
        ASNLine(sku_id="SKU-BLEACH-2L", expected_qty=2),
    )
    receiving = (
        ReceivingLogLine(
            line_id="REC-T1",
            raw_description="ORGNC WHOLE MLK (1L)!!",
            scanned_qty=6,
        ),
        ReceivingLogLine(
            line_id="REC-T2",
            raw_description="Loaf - Sourdough Bred",
            scanned_qty=3,
        ),
        ReceivingLogLine(
            line_id="REC-T3",
            raw_description="bleach_cleanr 2l",
            scanned_qty=2,
        ),
    )

    report = reconcile_receiving_asn_deterministic(
        order_id="ORD-REC-TYPO",
        asn_lines=asn,
        receiving_lines=receiving,
        sku_catalog=catalog,
        occurred_at_utc=BASE_UTC,
    )

    assert report.has_discrepancy is False
    assert report.recommended_target_state == OrderState.SLOTTED
    assert report.used_semantic_fallback is False
    assert all(line.status == ReconciliationStatus.MATCHED for line in report.lines)
    assert all(line.match_method == "token_levenshtein" for line in report.lines)

    # Empty ASN + empty receiving lines must fail closed to HOLD_DISCREPANCY
    empty_report = reconcile_receiving_asn_deterministic(
        order_id="ORD-REC-EMPTY",
        asn_lines=(),
        receiving_lines=(),
        sku_catalog=catalog,
        occurred_at_utc=BASE_UTC,
    )
    assert empty_report.has_discrepancy is True
    assert empty_report.recommended_target_state == OrderState.HOLD_DISCREPANCY


async def test_reconcile_ambiguous_line_unrecognized_without_client() -> None:
    ambiguous_catalog = (
        SKUSpec(
            sku_id="SKU-MILK-1L",
            name="Organic Whole Milk 1L",
            temp_zone=TempZone.CHILLED,
            cargo_class=WarehouseCargoClass.FOOD,
            unit_weight_kg=1.05,
            unit_volume_cm3=1050.0,
        ),
        SKUSpec(
            sku_id="SKU-MILK-2L",
            name="Organic Whole Milk 2L",
            temp_zone=TempZone.CHILLED,
            cargo_class=WarehouseCargoClass.FOOD,
            unit_weight_kg=2.1,
            unit_volume_cm3=2100.0,
        ),
    )
    asn = (ASNLine(sku_id="SKU-MILK-1L", expected_qty=4),)
    receiving = (
        ReceivingLogLine(
            line_id="REC-AMB-1",
            raw_description="Organic Whole Milk",
            scanned_qty=4,
        ),
    )

    report = await reconcile_receiving_asn(
        order_id="ORD-AMB-NONE",
        asn_lines=asn,
        receiving_lines=receiving,
        sku_catalog=ambiguous_catalog,
        proposal_client=None,
        occurred_at_utc=BASE_UTC,
    )

    assert report.has_discrepancy is True
    assert report.recommended_target_state == OrderState.HOLD_DISCREPANCY
    assert report.unrecognized_count == 1
    assert report.used_semantic_fallback is False


async def test_reconcile_async_semantic_fallback_repairs_and_audits_in_duckdb() -> None:
    ambiguous_catalog = (
        SKUSpec(
            sku_id="SKU-MILK-1L",
            name="Organic Whole Milk 1L",
            temp_zone=TempZone.CHILLED,
            cargo_class=WarehouseCargoClass.FOOD,
            unit_weight_kg=1.05,
            unit_volume_cm3=1050.0,
        ),
        SKUSpec(
            sku_id="SKU-MILK-2L",
            name="Organic Whole Milk 2L",
            temp_zone=TempZone.CHILLED,
            cargo_class=WarehouseCargoClass.FOOD,
            unit_weight_kg=2.1,
            unit_volume_cm3=2100.0,
        ),
    )
    asn = (ASNLine(sku_id="SKU-MILK-1L", expected_qty=6),)
    receiving = (
        ReceivingLogLine(
            line_id="REC-SEM-1",
            raw_description="Organic Whole Milk",
            scanned_qty=6,
        ),
    )

    bad_proposal = json.dumps(
        {
            "line_id": "REC-WRONG",
            "matched_sku_id": "SKU-BOGUS",
            "confidence": 0.40,
            "rationale": "Initial low-confidence guess.",
        }
    )
    repaired_proposal = json.dumps(
        {
            "line_id": "REC-SEM-1",
            "matched_sku_id": "SKU-MILK-1L",
            "confidence": 0.94,
            "rationale": "Matched 1L carton to ASN.",
        }
    )
    captured: list[dict[str, Any]] = []
    transport = _make_mock_transport(
        [_ollama_ok(bad_proposal), _ollama_ok(repaired_proposal)],
        captured,
    )
    config = CEGISConfig(max_iters=3, temperature=0.0)
    client = OllamaProposalClient(config=config, transport=transport)

    with DuckDBAuditStore(":memory:") as store:
        report = await reconcile_receiving_asn(
            order_id="ORD-SEM-OK",
            asn_lines=asn,
            receiving_lines=receiving,
            sku_catalog=ambiguous_catalog,
            proposal_client=client,
            audit_store=store,
            cegis_config=config,
            clock=_deterministic_clock(),
            occurred_at_utc=BASE_UTC,
        )

        assert report.has_discrepancy is False
        assert report.recommended_target_state == OrderState.SLOTTED
        assert report.used_semantic_fallback is True
        assert report.audit_trace_ids == ("recon-ORD-SEM-OK-REC-SEM-1",)
        assert len(report.lines) == 1
        assert report.lines[0].sku_id == "SKU-MILK-1L"
        assert report.lines[0].status == ReconciliationStatus.MATCHED
        assert report.lines[0].match_method == "semantic_cegis"
        assert report.lines[0].confidence == 0.94

        assert len(captured) == 2
        repair_prompt = captured[1]["prompt"]
        assert "Repair attempt 2:" in repair_prompt
        assert "LINE_ID_MISMATCH:REC-WRONG" in repair_prompt
        assert "UNKNOWN_SKU_ID:SKU-BOGUS" in repair_prompt
        assert "LOW_MATCH_CONFIDENCE" in repair_prompt

        rows = store.get_trace("recon-ORD-SEM-OK-REC-SEM-1")
        assert len(rows) == 2
        assert rows[0].node == PipelineNode.INBOUND_WAREHOUSE
        assert rows[0].iteration == 1
        assert rows[0].verdict == VerificationVerdict.UNSAT
        assert json.loads(rows[0].unsat_core_json) == [
            "LINE_ID_MISMATCH:REC-WRONG",
            "LOW_MATCH_CONFIDENCE",
            "UNKNOWN_SKU_ID:SKU-BOGUS",
        ]
        assert rows[1].iteration == 2
        assert rows[1].verdict == VerificationVerdict.SAT
        assert rows[1].unsat_core_json == "[]"


async def test_reconcile_async_semantic_null_and_exhaustion_stay_unrecognized() -> None:
    catalog = _sample_catalog()[:2]
    asn = (ASNLine(sku_id="SKU-MILK-1L", expected_qty=2),)
    receiving = (
        ReceivingLogLine(
            line_id="REC-N1",
            raw_description="Unlabeled Crate 77",
            scanned_qty=2,
        ),
    )

    # Case 1: LLM explicitly returns matched_sku_id=None (verified SAT as unmatchable)
    null_resp = json.dumps(
        {
            "line_id": "REC-N1",
            "matched_sku_id": None,
            "confidence": 0.25,
            "rationale": "No catalog SKU matches.",
        }
    )
    captured_null: list[dict[str, Any]] = []
    client_null = OllamaProposalClient(
        config=CEGISConfig(max_iters=2),
        transport=_make_mock_transport([_ollama_ok(null_resp)], captured_null),
    )
    with DuckDBAuditStore(":memory:") as store_null:
        report_null = await reconcile_receiving_asn(
            order_id="ORD-SEM-NULL",
            asn_lines=asn,
            receiving_lines=receiving,
            sku_catalog=catalog,
            proposal_client=client_null,
            audit_store=store_null,
            cegis_config=CEGISConfig(max_iters=2),
            clock=_deterministic_clock(),
            occurred_at_utc=BASE_UTC,
        )
        assert report_null.has_discrepancy is True
        assert report_null.recommended_target_state == OrderState.HOLD_DISCREPANCY
        assert report_null.unrecognized_count == 1
        assert report_null.used_semantic_fallback is True
        assert store_null.count() == 1

    # Case 2: LLM exhausts retries with hallucinated SKU -> fail-closed UNRECOGNIZED
    hallucinated = json.dumps(
        {
            "line_id": "REC-N1",
            "matched_sku_id": "SKU-NO-SUCH",
            "confidence": 0.99,
            "rationale": "Hallucinated.",
        }
    )
    captured_fail: list[dict[str, Any]] = []
    client_fail = OllamaProposalClient(
        config=CEGISConfig(max_iters=2),
        transport=_make_mock_transport(
            [_ollama_ok(hallucinated), _ollama_ok(hallucinated)],
            captured_fail,
        ),
    )
    with DuckDBAuditStore(":memory:") as store_fail:
        report_fail = await reconcile_receiving_asn(
            order_id="ORD-SEM-FAIL",
            asn_lines=asn,
            receiving_lines=receiving,
            sku_catalog=catalog,
            proposal_client=client_fail,
            audit_store=store_fail,
            cegis_config=CEGISConfig(max_iters=2),
            clock=_deterministic_clock(),
            occurred_at_utc=BASE_UTC,
        )
        assert report_fail.has_discrepancy is True
        assert report_fail.recommended_target_state == OrderState.HOLD_DISCREPANCY
        assert report_fail.unrecognized_count == 1
        rows = store_fail.get_trace("recon-ORD-SEM-FAIL-REC-N1")
        assert len(rows) == 2
        assert all(row.verdict == VerificationVerdict.UNSAT for row in rows)


def test_reconcile_integration_with_order_lifecycle_fsm() -> None:
    catalog = _sample_catalog()[:2]
    asn = (ASNLine(sku_id="SKU-MILK-1L", expected_qty=5),)

    # Happy path: CREATED -> ASN_RECEIVED -> SLOTTED
    snap_created = OrderLifecycleFSM.create_snapshot("ORD-FSM-OK")
    asn_evt = OrderEvent(
        event_id="EVT-ASN-1",
        order_id="ORD-FSM-OK",
        target_state=OrderState.ASN_RECEIVED,
        occurred_at_utc=BASE_UTC,
        source="knuspr_asn",
    )
    snap_asn = OrderLifecycleFSM.apply(snap_created, asn_evt).snapshot
    assert snap_asn.state == OrderState.ASN_RECEIVED

    matched_report = reconcile_receiving_asn_deterministic(
        order_id="ORD-FSM-OK",
        asn_lines=asn,
        receiving_lines=(
            ReceivingLogLine(
                line_id="REC-F1",
                raw_description="Organic Whole Milk 1L",
                scanned_qty=5,
            ),
        ),
        sku_catalog=catalog,
        occurred_at_utc=BASE_UTC + timedelta(minutes=1),
    )
    slotted_res = apply_reconciliation_event(snap_asn, matched_report)
    assert slotted_res.applied is True
    assert slotted_res.deduplicated is False
    assert slotted_res.previous_state == OrderState.ASN_RECEIVED
    assert slotted_res.current_state == OrderState.SLOTTED
    assert slotted_res.snapshot.state == OrderState.SLOTTED

    # Re-applying the synthesized event is idempotent
    dup_res = apply_reconciliation_event(slotted_res.snapshot, matched_report)
    assert dup_res.applied is False
    assert dup_res.deduplicated is True
    assert dup_res.current_state == OrderState.SLOTTED

    # Discrepancy path: ASN_RECEIVED -> HOLD_DISCREPANCY
    snap_hold = OrderLifecycleFSM.create_snapshot(
        "ORD-FSM-HOLD",
        initial_state=OrderState.ASN_RECEIVED,
    )
    short_report = reconcile_receiving_asn_deterministic(
        order_id="ORD-FSM-HOLD",
        asn_lines=asn,
        receiving_lines=(
            ReceivingLogLine(
                line_id="REC-F2",
                raw_description="Organic Whole Milk 1L",
                scanned_qty=3,
            ),
        ),
        sku_catalog=catalog,
        occurred_at_utc=BASE_UTC + timedelta(minutes=2),
    )
    hold_res = apply_reconciliation_event(snap_hold, short_report)
    assert hold_res.applied is True
    assert hold_res.previous_state == OrderState.ASN_RECEIVED
    assert hold_res.current_state == OrderState.HOLD_DISCREPANCY

    # Illegal transition if applied from CREATED instead of ASN_RECEIVED
    with pytest.raises(FSMTransitionError) as exc_info:
        apply_reconciliation_event(snap_created, matched_report)
    assert exc_info.value.code == FSMErrorCode.ILLEGAL_TRANSITION


def test_reconciliation_validation_and_model_invariants() -> None:
    catalog = _sample_catalog()[:1]
    with pytest.raises(ValueError, match="sku_catalog must not be empty"):
        reconcile_receiving_asn_deterministic(
            order_id="ORD-ERR-1",
            asn_lines=(),
            receiving_lines=(),
            sku_catalog=(),
        )
    with pytest.raises(ValueError, match="Duplicate sku_id"):
        reconcile_receiving_asn_deterministic(
            order_id="ORD-ERR-2",
            asn_lines=(),
            receiving_lines=(),
            sku_catalog=(catalog[0], catalog[0]),
        )
    with pytest.raises(ValueError, match="ASN references unknown sku_id"):
        reconcile_receiving_asn_deterministic(
            order_id="ORD-ERR-3",
            asn_lines=(ASNLine(sku_id="SKU-MISSING", expected_qty=1),),
            receiving_lines=(),
            sku_catalog=catalog,
        )

    # Line invariants
    with pytest.raises(ValidationError):
        ReconciliationLineResult(
            sku_id="SKU-MILK-1L",
            expected_qty=5,
            received_qty=4,
            variance_qty=0,
            status=ReconciliationStatus.MATCHED,
            confidence=1.0,
        )
    with pytest.raises(ValidationError):
        ReconciliationLineResult(
            sku_id="SKU-MILK-1L",
            expected_qty=0,
            received_qty=2,
            variance_qty=2,
            status=ReconciliationStatus.UNRECOGNIZED,
            confidence=0.2,
        )
    with pytest.raises(ValidationError):
        ReconciliationLineResult(
            sku_id="SKU-MILK-1L",
            expected_qty=5,
            received_qty=5,
            variance_qty=0,
            status=ReconciliationStatus.SHORTAGE,
            confidence=1.0,
        )

    # Report invariants
    evt = OrderEvent(
        event_id="EVT-BAD-1",
        order_id="ORD-BAD",
        target_state=OrderState.SLOTTED,
        occurred_at_utc=BASE_UTC,
        source="test",
    )
    with pytest.raises(ValidationError):
        ReconciliationReport(
            order_id="ORD-BAD",
            lines=(),
            has_discrepancy=True,
            recommended_target_state=OrderState.SLOTTED,
            synthesized_event=evt,
            total_expected_qty=0,
            total_received_qty=0,
            total_variance_qty=0,
            unrecognized_count=0,
        )


# ---------------------------------------------------------------------------
# FEAT-004: Z3 SMT Warehouse Slotting Gate
# ---------------------------------------------------------------------------


def test_verify_slotting_z3_valid_assignment_and_bin_utilization() -> None:
    skus = (
        SKUSpec(
            sku_id="SKU-FOOD-DRY",
            name="Dry Pasta 1kg",
            temp_zone=TempZone.DRY,
            cargo_class=WarehouseCargoClass.FOOD,
            unit_weight_kg=1.0,
            unit_volume_cm3=1200.0,
            co_occurrence_group="GRP-MEAL",
        ),
        SKUSpec(
            sku_id="SKU-FRAG-DRY",
            name="Glass Olive Oil",
            temp_zone=TempZone.DRY,
            cargo_class=WarehouseCargoClass.FRAGILE,
            unit_weight_kg=0.75,
            unit_volume_cm3=700.0,
            fragile=True,
            co_occurrence_group="GRP-MEAL",
        ),
        SKUSpec(
            sku_id="SKU-BOUNDARY-10KG",
            name="Dense Rice Pack 10kg",
            temp_zone=TempZone.DRY,
            cargo_class=WarehouseCargoClass.GENERAL,
            unit_weight_kg=HEAVY_ITEM_THRESHOLD_KG,
            unit_volume_cm3=8000.0,
        ),
        SKUSpec(
            sku_id="SKU-CHEM-DRY",
            name="Industrial Detergents",
            temp_zone=TempZone.DRY,
            cargo_class=WarehouseCargoClass.CHEMICAL,
            unit_weight_kg=2.5,
            unit_volume_cm3=2500.0,
        ),
        SKUSpec(
            sku_id="SKU-CHILL-MILK",
            name="Fresh Milk 1L",
            temp_zone=TempZone.CHILLED,
            cargo_class=WarehouseCargoClass.FOOD,
            unit_weight_kg=1.0,
            unit_volume_cm3=1000.0,
        ),
        SKUSpec(
            sku_id="SKU-FRZ-PEAS",
            name="Frozen Green Peas",
            temp_zone=TempZone.FROZEN,
            cargo_class=WarehouseCargoClass.FOOD,
            unit_weight_kg=0.5,
            unit_volume_cm3=600.0,
        ),
    )
    bins = (
        WarehouseBin(
            bin_id="BIN-DRY-1",
            aisle=1,
            bay=1,
            temp_zone=TempZone.DRY,
            max_weight_kg=20.0,
            max_volume_cm3=20000.0,
            allow_fragile=True,
            current_weight_kg=2.0,
            current_volume_cm3=1000.0,
        ),
        WarehouseBin(
            bin_id="BIN-DRY-2",
            aisle=1,
            bay=2,
            temp_zone=TempZone.DRY,
            max_weight_kg=15.0,
            max_volume_cm3=15000.0,
            allow_fragile=True,
        ),
        WarehouseBin(
            bin_id="BIN-DRY-CHEM",
            aisle=2,
            bay=1,
            temp_zone=TempZone.DRY,
            max_weight_kg=10.0,
            max_volume_cm3=10000.0,
            allow_fragile=False,
            current_weight_kg=5.0,
            current_volume_cm3=5000.0,
        ),
        WarehouseBin(
            bin_id="BIN-CHILL-1",
            aisle=1,
            bay=3,
            temp_zone=TempZone.CHILLED,
            max_weight_kg=10.0,
            max_volume_cm3=10000.0,
        ),
        WarehouseBin(
            bin_id="BIN-FRZ-1",
            aisle=1,
            bay=4,
            temp_zone=TempZone.FROZEN,
            max_weight_kg=10.0,
            max_volume_cm3=10000.0,
        ),
    )
    # BIN-DRY-CHEM reaches exact cap: 5.0 + 2*2.5 = 10.0 kg, 5000 + 2*2500 = 10000 cm3
    # BIN-DRY-2 co-locates fragile + exact 10.0 kg non-heavy SKU (boundary <= 10.0 kg)
    proposal = SlottingProposal(
        assignments=(
            BinAssignment(sku_id="SKU-FOOD-DRY", bin_id="BIN-DRY-1", quantity=3),
            BinAssignment(sku_id="SKU-FRAG-DRY", bin_id="BIN-DRY-2", quantity=2),
            BinAssignment(sku_id="SKU-BOUNDARY-10KG", bin_id="BIN-DRY-2", quantity=1),
            BinAssignment(sku_id="SKU-CHEM-DRY", bin_id="BIN-DRY-CHEM", quantity=2),
            BinAssignment(sku_id="SKU-CHILL-MILK", bin_id="BIN-CHILL-1", quantity=4),
            BinAssignment(sku_id="SKU-FRZ-PEAS", bin_id="BIN-FRZ-1", quantity=2),
        )
    )
    quantities = {
        "SKU-FOOD-DRY": 3,
        "SKU-FRAG-DRY": 2,
        "SKU-BOUNDARY-10KG": 1,
        "SKU-CHEM-DRY": 2,
        "SKU-CHILL-MILK": 4,
        "SKU-FRZ-PEAS": 2,
    }

    verdict = verify_slotting_z3(skus, bins, proposal, quantities=quantities)
    assert verdict.verdict == VerificationVerdict.SAT
    assert verdict.unsat_core == ()
    assert verdict.to_symbolic_check_result().verdict == VerificationVerdict.SAT
    assert verdict.co_occurrence_adjacent_pairs == 1
    # Distances: A1B1=0, A1B2=1 (x2), A2B1=10, A1B3=2, A1B4=3 => 0+1+1+10+2+3 = 17.0
    assert verdict.total_aisle_distance == 17.0

    util = {u.bin_id: u for u in verdict.bin_utilizations}
    assert util["BIN-DRY-1"].used_weight_kg == 5.0
    assert util["BIN-DRY-1"].used_volume_cm3 == 4600.0
    assert util["BIN-DRY-1"].assigned_sku_ids == ("SKU-FOOD-DRY",)

    assert util["BIN-DRY-2"].used_weight_kg == 11.5
    assert util["BIN-DRY-2"].used_volume_cm3 == 9400.0
    assert util["BIN-DRY-2"].assigned_sku_ids == ("SKU-BOUNDARY-10KG", "SKU-FRAG-DRY")

    assert util["BIN-DRY-CHEM"].used_weight_kg == 10.0
    assert util["BIN-DRY-CHEM"].used_volume_cm3 == 10000.0
    assert util["BIN-CHILL-1"].used_weight_kg == 4.0
    assert util["BIN-FRZ-1"].used_weight_kg == 1.0


def test_verify_slotting_z3_invariant_1_structural_assignment_errors() -> None:
    sku_a = SKUSpec(
        sku_id="SKU-A",
        name="Item A",
        unit_weight_kg=1.0,
        unit_volume_cm3=100.0,
    )
    sku_b = SKUSpec(
        sku_id="SKU-B",
        name="Item B",
        unit_weight_kg=1.0,
        unit_volume_cm3=100.0,
    )
    bin_1 = WarehouseBin(
        bin_id="BIN-1",
        aisle=1,
        bay=1,
        max_weight_kg=20.0,
        max_volume_cm3=2000.0,
    )
    bin_2 = WarehouseBin(
        bin_id="BIN-2",
        aisle=1,
        bay=2,
        max_weight_kg=20.0,
        max_volume_cm3=2000.0,
    )

    # (a1) Missing SKU assignment
    missing_prop = SlottingProposal(
        assignments=(BinAssignment(sku_id="SKU-A", bin_id="BIN-1", quantity=1),)
    )
    v_missing = verify_slotting_z3((sku_a, sku_b), (bin_1, bin_2), missing_prop)
    assert v_missing.verdict == VerificationVerdict.UNSAT
    assert "EXACTLY_ONE_BIN:SKU-B" in v_missing.unsat_core

    # (a2) Duplicate SKU assignment across two bins
    dup_split = SlottingProposal(
        assignments=(
            BinAssignment(sku_id="SKU-A", bin_id="BIN-1", quantity=1),
            BinAssignment(sku_id="SKU-A", bin_id="BIN-2", quantity=1),
            BinAssignment(sku_id="SKU-B", bin_id="BIN-2", quantity=1),
        )
    )
    v_dup_split = verify_slotting_z3((sku_a, sku_b), (bin_1, bin_2), dup_split)
    assert v_dup_split.verdict == VerificationVerdict.UNSAT
    assert "DUPLICATE_SKU_ASSIGNMENT:SKU-A" in v_dup_split.unsat_core
    assert "EXACTLY_ONE_BIN:SKU-A" in v_dup_split.unsat_core

    # (a3) Duplicate SKU assignment to the same bin
    dup_same = SlottingProposal(
        assignments=(
            BinAssignment(sku_id="SKU-A", bin_id="BIN-1", quantity=1),
            BinAssignment(sku_id="SKU-A", bin_id="BIN-1", quantity=1),
            BinAssignment(sku_id="SKU-B", bin_id="BIN-2", quantity=1),
        )
    )
    v_dup_same = verify_slotting_z3((sku_a, sku_b), (bin_1, bin_2), dup_same)
    assert v_dup_same.verdict == VerificationVerdict.UNSAT
    assert "DUPLICATE_SKU_ASSIGNMENT:SKU-A" in v_dup_same.unsat_core

    # (a4) Non-existent bin and unknown SKU
    bad_refs = SlottingProposal(
        assignments=(
            BinAssignment(sku_id="SKU-A", bin_id="BIN-GHOST", quantity=1),
            BinAssignment(sku_id="SKU-B", bin_id="BIN-1", quantity=1),
            BinAssignment(sku_id="SKU-GHOST", bin_id="BIN-1", quantity=1),
        )
    )
    v_bad_refs = verify_slotting_z3((sku_a, sku_b), (bin_1, bin_2), bad_refs)
    assert v_bad_refs.verdict == VerificationVerdict.UNSAT
    assert "UNKNOWN_BIN:SKU-A:BIN-GHOST" in v_bad_refs.unsat_core
    assert "EXACTLY_ONE_BIN:SKU-A" in v_bad_refs.unsat_core
    assert "UNKNOWN_SKU:SKU-GHOST" in v_bad_refs.unsat_core

    # (a5) Quantity mismatch when explicit quantities are required
    qty_prop = SlottingProposal(
        assignments=(
            BinAssignment(sku_id="SKU-A", bin_id="BIN-1", quantity=1),
            BinAssignment(sku_id="SKU-B", bin_id="BIN-2", quantity=1),
        )
    )
    v_qty = verify_slotting_z3(
        (sku_a, sku_b),
        (bin_1, bin_2),
        qty_prop,
        quantities={"SKU-A": 3, "SKU-B": 1},
    )
    assert v_qty.verdict == VerificationVerdict.UNSAT
    assert "QUANTITY_MISMATCH:SKU-A" in v_qty.unsat_core


@pytest.mark.parametrize(
    ("sku_zone", "bin_zone"),
    [
        (TempZone.CHILLED, TempZone.DRY),
        (TempZone.FROZEN, TempZone.DRY),
        (TempZone.FROZEN, TempZone.CHILLED),
        (TempZone.DRY, TempZone.FROZEN),
    ],
)
def test_verify_slotting_z3_invariant_2_thermal_zone_mismatch(
    sku_zone: TempZone,
    bin_zone: TempZone,
) -> None:
    sku = SKUSpec(
        sku_id="SKU-THERM",
        name="Thermal Sensitive Item",
        temp_zone=sku_zone,
        unit_weight_kg=1.0,
        unit_volume_cm3=500.0,
    )
    bin_obj = WarehouseBin(
        bin_id="BIN-THERM",
        aisle=1,
        bay=1,
        temp_zone=bin_zone,
        max_weight_kg=50.0,
        max_volume_cm3=50000.0,
    )
    proposal = SlottingProposal(
        assignments=(BinAssignment(sku_id="SKU-THERM", bin_id="BIN-THERM", quantity=1),)
    )

    verdict = verify_slotting_z3((sku,), (bin_obj,), proposal)
    assert verdict.verdict == VerificationVerdict.UNSAT
    assert verdict.unsat_core == ("TEMP_ZONE_MISMATCH:SKU-THERM:BIN-THERM",)
    sym = verdict.to_symbolic_check_result()
    assert sym.verdict == VerificationVerdict.UNSAT
    assert sym.unsat_core == verdict.unsat_core


def test_verify_slotting_z3_invariant_3_weight_and_volume_overflow() -> None:
    sku_1 = SKUSpec(
        sku_id="SKU-W1",
        name="Box One",
        unit_weight_kg=4.5,
        unit_volume_cm3=4000.0,
    )
    sku_2 = SKUSpec(
        sku_id="SKU-W2",
        name="Box Two",
        unit_weight_kg=3.51,
        unit_volume_cm3=3000.0,
    )
    # Pre-existing 2.0 kg + 4.5 + 3.51 = 10.01 kg > 10.0 kg
    weight_bin = WarehouseBin(
        bin_id="BIN-CAP-W",
        aisle=1,
        bay=1,
        max_weight_kg=10.0,
        max_volume_cm3=20000.0,
        current_weight_kg=2.0,
    )
    prop_w = SlottingProposal(
        assignments=(
            BinAssignment(sku_id="SKU-W1", bin_id="BIN-CAP-W", quantity=1),
            BinAssignment(sku_id="SKU-W2", bin_id="BIN-CAP-W", quantity=1),
        )
    )
    v_weight = verify_slotting_z3((sku_1, sku_2), (weight_bin,), prop_w)
    assert v_weight.verdict == VerificationVerdict.UNSAT
    assert v_weight.unsat_core == ("WEIGHT_CAP_EXCEEDED:BIN-CAP-W",)

    # Volume overflow: 3001 + 4000 + 3000 = 10001 > 10000 cm3
    vol_bin = WarehouseBin(
        bin_id="BIN-CAP-V",
        aisle=1,
        bay=1,
        max_weight_kg=50.0,
        max_volume_cm3=10000.0,
        current_volume_cm3=3001.0,
    )
    prop_v = SlottingProposal(
        assignments=(
            BinAssignment(sku_id="SKU-W1", bin_id="BIN-CAP-V", quantity=1),
            BinAssignment(sku_id="SKU-W2", bin_id="BIN-CAP-V", quantity=1),
        )
    )
    v_vol = verify_slotting_z3((sku_1, sku_2), (vol_bin,), prop_v)
    assert v_vol.verdict == VerificationVerdict.UNSAT
    assert v_vol.unsat_core == ("VOLUME_CAP_EXCEEDED:BIN-CAP-V",)

    # Simultaneous weight and volume overflow
    tiny_bin = WarehouseBin(
        bin_id="BIN-TINY",
        aisle=1,
        bay=1,
        max_weight_kg=5.0,
        max_volume_cm3=5000.0,
    )
    prop_both = SlottingProposal(
        assignments=(
            BinAssignment(sku_id="SKU-W1", bin_id="BIN-TINY", quantity=1),
            BinAssignment(sku_id="SKU-W2", bin_id="BIN-TINY", quantity=1),
        )
    )
    v_both = verify_slotting_z3((sku_1, sku_2), (tiny_bin,), prop_both)
    assert v_both.verdict == VerificationVerdict.UNSAT
    assert set(v_both.unsat_core) == {
        "WEIGHT_CAP_EXCEEDED:BIN-TINY",
        "VOLUME_CAP_EXCEEDED:BIN-TINY",
    }


@pytest.mark.parametrize(
    ("danger_class", "food_class"),
    [
        (WarehouseCargoClass.CHEMICAL, WarehouseCargoClass.FOOD),
        (WarehouseCargoClass.HAZMAT, WarehouseCargoClass.FOOD),
        (CargoClass.CHEMICAL, CargoClass.FOOD),
    ],
)
def test_verify_slotting_z3_invariant_4_chemical_hazmat_food_segregation(
    danger_class: CargoClass | WarehouseCargoClass,
    food_class: CargoClass | WarehouseCargoClass,
) -> None:
    chem_sku = SKUSpec(
        sku_id="SKU-DANGER",
        name="Solvent Bottle",
        cargo_class=danger_class,
        unit_weight_kg=2.0,
        unit_volume_cm3=1000.0,
    )
    food_sku = SKUSpec(
        sku_id="SKU-FOOD",
        name="Whole Grain Cereal",
        cargo_class=food_class,
        unit_weight_kg=1.0,
        unit_volume_cm3=1500.0,
    )
    shared_bin = WarehouseBin(
        bin_id="BIN-SHARED",
        aisle=1,
        bay=1,
        max_weight_kg=50.0,
        max_volume_cm3=50000.0,
    )
    proposal = SlottingProposal(
        assignments=(
            BinAssignment(sku_id="SKU-DANGER", bin_id="BIN-SHARED", quantity=1),
            BinAssignment(sku_id="SKU-FOOD", bin_id="BIN-SHARED", quantity=1),
        )
    )

    verdict = verify_slotting_z3((chem_sku, food_sku), (shared_bin,), proposal)
    assert verdict.verdict == VerificationVerdict.UNSAT
    assert verdict.unsat_core == ("SEGREGATION_CHEM_FOOD:BIN-SHARED:SKU-DANGER:SKU-FOOD",)


def test_verify_slotting_z3_invariant_5_fragile_protection() -> None:
    fragile_flag = SKUSpec(
        sku_id="SKU-GLASS",
        name="Glass Bottle",
        unit_weight_kg=1.0,
        unit_volume_cm3=500.0,
        fragile=True,
    )
    fragile_cls = SKUSpec(
        sku_id="SKU-PORCELAIN",
        name="Porcelain Bowl",
        cargo_class=WarehouseCargoClass.FRAGILE,
        unit_weight_kg=0.8,
        unit_volume_cm3=600.0,
    )
    heavy_by_wt = SKUSpec(
        sku_id="SKU-HEAVY-WT",
        name="Cast Iron Weight",
        unit_weight_kg=10.01,
        unit_volume_cm3=2000.0,
    )
    heavy_by_cls = SKUSpec(
        sku_id="SKU-HEAVY-CLS",
        name="Dense Lead Brick",
        cargo_class=WarehouseCargoClass.HEAVY,
        unit_weight_kg=4.0,
        unit_volume_cm3=800.0,
    )
    no_frag_bin = WarehouseBin(
        bin_id="BIN-NOFRAG",
        aisle=1,
        bay=1,
        max_weight_kg=50.0,
        max_volume_cm3=50000.0,
        allow_fragile=False,
    )
    frag_bin = WarehouseBin(
        bin_id="BIN-FRAGOK",
        aisle=1,
        bay=2,
        max_weight_kg=50.0,
        max_volume_cm3=50000.0,
        allow_fragile=True,
    )

    # (e1) Fragile flag placed in allow_fragile=False bin
    v_forbid_flag = verify_slotting_z3(
        (fragile_flag,),
        (no_frag_bin,),
        SlottingProposal(
            assignments=(BinAssignment(sku_id="SKU-GLASS", bin_id="BIN-NOFRAG"),)
        ),
    )
    assert v_forbid_flag.verdict == VerificationVerdict.UNSAT
    assert v_forbid_flag.unsat_core == ("FRAGILE_BIN_FORBIDDEN:SKU-GLASS:BIN-NOFRAG",)

    # (e2) FRAGILE cargo class placed in allow_fragile=False bin
    v_forbid_cls = verify_slotting_z3(
        (fragile_cls,),
        (no_frag_bin,),
        SlottingProposal(
            assignments=(BinAssignment(sku_id="SKU-PORCELAIN", bin_id="BIN-NOFRAG"),)
        ),
    )
    assert v_forbid_cls.verdict == VerificationVerdict.UNSAT
    assert v_forbid_cls.unsat_core == (
        "FRAGILE_BIN_FORBIDDEN:SKU-PORCELAIN:BIN-NOFRAG",
    )

    # (e3) Fragile co-located with > 10.0 kg SKU
    v_heavy_wt = verify_slotting_z3(
        (fragile_flag, heavy_by_wt),
        (frag_bin,),
        SlottingProposal(
            assignments=(
                BinAssignment(sku_id="SKU-GLASS", bin_id="BIN-FRAGOK"),
                BinAssignment(sku_id="SKU-HEAVY-WT", bin_id="BIN-FRAGOK"),
            )
        ),
    )
    assert v_heavy_wt.verdict == VerificationVerdict.UNSAT
    assert v_heavy_wt.unsat_core == (
        "SEGREGATION_HEAVY_FRAGILE:BIN-FRAGOK:SKU-GLASS:SKU-HEAVY-WT",
    )

    # (e4) Fragile co-located with HEAVY cargo class SKU (<= 10 kg)
    v_heavy_cls = verify_slotting_z3(
        (fragile_cls, heavy_by_cls),
        (frag_bin,),
        SlottingProposal(
            assignments=(
                BinAssignment(sku_id="SKU-PORCELAIN", bin_id="BIN-FRAGOK"),
                BinAssignment(sku_id="SKU-HEAVY-CLS", bin_id="BIN-FRAGOK"),
            )
        ),
    )
    assert v_heavy_cls.verdict == VerificationVerdict.UNSAT
    assert v_heavy_cls.unsat_core == (
        "SEGREGATION_HEAVY_FRAGILE:BIN-FRAGOK:SKU-PORCELAIN:SKU-HEAVY-CLS",
    )

    # (e5) Single SKU that is both fragile and > 10 kg alone does not self-conflict
    heavy_fragile_self = SKUSpec(
        sku_id="SKU-TV-GLASS",
        name="Large Glass Display",
        unit_weight_kg=12.5,
        unit_volume_cm3=9000.0,
        fragile=True,
    )
    v_self = verify_slotting_z3(
        (heavy_fragile_self,),
        (frag_bin,),
        SlottingProposal(
            assignments=(BinAssignment(sku_id="SKU-TV-GLASS", bin_id="BIN-FRAGOK"),)
        ),
    )
    assert v_self.verdict == VerificationVerdict.SAT
    assert v_self.unsat_core == ()


def test_synthesize_optimal_slotting_aisle_distance_and_determinism() -> None:
    skus = _sample_catalog()
    bins = _sample_bins()

    res_a = synthesize_optimal_slotting(skus, bins)
    res_b = synthesize_optimal_slotting(tuple(reversed(skus)), tuple(reversed(bins)))

    assert res_a.verdict == VerificationVerdict.SAT
    assert res_a.proposal is not None
    assert res_a.slotting_verdict is not None
    assert res_a.unsat_core == ()
    assert res_a.proposal == res_b.proposal
    assert res_a.slotting_verdict == res_b.slotting_verdict

    # Independent cross-verification via verify_slotting_z3
    cross = verify_slotting_z3(skus, bins, res_a.proposal)
    assert cross == res_a.slotting_verdict
    assert cross.verdict == VerificationVerdict.SAT

    assigned = {a.sku_id: a.bin_id for a in res_a.proposal.assignments}
    assert assigned["SKU-MILK-1L"] == "BIN-CHILL-A1"
    assert assigned["SKU-BERRY-FRZ"] == "BIN-FRZ-A1"
    # Chemical must never share a bin with Food
    assert assigned["SKU-BLEACH-2L"] != assigned["SKU-BREAD-LOAF"]
    # Fragile glass jar must never share a bin with 15kg heavy flour sack
    assert assigned["SKU-GLASS-JAR"] != assigned["SKU-FLOUR-BAG"]
    # Fragile glass jar must be in allow_fragile=True bin
    bin_by_id = {b.bin_id: b for b in bins}
    assert bin_by_id[assigned["SKU-GLASS-JAR"]].allow_fragile is True


def test_synthesize_optimal_slotting_co_occurrence_adjacency() -> None:
    # Two co-occurring SKUs that cannot share one bin (chemical vs food or cap=10kg)
    # Bins: A1B1 (dist=0), A1B5 (dist=4), A2B1 (dist=10), A2B2 (dist=11)
    # Without adjacency, A1B1 + A1B5 gives dist=4; with co_occurrence_penalty=10,
    # non-adjacent adds 100+4=104 vs A2B1 + A2B2 dist=21+1=22 => picks A2B1 & A2B2.
    sku_1 = SKUSpec(
        sku_id="SKU-CO-1",
        name="Coffee Beans 6kg",
        cargo_class=WarehouseCargoClass.FOOD,
        unit_weight_kg=6.0,
        unit_volume_cm3=4000.0,
        co_occurrence_group="GRP-COFFEE",
    )
    sku_2 = SKUSpec(
        sku_id="SKU-CO-2",
        name="Coffee Filters 6kg",
        cargo_class=WarehouseCargoClass.GENERAL,
        unit_weight_kg=6.0,
        unit_volume_cm3=4000.0,
        co_occurrence_group="GRP-COFFEE",
    )
    bins = (
        WarehouseBin(
            bin_id="BIN-A1B1",
            aisle=1,
            bay=1,
            max_weight_kg=8.0,
            max_volume_cm3=10000.0,
        ),
        WarehouseBin(
            bin_id="BIN-A1B5",
            aisle=1,
            bay=5,
            max_weight_kg=8.0,
            max_volume_cm3=10000.0,
        ),
        WarehouseBin(
            bin_id="BIN-A2B1",
            aisle=2,
            bay=1,
            max_weight_kg=8.0,
            max_volume_cm3=10000.0,
        ),
        WarehouseBin(
            bin_id="BIN-A2B2",
            aisle=2,
            bay=2,
            max_weight_kg=8.0,
            max_volume_cm3=10000.0,
        ),
    )

    synth = synthesize_optimal_slotting((sku_1, sku_2), bins)
    assert synth.verdict == VerificationVerdict.SAT
    assert synth.proposal is not None
    assert synth.slotting_verdict is not None
    assert synth.slotting_verdict.co_occurrence_adjacent_pairs == 1
    chosen_bins = {a.bin_id for a in synth.proposal.assignments}
    assert chosen_bins == {"BIN-A2B1", "BIN-A2B2"}

    cross = verify_slotting_z3((sku_1, sku_2), bins, synth.proposal)
    assert cross.verdict == VerificationVerdict.SAT
    assert cross.co_occurrence_adjacent_pairs == 1


def test_synthesize_optimal_slotting_globally_infeasible_emits_unsat_core() -> None:
    dry_bin = WarehouseBin(
        bin_id="BIN-DRY-ONLY",
        aisle=1,
        bay=1,
        temp_zone=TempZone.DRY,
        max_weight_kg=25.0,
        max_volume_cm3=25000.0,
        allow_fragile=True,
    )
    no_frag_bin = WarehouseBin(
        bin_id="BIN-NOFRAG-ONLY",
        aisle=1,
        bay=1,
        temp_zone=TempZone.DRY,
        max_weight_kg=25.0,
        max_volume_cm3=25000.0,
        allow_fragile=False,
    )

    # 1. Thermal infeasibility (frozen SKU, only dry bin)
    frz_sku = SKUSpec(
        sku_id="SKU-FRZ-ONLY",
        name="Ice Cream",
        temp_zone=TempZone.FROZEN,
        unit_weight_kg=1.0,
        unit_volume_cm3=500.0,
    )
    res_therm = synthesize_optimal_slotting((frz_sku,), (dry_bin,))
    assert res_therm.verdict == VerificationVerdict.UNSAT
    assert res_therm.proposal is None
    assert res_therm.slotting_verdict is None
    assert "TEMP_ZONE_COMPAT:SKU-FRZ-ONLY" in res_therm.unsat_core

    # 2. Chemical + Food with only 1 bin
    chem_sku = SKUSpec(
        sku_id="SKU-CHEM",
        name="Acid Cleaner",
        cargo_class=WarehouseCargoClass.CHEMICAL,
        unit_weight_kg=2.0,
        unit_volume_cm3=1000.0,
    )
    food_sku = SKUSpec(
        sku_id="SKU-FOOD",
        name="Organic Oats",
        cargo_class=WarehouseCargoClass.FOOD,
        unit_weight_kg=1.0,
        unit_volume_cm3=1000.0,
    )
    res_chem = synthesize_optimal_slotting((chem_sku, food_sku), (dry_bin,))
    assert res_chem.verdict == VerificationVerdict.UNSAT
    assert res_chem.proposal is None
    assert "SEGREGATION_CHEM_FOOD" in res_chem.unsat_core

    # 3. Fragile + Heavy with only 1 bin
    frag_sku = SKUSpec(
        sku_id="SKU-FRAG",
        name="Wine Glass",
        unit_weight_kg=0.5,
        unit_volume_cm3=500.0,
        fragile=True,
    )
    heavy_sku = SKUSpec(
        sku_id="SKU-HEAVY",
        name="Kettlebell 16kg",
        unit_weight_kg=16.0,
        unit_volume_cm3=4000.0,
    )
    res_hf = synthesize_optimal_slotting((frag_sku, heavy_sku), (dry_bin,))
    assert res_hf.verdict == VerificationVerdict.UNSAT
    assert "SEGREGATION_HEAVY_FRAGILE" in res_hf.unsat_core

    # 4. Weight cap exceeded globally
    huge_sku = SKUSpec(
        sku_id="SKU-HUGE",
        name="Industrial Pallet",
        unit_weight_kg=30.0,
        unit_volume_cm3=1000.0,
    )
    res_wt = synthesize_optimal_slotting((huge_sku,), (dry_bin,))
    assert res_wt.verdict == VerificationVerdict.UNSAT
    assert "WEIGHT_CAP:BIN-DRY-ONLY" in res_wt.unsat_core

    # 5. Fragile SKU with no fragile-eligible bin
    res_frag = synthesize_optimal_slotting((frag_sku,), (no_frag_bin,))
    assert res_frag.verdict == VerificationVerdict.UNSAT
    assert "FRAGILE_ELIGIBLE:SKU-FRAG" in res_frag.unsat_core

    # Negative objective weights rejected
    with pytest.raises(ValueError, match="non-negative"):
        synthesize_optimal_slotting((food_sku,), (dry_bin,), co_occurrence_penalty=-1)
    with pytest.raises(ValueError, match="non-negative"):
        synthesize_optimal_slotting((food_sku,), (dry_bin,), aisle_distance_weight=-1)


# ---------------------------------------------------------------------------
# Hypothesis Property-Based Tests (Deterministic @seed, max_examples=100)
# ---------------------------------------------------------------------------

_CARGO_CLASSES: tuple[WarehouseCargoClass, ...] = (
    WarehouseCargoClass.GENERAL,
    WarehouseCargoClass.FOOD,
    WarehouseCargoClass.CHEMICAL,
    WarehouseCargoClass.HAZMAT,
    WarehouseCargoClass.FRAGILE,
    WarehouseCargoClass.HEAVY,
)


@st.composite
def _slotting_instance_strategy(
    draw: st.DrawFn,
    *,
    max_skus: int = 4,
    max_bins: int = 4,
) -> tuple[tuple[SKUSpec, ...], tuple[WarehouseBin, ...], dict[str, int]]:
    num_skus = draw(st.integers(min_value=1, max_value=max_skus))
    num_bins = draw(st.integers(min_value=1, max_value=max_bins))
    zones = tuple(TempZone)

    skus: list[SKUSpec] = []
    quantities: dict[str, int] = {}
    for idx in range(num_skus):
        sku_id = f"SKU-P{idx + 1}"
        weight_tenths = draw(st.integers(min_value=5, max_value=180))
        volume_hundreds = draw(st.integers(min_value=5, max_value=80))
        sku = SKUSpec(
            sku_id=sku_id,
            name=f"Prop SKU {idx + 1}",
            temp_zone=draw(st.sampled_from(zones)),
            cargo_class=draw(st.sampled_from(_CARGO_CLASSES)),
            unit_weight_kg=round(weight_tenths / 10.0, 1),
            unit_volume_cm3=float(volume_hundreds * 100),
            fragile=draw(st.booleans()),
            co_occurrence_group=draw(st.sampled_from((None, "GRP-A", "GRP-B"))),
        )
        skus.append(sku)
        quantities[sku_id] = draw(st.integers(min_value=1, max_value=3))

    bins: list[WarehouseBin] = []
    for idx in range(num_bins):
        max_w_tenths = draw(st.integers(min_value=50, max_value=600))
        cur_w_tenths = draw(st.integers(min_value=0, max_value=max_w_tenths // 3))
        max_v_hundreds = draw(st.integers(min_value=50, max_value=500))
        cur_v_hundreds = draw(st.integers(min_value=0, max_value=max_v_hundreds // 3))
        bins.append(
            WarehouseBin(
                bin_id=f"BIN-P{idx + 1}",
                aisle=draw(st.integers(min_value=1, max_value=4)),
                bay=draw(st.integers(min_value=1, max_value=4)),
                temp_zone=draw(st.sampled_from(zones)),
                max_weight_kg=round(max_w_tenths / 10.0, 1),
                max_volume_cm3=float(max_v_hundreds * 100),
                allow_fragile=draw(st.booleans()),
                current_weight_kg=round(cur_w_tenths / 10.0, 1),
                current_volume_cm3=float(cur_v_hundreds * 100),
            )
        )

    return (tuple(skus), tuple(bins), quantities)


@st.composite
def _slotting_with_proposal_strategy(
    draw: st.DrawFn,
) -> tuple[tuple[SKUSpec, ...], tuple[WarehouseBin, ...], dict[str, int], SlottingProposal]:
    skus, bins, quantities = draw(_slotting_instance_strategy(max_skus=5, max_bins=5))
    bin_ids = [b.bin_id for b in bins]
    assignments = tuple(
        BinAssignment(
            sku_id=sku.sku_id,
            bin_id=draw(st.sampled_from(bin_ids)),
            quantity=quantities[sku.sku_id],
        )
        for sku in skus
    )
    return (skus, bins, quantities, SlottingProposal(assignments=assignments))


@seed(20260401)
@settings(max_examples=100, deadline=None)
@given(data=_slotting_with_proposal_strategy())
def test_hypothesis_verify_slotting_z3_soundness(
    data: tuple[
        tuple[SKUSpec, ...],
        tuple[WarehouseBin, ...],
        dict[str, int],
        SlottingProposal,
    ],
) -> None:
    skus, bins, quantities, proposal = data
    verdict = verify_slotting_z3(skus, bins, proposal, quantities=quantities)
    oracle_violations = _independent_slotting_oracle(
        skus,
        bins,
        proposal,
        quantities=quantities,
    )

    if verdict.verdict == VerificationVerdict.SAT:
        assert verdict.unsat_core == ()
        assert oracle_violations == set()
        assert len(verdict.bin_utilizations) == len(bins)
        for util in verdict.bin_utilizations:
            assert util.used_weight_kg <= util.max_weight_kg
            assert util.used_volume_cm3 <= util.max_volume_cm3
    else:
        assert verdict.verdict == VerificationVerdict.UNSAT
        assert len(verdict.unsat_core) >= 1
        assert len(oracle_violations) >= 1


@seed(20260402)
@settings(max_examples=100, deadline=None)
@given(instance=_slotting_instance_strategy(max_skus=3, max_bins=3))
def test_hypothesis_synthesize_optimal_slotting_soundness(
    instance: tuple[tuple[SKUSpec, ...], tuple[WarehouseBin, ...], dict[str, int]],
) -> None:
    skus, bins, quantities = instance
    synth = synthesize_optimal_slotting(skus, bins, quantities=quantities)

    if synth.verdict == VerificationVerdict.SAT:
        assert synth.proposal is not None
        assert synth.slotting_verdict is not None
        assert synth.unsat_core == ()
        oracle_violations = _independent_slotting_oracle(
            skus,
            bins,
            synth.proposal,
            quantities=quantities,
        )
        assert oracle_violations == set()
        cross = verify_slotting_z3(skus, bins, synth.proposal, quantities=quantities)
        assert cross.verdict == VerificationVerdict.SAT
    else:
        assert synth.verdict == VerificationVerdict.UNSAT
        assert synth.proposal is None
        assert len(synth.unsat_core) >= 1
        # Exhaustive completeness proof on <= 3^3 = 27 total assignments
        for combo in itertools.product(bins, repeat=len(skus)):
            candidate = SlottingProposal(
                assignments=tuple(
                    BinAssignment(
                        sku_id=sku.sku_id,
                        bin_id=bin_obj.bin_id,
                        quantity=quantities[sku.sku_id],
                    )
                    for sku, bin_obj in zip(skus, combo, strict=True)
                )
            )
            assert _independent_slotting_oracle(
                skus,
                bins,
                candidate,
                quantities=quantities,
            )


# ---------------------------------------------------------------------------
# End-to-End CEGIS Slotting Loop & FSM Event Integration
# ---------------------------------------------------------------------------


async def test_run_slotting_cegis_repairs_chem_food_and_thermal_violation() -> None:
    skus = (
        SKUSpec(
            sku_id="SKU-BLEACH",
            name="Bleach 2L",
            temp_zone=TempZone.DRY,
            cargo_class=WarehouseCargoClass.CHEMICAL,
            unit_weight_kg=2.0,
            unit_volume_cm3=2000.0,
        ),
        SKUSpec(
            sku_id="SKU-PASTA",
            name="Dry Pasta",
            temp_zone=TempZone.DRY,
            cargo_class=WarehouseCargoClass.FOOD,
            unit_weight_kg=1.0,
            unit_volume_cm3=1000.0,
        ),
        SKUSpec(
            sku_id="SKU-YOGURT",
            name="Chilled Yogurt",
            temp_zone=TempZone.CHILLED,
            cargo_class=WarehouseCargoClass.FOOD,
            unit_weight_kg=0.5,
            unit_volume_cm3=600.0,
        ),
    )
    bins = (
        WarehouseBin(
            bin_id="BIN-DRY-1",
            aisle=1,
            bay=1,
            temp_zone=TempZone.DRY,
            max_weight_kg=30.0,
            max_volume_cm3=30000.0,
        ),
        WarehouseBin(
            bin_id="BIN-DRY-2",
            aisle=1,
            bay=2,
            temp_zone=TempZone.DRY,
            max_weight_kg=30.0,
            max_volume_cm3=30000.0,
        ),
        WarehouseBin(
            bin_id="BIN-CHILL-1",
            aisle=1,
            bay=3,
            temp_zone=TempZone.CHILLED,
            max_weight_kg=30.0,
            max_volume_cm3=30000.0,
        ),
    )

    # Iteration 1 violates BOTH chem+food segregation and chilled thermal zone
    bad_json = json.dumps(
        {
            "assignments": [
                {"sku_id": "SKU-BLEACH", "bin_id": "BIN-DRY-1", "quantity": 1},
                {"sku_id": "SKU-PASTA", "bin_id": "BIN-DRY-1", "quantity": 1},
                {"sku_id": "SKU-YOGURT", "bin_id": "BIN-DRY-2", "quantity": 1},
            ],
            "rationale": "Naive placement.",
        }
    )
    # Iteration 2 repairs both violations
    good_json = json.dumps(
        {
            "assignments": [
                {"sku_id": "SKU-BLEACH", "bin_id": "BIN-DRY-2", "quantity": 1},
                {"sku_id": "SKU-PASTA", "bin_id": "BIN-DRY-1", "quantity": 1},
                {"sku_id": "SKU-YOGURT", "bin_id": "BIN-CHILL-1", "quantity": 1},
            ],
            "rationale": "Segregated chemical/food and matched chilled bin.",
        }
    )

    captured: list[dict[str, Any]] = []
    transport = _make_mock_transport(
        [_ollama_ok(bad_json), _ollama_ok(good_json)],
        captured,
    )
    config = CEGISConfig(max_iters=3, temperature=0.0)
    client = OllamaProposalClient(config=config, transport=transport)

    with DuckDBAuditStore(":memory:") as store:
        result = await run_slotting_cegis(
            order_id="ORD-SLOT-CEGIS",
            skus=skus,
            bins=bins,
            proposal_client=client,
            audit_store=store,
            cegis_config=config,
            trace_id="trace-slot-repair",
            clock=_deterministic_clock(),
        )

        assert result.converged is True
        assert result.status == CEGISStatus.CONVERGED
        assert result.iterations_used == 2
        assert result.last_unsat_core == ()
        assert result.proposal is not None

        expected_base = build_slotting_prompt("ORD-SLOT-CEGIS", skus, bins)
        assert len(captured) == 2
        assert captured[0]["prompt"] == expected_base
        repair_prompt = captured[1]["prompt"]
        assert "Repair attempt 2:" in repair_prompt
        assert "SEGREGATION_CHEM_FOOD:BIN-DRY-1:SKU-BLEACH:SKU-PASTA" in repair_prompt
        assert "TEMP_ZONE_MISMATCH:SKU-YOGURT:BIN-DRY-2" in repair_prompt

        final_verdict = verify_slotting_z3(skus, bins, result.proposal)
        assert final_verdict.verdict == VerificationVerdict.SAT
        assert final_verdict.unsat_core == ()

        rows = store.get_trace("trace-slot-repair")
        assert len(rows) == 2
        assert rows[0].order_id == "ORD-SLOT-CEGIS"
        assert rows[0].node == PipelineNode.INBOUND_WAREHOUSE
        assert rows[0].iteration == 1
        assert rows[0].verdict == VerificationVerdict.UNSAT
        assert json.loads(rows[0].unsat_core_json) == [
            "SEGREGATION_CHEM_FOOD:BIN-DRY-1:SKU-BLEACH:SKU-PASTA",
            "TEMP_ZONE_MISMATCH:SKU-YOGURT:BIN-DRY-2",
        ]
        assert rows[1].iteration == 2
        assert rows[1].verdict == VerificationVerdict.SAT
        assert rows[1].unsat_core_json == "[]"


async def test_run_slotting_cegis_exhaustion_and_slotting_event_fsm() -> None:
    sku = SKUSpec(
        sku_id="SKU-ICE",
        name="Frozen Gelato",
        temp_zone=TempZone.FROZEN,
        unit_weight_kg=1.0,
        unit_volume_cm3=1000.0,
    )
    dry_bin = WarehouseBin(
        bin_id="BIN-DRY-X",
        aisle=1,
        bay=1,
        temp_zone=TempZone.DRY,
        max_weight_kg=20.0,
        max_volume_cm3=20000.0,
    )
    bad_json = json.dumps(
        {
            "assignments": [
                {"sku_id": "SKU-ICE", "bin_id": "BIN-DRY-X", "quantity": 1}
            ],
            "rationale": "Only bin available.",
        }
    )
    captured: list[dict[str, Any]] = []
    config = CEGISConfig(max_iters=2)
    client = OllamaProposalClient(
        config=config,
        transport=_make_mock_transport(
            [_ollama_ok(bad_json), _ollama_ok(bad_json)],
            captured,
        ),
    )

    with DuckDBAuditStore(":memory:") as store:
        result = await run_slotting_cegis(
            order_id="ORD-SLOT-FAIL",
            skus=(sku,),
            bins=(dry_bin,),
            proposal_client=client,
            audit_store=store,
            cegis_config=config,
            trace_id="trace-slot-fail",
            clock=_deterministic_clock(),
        )
        assert result.converged is False
        assert result.status == CEGISStatus.ESCALATED_MANUAL
        assert result.proposal is None
        assert result.last_unsat_core == ("TEMP_ZONE_MISMATCH:SKU-ICE:BIN-DRY-X",)
        assert len(store.get_trace("trace-slot-fail")) == 2

    # Synthesize FSM events from both UNSAT and SAT slotting verdicts
    unsat_verdict = SlottingVerdict(
        verdict=VerificationVerdict.UNSAT,
        unsat_core=("TEMP_ZONE_MISMATCH:SKU-ICE:BIN-DRY-X",),
        diagnostics="Thermal mismatch.",
    )
    evt_hold = synthesize_slotting_event(
        order_id="ORD-SLOT-EVT",
        verdict=unsat_verdict,
        occurred_at_utc=BASE_UTC,
    )
    assert evt_hold.event_id.startswith("EVT-SLOT-")
    assert evt_hold.target_state == OrderState.HOLD_DISCREPANCY

    sat_verdict = SlottingVerdict(
        verdict=VerificationVerdict.SAT,
        unsat_core=(),
        diagnostics="Verified.",
    )
    evt_slot = synthesize_slotting_event(
        order_id="ORD-SLOT-EVT",
        verdict=sat_verdict,
        occurred_at_utc=BASE_UTC + timedelta(seconds=10),
    )
    assert evt_slot.target_state == OrderState.SLOTTED

    snap = OrderLifecycleFSM.create_snapshot(
        "ORD-SLOT-EVT",
        initial_state=OrderState.ASN_RECEIVED,
    )
    snap_after_hold = OrderLifecycleFSM.apply(snap, evt_hold).snapshot
    assert snap_after_hold.state == OrderState.HOLD_DISCREPANCY
    snap_after_slot = OrderLifecycleFSM.apply(snap_after_hold, evt_slot).snapshot
    assert snap_after_slot.state == OrderState.SLOTTED


def test_slotting_models_and_input_validation_guards() -> None:
    with pytest.raises(ValidationError):
        WarehouseBin(
            bin_id="BIN-OVER-W",
            aisle=1,
            bay=1,
            max_weight_kg=10.0,
            max_volume_cm3=1000.0,
            current_weight_kg=12.0,
        )
    with pytest.raises(ValidationError):
        WarehouseBin(
            bin_id="BIN-OVER-V",
            aisle=1,
            bay=1,
            max_weight_kg=10.0,
            max_volume_cm3=1000.0,
            current_volume_cm3=1200.0,
        )
    with pytest.raises(ValidationError):
        SlottingVerdict(verdict=VerificationVerdict.SAT, unsat_core=("BAD",))
    with pytest.raises(ValidationError):
        SlottingVerdict(verdict=VerificationVerdict.UNSAT, unsat_core=())
    with pytest.raises(ValidationError):
        SlottingVerdict(verdict=VerificationVerdict.SCHEMA_ERROR, unsat_core=("BAD",))
    with pytest.raises(ValidationError):
        SlottingSynthesisResult(verdict=VerificationVerdict.SAT, proposal=None)
    with pytest.raises(ValidationError):
        SlottingSynthesisResult(verdict=VerificationVerdict.UNSAT, unsat_core=())

    sku = _sample_catalog()[0]
    bin_obj = _sample_bins()[0]
    prop = SlottingProposal(
        assignments=(BinAssignment(sku_id=sku.sku_id, bin_id=bin_obj.bin_id),)
    )
    with pytest.raises(ValueError, match="bins must not be empty"):
        verify_slotting_z3((sku,), (), prop)
    with pytest.raises(ValueError, match="Duplicate bin_id"):
        verify_slotting_z3((sku,), (bin_obj, bin_obj), prop)
    with pytest.raises(ValueError, match="Unknown sku_id in quantities"):
        verify_slotting_z3((sku,), (bin_obj,), prop, quantities={"SKU-NOPE": 1})
    with pytest.raises(ValueError, match="positive int"):
        verify_slotting_z3((sku,), (bin_obj,), prop, quantities={sku.sku_id: 0})
    with pytest.raises(ValueError, match="positive int"):
        verify_slotting_z3((sku,), (bin_obj,), prop, quantities={sku.sku_id: True})
