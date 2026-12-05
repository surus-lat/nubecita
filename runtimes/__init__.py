"""Contratos modulares, extensibles y agnósticos al hardware para endpoints LLM."""
from .contracts import (
    AcceleratorRule,
    AcceleratorSpec,
    ComputeLaunchSpec,
    EngineCapability,
    EngineRegistry,
    ModelManifest,
    RuntimeNotEligible,
    RuntimePlan,
    RuntimePlanner,
    WeightDeliverySpec,
    default_engine_registry,
)

__all__ = [
    "AcceleratorRule",
    "AcceleratorSpec",
    "ComputeLaunchSpec",
    "EngineCapability",
    "EngineRegistry",
    "ModelManifest",
    "RuntimeNotEligible",
    "RuntimePlan",
    "RuntimePlanner",
    "WeightDeliverySpec",
    "default_engine_registry",
]
