"""Protocol NodeDriver + Capabilities (W2).

Define la interfaz que todos los drivers de backend deben implementar.
Las operaciones son las que app.py usa hoy contra PVE, extraídas del
mapeo de call-sites (map-nubecita-B-dry.md §1.1).

La interfaz es ASYNC porque la mayoría de operaciones son I/O-bound
(llamadas HTTP a APIs de hipervisores).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Optional, Protocol, runtime_checkable


@dataclass(frozen=True)
class Capabilities:
    """Capacidades estáticas de un nodo (declaradas en la fila `nodes`).
    
    El scheduler usa esto para filtrar nodos candidatos ANTES de llamar
    al driver. Es información estática que no cambia durante la vida
    del nodo (salvo que el admin la actualice).
    """
    # Tipos de recursos soportados
    kinds: frozenset[str] = frozenset({"vm", "container"})
    
    # GPU: vendor (ej "nvidia") y cantidad total
    gpu_vendor: str = ""
    gpu_count: int = 0
    
    # Sistema operativo y arquitectura del nodo
    os: str = "linux"
    arch: str = "x86_64"
    
    # Si el nodo puede perder recursos en cualquier momento (ej: PC de aula)
    interruptible: bool = False
    
    # Alcance de red: direct (misma LAN), overlay (VPN/túnel), federated (otra nubecita)
    network_reach: Literal["direct", "overlay", "federated"] = "direct"


class DriverError(Exception):
    """Error de driver que app.py traduce a HTTPException en UN lugar.
    
    status_code: el HTTP status a devolver (502 para errores de backend,
                 409 para conflictos, etc.)
    detail: mensaje para el usuario/admin
    http_status: HTTP status REAL del backend (PVE/Incus) cuando el driver
                 habla con una API — permite distinguir 404 (recurso
                 inexistente) de errores transitorios (5xx/race). El
                 llamador NO debe asumir que un error de transporte
                 significa "el recurso no existe".
    """
    def __init__(self, status_code: int, detail: str, http_status: Optional[int] = None):
        super().__init__(detail)
        self.status_code = status_code
        self.http_status = http_status
        self.detail = detail


@runtime_checkable
class NodeDriver(Protocol):
    """Interfaz de driver para un nodo de backend.
    
    Implementaciones:
    - ProxmoxDriver: PVE actual (pve-1)
    - HarvesterProvider: KubeVirt (IMPLEMENTED=False hoy)
    - FakeDriver: tests
    - AgentDriver: W5 (agente multi-OS)
    - FederatedDriver: W7
    """
    
    # ─── Propiedades ──────────────────────────────────────────────────────
    
    @property
    def node_id(self) -> str:
        """ID del nodo (ej: 'pve-1')."""
        ...
    
    @property
    def node_name(self) -> str:
        """Nombre del nodo en el backend (ej: 'proxmox' para PVE_NODE)."""
        ...
    
    # ─── Ciclo de vida de VMs ─────────────────────────────────────────────
    
    async def create_vm(self, spec: dict) -> dict:
        """Crea una VM según spec y devuelve {vmid, ...}.
        
        spec contiene: vmid, name, cpu, ram_mb, disk_gb, ip, ssh_keys,
                       gpu_mapping (si aplica), template, etc.
        
        Returns: {"vmid": int, "status": str, "ssh_url": str|None, ...}
        Raises: DriverError si falla
        """
        ...
    
    async def start(self, vmid: int, kind: str = "") -> dict:
        """Arranca una VM/container.
        
        kind: 'qemu' | 'lxc' (el driver puede detectarlo si está vacío)
        Returns: {"vmid": int, "status": str}
        """
        ...
    
    async def stop(self, vmid: int, kind: str = "") -> dict:
        """Detiene una VM/container (graceful).
        
        Returns: {"vmid": int, "status": str}
        """
        ...
    
    async def restart(self, vmid: int, kind: str = "") -> dict:
        """Reinicia una VM/container.
        
        Returns: {"vmid": int, "status": str}
        """
        ...
    
    async def status(self, vmid: int, kind: str = "") -> dict:
        """Estado actual de una VM/container.
        
        Returns: {"status": str, ...} donde status es 'running'|'stopped'|'absent'|...
        """
        ...
    
    async def destroy(self, vmid: int, kind: str = "") -> None:
        """Destruye una VM/container (stop + delete).
        
        No falla si ya no existe.
        """
        ...
    
    async def ensure_gone(self, vmid: int, kind: str = "") -> None:
        """Garantiza que la VM/container no existe (stop + delete + verify).
        
        Raises: DriverError si no se puede eliminar tras reintentos
        """
        ...
    
    # ─── Consultas ────────────────────────────────────────────────────────
    
    async def exists_map(self, strict: bool = False) -> dict[str, str]:
        """Mapa vmid(str)->kind de lo que existe en el backend.
        
        strict: si True, propaga errores del backend (para reconcile)
        Returns: {"6100": "lxc", "6101": "qemu", ...}
        """
        ...
    
    async def detect_kind(self, vmid: int, fallback: str = "") -> str:
        """Kind REAL del vmid en el backend ('qemu'/'lxc'/'ninguno')."""
        ...
    
    async def next_free_id(self, kind: str = "lxc", base: int = 6100, 
                          limit: int = 200, used: set = None) -> int:
        """Siguiente vmid libre en el rango [base, base+limit).
        
        used: set de vmids ya ocupados en el ledger (el driver verifica
              que tampoco exista en el backend)
        Raises: DriverError si no hay vmid libre
        """
        ...
    
    # ─── GPU ──────────────────────────────────────────────────────────────
    
    async def free_gpus(self) -> list[dict]:
        """Lista de GPUs libres en el nodo.
        
        Returns: [{"addr": str, "model": str, "in_use_by": None}, ...]
        """
        ...
    
    async def claim_gpu(self, prefer_model: str = "") -> dict:
        """Reserva una GPU libre y devuelve {gpu, mapping_id}.
        
        prefer_model: si se indica, intenta primero una de ese modelo
        Raises: DriverError(409) si no hay GPUs libres
        """
        ...
    
    async def release_gpu(self, mapping_id: str) -> None:
        """Libera una GPU reservada."""
        ...
    
    # ─── Capacidad y salud ────────────────────────────────────────────────
    
    async def probe(self) -> dict:
        """Estado del nodo (CPU/RAM/disco usado, salud).
        
        Returns: {"node": str, "mem_used": int, "mem_total": int, 
                  "cpu_load_1min": float, ...}
        """
        ...
    
    # ─── Operaciones opcionales (SSH/cloud-init) ──────────────────────────
    
    async def inject_ssh(self, vmid: int, keys: str) -> dict:
        """Inyecta claves SSH en la VM (LXC: pct push; QEMU: cloud-init).
        
        No todos los drivers lo soportan; puede ser no-op.
        """
        ...
    
    async def exec_command(self, vmid: int, cmd: str) -> dict:
        """Ejecuta un comando en la VM (si el driver lo soporta).

        Returns: {"stdout": str, "stderr": str, "exit_code": int}
        """
        ...

    # ─── Operaciones de host (deslock PVE: el transporte vive en el driver) ──
    # Antes app.py hablaba directo con el worker del host PVE (INJECT_HOST /
    # INJECT_TOKEN) para estas tres cosas. Son escape hatches de PVE: la API
    # REST de PVE no puede escribir archivos dentro de un LXC, no tiene la
    # opción 'cloudinit' en /qemu/{vmid}/config (F-048) y el cloudapi (LXC)
    # no ve el sysfs de las GPUs del host. Cada driver las resuelve con su
    # mecanismo nativo o con su equivalente:
    #   - proxmox: worker cloud-inject (root en el nodo PVE)
    #   - agent:   comandos al agente del nodo (user-data en create(), etc.)
    #   - fake:    registran la llamada (tests)
    # Semántica de error: DriverError(502) si el mecanismo falla, 501 si el
    # backend no tiene equivalente. app.py traduce a HTTPException.

    async def write_cloudinit_snippet(self, vmid: int, content: str) -> str:
        """Provee el user-data cloud-init de una VM y devuelve su referencia.

        PVE: escribe un snippet en el storage del host vía el worker y devuelve
        el volid para `cicustom` (p.ej. 'STORAGE:snippets/nubecita-cd-6100.yaml').
        Otros backends: implementarlo si tienen mecanismo equivalente; si no,
        DriverError(501) con mensaje claro.
        """
        ...

    async def inject_tmpfs_service(self, vmid: int) -> dict:
        """(LXC en PVE) Inyecta tmpfs-limits.service vía el worker del host.

        systemd dimensiona /dev/shm, /run y /run/user/0 contra la RAM del HOST
        antes de que lxcfs sirva el valor del container; el service remonta los
        tmpfs a proporción de la RAM real del container en cada boot.
        No-op ({"ok": True, "skipped": True}) en backends donde no aplica.
        """
        ...

    async def gpu_health(self) -> dict:
        """Salud eléctrica de las GPUs del nodo: {addr: {"alive": bool, ...}}.

        Fail-open: {} si el backend no lo soporta o la probe falla — nunca
        castigar al pool de GPUs por un monitor caído.
        """
        ...

    # ─── Operaciones adicionales (W2.5) ───────────────────────────────────

    async def system_info(self) -> dict:
        """Estado del nodo para /admin/system (sync)."""
        ...

    async def create_lxc(self, data: dict) -> dict:
        """Crea un contenedor LXC con los datos dados."""
        ...

    async def create_qemu_gpu(self, vmid: int, name: str, cpu: int, ram_mb: int,
                              disk_gb: int, mapping_id: str, ssh_keys: list,
                              ip: str, gw: str, bridge: str,
                              template_vmid: int, storage: str) -> str:
        """Crea una VM QEMU con GPU. Devuelve el status observado."""
        ...

    async def wait_task(self, upid: str, timeout: int = 180) -> dict:
        """Espera el UPID hasta terminarse (para backends con tareas async).

        Contratos: éxito → status final; tarea fallida → DriverError (PVE
        reporta el texto del error en exitstatus); timeout de espera → lo
        último visto (puede ser {}): los consumidores que dependen del
        resultado verifican el estado final por su cuenta.
        """
        ...

    async def get_config(self, vmid: int, kind: str = "qemu") -> dict:
        """Obtiene la configuración de una VM/LXC."""
        ...

    async def configure(self, vmid: int, kind: str, data: dict) -> dict:
        """Configura una VM/LXC existente."""
        ...

    async def resize_disk(self, vmid: int, disk: str, size_gb: int) -> dict:
        """Redimensiona un disco de VM."""
        ...

    async def get_agent_interfaces(self, vmid: int) -> list:
        """Obtiene las interfaces de red del agente QEMU."""
        ...
