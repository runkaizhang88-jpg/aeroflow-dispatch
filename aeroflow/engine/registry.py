"""Dynamic plugin discovery and hot-reload registry for dispatch nodes."""

from __future__ import annotations

import importlib.util
import inspect
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Type

from aeroflow.engine.types import DispatchNode, SOCKET_TYPES


CATEGORY_ORDER = [
    "Inputs",
    "Modifiers",
    "Environment",
    "Navigation & Policy",
    "Performance & Fuel",
    "Release & Analysis",
]


class NodeRegistry:
    """Discovers and indexes DispatchNode subclasses from one or more plugin directories."""

    def __init__(self, project_root: Path, plugin_dirs: List[Path] | None = None):
        self.project_root = project_root
        self.plugin_dirs = plugin_dirs or [project_root / "aeroflow" / "nodes"]
        self._nodes: Dict[str, Type[DispatchNode]] = {}
        self._mtimes: Dict[str, float] = {}
        self._errors: List[Dict[str, str]] = []

    def discover(self) -> None:
        self._nodes.clear()
        self._mtimes.clear()
        self._errors.clear()

        for directory in self.plugin_dirs:
            if not directory.exists():
                continue
            for py_file in sorted(p for p in directory.glob("*.py") if not p.name.startswith("_")):
                rel_path = str(py_file.relative_to(self.project_root))
                mod_name = f"aeroflow_plugin_{py_file.stem}"
                mtime = os.path.getmtime(py_file)
                try:
                    spec = importlib.util.spec_from_file_location(mod_name, str(py_file))
                    if spec is None or spec.loader is None:
                        continue
                    module = importlib.util.module_from_spec(spec)
                    sys.modules[mod_name] = module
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
                except Exception as exc:
                    self._errors.append({"file": rel_path, "error": str(exc)})

    def get(self, node_type: str) -> Type[DispatchNode]:
        if node_type not in self._nodes:
            raise KeyError(f"Unknown dispatch node type: {node_type}")
        return self._nodes[node_type]

    def get_mtime(self, node_type: str) -> float:
        return self._mtimes.get(node_type, 0.0)

    def schemas(self) -> Dict[str, Any]:
        def sort_key(cls: Type[DispatchNode]) -> tuple[int, str]:
            try:
                idx = CATEGORY_ORDER.index(cls.CATEGORY)
            except ValueError:
                idx = len(CATEGORY_ORDER)
            return (idx, cls.NODE_TYPE)

        ordered = sorted(self._nodes.values(), key=sort_key)
        return {
            "socket_types": SOCKET_TYPES,
            "categories": CATEGORY_ORDER,
            "nodes": [cls().to_schema() for cls in ordered],
            "errors": self._errors,
        }
