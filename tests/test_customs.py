"""Verification suites for v0.3.0 Node 2 (Customs) mapper & Z3 gate."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import given, seed, settings
from hypothesis import strategies as st
from pydantic import ValidationError

import logistics_ops
from logistics_ops.cegis import CEGISConfig, OllamaProposalClient
from logistics_ops.customs import (
    DEFAULT_HS_TAXONOMY,
    VALID_LITHIUM_UN_CODES,
    AttributeValue,
    CustomsClearanceReport,
    CustomsComplianceVerdict,
    CustomsMappingResult,
    CustomsProductInput,
    HSCandidateProposal,
    HSTaxonomyEntry,
    apply_customs_event,
    build_customs_mapping_prompt,
    evaluate_customs_clearance,
    evaluate_customs_clearance_async,
    extract_attributes_from_description,
    get_de_minimis_threshold_eur,
    get_default_hs_taxonomy,
    make_customs_compliance_verifier,
    make_customs_mapping_verifier,
    map_customs_taxonomy,
    map_customs_taxonomy_deterministic,
    run_customs_mapping_cegis,
    score_hs_candidate,
    synthesize_customs_event,
    verify_customs_z3,
)
from logistics_ops.fsm import FSMTransitionError, OrderLifecycleFSM
from logistics_ops.models import (
    CEGISStatus,
    FSMErrorCode,
    Money,
    OrderEvent,
    OrderState,
    PipelineNode,
    VerificationVerdict,
)
from logistics_ops.store import DuckDBAuditStore

BASE_UTC = datetime(2026, 11, 15, 10, 0, 0, tzinfo=UTC)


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


def _make_product(
    *,
    line_id: str = "L-01",
    sku_id: str = "SKU-001",
    raw_description: str = "Knitted cotton jersey T-shirt 100% cotton",
    origin_country: str = "DE",
    destination_country: str = "DE",
    quantity: int = 1,
    unit_amount: Decimal = Decimal("50.00"),
    currency: str = "EUR",
    net_weight_kg: Decimal = Decimal("0.50"),
    attributes: Mapping[str, AttributeValue] | None = None,
) -> CustomsProductInput:
    return CustomsProductInput(
        line_id=line_id,
        sku_id=sku_id,
        raw_description=raw_description,
        origin_country=origin_country,
        destination_country=destination_country,
        quantity=quantity,
        unit_value=Money(amount=unit_amount, currency=currency),
        net_weight_kg=net_weight_kg,
        attributes=dict(attributes) if attributes is not None else {},
    )


def _make_proposal(
    *,
    line_id: str = "L-01",
    hs_code: str = "6109100010",
    confidence: float = 0.95,
    rationale: str = "Verified HS classification.",
    extracted_attributes: Mapping[str, AttributeValue] | None = None,
) -> HSCandidateProposal:
    return HSCandidateProposal(
        line_id=line_id,
        hs_code=hs_code,
        confidence=confidence,
        rationale=rationale,
        extracted_attributes=(
            dict(extracted_attributes) if extracted_attributes is not None else {}
        ),
    )


# ---------------------------------------------------------------------------
# Section 1: HS/TARIC Taxonomy Mapper (FEAT-005)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_description", "attrs", "expected_hs", "expected_chapter", "expected_extracted"),
    [
        # Electronics & lithium batteries (Ch. 85)
        (
            "Lithium-ion rechargeable power bank 74Wh UN3480",
            {},
            "8507600090",
            "85",
            {"battery_wh": Decimal("74"), "un_code": "UN3480"},
        ),
        (
            "5G Android smartphone cellular handset 18.5Wh UN3481",
            {},
            "8517130000",
            "85",
            {"battery_wh": Decimal("18.5"), "un_code": "UN3481"},
        ),
        (
            "Wireless bluetooth headphones audio headset 4.2Wh UN3481",
            {},
            "8518300090",
            "85",
            {"battery_wh": Decimal("4.2"), "un_code": "UN3481"},
        ),
        (
            "USB-C 65W AC/DC wall charger power adapter",
            {"voltage_v": 20},
            "8504409590",
            "85",
            {},
        ),
        # Textiles & apparel (Ch. 61-62)
        (
            "Knitted cotton jersey T-shirt 100% cotton",
            {},
            "6109100010",
            "61",
            {"cotton_pct": Decimal("100"), "fiber_composition": "cotton:100"},
        ),
        (
            "Knitted fleece pullover hoodie sweater 80% cotton 20% polyester",
            {},
            "6110209100",
            "61",
            {
                "cotton_pct": Decimal("80"),
                "polyester_pct": Decimal("20"),
                "fiber_composition": "cotton:80,polyester:20",
            },
        ),
        (
            "Woven denim jeans trousers 98% cotton 2% elastane",
            {},
            "6203423100",
            "62",
            {
                "cotton_pct": Decimal("98"),
                "elastane_pct": Decimal("2"),
                "fiber_composition": "cotton:98,elastane:2",
            },
        ),
        (
            "Woven nylon raincoat windbreaker jacket 100% nylon",
            {},
            "6201401000",
            "62",
            {"nylon_pct": Decimal("100"), "fiber_composition": "nylon:100"},
        ),
        # Foodstuffs, coffee, and tea (Ch. 09 / 21)
        (
            "Roasted arabica espresso coffee beans",
            {"shelf_life_days": 365},
            "0901210000",
            "09",
            {},
        ),
        (
            "Organic green matcha herbal tea leaves",
            {"shelf_life_days": 540},
            "0902100000",
            "09",
            {},
        ),
        (
            "Whey protein nutrition powder food supplement",
            {"ingredients_declared": True, "shelf_life_days": 365},
            "2106909845",
            "21",
            {},
        ),
        # Cosmetics & chemicals (Ch. 33 / 38)
        (
            "Hydrating facial skincare moisturizer cream serum",
            {"ingredients_declared": True, "volume_ml": 50},
            "3304990000",
            "33",
            {},
        ),
        (
            "Eau de parfum fragrance perfume spray",
            {"alcohol_pct": 80, "volume_ml": 100},
            "3303001000",
            "33",
            {},
        ),
        (
            "Industrial laboratory chemical reagent solvent",
            {"sds_present": True, "cas_number": "67-64-1"},
            "3824999699",
            "38",
            {},
        ),
        # Dual-use & restricted items (Ch. 85 / 90)
        (
            "Dual-use cryptographic FPGA processor microchip",
            {"eccn_code": "3A001"},
            "8542319000",
            "85",
            {},
        ),
        (
            "Dual-use thermal imaging optical infrared laser",
            {"eccn_code": "6A005", "wavelength_nm": 1064},
            "9013200000",
            "90",
            {},
        ),
    ],
)
def test_deterministic_classification_across_all_product_chapters(
    raw_description: str,
    attrs: dict[str, AttributeValue],
    expected_hs: str,
    expected_chapter: str,
    expected_extracted: dict[str, AttributeValue],
) -> None:
    product = _make_product(
        line_id="L-DET-1",
        raw_description=raw_description,
        attributes=attrs,
    )
    result = map_customs_taxonomy_deterministic(product, top_k=3)

    assert result.line_id == "L-DET-1"
    assert result.source == "deterministic"
    assert result.ambiguous is False
    assert result.selected is not None
    assert result.selected.hs_code == expected_hs
    assert result.selected.hs_code[:2] == expected_chapter
    assert len(result.candidates) == 3
    assert result.selected == result.candidates[0]

    # Top-K candidates must be sorted by confidence descending, hs_code ascending
    for idx in range(len(result.candidates) - 1):
        curr = result.candidates[idx]
        nxt = result.candidates[idx + 1]
        assert curr.confidence >= nxt.confidence
        if curr.confidence == nxt.confidence:
            assert curr.hs_code < nxt.hs_code

    for key, val in expected_extracted.items():
        assert result.selected.extracted_attributes.get(key) == val


def test_extract_attributes_from_description_and_existing_precedence() -> None:
    # Extracts Wh, spaced lowercase UN code, and decimal fiber percentages
    extracted = extract_attributes_from_description(
        "Travel pack 49.5 wh un 3481 with 60.5% cotton and 39.5% polyester"
    )
    assert extracted == {
        "battery_wh": Decimal("49.5"),
        "un_code": "UN3481",
        "cotton_pct": Decimal("60.5"),
        "polyester_pct": Decimal("39.5"),
        "fiber_composition": "cotton:60.5,polyester:39.5",
    }

    # Non-textile percentages like alcohol are not parsed as textile fibers
    perfume_extracted = extract_attributes_from_description(
        "Perfume spray 80% alcohol 20% water"
    )
    assert perfume_extracted == {}

    # Merchant attributes prevent overriding extraction
    preserved = extract_attributes_from_description(
        "Battery 80Wh UN3480 pouch 100% cotton",
        existing_attributes={
            "battery_wh": Decimal("95"),
            "un_code": "UN3090",
            "cotton_pct": Decimal("70"),
        },
    )
    assert preserved == {}

    # hs_code_hint forces deterministic score 1.0
    taxonomy = get_default_hs_taxonomy()
    hinted = _make_product(
        raw_description="Assorted mystery item",
        attributes={"hs_code_hint": "0901210000"},
    )
    coffee_entry = next(e for e in taxonomy if e.hs_code == "0901210000")
    assert score_hs_candidate(hinted, coffee_entry) == 1.0


def test_deterministic_mapper_ambiguous_cases_and_validation_guards() -> None:
    # Underspecified description yields ambiguous=True and selected=None
    vague = _make_product(
        line_id="L-VAGUE",
        raw_description="Mystery promotional gift box assortment",
    )
    res = map_customs_taxonomy_deterministic(vague, top_k=4)
    assert res.ambiguous is True
    assert res.selected is None
    assert res.source == "deterministic"
    assert len(res.candidates) == 4
    assert all(c.confidence == 0.0 for c in res.candidates)

    # Margin ambiguity between two nearly identical custom entries
    entry_a = HSTaxonomyEntry(
        hs_code="8507600001",
        chapter="85",
        description="Portable lithium battery pack model A",
        required_attributes=("battery_wh", "un_code"),
        max_battery_wh=Decimal("100"),
        keywords=("portable", "lithium", "battery", "pack"),
    )
    entry_b = HSTaxonomyEntry(
        hs_code="8507600002",
        chapter="85",
        description="Portable lithium battery pack model B",
        required_attributes=("battery_wh", "un_code"),
        max_battery_wh=Decimal("100"),
        keywords=("portable", "lithium", "battery", "pack"),
    )
    tie_prod = _make_product(
        line_id="L-TIE",
        raw_description="Portable lithium battery pack 50Wh UN3480",
    )
    tie_res = map_customs_taxonomy_deterministic(
        tie_prod,
        taxonomy=(entry_a, entry_b),
        top_k=2,
        ambiguity_margin=0.08,
    )
    assert tie_res.ambiguous is True
    assert tie_res.selected is None
    assert tie_res.candidates[0].hs_code == "8507600001"
    assert tie_res.candidates[1].hs_code == "8507600002"

    # Taxonomy entry hierarchy properties
    assert entry_a.heading == "8507"
    assert entry_a.subheading == "850760"
    assert entry_a.taric_suffix == "0001"
    assert entry_a.is_battery_entry is True
    assert entry_a.is_textile_chapter is False

    # Input validation guards
    with pytest.raises(ValueError, match="top_k must be >= 1"):
        map_customs_taxonomy_deterministic(vague, top_k=0)
    with pytest.raises(ValueError, match="taxonomy registry must not be empty"):
        map_customs_taxonomy_deterministic(vague, taxonomy=())
    with pytest.raises(ValueError, match="Duplicate hs_code"):
        map_customs_taxonomy_deterministic(vague, taxonomy=(entry_a, entry_a))


async def test_cegis_taxonomy_fallback_repairs_hallucinated_hs_code_and_audits_duckdb(
) -> None:
    product = _make_product(
        line_id="L-AMB-1",
        sku_id="SKU-AMB-900",
        raw_description="Compact travel utility kit gift parcel",
        destination_country="DE",
    )

    # Confirm deterministic path marks this underspecified product ambiguous
    det = map_customs_taxonomy_deterministic(product)
    assert det.ambiguous is True
    assert det.selected is None

    # Test 1: run_customs_mapping_cegis directly with MockTransport + DuckDB
    captured: list[dict[str, Any]] = []
    hallucinated_payload = {
        "line_id": "L-AMB-1",
        "hs_code": "9999999999",
        "confidence": 0.94,
        "rationale": "Guessed miscellaneous kit tariff.",
        "extracted_attributes": {},
    }
    repaired_payload = {
        "line_id": "L-AMB-1",
        "hs_code": "8507600090",
        "confidence": 0.91,
        "rationale": "Repaired to lithium-ion power bank code.",
        "extracted_attributes": {"battery_wh": "50", "un_code": "UN3480"},
    }
    transport = _make_mock_transport(
        [_ollama_ok(hallucinated_payload), _ollama_ok(repaired_payload)],
        captured,
    )
    client = OllamaProposalClient(
        CEGISConfig(max_iters=3),
        transport=transport,
    )

    with DuckDBAuditStore(":memory:") as store:
        cegis_res = await run_customs_mapping_cegis(
            order_id="ORD-CEGIS-1",
            product=product,
            proposal_client=client,
            ranked_candidates=det.candidates,
            audit_store=store,
            cegis_config=CEGISConfig(max_iters=3),
            trace_id="trace-cegis-map-1",
            clock=_deterministic_clock(),
        )

        assert cegis_res.status == CEGISStatus.CONVERGED
        assert cegis_res.converged is True
        assert cegis_res.iterations_used == 2
        assert cegis_res.proposal is not None
        assert cegis_res.proposal.hs_code == "8507600090"
        assert cegis_res.traces[0].verdict == VerificationVerdict.UNSAT
        assert "UNKNOWN_HS_CODE:9999999999" in cegis_res.traces[0].unsat_core
        assert cegis_res.traces[1].verdict == VerificationVerdict.SAT
        assert cegis_res.traces[1].unsat_core == ()

        # Repair prompt on iteration 2 must cite the exact hallucinated code
        assert len(captured) == 2
        assert "UNKNOWN_HS_CODE:9999999999" in str(captured[1]["prompt"])

        # DuckDB audit trail must persist both iterations monotonically
        rows = store.get_trace("trace-cegis-map-1")
        assert len(rows) == 2
        assert rows[0].iteration == 1
        assert rows[0].node == PipelineNode.CUSTOMS_TAXONOMY
        assert rows[0].verdict == VerificationVerdict.UNSAT
        assert "UNKNOWN_HS_CODE:9999999999" in json.loads(rows[0].unsat_core_json)
        assert rows[1].iteration == 2
        assert rows[1].node == PipelineNode.CUSTOMS_TAXONOMY
        assert rows[1].verdict == VerificationVerdict.SAT
        assert json.loads(rows[1].unsat_core_json) == []

    # Test 2: map_customs_taxonomy end-to-end fallback with MockTransport + DuckDB
    captured_map: list[dict[str, Any]] = []
    bad_map = {
        "line_id": "L-AMB-1",
        "hs_code": "9911223344",
        "confidence": 0.90,
        "rationale": "Hallucinated cosmetic code.",
        "extracted_attributes": {},
    }
    good_map = {
        "line_id": "L-AMB-1",
        "hs_code": "3304990000",
        "confidence": 0.89,
        "rationale": "Valid skincare cream tariff.",
        "extracted_attributes": {"ingredients_declared": True, "volume_ml": 50},
    }
    map_transport = _make_mock_transport(
        [_ollama_ok(bad_map), _ollama_ok(good_map)],
        captured_map,
    )
    map_client = OllamaProposalClient(
        CEGISConfig(max_iters=3),
        transport=map_transport,
    )
    with DuckDBAuditStore(":memory:") as store:
        mapped = await map_customs_taxonomy(
            order_id="ORD-CEGIS-2",
            product=product,
            proposal_client=map_client,
            audit_store=store,
            cegis_config=CEGISConfig(max_iters=3),
            trace_id="trace-map-fallback-2",
            clock=_deterministic_clock(),
        )
        assert mapped.source == "cegis"
        assert mapped.ambiguous is False
        assert mapped.selected is not None
        assert mapped.selected.hs_code == "3304990000"
        assert mapped.audit_trace_id == "trace-map-fallback-2"
        assert mapped.candidates[0].hs_code == "3304990000"
        assert "UNKNOWN_HS_CODE:9911223344" in str(captured_map[1]["prompt"])

        rows = store.get_trace("trace-map-fallback-2")
        assert [r.verdict for r in rows] == [
            VerificationVerdict.UNSAT,
            VerificationVerdict.SAT,
        ]
        assert "UNKNOWN_HS_CODE:9911223344" in json.loads(rows[0].unsat_core_json)


async def test_cegis_mapping_verifier_gates_and_exhaustion_fail_closed() -> None:
    product = _make_product(
        line_id="L-GATE-1",
        raw_description="Assorted mystery gadget kit",
        destination_country="DE",
    )

    # Prompt builder determinism and content
    prompt_a = build_customs_mapping_prompt("ORD-P1", product)
    prompt_b = build_customs_mapping_prompt("ORD-P1", product)
    assert prompt_a == prompt_b
    assert "8507600090" in prompt_a
    assert "L-GATE-1" in prompt_a

    # Mapping verifier catches line mismatch, unknown HS, low confidence
    verifier = make_customs_mapping_verifier(product, min_confidence=0.80)
    bad = _make_proposal(
        line_id="L-WRONG",
        hs_code="9999999999",
        confidence=0.50,
    )
    chk = verifier(bad)
    assert chk.verdict == VerificationVerdict.UNSAT
    assert "LINE_ID_MISMATCH:L-WRONG" in chk.unsat_core
    assert "UNKNOWN_HS_CODE:9999999999" in chk.unsat_core
    assert "LOW_MAPPING_CONFIDENCE:L-GATE-1" in chk.unsat_core

    # Mapping verifier with verify_compliance=True delegates to Z3 gate
    strict_verifier = make_customs_mapping_verifier(
        product,
        min_confidence=0.75,
        verify_compliance=True,
    )
    missing_attrs_prop = _make_proposal(
        line_id="L-GATE-1",
        hs_code="8507600090",
        confidence=0.90,
        extracted_attributes={},
    )
    strict_chk = strict_verifier(missing_attrs_prop)
    assert strict_chk.verdict == VerificationVerdict.UNSAT
    assert "MISSING_ATTRIBUTE:L-GATE-1:battery_wh" in strict_chk.unsat_core
    assert "MISSING_ATTRIBUTE:L-GATE-1:un_code" in strict_chk.unsat_core

    # CEGIS exhaustion fails closed (selected=None, ambiguous=True)
    captured: list[dict[str, Any]] = []
    always_bad = {
        "line_id": "L-GATE-1",
        "hs_code": "9988776655",
        "confidence": 0.92,
        "rationale": "Hallucinated HS code.",
        "extracted_attributes": {},
    }
    transport = _make_mock_transport(
        [_ollama_ok(always_bad), _ollama_ok(always_bad)],
        captured,
    )
    client = OllamaProposalClient(
        CEGISConfig(max_iters=2),
        transport=transport,
    )
    with DuckDBAuditStore(":memory:") as store:
        exhausted = await map_customs_taxonomy(
            order_id="ORD-EXH-1",
            product=product,
            proposal_client=client,
            audit_store=store,
            cegis_config=CEGISConfig(max_iters=2),
            trace_id="trace-exhausted-1",
            clock=_deterministic_clock(),
        )
        assert exhausted.source == "cegis"
        assert exhausted.ambiguous is True
        assert exhausted.selected is None
        assert exhausted.audit_trace_id == "trace-exhausted-1"
        rows = store.get_trace("trace-exhausted-1")
        assert len(rows) == 2
        assert all(r.verdict == VerificationVerdict.UNSAT for r in rows)


# ---------------------------------------------------------------------------
# Section 2: Z3 SMT Customs Compliance Gate (FEAT-006)
# ---------------------------------------------------------------------------


def test_verify_customs_z3_valid_sat_exact_decimal_totals_and_duty_applicable() -> None:
    # Multi-line multi-currency exact Decimal total:
    # Line 1: 3 * 19.99 USD * 0.92 = 55.1724 EUR
    # Line 2: 2 * 40.00 GBP * 1.17 = 93.60 EUR
    # Total = 148.7724 EUR <= 150 EUR (DE de minimis) -> duty_applicable=False
    p1 = _make_product(
        line_id="L-1",
        raw_description="Knitted cotton T-shirt",
        destination_country="DE",
        quantity=3,
        unit_amount=Decimal("19.99"),
        currency="USD",
        net_weight_kg=Decimal("0.60"),
        attributes={"cotton_pct": Decimal("60.25"), "polyester_pct": Decimal("39.75")},
    )
    p2 = _make_product(
        line_id="L-2",
        raw_description="Lithium power bank",
        destination_country="DE",
        quantity=2,
        unit_amount=Decimal("40.00"),
        currency="GBP",
        net_weight_kg=Decimal("0.45"),
        attributes={"battery_wh": Decimal("74.0"), "un_code": "UN3480"},
    )
    prop1 = _make_proposal(line_id="L-1", hs_code="6109100010")
    prop2 = _make_proposal(line_id="L-2", hs_code="8507600090")

    expected_eur = (
        Decimal("3") * Decimal("19.99") * Decimal("0.92")
        + Decimal("2") * Decimal("40.00") * Decimal("1.17")
    )
    assert expected_eur == Decimal("148.7724")

    verdict = verify_customs_z3(
        [p1, p2],
        [prop1, prop2],
        declared_total_eur=expected_eur,
        declared_net_weight_kg=Decimal("1.05"),
        duty_exempt=True,
    )
    assert verdict.verdict == VerificationVerdict.SAT
    assert verdict.unsat_core == ()
    assert verdict.violations == ()
    assert verdict.declared_total_eur == Decimal("148.7724")
    assert verdict.de_minimis_threshold_eur == Decimal("150")
    assert verdict.duty_applicable is False

    # Exact de minimis boundary (150.00 EUR to DE) is duty_exempt SAT
    boundary_prod = _make_product(
        line_id="L-BND",
        destination_country="DE",
        unit_amount=Decimal("150.00"),
        currency="EUR",
        attributes={"shelf_life_days": 180},
    )
    boundary_prop = _make_proposal(line_id="L-BND", hs_code="0901210000")
    boundary_verdict = verify_customs_z3(
        [boundary_prod],
        [boundary_prop],
        duty_exempt=True,
        formal_declaration=False,
    )
    assert boundary_verdict.verdict == VerificationVerdict.SAT
    assert boundary_verdict.duty_applicable is False

    # Above de minimis (150.01 EUR to DE) -> duty_applicable=True, SAT with formal decl
    dutiable_prod = _make_product(
        line_id="L-DUTY",
        destination_country="DE",
        unit_amount=Decimal("150.01"),
        currency="EUR",
        attributes={"shelf_life_days": 180},
    )
    dutiable_prop = _make_proposal(line_id="L-DUTY", hs_code="0901210000")
    dutiable_verdict = verify_customs_z3(
        [dutiable_prod],
        [dutiable_prop],
        duty_exempt=False,
        formal_declaration=True,
    )
    assert dutiable_verdict.verdict == VerificationVerdict.SAT
    assert dutiable_verdict.unsat_core == ()
    assert dutiable_verdict.duty_applicable is True
    assert dutiable_verdict.declared_total_eur == Decimal("150.01")

    # Corridor-specific de minimis thresholds & fallback
    assert get_de_minimis_threshold_eur("US") == Decimal("736")
    assert get_de_minimis_threshold_eur("CA") == Decimal("15")
    assert get_de_minimis_threshold_eur("CH") == Decimal("65")
    assert get_de_minimis_threshold_eur("SG") == Decimal("150")

    # Custom FX rate override with exact Decimal
    fx_prod = _make_product(
        line_id="L-FX",
        destination_country="US",
        unit_amount=Decimal("100.00"),
        currency="BRL",
        attributes={"shelf_life_days": 120},
    )
    fx_verdict = verify_customs_z3(
        [fx_prod],
        [_make_proposal(line_id="L-FX", hs_code="0901210000")],
        fx_rates_to_eur={"BRL": Decimal("0.185")},
    )
    assert fx_verdict.verdict == VerificationVerdict.SAT
    assert fx_verdict.declared_total_eur == Decimal("18.500")
    assert fx_verdict.de_minimis_threshold_eur == Decimal("736")
    assert fx_verdict.duty_applicable is False


def test_verify_customs_z3_merchant_attribute_precedence_blocks_llm_spoofing() -> None:
    # 1. LLM cannot spoof battery_wh down from merchant's 150 Wh to 50 Wh
    bat_prod = _make_product(
        line_id="L-BAT-SPOOF",
        destination_country="DE",
        attributes={"battery_wh": Decimal("150"), "un_code": "UN3480"},
    )
    bat_spoof = _make_proposal(
        line_id="L-BAT-SPOOF",
        hs_code="8507600090",
        extracted_attributes={"battery_wh": Decimal("50"), "un_code": "UN3480"},
    )
    bat_verdict = verify_customs_z3([bat_prod], [bat_spoof])
    assert bat_verdict.verdict == VerificationVerdict.UNSAT
    assert "BATTERY_WH_EXCEEDED:L-BAT-SPOOF" in bat_verdict.unsat_core

    # 2. LLM cannot spoof invalid merchant UN code to valid UN3480
    un_prod = _make_product(
        line_id="L-UN-SPOOF",
        destination_country="DE",
        attributes={"battery_wh": Decimal("50"), "un_code": "UN9999"},
    )
    un_spoof = _make_proposal(
        line_id="L-UN-SPOOF",
        hs_code="8507600090",
        extracted_attributes={"un_code": "UN3480"},
    )
    un_verdict = verify_customs_z3([un_prod], [un_spoof])
    assert un_verdict.verdict == VerificationVerdict.UNSAT
    assert "INVALID_UN_CODE:L-UN-SPOOF" in un_verdict.unsat_core

    # 3. LLM cannot inject extra fiber % to pad merchant's 95% textile to 100%
    tex_prod = _make_product(
        line_id="L-TEX-SPOOF",
        destination_country="DE",
        attributes={"cotton_pct": Decimal("60"), "polyester_pct": Decimal("35")},
    )
    tex_spoof = _make_proposal(
        line_id="L-TEX-SPOOF",
        hs_code="6109100010",
        extracted_attributes={
            "cotton_pct": Decimal("60"),
            "polyester_pct": Decimal("40"),
            "elastane_pct": Decimal("5"),
            "fiber_composition": "60% cotton, 40% polyester",
        },
    )
    tex_verdict = verify_customs_z3([tex_prod], [tex_spoof])
    assert tex_verdict.verdict == VerificationVerdict.UNSAT
    assert "TEXTILE_COMPOSITION_NOT_100:L-TEX-SPOOF" in tex_verdict.unsat_core

    # 4. LLM cannot spoof export_license_present=True over merchant's False
    lic_prod = _make_product(
        line_id="L-LIC-SPOOF",
        destination_country="DE",
        attributes={"eccn_code": "3A001", "export_license_present": False},
    )
    lic_spoof = _make_proposal(
        line_id="L-LIC-SPOOF",
        hs_code="8542319000",
        extracted_attributes={"export_license_present": True},
    )
    lic_verdict = verify_customs_z3([lic_prod], [lic_spoof])
    assert lic_verdict.verdict == VerificationVerdict.UNSAT
    assert "EXPORT_LICENSE_MISSING:L-LIC-SPOOF:8542319000" in lic_verdict.unsat_core

    # 5. Extracted attributes DO supply missing fields when merchant omitted them
    fill_prod = _make_product(
        line_id="L-FILL",
        destination_country="DE",
        attributes={},
    )
    fill_prop = _make_proposal(
        line_id="L-FILL",
        hs_code="8507600090",
        extracted_attributes={"battery_wh": Decimal("48"), "un_code": "UN3480"},
    )
    fill_verdict = verify_customs_z3([fill_prod], [fill_prop])
    assert fill_verdict.verdict == VerificationVerdict.SAT


def test_verify_customs_z3_unsat_unknown_hs_code_and_hierarchy_mismatch() -> None:
    prod = _make_product(line_id="L-HS-1", destination_country="DE")

    # (a1) Unknown HS code rejected with UNKNOWN_HS_CODE:<line_id>:<hs_code>
    unknown_prop = _make_proposal(line_id="L-HS-1", hs_code="9999999999")
    verdict = verify_customs_z3([prod], [unknown_prop])
    assert verdict.verdict == VerificationVerdict.UNSAT
    assert verdict.unsat_core == ("UNKNOWN_HS_CODE:L-HS-1:9999999999",)
    assert len(verdict.violations) == 1

    # (a2) Pydantic guard rejects mismatched chapter prefix on HSTaxonomyEntry
    with pytest.raises(ValidationError, match="chapter must match"):
        HSTaxonomyEntry(
            hs_code="8507600090",
            chapter="61",
            description="Corrupted chapter prefix entry",
        )

    # (a3) Z3 defense-in-depth catches corrupted unvalidated taxonomy entry
    corrupted_entry = HSTaxonomyEntry.model_construct(
        hs_code="8507600090",
        chapter="61",
        description="Corrupted battery entry",
        required_attributes=("battery_wh", "un_code"),
        max_battery_wh=Decimal("100"),
        prohibited_destinations=frozenset(),
        requires_export_license=False,
        keywords=("battery",),
    )
    valid_bat_prod = _make_product(
        line_id="L-HIER-1",
        destination_country="DE",
        attributes={
            "battery_wh": Decimal("50"),
            "un_code": "UN3480",
            "cotton_pct": Decimal("100"),
        },
    )
    hier_prop = _make_proposal(line_id="L-HIER-1", hs_code="8507600090")
    hier_verdict = verify_customs_z3(
        [valid_bat_prod],
        [hier_prop],
        taxonomy=(corrupted_entry,),
    )
    assert hier_verdict.verdict == VerificationVerdict.UNSAT
    assert "HIERARCHY_MISMATCH:L-HIER-1:8507600090" in hier_verdict.unsat_core


def test_verify_customs_z3_unsat_textile_fiber_composition_invariants() -> None:
    # (b1) Missing fiber composition (Ch. 61 and Ch. 62)
    for hs_code in ("6109100010", "6203423100"):
        prod = _make_product(line_id="L-TEX", attributes={})
        verdict = verify_customs_z3(
            [prod],
            [_make_proposal(line_id="L-TEX", hs_code=hs_code)],
        )
        assert verdict.verdict == VerificationVerdict.UNSAT
        assert "MISSING_ATTRIBUTE:L-TEX:fiber_composition" in verdict.unsat_core

    # (b2) 60% cotton + 35% polyester = 95% != 100% (dict keys and string form)
    for attrs in (
        {"cotton_pct": Decimal("60"), "polyester_pct": Decimal("35")},
        {"fiber_composition": "60% cotton, 35% polyester"},
        {"fiber_composition": "cotton:60,polyester:35"},
    ):
        prod = _make_product(line_id="L-95", attributes=attrs)
        verdict = verify_customs_z3(
            [prod],
            [_make_proposal(line_id="L-95", hs_code="6109100010")],
        )
        assert verdict.verdict == VerificationVerdict.UNSAT
        assert "TEXTILE_COMPOSITION_NOT_100:L-95" in verdict.unsat_core

    # (b3) Sum > 100% (60% cotton + 45% polyester = 105%)
    over_prod = _make_product(
        line_id="L-105",
        attributes={"cotton_pct": Decimal("60"), "polyester_pct": Decimal("45")},
    )
    over_verdict = verify_customs_z3(
        [over_prod],
        [_make_proposal(line_id="L-105", hs_code="6110209100")],
    )
    assert over_verdict.verdict == VerificationVerdict.UNSAT
    assert "TEXTILE_COMPOSITION_NOT_100:L-105" in over_verdict.unsat_core

    # (b4) Out-of-range fiber percentage (<= 0 or > 100)
    zero_fiber_prod = _make_product(
        line_id="L-ZERO-F",
        attributes={"cotton_pct": Decimal("100"), "elastane_pct": Decimal("0")},
    )
    zero_fiber_verdict = verify_customs_z3(
        [zero_fiber_prod],
        [_make_proposal(line_id="L-ZERO-F", hs_code="6203423100")],
    )
    assert zero_fiber_verdict.verdict == VerificationVerdict.UNSAT
    assert "INVALID_FIBER_PCT:L-ZERO-F:elastane_pct" in zero_fiber_verdict.unsat_core

    neg_fiber_prod = _make_product(
        line_id="L-NEG-F",
        attributes={"cotton_pct": Decimal("-10"), "polyester_pct": Decimal("110")},
    )
    neg_fiber_verdict = verify_customs_z3(
        [neg_fiber_prod],
        [_make_proposal(line_id="L-NEG-F", hs_code="6201401000")],
    )
    assert neg_fiber_verdict.verdict == VerificationVerdict.UNSAT
    assert "INVALID_FIBER_PCT:L-NEG-F:cotton_pct" in neg_fiber_verdict.unsat_core
    assert "INVALID_FIBER_PCT:L-NEG-F:polyester_pct" in neg_fiber_verdict.unsat_core

    # (b5) Unparseable fiber composition
    for bad_attrs in (
        {"fiber_composition": "pure organic fabric"},
        {"fiber_composition": ""},
        {"cotton_pct": "not-a-number"},
    ):
        bad_prod = _make_product(line_id="L-BAD-F", attributes=bad_attrs)
        bad_verdict = verify_customs_z3(
            [bad_prod],
            [_make_proposal(line_id="L-BAD-F", hs_code="6109100010")],
        )
        assert bad_verdict.verdict == VerificationVerdict.UNSAT
        assert "INVALID_FIBER_COMPOSITION:L-BAD-F" in bad_verdict.unsat_core

    # (b6) Exact 100.00% passes across formats
    for exact_attrs in (
        {"cotton_pct": Decimal("60.00"), "polyester_pct": Decimal("40.00")},
        {"fiber_composition": "33.33% cotton, 33.33% polyester, 33.34% elastane"},
        {"fiber_composition": "cotton:65.50,polyester:34.50"},
    ):
        ok_prod = _make_product(line_id="L-100", attributes=exact_attrs)
        ok_verdict = verify_customs_z3(
            [ok_prod],
            [_make_proposal(line_id="L-100", hs_code="6109100010")],
        )
        assert ok_verdict.verdict == VerificationVerdict.SAT
        assert ok_verdict.unsat_core == ()


def test_verify_customs_z3_duplicate_fiber_label_not_dropped() -> None:
    # Regression: repeated fiber names sharing an unsat_core label must not drop constraints
    dup_prod = _make_product(
        line_id="L-DUP-COT",
        attributes={"fiber_composition": "100% cotton, 0% cotton"},
    )
    verdict = verify_customs_z3(
        [dup_prod],
        [_make_proposal(line_id="L-DUP-COT", hs_code="6109100010")],
    )
    assert verdict.verdict == VerificationVerdict.UNSAT
    assert "INVALID_FIBER_PCT:L-DUP-COT:cotton" in verdict.unsat_core
    assert any("cotton" in msg for msg in verdict.violations)


def test_verify_customs_z3_unsat_lithium_battery_and_un_code_invariants() -> None:
    # (c1) Missing battery_wh
    missing_wh = _make_product(line_id="L-B1", attributes={"un_code": "UN3480"})
    v_missing = verify_customs_z3(
        [missing_wh],
        [_make_proposal(line_id="L-B1", hs_code="8507600090")],
    )
    assert v_missing.verdict == VerificationVerdict.UNSAT
    assert "MISSING_ATTRIBUTE:L-B1:battery_wh" in v_missing.unsat_core

    # (c2) Non-positive or unparseable battery_wh
    for bad_wh in (Decimal("0"), Decimal("-15.5"), "not_wh"):
        prod = _make_product(
            line_id="L-B2",
            attributes={"battery_wh": bad_wh, "un_code": "UN3480"},
        )
        verdict = verify_customs_z3(
            [prod],
            [_make_proposal(line_id="L-B2", hs_code="8507600090")],
        )
        assert verdict.verdict == VerificationVerdict.UNSAT
        assert "INVALID_BATTERY_WH:L-B2" in verdict.unsat_core

    # (c3) Exceeding max_battery_wh (100.01 Wh > 100 Wh)
    over_wh = _make_product(
        line_id="L-B3",
        attributes={"battery_wh": Decimal("100.01"), "un_code": "UN3481"},
    )
    v_over = verify_customs_z3(
        [over_wh],
        [_make_proposal(line_id="L-B3", hs_code="8517130000")],
    )
    assert v_over.verdict == VerificationVerdict.UNSAT
    assert "BATTERY_WH_EXCEEDED:L-B3" in v_over.unsat_core

    # (c4) Exact boundary 100.00 Wh passes
    exact_wh = _make_product(
        line_id="L-B4",
        attributes={"battery_wh": Decimal("100.00"), "un_code": "UN3480"},
    )
    v_exact = verify_customs_z3(
        [exact_wh],
        [_make_proposal(line_id="L-B4", hs_code="8507600090")],
    )
    assert v_exact.verdict == VerificationVerdict.SAT
    assert v_exact.unsat_core == ()

    # (c5) Missing UN code
    missing_un = _make_product(
        line_id="L-B5",
        attributes={"battery_wh": Decimal("50")},
    )
    v_no_un = verify_customs_z3(
        [missing_un],
        [_make_proposal(line_id="L-B5", hs_code="8518300090")],
    )
    assert v_no_un.verdict == VerificationVerdict.UNSAT
    assert "MISSING_ATTRIBUTE:L-B5:un_code" in v_no_un.unsat_core

    # (c6) Invalid UN code
    for bad_un in ("UN1234", "UN3482", "INVALID"):
        bad_un_prod = _make_product(
            line_id="L-B6",
            attributes={"battery_wh": Decimal("50"), "un_code": bad_un},
        )
        v_bad_un = verify_customs_z3(
            [bad_un_prod],
            [_make_proposal(line_id="L-B6", hs_code="8507600090")],
        )
        assert v_bad_un.verdict == VerificationVerdict.UNSAT
        assert "INVALID_UN_CODE:L-B6" in v_bad_un.unsat_core

    # (c7) All valid lithium UN codes pass (including lowercase/spaced input)
    for valid_un in (*sorted(VALID_LITHIUM_UN_CODES), "un 3091"):
        ok_un_prod = _make_product(
            line_id="L-B7",
            attributes={"battery_wh": Decimal("25"), "un_code": valid_un},
        )
        v_ok = verify_customs_z3(
            [ok_un_prod],
            [_make_proposal(line_id="L-B7", hs_code="8507600090")],
        )
        assert v_ok.verdict == VerificationVerdict.SAT


def test_verify_customs_z3_unsat_prohibited_destination_and_export_license() -> None:
    # (d1) Prohibited destination embargoes
    embargo_cases: tuple[tuple[str, str, dict[str, AttributeValue]], ...] = (
        ("8507600090", "IR", {"battery_wh": Decimal("50"), "un_code": "UN3480"}),
        ("6109100010", "KP", {"cotton_pct": Decimal("100")}),
        (
            "8542319000",
            "RU",
            {"eccn_code": "3A001", "export_license_number": "LIC-001"},
        ),
        (
            "9013200000",
            "BY",
            {
                "eccn_code": "6A005",
                "wavelength_nm": 1064,
                "export_license_present": True,
            },
        ),
    )
    for hs_code, dest, attrs in embargo_cases:
        prod = _make_product(
            line_id="L-EMB",
            destination_country=dest,
            attributes=attrs,
        )
        verdict = verify_customs_z3(
            [prod],
            [_make_proposal(line_id="L-EMB", hs_code=hs_code)],
        )
        assert verdict.verdict == VerificationVerdict.UNSAT
        assert f"PROHIBITED_DESTINATION:L-EMB:{dest}" in verdict.unsat_core

    # (d2) Missing mandatory export license on dual-use & industrial chemical HS codes
    license_cases: tuple[tuple[str, dict[str, AttributeValue]], ...] = (
        ("3824999699", {"sds_present": True, "cas_number": "67-64-1"}),
        ("8542319000", {"eccn_code": "3A001"}),
        ("9013200000", {"eccn_code": "6A005", "wavelength_nm": 1064}),
    )
    for hs_code, base_attrs in license_cases:
        prod = _make_product(
            line_id="L-LIC",
            destination_country="DE",
            attributes={**base_attrs, "export_license_number": "   "},
        )
        verdict = verify_customs_z3(
            [prod],
            [_make_proposal(line_id="L-LIC", hs_code=hs_code)],
        )
        assert verdict.verdict == VerificationVerdict.UNSAT
        assert f"EXPORT_LICENSE_MISSING:L-LIC:{hs_code}" in verdict.unsat_core

    # (d3) Valid export license passes across all supported license keys
    for lic_attr in (
        {"export_license_number": "BAFA-2026-881"},
        {"export_license_id": "EXP-991"},
        {"export_license": "LIC-DUAL-7"},
        {"export_license_present": True},
    ):
        ok_prod = _make_product(
            line_id="L-LIC-OK",
            destination_country="DE",
            attributes={"eccn_code": "3A001", **lic_attr},
        )
        v_ok = verify_customs_z3(
            [ok_prod],
            [_make_proposal(line_id="L-LIC-OK", hs_code="8542319000")],
        )
        assert v_ok.verdict == VerificationVerdict.SAT

    # (d4) Simultaneous violations are ALL extracted into unsat_core
    multi_bad = _make_product(
        line_id="L-MULTI",
        destination_country="SY",
        attributes={},
    )
    v_multi = verify_customs_z3(
        [multi_bad],
        [_make_proposal(line_id="L-MULTI", hs_code="9013200000")],
    )
    assert v_multi.verdict == VerificationVerdict.UNSAT
    assert set(v_multi.unsat_core) == {
        "EXPORT_LICENSE_MISSING:L-MULTI:9013200000",
        "MISSING_ATTRIBUTE:L-MULTI:eccn_code",
        "MISSING_ATTRIBUTE:L-MULTI:wavelength_nm",
        "PROHIBITED_DESTINATION:L-MULTI:SY",
    }


def test_verify_customs_z3_unsat_de_minimis_cap_conservation_weight_and_guards() -> None:
    coffee = _make_product(
        line_id="L-VAL",
        destination_country="DE",
        quantity=1,
        unit_amount=Decimal("150.01"),
        currency="EUR",
        net_weight_kg=Decimal("1.50"),
        attributes={"shelf_life_days": 365},
    )
    coffee_prop = _make_proposal(line_id="L-VAL", hs_code="0901210000")

    # (e1) de minimis breach when duty_exempt=True
    v_demin = verify_customs_z3([coffee], [coffee_prop], duty_exempt=True)
    assert v_demin.verdict == VerificationVerdict.UNSAT
    assert v_demin.duty_applicable is True
    assert "DE_MINIMIS_EXCEEDED" in v_demin.unsat_core

    # (e2) formal_declaration=False above de minimis
    v_formal = verify_customs_z3([coffee], [coffee_prop], formal_declaration=False)
    assert v_formal.verdict == VerificationVerdict.UNSAT
    assert "FORMAL_DECLARATION_REQUIRED" in v_formal.unsat_core

    # (e3) Declaration cap exceeded vs exact boundary
    v_cap_fail = verify_customs_z3(
        [coffee],
        [coffee_prop],
        max_declaration_value_eur=Decimal("150.00"),
    )
    assert v_cap_fail.verdict == VerificationVerdict.UNSAT
    assert "DECLARATION_CAP_EXCEEDED" in v_cap_fail.unsat_core

    v_cap_ok = verify_customs_z3(
        [coffee],
        [coffee_prop],
        max_declaration_value_eur=Decimal("150.01"),
    )
    assert v_cap_ok.verdict == VerificationVerdict.SAT

    # (e4) EUR value conservation mismatch
    v_val_mis = verify_customs_z3(
        [coffee],
        [coffee_prop],
        declared_total_eur=Decimal("150.00"),
    )
    assert v_val_mis.verdict == VerificationVerdict.UNSAT
    assert "VALUE_CONSERVATION_MISMATCH" in v_val_mis.unsat_core

    # (e5) Net weight conservation mismatch
    v_wt_mis = verify_customs_z3(
        [coffee],
        [coffee_prop],
        declared_net_weight_kg=Decimal("1.49"),
    )
    assert v_wt_mis.verdict == VerificationVerdict.UNSAT
    assert "WEIGHT_CONSERVATION_MISMATCH" in v_wt_mis.unsat_core

    # (e6) Non-positive net weight (net_weight_kg == 0)
    zero_wt_prod = _make_product(
        line_id="L-ZERO-W",
        net_weight_kg=Decimal("0"),
        attributes={"shelf_life_days": 365},
    )
    v_zero_wt = verify_customs_z3(
        [zero_wt_prod],
        [_make_proposal(line_id="L-ZERO-W", hs_code="0901210000")],
    )
    assert v_zero_wt.verdict == VerificationVerdict.UNSAT
    assert "NON_POSITIVE_NET_WEIGHT:L-ZERO-W" in v_zero_wt.unsat_core

    # (e7) Zero declared value
    zero_val_prod = _make_product(
        line_id="L-ZERO-V",
        unit_amount=Decimal("0"),
        attributes={"shelf_life_days": 365},
    )
    v_zero_val = verify_customs_z3(
        [zero_val_prod],
        [_make_proposal(line_id="L-ZERO-V", hs_code="0901210000")],
    )
    assert v_zero_val.verdict == VerificationVerdict.UNSAT
    assert "ZERO_DECLARED_VALUE:L-ZERO-V" in v_zero_val.unsat_core
    assert "ZERO_DECLARED_TOTAL" in v_zero_val.unsat_core

    # (e8) Structural checks: unsupported currency, missing/unknown/duplicate/low-conf
    brl_prod = _make_product(
        line_id="L-BRL",
        currency="BRL",
        attributes={"shelf_life_days": 100},
    )
    v_struct = verify_customs_z3(
        [brl_prod],
        [
            _make_proposal(line_id="L-GHOST", hs_code="0901210000"),
        ],
    )
    assert v_struct.verdict == VerificationVerdict.UNSAT
    assert "UNSUPPORTED_CURRENCY:L-BRL:BRL" in v_struct.unsat_core
    assert "MISSING_PROPOSAL:L-BRL" in v_struct.unsat_core
    assert "UNKNOWN_LINE_ID:L-GHOST" in v_struct.unsat_core

    v_dup_low = verify_customs_z3(
        [coffee],
        [
            _make_proposal(line_id="L-VAL", hs_code="0901210000", confidence=0.60),
            _make_proposal(line_id="L-VAL", hs_code="0902100000", confidence=0.90),
        ],
        min_confidence=0.75,
    )
    assert v_dup_low.verdict == VerificationVerdict.UNSAT
    assert "DUPLICATE_LINE_PROPOSAL:L-VAL" in v_dup_low.unsat_core
    assert "LOW_CONFIDENCE:L-VAL" in v_dup_low.unsat_core

    # Compliance verifier wrapper converts verdict to SymbolicCheckResult
    comp_verifier = make_customs_compliance_verifier(coffee, duty_exempt=True)
    sym_res = comp_verifier(coffee_prop)
    assert sym_res.verdict == VerificationVerdict.UNSAT
    assert "DE_MINIMIS_EXCEEDED" in sym_res.unsat_core

    # (e9) Defensive ValueError guards
    with pytest.raises(ValueError, match="products must not be empty"):
        verify_customs_z3([], [])
    with pytest.raises(ValueError, match="Duplicate product line_id"):
        verify_customs_z3([coffee, coffee], [coffee_prop])
    with pytest.raises(ValueError, match="de_minimis_threshold_eur"):
        verify_customs_z3(
            [coffee],
            [coffee_prop],
            de_minimis_threshold_eur=Decimal("-1"),
        )
    with pytest.raises(ValueError, match="max_declaration_value_eur"):
        verify_customs_z3(
            [coffee],
            [coffee_prop],
            max_declaration_value_eur=Decimal("0"),
        )
    with pytest.raises(ValueError, match="FX rate"):
        verify_customs_z3(
            [coffee],
            [coffee_prop],
            fx_rates_to_eur={"USD": Decimal("0")},
        )
    with pytest.raises(ValueError, match="declared_total_eur"):
        verify_customs_z3(
            [coffee],
            [coffee_prop],
            declared_total_eur=Decimal("-5"),
        )
    with pytest.raises(ValueError, match="declared_net_weight_kg"):
        verify_customs_z3(
            [coffee],
            [coffee_prop],
            declared_net_weight_kg=Decimal("-1"),
        )


# ---------------------------------------------------------------------------
# Section 3: Hypothesis Property-Based Soundness Verification
# ---------------------------------------------------------------------------

_DEST_CHOICES = ("DE", "US", "CA", "CH", "JP", "IR", "KP", "SY", "RU", "BY")
_CURR_CHOICES = ("EUR", "USD", "GBP")
_FX_MAP = {"EUR": Decimal("1"), "USD": Decimal("0.92"), "GBP": Decimal("1.17")}
_REGISTRY_BY_CODE = {entry.hs_code: entry for entry in DEFAULT_HS_TAXONOMY}


@st.composite
def _customs_scenario_strategy(draw: st.DrawFn) -> dict[str, Any]:
    category = draw(
        st.sampled_from(("textile", "battery", "dual_use", "coffee", "unknown"))
    )
    destination = draw(st.sampled_from(_DEST_CHOICES))
    currency = draw(st.sampled_from(_CURR_CHOICES))
    quantity = draw(st.integers(min_value=1, max_value=4))
    unit_cents = draw(st.integers(min_value=0, max_value=25000))
    unit_amount = Decimal(unit_cents) / Decimal("100")
    weight_grams = draw(st.integers(min_value=0, max_value=5000))
    net_weight_kg = Decimal(weight_grams) / Decimal("1000")
    duty_exempt = draw(st.booleans())
    use_cap = draw(st.booleans())
    cap_eur = (
        Decimal(draw(st.integers(min_value=50, max_value=600))) if use_cap else None
    )
    mismatch_value = draw(st.booleans())

    attrs: dict[str, AttributeValue] = {}
    if category == "textile":
        hs_code = draw(st.sampled_from(("6109100010", "6203423100")))
        fiber_mode = draw(st.sampled_from(("missing", "exact_100", "random_pair")))
        if fiber_mode == "exact_100":
            c_pct = draw(st.integers(min_value=1, max_value=99))
            attrs["cotton_pct"] = Decimal(c_pct)
            attrs["polyester_pct"] = Decimal(100 - c_pct)
        elif fiber_mode == "random_pair":
            c_pct = draw(st.integers(min_value=-5, max_value=110))
            p_pct = draw(st.integers(min_value=0, max_value=100))
            attrs["cotton_pct"] = Decimal(c_pct)
            attrs["polyester_pct"] = Decimal(p_pct)
    elif category == "battery":
        hs_code = draw(st.sampled_from(("8507600090", "8517130000", "8518300090")))
        wh_mode = draw(st.sampled_from(("missing", "value")))
        if wh_mode == "value":
            wh_tenths = draw(st.integers(min_value=-50, max_value=1500))
            attrs["battery_wh"] = Decimal(wh_tenths) / Decimal("10")
        un_choice = draw(
            st.sampled_from((None, "UN3480", "UN3481", "UN3090", "UN3091", "UN1234"))
        )
        if un_choice is not None:
            attrs["un_code"] = un_choice
    elif category == "dual_use":
        hs_code = "8542319000"
        if draw(st.booleans()):
            attrs["eccn_code"] = "3A001"
        if draw(st.booleans()):
            attrs["export_license_number"] = "BAFA-2026-100"
    elif category == "coffee":
        hs_code = "0901210000"
        if draw(st.booleans()):
            attrs["shelf_life_days"] = 365
    else:
        hs_code = "9999999999"

    line_eur = unit_amount * Decimal(quantity) * _FX_MAP[currency]
    declared_total_eur: Decimal | None = None
    if mismatch_value:
        declared_total_eur = line_eur + Decimal("1.00")

    return {
        "category": category,
        "hs_code": hs_code,
        "destination": destination,
        "currency": currency,
        "quantity": quantity,
        "unit_amount": unit_amount,
        "net_weight_kg": net_weight_kg,
        "duty_exempt": duty_exempt,
        "cap_eur": cap_eur,
        "declared_total_eur": declared_total_eur,
        "attrs": attrs,
    }


def _oracle_expected_violations(scenario: dict[str, Any]) -> tuple[set[str], Decimal]:
    """Independent pure-Decimal regulatory oracle for verify_customs_z3."""
    lid = "L-HYP"
    expected: set[str] = set()
    hs_code: str = scenario["hs_code"]
    destination: str = scenario["destination"]
    currency: str = scenario["currency"]
    quantity: int = scenario["quantity"]
    unit_amount: Decimal = scenario["unit_amount"]
    net_weight_kg: Decimal = scenario["net_weight_kg"]
    duty_exempt: bool = scenario["duty_exempt"]
    cap_eur: Decimal | None = scenario["cap_eur"]
    declared_total_eur: Decimal | None = scenario["declared_total_eur"]
    attrs: dict[str, AttributeValue] = scenario["attrs"]

    if net_weight_kg <= Decimal("0"):
        expected.add(f"NON_POSITIVE_NET_WEIGHT:{lid}")

    line_eur = unit_amount * Decimal(quantity) * _FX_MAP[currency]
    if line_eur <= Decimal("0"):
        expected.add(f"ZERO_DECLARED_VALUE:{lid}")

    effective_total = (
        declared_total_eur if declared_total_eur is not None else line_eur
    )
    if declared_total_eur is not None and declared_total_eur != line_eur:
        expected.add("VALUE_CONSERVATION_MISMATCH")
    if effective_total <= Decimal("0"):
        expected.add("ZERO_DECLARED_TOTAL")

    threshold = get_de_minimis_threshold_eur(destination)
    if duty_exempt and effective_total > threshold:
        expected.add("DE_MINIMIS_EXCEEDED")
    if cap_eur is not None and effective_total > cap_eur:
        expected.add("DECLARATION_CAP_EXCEEDED")

    entry = _REGISTRY_BY_CODE.get(hs_code)
    if entry is None:
        expected.add(f"UNKNOWN_HS_CODE:{lid}:{hs_code}")
        return expected, effective_total

    if entry.is_textile_chapter:
        pct_keys = sorted(k for k in attrs if k.endswith("_pct"))
        if not pct_keys:
            expected.add(f"MISSING_ATTRIBUTE:{lid}:fiber_composition")
        else:
            total_pct = Decimal("0")
            for k in pct_keys:
                val = Decimal(str(attrs[k]))
                if val <= Decimal("0") or val > Decimal("100"):
                    expected.add(f"INVALID_FIBER_PCT:{lid}:{k}")
                total_pct += val
            if total_pct != Decimal("100"):
                expected.add(f"TEXTILE_COMPOSITION_NOT_100:{lid}")

    if entry.is_battery_entry:
        raw_wh = attrs.get("battery_wh")
        if raw_wh is None:
            expected.add(f"MISSING_ATTRIBUTE:{lid}:battery_wh")
        else:
            wh_dec = Decimal(str(raw_wh))
            if wh_dec <= Decimal("0"):
                expected.add(f"INVALID_BATTERY_WH:{lid}")
            if entry.max_battery_wh is not None and wh_dec > entry.max_battery_wh:
                expected.add(f"BATTERY_WH_EXCEEDED:{lid}")

    for req_attr in entry.required_attributes:
        if req_attr in {"fiber_composition", "battery_wh"}:
            continue
        raw_val = attrs.get(req_attr)
        if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
            expected.add(f"MISSING_ATTRIBUTE:{lid}:{req_attr}")
        elif req_attr == "un_code" and entry.is_battery_entry:
            if str(raw_val).replace(" ", "").upper() not in VALID_LITHIUM_UN_CODES:
                expected.add(f"INVALID_UN_CODE:{lid}")

    if destination in entry.prohibited_destinations:
        expected.add(f"PROHIBITED_DESTINATION:{lid}:{destination}")
    if entry.requires_export_license and "export_license_number" not in attrs:
        expected.add(f"EXPORT_LICENSE_MISSING:{lid}:{entry.hs_code}")

    return expected, effective_total


@seed(20260301)
@settings(max_examples=100, deadline=None)
@given(scenario=_customs_scenario_strategy())
def test_hypothesis_verify_customs_z3_soundness(scenario: dict[str, Any]) -> None:
    prod = _make_product(
        line_id="L-HYP",
        sku_id="SKU-HYP",
        raw_description="Generated customs test line",
        destination_country=scenario["destination"],
        quantity=scenario["quantity"],
        unit_amount=scenario["unit_amount"],
        currency=scenario["currency"],
        net_weight_kg=scenario["net_weight_kg"],
        attributes=scenario["attrs"],
    )
    prop = _make_proposal(
        line_id="L-HYP",
        hs_code=scenario["hs_code"],
        confidence=0.92,
    )

    verdict = verify_customs_z3(
        [prod],
        [prop],
        declared_total_eur=scenario["declared_total_eur"],
        duty_exempt=scenario["duty_exempt"],
        max_declaration_value_eur=scenario["cap_eur"],
    )
    expected_violations, expected_total = _oracle_expected_violations(scenario)
    expected_threshold = get_de_minimis_threshold_eur(scenario["destination"])

    assert verdict.declared_total_eur == expected_total
    assert verdict.de_minimis_threshold_eur == expected_threshold
    assert verdict.duty_applicable == (expected_total > expected_threshold)

    if verdict.verdict == VerificationVerdict.SAT:
        # Soundness: SAT never violates any regulatory invariant
        assert expected_violations == set()
        assert verdict.unsat_core == ()
        assert verdict.violations == ()
    else:
        # Completeness: UNSAT always emits exact non-empty unsat_core
        assert verdict.verdict == VerificationVerdict.UNSAT
        assert len(verdict.unsat_core) >= 1
        assert len(verdict.violations) == len(verdict.unsat_core)
        assert set(verdict.unsat_core) == expected_violations


# ---------------------------------------------------------------------------
# Section 4: End-to-End Clearance + FSM + DuckDB Audit Trail Integration
# ---------------------------------------------------------------------------


async def test_e2e_customs_clearance_async_sat_to_customs_cleared_fsm_and_duckdb(
    tmp_path: Path,
) -> None:
    order_id = "ORD-E2E-SAT-1"
    slotted_snap = OrderLifecycleFSM.create_snapshot(
        order_id=order_id,
        initial_state=OrderState.SLOTTED,
    )

    # Line 1 resolves deterministically; Line 2 triggers CEGIS repair fallback
    p_det = _make_product(
        line_id="L-01",
        sku_id="SKU-TEE-1",
        raw_description="Knitted cotton jersey T-shirt 100% cotton",
        destination_country="DE",
        quantity=2,
        unit_amount=Decimal("25.00"),
        currency="EUR",
        net_weight_kg=Decimal("0.40"),
    )
    p_amb = _make_product(
        line_id="L-02",
        sku_id="SKU-MYST-2",
        raw_description="Compact travel utility kit gift parcel",
        destination_country="DE",
        quantity=1,
        unit_amount=Decimal("45.00"),
        currency="EUR",
        net_weight_kg=Decimal("0.30"),
    )

    captured: list[dict[str, Any]] = []
    bad_iter1 = {
        "line_id": "L-02",
        "hs_code": "9999999999",
        "confidence": 0.90,
        "rationale": "Hallucinated tariff code.",
        "extracted_attributes": {},
    }
    good_iter2 = {
        "line_id": "L-02",
        "hs_code": "8507600090",
        "confidence": 0.92,
        "rationale": "Repaired to lithium-ion power bank.",
        "extracted_attributes": {"battery_wh": "50", "un_code": "UN3480"},
    }
    transport = _make_mock_transport(
        [_ollama_ok(bad_iter1), _ollama_ok(good_iter2)],
        captured,
    )
    client = OllamaProposalClient(
        CEGISConfig(max_iters=3),
        transport=transport,
    )

    db_path = tmp_path / "customs_sat_audit.duckdb"
    with DuckDBAuditStore(db_path) as store:
        report = await evaluate_customs_clearance_async(
            order_id=order_id,
            products=[p_amb, p_det],
            duty_exempt=True,
            proposal_client=client,
            audit_store=store,
            cegis_config=CEGISConfig(max_iters=3),
            trace_id="trace-e2e-sat-final",
            clock=_deterministic_clock(),
        )

        assert report.verdict.verdict == VerificationVerdict.SAT
        assert report.verdict.declared_total_eur == Decimal("95.00")
        assert report.verdict.duty_applicable is False
        assert report.used_semantic_fallback is True
        assert report.recommended_target_state == OrderState.CUSTOMS_CLEARED
        assert report.synthesized_event.target_state == OrderState.CUSTOMS_CLEARED
        assert len(report.mapping_results) == 2
        assert report.mapping_results[0].source == "deterministic"
        assert report.mapping_results[1].source == "cegis"
        assert len(report.audit_trace_ids) == 2

        # Wire report directly into OrderLifecycleFSM (SLOTTED -> CUSTOMS_CLEARED)
        transition = apply_customs_event(slotted_snap, report)
        assert transition.applied is True
        assert transition.deduplicated is False
        assert transition.previous_state == OrderState.SLOTTED
        assert transition.current_state == OrderState.CUSTOMS_CLEARED

        # Applying the same synthesized event again is idempotent
        replay = apply_customs_event(transition.snapshot, report.synthesized_event)
        assert replay.applied is False
        assert replay.deduplicated is True
        assert replay.current_state == OrderState.CUSTOMS_CLEARED

    # Reopen DuckDB file and verify persisted audit trail integrity
    with DuckDBAuditStore(db_path) as reopened:
        all_rows = reopened.get_by_order(order_id)
        assert len(all_rows) == 3
        assert all(r.node == PipelineNode.CUSTOMS_TAXONOMY for r in all_rows)
        cegis_rows = reopened.get_trace(f"customs-map-{order_id}-L-02")
        assert [r.verdict for r in cegis_rows] == [
            VerificationVerdict.UNSAT,
            VerificationVerdict.SAT,
        ]
        final_rows = reopened.get_trace("trace-e2e-sat-final")
        assert len(final_rows) == 1
        assert final_rows[0].verdict == VerificationVerdict.SAT
        assert json.loads(final_rows[0].unsat_core_json) == []


async def test_e2e_customs_clearance_async_unsat_to_hold_customs_and_recovery(
    tmp_path: Path,
) -> None:
    order_id = "ORD-E2E-HOLD-1"
    slotted_snap = OrderLifecycleFSM.create_snapshot(
        order_id=order_id,
        initial_state=OrderState.SLOTTED,
    )

    # Non-compliant shipment: battery exceeds 100 Wh and prohibited destination IR
    bad_prod = _make_product(
        line_id="L-HOLD-1",
        raw_description="Lithium-ion rechargeable power bank 140Wh UN3480",
        destination_country="IR",
        unit_amount=Decimal("80.00"),
        currency="EUR",
    )

    db_path = tmp_path / "customs_hold_audit.duckdb"
    with DuckDBAuditStore(db_path) as store:
        hold_report = await evaluate_customs_clearance_async(
            order_id=order_id,
            products=[bad_prod],
            audit_store=store,
            trace_id="trace-e2e-hold-1",
            clock=_deterministic_clock(),
        )
        assert hold_report.verdict.verdict == VerificationVerdict.UNSAT
        assert "BATTERY_WH_EXCEEDED:L-HOLD-1" in hold_report.verdict.unsat_core
        assert "PROHIBITED_DESTINATION:L-HOLD-1:IR" in hold_report.verdict.unsat_core
        assert hold_report.recommended_target_state == OrderState.HOLD_CUSTOMS
        assert hold_report.synthesized_event.target_state == OrderState.HOLD_CUSTOMS

        # Transition SLOTTED -> HOLD_CUSTOMS
        hold_tr = apply_customs_event(slotted_snap, hold_report)
        assert hold_tr.applied is True
        assert hold_tr.previous_state == OrderState.SLOTTED
        assert hold_tr.current_state == OrderState.HOLD_CUSTOMS

        # Remediate declaration and clear via sync evaluate_customs_clearance
        fixed_prod = _make_product(
            line_id="L-HOLD-1",
            raw_description="Lithium-ion rechargeable power bank 74Wh UN3480",
            destination_country="DE",
            unit_amount=Decimal("80.00"),
            currency="EUR",
        )
        clear_report = evaluate_customs_clearance(
            order_id=order_id,
            products=[fixed_prod],
            audit_store=store,
            trace_id="trace-e2e-hold-1",
            clock=_deterministic_clock(),
        )
        assert clear_report.verdict.verdict == VerificationVerdict.SAT
        assert clear_report.recommended_target_state == OrderState.CUSTOMS_CLEARED

        # Transition HOLD_CUSTOMS -> CUSTOMS_CLEARED
        clear_tr = apply_customs_event(hold_tr.snapshot, clear_report)
        assert clear_tr.applied is True
        assert clear_tr.previous_state == OrderState.HOLD_CUSTOMS
        assert clear_tr.current_state == OrderState.CUSTOMS_CLEARED

        # Verify monotonic DuckDB audit trace on the same trace_id
        rows = store.get_trace("trace-e2e-hold-1")
        assert len(rows) == 2
        assert [r.iteration for r in rows] == [1, 2]
        assert [r.verdict for r in rows] == [
            VerificationVerdict.UNSAT,
            VerificationVerdict.SAT,
        ]

    # Illegal FSM transition guard (CREATED -> CUSTOMS_CLEARED must fail)
    created_snap = OrderLifecycleFSM.create_snapshot(
        order_id=order_id,
        initial_state=OrderState.CREATED,
    )
    with pytest.raises(FSMTransitionError) as exc_info:
        apply_customs_event(created_snap, clear_report)
    assert exc_info.value.code == FSMErrorCode.ILLEGAL_TRANSITION


def test_customs_domain_model_invariants_and_public_exports() -> None:
    # CustomsComplianceVerdict rejects SCHEMA_ERROR and inconsistent core/violations
    with pytest.raises(ValidationError, match="SAT or UNSAT"):
        CustomsComplianceVerdict(
            verdict=VerificationVerdict.SCHEMA_ERROR,
            unsat_core=("SCHEMA_ERROR",),
            duty_applicable=False,
            declared_total_eur=Decimal("10"),
            de_minimis_threshold_eur=Decimal("150"),
            violations=("Schema error",),
        )
    with pytest.raises(ValidationError, match="SAT verdict must have empty"):
        CustomsComplianceVerdict(
            verdict=VerificationVerdict.SAT,
            unsat_core=("LEAK",),
            duty_applicable=False,
            declared_total_eur=Decimal("10"),
            de_minimis_threshold_eur=Decimal("150"),
            violations=(),
        )
    with pytest.raises(ValidationError, match="non-empty unsat_core"):
        CustomsComplianceVerdict(
            verdict=VerificationVerdict.UNSAT,
            unsat_core=(),
            duty_applicable=False,
            declared_total_eur=Decimal("10"),
            de_minimis_threshold_eur=Decimal("150"),
            violations=("Missing core",),
        )

    # CustomsMappingResult rejects unsorted candidates or missing selected code
    c_low = _make_proposal(line_id="L-1", hs_code="6109100010", confidence=0.50)
    c_high = _make_proposal(line_id="L-1", hs_code="8507600090", confidence=0.90)
    with pytest.raises(ValidationError, match="ordered by confidence desc"):
        CustomsMappingResult(line_id="L-1", candidates=(c_low, c_high))
    with pytest.raises(ValidationError, match="must appear in candidates"):
        CustomsMappingResult(
            line_id="L-1",
            candidates=(c_high,),
            selected=c_low,
        )

    # CustomsClearanceReport rejects conflicting target state
    sat_verdict = CustomsComplianceVerdict(
        verdict=VerificationVerdict.SAT,
        unsat_core=(),
        duty_applicable=False,
        declared_total_eur=Decimal("50"),
        de_minimis_threshold_eur=Decimal("150"),
        violations=(),
    )
    hold_evt = OrderEvent(
        event_id="EVT-BAD-1",
        order_id="ORD-M1",
        target_state=OrderState.HOLD_CUSTOMS,
        occurred_at_utc=BASE_UTC,
        source="customs_compliance",
        reason="Conflicting hold event.",
    )
    with pytest.raises(ValidationError, match="conflicts with verdict"):
        CustomsClearanceReport(
            order_id="ORD-M1",
            mapping_results=(),
            verdict=sat_verdict,
            recommended_target_state=OrderState.HOLD_CUSTOMS,
            synthesized_event=hold_evt,
        )

    # Deterministic event_id synthesis on repeated identical verdicts
    e1 = synthesize_customs_event(
        order_id="ORD-DET-E",
        verdict=sat_verdict,
        occurred_at_utc=BASE_UTC,
    )
    e2 = synthesize_customs_event(
        order_id="ORD-DET-E",
        verdict=sat_verdict,
        occurred_at_utc=BASE_UTC,
    )
    assert e1.event_id == e2.event_id
    assert e1.event_id.startswith("EVT-CUST-")

    # Reject non-finite float or boolean Decimal in CustomsProductInput
    with pytest.raises(ValidationError, match="finite"):
        _make_product(attributes={"voltage_v": float("nan")})
    with pytest.raises(ValidationError, match="Boolean value"):
        _make_product(net_weight_kg=True)  # type: ignore[arg-type]

    # Public exports in logistics_ops.__all__
    for symbol in (
        "DEFAULT_HS_TAXONOMY",
        "HSTaxonomyEntry",
        "CustomsProductInput",
        "HSCandidateProposal",
        "CustomsMappingResult",
        "CustomsComplianceVerdict",
        "CustomsClearanceReport",
        "map_customs_taxonomy_deterministic",
        "map_customs_taxonomy",
        "run_customs_mapping_cegis",
        "verify_customs_z3",
        "evaluate_customs_clearance",
        "evaluate_customs_clearance_async",
        "apply_customs_event",
    ):
        assert hasattr(logistics_ops, symbol)
        assert symbol in logistics_ops.__all__
