"""Red-phase tests for FEAT-035 B2C Expedition & PVZ UI (CR-053 / AC-03)."""

from __future__ import annotations

import ast
import hashlib
import inspect
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import duckdb
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from starlette.testclient import TestClient

from logistics_ops import expedition_ui, expedition_workflow
from logistics_ops.expedition_ui import create_expedition_app
from logistics_ops.expedition_workflow import (
    CARRIER_SUBSTATES,
    EXPEDITION_ROLES,
    EXPEDITION_STATES,
    PARCEL_PRIORITIES,
    CodSettlementResult,
    ExpeditionVerificationResult,
    ExpeditionWorkflowSpec,
    ParcelManifestItem,
    ParcelRecord,
    build_default_expedition_spec,
    compile_expedition_mermaid,
    verify_cod_settlement_z3,
    verify_expedition_workflow_z3,
)

_EXTERNAL_CDN_RE = re.compile(r"(?:https?://|//cdn\.)", re.IGNORECASE)
_SHA256_HEADER_RE = re.compile(r"^%%\s+sha256:\s+[0-9a-f]{64}$")


def _sha256_file(path: Path) -> str:
    """Return hex SHA-256 digest of a file for read-only invariance checks.

    Args:
        path: Path to the file to hash.

    Returns:
        Lowercase 64-character SHA-256 hex digest.
    """
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _seed_expedition_duckdb(db_path: Path) -> None:
    """Create a minimal expedition DuckDB fixture for read-only reports.

    Args:
        db_path: Destination path for the temporary DuckDB database.
    """
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "CREATE TABLE expedition_parcel_ledger ("
            "parcel_barcode VARCHAR, order_id VARCHAR, status VARCHAR, "
            "carrier_substate VARCHAR, priority VARCHAR, pvz_id VARCHAR, "
            "shelf_location VARCHAR, cod_amount_cents INTEGER, "
            "cod_collected_cents INTEGER, sla_deadline_hours INTEGER, "
            "elapsed_hours INTEGER, clerk_id VARCHAR)"
        )
        con.executemany(
            "INSERT INTO expedition_parcel_ledger VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "PCL-1001",
                    "ORD-9001",
                    "delivered",
                    "out_for_pvz",
                    "express",
                    "PVZ-BER-01",
                    "SHELF-A1",
                    4500,
                    4500,
                    24,
                    18,
                    "CLK-07",
                ),
                (
                    "PCL-1002",
                    "ORD-9002",
                    "in_parcelshop",
                    "out_for_pvz",
                    "standard",
                    "PVZ-BER-01",
                    "SHELF-B3",
                    2900,
                    0,
                    48,
                    52,
                    "CLK-07",
                ),
                (
                    "PCL-1003",
                    "ORD-9003",
                    "returned",
                    "linehaul",
                    "same_day",
                    "PVZ-MUC-02",
                    "RET-BIN-1",
                    0,
                    0,
                    12,
                    10,
                    "CLK-12",
                ),
            ],
        )
    finally:
        con.close()


@pytest.mark.ac("AC-03")
def test_default_expedition_spec_8_states_roles_and_mermaid() -> None:
    """Verify 8-state B2C expedition flow, roles, substates, and Mermaid."""
    expected_states = {
        "warehouse_outbound",
        "transport_order",
        "in_transport",
        "in_parcelshop",
        "delivered",
        "customer_return",
        "carrier_pickup",
        "returned",
    }
    assert len(EXPEDITION_STATES) == 8
    assert set(EXPEDITION_STATES) == expected_states
    assert set(EXPEDITION_ROLES) == {
        "expedition_dispatcher",
        "integration_engineer",
        "pvz_clerk",
    }
    assert set(CARRIER_SUBSTATES) == {
        "manifested",
        "hub_sorted",
        "linehaul",
        "out_for_pvz",
    }
    assert set(PARCEL_PRIORITIES) == {"standard", "express", "same_day"}

    spec = build_default_expedition_spec()
    assert isinstance(spec, ExpeditionWorkflowSpec)
    assert spec.initial_state == "warehouse_outbound"
    assert set(spec.terminal_states) == {"delivered", "returned"}
    assert {s.id for s in spec.states} == expected_states
    assert {r.id for r in spec.roles} == set(EXPEDITION_ROLES)
    assert len(spec.parcels) >= 1
    for parcel in spec.parcels:
        assert len(parcel.items) >= 1
        assert parcel.cod_amount_cents >= 0
        assert parcel.pallet_or_shelf_location

    mmd_first = compile_expedition_mermaid(spec)
    mmd_second = compile_expedition_mermaid(spec)
    assert mmd_first == mmd_second
    lines = mmd_first.splitlines()
    assert _SHA256_HEADER_RE.match(lines[0]) is not None
    assert "stateDiagram-v2" in lines
    for state_id in expected_states:
        assert state_id in mmd_first
    assert all(len(line) <= 85 for line in lines)


@pytest.mark.ac("AC-03")
def test_expedition_spec_strict_validation_and_unique_barcodes() -> None:
    """Verify Pydantic extra=forbid, unique parcel barcodes, and COD bounds."""
    spec = build_default_expedition_spec()
    raw = spec.model_dump(mode="python")

    # INVARIANT: extra fields must be rejected by Pydantic extra="forbid".
    bad_extra = dict(raw)
    bad_extra["unexpected_field"] = True
    with pytest.raises(ValidationError):
        ExpeditionWorkflowSpec.model_validate(bad_extra)

    # INVARIANT: parcel barcodes must be unique across the manifest.
    bad_dup = spec.model_dump(mode="python")
    bad_dup["parcels"].append(dict(bad_dup["parcels"][0]))
    with pytest.raises(ValidationError):
        ExpeditionWorkflowSpec.model_validate(bad_dup)

    # INVARIANT: negative COD amounts must fail validation.
    with pytest.raises(ValidationError):
        ParcelRecord(
            parcel_barcode="PCL-NEG-01",
            order_id="ORD-NEG",
            priority="standard",
            cod_amount_cents=-100,
            cod_collected_cents=0,
            pallet_or_shelf_location="SHELF-Z1",
            pvz_id="PVZ-BER-01",
            sla_deadline_hours=24,
            elapsed_hours=1,
            items=[
                ParcelManifestItem(
                    sku="SKU-01",
                    description="Sample item",
                    quantity=1,
                    unit_value_eur=10.0,
                )
            ],
        )


@pytest.mark.ac("AC-03")
def test_z3_reachability_terminal_lock_rbac_and_cod_settlement() -> None:
    """Verify Z3 reachability, terminal lock, RBAC, and COD invariants."""
    spec = build_default_expedition_spec()
    ok = verify_expedition_workflow_z3(spec)
    assert isinstance(ok, ExpeditionVerificationResult)
    assert ok.sat is True
    assert ok.unsat_cores == []

    # INVARIANT: shallow max_depth fails bounded reachability (EXP-INV-01).
    too_shallow = verify_expedition_workflow_z3(spec, max_depth=2)
    assert too_shallow.sat is False
    assert len(too_shallow.unsat_cores) >= 1
    assert len(too_shallow.violations) >= 1

    # INVARIANT: orphan state must fail reachability with unsat_core.
    raw_orphan = spec.model_dump(mode="python")
    raw_orphan["states"].append(
        {
            "id": "lost_dock",
            "label": "Lost Dock",
            "is_return_branch": False,
        }
    )
    orphan_res = verify_expedition_workflow_z3(
        ExpeditionWorkflowSpec.model_validate(raw_orphan)
    )
    assert orphan_res.sat is False
    assert len(orphan_res.unsat_cores) >= 1

    # INVARIANT: outgoing edge from terminal delivered/returned fails lock.
    for term_state in ("delivered", "returned"):
        raw_term = spec.model_dump(mode="python")
        raw_term["transitions"].append(
            {
                "id": f"t_reopen_{term_state}",
                "source": term_state,
                "target": "in_parcelshop",
                "action": "reopen_parcel",
                "allowed_roles": ["pvz_clerk"],
                "requires_barcode": True,
                "requires_cod_settlement": False,
            }
        )
        term_res = verify_expedition_workflow_z3(
            ExpeditionWorkflowSpec.model_validate(raw_term)
        )
        assert term_res.sat is False
        assert len(term_res.unsat_cores) >= 1

    # INVARIANT: pvz_clerk cannot dispatch from warehouse_outbound.
    denied = verify_expedition_workflow_z3(
        spec,
        role="pvz_clerk",
        transition_id="t_outbound_to_transport_order",
    )
    assert denied.sat is False
    assert len(denied.unsat_cores) >= 1

    # INVARIANT: integration_engineer cannot complete PVZ pickup to delivered.
    denied_eng = verify_expedition_workflow_z3(
        spec,
        role="integration_engineer",
        transition_id="t_parcelshop_to_delivered",
    )
    assert denied_eng.sat is False
    assert len(denied_eng.unsat_cores) >= 1

    # INVARIANT: COD settlement requires exact match via Z3 QF_LIA.
    cod_parcel = next(p for p in spec.parcels if p.cod_amount_cents > 0)
    cod_ok = verify_cod_settlement_z3(
        cod_parcel, collected_cents=cod_parcel.cod_amount_cents
    )
    assert isinstance(cod_ok, CodSettlementResult)
    assert cod_ok.sat is True
    assert cod_ok.unsat_cores == []

    cod_short = verify_cod_settlement_z3(
        cod_parcel, collected_cents=cod_parcel.cod_amount_cents - 1
    )
    assert cod_short.sat is False
    assert len(cod_short.unsat_cores) >= 1
    assert len(cod_short.violations) >= 1


@pytest.mark.ac("AC-03")
@settings(max_examples=12, deadline=None)
@given(
    expected=st.integers(min_value=0, max_value=50000),
    delta=st.integers(min_value=-500, max_value=500),
)
def test_hypothesis_cod_settlement_exact_equality(
    expected: int, delta: int
) -> None:
    """Property: Z3 COD settlement is SAT iff collected == expected."""
    collected = max(0, expected + delta)
    parcel = ParcelRecord(
        parcel_barcode="PCL-HYP-01",
        order_id="ORD-HYP-01",
        priority="standard",
        cod_amount_cents=expected,
        cod_collected_cents=0,
        pallet_or_shelf_location="SHELF-H1",
        pvz_id="PVZ-HYP-01",
        sla_deadline_hours=24,
        elapsed_hours=4,
        items=[
            ParcelManifestItem(
                sku="SKU-HYP",
                description="Hypothesis item",
                quantity=1,
                unit_value_eur=25.0,
            )
        ],
    )
    res = verify_cod_settlement_z3(parcel, collected_cents=collected)
    if collected == expected:
        assert res.sat is True
        assert res.unsat_cores == []
    else:
        assert res.sat is False
        assert len(res.unsat_cores) >= 1


@pytest.mark.ac("AC-03")
def test_starlette_forward_delivery_cod_guard_and_rbac_fail_closed() -> None:
    """Verify forward parcel flow, COD guard, and 403 fail-closed RBAC."""
    spec = build_default_expedition_spec()
    cod_parcel = next(p for p in spec.parcels if p.cod_amount_cents > 0)
    client = TestClient(create_expedition_app(spec=spec))

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["current_state"] == "warehouse_outbound"
    assert health.json()["state_count"] == 8

    assert client.get("/actions").status_code == 400
    clerk_actions = client.get("/actions", params={"role": "pvz_clerk"})
    assert clerk_actions.status_code == 200
    assert clerk_actions.json()["allowed_actions"] == []

    # INVARIANT: unauthorized role fails closed with 403 and zero mutation.
    denied = client.post(
        "/transition",
        json={
            "role": "pvz_clerk",
            "transition_id": "t_outbound_to_transport_order",
            "parcel_barcode": cod_parcel.parcel_barcode,
        },
    )
    assert denied.status_code == 403
    denied_body = denied.json()
    assert denied_body["error"] == "FORBIDDEN"
    assert len(denied_body["unsat_cores"]) >= 1
    assert client.get("/health").json()["current_state"] == "warehouse_outbound"

    # Advance through carrier handoff to PVZ shelf scan.
    forward_steps: list[dict[str, Any]] = [
        {
            "role": "expedition_dispatcher",
            "transition_id": "t_outbound_to_transport_order",
            "parcel_barcode": cod_parcel.parcel_barcode,
        },
        {
            "role": "integration_engineer",
            "transition_id": "t_transport_order_to_in_transport",
            "parcel_barcode": cod_parcel.parcel_barcode,
            "carrier_substate": "linehaul",
        },
        {
            "role": "pvz_clerk",
            "transition_id": "t_in_transport_to_parcelshop",
            "parcel_barcode": cod_parcel.parcel_barcode,
            "shelf_location": "SHELF-PVZ-A1",
            "clerk_id": "CLK-01",
        },
    ]
    expected_states = ("transport_order", "in_transport", "in_parcelshop")
    for payload, exp_state in zip(forward_steps, expected_states, strict=True):
        resp = client.post("/transition", json=payload)
        assert resp.status_code == 200, f"Step failed: {resp.text}"
        assert resp.json()["current_state"] == exp_state

    # INVARIANT: shortfall COD at pickup fails closed (422) with zero mutation.
    short_cod = client.post(
        "/transition",
        json={
            "role": "pvz_clerk",
            "transition_id": "t_parcelshop_to_delivered",
            "parcel_barcode": cod_parcel.parcel_barcode,
            "cod_collected_cents": cod_parcel.cod_amount_cents - 10,
            "clerk_id": "CLK-01",
            "pickup_timestamp_utc": "2026-12-18T09:15:00Z",
        },
    )
    assert short_cod.status_code == 422
    short_body = short_cod.json()
    assert short_body["error"] == "COD_SETTLEMENT_FAILED"
    assert len(short_body["unsat_cores"]) >= 1
    assert client.get("/health").json()["current_state"] == "in_parcelshop"

    # Exact COD settlement + clerk_id + timestamp completes delivered state.
    delivered = client.post(
        "/transition",
        json={
            "role": "pvz_clerk",
            "transition_id": "t_parcelshop_to_delivered",
            "parcel_barcode": cod_parcel.parcel_barcode,
            "cod_collected_cents": cod_parcel.cod_amount_cents,
            "clerk_id": "CLK-01",
            "pickup_timestamp_utc": "2026-12-18T09:20:00Z",
        },
    )
    assert delivered.status_code == 200
    del_body = delivered.json()
    assert del_body["current_state"] == "delivered"
    assert del_body["clerk_id"] == "CLK-01"
    assert del_body["cod_collected_cents"] == cod_parcel.cod_amount_cents

    # INVARIANT: terminal delivered state exposes zero further actions.
    term_actions = client.get("/actions", params={"role": "pvz_clerk"})
    assert term_actions.status_code == 200
    assert term_actions.json()["allowed_actions"] == []


@pytest.mark.ac("AC-03")
def test_starlette_unclaimed_return_branch_to_terminal_returned() -> None:
    """Verify unclaimed/refused parcel return flow reaches terminal returned."""
    spec = build_default_expedition_spec()
    parcel = spec.parcels[0]
    client = TestClient(create_expedition_app(spec=spec))

    steps: list[tuple[dict[str, Any], str]] = [
        (
            {
                "role": "expedition_dispatcher",
                "transition_id": "t_outbound_to_transport_order",
                "parcel_barcode": parcel.parcel_barcode,
            },
            "transport_order",
        ),
        (
            {
                "role": "expedition_dispatcher",
                "transition_id": "t_transport_order_to_in_transport",
                "parcel_barcode": parcel.parcel_barcode,
                "carrier_substate": "out_for_pvz",
            },
            "in_transport",
        ),
        (
            {
                "role": "pvz_clerk",
                "transition_id": "t_in_transport_to_parcelshop",
                "parcel_barcode": parcel.parcel_barcode,
                "shelf_location": "SHELF-PVZ-R2",
                "clerk_id": "CLK-09",
            },
            "in_parcelshop",
        ),
        (
            {
                "role": "pvz_clerk",
                "transition_id": "t_parcelshop_to_customer_return",
                "parcel_barcode": parcel.parcel_barcode,
                "clerk_id": "CLK-09",
                "return_reason": "unclaimed_after_7d",
            },
            "customer_return",
        ),
        (
            {
                "role": "pvz_clerk",
                "transition_id": "t_customer_return_to_carrier_pickup",
                "parcel_barcode": parcel.parcel_barcode,
                "clerk_id": "CLK-09",
            },
            "carrier_pickup",
        ),
        (
            {
                "role": "expedition_dispatcher",
                "transition_id": "t_carrier_pickup_to_returned",
                "parcel_barcode": parcel.parcel_barcode,
            },
            "returned",
        ),
    ]
    for payload, expected_state in steps:
        resp = client.post("/transition", json=payload)
        assert resp.status_code == 200, f"Return step failed: {resp.text}"
        assert resp.json()["current_state"] == expected_state

    # INVARIANT: terminal returned state permits zero outgoing actions.
    for role in EXPEDITION_ROLES:
        acts = client.get("/actions", params={"role": role})
        assert acts.status_code == 200
        assert acts.json()["allowed_actions"] == []


@pytest.mark.ac("AC-03")
def test_idempotent_duplicate_transition_replay_and_409_conflict() -> None:
    """Verify duplicate transition replay is idempotent and conflict is 409."""
    spec = build_default_expedition_spec()
    parcel = spec.parcels[0]
    client = TestClient(create_expedition_app(spec=spec))

    payload: dict[str, Any] = {
        "role": "expedition_dispatcher",
        "transition_id": "t_outbound_to_transport_order",
        "parcel_barcode": parcel.parcel_barcode,
        "idempotency_key": "idem-exp-001",
    }
    first = client.post("/transition", json=payload)
    assert first.status_code == 200
    first_body = first.json()
    assert first_body["current_state"] == "transport_order"
    assert first_body["history_count"] == 1
    assert first_body["idempotent_replay"] is False

    # INVARIANT: identical replay must not double-mutate state or history.
    replay = client.post("/transition", json=payload)
    assert replay.status_code == 200
    replay_body = replay.json()
    assert replay_body["current_state"] == "transport_order"
    assert replay_body["history_count"] == 1
    assert replay_body["idempotent_replay"] is True

    # INVARIANT: reusing key with mismatched payload returns 409 conflict.
    conflict = client.post(
        "/transition",
        json={
            "role": "expedition_dispatcher",
            "transition_id": "t_transport_order_to_in_transport",
            "parcel_barcode": parcel.parcel_barcode,
            "idempotency_key": "idem-exp-001",
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "IDEMPOTENCY_CONFLICT"
    assert client.get("/health").json()["current_state"] == "transport_order"


@pytest.mark.ac("AC-03")
def test_zero_cdn_and_readonly_master_data_and_pvz_reports(
    tmp_path: Path,
) -> None:
    """Verify zero external CDN URLs and strict read-only master/PVZ report."""
    db_file = tmp_path / "expedition.duckdb"
    _seed_expedition_duckdb(db_file)
    sha_before = _sha256_file(db_file)

    client = TestClient(create_expedition_app(report_db_path=db_file))

    # INVARIANT: write verbs on master-data and reports must return 405.
    assert client.post("/master-data", json={"id": "x"}).status_code == 405
    assert client.delete("/master-data").status_code == 405
    assert client.post("/reports/expedition-pvz", json={}).status_code == 405
    assert client.delete("/reports/expedition-pvz").status_code == 405

    md_resp = client.get("/master-data")
    assert md_resp.status_code == 200
    md_body = md_resp.json()
    assert md_body["read_only"] is True
    assert len(md_body["parcels"]) >= 1
    assert len(md_body["master_data"]) >= 1

    rep_resp = client.get("/reports/expedition-pvz")
    assert rep_resp.status_code == 200
    rep_body = rep_resp.json()
    assert rep_body["read_only_db"] is True
    for key in (
        "by_status",
        "by_priority",
        "by_pvz",
        "sla_breach_count",
        "cod_expected_cents",
        "cod_collected_cents",
        "cod_variance_cents",
        "return_rate_pct",
    ):
        assert key in rep_body, f"Missing expedition report metric: {key}"
    assert rep_body["sla_breach_count"] == 1

    # INVARIANT: read_only=True DuckDB read must preserve byte SHA-256.
    assert _sha256_file(db_file) == sha_before

    # INVARIANT: missing DuckDB path must not create a file on disk.
    missing_db = tmp_path / "missing_expedition.duckdb"
    fallback_client = TestClient(
        create_expedition_app(report_db_path=missing_db)
    )
    assert fallback_client.get("/reports/expedition-pvz").status_code == 200
    assert not missing_db.exists()

    endpoints: tuple[tuple[str, dict[str, str]], ...] = (
        ("/health", {}),
        ("/actions", {"role": "expedition_dispatcher"}),
        ("/rbac-matrix", {}),
        ("/rbac-matrix", {"format": "html"}),
        ("/master-data", {}),
        ("/master-data", {"format": "html"}),
        ("/reports/expedition-pvz", {}),
        ("/reports/expedition-pvz", {"format": "html"}),
    )
    for path, params in endpoints:
        resp = client.get(path, params=params)
        assert resp.status_code == 200
        assert _EXTERNAL_CDN_RE.search(resp.text) is None, f"CDN in {path}"


@pytest.mark.ac("AC-03")
def test_expedition_ui_rss_under_250_mb_and_no_sandbox_init_imports() -> None:
    """Verify isolated Expedition UI RSS < 250 MB and zero sandbox_init."""
    for mod in (expedition_workflow, expedition_ui):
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
            "from logistics_ops.expedition_ui import create_expedition_app",
            "client = TestClient(create_expedition_app())",
            "assert client.get('/health').status_code == 200",
            "r = client.get('/actions?role=expedition_dispatcher')",
            "assert r.status_code == 200",
            "assert client.get('/rbac-matrix?format=html').status_code == 200",
            "assert client.get('/master-data?format=html').status_code == 200",
            "assert client.get('/reports/expedition-pvz').status_code == 200",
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
    assert 0.0 < rss_mb < 250.0, f"Expedition UI RSS {rss_mb:.2f} MB >= 250 MB"
