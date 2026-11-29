"""Verification suite for v0.4.0 Node 3 (Multi-Carrier & PUDO) routing FSM."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from hypothesis import given, seed, settings
from hypothesis import strategies as st
from pydantic import ValidationError

import logistics_ops
from logistics_ops.cegis import CEGISConfig, OllamaProposalClient
from logistics_ops.fsm import FSMTransitionError, OrderLifecycleFSM
from logistics_ops.models import (
    CEGISStatus,
    FSMErrorCode,
    OrderEvent,
    OrderState,
    PipelineNode,
    VerificationVerdict,
    compute_payload_hash,
)
from logistics_ops.routing import (
    DEFAULT_CARRIER_LEGS,
    DEFAULT_CARRIER_PUDOS,
    CarrierLeg,
    PUDOPoint,
    RoutePriorityMode,
    RouteProposal,
    RouteVerdict,
    ShipmentRoutingRequest,
    apply_disruption_overrides,
    apply_partner_webhook_batch,
    build_default_carrier_network,
    build_route_prompt,
    get_default_carrier_network,
    make_route_verifier,
    run_route_cegis,
    synthesize_optimal_route,
    synthesize_route_dispatch_event,
    verify_route_z3,
)
from logistics_ops.store import DuckDBAuditStore

BASE_UTC = datetime(2026, 11, 20, 9, 0, 0, tzinfo=UTC)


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


def _make_request(
    *,
    order_id: str = "ORD-ROUTE-01",
    origin_hub: str = "HUB-PRG",
    destination_country: str = "DE",
    parcel_weight_kg: float = 5.0,
    requires_cod: bool = False,
    is_return: bool = False,
    max_budget_eur: Decimal = Decimal("25.00"),
    max_sla_hours: int = 24,
) -> ShipmentRoutingRequest:
    return ShipmentRoutingRequest(
        order_id=order_id,
        origin_hub=origin_hub,
        destination_country=destination_country,
        parcel_weight_kg=parcel_weight_kg,
        requires_cod=requires_cod,
        is_return=is_return,
        max_budget_eur=max_budget_eur,
        max_sla_hours=max_sla_hours,
    )


def _mini_network() -> tuple[tuple[CarrierLeg, ...], tuple[PUDOPoint, ...]]:
    legs = (
        CarrierLeg(
            leg_id="L-AB",
            carrier_id="NORDIC-LH",
            origin_hub="HUB-A",
            dest_hub="HUB-B",
            cost_eur=Decimal("4.20"),
            transit_hours=6,
            max_weight_kg=20.0,
            available=True,
        ),
        CarrierLeg(
            leg_id="L-BC",
            carrier_id="NORDIC-LH",
            origin_hub="HUB-B",
            dest_hub="HUB-C",
            cost_eur=Decimal("3.40"),
            transit_hours=4,
            max_weight_kg=20.0,
            available=True,
        ),
        CarrierLeg(
            leg_id="L-BA",
            carrier_id="GLS-LINE",
            origin_hub="HUB-B",
            dest_hub="HUB-A",
            cost_eur=Decimal("2.00"),
            transit_hours=3,
            max_weight_kg=20.0,
            available=True,
        ),
        CarrierLeg(
            leg_id="L-AA",
            carrier_id="GLS-LINE",
            origin_hub="HUB-A",
            dest_hub="HUB-A",
            cost_eur=Decimal("1.00"),
            transit_hours=1,
            max_weight_kg=20.0,
            available=True,
        ),
        CarrierLeg(
            leg_id="L-AC-FAST",
            carrier_id="ALPINE-FREIGHT",
            origin_hub="HUB-A",
            dest_hub="HUB-C",
            cost_eur=Decimal("12.00"),
            transit_hours=5,
            max_weight_kg=50.0,
            available=True,
        ),
        CarrierLeg(
            leg_id="L-CD",
            carrier_id="EURO-PARCEL",
            origin_hub="HUB-C",
            dest_hub="HUB-D",
            cost_eur=Decimal("5.00"),
            transit_hours=6,
            max_weight_kg=15.0,
            available=True,
        ),
    )
    pudos = (
        PUDOPoint(
            pudo_id="PUDO-C-OK",
            hub_id="HUB-C",
            country="DE",
            supports_cod=True,
            supports_returns=True,
            max_weight_kg=20.0,
            active=True,
        ),
        PUDOPoint(
            pudo_id="PUDO-C-OFF",
            hub_id="HUB-C",
            country="DE",
            supports_cod=True,
            supports_returns=True,
            max_weight_kg=20.0,
            active=False,
        ),
        PUDOPoint(
            pudo_id="PUDO-C-AT",
            hub_id="HUB-C",
            country="AT",
            supports_cod=True,
            supports_returns=True,
            max_weight_kg=20.0,
            active=True,
        ),
        PUDOPoint(
            pudo_id="PUDO-C-NOCOD",
            hub_id="HUB-C",
            country="DE",
            supports_cod=False,
            supports_returns=True,
            max_weight_kg=20.0,
            active=True,
        ),
        PUDOPoint(
            pudo_id="PUDO-C-NORET",
            hub_id="HUB-C",
            country="DE",
            supports_cod=True,
            supports_returns=False,
            max_weight_kg=20.0,
            active=True,
        ),
        PUDOPoint(
            pudo_id="PUDO-C-LIGHT",
            hub_id="HUB-C",
            country="DE",
            supports_cod=True,
            supports_returns=True,
            max_weight_kg=5.0,
            active=True,
        ),
        PUDOPoint(
            pudo_id="PUDO-D-OK",
            hub_id="HUB-D",
            country="DE",
            supports_cod=True,
            supports_returns=True,
            max_weight_kg=25.0,
            active=True,
        ),
    )
    return (legs, pudos)


def _reference_route_is_valid(
    request: ShipmentRoutingRequest,
    legs: Sequence[CarrierLeg],
    pudos: Sequence[PUDOPoint],
    proposal: RouteProposal,
) -> bool:
    """Independent pure-Python reference oracle for verify_route_z3 soundness."""
    leg_map = {leg.leg_id: leg for leg in legs}
    pudo_map = {pudo.pudo_id: pudo for pudo in pudos}

    if not proposal.selected_leg_ids:
        return False
    if len(set(proposal.selected_leg_ids)) != len(proposal.selected_leg_ids):
        return False
    pudo = pudo_map.get(proposal.selected_pudo_id)
    if pudo is None:
        return False

    chosen: list[CarrierLeg] = []
    for leg_id in proposal.selected_leg_ids:
        leg = leg_map.get(leg_id)
        if leg is None:
            return False
        chosen.append(leg)

    parcel_w = Decimal(str(request.parcel_weight_kg))
    if chosen[0].origin_hub != request.origin_hub:
        return False
    if chosen[-1].dest_hub != pudo.hub_id:
        return False

    visited_hubs: list[str] = [chosen[0].origin_hub]
    for idx, leg in enumerate(chosen):
        if not leg.available:
            return False
        if parcel_w > Decimal(str(leg.max_weight_kg)):
            return False
        if leg.origin_hub == leg.dest_hub:
            return False
        if idx > 0 and chosen[idx - 1].dest_hub != leg.origin_hub:
            return False
        visited_hubs.append(leg.dest_hub)

    if len(set(visited_hubs)) != len(visited_hubs):
        return False

    if not pudo.active:
        return False
    if pudo.country != request.destination_country:
        return False
    if request.requires_cod and not pudo.supports_cod:
        return False
    if request.is_return and not pudo.supports_returns:
        return False
    if parcel_w > Decimal(str(pudo.max_weight_kg)):
        return False

    total_cost = sum((leg.cost_eur for leg in chosen), Decimal("0"))
    total_sla = sum(leg.transit_hours for leg in chosen)
    return total_cost <= request.max_budget_eur and total_sla <= request.max_sla_hours


# ---------------------------------------------------------------------------
# Section 1: Exports, Carrier Network Sanity & Disruption Overrides
# ---------------------------------------------------------------------------


def test_v040_routing_exports_present() -> None:
    expected = (
        "DEFAULT_CARRIER_LEGS",
        "DEFAULT_CARRIER_PUDOS",
        "CarrierLeg",
        "PUDOPoint",
        "RouteProposal",
        "RouteSynthesisResult",
        "RouteVerdict",
        "ShipmentRoutingRequest",
        "WebhookApplicationRecord",
        "WebhookBatchResult",
        "apply_disruption_overrides",
        "apply_partner_webhook_batch",
        "build_default_carrier_network",
        "build_route_prompt",
        "get_default_carrier_network",
        "make_route_verifier",
        "run_route_cegis",
        "synthesize_optimal_route",
        "synthesize_route_dispatch_event",
        "verify_route_z3",
    )
    for symbol in expected:
        assert symbol in logistics_ops.__all__
        assert hasattr(logistics_ops, symbol)


def test_default_carrier_network_sanity() -> None:
    legs, pudos = get_default_carrier_network()
    rebuilt_legs, rebuilt_pudos = build_default_carrier_network()

    assert legs == DEFAULT_CARRIER_LEGS
    assert pudos == DEFAULT_CARRIER_PUDOS
    assert legs == rebuilt_legs
    assert pudos == rebuilt_pudos

    assert len(legs) == 30
    assert len(pudos) == 320
    assert len({leg.leg_id for leg in legs}) == 30
    assert len({pudo.pudo_id for pudo in pudos}) == 320

    carriers = {leg.carrier_id for leg in legs}
    assert carriers == {
        "NORDIC-LH",
        "ALPINE-FREIGHT",
        "GLS-LINE",
        "UPS-EU",
        "EURO-PARCEL",
        "FEDEX-REG",
    }
    assert all(leg.available for leg in legs)

    hubs = {pudo.hub_id for pudo in pudos}
    assert len(hubs) == 10
    for hub in hubs:
        assert sum(1 for p in pudos if p.hub_id == hub) == 32

    assert any(not p.active for p in pudos)
    assert any(p.active for p in pudos)
    assert any(p.supports_cod for p in pudos)
    assert any(not p.supports_cod for p in pudos)
    assert any(p.supports_returns for p in pudos)
    assert any(not p.supports_returns for p in pudos)
    assert {p.max_weight_kg for p in pudos} == {10.0, 20.0, 31.5, 50.0}


def test_apply_disruption_overrides_disables_targets_immutably() -> None:
    legs, pudos = get_default_carrier_network()
    upd_legs, upd_pudos = apply_disruption_overrides(
        legs,
        pudos,
        disabled_leg_ids=("LEG-PRG-VIE-G1",),
        disabled_carriers=("NORDIC-LH",),
        disabled_hubs=("HUB-AMS",),
        closed_pudo_ids=("PUDO-BER-001",),
    )

    # Original network remains untouched
    assert all(leg.available for leg in legs)
    orig_ber001 = next(p for p in pudos if p.pudo_id == "PUDO-BER-001")
    assert orig_ber001.active is True

    leg_by_id = {leg.leg_id: leg for leg in upd_legs}
    pudo_by_id = {pudo.pudo_id: pudo for pudo in upd_pudos}

    assert leg_by_id["LEG-PRG-VIE-G1"].available is False
    for leg in upd_legs:
        if leg.carrier_id == "NORDIC-LH":
            assert leg.available is False
        if "HUB-AMS" in {leg.origin_hub, leg.dest_hub}:
            assert leg.available is False

    # Unaffected leg remains available
    assert leg_by_id["LEG-PRG-LEJ-D1"].available is True

    # Closed PUDO and all HUB-AMS PUDOs are deactivated
    assert pudo_by_id["PUDO-BER-001"].active is False
    for pudo in upd_pudos:
        if pudo.hub_id == "HUB-AMS":
            assert pudo.active is False
    assert pudo_by_id["PUDO-BER-002"].active is True


# ---------------------------------------------------------------------------
# Section 2: verify_route_z3 — SAT & Dedicated UNSAT Counterexamples
# ---------------------------------------------------------------------------


def test_verify_route_z3_valid_multileg_sat_exact_decimal_and_sla() -> None:
    legs, pudos = get_default_carrier_network()
    request = _make_request(
        origin_hub="HUB-PRG",
        destination_country="DE",
        parcel_weight_kg=12.5,
        requires_cod=True,
        is_return=True,
        max_budget_eur=Decimal("7.60"),
        max_sla_hours=10,
    )
    proposal = RouteProposal(
        selected_leg_ids=("LEG-PRG-LEJ-H1", "LEG-LEJ-BER-H1"),
        selected_pudo_id="PUDO-BER-001",
        rationale="Two-hop linehaul to Berlin PUDO.",
    )
    verdict = verify_route_z3(request, legs, pudos, proposal)

    assert verdict.verdict == VerificationVerdict.SAT
    assert verdict.unsat_core == ()
    assert verdict.total_cost_eur == Decimal("7.60")
    assert verdict.total_transit_hours == 10
    assert verdict.hop_count == 2
    assert verdict.selected_leg_ids == ("LEG-PRG-LEJ-H1", "LEG-LEJ-BER-H1")
    assert verdict.selected_pudo_id == "PUDO-BER-001"
    assert verdict.hub_path == ("HUB-PRG", "HUB-LEJ", "HUB-BER")

    sym = verdict.to_symbolic_check_result()
    assert sym.verdict == VerificationVerdict.SAT
    assert sym.unsat_core == ()


def test_verify_route_z3_unsat_disconnected_hubs() -> None:
    legs, pudos = _mini_network()
    req = _make_request(origin_hub="HUB-A", destination_country="DE")

    # 1. Origin hub mismatch
    v_orig = verify_route_z3(
        req,
        legs,
        pudos,
        RouteProposal(selected_leg_ids=("L-BC",), selected_pudo_id="PUDO-C-OK"),
    )
    assert v_orig.verdict == VerificationVerdict.UNSAT
    assert "ORIGIN_HUB_MISMATCH" in v_orig.unsat_core

    # 2. Disconnected consecutive legs (HUB-A->HUB-B followed by HUB-C->HUB-D)
    v_gap = verify_route_z3(
        req,
        legs,
        pudos,
        RouteProposal(
            selected_leg_ids=("L-AB", "L-CD"),
            selected_pudo_id="PUDO-D-OK",
        ),
    )
    assert v_gap.verdict == VerificationVerdict.UNSAT
    assert "DISCONNECTED_LEG:L-AB:L-CD" in v_gap.unsat_core

    # 3. Last leg destination hub does not match PUDO hub
    v_dest = verify_route_z3(
        req,
        legs,
        pudos,
        RouteProposal(
            selected_leg_ids=("L-AB", "L-BC"),
            selected_pudo_id="PUDO-D-OK",
        ),
    )
    assert v_dest.verdict == VerificationVerdict.UNSAT
    assert "DEST_HUB_MISMATCH:PUDO-D-OK" in v_dest.unsat_core


def test_verify_route_z3_unsat_cycle_subtour_and_duplicate_leg() -> None:
    legs, pudos = _mini_network()
    req = _make_request(
        origin_hub="HUB-A",
        destination_country="DE",
        max_budget_eur=Decimal("50.00"),
        max_sla_hours=48,
    )

    # Multi-leg cycle HUB-A -> HUB-B -> HUB-A -> HUB-C
    v_cycle = verify_route_z3(
        req,
        legs,
        pudos,
        RouteProposal(
            selected_leg_ids=("L-AB", "L-BA", "L-AC-FAST"),
            selected_pudo_id="PUDO-C-OK",
        ),
    )
    assert v_cycle.verdict == VerificationVerdict.UNSAT
    assert "CYCLE_DETECTED:HUB-A" in v_cycle.unsat_core

    # Self-loop HUB-A -> HUB-A -> HUB-C
    v_loop = verify_route_z3(
        req,
        legs,
        pudos,
        RouteProposal(
            selected_leg_ids=("L-AA", "L-AC-FAST"),
            selected_pudo_id="PUDO-C-OK",
        ),
    )
    assert v_loop.verdict == VerificationVerdict.UNSAT
    assert "CYCLE_DETECTED:HUB-A" in v_loop.unsat_core

    # Duplicate leg ID in proposal
    v_dup = verify_route_z3(
        req,
        legs,
        pudos,
        RouteProposal(
            selected_leg_ids=("L-AC-FAST", "L-AC-FAST"),
            selected_pudo_id="PUDO-C-OK",
        ),
    )
    assert v_dup.verdict == VerificationVerdict.UNSAT
    assert "DUPLICATE_LEG:L-AC-FAST" in v_dup.unsat_core


def test_verify_route_z3_unsat_unavailable_leg() -> None:
    legs, pudos = _mini_network()
    upd_legs, upd_pudos = apply_disruption_overrides(
        legs,
        pudos,
        disabled_leg_ids=("L-BC",),
    )
    req = _make_request(origin_hub="HUB-A", destination_country="DE")
    verdict = verify_route_z3(
        req,
        upd_legs,
        upd_pudos,
        RouteProposal(
            selected_leg_ids=("L-AB", "L-BC"),
            selected_pudo_id="PUDO-C-OK",
        ),
    )
    assert verdict.verdict == VerificationVerdict.UNSAT
    assert verdict.unsat_core == ("LEG_UNAVAILABLE:L-BC",)


def test_verify_route_z3_unsat_leg_weight_overload_and_boundary() -> None:
    legs, pudos = _mini_network()
    proposal = RouteProposal(
        selected_leg_ids=("L-AB", "L-BC"),
        selected_pudo_id="PUDO-C-OK",
    )

    # Exact boundary (20.0 <= 20.0) is SAT
    req_exact = _make_request(
        origin_hub="HUB-A",
        destination_country="DE",
        parcel_weight_kg=20.0,
    )
    assert verify_route_z3(req_exact, legs, pudos, proposal).verdict == VerificationVerdict.SAT

    # Overload above leg cap (20.1 > 20.0)
    req_over = _make_request(
        origin_hub="HUB-A",
        destination_country="DE",
        parcel_weight_kg=20.1,
    )
    v_over = verify_route_z3(req_over, legs, pudos, proposal)
    assert v_over.verdict == VerificationVerdict.UNSAT
    assert "LEG_WEIGHT_EXCEEDED:L-AB" in v_over.unsat_core
    assert "LEG_WEIGHT_EXCEEDED:L-BC" in v_over.unsat_core


def test_verify_route_z3_unsat_pudo_invariants() -> None:
    legs, pudos = _mini_network()
    base_req = _make_request(
        origin_hub="HUB-A",
        destination_country="DE",
        parcel_weight_kg=10.0,
    )

    # Inactive PUDO
    v_inactive = verify_route_z3(
        base_req,
        legs,
        pudos,
        RouteProposal(
            selected_leg_ids=("L-AB", "L-BC"),
            selected_pudo_id="PUDO-C-OFF",
        ),
    )
    assert v_inactive.verdict == VerificationVerdict.UNSAT
    assert v_inactive.unsat_core == ("PUDO_INACTIVE:PUDO-C-OFF",)

    # Destination country mismatch
    v_country = verify_route_z3(
        base_req,
        legs,
        pudos,
        RouteProposal(
            selected_leg_ids=("L-AB", "L-BC"),
            selected_pudo_id="PUDO-C-AT",
        ),
    )
    assert v_country.verdict == VerificationVerdict.UNSAT
    assert v_country.unsat_core == ("PUDO_COUNTRY_MISMATCH:PUDO-C-AT:DE",)

    # Missing COD support when requires_cod=True (allowed when False)
    cod_prop = RouteProposal(
        selected_leg_ids=("L-AB", "L-BC"),
        selected_pudo_id="PUDO-C-NOCOD",
    )
    assert verify_route_z3(base_req, legs, pudos, cod_prop).verdict == VerificationVerdict.SAT
    req_cod = _make_request(
        origin_hub="HUB-A",
        destination_country="DE",
        requires_cod=True,
    )
    v_cod = verify_route_z3(req_cod, legs, pudos, cod_prop)
    assert v_cod.verdict == VerificationVerdict.UNSAT
    assert v_cod.unsat_core == ("PUDO_NO_COD:PUDO-C-NOCOD",)

    # Missing returns support when is_return=True (allowed when False)
    ret_prop = RouteProposal(
        selected_leg_ids=("L-AB", "L-BC"),
        selected_pudo_id="PUDO-C-NORET",
    )
    assert verify_route_z3(base_req, legs, pudos, ret_prop).verdict == VerificationVerdict.SAT
    req_ret = _make_request(
        origin_hub="HUB-A",
        destination_country="DE",
        is_return=True,
    )
    v_ret = verify_route_z3(req_ret, legs, pudos, ret_prop)
    assert v_ret.verdict == VerificationVerdict.UNSAT
    assert v_ret.unsat_core == ("PUDO_NO_RETURNS:PUDO-C-NORET",)

    # PUDO weight overload vs exact boundary (5.0 kg)
    light_prop = RouteProposal(
        selected_leg_ids=("L-AB", "L-BC"),
        selected_pudo_id="PUDO-C-LIGHT",
    )
    req_exact = _make_request(
        origin_hub="HUB-A",
        destination_country="DE",
        parcel_weight_kg=5.0,
    )
    assert verify_route_z3(req_exact, legs, pudos, light_prop).verdict == VerificationVerdict.SAT
    v_wt = verify_route_z3(base_req, legs, pudos, light_prop)
    assert v_wt.verdict == VerificationVerdict.UNSAT
    assert v_wt.unsat_core == ("PUDO_WEIGHT_EXCEEDED:PUDO-C-LIGHT",)


def test_verify_route_z3_unsat_budget_and_sla_boundaries() -> None:
    legs, pudos = _mini_network()
    proposal = RouteProposal(
        selected_leg_ids=("L-AB", "L-BC"),
        selected_pudo_id="PUDO-C-OK",
    )
    # Exact budget (7.60) and exact SLA (10h) -> SAT
    req_exact = _make_request(
        origin_hub="HUB-A",
        destination_country="DE",
        max_budget_eur=Decimal("7.60"),
        max_sla_hours=10,
    )
    assert verify_route_z3(req_exact, legs, pudos, proposal).verdict == VerificationVerdict.SAT

    # Budget breach by 0.01 EUR -> UNSAT
    req_budget = _make_request(
        origin_hub="HUB-A",
        destination_country="DE",
        max_budget_eur=Decimal("7.59"),
        max_sla_hours=10,
    )
    v_budget = verify_route_z3(req_budget, legs, pudos, proposal)
    assert v_budget.verdict == VerificationVerdict.UNSAT
    assert v_budget.unsat_core == ("BUDGET_EXCEEDED",)
    assert v_budget.total_cost_eur == Decimal("7.60")

    # SLA breach by 1 hour -> UNSAT
    req_sla = _make_request(
        origin_hub="HUB-A",
        destination_country="DE",
        max_budget_eur=Decimal("7.60"),
        max_sla_hours=9,
    )
    v_sla = verify_route_z3(req_sla, legs, pudos, proposal)
    assert v_sla.verdict == VerificationVerdict.UNSAT
    assert v_sla.unsat_core == ("SLA_EXCEEDED",)
    assert v_sla.total_transit_hours == 10


def test_verify_route_z3_unknown_refs_multi_violation_and_validation() -> None:
    legs, pudos = _mini_network()
    req = _make_request(
        origin_hub="HUB-A",
        destination_country="DE",
        parcel_weight_kg=25.0,
        requires_cod=True,
        is_return=True,
        max_budget_eur=Decimal("1.00"),
        max_sla_hours=2,
    )
    v_unknown = verify_route_z3(
        req,
        legs,
        pudos,
        RouteProposal(
            selected_leg_ids=("NO-SUCH-LEG",),
            selected_pudo_id="NO-SUCH-PUDO",
        ),
    )
    assert v_unknown.verdict == VerificationVerdict.UNSAT
    assert "UNKNOWN_LEG:NO-SUCH-LEG" in v_unknown.unsat_core
    assert "UNKNOWN_PUDO:NO-SUCH-PUDO" in v_unknown.unsat_core

    upd_legs, upd_pudos = apply_disruption_overrides(
        legs,
        pudos,
        disabled_leg_ids=("L-AB",),
    )
    v_multi = verify_route_z3(
        req,
        upd_legs,
        upd_pudos,
        RouteProposal(
            selected_leg_ids=("L-AB", "L-BC"),
            selected_pudo_id="PUDO-C-OFF",
        ),
    )
    assert v_multi.verdict == VerificationVerdict.UNSAT
    assert set(v_multi.unsat_core) >= {
        "BUDGET_EXCEEDED",
        "SLA_EXCEEDED",
        "LEG_UNAVAILABLE:L-AB",
        "LEG_WEIGHT_EXCEEDED:L-AB",
        "PUDO_INACTIVE:PUDO-C-OFF",
        "PUDO_WEIGHT_EXCEEDED:PUDO-C-OFF",
    }
    sym_unsat = v_multi.to_symbolic_check_result()
    assert sym_unsat.verdict == VerificationVerdict.UNSAT
    assert sym_unsat.unsat_core == v_multi.unsat_core

    with pytest.raises(ValidationError):
        RouteProposal(selected_leg_ids=(), selected_pudo_id="PUDO-C-OK")
    with pytest.raises(ValidationError):
        RouteVerdict(verdict=VerificationVerdict.SAT, unsat_core=("BAD",))
    with pytest.raises(ValidationError):
        RouteVerdict(verdict=VerificationVerdict.UNSAT, unsat_core=())
    with pytest.raises(ValueError, match="legs must not be empty"):
        verify_route_z3(
            req,
            (),
            pudos,
            RouteProposal(selected_leg_ids=("L-AB",), selected_pudo_id="PUDO-C-OK"),
        )


# ---------------------------------------------------------------------------
# Section 3: synthesize_optimal_route — Optimality & UNSAT Diagnostics
# ---------------------------------------------------------------------------


def test_synthesize_optimal_route_cost_first_vs_sla_first() -> None:
    legs, pudos = get_default_carrier_network()
    request = _make_request(
        order_id="ORD-LON-OPT",
        origin_hub="HUB-PRG",
        destination_country="GB",
        parcel_weight_kg=8.0,
        requires_cod=True,
        is_return=False,
        max_budget_eur=Decimal("40.00"),
        max_sla_hours=40,
    )

    cost_res = synthesize_optimal_route(
        request,
        legs,
        pudos,
        priority_mode="cost_first",
    )
    sla_res = synthesize_optimal_route(
        request,
        legs,
        pudos,
        priority_mode="sla_first",
    )

    assert cost_res.verdict == VerificationVerdict.SAT
    assert sla_res.verdict == VerificationVerdict.SAT
    assert cost_res.proposal is not None
    assert cost_res.route_verdict is not None
    assert sla_res.proposal is not None
    assert sla_res.route_verdict is not None

    # Cheapest PRG->LON route: PRG-LEJ-FRA-AMS-LON (22.00 EUR, 28h)
    assert cost_res.route_verdict.total_cost_eur == Decimal("22.00")
    assert cost_res.route_verdict.total_transit_hours == 28

    # Fastest PRG->LON route: PRG-LEJ-FRA-AMS-LON express (31.00 EUR, 18h)
    # Faster than PAR express tie (32.60 EUR, 18h) due to cost tie-breaker
    assert sla_res.route_verdict.total_transit_hours == 18
    assert sla_res.route_verdict.total_cost_eur == Decimal("31.00")

    assert cost_res.route_verdict.total_cost_eur < sla_res.route_verdict.total_cost_eur
    assert sla_res.route_verdict.total_transit_hours < cost_res.route_verdict.total_transit_hours

    # Cross-verify via verify_route_z3
    recheck_cost = verify_route_z3(request, legs, pudos, cost_res.proposal)
    recheck_sla = verify_route_z3(request, legs, pudos, sla_res.proposal)
    assert recheck_cost.verdict == VerificationVerdict.SAT
    assert recheck_sla.verdict == VerificationVerdict.SAT

    # Determinism across repeated runs
    cost_res_repeat = synthesize_optimal_route(
        request,
        legs,
        pudos,
        priority_mode="cost_first",
    )
    assert cost_res_repeat.proposal == cost_res.proposal


def test_synthesize_optimal_route_unsat_diagnostics() -> None:
    legs, pudos = get_default_carrier_network()

    # Impossible budget
    r_budget = synthesize_optimal_route(
        _make_request(
            origin_hub="HUB-PRG",
            destination_country="DE",
            max_budget_eur=Decimal("2.00"),
            max_sla_hours=48,
        ),
        legs,
        pudos,
    )
    assert r_budget.verdict == VerificationVerdict.UNSAT
    assert r_budget.proposal is None
    assert "BUDGET_EXCEEDED" in r_budget.unsat_core

    # Impossible SLA
    r_sla = synthesize_optimal_route(
        _make_request(
            origin_hub="HUB-PRG",
            destination_country="DE",
            max_budget_eur=Decimal("100.00"),
            max_sla_hours=3,
        ),
        legs,
        pudos,
    )
    assert r_sla.verdict == VerificationVerdict.UNSAT
    assert "SLA_EXCEEDED" in r_sla.unsat_core

    # Disrupted corridor (all LEJ legs disabled -> DE unreachable)
    disrupted_legs, disrupted_pudos = apply_disruption_overrides(
        legs,
        pudos,
        disabled_hubs=("HUB-LEJ",),
    )
    r_disrupt = synthesize_optimal_route(
        _make_request(
            origin_hub="HUB-PRG",
            destination_country="DE",
            max_budget_eur=Decimal("100.00"),
            max_sla_hours=48,
        ),
        disrupted_legs,
        disrupted_pudos,
    )
    assert r_disrupt.verdict == VerificationVerdict.UNSAT
    assert "LEG_AVAILABILITY" in r_disrupt.unsat_core

    # No PUDO in destination country
    r_no_country = synthesize_optimal_route(
        _make_request(
            origin_hub="HUB-PRG",
            destination_country="ES",
            max_budget_eur=Decimal("100.00"),
            max_sla_hours=48,
        ),
        legs,
        pudos,
    )
    assert r_no_country.verdict == VerificationVerdict.UNSAT
    assert r_no_country.unsat_core == ("NO_PUDO_IN_COUNTRY:ES",)

    # No active PUDO in destination country
    mini_legs, mini_pudos = _mini_network()
    closed_all = apply_disruption_overrides(
        mini_legs,
        mini_pudos,
        closed_pudo_ids=tuple(p.pudo_id for p in mini_pudos if p.country == "AT"),
    )
    r_no_active = synthesize_optimal_route(
        _make_request(origin_hub="HUB-A", destination_country="AT"),
        closed_all[0],
        closed_all[1],
    )
    assert r_no_active.verdict == VerificationVerdict.UNSAT
    assert r_no_active.unsat_core == ("NO_ACTIVE_PUDO:AT",)

    # Invalid priority mode raises ValueError
    with pytest.raises(ValueError, match="priority_mode"):
        synthesize_optimal_route(
            _make_request(),
            legs,
            pudos,
            priority_mode="invalid",  # type: ignore[arg-type]
        )


# ---------------------------------------------------------------------------
# Section 4: Hypothesis Property-Based Soundness Tests (0.0% False-SAT)
# ---------------------------------------------------------------------------


@st.composite
def _random_routing_case(
    draw: st.DrawFn,
) -> tuple[
    ShipmentRoutingRequest,
    tuple[CarrierLeg, ...],
    tuple[PUDOPoint, ...],
    RouteProposal,
]:
    hub_count = draw(st.integers(min_value=3, max_value=5))
    hubs = tuple(f"HUB-{idx}" for idx in range(hub_count))
    countries = ("DE", "AT", "PL", "FR")
    carriers = ("NORDIC-LH", "ALPINE-FREIGHT", "GLS-LINE", "UPS-EU")

    # Bias availability/active upward so subtle graph/cycle/budget rules trigger
    avail_strat = st.sampled_from((True, True, True, False))
    leg_count = draw(st.integers(min_value=2, max_value=8))
    legs: list[CarrierLeg] = []
    for i in range(leg_count):
        orig = draw(st.sampled_from(hubs))
        dest = draw(st.sampled_from(hubs))
        cost_cents = draw(st.integers(min_value=100, max_value=1500))
        legs.append(
            CarrierLeg(
                leg_id=f"LEG-{i:02d}",
                carrier_id=draw(st.sampled_from(carriers)),
                origin_hub=orig,
                dest_hub=dest,
                cost_eur=Decimal(cost_cents) / Decimal("100"),
                transit_hours=draw(st.integers(min_value=1, max_value=18)),
                max_weight_kg=float(draw(st.sampled_from((5.0, 15.0, 31.5, 50.0)))),
                available=draw(avail_strat),
            )
        )

    pudo_count = draw(st.integers(min_value=2, max_value=6))
    pudos: list[PUDOPoint] = []
    for j in range(pudo_count):
        pudos.append(
            PUDOPoint(
                pudo_id=f"PUDO-{j:02d}",
                hub_id=draw(st.sampled_from(hubs)),
                country=draw(st.sampled_from(countries)),
                supports_cod=draw(avail_strat),
                supports_returns=draw(avail_strat),
                max_weight_kg=float(draw(st.sampled_from((5.0, 15.0, 31.5, 50.0)))),
                active=draw(avail_strat),
            )
        )

    budget_cents = draw(st.integers(min_value=100, max_value=4000))
    request = ShipmentRoutingRequest(
        order_id="ORD-HYP-01",
        origin_hub=draw(st.sampled_from(hubs)),
        destination_country=draw(st.sampled_from(countries)),
        parcel_weight_kg=float(draw(st.sampled_from((2.5, 5.0, 15.0, 25.0, 40.0)))),
        requires_cod=draw(st.booleans()),
        is_return=draw(st.booleans()),
        max_budget_eur=Decimal(budget_cents) / Decimal("100"),
        max_sla_hours=draw(st.integers(min_value=1, max_value=48)),
    )

    # Bias 50% toward contiguous walks starting at origin_hub to hit SAT & UNSAT
    build_walk = draw(st.booleans())
    selected_ids: list[str] = []
    if build_walk:
        cursor = request.origin_hub
        steps = draw(st.integers(min_value=1, max_value=3))
        for _ in range(steps):
            outgoing = [leg for leg in legs if leg.origin_hub == cursor]
            if not outgoing:
                break
            pick = draw(st.sampled_from(outgoing))
            selected_ids.append(pick.leg_id)
            cursor = pick.dest_hub
        if not selected_ids:
            selected_ids.append(draw(st.sampled_from(legs)).leg_id)
        hub_pudos = [p for p in pudos if p.hub_id == cursor]
        chosen_pudo = (
            draw(st.sampled_from(hub_pudos)).pudo_id
            if hub_pudos
            else draw(st.sampled_from(pudos)).pudo_id
        )
    else:
        n_pick = draw(st.integers(min_value=1, max_value=3))
        leg_choices = [leg.leg_id for leg in legs] + ["LEG-GHOST"]
        selected_ids = [draw(st.sampled_from(leg_choices)) for _ in range(n_pick)]
        pudo_choices = [p.pudo_id for p in pudos] + ["PUDO-GHOST"]
        chosen_pudo = draw(st.sampled_from(pudo_choices))

    proposal = RouteProposal(
        selected_leg_ids=tuple(selected_ids),
        selected_pudo_id=chosen_pudo,
        rationale="Hypothesis generated route candidate.",
    )
    return (request, tuple(legs), tuple(pudos), proposal)


@seed(20260407)
@settings(max_examples=100, deadline=None)
@given(case=_random_routing_case())
def test_hypothesis_verify_route_z3_soundness_zero_false_sat(
    case: tuple[
        ShipmentRoutingRequest,
        tuple[CarrierLeg, ...],
        tuple[PUDOPoint, ...],
        RouteProposal,
    ],
) -> None:
    request, legs, pudos, proposal = case
    expected_valid = _reference_route_is_valid(request, legs, pudos, proposal)
    verdict = verify_route_z3(request, legs, pudos, proposal)

    # Zero false-SAT and exact soundness equivalence with independent oracle
    if verdict.verdict == VerificationVerdict.SAT:
        assert expected_valid is True
        assert verdict.unsat_core == ()
        leg_map = {leg.leg_id: leg for leg in legs}
        expected_cost = sum(
            (leg_map[lid].cost_eur for lid in proposal.selected_leg_ids),
            Decimal("0"),
        )
        expected_sla = sum(leg_map[lid].transit_hours for lid in proposal.selected_leg_ids)
        assert verdict.total_cost_eur == expected_cost
        assert verdict.total_transit_hours == expected_sla
        assert verdict.hop_count == len(proposal.selected_leg_ids)
    else:
        assert expected_valid is False
        assert len(verdict.unsat_core) >= 1


@seed(20260408)
@settings(max_examples=30, deadline=None)
@given(
    case=_random_routing_case(),
    priority_mode=st.sampled_from(("cost_first", "sla_first")),
)
def test_hypothesis_synthesize_optimal_route_soundness(
    case: tuple[
        ShipmentRoutingRequest,
        tuple[CarrierLeg, ...],
        tuple[PUDOPoint, ...],
        RouteProposal,
    ],
    priority_mode: str,
) -> None:
    request, legs, pudos, _ = case
    mode: RoutePriorityMode = "cost_first" if priority_mode == "cost_first" else "sla_first"
    result = synthesize_optimal_route(
        request,
        legs,
        pudos,
        priority_mode=mode,
    )
    if result.verdict == VerificationVerdict.SAT:
        assert result.proposal is not None
        assert _reference_route_is_valid(request, legs, pudos, result.proposal) is True
        verified = verify_route_z3(request, legs, pudos, result.proposal)
        assert verified.verdict == VerificationVerdict.SAT
    else:
        assert result.proposal is None
        assert len(result.unsat_core) >= 1


# ---------------------------------------------------------------------------
# Section 5: run_route_cegis (httpx.MockTransport + DuckDBAuditStore)
# ---------------------------------------------------------------------------


async def test_run_route_cegis_disruption_replanning_converges() -> None:
    base_legs, base_pudos = get_default_carrier_network()
    legs, pudos = apply_disruption_overrides(
        base_legs,
        base_pudos,
        disabled_carriers=("NORDIC-LH",),
    )
    request = _make_request(
        order_id="ORD-CEGIS-ROUTE-1",
        origin_hub="HUB-PRG",
        destination_country="DE",
        parcel_weight_kg=10.0,
        requires_cod=True,
        is_return=False,
        max_budget_eur=Decimal("15.00"),
        max_sla_hours=12,
    )

    # Iter 1 proposes disrupted NORDIC-LH legs -> UNSAT
    bad_json = json.dumps(
        {
            "selected_leg_ids": ["LEG-PRG-LEJ-H1", "LEG-LEJ-BER-H1"],
            "selected_pudo_id": "PUDO-BER-001",
            "rationale": "Initial carrier linehaul route.",
        }
    )
    # Iter 2 repairs using ALPINE-FREIGHT alternate carrier path -> SAT
    good_json = json.dumps(
        {
            "selected_leg_ids": ["LEG-PRG-LEJ-D1", "LEG-LEJ-BER-D1"],
            "selected_pudo_id": "PUDO-BER-001",
            "rationale": "Rerouted via ALPINE-FREIGHT after strike.",
        }
    )

    captured: list[dict[str, Any]] = []
    transport = _make_mock_transport(
        [_ollama_ok(bad_json), _ollama_ok(good_json)],
        captured,
    )
    config = CEGISConfig(max_iters=3, model_name="qwen2.5:7b-instruct", temperature=0.0)
    client = OllamaProposalClient(config=config, transport=transport)

    with DuckDBAuditStore(":memory:") as store:
        result = await run_route_cegis(
            request=request,
            legs=legs,
            pudos=pudos,
            proposal_client=client,
            disruption_alert="NORDIC-LH corridor suspended.",
            audit_store=store,
            cegis_config=config,
            trace_id="trace-route-cegis-1",
            clock=_deterministic_clock(),
        )

        assert result.status == CEGISStatus.CONVERGED
        assert result.converged is True
        assert result.iterations_used == 2
        assert result.last_unsat_core == ()
        assert result.proposal is not None
        assert result.proposal.selected_leg_ids == (
            "LEG-PRG-LEJ-D1",
            "LEG-LEJ-BER-D1",
        )

        # Prompt 1 contains disruption alert; Prompt 2 injects iter-1 unsat_core
        assert len(captured) == 2
        assert "NORDIC-LH corridor suspended." in captured[0]["prompt"]
        assert "LEG_UNAVAILABLE:LEG-PRG-LEJ-H1" in captured[1]["prompt"]
        assert "LEG_UNAVAILABLE:LEG-LEJ-BER-H1" in captured[1]["prompt"]

        # Final proposal cross-verifies SAT
        verdict = verify_route_z3(request, legs, pudos, result.proposal)
        assert verdict.verdict == VerificationVerdict.SAT
        assert verdict.total_cost_eur == Decimal("10.70")
        assert verdict.total_transit_hours == 6

        # Audit trail persists both iterations in DuckDB
        rows = store.get_trace("trace-route-cegis-1")
        assert len(rows) == 2
        assert rows[0].iteration == 1
        assert rows[0].node == PipelineNode.ROUTING_PUDO
        assert rows[0].verdict == VerificationVerdict.UNSAT
        assert "LEG_UNAVAILABLE:LEG-PRG-LEJ-H1" in json.loads(rows[0].unsat_core_json)
        assert rows[1].iteration == 2
        assert rows[1].verdict == VerificationVerdict.SAT
        assert rows[1].unsat_core_json == "[]"
        assert rows[1].payload_hash == compute_payload_hash(result.proposal)


async def test_run_route_cegis_over_budget_repair_and_exhaustion() -> None:
    legs, pudos = _mini_network()
    request = _make_request(
        order_id="ORD-CEGIS-BUDGET",
        origin_hub="HUB-A",
        destination_country="DE",
        max_budget_eur=Decimal("8.00"),
        max_sla_hours=12,
    )

    over_budget = json.dumps(
        {
            "selected_leg_ids": ["L-AC-FAST"],
            "selected_pudo_id": "PUDO-C-OK",
            "rationale": "Express direct leg.",
        }
    )
    within_budget = json.dumps(
        {
            "selected_leg_ids": ["L-AB", "L-BC"],
            "selected_pudo_id": "PUDO-C-OK",
            "rationale": "Two-leg economy path.",
        }
    )

    captured: list[dict[str, Any]] = []
    transport = _make_mock_transport(
        [_ollama_ok(over_budget), _ollama_ok(within_budget)],
        captured,
    )
    config = CEGISConfig(max_iters=2, temperature=0.0)
    client = OllamaProposalClient(config=config, transport=transport)

    result = await run_route_cegis(
        request=request,
        legs=legs,
        pudos=pudos,
        proposal_client=client,
        cegis_config=config,
        clock=_deterministic_clock(),
    )
    assert result.status == CEGISStatus.CONVERGED
    assert result.iterations_used == 2
    assert "BUDGET_EXCEEDED" in captured[1]["prompt"]

    # Exhaustion when every iteration violates budget
    captured_ex: list[dict[str, Any]] = []
    ex_transport = _make_mock_transport(
        [_ollama_ok(over_budget), _ollama_ok(over_budget)],
        captured_ex,
    )
    ex_client = OllamaProposalClient(config=config, transport=ex_transport)
    with DuckDBAuditStore(":memory:") as store:
        ex_res = await run_route_cegis(
            request=request,
            legs=legs,
            pudos=pudos,
            proposal_client=ex_client,
            audit_store=store,
            cegis_config=config,
            trace_id="trace-route-exhausted",
            clock=_deterministic_clock(),
        )
        assert ex_res.status == CEGISStatus.ESCALATED_MANUAL
        assert ex_res.proposal is None
        assert ex_res.last_unsat_core == ("BUDGET_EXCEEDED",)
        rows = store.get_trace("trace-route-exhausted")
        assert len(rows) == 2
        assert all(r.verdict == VerificationVerdict.UNSAT for r in rows)


def test_build_route_prompt_and_verifier_wrapper() -> None:
    legs, pudos = _mini_network()
    req = _make_request(origin_hub="HUB-A", destination_country="DE")
    prompt = build_route_prompt(req, legs, pudos, disruption_alert="Storm at HUB-B")
    assert "Storm at HUB-B" in prompt
    assert "L-AB" in prompt
    assert "PUDO-C-OK" in prompt

    verifier = make_route_verifier(req, legs, pudos)
    ok_res = verifier(
        RouteProposal(
            selected_leg_ids=("L-AB", "L-BC"),
            selected_pudo_id="PUDO-C-OK",
        )
    )
    assert ok_res.verdict == VerificationVerdict.SAT


# ---------------------------------------------------------------------------
# Section 6: Partner Webhook Batch FSM & Dispatch Event Synthesis
# ---------------------------------------------------------------------------


def _make_webhook(
    event_id: str,
    target_state: OrderState,
    *,
    order_id: str = "ORD-WH-01",
    offset_sec: int = 1,
) -> OrderEvent:
    return OrderEvent(
        event_id=event_id,
        order_id=order_id,
        target_state=target_state,
        occurred_at_utc=BASE_UTC + timedelta(seconds=offset_sec),
        source="carrier_webhook",
        reason=f"Partner scan {target_state.value}.",
    )


def test_apply_partner_webhook_batch_forward_delivery_and_reverse_returns() -> None:
    snap = OrderLifecycleFSM.create_snapshot("ORD-WH-01", OrderState.CUSTOMS_CLEARED)

    forward_events = (
        _make_webhook("WH-01", OrderState.LINEHAUL_IN_TRANSIT, offset_sec=1),
        _make_webhook("WH-02", OrderState.AT_PUDO, offset_sec=2),
        _make_webhook("WH-03", OrderState.COD_COLLECTED, offset_sec=3),
    )

    with DuckDBAuditStore(":memory:") as store:
        fwd_res = apply_partner_webhook_batch(
            snap,
            forward_events,
            audit_store=store,
            clock=_deterministic_clock(),
        )
        assert fwd_res.initial_state == OrderState.CUSTOMS_CLEARED
        assert fwd_res.final_state == OrderState.COD_COLLECTED
        assert fwd_res.applied_count == 3
        assert fwd_res.deduplicated_count == 0
        assert fwd_res.rejected_count == 0
        assert fwd_res.audit_trace_id is not None

        fwd_rows = store.get_trace(fwd_res.audit_trace_id)
        assert len(fwd_rows) == 3
        assert all(r.verdict == VerificationVerdict.SAT for r in fwd_rows)

        # Reverse return lifecycle to terminal RETURN_RECEIVED
        return_events = (
            _make_webhook("WH-04", OrderState.RETURN_INITIATED, offset_sec=4),
            _make_webhook("WH-05", OrderState.RETURN_IN_TRANSIT, offset_sec=5),
            _make_webhook("WH-06", OrderState.RETURN_RECEIVED, offset_sec=6),
        )
        ret_res = apply_partner_webhook_batch(
            fwd_res.snapshot,
            return_events,
            audit_store=store,
            clock=_deterministic_clock(),
        )
        assert ret_res.initial_state == OrderState.COD_COLLECTED
        assert ret_res.final_state == OrderState.RETURN_RECEIVED
        assert ret_res.snapshot.is_terminal is True
        assert ret_res.applied_count == 3
        assert ret_res.rejected_count == 0

        # Subsequent event after terminal state is rejected with TERMINAL_STATE
        after_term = apply_partner_webhook_batch(
            ret_res.snapshot,
            (_make_webhook("WH-07", OrderState.CANCELLED, offset_sec=7),),
            strict=False,
            audit_store=store,
            clock=_deterministic_clock(),
        )
        assert after_term.rejected_count == 1
        assert after_term.records[0].error_code == FSMErrorCode.TERMINAL_STATE


def test_apply_partner_webhook_batch_duplicate_idempotency_and_out_of_order() -> None:
    snap = OrderLifecycleFSM.create_snapshot("ORD-WH-01", OrderState.CUSTOMS_CLEARED)

    # Out-of-order AT_PUDO before LINEHAUL_IN_TRANSIT, then valid + duplicate
    mixed_events = (
        _make_webhook("WH-BAD-1", OrderState.AT_PUDO, offset_sec=1),
        _make_webhook("WH-OK-1", OrderState.LINEHAUL_IN_TRANSIT, offset_sec=2),
        _make_webhook("WH-OK-1", OrderState.LINEHAUL_IN_TRANSIT, offset_sec=3),
        _make_webhook("WH-OK-2", OrderState.AT_PUDO, offset_sec=4),
        _make_webhook(
            "WH-MISMATCH",
            OrderState.COD_COLLECTED,
            order_id="ORD-OTHER",
            offset_sec=5,
        ),
    )

    with DuckDBAuditStore(":memory:") as store:
        res = apply_partner_webhook_batch(
            snap,
            mixed_events,
            strict=False,
            audit_store=store,
            trace_id="trace-wh-mixed",
            clock=_deterministic_clock(),
        )
        assert res.final_state == OrderState.AT_PUDO
        assert res.applied_count == 2
        assert res.deduplicated_count == 1
        assert res.rejected_count == 2

        assert res.records[0].rejected is True
        assert res.records[0].error_code == FSMErrorCode.ILLEGAL_TRANSITION
        assert res.records[1].applied is True
        assert res.records[2].deduplicated is True
        assert res.records[2].applied is False
        assert res.records[3].applied is True
        assert res.records[4].rejected is True
        assert res.records[4].error_code == FSMErrorCode.ORDER_MISMATCH

        rows = store.get_trace("trace-wh-mixed")
        assert len(rows) == 5
        assert rows[0].verdict == VerificationVerdict.UNSAT
        assert "FSM_ILLEGAL_TRANSITION:WH-BAD-1" in json.loads(rows[0].unsat_core_json)
        assert rows[4].verdict == VerificationVerdict.UNSAT
        assert "FSM_ORDER_MISMATCH:WH-MISMATCH" in json.loads(rows[4].unsat_core_json)

        # Replay of already-applied event in a second batch is deduplicated
        replay = apply_partner_webhook_batch(
            res.snapshot,
            (_make_webhook("WH-OK-2", OrderState.AT_PUDO, offset_sec=6),),
        )
        assert replay.deduplicated_count == 1
        assert replay.applied_count == 0
        assert replay.final_state == OrderState.AT_PUDO

        # strict=True raises FSMTransitionError on out-of-order event
        with pytest.raises(FSMTransitionError) as exc_info:
            apply_partner_webhook_batch(
                snap,
                (_make_webhook("WH-STRICT", OrderState.COD_COLLECTED, offset_sec=9),),
                strict=True,
                audit_store=store,
                trace_id="trace-wh-strict",
                clock=_deterministic_clock(),
            )
        assert exc_info.value.code == FSMErrorCode.ILLEGAL_TRANSITION
        strict_rows = store.get_trace("trace-wh-strict")
        assert len(strict_rows) == 1
        assert strict_rows[0].verdict == VerificationVerdict.UNSAT


def test_synthesize_route_dispatch_event_forward_return_and_unsat() -> None:
    legs, pudos = _mini_network()
    fwd_req = _make_request(origin_hub="HUB-A", destination_country="DE")
    prop = RouteProposal(
        selected_leg_ids=("L-AB", "L-BC"),
        selected_pudo_id="PUDO-C-OK",
    )
    sat_verdict = verify_route_z3(fwd_req, legs, pudos, prop)

    evt_fwd = synthesize_route_dispatch_event(
        request=fwd_req,
        verdict=sat_verdict,
        occurred_at_utc=BASE_UTC,
    )
    assert evt_fwd.target_state == OrderState.LINEHAUL_IN_TRANSIT
    assert evt_fwd.event_id.startswith("EVT-ROUTE-")

    ret_req = _make_request(
        origin_hub="HUB-A",
        destination_country="DE",
        is_return=True,
    )
    evt_ret = synthesize_route_dispatch_event(
        request=ret_req,
        verdict=sat_verdict,
        occurred_at_utc=BASE_UTC,
    )
    assert evt_ret.target_state == OrderState.RETURN_IN_TRANSIT

    unsat_verdict = RouteVerdict(
        verdict=VerificationVerdict.UNSAT,
        unsat_core=("BUDGET_EXCEEDED",),
        diagnostics="Over budget.",
    )
    with pytest.raises(ValueError, match="UNSAT"):
        synthesize_route_dispatch_event(request=fwd_req, verdict=unsat_verdict)
