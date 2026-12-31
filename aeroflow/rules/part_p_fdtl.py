"""
CCAR-121 Part P Flight & Duty Time Limitations (FDTL) Auto-Evaluator & Per-Crewmember Checker (v7.0).

Implements:
- CCAR-121.483 2D Reporting-Time (6 bands including WOCL 02:00-05:59) x Sectors (1..6+) FDP table
- Daily Flight Time Limit (FTL: 9h unaugmented, 10h 3-pilot, 13h 4-pilot)
- Augmented crew FDP extension (Class 1 Bunk / Class 2 Seat / Class 3 Reclining Seat)
- Cumulative 7-day (<= 40h), 28-day (<= 100h), and 365-day (<= 900h) flight time caps
- Minimum pre-flight rest (>= 10h, or >= 12h after >= 4h time-zone crossing / unacclimatized)
- 90-day recency (>= 3 takeoffs & landings in type)
- Per-crewmember (`evaluate_crew_members_part_p`) individual validation for PIC, FO, and Relief Pilots
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional


# CCAR-121.483 2D FDP table (hours) for acclimatized 2-pilot crew by (report_hour_band, sectors 1..6)
# Bands: (start_hr, end_hr_inclusive, [1_sec, 2_sec, 3_sec, 4_sec, 5_sec, 6+_sec])
_CCAR121_483_FDP_TABLE = [
    (0, 1,   [11.5, 11.5, 11.0, 10.5, 10.0, 9.5]),
    (2, 4,   [11.0, 11.0, 10.5, 10.0, 9.5,  9.0]),   # Deep WOCL
    (5, 5,   [11.5, 11.5, 11.0, 10.5, 10.0, 9.5]),   # Late WOCL
    (6, 12,  [13.0, 13.0, 12.5, 12.0, 11.5, 11.0]),  # Morning / Day peak
    (13, 17, [12.5, 12.5, 12.0, 11.5, 11.0, 10.5]),  # Afternoon
    (18, 21, [12.0, 12.0, 11.5, 11.0, 10.5, 10.0]),  # Evening
    (22, 23, [11.5, 11.5, 11.0, 10.5, 10.0, 9.5]),   # Late Night
]


def _lookup_ccar121_483_fdp(report_hour_local: int, sectors: int) -> float:
    hr = int(report_hour_local) % 24
    sec_idx = max(0, min(5, int(sectors) - 1))
    for h0, h1, row in _CCAR121_483_FDP_TABLE:
        if h0 <= hr <= h1:
            return float(row[sec_idx])
    return 11.0


class CMSCrewAdapter:
    """
    Crew Management System (CMS) roster adapter backed by persistent `DispatchStore` (`cms_crew_rosters`)
    when available, with in-memory overrides for testing.
    In production (`strict_cms=True`), returns None for unregistered flights so ReleaseGate
    fails closed instead of fabricating virtual crew members.
    """

    def __init__(
        self,
        roster_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
        *,
        strict_cms: bool = False,
        store: Optional[Any] = None,
        airline_id: str = "DEFAULT",
    ) -> None:
        self._rosters: Dict[str, Dict[str, Any]] = dict(roster_overrides or {})
        self.strict_cms = strict_cms
        self._store = store
        self.airline_id = (airline_id or "DEFAULT").upper()

    def register_crew_roster(self, flight_no: str, roster: Dict[str, Any]) -> None:
        fn = flight_no.upper()
        self._rosters[fn] = dict(roster)
        if self._store is not None and hasattr(self._store, "upsert_cms_crew_roster"):
            self._store.upsert_cms_crew_roster(airline_id=self.airline_id, flight_no=fn, roster=dict(roster))

    def fetch_flight_crew(self, flight_no: str, *, default_report_hour_local: int = 8) -> Optional[Dict[str, Any]]:
        fn = (flight_no or "AFL000").upper()
        if fn in self._rosters:
            return dict(self._rosters[fn])
        st = self._store
        if st is None:
            try:
                from aeroflow.storage.db import get_default_store
                st = get_default_store()
            except Exception:
                st = None
        if st is not None and hasattr(st, "get_cms_crew_roster"):
            try:
                db_rec = st.get_cms_crew_roster(airline_id=self.airline_id, flight_no=fn)
                if db_rec:
                    return {**db_rec, "source": "CMS_DB_PERSISTED"}
            except Exception:
                pass
        if self.strict_cms:
            return None
        return {
            "source": "CMS_DEV_MOCK_ROSTER",
            "flight_no": fn,
            "pic_id": "PIC-8801",
            "fo_id": "FO-4412",
            "sectors_planned": 1,
            "report_hour_local": default_report_hour_local,
            "prior_rest_hr": 14.0,
            "tz_crossed_hr": 0.0,
            "augmented_pilots": 2,
            "rest_facility_class": "NONE",
            "flight_hours_7d": 18.0,
            "flight_hours_28d": 62.5,
            "flight_hours_365d": 710.0,
            "duty_7d_hr": 28.0,
            "duty_14d_hr": 54.0,
            "duty_28d_hr": 95.0,
            "weekly_rest_max_hr": 48.0,
            "takeoffs_landings_90d": 12,
            "high_plateau_qualified": True,
            "etops_qualified": True,
        }


def evaluate_part_p_fdtl(
    *,
    roster: Dict[str, Any],
    planned_block_hr: float,
    pre_post_duty_hr: float = 1.5,
) -> Dict[str, Any]:
    """
    Deterministic CCAR-121 Part P FDTL compliance calculator (v8.0):
    - CCAR-121.483 2D reporting-time x sectors FDP table + augmented crew Class 1/2/3 extensions
    - Daily FTL (9h / 10h / 13h)
    - Cumulative flight time caps: 7d <= 40h, 28d <= 100h, 365d <= 900h
    - Cumulative duty time caps (CCAR-121.493): 7d <= 60h, 14d <= 110h, 28d <= 210h
    - Weekly consecutive rest (CCAR-121.495): >= 48h continuous rest within any 144h window
    - Minimum pre-flight rest (>= 10h, or >= 12h after >= 4h time-zone crossing) & 90-day recency
    """
    member_id = str(roster.get("crew_id") or roster.get("pic_id") or roster.get("captain_id") or "CREW")
    role = str(roster.get("role") or "PIC").upper()
    sectors = max(1, int(roster.get("sectors_planned", roster.get("sectors", 1))))
    rep_hr = int(roster.get("report_hour_local", roster.get("report_local_hour", 8))) % 24
    prior_rest = float(roster.get("prior_rest_hr", roster.get("rest_hr", 12.0)))
    tz_crossed = abs(float(roster.get("tz_crossed_hr", 0.0)))
    acclimatized = bool(roster.get("acclimatized", tz_crossed < 4.0))
    aug_pilots = max(2, int(roster.get("augmented_pilots", roster.get("crew_size", 2))))
    rest_cls = str(roster.get("rest_facility_class", "NONE")).upper()
    fh_7d = float(roster.get("flight_hours_7d", 18.0))
    fh_28d = float(roster.get("flight_hours_28d", roster.get("flight_28d_hr", 60.0)))
    fh_365d = float(roster.get("flight_hours_365d", roster.get("flight_year_hr", 650.0)))
    duty_7d = float(roster.get("duty_7d_hr", roster.get("duty_hours_7d", 28.0)))
    duty_14d = float(roster.get("duty_14d_hr", roster.get("duty_hours_14d", 54.0)))
    duty_28d = float(roster.get("duty_28d_hr", roster.get("duty_hours_28d", 95.0)))
    weekly_rest_max_hr = float(roster.get("weekly_rest_max_hr", roster.get("max_consecutive_rest_144h_hr", 48.0)))
    recency_90d = int(roster.get("takeoffs_landings_90d", 6))

    in_wocl = 2 <= rep_hr <= 5
    base_fdp = _lookup_ccar121_483_fdp(rep_hr, sectors)
    if not acclimatized:
        base_fdp = min(base_fdp, 11.0)

    # Augmented crew FDP & FTL extensions (CCAR-121.485)
    aug_bonus = 0.0
    max_ftl_daily = 9.0
    if aug_pilots == 3:
        aug_bonus = {"CLASS_1": 3.0, "CLASS_2": 2.0, "CLASS_3": 1.0}.get(rest_cls, 0.0)
        max_ftl_daily = 10.0
    elif aug_pilots >= 4:
        aug_bonus = {"CLASS_1": 5.0, "CLASS_2": 3.5, "CLASS_3": 2.0}.get(rest_cls, 0.0)
        max_ftl_daily = 13.0
    max_fdp_hr = round(base_fdp + aug_bonus, 2)

    # Honor explicit stricter manual fdp_limit_hr if supplied
    if roster.get("fdp_limit_hr") is not None:
        max_fdp_hr = min(max_fdp_hr, float(roster["fdp_limit_hr"]))

    planned_fdp_hr = round(
        float(roster["fdp_planned_hr"])
        if roster.get("fdp_planned_hr") is not None
        else (float(planned_block_hr) + float(pre_post_duty_hr)),
        2,
    )
    min_req_rest_hr = 12.0 if (tz_crossed >= 4.0 or not acclimatized) else 10.0

    proj_7d = round(fh_7d + float(planned_block_hr), 1)
    proj_28d = round(fh_28d + float(planned_block_hr), 1)
    proj_365d = round(fh_365d + float(planned_block_hr), 1)
    proj_duty_7d = round(duty_7d + planned_fdp_hr, 1)
    proj_duty_14d = round(duty_14d + planned_fdp_hr, 1)
    proj_duty_28d = round(duty_28d + planned_fdp_hr, 1)

    violations: List[str] = []
    if planned_fdp_hr > max_fdp_hr:
        violations.append(f"[{member_id}/{role}] Planned FDP {planned_fdp_hr}h > CCAR-121.483 limit {max_fdp_hr}h")
    if float(planned_block_hr) > max_ftl_daily:
        violations.append(f"[{member_id}/{role}] Planned daily FTL {planned_block_hr:.1f}h > {max_ftl_daily:.1f}h cap")
    if prior_rest < min_req_rest_hr:
        violations.append(f"[{member_id}/{role}] Prior rest {prior_rest}h < required {min_req_rest_hr}h")
    if weekly_rest_max_hr < 48.0:
        violations.append(f"[{member_id}/{role}] Weekly consecutive rest {weekly_rest_max_hr}h in 144h < CCAR-121.495 48.0h minimum")
    if proj_7d > 40.0:
        violations.append(f"[{member_id}/{role}] Projected 7-day flight time {proj_7d}h > 40.0h cap")
    if proj_28d > 100.0:
        violations.append(f"[{member_id}/{role}] Projected 28-day flight time {proj_28d}h > 100.0h cap")
    if proj_365d > 900.0:
        violations.append(f"[{member_id}/{role}] Projected 365-day flight time {proj_365d}h > 900.0h cap")
    if proj_duty_7d > 60.0:
        violations.append(f"[{member_id}/{role}] Projected 7-day duty time {proj_duty_7d}h > CCAR-121.493 60.0h cap")
    if proj_duty_14d > 110.0:
        violations.append(f"[{member_id}/{role}] Projected 14-day duty time {proj_duty_14d}h > CCAR-121.493 110.0h cap")
    if proj_duty_28d > 210.0:
        violations.append(f"[{member_id}/{role}] Projected 28-day duty time {proj_duty_28d}h > CCAR-121.493 210.0h cap")
    if recency_90d < 3:
        violations.append(f"[{member_id}/{role}] 90-day recency {recency_90d} T/O-LDG < statutory minimum 3")

    return {
        "crew_id": member_id,
        "role": role,
        "compliant": len(violations) == 0,
        "violations": violations,
        "planned_fdp_hr": planned_fdp_hr,
        "max_fdp_hr": max_fdp_hr,
        "max_ftl_daily_hr": max_ftl_daily,
        "in_wocl": in_wocl,
        "acclimatized": acclimatized,
        "prior_rest_hr": prior_rest,
        "min_required_rest_hr": min_req_rest_hr,
        "weekly_rest_max_hr": weekly_rest_max_hr,
        "projected_7d_hr": proj_7d,
        "projected_28d_hr": proj_28d,
        "projected_365d_hr": proj_365d,
        "projected_duty_7d_hr": proj_duty_7d,
        "projected_duty_14d_hr": proj_duty_14d,
        "projected_duty_28d_hr": proj_duty_28d,
        "takeoffs_landings_90d": recency_90d,
        "augmented_pilots": aug_pilots,
        "rest_facility_class": rest_cls,
        "source": roster.get("source", "CMS_PART_P_ENGINE"),
    }


def evaluate_crew_members_part_p(
    *,
    crew_members: List[Dict[str, Any]],
    planned_block_hr: float,
    pre_post_duty_hr: float = 1.5,
) -> Dict[str, Any]:
    """Evaluate every individual flight-crew member (PIC, FO, Relief) against CCAR-121 Part P."""
    if not crew_members:
        return {
            "compliant": False,
            "violations": ["Missing flight crew roster (Fail-Closed CCAR-121 Part P)"],
            "members": [],
        }
    per_member = [
        evaluate_part_p_fdtl(roster=m, planned_block_hr=planned_block_hr, pre_post_duty_hr=pre_post_duty_hr)
        for m in crew_members
    ]
    all_violations: List[str] = []
    for r in per_member:
        all_violations.extend(r["violations"])
    return {
        "compliant": len(all_violations) == 0,
        "violations": all_violations,
        "members": per_member,
        "member_count": len(per_member),
    }
