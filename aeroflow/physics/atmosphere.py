"""
International Standard Atmosphere (ISA) and Mach/TAS kinematics models.

References:
- ICAO Doc 7488 (Manual of the ICAO Standard Atmosphere)
"""

from __future__ import annotations

import math

TROPOPAUSE_FT = 36089.0
SEA_LEVEL_TEMP_C = 15.0
LAPSE_RATE_C_PER_1000FT = 1.98
TROPOPAUSE_TEMP_C = -56.5
KELVIN_OFFSET = 273.15
STD_QNH_HPA = 1013.25


def isa_temperature_c(altitude_ft: float) -> float:
    """Compute ISA standard static air temperature (deg C) at pressure altitude (ft)."""
    if altitude_ft <= TROPOPAUSE_FT:
        return round(SEA_LEVEL_TEMP_C - (altitude_ft / 1000.0) * LAPSE_RATE_C_PER_1000FT, 2)
    return TROPOPAUSE_TEMP_C


def oat_c(altitude_ft: float, isa_dev_c: float = 0.0) -> float:
    """Outside Air Temperature (deg C) given altitude (ft) and ISA deviation."""
    return round(isa_temperature_c(altitude_ft) + isa_dev_c, 2)


def speed_of_sound_kt(temp_c: float) -> float:
    """Local speed of sound in knots: a = 38.967854 * sqrt(T_kelvin)."""
    t_k = max(180.0, temp_c + KELVIN_OFFSET)
    return round(38.967854 * math.sqrt(t_k), 2)


def mach_to_tas_kt(mach: float, altitude_ft: float, isa_dev_c: float = 0.0) -> float:
    """Convert cruise Mach number to True Airspeed (kt) via local speed of sound."""
    sat = oat_c(altitude_ft, isa_dev_c)
    return round(mach * speed_of_sound_kt(sat), 1)


def pressure_altitude_ft(elevation_ft: float, qnh_hpa: float) -> float:
    """Pressure altitude approximation: PA = Elev + (1013.25 - QNH) * 27.3 ft/hPa."""
    return round(elevation_ft + (STD_QNH_HPA - qnh_hpa) * 27.3, 1)


def density_altitude_ft(elevation_ft: float, qnh_hpa: float, temp_c: float) -> float:
    """Density altitude approximation: DA = PA + 118.8 * (OAT - ISA_at_PA)."""
    pa = pressure_altitude_ft(elevation_ft, qnh_hpa)
    isa_t = isa_temperature_c(pa)
    return round(pa + 118.8 * (temp_c - isa_t), 1)
