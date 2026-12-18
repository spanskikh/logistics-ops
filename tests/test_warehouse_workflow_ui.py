"""Red-phase tests for FEAT-034 Warehouse Workflow & Starlette UI (CR-053)."""

from __future__ import annotations

import ast
import hashlib
import inspect
import re
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from starlette.testclient import TestClient

from logistics_ops import warehouse_ui, warehouse_workflow
from logistics_ops.warehouse_ui import create_warehouse_app
from logistics_ops.warehouse_workflow import (
    BARCODE_ENTITY_TYPES,
    WAREHOUSE_ROLES,
    WAREHOUSE_STATES,
    CategoryCapDecision,
    MhdCheckResult,
    SkuBarcodeBinding,
    WarehouseVerificationResult,
    WarehouseWorkflowSpec,
    build_default_warehouse_spec,
    compile_warehouse_mermaid,
    verify_category_capacity_z3,
    verify_mhd_expiry_z3,
    verify_warehouse_workflow_z3,
)

_EXTERNAL_CDN_RE = re.compile(r"(?:https?://|//cdn\.)", re.IGNORECASE)
_SHA256_HEADER_RE = re.compile(r"^%%\s+sha256:\s+[0-9a-f]{64}$")
_REF_DATE = date(2026, 12, 18)


def _sha256_file(path: Path) -> str:
    """Return hex SHA-256 digest of a file for read-only invariance checks.

    Args:
        path: Path to the file to hash.

    Returns:
        Lowercase 64-character SHA-256 hex digest.
    """
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _seed_warehouse_duckdb(db_path: Path) -> None:
    """Create a minimal warehouse DuckDB fixture for read-only report tests.

    Args:
        db_path: Destination path for the temporary DuckDB database.
    """
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "CREATE TABLE warehouse_sku_ledger ("
            "barcode VARCHAR, sku VARCHAR, status VARCHAR, "
            "category_id VARCHAR, supplier_id VARCHAR, shift_id VARCHAR, "
            "driver_id VARCHAR, quantity INTEGER, mhd_expiry_date DATE)"
        )
        con.executemany(
            "INSERT INTO warehouse_sku_ledger VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "PLT-0001",
                    "SKU-DAIRY-01",
                    "inbound_store",
                    "cat_dairy_milk",
                    "SUP-ALPHA",
                    "SHIFT-A",
                    "DRV-01",
                    40,
                    date(2026, 12, 22),
                ),
                (
                    "BIN-0002",
                    "SKU-DRY-02",
                    "autostore",
                    "cat_dry_pasta",
                    "SUP-BETA",
                    "SHIFT-B",
                    "DRV-02",
                    80,
                    date(2027, 6, 1),
                ),
            ],
        )
    finally:
        con.close()


@pytest.mark.ac("AC-01")
def test_default_warehouse_spec_states_roles_entities_and_mermaid() -> None:
    """Verify 9-state flow + problem_trolley, roles, entities, and Mermaid."""
    expected_states = {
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
    }
    assert set(WAREHOUSE_STATES) == expected_states
    assert set(BARCODE_ENTITY_TYPES) == {
        "pallet",
        "storage_bin",
        "order_tote",
        "vehicle_route",
    }
    assert set(WAREHOUSE_ROLES) == {
        "inbound_clerk",
        "qa_auditor",
        "buffer_picker",
        "purchaser",
    }

    spec = build_default_warehouse_spec()
    assert isinstance(spec, WarehouseWorkflowSpec)
    assert spec.initial_state == "inbound_gate"
    assert spec.terminal_states == ["delivered"]
    assert {st_obj.id for st_obj in spec.states} == expected_states
    assert {r.id for r in spec.roles} == set(WAREHOUSE_ROLES)
    tx_entities = {tx.entity_type for tx in spec.transitions}
    assert tx_entities == set(BARCODE_ENTITY_TYPES)

    mmd_first = compile_warehouse_mermaid(spec)
    mmd_second = compile_warehouse_mermaid(spec)
    assert mmd_first == mmd_second
    lines = mmd_first.splitlines()
    assert _SHA256_HEADER_RE.match(lines[0]) is not None
    assert "stateDiagram-v2" in lines
    assert "problem_trolley" in mmd_first
    assert all(len(line) <= 85 for line in lines)


@pytest.mark.ac("AC-01")
def test_category_tree_validation_and_1_to_1_barcode_leaf_rules() -> None:
    """Verify category tree rejects cycles, non-leaf bindings, and CDNs."""
    spec = build_default_warehouse_spec()
    raw = spec.model_dump(mode="python")

    # INVARIANT: extra fields must be rejected by Pydantic extra="forbid".
    bad_extra = dict(raw)
    bad_extra["rogue_flag"] = True
    with pytest.raises(ValidationError):
        WarehouseWorkflowSpec.model_validate(bad_extra)

    # INVARIANT: 1:1 barcode-to-leaf forbids duplicate barcodes.
    bad_dup = spec.model_dump(mode="python")
    bad_dup["barcode_bindings"].append(dict(bad_dup["barcode_bindings"][0]))
    with pytest.raises(ValidationError):
        WarehouseWorkflowSpec.model_validate(bad_dup)

    # INVARIANT: barcode must bind only to a leaf category node.
    non_leaf_ids = [c["id"] for c in raw["categories"] if not c["is_leaf"]]
    assert len(non_leaf_ids) >= 1
    bad_non_leaf = spec.model_dump(mode="python")
    bad_non_leaf["barcode_bindings"][0]["leaf_category_id"] = non_leaf_ids[0]
    with pytest.raises(ValidationError):
        WarehouseWorkflowSpec.model_validate(bad_non_leaf)

    # INVARIANT: category image_ref must never contain external CDN URLs.
    bad_cdn = spec.model_dump(mode="python")
    bad_cdn["categories"][0]["image_ref"] = "https://cdn.example.invalid/x.png"
    with pytest.raises(ValidationError):
        WarehouseWorkflowSpec.model_validate(bad_cdn)

    # INVARIANT: cyclic parent_id chains in category tree must fail closed.
    bad_cycle = spec.model_dump(mode="python")
    root_id = bad_cycle["categories"][0]["id"]
    bad_cycle["categories"][0]["parent_id"] = root_id
    with pytest.raises(ValidationError):
        WarehouseWorkflowSpec.model_validate(bad_cycle)


@pytest.mark.ac("AC-01")
def test_z3_category_capacity_cap_auto_rejects_excess_to_buffer() -> None:
    """Verify Z3 cap permits within-cap intake and routes excess to buffer."""
    spec = build_default_warehouse_spec()
    leaf = next(c for c in spec.categories if c.is_leaf)
    headroom = leaf.capacity_units - leaf.occupied_units
    assert headroom >= 1

    ok_decision = verify_category_capacity_z3(spec, leaf.id, headroom)
    assert isinstance(ok_decision, CategoryCapDecision)
    assert ok_decision.sat is True
    assert ok_decision.routed_state == "inbound_store"
    assert ok_decision.unsat_cores == []

    # INVARIANT: excess intake above Z3 cap auto-routes to buffer with core.
    over_decision = verify_category_capacity_z3(spec, leaf.id, headroom + 1)
    assert over_decision.sat is False
    assert over_decision.routed_state == "buffer"
    assert len(over_decision.unsat_cores) >= 1
    assert all(len(core) >= 1 for core in over_decision.unsat_cores)
    assert len(over_decision.violations) >= 1


@pytest.mark.ac("AC-01")
def test_z3_mhd_expiry_checks_and_risk_bands() -> None:
    """Verify Z3 MHD check rejects expired SKUs and classifies risk bands."""
    spec = build_default_warehouse_spec()
    leaf = next(c for c in spec.categories if c.is_leaf)

    fresh = SkuBarcodeBinding(
        barcode="TOTE-MHD-OK",
        sku="SKU-OK",
        leaf_category_id=leaf.id,
        entity_type="order_tote",
        mhd_expiry_date=date(2027, 3, 1),
        quantity=5,
    )
    fresh_res = verify_mhd_expiry_z3(fresh, reference_date=_REF_DATE)
    assert isinstance(fresh_res, MhdCheckResult)
    assert fresh_res.sat is True
    assert fresh_res.risk_band == "OK"
    assert fresh_res.unsat_cores == []

    critical = SkuBarcodeBinding(
        barcode="TOTE-MHD-CRIT",
        sku="SKU-CRIT",
        leaf_category_id=leaf.id,
        entity_type="order_tote",
        mhd_expiry_date=date(2026, 12, 21),
        quantity=2,
    )
    crit_res = verify_mhd_expiry_z3(critical, reference_date=_REF_DATE)
    assert crit_res.sat is True
    assert crit_res.risk_band == "CRITICAL"

    expired = SkuBarcodeBinding(
        barcode="TOTE-MHD-EXP",
        sku="SKU-EXP",
        leaf_category_id=leaf.id,
        entity_type="order_tote",
        mhd_expiry_date=date(2026, 12, 18),
        quantity=3,
    )
    exp_res = verify_mhd_expiry_z3(expired, reference_date=_REF_DATE)
    assert exp_res.sat is False
    assert exp_res.risk_band == "EXPIRED"
    assert len(exp_res.unsat_cores) >= 1
    assert len(exp_res.violations) >= 1


@pytest.mark.ac("AC-01")
def test_z3_bounded_reachability_terminal_and_rbac_invariants() -> None:
    """Verify Z3 bounded reachability, terminal lock, and RBAC sound checks."""
    spec = build_default_warehouse_spec()
    ok = verify_warehouse_workflow_z3(spec)
    assert isinstance(ok, WarehouseVerificationResult)
    assert ok.sat is True
    assert ok.unsat_cores == []

    # INVARIANT: shallow max_depth fails bounded reachability (WH-INV-01).
    too_shallow = verify_warehouse_workflow_z3(spec, max_depth=2)
    assert too_shallow.sat is False
    assert len(too_shallow.unsat_cores) >= 1
    assert len(too_shallow.violations) >= 1

    # INVARIANT: orphan state must fail reachability with unsat_core.
    raw_orphan = spec.model_dump(mode="python")
    raw_orphan["states"].append(
        {"id": "orphan_bay", "label": "Orphan Bay", "is_exception": False}
    )
    orphan_res = verify_warehouse_workflow_z3(
        WarehouseWorkflowSpec.model_validate(raw_orphan)
    )
    assert orphan_res.sat is False
    assert len(orphan_res.unsat_cores) >= 1

    # INVARIANT: outgoing edge from terminal delivered must fail WH-INV-03.
    raw_term = spec.model_dump(mode="python")
    raw_term["transitions"].append(
        {
            "id": "t_reopen_delivered",
            "source": "delivered",
            "target": "buffer",
            "action": "receive_pallet",
            "allowed_roles": ["inbound_clerk"],
            "entity_type": "pallet",
        }
    )
    term_res = verify_warehouse_workflow_z3(
        WarehouseWorkflowSpec.model_validate(raw_term)
    )
    assert term_res.sat is False
    assert len(term_res.unsat_cores) >= 1

    # INVARIANT: purchaser has read-only role and cannot execute transitions.
    denied = verify_warehouse_workflow_z3(
        spec,
        role="purchaser",
        transition_id="t_receive_to_buffer",
    )
    assert denied.sat is False
    assert len(denied.unsat_cores) >= 1


@pytest.mark.ac("AC-01")
@settings(max_examples=12, deadline=None)
@given(delta=st.integers(min_value=-5, max_value=25))
def test_hypothesis_category_capacity_boundary_soundness(delta: int) -> None:
    """Property: cap decision flips from inbound_store to buffer past cap."""
    spec = build_default_warehouse_spec()
    leaf = next(c for c in spec.categories if c.is_leaf)
    headroom = leaf.capacity_units - leaf.occupied_units
    requested = max(1, headroom + delta)

    decision = verify_category_capacity_z3(spec, leaf.id, requested)
    if requested <= headroom:
        assert decision.sat is True
        assert decision.routed_state == "inbound_store"
    else:
        assert decision.sat is False
        assert decision.routed_state == "buffer"
        assert len(decision.unsat_cores) >= 1


@pytest.mark.ac("AC-02")
def test_starlette_rbac_fail_closed_and_full_9_state_plus_trolley_flow() -> None:
    """Verify Starlette 403 fail-closed RBAC, 9-state flow, and trolley loop."""
    spec = build_default_warehouse_spec()
    app = create_warehouse_app(spec=spec, reference_date=_REF_DATE)
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["current_state"] == "inbound_gate"
    assert health.json()["state_count"] == 10

    assert client.get("/actions").status_code == 400
    purchaser_actions = client.get("/actions", params={"role": "purchaser"})
    assert purchaser_actions.status_code == 200
    assert purchaser_actions.json()["allowed_actions"] == []

    # INVARIANT: unauthorized transition returns 403 + unsat_cores, no mutate.
    denied = client.post(
        "/transition",
        json={"role": "purchaser", "transition_id": "t_receive_to_buffer"},
    )
    assert denied.status_code == 403
    denied_body = denied.json()
    assert denied_body["error"] == "FORBIDDEN"
    assert len(denied_body["unsat_cores"]) >= 1
    assert client.get("/health").json()["current_state"] == "inbound_gate"

    # Walk into inbound_store, trigger problem_trolley loop, return to buffer,
    # then complete the full 9-state chain to delivered.
    steps: list[tuple[str, str, str]] = [
        ("inbound_clerk", "t_receive_to_buffer", "buffer"),
        ("inbound_clerk", "t_buffer_to_inbound_store", "inbound_store"),
        ("qa_auditor", "t_flag_problem_inbound", "problem_trolley"),
        ("qa_auditor", "t_resolve_problem_to_buffer", "buffer"),
        ("buffer_picker", "t_buffer_to_inbound_store", "inbound_store"),
        ("buffer_picker", "t_inbound_store_to_autostore", "autostore"),
        ("buffer_picker", "t_autostore_to_outbound_store", "outbound_store"),
        ("buffer_picker", "t_outbound_store_to_belt", "belt"),
        ("buffer_picker", "t_belt_to_outbound_gate", "outbound_gate"),
        ("buffer_picker", "t_outbound_gate_to_route", "route"),
        ("buffer_picker", "t_route_to_delivered", "delivered"),
    ]
    for role, tx_id, expected_state in steps:
        resp = client.post(
            "/transition",
            json={"role": role, "transition_id": tx_id},
        )
        assert resp.status_code == 200, f"Failed {tx_id}: {resp.text}"
        assert resp.json()["current_state"] == expected_state


@pytest.mark.ac("AC-02")
def test_starlette_category_cap_reroute_and_mhd_expiry_rejection() -> None:
    """Verify UI auto-reroutes cap excess to buffer and rejects expired MHD."""
    spec = build_default_warehouse_spec()
    leaf = next(c for c in spec.categories if c.is_leaf)
    excess_units = (leaf.capacity_units - leaf.occupied_units) + 5

    raw = spec.model_dump(mode="python")
    raw["barcode_bindings"].append(
        {
            "barcode": "SKU-EXPIRED-999",
            "sku": "SKU-OLD-MILK",
            "leaf_category_id": leaf.id,
            "entity_type": "pallet",
            "mhd_expiry_date": "2026-12-01",
            "quantity": 1,
            "supplier_id": "SUP-ALPHA",
            "shift_id": "SHIFT-A",
            "driver_id": "DRV-01",
        }
    )
    custom_spec = WarehouseWorkflowSpec.model_validate(raw)
    client = TestClient(
        create_warehouse_app(spec=custom_spec, reference_date=_REF_DATE)
    )

    # INVARIANT: expired MHD barcode fails closed with 422 and unsat_cores.
    mhd_fail = client.post(
        "/transition",
        json={
            "role": "inbound_clerk",
            "transition_id": "t_receive_to_buffer",
            "barcode": "SKU-EXPIRED-999",
        },
    )
    assert mhd_fail.status_code == 422
    mhd_body = mhd_fail.json()
    assert mhd_body["error"] == "MHD_EXPIRED"
    assert len(mhd_body["unsat_cores"]) >= 1
    assert client.get("/health").json()["current_state"] == "inbound_gate"

    # Advance to buffer, then attempt over-cap putaway -> auto-reroute buffer.
    ok_buf = client.post(
        "/transition",
        json={"role": "inbound_clerk", "transition_id": "t_receive_to_buffer"},
    )
    assert ok_buf.status_code == 200
    rerouted = client.post(
        "/transition",
        json={
            "role": "inbound_clerk",
            "transition_id": "t_buffer_to_inbound_store",
            "category_id": leaf.id,
            "incoming_units": excess_units,
        },
    )
    assert rerouted.status_code == 200
    body = rerouted.json()
    assert body["current_state"] == "buffer"
    assert body["auto_rerouted_to_buffer"] is True
    assert len(body["unsat_cores"]) >= 1


@pytest.mark.ac("AC-02")
def test_idempotent_duplicate_transition_replay_and_conflict() -> None:
    """Verify duplicate transition replay is idempotent and conflict is 409."""
    client = TestClient(create_warehouse_app(reference_date=_REF_DATE))

    payload: dict[str, Any] = {
        "role": "inbound_clerk",
        "transition_id": "t_receive_to_buffer",
        "idempotency_key": "idem-wh-001",
    }
    first = client.post("/transition", json=payload)
    assert first.status_code == 200
    first_body = first.json()
    assert first_body["current_state"] == "buffer"
    assert first_body["history_count"] == 1
    assert first_body["idempotent_replay"] is False

    # INVARIANT: identical replay must not double-mutate state or history.
    replay = client.post("/transition", json=payload)
    assert replay.status_code == 200
    replay_body = replay.json()
    assert replay_body["current_state"] == "buffer"
    assert replay_body["history_count"] == 1
    assert replay_body["idempotent_replay"] is True

    # INVARIANT: reusing an idempotency key for a different action returns 409.
    conflict = client.post(
        "/transition",
        json={
            "role": "inbound_clerk",
            "transition_id": "t_buffer_to_inbound_store",
            "idempotency_key": "idem-wh-001",
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "IDEMPOTENCY_CONFLICT"
    assert client.get("/health").json()["current_state"] == "buffer"


@pytest.mark.ac("AC-02")
def test_zero_cdn_and_readonly_master_data_and_reports(tmp_path: Path) -> None:
    """Verify zero external CDN URLs and strict read-only master/report API."""
    db_file = tmp_path / "warehouse.duckdb"
    _seed_warehouse_duckdb(db_file)
    sha_before = _sha256_file(db_file)

    client = TestClient(
        create_warehouse_app(report_db_path=db_file, reference_date=_REF_DATE)
    )

    # Read-only enforcement: mutations on master-data & reports must be 405.
    assert client.post("/master-data", json={"id": "x"}).status_code == 405
    assert client.delete("/master-data").status_code == 405
    assert client.post("/reports/warehouse", json={}).status_code == 405

    md_resp = client.get("/master-data")
    assert md_resp.status_code == 200
    md_body = md_resp.json()
    assert len(md_body["categories"]) >= 2
    assert len(md_body["barcode_bindings"]) >= 1
    assert len(md_body["master_data"]) >= 1

    rep_resp = client.get("/reports/warehouse")
    assert rep_resp.status_code == 200
    rep_body = rep_resp.json()
    assert rep_body["read_only_db"] is True
    for key in (
        "by_status",
        "by_category",
        "by_supplier",
        "by_shift",
        "by_driver",
        "category_fill_rate_pct",
        "mhd_risk_counts",
        "overflow_or_stockout_forecast",
    ):
        assert key in rep_body, f"Missing warehouse report metric: {key}"

    # INVARIANT: read_only=True DuckDB query must not mutate file bytes.
    assert _sha256_file(db_file) == sha_before

    # INVARIANT: missing DuckDB path must not create a new DB file on disk.
    missing_db = tmp_path / "does_not_exist.duckdb"
    fallback_client = TestClient(
        create_warehouse_app(
            report_db_path=missing_db, reference_date=_REF_DATE
        )
    )
    assert fallback_client.get("/reports/warehouse").status_code == 200
    assert not missing_db.exists()

    endpoints: tuple[tuple[str, dict[str, str]], ...] = (
        ("/health", {}),
        ("/actions", {"role": "inbound_clerk"}),
        ("/rbac-matrix", {}),
        ("/rbac-matrix", {"format": "html"}),
        ("/master-data", {}),
        ("/master-data", {"format": "html"}),
        ("/reports/warehouse", {}),
        ("/reports/warehouse", {"format": "html"}),
    )
    for path, params in endpoints:
        resp = client.get(path, params=params)
        assert resp.status_code == 200
        assert _EXTERNAL_CDN_RE.search(resp.text) is None, f"CDN in {path}"


@pytest.mark.ac("AC-02")
def test_warehouse_ui_rss_under_250_mb_and_no_sandbox_init_imports() -> None:
    """Verify isolated Warehouse UI RSS < 250 MB and zero sandbox_init import."""
    for mod in (warehouse_workflow, warehouse_ui):
        source = Path(inspect.getsourcefile(mod) or "").read_text("utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("sandbox_init")
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("sandbox_init")

    probe_code = "\n".join(
        (
            "import pathlib, re, resource, sys",
            "from starlette.testclient import TestClient",
            "from logistics_ops.warehouse_ui import create_warehouse_app",
            "client = TestClient(create_warehouse_app())",
            "assert client.get('/health').status_code == 200",
            "assert client.get('/actions?role=inbound_clerk').status_code==200",
            "assert client.get('/rbac-matrix?format=html').status_code == 200",
            "assert client.get('/master-data?format=html').status_code == 200",
            "assert client.get('/reports/warehouse').status_code == 200",
            "proc_status = pathlib.Path('/proc/self/status')",
            "hwm_kb = None",
            "if proc_status.is_file():",
            "    txt = proc_status.read_text()",
            "    m = re.search(r'^VmHWM:\\s+(\\d+)\\s+kB$', txt, re.M)",
            "    hwm_kb = int(m.group(1)) if m else None",
            "if hwm_kb is not None:",
            "    rss_mb = hwm_kb / 1024.0",
            "else:",
            "    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss",
            "    div = (1024.0 ** 2) if sys.platform == 'darwin' else 1024.0",
            "    rss_mb = raw / div",
            "print(f'{rss_mb:.2f}')",
        )
    )
    # WORKAROUND: Linux fork() inherits parent ru_maxrss across execve();
    # reading /proc/self/status VmHWM isolates true child peak RSS.
    out = subprocess.check_output(
        [sys.executable, "-c", probe_code],
        text=True,
    )
    rss_mb = float(out.strip())
    assert 0.0 < rss_mb < 250.0, f"Warehouse UI RSS {rss_mb:.2f} MB >= 250 MB"
