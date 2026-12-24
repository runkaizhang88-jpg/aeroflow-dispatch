"""Hardened FastAPI application factory for AeroFlow Dispatch Engine."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from aeroflow import __version__
from aeroflow.adapters.ourairports import sync_ourairports_dataset
from aeroflow.api.security import SecurityHeadersMiddleware, build_auth_dependency
from aeroflow.config import AppSettings, load_settings
from aeroflow.data_store import get_registry_versions, load_airports_with_meta
from aeroflow.engine.layout import compute_layered_layout
from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine, GraphValidationError

logger = logging.getLogger("aeroflow.api")

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOWS_DIR = PROJECT_ROOT / "workflows"
WEB_DIR = PROJECT_ROOT / "web"
AIRPORTS_PATH = PROJECT_ROOT / "data" / "airports" / "airports.json"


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


def create_app(settings: Optional[AppSettings] = None) -> FastAPI:
    cfg = settings or load_settings()
    warnings = cfg.validate()
    for w in warnings:
        logger.warning("SECURITY POSTURE: %s", w)

    registry = NodeRegistry(PROJECT_ROOT)
    registry.discover()
    engine = DAGExecutionEngine(registry, allow_live_fetch=cfg.allow_live_fetch)
    auth_dep = build_auth_dependency(cfg)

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

    # Expose internals for structured testing
    application.state.settings = cfg
    application.state.registry = registry
    application.state.engine = engine

    @application.get("/api/health")
    def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "env": cfg.env,
            "auth_required": cfg.auth_required,
            "allow_live_fetch": cfg.allow_live_fetch,
            "node_count": len(registry.schemas()["nodes"]),
        }

    @application.get("/api/nodes", dependencies=[auth_dep])
    def get_nodes() -> Dict[str, Any]:
        return registry.schemas()

    @application.post("/api/nodes/reload", dependencies=[auth_dep])
    def reload_nodes() -> Dict[str, Any]:
        registry.discover()
        engine.clear_cache()
        return registry.schemas()

    @application.get("/api/data/provenance", dependencies=[auth_dep])
    def data_provenance() -> Dict[str, Any]:
        _, apt_meta = load_airports_with_meta()
        return {
            "registry_versions": get_registry_versions(),
            "airports_meta": apt_meta,
            "allow_live_fetch": cfg.allow_live_fetch,
        }

    @application.post("/api/data/sync/airports", dependencies=[auth_dep])
    def sync_airports(req: AirportSyncPayload = AirportSyncPayload()) -> Dict[str, Any]:
        if not cfg.allow_live_fetch:
            raise HTTPException(status_code=503, detail="Live external sync is disabled (AEROFLOW_ALLOW_LIVE_FETCH=false).")
        try:
            meta = sync_ourairports_dataset(AIRPORTS_PATH, req.icaos)
            engine.bump_external_epoch()
            engine.clear_cache()
            return {"ok": True, "meta": meta}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"OurAirports sync failed: {exc}") from exc

    @application.get("/api/workflows", dependencies=[auth_dep])
    def list_workflows() -> Dict[str, List[Dict[str, str]]]:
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

    @application.get("/api/workflows/{wf_id}", dependencies=[auth_dep])
    def get_workflow(wf_id: str) -> Dict[str, Any]:
        safe_id = Path(wf_id).name
        path = WORKFLOWS_DIR / f"{safe_id}.json"
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"Workflow not found: {safe_id}")
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)

    @application.post("/api/execute", dependencies=[auth_dep])
    def execute_workflow(req: ExecutePayload) -> Dict[str, Any]:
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

    @application.post("/api/layout", dependencies=[auth_dep])
    def auto_layout(req: LayoutPayload) -> Dict[str, Dict[str, int]]:
        if len(req.nodes) > cfg.max_nodes_per_request or len(req.edges) > cfg.max_edges_per_request:
            raise HTTPException(status_code=413, detail="Graph exceeds auto-layout limits.")
        return compute_layered_layout(req.nodes, req.edges)

    @application.post("/api/cache/clear", dependencies=[auth_dep])
    def clear_cache() -> Dict[str, Any]:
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
