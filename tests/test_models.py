"""Boundary and contract tests for v0.1.0 immutable domain models."""

from __future__ import annotations

import hashlib
import math
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given, seed, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from logistics_ops.models import (
    VALID_ISO_COUNTRIES,
    VALID_ISO_CURRENCIES,
    AuditRecord,
    CargoClass,
    DimensionsCm,
    Money,
    OrderEvent,
    OrderItem,
    OrderRecord,
    OrderState,
    ParcelSpec,
    PipelineNode,
    StrictDomainModel,
    TempZone,
    VerificationVerdict,
    compute_payload_hash,
)

UTC_TS = datetime(2026, 6, 15, 10, 30, 0, tzinfo=UTC)
VALID_SHA256 = "a" * 64


class _SampleStrictModel(StrictDomainModel):
    label: str
    count: int


def _make_item(
    *,
    sku_id: str = "SKU-001",
    quantity: int = 2,
    unit_weight_kg: float = 1.5,
    currency: str = "EUR",
    amount: Decimal = Decimal("12.50"),
) -> OrderItem:
    return OrderItem(
        sku_id=sku_id,
        quantity=quantity,
        unit_weight_kg=unit_weight_kg,
        unit_value=Money(amount=amount, currency=currency),
    )


def _make_order(
    *,
    origin_country: str = "DE",
    destination_country: str = "CZ",
    currency: str = "EUR",
    cod_amount: Money | None = None,
    created_at_utc: datetime = UTC_TS,
) -> OrderRecord:
    dims = DimensionsCm(length_cm=30.0, width_cm=20.0, height_cm=10.0)
    parcel = ParcelSpec(weight_kg=3.5, dimensions_cm=dims)
    return OrderRecord(
        order_id="ORD-2026-001",
        origin_country=origin_country,
        destination_country=destination_country,
        parcel=parcel,
        items=(_make_item(currency=currency),),
        declared_value=Money(amount=Decimal("25.00"), currency=currency),
        cod_amount=cod_amount,
        created_at_utc=created_at_utc,
    )


def test_strict_domain_model_is_frozen_and_forbids_extra_fields() -> None:
    sample = _SampleStrictModel(label="  box-1  ", count=4)
    assert sample.label == "box-1"

    with pytest.raises(ValidationError) as frozen_exc:
        sample.count = 5
    assert any(err["type"] == "frozen_instance" for err in frozen_exc.value.errors())

    with pytest.raises(ValidationError) as extra_exc:
        _SampleStrictModel.model_validate({"label": "x", "count": 1, "unknown": 9})
    assert any(err["type"] == "extra_forbidden" for err in extra_exc.value.errors())


def test_domain_models_are_frozen_and_reject_unknown_keys() -> None:
    dims = DimensionsCm(length_cm=10.0, width_cm=20.0, height_cm=30.0)
    assert math.isclose(dims.volume_liters, 6.0)

    with pytest.raises(ValidationError):
        dims.length_cm = 15.0

    with pytest.raises(ValidationError) as exc_info:
        Money.model_validate({"amount": "10.00", "currency": "EUR", "tax": "1.00"})
    assert any(err["type"] == "extra_forbidden" for err in exc_info.value.errors())

    with pytest.raises(ValidationError) as event_exc:
        OrderEvent.model_validate(
            {
                "event_id": "EVT-1",
                "order_id": "ORD-1",
                "target_state": OrderState.ASN_RECEIVED,
                "occurred_at_utc": UTC_TS,
                "source": "wms",
                "extra_flag": True,
            }
        )
    assert any(err["type"] == "extra_forbidden" for err in event_exc.value.errors())


@pytest.mark.parametrize(
    "bad_float",
    [float("nan"), float("inf"), float("-inf"), 0.0, -0.5, 1000.01],
)
def test_dimensions_reject_non_finite_and_out_of_range_floats(
    bad_float: float,
) -> None:
    with pytest.raises(ValidationError):
        DimensionsCm(length_cm=bad_float, width_cm=10.0, height_cm=10.0)
    with pytest.raises(ValidationError):
        DimensionsCm(length_cm=10.0, width_cm=bad_float, height_cm=10.0)
    with pytest.raises(ValidationError):
        DimensionsCm(length_cm=10.0, width_cm=10.0, height_cm=bad_float)


def test_dimensions_accept_exact_upper_bound() -> None:
    dims = DimensionsCm(length_cm=1000.0, width_cm=0.001, height_cm=10.0)
    assert dims.length_cm == 1000.0
    assert dims.width_cm == 0.001


@pytest.mark.parametrize(
    "bad_weight",
    [float("nan"), float("inf"), float("-inf"), 0.0, -1.0],
)
def test_weight_fields_reject_non_finite_and_non_positive(bad_weight: float) -> None:
    dims = DimensionsCm(length_cm=10.0, width_cm=10.0, height_cm=10.0)
    with pytest.raises(ValidationError):
        ParcelSpec(weight_kg=bad_weight, dimensions_cm=dims)

    with pytest.raises(ValidationError):
        OrderItem(
            sku_id="SKU-1",
            quantity=1,
            unit_weight_kg=bad_weight,
            unit_value=Money(amount=Decimal("1.00"), currency="EUR"),
        )


def test_weight_fields_enforce_upper_bounds() -> None:
    dims = DimensionsCm(length_cm=10.0, width_cm=10.0, height_cm=10.0)
    assert ParcelSpec(weight_kg=10000.0, dimensions_cm=dims).weight_kg == 10000.0
    with pytest.raises(ValidationError):
        ParcelSpec(weight_kg=10000.01, dimensions_cm=dims)

    valid_item = _make_item(unit_weight_kg=5000.0)
    assert valid_item.unit_weight_kg == 5000.0
    with pytest.raises(ValidationError):
        _make_item(unit_weight_kg=5000.01)


@pytest.mark.parametrize(
    "bad_amount",
    [
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        Decimal("-0.01"),
    ],
)
def test_money_rejects_non_finite_and_negative_decimals(bad_amount: Decimal) -> None:
    with pytest.raises(ValidationError):
        Money(amount=bad_amount, currency="EUR")


def test_money_accepts_zero_and_positive_amounts() -> None:
    zero_eur = Money(amount=Decimal("0"), currency="EUR")
    assert zero_eur.amount == Decimal("0")
    assert zero_eur.currency == "EUR"


@pytest.mark.parametrize("bool_val", [True, False])
def test_boolean_values_rejected_for_all_numeric_fields(bool_val: bool) -> None:
    with pytest.raises(ValidationError):
        OrderItem.model_validate(
            {
                "sku_id": "SKU-1",
                "quantity": bool_val,
                "unit_weight_kg": 1.0,
                "unit_value": {"amount": "5.00", "currency": "EUR"},
            }
        )

    with pytest.raises(ValidationError):
        AuditRecord.model_validate(
            {
                "trace_id": "trace-1",
                "order_id": "ORD-1",
                "node": PipelineNode.CORE_FSM,
                "iteration": bool_val,
                "verdict": VerificationVerdict.SAT,
                "unsat_core_json": "[]",
                "payload_hash": VALID_SHA256,
                "created_at_utc": UTC_TS,
            }
        )

    with pytest.raises(ValidationError):
        DimensionsCm.model_validate(
            {"length_cm": bool_val, "width_cm": 10.0, "height_cm": 10.0}
        )

    with pytest.raises(ValidationError):
        Money.model_validate({"amount": bool_val, "currency": "EUR"})


@pytest.mark.parametrize("valid_country", ["DE", "CZ", "US", "GB", "JP", "NL"])
def test_iso_country_accepts_valid_alpha2(valid_country: str) -> None:
    assert valid_country in VALID_ISO_COUNTRIES
    order = _make_order(origin_country=valid_country, destination_country="DE")
    assert order.origin_country == valid_country


@pytest.mark.parametrize(
    "bad_country",
    ["de", "De", "DEU", "D", "XX", "ZZ", " DE ", "", 49, None],
)
def test_iso_country_rejects_invalid_values(bad_country: Any) -> None:
    dims = DimensionsCm(length_cm=10.0, width_cm=10.0, height_cm=10.0)
    payload: dict[str, Any] = {
        "order_id": "ORD-1",
        "origin_country": bad_country,
        "destination_country": "DE",
        "parcel": {"weight_kg": 1.0, "dimensions_cm": dims.model_dump()},
        "items": [_make_item().model_dump()],
        "declared_value": {"amount": "10.00", "currency": "EUR"},
        "created_at_utc": UTC_TS,
    }
    with pytest.raises(ValidationError):
        OrderRecord.model_validate(payload)


@pytest.mark.parametrize("valid_currency", ["EUR", "USD", "GBP", "CZK", "JPY", "CHF"])
def test_iso_currency_accepts_valid_iso4217(valid_currency: str) -> None:
    assert valid_currency in VALID_ISO_CURRENCIES
    money = Money(amount=Decimal("10.00"), currency=valid_currency)
    assert money.currency == valid_currency


@pytest.mark.parametrize(
    "bad_currency",
    ["eur", "Eur", "EU", "EURO", "XXX", "BTC", " EUR ", "", 978, None],
)
def test_iso_currency_rejects_invalid_values(bad_currency: Any) -> None:
    with pytest.raises(ValidationError):
        Money.model_validate({"amount": "10.00", "currency": bad_currency})


def test_utc_timestamp_normalization_across_models() -> None:
    plus_two = timezone(timedelta(hours=2))
    minus_five = timezone(timedelta(hours=-5))
    local_ts = datetime(2026, 7, 1, 14, 15, 30, tzinfo=plus_two)
    west_ts = datetime(2026, 7, 1, 7, 15, 30, tzinfo=minus_five)
    expected_utc = datetime(2026, 7, 1, 12, 15, 30, tzinfo=UTC)

    order = _make_order(created_at_utc=local_ts)
    assert order.created_at_utc == expected_utc
    assert order.created_at_utc.tzinfo == UTC

    event = OrderEvent(
        event_id="EVT-1",
        order_id="ORD-1",
        target_state=OrderState.ASN_RECEIVED,
        occurred_at_utc=west_ts,
        source="carrier",
    )
    assert event.occurred_at_utc == expected_utc
    assert event.occurred_at_utc.tzinfo == UTC

    audit = AuditRecord.model_validate(
        {
            "trace_id": "tr-1",
            "order_id": "ORD-1",
            "node": PipelineNode.CORE_FSM,
            "iteration": 1,
            "verdict": VerificationVerdict.SAT,
            "unsat_core_json": "[]",
            "payload_hash": VALID_SHA256,
            "created_at_utc": "2026-07-01T14:15:30+02:00",
        }
    )
    assert audit.created_at_utc == expected_utc
    assert audit.created_at_utc.tzinfo == UTC


def test_naive_datetimes_rejected_across_models() -> None:
    naive = datetime(2026, 7, 1, 12, 0, 0)
    with pytest.raises(ValidationError):
        _make_order(created_at_utc=naive)

    with pytest.raises(ValidationError):
        OrderEvent(
            event_id="EVT-1",
            order_id="ORD-1",
            target_state=OrderState.ASN_RECEIVED,
            occurred_at_utc=naive,
            source="carrier",
        )

    with pytest.raises(ValidationError):
        AuditRecord.model_validate(
            {
                "trace_id": "tr-1",
                "order_id": "ORD-1",
                "node": PipelineNode.CORE_FSM,
                "iteration": 1,
                "verdict": VerificationVerdict.SAT,
                "unsat_core_json": "[]",
                "payload_hash": VALID_SHA256,
                "created_at_utc": "2026-07-01T12:00:00",
            }
        )


def test_order_record_cod_currency_and_properties() -> None:
    no_cod = _make_order(cod_amount=None)
    assert no_cod.is_cod is False
    assert math.isclose(no_cod.total_items_weight_kg, 3.0)

    zero_cod = _make_order(cod_amount=Money(amount=Decimal("0"), currency="EUR"))
    assert zero_cod.is_cod is False

    active_cod = _make_order(cod_amount=Money(amount=Decimal("19.99"), currency="EUR"))
    assert active_cod.is_cod is True

    with pytest.raises(ValidationError):
        _make_order(cod_amount=Money(amount=Decimal("19.99"), currency="USD"))


def test_order_record_rejects_empty_items_and_bad_ids() -> None:
    dims = DimensionsCm(length_cm=10.0, width_cm=10.0, height_cm=10.0)
    with pytest.raises(ValidationError):
        OrderRecord(
            order_id="ORD-1",
            origin_country="DE",
            destination_country="DE",
            parcel=ParcelSpec(weight_kg=1.0, dimensions_cm=dims),
            items=(),
            declared_value=Money(amount=Decimal("10.00"), currency="EUR"),
            created_at_utc=UTC_TS,
        )

    for bad_id in ("", "-ORD-1", "ORD 1", "ORD/1"):
        with pytest.raises(ValidationError):
            OrderEvent(
                event_id="EVT-1",
                order_id=bad_id,
                target_state=OrderState.ASN_RECEIVED,
                occurred_at_utc=UTC_TS,
                source="wms",
            )


@pytest.mark.parametrize(
    "bad_unsat_json",
    ["not-json", "{}", '"string"', "[1, 2]", '["OK", 3]'],
)
def test_audit_record_rejects_invalid_unsat_core_json(bad_unsat_json: str) -> None:
    with pytest.raises(ValidationError):
        AuditRecord(
            trace_id="trace-1",
            order_id="ORD-1",
            node=PipelineNode.CEGIS_GENERIC,
            iteration=1,
            verdict=VerificationVerdict.UNSAT,
            unsat_core_json=bad_unsat_json,
            payload_hash=VALID_SHA256,
            created_at_utc=UTC_TS,
        )


@pytest.mark.parametrize(
    "bad_hash",
    ["a" * 63, "a" * 65, "A" * 64, "g" * 64, ""],
)
def test_audit_record_rejects_invalid_payload_hash(bad_hash: str) -> None:
    with pytest.raises(ValidationError):
        AuditRecord(
            trace_id="trace-1",
            order_id="ORD-1",
            node=PipelineNode.CEGIS_GENERIC,
            iteration=1,
            verdict=VerificationVerdict.SAT,
            unsat_core_json="[]",
            payload_hash=bad_hash,
            created_at_utc=UTC_TS,
        )


def test_compute_payload_hash_determinism_and_key_order_invariance() -> None:
    order_a = _make_order()
    order_b = _make_order()
    hash_a = compute_payload_hash(order_a)
    hash_b = compute_payload_hash(order_b)
    assert len(hash_a) == 64
    assert hash_a == hash_b

    order_c = _make_order(destination_country="FR")
    assert compute_payload_hash(order_c) != hash_a

    map_1: dict[str, Any] = {"b": 2, "a": {"y": 10, "x": 20}, "ts": UTC_TS}
    map_2: dict[str, Any] = {"ts": UTC_TS, "a": {"x": 20, "y": 10}, "b": 2}
    assert compute_payload_hash(map_1) == compute_payload_hash(map_2)

    raw_text = "deterministic-payload"
    expected_raw = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    assert compute_payload_hash(raw_text) == expected_raw


def test_enum_values_cover_expected_domains() -> None:
    assert {z.value for z in TempZone} == {"dry", "chilled", "frozen"}
    assert {c.value for c in CargoClass} == {
        "general",
        "food",
        "chemical",
        "fragile",
        "battery",
    }


@seed(20260101)
@settings(max_examples=100, deadline=None)
@given(
    pairs=st.lists(
        st.tuples(
            st.text(alphabet="abcdef0123456789_", min_size=1, max_size=8),
            st.integers(min_value=-1000, max_value=1000),
        ),
        min_size=1,
        max_size=12,
        unique_by=lambda item: item[0],
    )
)
def test_compute_payload_hash_mapping_permutation_invariance(
    pairs: list[tuple[str, int]],
) -> None:
    forward = dict(pairs)
    reversed_map = dict(reversed(pairs))
    digest_fwd = compute_payload_hash(forward)
    digest_rev = compute_payload_hash(reversed_map)
    assert digest_fwd == digest_rev
    assert len(digest_fwd) == 64
    assert all(ch in "0123456789abcdef" for ch in digest_fwd)
