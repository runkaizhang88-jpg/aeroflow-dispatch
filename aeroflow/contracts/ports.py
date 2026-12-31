"""
Pydantic v2 Strongly-Typed Port Contracts for AeroFlow Dispatch DAG Kernel (v5.0).

Every inter-node socket output is validated at runtime against its canonical schema
before propagating downstream, eliminating silent cross-module key-name mismatches
(e.g. `redispatch_dest` vs `redispatch_dest1`, `cum_nm` vs `cum_dist_nm`,
`cruise_fuel_burn_kg_hr` vs `cruise_burn_kg_hr`, `runway_pcr` vs `pavement_pcr`).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Type

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class ContractValidationError(ValueError):
    """Raised when a node emits a payload violating its declared port contract."""


class _PortBase(BaseModel):
    model_config = ConfigDict(extra="allow")


class AirportRefContract(_PortBase):
    icao: str = Field(min_length=4, max_length=4)
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    elev_ft: float
    longest_rwy_m: float = Field(gt=0)


class FlightTaskContract(_PortBase):
    flight_no: str = Field(min_length=2)
    dep: AirportRefContract
    dest: AirportRefContract
    altn: AirportRefContract
    altn2: Optional[AirportRefContract] = None
    takeoff_altn: Optional[AirportRefContract] = None
    redispatch_dest1: Optional[AirportRefContract] = None
    cruise_fl: int = Field(ge=100, le=510)
    cost_index: int = Field(ge=0, le=999)
    pbn_spec: str
    etops_rule_min: int = Field(ge=0)


class AircraftPerfSection(_PortBase):
    cruise_fuel_burn_kg_hr: float = Field(gt=0)
    ref_toda_sl_m: float = Field(gt=0)
    ref_lda_sl_m: float = Field(gt=0)
    holding_fuel_kg_hr: float = Field(gt=0)


class AircraftEffectiveSection(_PortBase):
    oew_kg: float = Field(gt=0)
    mzfw_kg: float = Field(gt=0)
    mtow_kg: float = Field(gt=0)
    mlw_kg: float = Field(gt=0)
    min_runway_m: float = Field(gt=0)
    cruise_burn_multiplier: float = Field(gt=0)


class AircraftContract(_PortBase):
    code: str = Field(min_length=3)
    registration: str = Field(min_length=2)
    performance: AircraftPerfSection
    effective: AircraftEffectiveSection
    active_mels: List[Dict[str, Any]] = Field(default_factory=list)


class PayloadManifestContract(_PortBase):
    manifest_hash: str = Field(min_length=8)
    total_pax: int = Field(ge=0)
    payload_kg: float = Field(ge=0)
    zfw_kg: float = Field(gt=0)
    hold_limits_ok: bool


class WeatherStationContract(_PortBase):
    icao: str
    is_valid: bool
    data_status: str
    vis_m: Optional[int] = Field(default=None, ge=0)
    ceiling_m: Optional[int] = Field(default=None, ge=0)
    wind_components: Dict[str, Any] = Field(default_factory=dict)


class WeatherBundleContract(_PortBase):
    dep: WeatherStationContract
    dest: WeatherStationContract
    altn: WeatherStationContract


class NotamReportContract(_PortBase):
    data_status: str
    by_airport: Dict[str, Dict[str, Any]]


class NavlogLegContract(_PortBase):
    fix: str
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    cum_nm: float = Field(ge=0.0)
    cum_min: float = Field(ge=0.0)
    wind_comp: float


class BuffetCeilingContract(_PortBase):
    max_fl_buffet: float = Field(ge=100, le=510)
    opt_fl_dynamic: Optional[float] = None
    margin_to_13g_ft: Optional[float] = None


class RouteNavContract(_PortBase):
    route_dist_nm: float = Field(gt=0)
    eet_min: float = Field(gt=0)
    effective_fl: int = Field(ge=100, le=510)
    cruise_gs_kt: float = Field(gt=100)
    cruise_tas_kt: float = Field(gt=100)
    navlog: List[NavlogLegContract] = Field(min_length=2)
    buffet_ceiling: Optional[BuffetCeilingContract] = None


class UpperAirContract(_PortBase):
    source_provider: Optional[str] = None
    levels_hpa: Optional[List[int]] = None


class AlternatePolicyContract(_PortBase):
    alternate_required: bool
    two_alternates_required: bool
    policy_legal: bool
    dest_meets_landing: bool
    dep_meets_takeoff: bool = True


class AcrPcrContract(_PortBase):
    aircraft_acr: float = Field(ge=0)
    runway_pcr: float = Field(gt=0)
    pavement_ok: bool
    pavement_mtow_kg: float = Field(ge=0)


class RunwayPerfContract(_PortBase):
    dep_icao: str
    dest_icao: str
    perf_model_source: str
    operational_mtow_kg: float = Field(ge=0)
    operational_mlw_kg: float = Field(ge=0)
    to_limiting_factor: str
    ldg_limiting_factor: str
    rwycc_prohibited: bool
    acr_pcr: AcrPcrContract


class FuelPlanContract(_PortBase):
    manifest_hash: str = Field(min_length=8)
    trip_kg: float = Field(ge=0)
    contingency_kg: float = Field(ge=0)
    alternate_kg: float = Field(ge=0)
    final_reserve_kg: float = Field(gt=0)
    takeoff_fuel_kg: float = Field(gt=0)
    block_fuel_kg: float = Field(gt=0)
    within_tank_limit: bool


class CoupledConvergenceContract(_PortBase):
    converged: bool
    delta_tow_kg: float = Field(ge=0.0)
    iterations: int = Field(ge=1)


class LoadsheetContract(_PortBase):
    manifest_hash: str = Field(min_length=8)
    zfw_kg: float = Field(gt=0)
    tow_kg: float = Field(gt=0)
    lw_kg: float = Field(gt=0)
    effective_mtow_kg: float = Field(ge=0)
    effective_mlw_kg: float = Field(ge=0)
    cg_ok: bool
    all_ok: bool
    coupled_convergence: Optional[CoupledConvergenceContract] = None


class ComplianceContract(_PortBase):
    decision: str
    verdict: str
    checks: List[Dict[str, Any]] = Field(min_length=10)


class OFPReleaseContract(_PortBase):
    flight_no: str
    decision: str
    dep_icao: str
    dest_icao: str
    block_fuel_kg: float = Field(gt=0)
    zfw_kg: float = Field(gt=0)
    tow_kg: float = Field(gt=0)
    arinc633_xml: str


class FlightWatchContract(_PortBase):
    flight_no: str
    position: Dict[str, float]
    actual_fob_kg: float = Field(ge=0)
    est_landing_fuel_kg: float
    final_reserve_kg: float = Field(gt=0)
    fuel_state: str
    dest_weather_bad: bool


class DivertPlanContract(_PortBase):
    flight_no: str
    action: str
    directive: str
    alternates: List[Dict[str, Any]]


class DiffReportContract(_PortBase):
    label_a: str
    label_b: str
    deltas: Dict[str, Any]
    recommendation: str


PORT_CONTRACTS: Dict[str, Type[BaseModel]] = {
    "FLIGHT_TASK": FlightTaskContract,
    "AIRCRAFT": AircraftContract,
    "PAYLOAD_MANIFEST": PayloadManifestContract,
    "WX_DATA": WeatherBundleContract,
    "UPPER_AIR": UpperAirContract,
    "NOTAM_DATA": NotamReportContract,
    "ROUTE_NAV": RouteNavContract,
    "ALTN_POLICY": AlternatePolicyContract,
    "RWY_PERF": RunwayPerfContract,
    "FUEL_PLAN": FuelPlanContract,
    "LOADSHEET": LoadsheetContract,
    "COMPLIANCE": ComplianceContract,
    "OFP_RELEASE": OFPReleaseContract,
    "FLIGHT_WATCH": FlightWatchContract,
    "DIVERT_PLAN": DivertPlanContract,
    "DIFF_REPORT": DiffReportContract,
}


def validate_port_payload(port_type: str, payload: Any, *, node_title: str = "") -> None:
    """Validate an emitted port payload against its strict Pydantic v2 contract."""
    model_cls = PORT_CONTRACTS.get(port_type)
    if model_cls is None or payload is None:
        return
    try:
        model_cls.model_validate(payload)
    except ValidationError as exc:
        first_err = exc.errors()[0] if exc.errors() else {"loc": (), "msg": str(exc)}
        loc = ".".join(str(x) for x in first_err.get("loc", ()))
        raise ContractValidationError(
            f"Port contract violation on [{node_title}] ({port_type}) at '{loc}': {first_err.get('msg')}"
        ) from exc
