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


# CCAR-121-R7 Appendix P Table P-1: Acclimatized 2-pilot FDP limits (hours)
# 9 reporting-time bands (local home base time) x 7 sector columns [1, 2, 3, 4, 5, 6, 7+]
# Strictly enforces 9.0h ceiling across deep WOCL (00:00-04:59) and 14.0h daytime peak (07:00-11:59).
_CCAR121_483_FDP_TABLE = [
    (0,  4,  [9.0,  9.0,  9.0,  9.0,  9.0,  9.0,  9.0]),   # Deep WOCL (00:00-04:59)
    (5,  5,  [12.0, 12.0, 12.0, 12.0, 11.5, 11.0, 10.5]),  # Early morning
    (6,  6,  [13.0, 13.0, 12.0, 12.0, 11.5, 11.0, 10.5]),  # Morning ramp-up
    (7,  11, [14.0, 14.0, 13.0, 13.0, 12.5, 12.0, 11.5]),  # Daytime peak
    (12, 12, [13.0, 13.0, 13.0, 13.0, 12.5, 12.0, 11.5]),  # Noon
    (13, 16, [12.0, 12.0, 12.0, 12.0, 11.5, 11.0, 10.5]),  # Afternoon
    (17, 21, [12.0, 12.0, 11.0, 11.0, 10.0, 9.0,  9.0]),   # Evening
    (22, 22, [11.0, 11.0, 10.0, 10.0, 9.0,  9.0,  9.0]),   # Late evening
    (23, 23, [10.0, 10.0, 10.0, 9.0,  9.0,  9.0,  9.0]),   # Pre-midnight
]

# CCAR-121-R7 Table P-2: Unacclimatized 2-pilot FDP caps by sector count [1..7+]
_CCAR121_TABLE_P2_UNACCLIMATIZED = [11.0, 11.0, 10.5, 10.5, 10.0, 9.5, 9.0]

# CCAR-121-R7 Table P-3: Augmented crew FDP ceilings by (pilots, rest_facility_class, is_daytime_report)
# Without an approved onboard rest facility (CLASS_1 / CLASS_2 / CLASS_3), NO augmented extension is permitted!
_CCAR121_TABLE_P3_AUGMENTED = {
    (3, "CLASS_1"): (15.0, 14.0),  # (daytime 07:00-12:59, non-daytime)
    (3, "CLASS_2"): (14.0, 13.0),
    (3, "CLASS_3"): (13.0, 12.0),
    (4, "CLASS_1"): (18.0, 17.0),
    (4, "CLASS_2"): (16.0, 15.0),
    (4, "CLASS_3"): (14.0, 13.0),
}


def _lookup_ccar121_483_fdp(report_hour_local: int, sectors: int) -> float:
    hr = int(report_hour_local) % 24
    sec_idx = max(0, min(6, int(sectors) - 1))
    for h0, h1, row in _CCAR121_483_FDP_TABLE:
        if h0 <= hr <= h1:
            return float(row[sec_idx])
    return 9.0


def evaluate_dispatcher_duty(
    *,
    continuous_duty_hr: float,
    prior_rest_hr: float = 10.0,
    dispatcher_id: str = "DISP",
) -> Dict[str, Any]:
    """CCAR-121.465 Aircraft Dispatcher duty time limitation (<=10h continuous duty, >=8h rest)."""
    violations: List[str] = []
    if float(continuous_duty_hr) > 10.0:
        violations.append(
            f"[{dispatcher_id}] 签派员连续执勤 {continuous_duty_hr:.1f}h > CCAR-121.465 上限 10.0h"
        )
    if float(prior_rest_hr) < 8.0:
        violations.append(
            f"[{dispatcher_id}] 签派员连续休息 {prior_rest_hr:.1f}h < CCAR-121.465 最低 8.0h"
        )
    return {
        "dispatcher_id": dispatcher_id,
        "compliant": len(violations) == 0,
        "continuous_duty_hr": round(float(continuous_duty_hr), 2),
        "prior_rest_hr": round(float(prior_rest_hr), 2),
        "violations": violations,
    }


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
            "pic_rnp_ar_qualified": True,
            "fo_qualified": True,
            "etops_qualified": True,
        }


def evaluate_part_p_fdtl(
    *,
    roster: Dict[str, Any],
    planned_block_hr: float,
    pre_post_duty_hr: float = 1.5,
) -> Dict[str, Any]:
    """
    Deterministic CCAR-121-R7 Part P FDTL compliance calculator (v9.0):
    - Table P-1: 9 report-hour bands (WOCL 00:00-04:59 = 9.0h) x 7 sector columns
    - Table P-2: Unacclimatized crew reduction & >=14h rest after >=4h TZ crossing
    - Table P-3: Augmented crew FDP & FTL limits STRICTLY gated on approved onboard rest facility
    - Daily FTL (9h unaugmented, 10h 3-pilot w/ facility, 13h 4-pilot w/ facility)
    - Cumulative flight time caps: 7d <= 40h, 28d/calendar-month <= 100h, 365d/calendar-year <= 900h
    - Cumulative duty time caps (CCAR-121.493): 7d <= 60h, 14d <= 110h, 28d <= 210h
    - Weekly consecutive rest (CCAR-121.495): >= 48h continuous rest within any 144h window
    - 90-day recency (>= 3 takeoffs & landings), FO qualification, medical & ICAO English >= 4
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
    fh_7d = float(roster.get("flight_hours_7d", roster.get("flight_7d_hr", 18.0)))
    fh_28d = float(roster.get("flight_hours_28d", roster.get("flight_28d_hr", 60.0)))
    fh_cal_month = float(roster.get("flight_hours_calendar_month", fh_28d))
    fh_365d = float(roster.get("flight_hours_365d", roster.get("flight_year_hr", 650.0)))
    fh_cal_year = float(roster.get("flight_hours_calendar_year", fh_365d))
    duty_7d = float(roster.get("duty_7d_hr", roster.get("duty_hours_7d", 28.0)))
    duty_14d = float(roster.get("duty_14d_hr", roster.get("duty_hours_14d", 54.0)))
    duty_28d = float(roster.get("duty_28d_hr", roster.get("duty_hours_28d", 95.0)))
    weekly_rest_max_hr = float(roster.get("weekly_rest_max_hr", roster.get("max_consecutive_rest_144h_hr", 48.0)))
    recency_90d = int(roster.get("takeoffs_landings_90d", roster.get("landings_90d", 6)))

    in_wocl = 0 <= rep_hr <= 5
    base_fdp = _lookup_ccar121_483_fdp(rep_hr, sectors)
    if not acclimatized:
        p2_cap = float(_CCAR121_TABLE_P2_UNACCLIMATIZED[max(0, min(6, sectors - 1))])
        base_fdp = min(base_fdp, p2_cap)

    # CCAR-121-R7 Table P-3: Augmented crew FDP & FTL extensions require an approved rest facility!
    is_daytime = 7 <= rep_hr <= 12
    valid_rest_fac = rest_cls in ("CLASS_1", "CLASS_2", "CLASS_3")
    max_ftl_daily = 9.0
    max_fdp_hr = base_fdp
    aug_violation_msg: Optional[str] = None
    if aug_pilots >= 3:
        if not valid_rest_fac:
            # Strict CCAR-121-R7: augmented crew without an onboard rest facility CANNOT extend FDP or FTL!
            max_ftl_daily = 9.0
            max_fdp_hr = base_fdp
            if float(planned_block_hr) > 9.0:
                aug_violation_msg = (
                    f"[{member_id}/{role}] {aug_pilots}人扩编机组未配备合格机上休息设施 (rest_facility_class=NONE)，"
                    "按 CCAR-121-R7 表 P-3 禁止适用扩编 FTL/FDP 延长"
                )
        else:
            p3_key = (4 if aug_pilots >= 4 else 3, rest_cls)
            day_cap, off_cap = _CCAR121_TABLE_P3_AUGMENTED[p3_key]
            p3_cap = day_cap if is_daytime else off_cap
            # Unacclimatized crew loses 1h on augmented FDP cap
            if not acclimatized:
                p3_cap = max(base_fdp, p3_cap - 1.0)
            max_fdp_hr = round(max(base_fdp, p3_cap), 2)
            max_ftl_daily = 13.0 if aug_pilots >= 4 else 10.0

    # Honor explicit stricter manual fdp_limit_hr if supplied
    if roster.get("fdp_limit_hr") is not None:
        max_fdp_hr = min(max_fdp_hr, float(roster["fdp_limit_hr"]))

    prior_duty_today_hr = float(roster.get("prior_duty_today_hr", 0.0))
    planned_fdp_hr = round(
        float(roster["fdp_planned_hr"])
        if roster.get("fdp_planned_hr") is not None
        else (prior_duty_today_hr + float(planned_block_hr) + float(pre_post_duty_hr)),
        2,
    )
    min_req_rest_hr = 14.0 if (tz_crossed >= 4.0) else (12.0 if not acclimatized else 10.0)

    proj_7d = round(fh_7d + float(planned_block_hr), 1)
    proj_28d = round(fh_28d + float(planned_block_hr), 1)
    proj_cal_month = round(fh_cal_month + float(planned_block_hr), 1)
    proj_365d = round(fh_365d + float(planned_block_hr), 1)
    proj_cal_year = round(fh_cal_year + float(planned_block_hr), 1)
    proj_duty_7d = round(duty_7d + planned_fdp_hr, 1)
    proj_duty_14d = round(duty_14d + planned_fdp_hr, 1)
    proj_duty_28d = round(duty_28d + planned_fdp_hr, 1)

    violations: List[str] = []
    if aug_violation_msg:
        violations.append(aug_violation_msg)
    if planned_fdp_hr > max_fdp_hr:
        violations.append(f"[{member_id}/{role}] Planned FDP {planned_fdp_hr}h > CCAR-121-R7 Table P-1/P-3 limit {max_fdp_hr}h")
    if float(planned_block_hr) > max_ftl_daily:
        violations.append(f"[{member_id}/{role}] Planned daily FTL {planned_block_hr:.1f}h > {max_ftl_daily:.1f}h cap")
    if prior_rest < min_req_rest_hr:
        violations.append(f"[{member_id}/{role}] Prior rest {prior_rest}h < required {min_req_rest_hr}h")
    if weekly_rest_max_hr < 48.0:
        violations.append(f"[{member_id}/{role}] Weekly consecutive rest {weekly_rest_max_hr}h in 144h < CCAR-121.495 48.0h minimum")
    if proj_7d > 40.0:
        violations.append(f"[{member_id}/{role}] Projected 7-day flight time {proj_7d}h > 40.0h cap")
    if proj_28d > 100.0 or proj_cal_month > 100.0:
        violations.append(f"[{member_id}/{role}] Projected 28d/calendar-month flight time {max(proj_28d, proj_cal_month)}h > 100.0h cap")
    if proj_365d > 900.0 or proj_cal_year > 900.0:
        violations.append(f"[{member_id}/{role}] Projected 365d/calendar-year flight time {max(proj_365d, proj_cal_year)}h > 900.0h cap")
    if proj_duty_7d > 60.0:
        violations.append(f"[{member_id}/{role}] Projected 7-day duty time {proj_duty_7d}h > CCAR-121.493 60.0h cap")
    if proj_duty_14d > 110.0:
        violations.append(f"[{member_id}/{role}] Projected 14-day duty time {proj_duty_14d}h > CCAR-121.493 110.0h cap")
    if proj_duty_28d > 210.0:
        violations.append(f"[{member_id}/{role}] Projected 28-day duty time {proj_duty_28d}h > CCAR-121.493 210.0h cap")
    if recency_90d < 3:
        violations.append(f"[{member_id}/{role}] 90-day recency {recency_90d} T/O-LDG < statutory minimum 3")
    if roster.get("fo_qualified") is False:
        violations.append(f"[{member_id}/FO] 副驾驶缺少本航段机型/航线资质 (fo_qualified=False)")
    if roster.get("medical_valid") is False:
        violations.append(f"[{member_id}/{role}] 航空人员体检合格证失效 (medical_valid=False)")
    if roster.get("icao_english_level") is not None and int(roster["icao_english_level"]) < 4:
        violations.append(f"[{member_id}/{role}] ICAO 无线电陆空通话英语等级 {roster['icao_english_level']} < 最低要求 4 级")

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
        "projected_calendar_month_hr": proj_cal_month,
        "projected_365d_hr": proj_365d,
        "projected_calendar_year_hr": proj_cal_year,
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
    """Evaluate every individual flight-crew member (PIC, FO, Relief) against CCAR-121-R7 Part P."""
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
