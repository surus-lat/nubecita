"""Contratos modulares, extensibles y agnósticos al hardware para endpoints LLM."""
from .contracts import (
    AcceleratorRule,
    AcceleratorSpec,
    CapabilityTier,
    ComputeLaunchSpec,
    EngineCapability,
    EngineRegistry,
    FirmwareSpec,
    ModelManifest,
    ProbeSpec,
    RuntimeNotEligible,
    RuntimePlan,
    RuntimePlanner,
    WeightDeliverySpec,
    default_engine_registry,
)

__all__ = [
    "AcceleratorRule",
    "AcceleratorSpec",
    "CapabilityTier",
    "ComputeLaunchSpec",
    "EngineCapability",
    "EngineRegistry",
    "FirmwareSpec",
    "ModelManifest",
    "ProbeSpec",
    "RuntimeNotEligible",
    "RuntimePlan",
    "RuntimePlanner",
    "WeightDeliverySpec",
    "default_engine_registry",
]
