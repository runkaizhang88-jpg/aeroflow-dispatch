"""Versioned 5-Level OpsSpecs Rule Engine & CCAR-121 Part P CMS FDTL Evaluator."""

from aeroflow.rules.opsspecs import OpsSpecsEngine, get_default_opsspecs_engine
from aeroflow.rules.part_p_fdtl import CMSCrewAdapter, evaluate_part_p_fdtl

__all__ = ["OpsSpecsEngine", "get_default_opsspecs_engine", "CMSCrewAdapter", "evaluate_part_p_fdtl"]
