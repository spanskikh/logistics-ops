# Architecture — `logistics-ops`

> **Release Scope:** `v2.0.0` Multi-Domain Logistics Baseline (`CR-045`) (`v0.1.0` Core Domain Spine + `v0.2.0` Node 1 Warehouse Inbound & Z3 Slotting + `v0.3.0` Node 2 Cross-Border Customs Taxonomy Mapper & Z3 Compliance Gate + `v0.4.0` Node 3 Multi-Carrier Linehaul, PUDO & Returns Orchestration + `v1.0.0` 6-Repository Cluster Promotion; `LOG-FEAT-001`..`LOG-FEAT-008`, `FEAT-013` / `CR-035`)  
> **Reference Documents:** [PRODUCT_ROADMAP.md](PRODUCT_ROADMAP.md) · [ENGINEERING_PROFILE.md](ENGINEERING_PROFILE.md)

---

## 1. System Boundaries

`logistics-ops` exposes two intentionally separated runtime surfaces so deterministic protocol verification and optional local LLM synthesis never blur:

- **Deterministic MCP Server Surface (`mcp_server.py` — 10 `FastMCP` `stdio` tools):** Acts strictly as a deterministic symbolic `Z3` verifier/optimizer, 14-state Order Lifecycle FSM, and append-only `DuckDBAuditStore` ledger for external MCP agents (`create_mcp_server(...)`, `main()`). All 10 MCP tools and `run_end_to_end_order_pipeline(...)` validate caller-supplied proposals deterministically and make **zero** outbound HTTP or LLM calls.
- **Python-Library Neuro-Symbolic CEGIS Layer (`cegis.py` — `CEGISOrchestrator` + `OllamaProposalClient`):** Provides the optional bounded repair loop (`reconcile_receiving_asn`, `run_slotting_cegis`, `run_customs_mapping_cegis`, `evaluate_customs_clearance_async`, `run_route_cegis`) against local `Ollama` (`CEGISConfig.ollama_base_url` reads `OLLAMA_URL`, defaulting to `http://127.0.0.1:11434`) or offline `httpx.MockTransport`. LLM outputs are treated strictly as untrusted hypotheses gated by `Pydantic v2` and `Z3` SMT proofs (`unsat_core()`).
- **Symbolic & Persistence Core (`Pydantic v2` + FSM + `Z3` + `DuckDB`):** Enforces immutable boundary schemas (`frozen=True`, `extra="forbid"`), finite numeric invariants, ISO country/currency codes, deterministic state transitions, SMT satisfiability proofs with `label_vars`-conjoined `unsat_core()` tracking (preventing duplicate-label constraint drops), and thread-locked `DuckDB` audit writes (`threading.Lock` + `asyncio.to_thread`).

---

## 2. Package Layout (`v0.1.0` – `v1.0.0`)

```text
src/logistics_ops/
├── __init__.py    # Public domain, FSM, store, CEGIS, warehouse, customs, routing, MCP exports
├── models.py      # Immutable Pydantic v2 domain models, enums, ISO & hash helpers
├── fsm.py         # Pure deterministic Order Lifecycle FSM & idempotent event replay
├── store.py       # Thread-safe append-only DuckDB audit store (sync + asyncio.to_thread)
├── cegis.py       # Bounded CEGIS orchestrator & httpx/Ollama proposal client protocol
├── warehouse.py   # Node 1 (Warehouse Inbound): ASN reconciliation & Z3 SMT slotting gate
├── customs.py     # Node 2 (Cross-Border Customs): HS/TARIC mapper & Z3 compliance gate
├── routing.py     # Node 3 (Multi-Carrier & PUDO): Linehaul, 320-PUDO Z3 routing & webhook FSM
├── sbom.py        # PEP 610-sanitized CycloneDX SBOM verifier & CLI
└── mcp_server.py  # FastMCP stdio JSON-RPC server & unified 3-node logistics pipeline
```

| Module | Feature | Responsibility | Concurrency & Purity Contract |
| :--- | :--- | :--- | :--- |
| `models.py` | `LOG-FEAT-001` | Canonical order, parcel, money, event, and audit contracts | Pure immutable value objects (`frozen=True`, `extra="forbid"`) |
| `fsm.py` | `LOG-FEAT-001` | Directed acyclic Order Lifecycle FSM & duplicate `event_id` guard | Pure side-effect-free transition functions returning new snapshots |
| `store.py` | `LOG-FEAT-002` | Append-only `DuckDB` ledger with monotonic `(trace_id, iteration)` key | `threading.Lock` critical sections + `asyncio.to_thread` wrappers |
| `cegis.py` | `LOG-FEAT-002` | Python-library bounded `max_iters` CEGIS loop & `OllamaProposalClient` (`OLLAMA_URL`) | Async `httpx` client abstraction; fails closed (`ESCALATED_MANUAL`) on `UNSAT` |
| `warehouse.py` | `LOG-FEAT-003`, `LOG-FEAT-004` | Deterministic + optional Python-library CEGIS ASN reconciliation, `Z3` slotting gate (`label_vars`) & optimizer | Pure deterministic matching/SMT verification; async CEGIS wrappers |
| `customs.py` | `LOG-FEAT-005`, `LOG-FEAT-006` | Deterministic + optional Python-library CEGIS HS/TARIC mapper, `Z3` compliance gate (`label_vars`) & FSM/audit wiring | Pure exact `Decimal`/`z3.RealVal` verification; async CEGIS fallback |
| `routing.py` | `LOG-FEAT-007` | Multi-leg carrier & 320-PUDO `Z3` routing gate (`label_vars`)/optimizer, Python-library disruption CEGIS & webhook FSM | Pure exact `Decimal`/`z3.RealVal` graph SMT proofs; idempotent webhook batching |
| `mcp_server.py` | `LOG-FEAT-008` | Deterministic 7-tool `FastMCP` `stdio` verifier/optimizer server for external MCP agents & `--offline-demo` | Synchronous deterministic symbolic execution (zero LLM HTTP calls); `DuckDBAuditStore` trace logging |

---

## 3. Order Lifecycle FSM (`LOG-FEAT-001`)

The Order Lifecycle FSM is a strict Directed Acyclic Graph (DAG) covering forward fulfillment, exception holds, asynchronous COD settlement, cancellation prior to dispatch, and reverse return flows. Duplicate `event_id` replays for the same `order_id` return an idempotent no-op (`applied=False`, `deduplicated=True`), while illegal transitions, terminal-state mutations, and cross-order events raise structured `FSMTransitionError` exceptions.

### 3.1 Transition Table (Forward, Hold, Cancellation & Reverse/Return Flows)

| Current State | Flow Segment | Allowed Target States | Guard & Operational Semantics |
| :--- | :--- | :--- | :--- |
| `CREATED` | Forward | `ASN_RECEIVED`, `CANCELLED` | Order registered; awaits inbound ASN or pre-receipt cancellation. |
| `ASN_RECEIVED` | Forward | `SLOTTED`, `HOLD_DISCREPANCY`, `CANCELLED` | Receiving passed to slotting, held on ASN variance, or cancelled. |
| `HOLD_DISCREPANCY` | Exception Hold | `SLOTTED`, `RETURN_INITIATED`, `CANCELLED` | Variance resolved to slotting, rejected to sender, or cancelled. |
| `SLOTTED` | Forward | `CUSTOMS_CLEARED`, `HOLD_CUSTOMS`, `CANCELLED` | Stored in verified bin; must clear customs before linehaul dispatch. |
| `HOLD_CUSTOMS` | Exception Hold | `CUSTOMS_CLEARED`, `RETURN_INITIATED`, `CANCELLED` | Compliance remediated, returned to shipper, or cancelled. |
| `CUSTOMS_CLEARED` | Forward | `LINEHAUL_IN_TRANSIT`, `CANCELLED` | Export/import gate passed; ready for carrier handover or cancellation. |
| `LINEHAUL_IN_TRANSIT` | Forward | `AT_PUDO`, `RETURN_INITIATED` | Active linehaul transit; arrives at PUDO or diverts into return flow. |
| `AT_PUDO` | Forward | `DELIVERED`, `COD_COLLECTED`, `RETURN_INITIATED` | Parcel ready for pickup, atomic COD handover, or unclaimed return. |
| `DELIVERED` | Forward | `COD_COLLECTED`, `RETURN_INITIATED` | Handed to recipient; accepts async COD settlement or post-delivery return. |
| `COD_COLLECTED` | Forward | `RETURN_INITIATED` | Cash settlement confirmed; customer may still open reverse return. |
| `RETURN_INITIATED` | Reverse / Return | `RETURN_IN_TRANSIT` | Return authorization issued; awaits reverse carrier scan. |
| `RETURN_IN_TRANSIT` | Reverse / Return | `RETURN_RECEIVED` | Parcel in reverse transit back to fulfillment/returns hub. |
| `RETURN_RECEIVED` | Terminal | *(none)* | Reverse logistics closed at hub; further transitions raise `TERMINAL_STATE`. |
| `CANCELLED` | Terminal | *(none)* | Order voided before linehaul; further transitions raise `TERMINAL_STATE`. |

### 3.2 Order Lifecycle State Diagram

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> ASN_RECEIVED
    CREATED --> CANCELLED

    ASN_RECEIVED --> SLOTTED
    ASN_RECEIVED --> HOLD_DISCREPANCY
    ASN_RECEIVED --> CANCELLED

    HOLD_DISCREPANCY --> SLOTTED
    HOLD_DISCREPANCY --> RETURN_INITIATED
    HOLD_DISCREPANCY --> CANCELLED

    SLOTTED --> CUSTOMS_CLEARED
    SLOTTED --> HOLD_CUSTOMS
    SLOTTED --> CANCELLED

    HOLD_CUSTOMS --> CUSTOMS_CLEARED
    HOLD_CUSTOMS --> RETURN_INITIATED
    HOLD_CUSTOMS --> CANCELLED

    CUSTOMS_CLEARED --> LINEHAUL_IN_TRANSIT
    CUSTOMS_CLEARED --> CANCELLED

    LINEHAUL_IN_TRANSIT --> AT_PUDO
    LINEHAUL_IN_TRANSIT --> RETURN_INITIATED

    AT_PUDO --> DELIVERED
    AT_PUDO --> COD_COLLECTED
    AT_PUDO --> RETURN_INITIATED

    DELIVERED --> COD_COLLECTED
    DELIVERED --> RETURN_INITIATED

    COD_COLLECTED --> RETURN_INITIATED

    RETURN_INITIATED --> RETURN_IN_TRANSIT
    RETURN_IN_TRANSIT --> RETURN_RECEIVED

    RETURN_RECEIVED --> [*]
    CANCELLED --> [*]
```

---

## 4. Bounded CEGIS & Audit Verification Flow (`LOG-FEAT-002`)

This flow governs the **Python-library CEGIS orchestration layer** (`CEGISOrchestrator` + `OllamaProposalClient` in `cegis.py`, configured via `OLLAMA_URL` with fallback `http://127.0.0.1:11434`). It is invoked explicitly by Python callers (`reconcile_receiving_asn`, `run_slotting_cegis`, `run_customs_mapping_cegis`, `run_route_cegis`) and is intentionally decoupled from the deterministic 7-tool `mcp_server.py` surface. Every iteration executes under a hard `max_iters` bound (default `3`), logs an immutable record (`trace_id`, `order_id`, `node`, `iteration`, `verdict`, `unsat_core_json`, `payload_hash`, `created_at_utc`) into `DuckDB`, and fails closed (`converged=False`, `status="ESCALATED_MANUAL"`, `proposal=None`) if constraints remain unsatisfied.

```mermaid
sequenceDiagram
    participant Caller as Python Caller
    participant CEGIS as CEGISOrchestrator
    participant LLM as OllamaProposalClient (OLLAMA_URL / MockTransport)
    participant Gate as Pydantic v2 + Z3 Symbolic Verifier
    participant DB as DuckDBAuditStore (Lock + to_thread)

    Caller->>CEGIS: run(order_id, node, base_prompt)
    loop iteration = 1 .. max_iters
        CEGIS->>LLM: generate(prompt + prior unsat_core, schema, iteration)
        LLM-->>CEGIS: raw JSON candidate
        CEGIS->>Gate: validate schema & verify symbolic invariants
        alt SCHEMA_ERROR or UNSAT
            Gate-->>CEGIS: verdict + minimal unsat_core
            CEGIS->>DB: append_async(AuditRecord)
            Note over CEGIS: Inject unsat_core into next repair prompt
        else SAT
            Gate-->>CEGIS: verified immutable proposal
            CEGIS->>DB: append_async(AuditRecord)
            CEGIS-->>Caller: CEGISResult(converged=True, CONVERGED)
        end
    end
    CEGIS-->>Caller: CEGISResult(converged=False, ESCALATED_MANUAL, proposal=None)
```

---

## 5. Node 1: Warehouse Inbound & Z3 Slotting Gate (`v0.2.0` — `LOG-FEAT-003` & `LOG-FEAT-004`)

`warehouse.py` implements the Node 1 (Warehouse Inbound) boundary as two strictly verified stages feeding the Order Lifecycle FSM and `DuckDBAuditStore`:

1. **Semantic + Deterministic Receiving Reconciliation (`LOG-FEAT-003`):**
   - `reconcile_receiving_asn(...)` matches messy `ReceivingLogLine` descriptions and optional `scanned_sku_hint` values against the authoritative `SKUSpec` catalog using exact SKU-ID lookup followed by normalized token + Levenshtein-ratio scoring with an explicit ambiguity margin (`DEFAULT_MATCH_THRESHOLD=0.72`, `DEFAULT_AMBIGUITY_MARGIN=0.08`).
   - Ambiguous free-text lines optionally delegate to `CEGISOrchestrator` (`SemanticSKUMatchProposal`) where the symbolic gate blocks hallucinated `sku_id` values (`UNKNOWN_SKU_ID:*`), enforces line-ID alignment and minimum confidence, and permits honest fail-closed abstention (`matched_sku_id=None` -> `UNRECOGNIZED`).
   - Matched quantities are aggregated per SKU against `ASNLine` expectations with exact arithmetic conservation (`variance_qty == received_qty - expected_qty`), classifying each line as `MATCHED`, `SHORTAGE`, `OVERAGE`, or `UNRECOGNIZED`. Any discrepancy synthesizes a deterministic `OrderState.HOLD_DISCREPANCY` event; full match synthesizes an `OrderState.SLOTTED` candidate event.
2. **Z3 SMT Warehouse Slotting Gate & Optimizer (`LOG-FEAT-004`):**
   - `verify_slotting_z3(...)` encodes the candidate `SlottingProposal` as concrete assignments into `z3.Solver()` (`unsat_core=True`) and evaluates all five physical/regulatory invariants as tracked assumptions using exact rational `z3.RealVal` arithmetic (preventing binary float drift). Iterative assumption removal extracts the complete, deterministic sorted `unsat_core()` across all violated rules.
   - `synthesize_optimal_slotting(...)` solves the full assignment search problem via `z3.Optimize()`, minimizing dock-to-bin aisle/bay travel distance and keeping co-occurring SKUs (`co_occurrence_group`) in the same aisle and adjacent bays (`|bay_i - bay_j| <= 1`), with deterministic lexicographic tie-breaking and immediate `verify_slotting_z3(...)` cross-verification.
   - `run_slotting_cegis(...)` wires `verify_slotting_z3(...)` into `CEGISOrchestrator` so `UNSAT` LLM slotting proposals self-repair from Z3 `unsat_core()` labels within `max_iters`, failing closed (`ESCALATED_MANUAL`) on impossible warehouse states.

### 5.1 Warehouse Inbound & Slotting Pipeline

```mermaid
flowchart LR
    ASN["ASNLine + SKUSpec Catalog"] --> Recon["reconcile_receiving_asn()"]
    Logs["Messy ReceivingLogLine"] --> Det["Token + Levenshtein Matcher"]
    Det -->|"High Margin Match"| Recon
    Det -->|"Ambiguous"| SemCEGIS["Optional CEGIS Semantic Fallback"]
    SemCEGIS -->|"Catalog-Verified SKU or Abstain"| Recon
    Recon -->|"Any Variance / Unrecognized"| Hold["OrderEvent: HOLD_DISCREPANCY"]
    Recon -->|"All MATCHED"| SlotGate["Z3 Slotting Gate (verify_slotting_z3 / run_slotting_cegis)"]
    Opt["synthesize_optimal_slotting() (z3.Optimize)"] --> SlotGate
    SlotGate -->|"SAT"| Slotted["OrderEvent: SLOTTED -> OrderLifecycleFSM"]
    SlotGate -->|"UNSAT + unsat_core()"| Repair["CEGIS Repair Loop / ESCALATED_MANUAL"]
    SlotGate -.->|"AuditRecord"| Audit[("DuckDBAuditStore")]
```

### 5.2 Z3 Constraint Encoding Table (`LOG-FEAT-004`)

Let $x_{i,b} \in \mathbb{B}$ denote assigning SKU $i \in S$ (with quantity $q_i \ge 1$) to bin $b \in B$, and let $w_i, v_i \in \mathbb{Q}_{>0}$ be exact `z3.RealVal` unit weight (kg) and volume ($\text{cm}^3$) derived from `Decimal(str(...))`. Let $\text{is\_fragile}(i) \iff i.\text{fragile} \lor (i.\text{cargo\_class} = \text{fragile})$, $\text{is\_heavy}(i) \iff (i.\text{unit\_weight\_kg} > 10.0) \lor (i.\text{cargo\_class} = \text{heavy})$, and $\text{is\_chem}(i) \iff i.\text{cargo\_class} \in \{\text{chemical}, \text{hazmat}\}$.

| Rule # | Invariant | Formal Z3 SMT Encoding | Tracked `unsat_core()` Label Pattern |
| :--- | :--- | :--- | :--- |
| **1a** | Catalog & Bin Existence | Rejects unknown SKU/bin IDs and duplicate SKU lines via tracked `BoolVal(False)` | `UNKNOWN_SKU:{sku}`, `UNKNOWN_BIN:{sku}:{bin}`, `DUPLICATE_SKU_ASSIGNMENT:{sku}` |
| **1b** | Exactly-One Bin per SKU | $\forall i \in S:\; \sum_{b \in B} \text{If}(x_{i,b}, 1, 0) = 1$ (and $q_i = q_i^{\text{expected}}$ when provided) | `EXACTLY_ONE_BIN:{sku}`, `QUANTITY_MISMATCH:{sku}` |
| **2** | Thermal Zone Compatibility | $\forall i \in S, b \in B:\; (i.\text{temp\_zone} \neq b.\text{temp\_zone}) \implies \neg x_{i,b}$ | `TEMP_ZONE_MISMATCH:{sku}:{bin}` |
| **3a** | Bin Cumulative Weight Cap | $\forall b \in B:\; W_b^{\text{cur}} + \sum_{i \in S} \text{If}(x_{i,b}, w_i \cdot q_i, 0) \le W_b^{\max}$ | `WEIGHT_CAP_EXCEEDED:{bin}` |
| **3b** | Bin Cumulative Volume Cap | $\forall b \in B:\; V_b^{\text{cur}} + \sum_{i \in S} \text{If}(x_{i,b}, v_i \cdot q_i, 0) \le V_b^{\max}$ | `VOLUME_CAP_EXCEEDED:{bin}` |
| **4** | Chemical/Hazmat vs. Food Segregation | $\forall b \in B, \forall (i,j) \in S^2:\; (\text{is\_chem}(i) \land \text{is\_food}(j)) \implies \neg(x_{i,b} \land x_{j,b})$ | `SEGREGATION_CHEM_FOOD:{bin}:{chem_sku}:{food_sku}` |
| **5a** | Fragile Bin Eligibility | $\forall i \in S, b \in B:\; (\text{is\_fragile}(i) \land \neg b.\text{allow\_fragile}) \implies \neg x_{i,b}$ | `FRAGILE_BIN_FORBIDDEN:{sku}:{bin}` |
| **5b** | Fragile vs. Heavy Segregation | $\forall b \in B, \forall i \neq j \in S:\; (\text{is\_fragile}(i) \land \text{is\_heavy}(j)) \implies \neg(x_{i,b} \land x_{j,b})$ | `SEGREGATION_HEAVY_FRAGILE:{bin}:{fragile_sku}:{heavy_sku}` |
| **6** | `z3.Optimize()` Objective | $\min \sum_i \big(10(a_i - 1) + (p_i - 1)\big) + \sum_{\text{co-occ}(i,j)} \big(P_{\text{non-adj}} + 10|a_i-a_j| + |p_i-p_j|\big)$ | Lexicographic tie-break on sorted bin index; cross-checked by `verify_slotting_z3()` |

---

## 6. Node 2: Cross-Border Customs Taxonomy Mapper & Z3 Compliance Gate (`v0.3.0` — `LOG-FEAT-005` & `LOG-FEAT-006`)

`customs.py` implements the Node 2 (Cross-Border Customs) brokerage boundary as two strictly verified stages feeding `OrderLifecycleFSM` (`SLOTTED` -> `CUSTOMS_CLEARED` / `HOLD_CUSTOMS`) and `DuckDBAuditStore`:

1. **Semantic + Deterministic HS/TARIC Taxonomy Mapper (`LOG-FEAT-005`):**
   - `DEFAULT_HS_TAXONOMY` provides an authoritative local `HSTaxonomyEntry` registry (`hs_code` 6–10 digits `^[0-9]{6,10}$`, 2-digit `chapter` prefix guard, `required_attributes`, `max_battery_wh`, `prohibited_destinations`, and `requires_export_license`) covering electronics & lithium batteries (Ch. 85), textiles & apparel (Ch. 61–62), foodstuffs/coffee/tea/supplements (Ch. 09, 21), cosmetics & industrial chemicals (Ch. 33, 38), and dual-use/restricted optics & ICs (Ch. 85, 90).
   - `map_customs_taxonomy_deterministic(...)` scores each `CustomsProductInput` via normalized keyword/token matching, singular/Levenshtein fuzzy tolerance, deterministic description attribute extraction (`battery_wh`, `un_code`, fiber percentages), and chapter attribute-signature alignment. It emits a strictly descending top-K `CustomsMappingResult` (`DEFAULT_CUSTOMS_TOP_K=3`) and enforces both minimum confidence (`DEFAULT_CUSTOMS_CONFIDENCE_THRESHOLD=0.75`) and ambiguity margin (`DEFAULT_CUSTOMS_AMBIGUITY_MARGIN=0.08`) before selecting a candidate.
   - Ambiguous or low-confidence lines optionally delegate to `run_customs_mapping_cegis(...)` (`CEGISOrchestrator` on `PipelineNode.CUSTOMS_TAXONOMY`), whose symbolic gate blocks hallucinated tariff codes (`UNKNOWN_HS_CODE:*`), line-ID drift (`LINE_ID_MISMATCH:*`), and low confidence (`LOW_MAPPING_CONFIDENCE:*`), logging every repair iteration into `DuckDBAuditStore` and failing closed when `max_iters` is exhausted.
2. **Z3 SMT Customs Compliance Gate (`LOG-FEAT-006`):**
   - `verify_customs_z3(...)` encodes every declaration line and shipment-level monetary/weight conservation invariant into `z3.Solver(unsat_core=True)` using exact `Decimal` -> `z3.RealVal` rational arithmetic (zero binary float drift). Merchant `product.attributes` strictly override LLM-extracted attributes so untrusted proposals cannot mask known non-compliant values.
   - Iterative assumption removal extracts the complete, deterministic sorted `unsat_core()` across all violated rules and pairs it with concise human-readable `violations` inside `CustomsComplianceVerdict`.
   - `evaluate_customs_clearance(...)` (pure sync) and `evaluate_customs_clearance_async(...)` (with optional `ProposalClient` CEGIS fallback) wire mapping, `verify_customs_z3(...)`, `synthesize_customs_event(...)`, `apply_customs_event(...)`, and append-only `DuckDBAuditStore` audit logging into a single fail-closed `CustomsClearanceReport`.

### 6.1 Cross-Border Customs Mapping & Compliance Pipeline

```mermaid
flowchart LR
    Prod["CustomsProductInput + HSTaxonomyEntry Registry"] --> DetMap["map_customs_taxonomy_deterministic()"]
    DetMap -->|"High Confidence & Margin"| Gate["Z3 Compliance Gate (verify_customs_z3)"]
    DetMap -->|"Ambiguous / Below Threshold"| CegisMap["Optional CEGIS Mapper (run_customs_mapping_cegis)"]
    CegisMap -->|"Verified HS/TARIC"| Gate
    CegisMap -->|"ESCALATED_MANUAL / Abstain"| Hold["OrderEvent: HOLD_CUSTOMS"]
    Gate -->|"SAT"| Cleared["OrderEvent: CUSTOMS_CLEARED -> OrderLifecycleFSM"]
    Gate -->|"UNSAT + unsat_core()"| Hold
    CegisMap -.->|"AuditRecord"| Audit[("DuckDBAuditStore")]
    Gate -.->|"AuditRecord"| Audit
```

### 6.2 Z3 Compliance Constraint Encoding Table (`LOG-FEAT-006`)

Let $L$ be the sorted set of declaration lines (`line_id`), $R$ be the authoritative `HSTaxonomyEntry` registry, $w_\ell, v_\ell \in \mathbb{Q}$ be exact `z3.RealVal` net weight (kg) and FX-converted line value in EUR derived from `Decimal`, and $T_{\text{dm}} \in \mathbb{Q}_{\ge 0}$ be the corridor *de minimis* threshold in EUR.

| Rule # | Invariant | Formal Z3 SMT Encoding | Tracked `unsat_core()` Label Pattern |
| :--- | :--- | :--- | :--- |
| **1a** | Line Alignment & Confidence | Rejects unknown/duplicate/missing line proposals; optional $c_\ell \ge c_{\min}$ | `UNKNOWN_LINE_ID:{line}`, `DUPLICATE_LINE_PROPOSAL:{line}`, `MISSING_PROPOSAL:{line}`, `LOW_CONFIDENCE:{line}` |
| **1b** | Registry Existence & Prefix | $h_\ell \in R \land (\text{entry}(h_\ell).\text{chapter} = h_\ell[0..2])$ | `UNKNOWN_HS_CODE:{line}:{hs_code}`, `HIERARCHY_MISMATCH:{line}:{hs_code}` |
| **2a** | Textile Fiber Completeness (Ch. 61–62) | $\forall f \in F_\ell:\; 0 < p_{\ell,f} \le 100 \;\land\; \sum_{f \in F_\ell} p_{\ell,f} = 100$ | `MISSING_ATTRIBUTE:{line}:fiber_composition`, `INVALID_FIBER_COMPOSITION:{line}`, `INVALID_FIBER_PCT:{line}:{fiber}`, `TEXTILE_COMPOSITION_NOT_100:{line}` |
| **2b** | Lithium Battery Wh & UN Code (Ch. 85) | $0 < \text{wh}_\ell \le \text{max\_battery\_wh}(h_\ell) \;\land\; \text{un}_\ell \in \{\text{UN3480},\text{UN3481},\text{UN3090},\text{UN3091}\}$ | `MISSING_ATTRIBUTE:{line}:battery_wh`, `INVALID_BATTERY_WH:{line}`, `BATTERY_WH_EXCEEDED:{line}`, `INVALID_UN_CODE:{line}` |
| **2c** | Chapter Required Attributes | $\forall a \in \text{entry}(h_\ell).\text{required\_attributes}:\; \text{present}(\ell, a)$ | `MISSING_ATTRIBUTE:{line}:{attr}` |
| **3a** | Destination Embargo / Prohibited Goods | $\text{dest}_\ell \notin \text{entry}(h_\ell).\text{prohibited\_destinations}$ | `PROHIBITED_DESTINATION:{line}:{country}` |
| **3b** | Mandatory Export License | $\text{entry}(h_\ell).\text{requires\_export\_license} \implies \text{has\_license}(\ell)$ | `EXPORT_LICENSE_MISSING:{line}:{hs_code}` |
| **4a** | Positive Net Weight & Line Value | $\forall \ell \in L:\; w_\ell > 0 \;\land\; v_\ell > 0$ (with valid FX rate) | `NON_POSITIVE_NET_WEIGHT:{line}`, `ZERO_DECLARED_VALUE:{line}`, `UNSUPPORTED_CURRENCY:{line}:{ccy}` |
| **4b** | Value & Weight Conservation | $V_{\text{decl}} = \sum_{\ell \in L} v_\ell \land V_{\text{decl}} > 0$ (and $W_{\text{decl}} = \sum_{\ell \in L} w_\ell$ when supplied) | `VALUE_CONSERVATION_MISMATCH`, `ZERO_DECLARED_TOTAL`, `WEIGHT_CONSERVATION_MISMATCH` |
| **4c** | Corridor *De Minimis* & Declaration Caps | `duty_exempt` $\implies V_{\text{decl}} \le T_{\text{dm}}$; `formal_declaration=False` $\implies V_{\text{decl}} \le T_{\text{dm}}$; optional $V_{\text{decl}} \le V_{\text{cap}}$ | `DE_MINIMIS_EXCEEDED`, `FORMAL_DECLARATION_REQUIRED`, `DECLARATION_CAP_EXCEEDED` |

---

## 7. Node 3: Linehaul, PUDO & Returns Orchestration (`v0.4.0` — `LOG-FEAT-007`)

`routing.py` completes the Node 3 (Multi-Carrier Linehaul & PUDO) fulfillment and reverse-logistics boundary with formal Z3 graph/capability verification, deterministic multi-objective optimization, CEGIS disruption re-planning, and idempotent partner webhook progression:

1. **Domain Contracts & Synthetic Network:**
   - Immutable `Pydantic v2` models (`CarrierLeg`, `PUDOPoint`, `ShipmentRoutingRequest`, `RouteProposal`, `RouteVerdict`, `RouteSynthesisResult`, `WebhookApplicationRecord`, `WebhookBatchResult`) enforce `frozen=True`, `extra="forbid"`, ISO country codes, positive finite weights/transit hours, and exact `Decimal` EUR monetary values (`ExactDecimal`).
   - `build_default_carrier_network()` / `get_default_carrier_network()` provides a deterministic synthetic European network spanning 6 multi-leg linehaul carriers (`NORDIC-LH`, `ALPINE-FREIGHT`, `EURO-PARCEL`, `GLS-LINE`, `UPS-EU`, `FEDEX-REG`), 30 directed hub legs, and 320 heterogeneous PUDO points across 10 hubs (`DE`, `AT`, `PL`, `NL`, `FR`, `CH`, `GB`) with varied COD, returns, weight-tier, and active-status flags.
   - `apply_disruption_overrides(...)` purely transforms network state for regional hub embargoes, carrier strikes, disabled legs, or closed PUDO shops without mutating input tuples.
2. **Z3 SMT Route Gate & Lexicographic Optimizer:**
   - `verify_route_z3(...)` encodes every selected leg, hub sequence, PUDO capability, weight cap, and exact `Decimal` -> `z3.RealVal` cumulative cost/SLA bound into `z3.Solver(unsat_core=True)`, extracting the complete sorted `unsat_core()` across all violated constraints via iterative assumption removal.
   - `synthesize_optimal_route(...)` solves the multi-leg path + PUDO selection problem via `z3.Optimize()` (`opt.set("priority", "lex")`) using directed flow conservation plus Miller-Tucker-Zemlin (MTZ) hub-rank subtour elimination (`rank[dest] == rank[origin] + 1`). Lexicographic objectives minimize exact EUR cost then SLA hours (or `sla_first`), hop count, PUDO ID, and leg index, with immediate `verify_route_z3(...)` cross-verification and tracked `_diagnose_infeasible_route(...)` diagnostics on `UNSAT`.
3. **Disruption CEGIS & Idempotent Webhook FSM:**
   - `run_route_cegis(...)` wires `verify_route_z3(...)` into `CEGISOrchestrator` (`PipelineNode.ROUTING_PUDO`) so unstructured regional disruption alerts trigger bounded LLM route re-planning with `DuckDBAuditStore` persistence and fail-closed `ESCALATED_MANUAL` exit.
   - `apply_partner_webhook_batch(...)` enforces idempotent `OrderLifecycleFSM` progression across `CUSTOMS_CLEARED` -> `LINEHAUL_IN_TRANSIT` -> `AT_PUDO` -> `DELIVERED` / `COD_COLLECTED` -> `RETURN_INITIATED` -> `RETURN_IN_TRANSIT` -> `RETURN_RECEIVED`, deduplicating duplicate `event_id`s, rejecting out-of-order/terminal/cross-order webhooks without corrupting state, and appending immutable `SAT`/`UNSAT` `AuditRecord` rows to `DuckDBAuditStore`.

### 7.1 Linehaul, PUDO & Disruption Re-Planning Pipeline

```mermaid
flowchart LR
    Req["ShipmentRoutingRequest + Network (6 Carriers, 320 PUDOs)"] --> Dis["apply_disruption_overrides()"]
    Dis --> Opt["synthesize_optimal_route() (z3.Optimize lex)"]
    Dis --> Cegis["run_route_cegis() (Disruption Re-Planning)"]
    Opt --> Gate["Z3 Route Gate (verify_route_z3)"]
    Cegis --> Gate
    Gate -->|"SAT"| Dispatch["synthesize_route_dispatch_event() -> LINEHAUL_IN_TRANSIT"]
    Gate -->|"UNSAT + unsat_core()"| FailClosed["Fail-Closed / CEGIS Repair / ESCALATED_MANUAL"]
    Dispatch --> Hook["apply_partner_webhook_batch() -> OrderLifecycleFSM"]
    Hook -->|"AT_PUDO -> DELIVERED / COD_COLLECTED -> RETURN_*"| Term["Verified OrderSnapshot"]
    Gate -.->|"AuditRecord"| Audit[("DuckDBAuditStore")]
    Hook -.->|"AuditRecord"| Audit
```

### 7.2 Z3 Routing Constraint Encoding Table (`LOG-FEAT-007`)

Let $e_0, \dots, e_{k-1}$ be the ordered candidate legs in `RouteProposal`, $p$ be `selected_pudo_id`, $H$ be the integer-indexed hub set, $w \in \mathbb{Q}_{>0}$ be exact `z3.RealVal` parcel weight (kg), and $c_e \in \mathbb{Q}_{\ge 0}, t_e \in \mathbb{Z}_{>0}$ be exact leg cost (EUR) and transit hours.

| Rule # | Invariant | Formal Z3 SMT Encoding | Tracked `unsat_core()` Label Pattern |
| :--- | :--- | :--- | :--- |
| **1a** | Entity Existence & Uniqueness | Rejects unknown legs/PUDO, empty route, and repeated leg IDs via tracked `BoolVal(False)` | `UNKNOWN_LEG:{leg}`, `UNKNOWN_PUDO:{pudo}`, `EMPTY_ROUTE`, `DUPLICATE_LEG:{leg}` |
| **1b** | Origin & Destination Hub Match | $\text{orig}(e_0) = h_{\text{origin}} \;\land\; \text{dest}(e_{k-1}) = p.\text{hub\_id}$ | `ORIGIN_HUB_MISMATCH`, `DEST_HUB_MISMATCH:{pudo}` |
| **1c** | Stepwise Path Contiguity | $\forall i \in \{0..k-2\}:\; \text{dest}(e_i) = \text{orig}(e_{i+1})$ | `DISCONNECTED_LEG:{leg_i}:{leg_next}` |
| **1d** | Active Carrier Legs Only | $\forall i:\; e_i.\text{available} = \text{True}$ | `LEG_UNAVAILABLE:{leg}` |
| **1e** | Zero Cycles (Simple Path / MTZ) | Verifier: `z3.Distinct` over visited hub sequence + $\text{orig}(e_i) \neq \text{dest}(e_i)$; Optimizer: $\text{use}_e \implies r[\text{dest}(e)] = r[\text{orig}(e)] + 1$ | `CYCLE_DETECTED:{hub}` |
| **2a** | Active PUDO & Country Match | $p.\text{active} \;\land\; (p.\text{country} = \text{req}.\text{destination\_country})$ | `PUDO_INACTIVE:{pudo}`, `PUDO_COUNTRY_MISMATCH:{pudo}:{cc}` |
| **2b** | PUDO COD & Returns Capability | $(\text{req}.\text{requires\_cod} \implies p.\text{supports\_cod}) \;\land\; (\text{req}.\text{is\_return} \implies p.\text{supports\_returns})$ | `PUDO_NO_COD:{pudo}`, `PUDO_NO_RETURNS:{pudo}` |
| **2c** | PUDO Weight Limit | $w \le W_p^{\max}$ (exact `z3.RealVal`) | `PUDO_WEIGHT_EXCEEDED:{pudo}` |
| **3** | Carrier Leg Weight Limit | $\forall i:\; w \le W_{e_i}^{\max}$ (exact `z3.RealVal`) | `LEG_WEIGHT_EXCEEDED:{leg}` |
| **4a** | Exact `Decimal` Budget Cap | $\sum_{i=0}^{k-1} c_{e_i} \le B_{\max}$ (exact `Decimal` -> `z3.RealVal`) | `BUDGET_EXCEEDED` |
| **4b** | Cumulative SLA Transit Cap | $\sum_{i=0}^{k-1} t_{e_i} \le T_{\max}$ | `SLA_EXCEEDED` |
| **5** | `z3.Optimize()` Lex Objective | `opt.set("priority", "lex")`: $\min(\sum c_e, \sum t_e, \text{hops}, \text{pudo\_idx}, \text{leg\_tie})$ | Cross-checked by `verify_route_z3()`; `_diagnose_infeasible_route()` on `UNSAT` |

---

## 8. FastMCP `stdio` Server & End-to-End Portfolio Pipeline (`v0.4.0` — `LOG-FEAT-008`)

`mcp_server.py` exposes all three verified logistics domains over JSON-RPC `stdio` via `FastMCP` (`create_mcp_server(...)`, `main()` with `show_banner=False`) as a **purely deterministic symbolic `Z3` verifier and optimizer** for external MCP agents (making zero outbound Ollama/LLM HTTP calls). Callers seeking local Ollama synthesis use the Python-library `CEGISOrchestrator` + `OllamaProposalClient` (`OLLAMA_URL`) directly. `mcp_server.py` also provides a unified `run_end_to_end_order_pipeline(...)` orchestrator connecting Node 1 (Warehouse Inbound) -> Node 2 (Cross-Border Customs) -> Node 3 (Multi-Carrier Linehaul & PUDO) behind a single shared `DuckDBAuditStore`:

- **Fail-Closed Cross-Node Pipeline (`run_end_to_end_order_pipeline`):** Advances an order strictly through `CREATED` -> `ASN_RECEIVED` -> Node 1 (`reconcile_receiving_asn_deterministic` + `verify_slotting_z3`/`synthesize_optimal_slotting` -> `SLOTTED` or `HOLD_DISCREPANCY`) -> Node 2 (`evaluate_customs_clearance` -> `CUSTOMS_CLEARED` or `HOLD_CUSTOMS`) -> Node 3 (`verify_route_z3`/`synthesize_optimal_route` -> `LINEHAUL_IN_TRANSIT` -> `apply_partner_webhook_batch` for `AT_PUDO`, `DELIVERED`/`COD_COLLECTED`, and `RETURN_*`). Any `UNSAT` gate halts immediately without advancing downstream nodes while persisting every verdict in `DuckDBAuditStore`.
- **Thread-Safe MCP Tool Surface (`create_mcp_server`):** Validates every tool call with strict `Pydantic v2` models, serializes per-order `OrderSnapshot` state behind `threading.Lock`, logs monotonic `AuditRecord` rows to `DuckDBAuditStore`, and returns deterministic JSON payloads.

### 8.1 FastMCP Tool Surface & Unified Audit Topology

```mermaid
flowchart LR
    Agent["External AI Agent / MCP Client (stdio JSON-RPC)"] --> Server["FastMCP Server (create_mcp_server / main)"]
    Server --> T1["reconcile_inbound & verify_slotting (Node 1)"]
    Server --> T2["classify_customs (Node 2)"]
    Server --> T3["plan_delivery_route & apply_order_webhook (Node 3)"]
    Server --> T4["run_order_pipeline (End-to-End 1 -> 2 -> 3)"]
    Server --> T5["query_audit_trail (Read-Only Ledger Query)"]
    T1 --> Audit[("DuckDBAuditStore")]
    T2 --> Audit
    T3 --> Audit
    T4 --> Audit
    Audit --> T5
```

| MCP Tool Name | Target Node | Symbolic Gate / Engine | Audit Persistence (`DuckDBAuditStore`) |
| :--- | :--- | :--- | :--- |
| `reconcile_inbound` | Node 1 (Warehouse Inbound) | `reconcile_receiving_asn_deterministic` | `PipelineNode.INBOUND_WAREHOUSE` (`SAT`/`UNSAT`) |
| `verify_slotting` | Node 1 (Warehouse Inbound) | `verify_slotting_z3` / `synthesize_optimal_slotting` | `PipelineNode.INBOUND_WAREHOUSE` (`SAT`/`UNSAT`) |
| `classify_customs` | Node 2 (Cross-Border Customs) | `evaluate_customs_clearance` (`verify_customs_z3`) | `PipelineNode.CUSTOMS_TAXONOMY` (`SAT`/`UNSAT`) |
| `plan_delivery_route` | Node 3 (Multi-Carrier & PUDO) | `verify_route_z3` / `synthesize_optimal_route` + disruption overrides | `PipelineNode.ROUTING_PUDO` (`SAT`/`UNSAT`) |
| `apply_order_webhook` | Node 3 / Spine | `apply_partner_webhook_batch` (`OrderLifecycleFSM`) | `PipelineNode.ROUTING_PUDO` (`SAT`/`UNSAT` per event) |
| `query_audit_trail` | Core Spine | `get_trace` / `get_by_order` / `list_all` | Read-only immutable audit inspection |
| `run_order_pipeline` | Nodes 1 -> 2 -> 3 | `run_end_to_end_order_pipeline` (fail-closed cross-node) | Unified cross-node trace IDs under one `order_id` |

---

## 9. Risk and Control Matrix

| Risk ID | Threat / Failure Mode | Deterministic Control | Verification Oracle |
| :--- | :--- | :--- | :--- |
| **RSK-001** | Malformed or hallucinated LLM JSON payload | Strict `Pydantic v2` boundary schema (`frozen=True`, `extra="forbid"`, `allow_inf_nan=False`, ISO registries) | Schema validation & adversarial fuzz tests |
| **RSK-002** | Domain invariant or business rule violation | Symbolic verifier (`FSM` / `Z3` SMT gate) emitting non-empty `unsat_core()` diagnostics on `UNSAT` | `Hypothesis` property-based solver tests |
| **RSK-003** | Unbounded CEGIS repair loop or silent state corruption | Hard `max_iters` fail-closed guard (`ESCALATED_MANUAL`) & append-only `DuckDB` audit log | `httpx.MockTransport` convergence & persistence tests |
| **RSK-004** | Out-of-order or duplicate partner webhooks corrupting order state | Strict DAG `ALLOWED_TRANSITIONS` table, terminal-state lock, and idempotent `event_id` deduplication | `Hypothesis` stateful FSM testing (>= 500 event sequences) |
| **RSK-005** | Concurrent audit writes dropping rows or overwriting history | `threading.Lock` serialized transactions + `PRIMARY KEY (trace_id, iteration)` monotonic check | Multi-threaded 20-worker parallel `DuckDB` persistence test |
| **RSK-006** | Messy receiving logs or hallucinated SKU IDs causing silent inventory drift | Normalized token/Levenshtein matcher with ambiguity margin, catalog-gated `CEGIS` fallback (`UNKNOWN_SKU_ID`, honest abstain), exact variance conservation, and fail-closed `HOLD_DISCREPANCY` FSM event | Offline warehouse receiving log fixtures & `Hypothesis` quantity conservation tests |
| **RSK-007** | Unsafe warehouse bin placement (thermal breach, overload, chemical/food mixing, heavy crushing fragile) | `z3.Solver(unsat_core=True)` exact `RealVal` SMT verifier enforcing all 5 slotting invariants with complete iterative `unsat_core()` label extraction | Seeded unsafe-proposal matrix & `Hypothesis` randomized warehouse slotting tests (`0.0%` false-`SAT`) |
| **RSK-008** | Non-deterministic or stuck slotting optimization under infeasible pallets | Deterministic `z3.Optimize()` solver (sorted IDs, lexicographic tie-breaking, cross-verified by `verify_slotting_z3()`) + bounded `run_slotting_cegis()` self-repair with fail-closed `ESCALATED_MANUAL` exit | `MockTransport` CEGIS self-repair trajectories & infeasible-pallet fail-closed tests |
| **RSK-009** | Hallucinated, structurally invalid, or ambiguous HS/TARIC tariff codes causing border rejections | Authoritative `HSTaxonomyEntry` registry (`^[0-9]{6,10}$` + 2-digit chapter guard), top-K deterministic scorer with confidence (`0.75`) and ambiguity margin (`0.08`) gates, and `run_customs_mapping_cegis()` rejecting `UNKNOWN_HS_CODE:*` | Taxonomy contract tests, ambiguous-product benchmark, and `MockTransport` CEGIS hallucination-repair tests |
| **RSK-010** | Missing or non-compliant chapter technical declarations (textile composition != 100%, lithium battery Wh > cap or missing UN code, LLM overwriting merchant attributes) | `verify_customs_z3()` exact `Decimal` -> `z3.RealVal` SMT proofs with merchant-attribute precedence, exact 100% fiber sum conservation, and chapter battery/UN/attribute checks | Seeded compliance defect matrix & `Hypothesis` randomized fiber/battery fuzzing (`0.0%` false-`SAT`) |
| **RSK-011** | Embargoed destinations, missing export licenses, zero-value/weight drift, or *de minimis* cap breaches causing regulatory penalties | Z3 SMT enforcement of `PROHIBITED_DESTINATION:*`, `EXPORT_LICENSE_MISSING:*`, positive net weight, EUR value conservation, and *de minimis* / declaration cap rules wired fail-closed to `OrderState.HOLD_CUSTOMS` and `DuckDBAuditStore` | Corridor *de minimis* boundary tests, dual-use license/embargo tests, and end-to-end FSM + `DuckDB` audit persistence tests |
| **RSK-012** | Disconnected, cyclic, embargoed, overweight, or SLA/budget-violating linehaul routes and incapable PUDO selections (inactive shop, wrong country, missing COD or returns support) | `verify_route_z3()` exact `Decimal` -> `z3.RealVal` SMT gate + `synthesize_optimal_route()` (`z3.Optimize` lex + MTZ subtour elimination) enforcing connectivity, acyclicity, availability, PUDO capabilities, weight caps, and exact EUR/SLA bounds with complete `unsat_core()` extraction | 320-PUDO multi-carrier routing defect matrix, `Hypothesis` randomized route fuzzing (`0.0%` false-`SAT`), and optimizer optimality proofs |
| **RSK-013** | Regional carrier disruptions or out-of-order/duplicate partner webhooks corrupting delivery, COD settlement, or reverse return state | `apply_disruption_overrides()` + bounded `run_route_cegis()` disruption re-planning (fail-closed `ESCALATED_MANUAL`) + `apply_partner_webhook_batch()` enforcing idempotent `OrderLifecycleFSM` transitions and per-event `DuckDBAuditStore` audit rows | `MockTransport` disruption CEGIS re-routing tests & out-of-order/duplicate COD/returns webhook replay suites |
| **RSK-014** | External AI agents bypassing formal verification, breaking JSON-RPC `stdio` framing, or mutating order state without audit traceability | `FastMCP` `stdio` server (`show_banner=False`) with strict `Pydantic v2` tool contracts, thread-safe snapshot isolation, fail-closed `run_end_to_end_order_pipeline()`, and mandatory `DuckDBAuditStore` persistence across all tools | Real `FastMCP` `stdio` contract tests across all tools + unified Node 1 -> Node 2 -> Node 3 lifecycle audit trail verification |
