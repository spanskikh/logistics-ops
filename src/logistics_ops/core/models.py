"""Common Pydantic v2 frozen domain contracts shared across domains."""

from __future__ import annotations

from typing import Any

from pydantic import Field, model_validator

from logistics_ops.core.primitives import (
    GTIN14,
    MassMg,
    TempMilliC,
    VolMl,
)
from logistics_ops.models import (
    CargoClass,
    StrictDomainModel,
    StrictInt,
    TempZone,
    VerificationVerdict,
)

_ID_PAT = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
EchelonId = str


class ColdBandSpec(StrictDomainModel):
    """Fixed-point thermal envelope in milli-degrees Celsius."""

    zone: TempZone
    min_temp_mc: TempMilliC
    max_temp_mc: TempMilliC
    max_dwell_sec: StrictInt = Field(gt=0, le=86_400 * 30)

    @model_validator(mode="after")
    def _check_bounds(self) -> ColdBandSpec:
        if self.min_temp_mc > self.max_temp_mc:
            raise ValueError("min_temp_mc must not exceed max_temp_mc.")
        return self


class FixedPointBounds(StrictDomainModel):
    """Non-negative fixed-point mass (mg) and volume (mL) capacity."""

    max_mass_mg: MassMg = Field(gt=0)
    max_vol_ml: VolMl = Field(gt=0)


class LocationNode(StrictDomainModel):
    """Canonical supply chain / warehouse / hub node descriptor."""

    node_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    role: str = Field(min_length=1, max_length=32)
    country_code: str = Field(min_length=2, max_length=2)


class SkuCoreSpec(StrictDomainModel):
    """Shared SKU physical & thermal contract across all logistics domains."""

    sku_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    gtin14: GTIN14 | None = None
    unit_mass_mg: MassMg = Field(gt=0)
    unit_vol_ml: VolMl = Field(gt=0)
    temp_band: ColdBandSpec
    cargo_class: CargoClass = CargoClass.GENERAL


class DomainGateVerdict(StrictDomainModel):
    """Deterministic Z3 + DuckDB verification outcome for a domain flow."""

    domain: str = Field(min_length=1, max_length=32)
    verdict: VerificationVerdict
    passed: bool
    violated_invariants: tuple[str, ...] = ()
    unsat_core: tuple[str, ...] = ()
    diagnostics: str = ""
    duckdb_summary: dict[str, Any] = Field(default_factory=dict)
