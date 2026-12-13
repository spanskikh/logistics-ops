"""Strict Pydantic v2 models for Warehouse domain verification."""

from __future__ import annotations

from pydantic import Field

from logistics_ops.core.models import ColdBandSpec, FixedPointBounds
from logistics_ops.core.primitives import (
    EpochSec,
    MassMg,
    TempMilliC,
    VolMl,
)
from logistics_ops.models import StrictDomainModel, StrictInt

_ID_PAT = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"


class WarehouseBinState(StrictDomainModel):
    """Physical warehouse storage bin with thermal and capacity limits."""

    bin_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    zone_temp_mc: TempMilliC
    bounds: FixedPointBounds
    occupied_mass_mg: MassMg = 0
    occupied_vol_ml: VolMl = 0


class InventoryLot(StrictDomainModel):
    """Lot-tracked SKU stock inside a warehouse bin."""

    lot_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    sku_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    bin_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    available_qty: StrictInt = Field(ge=0)
    unit_mass_mg: MassMg = Field(gt=0)
    unit_vol_ml: VolMl = Field(gt=0)
    expiry_ts: EpochSec
    dwell_sec: StrictInt = Field(ge=0)
    cold_band: ColdBandSpec
    pickable: bool = True


class PickDirective(StrictDomainModel):
    """Candidate pick instruction referencing a specific inventory lot."""

    pick_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    lot_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    sku_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    pick_qty: StrictInt = Field(gt=0)


class ToteLayerLoad(StrictDomainModel):
    """Stacked tote/pallet mass distribution for center-of-gravity checks."""

    tote_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    max_total_mass_mg: MassMg = Field(gt=0)
    lower_layer_mass_mg: MassMg = Field(ge=0)
    upper_layer_mass_mg: MassMg = Field(ge=0)


class WarehouseFlowInput(StrictDomainModel):
    """Complete input bundle for Warehouse Z3 + DuckDB verification."""

    facility_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    bins: tuple[WarehouseBinState, ...] = Field(min_length=1)
    lots: tuple[InventoryLot, ...] = Field(min_length=1)
    picks: tuple[PickDirective, ...] = ()
    totes: tuple[ToteLayerLoad, ...] = ()
