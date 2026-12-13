# `logistics-ops`

**Deterministic neuro-symbolic QA & logistics verification engine** that blocks unsafe warehouse bin placements, non-compliant cross-border customs filings, and invalid multi-carrier/PUDO routes before order state mutates.

### How It Works (`Input -> Action -> Output`)

- **Input:** A structured inbound receiving log, warehouse slotting plan, cross-border customs declaration, or multi-carrier/PUDO delivery request (supplied by an external AI agent over MCP or by Python orchestration code).
- **Action:** Validates schemas via `Pydantic v2`, proves physical/regulatory/graph invariants in `Z3` SMT/Optimize (`unsat_core()`), enforces a strict 14-state Order Lifecycle DAG FSM, and appends an immutable `DuckDB` audit row.
- **Output (`--offline-demo` excerpt):** Compliant orders advance cleanly with a verified optimal route (`SAT`); defective orders halt fail-closed with exact machine-readable counterexamples (`UNSAT`):

```json
{
  "sat_order": { "order_id": "ORD-DEMO-SAT", "final_state": "LINEHAUL_IN_TRANSIT", "selected_pudo": "PUDO-BER-001", "route_cost_eur": "7.60" },
  "unsat_counterexample": { "order_id": "ORD-DEMO-UNSAT", "final_state": "HOLD_CUSTOMS", "unsat_core": ["TEXTILE_COMPOSITION_NOT_100:CUS-BAD-01"] }
}
```

### Runtime Boundary

- **MCP Server (`src/logistics_ops/mcp_server.py` — 10 `FastMCP` `stdio` tools):** Purely deterministic symbolic `Z3` verifier/optimizer, 14-state FSM, and `DuckDB` audit ledger for external MCP agents (makes zero outbound LLM HTTP calls).
- **Python-Library CEGIS Loop (`CEGISOrchestrator` + `OllamaProposalClient` in `cegis.py`):** Optional bounded repair loop (`reconcile_receiving_asn`, `run_slotting_cegis`, `run_customs_mapping_cegis`, `run_route_cegis`) targeting local `Ollama` via `OLLAMA_URL` (default `http://127.0.0.1:11434`) or offline `httpx.MockTransport`.

- **Who It Is For:** Supply-chain operations directors, customs/trade compliance leads, and AI QA / systems architects guarding automated warehouse, customs, and multi-carrier routing decisions with mathematical proofs.
- **Architecture & Threat Model:** [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- **Product Roadmap & Backlog:** [docs/PRODUCT_ROADMAP.md](docs/PRODUCT_ROADMAP.md)
- **Engineering Standards:** [docs/ENGINEERING_PROFILE.md](docs/ENGINEERING_PROFILE.md)
- **Release History & Evidence:** [CHANGELOG.md](CHANGELOG.md)
- **Portfolio & Engineering SSoT:** [spanskikh/spanskikh](https://github.com/spanskikh/spanskikh)


## Multi-Domain Logistics Architecture (`v2.0.0`)

- **Common Logistics Core (`src/logistics_ops/core/`):** Fixed-point physical units (`MassMg`, `VolMl`, `TempMilliC`, `EpochSec`, `Bps`), GS1 `SSCC-18` / `GTIN-14` Mod-10 check-digit validators, frozen `Pydantic v2` base models, and tracked `Z3` `QF_LIA` solver (`assert_and_track()` / `unsat_core()`).
- **Warehouse Domain (`src/logistics_ops/domains/warehouse/` — `LOG-WH-01..04`):** Proves bin mass/volume bounds, FEFO lot expiry ordering, cold-zone temperature/dwell envelopes, and tote/pallet center-of-gravity stability (`logistics_verify_warehouse_flow`).
- **Expedition Domain (`src/logistics_ops/domains/expedition/` — `LOG-EXP-01..04`):** Proves route cutoff deadlines, stop ETA windows, front/rear axle & payload limits, ADR/thermal compartment segregation, and multi-stop SSCC conservation (`logistics_verify_expedition_manifest`).
- **SCM Domain (`src/logistics_ops/domains/scm/` — `LOG-SCM-01..04`):** Proves multi-echelon safety stock floors, lead-time bullwhip damping caps, supplier OTIF/lead-time SLAs, and reorder-point conservation (`logistics_verify_scm_plan`).
- **Cross-Domain Analytics (`src/logistics_ops/analytics/cross_domain.py`):** In-memory `DuckDB` analytical rollups across Warehouse, Expedition, and SCM gates.

## Goal-Traceability Matrix

| Explicit Business & Technical Goals | Implicit Constraints & Non-Claims | Success Criteria (Exit Gates) | Risks & Mitigations | Tests & Metrics |
| :--- | :--- | :--- | :--- | :--- |
| **Eliminate unsafe warehouse slotting, non-compliant cross-border customs filings, and invalid multi-carrier/PUDO dispatches** across an end-to-end 3-node order pipeline: `mcp_server.py` exposes 10 disjoint `FastMCP` `stdio` tools as a deterministic `Pydantic v2` + `Z3` SMT/Optimize + 14-state DAG FSM + `DuckDB` verifier/optimizer for external MCP agents, while `CEGISOrchestrator` + `OllamaProposalClient` (`OLLAMA_URL`) provide the bounded Python-library CEGIS repair loop. | **Local-first, zero paid cloud APIs or external SaaS/WMS/carrier endpoints;** runs standalone offline (`--offline-demo` / `httpx.MockTransport`) or with local `Ollama` (`OLLAMA_URL`) inside non-root Docker (`USER appuser`, named `/app/data` volume). **Non-Claims:** synthetic zero-PII carrier/PUDO/HS fixtures only; `mcp_server.py` itself is deterministic-only (no outbound LLM calls); **live-LLM extraction recall and convergence accuracy are explicitly out of scope for offline CI**, which proves deterministic solver/FSM soundness and `MockTransport` CEGIS control flow only; legal customs brokerage liability and live payment settlement remain operator scope. | `0.0%` false-`SAT` escape rate across warehouse slotting, customs compliance, and 320-PUDO routing `Hypothesis` property suites; **Z3 solver latency ceiling `< 500 ms` p95** on 320-PUDO routing synthesis (`synthesize_optimal_route`); `100%` idempotency on duplicate webhook replays; `10/10` disjoint `FastMCP` `stdio` tools within standalone container RAM limits; `100%` two-run deterministic `CycloneDX` SBOM reproducibility; `0` `ruff` / `mypy --strict` errors. | **Unsafe bin slotting** -> `Z3` thermal/weight/volume/segregation proofs with `label_vars` conjunction; **Hallucinated HS codes or invalid/duplicate fiber/battery specs** -> authoritative `DEFAULT_HS_TAXONOMY` + exact `Decimal`/`z3.RealVal` compliance gate (`label_vars` tracking, `HOLD_CUSTOMS`); **Disrupted/incapable carrier or PUDO route** -> `Z3` MTZ acyclic path/capability verifier + Python-library `CEGIS` re-planner (`ESCALATED_MANUAL`); **Out-of-order/duplicate webhooks** -> strict 14-state DAG FSM + `event_id` deduplication + thread-locked `DuckDBAuditStore`. | `425` offline unit, `@seed`-deterministic `Hypothesis` property, `httpx.MockTransport` CEGIS, `OLLAMA_URL` config, `FastMCP` 10-tool contract, `CycloneDX` SBOM, hygiene, and doc-quality tests (`tests/test_warehouse.py`, `test_customs.py`, `test_routing.py`, `test_cegis.py`, `test_mcp_and_e2e.py`, `test_sbom_and_contracts.py`, `test_release_hygiene.py`, `test_docs_quality.py`), `< 500 ms` p95 320-PUDO Z3 routing ceiling, plus `@pytest.mark.integration` Ollama rubric check (live-LLM extraction recall explicitly non-claimed in offline CI). |

## External Demo Scenarios

### Demo Track A: Business / Hiring Manager

**Goal (60 seconds, zero external APIs or warehouse hardware):** Verify how an automated logistics orchestration engine mathematically blocks a non-compliant customs declaration before dispatch while routing a valid cross-border order end-to-end with full audit traceability.

1. **What fails without this gate:** Unstructured receiving logs, incomplete textile or battery declarations, and sudden carrier disruptions silently push defective shipments past dock, border, or last-mile drop-off checks—triggering customs holds, fines, spoiled cold-chain inventory, and failed Cash-on-Delivery handovers.
2. **Run one self-contained offline check:** Execute `.venv/bin/python -m logistics_ops.mcp_server --offline-demo` (or `docker compose run --rm logistics python -m logistics_ops.mcp_server --offline-demo`).
3. **Inspect deterministic business evidence:** The demo executes two orders across Warehouse Inbound, Cross-Border Customs, and Multi-Carrier Linehaul & PUDO routing. The compliant order clears every mathematical check and transitions cleanly into transit with an optimal cost/SLA carrier route and COD-capable pickup point; the defective order (an incomplete 80% textile fiber declaration) halts safely at customs hold with exact machine-readable failure reasons and an immutable audit record—delivering provable compliance at zero cloud cost.

### Demo Track B: Technical / Systems Architect

Reproduce the offline 3-node `SAT`/`UNSAT` pipeline demo, `Z3` SMT/Optimize + `Hypothesis` property suites, 7-tool `FastMCP` `stdio` contracts, and PEP 610-sanitized `CycloneDX` SBOM verification:

```bash
# 1. Run standalone offline 3-node SAT & UNSAT verification demo (prints JSON verdict & unsat_core)
.venv/bin/python -m logistics_ops.mcp_server --offline-demo

# 2. Run static lint, strict mypy, Hypothesis fuzzing, 7-tool FastMCP, SBOM & hygiene suites
.venv/bin/ruff check src tests && .venv/bin/mypy src tests --strict && .venv/bin/pytest -v -m "not integration"

# 3. Generate and verify a PEP 610-sanitized CycloneDX SBOM
.venv/bin/python -m logistics_ops.sbom --generate --output sbom.cdx.json --verify --format summary
```

## Operational Nodes (`v0.1.0` – `v1.0.0`)

| Node / Layer | Module | Symbolic Gate & Verification Guarantees |
| :--- | :--- | :--- |
| **Core Spine** | `models.py`, `fsm.py`, `store.py`, `cegis.py`, `sbom.py` | Immutable `Pydantic v2` contracts (`frozen=True`, `extra="forbid"`), 14-state DAG FSM with idempotent `event_id` replay, thread-safe `DuckDBAuditStore`, Python-library bounded `CEGIS` loop (`CEGISOrchestrator` + `OllamaProposalClient` reading `OLLAMA_URL`), and sanitized `CycloneDX` SBOM CLI. |
| **Node 1: Warehouse Inbound** | `warehouse.py` | Deterministic + optional Python-library `CEGIS` ASN receiving reconciliation (`MATCHED` / `SHORTAGE` / `OVERAGE` / `UNRECOGNIZED`) and `Z3` SMT/Optimize bin slotting gate (thermal zones, weight/volume caps, chemical-food & heavy-fragile segregation). |
| **Node 2: Cross-Border Customs** | `customs.py` | Authoritative HS/TARIC registry & optional Python-library `CEGIS` classifier (`UNKNOWN_HS_CODE:*` rejection) + exact `Decimal`/`z3.RealVal` compliance gate (100% textile fiber sums, duplicate-label `label_vars` soundness, lithium battery `Wh`/UN limits, embargoes, export licenses, *de minimis* caps). |
| **Node 3: Multi-Carrier Linehaul, PUDO & MCP** | `routing.py`, `mcp_server.py` | Multi-carrier (`NORDIC-LH`, `ALPINE-FREIGHT`, `EURO-PARCEL`, `GLS-LINE`, `UPS-EU`, `FEDEX-REG`) & 320-PUDO `Z3` routing gate/optimizer (`< 500 ms` p95, MTZ acyclicity, COD/returns capabilities, exact EUR budget & SLA bounds), Python-library disruption `CEGIS`, idempotent webhook FSM, and 7 deterministic `FastMCP` `stdio` tools for external MCP agents. |

## Quickstart & Docker Compose Workflow

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# Offline demo & FastMCP stdio JSON-RPC server
.venv/bin/python -m logistics_ops.mcp_server --offline-demo
.venv/bin/python -m logistics_ops.mcp_server --db-path :memory:

# Containerized offline demo & interactive stdio MCP server
docker compose run --rm logistics python -m logistics_ops.mcp_server --offline-demo
docker compose run --rm -i logistics
```
