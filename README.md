# `logistics-ops`

**Local-first, neuro-symbolic AI QA & logistics orchestration engine** verifying untrusted LLM proposals against `Pydantic v2` domain contracts, `Z3` SMT solvers, an immutable 14-state Order Lifecycle FSM, and append-only `DuckDB` audit logs over `FastMCP` (`stdio` JSON-RPC).

- **Architecture & Threat Model:** [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- **Product Roadmap & Backlog:** [docs/PRODUCT_ROADMAP.md](docs/PRODUCT_ROADMAP.md)
- **Engineering Standards:** [docs/ENGINEERING_PROFILE.md](docs/ENGINEERING_PROFILE.md)
- **Release History & Evidence:** [CHANGELOG.md](CHANGELOG.md)
- **Portfolio & Engineering SSoT:** [spanskikh/spanskikh](https://github.com/spanskikh/spanskikh)

## Operational Nodes (`v0.1.0` – `v0.4.0`)

| Node / Layer | Module | Symbolic Gate & Verification Guarantees |
| :--- | :--- | :--- |
| **Core Spine** (`FEAT-001`, `FEAT-002`) | `models.py`, `fsm.py`, `store.py`, `cegis.py` | Immutable `Pydantic v2` contracts (`frozen=True`, `extra="forbid"`), 14-state DAG FSM with idempotent `event_id` replay, thread-safe `DuckDBAuditStore`, and bounded `CEGIS` repair loop (`ESCALATED_MANUAL` fail-closed). |
| **Node 1: Warehouse Inbound** (`FEAT-003`, `FEAT-004`) | `warehouse.py` | Deterministic + `CEGIS` ASN receiving reconciliation (`MATCHED` / `SHORTAGE` / `OVERAGE` / `UNRECOGNIZED`) and `Z3` SMT/Optimize bin slotting gate (thermal zones, weight/volume caps, chemical-food & heavy-fragile segregation). |
| **Node 2: Cross-Border Customs** (`FEAT-005`, `FEAT-006`) | `customs.py` | Authoritative HS/TARIC registry & `CEGIS` classifier (`UNKNOWN_HS_CODE:*` rejection) + exact `Decimal`/`z3.RealVal` compliance gate (100% textile fiber sums, lithium battery `Wh`/UN limits, embargoes, export licenses, *de minimis* caps). |
| **Node 3: Linehaul, PUDO & MCP** (`FEAT-007`, `FEAT-008`) | `routing.py`, `mcp_server.py` | Multi-carrier & 320-PUDO `Z3` routing gate/optimizer (connectivity, MTZ acyclicity, COD/returns capabilities, exact EUR budget & SLA bounds), disruption `CEGIS`, idempotent webhook FSM, and 7 `FastMCP` `stdio` tools. |

## Quickstart & Verification

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# Static & offline verification gates (418 passed)
.venv/bin/ruff check src tests
.venv/bin/mypy src tests --strict
.venv/bin/pytest -v -m "not integration"

# Start FastMCP stdio JSON-RPC server
.venv/bin/python -m logistics_ops.mcp_server --db-path :memory:
```
