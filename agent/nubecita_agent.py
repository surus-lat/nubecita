#!/usr/bin/env python3
"""nubecita-agent: agente para sumar máquinas dedicadas o compartidas a nubecita.

Uso:
    nubecita-agent preflight
    nubecita-agent setup-gpu [--apply] [--json]
    nubecita-agent enroll --server URL --token TOKEN [--class dedicated|shared] [--schedule 9-18]
    nubecita-agent run [--server URL] [--runtime auto|qemu|fake] [--no-tunnel]
    nubecita-agent pause-now     # flag manual para indicar dueño activo
    nubecita-agent resume-now    # borrar el flag manual

El agente se comunica SOLO hacia afuera (pull + túnel saliente WSS). No expone ningún puerto.
"""
import argparse
import base64
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import tempfile
import sys
import threading
import time
import urllib.parse
from urllib.request import Request as _URLRequest, urlopen as _urlopen
from pathlib import Path
from typing import Optional, Protocol, Dict, Any, Tuple

# User-Agent por defecto: Cloudflare bloquea (403/1010) a Python-urllib
AGENT_USER_AGENT = "nubecita-agent/1.0"

# Config dir para credenciales
CONFIG_DIR = Path(os.environ.get("NUBECITA_CONFIG_DIR", "~/.config/nubecita-agent")).expanduser()
CONFIG_FILE = CONFIG_DIR / "config.json"

# Intervalo de heartbeat (segundos)
HEARTBEAT_INTERVAL = int(os.environ.get("NUBECITA_HEARTBEAT_INTERVAL", "30"))
# Timeout de poll (segundos)
POLL_TIMEOUT = int(os.environ.get("NUBECITA_POLL_TIMEOUT", "25"))
# Base VMID para calcular puertos locales SSH
VM_SSH_BASE_PORT = 2200
VM_ID_BASE = 6100


# ═══════════════════════════════════════════════════════════════════════════
# Preflight & Hardware Discovery (stdlib only)
# ═══════════════════════════════════════════════════════════════════════════

def _detect_cpu_count() -> int:
    return os.cpu_count() or 1


def _detect_ram_mb() -> int:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return max(256, int(line.split()[1]) // 1024)
    except Exception:
        pass
    if platform.system().lower() == "darwin":
        try:
            out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=3).strip()
            return max(256, int(out) // (1024 * 1024))
        except Exception:
            pass
    return 1024


def _detect_ram_free_mb() -> int:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return max(128, int(line.split()[1]) // 1024)
    except Exception:
        pass
    return _detect_ram_mb()


def _detect_disk_free_gb(path: Optional[Path] = None) -> int:
    target = path or Path(os.environ.get("NUBECITA_VM_DIR", "/var/lib/nubecita/vms"))
    probe = target
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        return max(1, int(usage.free // (1024 ** 3)))
    except Exception:
        return 10


NUBECITA_SYSFS_ROOT = Path(os.environ.get("NUBECITA_SYSFS_ROOT", "/sys"))

# Modelos que aparecen en hardware viejo donde lspci no siempre está instalado.
_PCI_MODEL_FALLBACK = {
    "10de:0de3": "GeForce GT 635M",
}


def _normalize_pci_addr(addr: str) -> str:
    """Normaliza `00000000:01:00.0` / `01:00.0` a `0000:01:00.0`."""
    m = re.match(
        r"^(?:([0-9a-fA-F]+):)?([0-9a-fA-F]{2}):([0-9a-fA-F]{2})\.([0-7])$",
        str(addr or "").strip(),
    )
    if not m:
        return str(addr or "").strip().lower()
    domain, bus, slot, func = m.groups()
    if not domain:
        domain = "0000"
    elif len(domain) > 4:
        domain = domain[-4:]
    else:
        domain = domain.zfill(4)
    return f"{domain.lower()}:{bus.lower()}:{slot.lower()}.{func}"


def _read_sysfs_value(path: Path, default: str = "") -> str:
    try:
        return path.read_text().strip()
    except Exception:
        return default


def _lspci_gpu_model(addr: str) -> str:
    """Obtiene el nombre comercial desde lspci, si está disponible."""
    lspci = shutil.which("lspci")
    if not lspci:
        return ""
    try:
        out = subprocess.check_output(
            [lspci, "-nn", "-D", "-s", addr],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    except Exception:
        return ""
    # No confundir la clase PCI ni el vendor:device con el modelo.
    for candidate in re.findall(r"\[([^\]]+)\]", out):
        if re.fullmatch(r"[0-9a-fA-F]{4}", candidate):
            continue
        if re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{4}", candidate):
            continue
        return candidate.strip()
    m = re.search(r"NVIDIA Corporation\s+(.+)", out)
    if m:
        return re.sub(r"\s*\[[0-9a-fA-F:]+\].*$", "", m.group(1)).strip()
    m = re.search(
        r"^\S+\s+[^:]+:\s*(.+?)\s*\[[0-9a-fA-F]{4}:[0-9a-fA-F]{4}\](?:\s|$)",
        out,
    )
    return m.group(1).strip() if m else ""


def _pci_driver_name(dev_path: Path) -> str:
    try:
        return os.path.basename(os.readlink(dev_path / "driver"))
    except Exception:
        return ""


def _iommu_group(dev_path: Path) -> str:
    try:
        return os.path.basename(os.readlink(dev_path / "iommu_group"))
    except Exception:
        return ""


def _gpu_passthrough_state(addr: str, driver: str, group: str,
                           sysfs_root: Optional[Path] = None) -> tuple[bool, str]:
    """True sólo si QEMU/VFIO puede tomar la GPU completa.

    No alcanza con verla por PCI: la función de video y el audio hermano
    deben estar ligados a vfio-pci y pertenecer a un grupo IOMMU.
    """
    root = sysfs_root or NUBECITA_SYSFS_ROOT
    if not group:
        return False, "sin grupo IOMMU (activá VT-d/IOMMU en BIOS y kernel)"
    if driver != "vfio-pci":
        return False, f"driver del host: {driver or 'ninguno'} (falta vfio-pci)"
    group_devices = root / "kernel" / "iommu_groups" / group / "devices"
    try:
        members = list(group_devices.iterdir())
    except Exception:
        return False, "grupo IOMMU no accesible"
    for member in members:
        vendor = _read_sysfs_value(member / "vendor")
        pci_class = _read_sysfs_value(member / "class")
        if vendor == "0x10de" and _pci_driver_name(member) != "vfio-pci":
            return False, f"función {member.name} no está en vfio-pci"
    return True, ""


def _display_outputs_for_addr(addr: str,
                              sysfs_root: Optional[Path] = None) -> list[dict]:
    """Salidas DRM de una PCI, con estado de conector y uso actual."""
    root = sysfs_root or NUBECITA_SYSFS_ROOT
    drm = root / "class" / "drm"
    target = _normalize_pci_addr(addr)
    out = []
    seen = set()
    try:
        cards = list(drm.glob("card[0-9]*"))
    except Exception:
        return out
    for card in cards:
        try:
            card_dev = _normalize_pci_addr(Path(os.path.realpath(card / "device")).name)
        except Exception:
            continue
        if card_dev != target:
            continue
        connectors = list(card.glob(f"{card.name}-*"))
        connectors += list(drm.glob(f"{card.name}-*"))
        for conn in connectors:
            key = os.path.realpath(conn)
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "connector": conn.name,
                "status": _read_sysfs_value(conn / "status"),
                "enabled": _read_sysfs_value(conn / "enabled"),
            })
    return out


def _gpu_drives_active_display(addr: str, sysfs_root: Optional[Path] = None) -> bool:
    """True si la GPU maneja (o puede volver a manejar) una salida local.

    ``status`` puede variar por hotplug y ``enabled`` por DPMS. Cualquiera de
    las dos señales alcanza para no arriesgar una desconexión en caliente o un
    reboot sin video.
    """
    return any(
        o["status"] == "connected" or o["enabled"] == "enabled"
        for o in _display_outputs_for_addr(addr, sysfs_root)
    )


def _detect_gpus_sysfs(sysfs_root: Optional[Path] = None) -> list[dict]:
    """Detecta GPUs NVIDIA presentes en PCI aunque no haya nvidia-smi.

    Esto cubre drivers legacy, GPU ligada a nouveau/vfio-pci y hosts donde
    el operador sólo necesita passthrough. La GPU se anuncia con su estado
    real; el scheduler sólo la toma si `passthrough_ready=True`.
    """
    root = sysfs_root or NUBECITA_SYSFS_ROOT
    devices_dir = root / "bus" / "pci" / "devices"
    try:
        devices = sorted(devices_dir.iterdir())
    except Exception:
        return []
    gpus = []
    for dev in devices:
        vendor = _read_sysfs_value(dev / "vendor")
        pci_class = _read_sysfs_value(dev / "class")
        if vendor != "0x10de":
            continue
        try:
            if (int(pci_class, 16) >> 16) != 0x03:
                continue
        except ValueError:
            continue
        device_id = _read_sysfs_value(dev / "device", "0x0000").replace("0x", "")
        addr = _normalize_pci_addr(dev.name)
        model = _lspci_gpu_model(addr) or _PCI_MODEL_FALLBACK.get(
            f"10de:{device_id.lower()}", f"NVIDIA GPU {device_id.lower()}"
        )
        driver = _pci_driver_name(dev)
        group = _iommu_group(dev)
        ready, blocker = _gpu_passthrough_state(addr, driver, group, root)
        gpus.append({
            "index": str(len(gpus)),
            "model": model,
            "vram_mb": 0,
            "uuid": "",
            "addr": addr,
            "in_use_by": None,
            "source": "sysfs",
            "driver": driver,
            "iommu_group": group,
            "passthrough_ready": ready,
            "passthrough_blocker": blocker,
        })
    return gpus


def detect_gpus() -> list[dict]:
    """Detecta GPUs NVIDIA por nvidia-smi y, si no hay métricas, por sysfs.

    nvidia-smi enriquece la detección (VRAM/UUID/telemetría), pero no es un
    requisito: una GPU visible por PCI y preparada para VFIO también debe
    aparecer en el inventario de nubecita.
    """
    smi = shutil.which("nvidia-smi")
    gpus: list[dict] = []
    if smi:
        try:
            out = subprocess.check_output(
                [
                    smi,
                    "--query-gpu=index,name,memory.total,uuid,pci.bus_id",
                    "--format=csv,noheader,nounits",
                ],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            for line in out.splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) < 5:
                    continue
                idx, name, mem_mb, uuid, pci = parts[:5]
                try:
                    vram_mb = int(float(mem_mb))
                except ValueError:
                    vram_mb = 0
                gpus.append({
                    "index": idx,
                    "model": name,
                    "vram_mb": vram_mb,
                    "uuid": uuid,
                    "addr": _normalize_pci_addr(pci),
                    "in_use_by": None,
                    "source": "nvidia-smi",
                    # Nunca anunciar capacidad reclamable sólo porque
                    # nvidia-smi responde: hace falta probar VFIO.
                    "passthrough_ready": False,
                    "passthrough_blocker": "no se pudo verificar VFIO/IOMMU",
                })
        except Exception:
            gpus = []

    # Complementar/deduplicar con sysfs: cubre hosts sin driver NVIDIA,
    # GPUs ya ligadas a vfio-pci y equipos donde nvidia-smi está caído.
    sysfs_gpus = _detect_gpus_sysfs()
    known = {_normalize_pci_addr(g.get("addr", "")) for g in gpus}
    for g in sysfs_gpus:
        if g["addr"] in known:
            for existing in gpus:
                if _normalize_pci_addr(existing.get("addr", "")) == g["addr"]:
                    existing.update({
                        "driver": g["driver"],
                        "iommu_group": g["iommu_group"],
                        "passthrough_ready": g["passthrough_ready"],
                        "passthrough_blocker": g["passthrough_blocker"],
                    })
                    break
        else:
            gpus.append(g)
    return gpus


def collect_gpu_metrics() -> list[dict]:
    """Muestrea telemetría viva de GPUs vía nvidia-smi (DCGM-compatible)."""
    smi = shutil.which("nvidia-smi")
    if not smi:
        return []
    try:
        out = subprocess.check_output(
            [
                smi,
                "--query-gpu=index,pci.bus_id,name,utilization.gpu,memory.used,memory.total,temperature.gpu,compute_cap,pcie.link.gen.current,pcie.link.width.current",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except Exception:
        return []
    metrics = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 10:
            continue
        def _flt(v: str) -> float:
            try:
                return float(v)
            except ValueError:
                return 0.0
        metrics.append({
            "index": parts[0],
            "addr": parts[1],
            "model": parts[2],
            "util_pct": _flt(parts[3]),
            "mem_used_mb": _flt(parts[4]),
            "mem_total_mb": _flt(parts[5]),
            "temp_c": _flt(parts[6]),
            "compute_cap": parts[7],
            "pcie_gen": parts[8],
            "pcie_width": parts[9],
        })
    return metrics


def run_gpu_burn_in(run_stress: bool = False) -> dict:
    """Verifica salud térmica, link PCIe y compute capability al enrolar."""
    metrics = collect_gpu_metrics()
    pci_gpus = detect_gpus()
    if not metrics:
        return {
            "present": bool(pci_gpus),
            "gpu_pcie_ok": True,
            "gpu_burn_ok": True,
            "gpu_compute_cap": "",
            "gpus": pci_gpus,
            "telemetry": False,
        }
    caps = sorted({m["compute_cap"] for m in metrics if m.get("compute_cap")})
    min_cc = caps[0] if caps else ""
    thermal_ok = all(m["temp_c"] < 88.0 for m in metrics)
    pcie_ok = all(int(float(m.get("pcie_width") or 0)) >= 4 or m.get("pcie_width") in ("", "N/A") for m in metrics)
    burn_ok = thermal_ok and pcie_ok
    if run_stress and burn_ok:
        gburn = shutil.which("gpu-burn") or shutil.which("gpu_burn")
        if gburn:
            try:
                rc = subprocess.run([gburn, "5"], capture_output=True, timeout=20).returncode
                burn_ok = (rc == 0)
            except Exception:
                burn_ok = False
    return {
        "present": True,
        "gpu_compute_cap": min_cc,
        "gpu_pcie_ok": pcie_ok,
        "gpu_burn_ok": burn_ok,
        "gpus": metrics,
    }


def _find_iso_tool() -> Optional[str]:
    for tool in ("genisoimage", "mkisofs", "xorriso", "cloud-localds"):
        p = shutil.which(tool)
        if p:
            return tool
    return None


def run_preflight(vm_dir: Optional[str] = None, base_image: Optional[str] = None) -> dict:
    """Inspecciona capacidades reales del host antes de enrolar o correr VMs."""
    system = platform.system().lower()
    arch = platform.machine()
    cpu = _detect_cpu_count()
    ram_mb = _detect_ram_mb()
    vm_path = Path(vm_dir or os.environ.get("NUBECITA_VM_DIR", "/var/lib/nubecita/vms"))
    disk_gb = _detect_disk_free_gb(vm_path)
    img_path = Path(base_image or os.environ.get(
        "NUBECITA_BASE_IMAGE", "/var/lib/nubecita/images/ubuntu-24.04.qcow2"
    ))
    gpus = detect_gpus()
    gpu_check = run_gpu_burn_in(run_stress=os.environ.get("NUBECITA_GPU_BURN", "0") == "1")

    kvm_exists = os.path.exists("/dev/kvm")
    kvm_rw = kvm_exists and os.access("/dev/kvm", os.R_OK | os.W_OK)
    qemu_bin = shutil.which("qemu-system-x86_64") or shutil.which("qemu-system-aarch64")
    qemu_img = shutil.which("qemu-img")
    iso_tool = _find_iso_tool()

    checks = []
    if system == "linux":
        checks.append({
            "name": "kvm",
            "ok": kvm_rw,
            "detail": "/dev/kvm accesible" if kvm_rw else (
                "/dev/kvm existe sin permisos RW (agregá usuario al grupo kvm)"
                if kvm_exists else "/dev/kvm no disponible (virtualización anidada o BIOS)"
            ),
        })
        checks.append({
            "name": "qemu",
            "ok": bool(qemu_bin and qemu_img),
            "detail": f"{qemu_bin} + {qemu_img}" if (qemu_bin and qemu_img) else "falta qemu-system-x86_64 o qemu-img",
        })
        checks.append({
            "name": "cloud_init_iso",
            "ok": bool(iso_tool),
            "detail": iso_tool or "falta genisoimage / xorriso / cloud-localds",
        })
        checks.append({
            "name": "base_image",
            "ok": img_path.exists(),
            "detail": str(img_path) if img_path.exists() else f"no encontrada ({img_path})",
        })
        if gpus:
            ready_gpus = [g for g in gpus if g.get("passthrough_ready")]
            if ready_gpus:
                gpu_detail = ", ".join(
                    f"{g['model']} ({g['addr']}, vfio-pci)" for g in ready_gpus
                )
            else:
                gpu_detail = "; ".join(
                    f"{g['model']}: {g.get('passthrough_blocker', 'no lista')}" for g in gpus
                )
            checks.append({
                "name": "gpu_passthrough",
                "ok": bool(ready_gpus),
                "detail": gpu_detail,
            })
        runtime_detected = "kvm" if kvm_rw else "qemu-tcg"
        ready = bool(kvm_rw and qemu_bin and qemu_img and iso_tool)
    elif system == "darwin":
        limactl = shutil.which("limactl")
        checks.append({
            "name": "lima",
            "ok": bool(limactl),
            "detail": limactl or "instalar Lima (brew install lima)",
        })
        runtime_detected = "lima"
        ready = bool(limactl)
    elif system == "windows":
        runtime_detected = "hyperv"
        checks.append({"name": "hyperv", "ok": True, "detail": "requiere módulo Hyper-V habilitado"})
        ready = True
    else:
        runtime_detected = "unknown"
        ready = False

    return {
        "ok": ready,
        "os": system,
        "arch": arch,
        "cpu": cpu,
        "ram_mb": ram_mb,
        "disk_gb": disk_gb,
        "gpus": gpus,
        "runtime": runtime_detected,
        "checks": checks,
        "capabilities": {
            "kvm": kvm_rw,
            "qemu": bool(qemu_bin),
            "qemu_img": bool(qemu_img),
            "iso_tool": iso_tool or "",
            "base_image_present": img_path.exists(),
            "gpu_count": len(gpus),
            "gpu_compute_cap": gpu_check.get("gpu_compute_cap", ""),
            "gpu_pcie_ok": gpu_check.get("gpu_pcie_ok", True),
            "gpu_burn_ok": gpu_check.get("gpu_burn_ok", True),
            "gpu_passthrough_count": sum(1 for g in gpus if g.get("passthrough_ready")),
            "gpu_drivers": sorted({g.get("driver", "") for g in gpus if g.get("driver")}),
            "reverse_tunnel": True,
        },
    }


# ═══════════════════════════════════════════════════════════════════════════
# Runtime interface
# ═══════════════════════════════════════════════════════════════════════════

class Runtime(Protocol):
    """Interfaz para runtimes de VMs (KVM, Hyper-V, Lima, Fake)."""

    def create(self, vmid: int, spec: dict) -> dict:
        ...

    def start(self, vmid: int) -> dict:
        ...

    def stop(self, vmid: int) -> dict:
        ...

    def delete(self, vmid: int) -> dict:
        ...

    def status(self, vmid: int) -> str:
        ...

    def inventory(self) -> Dict[str, str]:
        ...

    def free_capacity(self) -> dict:
        ...


class FakeRuntime:
    """Runtime fake en memoria para tests."""

    def __init__(self):
        self._vms: Dict[int, str] = {}  # vmid -> status
        self._specs: Dict[int, dict] = {}
        self._capacity = {
            "cpu_total": 8,
            "ram_total_mb": 16384,
            "disk_total_gb": 500,
            "gpus": []
        }
        self._allocated = {
            "cpu": 0,
            "ram_mb": 0,
            "disk_gb": 0
        }

    def ssh_port_for_vm(self, vmid: int) -> int:
        return VM_SSH_BASE_PORT + (int(vmid) - VM_ID_BASE)

    def create(self, vmid: int, spec: dict) -> dict:
        cpu = spec.get("cpu", 1)
        ram_mb = spec.get("ram_mb", 1024)
        disk_gb = spec.get("disk_gb", 10)

        self._vms[vmid] = "running"
        self._specs[vmid] = dict(spec)
        self._allocated["cpu"] += cpu
        self._allocated["ram_mb"] += ram_mb
        self._allocated["disk_gb"] += disk_gb

        return {"vmid": vmid, "status": "running"}

    def start(self, vmid: int) -> dict:
        if vmid not in self._vms:
            return {"vmid": vmid, "error": "not found"}
        self._vms[vmid] = "running"
        return {"vmid": vmid, "status": "running"}

    def stop(self, vmid: int) -> dict:
        if vmid not in self._vms:
            return {"vmid": vmid, "error": "not found"}
        self._vms[vmid] = "stopped"
        return {"vmid": vmid, "status": "stopped"}

    def restart(self, vmid: int) -> dict:
        if vmid not in self._vms:
            return {"vmid": vmid, "error": "not found"}
        self._vms[vmid] = "running"
        return {"vmid": vmid, "status": "running"}

    def suspend(self, vmid: int) -> dict:
        """W6: Suspende (pausa) una VM running."""
        if vmid not in self._vms:
            return {"vmid": vmid, "error": "not found"}
        if self._vms[vmid] != "running":
            return {"vmid": vmid, "error": f"cannot suspend from {self._vms[vmid]}"}
        self._vms[vmid] = "paused"
        return {"vmid": vmid, "status": "paused"}

    def resume(self, vmid: int) -> dict:
        """W6: Reanuda una VM pausada."""
        if vmid not in self._vms:
            return {"vmid": vmid, "error": "not found"}
        if self._vms[vmid] != "paused":
            return {"vmid": vmid, "error": f"cannot resume from {self._vms[vmid]}"}
        self._vms[vmid] = "running"
        return {"vmid": vmid, "status": "running"}

    def export_vm(self, vmid: int, dest_path: str = "") -> dict:
        if vmid not in self._vms:
            return {"vmid": vmid, "error": "not found"}
        out = dest_path or os.path.join(tempfile.gettempdir(), f"nubecita-agent-vm-{vmid}.qcow2")
        with open(out, "wb") as f:
            f.write(b"QFI\xfb" + (3).to_bytes(4, "big") + b"\x00" * 64)
        return {"vmid": vmid, "format": "qcow2", "path": out, "size_bytes": os.path.getsize(out)}

    def update_ssh_keys(self, vmid: int, keys: list[str]) -> dict:
        if vmid not in self._vms:
            return {"vmid": vmid, "error": "not found"}
        self._specs.setdefault(vmid, {})["ssh_keys"] = list(keys)
        return {"vmid": vmid, "ok": True}

    def claim_gpu(self, prefer_model: str = "") -> dict:
        for g in self._capacity.get("gpus", []):
            if g.get("in_use_by") is None:
                if not prefer_model or prefer_model.lower() in (g.get("model", "").lower()):
                    g["in_use_by"] = "claimed"
                    return {"mapping_id": g.get("addr") or g.get("uuid") or "gpu-0", "gpu": dict(g)}
        return {"error": "no free gpu"}

    def release_gpu(self, mapping_id: str) -> dict:
        for g in self._capacity.get("gpus", []):
            if mapping_id in (g.get("addr"), g.get("uuid"), "gpu-0"):
                g["in_use_by"] = None
        return {"ok": True}

    def delete(self, vmid: int) -> dict:
        if vmid in self._vms:
            spec = self._specs.pop(vmid, {})
            self._allocated["cpu"] = max(0, self._allocated["cpu"] - spec.get("cpu", 0))
            self._allocated["ram_mb"] = max(0, self._allocated["ram_mb"] - spec.get("ram_mb", 0))
            self._allocated["disk_gb"] = max(0, self._allocated["disk_gb"] - spec.get("disk_gb", 0))
            del self._vms[vmid]
        return {"vmid": vmid, "status": "deleted"}

    def status(self, vmid: int) -> str:
        return self._vms.get(vmid, "absent")

    def inventory(self) -> Dict[str, str]:
        return {str(vmid): status for vmid, status in self._vms.items()}

    def free_capacity(self) -> dict:
        return {
            "cpu_free": max(0, self._capacity["cpu_total"] - self._allocated["cpu"]),
            "ram_free_mb": max(0, self._capacity["ram_total_mb"] - self._allocated["ram_mb"]),
            "disk_free_gb": max(0, self._capacity["disk_total_gb"] - self._allocated["disk_gb"]),
            "gpus": self._capacity["gpus"]
        }


class QemuRuntime:
    """Runtime para Linux con KVM/QEMU.

    Crea VMs con qemu-system-x86_64 usando discos qcow2 overlay sobre
    una imagen base cloud-init, persiste spec.json para reinicios y recupera
    PIDs si el agente se reinicia.
    """

    def __init__(self, base_image: str = None, vm_dir: str = None):
        self._base_image = base_image or os.environ.get(
            "NUBECITA_BASE_IMAGE", "/var/lib/nubecita/images/ubuntu-24.04.qcow2"
        )
        self._vm_dir = Path(vm_dir or os.environ.get(
            "NUBECITA_VM_DIR", "/var/lib/nubecita/vms"
        ))
        self._vm_dir.mkdir(parents=True, exist_ok=True)
        self._pids: Dict[int, int] = {}
        self._paused: Dict[int, bool] = {}
        self._gpu_claims: Dict[str, str] = {}  # mapping_id -> "claimed" or vmid

    def ssh_port_for_vm(self, vmid: int) -> int:
        return VM_SSH_BASE_PORT + (int(vmid) - VM_ID_BASE)

    def engine_host_port_for_vm(self, vmid: int) -> int:
        """Puerto loopback del host donde QEMU publica el Engine de la VM."""
        return int(self._load_spec(vmid).get("engine_host_port") or 0)

    def _vm_path(self, vmid: int) -> Path:
        return self._vm_dir / f"vm-{vmid}"

    def _disk_path(self, vmid: int) -> Path:
        return self._vm_path(vmid) / "disk.qcow2"

    def _cloudinit_path(self, vmid: int) -> Path:
        return self._vm_path(vmid) / "cloud-init.iso"

    def _pid_file(self, vmid: int) -> Path:
        return self._vm_path(vmid) / "qemu.pid"

    def _spec_file(self, vmid: int) -> Path:
        return self._vm_path(vmid) / "spec.json"

    def _qmp_socket(self, vmid: int) -> Path:
        """Path del socket QMP de una VM."""
        return self._vm_path(vmid) / "qmp.sock"

    def _load_spec(self, vmid: int) -> dict:
        sf = self._spec_file(vmid)
        if sf.exists():
            try:
                return json.loads(sf.read_text())
            except Exception:
                pass
        return {}

    def _save_spec(self, vmid: int, spec: dict) -> None:
        self._spec_file(vmid).write_text(json.dumps(spec, indent=2))

    def _load_pid(self, vmid: int) -> Optional[int]:
        pid = self._pids.get(vmid)
        if pid:
            return pid
        pf = self._pid_file(vmid)
        if pf.exists():
            try:
                pid = int(pf.read_text().strip())
                self._pids[vmid] = pid
                return pid
            except Exception:
                pass
        return None

    def _qemu_argv(self, vmid: int, spec: dict) -> list:
        """Genera el argv de qemu-system-x86_64."""
        cpu = spec.get("cpu", 1)
        ram_mb = spec.get("ram_mb", 1024)
        disk_path = str(self._disk_path(vmid))
        cloudinit_path = str(self._cloudinit_path(vmid))
        pid_file = str(self._pid_file(vmid))
        qmp_sock = str(self._qmp_socket(vmid))
        ssh_port = self.ssh_port_for_vm(vmid)
        engine_host_port = int(spec.get("engine_host_port") or 0)
        engine_guest_port = int(spec.get("engine_port") or 0)
        netdev = f"user,id=net0,hostfwd=tcp:127.0.0.1:{ssh_port}-:22"
        if engine_host_port and engine_guest_port:
            # El Engine corre DENTRO de la VM; sólo exponemos su puerto guest en
            # un puerto local único del host agente para proxy/túnel.
            netdev += (f",hostfwd=tcp:127.0.0.1:{engine_host_port}-"
                       f":{engine_guest_port}")

        argv = [
            "qemu-system-x86_64",
            "-enable-kvm",
            "-cpu", "host",
            "-smp", str(cpu),
            "-m", str(ram_mb),
            "-drive", f"file={disk_path},format=qcow2,if=virtio",
            "-cdrom", cloudinit_path,
            "-netdev", netdev,
            "-device", "virtio-net-pci,netdev=net0",
            "-pidfile", pid_file,
            "-daemonize",
            "-qmp", f"unix:{qmp_sock},server,nowait",
        ]
        # VFIO PCI passthrough si se pasó mapping_id PCI válido (0000:xx:yy.z)
        mapping_id = spec.get("mapping_id")
        if mapping_id and ":" in str(mapping_id) and "." in str(mapping_id):
            argv.extend(["-device", f"vfio-pci,host={mapping_id}"])
        return argv

    def _create_overlay_disk(self, vmid: int, size_gb: int):
        """Crea un disco qcow2 overlay sobre la imagen base."""
        disk_path = self._disk_path(vmid)
        subprocess.run([
            "qemu-img", "create", "-f", "qcow2",
            "-b", self._base_image, "-F", "qcow2",
            str(disk_path), f"{size_gb}G"
        ], check=True, capture_output=True)

    def _create_cloudinit_iso(self, vmid: int, spec: dict):
        """Crea el ISO de cloud-init con las SSH keys."""
        vm_path = self._vm_path(vmid)
        meta_data = vm_path / "meta-data"
        user_data = vm_path / "user-data"

        meta_data.write_text(f"instance-id: vm-{vmid}\nlocal-hostname: vm-{vmid}\n")

        ssh_keys = spec.get("ssh_keys", [])
        if isinstance(ssh_keys, str):
            ssh_keys = [k for k in ssh_keys.splitlines() if k.strip()]

        user_data_content = spec.get("user_data") or ""
        if not user_data_content:
            user_data_content = "#cloud-config\n"
        if ssh_keys:
            if not user_data_content.endswith("\n"):
                user_data_content += "\n"
            user_data_content += "ssh_authorized_keys:\n"
            for key in ssh_keys:
                user_data_content += f"  - {key}\n"
        user_data.write_text(user_data_content)

        iso_path = self._cloudinit_path(vmid)
        tool = _find_iso_tool() or "genisoimage"
        if tool == "cloud-localds":
            subprocess.run([tool, str(iso_path), str(user_data), str(meta_data)],
                           check=True, capture_output=True)
        elif tool == "xorriso":
            subprocess.run([
                tool, "-as", "mkisofs", "-output", str(iso_path),
                "-volid", "cidata", "-joliet", "-rock",
                str(meta_data), str(user_data)
            ], check=True, capture_output=True)
        else:
            subprocess.run([
                tool, "-output", str(iso_path),
                "-volid", "cidata", "-joliet", "-rock",
                str(meta_data), str(user_data)
            ], check=True, capture_output=True)

    def create(self, vmid: int, spec: dict) -> dict:
        """Crea y arranca una VM QEMU."""
        vm_path = self._vm_path(vmid)
        vm_path.mkdir(parents=True, exist_ok=True)
        self._save_spec(vmid, spec)

        self._create_overlay_disk(vmid, spec.get("disk_gb", 10))
        self._create_cloudinit_iso(vmid, spec)

        argv = self._qemu_argv(vmid, spec)
        subprocess.run(argv, check=True, capture_output=True)

        pid_file = self._pid_file(vmid)
        if pid_file.exists():
            self._pids[vmid] = int(pid_file.read_text().strip())
        self._paused[vmid] = False
        if spec.get("mapping_id"):
            self._gpu_claims[str(spec["mapping_id"])] = str(vmid)

        return {"vmid": vmid, "status": "running", "ssh_port": self.ssh_port_for_vm(vmid)}

    def start(self, vmid: int) -> dict:
        """Arranca una VM detenida desde su disco + cloud-init existentes."""
        st = self.status(vmid)
        if st == "absent":
            return {"vmid": vmid, "error": "not found"}
        if st == "running":
            return {"vmid": vmid, "status": "running"}
        if st == "paused":
            return self.resume(vmid)

        spec = self._load_spec(vmid)
        if not self._disk_path(vmid).exists():
            return {"vmid": vmid, "error": "disk missing"}
        argv = self._qemu_argv(vmid, spec)
        subprocess.run(argv, check=True, capture_output=True)
        pid_file = self._pid_file(vmid)
        if pid_file.exists():
            self._pids[vmid] = int(pid_file.read_text().strip())
        self._paused[vmid] = False
        return {"vmid": vmid, "status": "running", "ssh_port": self.ssh_port_for_vm(vmid)}

    def stop(self, vmid: int) -> dict:
        """Detiene una VM (SIGTERM al proceso QEMU y limpia QMP)."""
        pid = self._load_pid(vmid)
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
                for _ in range(25):
                    try:
                        os.kill(pid, 0)
                        time.sleep(0.2)
                    except ProcessLookupError:
                        break
            except ProcessLookupError:
                pass
            self._pids.pop(vmid, None)
        self._paused.pop(vmid, None)
        return {"vmid": vmid, "status": "stopped"}

    def restart(self, vmid: int) -> dict:
        """Reinicia una VM (stop + start)."""
        if self.status(vmid) == "absent":
            return {"vmid": vmid, "error": "not found"}
        self.stop(vmid)
        return self.start(vmid)

    def export_vm(self, vmid: int, dest_path: str = "") -> dict:
        """Exporta el disco qcow2 de la VM (tested exit capability)."""
        disk = self._vm_path(vmid) / "disk.qcow2"
        if not disk.exists():
            return {"vmid": vmid, "error": "disk not found"}
        out = dest_path or os.path.join(tempfile.gettempdir(), f"nubecita-agent-vm-{vmid}.qcow2")
        shutil.copy2(str(disk), out)
        return {"vmid": vmid, "format": "qcow2", "path": out, "size_bytes": os.path.getsize(out)}

    def update_ssh_keys(self, vmid: int, keys: list[str]) -> dict:
        """Actualiza el ISO cloud-init con las nuevas SSH keys."""
        if not self._vm_path(vmid).exists():
            return {"vmid": vmid, "error": "not found"}
        spec = self._load_spec(vmid)
        spec["ssh_keys"] = list(keys)
        self._save_spec(vmid, spec)
        self._create_cloudinit_iso(vmid, spec)
        return {"vmid": vmid, "ok": True}

    def claim_gpu(self, prefer_model: str = "") -> dict:
        gpus = self.free_capacity().get("gpus", [])
        for g in gpus:
            if g.get("passthrough_ready") is False:
                continue
            if g.get("in_use_by") is None:
                if not prefer_model or prefer_model.lower() in (g.get("model", "").lower()):
                    mid = g.get("addr") or g.get("uuid")
                    self._gpu_claims[str(mid)] = "claimed"
                    return {"mapping_id": mid, "gpu": g}
        return {"error": "no free gpu"}

    def release_gpu(self, mapping_id: str) -> dict:
        self._gpu_claims.pop(str(mapping_id), None)
        return {"ok": True}

    def delete(self, vmid: int) -> dict:
        """Elimina una VM y sus archivos."""
        spec = self._load_spec(vmid)
        if spec.get("mapping_id"):
            self._gpu_claims.pop(str(spec["mapping_id"]), None)
        self.stop(vmid)
        vm_path = self._vm_path(vmid)
        if vm_path.exists():
            shutil.rmtree(vm_path)
        return {"vmid": vmid, "status": "deleted"}

    def _qmp(self, vmid: int, cmd: str) -> dict:
        """Envía un comando QMP a una VM y devuelve la respuesta."""
        qmp_sock = self._qmp_socket(vmid)
        if not qmp_sock.exists():
            return {"error": f"QMP socket not found: {qmp_sock}"}

        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(5)
            sock.connect(str(qmp_sock))
            sock.recv(4096)
            sock.sendall(b'{"execute": "qmp_capabilities"}\n')
            sock.recv(4096)

            if cmd == "stop":
                sock.sendall(b'{"execute": "stop"}\n')
            elif cmd == "cont":
                sock.sendall(b'{"execute": "cont"}\n')
            elif cmd == "query-status":
                sock.sendall(b'{"execute": "query-status"}\n')
            else:
                sock.close()
                return {"error": f"unknown QMP command: {cmd}"}

            resp = sock.recv(4096)
            sock.close()
            return json.loads(resp.decode())
        except Exception as e:
            return {"error": str(e)}

    def suspend(self, vmid: int) -> dict:
        """W6.1: Suspende (pausa) una VM running usando QMP."""
        result = self._qmp(vmid, "stop")
        if "error" not in result:
            if not hasattr(self, "_paused"):
                self._paused = {}
            self._paused[vmid] = True
        return result

    def resume(self, vmid: int) -> dict:
        """W6.1: Reanuda una VM pausada usando QMP."""
        result = self._qmp(vmid, "cont")
        if "error" not in result:
            if not hasattr(self, "_paused"):
                self._paused = {}
            self._paused[vmid] = False
        return result

    def status(self, vmid: int) -> str:
        """Estado de una VM (recuperando PID desde disco si hace falta)."""
        pid = self._load_pid(vmid)
        if pid:
            try:
                os.kill(pid, 0)
                if getattr(self, "_paused", {}).get(vmid):
                    return "paused"
                return "running"
            except ProcessLookupError:
                self._pids.pop(vmid, None)
                if hasattr(self, "_paused"):
                    self._paused.pop(vmid, None)
                return "stopped"
        if self._vm_path(vmid).exists():
            return "stopped"
        return "absent"

    def inventory(self) -> Dict[str, str]:
        """Inventario de VMs."""
        result = {}
        if not self._vm_dir.exists():
            return result
        for vm_dir in self._vm_dir.iterdir():
            if vm_dir.is_dir() and vm_dir.name.startswith("vm-"):
                try:
                    vmid = int(vm_dir.name[3:])
                except ValueError:
                    continue
                result[str(vmid)] = self.status(vmid)
        return result

    def free_capacity(self) -> dict:
        """Capacidad libre descontando VMs activas y detectando GPUs reales."""
        cpu_total = _detect_cpu_count()
        ram_avail_mb = _detect_ram_free_mb()
        disk_free_gb = _detect_disk_free_gb(self._vm_dir)

        used_cpu = 0
        used_ram_mb = 0
        for vid_str, st in self.inventory().items():
            if st in ("running", "paused"):
                spec = self._load_spec(int(vid_str))
                used_cpu += int(spec.get("cpu", 1))
                used_ram_mb += int(spec.get("ram_mb", 0))

        gpus = detect_gpus()
        for g in gpus:
            mid = str(g.get("addr") or g.get("uuid") or "")
            if mid in self._gpu_claims:
                g["in_use_by"] = self._gpu_claims[mid]

        return {
            "cpu_free": max(0, cpu_total - used_cpu),
            "ram_free_mb": max(0, ram_avail_mb),
            "disk_free_gb": disk_free_gb,
            "gpus": gpus,
        }


# ═══════════════════════════════════════════════════════════════════════════
# W6.1: Owner Policy classes
# ═══════════════════════════════════════════════════════════════════════════

class OwnerPolicy(Protocol):
    """Protocolo para detectar si el dueño de la máquina está activo."""
    def state(self) -> Tuple[bool, str]:
        ...


class IdleOwnerPolicy:
    """Policy por defecto: siempre devuelve inactivo."""
    def state(self) -> Tuple[bool, str]:
        return (False, "idle_off")


class ManualFlag:
    """Policy basada en un archivo flag: pause-now lo crea, resume-now lo borra."""
    def __init__(self, flag_path: Path = None):
        self._flag = flag_path or (CONFIG_DIR / "owner_active.flag")

    def state(self) -> Tuple[bool, str]:
        return (self._flag.exists(), "manual")

    def pause(self) -> None:
        self._flag.parent.mkdir(parents=True, exist_ok=True)
        self._flag.write_text("1")

    def resume(self) -> None:
        try:
            self._flag.unlink()
        except FileNotFoundError:
            pass


class Schedule:
    """Policy basada en ventanas horarias configurables [(hora_inicio, hora_fin)]."""
    def __init__(self, windows: list = None):
        self._windows = windows or []

    def state(self) -> Tuple[bool, str]:
        if not self._windows:
            return (False, "schedule_empty")
        import datetime
        hour = datetime.datetime.now().hour
        for start, end in self._windows:
            if start <= end:
                if start <= hour < end:
                    return (True, "schedule")
            else:
                if hour >= start or hour < end:
                    return (True, "schedule")
        return (False, "schedule_off")


class LinuxIdle:
    """Policy que detecta actividad via loginctl / X11 / /proc."""
    def __init__(self, idle_seconds: int = 300):
        self._idle_seconds = idle_seconds

    def state(self) -> Tuple[bool, str]:
        try:
            result = subprocess.run(
                ["loginctl", "list-sessions", "--no-legend"],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode == 0 and result.stdout.strip():
                return (True, "linux_session")
        except Exception:
            pass

        try:
            with open("/proc/loadavg") as f:
                load = float(f.read().split()[0])
            if load > 0.5:
                return (True, "linux_load")
        except Exception:
            pass

        return (False, "idle_off")


class Combined:
    """Combina múltiples policies: cualquiera activo => activo."""
    def __init__(self, policies: list):
        self._policies = policies

    def state(self) -> Tuple[bool, str]:
        for p in self._policies:
            active, reason = p.state()
            if active:
                return (True, reason)
        return (False, "idle_off")


def parse_schedule_windows(spec: str) -> list[tuple[int, int]]:
    """Convierte '9-18,20-22' en [(9, 18), (20, 22)]."""
    windows = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part or "-" not in part:
            continue
        a, b = part.split("-", 1)
        try:
            windows.append((int(a), int(b)))
        except ValueError:
            continue
    return windows


# ═══════════════════════════════════════════════════════════════════════════
# Stdlib RFC 6455 WebSocket Client (for Reverse SSH Tunnel)
# ═══════════════════════════════════════════════════════════════════════════

class _WsClient:
    """Cliente WebSocket RFC 6455 mínimo en stdlib (soporta ws:// y wss://)."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self._send_lock = threading.Lock()
        self._buf = bytearray()

    @classmethod
    def connect(cls, url: str, headers: dict, timeout: float = 15.0) -> "_WsClient":
        parsed = urllib.parse.urlparse(url)
        use_ssl = parsed.scheme in ("wss", "https")
        host = parsed.hostname
        port = parsed.port or (443 if use_ssl else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        raw = socket.create_connection((host, port), timeout=timeout)
        if use_ssl:
            ctx = ssl.create_default_context()
            raw = ctx.wrap_socket(raw, server_hostname=host)
        raw.settimeout(60.0)

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req_lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}:{port}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        for k, v in (headers or {}).items():
            req_lines.append(f"{k}: {v}")
        req_lines.append("")
        req_lines.append("")
        raw.sendall("\r\n".join(req_lines).encode("ascii"))

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = raw.recv(4096)
            if not chunk:
                raw.close()
                raise ConnectionError("WebSocket handshake closed unexpectedly")
            buf += chunk
        head, rest = buf.split(b"\r\n\r\n", 1)
        status_line = head.split(b"\r\n", 1)[0].decode("latin1")
        if "101" not in status_line:
            raw.close()
            raise ConnectionError(f"WebSocket handshake failed: {status_line}")

        client = cls(raw)
        if rest:
            client._buf.extend(rest)
        return client

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("WebSocket EOF")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        with self._send_lock:
            self.sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def send_pong(self, data: bytes = b"") -> None:
        self._send_frame(0xA, data)

    def recv_text(self) -> Optional[str]:
        chunks = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask_key = self._read_exact(4) if masked else None
            payload = self._read_exact(length)
            if mask_key:
                payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

            if opcode == 0x8:  # close
                return None
            if opcode == 0x9:  # ping
                self.send_pong(payload)
                continue
            if opcode == 0xA:  # pong
                continue
            chunks.append(payload)
            if fin:
                return b"".join(chunks).decode("utf-8", errors="replace")

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════════════════
# HTTP Client (stdlib only)
# ═══════════════════════════════════════════════════════════════════════════

def _http_request(method: str, url: str, headers: dict = None, body: dict = None,
                  timeout: int = 30) -> dict:
    """HTTP request usando urllib (stdlib). Devuelve JSON."""
    import urllib.request
    import urllib.error

    headers = dict(headers or {})
    headers.setdefault("User-Agent", AGENT_USER_AGENT)
    headers.setdefault("Accept", "application/json")
    headers["Content-Type"] = "application/json"

    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        error_body = e.read().decode()
        raise Exception(f"HTTP {e.code}: {error_body}")


# ═══════════════════════════════════════════════════════════════════════════
# Agent core
# ═══════════════════════════════════════════════════════════════════════════

def ai_state_dir() -> Path:
    return Path(os.environ.get(
        "NUBECITA_AI_STATE_DIR", str(CONFIG_DIR / "ai-endpoints")
    )).expanduser()


def ai_state_path(endpoint_id: str) -> Path:
    # El id ya viene validado como ep-<hex> del servidor; defensa en profundidad.
    safe = re.sub(r"[^A-Za-z0-9_.-]", "", endpoint_id)
    if not safe or safe != endpoint_id:
        raise ValueError("endpoint_id inválido")
    return ai_state_dir() / f"{safe}.json"


def ai_load_state(endpoint_id: str) -> dict:
    p = ai_state_path(endpoint_id)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def ai_store_state(endpoint_id: str, state: dict) -> None:
    p = ai_state_path(endpoint_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True))
    tmp.replace(p)


def ai_drop_state(endpoint_id: str) -> None:
    try:
        ai_state_path(endpoint_id).unlink()
    except FileNotFoundError:
        pass


def ai_container_name(endpoint_id: str) -> str:
    return f"nb-ai-{endpoint_id}"


def _ai_allocate_host_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def _ai_sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _ai_download_artifact(server: str, artifact_url: str, credential: str,
                          sha256: str = "") -> Path:
    """Descarga el artefacto autorizado desde el servidor nubecita.

    Es una URL relativa al servidor (nunca una URL elegida por el usuario), así
    que no abre un vector SSRF desde la API pública.
    """
    url = server.rstrip("/") + "/" + artifact_url.lstrip("/")
    fd, tmp_name = tempfile.mkstemp(prefix="nubecita-ai-", suffix=".tar")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        req = _URLRequest(url, headers={"Authorization": f"Bearer {credential}"})
        with _urlopen(req, timeout=300) as resp:
            with open(tmp, "wb") as out:
                shutil.copyfileobj(resp, out)
        if sha256 and _ai_sha256_file(tmp) != sha256.lower():
            raise RuntimeError("sha256 del artefacto no coincide")
        return tmp
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _ai_docker(args: list, timeout: int = 180) -> str:
    """Ejecuta Docker sin shell y devuelve stdout.  Tests lo reemplazan."""
    try:
        proc = subprocess.run(["docker"] + [str(a) for a in args],
                              capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError("docker no está instalado en este nodo")
    except subprocess.TimeoutExpired:
        raise RuntimeError("docker no respondió a tiempo")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(detail[:800] or f"docker {args[0]} falló")
    return proc.stdout.strip()


def _ai_docker_ignore(args: list, timeout: int = 120) -> str:
    try:
        return _ai_docker(args, timeout)
    except Exception:
        return ""


def _ai_wait_http_health(host_port: int, health_path: str,
                         timeout_s: Optional[int] = None) -> None:
    """Espera a que el motor responda HTTP antes de declarar el endpoint running.

    Cargar un modelo puede tardar minutos; marcar running apenas termina
    ``docker run`` expondría una API que todavía no acepta conexiones.
    """
    if timeout_s is None:
        timeout_s = int(os.environ.get("NUBECITA_AI_STARTUP_TIMEOUT", "240"))
    if timeout_s <= 0:
        return
    path = health_path if health_path.startswith("/") else "/" + health_path
    url = f"http://127.0.0.1:{int(host_port)}{path}"
    deadline = time.monotonic() + timeout_s
    last = "sin respuesta"
    while time.monotonic() < deadline:
        try:
            with _urlopen(_URLRequest(url, method="GET"), timeout=5) as resp:
                if 200 <= int(resp.status) < 400:
                    return
                last = f"HTTP {resp.status}"
        except Exception as e:
            last = str(e)
        time.sleep(2)
    raise RuntimeError(
        f"el motor no pasó el health check {path} en {timeout_s}s: {last}"
    )


class Agent:
    """Agente nubecita que se comunica con el servidor."""

    def __init__(self, server: str, node_id: str, credential: str, runtime: Runtime,
                 advertise_host: str = None, owner_policy=None, tunnel_enabled: bool = False):
        self.server = server.rstrip("/")
        self.node_id = node_id
        self.credential = credential
        self.runtime = runtime
        self._running = False
        self._advertise_host = advertise_host
        self._owner_policy = owner_policy if owner_policy is not None else IdleOwnerPolicy()
        self._tunnel_enabled = tunnel_enabled
        self._tunnel_thread: Optional[threading.Thread] = None

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.credential}",
                "User-Agent": AGENT_USER_AGENT}

    def _url(self, path: str) -> str:
        return f"{self.server}{path}"

    def _ws_tunnel_url(self) -> str:
        parsed = urllib.parse.urlparse(self.server)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        return f"{scheme}://{parsed.netloc}{parsed.path.rstrip('/')}/agent/tunnel"

    def _detect_outbound_ip(self) -> str:
        try:
            parsed = urllib.parse.urlparse(self.server)
            server_host = parsed.hostname or "8.8.8.8"
            server_port = parsed.port or (443 if parsed.scheme == "https" else 80)

            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect((server_host, server_port))
                ip = s.getsockname()[0]
            finally:
                s.close()
            return ip
        except Exception:
            return "0.0.0.0"

    def _allowed_tunnel_ports(self) -> set[int]:
        """Solo permite abrir túneles hacia puertos SSH de VMs vivas de ESTE runtime."""
        ports = set()
        port_fn = getattr(self.runtime, "ssh_port_for_vm", None)
        for vmid_str, st in self.runtime.inventory().items():
            if st == "absent":
                continue
            try:
                vid = int(vmid_str)
            except ValueError:
                continue
            if callable(port_fn):
                ports.add(int(port_fn(vid)))
            else:
                ports.add(VM_SSH_BASE_PORT + (vid - VM_ID_BASE))
            engine_fn = getattr(self.runtime, "engine_host_port_for_vm", None)
            if callable(engine_fn):
                try:
                    engine_port = int(engine_fn(vid))
                except Exception:
                    engine_port = 0
                if 1024 < engine_port < 65536:
                    ports.add(engine_port)
        # Puertos loopback de AI endpoints vivos.  Solo el agente de este nodo
        # conoce su propia carpeta de estado; el túnel nunca acepta destinos
        # arbitrarios del cliente.
        try:
            for f in ai_state_dir().glob("ep-*.json"):
                try:
                    st = json.loads(f.read_text())
                except Exception:
                    continue
                if st.get("stopped"):
                    continue
                hp = int(st.get("host_port") or 0)
                if 1024 < hp < 65536:
                    ports.add(hp)
        except Exception:
            pass
        return ports

    def _get_ssh_reach(self, inv: Optional[Dict[str, str]] = None) -> dict:
        """W5.1/F2: Genera ssh_reach con la IP de salida real + puerto por VM."""
        host = self._advertise_host or self._detect_outbound_ip()
        reach: dict[str, dict] = {"default": {"host": host, "port": 22}}
        inv = inv if inv is not None else self.runtime.inventory()
        port_fn = getattr(self.runtime, "ssh_port_for_vm", None)
        if callable(port_fn):
            for vmid_str, st in inv.items():
                if st in ("running", "paused", "stopped"):
                    try:
                        vid = int(vmid_str)
                    except ValueError:
                        continue
                    reach[vmid_str] = {"host": host, "port": int(port_fn(vid))}
        return reach

    def _run_tunnel_once(self) -> None:
        """Conecta /agent/tunnel y atiende flujos TCP salientes hacia VMs locales."""
        ws = _WsClient.connect(self._ws_tunnel_url(), headers=self._headers(), timeout=15.0)
        streams: Dict[int, socket.socket] = {}
        streams_lock = threading.Lock()

        def _pump_local(sid: int, sock: socket.socket):
            try:
                while self._running:
                    data = sock.recv(16384)
                    if not data:
                        ws.send_text(json.dumps({"t": "eof", "s": sid}))
                        break
                    ws.send_text(json.dumps({
                        "t": "data",
                        "s": sid,
                        "b": base64.b64encode(data).decode("ascii"),
                    }))
            except Exception:
                pass
            finally:
                with streams_lock:
                    streams.pop(sid, None)
                try:
                    ws.send_text(json.dumps({"t": "close", "s": sid}))
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass

        try:
            while self._running:
                raw = ws.recv_text()
                if raw is None:
                    break
                msg = json.loads(raw)
                kind = msg.get("t")
                sid = msg.get("s")

                if kind == "ping":
                    ws.send_text('{"t":"pong"}')
                    continue
                if kind == "open" and sid is not None:
                    port = int(msg.get("port", 0))
                    if port not in self._allowed_tunnel_ports():
                        ws.send_text(json.dumps({"t": "err", "s": int(sid), "msg": "port not allowed"}))
                        continue
                    try:
                        local_sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
                        local_sock.settimeout(None)
                        with streams_lock:
                            streams[int(sid)] = local_sock
                        ws.send_text(json.dumps({"t": "ok", "s": int(sid)}))
                        t = threading.Thread(target=_pump_local, args=(int(sid), local_sock), daemon=True)
                        t.start()
                    except Exception as e:
                        ws.send_text(json.dumps({"t": "err", "s": int(sid), "msg": str(e)}))
                    continue
                if kind == "data" and sid is not None:
                    with streams_lock:
                        ls = streams.get(int(sid))
                    if ls is not None:
                        ls.sendall(base64.b64decode(msg.get("b", "")))
                    continue
                if kind == "eof" and sid is not None:
                    with streams_lock:
                        ls = streams.get(int(sid))
                    if ls is not None:
                        try:
                            ls.shutdown(socket.SHUT_WR)
                        except Exception:
                            pass
                    continue
                if kind == "close" and sid is not None:
                    with streams_lock:
                        ls = streams.pop(int(sid), None)
                    if ls is not None:
                        try:
                            ls.close()
                        except Exception:
                            pass
        finally:
            with streams_lock:
                for ls in list(streams.values()):
                    try:
                        ls.close()
                    except Exception:
                        pass
                streams.clear()
            ws.close()

    def _tunnel_loop(self) -> None:
        backoff = 1.0
        while self._running:
            try:
                self._run_tunnel_once()
                backoff = 1.0
            except Exception as e:
                if self._running:
                    print(f"[tunnel] reconnect in {backoff:.0f}s ({e})", file=sys.stderr)
            if not self._running:
                break
            time.sleep(backoff)
            backoff = min(30.0, backoff * 2)

    def start_tunnel_background(self) -> None:
        if self._tunnel_thread and self._tunnel_thread.is_alive():
            return
        self._running = True
        self._tunnel_thread = threading.Thread(target=self._tunnel_loop, daemon=True)
        self._tunnel_thread.start()

    def heartbeat(self) -> dict:
        """Envía heartbeat al servidor."""
        inv = self.runtime.inventory()
        cap = self.runtime.free_capacity()
        gpus = cap.get("gpus", [])
        owner_active, owner_reason = self._owner_policy.state()

        body = {
            "cpu_free": cap.get("cpu_free", 0),
            "ram_free_mb": cap.get("ram_free_mb", 0),
            "disk_free_gb": cap.get("disk_free_gb", 0),
            "gpus": gpus,
            "gpu_metrics": collect_gpu_metrics(),
            "vm_states": inv,
            "ssh_reach": self._get_ssh_reach(inv),
            "owner_active": owner_active,
            "owner_reason": owner_reason,
            # Capacidades ligeras para que el panel distinga GPU detectada
            # de GPU realmente asignable (vfio-pci).
            "capabilities": {
                "gpu_count": len(gpus),
                "gpu_passthrough_count": sum(
                    1 for g in gpus if g.get("passthrough_ready") is True
                ),
                "gpu_pending_count": sum(
                    1 for g in gpus if g.get("passthrough_ready") is False
                ),
                "gpu_drivers": sorted({
                    g.get("driver", "") for g in gpus if g.get("driver")
                }),
            },
        }

        return _http_request("POST", self._url("/agent/heartbeat"),
                            headers=self._headers(), body=body)

    def poll(self) -> Optional[dict]:
        """Poll para comandos pendientes (long-poll)."""
        try:
            resp = _http_request("POST", self._url("/agent/poll"),
                                headers=self._headers(), timeout=POLL_TIMEOUT + 5)
            if resp.get("command_id"):
                return resp
            return None
        except Exception as e:
            print(f"[poll] error: {e}", file=sys.stderr)
            return None

    def ack(self, command_id: int, ok: bool, result: dict = None) -> dict:
        """Envía ack de un comando completado."""
        body = {
            "command_id": command_id,
            "ok": ok,
            "result": result or {}
        }
        return _http_request("POST", self._url("/agent/ack"),
                            headers=self._headers(), body=body)

    def _ai_release_gpu(self, mapping_id: str) -> None:
        if not mapping_id:
            return
        fn = getattr(self.runtime, "release_gpu", None)
        if callable(fn):
            try:
                fn(mapping_id)
            except Exception:
                pass

    def ai_endpoint_stop(self, *, endpoint_id: str) -> dict:
        state = ai_load_state(endpoint_id)
        if not state:
            return {"ok": True, "status": "absent"}
        _ai_docker_ignore(["stop", "-t", "20", ai_container_name(endpoint_id)])
        self._ai_release_gpu(str(state.get("gpu_mapping") or ""))
        state["gpu_mapping"] = ""
        state["stopped"] = True
        state["stopped_at"] = time.time()
        ai_store_state(endpoint_id, state)
        return {"ok": True, "status": "stopped"}

    def ai_endpoint_delete(self, *, endpoint_id: str) -> dict:
        state = ai_load_state(endpoint_id)
        _ai_docker_ignore(["rm", "-f", ai_container_name(endpoint_id)])
        if state:
            self._ai_release_gpu(str(state.get("gpu_mapping") or ""))
        ai_drop_state(endpoint_id)
        return {"ok": True, "status": "deleted"}

    def execute_command(self, cmd: dict) -> tuple[bool, dict]:
        """Ejecuta un comando y devuelve (ok, result)."""
        op = cmd.get("op")
        args = cmd.get("args", {})

        try:
            if op == "ai_endpoint_stop":
                return True, self.ai_endpoint_stop(**args)
            elif op == "ai_endpoint_delete":
                return True, self.ai_endpoint_delete(**args)
            elif op == "create_vm":
                result = self.runtime.create(args.get("vmid"), args)
                return ("error" not in result), result
            elif op == "start":
                result = self.runtime.start(args.get("vmid"))
                return ("error" not in result), result
            elif op == "stop":
                result = self.runtime.stop(args.get("vmid"))
                return ("error" not in result), result
            elif op == "restart":
                fn = getattr(self.runtime, "restart", None)
                if not callable(fn):
                    return False, {"error": "restart not supported"}
                result = fn(args.get("vmid"))
                return ("error" not in result), result
            elif op == "suspend":
                result = self.runtime.suspend(args.get("vmid"))
                return ("error" not in result), result
            elif op == "resume":
                result = self.runtime.resume(args.get("vmid"))
                return ("error" not in result), result
            elif op == "delete":
                result = self.runtime.delete(args.get("vmid"))
                return True, result
            elif op == "status":
                status = self.runtime.status(args.get("vmid"))
                return True, {"status": status}
            elif op == "update_ssh_keys":
                fn = getattr(self.runtime, "update_ssh_keys", None)
                if not callable(fn):
                    return False, {"error": "update_ssh_keys not supported"}
                result = fn(args.get("vmid"), args.get("ssh_keys", []))
                return ("error" not in result), result
            elif op == "claim_gpu":
                fn = getattr(self.runtime, "claim_gpu", None)
                if not callable(fn):
                    return False, {"error": "claim_gpu not supported"}
                result = fn(args.get("prefer_model", ""))
                return ("error" not in result), result
            elif op == "release_gpu":
                fn = getattr(self.runtime, "release_gpu", None)
                if not callable(fn):
                    return False, {"error": "release_gpu not supported"}
                result = fn(args.get("mapping_id", ""))
                return ("error" not in result), result
            elif op == "export_vm":
                fn = getattr(self.runtime, "export_vm", None)
                if not callable(fn):
                    return False, {"error": "export_vm not supported"}
                result = fn(args.get("vmid"), args.get("dest_path", ""))
                return ("error" not in result), result
            else:
                return False, {"error": f"unknown op: {op}"}
        except Exception as e:
            return False, {"error": str(e)}

    def run(self):
        """Loop principal: túnel saliente + heartbeat + poll + exec + ack."""
        self._running = True
        last_heartbeat = 0

        if self._tunnel_enabled:
            self.start_tunnel_background()

        print(f"[agent] starting loop for node {self.node_id} (tunnel={self._tunnel_enabled})")

        while self._running:
            now = time.time()

            if now - last_heartbeat >= HEARTBEAT_INTERVAL:
                try:
                    self.heartbeat()
                    last_heartbeat = now
                except Exception as e:
                    print(f"[heartbeat] error: {e}", file=sys.stderr)

            cmd = self.poll()
            if cmd:
                command_id = cmd["command_id"]
                print(f"[agent] received command {command_id}: {cmd.get('op')}")

                ok, result = self.execute_command(cmd)
                print(f"[agent] command {command_id} result: ok={ok}")

                try:
                    self.ack(command_id, ok, result)
                except Exception as e:
                    print(f"[ack] error: {e}", file=sys.stderr)

    def stop(self):
        """Detiene el loop."""
        self._running = False


# ═══════════════════════════════════════════════════════════════════════════
# GPU passthrough: integración de GPU presente aunque no haya nvidia-smi
# ═══════════════════════════════════════════════════════════════════════════


def _cpu_vendor() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.lower().startswith("vendor_id"):
                return line.split(":", 1)[1].strip().lower()
    except Exception:
        pass
    return ""


def _nvidia_pci_functions() -> list[dict]:
    """Funciones NVIDIA de video y audio candidatas a VFIO."""
    out = []
    devices_dir = NUBECITA_SYSFS_ROOT / "bus" / "pci" / "devices"
    try:
        devices = sorted(devices_dir.iterdir())
    except Exception:
        return out
    for dev in devices:
        if _read_sysfs_value(dev / "vendor") != "0x10de":
            continue
        pci_class = _read_sysfs_value(dev / "class")
        try:
            base_class = int(pci_class, 16) >> 16
        except ValueError:
            continue
        if base_class not in (0x03, 0x04):
            continue
        device_id = _read_sysfs_value(dev / "device", "0x0000").replace("0x", "").lower()
        addr = _normalize_pci_addr(dev.name)
        out.append({
            "addr": addr,
            "id": f"10de:{device_id}",
            "class": base_class,
            "driver": _pci_driver_name(dev),
            "path": str(dev),
            "model": _lspci_gpu_model(addr) or "NVIDIA GPU",
        })
    return out


def _pci_display_functions(sysfs_root: Optional[Path] = None) -> list[dict]:
    """Todas las controladoras de video PCI (para elegir video de respaldo)."""
    root = sysfs_root or NUBECITA_SYSFS_ROOT
    devices_dir = root / "bus" / "pci" / "devices"
    out = []
    try:
        devices = sorted(devices_dir.iterdir())
    except Exception:
        return out
    for dev in devices:
        pci_class = _read_sysfs_value(dev / "class")
        try:
            base_class = int(pci_class, 16) >> 16
        except ValueError:
            continue
        if base_class != 0x03:
            continue
        vendor = _read_sysfs_value(dev / "vendor")
        device_id = _read_sysfs_value(dev / "device", "0x0000").replace("0x", "").lower()
        out.append({
            "addr": _normalize_pci_addr(dev.name),
            "vendor": vendor,
            "device": device_id,
            "driver": _pci_driver_name(dev),
            "path": str(dev),
            "model": _lspci_gpu_model(_normalize_pci_addr(dev.name)) or (
                "GPU integrada" if vendor != "0x10de" else "NVIDIA GPU"
            ),
        })
    return out


def _video_fallback(sysfs_root: Optional[Path] = None) -> Optional[dict]:
    """GPU no-NVIDIA con salida conectada para conservar el video local.

    En una laptop Optimus buscamos la iGPU Intel/AMD y un conector conectado
    (LVDS/eDP/HDMI). Al reservar la NVIDIA para VFIO, el escritorio queda en
    esta GPU. Si no hay respaldo, el onboarding debe pedir modo headless en
    vez de dejar el equipo sin salida de video.
    """
    for f in _pci_display_functions(sysfs_root):
        if f["vendor"] == "0x10de":
            continue
        known_driver = f["driver"] in ("i915", "xe", "amdgpu", "radeon")
        # Si el firmware dejó la iGPU en un driver genérico, igual podemos
        # usarla: agregamos i915/amdgpu al initramfs durante el setup.
        firmware_igpu = (
            f["vendor"] in ("0x8086", "0x1002")
            and f["driver"] in ("", "simple-framebuffer", "simpledrm", "vesa", "efifb")
        )
        if not (known_driver or firmware_igpu):
            continue
        outputs = [
            o for o in _display_outputs_for_addr(f["addr"], sysfs_root)
            if o["status"] == "connected"
        ]
        if outputs:
            enabled = [o for o in outputs if o["enabled"] == "enabled"]
            chosen = enabled[0] if enabled else outputs[0]
            return {**f, "connector": chosen["connector"]}
    return None


def _iommu_groups_present() -> bool:
    try:
        return any((NUBECITA_SYSFS_ROOT / "kernel" / "iommu_groups").iterdir())
    except Exception:
        return False


def _kernel_cmdline() -> str:
    try:
        return Path("/proc/cmdline").read_text()
    except Exception:
        return ""


def gpu_setup_status() -> dict:
    """Estado observable de la GPU sin modificar el host."""
    gpus = detect_gpus()
    return {
        "gpus": gpus,
        "nvidia_smi": bool(shutil.which("nvidia-smi")),
        "iommu_groups_present": _iommu_groups_present(),
        "kernel_iommu_enabled": "iommu=pt" in _kernel_cmdline(),
        "reboot_required": any(not g.get("passthrough_ready") for g in gpus),
    }


def _write_if_changed(path: Path, content: str, mode: int = 0o644) -> bool:
    if path.exists():
        try:
            if path.read_text() == content:
                path.chmod(mode)
                return False
        except Exception:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(mode)
    return True


def _ensure_line(path: Path, line: str) -> bool:
    existing = path.read_text() if path.exists() else ""
    if line in existing.splitlines():
        return False
    prefix = "" if not existing or existing.endswith("\n") else "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(existing + prefix + line + "\n")
    return True


def _run_root_step(args: list[str], timeout: int = 180) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:
        return 1, str(e)


def configure_gpu_passthrough(apply: bool = False,
                              allow_active_display: bool = False) -> dict:
    """Configura IOMMU/VFIO para las GPUs NVIDIA detectadas.

    Con `apply=False` sólo reporta. Con `apply=True` requiere root y escribe
    configuración persistente; el cambio de driver se completa al reiniciar.
    """
    functions = _nvidia_pci_functions()
    status = gpu_setup_status()
    status["changes"] = []
    status["warnings"] = []
    if not functions:
        status["ok"] = False
        status["error"] = "no se detectó una GPU NVIDIA en PCI"
        return status

    active_displays = [
        f for f in functions
        if f["driver"] in ("nouveau", "nvidia")
        and _gpu_drives_active_display(f["addr"])
    ]
    fallback = _video_fallback()
    status["video_fallback"] = fallback
    if active_displays:
        status["display_preserved"] = bool(fallback)

    if not apply:
        if active_displays and fallback:
            status["warnings"].append(
                f"el video local quedará en {fallback['model']} "
                f"({fallback['addr']}, {fallback['connector']}) al reservar "
                "la NVIDIA para VMs"
            )
        elif active_displays:
            status["warnings"].append(
                "hay una salida activa en NVIDIA y no se detectó video de "
                "respaldo; --apply no hará cambios salvo modo headless"
            )
        status["ok"] = True
        return status

    if platform.system().lower() != "linux":
        status["ok"] = False
        status["error"] = "gpu passthrough sólo se configura automáticamente en Linux"
        return status
    if os.geteuid() != 0:
        status["ok"] = False
        status["error"] = "se requiere root; ejecutá: sudo nubecita-agent setup-gpu --apply"
        return status

    if active_displays:
        names = ", ".join(f"{f['model']} ({f['addr']})" for f in active_displays)
        if fallback:
            status["display_preserved"] = True
            status["warnings"].append(
                "la GPU NVIDIA maneja una salida activa: " + names + ". "
                f"El video local se conserva en {fallback['model']} "
                f"({fallback['addr']}, {fallback['connector']}); al reiniciar "
                "la NVIDIA queda reservada para VMs. Las salidas cableadas a la "
                "NVIDIA dejan de tener señal, pero el panel/salida de la iGPU sigue activo."
            )
        elif not allow_active_display:
            status["ok"] = False
            status["display_preserved"] = False
            status["error"] = (
                "la GPU NVIDIA maneja una salida gráfica activa: " + names +
                ". No se detectó otra GPU con salida conectada para preservar el "
                "video local. Conectá el monitor a la GPU integrada y reintentá, "
                "o usá --gpu-passthrough-headless si el equipo no necesita pantalla."
            )
            return status
        else:
            status["display_preserved"] = False
            status["warnings"].append(
                "la GPU NVIDIA maneja una salida gráfica activa: " + names +
                ". Se fuerza el passthrough sin video de respaldo: al reiniciar "
                "esa salida dejará de tener señal (modo headless)."
            )

    vendor = _cpu_vendor().lower()
    if "genuineintel" in vendor:
        iommu_arg = "intel_iommu=on"
    elif "authenticamd" in vendor:
        iommu_arg = "amd_iommu=on"
    else:
        iommu_arg = ""
        status["warnings"].append("CPU vendor desconocido: no agregué intel_iommu/amd_iommu")

    ids = ",".join(dict.fromkeys(f["id"] for f in functions))
    modprobe = (
        "# nubecita: reserva las GPUs NVIDIA para VMs por VFIO.\n"
        f"options vfio-pci ids={ids}\n"
        "softdep nouveau pre: vfio-pci\n"
        "softdep nvidia pre: vfio-pci\n"
        "softdep nvidiafb pre: vfio-pci\n"
        "softdep snd_hda_intel pre: vfio-pci\n"
    )
    if _write_if_changed(Path("/etc/modprobe.d/nubecita-gpu.conf"), modprobe):
        status["changes"].append("modprobe: vfio-pci ligado a las GPUs NVIDIA")

    cmdline_parts = ["iommu=pt", f"vfio-pci.ids={ids}"]
    if iommu_arg:
        cmdline_parts.insert(0, iommu_arg)
    grub_cfg = Path("/etc/default/grub.d/99-nubecita-gpu.cfg")
    grub_content = (
        "# nubecita: IOMMU + reserva temprana de GPUs NVIDIA para VMs.\n"
        f"GRUB_CMDLINE_LINUX=\"${{GRUB_CMDLINE_LINUX}} {' '.join(cmdline_parts)}\"\n"
    )
    if _write_if_changed(grub_cfg, grub_content):
        status["changes"].append("grub: IOMMU y vfio-pci.ids")

    initramfs_modules = Path("/etc/initramfs-tools/modules")
    if initramfs_modules.exists():
        modules = ["vfio", "vfio_iommu_type1", "vfio_pci"]
        if fallback and fallback.get("vendor") == "0x8086":
            modules.insert(0, "i915")
        elif fallback and fallback.get("vendor") == "0x1002":
            modules.insert(0, "amdgpu")
        for mod in modules:
            if _ensure_line(initramfs_modules, mod):
                status["changes"].append(f"initramfs: {mod}")

    # pciutils da nombres de modelo; ubuntu-drivers sólo se usa si hay un
    # driver recomendado para ESTE hardware (no forzamos drivers legacy).
    if shutil.which("apt-get"):
        needed = [pkg for pkg in ("pciutils", "kmod") if not shutil.which(pkg)]
        if needed:
            rc, out = _run_root_step(["apt-get", "update", "-qq"], timeout=180)
            if rc == 0:
                rc, out = _run_root_step(
                    ["apt-get", "install", "-y", "-qq"] + needed, timeout=300
                )
            if rc != 0:
                status["warnings"].append(f"no se pudieron instalar {needed}: {out[-300:]}")
            else:
                status["changes"].append(f"paquetes: {', '.join(needed)}")

    if shutil.which("update-initramfs"):
        rc, out = _run_root_step(["update-initramfs", "-u", "-k", "all"], timeout=300)
        if rc != 0:
            status["warnings"].append(f"update-initramfs falló: {out[-300:]}")
        else:
            status["changes"].append("initramfs regenerado")
    else:
        status["warnings"].append("update-initramfs no disponible")

    grub_cmd = shutil.which("update-grub")
    if grub_cmd:
        rc, out = _run_root_step([grub_cmd], timeout=120)
        if rc != 0:
            status["warnings"].append(f"update-grub falló: {out[-300:]}")
        else:
            status["changes"].append("grub regenerado")
    else:
        status["warnings"].append("update-grub no disponible")

    status["ok"] = True
    status["reboot_required"] = True
    status["next_step"] = (
        "reiniciá el equipo; el video local queda en la GPU integrada (si aplica) "
        "y la NVIDIA queda ligada a vfio-pci para VMs"
    )
    if not Path("/sys/firmware/acpi/tables/DMAR").exists() and "genuineintel" in vendor:
        status["warnings"].append(
            "no hay tabla DMAR visible; si tras reiniciar sigue sin IOMMU, habilitá VT-d en BIOS"
        )
    return status


def cmd_setup_gpu(args):
    """Detecta/configura GPU passthrough para VMs."""
    report = configure_gpu_passthrough(
        apply=bool(getattr(args, "apply", False)),
        allow_active_display=bool(getattr(args, "force_active_display", False)),
    )
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
        return 0 if report.get("ok") else 1
    if not report.get("gpus"):
        print("GPU: no se detectó una GPU NVIDIA en PCI")
        return 1
    for g in report["gpus"]:
        if g.get("passthrough_ready"):
            state = "lista para VMs (vfio-pci)"
        else:
            state = g.get("passthrough_blocker", "pendiente")
        print(f"GPU: {g['model']} · {g['addr']} · {state}")
    for change in report.get("changes", []):
        print(f"  [cambio] {change}")
    for warning in report.get("warnings", []):
        print(f"  [aviso] {warning}")
    if report.get("error"):
        print(f"  [error] {report['error']}")
    if report.get("reboot_required"):
        print("  Reiniciá el equipo para completar el cambio a vfio-pci.")
        print("  Si después no aparece IOMMU, habilitá VT-d/IOMMU en BIOS/UEFI.")
    return 0 if report.get("ok") else 1


# ═══════════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════════

def cmd_preflight(args):
    """Muestra diagnóstico de hardware y prerequisitos del nodo."""
    report = run_preflight()
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
        return
    print(f"OS/Arch: {report['os']} ({report['arch']})")
    print(f"CPU: {report['cpu']} cores · RAM: {report['ram_mb']} MB · Disco libre: {report['disk_gb']} GB")
    print(f"GPUs: {len(report['gpus'])}")
    for g in report["gpus"]:
        state = "vfio-pci" if g.get("passthrough_ready") else g.get("passthrough_blocker", "no lista")
        print(f"  - [{g['index']}] {g['model']} ({g['vram_mb']} MB, {g['addr']}) — {state}")
    print("Checks:")
    for c in report["checks"]:
        mark = "OK" if c["ok"] else "WARN"
        print(f"  [{mark}] {c['name']}: {c['detail']}")
    print(f"Runtime detectado: {report['runtime']} · listo={report['ok']}")


def cmd_enroll(args):
    """Enrola el agente con un token de un solo uso."""
    server = args.server
    token = args.token
    hostname = socket.gethostname()
    pre = run_preflight()

    print(f"Preflight: {pre['cpu']} CPU · {pre['ram_mb']} MB RAM · {pre['disk_gb']} GB libre · {len(pre['gpus'])} GPU(s)")
    for c in pre["checks"]:
        if not c["ok"]:
            print(f"  [aviso] {c['name']}: {c['detail']}")

    body = {
        "token": token,
        "hostname": hostname,
        "os": pre["os"],
        "arch": pre["arch"],
        "cpu": pre["cpu"],
        "ram_mb": pre["ram_mb"],
        "disk_gb": pre["disk_gb"],
        "gpus": pre["gpus"],
        "runtime": pre["runtime"],
        "node_class": args.node_class,
        "capabilities": pre["capabilities"],
        "agent_version": "1.1",
    }

    print(f"Enrolling {hostname} ({args.node_class}) to {server}...")
    result = _http_request("POST", f"{server.rstrip('/')}/agent/enroll", body=body)

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    config = {
        "server": server,
        "node_id": result["node_id"],
        "credential": result["credential"],
        "node_class": args.node_class,
        "schedule": args.schedule or "",
        "idle_seconds": args.idle_seconds,
        "tunnel": not args.no_tunnel,
        "runtime": args.runtime,
        "advertise_host": args.advertise_host or "",
    }
    CONFIG_FILE.write_text(json.dumps(config, indent=2))
    CONFIG_FILE.chmod(0o600)

    print("Enrolled successfully!")
    print(f"  node_id: {result['node_id']}")
    print(f"  class:   {args.node_class}")
    print(f"  config:  {CONFIG_FILE}")


def _build_owner_policy(node_class: str, schedule_spec: str, idle_seconds: int) -> OwnerPolicy:
    policies: list = [ManualFlag()]
    windows = parse_schedule_windows(schedule_spec)
    if windows:
        policies.append(Schedule(windows))
    if node_class == "shared" and idle_seconds > 0:
        policies.append(LinuxIdle(idle_seconds=idle_seconds))
    return Combined(policies)


def cmd_run(args):
    """Ejecuta el loop del agente."""
    if not CONFIG_FILE.exists():
        print(f"Error: no config found at {CONFIG_FILE}", file=sys.stderr)
        print("Run 'nubecita-agent enroll' first.", file=sys.stderr)
        sys.exit(1)

    config = json.loads(CONFIG_FILE.read_text())
    server = args.server or config["server"]
    node_id = config["node_id"]
    credential = config["credential"]

    runtime_name = args.runtime or os.environ.get("NUBECITA_RUNTIME") or config.get("runtime", "auto")
    if runtime_name == "auto":
        pre = run_preflight()
        if pre["capabilities"].get("kvm") and pre["capabilities"].get("qemu"):
            runtime_name = "qemu"
        else:
            print("Error: no se detectó KVM/QEMU listo para runtime automático.", file=sys.stderr)
            for c in pre["checks"]:
                print(f"  - {c['name']}: {'OK' if c['ok'] else 'FALTA'} ({c['detail']})", file=sys.stderr)
            print("Para desarrollo sin KVM usá --runtime fake explícitamente.", file=sys.stderr)
            sys.exit(1)

    if runtime_name == "fake":
        runtime = FakeRuntime()
    elif runtime_name == "qemu":
        runtime = QemuRuntime()
    else:
        print(f"Unknown runtime: {runtime_name}", file=sys.stderr)
        sys.exit(1)

    node_class = args.node_class or config.get("node_class", "dedicated")
    schedule_spec = args.schedule if args.schedule is not None else config.get("schedule", "")
    idle_seconds = args.idle_seconds if args.idle_seconds is not None else int(config.get("idle_seconds", 300))
    owner_policy = _build_owner_policy(node_class, schedule_spec, idle_seconds)

    advertise_host = (
        getattr(args, "advertise_host", None)
        or os.environ.get("NUBECITA_ADVERTISE_HOST")
        or config.get("advertise_host", "")
    )
    tunnel_enabled = config.get("tunnel", True) if not args.no_tunnel else False

    agent = Agent(
        server,
        node_id,
        credential,
        runtime,
        advertise_host=advertise_host,
        owner_policy=owner_policy,
        tunnel_enabled=tunnel_enabled,
    )

    try:
        agent.run()
    except KeyboardInterrupt:
        print("\n[agent] stopping...")
        agent.stop()


def cmd_pause_now(args):
    """W6.1: Marca que el dueño está usando la máquina."""
    flag = ManualFlag()
    flag.pause()
    print("Owner flag activado — el agente reportará owner_active=True")


def cmd_resume_now(args):
    """W6.1: Marca que el dueño dejó de usar la máquina."""
    flag = ManualFlag()
    flag.resume()
    print("Owner flag desactivado — el agente reportará owner_active=False")


def main():
    parser = argparse.ArgumentParser(prog="nubecita-agent",
                                     description="Agente para nubecita")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # preflight
    p_pre = subparsers.add_parser("preflight", help="Verificar capacidades del host")
    p_pre.add_argument("--json", action="store_true", help="Salida JSON")

    # setup-gpu
    p_gpu = subparsers.add_parser(
        "setup-gpu", help="Detectar y preparar GPUs NVIDIA para VMs (IOMMU/VFIO)"
    )
    p_gpu.add_argument("--apply", action="store_true",
                       help="Escribir configuración de passthrough (requiere root)")
    p_gpu.add_argument("--json", action="store_true", help="Salida JSON")
    p_gpu.add_argument(
        "--force-active-display", action="store_true",
        help="Aplicar aunque la NVIDIA maneje el monitor (el equipo puede quedar sin video local)",
    )

    # enroll
    p_enroll = subparsers.add_parser("enroll", help="Enrolar el agente")
    p_enroll.add_argument("--server", required=True, help="URL del servidor nubecita")
    p_enroll.add_argument("--token", required=True, help="Token de enrolamiento")
    p_enroll.add_argument("--runtime", choices=["auto", "fake", "qemu"], default="auto",
                          help="Runtime a usar al arrancar el servicio (default: auto)")
    p_enroll.add_argument("--advertise-host", dest="advertise_host",
                          help="IP de salida a advertir para SSH (default: autodetectar)")
    p_enroll.add_argument("--class", dest="node_class", choices=["dedicated", "shared"],
                          default="dedicated", help="dedicated (24/7) o shared (dueño primero)")
    p_enroll.add_argument("--schedule", default="", help="Horarios de dueño activo (ej: 9-18,20-22)")
    p_enroll.add_argument("--idle-seconds", dest="idle_seconds", type=int, default=300,
                          help="Segundos de inactividad antes de habilitar VMs en modo shared")
    p_enroll.add_argument("--no-tunnel", action="store_true", help="Desactivar túnel SSH saliente")

    # run
    p_run = subparsers.add_parser("run", help="Ejecutar el agente")
    p_run.add_argument("--server", help="URL del servidor (override de config)")
    p_run.add_argument("--runtime", choices=["auto", "fake", "qemu"], help="Runtime a usar")
    p_run.add_argument("--advertise-host", dest="advertise_host",
                       help="IP de salida a advertir para SSH (default: autodetectar)")
    p_run.add_argument("--class", dest="node_class", choices=["dedicated", "shared"],
                       help="Override clase de nodo")
    p_run.add_argument("--schedule", default=None, help="Override ventanas horarias (ej: 9-18)")
    p_run.add_argument("--idle-seconds", dest="idle_seconds", type=int, default=None,
                       help="Override idle seconds")
    p_run.add_argument("--no-tunnel", action="store_true", help="Desactivar túnel SSH saliente")

    # W6.1: pause-now / resume-now
    subparsers.add_parser("pause-now", help="Indicar que el dueño está usando la máquina")
    subparsers.add_parser("resume-now", help="Indicar que el dueño dejó de usar la máquina")

    args = parser.parse_args()

    if args.command == "preflight":
        cmd_preflight(args)
    elif args.command == "setup-gpu":
        sys.exit(cmd_setup_gpu(args))
    elif args.command == "enroll":
        cmd_enroll(args)
    elif args.command == "run":
        cmd_run(args)
    elif args.command == "pause-now":
        cmd_pause_now(args)
    elif args.command == "resume-now":
        cmd_resume_now(args)


if __name__ == "__main__":
    main()
