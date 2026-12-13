"""FastMCP stdio server and unified 3-node logistics verification pipeline."""

from __future__ import annotations

import argparse
import json
import os
import threading
from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastmcp import FastMCP
from pydantic import Field, model_validator

from logistics_ops.customs import (
    DEFAULT_HS_TAXONOMY,
    CustomsClearanceReport,
    CustomsProductInput,
    ExactDecimal,
    HSTaxonomyEntry,
    evaluate_customs_clearance,
)
from logistics_ops.domains.expedition import (
    ExpeditionManifestInput,
    verify_expedition_manifest,
)
from logistics_ops.domains.scm import (
    ScmPlanInput,
    verify_scm_plan,
)
from logistics_ops.domains.warehouse import (
    WarehouseFlowInput,
    verify_warehouse_flow,
)
from logistics_ops.fsm import OrderLifecycleFSM, OrderSnapshot
from logistics_ops.models import (
    AuditRecord,
    CargoClass,
    Money,
    OrderEvent,
    OrderState,
    PipelineNode,
    StrictDomainModel,
    TempZone,
    VerificationVerdict,
    compute_payload_hash,
)
from logistics_ops.routing import (
    CarrierLeg,
    PUDOPoint,
    RoutePriorityMode,
    RouteProposal,
    RouteVerdict,
    ShipmentRoutingRequest,
    WebhookBatchResult,
    apply_disruption_overrides,
    apply_partner_webhook_batch,
    get_default_carrier_network,
    synthesize_optimal_route,
    synthesize_route_dispatch_event,
    verify_route_z3,
)
from logistics_ops.store import DuckDBAuditStore
from logistics_ops.warehouse import (
    DEFAULT_AMBIGUITY_MARGIN,
    DEFAULT_MATCH_THRESHOLD,
    ASNLine,
    ReceivingLogLine,
    ReconciliationReport,
    ReconciliationStatus,
    SKUSpec,
    SlottingProposal,
    SlottingVerdict,
    WarehouseBin,
    reconcile_receiving_asn_deterministic,
    synthesize_optimal_slotting,
    synthesize_slotting_event,
    verify_slotting_z3,
)

_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"

MCP_TOOL_NAMES: tuple[str, ...] = (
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


def _utc_now() -> datetime:
    """Return the current UTC timezone-aware timestamp."""
    return datetime.now(UTC)


def _append_audit_row(
    audit_store: DuckDBAuditStore | None,
    *,
    trace_id: str,
    order_id: str,
    node: PipelineNode,
    verdict: VerificationVerdict,
    unsat_core: Sequence[str],
    payload: Any,
    created_at_utc: datetime,
) -> str | None:
    """Append one deterministic AuditRecord with monotonic iteration."""
    if audit_store is None:
        return None
    next_iter = len(audit_store.get_trace(trace_id)) + 1
    record = AuditRecord(
        trace_id=trace_id,
        order_id=order_id,
        node=node,
        iteration=next_iter,
        verdict=verdict,
        unsat_core_json=json.dumps(list(unsat_core), separators=(",", ":")),
        payload_hash=compute_payload_hash(payload),
        created_at_utc=created_at_utc,
    )
    audit_store.append(record)
    return trace_id


def _reconciliation_unsat_labels(report: ReconciliationReport) -> tuple[str, ...]:
    """Derive deterministic sorted audit labels from a ReconciliationReport."""
    labels: list[str] = []
    for line in report.lines:
        if line.status == ReconciliationStatus.MATCHED:
            continue
        if line.sku_id is not None:
            labels.append(f"{line.status.value}:{line.sku_id}")
        else:
            ref = line.matched_line_ids[0] if line.matched_line_ids else "UNKNOWN"
            labels.append(f"UNRECOGNIZED:{ref}")
    if report.has_discrepancy and not labels:
        labels.append("ASN_DISCREPANCY")
    return tuple(sorted(set(labels)))


class EndToEndOrderInput(StrictDomainModel):
    """Unified input payload for Node 1 -> Node 2 -> Node 3 order execution."""

    order_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    sku_catalog: tuple[SKUSpec, ...] = Field(min_length=1)
    asn_lines: tuple[ASNLine, ...] = Field(min_length=1)
    receiving_lines: tuple[ReceivingLogLine, ...] = Field(min_length=1)
    warehouse_bins: tuple[WarehouseBin, ...] = Field(min_length=1)
    customs_products: tuple[CustomsProductInput, ...] = Field(min_length=1)
    routing_request: ShipmentRoutingRequest
    slotting_proposal: SlottingProposal | None = None
    taxonomy: tuple[HSTaxonomyEntry, ...] | None = None
    duty_exempt: bool = False
    formal_declaration: bool | None = None
    max_declaration_value_eur: ExactDecimal | None = None
    de_minimis_threshold_eur: ExactDecimal | None = None
    carrier_legs: tuple[CarrierLeg, ...] | None = None
    pudo_points: tuple[PUDOPoint, ...] | None = None
    route_proposal: RouteProposal | None = None
    route_priority_mode: RoutePriorityMode = "cost_first"
    webhook_events: tuple[OrderEvent, ...] = ()

    @model_validator(mode="after")
    def _check_order_alignment(self) -> EndToEndOrderInput:
        if self.routing_request.order_id != self.order_id:
            raise ValueError("routing_request.order_id must match order_id.")
        return self


class EndToEndOrderReport(StrictDomainModel):
    """Immutable cross-node execution report with unified audit trace IDs."""

    order_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    completed: bool
    halted_stage: str | None = None
    final_state: OrderState
    snapshot: OrderSnapshot
    reconciliation_report: ReconciliationReport
    slotting_verdict: SlottingVerdict | None = None
    slotting_proposal: SlottingProposal | None = None
    customs_report: CustomsClearanceReport | None = None
    route_verdict: RouteVerdict | None = None
    route_proposal: RouteProposal | None = None
    webhook_batch: WebhookBatchResult | None = None
    audit_trace_ids: tuple[str, ...] = ()


def run_end_to_end_order_pipeline(
    pipeline_input: EndToEndOrderInput,
    *,
    audit_store: DuckDBAuditStore | None = None,
    occurred_at_utc: datetime | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> EndToEndOrderReport:
    """Orchestrate Node 1 (Warehouse) -> Node 2 (Customs) -> Node 3 (Routing)."""
    order_id = pipeline_input.order_id
    ts_utc = occurred_at_utc if occurred_at_utc is not None else clock()
    audit_trace_ids: list[str] = []

    # Initialize FSM at CREATED and advance to ASN_RECEIVED
    snapshot = OrderLifecycleFSM.create_snapshot(order_id, OrderState.CREATED)
    asn_digest = compute_payload_hash(
        {
            "order_id": order_id,
            "asn_lines": [line.model_dump(mode="json") for line in pipeline_input.asn_lines],
        }
    )
    asn_event = OrderEvent(
        event_id=f"EVT-ASN-{asn_digest[:12]}",
        order_id=order_id,
        target_state=OrderState.ASN_RECEIVED,
        occurred_at_utc=ts_utc,
        source="inbound_asn_ingest",
        reason="Advance Shipping Notice received at inbound dock.",
    )
    snapshot = OrderLifecycleFSM.apply(snapshot, asn_event).snapshot

    # Stage 1a: Node 1 Warehouse Inbound ASN Reconciliation
    recon_report = reconcile_receiving_asn_deterministic(
        order_id=order_id,
        asn_lines=pipeline_input.asn_lines,
        receiving_lines=pipeline_input.receiving_lines,
        sku_catalog=pipeline_input.sku_catalog,
        occurred_at_utc=ts_utc,
        clock=clock,
    )
    recon_core = _reconciliation_unsat_labels(recon_report)
    recon_verdict = (
        VerificationVerdict.UNSAT
        if recon_report.has_discrepancy
        else VerificationVerdict.SAT
    )
    recon_trace = _append_audit_row(
        audit_store,
        trace_id=f"recon-{order_id}-{recon_report.synthesized_event.event_id}",
        order_id=order_id,
        node=PipelineNode.INBOUND_WAREHOUSE,
        verdict=recon_verdict,
        unsat_core=recon_core,
        payload=recon_report,
        created_at_utc=ts_utc,
    )
    if recon_trace is not None:
        audit_trace_ids.append(recon_trace)

    if recon_report.has_discrepancy:
        snapshot = OrderLifecycleFSM.apply(
            snapshot,
            recon_report.synthesized_event,
        ).snapshot
        return EndToEndOrderReport(
            order_id=order_id,
            completed=False,
            halted_stage="inbound_reconciliation",
            final_state=snapshot.state,
            snapshot=snapshot,
            reconciliation_report=recon_report,
            audit_trace_ids=tuple(audit_trace_ids),
        )

    # Stage 1b: Node 1 Warehouse Inbound Z3 Slotting
    sku_by_id = {sku.sku_id: sku for sku in pipeline_input.sku_catalog}
    order_quantities: dict[str, int] = defaultdict(int)
    for asn_line in pipeline_input.asn_lines:
        order_quantities[asn_line.sku_id] += asn_line.expected_qty
    order_skus = tuple(
        sku_by_id[sku_id] for sku_id in sorted(order_quantities.keys())
    )

    chosen_slot_proposal: SlottingProposal | None
    if pipeline_input.slotting_proposal is not None:
        slot_verdict = verify_slotting_z3(
            order_skus,
            pipeline_input.warehouse_bins,
            pipeline_input.slotting_proposal,
            quantities=order_quantities,
        )
        chosen_slot_proposal = (
            pipeline_input.slotting_proposal
            if slot_verdict.verdict == VerificationVerdict.SAT
            else None
        )
    else:
        synth_slot = synthesize_optimal_slotting(
            order_skus,
            pipeline_input.warehouse_bins,
            quantities=order_quantities,
        )
        if (
            synth_slot.verdict == VerificationVerdict.SAT
            and synth_slot.slotting_verdict is not None
        ):
            slot_verdict = synth_slot.slotting_verdict
            chosen_slot_proposal = synth_slot.proposal
        else:
            slot_verdict = SlottingVerdict(
                verdict=VerificationVerdict.UNSAT,
                unsat_core=synth_slot.unsat_core,
                diagnostics=synth_slot.diagnostics,
            )
            chosen_slot_proposal = None

    slot_event = synthesize_slotting_event(
        order_id=order_id,
        verdict=slot_verdict,
        occurred_at_utc=ts_utc,
        clock=clock,
    )
    slot_trace = _append_audit_row(
        audit_store,
        trace_id=f"slotting-{order_id}-{slot_event.event_id}",
        order_id=order_id,
        node=PipelineNode.INBOUND_WAREHOUSE,
        verdict=slot_verdict.verdict,
        unsat_core=slot_verdict.unsat_core,
        payload=slot_verdict,
        created_at_utc=ts_utc,
    )
    if slot_trace is not None:
        audit_trace_ids.append(slot_trace)

    snapshot = OrderLifecycleFSM.apply(snapshot, slot_event).snapshot
    if slot_verdict.verdict != VerificationVerdict.SAT:
        return EndToEndOrderReport(
            order_id=order_id,
            completed=False,
            halted_stage="warehouse_slotting",
            final_state=snapshot.state,
            snapshot=snapshot,
            reconciliation_report=recon_report,
            slotting_verdict=slot_verdict,
            slotting_proposal=chosen_slot_proposal,
            audit_trace_ids=tuple(audit_trace_ids),
        )

    # Stage 2: Node 2 Cross-Border Customs Taxonomy & Compliance Gate
    taxonomy = (
        pipeline_input.taxonomy
        if pipeline_input.taxonomy is not None
        else DEFAULT_HS_TAXONOMY
    )
    customs_report = evaluate_customs_clearance(
        order_id=order_id,
        products=pipeline_input.customs_products,
        taxonomy=taxonomy,
        de_minimis_threshold_eur=pipeline_input.de_minimis_threshold_eur,
        duty_exempt=pipeline_input.duty_exempt,
        formal_declaration=pipeline_input.formal_declaration,
        max_declaration_value_eur=pipeline_input.max_declaration_value_eur,
        audit_store=audit_store,
        occurred_at_utc=ts_utc,
        clock=clock,
    )
    audit_trace_ids.extend(customs_report.audit_trace_ids)
    snapshot = OrderLifecycleFSM.apply(
        snapshot,
        customs_report.synthesized_event,
    ).snapshot

    if customs_report.verdict.verdict != VerificationVerdict.SAT:
        return EndToEndOrderReport(
            order_id=order_id,
            completed=False,
            halted_stage="customs_clearance",
            final_state=snapshot.state,
            snapshot=snapshot,
            reconciliation_report=recon_report,
            slotting_verdict=slot_verdict,
            slotting_proposal=chosen_slot_proposal,
            customs_report=customs_report,
            audit_trace_ids=tuple(audit_trace_ids),
        )

    # Stage 3a: Node 3 Multi-Carrier Linehaul & PUDO Routing
    default_legs, default_pudos = get_default_carrier_network()
    legs = (
        pipeline_input.carrier_legs
        if pipeline_input.carrier_legs is not None
        else default_legs
    )
    pudos = (
        pipeline_input.pudo_points
        if pipeline_input.pudo_points is not None
        else default_pudos
    )

    chosen_route_proposal: RouteProposal | None
    if pipeline_input.route_proposal is not None:
        route_verdict = verify_route_z3(
            pipeline_input.routing_request,
            legs,
            pudos,
            pipeline_input.route_proposal,
        )
        chosen_route_proposal = (
            pipeline_input.route_proposal
            if route_verdict.verdict == VerificationVerdict.SAT
            else None
        )
    else:
        synth_route = synthesize_optimal_route(
            pipeline_input.routing_request,
            legs,
            pudos,
            priority_mode=pipeline_input.route_priority_mode,
        )
        if (
            synth_route.verdict == VerificationVerdict.SAT
            and synth_route.route_verdict is not None
        ):
            route_verdict = synth_route.route_verdict
            chosen_route_proposal = synth_route.proposal
        else:
            route_verdict = RouteVerdict(
                verdict=VerificationVerdict.UNSAT,
                unsat_core=synth_route.unsat_core,
                diagnostics=synth_route.diagnostics,
            )
            chosen_route_proposal = None

    route_digest = compute_payload_hash(route_verdict)
    route_trace = _append_audit_row(
        audit_store,
        trace_id=f"route-{order_id}-{route_digest[:12]}",
        order_id=order_id,
        node=PipelineNode.ROUTING_PUDO,
        verdict=route_verdict.verdict,
        unsat_core=route_verdict.unsat_core,
        payload=route_verdict,
        created_at_utc=ts_utc,
    )
    if route_trace is not None:
        audit_trace_ids.append(route_trace)

    if route_verdict.verdict != VerificationVerdict.SAT:
        return EndToEndOrderReport(
            order_id=order_id,
            completed=False,
            halted_stage="linehaul_routing",
            final_state=snapshot.state,
            snapshot=snapshot,
            reconciliation_report=recon_report,
            slotting_verdict=slot_verdict,
            slotting_proposal=chosen_slot_proposal,
            customs_report=customs_report,
            route_verdict=route_verdict,
            route_proposal=chosen_route_proposal,
            audit_trace_ids=tuple(audit_trace_ids),
        )

    # Dispatch into LINEHAUL_IN_TRANSIT unless webhook batch initiates it
    first_webhook_is_dispatch = (
        bool(pipeline_input.webhook_events)
        and pipeline_input.webhook_events[0].target_state
        == OrderState.LINEHAUL_IN_TRANSIT
    )
    if not first_webhook_is_dispatch:
        dispatch_event = synthesize_route_dispatch_event(
            request=pipeline_input.routing_request,
            verdict=route_verdict,
            occurred_at_utc=ts_utc,
            clock=clock,
        )
        snapshot = OrderLifecycleFSM.apply(snapshot, dispatch_event).snapshot

    # Stage 3b: Partner Webhooks (PUDO Delivery / COD / Reverse Returns)
    webhook_batch: WebhookBatchResult | None = None
    if pipeline_input.webhook_events:
        webhook_batch = apply_partner_webhook_batch(
            snapshot,
            pipeline_input.webhook_events,
            strict=False,
            audit_store=audit_store,
            clock=clock,
        )
        snapshot = webhook_batch.snapshot
        if webhook_batch.audit_trace_id is not None:
            audit_trace_ids.append(webhook_batch.audit_trace_id)

    completed = webhook_batch is None or webhook_batch.rejected_count == 0
    halted_stage = None if completed else "partner_webhooks"
    return EndToEndOrderReport(
        order_id=order_id,
        completed=completed,
        halted_stage=halted_stage,
        final_state=snapshot.state,
        snapshot=snapshot,
        reconciliation_report=recon_report,
        slotting_verdict=slot_verdict,
        slotting_proposal=chosen_slot_proposal,
        customs_report=customs_report,
        route_verdict=route_verdict,
        route_proposal=chosen_route_proposal,
        webhook_batch=webhook_batch,
        audit_trace_ids=tuple(audit_trace_ids),
    )


def create_mcp_server(
    *,
    audit_store: DuckDBAuditStore | None = None,
    name: str = "logistics-ops",
    clock: Callable[[], datetime] = _utc_now,
) -> FastMCP:
    """Create a deterministic FastMCP server exposing verified logistics tools."""
    store = audit_store if audit_store is not None else DuckDBAuditStore(":memory:")
    state_lock = threading.Lock()
    snapshots: dict[str, OrderSnapshot] = {}

    mcp = FastMCP(
        name=name,
        instructions="Deterministic neuro-symbolic logistics verification tools.",
    )

    @mcp.tool()
    def reconcile_inbound(
        order_id: str,
        asn_lines: list[ASNLine],
        receiving_lines: list[ReceivingLogLine],
        sku_catalog: list[SKUSpec],
        match_threshold: float = DEFAULT_MATCH_THRESHOLD,
        ambiguity_margin: float = DEFAULT_AMBIGUITY_MARGIN,
    ) -> dict[str, Any]:
        """Reconcile inbound ASN lines against receiving clerk logs (Node 1)."""
        ts_utc = clock()
        report = reconcile_receiving_asn_deterministic(
            order_id=order_id,
            asn_lines=asn_lines,
            receiving_lines=receiving_lines,
            sku_catalog=sku_catalog,
            occurred_at_utc=ts_utc,
            match_threshold=match_threshold,
            ambiguity_margin=ambiguity_margin,
            clock=clock,
        )
        unsat_core = _reconciliation_unsat_labels(report)
        verdict = (
            VerificationVerdict.UNSAT
            if report.has_discrepancy
            else VerificationVerdict.SAT
        )
        trace_id = _append_audit_row(
            store,
            trace_id=f"recon-{order_id}-{report.synthesized_event.event_id}",
            order_id=order_id,
            node=PipelineNode.INBOUND_WAREHOUSE,
            verdict=verdict,
            unsat_core=unsat_core,
            payload=report,
            created_at_utc=ts_utc,
        )
        payload = report.model_dump(mode="json")
        payload["verdict"] = verdict.value
        payload["unsat_core"] = list(unsat_core)
        payload["audit_trace_id"] = trace_id
        return payload

    @mcp.tool()
    def verify_slotting(
        order_id: str,
        skus: list[SKUSpec],
        bins: list[WarehouseBin],
        proposal: SlottingProposal | None = None,
        quantities: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Verify or synthesize Z3-compliant warehouse bin slotting (Node 1)."""
        ts_utc = clock()
        mode: str
        chosen_proposal: SlottingProposal | None
        if proposal is not None:
            mode = "verify"
            verdict = verify_slotting_z3(skus, bins, proposal, quantities=quantities)
            chosen_proposal = (
                proposal if verdict.verdict == VerificationVerdict.SAT else None
            )
        else:
            mode = "optimize"
            synth = synthesize_optimal_slotting(skus, bins, quantities=quantities)
            if (
                synth.verdict == VerificationVerdict.SAT
                and synth.slotting_verdict is not None
            ):
                verdict = synth.slotting_verdict
                chosen_proposal = synth.proposal
            else:
                verdict = SlottingVerdict(
                    verdict=VerificationVerdict.UNSAT,
                    unsat_core=synth.unsat_core,
                    diagnostics=synth.diagnostics,
                )
                chosen_proposal = None

        event = synthesize_slotting_event(
            order_id=order_id,
            verdict=verdict,
            occurred_at_utc=ts_utc,
            clock=clock,
        )
        trace_id = _append_audit_row(
            store,
            trace_id=f"slotting-{order_id}-{event.event_id}",
            order_id=order_id,
            node=PipelineNode.INBOUND_WAREHOUSE,
            verdict=verdict.verdict,
            unsat_core=verdict.unsat_core,
            payload=verdict,
            created_at_utc=ts_utc,
        )
        return {
            "order_id": order_id,
            "mode": mode,
            "verdict": verdict.verdict.value,
            "unsat_core": list(verdict.unsat_core),
            "diagnostics": verdict.diagnostics,
            "proposal": (
                chosen_proposal.model_dump(mode="json")
                if chosen_proposal is not None
                else None
            ),
            "bin_utilizations": [
                u.model_dump(mode="json") for u in verdict.bin_utilizations
            ],
            "total_aisle_distance": verdict.total_aisle_distance,
            "co_occurrence_adjacent_pairs": verdict.co_occurrence_adjacent_pairs,
            "synthesized_event": event.model_dump(mode="json"),
            "audit_trace_id": trace_id,
        }

    @mcp.tool()
    def classify_customs(
        order_id: str,
        products: list[CustomsProductInput],
        taxonomy: list[HSTaxonomyEntry] | None = None,
        duty_exempt: bool = False,
        formal_declaration: bool | None = None,
        max_declaration_value_eur: Decimal | None = None,
        de_minimis_threshold_eur: Decimal | None = None,
    ) -> dict[str, Any]:
        """Classify HS/TARIC codes and verify Z3 customs compliance (Node 2)."""
        ts_utc = clock()
        resolved_taxonomy = taxonomy if taxonomy is not None else DEFAULT_HS_TAXONOMY
        report = evaluate_customs_clearance(
            order_id=order_id,
            products=products,
            taxonomy=resolved_taxonomy,
            de_minimis_threshold_eur=de_minimis_threshold_eur,
            duty_exempt=duty_exempt,
            formal_declaration=formal_declaration,
            max_declaration_value_eur=max_declaration_value_eur,
            audit_store=store,
            occurred_at_utc=ts_utc,
            clock=clock,
        )
        return {
            "order_id": report.order_id,
            "verdict": report.verdict.verdict.value,
            "unsat_core": list(report.verdict.unsat_core),
            "violations": list(report.verdict.violations),
            "diagnostics": report.verdict.diagnostics,
            "recommended_target_state": report.recommended_target_state.value,
            "duty_applicable": report.verdict.duty_applicable,
            "declared_total_eur": str(report.verdict.declared_total_eur),
            "de_minimis_threshold_eur": str(report.verdict.de_minimis_threshold_eur),
            "mappings": [m.model_dump(mode="json") for m in report.mapping_results],
            "synthesized_event": report.synthesized_event.model_dump(mode="json"),
            "audit_trace_ids": list(report.audit_trace_ids),
        }

    @mcp.tool()
    def plan_delivery_route(
        request: ShipmentRoutingRequest,
        legs: list[CarrierLeg] | None = None,
        pudos: list[PUDOPoint] | None = None,
        proposal: RouteProposal | None = None,
        disabled_leg_ids: list[str] | None = None,
        disabled_carriers: list[str] | None = None,
        disabled_hubs: list[str] | None = None,
        closed_pudo_ids: list[str] | None = None,
        priority_mode: RoutePriorityMode = "cost_first",
    ) -> dict[str, Any]:
        """Verify or optimize Z3 multi-leg linehaul and PUDO routing (Node 3)."""
        ts_utc = clock()
        default_legs, default_pudos = get_default_carrier_network()
        active_legs: Sequence[CarrierLeg] = legs if legs is not None else default_legs
        active_pudos: Sequence[PUDOPoint] = pudos if pudos is not None else default_pudos

        if disabled_leg_ids or disabled_carriers or disabled_hubs or closed_pudo_ids:
            active_legs, active_pudos = apply_disruption_overrides(
                active_legs,
                active_pudos,
                disabled_leg_ids=disabled_leg_ids or (),
                disabled_carriers=disabled_carriers or (),
                disabled_hubs=disabled_hubs or (),
                closed_pudo_ids=closed_pudo_ids or (),
            )

        mode: str
        chosen_proposal: RouteProposal | None
        if proposal is not None:
            mode = "verify"
            verdict = verify_route_z3(request, active_legs, active_pudos, proposal)
            chosen_proposal = (
                proposal if verdict.verdict == VerificationVerdict.SAT else None
            )
        else:
            mode = "optimize"
            synth = synthesize_optimal_route(
                request,
                active_legs,
                active_pudos,
                priority_mode=priority_mode,
            )
            if (
                synth.verdict == VerificationVerdict.SAT
                and synth.route_verdict is not None
            ):
                verdict = synth.route_verdict
                chosen_proposal = synth.proposal
            else:
                verdict = RouteVerdict(
                    verdict=VerificationVerdict.UNSAT,
                    unsat_core=synth.unsat_core,
                    diagnostics=synth.diagnostics,
                )
                chosen_proposal = None

        digest = compute_payload_hash(verdict)
        trace_id = _append_audit_row(
            store,
            trace_id=f"route-{request.order_id}-{digest[:12]}",
            order_id=request.order_id,
            node=PipelineNode.ROUTING_PUDO,
            verdict=verdict.verdict,
            unsat_core=verdict.unsat_core,
            payload=verdict,
            created_at_utc=ts_utc,
        )
        return {
            "order_id": request.order_id,
            "mode": mode,
            "verdict": verdict.verdict.value,
            "unsat_core": list(verdict.unsat_core),
            "diagnostics": verdict.diagnostics,
            "proposal": (
                chosen_proposal.model_dump(mode="json")
                if chosen_proposal is not None
                else None
            ),
            "total_cost_eur": str(verdict.total_cost_eur),
            "total_transit_hours": verdict.total_transit_hours,
            "hop_count": verdict.hop_count,
            "selected_leg_ids": list(verdict.selected_leg_ids),
            "selected_pudo_id": verdict.selected_pudo_id,
            "hub_path": list(verdict.hub_path),
            "audit_trace_id": trace_id,
        }

    @mcp.tool()
    def apply_order_webhook(
        order_id: str,
        events: list[OrderEvent],
        initial_state: OrderState = OrderState.CREATED,
        strict: bool = False,
        reset_snapshot: bool = False,
    ) -> dict[str, Any]:
        """Apply partner webhooks idempotently to OrderLifecycleFSM with audit."""
        with state_lock:
            if reset_snapshot or order_id not in snapshots:
                current = OrderLifecycleFSM.create_snapshot(order_id, initial_state)
            else:
                current = snapshots[order_id]
            batch = apply_partner_webhook_batch(
                current,
                events,
                strict=strict,
                audit_store=store,
                clock=clock,
            )
            snapshots[order_id] = batch.snapshot
        return batch.model_dump(mode="json")

    @mcp.tool()
    def query_audit_trail(
        order_id: str | None = None,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        """Query immutable DuckDB verification audit records."""
        if trace_id is not None:
            records = store.get_trace(trace_id)
        elif order_id is not None:
            records = store.get_by_order(order_id)
        else:
            records = store.list_all()
        return {
            "count": len(records),
            "records": [rec.model_dump(mode="json") for rec in records],
        }

    @mcp.tool()
    def run_order_pipeline(pipeline_input: EndToEndOrderInput) -> dict[str, Any]:
        """Run unified 3-node warehouse -> customs -> routing pipeline."""
        report = run_end_to_end_order_pipeline(
            pipeline_input,
            audit_store=store,
            clock=clock,
        )
        with state_lock:
            snapshots[pipeline_input.order_id] = report.snapshot
        return report.model_dump(mode="json")

    @mcp.tool(annotations={"readOnlyHint": True})
    def logistics_verify_warehouse_flow(
        flow: WarehouseFlowInput,
    ) -> dict[str, Any]:
        """Verify Warehouse Z3 invariants LOG-WH-01..04 and DuckDB metrics."""
        verdict = verify_warehouse_flow(flow)
        return dict(verdict.model_dump(mode="json"))

    @mcp.tool(annotations={"readOnlyHint": True})
    def logistics_verify_expedition_manifest(
        manifest: ExpeditionManifestInput,
    ) -> dict[str, Any]:
        """Verify Expedition Z3 invariants LOG-EXP-01..04 and DuckDB metrics."""
        verdict = verify_expedition_manifest(manifest)
        return dict(verdict.model_dump(mode="json"))

    @mcp.tool(annotations={"readOnlyHint": True})
    def logistics_verify_scm_plan(
        plan: ScmPlanInput,
    ) -> dict[str, Any]:
        """Verify SCM Z3 invariants LOG-SCM-01..04 and DuckDB metrics."""
        verdict = verify_scm_plan(plan)
        return dict(verdict.model_dump(mode="json"))

    return mcp


def run_offline_demo(db_path: str = ":memory:") -> dict[str, Any]:
    """Run deterministic offline 3-node SAT and UNSAT verification demo."""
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
        ASNLine(sku_id="SKU-TSHIRT-01", expected_qty=2, lot_code="LOT-DEMO-1"),
    )
    recv_lines = (
        ReceivingLogLine(
            line_id="REC-DEMO-01",
            raw_description="Knitted Cotton T-Shirt",
            scanned_qty=2,
            scanned_sku_hint="SKU-TSHIRT-01",
        ),
    )
    dry_bins = (
        WarehouseBin(
            bin_id="BIN-DRY-A1",
            aisle=1,
            bay=1,
            temp_zone=TempZone.DRY,
            max_weight_kg=100.0,
            max_volume_cm3=500_000.0,
            allow_fragile=True,
        ),
    )
    valid_product = CustomsProductInput(
        line_id="CUS-DEMO-01",
        sku_id="SKU-TSHIRT-01",
        raw_description="Knitted cotton jersey T-shirt 100% cotton",
        origin_country="CZ",
        destination_country="DE",
        quantity=2,
        unit_value=Money(amount=Decimal("25.00"), currency="EUR"),
        net_weight_kg=Decimal("0.40"),
    )
    invalid_product = CustomsProductInput(
        line_id="CUS-BAD-01",
        sku_id="SKU-TSHIRT-01",
        raw_description="Knitted cotton jersey T-shirt 60% cotton 20% wool",
        origin_country="CZ",
        destination_country="DE",
        quantity=2,
        unit_value=Money(amount=Decimal("25.00"), currency="EUR"),
        net_weight_kg=Decimal("0.40"),
        attributes={"fiber_composition": "cotton:60,wool:20"},
    )
    sat_input = EndToEndOrderInput(
        order_id="ORD-DEMO-SAT",
        sku_catalog=sku_catalog,
        asn_lines=asn_lines,
        receiving_lines=recv_lines,
        warehouse_bins=dry_bins,
        customs_products=(valid_product,),
        routing_request=ShipmentRoutingRequest(
            order_id="ORD-DEMO-SAT",
            origin_hub="HUB-PRG",
            destination_country="DE",
            parcel_weight_kg=0.8,
            requires_cod=True,
            is_return=False,
            max_budget_eur=Decimal("25.00"),
            max_sla_hours=24,
        ),
    )
    unsat_input = EndToEndOrderInput(
        order_id="ORD-DEMO-UNSAT",
        sku_catalog=sku_catalog,
        asn_lines=asn_lines,
        receiving_lines=recv_lines,
        warehouse_bins=dry_bins,
        customs_products=(invalid_product,),
        routing_request=ShipmentRoutingRequest(
            order_id="ORD-DEMO-UNSAT",
            origin_hub="HUB-PRG",
            destination_country="DE",
            parcel_weight_kg=0.8,
            requires_cod=False,
            is_return=False,
            max_budget_eur=Decimal("25.00"),
            max_sla_hours=24,
        ),
    )

    with DuckDBAuditStore(db_path) as store:
        sat_report = run_end_to_end_order_pipeline(sat_input, audit_store=store)
        unsat_report = run_end_to_end_order_pipeline(unsat_input, audit_store=store)
        audit_rows = len(store.list_all())

    unsat_core: list[str] = []
    if unsat_report.customs_report is not None:
        unsat_core = list(unsat_report.customs_report.verdict.unsat_core)

    return {
        "mode": "offline_demo",
        "sat_order": {
            "order_id": sat_report.order_id,
            "completed": sat_report.completed,
            "final_state": sat_report.final_state.value,
            "selected_pudo": (
                sat_report.route_verdict.selected_pudo_id
                if sat_report.route_verdict is not None
                else None
            ),
            "route_cost_eur": (
                str(sat_report.route_verdict.total_cost_eur)
                if sat_report.route_verdict is not None
                else None
            ),
        },
        "unsat_counterexample": {
            "order_id": unsat_report.order_id,
            "completed": unsat_report.completed,
            "halted_stage": unsat_report.halted_stage,
            "final_state": unsat_report.final_state.value,
            "unsat_core": unsat_core,
        },
        "duckdb_audit_rows": audit_rows,
    }


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entrypoint launching the FastMCP server or offline verification demo."""
    parser = argparse.ArgumentParser(
        prog="logistics-ops-mcp",
        description="Run logistics-ops FastMCP stdio server or offline demo.",
    )
    parser.add_argument(
        "--db-path",
        default=os.getenv("LOGISTICS_OPS_AUDIT_DB", ":memory:"),
        help="DuckDB audit store file path or ':memory:'.",
    )
    parser.add_argument(
        "--name",
        default="logistics-ops",
        help="FastMCP server display name.",
    )
    parser.add_argument(
        "--offline-demo",
        action="store_true",
        help="Run deterministic offline 3-node SAT/UNSAT demo without Ollama.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.offline_demo:
        summary = run_offline_demo(db_path=args.db_path)
        print(json.dumps(summary, indent=2))
        return

    store = DuckDBAuditStore(args.db_path)
    try:
        server = create_mcp_server(audit_store=store, name=args.name)
        server.run(transport="stdio", show_banner=False)
    finally:
        store.close()


if __name__ == "__main__":
    main()
