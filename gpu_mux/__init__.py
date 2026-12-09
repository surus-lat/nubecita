"""gpu_mux: Fractional GPU lease scheduler and multi-endpoint bare-metal serving contracts."""
from __future__ import annotations

from .contracts import (
    PAGE_SIZE_BYTES,
    PAGE_SIZE_MB,
    AcceleratorLike,
    EndpointSlot,
    EngineLike,
    EngineRegistryLike,
    GpuHostLease,
    LeaseAllocationPlan,
    LeaseNotEligible,
    LeasePolicy,
    LeaseState,
    ModelLike,
    NodeLike,
    PlacementAction,
    SlotQuota,
    SlotState,
    align_2mb,
    compute_slot_quota,
)
from .planner import BestFitLeasePlanner

__all__ = [
    "PAGE_SIZE_BYTES",
    "PAGE_SIZE_MB",
    "AcceleratorLike",
    "BestFitLeasePlanner",
    "EndpointSlot",
    "EngineLike",
    "EngineRegistryLike",
    "GpuHostLease",
    "LeaseAllocationPlan",
    "LeaseNotEligible",
    "LeasePolicy",
    "LeaseState",
    "ModelLike",
    "NodeLike",
    "PlacementAction",
    "SlotQuota",
    "SlotState",
    "align_2mb",
    "compute_slot_quota",
]

__version__ = "0.1.0"
