"""Node 1 (Warehouse Inbound): ASN receiving reconciliation & Z3 slotting gate."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

import z3
from pydantic import Field, model_validator

from logistics_ops.cegis import (
    CEGISConfig,
    CEGISOrchestrator,
    CEGISResult,
    ProposalClient,
    SymbolicCheckResult,
)
from logistics_ops.fsm import OrderLifecycleFSM, OrderSnapshot, TransitionResult
from logistics_ops.models import (
    CargoClass,
    OrderEvent,
    OrderState,
    PipelineNode,
    StrictDomainModel,
    StrictFloat,
    StrictInt,
    TempZone,
    VerificationVerdict,
    compute_payload_hash,
)
from logistics_ops.store import DuckDBAuditStore

_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

HEAVY_ITEM_THRESHOLD_KG: float = 10.0
DEFAULT_MATCH_THRESHOLD: float = 0.72
DEFAULT_AMBIGUITY_MARGIN: float = 0.08
DEFAULT_SEMANTIC_MIN_CONFIDENCE: float = 0.70


def _utc_now() -> datetime:
    """Return the current UTC timezone-aware timestamp."""
    return datetime.now(UTC)


def _to_z3_real(value: float) -> Any:
    """Convert a finite float to an exact Z3 RealVal via Decimal."""
    return z3.RealVal(str(Decimal(str(value))))


def _bin_travel_distance(aisle: int, bay: int) -> int:
    """Return deterministic dock-to-bin travel distance from aisle 1, bay 1."""
    return (aisle - 1) * 10 + (bay - 1)


class WarehouseCargoClass(StrEnum):
    """Warehouse cargo segregation classes (superset of core CargoClass)."""

    GENERAL = "general"
    FOOD = "food"
    CHEMICAL = "chemical"
    HAZMAT = "hazmat"
    FRAGILE = "fragile"
    HEAVY = "heavy"
    BATTERY = "battery"


class ReconciliationStatus(StrEnum):
    """Deterministic receiving-versus-ASN line reconciliation outcome."""

    MATCHED = "MATCHED"
    SHORTAGE = "SHORTAGE"
    OVERAGE = "OVERAGE"
    UNRECOGNIZED = "UNRECOGNIZED"


class SKUSpec(StrictDomainModel):
    """Master catalog specification for a warehouse SKU."""

    sku_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    name: str = Field(min_length=1, max_length=160)
    temp_zone: TempZone = TempZone.DRY
    cargo_class: CargoClass | WarehouseCargoClass = CargoClass.GENERAL
    unit_weight_kg: StrictFloat = Field(gt=0.0, le=5000.0)
    unit_volume_cm3: StrictFloat = Field(gt=0.0, le=10_000_000.0)
    fragile: bool = False
    co_occurrence_group: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=_ID_PATTERN,
    )

    @property
    def is_food(self) -> bool:
        """Return True when this SKU belongs to the food cargo class."""
        return self.cargo_class.value == "food"

    @property
    def is_chemical_or_hazmat(self) -> bool:
        """Return True when this SKU is chemical or hazmat cargo."""
        return self.cargo_class.value in {"chemical", "hazmat"}

    @property
    def is_heavy(self) -> bool:
        """Return True when unit weight exceeds 10 kg or class is heavy."""
        return (
            self.unit_weight_kg > HEAVY_ITEM_THRESHOLD_KG
            or self.cargo_class.value == "heavy"
        )

    @property
    def is_fragile(self) -> bool:
        """Return True when fragile flag is set or cargo class is fragile."""
        return self.fragile or self.cargo_class.value == "fragile"


class ASNLine(StrictDomainModel):
    """Expected inbound SKU quantity declared on an Advance Shipping Notice."""

    sku_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    expected_qty: StrictInt = Field(gt=0)
    lot_code: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=_ID_PATTERN,
    )


class ReceivingLogLine(StrictDomainModel):
    """Raw warehouse receiving clerk scan line with free-text description."""

    line_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    raw_description: str = Field(min_length=1, max_length=256)
    scanned_qty: StrictInt = Field(ge=0)
    scanned_sku_hint: str | None = Field(default=None, min_length=1, max_length=64)


class SemanticSKUMatchProposal(StrictDomainModel):
    """Structured LLM proposal resolving an ambiguous receiving line."""

    line_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    matched_sku_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=_ID_PATTERN,
    )
    confidence: StrictFloat = Field(ge=0.0, le=1.0)
    rationale: str = Field(default="", max_length=256)


class ReconciliationLineResult(StrictDomainModel):
    """Reconciliation verdict for a single SKU or unrecognized receiving line."""

    sku_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=_ID_PATTERN,
    )
    expected_qty: StrictInt = Field(ge=0)
    received_qty: StrictInt = Field(ge=0)
    variance_qty: StrictInt
    status: ReconciliationStatus
    confidence: StrictFloat = Field(ge=0.0, le=1.0)
    raw_descriptions: tuple[str, ...] = ()
    matched_line_ids: tuple[str, ...] = ()
    match_method: str = Field(default="deterministic", min_length=1, max_length=32)

    @model_validator(mode="after")
    def _check_line_invariants(self) -> ReconciliationLineResult:
        expected_var = self.received_qty - self.expected_qty
        if self.variance_qty != expected_var:
            raise ValueError("variance_qty must equal received_qty - expected_qty.")
        if self.status == ReconciliationStatus.UNRECOGNIZED:
            if self.sku_id is not None:
                raise ValueError("UNRECOGNIZED line must have sku_id=None.")
            if self.expected_qty != 0:
                raise ValueError("UNRECOGNIZED line must have expected_qty=0.")
        elif self.sku_id is None:
            raise ValueError("Matched/shortage/overage line requires sku_id.")
        elif self.status == ReconciliationStatus.MATCHED and self.variance_qty != 0:
            raise ValueError("MATCHED line requires variance_qty == 0.")
        elif self.status == ReconciliationStatus.SHORTAGE and self.variance_qty >= 0:
            raise ValueError("SHORTAGE line requires variance_qty < 0.")
        elif self.status == ReconciliationStatus.OVERAGE and self.variance_qty <= 0:
            raise ValueError("OVERAGE line requires variance_qty > 0.")
        return self


class ReconciliationReport(StrictDomainModel):
    """Aggregate inbound reconciliation report and synthesized FSM event."""

    order_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    lines: tuple[ReconciliationLineResult, ...]
    has_discrepancy: bool
    recommended_target_state: OrderState
    synthesized_event: OrderEvent
    total_expected_qty: StrictInt = Field(ge=0)
    total_received_qty: StrictInt = Field(ge=0)
    total_variance_qty: StrictInt
    unrecognized_count: StrictInt = Field(ge=0)
    used_semantic_fallback: bool = False
    audit_trace_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _check_report_invariants(self) -> ReconciliationReport:
        allowed_targets = {OrderState.SLOTTED, OrderState.HOLD_DISCREPANCY}
        if self.recommended_target_state not in allowed_targets:
            raise ValueError("Target state must be SLOTTED or HOLD_DISCREPANCY.")
        expected_target = (
            OrderState.HOLD_DISCREPANCY if self.has_discrepancy else OrderState.SLOTTED
        )
        if self.recommended_target_state != expected_target:
            raise ValueError("recommended_target_state conflicts with has_discrepancy.")
        if self.synthesized_event.order_id != self.order_id:
            raise ValueError("synthesized_event.order_id must match order_id.")
        if self.synthesized_event.target_state != self.recommended_target_state:
            raise ValueError("synthesized_event target must match recommendation.")
        if self.total_variance_qty != self.total_received_qty - self.total_expected_qty:
            raise ValueError("total_variance_qty conservation violated.")
        return self


class WarehouseBin(StrictDomainModel):
    """Physical warehouse storage bin with thermal, capacity, and fragile rules."""

    bin_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    aisle: StrictInt = Field(ge=1, le=999)
    bay: StrictInt = Field(ge=1, le=999)
    temp_zone: TempZone = TempZone.DRY
    max_weight_kg: StrictFloat = Field(gt=0.0, le=50_000.0)
    max_volume_cm3: StrictFloat = Field(gt=0.0, le=100_000_000.0)
    allow_fragile: bool = True
    current_weight_kg: StrictFloat = Field(default=0.0, ge=0.0, le=50_000.0)
    current_volume_cm3: StrictFloat = Field(default=0.0, ge=0.0, le=100_000_000.0)

    @model_validator(mode="after")
    def _check_existing_load(self) -> WarehouseBin:
        if self.current_weight_kg > self.max_weight_kg:
            raise ValueError("current_weight_kg cannot exceed max_weight_kg.")
        if self.current_volume_cm3 > self.max_volume_cm3:
            raise ValueError("current_volume_cm3 cannot exceed max_volume_cm3.")
        return self


class BinAssignment(StrictDomainModel):
    """Single SKU-to-bin placement assignment."""

    sku_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    bin_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    quantity: StrictInt = Field(default=1, gt=0)


class SlottingProposal(StrictDomainModel):
    """Candidate warehouse slotting plan assigning inbound SKUs to bins."""

    assignments: tuple[BinAssignment, ...] = Field(min_length=1)
    rationale: str = Field(default="", max_length=256)


class BinUtilization(StrictDomainModel):
    """Verified cumulative load summary for a single warehouse bin."""

    bin_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    used_weight_kg: StrictFloat = Field(ge=0.0)
    max_weight_kg: StrictFloat = Field(gt=0.0)
    used_volume_cm3: StrictFloat = Field(ge=0.0)
    max_volume_cm3: StrictFloat = Field(gt=0.0)
    assigned_sku_ids: tuple[str, ...] = ()


class SlottingVerdict(StrictDomainModel):
    """Formal Z3 SMT verification verdict for a SlottingProposal."""

    verdict: VerificationVerdict
    unsat_core: tuple[str, ...] = ()
    diagnostics: str = ""
    bin_utilizations: tuple[BinUtilization, ...] = ()
    total_aisle_distance: StrictFloat = Field(default=0.0, ge=0.0)
    co_occurrence_adjacent_pairs: StrictInt = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _check_verdict_consistency(self) -> SlottingVerdict:
        if self.verdict == VerificationVerdict.SCHEMA_ERROR:
            raise ValueError("SlottingVerdict only permits SAT or UNSAT verdicts.")
        if self.verdict == VerificationVerdict.SAT and self.unsat_core:
            raise ValueError("SAT SlottingVerdict must have empty unsat_core.")
        if self.verdict == VerificationVerdict.UNSAT and not self.unsat_core:
            raise ValueError("UNSAT SlottingVerdict requires unsat_core entries.")
        return self

    def to_symbolic_check_result(self) -> SymbolicCheckResult:
        """Convert this SlottingVerdict into a CEGIS SymbolicCheckResult."""
        if self.verdict == VerificationVerdict.SAT:
            return SymbolicCheckResult.sat(diagnostics=self.diagnostics)
        return SymbolicCheckResult.unsat(
            unsat_core=self.unsat_core,
            diagnostics=self.diagnostics,
        )


class SlottingSynthesisResult(StrictDomainModel):
    """Outcome of deterministic Z3 Optimize slotting synthesis."""

    verdict: VerificationVerdict
    proposal: SlottingProposal | None = None
    slotting_verdict: SlottingVerdict | None = None
    unsat_core: tuple[str, ...] = ()
    diagnostics: str = ""

    @model_validator(mode="after")
    def _check_synthesis_invariants(self) -> SlottingSynthesisResult:
        if self.verdict == VerificationVerdict.SCHEMA_ERROR:
            raise ValueError("SlottingSynthesisResult permits SAT or UNSAT only.")
        if self.verdict == VerificationVerdict.SAT:
            if self.proposal is None or self.slotting_verdict is None:
                raise ValueError("SAT synthesis requires proposal and verdict.")
            if self.unsat_core:
                raise ValueError("SAT synthesis must have empty unsat_core.")
        else:
            if self.proposal is not None:
                raise ValueError("UNSAT synthesis must not return a proposal.")
            if not self.unsat_core:
                raise ValueError("UNSAT synthesis requires non-empty unsat_core.")
        return self


def normalize_text(text: str) -> str:
    """Lowercase text and collapse non-alphanumeric separators to single spaces."""
    cleaned = _NON_ALNUM_RE.sub(" ", text.lower()).strip()
    return " ".join(cleaned.split())


def levenshtein_distance(left: str, right: str) -> int:
    """Compute exact deterministic Levenshtein edit distance between strings."""
    if left == right:
        return 0
    if not left:
        return len(right)
    if not right:
        return len(left)
    if len(left) < len(right):
        left, right = right, left

    prev_row = list(range(len(right) + 1))
    for i, ch_l in enumerate(left, start=1):
        curr_row = [i]
        for j, ch_r in enumerate(right, start=1):
            insert_cost = curr_row[j - 1] + 1
            delete_cost = prev_row[j] + 1
            sub_cost = prev_row[j - 1] + (0 if ch_l == ch_r else 1)
            curr_row.append(min(insert_cost, delete_cost, sub_cost))
        prev_row = curr_row
    return prev_row[-1]


def levenshtein_ratio(left: str, right: str) -> float:
    """Return normalized Levenshtein similarity ratio in [0.0, 1.0]."""
    max_len = max(len(left), len(right))
    if max_len == 0:
        return 1.0
    dist = levenshtein_distance(left, right)
    return max(0.0, min(1.0, 1.0 - (dist / float(max_len))))


def _token_soft_f1(tokens_left: Sequence[str], tokens_right: Sequence[str]) -> float:
    """Compute bidirectional soft token F1 using per-token Levenshtein ratio."""
    if not tokens_left or not tokens_right:
        return 0.0
    l_to_r = sum(
        max(levenshtein_ratio(tok_l, tok_r) for tok_r in tokens_right)
        for tok_l in tokens_left
    ) / float(len(tokens_left))
    r_to_l = sum(
        max(levenshtein_ratio(tok_r, tok_l) for tok_l in tokens_left)
        for tok_r in tokens_right
    ) / float(len(tokens_right))
    denom = l_to_r + r_to_l
    if denom <= 0.0:
        return 0.0
    return (2.0 * l_to_r * r_to_l) / denom


def score_sku_match(
    raw_description: str,
    sku: SKUSpec,
    *,
    scanned_sku_hint: str | None = None,
) -> float:
    """Score similarity in [0.0, 1.0] between a receiving line and catalog SKU."""
    if scanned_sku_hint is not None:
        if scanned_sku_hint.strip().upper() == sku.sku_id.upper():
            return 1.0

    norm_desc = normalize_text(raw_description)
    norm_name = normalize_text(sku.name)
    desc_tokens = norm_desc.split()
    name_tokens = norm_name.split()

    sorted_desc = " ".join(sorted(desc_tokens))
    sorted_name = " ".join(sorted(name_tokens))
    char_sim = max(
        levenshtein_ratio(norm_desc, norm_name),
        levenshtein_ratio(sorted_desc, sorted_name),
    )
    tok_sim = _token_soft_f1(desc_tokens, name_tokens)
    desc_score = 0.40 * char_sim + 0.60 * tok_sim

    if scanned_sku_hint is not None:
        hint_sim = levenshtein_ratio(
            normalize_text(scanned_sku_hint),
            normalize_text(sku.sku_id),
        )
        combined = max(desc_score, 0.45 * desc_score + 0.55 * hint_sim)
        return round(max(0.0, min(1.0, combined)), 6)

    return round(max(0.0, min(1.0, desc_score)), 6)


def _index_sku_catalog(sku_catalog: Sequence[SKUSpec]) -> dict[str, SKUSpec]:
    """Validate unique SKU catalog IDs and return a lookup dictionary."""
    if not sku_catalog:
        raise ValueError("sku_catalog must not be empty.")
    catalog: dict[str, SKUSpec] = {}
    for sku in sku_catalog:
        if sku.sku_id in catalog:
            raise ValueError(f"Duplicate sku_id in catalog: {sku.sku_id}")
        catalog[sku.sku_id] = sku
    return catalog


def _index_bins(bins: Sequence[WarehouseBin]) -> dict[str, WarehouseBin]:
    """Validate unique warehouse bin IDs and return a lookup dictionary."""
    if not bins:
        raise ValueError("bins must not be empty.")
    bin_map: dict[str, WarehouseBin] = {}
    for bin_obj in bins:
        if bin_obj.bin_id in bin_map:
            raise ValueError(f"Duplicate bin_id in warehouse: {bin_obj.bin_id}")
        bin_map[bin_obj.bin_id] = bin_obj
    return bin_map


def _match_line_deterministic(
    log_line: ReceivingLogLine,
    ordered_catalog: Sequence[SKUSpec],
    *,
    match_threshold: float,
    ambiguity_margin: float,
) -> tuple[str | None, float, str, tuple[tuple[str, float], ...]]:
    """Deterministically resolve a receiving line or return ranked candidates."""
    if log_line.scanned_sku_hint is not None:
        hint_upper = log_line.scanned_sku_hint.strip().upper()
        for sku in ordered_catalog:
            if sku.sku_id.upper() == hint_upper:
                return (sku.sku_id, 1.0, "exact_sku", ((sku.sku_id, 1.0),))

    scored: list[tuple[float, str]] = [
        (
            score_sku_match(
                log_line.raw_description,
                sku,
                scanned_sku_hint=log_line.scanned_sku_hint,
            ),
            sku.sku_id,
        )
        for sku in ordered_catalog
    ]
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    ranked = tuple((sku_id, score) for score, sku_id in scored[:5])

    top_score, top_sku = scored[0]
    second_score = scored[1][0] if len(scored) > 1 else 0.0
    margin_ok = len(scored) == 1 or (top_score - second_score) >= ambiguity_margin
    if top_score >= match_threshold and margin_ok:
        return (top_sku, top_score, "token_levenshtein", ranked)
    return (None, top_score, "ambiguous", ranked)


def _build_semantic_match_prompt(
    log_line: ReceivingLogLine,
    catalog_by_id: Mapping[str, SKUSpec],
    ranked_candidates: Sequence[tuple[str, float]],
) -> str:
    """Build deterministic prompt for CEGIS semantic SKU disambiguation."""
    lines = [
        "Resolve the warehouse receiving log line to a valid catalog sku_id.",
        f"line_id: {log_line.line_id}",
        f"raw_description: {log_line.raw_description}",
        f"scanned_qty: {log_line.scanned_qty}",
    ]
    if log_line.scanned_sku_hint is not None:
        lines.append(f"scanned_sku_hint: {log_line.scanned_sku_hint}")
    lines.append("Top catalog candidates:")
    for sku_id, sim in ranked_candidates:
        sku = catalog_by_id[sku_id]
        lines.append(f"- {sku.sku_id}: {sku.name} (sim={sim:.3f})")
    lines.append("Return matched_sku_id=null if no candidate truly matches.")
    return "\n".join(lines)


def _make_semantic_match_verifier(
    expected_line_id: str,
    valid_sku_ids: frozenset[str],
    min_confidence: float,
) -> Callable[[SemanticSKUMatchProposal], SymbolicCheckResult]:
    """Build deterministic symbolic verifier for SemanticSKUMatchProposal."""

    def _verify(proposal: SemanticSKUMatchProposal) -> SymbolicCheckResult:
        reasons: list[str] = []
        if proposal.line_id != expected_line_id:
            reasons.append(f"LINE_ID_MISMATCH:{proposal.line_id}")
        if proposal.matched_sku_id is not None:
            if proposal.matched_sku_id not in valid_sku_ids:
                reasons.append(f"UNKNOWN_SKU_ID:{proposal.matched_sku_id}")
            if proposal.confidence < min_confidence:
                reasons.append("LOW_MATCH_CONFIDENCE")
        if reasons:
            return SymbolicCheckResult.unsat(
                unsat_core=sorted(reasons),
                diagnostics="Semantic SKU proposal violated catalog invariants.",
            )
        return SymbolicCheckResult.sat(
            diagnostics="Semantic SKU proposal verified against catalog."
        )

    return _verify


def _assemble_reconciliation_report(
    *,
    order_id: str,
    asn_expected: Mapping[str, int],
    matched_entries: Mapping[str, list[tuple[ReceivingLogLine, float, str]]],
    unrecognized_entries: Sequence[tuple[ReceivingLogLine, float]],
    used_semantic_fallback: bool,
    audit_trace_ids: Sequence[str],
    event_id: str | None,
    occurred_at_utc: datetime,
    source: str,
) -> ReconciliationReport:
    """Aggregate matched and unrecognized lines and synthesize FSM OrderEvent."""
    line_results: list[ReconciliationLineResult] = []
    all_sku_ids = sorted(set(asn_expected.keys()) | set(matched_entries.keys()))

    for sku_id in all_sku_ids:
        expected_qty = asn_expected.get(sku_id, 0)
        entries = matched_entries.get(sku_id, [])
        received_qty = sum(entry[0].scanned_qty for entry in entries)
        variance_qty = received_qty - expected_qty
        if variance_qty == 0:
            status = ReconciliationStatus.MATCHED
        elif variance_qty < 0:
            status = ReconciliationStatus.SHORTAGE
        else:
            status = ReconciliationStatus.OVERAGE

        if entries:
            confidence = round(min(entry[1] for entry in entries), 6)
            methods = sorted({entry[2] for entry in entries})
            match_method = methods[0] if len(methods) == 1 else "hybrid"
            raw_descs = tuple(entry[0].raw_description for entry in entries)
            line_ids = tuple(entry[0].line_id for entry in entries)
        else:
            confidence = 1.0
            match_method = "asn_missing"
            raw_descs = ()
            line_ids = ()

        line_results.append(
            ReconciliationLineResult(
                sku_id=sku_id,
                expected_qty=expected_qty,
                received_qty=received_qty,
                variance_qty=variance_qty,
                status=status,
                confidence=confidence,
                raw_descriptions=raw_descs,
                matched_line_ids=line_ids,
                match_method=match_method,
            )
        )

    for log_line, best_score in unrecognized_entries:
        line_results.append(
            ReconciliationLineResult(
                sku_id=None,
                expected_qty=0,
                received_qty=log_line.scanned_qty,
                variance_qty=log_line.scanned_qty,
                status=ReconciliationStatus.UNRECOGNIZED,
                confidence=round(best_score, 6),
                raw_descriptions=(log_line.raw_description,),
                matched_line_ids=(log_line.line_id,),
                match_method="unmatched",
            )
        )

    has_discrepancy = (not line_results) or any(
        item.status != ReconciliationStatus.MATCHED for item in line_results
    )
    target_state = (
        OrderState.HOLD_DISCREPANCY if has_discrepancy else OrderState.SLOTTED
    )
    total_expected = sum(item.expected_qty for item in line_results)
    total_received = sum(item.received_qty for item in line_results)
    total_variance = total_received - total_expected
    unrecognized_count = sum(
        1 for item in line_results if item.status == ReconciliationStatus.UNRECOGNIZED
    )

    if event_id is None:
        digest = compute_payload_hash(
            {
                "order_id": order_id,
                "target_state": target_state.value,
                "lines": [item.model_dump(mode="json") for item in line_results],
            }
        )
        resolved_event_id = f"EVT-RECON-{digest[:12]}"
    else:
        resolved_event_id = event_id

    if has_discrepancy:
        shortages = sum(
            1 for item in line_results if item.status == ReconciliationStatus.SHORTAGE
        )
        overages = sum(
            1 for item in line_results if item.status == ReconciliationStatus.OVERAGE
        )
        reason = (
            f"ASN discrepancy: shortage={shortages}, "
            f"overage={overages}, unrecognized={unrecognized_count}."
        )
    else:
        reason = f"All {len(line_results)} ASN lines matched."

    synthesized_event = OrderEvent(
        event_id=resolved_event_id,
        order_id=order_id,
        target_state=target_state,
        occurred_at_utc=occurred_at_utc,
        source=source,
        reason=reason,
    )

    return ReconciliationReport(
        order_id=order_id,
        lines=tuple(line_results),
        has_discrepancy=has_discrepancy,
        recommended_target_state=target_state,
        synthesized_event=synthesized_event,
        total_expected_qty=total_expected,
        total_received_qty=total_received,
        total_variance_qty=total_variance,
        unrecognized_count=unrecognized_count,
        used_semantic_fallback=used_semantic_fallback,
        audit_trace_ids=tuple(audit_trace_ids),
    )


def _aggregate_asn_lines(
    asn_lines: Sequence[ASNLine],
    catalog_by_id: Mapping[str, SKUSpec],
) -> dict[str, int]:
    """Validate ASN SKU existence and sum expected quantities per SKU."""
    asn_expected: dict[str, int] = defaultdict(int)
    for asn_line in asn_lines:
        if asn_line.sku_id not in catalog_by_id:
            raise ValueError(f"ASN references unknown sku_id: {asn_line.sku_id}")
        asn_expected[asn_line.sku_id] += asn_line.expected_qty
    return dict(asn_expected)


def reconcile_receiving_asn_deterministic(
    *,
    order_id: str,
    asn_lines: Sequence[ASNLine],
    receiving_lines: Sequence[ReceivingLogLine],
    sku_catalog: Sequence[SKUSpec],
    event_id: str | None = None,
    occurred_at_utc: datetime | None = None,
    source: str = "inbound_reconciliation",
    match_threshold: float = DEFAULT_MATCH_THRESHOLD,
    ambiguity_margin: float = DEFAULT_AMBIGUITY_MARGIN,
    clock: Callable[[], datetime] = _utc_now,
) -> ReconciliationReport:
    """Pure synchronous ASN vs. receiving log reconciliation without LLM I/O."""
    catalog_by_id = _index_sku_catalog(sku_catalog)
    ordered_catalog = tuple(
        sorted(catalog_by_id.values(), key=lambda sku: sku.sku_id)
    )
    asn_expected = _aggregate_asn_lines(asn_lines, catalog_by_id)

    matched: dict[str, list[tuple[ReceivingLogLine, float, str]]] = defaultdict(list)
    unrecognized: list[tuple[ReceivingLogLine, float]] = []

    for log_line in receiving_lines:
        sku_id, confidence, method, _ = _match_line_deterministic(
            log_line,
            ordered_catalog,
            match_threshold=match_threshold,
            ambiguity_margin=ambiguity_margin,
        )
        if sku_id is not None:
            matched[sku_id].append((log_line, confidence, method))
        else:
            unrecognized.append((log_line, confidence))

    ts_utc = occurred_at_utc if occurred_at_utc is not None else clock()
    return _assemble_reconciliation_report(
        order_id=order_id,
        asn_expected=asn_expected,
        matched_entries=matched,
        unrecognized_entries=unrecognized,
        used_semantic_fallback=False,
        audit_trace_ids=(),
        event_id=event_id,
        occurred_at_utc=ts_utc,
        source=source,
    )


async def reconcile_receiving_asn(
    *,
    order_id: str,
    asn_lines: Sequence[ASNLine],
    receiving_lines: Sequence[ReceivingLogLine],
    sku_catalog: Sequence[SKUSpec],
    event_id: str | None = None,
    occurred_at_utc: datetime | None = None,
    source: str = "inbound_reconciliation",
    match_threshold: float = DEFAULT_MATCH_THRESHOLD,
    ambiguity_margin: float = DEFAULT_AMBIGUITY_MARGIN,
    semantic_min_confidence: float = DEFAULT_SEMANTIC_MIN_CONFIDENCE,
    proposal_client: ProposalClient | None = None,
    audit_store: DuckDBAuditStore | None = None,
    cegis_config: CEGISConfig | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> ReconciliationReport:
    """Reconcile receiving logs vs. ASN with optional CEGIS semantic fallback."""
    catalog_by_id = _index_sku_catalog(sku_catalog)
    ordered_catalog = tuple(
        sorted(catalog_by_id.values(), key=lambda sku: sku.sku_id)
    )
    valid_sku_ids = frozenset(catalog_by_id.keys())
    asn_expected = _aggregate_asn_lines(asn_lines, catalog_by_id)

    matched: dict[str, list[tuple[ReceivingLogLine, float, str]]] = defaultdict(list)
    unrecognized: list[tuple[ReceivingLogLine, float]] = []
    audit_trace_ids: list[str] = []
    used_semantic = False

    for log_line in receiving_lines:
        sku_id, confidence, method, ranked = _match_line_deterministic(
            log_line,
            ordered_catalog,
            match_threshold=match_threshold,
            ambiguity_margin=ambiguity_margin,
        )
        if sku_id is not None:
            matched[sku_id].append((log_line, confidence, method))
            continue

        if proposal_client is None:
            unrecognized.append((log_line, confidence))
            continue

        used_semantic = True
        verifier = _make_semantic_match_verifier(
            expected_line_id=log_line.line_id,
            valid_sku_ids=valid_sku_ids,
            min_confidence=semantic_min_confidence,
        )
        orchestrator = CEGISOrchestrator(
            proposal_model=SemanticSKUMatchProposal,
            verifier=verifier,
            client=proposal_client,
            audit_store=audit_store,
            config=cegis_config,
            clock=clock,
        )
        prompt = _build_semantic_match_prompt(log_line, catalog_by_id, ranked)
        trace_id = f"recon-{order_id}-{log_line.line_id}"
        cegis_result = await orchestrator.run(
            order_id=order_id,
            node=PipelineNode.INBOUND_WAREHOUSE,
            base_prompt=prompt,
            trace_id=trace_id,
        )
        audit_trace_ids.append(cegis_result.trace_id)
        if (
            cegis_result.converged
            and cegis_result.proposal is not None
            and cegis_result.proposal.matched_sku_id is not None
        ):
            matched[cegis_result.proposal.matched_sku_id].append(
                (log_line, cegis_result.proposal.confidence, "semantic_cegis")
            )
        else:
            unrecognized.append((log_line, confidence))

    ts_utc = occurred_at_utc if occurred_at_utc is not None else clock()
    return _assemble_reconciliation_report(
        order_id=order_id,
        asn_expected=asn_expected,
        matched_entries=matched,
        unrecognized_entries=unrecognized,
        used_semantic_fallback=used_semantic,
        audit_trace_ids=audit_trace_ids,
        event_id=event_id,
        occurred_at_utc=ts_utc,
        source=source,
    )


def apply_reconciliation_event(
    snapshot: OrderSnapshot,
    report: ReconciliationReport,
) -> TransitionResult:
    """Apply a ReconciliationReport's synthesized event to OrderLifecycleFSM."""
    return OrderLifecycleFSM.apply(snapshot, report.synthesized_event)


def _validate_quantities(
    quantities: Mapping[str, int] | None,
    sku_map: Mapping[str, SKUSpec],
) -> dict[str, int]:
    """Validate optional SKU quantity map and default unspecified SKUs to 1."""
    resolved: dict[str, int] = {sku_id: 1 for sku_id in sku_map}
    if quantities is None:
        return resolved
    for sku_id, qty in quantities.items():
        if sku_id not in sku_map:
            raise ValueError(f"Unknown sku_id in quantities: {sku_id}")
        if isinstance(qty, bool) or qty <= 0:
            raise ValueError(f"Quantity for {sku_id} must be a positive int.")
        resolved[sku_id] = qty
    return resolved


def _compute_slotting_metrics(
    ordered_skus: Sequence[SKUSpec],
    ordered_bins: Sequence[WarehouseBin],
    pair_qty: Mapping[tuple[int, int], int],
) -> tuple[tuple[BinUtilization, ...], float, int]:
    """Compute immutable bin utilizations, travel distance, and co-occurrence."""
    sku_to_bin_idx: dict[int, int] = {}
    bin_skus: dict[int, list[str]] = defaultdict(list)
    bin_weight: dict[int, Decimal] = {
        b_idx: Decimal(str(bin_obj.current_weight_kg))
        for b_idx, bin_obj in enumerate(ordered_bins)
    }
    bin_vol: dict[int, Decimal] = {
        b_idx: Decimal(str(bin_obj.current_volume_cm3))
        for b_idx, bin_obj in enumerate(ordered_bins)
    }

    for (s_idx, b_idx), qty in sorted(pair_qty.items()):
        sku = ordered_skus[s_idx]
        sku_to_bin_idx[s_idx] = b_idx
        bin_skus[b_idx].append(sku.sku_id)
        bin_weight[b_idx] += Decimal(str(sku.unit_weight_kg)) * qty
        bin_vol[b_idx] += Decimal(str(sku.unit_volume_cm3)) * qty

    utilizations = tuple(
        BinUtilization(
            bin_id=bin_obj.bin_id,
            used_weight_kg=float(round(bin_weight[b_idx], 6)),
            max_weight_kg=bin_obj.max_weight_kg,
            used_volume_cm3=float(round(bin_vol[b_idx], 6)),
            max_volume_cm3=bin_obj.max_volume_cm3,
            assigned_sku_ids=tuple(sorted(bin_skus[b_idx])),
        )
        for b_idx, bin_obj in enumerate(ordered_bins)
    )

    total_distance = float(
        sum(
            _bin_travel_distance(
                ordered_bins[b_idx].aisle,
                ordered_bins[b_idx].bay,
            )
            for b_idx in sku_to_bin_idx.values()
        )
    )

    adjacent_pairs = 0
    for i in range(len(ordered_skus)):
        group_i = ordered_skus[i].co_occurrence_group
        if group_i is None or i not in sku_to_bin_idx:
            continue
        bin_i = ordered_bins[sku_to_bin_idx[i]]
        for j in range(i + 1, len(ordered_skus)):
            if ordered_skus[j].co_occurrence_group != group_i:
                continue
            if j not in sku_to_bin_idx:
                continue
            bin_j = ordered_bins[sku_to_bin_idx[j]]
            if bin_i.aisle == bin_j.aisle and abs(bin_i.bay - bin_j.bay) <= 1:
                adjacent_pairs += 1

    return (utilizations, total_distance, adjacent_pairs)


def _extract_all_unsat_labels(
    solver: Any,
    assumptions: Sequence[Any],
) -> tuple[str, ...]:
    """Iteratively extract every violated tracked label via Z3 unsat_core()."""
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


def verify_slotting_z3(
    skus: Sequence[SKUSpec],
    bins: Sequence[WarehouseBin],
    proposal: SlottingProposal,
    *,
    quantities: Mapping[str, int] | None = None,
) -> SlottingVerdict:
    """Verify a SlottingProposal against all 5 warehouse invariants via Z3."""
    sku_map = _index_sku_catalog(skus)
    bin_map = _index_bins(bins)
    expected_qty_map = (
        _validate_quantities(quantities, sku_map) if quantities is not None else None
    )

    ordered_skus = tuple(sorted(sku_map.values(), key=lambda sku: sku.sku_id))
    ordered_bins = tuple(
        sorted(bin_map.values(), key=lambda b: (b.aisle, b.bay, b.bin_id))
    )
    sku_idx_by_id = {sku.sku_id: idx for idx, sku in enumerate(ordered_skus)}
    bin_idx_by_id = {bin_obj.bin_id: idx for idx, bin_obj in enumerate(ordered_bins)}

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

    # Parse concrete candidate assignments and record structural violations
    sku_occurrence_counts: dict[str, int] = defaultdict(int)
    pair_qty: dict[tuple[int, int], int] = defaultdict(int)
    proposed_sku_qty: dict[int, int] = defaultdict(int)

    for assignment in proposal.assignments:
        sku_occurrence_counts[assignment.sku_id] += 1
        unknown_sku = assignment.sku_id not in sku_idx_by_id
        unknown_bin = assignment.bin_id not in bin_idx_by_id
        if unknown_sku:
            _track(z3.BoolVal(False), f"UNKNOWN_SKU:{assignment.sku_id}")
        if unknown_bin:
            _track(
                z3.BoolVal(False),
                f"UNKNOWN_BIN:{assignment.sku_id}:{assignment.bin_id}",
            )
        if not unknown_sku and not unknown_bin:
            s_idx = sku_idx_by_id[assignment.sku_id]
            b_idx = bin_idx_by_id[assignment.bin_id]
            pair_qty[(s_idx, b_idx)] += assignment.quantity
            proposed_sku_qty[s_idx] += assignment.quantity

    for sku_id, count in sorted(sku_occurrence_counts.items()):
        if count > 1 and sku_id in sku_idx_by_id:
            _track(z3.BoolVal(False), f"DUPLICATE_SKU_ASSIGNMENT:{sku_id}")

    # Create Z3 assignment indicators bound to the concrete proposal
    x: dict[tuple[int, int], Any] = {}
    for s_idx in range(len(ordered_skus)):
        for b_idx in range(len(ordered_bins)):
            var = z3.Bool(f"x_{s_idx}_{b_idx}")
            x[(s_idx, b_idx)] = var
            solver.add(var == z3.BoolVal((s_idx, b_idx) in pair_qty))

    # Rule 1: Every SKU assigned to exactly one existing bin (+ optional qty)
    for s_idx, sku in enumerate(ordered_skus):
        assigned_count = z3.Sum(
            [z3.If(x[(s_idx, b_idx)], 1, 0) for b_idx in range(len(ordered_bins))]
        )
        _track(assigned_count == 1, f"EXACTLY_ONE_BIN:{sku.sku_id}")
        if expected_qty_map is not None:
            actual_q = z3.IntVal(proposed_sku_qty.get(s_idx, 0))
            expected_q = z3.IntVal(expected_qty_map[sku.sku_id])
            _track(actual_q == expected_q, f"QUANTITY_MISMATCH:{sku.sku_id}")

    # Rule 2: Thermal zone compatibility
    for s_idx, sku in enumerate(ordered_skus):
        for b_idx, bin_obj in enumerate(ordered_bins):
            if sku.temp_zone != bin_obj.temp_zone:
                _track(
                    z3.Not(x[(s_idx, b_idx)]),
                    f"TEMP_ZONE_MISMATCH:{sku.sku_id}:{bin_obj.bin_id}",
                )

    # Rule 3: Bin cumulative weight and volume caps
    for b_idx, bin_obj in enumerate(ordered_bins):
        weight_terms = [
            z3.If(
                x[(s_idx, b_idx)],
                _to_z3_real(sku.unit_weight_kg)
                * z3.RealVal(pair_qty.get((s_idx, b_idx), 1)),
                z3.RealVal(0),
            )
            for s_idx, sku in enumerate(ordered_skus)
        ]
        volume_terms = [
            z3.If(
                x[(s_idx, b_idx)],
                _to_z3_real(sku.unit_volume_cm3)
                * z3.RealVal(pair_qty.get((s_idx, b_idx), 1)),
                z3.RealVal(0),
            )
            for s_idx, sku in enumerate(ordered_skus)
        ]
        total_w = _to_z3_real(bin_obj.current_weight_kg) + z3.Sum(weight_terms)
        total_v = _to_z3_real(bin_obj.current_volume_cm3) + z3.Sum(volume_terms)
        _track(
            total_w <= _to_z3_real(bin_obj.max_weight_kg),
            f"WEIGHT_CAP_EXCEEDED:{bin_obj.bin_id}",
        )
        _track(
            total_v <= _to_z3_real(bin_obj.max_volume_cm3),
            f"VOLUME_CAP_EXCEEDED:{bin_obj.bin_id}",
        )

    # Rule 4: Strict cargo segregation (CHEMICAL/HAZMAT vs. FOOD)
    chem_indices = [
        idx for idx, sku in enumerate(ordered_skus) if sku.is_chemical_or_hazmat
    ]
    food_indices = [idx for idx, sku in enumerate(ordered_skus) if sku.is_food]
    for b_idx, bin_obj in enumerate(ordered_bins):
        for c_idx in chem_indices:
            for f_idx in food_indices:
                label = (
                    f"SEGREGATION_CHEM_FOOD:{bin_obj.bin_id}:"
                    f"{ordered_skus[c_idx].sku_id}:{ordered_skus[f_idx].sku_id}"
                )
                _track(z3.Not(z3.And(x[(c_idx, b_idx)], x[(f_idx, b_idx)])), label)

    # Rule 5: Fragile item protection (bin allow_fragile + no heavy co-tenant)
    fragile_indices = [idx for idx, sku in enumerate(ordered_skus) if sku.is_fragile]
    heavy_indices = [idx for idx, sku in enumerate(ordered_skus) if sku.is_heavy]
    for f_idx in fragile_indices:
        f_sku = ordered_skus[f_idx]
        for b_idx, bin_obj in enumerate(ordered_bins):
            if not bin_obj.allow_fragile:
                _track(
                    z3.Not(x[(f_idx, b_idx)]),
                    f"FRAGILE_BIN_FORBIDDEN:{f_sku.sku_id}:{bin_obj.bin_id}",
                )
            for h_idx in heavy_indices:
                if f_idx == h_idx:
                    continue
                label = (
                    f"SEGREGATION_HEAVY_FRAGILE:{bin_obj.bin_id}:"
                    f"{f_sku.sku_id}:{ordered_skus[h_idx].sku_id}"
                )
                _track(z3.Not(z3.And(x[(f_idx, b_idx)], x[(h_idx, b_idx)])), label)

    violated = _extract_all_unsat_labels(solver, assumptions)
    if violated:
        return SlottingVerdict(
            verdict=VerificationVerdict.UNSAT,
            unsat_core=violated,
            diagnostics=f"Z3 rejected slotting ({len(violated)} violated rules).",
        )

    utilizations, total_distance, adjacent_pairs = _compute_slotting_metrics(
        ordered_skus,
        ordered_bins,
        pair_qty,
    )
    return SlottingVerdict(
        verdict=VerificationVerdict.SAT,
        unsat_core=(),
        diagnostics="All Z3 warehouse slotting invariants satisfied.",
        bin_utilizations=utilizations,
        total_aisle_distance=total_distance,
        co_occurrence_adjacent_pairs=adjacent_pairs,
    )


def _diagnose_infeasible_slotting(
    ordered_skus: Sequence[SKUSpec],
    ordered_bins: Sequence[WarehouseBin],
    qty_map: Mapping[str, int],
) -> tuple[str, ...]:
    """Extract a minimal Z3 unsat_core explaining why no slotting exists."""
    solver = z3.Solver()
    solver.set(unsat_core=True)

    x: dict[tuple[int, int], Any] = {
        (s_idx, b_idx): z3.Bool(f"diag_x_{s_idx}_{b_idx}")
        for s_idx in range(len(ordered_skus))
        for b_idx in range(len(ordered_bins))
    }

    for s_idx, sku in enumerate(ordered_skus):
        count_expr = z3.Sum(
            [z3.If(x[(s_idx, b_idx)], 1, 0) for b_idx in range(len(ordered_bins))]
        )
        solver.assert_and_track(count_expr == 1, f"EXACTLY_ONE_BIN:{sku.sku_id}")

        temp_forbids = [
            z3.Not(x[(s_idx, b_idx)])
            for b_idx, bin_obj in enumerate(ordered_bins)
            if sku.temp_zone != bin_obj.temp_zone
        ]
        if temp_forbids:
            solver.assert_and_track(
                z3.And(*temp_forbids),
                f"TEMP_ZONE_COMPAT:{sku.sku_id}",
            )

        if sku.is_fragile:
            frag_forbids = [
                z3.Not(x[(s_idx, b_idx)])
                for b_idx, bin_obj in enumerate(ordered_bins)
                if not bin_obj.allow_fragile
            ]
            if frag_forbids:
                solver.assert_and_track(
                    z3.And(*frag_forbids),
                    f"FRAGILE_ELIGIBLE:{sku.sku_id}",
                )

    for b_idx, bin_obj in enumerate(ordered_bins):
        w_terms = [
            z3.If(
                x[(s_idx, b_idx)],
                _to_z3_real(sku.unit_weight_kg) * z3.RealVal(qty_map[sku.sku_id]),
                z3.RealVal(0),
            )
            for s_idx, sku in enumerate(ordered_skus)
        ]
        v_terms = [
            z3.If(
                x[(s_idx, b_idx)],
                _to_z3_real(sku.unit_volume_cm3) * z3.RealVal(qty_map[sku.sku_id]),
                z3.RealVal(0),
            )
            for s_idx, sku in enumerate(ordered_skus)
        ]
        solver.assert_and_track(
            _to_z3_real(bin_obj.current_weight_kg) + z3.Sum(w_terms)
            <= _to_z3_real(bin_obj.max_weight_kg),
            f"WEIGHT_CAP:{bin_obj.bin_id}",
        )
        solver.assert_and_track(
            _to_z3_real(bin_obj.current_volume_cm3) + z3.Sum(v_terms)
            <= _to_z3_real(bin_obj.max_volume_cm3),
            f"VOLUME_CAP:{bin_obj.bin_id}",
        )

    chem_food_clauses = [
        z3.Not(z3.And(x[(c_idx, b_idx)], x[(f_idx, b_idx)]))
        for b_idx in range(len(ordered_bins))
        for c_idx, c_sku in enumerate(ordered_skus)
        if c_sku.is_chemical_or_hazmat
        for f_idx, f_sku in enumerate(ordered_skus)
        if f_sku.is_food
    ]
    if chem_food_clauses:
        solver.assert_and_track(z3.And(*chem_food_clauses), "SEGREGATION_CHEM_FOOD")

    heavy_fragile_clauses = [
        z3.Not(z3.And(x[(f_idx, b_idx)], x[(h_idx, b_idx)]))
        for b_idx in range(len(ordered_bins))
        for f_idx, f_sku in enumerate(ordered_skus)
        if f_sku.is_fragile
        for h_idx, h_sku in enumerate(ordered_skus)
        if h_sku.is_heavy and f_idx != h_idx
    ]
    if heavy_fragile_clauses:
        solver.assert_and_track(
            z3.And(*heavy_fragile_clauses),
            "SEGREGATION_HEAVY_FRAGILE",
        )

    if solver.check() == z3.unsat:
        core_labels = sorted(str(atom) for atom in solver.unsat_core())
        if core_labels:
            return tuple(core_labels)
    return ("INFEASIBLE_SLOTTING",)


def synthesize_optimal_slotting(
    skus: Sequence[SKUSpec],
    bins: Sequence[WarehouseBin],
    *,
    quantities: Mapping[str, int] | None = None,
    co_occurrence_penalty: int = 10,
    aisle_distance_weight: int = 1,
) -> SlottingSynthesisResult:
    """Synthesize deterministic optimal bin slotting via z3.Optimize()."""
    if co_occurrence_penalty < 0 or aisle_distance_weight < 0:
        raise ValueError("Objective weights must be non-negative.")

    sku_map = _index_sku_catalog(skus)
    bin_map = _index_bins(bins)
    qty_map = _validate_quantities(quantities, sku_map)

    ordered_skus = tuple(sorted(sku_map.values(), key=lambda sku: sku.sku_id))
    ordered_bins = tuple(
        sorted(bin_map.values(), key=lambda b: (b.aisle, b.bay, b.bin_id))
    )

    opt = z3.Optimize()
    x: dict[tuple[int, int], Any] = {
        (s_idx, b_idx): z3.Bool(f"opt_x_{s_idx}_{b_idx}")
        for s_idx in range(len(ordered_skus))
        for b_idx in range(len(ordered_bins))
    }
    aisle_of = [z3.Int(f"aisle_{s_idx}") for s_idx in range(len(ordered_skus))]
    bay_of = [z3.Int(f"bay_{s_idx}") for s_idx in range(len(ordered_skus))]
    bin_idx_of = [z3.Int(f"bin_idx_{s_idx}") for s_idx in range(len(ordered_skus))]

    # Hard Rule 1 & coordinate bindings
    for s_idx, sku in enumerate(ordered_skus):
        opt.add(
            z3.Sum(
                [z3.If(x[(s_idx, b_idx)], 1, 0) for b_idx in range(len(ordered_bins))]
            )
            == 1
        )
        for b_idx, bin_obj in enumerate(ordered_bins):
            opt.add(
                z3.Implies(
                    x[(s_idx, b_idx)],
                    z3.And(
                        aisle_of[s_idx] == bin_obj.aisle,
                        bay_of[s_idx] == bin_obj.bay,
                        bin_idx_of[s_idx] == b_idx,
                    ),
                )
            )
            # Hard Rule 2: Thermal zone compatibility
            if sku.temp_zone != bin_obj.temp_zone:
                opt.add(z3.Not(x[(s_idx, b_idx)]))
            # Hard Rule 5a: Fragile bin eligibility
            if sku.is_fragile and not bin_obj.allow_fragile:
                opt.add(z3.Not(x[(s_idx, b_idx)]))

    # Hard Rule 3: Bin cumulative weight and volume caps
    for b_idx, bin_obj in enumerate(ordered_bins):
        w_terms = [
            z3.If(
                x[(s_idx, b_idx)],
                _to_z3_real(sku.unit_weight_kg) * z3.RealVal(qty_map[sku.sku_id]),
                z3.RealVal(0),
            )
            for s_idx, sku in enumerate(ordered_skus)
        ]
        v_terms = [
            z3.If(
                x[(s_idx, b_idx)],
                _to_z3_real(sku.unit_volume_cm3) * z3.RealVal(qty_map[sku.sku_id]),
                z3.RealVal(0),
            )
            for s_idx, sku in enumerate(ordered_skus)
        ]
        opt.add(
            _to_z3_real(bin_obj.current_weight_kg) + z3.Sum(w_terms)
            <= _to_z3_real(bin_obj.max_weight_kg)
        )
        opt.add(
            _to_z3_real(bin_obj.current_volume_cm3) + z3.Sum(v_terms)
            <= _to_z3_real(bin_obj.max_volume_cm3)
        )

    # Hard Rule 4: Chemical/Hazmat vs. Food segregation
    chem_indices = [
        idx for idx, sku in enumerate(ordered_skus) if sku.is_chemical_or_hazmat
    ]
    food_indices = [idx for idx, sku in enumerate(ordered_skus) if sku.is_food]
    for b_idx in range(len(ordered_bins)):
        for c_idx in chem_indices:
            for f_idx in food_indices:
                opt.add(z3.Not(z3.And(x[(c_idx, b_idx)], x[(f_idx, b_idx)])))

    # Hard Rule 5b: Fragile vs. Heavy segregation
    fragile_indices = [idx for idx, sku in enumerate(ordered_skus) if sku.is_fragile]
    heavy_indices = [idx for idx, sku in enumerate(ordered_skus) if sku.is_heavy]
    for b_idx in range(len(ordered_bins)):
        for f_idx in fragile_indices:
            for h_idx in heavy_indices:
                if f_idx != h_idx:
                    opt.add(z3.Not(z3.And(x[(f_idx, b_idx)], x[(h_idx, b_idx)])))

    # Objective: minimize aisle travel distance + separate co-occurring SKUs
    travel_terms = [
        ((aisle_of[s_idx] - 1) * 10 + (bay_of[s_idx] - 1)) * aisle_distance_weight
        for s_idx in range(len(ordered_skus))
    ]
    co_occ_terms: list[Any] = []
    for i in range(len(ordered_skus)):
        group_i = ordered_skus[i].co_occurrence_group
        if group_i is None:
            continue
        for j in range(i + 1, len(ordered_skus)):
            if ordered_skus[j].co_occurrence_group != group_i:
                continue
            aisle_diff = z3.If(
                aisle_of[i] >= aisle_of[j],
                aisle_of[i] - aisle_of[j],
                aisle_of[j] - aisle_of[i],
            )
            bay_diff = z3.If(
                bay_of[i] >= bay_of[j],
                bay_of[i] - bay_of[j],
                bay_of[j] - bay_of[i],
            )
            is_adj = z3.And(aisle_of[i] == aisle_of[j], bay_diff <= 1)
            non_adj_pen = z3.If(is_adj, 0, co_occurrence_penalty * 10)
            co_occ_terms.append(non_adj_pen + aisle_diff * 10 + bay_diff)

    primary_obj = z3.Sum(travel_terms) + (
        z3.Sum(co_occ_terms) if co_occ_terms else z3.IntVal(0)
    )
    opt.set("priority", "lex")
    opt.minimize(primary_obj)
    for s_idx in range(len(ordered_skus)):
        opt.minimize(bin_idx_of[s_idx])

    if opt.check() != z3.sat:
        core_labels = _diagnose_infeasible_slotting(
            ordered_skus,
            ordered_bins,
            qty_map,
        )
        return SlottingSynthesisResult(
            verdict=VerificationVerdict.UNSAT,
            proposal=None,
            slotting_verdict=None,
            unsat_core=core_labels,
            diagnostics="No feasible warehouse slotting satisfies hard constraints.",
        )

    model = opt.model()
    assignments: list[BinAssignment] = []
    for s_idx, sku in enumerate(ordered_skus):
        chosen_bin: WarehouseBin | None = None
        for b_idx, bin_obj in enumerate(ordered_bins):
            if bool(z3.is_true(model.evaluate(x[(s_idx, b_idx)], model_completion=True))):
                chosen_bin = bin_obj
                break
        if chosen_bin is None:
            return SlottingSynthesisResult(
                verdict=VerificationVerdict.UNSAT,
                proposal=None,
                slotting_verdict=None,
                unsat_core=(f"EXACTLY_ONE_BIN:{sku.sku_id}",),
                diagnostics="Solver model omitted an assignment.",
            )
        assignments.append(
            BinAssignment(
                sku_id=sku.sku_id,
                bin_id=chosen_bin.bin_id,
                quantity=qty_map[sku.sku_id],
            )
        )

    proposal = SlottingProposal(
        assignments=tuple(assignments),
        rationale="Synthesized deterministically by z3.Optimize().",
    )
    verified = verify_slotting_z3(
        ordered_skus,
        ordered_bins,
        proposal,
        quantities=qty_map,
    )
    if verified.verdict != VerificationVerdict.SAT:
        return SlottingSynthesisResult(
            verdict=VerificationVerdict.UNSAT,
            proposal=None,
            slotting_verdict=verified,
            unsat_core=verified.unsat_core,
            diagnostics="Cross-verification rejected synthesized proposal.",
        )

    return SlottingSynthesisResult(
        verdict=VerificationVerdict.SAT,
        proposal=proposal,
        slotting_verdict=verified,
        unsat_core=(),
        diagnostics="Optimal slotting synthesized and cross-verified by Z3.",
    )


def build_slotting_prompt(
    order_id: str,
    skus: Sequence[SKUSpec],
    bins: Sequence[WarehouseBin],
    *,
    quantities: Mapping[str, int] | None = None,
) -> str:
    """Build deterministic prompt describing SKUs, bins, and hard slotting rules."""
    sku_map = _index_sku_catalog(skus)
    bin_map = _index_bins(bins)
    qty_map = _validate_quantities(quantities, sku_map)
    ordered_skus = sorted(sku_map.values(), key=lambda sku: sku.sku_id)
    ordered_bins = sorted(
        bin_map.values(),
        key=lambda b: (b.aisle, b.bay, b.bin_id),
    )

    lines = [
        f"Propose a valid warehouse SlottingProposal JSON for order {order_id}.",
        "Hard rules: assign every SKU to 1 bin, match temp_zone, obey caps,",
        "never co-bin chemical/hazmat with food, protect fragile from heavy.",
        "SKUs:",
    ]
    for sku in ordered_skus:
        qty = qty_map[sku.sku_id]
        lines.append(
            f"- {sku.sku_id} qty={qty} zone={sku.temp_zone.value} "
            f"class={sku.cargo_class.value} wt={sku.unit_weight_kg}kg "
            f"vol={sku.unit_volume_cm3}cm3 fragile={sku.is_fragile} "
            f"group={sku.co_occurrence_group}"
        )
    lines.append("Bins:")
    for bin_obj in ordered_bins:
        lines.append(
            f"- {bin_obj.bin_id} aisle={bin_obj.aisle} bay={bin_obj.bay} "
            f"zone={bin_obj.temp_zone.value} max_wt={bin_obj.max_weight_kg}kg "
            f"max_vol={bin_obj.max_volume_cm3}cm3 fragile={bin_obj.allow_fragile}"
        )
    return "\n".join(lines)


def make_slotting_verifier(
    skus: Sequence[SKUSpec],
    bins: Sequence[WarehouseBin],
    *,
    quantities: Mapping[str, int] | None = None,
) -> Callable[[SlottingProposal], SymbolicCheckResult]:
    """Wrap verify_slotting_z3 as a CEGISOrchestrator verifier callback."""
    sku_tuple = tuple(skus)
    bin_tuple = tuple(bins)
    qty_dict = dict(quantities) if quantities is not None else None

    def _verify(proposal: SlottingProposal) -> SymbolicCheckResult:
        verdict = verify_slotting_z3(
            sku_tuple,
            bin_tuple,
            proposal,
            quantities=qty_dict,
        )
        return verdict.to_symbolic_check_result()

    return _verify


async def run_slotting_cegis(
    *,
    order_id: str,
    skus: Sequence[SKUSpec],
    bins: Sequence[WarehouseBin],
    proposal_client: ProposalClient,
    quantities: Mapping[str, int] | None = None,
    audit_store: DuckDBAuditStore | None = None,
    cegis_config: CEGISConfig | None = None,
    trace_id: str | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> CEGISResult[SlottingProposal]:
    """Run bounded CEGIS slotting repair loop backed by verify_slotting_z3."""
    base_prompt = build_slotting_prompt(
        order_id=order_id,
        skus=skus,
        bins=bins,
        quantities=quantities,
    )
    verifier = make_slotting_verifier(skus, bins, quantities=quantities)
    orchestrator = CEGISOrchestrator(
        proposal_model=SlottingProposal,
        verifier=verifier,
        client=proposal_client,
        audit_store=audit_store,
        config=cegis_config,
        clock=clock,
    )
    return await orchestrator.run(
        order_id=order_id,
        node=PipelineNode.INBOUND_WAREHOUSE,
        base_prompt=base_prompt,
        trace_id=trace_id,
    )


def synthesize_slotting_event(
    *,
    order_id: str,
    verdict: SlottingVerdict,
    event_id: str | None = None,
    occurred_at_utc: datetime | None = None,
    source: str = "warehouse_slotting",
    clock: Callable[[], datetime] = _utc_now,
) -> OrderEvent:
    """Synthesize fail-closed FSM OrderEvent from a Z3 SlottingVerdict."""
    target_state = (
        OrderState.SLOTTED
        if verdict.verdict == VerificationVerdict.SAT
        else OrderState.HOLD_DISCREPANCY
    )
    if event_id is None:
        digest = compute_payload_hash(
            {
                "order_id": order_id,
                "target_state": target_state.value,
                "verdict": verdict.verdict.value,
                "unsat_core": list(verdict.unsat_core),
                "utilizations": [
                    u.model_dump(mode="json") for u in verdict.bin_utilizations
                ],
            }
        )
        resolved_event_id = f"EVT-SLOT-{digest[:12]}"
    else:
        resolved_event_id = event_id

    if target_state == OrderState.SLOTTED:
        reason = "Z3 slotting gate SAT; bins verified."
    else:
        top_labels = ", ".join(verdict.unsat_core[:3])
        reason = f"Z3 slotting UNSAT: {top_labels}"[:256]

    ts_utc = occurred_at_utc if occurred_at_utc is not None else clock()
    return OrderEvent(
        event_id=resolved_event_id,
        order_id=order_id,
        target_state=target_state,
        occurred_at_utc=ts_utc,
        source=source,
        reason=reason,
    )
