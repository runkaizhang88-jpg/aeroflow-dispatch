"""
ARINC 633-3 Bidirectional FlightPlan / WeightAndBalance / CrewBriefing XML Engine (v4.0).

Implements:
1. `export_arinc633_xml(ofp_release, release_record)`:
   Generates standards-structured ARINC 633-3 FlightPlan XML (`xmlns="http://aeec.aviation-ia.net/633"`)
   containing `<M633Header>`, `<FlightInfo>`, `<AircraftInfo>`, `<FuelSummary>`, `<WeightAndBalance>`,
   `<RouteNavlog>` waypoints (lat/lon/FL/wind/EFOB/MORA), `<ETOPS>`, `<PerformanceSummary>`, and
   `<DispatchReleaseSignature>` (X.509 certificate serial, key fingerprint & RFC 3161 TSA digest).
2. `parse_arinc633_xml(raw_xml)`:
   Parses and structurally validates inbound ARINC 633 FlightPlan XML from external OCC / EFB / FMS
   systems into canonical AeroFlow dispatch structures for bidirectional synchronization.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from xml.dom import minidom

try:
    from defusedxml import ElementTree as _SafeET  # type: ignore
except ImportError:  # pragma: no cover - fallback with strict DTD/ENTITY guard
    _SafeET = None

ARINC633_NS = "http://aeec.aviation-ia.net/633"
_XXE_PATTERN = re.compile(r"<!\s*(DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _safe_parse_xml(raw_xml: str) -> ET.Element:
    cleaned = (raw_xml or "").strip()
    if not cleaned:
        raise ValueError("Empty ARINC 633 XML payload.")
    if _XXE_PATTERN.search(cleaned):
        raise ValueError("Rejected XML containing forbidden DOCTYPE/ENTITY declaration (XXE protection).")
    if _SafeET is not None:
        return _SafeET.fromstring(cleaned)
    return ET.fromstring(cleaned)


def _sub(parent: ET.Element, tag: str, text: Optional[Any] = None, attrib: Optional[Dict[str, str]] = None) -> ET.Element:
    el = ET.SubElement(parent, tag, attrib or {})
    if text is not None:
        el.text = str(text)
    return el


def export_arinc633_xml(
    ofp_release: Dict[str, Any],
    release_record: Optional[Dict[str, Any]] = None,
) -> str:
    """Export an AeroFlow OFP + PKI Dispatch Release into ARINC 633-3 FlightPlan XML."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec = release_record or {}
    root = ET.Element(
        "FlightPlan",
        {
            "xmlns": ARINC633_NS,
            "schemaVersion": "ARINC-633-3",
            "schemaProfile": "AEROFLOW-633-3-SUBSET",
            "generatedAtUTC": now_iso,
        },
    )

    # 1. M633Header
    hdr = _sub(root, "M633Header")
    _sub(hdr, "Timestamp", now_iso)
    _sub(hdr, "FlightPlanId", rec.get("release_id") or f"OFP-{ofp_release.get('flight_no', 'AFL001')}")
    _sub(hdr, "AirlineId", rec.get("airline_id", "DEFAULT"))
    _sub(hdr, "Version", rec.get("version", 1))
    _sub(hdr, "AmendmentSeq", rec.get("amendment_seq", 0))
    _sub(hdr, "AuditHash", rec.get("audit_hash") or ofp_release.get("audit_hash", ""))
    _sub(hdr, "Decision", ofp_release.get("decision", "UNKNOWN"))

    # 2. FlightInfo
    fi = _sub(root, "FlightInfo")
    _sub(fi, "FlightNumber", ofp_release.get("flight_no", ""))
    _sub(fi, "DepartureAirport", ofp_release.get("dep_icao", ""))
    _sub(fi, "ArrivalAirport", ofp_release.get("dest_icao", ""))
    _sub(fi, "AlternateAirport1", ofp_release.get("altn_icao", ""))
    if ofp_release.get("altn2_icao"):
        _sub(fi, "AlternateAirport2", ofp_release["altn2_icao"])
    if ofp_release.get("takeoff_altn_icao"):
        _sub(fi, "TakeoffAlternateAirport", ofp_release["takeoff_altn_icao"])
    _sub(fi, "ScheduledDepartureUTC", ofp_release.get("std_utc") or ofp_release.get("reference_utc") or now_iso)
    _sub(fi, "EstimatedElapsedTimeMin", ofp_release.get("eet_min", 0))
    _sub(fi, "RouteDistanceNM", ofp_release.get("route_dist_nm", 0))
    _sub(fi, "CruiseFlightLevel", ofp_release.get("cruise_fl", 350))
    _sub(fi, "CostIndex", ofp_release.get("cost_index", 35))
    _sub(fi, "AirwayString", ofp_release.get("airway_string", "DCT"))

    # 3. AircraftInfo
    ac = _sub(root, "AircraftInfo")
    _sub(ac, "AircraftType", ofp_release.get("aircraft_code", ""))
    _sub(ac, "Registration", ofp_release.get("registration", ""))
    _sub(ac, "PerformanceModel", ofp_release.get("perf_model_source", "OPEN_TEM_POLAR"))

    # 4. FuelSummary (kg & L)
    fs = _sub(root, "FuelSummary", {"unit": "kg"})
    _sub(fs, "TaxiFuel", ofp_release.get("taxi_fuel_kg", 0))
    _sub(fs, "TripFuel", ofp_release.get("trip_fuel_kg", 0))
    _sub(fs, "ContingencyFuel", ofp_release.get("contingency_fuel_kg", 0))
    _sub(fs, "AlternateFuel", ofp_release.get("alternate_fuel_kg", 0))
    _sub(fs, "FinalReserveFuel", ofp_release.get("final_reserve_kg", 0))
    _sub(fs, "ExtraFuel", ofp_release.get("extra_fuel_kg", 0))
    _sub(fs, "BlockFuel", ofp_release.get("block_fuel_kg", 0))
    _sub(fs, "TakeoffFuel", ofp_release.get("takeoff_fuel_kg", 0))
    if ofp_release.get("fuel_density_kg_l"):
        _sub(fs, "FuelDensityKgPerL", ofp_release["fuel_density_kg_l"])
    if ofp_release.get("block_fuel_volume_l"):
        _sub(fs, "BlockFuelVolumeL", ofp_release["block_fuel_volume_l"])

    # 5. WeightAndBalance
    wb = _sub(root, "WeightAndBalance", {"unit": "kg"})
    _sub(wb, "ManifestHash", ofp_release.get("manifest_hash", ""))
    _sub(wb, "Payload", ofp_release.get("payload_kg", 0))
    _sub(wb, "ZeroFuelWeight", ofp_release.get("zfw_kg", 0))
    _sub(wb, "TakeoffWeight", ofp_release.get("tow_kg", 0))
    _sub(wb, "LandingWeight", ofp_release.get("lw_kg", 0))
    _sub(wb, "Underload", ofp_release.get("underload_kg", 0))
    _sub(wb, "ZFWCGPercentMAC", ofp_release.get("zfw_mac", 0))
    _sub(wb, "TOWCGPercentMAC", ofp_release.get("tow_mac", 0))
    _sub(wb, "LWCGPercentMAC", ofp_release.get("lw_mac", 0))

    # 6. Waypoints (Navlog — includes ARINC 633 angular seconds attributes alongside decimal degrees)
    wps = _sub(root, "Waypoints")
    for idx, lg in enumerate(ofp_release.get("navlog") or []):
        lat_v = float(lg.get("lat", 0.0))
        lon_v = float(lg.get("lon", 0.0))
        wp = _sub(
            wps,
            "Waypoint",
            attrib={
                "seq": str(idx + 1),
                "ident": str(lg.get("fix", f"WP{idx}")),
                "airway": str(lg.get("airway", "DCT")),
                "phase": str(lg.get("phase", "CRZ")),
            },
        )
        _sub(wp, "Latitude", lat_v, {"arcSec": str(round(lat_v * 3600.0, 2))})
        _sub(wp, "Longitude", lon_v, {"arcSec": str(round(lon_v * 3600.0, 2))})
        _sub(wp, "FlightLevel", lg.get("fl", ofp_release.get("cruise_fl", 350)))
        _sub(wp, "LegDistNM", lg.get("leg_nm", 0.0))
        _sub(wp, "CumTimeMin", lg.get("cum_min", 0))
        wind_val = lg.get("wind_comp") if lg.get("wind_comp") is not None else lg.get("wind_comp_kt", 0.0)
        _sub(wp, "WindComponentKt", wind_val)
        if lg.get("wind_dir_deg") is not None:
            _sub(wp, "WindDirDeg", lg["wind_dir_deg"])
        if lg.get("wind_speed_kt") is not None:
            _sub(wp, "WindSpeedKt", lg["wind_speed_kt"])
        _sub(wp, "EstimatedFuelOnBoardKg", lg.get("efob_kg", 0))
        _sub(wp, "MORAFeet", lg.get("mora_ft", 0))

    # 7. ETOPS / ETP Critical Fuel & Drift-Down Summary
    etp = ofp_release.get("etp") or {}
    etops_el = _sub(root, "ETOPS")
    _sub(etops_el, "RuleMinutes", etp.get("etops_rule_min", 0))
    _sub(etops_el, "ETPPair", etp.get("etp_pair", ""))
    _sub(etops_el, "ETPDistFromDepNM", etp.get("etp_dist_from_dep_nm", 0))
    _sub(etops_el, "ETPDivertMin", etp.get("etp_divert_min", 0))
    _sub(etops_el, "CFSRequiredKg", etp.get("cfs_fuel_required_kg", 0))
    _sub(etops_el, "CFSGoverningScenario", etp.get("cfs_governing_scenario", "OEI"))
    _sub(etops_el, "OEIDriftDownCeilingFt", etp.get("oei_driftdown_ceiling_ft", 0))

    # 8. PerformanceSummary (Takeoff / Landing / V-speeds / Flex / ACR-PCR)
    rp = ofp_release.get("rwy_perf") or {}
    perf_el = _sub(root, "PerformanceSummary")
    _sub(perf_el, "ModelTier", rp.get("perf_engine_tier", "NON_CERTIFIED_TEM"))
    _sub(perf_el, "DepartureRunway", rp.get("dep_runway_ident", ofp_release.get("dep_runway", "")))
    _sub(perf_el, "DestinationRunway", rp.get("dest_runway_ident", ofp_release.get("dest_runway", "")))
    _sub(perf_el, "SelectedFlap", rp.get("selected_flap", ""))
    _sub(perf_el, "FlexTempC", rp.get("flex_temp_c") if rp.get("flex_temp_c") is not None else "TOGA")
    _sub(perf_el, "V1Kt", rp.get("v1_kt", 0))
    _sub(perf_el, "VRKt", rp.get("vr_kt", 0))
    _sub(perf_el, "V2Kt", rp.get("v2_kt", 0))
    _sub(perf_el, "OperationalMTOWKg", rp.get("operational_mtow_kg", 0))
    _sub(perf_el, "OperationalMLWKg", rp.get("operational_mlw_kg", 0))

    # 9. DispatchReleaseSignatures (X.509 + RFC 3161)
    sigs_el = _sub(root, "DispatchReleaseSignatures")
    for s in rec.get("signoffs") or []:
        se = _sub(sigs_el, "Signature", attrib={"role": str(s.get("role", ""))})
        _sub(se, "SignerName", s.get("signer_name", ""))
        _sub(se, "LicenseNo", s.get("license_no", ""))
        _sub(se, "SignedAtUTC", s.get("signed_at_utc", ""))
        _sub(se, "KeyFingerprint", s.get("key_fingerprint", ""))
        _sub(se, "CertSerialHex", s.get("cert_serial_hex", ""))
        _sub(se, "RFC3161DigestSHA256", s.get("tsa_token_sha256", ""))
        _sub(se, "SignatureEd25519B64", s.get("signature_ed25519_b64", ""))

    rough = ET.tostring(root, encoding="utf-8")
    return minidom.parseString(rough).toprettyxml(indent="  ", encoding="utf-8").decode("utf-8")


def _local(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def _child_text(parent: Optional[ET.Element], name: str, default: str = "") -> str:
    if parent is None:
        return default
    for c in parent:
        if _local(c.tag) == name and c.text is not None:
            return c.text.strip()
    return default


def parse_arinc633_xml(raw_xml: str) -> Dict[str, Any]:
    """
    Parse and structurally validate an inbound ARINC 633-3 FlightPlan XML payload
    into canonical AeroFlow dispatch fields for bidirectional OCC/EFB synchronization.
    """
    root = _safe_parse_xml(raw_xml)
    if _local(root.tag) != "FlightPlan":
        raise ValueError(f"Expected ARINC 633 root element <FlightPlan>, got <{_local(root.tag)}>")

    sections: Dict[str, ET.Element] = {_local(c.tag): c for c in root}
    required_sections = ("M633Header", "FlightInfo", "FuelSummary", "WeightAndBalance")
    missing = [s for s in required_sections if s not in sections]
    if missing:
        raise ValueError(f"ARINC 633 XML missing required sections: {missing}")

    hdr = sections["M633Header"]
    fi = sections["FlightInfo"]
    ac = sections.get("AircraftInfo")
    fs = sections["FuelSummary"]
    wb = sections["WeightAndBalance"]
    wps_el = sections.get("Waypoints")

    waypoints: List[Dict[str, Any]] = []
    if wps_el is not None:
        for wp in wps_el:
            if _local(wp.tag) != "Waypoint":
                continue
            waypoints.append(
                {
                    "ident": wp.attrib.get("ident", ""),
                    "airway": wp.attrib.get("airway", "DCT"),
                    "phase": wp.attrib.get("phase", "CRZ"),
                    "lat": float(_child_text(wp, "Latitude", "0") or 0),
                    "lon": float(_child_text(wp, "Longitude", "0") or 0),
                    "fl": int(float(_child_text(wp, "FlightLevel", "350") or 350)),
                    "leg_nm": float(_child_text(wp, "LegDistNM", "0") or 0),
                    "cum_min": int(float(_child_text(wp, "CumTimeMin", "0") or 0)),
                    "efob_kg": int(float(_child_text(wp, "EstimatedFuelOnBoardKg", "0") or 0)),
                }
            )

    return {
        "schema": root.attrib.get("schemaVersion", "ARINC-633-3"),
        "valid_arinc633": True,
        "flight_plan_id": _child_text(hdr, "FlightPlanId"),
        "airline_id": _child_text(hdr, "AirlineId", "DEFAULT"),
        "audit_hash": _child_text(hdr, "AuditHash"),
        "decision": _child_text(hdr, "Decision"),
        "flight_no": _child_text(fi, "FlightNumber"),
        "dep_icao": _child_text(fi, "DepartureAirport"),
        "dest_icao": _child_text(fi, "ArrivalAirport"),
        "altn_icao": _child_text(fi, "AlternateAirport1"),
        "cruise_fl": int(float(_child_text(fi, "CruiseFlightLevel", "350") or 350)),
        "eet_min": int(float(_child_text(fi, "EstimatedElapsedTimeMin", "0") or 0)),
        "route_dist_nm": float(_child_text(fi, "RouteDistanceNM", "0") or 0),
        "aircraft_code": _child_text(ac, "AircraftType"),
        "registration": _child_text(ac, "Registration"),
        "fuel": {
            "taxi_kg": int(float(_child_text(fs, "TaxiFuel", "0") or 0)),
            "trip_kg": int(float(_child_text(fs, "TripFuel", "0") or 0)),
            "contingency_kg": int(float(_child_text(fs, "ContingencyFuel", "0") or 0)),
            "alternate_kg": int(float(_child_text(fs, "AlternateFuel", "0") or 0)),
            "final_reserve_kg": int(float(_child_text(fs, "FinalReserveFuel", "0") or 0)),
            "block_fuel_kg": int(float(_child_text(fs, "BlockFuel", "0") or 0)),
            "takeoff_fuel_kg": int(float(_child_text(fs, "TakeoffFuel", "0") or 0)),
        },
        "weight_balance": {
            "manifest_hash": _child_text(wb, "ManifestHash"),
            "payload_kg": int(float(_child_text(wb, "Payload", "0") or 0)),
            "zfw_kg": int(float(_child_text(wb, "ZeroFuelWeight", "0") or 0)),
            "tow_kg": int(float(_child_text(wb, "TakeoffWeight", "0") or 0)),
            "lw_kg": int(float(_child_text(wb, "LandingWeight", "0") or 0)),
            "tow_mac": float(_child_text(wb, "TOWCGPercentMAC", "0") or 0),
        },
        "waypoints": waypoints,
    }
