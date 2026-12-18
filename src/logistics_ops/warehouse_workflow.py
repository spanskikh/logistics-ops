"""Warehouse 9-state workflow, category tree, Mermaid compiler, and Z3 proofs."""

from __future__ import annotations

import hashlib
import re
from datetime import date
from typing import Literal

import z3
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

WAREHOUSE_STATES: tuple[str, ...] = (
    "inbound_gate",
    "buffer",
    "inbound_store",
    "autostore",
    "outbound_store",
    "belt",
    "outbound_gate",
    "route",
    "delivered",
    "problem_trolley",
)

BARCODE_ENTITY_TYPES: tuple[str, ...] = (
    "pallet",
    "storage_bin",
    "order_tote",
    "vehicle_route",
)

WAREHOUSE_ROLES: tuple[str, ...] = (
    "inbound_clerk",
    "qa_auditor",
    "buffer_picker",
    "purchaser",
)

BarcodeEntityType = Literal[
    "pallet",
    "storage_bin",
    "order_tote",
    "vehicle_route",
]
RiskBand = Literal["OK", "WARNING", "CRITICAL", "EXPIRED"]
CapRouteState = Literal["inbound_store", "buffer"]

_EXTERNAL_URL_RE = re.compile(r"(?:https?://|//cdn\.|^//)", re.IGNORECASE)
_MERMAID_LINE_CAP = 85


class StrictWarehouseModel(BaseModel):
    """Frozen Pydantic v2 base rejecting unknown fields."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class WarehouseStateNode(StrictWarehouseModel):
    """State node in the warehouse SKU lifecycle graph."""

    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    is_exception: bool = False


class WarehouseRole(StrictWarehouseModel):
    """RBAC actor role permitted on warehouse workflow operations."""

    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    read_only: bool = False


class WarehouseTransition(StrictWarehouseModel):
    """Directed transition between two warehouse workflow states."""

    id: str = Field(min_length=1)
    source: str = Field(min_length=1)
    target: str = Field(min_length=1)
    action: str = Field(min_length=1)
    allowed_roles: list[str] = Field(default_factory=list)
    entity_type: BarcodeEntityType


class CategoryNode(StrictWarehouseModel):
    """Node in the acyclic warehouse product category tree."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    parent_id: str | None = None
    is_leaf: bool = False
    capacity_units: int = Field(ge=0)
    occupied_units: int = Field(default=0, ge=0)
    image_ref: str = ""

    @field_validator("image_ref")
    @classmethod
    def _reject_external_cdn(cls, value: str) -> str:
        """Reject external HTTP(S) or protocol-relative CDN URLs."""
        if _EXTERNAL_URL_RE.search(value):
            msg = f"External CDN URL forbidden in image_ref: {value}"
            raise ValueError(msg)
        return value


class SkuBarcodeBinding(StrictWarehouseModel):
    """1:1 binding from a unique barcode to a leaf category and MHD."""

    barcode: str = Field(min_length=1)
    sku: str = Field(min_length=1)
    leaf_category_id: str = Field(min_length=1)
    entity_type: BarcodeEntityType
    mhd_expiry_date: date
    quantity: int = Field(ge=1)
    supplier_id: str = "SUP-ALPHA"
    shift_id: str = "SHIFT-A"
    driver_id: str = "DRV-01"


class MasterDataItem(StrictWarehouseModel):
    """Read-only SKU master data entry for warehouse operations."""

    sku: str = Field(min_length=1)
    name: str = Field(min_length=1)
    leaf_category_id: str = Field(min_length=1)
    supplier_id: str = Field(min_length=1)
    temp_zone: str = "ambient"
    unit_weight_kg: float = Field(gt=0.0)


class CategoryCapDecision(StrictWarehouseModel):
    """Z3 verification outcome for WH-INV-04 category capacity cap."""

    sat: bool
    category_id: str
    occupied_units: int
    incoming_units: int
    capacity_units: int
    routed_state: CapRouteState
    unsat_cores: list[list[str]] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)


class MhdCheckResult(StrictWarehouseModel):
    """Z3 verification outcome for WH-INV-05 MHD shelf-life expiry."""

    sat: bool
    barcode: str
    sku: str
    days_remaining: int
    risk_band: RiskBand
    unsat_cores: list[list[str]] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)


class WarehouseVerificationResult(StrictWarehouseModel):
    """Aggregated Z3 proof verdict for workflow graph and RBAC checks."""

    sat: bool
    checked_invariants: list[str] = Field(default_factory=list)
    unsat_cores: list[list[str]] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)


class WarehouseWorkflowSpec(StrictWarehouseModel):
    """Complete warehouse FSM, RBAC, category tree, and SKU bindings."""

    workflow_id: str = "warehouse_sku_flow"
    initial_state: str
    terminal_states: list[str] = Field(min_length=1)
    states: list[WarehouseStateNode] = Field(min_length=1)
    roles: list[WarehouseRole] = Field(min_length=1)
    transitions: list[WarehouseTransition] = Field(default_factory=list)
    categories: list[CategoryNode] = Field(min_length=1)
    barcode_bindings: list[SkuBarcodeBinding] = Field(default_factory=list)
    master_data: list[MasterDataItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_structure(self) -> WarehouseWorkflowSpec:
        """Validate state refs, acyclic category tree, and 1:1 bindings."""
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

        cat_by_id = self._validate_category_tree()
        self._validate_barcode_bindings(cat_by_id)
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

    def _validate_category_tree(self) -> dict[str, CategoryNode]:
        """Ensure category parent links exist and form an acyclic forest."""
        cat_by_id: dict[str, CategoryNode] = {}
        for cat in self.categories:
            if cat.id in cat_by_id:
                msg = f"Duplicate category id: {cat.id}"
                raise ValueError(msg)
            cat_by_id[cat.id] = cat

        for cat in self.categories:
            if cat.parent_id is not None and cat.parent_id not in cat_by_id:
                msg = f"Category {cat.id} unknown parent {cat.parent_id}"
                raise ValueError(msg)

        # Detect any cycle along parent_id chains (including self-loops).
        for cat in self.categories:
            visited: set[str] = {cat.id}
            cursor = cat.parent_id
            while cursor is not None:
                if cursor in visited:
                    msg = f"Cycle detected in category tree at {cursor}"
                    raise ValueError(msg)
                visited.add(cursor)
                cursor = cat_by_id[cursor].parent_id

        parent_ids = {
            c.parent_id for c in self.categories if c.parent_id is not None
        }
        for cat in self.categories:
            if cat.is_leaf and cat.id in parent_ids:
                msg = f"Leaf category {cat.id} cannot have child nodes"
                raise ValueError(msg)

        return cat_by_id

    def _validate_barcode_bindings(
        self, cat_by_id: dict[str, CategoryNode]
    ) -> None:
        """Enforce unique barcodes bound strictly to leaf categories."""
        seen_barcodes: set[str] = set()
        for binding in self.barcode_bindings:
            if binding.barcode in seen_barcodes:
                msg = f"Duplicate barcode binding: {binding.barcode}"
                raise ValueError(msg)
            seen_barcodes.add(binding.barcode)

            cat = cat_by_id.get(binding.leaf_category_id)
            if cat is None or not cat.is_leaf:
                msg = (
                    f"Barcode {binding.barcode} must bind to a leaf category "
                    f"(got {binding.leaf_category_id})"
                )
                raise ValueError(msg)


def build_default_warehouse_spec() -> WarehouseWorkflowSpec:
    """Build the canonical 9-state + problem_trolley warehouse workflow."""
    states = [
        WarehouseStateNode(id="inbound_gate", label="Inbound Gate"),
        WarehouseStateNode(id="buffer", label="Buffer Zone"),
        WarehouseStateNode(id="inbound_store", label="Inbound Store"),
        WarehouseStateNode(id="autostore", label="AutoStore"),
        WarehouseStateNode(id="outbound_store", label="Outbound Store"),
        WarehouseStateNode(id="belt", label="Sorting Belt"),
        WarehouseStateNode(id="outbound_gate", label="Outbound Gate"),
        WarehouseStateNode(id="route", label="Delivery Route"),
        WarehouseStateNode(id="delivered", label="Delivered"),
        WarehouseStateNode(
            id="problem_trolley",
            label="Problem Trolley",
            is_exception=True,
        ),
    ]
    roles = [
        WarehouseRole(id="inbound_clerk", label="Inbound Clerk"),
        WarehouseRole(id="qa_auditor", label="QA Auditor"),
        WarehouseRole(id="buffer_picker", label="Buffer Picker"),
        WarehouseRole(id="purchaser", label="Purchaser", read_only=True),
    ]
    transitions = [
        WarehouseTransition(
            id="t_receive_to_buffer",
            source="inbound_gate",
            target="buffer",
            action="receive_pallet",
            allowed_roles=["inbound_clerk"],
            entity_type="pallet",
        ),
        WarehouseTransition(
            id="t_buffer_to_inbound_store",
            source="buffer",
            target="inbound_store",
            action="putaway_bin",
            allowed_roles=["inbound_clerk", "buffer_picker"],
            entity_type="storage_bin",
        ),
        WarehouseTransition(
            id="t_flag_problem_inbound",
            source="inbound_store",
            target="problem_trolley",
            action="flag_exception",
            allowed_roles=["qa_auditor"],
            entity_type="storage_bin",
        ),
        WarehouseTransition(
            id="t_resolve_problem_to_buffer",
            source="problem_trolley",
            target="buffer",
            action="release_trolley",
            allowed_roles=["qa_auditor"],
            entity_type="pallet",
        ),
        WarehouseTransition(
            id="t_inbound_store_to_autostore",
            source="inbound_store",
            target="autostore",
            action="load_autostore",
            allowed_roles=["buffer_picker"],
            entity_type="storage_bin",
        ),
        WarehouseTransition(
            id="t_autostore_to_outbound_store",
            source="autostore",
            target="outbound_store",
            action="pick_tote",
            allowed_roles=["buffer_picker"],
            entity_type="order_tote",
        ),
        WarehouseTransition(
            id="t_outbound_store_to_belt",
            source="outbound_store",
            target="belt",
            action="induct_belt",
            allowed_roles=["buffer_picker"],
            entity_type="order_tote",
        ),
        WarehouseTransition(
            id="t_belt_to_outbound_gate",
            source="belt",
            target="outbound_gate",
            action="stage_gate",
            allowed_roles=["buffer_picker"],
            entity_type="order_tote",
        ),
        WarehouseTransition(
            id="t_outbound_gate_to_route",
            source="outbound_gate",
            target="route",
            action="dispatch_route",
            allowed_roles=["buffer_picker"],
            entity_type="vehicle_route",
        ),
        WarehouseTransition(
            id="t_route_to_delivered",
            source="route",
            target="delivered",
            action="confirm_delivery",
            allowed_roles=["buffer_picker"],
            entity_type="vehicle_route",
        ),
    ]
    categories = [
        CategoryNode(
            id="cat_root",
            name="All Warehouse Stock",
            parent_id=None,
            is_leaf=False,
            capacity_units=500,
            occupied_units=120,
            image_ref="assets/cat_root.svg",
        ),
        CategoryNode(
            id="cat_chilled",
            name="Chilled Goods",
            parent_id="cat_root",
            is_leaf=False,
            capacity_units=200,
            occupied_units=40,
            image_ref="assets/cat_chilled.svg",
        ),
        CategoryNode(
            id="cat_ambient",
            name="Ambient Goods",
            parent_id="cat_root",
            is_leaf=False,
            capacity_units=300,
            occupied_units=80,
            image_ref="assets/cat_ambient.svg",
        ),
        CategoryNode(
            id="cat_dairy_milk",
            name="Dairy Milk",
            parent_id="cat_chilled",
            is_leaf=True,
            capacity_units=100,
            occupied_units=40,
            image_ref="assets/cat_dairy_milk.svg",
        ),
        CategoryNode(
            id="cat_dry_pasta",
            name="Dry Pasta",
            parent_id="cat_ambient",
            is_leaf=True,
            capacity_units=150,
            occupied_units=80,
            image_ref="assets/cat_dry_pasta.svg",
        ),
    ]
    barcode_bindings = [
        SkuBarcodeBinding(
            barcode="PLT-0001",
            sku="SKU-DAIRY-01",
            leaf_category_id="cat_dairy_milk",
            entity_type="pallet",
            mhd_expiry_date=date(2026, 12, 22),
            quantity=40,
            supplier_id="SUP-ALPHA",
            shift_id="SHIFT-A",
            driver_id="DRV-01",
        ),
        SkuBarcodeBinding(
            barcode="BIN-0002",
            sku="SKU-DRY-02",
            leaf_category_id="cat_dry_pasta",
            entity_type="storage_bin",
            mhd_expiry_date=date(2027, 6, 1),
            quantity=80,
            supplier_id="SUP-BETA",
            shift_id="SHIFT-B",
            driver_id="DRV-02",
        ),
        SkuBarcodeBinding(
            barcode="TOTE-0003",
            sku="SKU-DRY-03",
            leaf_category_id="cat_dry_pasta",
            entity_type="order_tote",
            mhd_expiry_date=date(2027, 8, 15),
            quantity=12,
            supplier_id="SUP-BETA",
            shift_id="SHIFT-A",
            driver_id="DRV-01",
        ),
        SkuBarcodeBinding(
            barcode="RTE-0004",
            sku="SKU-DAIRY-04",
            leaf_category_id="cat_dairy_milk",
            entity_type="vehicle_route",
            mhd_expiry_date=date(2027, 1, 15),
            quantity=20,
            supplier_id="SUP-ALPHA",
            shift_id="SHIFT-B",
            driver_id="DRV-02",
        ),
    ]
    master_data = [
        MasterDataItem(
            sku="SKU-DAIRY-01",
            name="Whole Milk 1L",
            leaf_category_id="cat_dairy_milk",
            supplier_id="SUP-ALPHA",
            temp_zone="chilled",
            unit_weight_kg=1.05,
        ),
        MasterDataItem(
            sku="SKU-DRY-02",
            name="Durum Pasta 500g",
            leaf_category_id="cat_dry_pasta",
            supplier_id="SUP-BETA",
            temp_zone="ambient",
            unit_weight_kg=0.52,
        ),
    ]
    return WarehouseWorkflowSpec(
        workflow_id="warehouse_sku_flow",
        initial_state="inbound_gate",
        terminal_states=["delivered"],
        states=states,
        roles=roles,
        transitions=transitions,
        categories=categories,
        barcode_bindings=barcode_bindings,
        master_data=master_data,
    )


def _clamp_line(line: str, max_len: int = _MERMAID_LINE_CAP) -> str:
    """Clamp a Mermaid output line to at most max_len characters."""
    return line if len(line) <= max_len else line[:max_len]


def compile_warehouse_mermaid(spec: WarehouseWorkflowSpec) -> str:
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
        edge = f"    {tx.source} --> {tx.target}: {tx.action} [{tx.entity_type}]"
        body_lines.append(_clamp_line(edge))

    for term in sorted(spec.terminal_states):
        body_lines.append(_clamp_line(f"    {term} --> [*]"))

    body = "\n".join(body_lines)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    header = f"%% sha256: {digest}"
    return f"{header}\n{body}"


def classify_mhd_risk_band(days_remaining: int) -> RiskBand:
    """Map remaining shelf-life days to deterministic MHD risk band."""
    if days_remaining <= 0:
        return "EXPIRED"
    if days_remaining <= 7:
        return "CRITICAL"
    if days_remaining <= 30:
        return "WARNING"
    return "OK"


def verify_category_capacity_z3(
    spec: WarehouseWorkflowSpec,
    category_id: str,
    incoming_units: int,
) -> CategoryCapDecision:
    """Verify WH-INV-04 category cap via Z3 and reroute excess to buffer."""
    cat = next((c for c in spec.categories if c.id == category_id), None)
    if cat is None or not cat.is_leaf:
        return CategoryCapDecision(
            sat=False,
            category_id=category_id,
            occupied_units=0,
            incoming_units=incoming_units,
            capacity_units=0,
            routed_state="buffer",
            unsat_cores=[["wh_inv_04_invalid_leaf_category"]],
            violations=[f"WH-INV-04: invalid leaf category {category_id}"],
        )

    solver = z3.Solver()
    solver.set("unsat_core", True)
    occ = z3.Int("occupied_units")
    inc = z3.Int("incoming_units")
    cap = z3.Int("capacity_units")

    solver.assert_and_track(occ == cat.occupied_units, "wh_inv_04_occupied")
    solver.assert_and_track(inc == incoming_units, "wh_inv_04_incoming")
    solver.assert_and_track(cap == cat.capacity_units, "wh_inv_04_capacity")
    solver.assert_and_track(inc >= 1, "wh_inv_04_positive_intake")
    solver.assert_and_track(occ + inc <= cap, "wh_inv_04_cap_bound")

    if solver.check() == z3.sat:
        return CategoryCapDecision(
            sat=True,
            category_id=cat.id,
            occupied_units=cat.occupied_units,
            incoming_units=incoming_units,
            capacity_units=cat.capacity_units,
            routed_state="inbound_store",
            unsat_cores=[],
            violations=[],
        )

    core = sorted(str(item) for item in solver.unsat_core())
    detail = (
        f"WH-INV-04: {cat.id} cap exceeded "
        f"({cat.occupied_units}+{incoming_units}>{cat.capacity_units}); "
        "rerouted to buffer"
    )
    return CategoryCapDecision(
        sat=False,
        category_id=cat.id,
        occupied_units=cat.occupied_units,
        incoming_units=incoming_units,
        capacity_units=cat.capacity_units,
        routed_state="buffer",
        unsat_cores=[core],
        violations=[detail],
    )


def verify_mhd_expiry_z3(
    binding: SkuBarcodeBinding,
    reference_date: date | None = None,
) -> MhdCheckResult:
    """Verify WH-INV-05 MHD expiry via Z3 and classify shelf-life risk."""
    ref = reference_date if reference_date is not None else date.today()
    exp_ord = binding.mhd_expiry_date.toordinal()
    ref_ord = ref.toordinal()
    days_remaining = exp_ord - ref_ord

    solver = z3.Solver()
    solver.set("unsat_core", True)
    mhd_var = z3.Int("mhd_expiry_ordinal")
    ref_var = z3.Int("reference_ordinal")

    solver.assert_and_track(mhd_var == exp_ord, "wh_inv_05_mhd_date")
    solver.assert_and_track(ref_var == ref_ord, "wh_inv_05_ref_date")
    solver.assert_and_track(mhd_var > ref_var, "wh_inv_05_unexpired")

    if solver.check() == z3.sat:
        return MhdCheckResult(
            sat=True,
            barcode=binding.barcode,
            sku=binding.sku,
            days_remaining=days_remaining,
            risk_band=classify_mhd_risk_band(days_remaining),
            unsat_cores=[],
            violations=[],
        )

    core = sorted(str(item) for item in solver.unsat_core())
    detail = (
        f"WH-INV-05: SKU {binding.sku} ({binding.barcode}) expired "
        f"on {binding.mhd_expiry_date.isoformat()}"
    )
    return MhdCheckResult(
        sat=False,
        barcode=binding.barcode,
        sku=binding.sku,
        days_remaining=days_remaining,
        risk_band="EXPIRED",
        unsat_cores=[core],
        violations=[detail],
    )


def _check_bounded_reachability_z3(
    spec: WarehouseWorkflowSpec,
    max_depth: int,
) -> tuple[list[list[str]], list[str]]:
    """Verify WH-INV-01 bounded reachability for all states via Z3."""
    if max_depth < 0:
        return (
            [["wh_inv_01_negative_depth"]],
            [f"WH-INV-01: negative max_depth {max_depth}"],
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
            f"wh_inv_01_init_{sid}",
        )

    for step in range(1, max_depth + 1):
        for sid in state_ids:
            preds = [reach[step - 1][sid]]
            preds.extend(reach[step - 1][src] for src in incoming[sid])
            rhs = preds[0] if len(preds) == 1 else z3.Or(*preds)
            solver.assert_and_track(
                reach[step][sid] == rhs,
                f"wh_inv_01_step_{step}_{sid}",
            )

    for sid in state_ids:
        solver.assert_and_track(
            reach[max_depth][sid],
            f"wh_inv_01_reach_{sid}",
        )

    if solver.check() == z3.sat:
        return [], []

    core = sorted(str(item) for item in solver.unsat_core())
    detail = f"WH-INV-01: state unreachable within max_depth={max_depth}"
    return [core], [detail]


def _check_terminal_lock_z3(
    spec: WarehouseWorkflowSpec,
) -> tuple[list[list[str]], list[str]]:
    """Verify WH-INV-03 terminal lock (zero outgoing edges) via Z3."""
    solver = z3.Solver()
    solver.set("unsat_core", True)

    for term in spec.terminal_states:
        out_deg = sum(1 for tx in spec.transitions if tx.source == term)
        deg_var = z3.Int(f"out_deg_{term}")
        solver.assert_and_track(deg_var == out_deg, f"wh_inv_03_deg_{term}")
        solver.assert_and_track(deg_var == 0, f"wh_inv_03_lock_{term}")

    if solver.check() == z3.sat:
        return [], []

    core = sorted(str(item) for item in solver.unsat_core())
    return [core], ["WH-INV-03: terminal state has outgoing transition"]


def _check_rbac_transition_z3(
    spec: WarehouseWorkflowSpec,
    role: str | None,
    transition_id: str | None,
) -> tuple[list[list[str]], list[str]]:
    """Verify fail-closed RBAC authorization for a role and transition."""
    role_obj = next((r for r in spec.roles if r.id == role), None)
    tx_obj = next((t for t in spec.transitions if t.id == transition_id), None)

    solver = z3.Solver()
    solver.set("unsat_core", True)

    role_known = z3.Bool("rbac_role_known")
    tx_known = z3.Bool("rbac_tx_known")
    role_writable = z3.Bool("rbac_role_writable")
    role_allowed = z3.Bool("rbac_role_allowed")

    solver.assert_and_track(
        role_known == (role_obj is not None),
        "wh_rbac_role_fact",
    )
    solver.assert_and_track(role_known, "wh_rbac_require_role")

    solver.assert_and_track(
        tx_known == (tx_obj is not None),
        "wh_rbac_tx_fact",
    )
    solver.assert_and_track(tx_known, "wh_rbac_require_tx")

    is_writable = role_obj is not None and not role_obj.read_only
    solver.assert_and_track(
        role_writable == is_writable,
        "wh_rbac_writable_fact",
    )
    solver.assert_and_track(role_writable, "wh_rbac_require_writable")

    is_allowed = (
        tx_obj is not None
        and role is not None
        and role in tx_obj.allowed_roles
    )
    solver.assert_and_track(
        role_allowed == is_allowed,
        "wh_rbac_allowed_fact",
    )
    solver.assert_and_track(role_allowed, "wh_rbac_require_allowed")

    if solver.check() == z3.sat:
        return [], []

    core = sorted(str(item) for item in solver.unsat_core())
    detail = f"RBAC denied: role={role!r} on transition={transition_id!r}"
    return [core], [detail]


def verify_warehouse_workflow_z3(
    spec: WarehouseWorkflowSpec,
    max_depth: int = 10,
    role: str | None = None,
    transition_id: str | None = None,
) -> WarehouseVerificationResult:
    """Verify WH-INV-01 reachability, WH-INV-03 terminal lock, and RBAC."""
    checked = ["WH-INV-01", "WH-INV-03"]
    unsat_cores: list[list[str]] = []
    violations: list[str] = []

    reach_cores, reach_v = _check_bounded_reachability_z3(spec, max_depth)
    unsat_cores.extend(reach_cores)
    violations.extend(reach_v)

    term_cores, term_v = _check_terminal_lock_z3(spec)
    unsat_cores.extend(term_cores)
    violations.extend(term_v)

    if role is not None or transition_id is not None:
        checked.append("WH-RBAC")
        rbac_cores, rbac_v = _check_rbac_transition_z3(
            spec,
            role=role,
            transition_id=transition_id,
        )
        unsat_cores.extend(rbac_cores)
        violations.extend(rbac_v)

    return WarehouseVerificationResult(
        sat=len(violations) == 0,
        checked_invariants=checked,
        unsat_cores=unsat_cores,
        violations=violations,
    )


__all__ = [
    "BARCODE_ENTITY_TYPES",
    "WAREHOUSE_ROLES",
    "WAREHOUSE_STATES",
    "CategoryCapDecision",
    "CategoryNode",
    "MasterDataItem",
    "MhdCheckResult",
    "SkuBarcodeBinding",
    "StrictWarehouseModel",
    "WarehouseRole",
    "WarehouseStateNode",
    "WarehouseTransition",
    "WarehouseVerificationResult",
    "WarehouseWorkflowSpec",
    "build_default_warehouse_spec",
    "classify_mhd_risk_band",
    "compile_warehouse_mermaid",
    "verify_category_capacity_z3",
    "verify_mhd_expiry_z3",
    "verify_warehouse_workflow_z3",
]
