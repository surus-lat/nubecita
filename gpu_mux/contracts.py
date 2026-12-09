"""Hardware-agnostic GPU Host Lease and Endpoint Slot contracts.

100% pure Python stdlib and structurally compatible (`typing.Protocol`) with
`nubecita.runtimes.contracts` (`ModelManifest`, `AcceleratorSpec`,
`EngineCapability`, `NodeRuntimeView`, `EngineRegistry`) without circular imports.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Iterable, Literal, Optional, Protocol, runtime_checkable

PAGE_SIZE_MB: int = 2
PAGE_SIZE_BYTES: int = PAGE_SIZE_MB * 1024 * 1024

LeaseState = Literal["BOOTING", "READY", "DRAINING", "RELEASED"]
SlotState = Literal["ALLOCATED", "LOADING", "READY", "ERROR", "RELEASING"]
PlacementAction = Literal["boot_cpu_standalone", "reuse_lease", "boot_lease"]
CapabilityTier = Literal["T0", "T1"]


def align_2mb(value_mb: float | int) -> int:
    """Round a MiB value up to the nearest 2 MiB GDDR6X GMMU large-page boundary."""
    if value_mb <= 0:
        return 0
    return int(math.ceil(value_mb / PAGE_SIZE_MB) * PAGE_SIZE_MB)


@runtime_checkable
class AcceleratorLike(Protocol):
    """Structural match for `nubecita.runtimes.contracts.AcceleratorSpec`."""

    vendor: str
    arch_family: str
    model: str
    compute_cap: str
    vram_mb: int
    pcie_addr: str


@runtime_checkable
class ModelLike(Protocol):
    """Structural match for `nubecita.runtimes.contracts.ModelManifest`."""

    source: str
    model_id: str
    family: str
    artifact_format: str
    quantization: str
    artifact_url: str
    sha256: str
    size_bytes: int
    estimated_vram_mb: int
    context_length: int
    pipeline_tag: str
    requires_mmproj: bool
    min_gpus: int


@runtime_checkable
class EngineLike(Protocol):
    """Structural match for `nubecita.runtimes.contracts.EngineCapability`."""

    engine_id: str
    boot_mode: str
    overhead_cpu: int
    overhead_ram_mb: int
    overhead_os_disk_gb: int
    nic_model: str
    firmware: str
    machine_type: str
    pci_rombar: Optional[int]
    efi_image_ref: str
    api_port: int
    probe: object
    preferred_delivery: str
    priority: int
    max_gpus: int

    def supports_model(self, model: ModelLike) -> tuple[bool, str]:
        ...

    def compatible_accelerator(
        self,
        accelerators: Iterable[AcceleratorLike],
        required_vram_mb: int,
        required_tier: CapabilityTier = "T1",
        min_gpus: int = 1,
    ) -> Optional[tuple[AcceleratorLike, CapabilityTier, str]]:
        ...


@runtime_checkable
class EngineRegistryLike(Protocol):
    """Structural match for `nubecita.runtimes.contracts.EngineRegistry`."""

    def get(self, engine_id: str) -> Optional[EngineLike]:
        ...

    def ordered(self, preferred_engine_id: str = "auto") -> list[EngineLike]:
        ...


@runtime_checkable
class NodeLike(Protocol):
    """Structural match for `nubecita.runtimes.contracts.NodeRuntimeView`."""

    node_id: str
    online: bool
    free_cpu: int
    free_ram_mb: int
    free_disk_gb: int
    accelerators: tuple[AcceleratorLike, ...]
    supported_boot_modes: frozenset[str]
    supported_deliveries: frozenset[str]
    owner_active: bool
    is_local: bool


@dataclass(frozen=True)
class LeasePolicy:
    """Declarative tunables for Best-Fit GPU lease bin-packing and CPU offload."""

    cpu_first_max_mb: int = 2048
    enable_cpu_first: bool = True
    baremetal_system_reserve_mb: int = 768
    userland_system_reserve_mb: int = 1024
    default_max_slots_per_lease: int = 8
    min_scratch_mb: int = 128
    gmmu_guard_mb: int = 4
    idle_ttl_seconds: int = 300
    allow_idle_lease_eviction: bool = True

    def system_reserve_for_boot_mode(self, boot_mode: str) -> int:
        if boot_mode in ("uefi-baremetal", "multiboot-baremetal"):
            return align_2mb(self.baremetal_system_reserve_mb)
        return align_2mb(self.userland_system_reserve_mb)


@dataclass(frozen=True)
class SlotQuota:
    """Deterministic 2 MiB-aligned GDDR6X allocation budget for one EndpointSlot."""

    weights_mb: int
    kv_cache_mb: int
    scratch_mb: int
    gmmu_guard_mb: int = 4

    @property
    def total_mb(self) -> int:
        return self.weights_mb + self.kv_cache_mb + self.scratch_mb + self.gmmu_guard_mb

    @property
    def total_bytes(self) -> int:
        return self.total_mb * 1024 * 1024

    @property
    def pages_2mb(self) -> int:
        return self.total_mb // PAGE_SIZE_MB


def compute_slot_quota(
    model: ModelLike,
    target_context_length: Optional[int] = None,
    policy: LeasePolicy = LeasePolicy(),
) -> SlotQuota:
    """Derive a 2 MiB-aligned `SlotQuota` for `model` without greedy full-GPU KV claim."""
    raw_weights_mb = model.size_bytes / (1024 * 1024) if model.size_bytes > 0 else 0.0
    if raw_weights_mb <= 0 and model.estimated_vram_mb > 0:
        raw_weights_mb = model.estimated_vram_mb * 0.80
    weights_mb = max(PAGE_SIZE_MB, align_2mb(raw_weights_mb))

    ctx = target_context_length or model.context_length or 8192
    base_ctx = max(1024, model.context_length or 8192)
    ctx_scale = ctx / base_ctx

    # Estimate KV + activation scratch while honoring catalog `estimated_vram_mb` floor
    scratch_mb = align_2mb(max(policy.min_scratch_mb, weights_mb * 0.05))
    guard_mb = align_2mb(policy.gmmu_guard_mb)

    base_kv_mb = max(64.0, weights_mb * 0.15) * ctx_scale
    kv_cache_mb = align_2mb(base_kv_mb)

    provisional_total = weights_mb + kv_cache_mb + scratch_mb + guard_mb
    floor_total = align_2mb(model.estimated_vram_mb) if target_context_length is None else 0
    if floor_total > provisional_total:
        kv_cache_mb = align_2mb(kv_cache_mb + (floor_total - provisional_total))

    return SlotQuota(
        weights_mb=weights_mb,
        kv_cache_mb=kv_cache_mb,
        scratch_mb=scratch_mb,
        gmmu_guard_mb=guard_mb,
    )


@dataclass(frozen=True)
class EndpointSlot:
    """Logical model serving tenant multiplexed inside a `GpuHostLease`."""

    slot_id: int
    endpoint_id: str
    model_id: str
    family: str
    quota: SlotQuota
    context_length: int
    state: SlotState = "ALLOCATED"


@dataclass(frozen=True)
class GpuHostLease:
    """Physical GPU ownership unit (1 VM/container bound to 1..K physical GPUs)."""

    lease_id: str
    node_id: str
    engine_id: str
    boot_mode: str
    accelerators: tuple[AcceleratorLike, ...]
    system_reserve_mb: int
    max_slots: int = 8
    exclusive: bool = False
    state: LeaseState = "READY"
    api_host: str = ""
    api_port: int = 8080
    slots: tuple[EndpointSlot, ...] = field(default_factory=tuple)
    idle_since_epoch: Optional[float] = None

    @property
    def total_vram_mb(self) -> int:
        return sum(acc.vram_mb for acc in self.accelerators)

    @property
    def allocatable_vram_mb(self) -> int:
        return max(0, align_2mb(self.total_vram_mb) - align_2mb(self.system_reserve_mb))

    @property
    def used_slot_vram_mb(self) -> int:
        return sum(s.quota.total_mb for s in self.slots if s.state != "RELEASING")

    @property
    def free_allocatable_vram_mb(self) -> int:
        return max(0, self.allocatable_vram_mb - self.used_slot_vram_mb)

    @property
    def pcie_addrs(self) -> tuple[str, ...]:
        return tuple(acc.pcie_addr for acc in self.accelerators if acc.pcie_addr)

    def next_free_slot_id(self) -> Optional[int]:
        taken = {s.slot_id for s in self.slots if s.state != "RELEASING"}
        for idx in range(self.max_slots):
            if idx not in taken:
                return idx
        return None

    def with_added_slot(self, slot: EndpointSlot) -> "GpuHostLease":
        return replace(self, slots=self.slots + (slot,), idle_since_epoch=None)

    def without_slot(self, slot_id: int, now_epoch: float = 0.0) -> "GpuHostLease":
        remaining = tuple(s for s in self.slots if s.slot_id != slot_id)
        idle_ts = now_epoch if not remaining else None
        return replace(self, slots=remaining, idle_since_epoch=idle_ts)


@dataclass(frozen=True)
class LeaseAllocationPlan:
    """Auditable placement decision returned by `BestFitLeasePlanner.plan_endpoint()`."""

    action: PlacementAction
    node_id: str
    engine_id: str
    achieved_tier: CapabilityTier
    quota: SlotQuota
    lease: Optional[GpuHostLease]
    slot: Optional[EndpointSlot]
    accelerators: tuple[AcceleratorLike, ...]
    evict_lease_ids: tuple[str, ...] = ()
    fallback_used: bool = False
    reason: str = ""


class LeaseNotEligible(Exception):
    """Raised when neither CPU offload, active lease reuse, nor new GPU lease fits."""

    def __init__(self, reasons: list[str]):
        self.reasons = reasons
        super().__init__("; ".join(reasons) or "no eligible GPU lease or CPU runtime")
