"""Hardened FastAPI application factory for AeroFlow Dispatch Engine v9.0."""

from __future__ import annotations

import asyncio
from collections import deque
import hmac
import json
import logging
import math
import queue
import threading
import time
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Set

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from aeroflow import __version__
from aeroflow.adapters.base import iso_utc, parse_iso_utc, sha256_short, utc_now
from aeroflow.adapters.distributed_cache import DISTRIBUTED_COORDINATOR
from aeroflow.adapters.ourairports import sync_ourairports_dataset, sync_ourairports_navaids
from aeroflow.adapters.resilience import get_resilience_telemetry
from aeroflow.api.security import (
    Principal,
    SecurityHeadersMiddleware,
    build_principal_resolver,
    build_role_dependency,
)
from aeroflow.config import AppSettings, load_settings
from aeroflow.data_store import (
    get_data_chain_manifest,
    get_registry_versions,
    load_airports_with_meta,
    load_navdata_with_meta,
    verify_runtime_data_chain,
)
from aeroflow.engine.layout import compute_layered_layout
from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine, ExecutionCancelledError, GraphValidationError
from aeroflow.occ.arinc633 import export_arinc633_xml, parse_arinc633_xml
from aeroflow.observability import METRICS
from aeroflow.physics.arinc424 import parse_arinc424_full_132
from aeroflow.physics.icao_fpl import generate_icao_fpl
from aeroflow.rules.opsspecs import OpsSpecsEngine
from aeroflow.security.pki import (
    DUMMY_PBKDF2_HASH,
    get_hsm_provider_status,
    issue_session_token,
    verify_password,
)
from aeroflow.storage.db import DispatchStore, SignoffError, set_default_store
from aeroflow.workers.queue import get_default_worker_queue

logger = logging.getLogger("aeroflow.api")

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOWS_DIR = PROJECT_ROOT / "workflows"
WEB_DIR = PROJECT_ROOT / "web"

MANDATORY_RELEASE_NODE_TYPES = {
    "FlightSchedule",
    "AircraftConfig",
    "WeatherIngest",
    "NOTAMFilter",
    "RouteNavlog",
    "RunwayPerf",
    "FuelPolicy",
    "WeightBalance",
    "ReleaseGate",
    "OFPBuilder",
}


def _require_finite(value: float, field_name: str, *, allow_negative: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise HTTPException(status_code=400, detail=f"Invalid non-finite numeric value for '{field_name}'.")
    val = float(value)
    if not allow_negative and val < 0:
        raise HTTPException(status_code=400, detail=f"Field '{field_name}' must be non-negative.")
    return val


class LoginPayload(BaseModel):
    user_id: str
    password: Optional[str] = None
    api_key: Optional[str] = None


class ExecutePayload(BaseModel):
    workflow: Dict[str, Any]
    force_recompute: bool = False
    reference_utc: Optional[str] = None
    force_refresh_external: bool = False


class LayoutPayload(BaseModel):
    nodes: List[Dict[str, Any]] = Field(default_factory=list)
    edges: List[Dict[str, Any]] = Field(default_factory=list)


class AirportSyncPayload(BaseModel):
    icaos: Optional[List[str]] = None


class NavaidSyncPayload(BaseModel):
    countries: Optional[List[str]] = None


class Arinc424ImportPayload(BaseModel):
    raw_text: str
    airac_cycle: str = "2613"


class AIRACStagePayload(BaseModel):
    cycle_id: str
    effective_utc: str
    expires_utc: str
    raw_text: str


class AIRACActivatePayload(BaseModel):
    cycle_id: str


class SaveReleasePayload(BaseModel):
    workflow: Dict[str, Any]
    ofp_release: Optional[Dict[str, Any]] = None
    provenance_ledger: List[Dict[str, Any]] = Field(default_factory=list)
    audit_hash: Optional[str] = None
    reference_utc: Optional[str] = None
    code_manifest: Optional[Dict[str, Any]] = None
    valid_minutes: int = 60


class SignoffPayload(BaseModel):
    role: str  # DISPATCHER | CAPTAIN
    expected_audit_hash: str
    signer_name: Optional[str] = None
    license_no: Optional[str] = None
    remarks: str = ""


class OverridePayload(BaseModel):
    check_code: str
    justification: str
    approver_name: Optional[str] = None
    license_no: Optional[str] = None


class FlightFollowingPayload(BaseModel):
    fix_ident: str
    actual_fl: int
    actual_efob_kg: int
    eta_delta_min: int = 0
    notes: str = ""


class DCSLMCPayload(BaseModel):
    release_id: str
    pax_delta: int = 0
    cargo_delta_kg: float = 0.0
    baggage_delta_kg: float = 0.0
    lmc_threshold_kg: Optional[float] = None
    reason: str = "DCS Gate LMC"


class MEWorkOrderPayload(BaseModel):
    wo_id: Optional[str] = None
    aircraft_reg: str
    mel_code: str
    item_type: str = "MEL"
    category: str = "C"
    status: str = "OPEN"
    description: str = ""
    due_days: int = 10


class ACARSOOOIPayload(BaseModel):
    release_id: str
    event: str  # OUT | OFF | ON | IN
    event_utc: Optional[str] = None
    fob_kg: Optional[int] = None


class ADSBPositionPayload(BaseModel):
    release_id: str
    lat: float
    lon: float
    actual_fl: int
    groundspeed_kt: int = 450
    actual_efob_kg: int
    eta_delta_min: int = 0


class EFBPilotAckPayload(BaseModel):
    release_id: str
    measured_fob_kg: Optional[float] = None
    pilot_id: Optional[str] = None
    accepted: bool = True
    note: str = "EFB PIC acknowledged"


class OpsSpecsOverridePayload(BaseModel):
    level: str = "AIRLINE"
    key: Optional[str] = None
    rules: Dict[str, Any]
    reason: str = ""


class CMSCrewRosterPayload(BaseModel):
    flight_no: str
    captain_id: str = "PIC-001"
    first_officer_id: str = "FO-001"
    crew_size: int = 2
    rest_facility_class: str = "NONE"
    prior_rest_hr: float = 12.0
    report_local_hour: int = 8
    sectors: int = 1
    duty_7d_hr: float = 28.0
    duty_14d_hr: float = 54.0
    duty_28d_hr: float = 95.0
    flight_7d_hr: float = 18.0
    flight_28d_hr: float = 55.0
    flight_year_hr: float = 520.0
    weekly_rest_max_hr: float = 48.0
    takeoffs_landings_90d: int = 12
    pic_high_alt_qualified: bool = False
    high_plateau_qualified: bool = False
    pic_rnp_ar_qualified: bool = False
    fo_qualified: bool = True
    medical_valid: bool = True
    icao_english_level: int = 4


class BlastRadiusPayload(BaseModel):
    airport_icao: Optional[str] = None
    runway_ident: Optional[str] = None
    aircraft_reg: Optional[str] = None


class Arinc633ImportPayload(BaseModel):
    xml_content: str


class RevokeCertPayload(BaseModel):
    signer_key_id: str
    reason: str = "key_compromise"


class _BoundedLoginRateLimiter:
    """In-memory bounded brute-force guard for /api/auth/login (5 failed attempts / 60s)."""

    def __init__(self, max_attempts: int = 5, window_sec: float = 60.0, max_keys: int = 4096) -> None:
        self._lock = threading.Lock()
        self._max_attempts = max_attempts
        self._window_sec = window_sec
        self._max_keys = max_keys
        self._failures: Dict[str, Deque[float]] = {}

    def _prune_key(self, key: str, now: float) -> Deque[float]:
        dq = self._failures.get(key)
        if dq is None:
            return deque()
        cutoff = now - self._window_sec
        while dq and dq[0] < cutoff:
            dq.popleft()
        if not dq:
            self._failures.pop(key, None)
        return dq

    def is_blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            dq = self._prune_key(key, now)
            return len(dq) >= self._max_attempts

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._failures) >= self._max_keys and key not in self._failures:
                # Evict stale buckets first, then oldest key
                for k in list(self._failures.keys()):
                    self._prune_key(k, now)
                    if len(self._failures) < self._max_keys:
                        break
                if len(self._failures) >= self._max_keys:
                    self._failures.pop(next(iter(self._failures)), None)
            dq = self._failures.setdefault(key, deque())
            cutoff = now - self._window_sec
            while dq and dq[0] < cutoff:
                dq.popleft()
            dq.append(now)

    def clear(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


def create_app(settings: Optional[AppSettings] = None) -> FastAPI:
    cfg = settings or load_settings()
    warnings = cfg.validate()
    for w in warnings:
        logger.warning("SECURITY POSTURE: %s", w)

    # P0-26 Fail-Closed Startup Verification: reject tampered/missing DO-200B reference chain in production
    verify_runtime_data_chain(fail_closed=cfg.is_production)

    store = DispatchStore(cfg.db_path, pki_dir=cfg.pki_dir, database_url=cfg.database_url)
    if cfg.is_production and store.backend.dialect == "postgresql":
        store.verify_pg_rls_role()
    set_default_store(store)

    registry = NodeRegistry(PROJECT_ROOT, frozen=cfg.is_production)
    registry.discover()
    engine = DAGExecutionEngine(registry, allow_live_fetch=cfg.allow_live_fetch)
    login_limiter = _BoundedLoginRateLimiter(max_attempts=5, window_sec=60.0)
    ip_login_limiter = _BoundedLoginRateLimiter(max_attempts=25, window_sec=60.0)
    readyz_cache_lock = threading.Lock()
    readyz_cache: Dict[str, Any] = {"ts": 0.0, "val": None}

    # Share ONE principal resolver (and one OIDCVerifier JWKS cache) across all routes
    resolve_principal = build_principal_resolver(cfg, store)
    any_auth = Depends(resolve_principal)
    ops_auth = build_role_dependency(cfg, ("PLATFORM_ADMIN", "ADMIN", "CHIEF_DISPATCHER", "DISPATCHER", "CAPTAIN"), store, resolver=resolve_principal)
    admin_ops_auth = build_role_dependency(cfg, ("PLATFORM_ADMIN", "ADMIN", "CHIEF_DISPATCHER", "DISPATCHER"), store, resolver=resolve_principal)
    chief_auth = build_role_dependency(cfg, ("PLATFORM_ADMIN", "ADMIN", "CHIEF_DISPATCHER"), store, resolver=resolve_principal)
    platform_admin_auth = build_role_dependency(cfg, ("PLATFORM_ADMIN", "ADMIN"), store, resolver=resolve_principal)
    captain_ack_auth = build_role_dependency(
        cfg,
        ("CAPTAIN",) if cfg.is_production else ("ADMIN", "CAPTAIN"),
        store,
        resolver=resolve_principal,
    )

    application = FastAPI(
        title="AeroFlow Dispatch Engine",
        description="Enterprise Modular DAG Flight Dispatch & Operational Flight Planning System (CCAR-121 / ICAO Annex 6)",
        version=__version__,
        docs_url=None if cfg.is_production else "/docs",
        redoc_url=None if cfg.is_production else "/redoc",
    )

    application.add_middleware(SecurityHeadersMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Request-ID"],
    )

    application.state.settings = cfg
    application.state.store = store
    application.state.registry = registry
    application.state.engine = engine

    @application.get("/healthz")
    def healthz() -> Dict[str, Any]:
        """Minimal Kubernetes liveness probe (zero sensitive infrastructure disclosure)."""
        return {"status": "alive", "version": __version__}

    @application.get("/readyz")
    def readyz() -> Dict[str, Any]:
        """Kubernetes readiness probe verifying DB connectivity and cached DO-200B reference integrity."""
        db_ok = store.is_ready()
        now_m = time.monotonic()
        with readyz_cache_lock:
            if readyz_cache["val"] is not None and (now_m - float(readyz_cache["ts"])) < 5.0:
                do200b = readyz_cache["val"]
            else:
                do200b = get_data_chain_manifest()
                readyz_cache["ts"] = now_m
                readyz_cache["val"] = do200b
        integrity_ok = bool(do200b.get("all_valid", False))
        if not db_ok or not integrity_ok:
            raise HTTPException(
                status_code=503,
                detail={
                    "status": "not_ready",
                    "db_ready": db_ok,
                    "do200b_valid": integrity_ok,
                },
            )
        return {
            "status": "ready",
            "version": __version__,
            "db_ready": db_ok,
            "do200b_valid": integrity_ok,
            "schema_migrations": store.schema_versions(),
        }

    @application.get("/api/health")
    def health() -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "status": "ok",
            "version": __version__,
            "auth_required": cfg.auth_required,
            "rbac_enabled": len(cfg.effective_users) > 0,
            "oidc_enabled": bool(cfg.oidc_issuer or cfg.oidc_jwks_json),
            "allow_live_fetch": cfg.allow_live_fetch,
            "node_count": len(registry.schemas()["nodes"]),
            "storage_engine": cfg.storage_engine_label,
        }
        if not cfg.is_production:
            backend_meta = store.backend_info()
            payload.update(
                {
                    "env": cfg.env,
                    "hot_reload_permitted": cfg.hot_reload_permitted,
                    "backend": {
                        "dialect": backend_meta.get("dialect"),
                        "schema_migrations": store.schema_versions(),
                    },
                    "schema_migrations": store.schema_versions(),
                    "kernel_sha256": registry.get_code_manifest()["kernel_sha256"],
                }
            )
        return payload

    @application.get("/metrics")
    def metrics(principal: Principal = any_auth) -> PlainTextResponse:
        return PlainTextResponse(
            METRICS.render_prometheus(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @application.post("/api/auth/login")
    def auth_login(req: LoginPayload, request: Request) -> Dict[str, Any]:
        client_ip = request.client.host if request.client else "local"
        uid_norm = req.user_id.strip().lower()
        rate_key = f"{client_ip}:{uid_norm}"
        ip_key = f"ip:{client_ip}"
        if login_limiter.is_blocked(rate_key) or ip_login_limiter.is_blocked(ip_key):
            raise HTTPException(
                status_code=429,
                detail="Too many failed login attempts. Try again in 60 seconds.",
            )

        user = next((u for u in cfg.effective_users if u.user_id == req.user_id), None)
        if user is None:
            # Constant-time PBKDF2 work prevents timing-based username enumeration (P0-24)
            verify_password(req.password or "invalid-password-sentinel", DUMMY_PBKDF2_HASH)
            login_limiter.record_failure(rate_key)
            ip_login_limiter.record_failure(ip_key)
            if DISTRIBUTED_COORDINATOR.backend_name.startswith("redis"):
                DISTRIBUTED_COORDINATOR.check_rate_limit(f"login:{rate_key}", max_requests=5, window_sec=60)
            raise HTTPException(status_code=401, detail="Invalid user_id or credentials.")

        verified = False
        if req.password and user.password_hash:
            verified = verify_password(req.password, user.password_hash)
        elif req.api_key and user.api_key:
            verified = hmac.compare_digest(req.api_key, user.api_key)
        else:
            verify_password(req.password or "invalid-password-sentinel", DUMMY_PBKDF2_HASH)

        if not verified:
            login_limiter.record_failure(rate_key)
            ip_login_limiter.record_failure(ip_key)
            if DISTRIBUTED_COORDINATOR.backend_name.startswith("redis"):
                if not DISTRIBUTED_COORDINATOR.check_rate_limit(f"login:{rate_key}", max_requests=5, window_sec=60):
                    raise HTTPException(
                        status_code=429,
                        detail="Too many failed login attempts. Try again in 60 seconds.",
                    )
            raise HTTPException(status_code=401, detail="Invalid user_id or credentials.")

        login_limiter.clear(rate_key)
        tok = issue_session_token(
            secret=cfg.effective_session_secret,
            user_id=user.user_id,
            name=user.name,
            role=user.role,
            license_no=user.license_no,
            airline_id=user.airline_id,
            ttl_sec=cfg.session_ttl_sec,
        )
        store.log_audit_event(
            event_type="AUTH_LOGIN",
            actor_id=user.user_id,
            actor_role=user.role,
            resource_id=tok["jti"],
            airline_id=user.airline_id,
            summary=f"Issued expiring session JWT ({cfg.session_ttl_sec}s) for {user.user_id} [{user.role}]",
        )
        return tok

    @application.post("/api/auth/revoke")
    def auth_revoke(principal: Principal = any_auth) -> Dict[str, Any]:
        if not principal.jti:
            return {"ok": True, "revoked": False, "detail": "Static API key or unauthenticated dev session."}
        store.revoke_token(principal.jti, principal.token_exp or (int(time.time()) + 3600))
        store.log_audit_event(
            event_type="AUTH_REVOKE",
            actor_id=principal.user_id,
            actor_role=principal.role,
            resource_id=principal.jti,
            airline_id=principal.airline_id,
            summary=f"Revoked session token {principal.jti}",
        )
        return {"ok": True, "revoked": True, "jti": principal.jti}

    @application.get("/api/auth/me")
    def auth_me(principal: Principal = any_auth) -> Dict[str, Any]:
        return {
            "user_id": principal.user_id,
            "name": principal.name,
            "role": principal.role,
            "license_no": principal.license_no,
            "airline_id": principal.airline_id,
            "auth_required": cfg.auth_required,
        }

    @application.get("/api/nodes")
    def get_nodes(principal: Principal = any_auth) -> Dict[str, Any]:
        return registry.schemas()

    @application.post("/api/nodes/reload")
    def reload_nodes(principal: Principal = platform_admin_auth) -> Dict[str, Any]:
        if not cfg.hot_reload_permitted:
            raise HTTPException(
                status_code=403,
                detail="Plugin hot-reload is disabled for deterministic audit compliance (AEROFLOW_ALLOW_HOT_RELOAD=false or production mode).",
            )
        registry.discover()
        engine.clear_cache()
        store.log_audit_event(
            event_type="NODES_RELOADED",
            actor_id=principal.user_id,
            actor_role=principal.role,
            resource_id="registry",
            airline_id=principal.airline_id,
            summary=f"Reloaded {len(registry.schemas()['nodes'])} plugin modules (kernel #{registry.get_code_manifest()['kernel_sha256'][:8]})",
        )
        return registry.schemas()

    @application.get("/api/data/provenance")
    def data_provenance(principal: Principal = any_auth) -> Dict[str, Any]:
        _, apt_meta = load_airports_with_meta()
        _, nav_meta = load_navdata_with_meta()
        return {
            "registry_versions": get_registry_versions(),
            "airports_meta": apt_meta,
            "navdata_meta": nav_meta,
            "code_manifest": registry.get_code_manifest(),
            "allow_live_fetch": cfg.allow_live_fetch,
        }

    @application.get("/api/resilience/status")
    def resilience_status(principal: Principal = any_auth) -> Dict[str, Any]:
        return {"providers": get_resilience_telemetry()}

    @application.post("/api/data/import/arinc424")
    def import_arinc424(
        req: Arinc424ImportPayload,
        principal: Principal = platform_admin_auth,
    ) -> Dict[str, Any]:
        parsed = parse_arinc424_full_132(req.raw_text, airac_cycle=req.airac_cycle)
        rec_cnt = int(parsed["_meta"].get("parsed_records", 0))
        if rec_cnt == 0:
            raise HTTPException(status_code=400, detail="No valid ARINC 424-20 (132-byte EA/D/ER/PD/PE/PF/PA/UC) records found.")
        digest = sha256_short(parsed)
        meta = {
            "provider": "arinc424_imported",
            "mode": "ARINC424_20_FULL_132",
            "airac_cycle": req.airac_cycle,
            "dataset_version": f"ARINC424-{req.airac_cycle}-{digest[:8]}",
            "content_sha256": digest,
            "synced_at_utc": iso_utc(utc_now()),
            "parsed_records": rec_cnt,
            "waypoint_count": len(parsed.get("waypoints", {})),
            "airway_segment_count": len(parsed.get("airways", [])),
            "procedure_count": len(parsed.get("procedures", {})),
            "restricted_airspace_count": len(parsed.get("restricted_airspaces", [])),
        }
        store.save_dataset_snapshot("navdata", parsed, meta)
        engine.bump_external_epoch()
        engine.clear_cache()
        store.log_audit_event(
            event_type="DATASET_IMPORT_ARINC424",
            actor_id=principal.user_id,
            actor_role=principal.role,
            resource_id="navdata",
            airline_id=principal.airline_id,
            summary=f"Imported {rec_cnt} ARINC 424-20 records (AIRAC {req.airac_cycle}) -> {meta['dataset_version']}",
            metadata=meta,
        )
        return {"ok": True, "meta": meta}

    @application.post("/api/data/airac/stage")
    def stage_airac_cycle(
        req: AIRACStagePayload,
        principal: Principal = platform_admin_auth,
    ) -> Dict[str, Any]:
        """Stage a full ARINC 424-20 AIRAC cycle into persistent dual-cycle DB storage (staged, not yet active)."""
        parsed = parse_arinc424_full_132(req.raw_text, airac_cycle=req.cycle_id)
        rec_cnt = int(parsed["_meta"].get("parsed_records", 0))
        if rec_cnt == 0:
            raise HTTPException(status_code=400, detail="No valid ARINC 424-20 records in staged AIRAC bundle.")
        meta = store.stage_airac_cycle(
            cycle_id=req.cycle_id,
            effective_utc=req.effective_utc,
            expires_utc=req.expires_utc,
            navdata=parsed,
            actor_id=principal.user_id,
            airline_id=principal.airline_id,
        )
        return {"ok": True, "cycle": meta}

    @application.post("/api/data/airac/activate")
    def activate_airac_cycle(
        req: AIRACActivatePayload,
        principal: Principal = platform_admin_auth,
    ) -> Dict[str, Any]:
        """Atomically promote a staged AIRAC cycle to ACTIVE navdata snapshot and invalidate stale caches."""
        try:
            res = store.activate_airac_cycle(
                cycle_id=req.cycle_id,
                actor_id=principal.user_id,
                airline_id=principal.airline_id,
            )
            engine.bump_external_epoch()
            engine.clear_cache()
            return {"ok": True, "cycle": res}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @application.get("/api/data/airac/cycles")
    def list_airac_cycles(principal: Principal = any_auth) -> Dict[str, Any]:
        return {"cycles": store.list_airac_cycles()}

    @application.post("/api/data/sync/airports")
    def sync_airports(
        req: AirportSyncPayload = AirportSyncPayload(),
        principal: Principal = platform_admin_auth,
    ) -> Dict[str, Any]:
        if not cfg.allow_live_fetch:
            raise HTTPException(status_code=503, detail="Live external sync is disabled (AEROFLOW_ALLOW_LIVE_FETCH=false).")
        try:
            meta = sync_ourairports_dataset(icaos=req.icaos, store=store)
            engine.bump_external_epoch()
            engine.clear_cache()
            store.log_audit_event(
                event_type="DATASET_SYNC_AIRPORTS",
                actor_id=principal.user_id,
                actor_role=principal.role,
                resource_id="airports",
                airline_id=principal.airline_id,
                summary=f"Synced {meta['airport_count']} airports -> {meta['dataset_version']}",
                metadata=meta,
            )
            return {"ok": True, "meta": meta}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"OurAirports sync failed: {exc}") from exc

    @application.post("/api/data/sync/navaids")
    def sync_navaids(
        req: NavaidSyncPayload = NavaidSyncPayload(),
        principal: Principal = platform_admin_auth,
    ) -> Dict[str, Any]:
        if not cfg.allow_live_fetch:
            raise HTTPException(status_code=503, detail="Live external sync is disabled (AEROFLOW_ALLOW_LIVE_FETCH=false).")
        try:
            meta = sync_ourairports_navaids(store=store, countries=req.countries)
            engine.bump_external_epoch()
            engine.clear_cache()
            store.log_audit_event(
                event_type="DATASET_SYNC_NAVAIDS",
                actor_id=principal.user_id,
                actor_role=principal.role,
                resource_id="navaids",
                airline_id=principal.airline_id,
                summary=f"Synced {meta['navaid_count']} navaids -> {meta['dataset_version']}",
                metadata=meta,
            )
            return {"ok": True, "meta": meta}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"OurAirports navaids sync failed: {exc}") from exc

    @application.get("/api/workflows")
    def list_workflows(principal: Principal = any_auth) -> Dict[str, List[Dict[str, str]]]:
        items: List[Dict[str, str]] = []
        if WORKFLOWS_DIR.exists():
            for p in sorted(WORKFLOWS_DIR.glob("*.json")):
                try:
                    with p.open("r", encoding="utf-8") as f:
                        wf = json.load(f)
                    items.append(
                        {
                            "id": p.stem,
                            "name": wf.get("name", p.stem),
                            "description": wf.get("description", ""),
                        }
                    )
                except Exception:
                    continue
        return {"workflows": items}

    @application.get("/api/workflows/{wf_id}")
    def get_workflow(wf_id: str, principal: Principal = any_auth) -> Dict[str, Any]:
        safe_id = Path(wf_id).name
        path = WORKFLOWS_DIR / f"{safe_id}.json"
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"Workflow not found: {safe_id}")
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)

    @application.post("/api/execute")
    def execute_workflow(req: ExecutePayload, principal: Principal = ops_auth) -> Dict[str, Any]:
        nodes = req.workflow.get("nodes", [])
        edges = req.workflow.get("edges", [])
        if len(nodes) > cfg.max_nodes_per_request:
            raise HTTPException(status_code=413, detail=f"Workflow exceeds max node limit ({cfg.max_nodes_per_request}).")
        if len(edges) > cfg.max_edges_per_request:
            raise HTTPException(status_code=413, detail=f"Workflow exceeds max edge limit ({cfg.max_edges_per_request}).")
        try:
            return engine.execute(
                req.workflow,
                force_recompute=req.force_recompute,
                reference_utc=req.reference_utc,
                force_refresh_external=req.force_refresh_external,
                airline_id=principal.airline_id,
            )
        except GraphValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @application.post("/api/execute/stream")
    async def execute_workflow_stream(
        req: ExecutePayload,
        request: Request,
        principal: Principal = ops_auth,
    ) -> StreamingResponse:
        """
        Real-time Server-Sent Events (SSE) streaming DAG execution endpoint (v8.0 pure async queue).
        Bridges worker-thread events directly onto the running event loop via `call_soon_threadsafe`
        so concurrent SSE connections consume zero AnyIO thread-pool slots.
        """
        nodes = req.workflow.get("nodes", [])
        edges = req.workflow.get("edges", [])
        if len(nodes) > cfg.max_nodes_per_request:
            raise HTTPException(status_code=413, detail=f"Workflow exceeds max node limit ({cfg.max_nodes_per_request}).")
        if len(edges) > cfg.max_edges_per_request:
            raise HTTPException(status_code=413, detail=f"Workflow exceeds max edge limit ({cfg.max_edges_per_request}).")

        worker_queue = get_default_worker_queue()
        loop = asyncio.get_running_loop()
        async_ev_queue: asyncio.Queue[Any] = asyncio.Queue()

        def _status_for_error(exc: Exception) -> int:
            if isinstance(exc, GraphValidationError):
                return 400
            if isinstance(exc, KeyError):
                return 404
            return 500

        def _push_async(item: Any) -> None:
            try:
                loop.call_soon_threadsafe(async_ev_queue.put_nowait, item)
            except RuntimeError:
                pass

        def _run_job(emit_ev, cancel_ev: threading.Event) -> Dict[str, Any]:
            return engine.execute(
                req.workflow,
                force_recompute=req.force_recompute,
                reference_utc=req.reference_utc,
                force_refresh_external=req.force_refresh_external,
                airline_id=principal.airline_id,
                on_event=emit_ev,
                cancel_event=cancel_ev,
            )

        job_id, _ev_q, cancel_ev, sentinel = worker_queue.submit(
            _run_job,
            error_status_resolver=_status_for_error,
            airline_id=principal.airline_id,
            on_item=_push_async,
        )

        async def event_generator():
            deadline = time.monotonic() + float(cfg.stream_timeout_sec)
            stream_finished = False
            try:
                while True:
                    if await request.is_disconnected():
                        cancel_ev.set()
                        break
                    remain = deadline - time.monotonic()
                    if remain <= 0:
                        cancel_ev.set()
                        yield f"data: {json.dumps({'event': 'error', 'job_id': job_id, 'status_code': 504, 'detail': 'Stream execution timed out.'}, ensure_ascii=False)}\n\n"
                        break
                    try:
                        item = await asyncio.wait_for(async_ev_queue.get(), timeout=min(0.25, max(0.05, remain)))
                    except asyncio.TimeoutError:
                        continue
                    if item is sentinel:
                        stream_finished = True
                        break
                    yield f"data: {json.dumps(item, ensure_ascii=False, default=str)}\n\n"
                    if isinstance(item, dict) and item.get("event") in ("final", "error", "cancelled"):
                        stream_finished = True
                        break
            finally:
                if not stream_finished:
                    cancel_ev.set()

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-AeroFlow-Job-Id": job_id,
                "X-AeroFlow-Worker-Mode": worker_queue.mode,
            },
        )

    @application.get("/api/jobs/{job_id}")
    def get_job_status(job_id: str, principal: Principal = any_auth) -> Dict[str, Any]:
        status = get_default_worker_queue().get_job_status(job_id, airline_id=principal.airline_id)
        if not status:
            raise HTTPException(status_code=404, detail=f"Job not found or evicted: {job_id}")
        return {"ok": True, "job": status}


    # ---------------- Persistent OFP Releases, Ed25519 PKI Dual Sign-Off, Overrides & Flight Following ----------------

    @application.post("/api/releases")
    def create_release(req: SaveReleasePayload, principal: Principal = admin_ops_auth) -> Dict[str, Any]:
        """
        Server-Authoritative OFP Release Archival (v9.0 Fail-Closed):
        - Restricted to DISPATCHER / CHIEF_DISPATCHER / ADMIN (CAPTAIN cannot mint releases).
        - Validates valid_minutes in [15, 360] (CCAR-121.687).
        - Verifies all mandatory CCAR-121 statutory DAG nodes exist AND have directed dependency
          paths reaching the target OFPBuilder (blocks disconnected node bypass attacks).
        - In production mode, locks reference_utc to server clock (rejects skew > 300s).
        - Re-executes the submitted workflow server-side so client-side JSON cannot forge `decision='GO'`
          or spoof `audit_hash`.
        """
        if req.valid_minutes < 15 or req.valid_minutes > 360:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid release validity window ({req.valid_minutes} min): must be between 15 and 360 minutes.",
            )

        wf_nodes = req.workflow.get("nodes", [])
        wf_edges = req.workflow.get("edges", [])
        if len(wf_nodes) > cfg.max_nodes_per_request or len(wf_edges) > cfg.max_edges_per_request:
            raise HTTPException(status_code=413, detail="Workflow exceeds server release execution limits.")

        node_type_by_id: Dict[str, str] = {}
        for n in wf_nodes:
            if isinstance(n, dict) and n.get("id") is not None:
                node_type_by_id[str(n["id"])] = str(n.get("type", ""))
        present_types = set(node_type_by_id.values())
        missing_statutory = sorted(MANDATORY_RELEASE_NODE_TYPES - present_types)
        if missing_statutory:
            raise HTTPException(
                status_code=400,
                detail=f"Statutory Release Gate Violation: workflow missing mandatory CCAR-121 nodes {missing_statutory}.",
            )

        # Directed graph reachability check: verify an OFPBuilder receives directed dataflow
        # from EVERY mandatory statutory node type (prevents disconnected decoy-node bypass).
        rev_adj: Dict[str, List[str]] = {}
        for e in wf_edges:
            if isinstance(e, dict) and e.get("source") is not None and e.get("target") is not None:
                rev_adj.setdefault(str(e["target"]), []).append(str(e["source"]))

        ofp_node_ids = [nid for nid, nt in node_type_by_id.items() if nt == "OFPBuilder"]
        authoritative_ofp_nid: Optional[str] = None
        for ofp_nid in ofp_node_ids:
            visited: Set[str] = {ofp_nid}
            q = deque([ofp_nid])
            while q:
                cur = q.popleft()
                for up in rev_adj.get(cur, []):
                    if up not in visited and up in node_type_by_id:
                        visited.add(up)
                        q.append(up)
            reachable_types = {node_type_by_id[nid] for nid in visited}
            if MANDATORY_RELEASE_NODE_TYPES.issubset(reachable_types):
                authoritative_ofp_nid = ofp_nid
                break

        if authoritative_ofp_nid is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Statutory Release Gate Violation: disconnected mandatory CCAR-121 node detected — "
                    "no OFPBuilder has directed dependency paths from all mandatory nodes."
                ),
            )

        raw_ref_utc = req.reference_utc or (
            str(req.ofp_release.get("reference_utc"))
            if isinstance(req.ofp_release, dict) and req.ofp_release.get("reference_utc")
            else None
        )
        server_now = utc_now()
        if cfg.is_production and cfg.allow_live_fetch:
            if raw_ref_utc:
                parsed_client_ref = parse_iso_utc(raw_ref_utc)
                if parsed_client_ref is None:
                    raise HTTPException(status_code=400, detail=f"Invalid reference_utc timestamp: {raw_ref_utc}")
                skew_sec = abs((server_now - parsed_client_ref).total_seconds())
                if skew_sec > 300.0:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Clock Integrity Violation: client reference_utc skew ({round(skew_sec)}s) "
                            "exceeds 300s production limit."
                        ),
                    )
                eff_ref_utc = iso_utc(parsed_client_ref)
            else:
                eff_ref_utc = iso_utc(server_now)
        else:
            eff_ref_utc = raw_ref_utc

        try:
            exec_res = engine.execute(
                req.workflow,
                force_recompute=False,
                reference_utc=eff_ref_utc,
                force_refresh_external=False,
                airline_id=principal.airline_id,
            )
        except (GraphValidationError, KeyError, ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=f"Server-side release verification failed: {exc}") from exc

        # Extract authoritative OFPBuilder output from the verified connected OFPBuilder node
        server_ofp: Optional[Dict[str, Any]] = None
        target_nres = (exec_res.get("results") or {}).get(authoritative_ofp_nid)
        if isinstance(target_nres, dict) and target_nres.get("node_type") == "OFPBuilder":
            raw_port = (target_nres.get("outputs") or {}).get("ofp_release")
            if isinstance(raw_port, dict) and "value" in raw_port:
                raw_port = raw_port["value"]
            if isinstance(raw_port, dict):
                server_ofp = raw_port
        if not isinstance(server_ofp, dict):
            raise HTTPException(status_code=400, detail="Server execution did not produce a valid OFPBuilder output.")

        server_audit_hash = str((exec_res.get("telemetry") or {}).get("audit_hash") or server_ofp.get("audit_hash") or "")
        server_decision = str(server_ofp.get("decision") or "NO-GO").upper()

        # Detect and reject client-side tampering if client supplied audit_hash or ofp_release.decision
        if req.ofp_release is not None:
            client_decision = str(req.ofp_release.get("decision") or "").upper()
            if client_decision and client_decision != server_decision:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Tamper Detection: client-submitted decision '{client_decision}' disagrees with "
                        f"server-computed decision '{server_decision}'."
                    ),
                )
        if req.audit_hash and server_audit_hash and req.audit_hash != server_audit_hash:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Tamper Detection: client-submitted audit_hash '{req.audit_hash}' disagrees with "
                    f"server-computed audit_hash '{server_audit_hash}'."
                ),
            )

        flight_no = str(server_ofp.get("flight_no") or "AFL000").upper()
        dep_icao = str(server_ofp.get("dep_icao") or "UNKN").upper()
        dest_icao = str(server_ofp.get("dest_icao") or "UNKN").upper()
        rec = store.save_release(
            flight_no=flight_no,
            dep_icao=dep_icao,
            dest_icao=dest_icao,
            audit_hash=server_audit_hash,
            decision=server_decision,
            reference_utc=eff_ref_utc or exec_res.get("reference_utc"),
            created_by=principal.user_id,
            actor_role=principal.role,
            workflow=req.workflow,
            ofp_release=server_ofp,
            provenance_ledger=exec_res.get("provenance_ledger") or [],
            airline_id=principal.airline_id,
            code_manifest=exec_res.get("code_manifest") or registry.get_code_manifest(),
            valid_minutes=req.valid_minutes,
        )
        return {"ok": True, "release": rec}

    @application.get("/api/releases")
    def list_releases(limit: int = 50, principal: Principal = any_auth) -> Dict[str, Any]:
        return {"releases": store.list_releases(limit=min(limit, 200), airline_id=principal.airline_id)}

    @application.get("/api/releases/{release_id}")
    def get_release(release_id: str, principal: Principal = any_auth) -> Dict[str, Any]:
        rec = store.get_release(release_id, airline_id=principal.airline_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"Release not found: {release_id}")
        return {"release": rec}

    @application.get("/api/releases/{release_id}/fpl")
    def get_release_fpl(release_id: str, principal: Principal = any_auth) -> Dict[str, Any]:
        rec = store.get_release(release_id, airline_id=principal.airline_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"Release not found: {release_id}")
        ofp_with_hash = {**rec["ofp_release"], "audit_hash": rec["audit_hash"]}
        return {"ok": True, "release_id": release_id, **generate_icao_fpl(ofp_with_hash)}

    @application.post("/api/releases/{release_id}/override")
    def override_release_check(
        release_id: str,
        req: OverridePayload,
        principal: Principal = chief_auth,
    ) -> Dict[str, Any]:
        # Bind approver identity strictly to authenticated principal when auth_required=True
        eff_name = principal.name if cfg.auth_required else (req.approver_name or principal.name)
        eff_lic = principal.license_no if cfg.auth_required else (req.license_no or principal.license_no)
        try:
            updated = store.add_override(
                release_id=release_id,
                check_code=req.check_code,
                approver_id=principal.user_id,
                approver_name=eff_name,
                approver_role=principal.role,
                license_no=eff_lic,
                justification=req.justification,
                airline_id=principal.airline_id,
            )
            return {"ok": True, "release": updated}
        except SignoffError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.post("/api/releases/{release_id}/signoff")
    def signoff_release(
        release_id: str,
        req: SignoffPayload,
        principal: Principal = ops_auth,
    ) -> Dict[str, Any]:
        target_role = req.role.strip().upper()
        if target_role not in ("DISPATCHER", "CAPTAIN"):
            raise HTTPException(status_code=400, detail="Sign-off role must be DISPATCHER or CAPTAIN.")
        # Enforce strict CCAR-121.663 separation of duties:
        # In production mode, ADMIN cannot impersonate a licensed DISPATCHER or CAPTAIN!
        can_sign = (
            (principal.role == "ADMIN" and not cfg.is_production)
            or principal.role == target_role
            or (principal.role == "CHIEF_DISPATCHER" and target_role == "DISPATCHER")
        )
        if not can_sign:
            raise HTTPException(
                status_code=403,
                detail=f"RBAC Separation of Duties: principal role '{principal.role}' cannot sign as '{target_role}'.",
            )
        # Bind legal signer identity strictly to authenticated Principal (prevents body spoofing)
        eff_name = principal.name if cfg.auth_required else (req.signer_name or principal.name)
        eff_lic = principal.license_no if cfg.auth_required else (req.license_no or principal.license_no)
        try:
            updated = store.sign_release(
                release_id=release_id,
                role=target_role,
                signer_id=principal.user_id,
                signer_name=eff_name,
                license_no=eff_lic,
                expected_audit_hash=req.expected_audit_hash,
                remarks=req.remarks,
                airline_id=principal.airline_id,
            )
            return {"ok": True, "release": updated}
        except SignoffError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.post("/api/releases/{release_id}/flight-follow")
    def flight_follow_report(
        release_id: str,
        req: FlightFollowingPayload,
        principal: Principal = ops_auth,
    ) -> Dict[str, Any]:
        try:
            updated = store.add_flight_following_report(
                release_id=release_id,
                reporter_id=principal.user_id,
                fix_ident=req.fix_ident,
                actual_fl=req.actual_fl,
                actual_efob_kg=req.actual_efob_kg,
                eta_delta_min=req.eta_delta_min,
                notes=req.notes,
                airline_id=principal.airline_id,
            )
            return {"ok": True, "release": updated}
        except SignoffError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ---------------- v4.0+ ARINC 633-3 XML, X.509 PKI CA/CRL & OCC Event Bus ----------------

    @application.get("/api/releases/{release_id}/arinc633")
    def get_release_arinc633(release_id: str, principal: Principal = any_auth) -> Response:
        rec = store.get_release(release_id, airline_id=principal.airline_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"Release not found: {release_id}")
        xml_str = export_arinc633_xml(rec["ofp_release"], rec)
        return Response(content=xml_str, media_type="application/xml; charset=utf-8")

    @application.post("/api/occ/arinc633/import")
    def import_arinc633(req: Arinc633ImportPayload, principal: Principal = admin_ops_auth) -> Dict[str, Any]:
        try:
            parsed = parse_arinc633_xml(req.xml_content)
            return {"ok": True, "arinc633": parsed}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid ARINC 633 XML: {exc}") from exc

    @application.get("/api/pki/ca-bundle")
    def pki_ca_bundle(principal: Principal = any_auth) -> Dict[str, Any]:
        att = dict(get_hsm_provider_status())
        # Do not leak raw KMS key IDs or internal TSA URLs to non-admin endpoints
        att.pop("kms_key_id", None)
        att.pop("external_rfc3161_tsa_url", None)
        return {
            "root_ca_cert_pem": store.pki.root_ca_pem,
            "issuing_ca_cert_pem": store.pki.issuing_ca_pem,
            "tsa_cert_pem": store.pki.tsa_cert_pem,
            "crl_pem": store.pki.get_crl_pem(),
            "attestation": att,
        }

    @application.post("/api/pki/revoke-cert")
    def pki_revoke_cert(req: RevokeCertPayload, principal: Principal = chief_auth) -> Dict[str, Any]:
        try:
            res = store.pki.revoke_signer_certificate(
                req.signer_key_id,
                reason=req.reason,
                require_existing=True,
                expected_airline_id=principal.airline_id,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        store.log_audit_event(
            event_type="PKI_CERT_REVOKED",
            actor_id=principal.user_id,
            actor_role=principal.role,
            resource_id=res["serial_hex"],
            airline_id=principal.airline_id,
            summary=f"Revoked X.509 certificate for {req.signer_key_id} (serial {res['serial_hex'][:10]}): {req.reason}",
            metadata=res,
        )
        return {"ok": True, **res}

    @application.post("/api/occ/dcs/lmc")
    def occ_dcs_lmc(req: DCSLMCPayload, principal: Principal = admin_ops_auth) -> Dict[str, Any]:
        cargo_d = _require_finite(req.cargo_delta_kg, "cargo_delta_kg")
        bag_d = _require_finite(req.baggage_delta_kg, "baggage_delta_kg")
        rel = store.get_release(req.release_id, airline_id=principal.airline_id)
        if rel is None:
            raise HTTPException(status_code=404, detail=f"Release not found: {req.release_id}")

        # Derive server-authoritative LMC cap from OpsSpecs; client may only tighten, never relax!
        ofp_rel = rel.get("ofp_release") or {}
        ac_code = str(ofp_rel.get("aircraft_code") or "B737-800")
        ops_rules = OpsSpecsEngine(store=store).resolve(
            airline_id=principal.airline_id,
            aircraft_code=ac_code,
            airport_icao=str(rel.get("dep_icao") or ""),
        ).get("rules", {})
        server_cap = float(ops_rules.get("lmc_max_delta_kg", 500.0))
        if req.lmc_threshold_kg is not None:
            client_thresh = _require_finite(req.lmc_threshold_kg, "lmc_threshold_kg", allow_negative=False)
            if client_thresh <= 0:
                raise HTTPException(status_code=400, detail="lmc_threshold_kg must be positive.")
            eff_threshold = min(server_cap, client_thresh)
        else:
            eff_threshold = server_cap

        try:
            res = store.apply_dcs_lmc(
                release_id=req.release_id,
                actor_id=principal.user_id,
                pax_delta=req.pax_delta,
                cargo_delta_kg=cargo_d,
                baggage_delta_kg=bag_d,
                lmc_threshold_kg=eff_threshold,
                reason=req.reason,
                airline_id=principal.airline_id,
                recompute_fn=lambda wf, ref: engine.execute(
                    wf,
                    force_recompute=False,
                    reference_utc=ref,
                    force_refresh_external=False,
                    airline_id=principal.airline_id,
                ),
            )
            return {"ok": True, **res}
        except SignoffError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.post("/api/occ/me/work-orders")
    def occ_me_work_order(req: MEWorkOrderPayload, principal: Principal = admin_ops_auth) -> Dict[str, Any]:
        res = store.upsert_me_work_order(
            wo_id=req.wo_id,
            aircraft_reg=req.aircraft_reg,
            mel_code=req.mel_code,
            item_type=req.item_type,
            category=req.category,
            status=req.status,
            description=req.description,
            due_days=req.due_days,
            airline_id=principal.airline_id,
            actor_id=principal.user_id,
        )
        engine.clear_cache(airline_id=principal.airline_id)
        return {"ok": True, "work_order": res}

    @application.get("/api/occ/me/work-orders")
    def list_occ_me_work_orders(aircraft_reg: Optional[str] = None, principal: Principal = any_auth) -> Dict[str, Any]:
        return {"work_orders": store.list_me_work_orders(aircraft_reg=aircraft_reg, airline_id=principal.airline_id)}

    @application.post("/api/occ/cms/roster")
    def occ_cms_roster_upsert(req: CMSCrewRosterPayload, principal: Principal = admin_ops_auth) -> Dict[str, Any]:
        """Persist Crew Management System (CMS) roster & rolling Part P FDTL duty totals for a flight."""
        rec = store.upsert_cms_crew_roster(
            airline_id=principal.airline_id,
            flight_no=req.flight_no,
            roster=req.model_dump(),
            actor_id=principal.user_id,
        )
        engine.clear_cache(airline_id=principal.airline_id)
        return {"ok": True, "roster": rec}

    @application.get("/api/occ/cms/roster/{flight_no}")
    def occ_cms_roster_get(flight_no: str, principal: Principal = any_auth) -> Dict[str, Any]:
        rec = store.get_cms_crew_roster(airline_id=principal.airline_id, flight_no=flight_no)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"CMS roster not found for flight: {flight_no}")
        return {"ok": True, "roster": rec}

    @application.get("/api/occ/fleet/timeline")
    def occ_fleet_timeline(limit: int = 80, principal: Principal = any_auth) -> Dict[str, Any]:
        """Real DB-backed 24-hour fleet timeline across persisted releases, OOOI telemetry, EFB & AFTN states."""
        return {
            "ok": True,
            "airline_id": principal.airline_id,
            "flights": store.list_fleet_timeline(airline_id=principal.airline_id, limit=min(limit, 200)),
        }

    @application.post("/api/occ/blast-radius")
    def occ_blast_radius(req: BlastRadiusPayload, principal: Principal = any_auth) -> Dict[str, Any]:
        """Query persisted releases impacted by an airport/runway closure or tail AOG/MEL event."""
        return {
            "ok": True,
            **store.compute_blast_radius(
                airline_id=principal.airline_id,
                airport_icao=req.airport_icao,
                runway_ident=req.runway_ident,
                aircraft_reg=req.aircraft_reg,
            ),
        }

    @application.post("/api/occ/telemetry/oooi")
    def occ_acars_oooi(req: ACARSOOOIPayload, principal: Principal = ops_auth) -> Dict[str, Any]:
        try:
            res = store.ingest_acars_oooi(
                release_id=req.release_id,
                event=req.event,
                event_utc=req.event_utc,
                fob_kg=req.fob_kg,
                airline_id=principal.airline_id,
            )
            return {"ok": True, **res}
        except SignoffError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.post("/api/occ/telemetry/adsb")
    def occ_adsb_position(req: ADSBPositionPayload, principal: Principal = ops_auth) -> Dict[str, Any]:
        _require_finite(req.lat, "lat")
        _require_finite(req.lon, "lon")
        try:
            res = store.ingest_adsb_position(
                release_id=req.release_id,
                lat=req.lat,
                lon=req.lon,
                actual_fl=req.actual_fl,
                groundspeed_kt=req.groundspeed_kt,
                actual_efob_kg=req.actual_efob_kg,
                eta_delta_min=req.eta_delta_min,
                airline_id=principal.airline_id,
            )
            return {"ok": True, **res}
        except SignoffError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.get("/api/occ/events")
    def occ_events(release_id: Optional[str] = None, limit: int = 60, principal: Principal = any_auth) -> Dict[str, Any]:
        return {"events": store.list_occ_events(release_id=release_id, airline_id=principal.airline_id, limit=min(limit, 200))}

    # ---------------- EFB Bidirectional Sync, AFTN State Machine & OpsSpecs (v8.0 Hardened) ----------------

    @application.post("/api/occ/efb/dispatch-package")
    def efb_dispatch_package(payload: Dict[str, Any], principal: Principal = admin_ops_auth) -> Dict[str, Any]:
        """
        Generate, persist & dispatch an EFB flight briefing package to cockpit EFB.
        Pre-flight safety gates (Fail-Closed):
        - Restricted to DISPATCHER / CHIEF_DISPATCHER / ADMIN.
        - Rejects NO-GO releases (HTTP 400).
        - Rejects unsigned DRAFT / AMENDMENT_REQUIRED / AMENDED_SUPERSEDED releases.
        """
        release_id = str(payload.get("release_id") or "").strip()
        if not release_id:
            raise HTTPException(status_code=400, detail="release_id is required")
        rel = store.get_release(release_id, airline_id=principal.airline_id)
        if not rel:
            raise HTTPException(status_code=404, detail=f"Release not found: {release_id}")
        decision = str(rel.get("decision") or "").upper()
        if decision not in ("GO", "CAUTION"):
            raise HTTPException(
                status_code=400,
                detail=f"Cannot dispatch EFB package for release {release_id}: decision is '{decision}' (must be GO or CAUTION).",
            )
        rel_status = str(rel.get("status") or "DRAFT").upper()
        if rel_status not in ("DISPATCHER_SIGNED", "JOINT_RELEASED"):
            raise HTTPException(
                status_code=400,
                detail=f"Cannot dispatch EFB package for release {release_id} in status '{rel_status}': signed release required.",
            )
        ofp = rel.get("ofp_release") or {}
        pkg_id = f"EFB-{release_id[-8:].upper()}-V{rel.get('version', 1)}"
        pkg = {
            "package_id": pkg_id,
            "release_id": release_id,
            "flight_no": rel.get("flight_no"),
            "dep_icao": rel.get("dep_icao"),
            "dest_icao": rel.get("dest_icao"),
            "audit_hash": rel.get("audit_hash"),
            "decision": decision,
            "release_status": rel_status,
            "block_fuel_kg": ofp.get("block_fuel_kg"),
            "zfw_kg": ofp.get("zfw_kg"),
            "tow_kg": ofp.get("tow_kg"),
            "route_str": ofp.get("route_str"),
            "icao_fpl": ofp.get("icao_fpl"),
            "navlog": ofp.get("navlog") or [],
            "dispatched_by": principal.user_id,
            "status": "SENT_TO_EFB",
        }
        store.save_efb_package(airline_id=principal.airline_id, release_id=release_id, pkg=pkg)
        store.log_audit_event(
            event_type="EFB_DISPATCH_PACKAGE",
            actor_id=principal.user_id,
            actor_role=principal.role,
            resource_id=release_id,
            airline_id=principal.airline_id,
            summary=f"EFB package {pkg_id} dispatched for {rel.get('flight_no')} ({rel_status})",
            metadata={"package_id": pkg_id, "audit_hash": rel.get("audit_hash"), "block_fuel_kg": ofp.get("block_fuel_kg")},
        )
        return {"ok": True, "efb_package": pkg}

    @application.post("/api/occ/efb/pilot-ack")
    def efb_pilot_ack(req: EFBPilotAckPayload, principal: Principal = captain_ack_auth) -> Dict[str, Any]:
        """
        Receive cockpit EFB pilot acknowledgement & measured FOB (kg).
        Hard safety gates (v8.0):
        - Restricted to CAPTAIN (or ADMIN in dev mode); DISPATCHER cannot forge cockpit ACKs.
        - Rejects NaN / Infinity / negative measured_fob_kg with HTTP 400.
        - Binds pilot_id to authenticated principal when auth_required=True.
        - Flags fuel_shortfall=True & block_dispatch=True whenever measured_fob_kg < planned block_fuel_kg.
        """
        release_id = req.release_id.strip()
        if not release_id:
            raise HTTPException(status_code=400, detail="release_id is required")
        rel = store.get_release(release_id, airline_id=principal.airline_id)
        if not rel:
            raise HTTPException(status_code=404, detail=f"Release not found: {release_id}")

        measured_fob_val: Optional[float] = None
        if req.measured_fob_kg is not None:
            measured_fob_val = _require_finite(req.measured_fob_kg, "measured_fob_kg", allow_negative=False)

        pilot_id = principal.user_id if cfg.auth_required else (req.pilot_id or principal.user_id)
        try:
            ack = store.record_efb_pilot_ack(
                airline_id=principal.airline_id,
                release_id=release_id,
                pilot_id=pilot_id,
                measured_fob_kg=measured_fob_val,
                accepted=req.accepted,
                note=req.note,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # Fallback check against release OFP block_fuel_kg if no EFB package row existed prior to ack
        ofp_block = (rel.get("ofp_release") or {}).get("block_fuel_kg")
        if ack.get("planned_block_fuel_kg") is None and ofp_block is not None:
            ack["planned_block_fuel_kg"] = float(ofp_block)
            if measured_fob_val is not None and measured_fob_val < float(ofp_block):
                ack["fuel_shortfall"] = True
                ack["shortfall_kg"] = round(float(ofp_block) - measured_fob_val, 1)
                ack["block_dispatch"] = True
                ack["efb_status"] = "FUEL_SHORTFALL_BLOCKED"
                ack["accepted"] = False
        ack["flight_no"] = rel.get("flight_no")

        event_type = "EFB_FUEL_SHORTFALL" if ack.get("fuel_shortfall") else "EFB_PILOT_ACK"
        summary = (
            f"EFB FUEL SHORTFALL BLOCKED for {rel.get('flight_no')}: measured {measured_fob_val} kg < planned {ack.get('planned_block_fuel_kg')} kg (shortfall {ack.get('shortfall_kg')} kg)"
            if ack.get("fuel_shortfall")
            else f"EFB PIC ACK for {rel.get('flight_no')} (FOB={ack['measured_fob_kg']} kg, status={ack['efb_status']})"
        )
        store.log_audit_event(
            event_type=event_type,
            actor_id=principal.user_id,
            actor_role=principal.role,
            resource_id=release_id,
            airline_id=principal.airline_id,
            summary=summary,
            metadata=ack,
        )
        return {"ok": True, "pilot_ack": ack}

    @application.post("/api/occ/aftn/file")
    def occ_aftn_file(payload: Dict[str, Any], principal: Principal = admin_ops_auth) -> Dict[str, Any]:
        rec = store.create_aftn_filing(
            airline_id=principal.airline_id,
            flight_no=str(payload.get("flight_no") or "AFL000"),
            dep_icao=str(payload.get("dep_icao") or "ZBAA"),
            dest_icao=str(payload.get("dest_icao") or "ZSSS"),
            eobt_utc=str(payload.get("eobt_utc") or "0800"),
            fpl_text=str(payload.get("fpl_text") or ""),
            release_id=payload.get("release_id"),
        )
        return {"ok": True, "filing": rec}

    @application.post("/api/occ/aftn/receipt")
    def occ_aftn_receipt(payload: Dict[str, Any], principal: Principal = admin_ops_auth) -> Dict[str, Any]:
        try:
            rec = store.apply_aftn_receipt(
                airline_id=principal.airline_id,
                filing_id=str(payload.get("filing_id") or ""),
                msg_type=str(payload.get("msg_type") or "ACK"),
                detail=str(payload.get("detail") or ""),
                ctot_utc=payload.get("ctot_utc"),
                new_eobt_utc=payload.get("new_eobt_utc"),
            )
            return {"ok": True, "filing": rec}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.get("/api/rules/opsspecs")
    def get_opsspecs(
        aircraft_code: str = "B737-800",
        aircraft_reg: str = "",
        airport_icao: str = "",
        runway_ident: str = "",
        principal: Principal = any_auth,
    ) -> Dict[str, Any]:
        return OpsSpecsEngine(store=store).resolve(
            airline_id=principal.airline_id,
            aircraft_code=aircraft_code,
            aircraft_reg=aircraft_reg,
            airport_icao=airport_icao,
            runway_ident=runway_ident,
        )

    @application.post("/api/rules/opsspecs/override")
    def set_opsspecs_override(req: OpsSpecsOverridePayload, principal: Principal = chief_auth) -> Dict[str, Any]:
        """Restricted strictly to CHIEF_DISPATCHER / ADMIN; rejects non-numeric/NaN rule overrides."""
        try:
            evt = OpsSpecsEngine(store=store).set_override(
                level=req.level,
                key=req.key or principal.airline_id,
                rules=dict(req.rules),
                actor_id=principal.user_id,
                reason=req.reason,
                airline_id=principal.airline_id,
            )
            engine.clear_cache(airline_id=principal.airline_id)
            return {"ok": True, "event": evt}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.get("/api/worm/verify")
    def verify_worm_chain(principal: Principal = admin_ops_auth) -> Dict[str, Any]:
        """Verify tenant-isolated WORM ledger hash chain & local archive integrity."""
        tenant_ledger = store.verify_tenant_worm_ledger(principal.airline_id)
        return {
            "ok": True,
            "airline_id": principal.airline_id,
            **tenant_ledger,
        }

    @application.get("/api/system/integrity")
    def system_integrity(principal: Principal = any_auth) -> Dict[str, Any]:
        """Expose honest runtime status of worker queue, tenant WORM ledger, and DO-200B reference manifest."""
        return {
            "version": __version__,
            "worker_queue": get_default_worker_queue().stats(),
            "worm_archive": {
                "storage_mode": store.worm.storage_mode,
                "retention_days": store.worm.retention_days,
                "tenant_chain_verification": store.verify_tenant_worm_ledger(principal.airline_id),
            },
            "do200b_data_chain": get_data_chain_manifest(),
        }

    @application.get("/api/audit/events")
    def audit_events(limit: int = 80, principal: Principal = any_auth) -> Dict[str, Any]:
        return {"events": store.list_audit_events(limit=min(limit, 300), airline_id=principal.airline_id)}

    @application.post("/api/layout")
    def auto_layout(req: LayoutPayload, principal: Principal = ops_auth) -> Dict[str, Dict[str, int]]:
        if len(req.nodes) > cfg.max_nodes_per_request or len(req.edges) > cfg.max_edges_per_request:
            raise HTTPException(status_code=413, detail="Graph exceeds auto-layout limits.")
        return compute_layered_layout(req.nodes, req.edges)

    @application.post("/api/cache/clear")
    def clear_cache(principal: Principal = admin_ops_auth) -> Dict[str, Any]:
        target_tenant = None if principal.role in ("ADMIN", "PLATFORM_ADMIN") else principal.airline_id
        engine.clear_cache(airline_id=target_tenant)
        return {"ok": True}

    application.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @application.get("/favicon.ico")
    def favicon() -> Response:
        return Response(status_code=204)

    @application.get("/")
    def index() -> FileResponse:
        return FileResponse(str(WEB_DIR / "index.html"))

    return application


_LAZY_APP: Optional[FastAPI] = None


def __getattr__(name: str) -> Any:
    """Lazy ASGI fallback for `uvicorn aeroflow.api.app:app` without leaking PG pools on normal import."""
    global _LAZY_APP
    if name == "app":
        if _LAZY_APP is None:
            _LAZY_APP = create_app()
        return _LAZY_APP
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
