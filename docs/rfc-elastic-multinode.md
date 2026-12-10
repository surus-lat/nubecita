# RFC: Contenedores Elásticos Multinodo (Etapa 3)

**Estado**: DRAFT  
**Autor**: SURUS Agent  
**Fecha**: 2026-12-10  
**Issue**: #19 (issue pendiente de crear)

## Resumen Ejecutivo

Extender nubecita para distribuir servicios de contenedores (`/service`) en múltiples nodos del cluster, incluyendo GPU, manteniendo la UX actual (el usuario solo pide recursos, nunca elige nodo).

### Cambios principales

1. **Scheduler** (`scheduler.py`): agregar `schedule_container()` para bin-packing de réplicas multinodo
2. **Agente** (`nubecita_agent.py`): handlers de contenedores (create/delete/scale/stats)  
3. **Driver federado** (`FederatedContainerDriver`): ruteo de operaciones a agentes remotos
4. **Red overlay**: túnel HTTP via agentes existentes para ingress L7 (Caddy)
5. **GPU passthrough**: integración con claim/release en agentes

---

## 1. Arquitectura Actual vs. Propuesta

### Estado actual (Etapa 2)

```
                                   ┌─────────────────────────┐
                                   │  API (app.py)           │
                                   │  ├─ VM placement OK     │
                                   │  └─ Contenedores LOCAL  │◄─── DockerContainerDriver
                                   └─────────────────────────┘
                                              │
                    ┌─────────────────────────┼─────────────────────────┐
                    │                         │                         │
            ┌───────▼───────┐         ┌──────▼──────┐         ┌────────▼────────┐
            │ Nodo A        │         │ Nodo B      │         │ Nodo C          │
            │ (AgentDriver) │         │ (Proxmox)   │         │ (AgentDriver)   │
            │ ✅ VMs        │         │ ✅ VMs      │         │ ✅ VMs + GPU    │
            │ ❌ Containers │         │ ✅ LXC      │         │ ❌ Containers   │
            └───────────────┘         └─────────────┘         └─────────────────┘
```

**Problema**: `/service` corre solo en el host de la API (nodo main), desperdiciando capacidad de compute en nodos remotos.

### Arquitectura propuesta (Etapa 3)

```
                                   ┌──────────────────────────────────────┐
                                   │  API (app.py)                        │
                                   │  ├─ FederatedContainerDriver         │
                                   │  │   └─ rutea a AgentDriver correcto │
                                   │  └─ Scheduler.schedule_container()   │
                                   │      (bin-pack replicas -> nodes)    │
                                   └────────────────┬─────────────────────┘
                                                    │
                    ┌───────────────────────────────┼───────────────────────────┐
                    │                               │                           │
            ┌───────▼───────┐             ┌────────▼────────┐         ┌────────▼────────┐
            │ Nodo A        │             │ Nodo B          │         │ Nodo C (GPU)    │
            │ ✅ VMs        │             │ ✅ VMs          │         │ ✅ VMs + GPU    │
            │ ✅ Containers │             │ ✅ Containers   │         │ ✅ Containers   │
            │   (Python     │             │   (vía WS)      │         │   + GPU lease   │
            │    agent)     │             │                 │         │                 │
            └───────────────┘             └─────────────────┘         └─────────────────┘
                    │                               │                           │
                    └───────────────────────────────┴───────────────────────────┘
                                                    │
                                        Túnel HTTP via agentes
                                        (para ingress L7 desde Caddy)
```

---

## 2. Cambios en `scheduler.py`

### 2.1 Nueva función `schedule_container()`

```python
@dataclass(frozen=True)
class ContainerRequest:
    cpu: int
    ram_mb: int
    replicas: int
    gpus: int = 0  # cantidad de GPUs por réplica
    gpu_model: str = ""
    anti_affinity: bool = False  # spread replicas entre nodos

@dataclass
class ContainerDecision:
    placements: list[tuple[str, list[int]]]  # [(node_id, [replica_indices])]
    rejected: list
    score: Optional[tuple] = None

def schedule_container(cands: Iterable[Candidate], req: ContainerRequest) -> ContainerDecision:
    """Scheduler de contenedores con soporte para multiple replicas y anti-affinity.
    
    Estrategia:
      1. Filtrar nodos que pueden alojar AL MENOS 1 réplica
      2. Si anti_affinity=True, spread uniforme (round-robin hasta agotar capacidad)
      3. Si anti_affinity=False, bin-packing (llenar nodos primero)
      4. Retornar lista de placements [(node_id, [0,1,2])] indicando qué réplicas van a qué nodo
    """
    cands = list(cands)
    rejected, ok = [], []
    
    # Filtro duro: cada nodo debe poder alojar al menos 1 réplica
    for c in cands:
        why = hard_filter_container(c, req)
        if why:
            rejected.append((c.node.get("id"), why))
        else:
            ok.append(c)
    
    if not ok:
        raise NoNodeAvailable(503, "no hay nodos operativos", rejected)
    
    # Sortear por score (menor es mejor)
    ok.sort(key=lambda c: score_container(c, req))
    
    placements = []
    if req.anti_affinity:
        # Round-robin: 1 replica por nodo hasta acabar
        idx = 0
        for rep in range(req.replicas):
            node = ok[idx % len(ok)]
            # Verificar capacidad antes de asignar
            if can_fit_replica(node, req):
                node_id = node.node.get("id")
                # Buscar el placement del nodo o crearlo
                placement = next((p for p in placements if p[0] == node_id), None)
                if placement:
                    placement[1].append(rep)
                else:
                    placements.append((node_id, [rep]))
            idx += 1
    else:
        # Bin-packing: llenar nodos hasta el tope
        remaining = req.replicas
        for node in ok:
            if remaining == 0:
                break
            capacity = node_capacity_for_replicas(node, req)
            to_place = min(remaining, capacity)
            if to_place > 0:
                node_id = node.node.get("id")
                indices = list(range(req.replicas - remaining, req.replicas - remaining + to_place))
                placements.append((node_id, indices))
                remaining -= to_place
        
        if remaining > 0:
            raise NoNodeAvailable(409, f"solo se pudieron ubicar {req.replicas - remaining} de {req.replicas} replicas", rejected)
    
    return ContainerDecision(placements=placements, rejected=rejected)
```

### 2.2 Helpers para capacidad de réplicas

```python
def hard_filter_container(c: Candidate, req: ContainerRequest) -> Optional[str]:
    """Verifica si el nodo PUEDE alojar AL MENOS 1 réplica."""
    n = c.node
    if n.get("status") != "online":
        return f"status {n.get('status')}"
    if not c.implemented:
        return f"provider {n.get('kind')} no operativo"
    
    # Capacidad para 1 réplica
    for key, cap_col, label in _CAP_FIELDS:
        cap = n.get(cap_col)
        if cap is not None:
            needed = req.cpu if key == "cpu" else (req.ram_mb if key == "ram_mb" else 0)
            if (c.assigned.get(key) or 0) + needed > cap:
                return f"sin capacidad {label} para 1 réplica"
    
    # GPU si se pide
    if req.gpus > 0 and (c.free_gpus is None or c.free_gpus < req.gpus):
        return f"sin {req.gpus} GPU(s) libre(s)"
    
    return None

def node_capacity_for_replicas(node: Candidate, req: ContainerRequest) -> int:
    """Cuántas réplicas puede alojar este nodo sin GPU."""
    capacities = []
    for key, cap_col, _ in _CAP_FIELDS:
        cap = node.node.get(cap_col)
        if cap:
            needed = req.cpu if key == "cpu" else (req.ram_mb if key == "ram_mb" else 0)
            free = cap - (node.assigned.get(key) or 0)
            if needed > 0:
                capacities.append(free // needed)
    return min(capacities) if capacities else 0

def score_container(c: Candidate, req: ContainerRequest) -> tuple:
    """Score para contenedores: mismo criterio que VMs pero adaptado."""
    federated = c.labels.get("origin", "local") == "federated"
    shared = c.labels.get("class", "dedicated") == "shared"
    has_gpu = bool(c.node.get("gpus")) or bool(c.free_gpus)
    wastes_gpu = (req.gpus == 0) and has_gpu
    # Ocupación tras 1 réplica (aproximado)
    ratio_after = _ratio(c, Request(cpu=req.cpu, ram_mb=req.ram_mb, disk_gb=0))
    return (int(federated), int(shared), int(wastes_gpu), round(ratio_after, 4), str(c.node.get("id")))
```

---

## 3. Cambios en `nubecita_agent.py`

### 3.1 Nuevos handlers para contenedores

Agregar al final del protocolo `Agent` (después de los handlers de VMs):

```python
def container_create(self, job_id: str, replica_idx: int, image: str, cpu: int, ram_mb: int, 
                     port: int, env: dict, gpus: int = 0, mapping_id: str = "") -> dict:
    """Handler para crear un contenedor (1 réplica).
    
    Args:
        job_id: ID del servicio (mismo para todas las réplicas)
        replica_idx: índice de esta réplica (0, 1, 2...)
        image: imagen Docker (ej: "nginx:alpine")
        cpu, ram_mb: recursos
        port: puerto interno del contenedor
        env: dict de variables de entorno
        gpus: cantidad de GPUs (0 o 1 por réplica)
        mapping_id: ID del lease de GPU si gpus > 0
    
    Returns:
        {"container_id": "nb-{job_id}-{replica_idx}", "host_port": 32768, "status": "running"}
    """
    import docker  # lazy import
    
    client = docker.from_env()
    cname = f"nb-{job_id}-{replica_idx}"
    
    kwargs = {
        "image": image,
        "name": cname,
        "detach": True,
        "restart_policy": {"Name": "unless-stopped"},
        "cpu_period": 100000,
        "cpu_quota": cpu * 100000,
        "mem_limit": f"{ram_mb}m",
        "ports": {f"{port}/tcp": None},  # puerto dinámico
        "environment": env,
        "labels": {
            "nubecita.service": job_id,
            "nubecita.replica": str(replica_idx),
            "nubecita.port": str(port),
        },
    }
    
    if gpus > 0 and mapping_id:
        # GPU passthrough via device_requests
        kwargs["device_requests"] = [
            docker.types.DeviceRequest(device_ids=[mapping_id], capabilities=[['gpu']])
        ]
    
    container = client.containers.run(**kwargs)
    
    # Leer el puerto del host asignado
    container.reload()
    host_port = container.ports.get(f"{port}/tcp", [{}])[0].get("HostPort", 0)
    
    return {
        "container_id": cname,
        "host_port": int(host_port) if host_port else 0,
        "status": "running",
        "node_id": self.node_id,
    }

def container_delete(self, job_id: str, replica_idx: int) -> dict:
    """Elimina un contenedor."""
    import docker
    
    client = docker.from_env()
    cname = f"nb-{job_id}-{replica_idx}"
    
    try:
        container = client.containers.get(cname)
        container.remove(force=True)
        return {"container_id": cname, "status": "deleted"}
    except docker.errors.NotFound:
        return {"container_id": cname, "error": "not found"}

def container_scale(self, job_id: str, new_replicas: list[int]) -> dict:
    """Escala las réplicas de un servicio en ESTE nodo.
    
    Args:
        job_id: ID del servicio
        new_replicas: lista de índices de réplicas que DEBEN estar en este nodo
                     Ej: [0, 2, 5] significa que solo las réplicas 0, 2 y 5 viven acá
    
    Returns:
        {"created": [...], "deleted": [...]}
    """
    import docker
    
    client = docker.from_env()
    existing = client.containers.list(all=True, filters={"label": f"nubecita.service={job_id}"})
    existing_indices = {int(c.labels.get("nubecita.replica", -1)): c.name for c in existing}
    
    to_create = set(new_replicas) - set(existing_indices.keys())
    to_delete = set(existing_indices.keys()) - set(new_replicas)
    
    created, deleted = [], []
    
    for idx in to_delete:
        cname = existing_indices[idx]
        try:
            c = client.containers.get(cname)
            c.remove(force=True)
            deleted.append(cname)
        except docker.errors.NotFound:
            pass
    
    # Para crear nuevas réplicas necesitamos la spec original del servicio
    # Esto requiere que el agente tenga acceso a la spec o se la pasen como parámetro
    # Por ahora retornamos solo los deleted; el create se hace via container_create separado
    
    return {"created": created, "deleted": deleted}

def container_stats(self, job_id: str) -> dict:
    """Métricas de contenedores de un servicio en este nodo."""
    import docker
    
    client = docker.from_env()
    containers = client.containers.list(filters={"label": f"nubecita.service={job_id}"})
    
    stats = []
    for c in containers:
        s = c.stats(stream=False)
        cpu_pct = 0.0
        mem_mb = 0.0
        
        if 'cpu_stats' in s and 'precpu_stats' in s:
            cpu_delta = s['cpu_stats']['cpu_usage']['total_usage'] - s['precpu_stats']['cpu_usage']['total_usage']
            system_delta = s['cpu_stats']['system_cpu_usage'] - s['precpu_stats']['system_cpu_usage']
            if system_delta > 0:
                cpu_pct = (cpu_delta / system_delta) * len(s['cpu_stats'].get('cpu_usage', {}).get('percpu_usage', [1])) * 100.0
        
        if 'memory_stats' in s:
            mem_mb = s['memory_stats'].get('usage', 0) / (1024 * 1024)
        
        stats.append({
            "container_id": c.name,
            "replica_idx": int(c.labels.get("nubecita.replica", -1)),
            "cpu_pct": round(cpu_pct, 2),
            "mem_mb": round(mem_mb, 2),
            "status": c.status,
        })
    
    return {"job_id": job_id, "node_id": self.node_id, "containers": stats}
```

### 3.2 Integración en el loop de heartbeat

Modificar el heartbeat para incluir capacidad de contenedores:

```python
def _heartbeat_payload(self) -> dict:
    """Payload del heartbeat incluyendo capacidad de contenedores."""
    capacity = self.runtime.free_capacity()
    inv = self.runtime.inventory()
    ssh_reach = self._get_ssh_reach(inv)
    owner_active, owner_reason = self._owner_policy.state()
    
    # Detectar si Docker está disponible
    docker_available = shutil.which("docker") is not None
    
    return {
        "node_id": self.node_id,
        "cpu_free": capacity.get("cpu_free", 0),
        "ram_free_mb": capacity.get("ram_free_mb", 0),
        "disk_free_gb": capacity.get("disk_free_gb", 0),
        "gpus": capacity.get("gpus", []),
        "inventory": inv,
        "ssh_reach": ssh_reach,
        "owner_active": owner_active,
        "owner_reason": owner_reason,
        "containers_enabled": docker_available,  # <-- NUEVO
    }
```

---

## 4. `FederatedContainerDriver`

Crear nuevo archivo `drivers/federated_containers.py`:

```python
"""Driver federado para contenedores distribuidos en múltiples nodos."""
from __future__ import annotations

import httpx
from typing import Optional

from .base import ContainerDriver


class FederatedContainerDriver(ContainerDriver):
    """Rutea operaciones de contenedores a los agentes correctos."""
    
    kind = "federated_containers"
    
    def __init__(self, db_conn, agent_registry: dict):
        """
        Args:
            db_conn: conexión SQLite para leer nodes/agents
            agent_registry: dict {node_id: AgentClient} para comunicarse con agentes
        """
        self.db = db_conn
        self.agents = agent_registry
    
    async def create_service(self, job_id: str, placements: list[tuple[str, list[int]]],
                            image: str, cpu: int, ram_mb: int, port: int, env: dict,
                            gpus: int = 0) -> dict:
        """Crea un servicio distribuido según el plan del scheduler.
        
        Args:
            placements: [(node_id, [replica_indices])]
            Resto: spec del servicio
        
        Returns:
            {"job_id": str, "placements": [...], "ports": {replica_idx: host_port}}
        """
        ports = {}
        created = []
        
        try:
            for node_id, replica_indices in placements:
                agent = self.agents.get(node_id)
                if not agent:
                    raise Exception(f"Agent {node_id} not available")
                
                for replica_idx in replica_indices:
                    # Si requiere GPU, hacer claim primero
                    mapping_id = ""
                    if gpus > 0:
                        lease = await agent.claim_gpu()
                        mapping_id = lease.get("mapping_id", "")
                    
                    result = await agent.container_create(
                        job_id=job_id,
                        replica_idx=replica_idx,
                        image=image,
                        cpu=cpu,
                        ram_mb=ram_mb,
                        port=port,
                        env=env,
                        gpus=gpus,
                        mapping_id=mapping_id,
                    )
                    
                    ports[replica_idx] = result.get("host_port", 0)
                    created.append((node_id, replica_idx))
        
        except Exception as e:
            # Rollback: eliminar todo lo creado
            for node_id, replica_idx in created:
                agent = self.agents.get(node_id)
                if agent:
                    try:
                        await agent.container_delete(job_id, replica_idx)
                    except Exception:
                        pass
            raise
        
        return {"job_id": job_id, "placements": placements, "ports": ports}
    
    async def delete_service(self, job_id: str) -> None:
        """Elimina todas las réplicas de un servicio en todos los nodos."""
        # Leer del ledger o DB dónde están las réplicas
        placements = await self._get_service_placements(job_id)
        
        for node_id, replica_indices in placements:
            agent = self.agents.get(node_id)
            if agent:
                for replica_idx in replica_indices:
                    await agent.container_delete(job_id, replica_idx)
    
    async def scale_service(self, job_id: str, new_count: int) -> None:
        """Escala un servicio (re-schedule y aplicar cambios)."""
        # Leer spec original del servicio
        spec = await self._get_service_spec(job_id)
        
        # Re-schedule con nuevo count
        from scheduler import schedule_container, ContainerRequest, Candidate
        candidates = await self._build_candidates()
        req = ContainerRequest(
            cpu=spec["cpu"],
            ram_mb=spec["ram_mb"],
            replicas=new_count,
            gpus=spec.get("gpus", 0),
        )
        decision = schedule_container(candidates, req)
        
        # Aplicar cambios: crear/eliminar réplicas según diff
        await self._apply_placement_diff(job_id, decision.placements)
    
    async def stats(self, job_id: str) -> dict:
        """Agrega stats de todas las réplicas."""
        placements = await self._get_service_placements(job_id)
        all_stats = []
        
        for node_id, replica_indices in placements:
            agent = self.agents.get(node_id)
            if agent:
                node_stats = await agent.container_stats(job_id)
                all_stats.extend(node_stats.get("containers", []))
        
        return {"job_id": job_id, "containers": all_stats}
    
    # Helpers privados
    
    async def _get_service_placements(self, job_id: str) -> list[tuple[str, list[int]]]:
        """Lee del ledger dónde están las réplicas de un servicio."""
        # Implementación usando DB
        rows = self.db.execute(
            "SELECT node_id, replica_idx FROM container_placements WHERE job_id=?",
            (job_id,)
        ).fetchall()
        
        placements = {}
        for row in rows:
            node_id, replica_idx = row
            placements.setdefault(node_id, []).append(replica_idx)
        
        return list(placements.items())
    
    async def _get_service_spec(self, job_id: str) -> dict:
        """Lee la spec original del servicio."""
        row = self.db.execute(
            "SELECT spec_json FROM services WHERE job_id=?",
            (job_id,)
        ).fetchone()
        
        if not row:
            raise Exception(f"Service {job_id} not found")
        
        import json
        return json.loads(row[0])
    
    async def _build_candidates(self) -> list:
        """Construye la lista de candidatos para el scheduler."""
        # Similar a cómo app.py construye candidatos para VMs
        nodes = self.db.execute("SELECT * FROM nodes WHERE status='online'").fetchall()
        candidates = []
        
        for node in nodes:
            # Leer capacidad asignada del ledger
            assigned = self.db.execute(
                "SELECT SUM(cpu), SUM(ram_mb) FROM container_placements WHERE node_id=?",
                (node["id"],)
            ).fetchone()
            
            candidates.append({
                "node": dict(node),
                "assigned": {"cpu": assigned[0] or 0, "ram_mb": assigned[1] or 0},
                "implemented": node["kind"] in ["agent", "incus"],
                "free_gpus": len([g for g in node.get("gpus", []) if not g.get("in_use_by")]),
            })
        
        return candidates
    
    async def _apply_placement_diff(self, job_id: str, new_placements: list) -> None:
        """Aplica el diff entre placements actuales y nuevos."""
        current = await self._get_service_placements(job_id)
        current_map = {node_id: set(indices) for node_id, indices in current}
        new_map = {node_id: set(indices) for node_id, indices in new_placements}
        
        for node_id in set(list(current_map.keys()) + list(new_map.keys())):
            cur = current_map.get(node_id, set())
            new = new_map.get(node_id, set())
            
            to_delete = cur - new
            to_create = new - cur
            
            agent = self.agents.get(node_id)
            if not agent:
                continue
            
            for replica_idx in to_delete:
                await agent.container_delete(job_id, replica_idx)
            
            # Para to_create necesitamos la spec completa
            spec = await self._get_service_spec(job_id)
            for replica_idx in to_create:
                await agent.container_create(
                    job_id=job_id,
                    replica_idx=replica_idx,
                    image=spec["image"],
                    cpu=spec["cpu"],
                    ram_mb=spec["ram_mb"],
                    port=spec["port"],
                    env=spec.get("env", {}),
                    gpus=spec.get("gpus", 0),
                )
```

---

## 5. Red Overlay

### Problema

El ingress L7 (Caddy en el nodo API) debe alcanzar contenedores en nodos remotos. Las opciones son:

1. **WireGuard mesh**: cada nodo tiene una IP privada en la VPN
2. **Túnel HTTP via agentes**: reusar el túnel WS existente para proxy HTTP
3. **Tailscale/Netbird**: overlay gestionado (dependencia externa)

### Solución elegida: Túnel HTTP via agentes

Aprovechar que los agentes ya tienen un túnel WS persistente con la API (`/agent/tunnel`). Extender el protocolo para permitir HTTP forwarding:

#### Protocolo de túnel HTTP

Mensajes nuevos en el WS:

```python
# API → Agente: "abrí un HTTP proxy para este contenedor"
{
    "t": "http_forward",
    "s": stream_id,
    "job_id": "srv-123",
    "replica_idx": 2,
    "path": "/api/status",
    "method": "GET",
    "headers": {"Host": "example.com"},
    "body": ""  # base64 si no vacío
}

# Agente → API: "acá está la respuesta"
{
    "t": "http_response",
    "s": stream_id,
    "status": 200,
    "headers": {"Content-Type": "application/json"},
    "body": "..."  # base64
}
```

#### Cambios en `nubecita_agent.py`

Agregar handler en el loop del túnel:

```python
if kind == "http_forward" and sid is not None:
    job_id = msg.get("job_id")
    replica_idx = msg.get("replica_idx")
    path = msg.get("path", "/")
    method = msg.get("method", "GET")
    headers = msg.get("headers", {})
    body = base64.b64decode(msg.get("body", "")) if msg.get("body") else b""
    
    # Encontrar el puerto del contenedor
    cname = f"nb-{job_id}-{replica_idx}"
    container = client.containers.get(cname)
    host_port = container.ports.get(f"{container.labels.get('nubecita.port')}/tcp", [{}])[0].get("HostPort")
    
    if not host_port:
        ws.send_text(json.dumps({"t": "http_error", "s": int(sid), "status": 502, "msg": "port not found"}))
        continue
    
    # Hacer el request HTTP al contenedor local
    try:
        resp = requests.request(
            method=method,
            url=f"http://127.0.0.1:{host_port}{path}",
            headers=headers,
            data=body,
            timeout=30.0,
        )
        
        ws.send_text(json.dumps({
            "t": "http_response",
            "s": int(sid),
            "status": resp.status_code,
            "headers": dict(resp.headers),
            "body": base64.b64encode(resp.content).decode("ascii"),
        }))
    except Exception as e:
        ws.send_text(json.dumps({"t": "http_error", "s": int(sid), "status": 502, "msg": str(e)}))
```

#### Cambios en Caddy (ingress)

El Caddy del nodo API debe proxy requests a contenedores remotos via el túnel:

```python
# En app.py, nuevo endpoint para proxy HTTP a contenedores
@app.get("/internal/container_proxy/{job_id}/{replica_idx}/{path:path}")
async def container_proxy(job_id: str, replica_idx: int, path: str, request: Request):
    """Proxy HTTP a un contenedor remoto via túnel del agente."""
    # Buscar en qué nodo está esta réplica
    row = conn.execute(
        "SELECT node_id FROM container_placements WHERE job_id=? AND replica_idx=?",
        (job_id, replica_idx)
    ).fetchone()
    
    if not row:
        raise HTTPException(404, "replica not found")
    
    node_id = row[0]
    agent = agent_registry.get(node_id)
    
    if not agent:
        raise HTTPException(502, "agent not available")
    
    # Enviar request via túnel WS
    response = await agent.http_forward(
        job_id=job_id,
        replica_idx=replica_idx,
        path=f"/{path}",
        method=request.method,
        headers=dict(request.headers),
        body=await request.body(),
    )
    
    return Response(
        content=response["body"],
        status_code=response["status"],
        headers=response["headers"],
    )
```

**Alternativa más simple (Fase 1)**: NO proxy HTTP, sino que Caddy hace round-robin DNS a las IPs de los nodos + puertos expuestos. Los agentes exponen `0.0.0.0:XXXXX` en vez de `127.0.0.1:XXXXX`.

---

## 6. GPU en Servicios

### Cambios en el frontend

Modificar `ResourceLaunchWizard.tsx:319` para permitir GPU en servicios:

```typescript
// ANTES:
if (formData.gpus > 0) {
    resourceType = 'vm';  // forzaba VM
}

// DESPUÉS:
// Permitir GPU en servicios, con advertencia
if (formData.gpus > 0 && resourceType === 'service') {
    setWarning("Los servicios con GPU son experimentales y solo soportan 1 GPU por réplica.");
}
```

### Cambios en la API

Endpoint `POST /service`:

```python
@app.post("/service")
async def create_service(body: dict, user: dict = Depends(require_user)):
    """Crea un servicio (contenedor) con soporte para GPU opcional."""
    image = body.get("image")
    cpu = int(body.get("cpu", 1))
    ram_mb = int(body.get("ram_mb", 256))
    replicas = int(body.get("replicas", 1))
    port = int(body.get("port", 8080))
    gpus = int(body.get("gpus", 0))  # <-- NUEVO
    env = body.get("env", {})
    
    # Scheduler
    candidates = build_candidates()  # incluye nodos con containers_enabled=True
    req = ContainerRequest(cpu=cpu, ram_mb=ram_mb, replicas=replicas, gpus=gpus)
    decision = schedule_container(candidates, req)
    
    # Crear via FederatedContainerDriver
    result = await federated_container_driver.create_service(
        job_id=job_id,
        placements=decision.placements,
        image=image,
        cpu=cpu,
        ram_mb=ram_mb,
        port=port,
        env=env,
        gpus=gpus,
    )
    
    # Guardar en DB
    conn.execute(
        "INSERT INTO services (job_id, user_id, image, cpu, ram_mb, port, gpus, spec_json) VALUES (?,?,?,?,?,?,?,?)",
        (job_id, user["id"], image, cpu, ram_mb, port, gpus, json.dumps(body))
    )
    
    for node_id, replica_indices in decision.placements:
        for replica_idx in replica_indices:
            conn.execute(
                "INSERT INTO container_placements (job_id, replica_idx, node_id, cpu, ram_mb) VALUES (?,?,?,?,?)",
                (job_id, replica_idx, node_id, cpu, ram_mb)
            )
    
    conn.commit()
    
    return {"job_id": job_id, "status": "running", "placements": decision.placements}
```

---

## 7. Migraciones de DB

Nuevas tablas:

```sql
-- Tabla de servicios
CREATE TABLE IF NOT EXISTS services (
    job_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    image TEXT NOT NULL,
    cpu INTEGER NOT NULL,
    ram_mb INTEGER NOT NULL,
    port INTEGER NOT NULL,
    gpus INTEGER NOT NULL DEFAULT 0,
    spec_json TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    FOREIGN KEY (user_id) REFERENCES users(id)
);

-- Tabla de placements de réplicas
CREATE TABLE IF NOT EXISTS container_placements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    replica_idx INTEGER NOT NULL,
    node_id TEXT NOT NULL,
    cpu INTEGER NOT NULL,
    ram_mb INTEGER NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE(job_id, replica_idx),
    FOREIGN KEY (job_id) REFERENCES services(job_id) ON DELETE CASCADE,
    FOREIGN KEY (node_id) REFERENCES nodes(id)
);

-- Índice para queries de capacidad por nodo
CREATE INDEX IF NOT EXISTS ix_container_placements_node 
ON container_placements(node_id);
```

---

## 8. Tests

Crear `test_elastic_multinode.py`:

```python
import pytest
from scheduler import schedule_container, ContainerRequest, Candidate, NoNodeAvailable


def test_schedule_container_binpack():
    """Bin-packing: llena nodos hasta el tope."""
    candidates = [
        Candidate(
            node={"id": "node1", "status": "online", "capacity_cpu": 8, "capacity_ram_mb": 16384},
            assigned={"cpu": 0, "ram_mb": 0},
            implemented=True,
        ),
        Candidate(
            node={"id": "node2", "status": "online", "capacity_cpu": 4, "capacity_ram_mb": 8192},
            assigned={"cpu": 0, "ram_mb": 0},
            implemented=True,
        ),
    ]
    
    req = ContainerRequest(cpu=2, ram_mb=1024, replicas=5, anti_affinity=False)
    decision = schedule_container(candidates, req)
    
    # node1 puede alojar 4 réplicas (8/2), node2 puede alojar 1 (4/2 con límite de RAM)
    # Bin-pack: 4 en node1, 1 en node2
    assert len(decision.placements) == 2
    assert decision.placements[0] == ("node1", [0, 1, 2, 3])
    assert decision.placements[1] == ("node2", [4])


def test_schedule_container_anti_affinity():
    """Anti-affinity: spread uniforme."""
    candidates = [
        Candidate(
            node={"id": "node1", "status": "online", "capacity_cpu": 8, "capacity_ram_mb": 16384},
            assigned={"cpu": 0, "ram_mb": 0},
            implemented=True,
        ),
        Candidate(
            node={"id": "node2", "status": "online", "capacity_cpu": 8, "capacity_ram_mb": 16384},
            assigned={"cpu": 0, "ram_mb": 0},
            implemented=True,
        ),
    ]
    
    req = ContainerRequest(cpu=2, ram_mb=1024, replicas=4, anti_affinity=True)
    decision = schedule_container(candidates, req)
    
    # Round-robin: 2 en cada nodo
    assert len(decision.placements) == 2
    # Orden puede variar, verificar que cada nodo tiene 2
    placement_map = {p[0]: len(p[1]) for p in decision.placements}
    assert placement_map["node1"] == 2
    assert placement_map["node2"] == 2


def test_schedule_container_gpu():
    """Contenedor con GPU: solo nodos con GPU libre."""
    candidates = [
        Candidate(
            node={"id": "node1", "status": "online", "capacity_cpu": 8, "capacity_ram_mb": 16384},
            assigned={"cpu": 0, "ram_mb": 0},
            implemented=True,
            free_gpus=0,  # sin GPU
        ),
        Candidate(
            node={"id": "node2", "status": "online", "capacity_cpu": 8, "capacity_ram_mb": 16384, "gpus": [{"model": "RTX 4090"}]},
            assigned={"cpu": 0, "ram_mb": 0},
            implemented=True,
            free_gpus=1,
        ),
    ]
    
    req = ContainerRequest(cpu=2, ram_mb=1024, replicas=1, gpus=1)
    decision = schedule_container(candidates, req)
    
    # Solo node2 tiene GPU
    assert len(decision.placements) == 1
    assert decision.placements[0][0] == "node2"


def test_schedule_container_no_capacity():
    """Falla si no hay capacidad."""
    candidates = [
        Candidate(
            node={"id": "node1", "status": "online", "capacity_cpu": 2, "capacity_ram_mb": 1024},
            assigned={"cpu": 0, "ram_mb": 0},
            implemented=True,
        ),
    ]
    
    req = ContainerRequest(cpu=4, ram_mb=2048, replicas=1)
    
    with pytest.raises(NoNodeAvailable):
        schedule_container(candidates, req)
```

---

## 9. Plan de Implementación

### Fase 1: Diseño y tests unitarios (1 semana)
- ✅ Este RFC
- Escribir tests de `schedule_container()` en `test_elastic_multinode.py`
- Implementar `schedule_container()` en `scheduler.py`
- CI verde con tests de scheduling

### Fase 2: Agente y driver federado (1-1.5 semanas)
- Implementar handlers de contenedores en `nubecita_agent.py`
- Implementar `FederatedContainerDriver` en `drivers/federated_containers.py`
- Tests de integración con FakeRuntime + mock agents
- Migraciones de DB (tablas services, container_placements)

### Fase 3: Red overlay básica (0.5-1 semana)
- Opción simple: exponer contenedores en `0.0.0.0` en vez de `127.0.0.1`
- Caddy round-robin a IPs de nodos
- Tests de conectividad end-to-end

### Fase 4: GPU passthrough (0.5 semana)
- Integrar claim/release de GPU en `container_create()`
- Permitir `gpus` en frontend para servicios
- Test con contenedor CUDA

### Fase 5: Deploy y smoke test (0.5 semana)
- Deploy en staging (3 nodos: 1 sin GPU, 2 con GPU)
- Smoke test: crear servicio con 3 réplicas, verificar spread
- Docs de operación en `docs/elastic-multinode-ops.md`

**Total estimado: 3-4 semanas**

---

## 10. Riesgos y Mitigaciones

| Riesgo | Probabilidad | Impacto | Mitigación |
|--------|--------------|---------|------------|
| Latencia alta en túnel HTTP | Media | Alto | Usar exponer en `0.0.0.0` como fallback; medir latencia p95 |
| Drift en placements (DB vs reality) | Media | Alto | Health check periódico que reconcilia DB con agentes |
| GPU claim race condition | Baja | Alto | Lock en el scheduler durante placement |
| Nodo muerto deja réplicas huérfanas | Alta | Medio | Health check detecta nodo offline → reschedule automático |

---

## 11. Métricas de Éxito

- ✅ Scheduler puede ubicar N réplicas en M nodos (N > M)
- ✅ Servicio con 10 réplicas spread en 3 nodos responde HTTP 200
- ✅ Servicio con GPU (1 réplica) puede correr `nvidia-smi` en el contenedor
- ✅ CI verde con tests de scheduling + integración
- ✅ Latencia p95 de requests HTTP a contenedores remotos < 50ms (meta)

---

## 12. Siguientes Pasos Post-Etapa 3

- **Autoscaling horizontal**: HPA basado en CPU/RAM de contenedores
- **Health checks**: liveness/readiness probes por servicio
- **Rolling updates**: desplegar nueva versión de imagen sin downtime
- **Persistent volumes**: montar volúmenes en contenedores (NFS/Ceph)
- **Service mesh**: Linkerd/Cilium para observabilidad + mTLS

---

## Referencias

- Issue original: #19 (pendiente de crear)
- Scheduler actual: `scheduler.py`
- Agente actual: `agent/nubecita_agent.py`
- Contenedores actuales: `containers.py`
- Federación actual: `federation.py` (VMs) + `drivers/federated.py`

---

**Fin del RFC**

---

## Apéndice A: Diagrama de Flujo de Creación de Servicio

```
Usuario POST /service
   │
   ├─► 1. Validar cuota/saldo
   │
   ├─► 2. Scheduler.schedule_container(req)
   │       ├─ Filtrar nodos online con containers_enabled=True
   │       ├─ Hard filter: capacidad para >= 1 réplica
   │       ├─ Score: federated < shared < wastes_gpu < ratio < id
   │       └─► Decision: [(node_a, [0,1,2]), (node_b, [3,4])]
   │
   ├─► 3. FederatedContainerDriver.create_service()
   │       │
   │       ├─► Para cada (node_id, replica_indices):
   │       │      │
   │       │      ├─► Si gpus > 0: agent.claim_gpu() → mapping_id
   │       │      │
   │       │      └─► agent.container_create(job_id, replica_idx, image, cpu, ram_mb, port, env, gpus, mapping_id)
   │       │             │
   │       │             ├─ Agente en nodo remoto:
   │       │             │   docker run --name nb-{job_id}-{replica_idx}
   │       │             │              --cpus {cpu} --memory {ram_mb}m
   │       │             │              --device /dev/nvidia{X} (si GPU)
   │       │             │              -p 127.0.0.1::{port}  ← puerto dinámico
   │       │             │              {image}
   │       │             │
   │       │             └─► {"container_id": "nb-srv123-2", "host_port": 32768, "status": "running"}
   │       │
   │       └─► Si falla alguna réplica: rollback completo (delete todas + release GPUs)
   │
   ├─► 4. Guardar en DB:
   │       INSERT INTO services (job_id, user_id, image, cpu, ram_mb, port, gpus, spec_json)
   │       INSERT INTO container_placements (job_id, replica_idx, node_id, cpu, ram_mb)
   │
   └─► 5. Respuesta: {"job_id": "srv-123", "status": "running", "placements": [...]}


Cliente → HTTP GET https://srv-123.nubecita.surus.lat/api/status
   │
   ├─► Caddy ingress (nodo API)
   │       │
   │       ├─ Lookup: srv-123 → ¿qué réplica atender?
   │       │   └─ Round-robin: replica 2 en node_b
   │       │
   │       └─► Opción A (simple): proxy directo a node_b:32768
   │           Opción B (túnel): POST /internal/container_proxy/srv-123/2/api/status
   │                                 └─► Envía msg WS al agente de node_b
   │                                       └─► Agente hace HTTP a localhost:32768
   │                                             └─► Respuesta via WS
   │
   └─► Respuesta al cliente: 200 OK + body
```

---

## Apéndice B: Estructura de Datos

### Tabla `services`

| Column | Type | Description |
|--------|------|-------------|
| `job_id` | TEXT PK | ID único del servicio (ej: `srv-a1b2c3`) |
| `user_id` | INTEGER FK | Dueño del servicio |
| `image` | TEXT | Imagen Docker (ej: `nginx:alpine`) |
| `cpu` | INTEGER | vCPUs por réplica |
| `ram_mb` | INTEGER | RAM MB por réplica |
| `port` | INTEGER | Puerto interno del contenedor |
| `gpus` | INTEGER | GPUs por réplica (0 o 1) |
| `spec_json` | TEXT | Spec completa como JSON (env, labels, etc) |
| `created_at` | TEXT | Timestamp de creación |

### Tabla `container_placements`

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER PK | ID autoincremental |
| `job_id` | TEXT FK | Servicio al que pertenece |
| `replica_idx` | INTEGER | Índice de réplica (0, 1, 2...) |
| `node_id` | TEXT FK | Nodo donde está desplegada |
| `cpu` | INTEGER | vCPUs asignadas (copia para capacidad) |
| `ram_mb` | INTEGER | RAM MB asignada (copia para capacidad) |
| `created_at` | TEXT | Timestamp de creación |

**Constraint**: `UNIQUE(job_id, replica_idx)` — cada réplica existe en UN solo nodo

### Ejemplo: Servicio con 5 réplicas en 2 nodos

```json
// services
{
  "job_id": "srv-abc123",
  "user_id": 42,
  "image": "pytorch/pytorch:2.0-cuda11.8",
  "cpu": 4,
  "ram_mb": 8192,
  "port": 8000,
  "gpus": 1,
  "spec_json": "{\"env\": {\"MODEL_PATH\": \"/models/llama-7b\"}, \"replicas\": 5}"
}

// container_placements
[
  {"job_id": "srv-abc123", "replica_idx": 0, "node_id": "node-gpu-1", "cpu": 4, "ram_mb": 8192},
  {"job_id": "srv-abc123", "replica_idx": 1, "node_id": "node-gpu-1", "cpu": 4, "ram_mb": 8192},
  {"job_id": "srv-abc123", "replica_idx": 2, "node_id": "node-gpu-2", "cpu": 4, "ram_mb": 8192},
  {"job_id": "srv-abc123", "replica_idx": 3, "node_id": "node-gpu-2", "cpu": 4, "ram_mb": 8192},
  {"job_id": "srv-abc123", "replica_idx": 4, "node_id": "node-cpu-3", "cpu": 4, "ram_mb": 8192}
]
```

**Query capacidad usada en node-gpu-1**:
```sql
SELECT SUM(cpu), SUM(ram_mb) 
FROM container_placements 
WHERE node_id = 'node-gpu-1';
-- Result: (8, 16384) → 2 réplicas × 4 CPU × 8GB
```

---

## Apéndice C: Checklist de Implementación

### Scheduler (`scheduler.py`)
- [ ] `ContainerRequest` dataclass
- [ ] `ContainerDecision` dataclass  
- [ ] `schedule_container()` función principal
- [ ] `hard_filter_container()` validación por nodo
- [ ] `node_capacity_for_replicas()` cálculo de fit
- [ ] `score_container()` scoring para bin-pack
- [ ] Tests unitarios en `test_elastic_multinode.py`

### Agente (`nubecita_agent.py`)
- [ ] `container_create()` handler
- [ ] `container_delete()` handler
- [ ] `container_scale()` handler
- [ ] `container_stats()` handler con métricas CPU/RAM
- [ ] Integración GPU claim/release en `container_create()`
- [ ] Extender heartbeat con `containers_enabled` flag
- [ ] Handler WS para `http_forward` (Fase 3 red overlay)
- [ ] Tests de integración con Docker local

### Driver Federado (`drivers/federated_containers.py`)
- [ ] `FederatedContainerDriver` clase base
- [ ] `create_service()` con rollback en fallo
- [ ] `delete_service()` broadcast a todos los nodos
- [ ] `scale_service()` con re-schedule
- [ ] `stats()` agregación de métricas
- [ ] Helpers privados (`_get_service_placements`, `_get_service_spec`, `_build_candidates`, `_apply_placement_diff`)
- [ ] Tests con mock agents

### API (`app.py`)
- [ ] Migraciones DB (tablas `services`, `container_placements`)
- [ ] Modificar `POST /service` para usar `FederatedContainerDriver`
- [ ] Modificar `DELETE /service/{job_id}` para federated delete
- [ ] Nuevo endpoint `POST /service/{job_id}/scale` para scaling
- [ ] Nuevo endpoint `GET /service/{job_id}/stats` para métricas
- [ ] Integrar `schedule_container()` en flujo de creación
- [ ] Permitir `gpus` en body de `POST /service`

### Frontend (`web-react/ResourceLaunchWizard.tsx`)
- [ ] Remover bloqueo de GPU para servicios (línea 319)
- [ ] Agregar warning para servicios con GPU
- [ ] Mostrar placements por nodo en UI de servicio creado
- [ ] Mostrar métricas por réplica en vista de stats

### Red Overlay (Fase 1 simple)
- [ ] Modificar `container_create()` para exponer en `0.0.0.0` en vez de `127.0.0.1`
- [ ] Configurar Caddy para round-robin DNS a nodos
- [ ] Tests de conectividad end-to-end

### CI/CD
- [ ] Gate de CI ejecuta `test_elastic_multinode.py`
- [ ] Smoke test en staging con 3 nodos
- [ ] Docs de operación en `docs/elastic-multinode-ops.md`

---

## Apéndice D: Decisiones de Diseño

### ¿Por qué no usar Kubernetes?

**Pros de K8s**: scheduler maduro, service mesh, HPA, persistent volumes, ecosystem gigante.

**Contras**: 
- Complejidad operacional (control plane, etcd, kubelet, CNI)
- Overhead de recursos (mínimo ~2GB RAM para control plane)
- Lock-in a paradigma K8s (CRDs, operators)
- Nubecita es didáctico: preferimos componentes entendibles por estudiantes

**Decisión**: construir un scheduler simple y específico para nubecita, con SQLite como estado. Si crece, migrar a K8s será una opción.

### ¿Por qué túnel HTTP en vez de WireGuard?

**Pros de WireGuard**: performance, simplicidad de red L3.

**Contras**:
- Requiere permisos de admin en nodos para crear interfaces
- NAT traversal complejo sin STUN/relay
- Agentes ya tienen un túnel WS persistente con la API

**Decisión**: reusar el túnel WS existente para HTTP forwarding. Si la latencia es un problema, migrar a WireGuard en Fase 2.

### ¿Por qué bin-packing por defecto en vez de spread?

**Bin-packing** maximiza utilización (llenar nodos antes de usar nuevos), ideal para compute compartido.

**Spread (anti-affinity)** maximiza disponibilidad (réplicas en nodos diferentes), ideal para servicios críticos.

**Decisión**: bin-packing por defecto (costo), anti-affinity opt-in via flag `anti_affinity=True` en el scheduler.

---

**Fin del RFC extendido**
