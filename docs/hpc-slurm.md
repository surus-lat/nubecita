# HPC/Slurm en nubecita — clústeres por usuario con interfaz REST

**Estado:** implementado (fase 1) · **Módulos:** `hpc_backend.py`,
`slurm_bridge.py`, `deploy/hpc/slurm_shim.py` · **API:** `/hpc/*` (scope `hpc`)

## Qué es

Cada usuario puede **crear su propio clúster Slurm** y enviarle trabajo —
RL environments, finetuning, ML training, procesamiento de datasets — **sin
tocar nunca la CLI de Slurm**: la superficie es una API REST agent-friendly
(y la consola web / CLI `nubecita hpc`). Slurm es un detalle de
implementación, no una decisión del usuario (rector del roadmap: el usuario
pide CPU/RAM/disco/GPU y recibe Linux con SSH; acá pide capacidad de cómputo
y recibe jobs que corren).

## Decisiones de diseño (25/12)

| # | Decisión | Detalle |
|---|----------|---------|
| 1 | **Clúster por usuario** (no compartido) | Cada `hpc_clusters` tiene dueño; sin tenancy compartida. Ver Backlog. |
| 2 | **REST primero** | La API hace innecesaria la CLI real de Slurm. `srun`/`squeue`/`scontrol` solo viven dentro del clúster (shim). |
| 3 | **Billing hold-and-refund** | Al enviar el job se **retiene** `walltime × tasa interrumpible`; al terminar se cobra el walltime real y se **reembolsa** el resto (ledger `credit_events`, razones `hpc hold` / `hpc refund`). Las VMs HPC **no** se facturan por uptime. |
| 4 | **Todo interrumpible** | Las VMs del clúster se crean con `interruptible=True` (descuento W6). Slurm puede re-colicitar (`preempted`). |
| 5 | **GPU via gpu-mux** | Placement best-fit de VRAM siguiendo el contrato de [gpu-mux](https://github.com/surus-lat/gpu-mux) (`plan_gpu_node`: lease = GPU del nodo, slot = job). `hpc_backend` reimplementa el best-fit localmente para no arrastrar la dependencia en el control plane; la semántica es la de `BestFitLeasePlanner`. |
| 6 | **Interactivo desde el día 1** | `interactive:true` ejecuta `srun` bajo `tmux` en la controladora; el estado/logs se ven por la misma API. |
| 7 | **Logs efímeros** | Viven en las VMs del clúster y **desaparecen al borrar el clúster** (la UI y `GET /hpc/jobs/{id}/logs` lo dicen explícitamente: error `logs_gone` 410). |

## Topología

```
POST /hpc/clusters {name, compute_count: N, cpu, ram_gb, disk_gb, gpu?, ...}
   → 1 VM "controller"  (2 vCPU/2GB/10GB, slurmctld + munge + shim)
   → N VMs "compute"    (cpu/ram/disk/gpu por nodo, slurmd + shim)
   todas: QEMU, interruptible, managed_by="hpc:<cluster_id>"
```

- El **cloud-init** de cada VM instala munge+slurm y deja corriendo la shim
  `nubecita-slurm-shim` (stdlib-only, puerto 7625, auth `X-Nubecita-Token`).
- El worker (`hpc_loop`, cada `NUBECITA_HPC_INTERVAL`=10s):
  1. **advance**: cuando todas las VMs están `running` y hay IP (hook
     `note_vm_ip` desde `_provision_vm_bg`), aplica `slurm.conf` + munge key
     vía `POST /config/apply` en **cada** VM; después chequea salud y que
     `sinfo` registre los nodos compute → `running`.
  2. **dispatch**: envía jobs `queued` a Slurm FIFO (`srun` bajo `tmux` para
     capturar salida/exit en la controladora), sondea estados (`scontrol`/archivos de exit) y
     **liquidates** terminales (cargo real + reembolso).
  3. **auto-stop**: clústeres idle `NUBECITA_HPC_IDLE_STOP_MIN` (default 120')
     se apagan solos ("quedan tibios": jobs y logs sobreviven en disco).
  4. **tibios → calientes**: enviar un job a un clúster `stopped` lo **prende
     solo** (`waking:true`) y el job queda en cola hasta que respondan los nodos.

## API (scope `hpc`)

| Método y ruta | Acción |
|---|---|
| `POST /hpc/clusters` | Crear clúster (201; `status: provisioning`) |
| `GET /hpc/clusters` · `GET /hpc/clusters/{id}` | Listar / detalle (+`vms`) |
| `POST /hpc/clusters/{id}/start` · `/stop` | Prender/apagar (409 si hay jobs activos al apagar) |
| `DELETE /hpc/clusters/{id}` | Borrar: cancela jobs (reembolso parcial) y destruye VMs |
| `GET /hpc/clusters/{id}/nodes` | `sinfo` a través del shim |
| `POST /hpc/clusters/{id}/jobs` | Enviar job `{command, cpus, mem_mb, gpus, walltime_s, interactive}`. Si el clúster está **tibio (stopped), lo despierta solo** (`waking:true`) y el job queda en cola hasta que respondan los nodos (402 si no alcanza el saldo; 422 si excede lo por-nodo) |
| `GET /hpc/clusters/{id}/jobs?state=` | Listar jobs |
| `GET /hpc/jobs/{id}` · `POST /hpc/jobs/{id}/cancel` | Detalle / cancelar (full refund si nunca arrancó) |
| `GET /hpc/jobs/{id}/logs?tail=` | Logs del job (410 `logs_gone` si el clúster se borró) |
| `GET /hpc/limits` | Descubrimiento: estados, límites, modelo de billing |

**Estados de job:** `queued → provisioning → running → succeeded | failed |
canceled | preempted`, con timestamps por etapa (`created_at`, `started_at`,
`finished_at`) y `reason` machine-readable. Mapeo Slurm→nubecita en
`hpc_backend._SLURM_STATE_MAP` (`NODE_FAIL`/`REVOKED` → `preempted`, etc.).

**Estados de clúster:** `provisioning → running ⇄ stopped`, `failed`,
`deleting → deleted`.

## Superficies

- **Consola** (`web/index.html`, pestaña **Computo** — el mismo sector que
  VMs y servicios — con icono de matraz 🧪 en la sección HPC): crear clúster,
  cards con estado, submit de jobs batch/interactivos, tabla de jobs con
  créditos hold/cargo/reembolso, cancel, y visor de logs. Poll 5s.
- **CLI** (`cli/nubecita.py`): `nubecita hpc {clusters,create,status,submit,
  jobs,job,logs,cancel,delete,limits}` — p. ej.
  `nubecita hpc submit hc-abc123 --script train.py --gpus 1 --walltime 7200`.
- **Agentes**: todo es JSON con `links`/`next` accionables; `GET /hpc/limits`
  describe el vocabulario completo.

## Facturación (detalle)

- `job_hourly()` = `vm_hourly_cost(cpu, ram_mb, 0, gpus, model, interruptible=True)`.
- Hold al submit: `estimate = hourly × walltime_s/3600` (transacción atómica
  `BEGIN IMMEDIATE`; 402 `insufficient_credits` si no alcanza).
- Settlement: `charge = min(hold, hourly × walltime_real/3600)`; el resto se
  reembolsa. Borrar el clúster cancela y reembolsa lo no consumido.
- El billing por uptime **saltea** las VMs con `managed_by LIKE 'hpc:%'`
  (se paga por job, no por máquina).

## Operación

- Env: `NUBECITA_HPC_INTERVAL`, `NUBECITA_HPC_VM_IMAGE`, `NUBECITA_HPC_VM_TEMPLATE`,
  `NUBECITA_HPC_IDLE_STOP_MIN`, `NUBECITA_HPC_MAX_WALLTIME_S` (default 72h),
  `NUBECITA_HPC_MAX_CLUSTERS` (3), `NUBECITA_HPC_MAX_COMPUTE` (16),
  `NUBECITA_SLURM_SHIM_PORT` (7625).
- La VM genérica `/vm/{id}` **no** opera VMs HPC (422 con puntero a
  `/hpc/clusters`); tampoco aparecen en `GET /vm`.
- Tests: `tests/test_hpc_backend.py` (13 casos, `MemorySlurmBridge`) y
  `tests/test_hpc_console_e2e.py` (9 casos: wiring de la pestaña Computo,
  JS puro con Node y el recorrido completo que hace la consola).

## Backlog (fase 2+)

- **Clústeres compartidos** (multi-tenant: varios usuarios en un clúster,
  cuentas por usuario, cuotas) — pedido explícito 25/12, pospuesto porque la
  v1 es cluster-por-usuario y no hay tenancy compartida que resolver.
- Login node con `srun --pty` real / terminal web dentro del job interactivo.
- Warm pool de nodos compute pre-baked (imagen con slurm+munge cocidos) para
  acortar el provisioning; hoy se instalan por cloud-init en cada alta.
  (El despertar por submit ya existe: ver "tibios → calientes" arriba.)
- Accounting histórico por usuario (sacct) exportable; retención de logs
  fuera del clúster (object storage) para clústeres GPU caros.
- Fan-out de datasets: submit del mismo job K veces con índices (shards).