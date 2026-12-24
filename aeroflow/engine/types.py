"""
Strongly-typed socket protocol and base node specification for the AeroFlow DAG kernel.

Design principles:
- Strict aviation domain types enforce graph integrity at wire-time and execution-time.
- Every operational capability is encapsulated in a single-responsibility plugin class.
- Metadata schemas drive both API contracts and studio UI rendering without coupling.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional


SOCKET_TYPES: Dict[str, Dict[str, str]] = {
    "FLIGHT_TASK": {"label": "Flight Plan", "label_zh": "航班计划", "color": "#38bdf8"},
    "AIRCRAFT": {"label": "Airframe", "label_zh": "航空器构型", "color": "#f59e0b"},
    "WX_DATA": {"label": "Weather", "label_zh": "航空气象", "color": "#2dd4bf"},
    "NOTAM_DATA": {"label": "NOTAM", "label_zh": "航行通告", "color": "#f97316"},
    "ROUTE_NAV": {"label": "Navlog", "label_zh": "航路领航", "color": "#60a5fa"},
    "ALTN_POLICY": {"label": "Alternate", "label_zh": "备降政策", "color": "#fb923c"},
    "FUEL_PLAN": {"label": "Fuel", "label_zh": "燃油解算", "color": "#eab308"},
    "LOADSHEET": {"label": "W&B", "label_zh": "载重平衡", "color": "#10b981"},
    "COMPLIANCE": {"label": "Release Gate", "label_zh": "放行审定", "color": "#ef4444"},
    "OFP_RELEASE": {"label": "OFP", "label_zh": "放行文件", "color": "#cbd5e1"},
    "DIFF_REPORT": {"label": "Comparison", "label_zh": "方案对比", "color": "#84cc16"},
}


class DispatchNode(ABC):
    """Base interface for all pluggable flight dispatch nodes."""

    NODE_TYPE: str = ""
    TITLE: str = ""
    SUBTITLE: str = ""
    CATEGORY: str = "Core"
    STANDARD_REF: str = ""
    DESCRIPTION: str = ""
    SPEC_NOTES: List[str] = []
    WIDGET: Optional[str] = None
    IS_MODIFIER: bool = False  # Stackable configuration modifier (e.g., MEL/CDL)

    INPUTS: List[Dict[str, Any]] = []
    OUTPUTS: List[Dict[str, Any]] = []
    PARAMS: List[Dict[str, Any]] = []

    SOURCE_PATH: str = ""

    def get_params(self) -> List[Dict[str, Any]]:
        """Override to supply dynamic enum options from external data stores."""
        return self.PARAMS

    def to_schema(self) -> Dict[str, Any]:
        return {
            "node_type": self.NODE_TYPE,
            "title": self.TITLE,
            "subtitle": self.SUBTITLE,
            "category": self.CATEGORY,
            "standard_ref": self.STANDARD_REF,
            "description": self.DESCRIPTION,
            "spec_notes": self.SPEC_NOTES,
            "widget": self.WIDGET,
            "is_modifier": self.IS_MODIFIER,
            "source_path": self.SOURCE_PATH,
            "inputs": self.INPUTS,
            "outputs": self.OUTPUTS,
            "params": self.get_params(),
        }

    @abstractmethod
    def execute(self, inputs: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Execute deterministic node computation.

        Returns a dict containing each output port key plus optional:
        - "_ui": structured payload for canvas instrument widget
        - "_kpi": compact key-value metrics shown on the canvas card
        - "_summary": single-line executive status summary
        """
        raise NotImplementedError
