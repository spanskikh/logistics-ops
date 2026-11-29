"""Node 2 (Cross-Border Customs): HS/TARIC mapper and Z3 compliance gate."""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Annotated, Any, Literal

import z3
from pydantic import BeforeValidator, Field, field_validator, model_validator

from logistics_ops.cegis import (
    CEGISConfig,
    CEGISOrchestrator,
    CEGISResult,
    ProposalClient,
    SymbolicCheckResult,
)
from logistics_ops.fsm import OrderLifecycleFSM, OrderSnapshot, TransitionResult
from logistics_ops.models import (
    AuditRecord,
    ISOCountryCode,
    Money,
    OrderEvent,
    OrderState,
    PipelineNode,
    StrictDomainModel,
    StrictFloat,
    StrictInt,
    VerificationVerdict,
    compute_payload_hash,
)
from logistics_ops.store import DuckDBAuditStore

_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
_HS_CODE_PATTERN = r"^[0-9]{6,10}$"
_CHAPTER_PATTERN = r"^[0-9]{2}$"

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_BATTERY_WH_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*wh\b", re.IGNORECASE)
_UN_CODE_RE = re.compile(r"\b(UN\s*\d{4})\b", re.IGNORECASE)
_FIBER_PCT_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*%\s*([a-z][a-z_-]{1,24})",
    re.IGNORECASE,
)
_FIBER_COLON_RE = re.compile(
    r"([a-z][a-z_-]{1,24})\s*[:=]\s*(\d+(?:\.\d+)?)\s*%?",
    re.IGNORECASE,
)

DEFAULT_CUSTOMS_TOP_K: int = 3
DEFAULT_CUSTOMS_CONFIDENCE_THRESHOLD: float = 0.75
DEFAULT_CUSTOMS_AMBIGUITY_MARGIN: float = 0.08
DEFAULT_FALLBACK_DE_MINIMIS_EUR: Decimal = Decimal("150")

VALID_LITHIUM_UN_CODES: frozenset[str] = frozenset(
    {"UN3480", "UN3481", "UN3090", "UN3091"}
)

_STOPWORDS: frozenset[str] = frozenset(
    {
        "and",
        "for",
        "from",
        "in",
        "not",
        "of",
        "or",
        "the",
        "to",
        "with",
    }
)

_NON_FIBER_PCT_KEYS: frozenset[str] = frozenset(
    {"alcohol_pct", "water_pct", "moisture_pct", "purity_pct"}
)

_TEXTILE_FIBERS: frozenset[str] = frozenset(
    {
        "acrylic",
        "bamboo",
        "cashmere",
        "cotton",
        "elastane",
        "hemp",
        "linen",
        "lyocell",
        "merino",
        "modal",
        "nylon",
        "polyamide",
        "polyester",
        "rayon",
        "silk",
        "spandex",
        "viscose",
        "wool",
    }
)

_FX_RATES_DATA: dict[str, Decimal] = {
    "AUD": Decimal("0.60"),
    "CAD": Decimal("0.67"),
    "CHF": Decimal("1.04"),
    "CNY": Decimal("0.13"),
    "CZK": Decimal("0.04"),
    "DKK": Decimal("0.134"),
    "EUR": Decimal("1"),
    "GBP": Decimal("1.17"),
    "JPY": Decimal("0.006"),
    "NOK": Decimal("0.085"),
    "PLN": Decimal("0.23"),
    "SEK": Decimal("0.088"),
    "USD": Decimal("0.92"),
}
DEFAULT_FX_RATES_TO_EUR: Mapping[str, Decimal] = MappingProxyType(_FX_RATES_DATA)

_EU_COUNTRIES: tuple[str, ...] = (
    "AT",
    "BE",
    "BG",
    "CY",
    "CZ",
    "DE",
    "DK",
    "EE",
    "ES",
    "FI",
    "FR",
    "GR",
    "HR",
    "HU",
    "IE",
    "IT",
    "LT",
    "LU",
    "LV",
    "MT",
    "NL",
    "PL",
    "PT",
    "RO",
    "SE",
    "SI",
    "SK",
)

_DE_MINIMIS_DATA: dict[str, Decimal] = {
    **{code: Decimal("150") for code in _EU_COUNTRIES},
    "AU": Decimal("600"),
    "CA": Decimal("15"),
    "CH": Decimal("65"),
    "GB": Decimal("155"),
    "JP": Decimal("65"),
    "NO": Decimal("30"),
    "US": Decimal("736"),
}
DEFAULT_DE_MINIMIS_EUR: Mapping[str, Decimal] = MappingProxyType(_DE_MINIMIS_DATA)

AttributeValue = str | int | float | Decimal | bool
MappingSource = Literal["deterministic", "cegis"]


def _utc_now() -> datetime:
    """Return the current UTC timezone-aware timestamp."""
    return datetime.now(UTC)


def _coerce_exact_decimal(value: Any) -> Decimal:
    """Convert numeric input to finite exact Decimal without float drift."""
    if isinstance(value, bool):
        raise ValueError("Boolean value is not valid for a Decimal field.")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Decimal value must be finite.")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Float value must be finite.")
        return Decimal(str(value))
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        stripped = value.strip()
        try:
            parsed = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValueError("Invalid Decimal string.") from exc
        if not parsed.is_finite():
            raise ValueError("Decimal value must be finite.")
        return parsed
    raise ValueError("Unsupported type for exact Decimal field.")


ExactDecimal = Annotated[Decimal, BeforeValidator(_coerce_exact_decimal)]


def _to_z3_real(value: Decimal | int | float) -> Any:
    """Convert an exact Decimal, int, or finite float into a Z3 RealVal."""
    dec = _coerce_exact_decimal(value)
    return z3.RealVal(str(dec))


def _validate_attribute_map(
    attributes: dict[str, AttributeValue],
) -> dict[str, AttributeValue]:
    """Validate attribute map keys and ensure finite numeric values."""
    cleaned: dict[str, AttributeValue] = {}
    for raw_key, val in attributes.items():
        key = raw_key.strip()
        if not key:
            raise ValueError("Attribute keys must be non-empty strings.")
        if isinstance(val, bool):
            cleaned[key] = val
        elif isinstance(val, float):
            if not math.isfinite(val):
                raise ValueError(f"Attribute '{key}' must be finite.")
            cleaned[key] = val
        elif isinstance(val, Decimal):
            if not val.is_finite():
                raise ValueError(f"Attribute '{key}' must be finite.")
            cleaned[key] = val
        elif isinstance(val, str):
            cleaned[key] = val.strip()
        else:
            cleaned[key] = val
    return cleaned


class HSTaxonomyEntry(StrictDomainModel):
    """Authoritative HS/TARIC nomenclature entry with chapter rules."""

    hs_code: str = Field(pattern=_HS_CODE_PATTERN)
    chapter: str = Field(pattern=_CHAPTER_PATTERN)
    description: str = Field(min_length=1, max_length=256)
    required_attributes: tuple[str, ...] = ()
    max_battery_wh: ExactDecimal | None = Field(default=None, gt=Decimal("0"))
    prohibited_destinations: frozenset[ISOCountryCode] = frozenset()
    requires_export_license: bool = False
    keywords: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _check_hierarchy_prefix(self) -> HSTaxonomyEntry:
        if self.chapter != self.hs_code[:2]:
            raise ValueError("chapter must match first two digits of hs_code.")
        for attr in self.required_attributes:
            if not attr.strip():
                raise ValueError("required_attributes entries must be non-empty.")
        return self

    @property
    def heading(self) -> str:
        """Return 4-digit HS heading prefix."""
        return self.hs_code[:4]

    @property
    def subheading(self) -> str:
        """Return 6-digit HS subheading prefix."""
        return self.hs_code[:6]

    @property
    def taric_suffix(self) -> str:
        """Return optional 7..10 digit TARIC extension suffix."""
        return self.hs_code[6:]

    @property
    def is_textile_chapter(self) -> bool:
        """Return True when entry belongs to apparel Chapters 61 or 62."""
        return self.chapter in {"61", "62"}

    @property
    def is_battery_entry(self) -> bool:
        """Return True when entry enforces lithium battery Wh rules."""
        return (
            self.max_battery_wh is not None
            or self.hs_code.startswith("8507")
            or "battery_wh" in self.required_attributes
        )


class CustomsProductInput(StrictDomainModel):
    """Merchant product line submitted for cross-border customs clearance."""

    line_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    sku_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    raw_description: str = Field(min_length=1, max_length=512)
    origin_country: ISOCountryCode
    destination_country: ISOCountryCode
    quantity: StrictInt = Field(gt=0)
    unit_value: Money
    net_weight_kg: ExactDecimal = Field(ge=Decimal("0"), le=Decimal("10000"))
    attributes: dict[str, AttributeValue] = Field(default_factory=dict)

    @field_validator("attributes")
    @classmethod
    def _check_attributes(
        cls,
        value: dict[str, AttributeValue],
    ) -> dict[str, AttributeValue]:
        return _validate_attribute_map(value)

    @property
    def line_total_value(self) -> Money:
        """Return exact Decimal line value (unit_value * quantity)."""
        return Money(
            amount=self.unit_value.amount * Decimal(self.quantity),
            currency=self.unit_value.currency,
        )


class HSCandidateProposal(StrictDomainModel):
    """Ranked HS/TARIC candidate proposal with extracted attributes."""

    line_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    hs_code: str = Field(pattern=_HS_CODE_PATTERN)
    confidence: StrictFloat = Field(ge=0.0, le=1.0)
    rationale: str = Field(default="", max_length=512)
    extracted_attributes: dict[str, AttributeValue] = Field(default_factory=dict)

    @field_validator("extracted_attributes")
    @classmethod
    def _check_extracted_attributes(
        cls,
        value: dict[str, AttributeValue],
    ) -> dict[str, AttributeValue]:
        return _validate_attribute_map(value)


class CustomsMappingResult(StrictDomainModel):
    """Top-K ranked HS/TARIC candidates and selected proposal for a line."""

    line_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    candidates: tuple[HSCandidateProposal, ...] = ()
    selected: HSCandidateProposal | None = None
    source: MappingSource = "deterministic"
    ambiguous: bool = False
    audit_trace_id: str | None = None

    @model_validator(mode="after")
    def _check_ranking_invariants(self) -> CustomsMappingResult:
        for idx, cand in enumerate(self.candidates):
            if cand.line_id != self.line_id:
                raise ValueError("Candidate line_id must match mapping line_id.")
            if idx > 0 and cand.confidence > self.candidates[idx - 1].confidence:
                raise ValueError("Candidates must be ordered by confidence desc.")
        if self.selected is not None:
            if self.selected.line_id != self.line_id:
                raise ValueError("Selected proposal line_id mismatch.")
            if self.candidates and all(
                c.hs_code != self.selected.hs_code for c in self.candidates
            ):
                raise ValueError("Selected hs_code must appear in candidates.")
        return self


class CustomsComplianceVerdict(StrictDomainModel):
    """Formal Z3 SMT compliance verdict for a customs declaration."""

    verdict: VerificationVerdict
    unsat_core: tuple[str, ...] = ()
    duty_applicable: bool
    declared_total_eur: ExactDecimal = Field(ge=Decimal("0"))
    de_minimis_threshold_eur: ExactDecimal = Field(ge=Decimal("0"))
    violations: tuple[str, ...] = ()
    diagnostics: str = ""

    @model_validator(mode="after")
    def _check_verdict_consistency(self) -> CustomsComplianceVerdict:
        if self.verdict == VerificationVerdict.SCHEMA_ERROR:
            raise ValueError("CustomsComplianceVerdict allows SAT or UNSAT only.")
        if self.verdict == VerificationVerdict.SAT:
            if self.unsat_core or self.violations:
                raise ValueError("SAT verdict must have empty core and violations.")
        else:
            if not self.unsat_core:
                raise ValueError("UNSAT verdict requires non-empty unsat_core.")
            if not self.violations:
                raise ValueError("UNSAT verdict requires non-empty violations.")
        return self

    def to_symbolic_check_result(self) -> SymbolicCheckResult:
        """Convert this compliance verdict into a CEGIS SymbolicCheckResult."""
        if self.verdict == VerificationVerdict.SAT:
            return SymbolicCheckResult.sat(diagnostics=self.diagnostics)
        return SymbolicCheckResult.unsat(
            unsat_core=self.unsat_core,
            diagnostics=self.diagnostics,
        )


class CustomsClearanceReport(StrictDomainModel):
    """End-to-end customs clearance report with synthesized FSM event."""

    order_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    mapping_results: tuple[CustomsMappingResult, ...]
    verdict: CustomsComplianceVerdict
    recommended_target_state: OrderState
    synthesized_event: OrderEvent
    used_semantic_fallback: bool = False
    audit_trace_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _check_report_invariants(self) -> CustomsClearanceReport:
        allowed_targets = {OrderState.CUSTOMS_CLEARED, OrderState.HOLD_CUSTOMS}
        if self.recommended_target_state not in allowed_targets:
            raise ValueError("Target must be CUSTOMS_CLEARED or HOLD_CUSTOMS.")
        expected = (
            OrderState.CUSTOMS_CLEARED
            if self.verdict.verdict == VerificationVerdict.SAT
            else OrderState.HOLD_CUSTOMS
        )
        if self.recommended_target_state != expected:
            raise ValueError("recommended_target_state conflicts with verdict.")
        if self.synthesized_event.order_id != self.order_id:
            raise ValueError("synthesized_event.order_id must match order_id.")
        if self.synthesized_event.target_state != self.recommended_target_state:
            raise ValueError("synthesized_event target conflicts with report.")
        return self


DEFAULT_HS_TAXONOMY: tuple[HSTaxonomyEntry, ...] = (
    HSTaxonomyEntry(
        hs_code="8507600090",
        chapter="85",
        description="Lithium-ion electric accumulators and power banks",
        required_attributes=("battery_wh", "un_code"),
        max_battery_wh=Decimal("100"),
        prohibited_destinations=frozenset({"IR", "KP", "SY"}),
        requires_export_license=False,
        keywords=(
            "accumulator",
            "bank",
            "battery",
            "cell",
            "li-ion",
            "lithium",
            "mah",
            "power",
            "powerbank",
            "rechargeable",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="8517130000",
        chapter="85",
        description="Smartphones and cellular handsets with lithium battery",
        required_attributes=("battery_wh", "un_code"),
        max_battery_wh=Decimal("100"),
        prohibited_destinations=frozenset({"IR", "KP", "SY"}),
        requires_export_license=False,
        keywords=(
            "5g",
            "android",
            "cellular",
            "handset",
            "iphone",
            "mobile",
            "phone",
            "smartphone",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="8518300090",
        chapter="85",
        description="Wireless headphones and bluetooth audio headsets",
        required_attributes=("battery_wh", "un_code"),
        max_battery_wh=Decimal("100"),
        prohibited_destinations=frozenset({"IR", "KP", "SY"}),
        requires_export_license=False,
        keywords=(
            "audio",
            "bluetooth",
            "earbuds",
            "earphones",
            "headphones",
            "headset",
            "wireless",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="8504409590",
        chapter="85",
        description="USB-C AC/DC power adapters and static converters",
        required_attributes=("voltage_v",),
        max_battery_wh=None,
        prohibited_destinations=frozenset({"IR", "KP", "SY"}),
        requires_export_license=False,
        keywords=(
            "ac",
            "adapter",
            "charger",
            "converter",
            "dc",
            "plug",
            "supply",
            "usb",
            "usbc",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="6109100010",
        chapter="61",
        description="Knitted cotton T-shirts and singlets",
        required_attributes=("fiber_composition",),
        max_battery_wh=None,
        prohibited_destinations=frozenset({"KP"}),
        requires_export_license=False,
        keywords=(
            "cotton",
            "jersey",
            "knitted",
            "shirt",
            "singlet",
            "tee",
            "tshirt",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="6110209100",
        chapter="61",
        description="Knitted sweaters, pullovers, and hoodies of cotton",
        required_attributes=("fiber_composition",),
        max_battery_wh=None,
        prohibited_destinations=frozenset({"KP"}),
        requires_export_license=False,
        keywords=(
            "cardigan",
            "fleece",
            "hoodie",
            "knitwear",
            "pullover",
            "sweater",
            "sweatshirt",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="6203423100",
        chapter="62",
        description="Woven denim trousers and cotton jeans",
        required_attributes=("fiber_composition",),
        max_battery_wh=None,
        prohibited_destinations=frozenset({"KP"}),
        requires_export_license=False,
        keywords=(
            "chinos",
            "denim",
            "jeans",
            "pants",
            "trousers",
            "woven",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="6201401000",
        chapter="62",
        description="Woven man-made fiber jackets and raincoats",
        required_attributes=("fiber_composition",),
        max_battery_wh=None,
        prohibited_destinations=frozenset({"KP"}),
        requires_export_license=False,
        keywords=(
            "anorak",
            "coat",
            "jacket",
            "nylon",
            "outerwear",
            "parka",
            "polyester",
            "raincoat",
            "windbreaker",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="0901210000",
        chapter="09",
        description="Roasted arabica coffee beans, not decaffeinated",
        required_attributes=("shelf_life_days",),
        max_battery_wh=None,
        prohibited_destinations=frozenset(),
        requires_export_license=False,
        keywords=(
            "arabica",
            "beans",
            "caffeine",
            "coffee",
            "espresso",
            "ground",
            "roasted",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="0902100000",
        chapter="09",
        description="Green tea leaves in retail packages",
        required_attributes=("shelf_life_days",),
        max_battery_wh=None,
        prohibited_destinations=frozenset(),
        requires_export_license=False,
        keywords=(
            "green",
            "herbal",
            "infusion",
            "leaves",
            "matcha",
            "oolong",
            "tea",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="2106909845",
        chapter="21",
        description="Food supplements, vitamins, and protein powders",
        required_attributes=("ingredients_declared", "shelf_life_days"),
        max_battery_wh=None,
        prohibited_destinations=frozenset(),
        requires_export_license=False,
        keywords=(
            "capsule",
            "food",
            "nutrition",
            "powder",
            "protein",
            "supplement",
            "vitamin",
            "whey",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="3304990000",
        chapter="33",
        description="Skincare creams, serums, and beauty cosmetics",
        required_attributes=("ingredients_declared", "volume_ml"),
        max_battery_wh=None,
        prohibited_destinations=frozenset({"KP"}),
        requires_export_license=False,
        keywords=(
            "balm",
            "beauty",
            "cosmetic",
            "cream",
            "facial",
            "hydrating",
            "lotion",
            "moisturizer",
            "serum",
            "skincare",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="3303001000",
        chapter="33",
        description="Perfumes and alcoholic eau de parfum sprays",
        required_attributes=("alcohol_pct", "volume_ml"),
        max_battery_wh=None,
        prohibited_destinations=frozenset({"IR", "KP"}),
        requires_export_license=False,
        keywords=(
            "cologne",
            "eau",
            "fragrance",
            "parfum",
            "perfume",
            "scent",
            "spray",
            "toilette",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="3824999699",
        chapter="38",
        description="Industrial chemical reagents and lab solvents",
        required_attributes=("sds_present", "cas_number"),
        max_battery_wh=None,
        prohibited_destinations=frozenset({"BY", "IR", "KP", "RU", "SY"}),
        requires_export_license=True,
        keywords=(
            "acid",
            "catalyst",
            "chemical",
            "industrial",
            "lab",
            "laboratory",
            "reagent",
            "solvent",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="8542319000",
        chapter="85",
        description="High-performance FPGA and cryptographic processor ICs",
        required_attributes=("eccn_code",),
        max_battery_wh=None,
        prohibited_destinations=frozenset({"BY", "IR", "KP", "RU", "SY"}),
        requires_export_license=True,
        keywords=(
            "asic",
            "chip",
            "cryptographic",
            "dualuse",
            "encryption",
            "fpga",
            "microchip",
            "processor",
        ),
    ),
    HSTaxonomyEntry(
        hs_code="9013200000",
        chapter="90",
        description="High-power optical lasers and thermal imaging optics",
        required_attributes=("eccn_code", "wavelength_nm"),
        max_battery_wh=None,
        prohibited_destinations=frozenset({"BY", "IR", "KP", "RU", "SY"}),
        requires_export_license=True,
        keywords=(
            "dualuse",
            "imaging",
            "infrared",
            "laser",
            "nightvision",
            "optic",
            "optical",
            "sensor",
            "thermal",
        ),
    ),
)


def get_default_hs_taxonomy() -> tuple[HSTaxonomyEntry, ...]:
    """Return the built-in authoritative HS/TARIC taxonomy registry."""
    return DEFAULT_HS_TAXONOMY


def get_de_minimis_threshold_eur(destination_country: str) -> Decimal:
    """Return corridor de minimis threshold in EUR for a destination."""
    return DEFAULT_DE_MINIMIS_EUR.get(
        destination_country.upper(),
        DEFAULT_FALLBACK_DE_MINIMIS_EUR,
    )


def _index_taxonomy(
    taxonomy: Sequence[HSTaxonomyEntry],
) -> dict[str, HSTaxonomyEntry]:
    """Validate non-empty unique HS/TARIC registry and index by hs_code."""
    if not taxonomy:
        raise ValueError("taxonomy registry must not be empty.")
    registry: dict[str, HSTaxonomyEntry] = {}
    for entry in taxonomy:
        if entry.hs_code in registry:
            raise ValueError(f"Duplicate hs_code in taxonomy: {entry.hs_code}")
        registry[entry.hs_code] = entry
    return registry


def _normalize_tokens(text: str) -> tuple[str, ...]:
    """Normalize text into deduplicated lowercase alphanumeric tokens."""
    cleaned = _NON_ALNUM_RE.sub(" ", text.lower()).strip()
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in cleaned.split():
        if raw in _STOPWORDS or len(raw) < 2:
            continue
        if raw not in seen:
            seen.add(raw)
            tokens.append(raw)
    return tuple(tokens)


def _levenshtein_ratio(left: str, right: str) -> float:
    """Compute normalized Levenshtein similarity ratio in [0.0, 1.0]."""
    if left == right:
        return 1.0
    max_len = max(len(left), len(right))
    if max_len == 0:
        return 1.0
    if len(left) < len(right):
        left, right = right, left
    prev_row = list(range(len(right) + 1))
    for i, ch_l in enumerate(left, start=1):
        curr_row = [i]
        for j, ch_r in enumerate(right, start=1):
            cost = 0 if ch_l == ch_r else 1
            curr_row.append(
                min(curr_row[j - 1] + 1, prev_row[j] + 1, prev_row[j - 1] + cost)
            )
        prev_row = curr_row
    return max(0.0, min(1.0, 1.0 - (prev_row[-1] / float(max_len))))


def _token_match_score(token: str, vocab: Sequence[str]) -> float:
    """Return best exact, singularized, or fuzzy match score for one token."""
    if not vocab:
        return 0.0
    best = 0.0
    t_stem = token[:-1] if len(token) > 3 and token.endswith("s") else token
    for term in vocab:
        if token == term:
            return 1.0
        term_stem = term[:-1] if len(term) > 3 and term.endswith("s") else term
        if t_stem == term_stem:
            best = max(best, 0.96)
            continue
        ratio = _levenshtein_ratio(token, term)
        if ratio >= 0.80:
            best = max(best, ratio * 0.90)
    return best


def _has_fiber_attributes(attrs: Mapping[str, AttributeValue]) -> bool:
    """Return True if attrs specifies fiber_composition or fiber *_pct keys."""
    if "fiber_composition" in attrs:
        return True
    return any(
        key.endswith("_pct") and key not in _NON_FIBER_PCT_KEYS
        for key in attrs
    )


def extract_attributes_from_description(
    raw_description: str,
    existing_attributes: Mapping[str, AttributeValue] | None = None,
) -> dict[str, AttributeValue]:
    """Extract deterministic technical customs attributes from description."""
    existing = existing_attributes or {}
    extracted: dict[str, AttributeValue] = {}

    if "battery_wh" not in existing:
        wh_match = _BATTERY_WH_RE.search(raw_description)
        if wh_match is not None:
            extracted["battery_wh"] = Decimal(wh_match.group(1))

    if "un_code" not in existing:
        un_match = _UN_CODE_RE.search(raw_description)
        if un_match is not None:
            extracted["un_code"] = un_match.group(1).replace(" ", "").upper()

    if not _has_fiber_attributes(existing):
        fiber_pairs: list[tuple[str, Decimal]] = []
        for match in _FIBER_PCT_RE.finditer(raw_description):
            pct = Decimal(match.group(1))
            fiber = match.group(2).lower()
            if fiber in _TEXTILE_FIBERS:
                fiber_pairs.append((fiber, pct))
        if fiber_pairs:
            for fiber, pct in fiber_pairs:
                extracted[f"{fiber}_pct"] = pct
            comp_parts = [f"{fiber}:{pct}" for fiber, pct in fiber_pairs]
            extracted["fiber_composition"] = ",".join(comp_parts)

    return extracted


def _entry_vocabulary(entry: HSTaxonomyEntry) -> tuple[str, ...]:
    """Combine normalized description tokens and explicit keywords."""
    desc_tokens = _normalize_tokens(entry.description)
    kw_tokens: list[str] = []
    for kw in entry.keywords:
        kw_tokens.extend(_normalize_tokens(kw))
        compact = _NON_ALNUM_RE.sub("", kw.lower())
        if len(compact) >= 2:
            kw_tokens.append(compact)
    seen: set[str] = set()
    combined: list[str] = []
    for tok in (*desc_tokens, *kw_tokens):
        if tok not in seen:
            seen.add(tok)
            combined.append(tok)
    return tuple(combined)


def _merge_effective_attributes(
    product: CustomsProductInput,
    extracted: Mapping[str, AttributeValue],
) -> dict[str, AttributeValue]:
    """Merge extracted attributes with merchant product.attributes precedence."""
    merged: dict[str, AttributeValue] = {}
    product_has_fibers = _has_fiber_attributes(product.attributes)
    for key, val in extracted.items():
        is_fiber_key = key == "fiber_composition" or (
            key.endswith("_pct") and key not in _NON_FIBER_PCT_KEYS
        )
        if product_has_fibers and is_fiber_key:
            continue
        merged[key] = val
    merged.update(product.attributes)
    return merged


def _attribute_signature_adjustment(
    effective_attrs: Mapping[str, AttributeValue],
    entry: HSTaxonomyEntry,
) -> float:
    """Compute bounded attribute-signature bonus or conflict adjustment."""
    has_battery = "battery_wh" in effective_attrs or "un_code" in effective_attrs
    has_fiber = _has_fiber_attributes(effective_attrs)
    has_eccn = "eccn_code" in effective_attrs
    has_sds = "sds_present" in effective_attrs or "cas_number" in effective_attrs
    has_alcohol = "alcohol_pct" in effective_attrs

    adjustment = 0.0
    if entry.required_attributes:
        matched_req = 0
        for req in entry.required_attributes:
            if req == "fiber_composition":
                if has_fiber:
                    matched_req += 1
            elif req in effective_attrs:
                matched_req += 1
        adjustment += 0.18 * (matched_req / float(len(entry.required_attributes)))

    if has_battery and not entry.is_battery_entry and entry.chapter != "85":
        adjustment -= 0.18
    if has_fiber and not entry.is_textile_chapter:
        adjustment -= 0.18
    if has_eccn and not entry.requires_export_license:
        adjustment -= 0.12
    if has_sds and entry.chapter != "38":
        adjustment -= 0.15
    if has_alcohol and entry.chapter != "33":
        adjustment -= 0.12

    return adjustment


def score_hs_candidate(
    product: CustomsProductInput,
    entry: HSTaxonomyEntry,
) -> float:
    """Score similarity in [0.0, 1.0] between product and HSTaxonomyEntry."""
    hint = product.attributes.get("hs_code_hint")
    if isinstance(hint, str) and hint.strip() == entry.hs_code:
        return 1.0

    raw_compact = _NON_ALNUM_RE.sub("", product.raw_description.lower())
    prod_tokens = list(_normalize_tokens(product.raw_description))
    if "tshirt" in raw_compact and "tshirt" not in prod_tokens:
        prod_tokens.append("tshirt")
    if "powerbank" in raw_compact and "powerbank" not in prod_tokens:
        prod_tokens.append("powerbank")
    if "dualuse" in raw_compact and "dualuse" not in prod_tokens:
        prod_tokens.append("dualuse")
    if "usbc" in raw_compact and "usbc" not in prod_tokens:
        prod_tokens.append("usbc")

    vocab = _entry_vocabulary(entry)
    if not prod_tokens or not vocab:
        return 0.0

    token_scores = [_token_match_score(tok, vocab) for tok in prod_tokens]
    hits = [s for s in token_scores if s >= 0.72]
    if not hits:
        return 0.0

    hit_sum = sum(hits)
    precision = hit_sum / float(len(prod_tokens))
    coverage = min(1.0, hit_sum / 2.2)
    lexical_score = 0.45 * precision + 0.55 * coverage

    extracted = extract_attributes_from_description(
        product.raw_description,
        product.attributes,
    )
    effective_attrs = _merge_effective_attributes(product, extracted)
    attr_adj = _attribute_signature_adjustment(effective_attrs, entry)

    total = max(0.0, min(1.0, lexical_score + attr_adj))
    return round(total, 6)


def map_customs_taxonomy_deterministic(
    product: CustomsProductInput,
    taxonomy: Sequence[HSTaxonomyEntry] = DEFAULT_HS_TAXONOMY,
    *,
    top_k: int = DEFAULT_CUSTOMS_TOP_K,
    min_confidence: float = DEFAULT_CUSTOMS_CONFIDENCE_THRESHOLD,
    ambiguity_margin: float = DEFAULT_CUSTOMS_AMBIGUITY_MARGIN,
) -> CustomsMappingResult:
    """Deterministically rank top-K HS/TARIC candidates for a product."""
    if top_k < 1:
        raise ValueError("top_k must be >= 1.")
    registry = _index_taxonomy(taxonomy)
    ordered_entries = tuple(
        sorted(registry.values(), key=lambda entry: entry.hs_code)
    )
    extracted = extract_attributes_from_description(
        product.raw_description,
        product.attributes,
    )

    scored: list[tuple[float, HSTaxonomyEntry]] = [
        (score_hs_candidate(product, entry), entry) for entry in ordered_entries
    ]
    scored.sort(key=lambda item: (-item[0], item[1].hs_code))

    candidates = tuple(
        HSCandidateProposal(
            line_id=product.line_id,
            hs_code=entry.hs_code,
            confidence=score,
            rationale=(
                f"Deterministic match to Ch.{entry.chapter} "
                f"({entry.hs_code}) score={score:.3f}."
            ),
            extracted_attributes=dict(extracted),
        )
        for score, entry in scored[:top_k]
    )

    top_cand = candidates[0]
    second_conf = candidates[1].confidence if len(candidates) > 1 else 0.0
    margin_ok = (
        len(candidates) == 1
        or (top_cand.confidence - second_conf) >= ambiguity_margin
    )
    if top_cand.confidence >= min_confidence and margin_ok:
        return CustomsMappingResult(
            line_id=product.line_id,
            candidates=candidates,
            selected=top_cand,
            source="deterministic",
            ambiguous=False,
        )
    return CustomsMappingResult(
        line_id=product.line_id,
        candidates=candidates,
        selected=None,
        source="deterministic",
        ambiguous=True,
    )


def build_customs_mapping_prompt(
    order_id: str,
    product: CustomsProductInput,
    taxonomy: Sequence[HSTaxonomyEntry] = DEFAULT_HS_TAXONOMY,
    *,
    ranked_candidates: Sequence[HSCandidateProposal] | None = None,
) -> str:
    """Build deterministic prompt for CEGIS HS/TARIC classification."""
    registry = _index_taxonomy(taxonomy)
    lines = [
        f"Classify product line into a valid HS/TARIC code for {order_id}.",
        "Return strict HSCandidateProposal JSON using only listed HS codes.",
        f"line_id: {product.line_id}",
        f"sku_id: {product.sku_id}",
        f"raw_description: {product.raw_description}",
        f"route: {product.origin_country} -> {product.destination_country}",
        f"quantity: {product.quantity}",
        f"unit_value: {product.unit_value.amount} {product.unit_value.currency}",
        f"net_weight_kg: {product.net_weight_kg}",
        f"attributes: {json.dumps(product.attributes, sort_keys=True, default=str)}",
    ]
    if ranked_candidates:
        lines.append("Top deterministic candidates:")
        for cand in ranked_candidates:
            entry = registry.get(cand.hs_code)
            desc = entry.description if entry is not None else "unknown"
            lines.append(
                f"- {cand.hs_code}: {desc} (score={cand.confidence:.3f})"
            )
    lines.append("Authoritative HS/TARIC registry:")
    for hs_code in sorted(registry.keys()):
        entry = registry[hs_code]
        req = ",".join(entry.required_attributes) or "none"
        lines.append(f"- {entry.hs_code} [Ch.{entry.chapter}] {entry.description} req={req}")
    return "\n".join(lines)


def make_customs_mapping_verifier(
    product: CustomsProductInput,
    taxonomy: Sequence[HSTaxonomyEntry] = DEFAULT_HS_TAXONOMY,
    *,
    min_confidence: float = DEFAULT_CUSTOMS_CONFIDENCE_THRESHOLD,
    verify_compliance: bool = False,
    de_minimis_threshold_eur: Decimal | None = None,
    duty_exempt: bool = False,
    formal_declaration: bool | None = None,
    max_declaration_value_eur: Decimal | None = None,
    fx_rates_to_eur: Mapping[str, Decimal] | None = None,
) -> Callable[[HSCandidateProposal], SymbolicCheckResult]:
    """Build symbolic verifier rejecting unknown HS codes and low confidence."""
    registry = _index_taxonomy(taxonomy)
    taxonomy_tuple = tuple(registry.values())

    def _verify(proposal: HSCandidateProposal) -> SymbolicCheckResult:
        reasons: list[str] = []
        if proposal.line_id != product.line_id:
            reasons.append(f"LINE_ID_MISMATCH:{proposal.line_id}")
        if proposal.hs_code not in registry:
            reasons.append(f"UNKNOWN_HS_CODE:{proposal.hs_code}")
        if proposal.confidence < min_confidence:
            reasons.append(f"LOW_MAPPING_CONFIDENCE:{product.line_id}")

        if verify_compliance and proposal.hs_code in registry:
            verdict = verify_customs_z3(
                [product],
                [proposal],
                taxonomy_tuple,
                de_minimis_threshold_eur=de_minimis_threshold_eur,
                duty_exempt=duty_exempt,
                formal_declaration=formal_declaration,
                max_declaration_value_eur=max_declaration_value_eur,
                fx_rates_to_eur=fx_rates_to_eur,
            )
            if verdict.verdict == VerificationVerdict.UNSAT:
                reasons.extend(verdict.unsat_core)

        if reasons:
            return SymbolicCheckResult.unsat(
                unsat_core=sorted(set(reasons)),
                diagnostics="HS candidate proposal failed symbolic customs gate.",
            )
        return SymbolicCheckResult.sat(
            diagnostics="HS candidate proposal verified against taxonomy registry."
        )

    return _verify


async def run_customs_mapping_cegis(
    *,
    order_id: str,
    product: CustomsProductInput,
    proposal_client: ProposalClient,
    taxonomy: Sequence[HSTaxonomyEntry] = DEFAULT_HS_TAXONOMY,
    ranked_candidates: Sequence[HSCandidateProposal] | None = None,
    min_confidence: float = DEFAULT_CUSTOMS_CONFIDENCE_THRESHOLD,
    verify_compliance: bool = False,
    de_minimis_threshold_eur: Decimal | None = None,
    duty_exempt: bool = False,
    formal_declaration: bool | None = None,
    max_declaration_value_eur: Decimal | None = None,
    fx_rates_to_eur: Mapping[str, Decimal] | None = None,
    audit_store: DuckDBAuditStore | None = None,
    cegis_config: CEGISConfig | None = None,
    trace_id: str | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> CEGISResult[HSCandidateProposal]:
    """Run bounded CEGIS HS/TARIC mapping loop rejecting unknown HS codes."""
    prompt = build_customs_mapping_prompt(
        order_id=order_id,
        product=product,
        taxonomy=taxonomy,
        ranked_candidates=ranked_candidates,
    )
    verifier = make_customs_mapping_verifier(
        product=product,
        taxonomy=taxonomy,
        min_confidence=min_confidence,
        verify_compliance=verify_compliance,
        de_minimis_threshold_eur=de_minimis_threshold_eur,
        duty_exempt=duty_exempt,
        formal_declaration=formal_declaration,
        max_declaration_value_eur=max_declaration_value_eur,
        fx_rates_to_eur=fx_rates_to_eur,
    )
    orchestrator = CEGISOrchestrator(
        proposal_model=HSCandidateProposal,
        verifier=verifier,
        client=proposal_client,
        audit_store=audit_store,
        config=cegis_config,
        clock=clock,
    )
    return await orchestrator.run(
        order_id=order_id,
        node=PipelineNode.CUSTOMS_TAXONOMY,
        base_prompt=prompt,
        trace_id=trace_id,
    )


async def map_customs_taxonomy(
    *,
    order_id: str,
    product: CustomsProductInput,
    taxonomy: Sequence[HSTaxonomyEntry] = DEFAULT_HS_TAXONOMY,
    top_k: int = DEFAULT_CUSTOMS_TOP_K,
    min_confidence: float = DEFAULT_CUSTOMS_CONFIDENCE_THRESHOLD,
    ambiguity_margin: float = DEFAULT_CUSTOMS_AMBIGUITY_MARGIN,
    proposal_client: ProposalClient | None = None,
    audit_store: DuckDBAuditStore | None = None,
    cegis_config: CEGISConfig | None = None,
    verify_compliance: bool = False,
    trace_id: str | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> CustomsMappingResult:
    """Map product to HS/TARIC deterministically with optional CEGIS fallback."""
    det_result = map_customs_taxonomy_deterministic(
        product=product,
        taxonomy=taxonomy,
        top_k=top_k,
        min_confidence=min_confidence,
        ambiguity_margin=ambiguity_margin,
    )
    if det_result.selected is not None or proposal_client is None:
        return det_result

    cegis_result = await run_customs_mapping_cegis(
        order_id=order_id,
        product=product,
        proposal_client=proposal_client,
        taxonomy=taxonomy,
        ranked_candidates=det_result.candidates,
        min_confidence=min_confidence,
        verify_compliance=verify_compliance,
        audit_store=audit_store,
        cegis_config=cegis_config,
        trace_id=trace_id,
        clock=clock,
    )
    if not cegis_result.converged or cegis_result.proposal is None:
        return CustomsMappingResult(
            line_id=product.line_id,
            candidates=det_result.candidates,
            selected=None,
            source="cegis",
            ambiguous=True,
            audit_trace_id=cegis_result.trace_id,
        )

    selected = cegis_result.proposal
    merged_by_code: dict[str, HSCandidateProposal] = {selected.hs_code: selected}
    for cand in det_result.candidates:
        if cand.hs_code not in merged_by_code:
            merged_by_code[cand.hs_code] = cand
    ranked = sorted(
        merged_by_code.values(),
        key=lambda item: (-item.confidence, item.hs_code),
    )[:top_k]
    if all(item.hs_code != selected.hs_code for item in ranked):
        ranked = sorted(
            [*ranked[:-1], selected],
            key=lambda item: (-item.confidence, item.hs_code),
        )
    return CustomsMappingResult(
        line_id=product.line_id,
        candidates=tuple(ranked),
        selected=selected,
        source="cegis",
        ambiguous=False,
        audit_trace_id=cegis_result.trace_id,
    )


def _extract_fiber_percentages(
    attrs: Mapping[str, AttributeValue],
) -> tuple[list[tuple[str, Decimal]], bool]:
    """Parse exact textile fiber percentages; return (pairs, has_parse_error)."""
    pct_keys = sorted(
        key
        for key in attrs
        if key.endswith("_pct") and key not in _NON_FIBER_PCT_KEYS
    )
    if pct_keys:
        pairs: list[tuple[str, Decimal]] = []
        for key in pct_keys:
            raw_val = attrs[key]
            try:
                dec = _coerce_exact_decimal(raw_val)
            except ValueError:
                return ([], True)
            pairs.append((key, dec))
        return (pairs, False)

    raw_comp = attrs.get("fiber_composition")
    if raw_comp is None:
        return ([], False)
    if not isinstance(raw_comp, str) or not raw_comp.strip():
        return ([], True)

    parsed: list[tuple[str, Decimal]] = []
    for match in _FIBER_PCT_RE.finditer(raw_comp):
        parsed.append((match.group(2).lower(), Decimal(match.group(1))))
    if not parsed:
        for match in _FIBER_COLON_RE.finditer(raw_comp):
            parsed.append((match.group(1).lower(), Decimal(match.group(2))))
    if not parsed:
        return ([], True)
    return (parsed, False)


def _has_export_license(attrs: Mapping[str, AttributeValue]) -> bool:
    """Return True when effective attributes prove an active export license."""
    for key in ("export_license_number", "export_license_id", "export_license"):
        val = attrs.get(key)
        if isinstance(val, str) and bool(val.strip()):
            return True
    flag = attrs.get("export_license_present")
    return isinstance(flag, bool) and flag


def _attribute_is_present(val: AttributeValue | None) -> bool:
    """Return True when a generic required attribute holds a valid value."""
    if val is None:
        return False
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return bool(val.strip())
    return True


def _extract_all_unsat_labels(
    solver: Any,
    assumptions: Sequence[Any],
) -> tuple[str, ...]:
    """Iteratively extract every violated tracked label via Z3 unsat_core()."""
    active = list(assumptions)
    violated: set[str] = set()
    while solver.check(*active) == z3.unsat:
        core = solver.unsat_core()
        core_names = {str(atom) for atom in core}
        if not core_names:
            break
        violated.update(core_names)
        active = [atom for atom in active if str(atom) not in core_names]
    return tuple(sorted(violated))


def _describe_violation(label: str) -> str:
    """Convert a tracked Z3 unsat_core label into a concise violation string."""
    parts = label.split(":")
    code = parts[0]
    if code == "UNKNOWN_HS_CODE" and len(parts) >= 3:
        return f"Line {parts[1]} uses unknown HS code {parts[2]}."
    if code == "HIERARCHY_MISMATCH" and len(parts) >= 3:
        return f"Line {parts[1]} chapter prefix conflicts with {parts[2]}."
    if code == "MISSING_ATTRIBUTE" and len(parts) >= 3:
        return f"Line {parts[1]} missing mandatory attribute {parts[2]}."
    if code == "TEXTILE_COMPOSITION_NOT_100" and len(parts) >= 2:
        return f"Line {parts[1]} textile fiber percentages do not sum to 100%."
    if code == "INVALID_FIBER_PCT" and len(parts) >= 3:
        return f"Line {parts[1]} has out-of-range fiber percentage {parts[2]}."
    if code == "INVALID_FIBER_COMPOSITION" and len(parts) >= 2:
        return f"Line {parts[1]} has unparseable textile fiber composition."
    if code == "INVALID_BATTERY_WH" and len(parts) >= 2:
        return f"Line {parts[1]} has invalid or non-positive battery_wh."
    if code == "BATTERY_WH_EXCEEDED" and len(parts) >= 2:
        return f"Line {parts[1]} battery_wh exceeds chapter limit."
    if code == "INVALID_UN_CODE" and len(parts) >= 2:
        return f"Line {parts[1]} has invalid lithium battery UN code."
    if code == "PROHIBITED_DESTINATION" and len(parts) >= 3:
        return f"Line {parts[1]} prohibited for destination {parts[2]}."
    if code == "EXPORT_LICENSE_MISSING" and len(parts) >= 3:
        return f"Line {parts[1]} missing mandatory export license for {parts[2]}."
    if code == "DE_MINIMIS_EXCEEDED":
        return "Declared total exceeds duty-exempt de minimis threshold."
    if code == "FORMAL_DECLARATION_REQUIRED":
        return "Declared total exceeds de minimis; formal declaration required."
    if code == "DECLARATION_CAP_EXCEEDED":
        return "Declared total exceeds maximum allowed declaration cap."
    if code == "VALUE_CONSERVATION_MISMATCH":
        return "Declared total EUR does not match sum of line values."
    if code == "WEIGHT_CONSERVATION_MISMATCH":
        return "Declared total net weight does not match sum of line weights."
    if code == "NON_POSITIVE_NET_WEIGHT" and len(parts) >= 2:
        return f"Line {parts[1]} net_weight_kg must be strictly positive."
    if code == "ZERO_DECLARED_VALUE" and len(parts) >= 2:
        return f"Line {parts[1]} declared line value must be strictly positive."
    if code == "ZERO_DECLARED_TOTAL":
        return "Shipment declared total EUR must be strictly positive."
    if code == "UNSUPPORTED_CURRENCY" and len(parts) >= 3:
        return f"Line {parts[1]} uses unsupported currency {parts[2]}."
    if code == "MISSING_PROPOSAL" and len(parts) >= 2:
        return f"Line {parts[1]} has no HS/TARIC candidate proposal."
    if code == "UNKNOWN_LINE_ID" and len(parts) >= 2:
        return f"Proposal references unknown line_id {parts[1]}."
    if code == "DUPLICATE_LINE_PROPOSAL" and len(parts) >= 2:
        return f"Line {parts[1]} has duplicate HS/TARIC proposals."
    if code == "LOW_CONFIDENCE" and len(parts) >= 2:
        return f"Line {parts[1]} proposal confidence below minimum threshold."
    return f"Customs compliance violation: {label}."


def _resolve_fx_rates(
    fx_rates_to_eur: Mapping[str, Decimal] | None,
) -> dict[str, Decimal]:
    """Merge optional custom FX rates over DEFAULT_FX_RATES_TO_EUR."""
    rates = dict(DEFAULT_FX_RATES_TO_EUR)
    if fx_rates_to_eur is not None:
        for currency, rate in fx_rates_to_eur.items():
            dec_rate = _coerce_exact_decimal(rate)
            if dec_rate <= Decimal("0"):
                raise ValueError(f"FX rate for {currency} must be positive.")
            rates[currency.upper()] = dec_rate
    return rates


def verify_customs_z3(
    products: Sequence[CustomsProductInput],
    proposals: Sequence[HSCandidateProposal],
    taxonomy: Sequence[HSTaxonomyEntry] = DEFAULT_HS_TAXONOMY,
    *,
    declared_total_eur: Decimal | None = None,
    declared_net_weight_kg: Decimal | None = None,
    de_minimis_threshold_eur: Decimal | None = None,
    duty_exempt: bool = False,
    formal_declaration: bool | None = None,
    max_declaration_value_eur: Decimal | None = None,
    fx_rates_to_eur: Mapping[str, Decimal] | None = None,
    min_confidence: float | None = None,
) -> CustomsComplianceVerdict:
    """Verify customs declarations via Z3 SMT solver with exact RealVal math."""
    if not products:
        raise ValueError("products must not be empty.")
    registry = _index_taxonomy(taxonomy)
    fx_rates = _resolve_fx_rates(fx_rates_to_eur)

    product_by_line: dict[str, CustomsProductInput] = {}
    for prod in products:
        if prod.line_id in product_by_line:
            raise ValueError(f"Duplicate product line_id: {prod.line_id}")
        product_by_line[prod.line_id] = prod
    ordered_products = tuple(
        sorted(product_by_line.values(), key=lambda item: item.line_id)
    )

    if de_minimis_threshold_eur is not None:
        resolved_threshold = _coerce_exact_decimal(de_minimis_threshold_eur)
        if resolved_threshold < Decimal("0"):
            raise ValueError("de_minimis_threshold_eur must be non-negative.")
    else:
        resolved_threshold = min(
            get_de_minimis_threshold_eur(prod.destination_country)
            for prod in ordered_products
        )

    solver = z3.Solver()
    solver.set(unsat_core=True)
    assumptions: list[Any] = []
    label_vars: dict[str, Any] = {}

    def _track(expr: Any, label: str) -> None:
        lit = label_vars.get(label)
        if lit is None:
            lit = z3.Bool(label)
            label_vars[label] = lit
            assumptions.append(lit)
        solver.add(z3.Implies(lit, expr))

    proposals_by_line: dict[str, list[HSCandidateProposal]] = defaultdict(list)
    for prop in proposals:
        if prop.line_id not in product_by_line:
            _track(z3.BoolVal(False), f"UNKNOWN_LINE_ID:{prop.line_id}")
            continue
        proposals_by_line[prop.line_id].append(prop)

    for line_id, line_props in sorted(proposals_by_line.items()):
        if len(line_props) > 1:
            _track(z3.BoolVal(False), f"DUPLICATE_LINE_PROPOSAL:{line_id}")

    line_value_vars: list[Any] = []
    line_weight_vars: list[Any] = []
    computed_total_eur = Decimal("0")

    for idx, prod in enumerate(ordered_products):
        lid = prod.line_id

        # Positive net weight invariant (Rule 4)
        w_var = z3.Real(f"net_weight_{idx}")
        solver.add(w_var == _to_z3_real(prod.net_weight_kg))
        _track(w_var > z3.RealVal(0), f"NON_POSITIVE_NET_WEIGHT:{lid}")
        line_weight_vars.append(w_var)

        # Positive line value & FX conversion (Rule 4)
        currency = prod.unit_value.currency
        fx_rate = fx_rates.get(currency)
        if fx_rate is None:
            _track(z3.BoolVal(False), f"UNSUPPORTED_CURRENCY:{lid}:{currency}")
            val_var = z3.Real(f"line_val_eur_{idx}")
            solver.add(val_var == z3.RealVal(0))
            line_value_vars.append(val_var)
        else:
            line_eur = prod.unit_value.amount * Decimal(prod.quantity) * fx_rate
            computed_total_eur += line_eur
            val_var = z3.Real(f"line_val_eur_{idx}")
            solver.add(
                val_var
                == _to_z3_real(prod.unit_value.amount)
                * z3.RealVal(prod.quantity)
                * _to_z3_real(fx_rate)
            )
            _track(val_var > z3.RealVal(0), f"ZERO_DECLARED_VALUE:{lid}")
            line_value_vars.append(val_var)

        line_props = proposals_by_line.get(lid, [])
        if not line_props:
            _track(z3.BoolVal(False), f"MISSING_PROPOSAL:{lid}")
            continue

        proposal = line_props[0]
        if min_confidence is not None:
            _track(
                _to_z3_real(proposal.confidence) >= _to_z3_real(min_confidence),
                f"LOW_CONFIDENCE:{lid}",
            )

        # Rule 1: Authoritative HS/TARIC code existence & prefix consistency
        entry = registry.get(proposal.hs_code)
        if entry is None:
            _track(
                z3.BoolVal(False),
                f"UNKNOWN_HS_CODE:{lid}:{proposal.hs_code}",
            )
            continue

        _track(
            z3.BoolVal(entry.chapter == proposal.hs_code[:2]),
            f"HIERARCHY_MISMATCH:{lid}:{proposal.hs_code}",
        )

        # Rule 2: Mandatory chapter attribute completeness & exact bounds
        effective_attrs = _merge_effective_attributes(
            prod,
            proposal.extracted_attributes,
        )

        if entry.is_textile_chapter or "fiber_composition" in entry.required_attributes:
            fiber_pairs, parse_err = _extract_fiber_percentages(effective_attrs)
            if parse_err:
                _track(z3.BoolVal(False), f"INVALID_FIBER_COMPOSITION:{lid}")
            elif not fiber_pairs:
                _track(
                    z3.BoolVal(False),
                    f"MISSING_ATTRIBUTE:{lid}:fiber_composition",
                )
            else:
                pct_vars: list[Any] = []
                for f_idx, (fiber_name, pct_dec) in enumerate(fiber_pairs):
                    f_var = z3.Real(f"fiber_{idx}_{f_idx}")
                    solver.add(f_var == _to_z3_real(pct_dec))
                    _track(
                        z3.And(f_var > z3.RealVal(0), f_var <= z3.RealVal(100)),
                        f"INVALID_FIBER_PCT:{lid}:{fiber_name}",
                    )
                    pct_vars.append(f_var)
                _track(
                    z3.Sum(pct_vars) == z3.RealVal(100),
                    f"TEXTILE_COMPOSITION_NOT_100:{lid}",
                )

        if entry.is_battery_entry:
            raw_wh = effective_attrs.get("battery_wh")
            if raw_wh is None or (isinstance(raw_wh, str) and not raw_wh.strip()):
                _track(
                    z3.BoolVal(False),
                    f"MISSING_ATTRIBUTE:{lid}:battery_wh",
                )
            else:
                try:
                    wh_dec = _coerce_exact_decimal(raw_wh)
                except ValueError:
                    _track(z3.BoolVal(False), f"INVALID_BATTERY_WH:{lid}")
                else:
                    wh_var = z3.Real(f"battery_wh_{idx}")
                    solver.add(wh_var == _to_z3_real(wh_dec))
                    _track(wh_var > z3.RealVal(0), f"INVALID_BATTERY_WH:{lid}")
                    if entry.max_battery_wh is not None:
                        _track(
                            wh_var <= _to_z3_real(entry.max_battery_wh),
                            f"BATTERY_WH_EXCEEDED:{lid}",
                        )

        for req_attr in entry.required_attributes:
            if req_attr in {"fiber_composition", "battery_wh"}:
                continue
            raw_attr = effective_attrs.get(req_attr)
            if not _attribute_is_present(raw_attr):
                _track(
                    z3.BoolVal(False),
                    f"MISSING_ATTRIBUTE:{lid}:{req_attr}",
                )
                continue
            if req_attr == "un_code" and entry.is_battery_entry:
                norm_un = str(raw_attr).replace(" ", "").upper()
                _track(
                    z3.BoolVal(norm_un in VALID_LITHIUM_UN_CODES),
                    f"INVALID_UN_CODE:{lid}",
                )

        # Rule 3: Destination embargo / prohibited goods & export license
        _track(
            z3.BoolVal(prod.destination_country not in entry.prohibited_destinations),
            f"PROHIBITED_DESTINATION:{lid}:{prod.destination_country}",
        )
        if entry.requires_export_license:
            _track(
                z3.BoolVal(_has_export_license(effective_attrs)),
                f"EXPORT_LICENSE_MISSING:{lid}:{entry.hs_code}",
            )

    # Rule 4: Shipment-level value/weight conservation & de minimis / caps
    sum_lines_expr = z3.Sum(line_value_vars)
    decl_total_var = z3.Real("declared_total_eur")
    if declared_total_eur is not None:
        effective_declared_total = _coerce_exact_decimal(declared_total_eur)
        if effective_declared_total < Decimal("0"):
            raise ValueError("declared_total_eur must be non-negative.")
        solver.add(decl_total_var == _to_z3_real(effective_declared_total))
        _track(decl_total_var == sum_lines_expr, "VALUE_CONSERVATION_MISMATCH")
        _track(decl_total_var > z3.RealVal(0), "ZERO_DECLARED_TOTAL")
    else:
        effective_declared_total = computed_total_eur
        solver.add(decl_total_var == sum_lines_expr)
        _track(decl_total_var > z3.RealVal(0), "ZERO_DECLARED_TOTAL")

    if declared_net_weight_kg is not None:
        decl_weight_dec = _coerce_exact_decimal(declared_net_weight_kg)
        if decl_weight_dec < Decimal("0"):
            raise ValueError("declared_net_weight_kg must be non-negative.")
        decl_w_var = z3.Real("declared_net_weight_kg")
        solver.add(decl_w_var == _to_z3_real(decl_weight_dec))
        _track(
            decl_w_var == z3.Sum(line_weight_vars),
            "WEIGHT_CONSERVATION_MISMATCH",
        )

    threshold_z3 = _to_z3_real(resolved_threshold)
    if duty_exempt:
        _track(decl_total_var <= threshold_z3, "DE_MINIMIS_EXCEEDED")
    elif formal_declaration is False:
        _track(decl_total_var <= threshold_z3, "FORMAL_DECLARATION_REQUIRED")

    if max_declaration_value_eur is not None:
        cap_dec = _coerce_exact_decimal(max_declaration_value_eur)
        if cap_dec <= Decimal("0"):
            raise ValueError("max_declaration_value_eur must be positive.")
        _track(
            decl_total_var <= _to_z3_real(cap_dec),
            "DECLARATION_CAP_EXCEEDED",
        )

    duty_applicable = effective_declared_total > resolved_threshold
    violated = _extract_all_unsat_labels(solver, assumptions)

    if violated:
        violations = tuple(_describe_violation(label) for label in violated)
        return CustomsComplianceVerdict(
            verdict=VerificationVerdict.UNSAT,
            unsat_core=violated,
            duty_applicable=duty_applicable,
            declared_total_eur=effective_declared_total,
            de_minimis_threshold_eur=resolved_threshold,
            violations=violations,
            diagnostics=(
                f"Z3 rejected customs declaration ({len(violated)} violations)."
            ),
        )

    return CustomsComplianceVerdict(
        verdict=VerificationVerdict.SAT,
        unsat_core=(),
        duty_applicable=duty_applicable,
        declared_total_eur=effective_declared_total,
        de_minimis_threshold_eur=resolved_threshold,
        violations=(),
        diagnostics="All Z3 customs compliance invariants satisfied.",
    )


def make_customs_compliance_verifier(
    product: CustomsProductInput,
    taxonomy: Sequence[HSTaxonomyEntry] = DEFAULT_HS_TAXONOMY,
    *,
    de_minimis_threshold_eur: Decimal | None = None,
    duty_exempt: bool = False,
    formal_declaration: bool | None = None,
    max_declaration_value_eur: Decimal | None = None,
    fx_rates_to_eur: Mapping[str, Decimal] | None = None,
    min_confidence: float | None = None,
) -> Callable[[HSCandidateProposal], SymbolicCheckResult]:
    """Wrap verify_customs_z3 as a CEGISOrchestrator verifier callback."""
    taxonomy_tuple = tuple(taxonomy)

    def _verify(proposal: HSCandidateProposal) -> SymbolicCheckResult:
        verdict = verify_customs_z3(
            [product],
            [proposal],
            taxonomy_tuple,
            de_minimis_threshold_eur=de_minimis_threshold_eur,
            duty_exempt=duty_exempt,
            formal_declaration=formal_declaration,
            max_declaration_value_eur=max_declaration_value_eur,
            fx_rates_to_eur=fx_rates_to_eur,
            min_confidence=min_confidence,
        )
        return verdict.to_symbolic_check_result()

    return _verify


def synthesize_customs_event(
    *,
    order_id: str,
    verdict: CustomsComplianceVerdict,
    event_id: str | None = None,
    occurred_at_utc: datetime | None = None,
    source: str = "customs_compliance",
    clock: Callable[[], datetime] = _utc_now,
) -> OrderEvent:
    """Synthesize fail-closed FSM OrderEvent from CustomsComplianceVerdict."""
    target_state = (
        OrderState.CUSTOMS_CLEARED
        if verdict.verdict == VerificationVerdict.SAT
        else OrderState.HOLD_CUSTOMS
    )
    if event_id is None:
        digest = compute_payload_hash(
            {
                "order_id": order_id,
                "target_state": target_state.value,
                "verdict": verdict.verdict.value,
                "unsat_core": list(verdict.unsat_core),
                "declared_total_eur": str(verdict.declared_total_eur),
                "de_minimis_threshold_eur": str(verdict.de_minimis_threshold_eur),
                "duty_applicable": verdict.duty_applicable,
            }
        )
        resolved_event_id = f"EVT-CUST-{digest[:12]}"
    else:
        resolved_event_id = event_id

    if target_state == OrderState.CUSTOMS_CLEARED:
        duty_note = "duty_applicable" if verdict.duty_applicable else "duty_exempt"
        reason = f"Z3 customs gate SAT ({duty_note})."
    else:
        top_labels = ", ".join(verdict.unsat_core[:3])
        reason = f"Z3 customs UNSAT: {top_labels}"[:256]

    ts_utc = occurred_at_utc if occurred_at_utc is not None else clock()
    return OrderEvent(
        event_id=resolved_event_id,
        order_id=order_id,
        target_state=target_state,
        occurred_at_utc=ts_utc,
        source=source,
        reason=reason,
    )


def apply_customs_event(
    snapshot: OrderSnapshot,
    report_or_event: CustomsClearanceReport | OrderEvent,
) -> TransitionResult:
    """Apply a customs clearance report or event to OrderLifecycleFSM."""
    event = (
        report_or_event.synthesized_event
        if isinstance(report_or_event, CustomsClearanceReport)
        else report_or_event
    )
    return OrderLifecycleFSM.apply(snapshot, event)


def _build_audit_record(
    *,
    trace_id: str,
    order_id: str,
    iteration: int,
    verdict: CustomsComplianceVerdict,
    mapping_results: Sequence[CustomsMappingResult],
    created_at_utc: datetime,
) -> AuditRecord:
    """Construct immutable DuckDB AuditRecord for a customs compliance run."""
    payload_hash = compute_payload_hash(
        {
            "order_id": order_id,
            "verdict": verdict.model_dump(mode="json"),
            "mappings": [m.model_dump(mode="json") for m in mapping_results],
        }
    )
    return AuditRecord(
        trace_id=trace_id,
        order_id=order_id,
        node=PipelineNode.CUSTOMS_TAXONOMY,
        iteration=iteration,
        verdict=verdict.verdict,
        unsat_core_json=json.dumps(list(verdict.unsat_core), separators=(",", ":")),
        payload_hash=payload_hash,
        created_at_utc=created_at_utc,
    )


def _wrap_supplied_proposals(
    products: Sequence[CustomsProductInput],
    proposals: Sequence[HSCandidateProposal],
) -> tuple[CustomsMappingResult, ...]:
    """Wrap caller-supplied HSCandidateProposals as CustomsMappingResults."""
    by_line: dict[str, list[HSCandidateProposal]] = defaultdict(list)
    for prop in proposals:
        by_line[prop.line_id].append(prop)
    results: list[CustomsMappingResult] = []
    for prod in sorted(products, key=lambda item: item.line_id):
        cands = sorted(
            by_line.get(prod.line_id, []),
            key=lambda item: (-item.confidence, item.hs_code),
        )
        results.append(
            CustomsMappingResult(
                line_id=prod.line_id,
                candidates=tuple(cands),
                selected=cands[0] if cands else None,
                source="deterministic",
                ambiguous=not bool(cands),
            )
        )
    return tuple(results)


def evaluate_customs_clearance(
    *,
    order_id: str,
    products: Sequence[CustomsProductInput],
    taxonomy: Sequence[HSTaxonomyEntry] = DEFAULT_HS_TAXONOMY,
    proposals: Sequence[HSCandidateProposal] | None = None,
    declared_total_eur: Decimal | None = None,
    declared_net_weight_kg: Decimal | None = None,
    de_minimis_threshold_eur: Decimal | None = None,
    duty_exempt: bool = False,
    formal_declaration: bool | None = None,
    max_declaration_value_eur: Decimal | None = None,
    fx_rates_to_eur: Mapping[str, Decimal] | None = None,
    top_k: int = DEFAULT_CUSTOMS_TOP_K,
    min_confidence: float = DEFAULT_CUSTOMS_CONFIDENCE_THRESHOLD,
    ambiguity_margin: float = DEFAULT_CUSTOMS_AMBIGUITY_MARGIN,
    audit_store: DuckDBAuditStore | None = None,
    trace_id: str | None = None,
    event_id: str | None = None,
    occurred_at_utc: datetime | None = None,
    source: str = "customs_compliance",
    clock: Callable[[], datetime] = _utc_now,
) -> CustomsClearanceReport:
    """Run deterministic HS mapping, Z3 gate, FSM event, and DuckDB audit."""
    if not products:
        raise ValueError("products must not be empty.")
    ordered_products = tuple(sorted(products, key=lambda item: item.line_id))

    if proposals is None:
        mapping_results = tuple(
            map_customs_taxonomy_deterministic(
                product=prod,
                taxonomy=taxonomy,
                top_k=top_k,
                min_confidence=min_confidence,
                ambiguity_margin=ambiguity_margin,
            )
            for prod in ordered_products
        )
        resolved_proposals: Sequence[HSCandidateProposal] = tuple(
            res.selected for res in mapping_results if res.selected is not None
        )
    else:
        mapping_results = _wrap_supplied_proposals(ordered_products, proposals)
        resolved_proposals = tuple(proposals)

    verdict = verify_customs_z3(
        products=ordered_products,
        proposals=resolved_proposals,
        taxonomy=taxonomy,
        declared_total_eur=declared_total_eur,
        declared_net_weight_kg=declared_net_weight_kg,
        de_minimis_threshold_eur=de_minimis_threshold_eur,
        duty_exempt=duty_exempt,
        formal_declaration=formal_declaration,
        max_declaration_value_eur=max_declaration_value_eur,
        fx_rates_to_eur=fx_rates_to_eur,
    )

    ts_utc = occurred_at_utc if occurred_at_utc is not None else clock()
    event = synthesize_customs_event(
        order_id=order_id,
        verdict=verdict,
        event_id=event_id,
        occurred_at_utc=ts_utc,
        source=source,
        clock=clock,
    )

    audit_trace_ids: list[str] = []
    if audit_store is not None:
        run_trace_id = (
            trace_id if trace_id is not None else f"customs-{order_id}-{event.event_id}"
        )
        next_iter = len(audit_store.get_trace(run_trace_id)) + 1
        record = _build_audit_record(
            trace_id=run_trace_id,
            order_id=order_id,
            iteration=next_iter,
            verdict=verdict,
            mapping_results=mapping_results,
            created_at_utc=ts_utc,
        )
        audit_store.append(record)
        audit_trace_ids.append(run_trace_id)

    target_state = (
        OrderState.CUSTOMS_CLEARED
        if verdict.verdict == VerificationVerdict.SAT
        else OrderState.HOLD_CUSTOMS
    )
    return CustomsClearanceReport(
        order_id=order_id,
        mapping_results=mapping_results,
        verdict=verdict,
        recommended_target_state=target_state,
        synthesized_event=event,
        used_semantic_fallback=False,
        audit_trace_ids=tuple(audit_trace_ids),
    )


async def evaluate_customs_clearance_async(
    *,
    order_id: str,
    products: Sequence[CustomsProductInput],
    taxonomy: Sequence[HSTaxonomyEntry] = DEFAULT_HS_TAXONOMY,
    declared_total_eur: Decimal | None = None,
    declared_net_weight_kg: Decimal | None = None,
    de_minimis_threshold_eur: Decimal | None = None,
    duty_exempt: bool = False,
    formal_declaration: bool | None = None,
    max_declaration_value_eur: Decimal | None = None,
    fx_rates_to_eur: Mapping[str, Decimal] | None = None,
    top_k: int = DEFAULT_CUSTOMS_TOP_K,
    min_confidence: float = DEFAULT_CUSTOMS_CONFIDENCE_THRESHOLD,
    ambiguity_margin: float = DEFAULT_CUSTOMS_AMBIGUITY_MARGIN,
    proposal_client: ProposalClient | None = None,
    audit_store: DuckDBAuditStore | None = None,
    cegis_config: CEGISConfig | None = None,
    verify_compliance_in_cegis: bool = False,
    trace_id: str | None = None,
    event_id: str | None = None,
    occurred_at_utc: datetime | None = None,
    source: str = "customs_compliance",
    clock: Callable[[], datetime] = _utc_now,
) -> CustomsClearanceReport:
    """Async customs clearance with optional CEGIS fallback and DuckDB audit."""
    if not products:
        raise ValueError("products must not be empty.")
    ordered_products = tuple(sorted(products, key=lambda item: item.line_id))

    mapping_list: list[CustomsMappingResult] = []
    audit_trace_ids: list[str] = []
    used_semantic = False

    for prod in ordered_products:
        line_trace = f"customs-map-{order_id}-{prod.line_id}"
        mapped = await map_customs_taxonomy(
            order_id=order_id,
            product=prod,
            taxonomy=taxonomy,
            top_k=top_k,
            min_confidence=min_confidence,
            ambiguity_margin=ambiguity_margin,
            proposal_client=proposal_client,
            audit_store=audit_store,
            cegis_config=cegis_config,
            verify_compliance=verify_compliance_in_cegis,
            trace_id=line_trace,
            clock=clock,
        )
        mapping_list.append(mapped)
        if mapped.source == "cegis":
            used_semantic = True
        if mapped.audit_trace_id is not None:
            audit_trace_ids.append(mapped.audit_trace_id)

    mapping_results = tuple(mapping_list)
    resolved_proposals = tuple(
        res.selected for res in mapping_results if res.selected is not None
    )

    verdict = verify_customs_z3(
        products=ordered_products,
        proposals=resolved_proposals,
        taxonomy=taxonomy,
        declared_total_eur=declared_total_eur,
        declared_net_weight_kg=declared_net_weight_kg,
        de_minimis_threshold_eur=de_minimis_threshold_eur,
        duty_exempt=duty_exempt,
        formal_declaration=formal_declaration,
        max_declaration_value_eur=max_declaration_value_eur,
        fx_rates_to_eur=fx_rates_to_eur,
    )

    ts_utc = occurred_at_utc if occurred_at_utc is not None else clock()
    event = synthesize_customs_event(
        order_id=order_id,
        verdict=verdict,
        event_id=event_id,
        occurred_at_utc=ts_utc,
        source=source,
        clock=clock,
    )

    if audit_store is not None:
        run_trace_id = (
            trace_id if trace_id is not None else f"customs-{order_id}-{event.event_id}"
        )
        existing = await audit_store.get_trace_async(run_trace_id)
        record = _build_audit_record(
            trace_id=run_trace_id,
            order_id=order_id,
            iteration=len(existing) + 1,
            verdict=verdict,
            mapping_results=mapping_results,
            created_at_utc=ts_utc,
        )
        await audit_store.append_async(record)
        audit_trace_ids.append(run_trace_id)

    target_state = (
        OrderState.CUSTOMS_CLEARED
        if verdict.verdict == VerificationVerdict.SAT
        else OrderState.HOLD_CUSTOMS
    )
    return CustomsClearanceReport(
        order_id=order_id,
        mapping_results=mapping_results,
        verdict=verdict,
        recommended_target_state=target_state,
        synthesized_event=event,
        used_semantic_fallback=used_semantic,
        audit_trace_ids=tuple(audit_trace_ids),
    )
