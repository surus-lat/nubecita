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
from .launch_builder import (
    ProxmoxTwoPassSpec,
    build_pve_iso_relpath,
    build_pve_two_pass_spec,
    build_qemu_kvm_cmd,
    validate_pve_iso_upload_dir,
)
from .probe import (
    SerialProbeResult,
    parse_asm_llm_os_output,
    parse_m0_serial_output,
)
from .resolver import (
    HFModelAdapter,
    ModelArtifactResolver,
    ModelScopeModelAdapter,
)

__all__ = [
    "AcceleratorRule",
    "AcceleratorSpec",
    "CapabilityTier",
    "ComputeLaunchSpec",
    "EngineCapability",
    "EngineRegistry",
    "FirmwareSpec",
    "HFModelAdapter",
    "ModelArtifactResolver",
    "ModelManifest",
    "ModelScopeModelAdapter",
    "ProbeSpec",
    "ProxmoxTwoPassSpec",
    "RuntimeNotEligible",
    "RuntimePlan",
    "RuntimePlanner",
    "SerialProbeResult",
    "WeightDeliverySpec",
    "build_pve_iso_relpath",
    "build_pve_two_pass_spec",
    "build_qemu_kvm_cmd",
    "default_engine_registry",
    "parse_asm_llm_os_output",
    "parse_m0_serial_output",
    "validate_pve_iso_upload_dir",
]
