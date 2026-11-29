"""Core immutable domain contracts for logistics-ops."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

_ISO_COUNTRY_CHUNKS: tuple[str, ...] = (
    "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL",
    "BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV",
    "CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR GA GB GD",
    "GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM",
    "IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK",
    "LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW",
    "MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR",
    "PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS",
    "ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY",
    "UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW",
)

VALID_ISO_COUNTRIES: frozenset[str] = frozenset(" ".join(_ISO_COUNTRY_CHUNKS).split())

_ISO_CURRENCY_CHUNKS: tuple[str, ...] = (
    "AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB",
    "BRL BSD BTN BWP BYN BZD CAD CDF CHF CLP CNY COP CRC CUP CVE CZK DJF DKK DOP",
    "DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HTG HUF",
    "IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK",
    "LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN",
    "NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF",
    "SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SYP SZL THB TJS TMT TND TOP",
    "TRY TTD TWD TZS UAH UGX USD UYU UZS VES VND VUV WST XAF XCD XOF XPF YER ZAR",
    "ZMW ZWL",
)

VALID_ISO_CURRENCIES: frozenset[str] = frozenset(" ".join(_ISO_CURRENCY_CHUNKS).split())

_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
_SHA256_PATTERN = r"^[0-9a-f]{64}$"


def _reject_bool(value: Any) -> Any:
    """Reject boolean inputs where numeric values are required."""
    if isinstance(value, bool):
        raise ValueError("Boolean value is not valid for a numeric field.")
    return value


def _validate_finite_float(value: Any) -> Any:
    """Reject booleans and non-finite floating-point values."""
    value = _reject_bool(value)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Numeric value must be finite.")
    return value


def _validate_iso_country(value: Any) -> str:
    """Validate strict uppercase ISO 3166-1 alpha-2 country code."""
    if not isinstance(value, str) or value not in VALID_ISO_COUNTRIES:
        raise ValueError("Invalid ISO 3166-1 alpha-2 country code.")
    return value


def _validate_iso_currency(value: Any) -> str:
    """Validate strict uppercase ISO 4217 currency code."""
    if not isinstance(value, str) or value not in VALID_ISO_CURRENCIES:
        raise ValueError("Invalid ISO 4217 currency code.")
    return value


def _normalize_utc_datetime(value: datetime) -> datetime:
    """Require timezone-aware datetime and normalize to UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Datetime must include an explicit timezone offset.")
    return value.astimezone(UTC)


StrictInt = Annotated[int, BeforeValidator(_reject_bool)]
StrictFloat = Annotated[float, BeforeValidator(_validate_finite_float)]
StrictDecimal = Annotated[Decimal, BeforeValidator(_reject_bool)]
ISOCountryCode = Annotated[str, BeforeValidator(_validate_iso_country)]
ISOCurrencyCode = Annotated[str, BeforeValidator(_validate_iso_currency)]


class OrderState(StrEnum):
    """Canonical states of the end-to-end order lifecycle."""

    CREATED = "CREATED"
    ASN_RECEIVED = "ASN_RECEIVED"
    HOLD_DISCREPANCY = "HOLD_DISCREPANCY"
    SLOTTED = "SLOTTED"
    HOLD_CUSTOMS = "HOLD_CUSTOMS"
    CUSTOMS_CLEARED = "CUSTOMS_CLEARED"
    LINEHAUL_IN_TRANSIT = "LINEHAUL_IN_TRANSIT"
    AT_PUDO = "AT_PUDO"
    DELIVERED = "DELIVERED"
    COD_COLLECTED = "COD_COLLECTED"
    RETURN_INITIATED = "RETURN_INITIATED"
    RETURN_IN_TRANSIT = "RETURN_IN_TRANSIT"
    RETURN_RECEIVED = "RETURN_RECEIVED"
    CANCELLED = "CANCELLED"


class TempZone(StrEnum):
    """Warehouse and transport thermal zones."""

    DRY = "dry"
    CHILLED = "chilled"
    FROZEN = "frozen"


class CargoClass(StrEnum):
    """Cargo segregation and compliance classifications."""

    GENERAL = "general"
    FOOD = "food"
    CHEMICAL = "chemical"
    FRAGILE = "fragile"
    BATTERY = "battery"


class PipelineNode(StrEnum):
    """Logical verification nodes across the logistics spine."""

    CORE_FSM = "core_fsm"
    INBOUND_WAREHOUSE = "inbound_warehouse"
    CUSTOMS_TAXONOMY = "customs_taxonomy"
    ROUTING_PUDO = "routing_pudo"
    CEGIS_GENERIC = "cegis_generic"


class VerificationVerdict(StrEnum):
    """Symbolic verification outcome for a candidate proposal."""

    SAT = "SAT"
    UNSAT = "UNSAT"
    SCHEMA_ERROR = "SCHEMA_ERROR"


class CEGISStatus(StrEnum):
    """Terminal status of a bounded CEGIS orchestration run."""

    CONVERGED = "CONVERGED"
    ESCALATED_MANUAL = "ESCALATED_MANUAL"


class FSMErrorCode(StrEnum):
    """Deterministic error codes raised by Order Lifecycle FSM."""

    ILLEGAL_TRANSITION = "ILLEGAL_TRANSITION"
    TERMINAL_STATE = "TERMINAL_STATE"
    ORDER_MISMATCH = "ORDER_MISMATCH"


class StrictDomainModel(BaseModel):
    """Immutable base contract forbidding unknown keys and NaN/Inf."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=True,
        allow_inf_nan=False,
    )


class DimensionsCm(StrictDomainModel):
    """Positive physical parcel dimensions in centimeters."""

    length_cm: StrictFloat = Field(gt=0.0, le=1000.0)
    width_cm: StrictFloat = Field(gt=0.0, le=1000.0)
    height_cm: StrictFloat = Field(gt=0.0, le=1000.0)

    @property
    def volume_liters(self) -> float:
        """Return parcel volume in liters."""
        return (self.length_cm * self.width_cm * self.height_cm) / 1000.0


class Money(StrictDomainModel):
    """Non-negative monetary amount paired with an ISO 4217 currency."""

    amount: StrictDecimal = Field(ge=Decimal("0"))
    currency: ISOCurrencyCode

    @field_validator("amount")
    @classmethod
    def _check_finite_amount(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("Monetary amount must be finite.")
        return value


class OrderItem(StrictDomainModel):
    """Line item belonging to a customer order."""

    sku_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    quantity: StrictInt = Field(gt=0)
    unit_weight_kg: StrictFloat = Field(gt=0.0, le=5000.0)
    unit_value: Money
    temp_zone: TempZone = TempZone.DRY
    cargo_class: CargoClass = CargoClass.GENERAL

    @property
    def total_weight_kg(self) -> float:
        """Return total net weight for this line item in kilograms."""
        return self.unit_weight_kg * float(self.quantity)


class ParcelSpec(StrictDomainModel):
    """Physical parcel attributes for slotting and carrier routing."""

    weight_kg: StrictFloat = Field(gt=0.0, le=10000.0)
    dimensions_cm: DimensionsCm
    temp_zone: TempZone = TempZone.DRY
    cargo_class: CargoClass = CargoClass.GENERAL


class OrderRecord(StrictDomainModel):
    """Canonical immutable order record shared across all nodes."""

    order_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    origin_country: ISOCountryCode
    destination_country: ISOCountryCode
    parcel: ParcelSpec
    items: tuple[OrderItem, ...] = Field(min_length=1)
    declared_value: Money
    cod_amount: Money | None = None
    created_at_utc: datetime

    @field_validator("created_at_utc")
    @classmethod
    def _check_created_at_utc(cls, value: datetime) -> datetime:
        return _normalize_utc_datetime(value)

    @model_validator(mode="after")
    def _check_currency_consistency(self) -> OrderRecord:
        if self.cod_amount is not None:
            if self.cod_amount.currency != self.declared_value.currency:
                raise ValueError("COD currency must match declared_value currency.")
        return self

    @property
    def is_cod(self) -> bool:
        """Return True when order requires Cash-on-Delivery collection."""
        return self.cod_amount is not None and self.cod_amount.amount > Decimal("0")

    @property
    def total_items_weight_kg(self) -> float:
        """Return summed net item weight in kilograms."""
        return sum(item.total_weight_kg for item in self.items)


class OrderEvent(StrictDomainModel):
    """Immutable external or internal order lifecycle transition event."""

    event_id: str = Field(min_length=1, max_length=128, pattern=_ID_PATTERN)
    order_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    target_state: OrderState
    occurred_at_utc: datetime
    source: str = Field(min_length=1, max_length=64)
    reason: str = Field(default="", max_length=256)

    @field_validator("occurred_at_utc")
    @classmethod
    def _check_occurred_at_utc(cls, value: datetime) -> datetime:
        return _normalize_utc_datetime(value)


class AuditRecord(StrictDomainModel):
    """Immutable verification audit row persisted in DuckDB."""

    trace_id: str = Field(min_length=1, max_length=128)
    order_id: str = Field(min_length=1, max_length=64)
    node: PipelineNode
    iteration: StrictInt = Field(ge=1)
    verdict: VerificationVerdict
    unsat_core_json: str
    payload_hash: str = Field(pattern=_SHA256_PATTERN)
    created_at_utc: datetime

    @field_validator("created_at_utc")
    @classmethod
    def _check_audit_created_at_utc(cls, value: datetime) -> datetime:
        return _normalize_utc_datetime(value)

    @field_validator("unsat_core_json")
    @classmethod
    def _check_unsat_core_json(cls, value: str) -> str:
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("unsat_core_json must be valid JSON.") from exc
        if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
            raise ValueError("unsat_core_json must be a JSON array of strings.")
        return value


def compute_payload_hash(payload: BaseModel | Mapping[str, Any] | str) -> str:
    """Compute a deterministic SHA-256 hex digest for a payload."""
    if isinstance(payload, BaseModel):
        canonical = json.dumps(
            payload.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        )
    elif isinstance(payload, Mapping):
        canonical = json.dumps(
            dict(payload),
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    else:
        canonical = payload
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
