"""
Strongly-typed socket protocol and base node specification for the AeroFlow DAG kernel.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional


SOCKET_TYPES: Dict[str, Dict[str, str]] = {
    "FLIGHT_TASK": {"label": "Flight Plan", "label_zh": "航班计划", "color": "#38bdf8"},
    "AIRCRAFT": {"label": "Airframe", "label_zh": "航空器构型", "color": "#f59e0b"},
    "PAYLOAD_MANIFEST": {"label": "Payload", "label_zh": "业载舱单", "color": "#14b8a6"},
    "WX_DATA": {"label": "Weather", "label_zh": "航空气象", "color": "#2dd4bf"},
    "UPPER_AIR": {"label": "Upper Air", "label_zh": "高空风温", "color": "#06b6d4"},
    "NOTAM_DATA": {"label": "NOTAM", "label_zh": "航行通告", "color": "#f97316"},
    "ROUTE_NAV": {"label": "Navlog", "label_zh": "航路领航", "color": "#60a5fa"},
    "ALTN_POLICY": {"label": "Alternate", "label_zh": "备降政策", "color": "#fb923c"},
    "RWY_PERF": {"label": "Runway Perf", "label_zh": "起降性能", "color": "#f43f5e"},
    "FUEL_PLAN": {"label": "Fuel", "label_zh": "燃油解算", "color": "#eab308"},
    "LOADSHEET": {"label": "W&B", "label_zh": "载重平衡", "color": "#10b981"},
    "COMPLIANCE": {"label": "Release Gate", "label_zh": "放行审定", "color": "#ef4444"},
    "OFP_RELEASE": {"label": "OFP", "label_zh": "放行文件", "color": "#cbd5e1"},
    "DIFF_REPORT": {"label": "Comparison", "label_zh": "方案对比", "color": "#84cc16"},
    "FLIGHT_WATCH": {"label": "Flight Watch", "label_zh": "空中监控", "color": "#f59e0b"},
    "DIVERT_PLAN": {"label": "Diversion", "label_zh": "改航决策", "color": "#ec4899"},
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
    IS_MODIFIER: bool = False
    TIME_SENSITIVE: bool = False  # True for nodes whose validity depends on reference_utc clock

    INPUTS: List[Dict[str, Any]] = []
    OUTPUTS: List[Dict[str, Any]] = []
    PARAMS: List[Dict[str, Any]] = []

    SOURCE_PATH: str = ""

    def get_params(self) -> List[Dict[str, Any]]:
        return self.PARAMS

    def cache_key_extras(self, params: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        """
        Return data-version, source, or validity-clock factors to incorporate into the
        node's Merkle cache signature. Ensures stale or updated datasets invalidate cache.
        """
        extras: Dict[str, Any] = {}
        if self.TIME_SENSITIVE:
            extras["clock_bucket"] = context.get("clock_bucket")
            extras["allow_live_fetch"] = context.get("allow_live_fetch")
            extras["external_refresh_epoch"] = context.get("external_refresh_epoch", 0)
        return extras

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
            "time_sensitive": self.TIME_SENSITIVE,
            "source_path": self.SOURCE_PATH,
            "inputs": self.INPUTS,
            "outputs": self.OUTPUTS,
            "params": self.get_params(),
        }

    @abstractmethod
    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        raise NotImplementedError
