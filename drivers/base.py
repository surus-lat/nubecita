"""Protocol NodeDriver + Capabilities (W2): interfaz async que implementan
todos los drivers de backend."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Optional, Protocol, runtime_checkable


@dataclass(frozen=True)
class Capabilities:
    """Capacidades estáticas de un nodo (fila `nodes`); el scheduler filtra con esto."""
    kinds: frozenset[str] = frozenset({"vm", "container"})
    gpu_vendor: str = ""
    gpu_count: int = 0
    os: str = "linux"
    arch: str = "x86_64"
    interruptible: bool = False
    network_reach: Literal["direct", "overlay", "federated"] = "direct"


class DriverError(Exception):
    """status_code: HTTP a devolver (502 backend, 409 conflicto, ...);
    http_status: HTTP REAL del backend — el llamador NO debe asumir que un
    error de transporte significa 'el recurso no existe'."""
    def __init__(self, status_code: int, detail: str, http_status: Optional[int] = None):
        super().__init__(detail)
        self.status_code = status_code
        self.http_status = http_status
        self.detail = detail


@runtime_checkable
class NodeDriver(Protocol):
    @property
    def node_id(self) -> str:
        ...

    @property
    def node_name(self) -> str:
        ...

    async def create_vm(self, spec: dict) -> dict:
        ...

    async def start(self, vmid: int, kind: str = "") -> dict:
        ...

    async def stop(self, vmid: int, kind: str = "") -> dict:
        ...

    async def restart(self, vmid: int, kind: str = "") -> dict:
        ...

    async def status(self, vmid: int, kind: str = "") -> dict:
        ...

    async def destroy(self, vmid: int, kind: str = "") -> None:
        ...

    async def ensure_gone(self, vmid: int, kind: str = "") -> None:
        ...

    async def exists_map(self, strict: bool = False) -> dict[str, str]:
        ...

    async def detect_kind(self, vmid: int, fallback: str = "") -> str:
        ...

    async def next_free_id(self, kind: str = "lxc", base: int = 6100,
                           limit: int = 200, used: set = None) -> int:
        ...

    async def free_gpus(self) -> list[dict]:
        ...

    async def claim_gpu(self, prefer_model: str = "", avoid_addrs: set | None = None) -> dict:
        ...

    async def release_gpu(self, mapping_id: str) -> None:
        ...

    async def probe(self) -> dict:
        ...

    async def inject_ssh(self, vmid: int, keys: str) -> dict:
        ...

    async def exec_command(self, vmid: int, cmd: str) -> dict:
        ...

    # Operaciones de host (escape hatches): escribir archivos en el guest,
    # user-data cloud-init a VMs clonadas, salud eléctrica de GPUs del host.
    # Error: DriverError(502) si el mecanismo falla, 501 si el backend no
    # tiene equivalente. app.py traduce a HTTPException.

    async def write_cloudinit_snippet(self, vmid: int, content: str) -> str:
        ...

    async def inject_tmpfs_service(self, vmid: int) -> dict:
        ...

    async def gpu_health(self) -> dict:
        ...

    async def system_info(self) -> dict:
        ...

    async def create_lxc(self, data: dict) -> dict:
        ...

    async def create_qemu_gpu(self, vmid: int, name: str, cpu: int, ram_mb: int,
                              disk_gb: int, mapping_id: str, ssh_keys: list,
                              ip: str, gw: str, bridge: str,
                              template_vmid: int, storage: str) -> str:
        ...

    async def wait_task(self, upid: str, timeout: int = 180) -> dict:
        ...

    async def get_config(self, vmid: int, kind: str = "qemu") -> dict:
        ...

    async def configure(self, vmid: int, kind: str, data: dict) -> dict:
        ...

    async def resize_disk(self, vmid: int, disk: str, size_gb: int) -> dict:
        ...

    async def get_agent_interfaces(self, vmid: int) -> list:
        ...