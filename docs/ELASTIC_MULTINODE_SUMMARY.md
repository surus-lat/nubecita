# Resumen Ejecutivo: Etapa 3 - Contenedores Elásticos Multinodo

**Fecha**: 2026-12-10  
**Autor**: SURUS Agent  
**Estado**: DRAFT para revisión  
**Branch**: `feat/elastic-multinode`  
**RFC completo**: [`docs/rfc-elastic-multinode.md`](rfc-elastic-multinode.md) (1238 líneas)

---

## 🎯 Objetivo

Distribuir servicios de contenedores (`/service`) en múltiples nodos del cluster nubecita, incluyendo soporte para GPU, manteniendo la UX actual (el usuario solo pide recursos, nunca elige nodo).

---

## 📊 Estado Actual vs. Propuesta

### Hoy (Etapa 2)
- ✅ VMs se distribuyen en múltiples nodos (scheduler + AgentDriver)
- ❌ Contenedores corren SOLO en el host de la API (desperdicia capacidad de nodos remotos)
- ❌ No hay GPU en servicios (forzado a VM en el frontend)

### Después de Etapa 3
- ✅ Contenedores se distribuyen automáticamente en N nodos
- ✅ Scheduler hace bin-packing o anti-affinity (spread) según el caso
- ✅ GPU passthrough en servicios (1 GPU por réplica)
- ✅ Red overlay para ingress L7 desde Caddy a contenedores remotos
- ✅ Escalado horizontal con re-schedule automático

---

## 🏗️ Arquitectura

```
API (app.py)
  ├─ FederatedContainerDriver → rutea a agentes
  └─ Scheduler.schedule_container() → bin-pack o spread

                    ↓

Nodo A (CPU)    Nodo B (CPU)    Nodo C (GPU)
  ✅ VMs           ✅ VMs          ✅ VMs + GPU
  ✅ Containers    ✅ Containers   ✅ Containers + GPU
     (Python         (vía WS)        (lease GPU)
      agent)
```

**Túnel HTTP via agentes existentes** para ingress L7 (o exposición directa en `0.0.0.0` como fallback simple).

---

## 📦 Componentes Principales

### 1. **Scheduler** (`scheduler.py`)
- Nueva función `schedule_container(candidates, ContainerRequest)`
- Bin-packing: llenar nodos hasta el tope (default)
- Anti-affinity: spread uniforme entre nodos (opt-in)
- GPU-aware: solo asigna a nodos con GPU libre si se pide

### 2. **Agente** (`nubecita_agent.py`)
- 4 handlers nuevos:
  - `container_create(job_id, replica_idx, image, cpu, ram_mb, port, env, gpus, mapping_id)`
  - `container_delete(job_id, replica_idx)`
  - `container_scale(job_id, new_replicas)`
  - `container_stats(job_id)` → métricas CPU/RAM por réplica
- Integración con claim/release de GPU
- Heartbeat extendido con flag `containers_enabled`

### 3. **Driver Federado** (`drivers/federated_containers.py`)
- Rutea operaciones a agentes correctos según el nodo
- Rollback completo si falla alguna réplica
- Scale con re-schedule automático

### 4. **Base de Datos**
- Tabla `services`: spec del servicio (image, cpu, ram, port, gpus)
- Tabla `container_placements`: mapping réplica ↔ nodo
- Índices para queries de capacidad por nodo

### 5. **Red Overlay**
- **Fase 1 (simple)**: exponer contenedores en `0.0.0.0` + Caddy round-robin
- **Fase 2 (robusto)**: túnel HTTP via WebSocket del agente

---

## 📈 Ejemplo: Servicio con 5 Réplicas + GPU

```bash
POST /service
{
  "image": "pytorch/pytorch:2.0-cuda11.8",
  "cpu": 4,
  "ram_mb": 8192,
  "port": 8000,
  "replicas": 5,
  "gpus": 1,
  "env": {"MODEL_PATH": "/models/llama-7b"}
}
```

**Scheduler decide**:
- Node-GPU-1: réplicas 0, 1 (2 × 4 vCPU × 8GB)
- Node-GPU-2: réplicas 2, 3 (2 × 4 vCPU × 8GB)
- Node-CPU-3: réplica 4 (1 × 4 vCPU × 8GB, sin GPU)

**DB state**:
```sql
INSERT INTO services VALUES ('srv-abc123', 42, 'pytorch/pytorch:2.0-cuda11.8', 4, 8192, 8000, 1, '{...}');

INSERT INTO container_placements VALUES
  ('srv-abc123', 0, 'node-gpu-1', 4, 8192),
  ('srv-abc123', 1, 'node-gpu-1', 4, 8192),
  ('srv-abc123', 2, 'node-gpu-2', 4, 8192),
  ('srv-abc123', 3, 'node-gpu-2', 4, 8192),
  ('srv-abc123', 4, 'node-cpu-3', 4, 8192);
```

**Resultado**:
- 5 contenedores corriendo en 3 nodos diferentes
- 4 con GPU (claim/release via agente)
- Caddy balancea requests entre las 5 réplicas
- Usuario accede a `https://srv-abc123.nubecita.surus.lat` sin saber dónde está cada réplica

---

## 🗓️ Plan de Implementación (3-4 semanas)

| Fase | Duración | Entregables |
|------|----------|-------------|
| **1. Diseño y tests unitarios** | 1 semana | RFC ✅ + tests de `schedule_container()` + CI verde |
| **2. Agente y driver federado** | 1-1.5 semanas | Handlers en agente + `FederatedContainerDriver` + migraciones DB + tests de integración |
| **3. Red overlay básica** | 0.5-1 semana | Exponer en `0.0.0.0` + Caddy round-robin + tests e2e |
| **4. GPU passthrough** | 0.5 semana | Integrar claim/release + permitir GPU en frontend + test con CUDA |
| **5. Deploy y smoke test** | 0.5 semana | Deploy en staging (3 nodos) + smoke test + docs de ops |

**Total: 3-4 semanas**

---

## ✅ Métricas de Éxito

1. ✅ Scheduler puede ubicar N réplicas en M nodos (N > M)
2. ✅ Servicio con 10 réplicas spread en 3 nodos responde HTTP 200
3. ✅ Servicio con GPU (1 réplica) puede correr `nvidia-smi` en el contenedor
4. ✅ CI verde con tests de scheduling + integración
5. ✅ Latencia p95 de requests HTTP a contenedores remotos < 50ms (meta)

---

## 🚨 Riesgos y Mitigaciones

| Riesgo | Mitigación |
|--------|------------|
| Latencia alta en túnel HTTP | Usar exposición en `0.0.0.0` como fallback; medir latencia p95 |
| Drift en placements (DB vs reality) | Health check periódico que reconcilia DB con agentes |
| GPU claim race condition | Lock en el scheduler durante placement |
| Nodo muerto deja réplicas huérfanas | Health check detecta nodo offline → reschedule automático |

---

## 📚 Documentos Generados

1. **RFC completo**: [`docs/rfc-elastic-multinode.md`](rfc-elastic-multinode.md) (1238 líneas)
   - Diseño de arquitectura
   - Cambios en scheduler, agente, driver federado
   - Protocolo de red overlay
   - Migraciones de DB
   - Plan de implementación detallado
   - Apéndices (diagramas, checklists, decisiones de diseño)

2. **Este resumen**: [`docs/ELASTIC_MULTINODE_SUMMARY.md`](ELASTIC_MULTINODE_SUMMARY.md)

---

## 🔄 Próximos Pasos

### Para el PM/Tech Lead
1. Revisar RFC completo en `docs/rfc-elastic-multinode.md`
2. Aprobar diseño o solicitar cambios
3. Crear issue #19 en GitHub con este RFC
4. Asignar sprint para Fase 1 (tests + scheduler)

### Para el Dev que implementa
1. Leer RFC completo
2. Empezar con Fase 1: escribir tests de `schedule_container()` en `test_elastic_multinode.py`
3. Implementar `schedule_container()` hasta que tests pasen
4. PR con Fase 1 → review → merge
5. Repetir para Fases 2-5

---

## 📞 Contacto

**Autor**: SURUS Agent  
**Branch**: `feat/elastic-multinode`  
**Commits**:
- `01910f2` - docs: RFC Etapa 3 - Contenedores elásticos multinodo
- `b30aca2` - docs: agregar apéndices al RFC Etapa 3

**Estado del worktree**: limpio, 2 commits ahead of origin/main

---

**Fin del resumen ejecutivo**
