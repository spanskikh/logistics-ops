# Architecture — `logistics-ops`

> **Release Scope:** `v0.1.0` Core Domain Spine + `v0.2.0` Node 1 (Warehouse Inbound & Z3 Slotting) + `v0.3.0` Node 2 (Cross-Border Customs Taxonomy Mapper & Z3 Compliance Gate) (`FEAT-001`..`FEAT-006`)  
> **Reference Documents:** [PRODUCT_ROADMAP.md](PRODUCT_ROADMAP.md) · [ENGINEERING_PROFILE.md](ENGINEERING_PROFILE.md)

---

## 1. System Boundaries

- **Semantic Layer (`httpx` / Local `Ollama` / `MockTransport`):** Translates unstructured domain inputs into candidate JSON proposals. Treated strictly as an untrusted hypothesis generator.
- **Symbolic Layer (`Pydantic v2` + Order Lifecycle FSM + `Z3`):** Enforces immutable boundary schemas (`frozen=True`, `extra="forbid"`), finite numeric invariants, ISO country/currency codes, deterministic state transitions, and SMT satisfiability proofs with minimal `unsat_core()` counterexamples.
- **Persistence & Protocol Layer (`DuckDB` + `FastMCP`):** Serializes append-only audit verdicts in embedded `DuckDB` behind `threading.Lock` (with `asyncio.to_thread` async wrappers) and exposes verified operations over `stdio` JSON-RPC in subsequent releases.

---

## 2. Package Layout (`v0.1.0` – `v0.3.0`)

```text
src/logistics_ops/
├── __init__.py    # Public domain, FSM, store, CEGIS, warehouse, and customs exports
├── models.py      # Immutable Pydantic v2 domain models, enums, ISO & hash helpers
├── fsm.py         # Pure deterministic Order Lifecycle FSM & idempotent event replay
├── store.py       # Thread-safe append-only DuckDB audit store (sync + asyncio.to_thread)
├── cegis.py       # Bounded CEGIS orchestrator & httpx/Ollama proposal client protocol
├── warehouse.py   # Node 1 (Knuspr): ASN receiving reconciliation & Z3 SMT slotting gate
└── customs.py     # Node 2 (DHL): Cross-border HS/TARIC mapper & Z3 SMT compliance gate
```

| Module | Feature | Responsibility | Concurrency & Purity Contract |
| :--- | :--- | :--- | :--- |
| `models.py` | `FEAT-001` | Canonical order, parcel, money, event, and audit contracts | Pure immutable value objects (`frozen=True`, `extra="forbid"`) |
| `fsm.py` | `FEAT-001` | Directed acyclic Order Lifecycle FSM & duplicate `event_id` guard | Pure side-effect-free transition functions returning new snapshots |
| `store.py` | `FEAT-002` | Append-only `DuckDB` ledger with monotonic `(trace_id, iteration)` key | `threading.Lock` critical sections + `asyncio.to_thread` wrappers |
| `cegis.py` | `FEAT-002` | Bounded `max_iters` repair loop with fail-closed `ESCALATED_MANUAL` exit | Async `httpx` client abstraction; never mutates state on `UNSAT` |
| `warehouse.py` | `FEAT-003`, `FEAT-004` | Deterministic + CEGIS ASN reconciliation, `Z3` slotting gate & optimizer | Pure deterministic matching/SMT verification; async CEGIS wrappers |
| `customs.py` | `FEAT-005`, `FEAT-006` | Deterministic + CEGIS HS/TARIC mapper, `Z3` customs compliance gate & FSM/audit wiring | Pure exact `Decimal`/`z3.RealVal` verification; async CEGIS fallback |

---

## 3. Order Lifecycle FSM (`FEAT-001`)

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

## 4. Bounded CEGIS & Audit Verification Flow (`FEAT-002`)

Every iteration executes under a hard `max_iters` bound (default `3`), logs an immutable record (`trace_id`, `order_id`, `node`, `iteration`, `verdict`, `unsat_core_json`, `payload_hash`, `created_at_utc`) into `DuckDB`, and fails closed (`converged=False`, `status="ESCALATED_MANUAL"`, `proposal=None`) if constraints remain unsatisfied.

```mermaid
sequenceDiagram
    participant Caller as Caller / Future MCP Tool
    participant CEGIS as CEGISOrchestrator
    participant LLM as ProposalClient (Ollama / MockTransport)
    participant Gate as Pydantic v2 + Symbolic Verifier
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

## 5. Node 1: Warehouse Inbound & Z3 Slotting Gate (`v0.2.0` — `FEAT-003` & `FEAT-004`)

`warehouse.py` implements the Knuspr warehouse inbound boundary as two strictly verified stages feeding the Order Lifecycle FSM and `DuckDBAuditStore`:

1. **Semantic + Deterministic Receiving Reconciliation (`FEAT-003`):**
   - `reconcile_receiving_asn(...)` matches messy `ReceivingLogLine` descriptions and optional `scanned_sku_hint` values against the authoritative `SKUSpec` catalog using exact SKU-ID lookup followed by normalized token + Levenshtein-ratio scoring with an explicit ambiguity margin (`DEFAULT_MATCH_THRESHOLD=0.72`, `DEFAULT_AMBIGUITY_MARGIN=0.08`).
   - Ambiguous free-text lines optionally delegate to `CEGISOrchestrator` (`SemanticSKUMatchProposal`) where the symbolic gate blocks hallucinated `sku_id` values (`UNKNOWN_SKU_ID:*`), enforces line-ID alignment and minimum confidence, and permits honest fail-closed abstention (`matched_sku_id=None` -> `UNRECOGNIZED`).
   - Matched quantities are aggregated per SKU against `ASNLine` expectations with exact arithmetic conservation (`variance_qty == received_qty - expected_qty`), classifying each line as `MATCHED`, `SHORTAGE`, `OVERAGE`, or `UNRECOGNIZED`. Any discrepancy synthesizes a deterministic `OrderState.HOLD_DISCREPANCY` event; full match synthesizes an `OrderState.SLOTTED` candidate event.
2. **Z3 SMT Warehouse Slotting Gate & Optimizer (`FEAT-004`):**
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

### 5.2 Z3 Constraint Encoding Table (`FEAT-004`)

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

## 6. Node 2: Cross-Border Customs Taxonomy Mapper & Z3 Compliance Gate (`v0.3.0` — `FEAT-005` & `FEAT-006`)

`customs.py` implements the DHL cross-border customs brokerage boundary as two strictly verified stages feeding `OrderLifecycleFSM` (`SLOTTED` -> `CUSTOMS_CLEARED` / `HOLD_CUSTOMS`) and `DuckDBAuditStore`:

1. **Semantic + Deterministic HS/TARIC Taxonomy Mapper (`FEAT-005`):**
   - `DEFAULT_HS_TAXONOMY` provides an authoritative local `HSTaxonomyEntry` registry (`hs_code` 6–10 digits `^[0-9]{6,10}$`, 2-digit `chapter` prefix guard, `required_attributes`, `max_battery_wh`, `prohibited_destinations`, and `requires_export_license`) covering electronics & lithium batteries (Ch. 85), textiles & apparel (Ch. 61–62), foodstuffs/coffee/tea/supplements (Ch. 09, 21), cosmetics & industrial chemicals (Ch. 33, 38), and dual-use/restricted optics & ICs (Ch. 85, 90).
   - `map_customs_taxonomy_deterministic(...)` scores each `CustomsProductInput` via normalized keyword/token matching, singular/Levenshtein fuzzy tolerance, deterministic description attribute extraction (`battery_wh`, `un_code`, fiber percentages), and chapter attribute-signature alignment. It emits a strictly descending top-K `CustomsMappingResult` (`DEFAULT_CUSTOMS_TOP_K=3`) and enforces both minimum confidence (`DEFAULT_CUSTOMS_CONFIDENCE_THRESHOLD=0.75`) and ambiguity margin (`DEFAULT_CUSTOMS_AMBIGUITY_MARGIN=0.08`) before selecting a candidate.
   - Ambiguous or low-confidence lines optionally delegate to `run_customs_mapping_cegis(...)` (`CEGISOrchestrator` on `PipelineNode.CUSTOMS_TAXONOMY`), whose symbolic gate blocks hallucinated tariff codes (`UNKNOWN_HS_CODE:*`), line-ID drift (`LINE_ID_MISMATCH:*`), and low confidence (`LOW_MAPPING_CONFIDENCE:*`), logging every repair iteration into `DuckDBAuditStore` and failing closed when `max_iters` is exhausted.
2. **Z3 SMT Customs Compliance Gate (`FEAT-006`):**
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

### 6.2 Z3 Compliance Constraint Encoding Table (`FEAT-006`)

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

## 7. Risk and Control Matrix

| Risk ID | Threat / Failure Mode | Deterministic Control | Verification Oracle |
| :--- | :--- | :--- | :--- |
| **RSK-001** | Malformed or hallucinated LLM JSON payload | Strict `Pydantic v2` boundary schema (`frozen=True`, `extra="forbid"`, `allow_inf_nan=False`, ISO registries) | Schema validation & adversarial fuzz tests |
| **RSK-002** | Domain invariant or business rule violation | Symbolic verifier (`FSM` / `Z3` SMT gate) emitting non-empty `unsat_core()` diagnostics on `UNSAT` | `Hypothesis` property-based solver tests |
| **RSK-003** | Unbounded CEGIS repair loop or silent state corruption | Hard `max_iters` fail-closed guard (`ESCALATED_MANUAL`) & append-only `DuckDB` audit log | `httpx.MockTransport` convergence & persistence tests |
| **RSK-004** | Out-of-order or duplicate partner webhooks corrupting order state | Strict DAG `ALLOWED_TRANSITIONS` table, terminal-state lock, and idempotent `event_id` deduplication | `Hypothesis` stateful FSM testing (>= 500 event sequences) |
| **RSK-005** | Concurrent audit writes dropping rows or overwriting history | `threading.Lock` serialized transactions + `PRIMARY KEY (trace_id, iteration)` monotonic check | Multi-threaded 20-worker parallel `DuckDB` persistence test |
| **RSK-006** | Messy receiving logs or hallucinated SKU IDs causing silent inventory drift | Normalized token/Levenshtein matcher with ambiguity margin, catalog-gated `CEGIS` fallback (`UNKNOWN_SKU_ID`, honest abstain), exact variance conservation, and fail-closed `HOLD_DISCREPANCY` FSM event | Offline Knuspr receiving log fixtures & `Hypothesis` quantity conservation tests |
| **RSK-007** | Unsafe warehouse bin placement (thermal breach, overload, chemical/food mixing, heavy crushing fragile) | `z3.Solver(unsat_core=True)` exact `RealVal` SMT verifier enforcing all 5 slotting invariants with complete iterative `unsat_core()` label extraction | Seeded unsafe-proposal matrix & `Hypothesis` randomized warehouse slotting tests (`0.0%` false-`SAT`) |
| **RSK-008** | Non-deterministic or stuck slotting optimization under infeasible pallets | Deterministic `z3.Optimize()` solver (sorted IDs, lexicographic tie-breaking, cross-verified by `verify_slotting_z3()`) + bounded `run_slotting_cegis()` self-repair with fail-closed `ESCALATED_MANUAL` exit | `MockTransport` CEGIS self-repair trajectories & infeasible-pallet fail-closed tests |
| **RSK-009** | Hallucinated, structurally invalid, or ambiguous HS/TARIC tariff codes causing border rejections | Authoritative `HSTaxonomyEntry` registry (`^[0-9]{6,10}$` + 2-digit chapter guard), top-K deterministic scorer with confidence (`0.75`) and ambiguity margin (`0.08`) gates, and `run_customs_mapping_cegis()` rejecting `UNKNOWN_HS_CODE:*` | Taxonomy contract tests, ambiguous-product benchmark, and `MockTransport` CEGIS hallucination-repair tests |
| **RSK-010** | Missing or non-compliant chapter technical declarations (textile composition != 100%, lithium battery Wh > cap or missing UN code, LLM overwriting merchant attributes) | `verify_customs_z3()` exact `Decimal` -> `z3.RealVal` SMT proofs with merchant-attribute precedence, exact 100% fiber sum conservation, and chapter battery/UN/attribute checks | Seeded compliance defect matrix & `Hypothesis` randomized fiber/battery fuzzing (`0.0%` false-`SAT`) |
| **RSK-011** | Embargoed destinations, missing export licenses, zero-value/weight drift, or *de minimis* cap breaches causing regulatory penalties | Z3 SMT enforcement of `PROHIBITED_DESTINATION:*`, `EXPORT_LICENSE_MISSING:*`, positive net weight, EUR value conservation, and *de minimis* / declaration cap rules wired fail-closed to `OrderState.HOLD_CUSTOMS` and `DuckDBAuditStore` | Corridor *de minimis* boundary tests, dual-use license/embargo tests, and end-to-end FSM + `DuckDB` audit persistence tests |
