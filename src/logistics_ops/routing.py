"""Node 3 (Multi-Carrier Linehaul & PUDO): Routing and returns FSM."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

import z3
from pydantic import Field, field_validator, model_validator

from logistics_ops.cegis import (
    CEGISConfig,
    CEGISOrchestrator,
    CEGISResult,
    ProposalClient,
    SymbolicCheckResult,
)
from logistics_ops.customs import ExactDecimal, _coerce_exact_decimal
from logistics_ops.fsm import (
    FSMTransitionError,
    OrderLifecycleFSM,
    OrderSnapshot,
)
from logistics_ops.models import (
    AuditRecord,
    FSMErrorCode,
    ISOCountryCode,
    OrderEvent,
    OrderState,
    PipelineNode,
    StrictDomainModel,
    StrictFloat,
    StrictInt,
    VerificationVerdict,
    compute_payload_hash,
)
from logistics_ops.store import DuckDBAuditStore

_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
RoutePriorityMode = Literal["cost_first", "sla_first"]


def _utc_now() -> datetime:
    """Return the current UTC timezone-aware timestamp."""
    return datetime.now(UTC)


def _to_z3_real(value: Decimal | int | float) -> Any:
    """Convert an exact Decimal, int, or finite float into a Z3 RealVal."""
    dec = _coerce_exact_decimal(value)
    return z3.RealVal(str(dec))


def _extract_all_unsat_labels(
    solver: Any,
    assumptions: Sequence[Any],
) -> tuple[str, ...]:
    """Iteratively extract every violated tracked label via unsat_core()."""
    active = list(assumptions)
    violated: set[str] = set()
    while solver.check(*active) == z3.unsat:
        core = solver.unsat_core()
        core_names = {str(atom) for atom in core}
        if not core_names:
            break
        violated.update(core_names)
        active = [atom for atom in active if str(atom) not in core_names]
    return tuple(sorted(violated))


class CarrierLeg(StrictDomainModel):
    """Directed linehaul carrier edge connecting two logistics hubs."""

    leg_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    carrier_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    origin_hub: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    dest_hub: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    cost_eur: ExactDecimal = Field(ge=Decimal("0"))
    transit_hours: StrictInt = Field(gt=0, le=10_000)
    max_weight_kg: StrictFloat = Field(gt=0.0, le=50_000.0)
    available: bool = True


class PUDOPoint(StrictDomainModel):
    """Pick-up/drop-off point attached to a regional destination hub."""

    pudo_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    hub_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    country: ISOCountryCode
    supports_cod: bool = False
    supports_returns: bool = False
    max_weight_kg: StrictFloat = Field(gt=0.0, le=50_000.0)
    active: bool = True


class ShipmentRoutingRequest(StrictDomainModel):
    """Commercial, physical, and SLA constraints for parcel routing."""

    order_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    origin_hub: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    destination_country: ISOCountryCode
    parcel_weight_kg: StrictFloat = Field(gt=0.0, le=50_000.0)
    requires_cod: bool = False
    is_return: bool = False
    max_budget_eur: ExactDecimal = Field(ge=Decimal("0"))
    max_sla_hours: StrictInt = Field(gt=0, le=10_000)


class RouteProposal(StrictDomainModel):
    """Candidate ordered sequence of linehaul legs and destination PUDO."""

    selected_leg_ids: tuple[str, ...] = Field(min_length=1)
    selected_pudo_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    rationale: str = Field(default="", max_length=256)

    @field_validator("selected_leg_ids")
    @classmethod
    def _check_leg_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned: list[str] = []
        for leg_id in value:
            item = leg_id.strip()
            if not item:
                raise ValueError("selected_leg_ids entries must be non-empty.")
            cleaned.append(item)
        return tuple(cleaned)


class RouteVerdict(StrictDomainModel):
    """Formal Z3 SMT verification verdict for a RouteProposal."""

    verdict: VerificationVerdict
    unsat_core: tuple[str, ...] = ()
    diagnostics: str = ""
    total_cost_eur: ExactDecimal = Field(default=Decimal("0"), ge=Decimal("0"))
    total_transit_hours: StrictInt = Field(default=0, ge=0)
    hop_count: StrictInt = Field(default=0, ge=0)
    selected_leg_ids: tuple[str, ...] = ()
    selected_pudo_id: str | None = None
    hub_path: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _check_verdict_consistency(self) -> RouteVerdict:
        if self.verdict == VerificationVerdict.SCHEMA_ERROR:
            raise ValueError("RouteVerdict only permits SAT or UNSAT verdicts.")
        if self.verdict == VerificationVerdict.SAT and self.unsat_core:
            raise ValueError("SAT RouteVerdict must have empty unsat_core.")
        if self.verdict == VerificationVerdict.UNSAT and not self.unsat_core:
            raise ValueError("UNSAT RouteVerdict requires unsat_core entries.")
        return self

    def to_symbolic_check_result(self) -> SymbolicCheckResult:
        """Convert this RouteVerdict into a CEGIS SymbolicCheckResult."""
        if self.verdict == VerificationVerdict.SAT:
            return SymbolicCheckResult.sat(diagnostics=self.diagnostics)
        return SymbolicCheckResult.unsat(
            unsat_core=self.unsat_core,
            diagnostics=self.diagnostics,
        )


class RouteSynthesisResult(StrictDomainModel):
    """Outcome of deterministic Z3 Optimize multi-leg route synthesis."""

    verdict: VerificationVerdict
    proposal: RouteProposal | None = None
    route_verdict: RouteVerdict | None = None
    unsat_core: tuple[str, ...] = ()
    diagnostics: str = ""

    @model_validator(mode="after")
    def _check_synthesis_invariants(self) -> RouteSynthesisResult:
        if self.verdict == VerificationVerdict.SCHEMA_ERROR:
            raise ValueError("RouteSynthesisResult permits SAT or UNSAT only.")
        if self.verdict == VerificationVerdict.SAT:
            if self.proposal is None or self.route_verdict is None:
                raise ValueError("SAT route synthesis needs proposal and verdict.")
            if self.unsat_core:
                raise ValueError("SAT route synthesis must have empty unsat_core.")
        else:
            if self.proposal is not None:
                raise ValueError("UNSAT route synthesis must not return proposal.")
            if not self.unsat_core:
                raise ValueError("UNSAT route synthesis requires unsat_core.")
        return self


class WebhookApplicationRecord(StrictDomainModel):
    """Outcome of applying a single partner webhook to OrderLifecycleFSM."""

    event_id: str = Field(min_length=1, max_length=128)
    target_state: OrderState
    applied: bool
    deduplicated: bool
    rejected: bool = False
    error_code: FSMErrorCode | None = None
    detail: str = ""

    @model_validator(mode="after")
    def _check_outcome_flags(self) -> WebhookApplicationRecord:
        active_modes = int(self.applied) + int(self.deduplicated) + int(self.rejected)
        if active_modes != 1:
            raise ValueError("Exactly one of applied/deduplicated/rejected must hold.")
        if self.rejected and self.error_code is None:
            raise ValueError("Rejected webhook record requires an error_code.")
        if not self.rejected and self.error_code is not None:
            raise ValueError("Non-rejected webhook must not set error_code.")
        return self


class WebhookBatchResult(StrictDomainModel):
    """Aggregate result of idempotent partner webhook batch processing."""

    order_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    initial_state: OrderState
    final_state: OrderState
    snapshot: OrderSnapshot
    records: tuple[WebhookApplicationRecord, ...]
    applied_count: StrictInt = Field(ge=0)
    deduplicated_count: StrictInt = Field(ge=0)
    rejected_count: StrictInt = Field(ge=0)
    audit_trace_id: str | None = None

    @model_validator(mode="after")
    def _check_counts(self) -> WebhookBatchResult:
        total = self.applied_count + self.deduplicated_count + self.rejected_count
        if total != len(self.records):
            raise ValueError("Webhook outcome counts must sum to len(records).")
        if self.snapshot.order_id != self.order_id:
            raise ValueError("snapshot.order_id must match batch order_id.")
        if self.snapshot.state != self.final_state:
            raise ValueError("snapshot.state must match batch final_state.")
        return self


def _index_legs(legs: Sequence[CarrierLeg]) -> dict[str, CarrierLeg]:
    """Validate non-empty unique carrier legs and return a lookup map."""
    if not legs:
        raise ValueError("legs must not be empty.")
    leg_map: dict[str, CarrierLeg] = {}
    for leg in legs:
        if leg.leg_id in leg_map:
            raise ValueError(f"Duplicate leg_id in network: {leg.leg_id}")
        leg_map[leg.leg_id] = leg
    return leg_map


def _index_pudos(pudos: Sequence[PUDOPoint]) -> dict[str, PUDOPoint]:
    """Validate non-empty unique PUDO points and return a lookup map."""
    if not pudos:
        raise ValueError("pudos must not be empty.")
    pudo_map: dict[str, PUDOPoint] = {}
    for pudo in pudos:
        if pudo.pudo_id in pudo_map:
            raise ValueError(f"Duplicate pudo_id in registry: {pudo.pudo_id}")
        pudo_map[pudo.pudo_id] = pudo
    return pudo_map


def _is_pudo_eligible(
    request: ShipmentRoutingRequest,
    pudo: PUDOPoint,
) -> bool:
    """Return True when a PUDO satisfies every hard capability rule."""
    if not pudo.active:
        return False
    if pudo.country != request.destination_country:
        return False
    if request.requires_cod and not pudo.supports_cod:
        return False
    if request.is_return and not pudo.supports_returns:
        return False
    return Decimal(str(request.parcel_weight_kg)) <= Decimal(str(pudo.max_weight_kg))


def apply_disruption_overrides(
    legs: Sequence[CarrierLeg],
    pudos: Sequence[PUDOPoint],
    *,
    disabled_leg_ids: Sequence[str] = (),
    disabled_carriers: Sequence[str] = (),
    disabled_hubs: Sequence[str] = (),
    closed_pudo_ids: Sequence[str] = (),
) -> tuple[tuple[CarrierLeg, ...], tuple[PUDOPoint, ...]]:
    """Return updated immutable legs and PUDOs reflecting active disruptions."""
    off_legs = frozenset(disabled_leg_ids)
    off_carriers = frozenset(disabled_carriers)
    off_hubs = frozenset(disabled_hubs)
    off_pudos = frozenset(closed_pudo_ids)

    updated_legs = tuple(
        leg.model_copy(update={"available": False})
        if (
            leg.leg_id in off_legs
            or leg.carrier_id in off_carriers
            or leg.origin_hub in off_hubs
            or leg.dest_hub in off_hubs
        )
        else leg
        for leg in legs
    )
    updated_pudos = tuple(
        pudo.model_copy(update={"active": False})
        if (pudo.pudo_id in off_pudos or pudo.hub_id in off_hubs)
        else pudo
        for pudo in pudos
    )
    return (updated_legs, updated_pudos)


def build_default_carrier_network() -> tuple[tuple[CarrierLeg, ...], tuple[PUDOPoint, ...]]:
    """Build deterministic 6-carrier linehaul graph and 320-PUDO EU registry."""
    leg_specs: tuple[tuple[str, str, str, str, str, int, float], ...] = (
        ("LEG-PRG-LEJ-H1", "NORDIC-LH", "HUB-PRG", "HUB-LEJ", "4.20", 6, 31.5),
        ("LEG-PRG-LEJ-D1", "ALPINE-FREIGHT", "HUB-PRG", "HUB-LEJ", "5.80", 4, 50.0),
        ("LEG-PRG-VIE-G1", "GLS-LINE", "HUB-PRG", "HUB-VIE", "5.10", 5, 31.5),
        ("LEG-PRG-VIE-U1", "UPS-EU", "HUB-PRG", "HUB-VIE", "7.40", 3, 50.0),
        ("LEG-PRG-WAW-P1", "EURO-PARCEL", "HUB-PRG", "HUB-WAW", "6.20", 8, 31.5),
        ("LEG-PRG-WAW-F1", "FEDEX-REG", "HUB-PRG", "HUB-WAW", "9.50", 5, 50.0),
        ("LEG-LEJ-BER-H1", "NORDIC-LH", "HUB-LEJ", "HUB-BER", "3.40", 4, 31.5),
        ("LEG-LEJ-BER-D1", "ALPINE-FREIGHT", "HUB-LEJ", "HUB-BER", "4.90", 2, 50.0),
        ("LEG-LEJ-HAM-H1", "NORDIC-LH", "HUB-LEJ", "HUB-HAM", "5.25", 7, 31.5),
        ("LEG-LEJ-HAM-P1", "EURO-PARCEL", "HUB-LEJ", "HUB-HAM", "6.90", 5, 35.0),
        ("LEG-LEJ-FRA-H1", "NORDIC-LH", "HUB-LEJ", "HUB-FRA", "4.80", 6, 31.5),
        ("LEG-LEJ-FRA-D1", "ALPINE-FREIGHT", "HUB-LEJ", "HUB-FRA", "6.40", 4, 50.0),
        ("LEG-LEJ-MUC-G1", "GLS-LINE", "HUB-LEJ", "HUB-MUC", "5.10", 6, 31.5),
        ("LEG-LEJ-MUC-U1", "UPS-EU", "HUB-LEJ", "HUB-MUC", "7.20", 4, 50.0),
        ("LEG-BER-HAM-H1", "NORDIC-LH", "HUB-BER", "HUB-HAM", "2.90", 4, 31.5),
        ("LEG-BER-HAM-U1", "UPS-EU", "HUB-BER", "HUB-HAM", "4.50", 2, 50.0),
        ("LEG-BER-WAW-P1", "EURO-PARCEL", "HUB-BER", "HUB-WAW", "5.40", 7, 31.5),
        ("LEG-BER-AMS-G1", "GLS-LINE", "HUB-BER", "HUB-AMS", "7.10", 9, 31.5),
        ("LEG-FRA-AMS-H1", "NORDIC-LH", "HUB-FRA", "HUB-AMS", "4.60", 6, 31.5),
        ("LEG-FRA-AMS-D1", "ALPINE-FREIGHT", "HUB-FRA", "HUB-AMS", "6.30", 4, 50.0),
        ("LEG-FRA-PAR-P1", "EURO-PARCEL", "HUB-FRA", "HUB-PAR", "6.50", 8, 31.5),
        ("LEG-FRA-PAR-F1", "FEDEX-REG", "HUB-FRA", "HUB-PAR", "9.20", 5, 50.0),
        ("LEG-FRA-ZRH-G1", "GLS-LINE", "HUB-FRA", "HUB-ZRH", "6.80", 7, 31.5),
        ("LEG-FRA-ZRH-U1", "UPS-EU", "HUB-FRA", "HUB-ZRH", "9.10", 4, 50.0),
        ("LEG-MUC-VIE-H1", "NORDIC-LH", "HUB-MUC", "HUB-VIE", "4.10", 5, 31.5),
        ("LEG-MUC-ZRH-D1", "ALPINE-FREIGHT", "HUB-MUC", "HUB-ZRH", "5.70", 5, 50.0),
        ("LEG-AMS-LON-P1", "EURO-PARCEL", "HUB-AMS", "HUB-LON", "8.40", 10, 31.5),
        ("LEG-AMS-LON-F1", "FEDEX-REG", "HUB-AMS", "HUB-LON", "12.50", 6, 50.0),
        ("LEG-PAR-LON-H1", "NORDIC-LH", "HUB-PAR", "HUB-LON", "7.90", 9, 31.5),
        ("LEG-PAR-LON-U1", "UPS-EU", "HUB-PAR", "HUB-LON", "11.20", 5, 50.0),
    )
    legs = tuple(
        CarrierLeg(
            leg_id=leg_id,
            carrier_id=carrier_id,
            origin_hub=origin_hub,
            dest_hub=dest_hub,
            cost_eur=Decimal(cost_str),
            transit_hours=hours,
            max_weight_kg=max_w,
            available=True,
        )
        for leg_id, carrier_id, origin_hub, dest_hub, cost_str, hours, max_w in leg_specs
    )

    hub_countries: tuple[tuple[str, str], ...] = (
        ("HUB-BER", "DE"),
        ("HUB-HAM", "DE"),
        ("HUB-FRA", "DE"),
        ("HUB-MUC", "DE"),
        ("HUB-VIE", "AT"),
        ("HUB-WAW", "PL"),
        ("HUB-AMS", "NL"),
        ("HUB-PAR", "FR"),
        ("HUB-ZRH", "CH"),
        ("HUB-LON", "GB"),
    )
    weight_tiers: tuple[float, ...] = (10.0, 20.0, 31.5, 50.0)
    pudo_list: list[PUDOPoint] = []
    for hub_id, country in hub_countries:
        hub_tag = hub_id.replace("HUB-", "")
        for idx in range(1, 33):
            pudo_id = f"PUDO-{hub_tag}-{idx:03d}"
            supports_cod = (idx % 2 == 1) or (idx <= 8)
            supports_returns = (idx % 3 != 0) or (idx <= 8)
            max_weight = weight_tiers[(idx + 1) % len(weight_tiers)]
            active = idx % 10 != 0
            pudo_list.append(
                PUDOPoint(
                    pudo_id=pudo_id,
                    hub_id=hub_id,
                    country=country,
                    supports_cod=supports_cod,
                    supports_returns=supports_returns,
                    max_weight_kg=max_weight,
                    active=active,
                )
            )
    return (legs, tuple(pudo_list))


DEFAULT_CARRIER_LEGS, DEFAULT_CARRIER_PUDOS = build_default_carrier_network()


def get_default_carrier_network() -> tuple[tuple[CarrierLeg, ...], tuple[PUDOPoint, ...]]:
    """Return the default immutable multi-carrier and 320-PUDO network."""
    return (DEFAULT_CARRIER_LEGS, DEFAULT_CARRIER_PUDOS)


def verify_route_z3(
    request: ShipmentRoutingRequest,
    legs: Sequence[CarrierLeg],
    pudos: Sequence[PUDOPoint],
    proposal: RouteProposal,
) -> RouteVerdict:
    """Verify a RouteProposal against connectivity, PUDO, weight, budget, and SLA."""
    leg_map = _index_legs(legs)
    pudo_map = _index_pudos(pudos)

    solver = z3.Solver()
    solver.set(unsat_core=True)

    assumptions: list[Any] = []
    label_vars: dict[str, Any] = {}

    def _track(expr: Any, label: str) -> None:
        lit = label_vars.get(label)
        if lit is None:
            lit = z3.Bool(label)
            label_vars[label] = lit
            assumptions.append(lit)
        solver.add(z3.Implies(lit, expr))

    # Structural existence checks for legs and PUDO
    pudo = pudo_map.get(proposal.selected_pudo_id)
    if pudo is None:
        _track(z3.BoolVal(False), f"UNKNOWN_PUDO:{proposal.selected_pudo_id}")

    if not proposal.selected_leg_ids:
        _track(z3.BoolVal(False), "EMPTY_ROUTE")

    leg_counts: dict[str, int] = defaultdict(int)
    resolved_legs: list[CarrierLeg | None] = []
    known_legs: list[CarrierLeg] = []
    for leg_id in proposal.selected_leg_ids:
        leg_counts[leg_id] += 1
        leg_obj = leg_map.get(leg_id)
        resolved_legs.append(leg_obj)
        if leg_obj is None:
            _track(z3.BoolVal(False), f"UNKNOWN_LEG:{leg_id}")
        else:
            known_legs.append(leg_obj)

    for leg_id, count in sorted(leg_counts.items()):
        if count > 1 and leg_id in leg_map:
            _track(z3.BoolVal(False), f"DUPLICATE_LEG:{leg_id}")

    # Deterministic hub integer encoding
    all_hubs: set[str] = {request.origin_hub}
    if pudo is not None:
        all_hubs.add(pudo.hub_id)
    for leg_obj in known_legs:
        all_hubs.add(leg_obj.origin_hub)
        all_hubs.add(leg_obj.dest_hub)
    hub_to_int = {hub: idx for idx, hub in enumerate(sorted(all_hubs))}

    # Parcel weight variable in exact Z3 rational arithmetic
    parcel_w_var = z3.Real("parcel_weight_kg")
    solver.add(parcel_w_var == _to_z3_real(request.parcel_weight_kg))

    # Bind selected leg Z3 variables and check availability, weight, and connectivity
    leg_orig_vars: dict[int, Any] = {}
    leg_dest_vars: dict[int, Any] = {}
    for pos, leg_obj in enumerate(resolved_legs):
        if leg_obj is None:
            continue
        orig_v = z3.Int(f"leg_orig_{pos}")
        dest_v = z3.Int(f"leg_dest_{pos}")
        avail_v = z3.Bool(f"leg_avail_{pos}")
        solver.add(orig_v == z3.IntVal(hub_to_int[leg_obj.origin_hub]))
        solver.add(dest_v == z3.IntVal(hub_to_int[leg_obj.dest_hub]))
        solver.add(avail_v == z3.BoolVal(leg_obj.available))
        leg_orig_vars[pos] = orig_v
        leg_dest_vars[pos] = dest_v

        # Rule 1c: Leg availability
        _track(avail_v, f"LEG_UNAVAILABLE:{leg_obj.leg_id}")
        # Rule 3: Leg weight limit
        _track(
            parcel_w_var <= _to_z3_real(leg_obj.max_weight_kg),
            f"LEG_WEIGHT_EXCEEDED:{leg_obj.leg_id}",
        )
        # Rule 1d (self-loop check)
        _track(orig_v != dest_v, f"CYCLE_DETECTED:{leg_obj.origin_hub}")

    # Rule 1a: Origin hub match on first leg
    if resolved_legs and resolved_legs[0] is not None:
        _track(
            leg_orig_vars[0] == z3.IntVal(hub_to_int[request.origin_hub]),
            "ORIGIN_HUB_MISMATCH",
        )

    # Rule 1b: Stepwise contiguity between consecutive selected legs
    for pos in range(len(resolved_legs) - 1):
        curr_leg = resolved_legs[pos]
        next_leg = resolved_legs[pos + 1]
        if curr_leg is None or next_leg is None:
            continue
        _track(
            leg_dest_vars[pos] == leg_orig_vars[pos + 1],
            f"DISCONNECTED_LEG:{curr_leg.leg_id}:{next_leg.leg_id}",
        )

    # Rule 1e: Destination hub match on last leg against selected PUDO hub
    if resolved_legs and resolved_legs[-1] is not None and pudo is not None:
        last_pos = len(resolved_legs) - 1
        _track(
            leg_dest_vars[last_pos] == z3.IntVal(hub_to_int[pudo.hub_id]),
            f"DEST_HUB_MISMATCH:{pudo.pudo_id}",
        )

    # Rule 1f: Zero cycles across visited hub sequence
    if known_legs:
        visited_names: list[str] = []
        visited_vars: list[Any] = []
        for pos, leg_obj in enumerate(resolved_legs):
            if leg_obj is None:
                continue
            if not visited_names:
                visited_names.append(leg_obj.origin_hub)
                visited_vars.append(leg_orig_vars[pos])
            elif visited_names[-1] != leg_obj.origin_hub:
                visited_names.append(leg_obj.origin_hub)
                visited_vars.append(leg_orig_vars[pos])
            visited_names.append(leg_obj.dest_hub)
            visited_vars.append(leg_dest_vars[pos])

        hub_positions: dict[str, list[int]] = defaultdict(list)
        for v_idx, hub_name in enumerate(visited_names):
            hub_positions[hub_name].append(v_idx)

        repeated_hubs = sorted(
            hub_name for hub_name, idxs in hub_positions.items() if len(idxs) > 1
        )
        if repeated_hubs:
            for hub_name in repeated_hubs:
                pos_vars = [visited_vars[i] for i in hub_positions[hub_name]]
                _track(z3.Distinct(*pos_vars), f"CYCLE_DETECTED:{hub_name}")
        elif len(visited_vars) >= 2:
            _track(z3.Distinct(*visited_vars), "ROUTE_ACYCLIC")

    # Rule 2: PUDO eligibility, capabilities, and weight limit
    if pudo is not None:
        pudo_active_v = z3.Bool("pudo_active")
        solver.add(pudo_active_v == z3.BoolVal(pudo.active))
        _track(pudo_active_v, f"PUDO_INACTIVE:{pudo.pudo_id}")
        _track(
            z3.BoolVal(pudo.country == request.destination_country),
            f"PUDO_COUNTRY_MISMATCH:{pudo.pudo_id}:{request.destination_country}",
        )
        if request.requires_cod:
            _track(z3.BoolVal(pudo.supports_cod), f"PUDO_NO_COD:{pudo.pudo_id}")
        if request.is_return:
            _track(
                z3.BoolVal(pudo.supports_returns),
                f"PUDO_NO_RETURNS:{pudo.pudo_id}",
            )
        _track(
            parcel_w_var <= _to_z3_real(pudo.max_weight_kg),
            f"PUDO_WEIGHT_EXCEEDED:{pudo.pudo_id}",
        )

    # Rule 4: Exact Decimal cumulative cost & SLA transit hours caps
    total_cost_var = z3.Real("total_cost_eur")
    cost_terms = [_to_z3_real(leg_obj.cost_eur) for leg_obj in known_legs]
    solver.add(
        total_cost_var == (z3.Sum(cost_terms) if cost_terms else z3.RealVal(0))
    )
    _track(total_cost_var <= _to_z3_real(request.max_budget_eur), "BUDGET_EXCEEDED")

    total_sla_var = z3.Int("total_transit_hours")
    sla_terms = [z3.IntVal(leg_obj.transit_hours) for leg_obj in known_legs]
    solver.add(total_sla_var == (z3.Sum(sla_terms) if sla_terms else z3.IntVal(0)))
    _track(total_sla_var <= z3.IntVal(request.max_sla_hours), "SLA_EXCEEDED")

    exact_cost = sum((leg_obj.cost_eur for leg_obj in known_legs), Decimal("0"))
    exact_sla = sum(leg_obj.transit_hours for leg_obj in known_legs)

    violated = _extract_all_unsat_labels(solver, assumptions)
    if violated:
        return RouteVerdict(
            verdict=VerificationVerdict.UNSAT,
            unsat_core=violated,
            diagnostics=f"Z3 rejected route ({len(violated)} violated rules).",
            total_cost_eur=exact_cost,
            total_transit_hours=exact_sla,
            hop_count=len(known_legs),
            selected_leg_ids=proposal.selected_leg_ids,
            selected_pudo_id=proposal.selected_pudo_id,
            hub_path=(),
        )

    hub_path = (
        (known_legs[0].origin_hub, *(leg_obj.dest_hub for leg_obj in known_legs))
        if known_legs
        else ()
    )
    return RouteVerdict(
        verdict=VerificationVerdict.SAT,
        unsat_core=(),
        diagnostics="All Z3 linehaul and PUDO routing invariants satisfied.",
        total_cost_eur=exact_cost,
        total_transit_hours=exact_sla,
        hop_count=len(known_legs),
        selected_leg_ids=proposal.selected_leg_ids,
        selected_pudo_id=proposal.selected_pudo_id,
        hub_path=hub_path,
    )


def _diagnose_infeasible_pudos(
    request: ShipmentRoutingRequest,
    pudos: Sequence[PUDOPoint],
) -> tuple[str, ...]:
    """Return deterministic diagnostic labels when no eligible PUDO exists."""
    in_country = [p for p in pudos if p.country == request.destination_country]
    if not in_country:
        return (f"NO_PUDO_IN_COUNTRY:{request.destination_country}",)

    active = [p for p in in_country if p.active]
    if not active:
        return (f"NO_ACTIVE_PUDO:{request.destination_country}",)

    reasons: list[str] = []
    if request.requires_cod and not any(p.supports_cod for p in active):
        reasons.append(f"NO_COD_PUDO:{request.destination_country}")
    if request.is_return and not any(p.supports_returns for p in active):
        reasons.append(f"NO_RETURNS_PUDO:{request.destination_country}")
    parcel_w = Decimal(str(request.parcel_weight_kg))
    if not any(parcel_w <= Decimal(str(p.max_weight_kg)) for p in active):
        reasons.append("PUDO_WEIGHT_EXCEEDED")

    eligible_any_hub = [p for p in active if _is_pudo_eligible(request, p)]
    if eligible_any_hub and all(
        p.hub_id == request.origin_hub for p in eligible_any_hub
    ):
        reasons.append("NO_REMOTE_PUDO_HUB")

    if reasons:
        return tuple(sorted(set(reasons)))
    return (f"NO_ELIGIBLE_PUDO:{request.destination_country}",)


def _diagnose_infeasible_route(
    request: ShipmentRoutingRequest,
    ordered_legs: Sequence[CarrierLeg],
    dest_hubs: Sequence[str],
) -> tuple[str, ...]:
    """Extract minimal Z3 unsat_core explaining why route synthesis failed."""
    all_hubs = sorted(
        {request.origin_hub, *dest_hubs}
        | {leg.origin_hub for leg in ordered_legs}
        | {leg.dest_hub for leg in ordered_legs}
    )
    dest_hub_set = frozenset(dest_hubs)

    solver = z3.Solver()
    solver.set(unsat_core=True)

    use_leg = [z3.Bool(f"diag_leg_{idx}") for idx in range(len(ordered_legs))]
    is_dest = {hub: z3.Bool(f"diag_dest_{idx}") for idx, hub in enumerate(all_hubs)}
    rank = {hub: z3.Int(f"diag_rank_{idx}") for idx, hub in enumerate(all_hubs)}

    out_by_hub: dict[str, list[Any]] = defaultdict(list)
    in_by_hub: dict[str, list[Any]] = defaultdict(list)
    for idx, leg in enumerate(ordered_legs):
        out_by_hub[leg.origin_hub].append(use_leg[idx])
        in_by_hub[leg.dest_hub].append(use_leg[idx])

    flow_clauses: list[Any] = [
        z3.Sum([z3.If(is_dest[hub], 1, 0) for hub in all_hubs]) == 1,
        z3.Not(is_dest[request.origin_hub]),
        rank[request.origin_hub] == 0,
    ]
    for hub in all_hubs:
        if hub not in dest_hub_set:
            flow_clauses.append(z3.Not(is_dest[hub]))
        flow_clauses.append(rank[hub] >= 0)
        flow_clauses.append(rank[hub] <= len(all_hubs))
        out_sum = (
            z3.Sum([z3.If(v, 1, 0) for v in out_by_hub[hub]])
            if out_by_hub[hub]
            else z3.IntVal(0)
        )
        in_sum = (
            z3.Sum([z3.If(v, 1, 0) for v in in_by_hub[hub]])
            if in_by_hub[hub]
            else z3.IntVal(0)
        )
        if hub == request.origin_hub:
            flow_clauses.append(out_sum == 1)
            flow_clauses.append(in_sum == 0)
        else:
            flow_clauses.append(
                z3.If(
                    is_dest[hub],
                    z3.And(in_sum == 1, out_sum == 0),
                    z3.And(in_sum == out_sum, in_sum <= 1),
                )
            )
    for idx, leg in enumerate(ordered_legs):
        if leg.origin_hub == leg.dest_hub:
            flow_clauses.append(z3.Not(use_leg[idx]))
        else:
            flow_clauses.append(
                z3.Implies(
                    use_leg[idx],
                    rank[leg.dest_hub] == rank[leg.origin_hub] + 1,
                )
            )

    solver.assert_and_track(z3.And(*flow_clauses), "PATH_CONNECTIVITY")

    unavail_clauses = [
        z3.Not(use_leg[idx])
        for idx, leg in enumerate(ordered_legs)
        if not leg.available
    ]
    if unavail_clauses:
        solver.assert_and_track(z3.And(*unavail_clauses), "LEG_AVAILABILITY")

    parcel_w = Decimal(str(request.parcel_weight_kg))
    weight_clauses = [
        z3.Not(use_leg[idx])
        for idx, leg in enumerate(ordered_legs)
        if parcel_w > Decimal(str(leg.max_weight_kg))
    ]
    if weight_clauses:
        solver.assert_and_track(z3.And(*weight_clauses), "LEG_WEIGHT_LIMIT")

    total_cost = z3.Sum(
        [
            z3.If(use_leg[idx], _to_z3_real(leg.cost_eur), z3.RealVal(0))
            for idx, leg in enumerate(ordered_legs)
        ]
    )
    solver.assert_and_track(
        total_cost <= _to_z3_real(request.max_budget_eur),
        "BUDGET_EXCEEDED",
    )

    total_sla = z3.Sum(
        [
            z3.If(use_leg[idx], z3.IntVal(leg.transit_hours), z3.IntVal(0))
            for idx, leg in enumerate(ordered_legs)
        ]
    )
    solver.assert_and_track(
        total_sla <= z3.IntVal(request.max_sla_hours),
        "SLA_EXCEEDED",
    )

    if solver.check() == z3.unsat:
        labels = sorted(str(atom) for atom in solver.unsat_core())
        if labels:
            return tuple(labels)
    return ("INFEASIBLE_ROUTE",)


def synthesize_optimal_route(
    request: ShipmentRoutingRequest,
    legs: Sequence[CarrierLeg],
    pudos: Sequence[PUDOPoint],
    *,
    priority_mode: RoutePriorityMode = "cost_first",
) -> RouteSynthesisResult:
    """Synthesize deterministic optimal multi-leg route and PUDO via Z3."""
    if priority_mode not in {"cost_first", "sla_first"}:
        raise ValueError("priority_mode must be 'cost_first' or 'sla_first'.")

    leg_map = _index_legs(legs)
    pudo_map = _index_pudos(pudos)

    ordered_legs = tuple(sorted(leg_map.values(), key=lambda leg: leg.leg_id))
    ordered_pudos = tuple(sorted(pudo_map.values(), key=lambda p: p.pudo_id))

    # Select lexicographically smallest eligible PUDO per remote hub
    best_pudo_by_hub: dict[str, PUDOPoint] = {}
    for pudo in ordered_pudos:
        if pudo.hub_id == request.origin_hub:
            continue
        if _is_pudo_eligible(request, pudo) and pudo.hub_id not in best_pudo_by_hub:
            best_pudo_by_hub[pudo.hub_id] = pudo

    if not best_pudo_by_hub:
        core_labels = _diagnose_infeasible_pudos(request, ordered_pudos)
        return RouteSynthesisResult(
            verdict=VerificationVerdict.UNSAT,
            proposal=None,
            route_verdict=None,
            unsat_core=core_labels,
            diagnostics="No eligible destination PUDO satisfies request rules.",
        )

    dest_hubs = tuple(sorted(best_pudo_by_hub.keys()))
    dest_hub_set = frozenset(dest_hubs)
    all_hubs = tuple(
        sorted(
            {request.origin_hub, *dest_hubs}
            | {leg.origin_hub for leg in ordered_legs}
            | {leg.dest_hub for leg in ordered_legs}
        )
    )

    opt = z3.Optimize()
    use_leg = [z3.Bool(f"opt_leg_{idx}") for idx in range(len(ordered_legs))]
    is_dest = {hub: z3.Bool(f"opt_dest_{idx}") for idx, hub in enumerate(all_hubs)}
    rank = {hub: z3.Int(f"opt_rank_{idx}") for idx, hub in enumerate(all_hubs)}
    chosen_dest_idx = z3.Int("opt_dest_idx")

    parcel_w = Decimal(str(request.parcel_weight_kg))
    out_by_hub: dict[str, list[Any]] = defaultdict(list)
    in_by_hub: dict[str, list[Any]] = defaultdict(list)

    for idx, leg in enumerate(ordered_legs):
        out_by_hub[leg.origin_hub].append(use_leg[idx])
        in_by_hub[leg.dest_hub].append(use_leg[idx])
        if (
            not leg.available
            or leg.origin_hub == leg.dest_hub
            or parcel_w > Decimal(str(leg.max_weight_kg))
        ):
            opt.add(z3.Not(use_leg[idx]))
        else:
            opt.add(
                z3.Implies(
                    use_leg[idx],
                    rank[leg.dest_hub] == rank[leg.origin_hub] + 1,
                )
            )

    opt.add(z3.Sum([z3.If(is_dest[hub], 1, 0) for hub in all_hubs]) == 1)
    opt.add(z3.Not(is_dest[request.origin_hub]))
    opt.add(rank[request.origin_hub] == 0)

    pudo_order_by_hub = {
        pudo.hub_id: p_idx
        for p_idx, pudo in enumerate(
            sorted(best_pudo_by_hub.values(), key=lambda p: p.pudo_id)
        )
    }

    for hub in all_hubs:
        opt.add(rank[hub] >= 0)
        opt.add(rank[hub] <= len(all_hubs))
        if hub not in dest_hub_set:
            opt.add(z3.Not(is_dest[hub]))
        else:
            opt.add(
                z3.Implies(
                    is_dest[hub],
                    chosen_dest_idx == z3.IntVal(pudo_order_by_hub[hub]),
                )
            )

        out_sum = (
            z3.Sum([z3.If(v, 1, 0) for v in out_by_hub[hub]])
            if out_by_hub[hub]
            else z3.IntVal(0)
        )
        in_sum = (
            z3.Sum([z3.If(v, 1, 0) for v in in_by_hub[hub]])
            if in_by_hub[hub]
            else z3.IntVal(0)
        )
        if hub == request.origin_hub:
            opt.add(out_sum == 1)
            opt.add(in_sum == 0)
        else:
            opt.add(
                z3.If(
                    is_dest[hub],
                    z3.And(in_sum == 1, out_sum == 0),
                    z3.And(in_sum == out_sum, in_sum <= 1),
                )
            )

    total_cost = z3.Sum(
        [
            z3.If(use_leg[idx], _to_z3_real(leg.cost_eur), z3.RealVal(0))
            for idx, leg in enumerate(ordered_legs)
        ]
    )
    total_sla = z3.Sum(
        [
            z3.If(use_leg[idx], z3.IntVal(leg.transit_hours), z3.IntVal(0))
            for idx, leg in enumerate(ordered_legs)
        ]
    )
    hop_count = z3.Sum([z3.If(v, 1, 0) for v in use_leg])
    leg_tie_score = z3.Sum(
        [z3.If(use_leg[idx], idx + 1, 0) for idx in range(len(ordered_legs))]
    )

    opt.add(total_cost <= _to_z3_real(request.max_budget_eur))
    opt.add(total_sla <= z3.IntVal(request.max_sla_hours))

    opt.set("priority", "lex")
    if priority_mode == "cost_first":
        opt.minimize(total_cost)
        opt.minimize(total_sla)
    else:
        opt.minimize(total_sla)
        opt.minimize(total_cost)
    opt.minimize(hop_count)
    opt.minimize(chosen_dest_idx)
    opt.minimize(leg_tie_score)

    if opt.check() != z3.sat:
        core_labels = _diagnose_infeasible_route(request, ordered_legs, dest_hubs)
        return RouteSynthesisResult(
            verdict=VerificationVerdict.UNSAT,
            proposal=None,
            route_verdict=None,
            unsat_core=core_labels,
            diagnostics="No feasible route satisfies connectivity, budget, and SLA.",
        )

    model = opt.model()
    selected_by_origin: dict[str, CarrierLeg] = {}
    for idx, leg in enumerate(ordered_legs):
        if bool(z3.is_true(model.evaluate(use_leg[idx], model_completion=True))):
            selected_by_origin[leg.origin_hub] = leg

    chosen_hub: str | None = None
    for hub in dest_hubs:
        if bool(z3.is_true(model.evaluate(is_dest[hub], model_completion=True))):
            chosen_hub = hub
            break

    if chosen_hub is None or request.origin_hub not in selected_by_origin:
        return RouteSynthesisResult(
            verdict=VerificationVerdict.UNSAT,
            proposal=None,
            route_verdict=None,
            unsat_core=("PATH_CONNECTIVITY",),
            diagnostics="Solver model did not produce a connected route.",
        )

    # Trace ordered path from origin_hub to chosen_hub
    ordered_selected_ids: list[str] = []
    visited: set[str] = {request.origin_hub}
    cursor = request.origin_hub
    while cursor != chosen_hub:
        next_leg = selected_by_origin.get(cursor)
        if next_leg is None or next_leg.dest_hub in visited:
            return RouteSynthesisResult(
                verdict=VerificationVerdict.UNSAT,
                proposal=None,
                route_verdict=None,
                unsat_core=("PATH_CONNECTIVITY",),
                diagnostics="Failed to reconstruct simple path from Z3 model.",
            )
        ordered_selected_ids.append(next_leg.leg_id)
        cursor = next_leg.dest_hub
        visited.add(cursor)

    chosen_pudo = best_pudo_by_hub[chosen_hub]
    proposal = RouteProposal(
        selected_leg_ids=tuple(ordered_selected_ids),
        selected_pudo_id=chosen_pudo.pudo_id,
        rationale="Synthesized deterministically by z3.Optimize().",
    )
    verified = verify_route_z3(request, ordered_legs, ordered_pudos, proposal)
    if verified.verdict != VerificationVerdict.SAT:
        return RouteSynthesisResult(
            verdict=VerificationVerdict.UNSAT,
            proposal=None,
            route_verdict=verified,
            unsat_core=verified.unsat_core,
            diagnostics="Cross-verification rejected synthesized route.",
        )

    return RouteSynthesisResult(
        verdict=VerificationVerdict.SAT,
        proposal=proposal,
        route_verdict=verified,
        unsat_core=(),
        diagnostics="Optimal route synthesized and cross-verified by Z3.",
    )


def build_route_prompt(
    request: ShipmentRoutingRequest,
    legs: Sequence[CarrierLeg],
    pudos: Sequence[PUDOPoint],
    *,
    disruption_alert: str = "",
    max_pudos_in_prompt: int = 25,
) -> str:
    """Build deterministic prompt for CEGIS route planning and re-routing."""
    ordered_legs = sorted(legs, key=lambda leg: leg.leg_id)
    country_pudos = sorted(
        (p for p in pudos if p.country == request.destination_country),
        key=lambda p: (not _is_pudo_eligible(request, p), p.pudo_id),
    )
    shown_pudos = country_pudos[:max_pudos_in_prompt]

    lines = [
        f"Propose a valid RouteProposal JSON for order {request.order_id}.",
        (
            f"origin={request.origin_hub} dest_country={request.destination_country} "
            f"weight={request.parcel_weight_kg}kg cod={request.requires_cod} "
            f"return={request.is_return} max_budget={request.max_budget_eur}EUR "
            f"max_sla={request.max_sla_hours}h"
        ),
        "Hard rules: connected cycle-free path of available legs to active PUDO,",
        "matching country/COD/returns/weight caps, within budget and SLA.",
    ]
    if disruption_alert.strip():
        lines.append(f"Disruption alert: {disruption_alert.strip()}")

    lines.append("Carrier legs:")
    for leg in ordered_legs:
        lines.append(
            f"- {leg.leg_id} carrier={leg.carrier_id} "
            f"{leg.origin_hub}->{leg.dest_hub} cost={leg.cost_eur}EUR "
            f"hrs={leg.transit_hours} max_wt={leg.max_weight_kg}kg "
            f"avail={leg.available}"
        )

    lines.append("Destination PUDO candidates:")
    for pudo in shown_pudos:
        lines.append(
            f"- {pudo.pudo_id} hub={pudo.hub_id} country={pudo.country} "
            f"cod={pudo.supports_cod} ret={pudo.supports_returns} "
            f"max_wt={pudo.max_weight_kg}kg active={pudo.active}"
        )
    return "\n".join(lines)


def make_route_verifier(
    request: ShipmentRoutingRequest,
    legs: Sequence[CarrierLeg],
    pudos: Sequence[PUDOPoint],
) -> Callable[[RouteProposal], SymbolicCheckResult]:
    """Wrap verify_route_z3 as a CEGISOrchestrator verifier callback."""
    leg_tuple = tuple(legs)
    pudo_tuple = tuple(pudos)

    def _verify(proposal: RouteProposal) -> SymbolicCheckResult:
        verdict = verify_route_z3(request, leg_tuple, pudo_tuple, proposal)
        return verdict.to_symbolic_check_result()

    return _verify


async def run_route_cegis(
    *,
    request: ShipmentRoutingRequest,
    legs: Sequence[CarrierLeg],
    pudos: Sequence[PUDOPoint],
    proposal_client: ProposalClient,
    disruption_alert: str = "",
    audit_store: DuckDBAuditStore | None = None,
    cegis_config: CEGISConfig | None = None,
    trace_id: str | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> CEGISResult[RouteProposal]:
    """Run bounded CEGIS disruption re-planning backed by verify_route_z3."""
    base_prompt = build_route_prompt(
        request,
        legs,
        pudos,
        disruption_alert=disruption_alert,
    )
    verifier = make_route_verifier(request, legs, pudos)
    orchestrator = CEGISOrchestrator(
        proposal_model=RouteProposal,
        verifier=verifier,
        client=proposal_client,
        audit_store=audit_store,
        config=cegis_config,
        clock=clock,
    )
    return await orchestrator.run(
        order_id=request.order_id,
        node=PipelineNode.ROUTING_PUDO,
        base_prompt=base_prompt,
        trace_id=trace_id,
    )


def synthesize_route_dispatch_event(
    *,
    request: ShipmentRoutingRequest,
    verdict: RouteVerdict,
    event_id: str | None = None,
    occurred_at_utc: datetime | None = None,
    source: str = "linehaul_routing",
    clock: Callable[[], datetime] = _utc_now,
) -> OrderEvent:
    """Synthesize a dispatch OrderEvent from a SAT Z3 RouteVerdict."""
    if verdict.verdict != VerificationVerdict.SAT:
        raise ValueError("Cannot synthesize dispatch event from UNSAT verdict.")

    target_state = (
        OrderState.RETURN_IN_TRANSIT
        if request.is_return
        else OrderState.LINEHAUL_IN_TRANSIT
    )
    if event_id is None:
        digest = compute_payload_hash(
            {
                "order_id": request.order_id,
                "target_state": target_state.value,
                "legs": list(verdict.selected_leg_ids),
                "pudo": verdict.selected_pudo_id,
                "cost": str(verdict.total_cost_eur),
                "sla": verdict.total_transit_hours,
            }
        )
        resolved_event_id = f"EVT-ROUTE-{digest[:12]}"
    else:
        resolved_event_id = event_id

    reason = (
        f"Z3 route SAT via {len(verdict.selected_leg_ids)} legs "
        f"to {verdict.selected_pudo_id} "
        f"({verdict.total_cost_eur}EUR, {verdict.total_transit_hours}h)."
    )[:256]

    ts_utc = occurred_at_utc if occurred_at_utc is not None else clock()
    return OrderEvent(
        event_id=resolved_event_id,
        order_id=request.order_id,
        target_state=target_state,
        occurred_at_utc=ts_utc,
        source=source,
        reason=reason,
    )


def apply_partner_webhook_batch(
    snapshot: OrderSnapshot,
    events: Sequence[OrderEvent],
    *,
    strict: bool = False,
    audit_store: DuckDBAuditStore | None = None,
    trace_id: str | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> WebhookBatchResult:
    """Apply partner webhooks idempotently via OrderLifecycleFSM with audit."""
    initial_state = snapshot.state
    current = snapshot
    records: list[WebhookApplicationRecord] = []
    applied_count = 0
    deduplicated_count = 0
    rejected_count = 0

    resolved_trace_id: str | None = None
    next_iter = 0
    if audit_store is not None and events:
        if trace_id is not None:
            resolved_trace_id = trace_id
        else:
            batch_digest = compute_payload_hash(
                {
                    "order_id": snapshot.order_id,
                    "initial_state": initial_state.value,
                    "event_ids": [evt.event_id for evt in events],
                }
            )
            resolved_trace_id = f"webhook-{snapshot.order_id}-{batch_digest[:12]}"
        next_iter = len(audit_store.get_trace(resolved_trace_id)) + 1

    for event in events:
        try:
            res = OrderLifecycleFSM.apply(current, event)
        except FSMTransitionError as exc:
            if audit_store is not None and resolved_trace_id is not None:
                core_label = f"FSM_{exc.code.value}:{event.event_id}"
                audit_store.append(
                    AuditRecord(
                        trace_id=resolved_trace_id,
                        order_id=snapshot.order_id,
                        node=PipelineNode.ROUTING_PUDO,
                        iteration=next_iter,
                        verdict=VerificationVerdict.UNSAT,
                        unsat_core_json=json.dumps([core_label], separators=(",", ":")),
                        payload_hash=compute_payload_hash(event),
                        created_at_utc=clock(),
                    )
                )
                next_iter += 1
            if strict:
                raise
            rejected_count += 1
            records.append(
                WebhookApplicationRecord(
                    event_id=event.event_id,
                    target_state=event.target_state,
                    applied=False,
                    deduplicated=False,
                    rejected=True,
                    error_code=exc.code,
                    detail=exc.detail,
                )
            )
            continue

        current = res.snapshot
        if res.applied:
            applied_count += 1
            detail = f"Applied {res.previous_state.value}->{res.current_state.value}."
        else:
            deduplicated_count += 1
            detail = "Duplicate event_id ignored idempotently."

        records.append(
            WebhookApplicationRecord(
                event_id=event.event_id,
                target_state=event.target_state,
                applied=res.applied,
                deduplicated=res.deduplicated,
                rejected=False,
                error_code=None,
                detail=detail,
            )
        )
        if audit_store is not None and resolved_trace_id is not None:
            audit_store.append(
                AuditRecord(
                    trace_id=resolved_trace_id,
                    order_id=snapshot.order_id,
                    node=PipelineNode.ROUTING_PUDO,
                    iteration=next_iter,
                    verdict=VerificationVerdict.SAT,
                    unsat_core_json="[]",
                    payload_hash=compute_payload_hash(event),
                    created_at_utc=clock(),
                )
            )
            next_iter += 1

    return WebhookBatchResult(
        order_id=snapshot.order_id,
        initial_state=initial_state,
        final_state=current.state,
        snapshot=current,
        records=tuple(records),
        applied_count=applied_count,
        deduplicated_count=deduplicated_count,
        rejected_count=rejected_count,
        audit_trace_id=resolved_trace_id,
    )
