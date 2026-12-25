"""Hardened FastAPI application factory for AeroFlow Dispatch Engine v2.0."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from aeroflow import __version__
from aeroflow.adapters.ourairports import sync_ourairports_dataset, sync_ourairports_navaids
from aeroflow.adapters.resilience import get_resilience_telemetry
from aeroflow.api.security import (
    Principal,
    SecurityHeadersMiddleware,
    build_principal_resolver,
    build_role_dependency,
)
from aeroflow.config import AppSettings, load_settings
from aeroflow.data_store import get_registry_versions, load_airports_with_meta, load_navdata_with_meta
from aeroflow.engine.layout import compute_layered_layout
from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine, GraphValidationError
from aeroflow.storage.db import DispatchStore, SignoffError, set_default_store

logger = logging.getLogger("aeroflow.api")

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOWS_DIR = PROJECT_ROOT / "workflows"
WEB_DIR = PROJECT_ROOT / "web"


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


class SaveReleasePayload(BaseModel):
    workflow: Dict[str, Any]
    ofp_release: Dict[str, Any]
    provenance_ledger: List[Dict[str, Any]] = Field(default_factory=list)
    audit_hash: str
    reference_utc: Optional[str] = None


class SignoffPayload(BaseModel):
    role: str  # DISPATCHER | CAPTAIN
    expected_audit_hash: str
    signer_name: Optional[str] = None
    license_no: Optional[str] = None
    remarks: str = ""


def create_app(settings: Optional[AppSettings] = None) -> FastAPI:
    cfg = settings or load_settings()
    warnings = cfg.validate()
    for w in warnings:
        logger.warning("SECURITY POSTURE: %s", w)

    store = DispatchStore(cfg.db_path)
    set_default_store(store)

    registry = NodeRegistry(PROJECT_ROOT)
    registry.discover()
    engine = DAGExecutionEngine(registry, allow_live_fetch=cfg.allow_live_fetch)

    resolve_principal = build_principal_resolver(cfg)
    any_auth = Depends(resolve_principal)
    ops_auth = build_role_dependency(cfg, ("ADMIN", "DISPATCHER", "CAPTAIN"))
    admin_ops_auth = build_role_dependency(cfg, ("ADMIN", "DISPATCHER"))

    application = FastAPI(
        title="AeroFlow Dispatch Engine",
        description="Modular DAG Flight Dispatch & Operational Flight Planning System (CCAR-121 / ICAO Annex 6)",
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
        allow_headers=["Authorization", "Content-Type", "X-API-Key"],
    )

    application.state.settings = cfg
    application.state.store = store
    application.state.registry = registry
    application.state.engine = engine

    @application.get("/api/health")
    def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "env": cfg.env,
            "auth_required": cfg.auth_required,
            "rbac_enabled": len(cfg.effective_users) > 0,
            "allow_live_fetch": cfg.allow_live_fetch,
            "node_count": len(registry.schemas()["nodes"]),
            "storage_engine": "sqlite-wal",
        }

    @application.get("/api/auth/me")
    def auth_me(principal: Principal = any_auth) -> Dict[str, Any]:
        return {
            "user_id": principal.user_id,
            "name": principal.name,
            "role": principal.role,
            "license_no": principal.license_no,
        }

    @application.get("/api/nodes")
    def get_nodes(principal: Principal = any_auth) -> Dict[str, Any]:
        return registry.schemas()

    @application.post("/api/nodes/reload")
    def reload_nodes(principal: Principal = admin_ops_auth) -> Dict[str, Any]:
        registry.discover()
        engine.clear_cache()
        store.log_audit_event(
            event_type="NODES_RELOADED",
            actor_id=principal.user_id,
            actor_role=principal.role,
            resource_id="registry",
            summary=f"Reloaded {len(registry.schemas()['nodes'])} plugin modules",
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
            "allow_live_fetch": cfg.allow_live_fetch,
        }

    @application.get("/api/resilience/status")
    def resilience_status(principal: Principal = any_auth) -> Dict[str, Any]:
        return {"providers": get_resilience_telemetry()}

    @application.post("/api/data/sync/airports")
    def sync_airports(
        req: AirportSyncPayload = AirportSyncPayload(),
        principal: Principal = admin_ops_auth,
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
                summary=f"Synced {meta['airport_count']} airports -> {meta['dataset_version']} (SQLite WAL)",
                metadata=meta,
            )
            return {"ok": True, "meta": meta}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"OurAirports sync failed: {exc}") from exc

    @application.post("/api/data/sync/navaids")
    def sync_navaids(
        req: NavaidSyncPayload = NavaidSyncPayload(),
        principal: Principal = admin_ops_auth,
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
                summary=f"Synced {meta['navaid_count']} navaids -> {meta['dataset_version']} (SQLite WAL)",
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
            )
        except GraphValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    # ---------------- Persistent OFP Releases & CCAR-121.663 Dual Sign-Off ----------------

    @application.post("/api/releases")
    def create_release(req: SaveReleasePayload, principal: Principal = ops_auth) -> Dict[str, Any]:
        ofp = req.ofp_release
        flight_no = str(ofp.get("flight_no") or "AFL000").upper()
        dep_icao = str(ofp.get("dep_icao") or "UNKN").upper()
        dest_icao = str(ofp.get("dest_icao") or "UNKN").upper()
        decision = str(ofp.get("decision") or "NO-GO").upper()
        rec = store.save_release(
            flight_no=flight_no,
            dep_icao=dep_icao,
            dest_icao=dest_icao,
            audit_hash=req.audit_hash,
            decision=decision,
            reference_utc=req.reference_utc,
            created_by=principal.user_id,
            actor_role=principal.role,
            workflow=req.workflow,
            ofp_release=ofp,
            provenance_ledger=req.provenance_ledger,
        )
        return {"ok": True, "release": rec}

    @application.get("/api/releases")
    def list_releases(limit: int = 50, principal: Principal = any_auth) -> Dict[str, Any]:
        return {"releases": store.list_releases(limit=min(limit, 200))}

    @application.get("/api/releases/{release_id}")
    def get_release(release_id: str, principal: Principal = any_auth) -> Dict[str, Any]:
        rec = store.get_release(release_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"Release not found: {release_id}")
        return {"release": rec}

    @application.post("/api/releases/{release_id}/signoff")
    def signoff_release(
        release_id: str,
        req: SignoffPayload,
        principal: Principal = ops_auth,
    ) -> Dict[str, Any]:
        target_role = req.role.strip().upper()
        if target_role not in ("DISPATCHER", "CAPTAIN"):
            raise HTTPException(status_code=400, detail="Sign-off role must be DISPATCHER or CAPTAIN.")
        # Enforce RBAC separation of duties: DISPATCHER cannot sign as CAPTAIN and vice versa
        if principal.role != "ADMIN" and principal.role != target_role:
            raise HTTPException(
                status_code=403,
                detail=f"RBAC Separation of Duties: principal role '{principal.role}' cannot sign as '{target_role}'.",
            )
        try:
            updated = store.sign_release(
                release_id=release_id,
                role=target_role,
                signer_id=principal.user_id,
                signer_name=req.signer_name or principal.name,
                license_no=req.license_no or principal.license_no,
                expected_audit_hash=req.expected_audit_hash,
                remarks=req.remarks,
            )
            return {"ok": True, "release": updated}
        except SignoffError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.get("/api/audit/events")
    def audit_events(limit: int = 80, principal: Principal = any_auth) -> Dict[str, Any]:
        return {"events": store.list_audit_events(limit=min(limit, 300))}

    @application.post("/api/layout")
    def auto_layout(req: LayoutPayload, principal: Principal = ops_auth) -> Dict[str, Dict[str, int]]:
        if len(req.nodes) > cfg.max_nodes_per_request or len(req.edges) > cfg.max_edges_per_request:
            raise HTTPException(status_code=413, detail="Graph exceeds auto-layout limits.")
        return compute_layered_layout(req.nodes, req.edges)

    @application.post("/api/cache/clear")
    def clear_cache(principal: Principal = admin_ops_auth) -> Dict[str, Any]:
        engine.clear_cache()
        return {"ok": True}

    application.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @application.get("/favicon.ico")
    def favicon() -> Response:
        return Response(status_code=204)

    @application.get("/")
    def index() -> FileResponse:
        return FileResponse(str(WEB_DIR / "index.html"))

    return application


app = create_app()
