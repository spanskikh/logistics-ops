# Product Roadmap — `spanskikh/logistics-ops`

> **Product Role:** End-to-End E-Commerce & Cross-Border Logistics Neuro-Symbolic QA & Orchestration Reference System  
> **Architecture Stack:** Python 3.12+, Pydantic v2, Z3 SMT Solver, DuckDB, FastMCP (`stdio`), httpx / local Ollama  
> **Governance Alignment:** `spanskikh` Portfolio Standards (`local-first`, zero-trust LLM boundary, formal verification before state mutation)

---

## 1. Product Vision & Elevator Pitch

Modern e-commerce and cross-border logistics fail at the exact seam where **messy human and partner text** meets **rigid physical, regulatory, and contractual reality**:
- Receiving clerks log pallet discrepancies in free text while warehouse bins enforce strict weight, temperature, and chemical-segregation rules.
- Merchants describe goods inconsistently while customs authorities fine or detain parcels for incorrect HS/TARIC codes or missing technical declarations.
- Regional carrier disruptions arrive as unstructured alerts while linehaul networks, 300+ PUDO (pick-up/drop-off) locations, Cash-on-Delivery (COD) rules, and asynchronous partner webhooks demand strict graph connectivity and legal state transitions.

`spanskikh/logistics-ops` models this complete order lifecycle as a **local-first, neuro-symbolic decision and QA harness**: local LLMs translate unstructured operational noise into structured proposals, while deterministic `Pydantic v2` contracts, `Z3` SMT proofs, and a strict Finite State Machine (FSM) mathematically verify every proposal before committing an append-only audit event to `DuckDB`.

### Audience Framing

#### For a Logistics Director / VP of Supply Chain Operations
`logistics-ops` acts as an automated **digital compliance and dispatch gatekeeper** across receiving, customs brokerage, and last-mile/returns orchestration. Instead of letting an AI assistant guess a warehouse bin, invent a customs tariff code, or dispatch a COD parcel to a drop-off shop that cannot accept cash, every AI recommendation is checked against hard operational rules before execution. Whenever a plan violates physical safety, customs law, carrier SLA, or budget limits, the system explains *exactly which rule failed* and automatically requests a corrected plan—or halts safely for human escalation—with a complete, auditable decision trail and zero recurring SaaS license fees.

#### For a Principal AI QA / Systems Architect
`logistics-ops` is a **zero-trust neuro-symbolic verification harness** built for deterministic quality engineering over probabilistic LLM outputs. Every model response (via local `Ollama` in live runs or `httpx.MockTransport` in offline CI) is treated strictly as an untrusted hypothesis:
1. **Structural Gate (`Pydantic v2`, `extra="forbid"`):** Rejects malformed JSON, hallucinated fields, and out-of-domain primitives.
2. **Formal Invariant Gate (`Z3` SMT + FSM):** Proves physical, regulatory, topological, and state-transition invariants (`SAT` vs. `UNSAT`), extracting minimal `unsat_core()` counterexamples on failure.
3. **Bounded Repair (`CEGIS`):** Feeds minimal counterexamples back into constrained regeneration up to `max_iters`, guaranteeing fail-closed behavior (`converged=False`) with zero silent state corruption.
4. **Audit & Agent Interface (`DuckDB` + `FastMCP`):** Persists immutable verification verdicts and exposes deterministic tools over JSON-RPC `stdio`.

### End-to-End Order Lifecycle Topology

```mermaid
flowchart LR
    Spine["Core Spine: Order FSM + DuckDB Audit Store (v0.1.0)"]
    N1["Node 1: Warehouse Inbound & Slotting (v0.2.0)"]
    N2["Node 2: Cross-Border Customs Taxonomy (v0.3.0)"]
    N3["Node 3: Multi-Carrier Linehaul, 320 PUDO & Returns (v0.4.0)"]
    MCP["FastMCP stdio Server & Eval Harness (v0.4.0)"]

    N1 -->|"Verified Stock & Bin Assignment"| N2
    N2 -->|"Compliant HS/TARIC Declaration"| N3
    N3 -->|"Forward Delivery / COD / Reverse Return"| Spine
    N1 -.->|"Audit & FSM Events"| Spine
    N2 -.->|"Audit & FSM Events"| Spine
    Spine --> MCP
```

---

## 2. Release Strategy (`v0.1.0` to `v1.0.0`)

Each release delivers an independently verifiable vertical slice governed by `ruff`, `mypy --strict`, `pytest -m "not integration"`, `Hypothesis` property suites, and documentation/hygiene gates (see [ARCHITECTURE.md](ARCHITECTURE.md) and [ENGINEERING_PROFILE.md](ENGINEERING_PROFILE.md)).

### `v0.1.0` — Core Domain Spine, Order FSM & DuckDB Event Store (Walking Skeleton)
- **Objective:** Establish the shared canonical domain contracts, the end-to-end Order Lifecycle FSM, the thread-safe append-only `DuckDB` audit store, and the reusable bounded `CEGIS` orchestration harness with deterministic `httpx.MockTransport` fixtures.
- **Included Features:** `LOG-FEAT-001`, `LOG-FEAT-002`.
- **Exit Criteria:**
  - All core order states (inbound receiving through customs clearance, linehaul, PUDO delivery, COD settlement, and reverse returns) enforce legal transitions deterministically.
  - Every `SAT`, `UNSAT`, `unsat_core()`, and fail-closed `CEGIS` trace persists immutably in `DuckDB`.
  - Offline CI suite passes with `0` `ruff` errors, `0` `mypy --strict` issues, and `0.0%` illegal FSM transition escape rate under `Hypothesis` fuzzing.

### `v0.2.0` — Warehouse Receiving Reconciliation & Z3 Slotting Gate (Node 1)
- **Objective:** Eliminate dock-to-stock blind spots and unsafe bin placements by combining semantic ASN discrepancy reconciliation with `Z3`-verified physical and cargo-segregation slotting.
- **Included Features:** `LOG-FEAT-003`, `LOG-FEAT-004`.
- **Exit Criteria:**
  - Messy receiving logs (shortages, overages, mis-picks, SKU/quantity typos) reconcile against master ASN and SKU catalogs without silent inventory drift.
  - `Z3` enforces bin weight/volume caps, temperature zones (`dry`, `chilled`, `frozen`), and cargo segregation (chemicals vs. food, heavy vs. fragile) with `0.0%` false-`SAT` rate.
  - `CEGIS` repairs seeded invalid slotting proposals using `unsat_core()` diagnostics within `max_iters`, and fails closed on physically impossible pallets.

### `v0.3.0` — Cross-Border Customs Taxonomy Mapper & Compliance Gate (Node 2)
- **Objective:** Prevent cross-border holds and tariff misclassifications by pairing semantic HS/TN VED/TARIC taxonomy selection with formal chapter-specific attribute, restriction, and *de minimis* compliance verification.
- **Included Features:** `LOG-FEAT-005`, `LOG-FEAT-006`.
- **Exit Criteria:**
  - Unstructured merchant product descriptions map to valid, catalog-verified top-K HS/TN VED/TARIC candidates with structured rationale.
  - `Z3` rejects declarations with nonexistent codes, incomplete mandatory chapter attributes (e.g., textile composition not summing to 100%, missing lithium battery Wh rating), restricted goods, or exceeded *de minimis* caps, returning actionable `unsat_core()` reasons.

### `v0.4.0` — Dynamic Multi-Carrier / PUDO Routing, Returns Flow & FastMCP Server Exposure (Node 3 + Portfolio Integration)
- **Objective:** Complete the order lifecycle with disruption-aware multi-leg linehaul and 300+ PUDO routing (including COD and reverse logistics returns), asynchronous webhook FSM enforcement, and full `FastMCP` `stdio` exposure aligned with `spanskikh` portfolio verification standards.
- **Included Features:** `LOG-FEAT-007`, `LOG-FEAT-008`.
- **Exit Criteria:**
  - AI route re-planning responds to unstructured carrier/regional disruption alerts while `Z3` guarantees leg graph connectivity, PUDO capability matching (COD, returns, max weight/dimensions), budget caps, and SLA deadlines.
  - Out-of-order and duplicate partner webhooks cannot corrupt order or COD/return state.
  - All verification workflows are exposed as `FastMCP` `stdio` tools, backed by end-to-end evals, live `@pytest.mark.integration` Ollama smoke checks, and 100% reproducible `CycloneDX` SBOM generation.

### Release Summary Matrix

| Release | Theme & Domain Node | Features | Primary Symbolic Oracles | Key Exit Gate |
| :--- | :--- | :--- | :--- | :--- |
| **`v0.1.0`** | Core Domain Spine & Walking Skeleton | `LOG-FEAT-001`, `LOG-FEAT-002` | `Pydantic v2`, Order FSM, `DuckDB` append-only invariants, bounded `CEGIS` | Deterministic offline harness & `0` illegal FSM transitions |
| **`v0.2.0`** | Node 1: Warehouse Inbound & Slotting | `LOG-FEAT-003`, `LOG-FEAT-004` | Mass/count conservation, `Z3` bin capacity, thermal zone & segregation proofs | `0.0%` false-`SAT` across slotting & ASN fuzz tests |
| **`v0.3.0`** | Node 2: Cross-Border Customs Taxonomy | `LOG-FEAT-005`, `LOG-FEAT-006` | Catalog existence, `Z3` chapter attribute completeness, restricted/de minimis caps | `100%` detection of seeded tariff & missing-attribute defects |
| **`v0.4.0`** | Node 3: Multi-Carrier Linehaul, PUDO, Returns & FastMCP | `LOG-FEAT-007`, `LOG-FEAT-008` | `Z3` route graph connectivity, PUDO capabilities, SLA/budget bounds, webhook FSM | Real `FastMCP` `stdio` contract suite + reproducible SBOM |
| **`v1.0.0`** | 6-Repository Cluster Promotion & `v1.0.0` Baseline Freeze | `LOG-FEAT-001`..`LOG-FEAT-008`, `FEAT-013` (`CR-035`) | 5-hop `FastMCP` Supervisor parity (`19` disjoint tools), `rhino` RAM Z3 contract, `CAPA-018` 7-pillar gate | Active GitHub Actions CI + `release_audit --check-goals` (`0` violations) |

---

## 3. Prioritized Feature Backlog (`LOG-FEAT-001` to `LOG-FEAT-008`)

### `LOG-FEAT-001` — Canonical Order Domain Contracts & Strict Order Lifecycle FSM
- **Priority:** `P0` (Critical Foundation)
- **Target Release & Domain Node:** `v0.1.0` — Core Domain Spine (Cross-Cutting)
- **Business Story:** As a Supply Chain Systems Architect, I want a single strict domain model and deterministic Order Lifecycle FSM spanning warehouse receipt, customs clearance, linehaul transit, PUDO delivery/COD collection, and reverse returns, so that out-of-order events or malformed payloads from upstream partners never corrupt order state.
- **AI vs. Symbolic Responsibility Split:**
  - *AI Role:* None (pure deterministic foundation; provides the strict schemas that downstream LLM adapters must target).
  - *Symbolic Gate (`Pydantic v2` + `Z3`/FSM):* Enforces immutable schemas with `extra="forbid"`, positive physical dimensions/weights, ISO currency/country codes, idempotent event deduplication (`event_id`), and an explicit directed transition table covering forward states (`CREATED` -> `ASN_RECEIVED` -> `SLOTTED` -> `CUSTOMS_CLEARED` -> `LINEHAUL_IN_TRANSIT` -> `AT_PUDO` -> `DELIVERED` / `COD_COLLECTED`) and exception/return states (`HOLD_DISCREPANCY`, `HOLD_CUSTOMS`, `RETURN_INITIATED`, `RETURN_IN_TRANSIT`, `RETURN_RECEIVED`, `CANCELLED`).
- **Measurable Acceptance Criteria:**
  1. `PyTest` schema contract suite validates that 100% of malformed payloads (unknown keys, negative weights, invalid ISO codes, NaN values) raise `pydantic.ValidationError`.
  2. `Hypothesis` state-machine testing executes >= 500 random event sequences per run and proves `0` illegal transitions and `100%` idempotency on duplicate `event_id` replays.
  3. Out-of-order asynchronous webhook sequences (e.g., `DELIVERED` arriving before `CUSTOMS_CLEARED` or `RETURN_RECEIVED` arriving before `RETURN_INITIATED`) are deterministically rejected with structured `FSMTransitionError` reason codes.

---

### `LOG-FEAT-002` — Append-Only DuckDB Audit Store & Bounded CEGIS Orchestration Harness
- **Priority:** `P0` (Critical Foundation)
- **Target Release & Domain Node:** `v0.1.0` — Core Domain Spine (Cross-Cutting)
- **Business Story:** As a Quality & Compliance Lead, I want every AI proposal, formal verification verdict, counterexample, and repair iteration stored in an immutable local `DuckDB` ledger with a strict iteration cap, so that operations teams can audit every automated decision and the system never enters an infinite retry loop.
- **AI vs. Symbolic Responsibility Split:**
  - *AI Role:* Local `Ollama` (via async/sync `httpx`) generates structured JSON proposals from domain prompts and revises proposals when given `unsat_core()` feedback.
  - *Symbolic Gate (`DuckDB` + Bounded `CEGIS` Controller):* Enforces schema-checked append-only inserts (no silent overwrites of prior verdicts), thread-safe write serialization, monotonic iteration numbering, and a hard `max_iters` bound (default `max_iters=3`) that terminates fail-closed (`converged=False`, `status="ESCALATED_MANUAL"`) when constraints remain `UNSAT`.
- **Measurable Acceptance Criteria:**
  1. `PyTest` + `httpx.MockTransport` convergence tests verify three deterministic trajectories: (a) first-pass `SAT` (`iters=1`, `converged=True`), (b) `UNSAT` -> `unsat_core()` feedback -> repaired `SAT` (`iters=2`, `converged=True`), and (c) persistent `UNSAT` hitting `max_iters` (`converged=False`, fail-closed without mutating operational state).
  2. `DuckDB` persistence tests confirm every iteration writes a traceable record (`trace_id`, `order_id`, `node`, `iteration`, `verdict`, `unsat_core_json`, `payload_hash`, `created_at_utc`) and that concurrent worker writes produce `0` lost or corrupted rows across 20 parallel transactions.
  3. Zero external network calls occur when running `pytest -m "not integration"`.

---

### `LOG-FEAT-003` — Semantic Inbound ASN vs. Receiving Log Discrepancy Reconciliation
- **Priority:** `P0` (Core Node 1 Capability)
- **Target Release & Domain Node:** `v0.2.0` — Node 1: Warehouse Inbound & Slotting
- **Business Story:** As an Inbound Warehouse Operations Manager, I want free-text pallet receiving notes containing manual typos, SKU swaps, shortages, and overages automatically reconciled against the Advance Shipping Notice (ASN) and master SKU catalog, so that dock-to-stock exceptions are triaged rapidly without corrupting book inventory.
- **AI vs. Symbolic Responsibility Split:**
  - *AI Role:* Parses unstructured receiving clerk notes and OCR/scan fragments, resolves fuzzy product descriptions/typos to candidate master `sku_id` values, and classifies each line delta (`EXACT_MATCH`, `SHORTAGE`, `OVERAGE`, `MIS_PICK`, `DAMAGED`).
  - *Symbolic Gate (`Pydantic v2` + `Z3`):* Verifies every referenced `sku_id` exists in the authoritative master SKU catalog; enforces quantity conservation (`received_good + damaged + shortage - overage == asn_expected` for matched lines); enforces non-negative counts and declared pallet gross-weight tolerance bounds; blocks automatic stock release (`HOLD_DISCREPANCY`) whenever unresolved variance or mis-pick exceeds policy thresholds.
- **Measurable Acceptance Criteria:**
  1. Offline evaluation fixture set (>= 15 realistic warehouse receiving logs covering typos, shortages, overages, mis-picks, and multi-SKU mixed pallets) achieves `100%` deterministic gate classification accuracy under `MockTransport` fixtures.
  2. `Z3` rejects any AI reconciliation proposal with an invented `sku_id`, broken quantity conservation equation, or impossible weight delta, emitting a non-empty `unsat_core()` identifying the violated SKU line and invariant.
  3. `Hypothesis` property tests across randomized ASN/receipt quantity vectors verify `0.0%` false-`SAT` escape rate for arithmetic reconciliation invariants.

---

### `LOG-FEAT-004` — Co-Occurrence Warehouse Bin Slotting with Z3 Physical & Segregation Gate
- **Priority:** `P0` (Core Node 1 Capability)
- **Target Release & Domain Node:** `v0.2.0` — Node 1: Warehouse Inbound & Slotting
- **Business Story:** As a Fulfillment Center Manager, I want newly received SKUs assigned to warehouse bins that minimize picker travel distance using order co-occurrence patterns while strictly respecting bin weight/volume limits, cold-chain zones, and chemical-vs-food safety rules, so that picking productivity rises without safety incidents or spoiled inventory.
- **AI vs. Symbolic Responsibility Split:**
  - *AI Role:* Proposes bin assignments maximizing co-occurrence affinity (frequently co-ordered SKUs placed in adjacent pick zones) and velocity placement (fast movers near dispatch lanes) from historical basket summaries and warehouse layout metadata.
  - *Symbolic Gate (`Z3` SMT Solver):* Enforces all hard physical and regulatory invariants simultaneously across every target bin:
    - `sum(assigned_weight_kg) + existing_weight_kg <= bin.max_weight_kg`
    - `sum(assigned_volume_l) + existing_volume_l <= bin.max_volume_l`
    - `sku.temp_zone == bin.temp_zone` (`dry`, `chilled`, `frozen`)
    - Strict cargo segregation: `chemicals` forbidden in any bin or immediately adjacent vertical slot containing `food`; `heavy` crush-hazard SKUs (`>= 15 kg`) forbidden above or co-binned with `fragile` SKUs.
- **Measurable Acceptance Criteria:**
  1. `Z3` slotting verifier returns `UNSAT` with exact `unsat_core()` constraint labels (`WEIGHT_CAP_EXCEEDED`, `VOLUME_CAP_EXCEEDED`, `TEMP_ZONE_MISMATCH`, `SEGREGATION_CHEM_FOOD`, `SEGREGATION_HEAVY_FRAGILE`) on 100% of seeded unsafe proposals.
  2. End-to-end `CEGIS` slotting tests prove that an initially unsafe AI proposal (e.g., placing detergent alongside chilled dairy to optimize co-occurrence) is repaired into a `SAT` assignment within `<= 3` iterations when a valid bin exists, and fails closed (`converged=False`) when all valid thermal bins are full.
  3. `Hypothesis` property tests generating >= 200 random warehouse bin/SKU configurations verify `0.0%` violation of weight, volume, thermal, or segregation invariants on every `SAT` verdict.

---

### `LOG-FEAT-005` — Neuro-Symbolic Cross-Border HS / TN VED / TARIC Taxonomy Mapper
- **Priority:** `P0` (Core Node 2 Capability)
- **Target Release & Domain Node:** `v0.3.0` — Node 2: Cross-Border Customs Taxonomy Mapping
- **Business Story:** As a Cross-Border Customs Brokerage Lead, I want unstructured merchant product titles and descriptions mapped into valid HS (6-digit), TN VED, or EU TARIC (10-digit) tariff codes with ranked alternatives and audit rationale, so that customs declarations avoid invalid code rejections and reduce manual brokerage touch time.
- **AI vs. Symbolic Responsibility Split:**
  - *AI Role:* Interprets noisy multilingual/free-text merchant attributes (material, function, form factor, packaging) to propose top-K (`K=3`) ranked nomenclature candidates with confidence scores and plain-English General Rules of Interpretation (GRI) rationale.
  - *Symbolic Gate (`Pydantic v2` + `Z3` + Local Nomenclature Registry):* Verifies exact code existence and active status in an embedded local HS/TN VED/TARIC reference table (blocking hallucinated codes); enforces hierarchical prefix consistency (`chapter` -> `heading` -> `subheading` -> `taric_suffix`); enforces probability/ranking invariants (`confidence` in `[0.0, 1.0]`, strictly ordered top-K, minimum confidence margin gate requiring manual brokerage escalation on ambiguous tie conditions).
- **Measurable Acceptance Criteria:**
  1. `PyTest` contract tests verify that `100%` of hallucinated, expired, or structurally malformed HS/TARIC codes (wrong digit length, broken chapter prefix) are rejected with `UNSAT` and explicit `unsat_core()` code (`UNKNOWN_TARIFF_CODE` or `HIERARCHY_MISMATCH`).
  2. Offline eval benchmark (>= 20 ambiguous cross-border product descriptions spanning apparel, electronics with batteries, cosmetics, and food supplements) verifies top-K candidate schema compliance, deterministic confidence-threshold gating, and fail-closed `HOLD_CUSTOMS` routing when confidence falls below threshold (`< 0.75`).
  3. Every accepted classification logs the selected code, runner-up candidates, and rationale hash into `DuckDB` for customs auditability.

---

### `LOG-FEAT-006` — Chapter-Aware Customs Attribute Completeness & Restricted Goods Compliance Gate
- **Priority:** `P0` (Core Node 2 Capability)
- **Target Release & Domain Node:** `v0.3.0` — Node 2: Cross-Border Customs Taxonomy Mapping
- **Business Story:** As a Trade Compliance Manager, I want every classified cross-border shipment verified against HS-chapter mandatory attribute rules, dangerous/restricted goods bans, and destination *de minimis* value caps before label generation, so that parcels are never held at customs borders or hit with regulatory penalties.
- **AI vs. Symbolic Responsibility Split:**
  - *AI Role:* Extracts structured technical declaration attributes from merchant copy and spec sheets (e.g., textile fiber percentages, lithium battery Watt-hours [Wh] and cell count, net weight, declared customs value, country of origin) and proposes remedial attribute clarifications when `UNSAT` feedback reports missing fields.
  - *Symbolic Gate (`Z3` SMT Compliance Engine):* Encodes deterministic chapter-conditioned rules:
    - Apparel/Textiles (HS Chapters 61–62): fiber composition attributes required and must sum to exactly `100%` (`tolerance == 0`).
    - Lithium Batteries / Electronics (HS 8507 & battery-containing devices): mandatory `battery_wh`, `un_code` (`UN3480`/`UN3481`), and air-freight cap (`battery_wh <= 100` for standard parcel flow).
    - Restricted / Dual-Use Goods: automatic `UNSAT` (`RESTRICTED_GOODS_BLOCK`) on prohibited SKU/destination pairs.
    - *De Minimis* & Duty Regime: enforces destination-specific duty-free threshold rules (e.g., EU IOSS `<= 150 EUR` simplified clearance vs. formal commercial invoice requirement above cap) and rejects under-declared or zero-value commercial parcels.
- **Measurable Acceptance Criteria:**
  1. `PyTest` compliance matrix tests prove `100%` detection (`UNSAT` + exact `unsat_core()`) for: textile compositions summing to `95%` or `105%`, missing lithium Wh rating, lithium battery `> 100 Wh` on air parcel lane, prohibited destination pair, and `> 150 EUR` shipment lacking formal declaration flags.
  2. `Hypothesis` fuzzing over randomized customs values, fiber vectors, and battery ratings confirms `0.0%` false-`SAT` escape rate across all chapter rules.
  3. `CEGIS` repair test confirms that when an initial extraction omits a present attribute in the source product text, `unsat_core()` feedback guides extraction to `SAT`; when the attribute is genuinely absent from source data, the gate fails closed (`HOLD_CUSTOMS`) rather than allowing the LLM to fabricate values.

---

### `LOG-FEAT-007` — Dynamic Multi-Leg Carrier, 300+ PUDO Selection & Reverse Logistics Routing
- **Priority:** `P0` (Core Node 3 Capability)
- **Target Release & Domain Node:** `v0.4.0` — Node 3: Multi-Carrier Linehaul, PUDO & Returns Orchestration
- **Business Story:** As a Last-Mile & Network Operations Director, I want parcels dynamically routed across warehouses, linehaul carriers, and a network of 300+ PUDO points (supporting COD collection and reverse returns) with automatic re-routing during regional carrier disruptions, so that delivery SLAs, budget ceilings, and return flows remain reliable under real-world volatility.
- **AI vs. Symbolic Responsibility Split:**
  - *AI Role:* Interprets unstructured disruption alerts (e.g., regional hub strike, severe weather embargo, carrier tariff surcharge notice, PUDO temporary closure) and proposes re-planned multi-leg forward or return routes (carrier legs + target PUDO point) optimizing cost and transit speed.
  - *Symbolic Gate (`Z3` Graph/Routing Verifier + Order FSM):*
    - Proves strict directed graph connectivity from origin warehouse through intermediate linehaul hubs to destination PUDO (or reverse return hub) using only active, non-embargoed edges.
    - Enforces PUDO capability matching against a synthetic 300+ PUDO registry: `pudo.is_active == True`, `parcel.weight_kg <= pudo.max_weight_kg`, dimensional fit, `pudo.supports_cod == True` when `order.cod_amount > 0`, and `pudo.supports_returns == True` for reverse logistics legs.
    - Enforces hard commercial bounds: `sum(leg.cost_eur) <= order.max_budget_eur` and `sum(leg.transit_hours) <= order.sla_hours`.
    - Enforces asynchronous partner webhook FSM integrity across carrier scan events, COD settlement confirmation, and return receipt closure.
- **Measurable Acceptance Criteria:**
  1. Synthetic network fixture includes `>= 300` PUDO points across multiple regions with heterogeneous COD, returns, weight, dimension, and active-status attributes, plus `>= 5` multi-leg linehaul carriers.
  2. `Z3` routing verifier rejects `100%` of invalid route proposals (disconnected leg, embargoed carrier leg, COD parcel assigned to non-COD PUDO, overweight parcel, returns drop-off at non-returns PUDO, SLA breach, or budget overrun) with exact `unsat_core()` labels.
  3. Disruption re-planning `CEGIS` tests prove that feeding an unstructured regional disruption alert triggers valid carrier/PUDO re-selection within `<= 3` iterations (`SAT`) when a feasible alternate path exists, and fails closed (`converged=False`) when all paths violate SLA or budget.
  4. Asynchronous webhook replay tests verify that out-of-order carrier/PUDO webhooks (including COD payment pending vs. settled and return initiation vs. hub receipt) maintain `100%` FSM consistency in `DuckDB`.

---

### `LOG-FEAT-008` — FastMCP Tool Surface, End-to-End Evaluation Harness & Portfolio Traceability
- **Priority:** `P1` (Portfolio Integration & Operationalization)
- **Target Release & Domain Node:** `v0.4.0` — Platform & Portfolio Integration
- **Business Story:** As an AI Platform Engineer and Hiring Reviewer, I want every verified logistics workflow exposed through a deterministic `FastMCP` `stdio` server and backed by an automated offline/online evaluation suite and reproducible SBOM, so that external AI agents can invoke verified logistics tools safely and engineering quality is empirically provable.
- **AI vs. Symbolic Responsibility Split:**
  - *AI Role:* Optional live local `Ollama` backend exercised in `@pytest.mark.integration` smoke evaluations and qualitative doc/rationale rubric checks.
  - *Symbolic Gate (`FastMCP` Contract + `PyTest` Eval Harness + Supply-Chain Hygiene):* Exposes typed JSON-RPC `stdio` tools (`reconcile_inbound`, `verify_slotting`, `classify_customs`, `plan_delivery_route`, `apply_order_webhook`, `query_audit_trail`) with strict `Pydantic v2` request/response models; runs deterministic offline evals (`tests/evals/`) asserting `0.0%` false-`SAT` across all 3 nodes; verifies two-run deterministic `CycloneDX` SBOM output and release hygiene checks.
- **Measurable Acceptance Criteria:**
  1. Real `FastMCP` `stdio` subprocess contract tests discover and invoke all 6 tools end-to-end, validating deterministic `SAT` and `UNSAT` JSON payloads plus `DuckDB` audit persistence.
  2. End-to-end lifecycle evaluation test executes a single order from Node 1 inbound ASN receipt -> Z3 slotting -> Node 2 cross-border customs classification & compliance -> Node 3 multi-carrier linehaul & PUDO delivery -> COD/return flow, asserting full traceability across `DuckDB` audit rows.
  3. Full verification suite passes cleanly: `ruff check src tests` (`0` errors), `mypy src tests --strict` (`0` issues), `pytest -v -m "not integration"` (`100%` pass), `tests/test_release_hygiene.py`, `tests/test_docs_quality.py`, and two-run byte-identical `CycloneDX` SBOM verification.

---

## 4. Explicit Out-of-Scope (Non-Goals)

To preserve a **local-first, zero-cost, deterministic QA engineering boundary**, the following capabilities are explicitly excluded from `spanskikh/logistics-ops`:

1. **Paid External SaaS, WMS, ERP, or Carrier APIs:** No live integration with commercial WMS/ERP platforms (e.g., SAP EWM, Manhattan, Oracle) or paid carrier/customs APIs (e.g., commercial brokerage or parcel-carrier endpoints). All partner catalogs, tariffs, PUDO registries, and webhook streams are modeled via versioned local synthetic fixtures.
2. **Cloud-Hosted LLM APIs & External Managed Databases:** No OpenAI, Anthropic, Google Cloud, AWS Bedrock, or hosted vector/SQL databases. All inference runs strictly against local `Ollama` (`127.0.0.1:11434`) or deterministic offline `httpx.MockTransport` fixtures, and all analytical state persists in embedded `DuckDB`.
3. **Real Customs Filing, Legal Classification Liability, or Financial Settlement:** The customs compliance engine and COD ledger are deterministic reference models for neuro-symbolic verification—not legally binding customs brokerage software or live payment processing.
4. **Production PII / Real Customer Data:** Zero real merchant, recipient, address, or payment records are permitted anywhere in the repository, fixtures, or audit logs (enforced by automated hygiene tests).
5. **Web UI, Multi-Tenant SaaS Control Plane, or Kubernetes Deployment:** No React/Next.js frontend, user authentication portal, or cloud cluster orchestration. Interaction is scoped to Python APIs, CLI runners, and `FastMCP` `stdio` JSON-RPC clients.
6. **Physical Warehouse Hardware & Real-Time IoT Telemetry:** No barcode/RFID hardware drivers, conveyor PLC control loops, or live GPS fleet telematics ingestion.
7. **Model Training or Fine-Tuning Pipelines:** No GPU training, LoRA fine-tuning, or reinforcement-learning pipelines; reliability is achieved through neuro-symbolic verification (`Pydantic v2` + `Z3` + `CEGIS`), not weight updates.
