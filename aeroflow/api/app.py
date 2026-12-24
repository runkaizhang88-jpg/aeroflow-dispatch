"""FastAPI REST service & static asset host for AeroFlow Dispatch Studio."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from aeroflow import __version__
from aeroflow.engine.layout import compute_layered_layout
from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine, GraphValidationError

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOWS_DIR = PROJECT_ROOT / "workflows"
WEB_DIR = PROJECT_ROOT / "web"

registry = NodeRegistry(PROJECT_ROOT)
registry.discover()
engine = DAGExecutionEngine(registry)

app = FastAPI(
    title="AeroFlow Dispatch Engine",
    description="Modular DAG Flight Dispatch & Operational Flight Planning System (CCAR-121 / ICAO Annex 6)",
    version=__version__,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class ExecutePayload(BaseModel):
    workflow: Dict[str, Any]
    force_recompute: bool = False


class LayoutPayload(BaseModel):
    nodes: List[Dict[str, Any]]
    edges: List[Dict[str, Any]]


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {"status": "ok", "version": __version__, "node_count": len(registry.schemas()["nodes"])}


@app.get("/api/nodes")
def get_nodes() -> Dict[str, Any]:
    return registry.schemas()


@app.post("/api/nodes/reload")
def reload_nodes() -> Dict[str, Any]:
    registry.discover()
    engine.clear_cache()
    return registry.schemas()


@app.get("/api/workflows")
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


@app.get("/api/workflows/{wf_id}")
def get_workflow(wf_id: str) -> Dict[str, Any]:
    safe_id = Path(wf_id).name
    path = WORKFLOWS_DIR / f"{safe_id}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Workflow not found: {safe_id}")
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


@app.post("/api/execute")
def execute_workflow(req: ExecutePayload) -> Dict[str, Any]:
    try:
        return engine.execute(req.workflow, force_recompute=req.force_recompute)
    except GraphValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/layout")
def auto_layout(req: LayoutPayload) -> Dict[str, Dict[str, int]]:
    return compute_layered_layout(req.nodes, req.edges)


@app.post("/api/cache/clear")
def clear_cache() -> Dict[str, Any]:
    engine.clear_cache()
    return {"ok": True}


app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/favicon.ico")
def favicon() -> Response:
    return Response(status_code=204)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(WEB_DIR / "index.html"))
