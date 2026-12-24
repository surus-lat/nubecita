# Cómo escribir un driver nuevo para nubecita

Este documento explica cómo implementar un `NodeDriver` para agregar un nuevo
tipo de backend a nubecita (ej: agente multi-OS, Harvester, federación).

## Arquitectura

```
app.py
  ↓
drivers/registry.py  →  driver_for(node_row) → NodeDriver
  ↓
drivers/proxmox.py   →  ProxmoxDriver (pve-1)
drivers/fake.py      →  FakeDriver (tests)
[tu_driver.py]       →  TuDriver (nuevo backend)
```

El scheduler elige el nodo basado en capacidad/labels/status. Una vez elegido,
`driver_for(node_row)` devuelve el driver adecuado según `nodes.kind`.

## Paso a paso

### 1. Crear tu driver

```python
# drivers/agent.py
from __future__ import annotations
from .base import DriverError

class AgentDriver:
    """Driver para el agente multi-OS (W5)."""
    kind = "agent"
    IMPLEMENTED = True  # False si aún no está listo para producción
    
    def __init__(self, node_row: dict):
        self._node_row = node_row
        self._node_id = node_row.get("id", "")
        self._endpoint = node_row.get("endpoint", "")
    
    @property
    def node_id(self) -> str:
        return self._node_id
    
    @property
    def node_name(self) -> str:
        return self._node_id  # El agente no tiene un "node_name" separado
    
    # ─── Operaciones requeridas ───────────────────────────────────────────
    
    async def exists_map(self, strict: bool = False) -> dict[str, str]:
        """vmid(str)->kind de lo que existe en el backend."""
        # Consultar al agente
        ...
    
    async def detect_kind(self, vmid: int, fallback: str = "") -> str:
        """Kind del vmid ('vm'/'container'/'ninguno')."""
        ...
    
    async def status(self, vmid: int, kind: str = "") -> dict:
        """Estado de un recurso."""
        ...
    
    async def start(self, vmid: int, kind: str = "") -> dict:
        """Arranca un recurso."""
        ...
    
    async def stop(self, vmid: int, kind: str = "") -> dict:
        """Detiene un recurso."""
        ...
    
    async def ensure_gone(self, vmid: int, kind: str = "") -> None:
        """Elimina un recurso (idempotente)."""
        ...
    
    # ─── GPU (opcional) ───────────────────────────────────────────────────
    
    async def free_gpus(self) -> list[dict]:
        """GPUs libres (vacío si el backend no tiene GPUs)."""
        return []
    
    async def claim_gpu(self, prefer_model: str = "") -> dict:
        raise DriverError(409, "este backend no tiene GPUs")
    
    async def release_gpu(self, mapping_id: str) -> None:
        pass
    
    # ─── Capacidad ────────────────────────────────────────────────────────
    
    async def probe(self) -> dict:
        """Estado del nodo (CPU/RAM/disco)."""
        ...
```

### 2. Registrar en el registry

Edita `drivers/registry.py`:

```python
def _init_drivers():
    from .proxmox import ProxmoxDriver
    register_driver_class("pve", ProxmoxDriver)
    
    from .fake import FakeDriver
    register_driver_class("fake", FakeDriver)
    
    # Tu nuevo driver
    from .agent import AgentDriver
    register_driver_class("agent", AgentDriver)
```

### 3. Agregar nodo en la DB

```sql
INSERT INTO nodes (id, kind, endpoint, status)
VALUES ('agent-1', 'agent', 'https://mi-agente:8080', 'offline');
```

El status `offline` evita que el scheduler lo elija hasta que esté probado.

### 4. Probar

```bash
# El test del driver
python -m pytest test_drivers.py -v

# E2E (manual): crear un nodo y una VM
curl -X POST /admin/nodes -d '{"id": "agent-1", "kind": "agent", ...}'
curl -X PUT /admin/nodes/agent-1 -d '{"status": "online"}'
curl -X POST /vm -d '{"cpu": 2, "ram_gb": 4, "disk_gb": 20}'
```

## El Protocol NodeDriver

Ver `drivers/base.py` para la lista completa de métodos. Los esenciales son:

| Método | Propósito |
|--------|-----------|
| `exists_map()` | Mapa de recursos existentes |
| `status()` | Estado de un recurso |
| `start()` / `stop()` | Control del ciclo de vida |
| `ensure_gone()` | Eliminación garantizada |
| `probe()` | Salud del nodo |

Métodos opcionales (pueden devolver vacío/no-op):
- `free_gpus()`, `claim_gpu()`, `release_gpu()` — para backends con GPU
- `inject_ssh()`, `exec_command()` — para backends que lo soporten

### Operaciones de host (deslock PVE)

Tres operaciones cubren escape hatches de que el backend no expone por su API
(archivos dentro de un guest, user-data cloud-init en VMs clonadas de
plantilla, salud eléctrica de GPUs del host). app.py NO las llama directo:
resuelve el driver del nodo (`_driver_for_vmid` / `_driver_for_node`) y
delega; el transporte vive en cada driver:

| Método | proxmox | agent | incus | fake |
|--------|---------|-------|-------|------|
| `write_cloudinit_snippet(vmid, content) -> volid` | worker del host `/snippet` (F-048: PVE no tiene la opción `cloudinit` en `/qemu/{vmid}/config`) | 501: el user-data se aplica en `create()` | 501: user-data en la config de instancia | registra la llamada |
| `inject_tmpfs_service(vmid)` | worker `/tmpfs` (tmpfs sized contra la RAM del host) | no-op | no-op | registra |
| `gpu_health() -> {addr: {alive,…}}` | worker `/gpu_health` (sysfs del host; fail-open `{}`) | `{}` | `{}` | configurable |

El worker `cloud-inject` (`worker/inject_worker.py`, root en el nodo PVE) es
un detalle de implementación de `ProxmoxDriver`: lee `INJECT_HOST`/`INJECT_TOKEN`
del env en cada llamada. El ratchet (`scripts/ratchet_pve_calls.py`,
`count_worker_refs`) penaliza esas dos constantes fuera de `drivers/` para
que el lock-in no regres: si tu backend no tiene equivalente, devolvé
`DriverError(501)` o no-op — nunca un HTTP directo a PVE desde app.py.

## Errores

Usa `DriverError(status_code, detail)` para errores:

```python
raise DriverError(502, "el agente no responde")  # Error de backend
raise DriverError(409, "no hay capacidad")       # Conflicto
raise DriverError(404, "VM no existe")           # No encontrado
```

app.py traduce `DriverError` a `HTTPException` automáticamente.

## El scheduler

El scheduler (`scheduler.py`) filtra nodos por:
1. `status == 'online'`
2. `driver.IMPLEMENTED == True`
3. Capacidad (cpu/ram/disco)
4. GPU (si se pide)
5. Labels (class=dedicated/shared, origin=local/federated)

Tu driver solo necesita existir y tener `IMPLEMENTED = True`. El resto
lo maneja el scheduler basado en la fila `nodes`.
