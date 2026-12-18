"""B2C Expedition & PVZ 8-state workflow, Mermaid compiler, and Z3 proofs."""

from __future__ import annotations

import hashlib
from typing import Literal

import z3
from pydantic import BaseModel, ConfigDict, Field, model_validator

EXPEDITION_STATES: tuple[str, ...] = (
    "warehouse_outbound",
    "transport_order",
    "in_transport",
    "in_parcelshop",
    "delivered",
    "customer_return",
    "carrier_pickup",
    "returned",
)

EXPEDITION_ROLES: tuple[str, ...] = (
    "expedition_dispatcher",
    "integration_engineer",
    "pvz_clerk",
)

CarrierSubstate = Literal[
    "manifested",
    "hub_sorted",
    "linehaul",
    "out_for_pvz",
]
ParcelPriority = Literal["standard", "express", "same_day"]

CARRIER_SUBSTATES: tuple[CarrierSubstate, ...] = (
    "manifested",
    "hub_sorted",
    "linehaul",
    "out_for_pvz",
)

PARCEL_PRIORITIES: tuple[ParcelPriority, ...] = (
    "standard",
    "express",
    "same_day",
)

_MERMAID_LINE_CAP = 85


class StrictExpeditionModel(BaseModel):
    """Frozen Pydantic v2 base rejecting unknown fields."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class ExpeditionStateNode(StrictExpeditionModel):
    """State node in the B2C expedition and PVZ lifecycle graph."""

    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    is_return_branch: bool = False


class ExpeditionRole(StrictExpeditionModel):
    """RBAC actor role permitted on expedition workflow transitions."""

    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    read_only: bool = False


class ExpeditionTransition(StrictExpeditionModel):
    """Directed transition between two expedition workflow states."""

    id: str = Field(min_length=1)
    source: str = Field(min_length=1)
    target: str = Field(min_length=1)
    action: str = Field(min_length=1)
    allowed_roles: list[str] = Field(default_factory=list)
    requires_barcode: bool = True
    requires_cod_settlement: bool = False


class ParcelManifestItem(StrictExpeditionModel):
    """Single line item inside a B2C parcel manifest."""

    sku: str = Field(min_length=1)
    description: str = Field(min_length=1)
    quantity: int = Field(ge=1)
    unit_value_eur: float = Field(ge=0.0)


class ParcelRecord(StrictExpeditionModel):
    """Unique parcel manifest, SLA budget, and COD settlement target."""

    parcel_barcode: str = Field(min_length=1)
    order_id: str = Field(min_length=1)
    priority: ParcelPriority = "standard"
    carrier_substate: CarrierSubstate = "manifested"
    cod_amount_cents: int = Field(ge=0)
    cod_collected_cents: int = Field(default=0, ge=0)
    pallet_or_shelf_location: str = Field(min_length=1)
    pvz_id: str = Field(min_length=1)
    sla_deadline_hours: int = Field(ge=1)
    elapsed_hours: int = Field(default=0, ge=0)
    clerk_id: str = ""
    items: list[ParcelManifestItem] = Field(min_length=1)


class ExpeditionMasterDataItem(StrictExpeditionModel):
    """Read-only PVZ and carrier partner master data entry."""

    pvz_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    city: str = Field(min_length=1)
    carrier_code: str = Field(min_length=1)
    cod_supported: bool = True
    max_hold_days: int = Field(default=7, ge=1)


class CodSettlementResult(StrictExpeditionModel):
    """Z3 QF_LIA proof verdict for EXP-INV-04 exact COD settlement."""

    sat: bool
    parcel_barcode: str
    expected_cod_cents: int
    collected_cod_cents: int
    variance_cents: int
    unsat_cores: list[list[str]] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)


class ExpeditionVerificationResult(StrictExpeditionModel):
    """Aggregated Z3 proof verdict for reachability, lock, and RBAC."""

    sat: bool
    checked_invariants: list[str] = Field(default_factory=list)
    unsat_cores: list[list[str]] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)


class ExpeditionWorkflowSpec(StrictExpeditionModel):
    """Complete B2C expedition FSM, RBAC roles, parcels, and master data."""

    workflow_id: str = "b2c_expedition_pvz_flow"
    initial_state: str
    terminal_states: list[str] = Field(min_length=1)
    states: list[ExpeditionStateNode] = Field(min_length=1)
    roles: list[ExpeditionRole] = Field(min_length=1)
    transitions: list[ExpeditionTransition] = Field(default_factory=list)
    carrier_substates: list[CarrierSubstate] = Field(
        default_factory=lambda: list(CARRIER_SUBSTATES)
    )
    parcels: list[ParcelRecord] = Field(min_length=1)
    master_data: list[ExpeditionMasterDataItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_structure(self) -> ExpeditionWorkflowSpec:
        """Validate state refs, roles, transitions, and unique barcodes."""
        state_ids = self._validate_unique_ids(
            [s.id for s in self.states], "state"
        )
        if self.initial_state not in state_ids:
            msg = f"Unknown initial_state: {self.initial_state}"
            raise ValueError(msg)
        for term in self.terminal_states:
            if term not in state_ids:
                msg = f"Unknown terminal state: {term}"
                raise ValueError(msg)

        role_ids = self._validate_unique_ids(
            [r.id for r in self.roles], "role"
        )
        self._validate_unique_ids(
            [t.id for t in self.transitions], "transition"
        )
        for tx in self.transitions:
            if tx.source not in state_ids or tx.target not in state_ids:
                msg = f"Transition {tx.id} references unknown state"
                raise ValueError(msg)
            for rid in tx.allowed_roles:
                if rid not in role_ids:
                    msg = f"Transition {tx.id} references unknown role {rid}"
                    raise ValueError(msg)

        self._validate_unique_ids(
            [p.parcel_barcode for p in self.parcels], "parcel_barcode"
        )
        return self

    @staticmethod
    def _validate_unique_ids(ids: list[str], kind: str) -> set[str]:
        """Ensure identifiers are unique within a collection."""
        seen: set[str] = set()
        for item_id in ids:
            if item_id in seen:
                msg = f"Duplicate {kind} id: {item_id}"
                raise ValueError(msg)
            seen.add(item_id)
        return seen


def build_default_expedition_spec() -> ExpeditionWorkflowSpec:
    """Build the canonical 8-state B2C expedition and PVZ workflow."""
    states = [
        ExpeditionStateNode(
            id="warehouse_outbound",
            label="Warehouse Outbound",
        ),
        ExpeditionStateNode(
            id="transport_order",
            label="Transport Order",
        ),
        ExpeditionStateNode(
            id="in_transport",
            label="In Transport",
        ),
        ExpeditionStateNode(
            id="in_parcelshop",
            label="In Parcelshop (PVZ)",
        ),
        ExpeditionStateNode(
            id="delivered",
            label="Delivered",
        ),
        ExpeditionStateNode(
            id="customer_return",
            label="Customer Return",
            is_return_branch=True,
        ),
        ExpeditionStateNode(
            id="carrier_pickup",
            label="Carrier Return Pickup",
            is_return_branch=True,
        ),
        ExpeditionStateNode(
            id="returned",
            label="Returned to Warehouse",
            is_return_branch=True,
        ),
    ]
    roles = [
        ExpeditionRole(
            id="expedition_dispatcher",
            label="Expedition Dispatcher",
        ),
        ExpeditionRole(
            id="integration_engineer",
            label="Carrier Integration Engineer",
        ),
        ExpeditionRole(
            id="pvz_clerk",
            label="PVZ Pickup Clerk",
        ),
    ]
    transitions = [
        ExpeditionTransition(
            id="t_outbound_to_transport_order",
            source="warehouse_outbound",
            target="transport_order",
            action="create_transport_order",
            allowed_roles=["expedition_dispatcher"],
            requires_barcode=True,
            requires_cod_settlement=False,
        ),
        ExpeditionTransition(
            id="t_transport_order_to_in_transport",
            source="transport_order",
            target="in_transport",
            action="confirm_carrier_handoff",
            allowed_roles=["expedition_dispatcher", "integration_engineer"],
            requires_barcode=True,
            requires_cod_settlement=False,
        ),
        ExpeditionTransition(
            id="t_in_transport_to_parcelshop",
            source="in_transport",
            target="in_parcelshop",
            action="scan_pvz_intake",
            allowed_roles=["pvz_clerk"],
            requires_barcode=True,
            requires_cod_settlement=False,
        ),
        ExpeditionTransition(
            id="t_parcelshop_to_delivered",
            source="in_parcelshop",
            target="delivered",
            action="complete_customer_pickup",
            allowed_roles=["pvz_clerk"],
            requires_barcode=True,
            requires_cod_settlement=True,
        ),
        ExpeditionTransition(
            id="t_parcelshop_to_customer_return",
            source="in_parcelshop",
            target="customer_return",
            action="initiate_unclaimed_return",
            allowed_roles=["pvz_clerk"],
            requires_barcode=True,
            requires_cod_settlement=False,
        ),
        ExpeditionTransition(
            id="t_customer_return_to_carrier_pickup",
            source="customer_return",
            target="carrier_pickup",
            action="hand_return_to_carrier",
            allowed_roles=["pvz_clerk"],
            requires_barcode=True,
            requires_cod_settlement=False,
        ),
        ExpeditionTransition(
            id="t_carrier_pickup_to_returned",
            source="carrier_pickup",
            target="returned",
            action="confirm_warehouse_return",
            allowed_roles=["expedition_dispatcher"],
            requires_barcode=True,
            requires_cod_settlement=False,
        ),
    ]
    parcels = [
        ParcelRecord(
            parcel_barcode="PCL-1001",
            order_id="ORD-9001",
            priority="express",
            carrier_substate="manifested",
            cod_amount_cents=4500,
            cod_collected_cents=0,
            pallet_or_shelf_location="PALLET-EXP-01",
            pvz_id="PVZ-BER-01",
            sla_deadline_hours=24,
            elapsed_hours=6,
            clerk_id="",
            items=[
                ParcelManifestItem(
                    sku="SKU-COFFEE-01",
                    description="Roasted Espresso Beans 1kg",
                    quantity=2,
                    unit_value_eur=22.5,
                )
            ],
        ),
        ParcelRecord(
            parcel_barcode="PCL-1002",
            order_id="ORD-9002",
            priority="standard",
            carrier_substate="hub_sorted",
            cod_amount_cents=2900,
            cod_collected_cents=0,
            pallet_or_shelf_location="SHELF-PVZ-B3",
            pvz_id="PVZ-BER-01",
            sla_deadline_hours=48,
            elapsed_hours=18,
            clerk_id="CLK-07",
            items=[
                ParcelManifestItem(
                    sku="SKU-TEA-02",
                    description="Assorted Herbal Tea Box",
                    quantity=1,
                    unit_value_eur=29.0,
                )
            ],
        ),
        ParcelRecord(
            parcel_barcode="PCL-1003",
            order_id="ORD-9003",
            priority="same_day",
            carrier_substate="out_for_pvz",
            cod_amount_cents=0,
            cod_collected_cents=0,
            pallet_or_shelf_location="SHELF-PVZ-M1",
            pvz_id="PVZ-MUC-02",
            sla_deadline_hours=12,
            elapsed_hours=4,
            clerk_id="CLK-12",
            items=[
                ParcelManifestItem(
                    sku="SKU-BOOK-03",
                    description="Operations Field Manual",
                    quantity=1,
                    unit_value_eur=34.0,
                )
            ],
        ),
    ]
    master_data = [
        ExpeditionMasterDataItem(
            pvz_id="PVZ-BER-01",
            name="Berlin Mitte ParcelShop",
            city="Berlin",
            carrier_code="DHL-DE",
            cod_supported=True,
            max_hold_days=7,
        ),
        ExpeditionMasterDataItem(
            pvz_id="PVZ-MUC-02",
            name="Munich Central ParcelShop",
            city="Munich",
            carrier_code="DPD-DE",
            cod_supported=True,
            max_hold_days=7,
        ),
    ]
    return ExpeditionWorkflowSpec(
        workflow_id="b2c_expedition_pvz_flow",
        initial_state="warehouse_outbound",
        terminal_states=["delivered", "returned"],
        states=states,
        roles=roles,
        transitions=transitions,
        carrier_substates=list(CARRIER_SUBSTATES),
        parcels=parcels,
        master_data=master_data,
    )


def _clamp_line(line: str, max_len: int = _MERMAID_LINE_CAP) -> str:
    """Clamp a Mermaid output line to at most max_len characters."""
    return line if len(line) <= max_len else line[:max_len]


def compile_expedition_mermaid(spec: ExpeditionWorkflowSpec) -> str:
    """Compile a deterministic, <=85-char Mermaid stateDiagram-v2 string."""
    body_lines: list[str] = [
        "stateDiagram-v2",
        _clamp_line(f"    [*] --> {spec.initial_state}"),
    ]
    sorted_txs = sorted(
        spec.transitions,
        key=lambda t: (t.source, t.target, t.id),
    )
    for tx in sorted_txs:
        cod_tag = " [COD]" if tx.requires_cod_settlement else ""
        edge = f"    {tx.source} --> {tx.target}: {tx.action}{cod_tag}"
        body_lines.append(_clamp_line(edge))

    for term in sorted(spec.terminal_states):
        body_lines.append(_clamp_line(f"    {term} --> [*]"))

    body = "\n".join(body_lines)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    header = f"%% sha256: {digest}"
    return f"{header}\n{body}"


def verify_cod_settlement_z3(
    parcel: ParcelRecord,
    collected_cents: int,
) -> CodSettlementResult:
    """Verify EXP-INV-04 exact COD settlement using Z3 QF_LIA."""
    solver = z3.SolverFor("QF_LIA")
    solver.set("unsat_core", True)

    expected_var = z3.Int("expected_cod_cents")
    collected_var = z3.Int("collected_cod_cents")

    solver.assert_and_track(
        expected_var == parcel.cod_amount_cents,
        "exp_inv_04_expected_cod",
    )
    solver.assert_and_track(
        collected_var == collected_cents,
        "exp_inv_04_collected_cod",
    )
    solver.assert_and_track(
        expected_var >= 0,
        "exp_inv_04_nonneg_expected",
    )
    solver.assert_and_track(
        collected_var >= 0,
        "exp_inv_04_nonneg_collected",
    )
    solver.assert_and_track(
        collected_var == expected_var,
        "exp_inv_04_exact_settlement",
    )

    variance = parcel.cod_amount_cents - collected_cents
    if solver.check() == z3.sat:
        return CodSettlementResult(
            sat=True,
            parcel_barcode=parcel.parcel_barcode,
            expected_cod_cents=parcel.cod_amount_cents,
            collected_cod_cents=collected_cents,
            variance_cents=0,
            unsat_cores=[],
            violations=[],
        )

    core = sorted(str(item) for item in solver.unsat_core())
    detail = (
        f"EXP-INV-04: COD mismatch for {parcel.parcel_barcode} "
        f"(expected={parcel.cod_amount_cents}, collected={collected_cents})"
    )
    return CodSettlementResult(
        sat=False,
        parcel_barcode=parcel.parcel_barcode,
        expected_cod_cents=parcel.cod_amount_cents,
        collected_cod_cents=collected_cents,
        variance_cents=variance,
        unsat_cores=[core],
        violations=[detail],
    )


def _check_bounded_reachability_z3(
    spec: ExpeditionWorkflowSpec,
    max_depth: int,
) -> tuple[list[list[str]], list[str]]:
    """Verify EXP-INV-01 bounded reachability for all states via Z3."""
    if max_depth < 0:
        return (
            [["exp_inv_01_negative_depth"]],
            [f"EXP-INV-01: negative max_depth {max_depth}"],
        )

    state_ids = [s.id for s in spec.states]
    incoming: dict[str, list[str]] = {sid: [] for sid in state_ids}
    for tx in spec.transitions:
        incoming[tx.target].append(tx.source)

    solver = z3.Solver()
    solver.set("unsat_core", True)

    reach: list[dict[str, z3.BoolRef]] = [
        {sid: z3.Bool(f"r_{step}_{sid}") for sid in state_ids}
        for step in range(max_depth + 1)
    ]

    for sid in state_ids:
        is_init = sid == spec.initial_state
        solver.assert_and_track(
            reach[0][sid] == is_init,
            f"exp_inv_01_init_{sid}",
        )

    for step in range(1, max_depth + 1):
        for sid in state_ids:
            preds = [reach[step - 1][sid]]
            preds.extend(reach[step - 1][src] for src in incoming[sid])
            rhs = preds[0] if len(preds) == 1 else z3.Or(*preds)
            solver.assert_and_track(
                reach[step][sid] == rhs,
                f"exp_inv_01_step_{step}_{sid}",
            )

    for sid in state_ids:
        solver.assert_and_track(
            reach[max_depth][sid],
            f"exp_inv_01_reach_{sid}",
        )

    if solver.check() == z3.sat:
        return [], []

    core = sorted(str(item) for item in solver.unsat_core())
    detail = f"EXP-INV-01: state unreachable within max_depth={max_depth}"
    return [core], [detail]


def _check_terminal_lock_z3(
    spec: ExpeditionWorkflowSpec,
) -> tuple[list[list[str]], list[str]]:
    """Verify EXP-INV-03 terminal lock on delivered/returned via Z3."""
    solver = z3.Solver()
    solver.set("unsat_core", True)

    for term in spec.terminal_states:
        out_deg = sum(1 for tx in spec.transitions if tx.source == term)
        deg_var = z3.Int(f"out_deg_{term}")
        solver.assert_and_track(
            deg_var == out_deg,
            f"exp_inv_03_deg_{term}",
        )
        solver.assert_and_track(
            deg_var == 0,
            f"exp_inv_03_lock_{term}",
        )

    if solver.check() == z3.sat:
        return [], []

    core = sorted(str(item) for item in solver.unsat_core())
    return [core], ["EXP-INV-03: terminal state has outgoing transition"]


def _check_rbac_transition_z3(
    spec: ExpeditionWorkflowSpec,
    role: str | None,
    transition_id: str | None,
) -> tuple[list[list[str]], list[str]]:
    """Verify EXP-INV-02 fail-closed RBAC authorization via Z3."""
    role_obj = next((r for r in spec.roles if r.id == role), None)
    tx_obj = next((t for t in spec.transitions if t.id == transition_id), None)

    solver = z3.Solver()
    solver.set("unsat_core", True)

    role_known = z3.Bool("exp_rbac_role_known")
    tx_known = z3.Bool("exp_rbac_tx_known")
    role_writable = z3.Bool("exp_rbac_role_writable")
    role_allowed = z3.Bool("exp_rbac_role_allowed")

    solver.assert_and_track(
        role_known == (role_obj is not None),
        "exp_inv_02_role_fact",
    )
    solver.assert_and_track(role_known, "exp_inv_02_require_role")

    solver.assert_and_track(
        tx_known == (tx_obj is not None),
        "exp_inv_02_tx_fact",
    )
    solver.assert_and_track(tx_known, "exp_inv_02_require_tx")

    is_writable = role_obj is not None and not role_obj.read_only
    solver.assert_and_track(
        role_writable == is_writable,
        "exp_inv_02_writable_fact",
    )
    solver.assert_and_track(role_writable, "exp_inv_02_require_writable")

    is_allowed = (
        tx_obj is not None
        and role is not None
        and role in tx_obj.allowed_roles
    )
    solver.assert_and_track(
        role_allowed == is_allowed,
        "exp_inv_02_allowed_fact",
    )
    solver.assert_and_track(role_allowed, "exp_inv_02_require_allowed")

    if solver.check() == z3.sat:
        return [], []

    core = sorted(str(item) for item in solver.unsat_core())
    detail = f"EXP-INV-02: role={role!r} denied on tx={transition_id!r}"
    return [core], [detail]


def verify_expedition_workflow_z3(
    spec: ExpeditionWorkflowSpec,
    max_depth: int = 8,
    role: str | None = None,
    transition_id: str | None = None,
) -> ExpeditionVerificationResult:
    """Verify EXP-INV-01 reachability, EXP-INV-03 lock, and EXP-INV-02."""
    checked = ["EXP-INV-01", "EXP-INV-03"]
    unsat_cores: list[list[str]] = []
    violations: list[str] = []

    reach_cores, reach_v = _check_bounded_reachability_z3(spec, max_depth)
    unsat_cores.extend(reach_cores)
    violations.extend(reach_v)

    term_cores, term_v = _check_terminal_lock_z3(spec)
    unsat_cores.extend(term_cores)
    violations.extend(term_v)

    if role is not None or transition_id is not None:
        checked.append("EXP-INV-02")
        rbac_cores, rbac_v = _check_rbac_transition_z3(
            spec,
            role=role,
            transition_id=transition_id,
        )
        unsat_cores.extend(rbac_cores)
        violations.extend(rbac_v)

    return ExpeditionVerificationResult(
        sat=len(violations) == 0,
        checked_invariants=checked,
        unsat_cores=unsat_cores,
        violations=violations,
    )


__all__ = [
    "CARRIER_SUBSTATES",
    "EXPEDITION_ROLES",
    "EXPEDITION_STATES",
    "PARCEL_PRIORITIES",
    "CarrierSubstate",
    "CodSettlementResult",
    "ExpeditionMasterDataItem",
    "ExpeditionRole",
    "ExpeditionStateNode",
    "ExpeditionTransition",
    "ExpeditionVerificationResult",
    "ExpeditionWorkflowSpec",
    "ParcelManifestItem",
    "ParcelPriority",
    "ParcelRecord",
    "StrictExpeditionModel",
    "build_default_expedition_spec",
    "compile_expedition_mermaid",
    "verify_cod_settlement_z3",
    "verify_expedition_workflow_z3",
]
