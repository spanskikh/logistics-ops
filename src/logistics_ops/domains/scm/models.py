"""Strict Pydantic v2 models for Supply Chain Management verification."""

from __future__ import annotations

from pydantic import Field

from logistics_ops.core.primitives import Bps
from logistics_ops.models import StrictDomainModel, StrictInt

_ID_PAT = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"


class EchelonStockState(StrictDomainModel):
    """Multi-echelon inventory position and policy thresholds for one SKU."""

    echelon_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    sku_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    on_hand_units: StrictInt = Field(ge=0)
    in_transit_units: StrictInt = Field(ge=0)
    backorder_units: StrictInt = Field(ge=0)
    safety_stock_units: StrictInt = Field(ge=0)
    reorder_point_units: StrictInt = Field(ge=0)
    max_stock_units: StrictInt = Field(gt=0)
    forecast_demand_units: StrictInt = Field(ge=0)
    bullwhip_damping_cap_units: StrictInt = Field(ge=0)
    min_supplier_otif_bps: Bps = 9500


class SupplierSlaSpec(StrictDomainModel):
    """Supplier OTIF performance and lead-time SLA contract."""

    supplier_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    otif_bps: Bps
    lead_time_hours: StrictInt = Field(ge=1, le=8760)
    max_sla_lead_time_hours: StrictInt = Field(ge=1, le=8760)


class ReplenishmentProposal(StrictDomainModel):
    """Proposed replenishment order routed from supplier to echelon."""

    order_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    echelon_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    sku_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    supplier_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    order_qty_units: StrictInt = Field(gt=0)


class ScmPlanInput(StrictDomainModel):
    """Complete input bundle for SCM Z3 + DuckDB verification."""

    plan_id: str = Field(min_length=1, max_length=64, pattern=_ID_PAT)
    echelons: tuple[EchelonStockState, ...] = Field(min_length=1)
    suppliers: tuple[SupplierSlaSpec, ...] = Field(min_length=1)
    orders: tuple[ReplenishmentProposal, ...] = ()
