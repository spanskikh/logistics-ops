"""Strict Pydantic v2 models for Expedition transport verification."""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field, model_validator

from logistics_ops.core.primitives import (
    SSCC18,
    EpochSec,
    MassMg,
)
from logistics_ops.models import StrictDomainModel, StrictInt, TempZone

_ID_PAT = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"


class AdrHazardClass(StrEnum):
    """ADR dangerous goods segregation classes."""

    NONE = "NONE"
    CLASS_2_GAS = "CLASS_2_GAS"
    CLASS_3_FLAMMABLE = "CLASS_3_FLAMMABLE"
    CLASS_8_CORROSIVE = "CLASS_8_CORROSIVE"
    CLASS_9_LITHIUM = "CLASS_9_LITHIUM"


class VehicleAxleSpec(StrictDomainModel):
    """Vehicle payload and front/rear axle mass limits."""

    vehicle_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    max_payload_mg: MassMg = Field(gt=0)
    max_front_axle_mg: MassMg = Field(gt=0)
    max_rear_axle_mg: MassMg = Field(gt=0)
    compartment_count: StrictInt = Field(ge=1, le=8)


class StopSchedule(StrictDomainModel):
    """Planned route stop with ETA window and unit pickup/delivery counts."""

    stop_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    sequence: StrictInt = Field(ge=1)
    eta_ts: EpochSec
    window_start_ts: EpochSec
    window_end_ts: EpochSec
    delivered_units: StrictInt = Field(ge=0)
    pickup_units: StrictInt = Field(ge=0)

    @model_validator(mode="after")
    def _check_window(self) -> StopSchedule:
        if self.window_start_ts > self.window_end_ts:
            raise ValueError("window_start_ts must not exceed window_end_ts.")
        return self


class ShipmentSsccUnit(StrictDomainModel):
    """SSCC-18 pallet/tote loaded onto an expedition vehicle compartment."""

    sscc: SSCC18
    compartment_index: StrictInt = Field(ge=0, le=7)
    axle_position: str = Field(pattern=r"^(front|rear)$")
    gross_mass_mg: MassMg = Field(gt=0)
    temp_zone: TempZone = TempZone.DRY
    adr_class: AdrHazardClass = AdrHazardClass.NONE
    is_food_grade: bool = False


class ExpeditionManifestInput(StrictDomainModel):
    """Complete input bundle for Expedition Z3 + DuckDB verification."""

    route_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    depart_ts: EpochSec
    cutoff_ts: EpochSec
    vehicle: VehicleAxleSpec
    stops: tuple[StopSchedule, ...] = Field(min_length=1)
    units: tuple[ShipmentSsccUnit, ...] = Field(min_length=1)
    terminal_units: StrictInt = Field(ge=0)
