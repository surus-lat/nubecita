"""FakeDriver: implementación en memoria para tests (W2+).

Este driver no hace llamadas reales a ningún backend; mantiene el estado
en memoria. Es útil para:
- Tests unitarios de app.py sin monkeypatching de pve_*
- Tests del scheduler y lifecycle
- Desarrollo local sin conexión a PVE

El FakeDriver es stateful: mantiene un dict de VMs con sus estados.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Optional

from .base import DriverError, Capabilities


@dataclass
class FakeVM:
    """Representa una VM en el FakeDriver."""
    vmid: int
    kind: str  # 'lxc' | 'qemu'
    status: str = "stopped"  # 'running' | 'stopped' | 'starting' | 'stopping'
    cpu: int = 1
    ram_mb: int = 1024
    disk_gb: int = 10
    gpu_mapping: Optional[str] = None


class FakeDriver:
    """Driver fake en memoria para tests.
    
    Implementa NodeDriver sin hacer llamadas reales.
    """
    kind = "fake"
    IMPLEMENTED = True
    
    def __init__(self, node_row: dict = None):
        node_row = node_row or {"id": "fake-1", "kind": "fake"}
        self._node_row = node_row
        self._node_id = node_row.get("id", "fake-1")
        self._node_name = "fake-node"
        
        # Estado en memoria
        self._vms: dict[int, FakeVM] = {}
        self._gpus: list[dict] = [
            {"addr": "0000:01:00.0", "model": "RTX A5000", "in_use_by": None, "mapping_id": None},
            {"addr": "0000:02:00.0", "model": "RTX 2080 Ti", "in_use_by": None, "mapping_id": None},
        ]
        self._next_vmid = 6100

        # Para verificar llamadas en tests
        self.calls: list[tuple] = []

        # H2: simulación de errores para tests
        self._fail_exists_map: bool = False
        self._fail_ensure_gone: bool = False
    
    @property
    def node_id(self) -> str:
        return self._node_id
    
    @property
    def node_name(self) -> str:
        return self._node_name
    
    def reset(self):
        """Resetea el estado (para tests)."""
        self._vms.clear()
        for g in self._gpus:
            g["in_use_by"] = None
            g["mapping_id"] = None
        self._next_vmid = 6100
        self.calls.clear()
    
    # ─── Consultas ────────────────────────────────────────────────────────
    
    async def exists_map(self, strict: bool = False) -> dict[str, str]:
        self.calls.append(("exists_map", strict))
        # H2: si está configurado para fallar y strict=True, lanzar error
        if self._fail_exists_map:
            if strict:
                raise DriverError(502, "backend unavailable (simulated)")
            return {}  # sin strict, devuelve vacío (bug que H2 corrige)
        return {str(vm.vmid): vm.kind for vm in self._vms.values()}
    
    async def detect_kind(self, vmid: int, fallback: str = "") -> str:
        self.calls.append(("detect_kind", vmid, fallback))
        vm = self._vms.get(vmid)
        return vm.kind if vm else "ninguno"
    
    async def status(self, vmid: int, kind: str = "") -> dict:
        self.calls.append(("status", vmid, kind))
        vm = self._vms.get(vmid)
        if not vm:
            return {"status": "absent"}
        return {"status": vm.status, "vmid": vmid}
    
    async def next_free_id(self, kind: str = "lxc", base: int = 6100,
                          limit: int = 200, used: set = None) -> int:
        self.calls.append(("next_free_id", kind, base, limit))
        used = used or set()
        for i in range(base, base + limit):
            if str(i) not in used and i not in self._vms:
                return i
        raise DriverError(500, "no hay vmid libre")
    
    # ─── Ciclo de vida ────────────────────────────────────────────────────
    
    async def create_vm(self, spec: dict) -> dict:
        """Crea una VM fake."""
        self.calls.append(("create_vm", spec))
        vmid = spec.get("vmid", self._next_vmid)
        self._next_vmid = max(self._next_vmid, vmid + 1)
        
        vm = FakeVM(
            vmid=vmid,
            kind=spec.get("kind", "lxc"),
            status="running",
            cpu=spec.get("cpu", 1),
            ram_mb=spec.get("ram_mb", 1024),
            disk_gb=spec.get("disk_gb", 10),
            gpu_mapping=spec.get("gpu_mapping"),
        )
        self._vms[vmid] = vm
        return {"vmid": vmid, "status": "running"}
    
    async def start(self, vmid: int, kind: str = "") -> dict:
        self.calls.append(("start", vmid, kind))
        vm = self._vms.get(vmid)
        if not vm:
            raise DriverError(404, f"VM {vmid} no existe")
        vm.status = "running"
        return {"vmid": vmid, "status": "running"}
    
    async def stop(self, vmid: int, kind: str = "") -> dict:
        self.calls.append(("stop", vmid, kind))
        vm = self._vms.get(vmid)
        if not vm:
            raise DriverError(404, f"VM {vmid} no existe")
        vm.status = "stopped"
        return {"vmid": vmid, "status": "stopped"}
    
    async def restart(self, vmid: int, kind: str = "") -> dict:
        self.calls.append(("restart", vmid, kind))
        vm = self._vms.get(vmid)
        if not vm:
            raise DriverError(404, f"VM {vmid} no existe")
        vm.status = "running"
        return {"vmid": vmid, "status": "running"}
    
    async def destroy(self, vmid: int, kind: str = "") -> None:
        self.calls.append(("destroy", vmid, kind))
        self._vms.pop(vmid, None)
    
    async def ensure_gone(self, vmid: int, kind: str = "") -> None:
        self.calls.append(("ensure_gone", vmid, kind))
        # H2: si está configurado para fallar, lanzar error
        if self._fail_ensure_gone:
            raise DriverError(502, "ensure_gone failed (simulated)")
        self._vms.pop(vmid, None)
    
    # ─── GPU ──────────────────────────────────────────────────────────────
    
    async def gpu_inventory(self) -> list:
        self.calls.append(("gpu_inventory",))
        return list(self._gpus)
    
    async def free_gpus(self) -> list[dict]:
        self.calls.append(("free_gpus",))
        return [g for g in self._gpus if g["in_use_by"] is None]
    
    async def claim_gpu(self, prefer_model: str = "") -> dict:
        self.calls.append(("claim_gpu", prefer_model))
        # Buscar una GPU libre
        free = [g for g in self._gpus if g["in_use_by"] is None]
        if prefer_model:
            matching = [g for g in free if g["model"] == prefer_model]
            if matching:
                free = matching + [g for g in free if g["model"] != prefer_model]
        if not free:
            raise DriverError(409, "no hay GPUs disponibles")
        g = free[0]
        mapping_id = f"cloud-gpu-{g['addr'].replace(':', '-').replace('.', '-')}"
        g["in_use_by"] = "pending"
        g["mapping_id"] = mapping_id
        return {"gpu": g, "mapping_id": mapping_id}
    
    async def release_gpu(self, mapping_id: str) -> None:
        self.calls.append(("release_gpu", mapping_id))
        for g in self._gpus:
            if g.get("mapping_id") == mapping_id:
                g["in_use_by"] = None
                g["mapping_id"] = None
                break
    
    # ─── Capacidad y salud ────────────────────────────────────────────────
    
    async def probe(self) -> dict:
        self.calls.append(("probe",))
        return {
            "node": self._node_name,
            "mem_used": 1024 * 1024 * 1024,
            "mem_total": 64 * 1024 * 1024 * 1024,
            "cpu_load_1min": 0.5,
        }
    
    # ─── Operaciones opcionales ───────────────────────────────────────────
    
    async def inject_ssh(self, vmid: int, keys: str) -> dict:
        self.calls.append(("inject_ssh", vmid, keys))
        return {"ok": True}

    async def write_cloudinit_snippet(self, vmid: int, content: str) -> str:
        self.calls.append(("write_cloudinit_snippet", vmid, content))
        return f"fake:snippets/nubecita-cd-{vmid}.yaml"

    async def inject_tmpfs_service(self, vmid: int) -> dict:
        self.calls.append(("inject_tmpfs_service", vmid))
        return {"ok": True}

    async def gpu_health(self) -> dict:
        self.calls.append(("gpu_health",))
        return dict(getattr(self, "_gpu_health_data", {}))
    
    async def exec_command(self, vmid: int, cmd: str) -> dict:
        self.calls.append(("exec_command", vmid, cmd))
        return {"stdout": "", "stderr": "", "exit_code": 0}
    
    # ─── Helpers para tests ───────────────────────────────────────────────
    
    def add_vm(self, vmid: int, kind: str = "lxc", status: str = "running", **kw) -> FakeVM:
        """Agrega una VM al estado (para setup de tests)."""
        vm = FakeVM(vmid=vmid, kind=kind, status=status, **kw)
        self._vms[vmid] = vm
        return vm
    
    def get_vm(self, vmid: int) -> Optional[FakeVM]:
        """Obtiene una VM (para verificación en tests)."""
        return self._vms.get(vmid)

    # ─── Operaciones adicionales (W2.5) ───────────────────────────────────

    def system_info(self) -> dict:
        self.calls.append(("system_info",))
        return {
            "status": "online",
            "cpu": 0.1,
            "memory_used": 1024 * 1024 * 1024,
            "memory_total": 64 * 1024 * 1024 * 1024,
            "disk_used": 100 * 1024 * 1024 * 1024,
            "disk_total": 1000 * 1024 * 1024 * 1024,
        }

    async def create_lxc(self, data: dict) -> dict:
        self.calls.append(("create_lxc", data))
        vmid = data.get("vmid", self._next_vmid)
        self._next_vmid = max(self._next_vmid, vmid + 1)
        vm = FakeVM(vmid=vmid, kind="lxc", status="running")
        self._vms[vmid] = vm
        return {"data": f"UPID:{self._node_id}:fake"}

    async def configure(self, vmid: int, kind: str, data: dict) -> dict:
        self.calls.append(("configure", vmid, kind, data))
        return {"data": f"UPID:{self._node_id}:config"}

    async def resize_disk(self, vmid: int, disk: str, size_gb: int) -> dict:
        self.calls.append(("resize_disk", vmid, disk, size_gb))
        return {"data": f"UPID:{self._node_id}:resize"}

    async def get_config(self, vmid: int, kind: str = "qemu") -> dict:
        self.calls.append(("get_config", vmid, kind))
        vm = self._vms.get(vmid)
        if not vm:
            return {}
        return {"cores": vm.cpu, "memory": vm.ram_mb}

    async def get_agent_interfaces(self, vmid: int) -> list:
        self.calls.append(("get_agent_interfaces", vmid))
        return []

    async def wait_task(self, upid: str, timeout: int = 180) -> dict:
        self.calls.append(("wait_task", upid, timeout))
        return {"exitstatus": "OK"}

    async def clone_qemu(self, template_vmid: int, new_vmid: int, name: str) -> dict:
        self.calls.append(("clone_qemu", template_vmid, new_vmid, name))
        vm = FakeVM(vmid=new_vmid, kind="qemu", status="stopped")
        self._vms[new_vmid] = vm
        return {"data": f"UPID:{self._node_id}:clone"}

    async def configure_qemu(self, vmid: int, data: dict) -> dict:
        self.calls.append(("configure_qemu", vmid, data))
        return {"data": f"UPID:{self._node_id}:config"}

    async def wait_config(self, vmid: int, expected: dict, timeout: int = 90) -> dict:
        self.calls.append(("wait_config", vmid, expected, timeout))
        return expected

    async def export_vm(self, vmid: int, kind: str = "", dest_path: Optional[str] = None) -> dict:
        import os, tempfile
        self.calls.append(("export_vm", vmid, kind))
        vm = self._vms.get(vmid)
        if not vm:
            raise DriverError(404, f"VM {vmid} no existe en FakeDriver")
        out = dest_path or os.path.join(tempfile.gettempdir(), f"nubecita-vm-{vmid}.qcow2")
        # Cabecera mínima QCOW2 (QFI\xfb v3) para tests de salida verificada (SCS)
        header = b"QFI\xfb" + (3).to_bytes(4, "big") + b"\x00" * 64
        try:
            with open(out, "wb") as f:
                f.write(header)
        except OSError:
            # Residual de otro usuario en el tempdir compartido (corrió el
            # gate como root y ahora corre como cideploy): path único.
            fd, out = tempfile.mkstemp(prefix=f"nubecita-vm-{vmid}-",
                                       suffix=".qcow2",
                                       dir=tempfile.gettempdir())
            with os.fdopen(fd, "wb") as f:
                f.write(header)
        return {"vmid": vmid, "format": "qcow2", "path": out, "size_bytes": len(header)}


# El FakeDriver se registra en registry._init_drivers()
