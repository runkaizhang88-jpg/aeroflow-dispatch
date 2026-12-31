"""
Deterministic plugin discovery and code-hash-pinned registry for dispatch nodes.

Computes SHA-256 content digests of every plugin source file, core physics/engine modules,
and runtime Python environment so every execution and archived OFP release is cryptographically
bound to the exact code revision (preventing silent drift across hot-reloads).
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import os
import platform
import sys
from pathlib import Path
from typing import Any, Dict, List, Type

from aeroflow import __version__
from aeroflow.engine.types import DispatchNode, SOCKET_TYPES

CATEGORY_ORDER = [
    "Inputs",
    "Modifiers",
    "Environment",
    "Navigation & Policy",
    "Performance & Fuel",
    "Release & Analysis",
    "Monitoring & Diversion",
]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class NodeRegistry:
    """Discovers, validates, and code-hash-pins DispatchNode subclasses."""

    def __init__(self, project_root: Path, plugin_dirs: List[Path] | None = None, frozen: bool = False):
        self.project_root = project_root
        self.plugin_dirs = plugin_dirs or [project_root / "aeroflow" / "nodes"]
        self.frozen = frozen
        self._nodes: Dict[str, Type[DispatchNode]] = {}
        self._mtimes: Dict[str, float] = {}
        self._code_hashes: Dict[str, str] = {}
        self._loaded_mod_names: List[str] = []
        self._kernel_sha256: str = ""
        self._errors: List[Dict[str, str]] = []

    def _compute_kernel_sha256(self) -> str:
        h = hashlib.sha256()
        h.update(f"aeroflow:{__version__}:py:{platform.python_version()}".encode("utf-8"))
        for sub in ("physics", "engine", "rules", "contracts", "adapters", "occ", "security", "integrity"):
            d = self.project_root / "aeroflow" / sub
            if d.exists():
                for py_f in sorted(d.glob("*.py")):
                    h.update(f"{sub}/{py_f.name}".encode("utf-8"))
                    h.update(_sha256_file(py_f).encode("ascii"))
        return h.hexdigest()

    def discover(self, force: bool = False) -> None:
        if self.frozen and self._nodes and not force:
            raise RuntimeError("NodeRegistry is frozen in production mode; hot-reload is prohibited for audit determinism.")

        # Evict previously dynamically loaded plugin modules cleanly to avoid sys.modules memory leaks
        for old_mod in self._loaded_mod_names:
            sys.modules.pop(old_mod, None)
        self._loaded_mod_names.clear()

        self._nodes.clear()
        self._mtimes.clear()
        self._code_hashes.clear()
        self._errors.clear()

        for directory in self.plugin_dirs:
            if not directory.exists():
                continue
            for py_file in sorted(p for p in directory.glob("*.py") if not p.name.startswith("_")):
                rel_path = str(py_file.relative_to(self.project_root))
                file_hash = _sha256_file(py_file)
                mod_name = f"aeroflow_plugin_{py_file.stem}"
                mtime = os.path.getmtime(py_file)
                try:
                    spec = importlib.util.spec_from_file_location(mod_name, str(py_file))
                    if spec is None or spec.loader is None:
                        continue
                    module = importlib.util.module_from_spec(spec)
                    sys.modules[mod_name] = module
                    self._loaded_mod_names.append(mod_name)
                    spec.loader.exec_module(module)

                    for _, obj in inspect.getmembers(module, inspect.isclass):
                        if (
                            issubclass(obj, DispatchNode)
                            and obj is not DispatchNode
                            and getattr(obj, "NODE_TYPE", "")
                        ):
                            obj.SOURCE_PATH = rel_path
                            self._nodes[obj.NODE_TYPE] = obj
                            self._mtimes[obj.NODE_TYPE] = mtime
                            self._code_hashes[obj.NODE_TYPE] = file_hash
                except Exception as exc:
                    self._errors.append({"file": rel_path, "error": str(exc)})

        self._kernel_sha256 = self._compute_kernel_sha256()

    def get(self, node_type: str) -> Type[DispatchNode]:
        if node_type not in self._nodes:
            raise KeyError(f"Unknown dispatch node type: {node_type}")
        return self._nodes[node_type]

    def get_mtime(self, node_type: str) -> float:
        return self._mtimes.get(node_type, 0.0)

    def get_code_hash(self, node_type: str) -> str:
        return self._code_hashes.get(node_type, "unknown")

    def get_code_manifest(self) -> Dict[str, Any]:
        """Return frozen cryptographic manifest of engine, physics, and plugin source digests."""
        return {
            "aeroflow_version": __version__,
            "python_version": platform.python_version(),
            "kernel_sha256": self._kernel_sha256,
            "plugins": dict(sorted(self._code_hashes.items())),
        }

    def schemas(self) -> Dict[str, Any]:
        def sort_key(cls: Type[DispatchNode]) -> tuple[int, str]:
            try:
                idx = CATEGORY_ORDER.index(cls.CATEGORY)
            except ValueError:
                idx = len(CATEGORY_ORDER)
            return (idx, cls.NODE_TYPE)

        ordered = sorted(self._nodes.values(), key=sort_key)
        nodes_out = []
        for cls in ordered:
            sch = cls().to_schema()
            sch["code_sha256"] = self._code_hashes.get(cls.NODE_TYPE, "")
            nodes_out.append(sch)

        return {
            "socket_types": SOCKET_TYPES,
            "categories": CATEGORY_ORDER,
            "nodes": nodes_out,
            "code_manifest": self.get_code_manifest(),
            "errors": self._errors,
        }
