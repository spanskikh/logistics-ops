"""Fixed-point physical units and GS1/SSCC check-digit primitives."""

from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator, Field

from logistics_ops.models import StrictInt

MassMg = Annotated[StrictInt, Field(ge=0, le=100_000_000_000)]
VolMl = Annotated[StrictInt, Field(ge=0, le=100_000_000_000)]
TempMilliC = Annotated[StrictInt, Field(ge=-80_000, le=80_000)]
EpochSec = Annotated[StrictInt, Field(ge=0, le=4_102_444_800)]
Bps = Annotated[StrictInt, Field(ge=0, le=10_000)]


def compute_gs1_check_digit(body_digits: str) -> int:
    """Compute standard GS1 Mod-10 check digit from right to left."""
    if not body_digits or not body_digits.isdigit():
        raise ValueError("GS1 digit body must contain only ASCII digits.")
    total = 0
    for idx, ch in enumerate(reversed(body_digits)):
        weight = 3 if idx % 2 == 0 else 1
        total += int(ch) * weight
    return (10 - (total % 10)) % 10


def validate_sscc18(value: str) -> str:
    """Validate an 18-digit GS1 SSCC identifier including check digit."""
    if len(value) != 18 or not value.isdigit():
        raise ValueError("SSCC-18 must be exactly 18 ASCII digits.")
    expected = compute_gs1_check_digit(value[:17])
    if int(value[17]) != expected:
        raise ValueError("Invalid SSCC-18 check digit.")
    return value


def validate_gtin14(value: str) -> str:
    """Validate a 14-digit GS1 GTIN identifier including check digit."""
    if len(value) != 14 or not value.isdigit():
        raise ValueError("GTIN-14 must be exactly 14 ASCII digits.")
    expected = compute_gs1_check_digit(value[:13])
    if int(value[13]) != expected:
        raise ValueError("Invalid GTIN-14 check digit.")
    return value


SSCC18 = Annotated[str, AfterValidator(validate_sscc18)]
GTIN14 = Annotated[str, AfterValidator(validate_gtin14)]
