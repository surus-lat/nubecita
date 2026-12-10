"""Contratos hardware-agnósticos y planificador declarativo de runtimes (RFC-019).

Módulo puro (stdlib-only, sin side effects de red ni DB) diseñado para mantener
separados:
  1) Origen y formato del modelo (`ModelManifest`: HF / ModelScope / OCI)
  2) Aceleradores físicos y firmware (`AcceleratorSpec`, `FirmwareSpec`)
  3) Capacidades declarativas por tier (`EngineCapability`: T0=consola/red, T1=inferencia)
  4) Estrategia de entrega de pesos (`WeightDeliverySpec`: ISO <=1GB, host-cache, nbd-http, oci)
  5) Contrato neutro + probing hacia hipervisores (`ComputeLaunchSpec`, `ProbeSpec`)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Literal, Optional, Protocol, runtime_checkable


Vendor = Literal["nvidia", "amd", "intel", "apple", "cpu"]
BootMode = Literal["uefi-baremetal", "multiboot-baremetal", "linux-vm", "oci-container"]
ArtifactFormat = Literal["gguf", "asmbin", "safetensors", "onnx"]
DeliveryStrategy = Literal["embedded-iso-block", "host-cache-block", "nbd-http-stream", "oci-volume", "http-put"]
CapabilityTier = Literal["T0", "T1"]   # T0=UEFI/red/selftests (M0), T1=inferencia + API (M1+M2)
ProbeKind = Literal["http", "serial_socket", "qmp"]


def _parse_cc(cc: str) -> tuple[int, ...]:
    parts: list[int] = []
    for tok in (cc or "").strip().split("."):
        digits = "".join(ch for ch in tok if ch.isdigit())
        if digits:
            parts.append(int(digits))
    return tuple(parts)


@dataclass(frozen=True)
class FirmwareSpec:
    """Identidad exacta de firmware/blobs validados (hallazgo field-test A5000)."""

    gsp_version: str = ""      # ej. "610.43.02"
    vbios_era: str = ""        # ej. "ga10x-ampere"
    blob_tag: str = ""         # ej. "open-gpu-kernel-modules-610.43.02"
    blob_crc32: str = ""       # ej. "0DEF2D78"
    blob_sha256: str = ""
    toolchain_pin: str = ""    # ej. "nasm<=2.15.05"
    nvrm_abi: str = ""         # ej. "590.48.01" para ioctls /dev/nvidia*


@dataclass(frozen=True)
class AcceleratorSpec:
    """Describe cualquier dispositivo de cómputo disponible en un nodo."""

    vendor: Vendor
    arch_family: str = ""      # ej. "ampere", "ada", "hopper", "blackwell", "rdna3", "cdna3", "xe"
    model: str = ""            # ej. "RTX A5000", "RTX 3090", "L40S", "RX 7900 XTX"
    compute_cap: str = ""      # ej. "8.6", "8.9", "gfx1100"
    vram_mb: int = 0
    pcie_addr: str = ""
    pcie_gen: int = 0
    firmware: FirmwareSpec = FirmwareSpec()

    def matches(self, rule: "AcceleratorRule") -> bool:
        if rule.vendor != self.vendor:
            return False
        if rule.arch_families and self.arch_family.lower() not in {
            a.lower() for a in rule.arch_families
        }:
            return False
        if rule.gpu_models and self.model.lower() not in {m.lower() for m in rule.gpu_models}:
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
        if rule.gsp_versions and self.firmware.gsp_version not in rule.gsp_versions:
            return False
        if rule.blob_crc32s and self.firmware.blob_crc32.upper() not in {
            c.upper() for c in rule.blob_crc32s
        }:
            return False
        if rule.nvrm_abis and self.firmware.nvrm_abi not in rule.nvrm_abis:
            return False
        return True


@dataclass(frozen=True)
class AcceleratorRule:
    """Regla declarativa de compatibilidad (arquitectura + firmware/blob exacto) y tier verificado."""

    vendor: Vendor
    arch_families: tuple[str, ...] = ()
    gpu_models: tuple[str, ...] = ()
    min_cc: str = ""
    max_cc: str = ""
    gsp_versions: tuple[str, ...] = ()
    blob_crc32s: tuple[str, ...] = ()
    nvrm_abis: tuple[str, ...] = ()
    verified_tier: CapabilityTier = "T1"
    note: str = ""


@dataclass(frozen=True)
class ModelManifest:
    """Metadata canónica resuelta desde Hugging Face, ModelScope u OCI."""

    source: Literal["hf", "ms", "oci"]
    model_id: str
    family: str                       # ej. "qwen3", "qwen3_5_moe", "llama"
    architecture: str = ""            # ej. "Qwen3ForCausalLM"
    artifact_format: ArtifactFormat = "gguf"
    quantization: str = ""            # ej. "Q4_K_M", "Q8_0", "FP16"
    artifact_url: str = ""
    sha256: str = ""
    size_bytes: int = 0
    estimated_vram_mb: int = 0
    context_length: int = 8192
    pipeline_tag: str = "text-generation"  # text-generation, image-text-to-text, image-to-text, feature-extraction, automatic-speech-recognition, text-to-image, text-to-speech
    requires_mmproj: bool = False
    gated: bool = False
    min_gpus: int = 1
    shm_mb: int = 0
    api_endpoint: str = "/v1/chat/completions"


@dataclass(frozen=True)
class ProbeSpec:
    """Superficie de liveness/readiness para el NodeDriver."""

    kind: ProbeKind = "http"
    target: str = "/v1/models"        # HTTP path o socket serial (ej. "serial0=socket")
    serial_commands: tuple[str, ...] = ()


@dataclass(frozen=True)
class EngineCapability:
    """Manifiesto declarativo de un runtime de inferencia registrable."""

    engine_id: str
    boot_mode: BootMode
    accelerator_rules: tuple[AcceleratorRule, ...]
    supported_formats: tuple[ArtifactFormat, ...]
    supported_families: tuple[str, ...] = ("*",)
    supported_quants: tuple[str, ...] = ("*",)
    max_verified_model_mb: int = 0    # 0 = sin límite; >0 restringe formato/entrega validada (ej. 1024 MB ISO)
    overhead_cpu: int = 2
    overhead_ram_mb: int = 2048
    overhead_os_disk_gb: int = 0
    nic_model: Literal["e1000", "virtio-net"] = "virtio-net"
    firmware: Literal["ovmf", "bios", "none"] = "none"
    machine_type: str = "q35"
    pci_rombar: Optional[int] = None  # 0 para VFIO cuando el engine lee VBIOS de BAR0
    efi_image_ref: str = ""
    toolchain_pin: str = ""
    api_port: int = 8080
    probe: ProbeSpec = ProbeSpec()
    preferred_delivery: DeliveryStrategy = "host-cache-block"
    priority: int = 50
    supported_pipelines: tuple[str, ...] = ("text-generation",)
    supports_mmproj: bool = False
    max_gpus: int = 1
    max_slots: int = 1

    def supports_model(self, model: ModelManifest) -> tuple[bool, str]:
        if model.pipeline_tag and "*" not in self.supported_pipelines and model.pipeline_tag not in self.supported_pipelines:
            return False, f"pipeline {model.pipeline_tag} no soportado por {self.engine_id}"
        if model.requires_mmproj and not self.supports_mmproj:
            return False, f"modelo multimodal (mmproj) no soportado por {self.engine_id}"
        if model.min_gpus > self.max_gpus:
            return False, f"requiere {model.min_gpus} GPUs; {self.engine_id} soporta max {self.max_gpus}"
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
        if self.max_verified_model_mb > 0 and model.size_bytes > self.max_verified_model_mb * 1024 * 1024:
            return (
                False,
                f"modelo {model.size_bytes // (1024 * 1024)} MB excede bloque verificado "
                f"{self.max_verified_model_mb} MB en {self.engine_id}",
            )
        return True, "ok"

    def compatible_accelerator(
        self,
        accelerators: Iterable[AcceleratorSpec],
        required_vram_mb: int,
        required_tier: CapabilityTier = "T1",
        min_gpus: int = 1,
    ) -> Optional[tuple[AcceleratorSpec, CapabilityTier, str]]:
        tier_rank = {"T0": 0, "T1": 1}
        acc_list = list(accelerators)
        if min_gpus <= 1:
            for acc in acc_list:
                if acc.vram_mb < required_vram_mb:
                    continue
                for rule in self.accelerator_rules:
                    if acc.matches(rule):
                        if tier_rank[rule.verified_tier] >= tier_rank[required_tier]:
                            return acc, rule.verified_tier, rule.note
            return None

        # Multi-GPU: agrupa aceleradores compatibles del mismo vendor en el nodo
        matched: list[tuple[AcceleratorSpec, CapabilityTier, str]] = []
        for acc in acc_list:
            if acc.vendor == "cpu":
                continue
            for rule in self.accelerator_rules:
                if acc.matches(rule) and tier_rank[rule.verified_tier] >= tier_rank[required_tier]:
                    matched.append((acc, rule.verified_tier, rule.note))
                    break
        if len(matched) < min_gpus or min_gpus > self.max_gpus:
            return None
        total_vram = sum(m[0].vram_mb for m in matched)
        if total_vram < required_vram_mb:
            return None
        lead_acc, lead_tier, lead_note = matched[0]
        return lead_acc, lead_tier, lead_note or f"multi-gpu x{len(matched)} ({total_vram} MiB VRAM total)" 


@dataclass(frozen=True)
class WeightDeliverySpec:
    """Cómo se exponen los pesos al guest sin acoplar al motor."""

    strategy: DeliveryStrategy
    uri: str
    sha256: str = ""
    readonly: bool = True
    pve_storage_subdir: str = ""      # ej. "template/iso" en Proxmox VE


@dataclass(frozen=True)
class ComputeLaunchSpec:
    """Contrato hardware- y driver-agnóstico entregado a `NodeDriver`."""

    boot_mode: BootMode
    firmware: Literal["ovmf", "bios", "none"]
    machine_type: str
    cpu: int
    ram_mb: int
    os_disk_gb: int
    nic_model: Literal["e1000", "virtio-net"]
    api_port: int
    probe: ProbeSpec
    pci_rombar: Optional[int] = None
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
    achieved_tier: CapabilityTier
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
        return sorted(
            self._engines.values(),
            key=lambda e: (-e.priority, e.overhead_os_disk_gb, e.overhead_ram_mb),
        )


def default_engine_registry() -> EngineRegistry:
    """Catálogo base calibrado con hallazgos empíricos de campo (2026-12-05).

    GA10x (ej. A5000 con GSP 610.43.02) está verificado hasta T0 (M0 UEFI + e1000
    + FWSEC-FRTS + GSP CRC32), con M1 BooterLoad aún en desarrollo upstream.
    Para requests de inferencia (`required_tier="T1"`), el planner degrada
    automáticamente a `vllm-container` o `llamacpp-microvm` en el mismo nodo.
    """
    return EngineRegistry(
        [
            EngineCapability(
                engine_id="llm-asm-uefi",
                boot_mode="uefi-baremetal",
                accelerator_rules=(
                    AcceleratorRule(
                        vendor="nvidia",
                        arch_families=("ampere",),
                        min_cc="8.6",
                        max_cc="8.6",
                        gsp_versions=("610.43.02",),
                        verified_tier="T0",
                        note="Field-test PVE A5000 (2026-12-05): M0+TUI+e1000 OK; M1 SEC2 BooterLoad falla",
                    ),
                ),
                supported_formats=("gguf", "asmbin"),
                supported_families=("qwen3", "qwen3_5_moe", "qwen3_6_moe"),
                supported_quants=("Q4_K_M", "Q8_0"),
                max_verified_model_mb=1024,
                overhead_cpu=2,
                overhead_ram_mb=1536,
                overhead_os_disk_gb=0,
                nic_model="e1000",
                firmware="ovmf",
                machine_type="q35",
                pci_rombar=0,
                efi_image_ref="llm-asm/00-engine/BOOTX64.EFI",
                toolchain_pin="nasm<=2.15.05",
                api_port=8080,
                probe=ProbeSpec(
                    kind="serial_socket",
                    target="serial0=socket",
                    serial_commands=("selftest", "gpu", "net"),
                ),
                preferred_delivery="embedded-iso-block",
                priority=100,
            ),
            EngineCapability(
                engine_id="gpumux-uefi",
                boot_mode="uefi-baremetal",
                accelerator_rules=(
                    AcceleratorRule(
                        vendor="nvidia",
                        arch_families=("ampere",),
                        min_cc="8.6",
                        max_cc="8.6",
                        verified_tier="T0",
                        note="gpu-mux Ring-0 M1/M3 verificado en OVMF TCG (BOOTX64_GPUMUX.EFI 173 KiB diskless, 8 slots GMMU 2 MiB, Bearer /admin/status + SHA-256 PUT weights); M4 RTX 3090 físico pendiente",
                    ),
                ),
                supported_formats=("asmbin", "gguf"),
                supported_families=("qwen3", "qwen3_5_moe", "qwen3_6_moe", "llama"),
                supported_quants=("Q8_0", "Q4_0", "Q4_K", "Q4_K_M"),
                max_verified_model_mb=0,
                overhead_cpu=2,
                overhead_ram_mb=2048,
                overhead_os_disk_gb=0,
                nic_model="e1000",
                firmware="ovmf",
                machine_type="q35",
                pci_rombar=0,
                efi_image_ref="gpu-mux/00-engine/BOOTX64_GPUMUX.EFI",
                toolchain_pin="nasm==2.15.05",
                api_port=8080,
                probe=ProbeSpec(
                    kind="http",
                    target="/health",
                    serial_commands=("help", "gpu", "net"),
                ),
                preferred_delivery="http-put",
                priority=95,
                supported_pipelines=("text-generation", "feature-extraction"),
                max_gpus=1,
                max_slots=8,
            ),
            EngineCapability(
                engine_id="llm-asm-linux-nvrm",
                boot_mode="linux-vm",
                accelerator_rules=(
                    AcceleratorRule(
                        vendor="nvidia",
                        arch_families=("ampere",),
                        min_cc="8.6",
                        max_cc="8.6",
                        nvrm_abis=("570.124.06",),
                        verified_tier="T0",
                        note="Field-test cluster.surus.lat (2026-12-08): 00-engine/bin/asm-llm-gpu usa ioctls /dev/nvidia* con ABI fija; 590.48.01 incompatible",
                    ),
                ),
                supported_formats=("asmbin",),
                supported_families=("qwen3", "qwen3_5_moe", "qwen3_6_moe"),
                supported_quants=("Q8_0", "Q4_0", "Q4_K"),
                overhead_cpu=2,
                overhead_ram_mb=2048,
                overhead_os_disk_gb=2,
                nic_model="virtio-net",
                firmware="bios",
                machine_type="q35",
                api_port=8080,
                probe=ProbeSpec(kind="http", target="/v1/models"),
                preferred_delivery="host-cache-block",
                priority=90,
            ),
            EngineCapability(
                engine_id="llm-asm-cpu-os",
                boot_mode="multiboot-baremetal",
                accelerator_rules=(
                    AcceleratorRule(
                        vendor="cpu",
                        verified_tier="T1",
                        note="Field-test proxmox.surus.lat EPYC 7352 KVM (2026-12-08): 02-baremetal-os 62KB ELF, 0 GB disco, Qwen3-0.6B Q8_0 boot 149.5ms, prefill 338.5 tok/s, decode 42.2 tok/s (16 vCPU)",
                    ),
                ),
                supported_formats=("asmbin",),
                supported_families=("qwen3",),
                supported_quants=("Q8_0", "Q4_0", "Q4_K"),
                max_verified_model_mb=2048,
                overhead_cpu=8,
                overhead_ram_mb=2048,
                overhead_os_disk_gb=0,
                nic_model="virtio-net",
                firmware="bios",
                machine_type="q35",
                efi_image_ref="llm-asm/02-baremetal-os/asm-llm-os.elf",
                toolchain_pin="nasm==2.15.05",
                api_port=8080,
                probe=ProbeSpec(
                    kind="serial_socket",
                    target="serial0=socket",
                    serial_commands=("help", "stats"),
                ),
                preferred_delivery="host-cache-block",
                priority=80,
            ),
            EngineCapability(
                engine_id="vllm-container",
                boot_mode="oci-container",
                accelerator_rules=(
                    AcceleratorRule(vendor="nvidia", min_cc="7.0", verified_tier="T1"),
                    AcceleratorRule(vendor="amd", arch_families=("rdna3", "cdna2", "cdna3"), verified_tier="T1"),
                ),
                supported_formats=("safetensors", "gguf"),
                supported_families=("*",),
                supported_quants=("*",),
                overhead_cpu=4,
                overhead_ram_mb=8192,
                overhead_os_disk_gb=20,
                nic_model="virtio-net",
                firmware="none",
                machine_type="q35",
                api_port=8000,
                probe=ProbeSpec(kind="http", target="/v1/models"),
                preferred_delivery="oci-volume",
                priority=60,
                supported_pipelines=("text-generation", "image-text-to-text", "feature-extraction"),
                supports_mmproj=True,
                max_gpus=8,
                max_slots=8,
            ),
            EngineCapability(
                engine_id="llamacpp-microvm",
                boot_mode="linux-vm",
                accelerator_rules=(
                    AcceleratorRule(vendor="nvidia", min_cc="6.1", verified_tier="T1"),
                    AcceleratorRule(vendor="amd", verified_tier="T1"),
                    AcceleratorRule(vendor="intel", verified_tier="T1"),
                    AcceleratorRule(vendor="cpu", verified_tier="T1"),
                ),
                supported_formats=("gguf",),
                supported_families=("*",),
                supported_quants=("*",),
                overhead_cpu=2,
                overhead_ram_mb=2048,
                overhead_os_disk_gb=4,
                nic_model="virtio-net",
                firmware="bios",
                machine_type="q35",
                api_port=8080,
                probe=ProbeSpec(kind="http", target="/v1/models"),
                preferred_delivery="host-cache-block",
                priority=40,
                supported_pipelines=("text-generation", "image-text-to-text", "feature-extraction"),
                supports_mmproj=True,
                max_gpus=4,
                max_slots=8,
            ),
            EngineCapability(
                engine_id="diffusers-container",
                boot_mode="oci-container",
                accelerator_rules=(
                    AcceleratorRule(vendor="nvidia", min_cc="7.5", verified_tier="T1"),
                    AcceleratorRule(vendor="amd", arch_families=("rdna3", "cdna3"), verified_tier="T1"),
                ),
                supported_formats=("safetensors",),
                supported_families=("*",),
                supported_quants=("*",),
                overhead_cpu=4,
                overhead_ram_mb=16384,
                overhead_os_disk_gb=35,
                nic_model="virtio-net",
                firmware="none",
                machine_type="q35",
                api_port=8000,
                probe=ProbeSpec(kind="http", target="/v1/models"),
                preferred_delivery="oci-volume",
                priority=50,
                supported_pipelines=("text-to-image",),
                supports_mmproj=False,
                max_gpus=4,
                max_slots=2,
            ),
            EngineCapability(
                engine_id="audio-onnx-container",
                boot_mode="oci-container",
                accelerator_rules=(
                    AcceleratorRule(vendor="nvidia", min_cc="7.0", verified_tier="T1"),
                    AcceleratorRule(vendor="cpu", verified_tier="T1"),
                ),
                supported_formats=("safetensors", "onnx"),
                supported_families=("*",),
                supported_quants=("*",),
                overhead_cpu=2,
                overhead_ram_mb=4096,
                overhead_os_disk_gb=10,
                nic_model="virtio-net",
                firmware="none",
                machine_type="q35",
                api_port=8000,
                probe=ProbeSpec(kind="http", target="/health"),
                preferred_delivery="oci-volume",
                priority=45,
                supported_pipelines=("automatic-speech-recognition", "text-to-speech", "image-to-text", "feature-extraction"),
                supports_mmproj=True,
                max_gpus=2,
                max_slots=4,
            ),
        ]
    )


class RuntimePlanner:
    """Selecciona el mejor par (EngineCapability, NodeRuntimeView) por capacidades y tier."""

    def __init__(self, registry: Optional[EngineRegistry] = None):
        self.registry = registry or default_engine_registry()

    def select(
        self,
        model: ModelManifest,
        nodes: Iterable[NodeRuntimeView],
        requested_engine: str = "auto",
        required_tier: CapabilityTier = "T1",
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

            eligible_nodes: list[tuple[tuple[int, int, int], NodeRuntimeView, AcceleratorSpec, CapabilityTier, str]] = []
            saw_lower_tier = False
            for n in node_list:
                if not n.online or n.owner_active:
                    continue
                if eng.boot_mode not in n.supported_boot_modes:
                    continue
                if n.free_cpu < eng.overhead_cpu or n.free_ram_mb < eng.overhead_ram_mb:
                    continue
                if n.free_disk_gb < eng.overhead_os_disk_gb:
                    continue
                match = eng.compatible_accelerator(
                    n.accelerators,
                    model.estimated_vram_mb,
                    required_tier=required_tier,
                    min_gpus=model.min_gpus,
                )
                if match is None:
                    if required_tier == "T1" and eng.compatible_accelerator(
                        n.accelerators, model.estimated_vram_mb, required_tier="T0", min_gpus=model.min_gpus
                    ) is not None:
                        saw_lower_tier = True
                    continue
                acc, tier, note = match
                score = (1 if n.is_local else 0, acc.vram_mb - model.estimated_vram_mb, n.free_ram_mb)
                eligible_nodes.append((score, n, acc, tier, note))

            if not eligible_nodes:
                if saw_lower_tier:
                    reasons.append(
                        f"{eng.engine_id} solo alcanza tier T0 (consola/red) para el hardware/firmware actual; se requiere {required_tier}"
                    )
                else:
                    reasons.append(f"sin nodo online compatible para {eng.engine_id} ({required_tier})")
                continue

            eligible_nodes.sort(key=lambda item: item[0], reverse=True)
            _, best_node, best_acc, achieved_tier, note = eligible_nodes[0]

            delivery_strategy: DeliveryStrategy = (
                eng.preferred_delivery
                if eng.preferred_delivery in best_node.supported_deliveries
                else ("host-cache-block" if "host-cache-block" in best_node.supported_deliveries else "oci-volume")
            )
            delivery = WeightDeliverySpec(
                strategy=delivery_strategy,
                uri=model.artifact_url or f"{model.source}:{model.model_id}",
                sha256=model.sha256,
                readonly=(delivery_strategy != "http-put"),
                pve_storage_subdir="template/iso" if delivery_strategy == "embedded-iso-block" else "",
            )
            launch = ComputeLaunchSpec(
                boot_mode=eng.boot_mode,
                firmware=eng.firmware,
                machine_type=eng.machine_type,
                cpu=eng.overhead_cpu,
                ram_mb=eng.overhead_ram_mb,
                os_disk_gb=eng.overhead_os_disk_gb,
                nic_model=eng.nic_model,
                api_port=eng.api_port,
                probe=eng.probe,
                pci_rombar=eng.pci_rombar,
                efi_image_ref=eng.efi_image_ref,
                readonly_blocks=() if delivery_strategy == "http-put" else (delivery,),
                passthrough_pci=(best_acc.pcie_addr,) if best_acc.pcie_addr else (),
                expose_ports=(eng.api_port,),
            )
            fallback_used = requested_engine == "auto" and eng.engine_id != primary_id
            reason = (
                "; ".join(reasons)
                if fallback_used
                else (note or f"match {eng.engine_id} ({achieved_tier}) en {best_node.node_id}")
            )
            return RuntimePlan(
                engine_id=eng.engine_id,
                node_id=best_node.node_id,
                achieved_tier=achieved_tier,
                accelerator=best_acc,
                weight_delivery=delivery,
                launch_spec=launch,
                fallback_used=fallback_used,
                reason=reason,
            )

        raise RuntimeNotEligible(reasons or ["sin nodos online disponibles"])
