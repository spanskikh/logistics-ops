"""Zero-CDN Starlette ASGI UI for FEAT-035 B2C Expedition & PVZ."""

from __future__ import annotations

import html
import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from logistics_ops.expedition_workflow import (
    CARRIER_SUBSTATES,
    ExpeditionWorkflowSpec,
    build_default_expedition_spec,
    compile_expedition_mermaid,
    verify_cod_settlement_z3,
    verify_expedition_workflow_z3,
)

_INLINE_CSS = (
    "body{font-family:system-ui,sans-serif;margin:1.5rem;color:#111;}"
    "table{border-collapse:collapse;width:100%;margin:1rem 0;}"
    "th,td{border:1px solid #ccc;padding:0.4rem 0.6rem;text-align:left;}"
    "th{background:#f4f4f4;}pre{background:#f8f8f8;padding:0.8rem;}"
)

_RETURN_STATUSES: frozenset[str] = frozenset(
    {"customer_return", "carrier_pickup", "returned"}
)


@dataclass
class _ExpeditionRuntime:
    """In-memory runtime state scoped to one Starlette app instance."""

    spec: ExpeditionWorkflowSpec
    current_state: str
    report_db_path: Path | None
    carrier_substate: str = "manifested"
    history: list[dict[str, Any]] = field(default_factory=list)
    idempotency: dict[str, tuple[str, dict[str, Any]]] = field(
        default_factory=dict
    )


def _render_html(title: str, body_html: str) -> HTMLResponse:
    """Render a self-contained HTML5 page with zero external assets."""
    safe_title = html.escape(title)
    doc = (
        "<!DOCTYPE html>"
        '<html lang="en">'
        "<head>"
        '<meta charset="utf-8">'
        f"<title>{safe_title}</title>"
        f"<style>{_INLINE_CSS}</style>"
        "</head>"
        f"<body><h1>{safe_title}</h1>{body_html}</body>"
        "</html>"
    )
    return HTMLResponse(content=doc, status_code=200)


def _query_duckdb_rows(db_path: Path) -> list[dict[str, Any]]:
    """Read expedition parcel ledger from DuckDB using read_only=True."""
    import duckdb

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        cursor = con.execute(
            "SELECT parcel_barcode, order_id, status, carrier_substate, "
            "priority, pvz_id, shelf_location, cod_amount_cents, "
            "cod_collected_cents, sla_deadline_hours, elapsed_hours, "
            "clerk_id FROM expedition_parcel_ledger"
        )
        raw_rows = cursor.fetchall()
    finally:
        con.close()

    rows: list[dict[str, Any]] = []
    for row in raw_rows:
        rows.append(
            {
                "parcel_barcode": str(row[0]),
                "order_id": str(row[1]),
                "status": str(row[2]),
                "carrier_substate": str(row[3]),
                "priority": str(row[4]),
                "pvz_id": str(row[5]),
                "shelf_location": str(row[6]),
                "cod_amount_cents": int(row[7]),
                "cod_collected_cents": int(row[8]),
                "sla_deadline_hours": int(row[9]),
                "elapsed_hours": int(row[10]),
                "clerk_id": str(row[11]),
            }
        )
    return rows


def _fallback_rows(runtime: _ExpeditionRuntime) -> list[dict[str, Any]]:
    """Build in-memory parcel rows without touching the filesystem."""
    return [
        {
            "parcel_barcode": p.parcel_barcode,
            "order_id": p.order_id,
            "status": runtime.current_state,
            "carrier_substate": p.carrier_substate,
            "priority": p.priority,
            "pvz_id": p.pvz_id,
            "shelf_location": p.pallet_or_shelf_location,
            "cod_amount_cents": p.cod_amount_cents,
            "cod_collected_cents": p.cod_collected_cents,
            "sla_deadline_hours": p.sla_deadline_hours,
            "elapsed_hours": p.elapsed_hours,
            "clerk_id": p.clerk_id,
        }
        for p in runtime.spec.parcels
    ]


def _build_expedition_report(runtime: _ExpeditionRuntime) -> dict[str, Any]:
    """Aggregate read-only expedition and PVZ metrics from DuckDB or spec."""
    db_path = runtime.report_db_path
    if db_path is not None and db_path.is_file():
        rows = _query_duckdb_rows(db_path)
        source = "duckdb"
    else:
        rows = _fallback_rows(runtime)
        source = "in_memory_fallback"

    by_status: dict[str, int] = defaultdict(int)
    by_priority: dict[str, int] = defaultdict(int)
    by_pvz: dict[str, int] = defaultdict(int)
    sla_breach_count = 0
    cod_expected_cents = 0
    cod_collected_cents = 0
    cod_variance_cents = 0
    returned_count = 0

    for row in rows:
        status = str(row["status"])
        by_status[status] += 1
        by_priority[str(row["priority"])] += 1
        by_pvz[str(row["pvz_id"])] += 1
        if int(row["elapsed_hours"]) > int(row["sla_deadline_hours"]):
            sla_breach_count += 1
        if status == "delivered":
            exp_cod = int(row["cod_amount_cents"])
            col_cod = int(row["cod_collected_cents"])
            cod_expected_cents += exp_cod
            cod_collected_cents += col_cod
            cod_variance_cents += abs(exp_cod - col_cod)
        if status in _RETURN_STATUSES:
            returned_count += 1

    total_parcels = len(rows)
    return_rate_pct = (
        round(100.0 * returned_count / total_parcels, 2)
        if total_parcels > 0
        else 0.0
    )

    return {
        "read_only_db": True,
        "db_source": source,
        "total_parcels": total_parcels,
        "by_status": dict(by_status),
        "by_priority": dict(by_priority),
        "by_pvz": dict(by_pvz),
        "sla_breach_count": sla_breach_count,
        "cod_expected_cents": cod_expected_cents,
        "cod_collected_cents": cod_collected_cents,
        "cod_variance_cents": cod_variance_cents,
        "return_rate_pct": return_rate_pct,
    }


def _payload_fingerprint(payload: dict[str, Any]) -> str:
    """Compute canonical fingerprint excluding idempotency_key."""
    canonical = {
        "role": payload.get("role"),
        "transition_id": payload.get("transition_id"),
        "parcel_barcode": payload.get("parcel_barcode"),
        "carrier_substate": payload.get("carrier_substate"),
        "shelf_location": payload.get("shelf_location"),
        "clerk_id": payload.get("clerk_id"),
        "cod_collected_cents": payload.get("cod_collected_cents"),
        "pickup_timestamp_utc": payload.get("pickup_timestamp_utc"),
        "return_reason": payload.get("return_reason"),
    }
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"))


def create_expedition_app(
    spec: ExpeditionWorkflowSpec | None = None,
    report_db_path: Path | str | None = None,
) -> Starlette:
    """Create a zero-CDN Starlette ASGI app for Expedition & PVZ UI."""
    resolved_spec = (
        spec if spec is not None else build_default_expedition_spec()
    )
    resolved_db = Path(report_db_path) if report_db_path is not None else None
    runtime = _ExpeditionRuntime(
        spec=resolved_spec,
        current_state=resolved_spec.initial_state,
        report_db_path=resolved_db,
    )
    role_map = {r.id: r for r in resolved_spec.roles}
    tx_map = {t.id: t for t in resolved_spec.transitions}
    parcel_map = {p.parcel_barcode: p for p in resolved_spec.parcels}

    async def health(request: Request) -> Response:
        """Return expedition health, current state, and transition count."""
        del request
        return JSONResponse(
            {
                "status": "ok",
                "workflow_id": runtime.spec.workflow_id,
                "current_state": runtime.current_state,
                "carrier_substate": runtime.carrier_substate,
                "state_count": len(runtime.spec.states),
                "history_count": len(runtime.history),
            }
        )

    async def actions(request: Request) -> Response:
        """List transitions permitted for a role from the current state."""
        role = request.query_params.get("role", "").strip()
        if not role:
            return JSONResponse(
                {
                    "error": "MISSING_ROLE",
                    "detail": "Query parameter 'role' is required.",
                },
                status_code=400,
            )
        role_obj = role_map.get(role)
        if role_obj is None:
            return JSONResponse(
                {
                    "error": "UNKNOWN_ROLE",
                    "detail": f"Unknown role: {role}",
                },
                status_code=400,
            )

        allowed: list[dict[str, Any]] = []
        if not role_obj.read_only:
            for tx in runtime.spec.transitions:
                if (
                    tx.source == runtime.current_state
                    and role in tx.allowed_roles
                ):
                    allowed.append(
                        {
                            "transition_id": tx.id,
                            "action": tx.action,
                            "target": tx.target,
                            "requires_barcode": tx.requires_barcode,
                            "requires_cod_settlement": (
                                tx.requires_cod_settlement
                            ),
                        }
                    )
        return JSONResponse(
            {
                "role": role,
                "current_state": runtime.current_state,
                "allowed_actions": allowed,
            }
        )

    async def transition(request: Request) -> Response:
        """Execute a Z3-guarded, idempotent expedition state transition."""
        try:
            body: Any = await request.json()
        except Exception:
            return JSONResponse(
                {"error": "INVALID_JSON", "detail": "Expected JSON body."},
                status_code=400,
            )
        if not isinstance(body, dict):
            return JSONResponse(
                {"error": "INVALID_BODY", "detail": "Expected JSON object."},
                status_code=400,
            )

        role = body.get("role")
        tx_id = body.get("transition_id")
        if not isinstance(role, str) or not isinstance(tx_id, str):
            return JSONResponse(
                {
                    "error": "INVALID_REQUEST",
                    "detail": "Fields 'role' and 'transition_id' required.",
                },
                status_code=400,
            )

        idem_key = body.get("idempotency_key")
        fingerprint = _payload_fingerprint(body)
        if isinstance(idem_key, str) and idem_key:
            cached = runtime.idempotency.get(idem_key)
            if cached is not None:
                prev_fp, prev_resp = cached
                if prev_fp == fingerprint:
                    replay_body = dict(prev_resp)
                    replay_body["idempotent_replay"] = True
                    return JSONResponse(replay_body, status_code=200)
                return JSONResponse(
                    {
                        "error": "IDEMPOTENCY_CONFLICT",
                        "idempotency_key": idem_key,
                        "detail": "Key reused with different payload.",
                    },
                    status_code=409,
                )

        rbac_verdict = verify_expedition_workflow_z3(
            runtime.spec,
            role=role,
            transition_id=tx_id,
        )
        if not rbac_verdict.sat:
            return JSONResponse(
                {
                    "error": "FORBIDDEN",
                    "role": role,
                    "transition_id": tx_id,
                    "current_state": runtime.current_state,
                    "unsat_cores": rbac_verdict.unsat_cores,
                    "violations": rbac_verdict.violations,
                },
                status_code=403,
            )

        tx = tx_map[tx_id]
        if tx.source != runtime.current_state:
            return JSONResponse(
                {
                    "error": "INVALID_STATE_TRANSITION",
                    "current_state": runtime.current_state,
                    "expected_source": tx.source,
                    "unsat_cores": [["exp_state_mismatch"]],
                },
                status_code=409,
            )

        parcel_barcode = body.get("parcel_barcode")
        parcel = (
            parcel_map.get(parcel_barcode)
            if isinstance(parcel_barcode, str)
            else None
        )
        if tx.requires_barcode:
            if not isinstance(parcel_barcode, str) or not parcel_barcode:
                return JSONResponse(
                    {
                        "error": "MISSING_PARCEL_BARCODE",
                        "unsat_cores": [["exp_barcode_required"]],
                    },
                    status_code=422,
                )
            if parcel is None:
                return JSONResponse(
                    {
                        "error": "UNKNOWN_PARCEL_BARCODE",
                        "parcel_barcode": parcel_barcode,
                        "unsat_cores": [["exp_unknown_barcode"]],
                    },
                    status_code=422,
                )

        carrier_substate = body.get("carrier_substate")
        if carrier_substate is not None:
            if (
                not isinstance(carrier_substate, str)
                or carrier_substate not in CARRIER_SUBSTATES
            ):
                return JSONResponse(
                    {
                        "error": "INVALID_CARRIER_SUBSTATE",
                        "carrier_substate": carrier_substate,
                        "unsat_cores": [["exp_invalid_carrier_substate"]],
                    },
                    status_code=422,
                )

        cod_collected_val = body.get("cod_collected_cents")
        resolved_cod_collected: int | None = None
        if tx.requires_cod_settlement and parcel is not None:
            if cod_collected_val is None and parcel.cod_amount_cents == 0:
                cod_collected_val = 0
            if isinstance(cod_collected_val, bool) or not isinstance(
                cod_collected_val, int
            ):
                return JSONResponse(
                    {
                        "error": "COD_SETTLEMENT_FAILED",
                        "parcel_barcode": parcel.parcel_barcode,
                        "expected_cod_cents": parcel.cod_amount_cents,
                        "current_state": runtime.current_state,
                        "unsat_cores": [["exp_inv_04_missing_cod_collected"]],
                        "violations": [
                            "EXP-INV-04: integer cod_collected_cents required"
                        ],
                    },
                    status_code=422,
                )
            cod_verdict = verify_cod_settlement_z3(
                parcel,
                collected_cents=cod_collected_val,
            )
            if not cod_verdict.sat:
                return JSONResponse(
                    {
                        "error": "COD_SETTLEMENT_FAILED",
                        "parcel_barcode": parcel.parcel_barcode,
                        "expected_cod_cents": cod_verdict.expected_cod_cents,
                        "collected_cod_cents": (
                            cod_verdict.collected_cod_cents
                        ),
                        "variance_cents": cod_verdict.variance_cents,
                        "current_state": runtime.current_state,
                        "unsat_cores": cod_verdict.unsat_cores,
                        "violations": cod_verdict.violations,
                    },
                    status_code=422,
                )
            resolved_cod_collected = cod_collected_val

        previous_state = runtime.current_state
        runtime.current_state = tx.target
        if isinstance(carrier_substate, str):
            runtime.carrier_substate = carrier_substate

        clerk_id = body.get("clerk_id")
        shelf_location = body.get("shelf_location")
        pickup_ts = body.get("pickup_timestamp_utc")
        return_reason = body.get("return_reason")

        runtime.history.append(
            {
                "role": role,
                "transition_id": tx.id,
                "from_state": previous_state,
                "to_state": runtime.current_state,
                "parcel_barcode": parcel_barcode,
                "carrier_substate": runtime.carrier_substate,
                "clerk_id": clerk_id,
            }
        )

        resp_body: dict[str, Any] = {
            "ok": True,
            "previous_state": previous_state,
            "current_state": runtime.current_state,
            "transition_id": tx.id,
            "role": role,
            "parcel_barcode": parcel_barcode,
            "carrier_substate": runtime.carrier_substate,
            "shelf_location": shelf_location,
            "clerk_id": clerk_id,
            "pickup_timestamp_utc": pickup_ts,
            "return_reason": return_reason,
            "cod_collected_cents": resolved_cod_collected,
            "history_count": len(runtime.history),
            "idempotent_replay": False,
            "unsat_cores": [],
            "violations": [],
        }
        if isinstance(idem_key, str) and idem_key:
            runtime.idempotency[idem_key] = (fingerprint, dict(resp_body))
        return JSONResponse(resp_body, status_code=200)

    async def rbac_matrix(request: Request) -> Response:
        """Return RBAC role-to-transition matrix as JSON or zero-CDN HTML."""
        matrix: dict[str, dict[str, bool]] = {}
        for role_obj in runtime.spec.roles:
            row_map: dict[str, bool] = {}
            for tx in runtime.spec.transitions:
                permitted = (
                    not role_obj.read_only
                    and role_obj.id in tx.allowed_roles
                )
                row_map[tx.id] = permitted
            matrix[role_obj.id] = row_map

        if request.query_params.get("format") == "html":
            headers = "".join(
                f"<th>{html.escape(r.id)}</th>" for r in runtime.spec.roles
            )
            rows_html: list[str] = []
            for tx in runtime.spec.transitions:
                cells = "".join(
                    "<td>YES</td>" if matrix[r.id][tx.id] else "<td>NO</td>"
                    for r in runtime.spec.roles
                )
                rows_html.append(
                    f"<tr><td>{html.escape(tx.id)}</td>"
                    f"<td>{html.escape(tx.source)}</td>"
                    f"<td>{html.escape(tx.target)}</td>{cells}</tr>"
                )
            mmd = html.escape(compile_expedition_mermaid(runtime.spec))
            table = (
                "<table><thead><tr>"
                f"<th>Transition</th><th>From</th><th>To</th>{headers}"
                "</tr></thead>"
                f"<tbody>{''.join(rows_html)}</tbody></table>"
                f"<h2>Workflow Mermaid</h2><pre>{mmd}</pre>"
            )
            return _render_html("Expedition & PVZ RBAC Matrix", table)

        return JSONResponse(
            {
                "roles": [
                    r.model_dump(mode="json") for r in runtime.spec.roles
                ],
                "transitions": [
                    t.model_dump(mode="json")
                    for t in runtime.spec.transitions
                ],
                "matrix": matrix,
            }
        )

    async def master_data(request: Request) -> Response:
        """Expose strict read-only parcel manifests and PVZ master data."""
        payload = {
            "read_only": True,
            "carrier_substates": list(CARRIER_SUBSTATES),
            "parcels": [
                p.model_dump(mode="json") for p in runtime.spec.parcels
            ],
            "master_data": [
                m.model_dump(mode="json") for m in runtime.spec.master_data
            ],
        }
        if request.query_params.get("format") == "html":
            parcel_rows = "".join(
                f"<tr><td>{html.escape(p.parcel_barcode)}</td>"
                f"<td>{html.escape(p.order_id)}</td>"
                f"<td>{html.escape(p.priority)}</td>"
                f"<td>{html.escape(p.pvz_id)}</td>"
                f"<td>{p.cod_amount_cents}</td></tr>"
                for p in runtime.spec.parcels
            )
            pvz_rows = "".join(
                f"<tr><td>{html.escape(m.pvz_id)}</td>"
                f"<td>{html.escape(m.name)}</td>"
                f"<td>{html.escape(m.city)}</td>"
                f"<td>{html.escape(m.carrier_code)}</td></tr>"
                for m in runtime.spec.master_data
            )
            body = (
                "<h2>Parcels</h2>"
                "<table><thead><tr>"
                "<th>Barcode</th><th>Order</th><th>Priority</th>"
                "<th>PVZ</th><th>COD (cents)</th>"
                f"</tr></thead><tbody>{parcel_rows}</tbody></table>"
                "<h2>PVZ Master Data</h2>"
                "<table><thead><tr>"
                "<th>PVZ ID</th><th>Name</th><th>City</th><th>Carrier</th>"
                f"</tr></thead><tbody>{pvz_rows}</tbody></table>"
            )
            return _render_html("Expedition & PVZ Master Data", body)
        return JSONResponse(payload)

    async def expedition_reports(request: Request) -> Response:
        """Expose strict read-only expedition/PVZ report from DuckDB."""
        report = _build_expedition_report(runtime)
        if request.query_params.get("format") == "html":
            status_rows = "".join(
                f"<tr><td>{html.escape(k)}</td><td>{v}</td></tr>"
                for k, v in sorted(report["by_status"].items())
            )
            pvz_rows = "".join(
                f"<tr><td>{html.escape(k)}</td><td>{v}</td></tr>"
                for k, v in sorted(report["by_pvz"].items())
            )
            body = (
                "<h2>Parcels by Status</h2>"
                "<table><thead><tr><th>Status</th><th>Count</th>"
                f"</tr></thead><tbody>{status_rows}</tbody></table>"
                "<h2>Parcels by PVZ</h2>"
                "<table><thead><tr><th>PVZ</th><th>Count</th>"
                f"</tr></thead><tbody>{pvz_rows}</tbody></table>"
                "<h2>SLA &amp; COD Summary</h2>"
                f"<p>SLA Breaches: {report['sla_breach_count']}</p>"
                f"<p>COD Variance (cents): {report['cod_variance_cents']}</p>"
                f"<p>Return Rate: {report['return_rate_pct']}%</p>"
            )
            return _render_html("Expedition & PVZ Read-Only Reports", body)
        return JSONResponse(report)

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/actions", actions, methods=["GET"]),
        Route("/transition", transition, methods=["POST"]),
        Route("/rbac-matrix", rbac_matrix, methods=["GET"]),
        Route("/master-data", master_data, methods=["GET"]),
        Route("/reports/expedition-pvz", expedition_reports, methods=["GET"]),
    ]
    return Starlette(debug=False, routes=routes)


__all__ = ["create_expedition_app"]
