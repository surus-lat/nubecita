"""Constructores de payloads para hipervisores desde `RuntimePlan` (PR-19C).

Encapsula los pitfalls reales descubiertos en campo (Proxmox VE + QEMU/KVM):
  - PVE exige dos pasadas (POST /qemu + POST /qemu/{vmid}/config) para aplicar
    bios=ovmf, machine=q35, hostpci0 (rombar=0,pcie=1) y serial0=socket.
  - PVE solo indexa ISOs bajo <storage>/template/iso/ (nunca <storage>/iso/).
  - Bare-metal CPU (llm-asm-cpu-os) arranca con 0 GB de disco via -kernel/-initrd
    o ISO El Torito bajo KVM.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .contracts import ComputeLaunchSpec, RuntimePlan


@dataclass(frozen=True)
class ProxmoxTwoPassSpec:
    """Payload dividido en 2 pasadas para ProxmoxDriver."""

    vmid: int
    iso_storage_relpath: str
    create_payload: dict[str, Any]
    config_payload: dict[str, Any]


def build_pve_iso_relpath(storage: str, iso_filename: str) -> str:
    clean = iso_filename.strip().lstrip("/")
    if not clean.endswith(".iso"):
        raise ValueError(f"el artefacto de entrega PVE debe ser .iso: {iso_filename}")
    return f"{storage}:iso/{clean}"


def validate_pve_iso_upload_dir(subdir: str) -> None:
    if subdir != "template/iso":
        raise ValueError(
            f"PVE requiere subir ISOs en <storage>/template/iso/ (recibido: {subdir!r})"
        )


def build_pve_two_pass_spec(
    plan: RuntimePlan,
    vmid: int,
    name: str,
    storage: str = "local",
    mapping_id: str = "",
    iso_filename: str = "",
    bridge: str = "vmbr0",
) -> ProxmoxTwoPassSpec:
    """Traduce un `RuntimePlan` bare-metal/VM a las 2 llamadas PVE requeridas."""
    spec: ComputeLaunchSpec = plan.launch_spec
    if spec.boot_mode == "oci-container":
        raise ValueError("build_pve_two_pass_spec no aplica a boot_mode=oci-container")

    iso_vol = ""
    if iso_filename:
        if plan.weight_delivery.pve_storage_subdir:
            validate_pve_iso_upload_dir(plan.weight_delivery.pve_storage_subdir)
        iso_vol = build_pve_iso_relpath(storage, iso_filename)

    create_payload: dict[str, Any] = {
        "vmid": str(vmid),
        "name": name[:15],
        "cores": str(spec.cpu),
        "memory": str(spec.ram_mb),
        "scsihw": "virtio-scsi-single",
        "net0": f"{spec.nic_model},bridge={bridge}",
    }

    config_payload: dict[str, Any] = {
        "machine": spec.machine_type,
        "cpu": "host",
        "vga": "std" if spec.firmware == "ovmf" else "none",
        "serial0": spec.probe.target if spec.probe.kind == "serial_socket" else "socket",
    }
    if spec.firmware == "ovmf":
        config_payload["bios"] = "ovmf"
        config_payload["efidisk0"] = f"{storage}:1,efitype=4m,pre-enrolled-keys=0"
    elif spec.firmware == "bios":
        config_payload["bios"] = "seabios"

    if iso_vol:
        config_payload["ide2"] = f"{iso_vol},media=cdrom"
        config_payload["boot"] = "order=ide2"

    if mapping_id:
        rombar = 0 if spec.pci_rombar is None else spec.pci_rombar
        config_payload["hostpci0"] = f"mapping={mapping_id},rombar={rombar},pcie=1"

    return ProxmoxTwoPassSpec(
        vmid=vmid,
        iso_storage_relpath=iso_vol,
        create_payload=create_payload,
        config_payload=config_payload,
    )


def build_qemu_kvm_cmd(
    plan: RuntimePlan,
    *,
    kernel_path: str = "",
    initrd_path: str = "",
    iso_path: str = "",
    ovmf_code_path: str = "/usr/share/OVMF/OVMF_CODE.fd",
    prompt: str = "",
    max_tokens: int = 64,
    shutdown: bool = True,
    accel: str = "kvm",
    serial_stdio: bool = True,
) -> list[str]:
    """Genera linea de comando `qemu-system-x86_64` para pruebas locales o AgentDriver."""
    spec = plan.launch_spec
    cmd = ["qemu-system-x86_64"]
    if accel == "kvm":
        cmd += ["-enable-kvm", "-cpu", "host"]
    else:
        cmd += ["-accel", "tcg,thread=multi", "-cpu", "max"]

    cmd += ["-machine", spec.machine_type, "-m", f"{spec.ram_mb}M", "-smp", str(spec.cpu)]

    if kernel_path:
        cmd += ["-kernel", kernel_path]
        if initrd_path:
            cmd += ["-initrd", initrd_path]
        if prompt:
            sd = "1" if shutdown else "0"
            cmd += ["-append", f"prompt=\"{prompt}\" max_tokens={max_tokens} think=0 shutdown={sd}"]
    elif iso_path:
        if spec.firmware == "ovmf":
            cmd += ["-drive", f"if=pflash,format=raw,readonly=on,file={ovmf_code_path}"]
        cmd += ["-cdrom", iso_path, "-boot", "d"]

    if serial_stdio:
        cmd += ["-display", "none", "-no-reboot", "-serial", "stdio", "-monitor", "none"]
    return cmd
