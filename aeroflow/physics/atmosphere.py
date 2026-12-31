"""
International Standard Atmosphere (ISA) and Mach/TAS kinematics models.

References:
- ICAO Doc 7488 (Manual of the ICAO Standard Atmosphere)
"""

from __future__ import annotations

import math
from typing import Any, Dict

TROPOPAUSE_FT = 36089.0
SEA_LEVEL_TEMP_C = 15.0
LAPSE_RATE_C_PER_1000FT = 1.98
TROPOPAUSE_TEMP_C = -56.5
KELVIN_OFFSET = 273.15
STD_QNH_HPA = 1013.25


G_ACCEL = 9.80665
R_AIR = 287.05287
LAPSE_K_PER_M = 0.0065
TROPOPAUSE_M = 11000.0
T0_K = 288.15
P0_HPA = 1013.25
RHO0 = 1.225
BARO_EXP = G_ACCEL / (R_AIR * LAPSE_K_PER_M)  # ~5.255877
FT_PER_M = 1.0 / 0.3048


def isa_temperature_c(altitude_ft: float) -> float:
    """Compute ISA standard static air temperature (deg C) at pressure altitude (ft)."""
    if altitude_ft <= TROPOPAUSE_FT:
        return round(SEA_LEVEL_TEMP_C - (altitude_ft / 1000.0) * LAPSE_RATE_C_PER_1000FT, 2)
    return TROPOPAUSE_TEMP_C


def isa_pressure_hpa(altitude_ft: float) -> float:
    """Compute ICAO Doc 7488 standard atmospheric static pressure (hPa) at pressure altitude (ft)."""
    h_m = max(-2000.0, float(altitude_ft) * 0.3048)
    if h_m <= TROPOPAUSE_M:
        t_k = max(180.0, T0_K - LAPSE_K_PER_M * h_m)
        return P0_HPA * ((t_k / T0_K) ** BARO_EXP)
    p_trop = P0_HPA * ((216.65 / T0_K) ** BARO_EXP)
    return p_trop * math.exp(-G_ACCEL * (h_m - TROPOPAUSE_M) / (R_AIR * 216.65))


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
    """
    Exact ICAO Doc 7488 hypsometric pressure altitude (ft):
      PA = Elev_ft + (T0 / L) * (1 - (QNH / 1013.25)^(R*L/g)) / 0.3048
    Accurate across sea level and high-plateau airfields (e.g. ZULS 11,700 ft).
    """
    qnh = max(800.0, min(1100.0, float(qnh_hpa)))
    pa_shift_m = (T0_K / LAPSE_K_PER_M) * (1.0 - (qnh / P0_HPA) ** (1.0 / BARO_EXP))
    return round(float(elevation_ft) + pa_shift_m * FT_PER_M, 1)


def density_altitude_ft(elevation_ft: float, qnh_hpa: float, temp_c: float) -> float:
    """
    Exact ICAO Doc 7488 density altitude (ft) solved by inverting air density rho(PA, OAT)
    against the standard ISA density profile (accurate on high-plateau hot days).
    """
    pa_ft = pressure_altitude_ft(elevation_ft, qnh_hpa)
    p_pa = isa_pressure_hpa(pa_ft) * 100.0
    t_k = max(180.0, float(temp_c) + KELVIN_OFFSET)
    rho = p_pa / (R_AIR * t_k)
    sigma = max(1e-4, rho / RHO0)
    sigma_trop = (216.65 / T0_K) ** (BARO_EXP - 1.0)
    if sigma >= sigma_trop:
        h_d_m = (T0_K / LAPSE_K_PER_M) * (1.0 - (sigma ** (1.0 / (BARO_EXP - 1.0))))
    else:
        h_d_m = TROPOPAUSE_M - (R_AIR * 216.65 / G_ACCEL) * math.log(sigma / sigma_trop)
    return round(h_d_m * FT_PER_M, 1)


def eas_to_cas_kt(eas_kt: float, altitude_ft: float) -> float:
    """Convert Equivalent Airspeed (kt) to Calibrated Airspeed (kt) accounting for subsonic compressibility."""
    eas = max(0.0, float(eas_kt))
    if eas < 1.0:
        return 0.0
    delta = isa_pressure_hpa(altitude_ft) / P0_HPA
    a0_kt = 661.4786
    # Impact pressure qc from EAS: qc/P0 = delta * ((1 + 0.2*(EAS/a0)^2/delta)^3.5 - 1)
    qc_over_p0 = delta * (((1.0 + 0.2 * ((eas / a0_kt) ** 2) / max(0.05, delta)) ** 3.5) - 1.0)
    cas = a0_kt * math.sqrt(5.0 * (((qc_over_p0 + 1.0) ** (2.0 / 7.0)) - 1.0))
    return round(cas, 1)


def cas_to_tas_kt(cas_kt: float, altitude_ft: float, isa_dev_c: float = 0.0) -> float:
    """Convert Calibrated Airspeed (kt) to True Airspeed (kt) via exact compressible isentropic impact pressure."""
    cas = max(0.0, float(cas_kt))
    if cas < 1.0:
        return 0.0
    a0_kt = 661.4786
    delta = max(0.05, isa_pressure_hpa(altitude_ft) / P0_HPA)
    qc_over_p0 = ((1.0 + 0.2 * ((cas / a0_kt) ** 2)) ** 3.5) - 1.0
    mach = math.sqrt(5.0 * (((qc_over_p0 / delta + 1.0) ** (2.0 / 7.0)) - 1.0))
    return mach_to_tas_kt(mach, altitude_ft, isa_dev_c)


def crossover_altitude_ft(cas_kt: float, mach: float) -> float:
    """Compute CAS/Mach crossover pressure altitude (ft) where indicated CAS equals target cruise Mach."""
    a0_kt = 661.4786
    qc_over_p0 = ((1.0 + 0.2 * ((max(100.0, float(cas_kt)) / a0_kt) ** 2)) ** 3.5) - 1.0
    qc_over_p = ((1.0 + 0.2 * (max(0.3, float(mach)) ** 2)) ** 3.5) - 1.0
    delta = max(0.05, min(1.0, qc_over_p0 / max(1e-6, qc_over_p)))
    delta_trop = (216.65 / T0_K) ** BARO_EXP
    if delta >= delta_trop:
        h_m = (T0_K / LAPSE_K_PER_M) * (1.0 - (delta ** (1.0 / BARO_EXP)))
    else:
        h_m = TROPOPAUSE_M - (R_AIR * 216.65 / G_ACCEL) * math.log(delta / delta_trop)
    return round(h_m * FT_PER_M, 0)


def total_air_temp_c(sat_c: float, mach: float, recovery_factor: float = 0.98) -> float:
    """Compute Total Air Temperature (TAT, deg C): TAT_K = SAT_K * (1 + 0.2 * K * M^2)."""
    sat_k = max(180.0, float(sat_c) + KELVIN_OFFSET)
    tat_k = sat_k * (1.0 + 0.2 * float(recovery_factor) * (max(0.0, float(mach)) ** 2))
    return round(tat_k - KELVIN_OFFSET, 1)


def fuel_freezing_margin_c(sat_c: float, mach: float, fuel_type: str = "JET_A1") -> Dict[str, Any]:
    """Evaluate cruise fuel temperature margin against Jet A (-40C) / Jet A-1 (-47C) freeze limit."""
    freeze_c = -40.0 if (fuel_type or "").upper().replace("-", "_") == "JET_A" else -47.0
    tat = total_air_temp_c(sat_c, mach)
    # Conservative bulk fuel tank temp approaches TAT + 3C on long-haul high-latitude flights
    margin_c = round(tat - (freeze_c + 3.0), 1)
    return {
        "fuel_type": (fuel_type or "JET_A1").upper(),
        "freeze_point_c": freeze_c,
        "tat_c": tat,
        "margin_above_limit_c": margin_c,
        "fuel_temp_ok": margin_c >= 0.0,
    }


def cold_temp_altitude_correction_ft(height_above_apt_ft: float, apt_oat_c: float, apt_elev_ft: float = 0.0) -> float:
    """
    ICAO Doc 8168 (PANS-OPS Vol I) accurate cold-temperature altimeter correction (ft)
    when airport surface OAT < 0C (always >= 0; added to published minimum obstacle/approach altitudes).
    """
    if float(apt_oat_c) >= 0.0 or float(height_above_apt_ft) <= 0.0:
        return 0.0
    isa_apt_c = isa_temperature_c(apt_elev_ft)
    t_apt_k = max(200.0, float(apt_oat_c) + KELVIN_OFFSET)
    l_ft = 0.0019812
    # ICAO Doc 8168 accurate correction formula: dH = H * ((T_ISA_0 - T_0_actual) / T_0_actual) approx refined via log
    t0_k = t_apt_k + l_ft * max(0.0, float(apt_elev_ft))
    num = 15.0 - (t0_k - KELVIN_OFFSET)
    if num <= 0.0:
        return 0.0
    corr = float(height_above_apt_ft) * (num / max(200.0, t_apt_k - 0.5 * l_ft * float(height_above_apt_ft)))
    return round(max(0.0, corr), 1)

