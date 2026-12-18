"""Zero-CDN Starlette ASGI UI for FEAT-034 Warehouse Workflow."""

from __future__ import annotations

import html
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from logistics_ops.warehouse_workflow import (
    WarehouseWorkflowSpec,
    build_default_warehouse_spec,
    classify_mhd_risk_band,
    compile_warehouse_mermaid,
    verify_category_capacity_z3,
    verify_mhd_expiry_z3,
    verify_warehouse_workflow_z3,
)

_INLINE_CSS = (
    "body{font-family:system-ui,sans-serif;margin:1.5rem;color:#111;}"
    "table{border-collapse:collapse;width:100%;margin:1rem 0;}"
    "th,td{border:1px solid #ccc;padding:0.4rem 0.6rem;text-align:left;}"
    "th{background:#f4f4f4;}pre{background:#f8f8f8;padding:0.8rem;}"
)


@dataclass
class _WarehouseRuntime:
    """In-memory runtime state scoped to one Starlette app instance."""

    spec: WarehouseWorkflowSpec
    current_state: str
    report_db_path: Path | None
    reference_date: date | None
    history: list[dict[str, Any]] = field(default_factory=list)
    idempotency: dict[str, tuple[str, dict[str, Any]]] = field(
        default_factory=dict
    )

    def effective_date(self) -> date:
        """Return configured reference date or today's date."""
        return (
            self.reference_date
            if self.reference_date is not None
            else date.today()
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
    """Read warehouse ledger rows from DuckDB using read_only=True."""
    import duckdb

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        cursor = con.execute(
            "SELECT barcode, sku, status, category_id, supplier_id, "
            "shift_id, driver_id, quantity, mhd_expiry_date "
            "FROM warehouse_sku_ledger"
        )
        raw_rows = cursor.fetchall()
    finally:
        con.close()

    rows: list[dict[str, Any]] = []
    for row in raw_rows:
        expiry_val = row[8]
        if isinstance(expiry_val, str):
            expiry_date = date.fromisoformat(expiry_val)
        else:
            expiry_date = expiry_val
        rows.append(
            {
                "barcode": str(row[0]),
                "sku": str(row[1]),
                "status": str(row[2]),
                "category_id": str(row[3]),
                "supplier_id": str(row[4]),
                "shift_id": str(row[5]),
                "driver_id": str(row[6]),
                "quantity": int(row[7]),
                "mhd_expiry_date": expiry_date,
            }
        )
    return rows


def _fallback_rows(runtime: _WarehouseRuntime) -> list[dict[str, Any]]:
    """Build in-memory ledger rows without touching the filesystem."""
    return [
        {
            "barcode": b.barcode,
            "sku": b.sku,
            "status": runtime.current_state,
            "category_id": b.leaf_category_id,
            "supplier_id": b.supplier_id,
            "shift_id": b.shift_id,
            "driver_id": b.driver_id,
            "quantity": b.quantity,
            "mhd_expiry_date": b.mhd_expiry_date,
        }
        for b in runtime.spec.barcode_bindings
    ]


def _build_warehouse_report(runtime: _WarehouseRuntime) -> dict[str, Any]:
    """Aggregate read-only warehouse metrics from DuckDB or spec memory."""
    db_path = runtime.report_db_path
    if db_path is not None and db_path.is_file():
        rows = _query_duckdb_rows(db_path)
        source = "duckdb"
    else:
        rows = _fallback_rows(runtime)
        source = "in_memory_fallback"

    by_status: dict[str, int] = defaultdict(int)
    by_category: dict[str, int] = defaultdict(int)
    by_supplier: dict[str, int] = defaultdict(int)
    by_shift: dict[str, int] = defaultdict(int)
    by_driver: dict[str, int] = defaultdict(int)
    mhd_risk_counts: dict[str, int] = {
        "OK": 0,
        "WARNING": 0,
        "CRITICAL": 0,
        "EXPIRED": 0,
    }

    ref_date = runtime.effective_date()
    for row in rows:
        qty = int(row["quantity"])
        by_status[str(row["status"])] += qty
        by_category[str(row["category_id"])] += qty
        by_supplier[str(row["supplier_id"])] += qty
        by_shift[str(row["shift_id"])] += qty
        by_driver[str(row["driver_id"])] += qty
        exp: date = row["mhd_expiry_date"]
        band = classify_mhd_risk_band((exp - ref_date).days)
        mhd_risk_counts[band] += 1

    category_fill_rate_pct: dict[str, float] = {}
    forecast: list[dict[str, Any]] = []
    for cat in runtime.spec.categories:
        if not cat.is_leaf:
            continue
        cap = cat.capacity_units
        fill_pct = round(100.0 * cat.occupied_units / cap, 2) if cap else 0.0
        category_fill_rate_pct[cat.id] = fill_pct
        if fill_pct >= 85.0:
            risk_status = "OVERFLOW_RISK"
        elif fill_pct <= 15.0:
            risk_status = "STOCKOUT_RISK"
        else:
            risk_status = "NOMINAL"
        forecast.append(
            {
                "category_id": cat.id,
                "occupied_units": cat.occupied_units,
                "capacity_units": cap,
                "headroom_units": cap - cat.occupied_units,
                "fill_rate_pct": fill_pct,
                "status": risk_status,
            }
        )

    return {
        "read_only_db": True,
        "db_source": source,
        "reference_date": ref_date.isoformat(),
        "by_status": dict(by_status),
        "by_category": dict(by_category),
        "by_supplier": dict(by_supplier),
        "by_shift": dict(by_shift),
        "by_driver": dict(by_driver),
        "category_fill_rate_pct": category_fill_rate_pct,
        "mhd_risk_counts": mhd_risk_counts,
        "overflow_or_stockout_forecast": forecast,
    }


def _payload_fingerprint(payload: dict[str, Any]) -> str:
    """Compute canonical fingerprint excluding idempotency_key."""
    canonical = {
        "role": payload.get("role"),
        "transition_id": payload.get("transition_id"),
        "barcode": payload.get("barcode"),
        "category_id": payload.get("category_id"),
        "incoming_units": payload.get("incoming_units"),
    }
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"))


def create_warehouse_app(
    spec: WarehouseWorkflowSpec | None = None,
    report_db_path: Path | str | None = None,
    reference_date: date | None = None,
) -> Starlette:
    """Create a zero-CDN Starlette ASGI app for Warehouse Workflow UI."""
    resolved_spec = spec if spec is not None else build_default_warehouse_spec()
    resolved_db = Path(report_db_path) if report_db_path is not None else None
    runtime = _WarehouseRuntime(
        spec=resolved_spec,
        current_state=resolved_spec.initial_state,
        report_db_path=resolved_db,
        reference_date=reference_date,
    )
    role_map = {r.id: r for r in resolved_spec.roles}
    tx_map = {t.id: t for t in resolved_spec.transitions}
    binding_map = {b.barcode: b for b in resolved_spec.barcode_bindings}

    async def health(request: Request) -> Response:
        """Return workflow health, current state, and transition count."""
        del request
        return JSONResponse(
            {
                "status": "ok",
                "workflow_id": runtime.spec.workflow_id,
                "current_state": runtime.current_state,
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

        allowed: list[dict[str, str]] = []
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
                            "entity_type": tx.entity_type,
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
        """Execute a Z3-guarded, idempotent warehouse state transition."""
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

        rbac_verdict = verify_warehouse_workflow_z3(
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
                    "unsat_cores": [["wh_state_mismatch"]],
                },
                status_code=409,
            )

        barcode = body.get("barcode")
        if isinstance(barcode, str) and barcode:
            binding = binding_map.get(barcode)
            if binding is None:
                return JSONResponse(
                    {
                        "error": "UNKNOWN_BARCODE",
                        "barcode": barcode,
                        "unsat_cores": [["wh_inv_05_unknown_barcode"]],
                    },
                    status_code=422,
                )
            mhd_res = verify_mhd_expiry_z3(
                binding,
                reference_date=runtime.effective_date(),
            )
            if not mhd_res.sat:
                return JSONResponse(
                    {
                        "error": "MHD_EXPIRED",
                        "barcode": binding.barcode,
                        "sku": binding.sku,
                        "risk_band": mhd_res.risk_band,
                        "days_remaining": mhd_res.days_remaining,
                        "current_state": runtime.current_state,
                        "unsat_cores": mhd_res.unsat_cores,
                        "violations": mhd_res.violations,
                    },
                    status_code=422,
                )

        next_state = tx.target
        auto_rerouted = False
        unsat_cores: list[list[str]] = []
        violations: list[str] = []

        category_id = body.get("category_id")
        incoming_units = body.get("incoming_units")
        if isinstance(category_id, str) and isinstance(incoming_units, int):
            cap_decision = verify_category_capacity_z3(
                runtime.spec,
                category_id,
                incoming_units,
            )
            if not cap_decision.sat:
                next_state = cap_decision.routed_state
                auto_rerouted = True
                unsat_cores = cap_decision.unsat_cores
                violations = cap_decision.violations

        previous_state = runtime.current_state
        runtime.current_state = next_state
        runtime.history.append(
            {
                "role": role,
                "transition_id": tx.id,
                "from_state": previous_state,
                "to_state": next_state,
                "auto_rerouted_to_buffer": auto_rerouted,
            }
        )

        resp_body: dict[str, Any] = {
            "ok": True,
            "previous_state": previous_state,
            "current_state": runtime.current_state,
            "transition_id": tx.id,
            "role": role,
            "history_count": len(runtime.history),
            "idempotent_replay": False,
            "auto_rerouted_to_buffer": auto_rerouted,
            "unsat_cores": unsat_cores,
            "violations": violations,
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
            mmd = html.escape(compile_warehouse_mermaid(runtime.spec))
            table = (
                "<table><thead><tr>"
                f"<th>Transition</th><th>From</th><th>To</th>{headers}"
                "</tr></thead>"
                f"<tbody>{''.join(rows_html)}</tbody></table>"
                f"<h2>Workflow Mermaid</h2><pre>{mmd}</pre>"
            )
            return _render_html("Warehouse RBAC Matrix", table)

        return JSONResponse(
            {
                "roles": [
                    r.model_dump(mode="json") for r in runtime.spec.roles
                ],
                "transitions": [
                    t.model_dump(mode="json") for t in runtime.spec.transitions
                ],
                "matrix": matrix,
            }
        )

    async def master_data(request: Request) -> Response:
        """Expose strict read-only categories, bindings, and master data."""
        payload = {
            "read_only": True,
            "categories": [
                c.model_dump(mode="json") for c in runtime.spec.categories
            ],
            "barcode_bindings": [
                b.model_dump(mode="json")
                for b in runtime.spec.barcode_bindings
            ],
            "master_data": [
                m.model_dump(mode="json") for m in runtime.spec.master_data
            ],
        }
        if request.query_params.get("format") == "html":
            cat_rows = "".join(
                f"<tr><td>{html.escape(c.id)}</td>"
                f"<td>{html.escape(c.name)}</td>"
                f"<td>{c.occupied_units}/{c.capacity_units}</td></tr>"
                for c in runtime.spec.categories
            )
            sku_rows = "".join(
                f"<tr><td>{html.escape(b.barcode)}</td>"
                f"<td>{html.escape(b.sku)}</td>"
                f"<td>{html.escape(b.leaf_category_id)}</td>"
                f"<td>{b.mhd_expiry_date.isoformat()}</td></tr>"
                for b in runtime.spec.barcode_bindings
            )
            body = (
                "<h2>Categories</h2>"
                "<table><thead><tr>"
                "<th>ID</th><th>Name</th><th>Load</th>"
                f"</tr></thead><tbody>{cat_rows}</tbody></table>"
                "<h2>Barcode Bindings</h2>"
                "<table><thead><tr>"
                "<th>Barcode</th><th>SKU</th><th>Leaf</th><th>MHD</th>"
                f"</tr></thead><tbody>{sku_rows}</tbody></table>"
            )
            return _render_html("Warehouse Master Data", body)
        return JSONResponse(payload)

    async def warehouse_reports(request: Request) -> Response:
        """Expose strict read-only warehouse analytics from DuckDB or spec."""
        report = _build_warehouse_report(runtime)
        if request.query_params.get("format") == "html":
            fill_rows = "".join(
                f"<tr><td>{html.escape(str(item['category_id']))}</td>"
                f"<td>{item['fill_rate_pct']}%</td>"
                f"<td>{html.escape(str(item['status']))}</td></tr>"
                for item in report["overflow_or_stockout_forecast"]
            )
            risk_rows = "".join(
                f"<tr><td>{html.escape(band)}</td><td>{cnt}</td></tr>"
                for band, cnt in report["mhd_risk_counts"].items()
            )
            body = (
                "<h2>Category Fill &amp; Forecast</h2>"
                "<table><thead><tr>"
                "<th>Category</th><th>Fill Rate</th><th>Forecast</th>"
                f"</tr></thead><tbody>{fill_rows}</tbody></table>"
                "<h2>MHD Risk Counts</h2>"
                "<table><thead><tr><th>Band</th><th>Count</th>"
                f"</tr></thead><tbody>{risk_rows}</tbody></table>"
            )
            return _render_html("Warehouse Read-Only Reports", body)
        return JSONResponse(report)

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/actions", actions, methods=["GET"]),
        Route("/transition", transition, methods=["POST"]),
        Route("/rbac-matrix", rbac_matrix, methods=["GET"]),
        Route("/master-data", master_data, methods=["GET"]),
        Route("/reports/warehouse", warehouse_reports, methods=["GET"]),
    ]
    return Starlette(debug=False, routes=routes)


__all__ = ["create_warehouse_app"]
