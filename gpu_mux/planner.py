"""Best-Fit GPU lease bin-packing and CPU-first offload planner."""
from __future__ import annotations

import uuid
from typing import Iterable, Optional

from .contracts import (
    AcceleratorLike,
    CapabilityTier,
    EndpointSlot,
    EngineLike,
    EngineRegistryLike,
    GpuHostLease,
    LeaseAllocationPlan,
    LeaseNotEligible,
    LeasePolicy,
    ModelLike,
    NodeLike,
    SlotQuota,
    compute_slot_quota,
)


class BestFitLeasePlanner:
    """Three-stage scheduler: CPU-first -> Reuse active lease (Best-Fit) -> Boot new lease (Best-Fit)."""

    def __init__(self, registry: EngineRegistryLike, policy: LeasePolicy = LeasePolicy()):
        self.registry = registry
        self.policy = policy

    def reclaimable_leases(
        self, active_leases: Iterable[GpuHostLease], now_epoch: float
    ) -> list[GpuHostLease]:
        """Return READY leases with zero active slots whose idle TTL has expired."""
        out: list[GpuHostLease] = []
        for lease in active_leases:
            if lease.state != "READY" or lease.slots:
                continue
            if lease.idle_since_epoch is not None and (
                now_epoch - lease.idle_since_epoch >= self.policy.idle_ttl_seconds
            ):
                out.append(lease)
        return out

    def plan_endpoint(
        self,
        endpoint_id: str,
        model: ModelLike,
        nodes: Iterable[NodeLike],
        active_leases: Iterable[GpuHostLease] = (),
        requested_engine: str = "auto",
        required_tier: CapabilityTier = "T1",
        target_context_length: Optional[int] = None,
    ) -> LeaseAllocationPlan:
        candidates = self.registry.ordered(requested_engine)
        if not candidates:
            raise LeaseNotEligible([f"unknown engine: {requested_engine}"])

        quota = compute_slot_quota(model, target_context_length, self.policy)
        ctx_len = target_context_length or model.context_length or 8192
        node_list = list(nodes)
        lease_list = [l for l in active_leases if l.state != "RELEASED"]
        reasons: list[str] = []

        # Stage 1: CPU-first threshold for small models
        if (
            self.policy.enable_cpu_first
            and requested_engine == "auto"
            and model.min_gpus <= 1
            and not model.requires_mmproj
            and quota.weights_mb <= self.policy.cpu_first_max_mb
            and model.estimated_vram_mb <= self.policy.cpu_first_max_mb
        ):
            cpu_plan = self._try_cpu_first(model, quota, node_list, candidates, required_tier)
            if cpu_plan is not None:
                return cpu_plan

        # Stage 2: Reuse an active READY GpuHostLease via Best-Fit residual VRAM
        if model.min_gpus <= 1:
            reuse = self._try_reuse_lease(
                endpoint_id, model, quota, ctx_len, node_list, lease_list, requested_engine, required_tier
            )
            if reuse is not None:
                return reuse

        # Stage 3: Boot a new GpuHostLease on unclaimed GPUs (Best-Fit)
        plan = self._try_boot_new_lease(
            endpoint_id, model, quota, ctx_len, node_list, lease_list, candidates, required_tier, reasons, evict_idle=False
        )
        if plan is not None:
            return plan

        # Stage 3b: Evict zero-slot idle leases if enabled
        if self.policy.allow_idle_lease_eviction:
            plan = self._try_boot_new_lease(
                endpoint_id, model, quota, ctx_len, node_list, lease_list, candidates, required_tier, reasons, evict_idle=True
            )
            if plan is not None:
                return plan

        raise LeaseNotEligible(reasons or ["no compatible GPU lease or node available"])

    def _try_cpu_first(
        self,
        model: ModelLike,
        quota: SlotQuota,
        nodes: list[NodeLike],
        candidates: list[EngineLike],
        required_tier: CapabilityTier,
    ) -> Optional[LeaseAllocationPlan]:
        ranked: list[tuple[tuple[int, int, int], NodeLike, EngineLike, AcceleratorLike, CapabilityTier]] = []
        for eng in candidates:
            ok, _ = eng.supports_model(model)
            if not ok:
                continue
            for n in nodes:
                if not n.online or n.owner_active or eng.boot_mode not in n.supported_boot_modes:
                    continue
                if n.free_cpu < eng.overhead_cpu or n.free_disk_gb < eng.overhead_os_disk_gb:
                    continue
                req_ram = eng.overhead_ram_mb + quota.total_mb
                if n.free_ram_mb < req_ram:
                    continue
                cpu_accs = [a for a in n.accelerators if a.vendor == "cpu"]
                if not cpu_accs:
                    continue
                match = eng.compatible_accelerator(cpu_accs, 0, required_tier=required_tier, min_gpus=1)
                if match is None:
                    continue
                acc, tier, _ = match
                key = (-eng.priority, 0 if n.is_local else 1, n.free_ram_mb - req_ram)
                ranked.append((key, n, eng, acc, tier))
        if not ranked:
            return None
        ranked.sort(key=lambda item: item[0])
        _, best_n, best_eng, best_acc, tier = ranked[0]
        return LeaseAllocationPlan(
            action="boot_cpu_standalone",
            node_id=best_n.node_id,
            engine_id=best_eng.engine_id,
            achieved_tier=tier,
            quota=quota,
            lease=None,
            slot=None,
            accelerators=(best_acc,),
            reason=f"cpu-first threshold (<={self.policy.cpu_first_max_mb} MiB) on {best_n.node_id}",
        )

    def _try_reuse_lease(
        self,
        endpoint_id: str,
        model: ModelLike,
        quota: SlotQuota,
        ctx_len: int,
        nodes: list[NodeLike],
        leases: list[GpuHostLease],
        requested_engine: str,
        required_tier: CapabilityTier,
    ) -> Optional[LeaseAllocationPlan]:
        node_map = {n.node_id: n for n in nodes}
        ranked: list[tuple[tuple[int, int, int], GpuHostLease, CapabilityTier]] = []
        for lease in leases:
            if lease.state != "READY" or lease.exclusive:
                continue
            if requested_engine != "auto" and lease.engine_id != requested_engine:
                continue
            slot_id = lease.next_free_slot_id()
            if slot_id is None or lease.free_allocatable_vram_mb < quota.total_mb:
                continue
            node = node_map.get(lease.node_id)
            if node is None or not node.online or node.owner_active:
                continue
            eng = self.registry.get(lease.engine_id)
            if eng is None:
                continue
            ok, _ = eng.supports_model(model)
            if not ok:
                continue
            match = eng.compatible_accelerator(lease.accelerators, 0, required_tier=required_tier, min_gpus=1)
            if match is None:
                continue
            _, tier, _ = match
            residual_mb = lease.free_allocatable_vram_mb - quota.total_mb
            key = (residual_mb, 0 if node.is_local else 1, -len(lease.slots))
            ranked.append((key, lease, tier))
        if not ranked:
            return None
        ranked.sort(key=lambda item: item[0])
        _, best_lease, tier = ranked[0]
        slot_id = best_lease.next_free_slot_id()
        assert slot_id is not None
        slot = EndpointSlot(
            slot_id=slot_id,
            endpoint_id=endpoint_id,
            model_id=model.model_id,
            family=model.family,
            quota=quota,
            context_length=ctx_len,
        )
        updated_lease = best_lease.with_added_slot(slot)
        return LeaseAllocationPlan(
            action="reuse_lease",
            node_id=best_lease.node_id,
            engine_id=best_lease.engine_id,
            achieved_tier=tier,
            quota=quota,
            lease=updated_lease,
            slot=slot,
            accelerators=best_lease.accelerators,
            reason=f"reused lease {best_lease.lease_id} slot {slot_id} (residual {updated_lease.free_allocatable_vram_mb} MiB)",
        )

    def _try_boot_new_lease(
        self,
        endpoint_id: str,
        model: ModelLike,
        quota: SlotQuota,
        ctx_len: int,
        nodes: list[NodeLike],
        leases: list[GpuHostLease],
        candidates: list[EngineLike],
        required_tier: CapabilityTier,
        reasons: list[str],
        evict_idle: bool,
    ) -> Optional[LeaseAllocationPlan]:
        locked_pcie: dict[tuple[str, str], GpuHostLease] = {}
        for lease in leases:
            for addr in lease.pcie_addrs:
                locked_pcie[(lease.node_id, addr)] = lease

        primary_id = candidates[0].engine_id
        for eng in candidates:
            ok, reason = eng.supports_model(model)
            if not ok:
                if not evict_idle:
                    reasons.append(reason)
                continue

            reserve_mb = self.policy.system_reserve_for_boot_mode(eng.boot_mode)
            ranked: list[
                tuple[
                    tuple[int, int, int, int],
                    NodeLike,
                    tuple[AcceleratorLike, ...],
                    CapabilityTier,
                    tuple[str, ...],
                ]
            ] = []

            for n in nodes:
                if not n.online or n.owner_active or eng.boot_mode not in n.supported_boot_modes:
                    continue
                if n.free_cpu < eng.overhead_cpu or n.free_ram_mb < eng.overhead_ram_mb:
                    continue
                if n.free_disk_gb < eng.overhead_os_disk_gb:
                    continue

                avail_accs: list[AcceleratorLike] = []
                evict_map: dict[int, str] = {}
                for acc in n.accelerators:
                    if acc.vendor == "cpu":
                        continue
                    holder = locked_pcie.get((n.node_id, acc.pcie_addr)) if acc.pcie_addr else None
                    if holder is not None:
                        if evict_idle and holder.state == "READY" and not holder.slots:
                            evict_map[id(acc)] = holder.lease_id
                        else:
                            continue
                    avail_accs.append(acc)

                if model.min_gpus <= 1:
                    for acc in avail_accs:
                        allocatable = acc.vram_mb - reserve_mb
                        if allocatable < quota.total_mb:
                            continue
                        match = eng.compatible_accelerator(
                            (acc,), quota.total_mb + reserve_mb, required_tier=required_tier, min_gpus=1
                        )
                        if match is None:
                            continue
                        _, tier, _ = match
                        evict_ids = (evict_map[id(acc)],) if id(acc) in evict_map else ()
                        residual = allocatable - quota.total_mb
                        key = (len(evict_ids), residual, 0 if n.is_local else 1, -n.free_ram_mb)
                        ranked.append((key, n, (acc,), tier, evict_ids))
                else:
                    if model.min_gpus > eng.max_gpus or len(avail_accs) < model.min_gpus:
                        continue
                    match = eng.compatible_accelerator(
                        avail_accs,
                        quota.total_mb + reserve_mb * model.min_gpus,
                        required_tier=required_tier,
                        min_gpus=model.min_gpus,
                    )
                    if match is None:
                        continue
                    lead_acc, tier, _ = match
                    same_vendor = [
                        a for a in avail_accs
                        if a.vendor == lead_acc.vendor
                        and eng.compatible_accelerator((a,), 0, required_tier=required_tier, min_gpus=1) is not None
                    ]
                    same_vendor.sort(key=lambda a: a.vram_mb)
                    picked = tuple(same_vendor[: model.min_gpus])
                    allocatable = sum(a.vram_mb for a in picked) - reserve_mb * len(picked)
                    if len(picked) < model.min_gpus or allocatable < quota.total_mb:
                        continue
                    evict_ids = tuple(sorted({evict_map[id(a)] for a in picked if id(a) in evict_map}))
                    residual = allocatable - quota.total_mb
                    key = (len(evict_ids), residual, 0 if n.is_local else 1, -n.free_ram_mb)
                    ranked.append((key, n, picked, tier, evict_ids))

            if not ranked:
                if not evict_idle:
                    reasons.append(f"no Best-Fit GPU available for {eng.engine_id} ({quota.total_mb} MiB quota)")
                continue

            ranked.sort(key=lambda item: item[0])
            _, best_n, picked_accs, tier, evict_ids = ranked[0]
            slot = EndpointSlot(
                slot_id=0,
                endpoint_id=endpoint_id,
                model_id=model.model_id,
                family=model.family,
                quota=quota,
                context_length=ctx_len,
            )
            lease = GpuHostLease(
                lease_id=f"lease-{uuid.uuid4().hex[:8]}",
                node_id=best_n.node_id,
                engine_id=eng.engine_id,
                boot_mode=eng.boot_mode,
                accelerators=picked_accs,
                system_reserve_mb=reserve_mb * len(picked_accs),
                max_slots=1 if len(picked_accs) > 1 else self.policy.default_max_slots_per_lease,
                exclusive=len(picked_accs) > 1,
                state="BOOTING",
                api_port=eng.api_port,
                slots=(slot,),
            )
            return LeaseAllocationPlan(
                action="boot_lease",
                node_id=best_n.node_id,
                engine_id=eng.engine_id,
                achieved_tier=tier,
                quota=quota,
                lease=lease,
                slot=slot,
                accelerators=picked_accs,
                evict_lease_ids=evict_ids,
                fallback_used=(eng.engine_id != primary_id),
                reason=f"best-fit new lease on {best_n.node_id} ({picked_accs[0].model}, residual {lease.free_allocatable_vram_mb} MiB)",
            )
        return None


