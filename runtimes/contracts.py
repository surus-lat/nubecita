"""Contratos hardware-agnósticos y planificador declarativo de runtimes (RFC-019).

Módulo puro (stdlib-only, sin side effects de red ni DB) diseñado para mantener
separados:
  1) Origen y formato del modelo (`ModelManifest`: HF / ModelScope / OCI)
  2) Aceleradores físicos heterogéneos (`AcceleratorSpec`: NVIDIA / AMD / Intel / CPU)
  3) Capacidades declarativas de motores (`EngineCapability`: llm-asm-uefi, vllm, etc.)
  4) Estrategia de entrega de pesos (`WeightDeliverySpec`: host-cache, nbd-http, oci)
  5) Contrato neutro hacia hipervisores (`ComputeLaunchSpec` -> NodeDriver)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Literal, Optional, Protocol, runtime_checkable


Vendor = Literal["nvidia", "amd", "intel", "apple", "cpu"]
BootMode = Literal["uefi-baremetal", "linux-vm", "oci-container"]
ArtifactFormat = Literal["gguf", "safetensors", "onnx"]
DeliveryStrategy = Literal["host-cache-block", "nbd-http-stream", "oci-volume"]


def _parse_cc(cc: str) -> tuple[int, ...]:
    parts: list[int] = []
    for tok in (cc or "").strip().split("."):
        digits = "".join(ch for ch in tok if ch.isdigit())
        if digits:
            parts.append(int(digits))
    return tuple(parts)


@dataclass(frozen=True)
class AcceleratorSpec:
    """Describe cualquier dispositivo de cómputo disponible en un nodo."""

    vendor: Vendor
    arch_family: str = ""      # ej. "ampere", "ada", "hopper", "blackwell", "rdna3", "cdna3", "xe"
    model: str = ""            # ej. "RTX 3090", "L40S", "MI300X", "RX 7900 XTX"
    compute_cap: str = ""      # ej. "8.6", "8.9", "gfx1100"
    vram_mb: int = 0
    pcie_addr: str = ""
    pcie_gen: int = 0

    def matches(self, rule: "AcceleratorRule") -> bool:
        if rule.vendor != self.vendor:
            return False
        if rule.arch_families and self.arch_family.lower() not in {
            a.lower() for a in rule.arch_families
        }:
            return False
        if rule.min_cc:
            cur = _parse_cc(self.compute_cap)
            req = _parse_cc(rule.min_cc)
            if not cur or cur < req:
                return False
        if rule.max_cc:
            cur = _parse_cc(self.compute_cap)
            cap = _parse_cc(rule.max_cc)
            if not cur or cur > cap:
                return False
        return True


@dataclass(frozen=True)
class AcceleratorRule:
    """Regla declarativa de compatibilidad de un motor con un tipo de acelerador."""

    vendor: Vendor
    arch_families: tuple[str, ...] = ()
    min_cc: str = ""
    max_cc: str = ""


@dataclass(frozen=True)
class ModelManifest:
    """Metadata canónica resuelta desde Hugging Face, ModelScope u OCI."""

    source: Literal["hf", "ms", "oci"]
    model_id: str
    family: str                       # ej. "qwen3", "qwen3_5_moe", "llama"
    architecture: str = ""            # ej. "Qwen3_5MoeForConditionalGeneration"
    artifact_format: ArtifactFormat = "gguf"
    quantization: str = ""            # ej. "Q4_K_M", "Q8_0", "FP16"
    artifact_url: str = ""
    sha256: str = ""
    size_bytes: int = 0
    estimated_vram_mb: int = 0
    context_length: int = 8192


@dataclass(frozen=True)
class EngineCapability:
    """Manifiesto declarativo de un runtime de inferencia registrable."""

    engine_id: str
    boot_mode: BootMode
    accelerator_rules: tuple[AcceleratorRule, ...]
    supported_formats: tuple[ArtifactFormat, ...]
    supported_families: tuple[str, ...] = ("*",)     # ("*",) = cualquier arquitectura
    supported_quants: tuple[str, ...] = ("*",)
    overhead_cpu: int = 2
    overhead_ram_mb: int = 2048
    overhead_os_disk_gb: int = 0
    nic_model: Literal["e1000", "virtio-net"] = "virtio-net"
    firmware: Literal["ovmf", "bios", "none"] = "none"
    efi_image_ref: str = ""
    api_port: int = 8080
    preferred_delivery: DeliveryStrategy = "host-cache-block"
    priority: int = 50                               # mayor = preferido en modo "auto"

    def supports_model(self, model: ModelManifest) -> tuple[bool, str]:
        if model.artifact_format not in self.supported_formats:
            return False, f"formato {model.artifact_format} no soportado por {self.engine_id}"
        if "*" not in self.supported_families and model.family.lower() not in {
            f.lower() for f in self.supported_families
        }:
            return False, f"familia {model.family} no soportada por {self.engine_id}"
        if (
            model.quantization
            and "*" not in self.supported_quants
            and model.quantization.upper() not in {q.upper() for q in self.supported_quants}
        ):
            return False, f"cuantizacion {model.quantization} no soportada por {self.engine_id}"
        return True, "ok"

    def compatible_accelerator(
        self, accelerators: Iterable[AcceleratorSpec], required_vram_mb: int
    ) -> Optional[AcceleratorSpec]:
        for acc in accelerators:
            if acc.vram_mb < required_vram_mb:
                continue
            if any(acc.matches(r) for r in self.accelerator_rules):
                return acc
        return None


@dataclass(frozen=True)
class WeightDeliverySpec:
    """Cómo se exponen los pesos al guest sin acoplar al motor."""

    strategy: DeliveryStrategy
    uri: str
    sha256: str = ""
    readonly: bool = True


@dataclass(frozen=True)
class ComputeLaunchSpec:
    """Contrato hardware- y driver-agnóstico entregado a `NodeDriver`."""

    boot_mode: BootMode
    firmware: Literal["ovmf", "bios", "none"]
    cpu: int
    ram_mb: int
    os_disk_gb: int
    nic_model: Literal["e1000", "virtio-net"]
    api_port: int
    efi_image_ref: str = ""
    readonly_blocks: tuple[WeightDeliverySpec, ...] = ()
    passthrough_pci: tuple[str, ...] = ()
    expose_ports: tuple[int, ...] = (8080,)


@dataclass(frozen=True)
class NodeRuntimeView:
    """Vista mínima de un nodo del scheduler para planificar endpoints."""

    node_id: str
    online: bool
    free_cpu: int
    free_ram_mb: int
    free_disk_gb: int
    accelerators: tuple[AcceleratorSpec, ...] = ()
    supported_boot_modes: frozenset[BootMode] = frozenset({"linux-vm", "oci-container"})
    supported_deliveries: frozenset[DeliveryStrategy] = frozenset({"host-cache-block", "oci-volume"})
    owner_active: bool = False
    is_local: bool = True


@dataclass(frozen=True)
class RuntimePlan:
    """Decisión auditable emitida por `RuntimePlanner`."""

    engine_id: str
    node_id: str
    accelerator: AcceleratorSpec
    weight_delivery: WeightDeliverySpec
    launch_spec: ComputeLaunchSpec
    fallback_used: bool
    reason: str


class RuntimeNotEligible(Exception):
    """Ningún par (motor, nodo) satisface los requisitos del modelo."""

    def __init__(self, reasons: list[str]):
        self.reasons = reasons
        super().__init__("; ".join(reasons) or "sin runtime compatible")


@runtime_checkable
class ModelSourceAdapter(Protocol):
    """Interfaz pluggable para resolver repositorios externos (HF, ModelScope, OCI)."""

    source_name: str

    async def resolve(self, model_ref: str, preferred_quant: str = "") -> ModelManifest:
        ...


class EngineRegistry:
    """Registro extensible de motores de inferencia declarativos."""

    def __init__(self, engines: Iterable[EngineCapability] = ()):
        self._engines: dict[str, EngineCapability] = {}
        for eng in engines:
            self.register(eng)

    def register(self, engine: EngineCapability) -> None:
        self._engines[engine.engine_id] = engine

    def get(self, engine_id: str) -> Optional[EngineCapability]:
        return self._engines.get(engine_id)

    def ordered(self, preferred_engine_id: str = "auto") -> list[EngineCapability]:
        if preferred_engine_id and preferred_engine_id != "auto":
            eng = self._engines.get(preferred_engine_id)
            return [eng] if eng else []
        return sorted(self._engines.values(), key=lambda e: (-e.priority, e.overhead_os_disk_gb, e.overhead_ram_mb))


def default_engine_registry() -> EngineRegistry:
    """Catálogo base extensible: agregar hardware/motores = sumar un EngineCapability."""
    return EngineRegistry(
        [
            EngineCapability(
                engine_id="llm-asm-uefi",
                boot_mode="uefi-baremetal",
                accelerator_rules=(
                    AcceleratorRule(vendor="nvidia", arch_families=("ampere",), min_cc="8.6", max_cc="8.6"),
                ),
                supported_formats=("gguf",),
                supported_families=("qwen3", "qwen3_5_moe", "qwen3_6_moe"),
                supported_quants=("Q4_K_M", "Q8_0"),
                overhead_cpu=2,
                overhead_ram_mb=1536,
                overhead_os_disk_gb=0,
                nic_model="e1000",
                firmware="ovmf",
                efi_image_ref="llm-asm/00-engine/BOOTX64.EFI",
                api_port=8080,
                preferred_delivery="host-cache-block",
                priority=100,
            ),
            EngineCapability(
                engine_id="vllm-container",
                boot_mode="oci-container",
                accelerator_rules=(
                    AcceleratorRule(vendor="nvidia", min_cc="7.0"),
                    AcceleratorRule(vendor="amd", arch_families=("rdna3", "cdna2", "cdna3")),
                ),
                supported_formats=("safetensors", "gguf"),
                supported_families=("*",),
                supported_quants=("*",),
                overhead_cpu=4,
                overhead_ram_mb=8192,
                overhead_os_disk_gb=20,
                nic_model="virtio-net",
                firmware="none",
                api_port=8000,
                preferred_delivery="oci-volume",
                priority=60,
            ),
            EngineCapability(
                engine_id="llamacpp-microvm",
                boot_mode="linux-vm",
                accelerator_rules=(
                    AcceleratorRule(vendor="nvidia", min_cc="6.1"),
                    AcceleratorRule(vendor="amd"),
                    AcceleratorRule(vendor="intel"),
                    AcceleratorRule(vendor="cpu"),
                ),
                supported_formats=("gguf",),
                supported_families=("*",),
                supported_quants=("*",),
                overhead_cpu=2,
                overhead_ram_mb=2048,
                overhead_os_disk_gb=4,
                nic_model="virtio-net",
                firmware="bios",
                api_port=8080,
                preferred_delivery="host-cache-block",
                priority=40,
            ),
        ]
    )


class RuntimePlanner:
    """Selecciona el mejor par (EngineCapability, NodeRuntimeView) sin lógica acoplada a hardware."""

    def __init__(self, registry: Optional[EngineRegistry] = None):
        self.registry = registry or default_engine_registry()

    def select(
        self,
        model: ModelManifest,
        nodes: Iterable[NodeRuntimeView],
        requested_engine: str = "auto",
    ) -> RuntimePlan:
        candidates = self.registry.ordered(requested_engine)
        if not candidates:
            raise RuntimeNotEligible([f"runtime desconocido: {requested_engine}"])

        reasons: list[str] = []
        primary_id = candidates[0].engine_id
        node_list = list(nodes)

        for eng in candidates:
            ok_model, model_reason = eng.supports_model(model)
            if not ok_model:
                reasons.append(model_reason)
                continue

            eligible_nodes: list[tuple[tuple[int, int, int], NodeRuntimeView, AcceleratorSpec]] = []
            for n in node_list:
                if not n.online or n.owner_active:
                    continue
                if eng.boot_mode not in n.supported_boot_modes:
                    continue
                if n.free_cpu < eng.overhead_cpu or n.free_ram_mb < eng.overhead_ram_mb:
                    continue
                if n.free_disk_gb < eng.overhead_os_disk_gb:
                    continue
                acc = eng.compatible_accelerator(n.accelerators, model.estimated_vram_mb)
                if acc is None:
                    continue
                score = (1 if n.is_local else 0, acc.vram_mb - model.estimated_vram_mb, n.free_ram_mb)
                eligible_nodes.append((score, n, acc))

            if not eligible_nodes:
                reasons.append(f"sin nodo online compatible para {eng.engine_id}")
                continue

            eligible_nodes.sort(key=lambda item: item[0], reverse=True)
            _, best_node, best_acc = eligible_nodes[0]

            delivery_strategy: DeliveryStrategy = (
                eng.preferred_delivery
                if eng.preferred_delivery in best_node.supported_deliveries
                else ("nbd-http-stream" if "nbd-http-stream" in best_node.supported_deliveries else "host-cache-block")
            )
            delivery = WeightDeliverySpec(
                strategy=delivery_strategy,
                uri=model.artifact_url or f"{model.source}:{model.model_id}",
                sha256=model.sha256,
                readonly=True,
            )
            launch = ComputeLaunchSpec(
                boot_mode=eng.boot_mode,
                firmware=eng.firmware,
                cpu=eng.overhead_cpu,
                ram_mb=eng.overhead_ram_mb,
                os_disk_gb=eng.overhead_os_disk_gb,
                nic_model=eng.nic_model,
                api_port=eng.api_port,
                efi_image_ref=eng.efi_image_ref,
                readonly_blocks=(delivery,),
                passthrough_pci=(best_acc.pcie_addr,) if best_acc.pcie_addr else (),
                expose_ports=(eng.api_port,),
            )
            fallback_used = requested_engine == "auto" and eng.engine_id != primary_id
            reason = (
                "; ".join(reasons)
                if fallback_used
                else f"match óptimo {eng.engine_id} en {best_node.node_id} ({best_acc.vendor}/{best_acc.arch_family})"
            )
            return RuntimePlan(
                engine_id=eng.engine_id,
                node_id=best_node.node_id,
                accelerator=best_acc,
                weight_delivery=delivery,
                launch_spec=launch,
                fallback_used=fallback_used,
                reason=reason,
            )

        raise RuntimeNotEligible(reasons or ["sin nodos online disponibles"])
