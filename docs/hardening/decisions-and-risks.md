# W1: Hardening del ciclo de vida de recursos — Decisiones y Riesgos

**Fecha:** 2026-12-02
**Branch:** feat/scheduler

## Resumen

W1 implementa un módulo `lifecycle.py` como OWNER único del ciclo de vida de VMs,
reemplazando los 16 `UPDATE resources SET status` dispersos en 9 funciones de app.py.
El módulo define una máquina de estados formal con transiciones CAS (compare-and-swap)
que eliminan las carreras de estado documentadas en los mapas de hallazgos.

## Qué se cambió

### 1. `lifecycle.py` — Módulo de máquina de estados

- **Status**: `provisioning`, `running`, `stopped`, `deleting`, `deleted`, `failed`
- **Events**: 10 eventos con transiciones definidas en tabla `TRANSITIONS`
- **Conjuntos con nombre**: `LIVE_FOR_QUOTA`, `OCCUPIES_NODE`, `BILLABLE`, `SSH_REACHABLE`, `TERMINAL`
- **`transition(conn, ...)`**: UPDATE atómico con CAS (solo modifica si el estado actual está en la lista permitida)

### 2. Migraciones en app.py

| Hallazgo | Cambio |
|----------|--------|
| A-13 | Stop por saldo usa `_pve_detect_kind` para elegir endpoint qemu/lxc |
| A-14 | Stop físico ANTES de la transición; si falla, el ledger queda `running` |
| A-1/A-2/A-16 | Débitos y créditos atómicos con `UPDATE ... SET credits = MAX(credits - ?, 0) RETURNING` |
| A-23 | `created_at` se parsea como UTC con `calendar.timegm`, no `mktime` |
| A-15 | `_reconcile_running_vs_pve`: 3 sweeps consecutivos sin la VM → `gone_from_backend` |
| A-10 | `_admin_vm_action` escribe el estado OBSERVADO; timeout indica operación no confirmada |
| A-9 | Provisioning fallido se persiste como `failed` (antes: `deleted`) |
| A-20 | `gw_user` usa `SSH_REACHABLE` (excluye `deleting`) |
| A-18 | Rollback de provisioning fallido llama `sshgw_down` |

### 3. Tests

- `test_lifecycle.py`: Tabla de transiciones, CAS, conjuntos
- `test_billing.py`: A-13, A-14, A-1/A-2, A-23, A-15 con fakes de PVE
- `test_tickets.py`: Puerto efímero, health-check JSON, credenciales admin seed

### 4. CI (`ci/check.py`)

- Corre todos los tests (scheduler, lifecycle, billing, harvester, tickets)
- Ratchet: 0 `UPDATE resources SET status` para VMs fuera de lifecycle
- Lean: `export --check` y `lake build` si está disponible

### 5. Formal (Lean 4)

- `scripts/export_state_tables.py`: Genera `formal/lean/Nubecita/Generated.lean`
- Teoremas verificados:
  - Nada vuelve a `provisioning`
  - Todo evento se usa
  - Estados terminales (`deleted`, `failed`) solo salen por transiciones documentadas
  - Todo estado activo alcanza un terminal
- `scripts/lean_mutants.py`: 5 mutaciones, todas detectadas (5/5)

## Decisiones de diseño

### 1. `failed` como estado terminal persistido

**Decisión:** Persistir `failed` en lugar de `deleted` para provisioning fallido.

**Justificación:** Permite distinguir VMs que fallaron de VMs borradas normalmente.
El vmid se recicla igual (`TERMINAL` incluye ambos), pero el status_reason
queda para diagnóstico.

### 2. Contador `gone_sweep_count` en columna

**Decisión:** Usar columna `gone_sweep_count` en resources (no memoria).

**Justificación:** Si el proceso reinicia, la memoria se pierde y la VM nunca
se marcaría gone_from_backend. La columna persiste entre reinicios.

### 3. Containers sin migrar (W2)

**Decisión:** Los 6 `UPDATE resources SET status` de containers siguen usando
UPDATE directo. El ratchet solo cuenta writes de VMs.

**Justificación:** Scope de W1 es VMs. Los containers no tienen el mismo
nivel de criticidad (no hay billing, no hay GPU).

### 4. `cleanup_failed`: deleted → deleting

**Decisión:** Mantener la arista `cleanup_failed` que permite re-abrir una fila
`deleted` a `deleting` cuando el cleanup físico falló.

**Justificación:** Es el caso real del bg task que muere post-delete: la fila
queda `deleted` pero la VM sigue viva en PVE. El sweep la re-abre y reintenta.

## Qué queda abierto

| Hallazgo | Estado | Notas |
|----------|--------|-------|
| A-4/A-5 | ABIERTO | Cuota check-then-act — requiere transacción serializable |
| A-8 | ABIERTO | Cola durable para provisioning — sin prioridad (ROADMAP S0.4) |
| A-19 | ABIERTO | WS broadcast con client_id visible a otros — privacidad |
| A-21 | ABIERTO | Servicios (containers): guards de estado, UNIQUE(ref_id) |
| A-22 | ABIERTO | Cloudflare tunnel read-modify-write — bajo riesgo actual |

## Riesgos de deploy

### 1. Migración de columnas

La migración agrega:
- `status_reason TEXT`
- `gone_sweep_count INTEGER DEFAULT 0`

**Mitigación:** `ALTER TABLE ADD COLUMN` es idempotente en SQLite y no bloquea.
El código verifica si la columna existe antes de agregarla.

### 2. Estado `failed` nuevo

VMs que antes quedaban `deleted` ahora quedan `failed`.

**Mitigación:** `list_vms` oculta ambos estados. `_next_vmid` trata ambos
como terminales que liberan el vmid.

### 3. Transiciones CAS

Si una transición falla (estado inesperado), el caller recibe `False` y debe
decidir qué hacer. El código anterior a veces ignoraba el estado actual.

**Mitigación:** Los callers ahora verifican el retorno y logean si falla.

## Verificación

```bash
# Correr CI completo
/tmp/nubevenv/bin/python ci/check.py .

# Correr solo los tests
/tmp/nubevenv/bin/python test_lifecycle.py
/tmp/nubevenv/bin/python test_billing.py

# Verificar Lean
cd formal/lean && ~/.elan/bin/lake build

# Correr mutantes
/tmp/nubevenv/bin/python scripts/lean_mutants.py
```


## W1 — cold review adversarial (Claude Code, sesion fresca, read-only)

Veredicto del revisor: NO para PR sin fixes. Findings reproducidos y cerrados (test_w1_review.py;
evidencia de rojo contra el HEAD previo a los fixes en ~/nubecita-hardening/w1-review-red.txt del sandbox):

- F-1 (alta) `transition(extra_set=...)` permitia pisar `status` o columnas arbitrarias (nombre de columna
  interpolado en SQL). Fix: whitelist `EXTRA_COLUMNS` = gpu_mapping, status_reason, gone_sweep_count. ROJO→VERDE.
- F-2 (critica) reconcile running-vs-PVE: `_pve_existing_in_range` tragaba el error y devolvia `{}`; 3 sweeps con
  PVE caido marcaban TODAS las VMs running como deleted. Fix: `strict=True` propaga el error; respuesta sin `data`
  o lista vacia con VMs running en el ledger = sweep salteado (permisos recortados no son "se borro todo"). ROJO→VERDE.
- F-3 (alta) provisioning que no llega a running sin excepcion: la VM y el mapping PCI de GPU quedaban vivos.
  Fix: se levanta excepcion y se reusa el rollback unico (stop+delete PVE, release GPU, sshgw_down). ROJO→VERDE.
- F-4 (media) ratchet por regex de linea evadible (multilinea, concatenacion, f-string). Fix: ratchet AST
  (`scripts/ratchet_status_writes.py`) sobre todos los .py del repo menos lifecycle.py y tests. Baseline 0.
- F-7 (baja, = A-7) 7 writes de status de containers sin guard. Fix: `lifecycle.container_set` (CAS: nunca
  resucita `deleted`). Ahora el ratchet cubre containers tambien.

No reproducidos / descartados:
- F-6 restart en `_admin_vm_action`: el test pasa tambien contra el codigo previo; igual se simplifico a
  "evento derivado del estado observado" (equivalente, mas general). No era bug.
- F-5 test que hace sys.exit(0) con asserts fallidos: requiere test malicioso; fuera de alcance.
- F-8 `_node_assigned` con literal: equivalente hoy; se migra con drivers (W2).
- F-9 `sql_in_set` sin escape: los valores son constantes del Literal; sin superficie.


## W2: Capa de drivers (NodeDriver) + Proxmox detrás de la interfaz

**Fecha:** 2026-12-02
**Branch:** feat/scheduler

### Resumen

W2 implementa una capa de abstracción para los backends de hipervisores:
- `drivers/base.py`: Protocol `NodeDriver` y `Capabilities`
- `drivers/proxmox.py`: `ProxmoxDriver` que encapsula TODAS las llamadas a PVE
- `drivers/fake.py`: `FakeDriver` en memoria para tests
- `drivers/registry.py`: `driver_for(node_row)` para obtener el driver de un nodo

### Qué se cambió

#### 1. Paquete `drivers/`

| Archivo | Propósito |
|---------|-----------|
| `base.py` | Protocol `NodeDriver` con operaciones: create_vm, start, stop, restart, status, destroy, ensure_gone, exists_map, detect_kind, next_free_id, free_gpus, claim_gpu, release_gpu, probe |
| `proxmox.py` | `ProxmoxDriver` que mueve TODOS los helpers pve_* (antes en app.py) |
| `fake.py` | `FakeDriver` en memoria para tests unitarios (fixture W3+) |
| `registry.py` | Registry de drivers por kind, con cache por node_id |

#### 2. FIX: gpu_inventory usaba /nodes/proxmox hardcodeado

Bug del mapa §1.1: `gpu_inventory` hardcodeaba `/nodes/proxmox` en vez de usar
`PVE_NODE`. Ahora usa `self._node_name` del driver, que viene de la fila `nodes`.

#### 3. Migración de app.py

Las funciones `pve_get`, `pve_post`, `pve_delete`, `pve_put`, `pve_get_sync`
ahora son **wrappers** que crean un `ProxmoxDriver` y delegan a sus métodos.
Esto hace que el comportamiento sea idéntico pero la implementación real
está en el driver.

### Qué queda abierto

| Item | Estado | Notas |
|------|--------|-------|
| Migración de call-sites | ABIERTO | 83 llamadas a pve_*/nodes/ en app.py usan los wrappers; meta: usar driver directamente |
| Scheduler con free_gpus por nodo | ABIERTO | El scheduler no conoce GPUs libres por nodo; los candidatos no incluyen free_gpus |
| HarvesterProvider detrás de Protocol | PARCIAL | Registrado en el registry, pero no implementa NodeDriver completo |

### Ratchet W2

**Ratchet AST:** `scripts/ratchet_pve_calls.py` cuenta llamadas a pve_* y
strings `/nodes/{` fuera de drivers/proxmox.py.

**Baseline antes de W2:** 83 violations
**Estado actual:** 83 violations (wrappers en app.py que usan driver internamente)
**Meta:** 0 (migrar call-sites para usar driver directamente)

Los wrappers pve_* en app.py son funcionalmente equivalentes a llamar al
driver: internamente crean un `ProxmoxDriver` y llaman sus métodos. La
migración completa es trabajo futuro (W2.5).

### Extensibilidad: cómo implementar un driver nuevo (W5/W7)

Para agregar un nuevo backend (ej: agente multi-OS, federación):

1. Crear `drivers/agent.py` con una clase que implemente `NodeDriver`:
   ```python
   class AgentDriver:
       kind = "agent"
       IMPLEMENTED = True
       
       async def status(self, vmid: int, kind: str = "") -> dict:
           # Implementar llamada al agente
           ...
   ```

2. Registrar en `drivers/registry.py`:
   ```python
   register_driver_class("agent", AgentDriver)
   ```

3. El scheduler ya elegirá nodos de ese kind si:
   - La fila `nodes` tiene `kind='agent'`
   - El driver tiene `IMPLEMENTED = True`
   - El nodo está `status='online'`

**NO hay que tocar app.py** excepto para agregar lógica específica del backend
(ej: inyección SSH diferente).

### Riesgos de deploy

1. **Comportamiento idéntico:** Los wrappers pve_* garantizan que el flujo es
   el mismo. Los tests existentes pasan sin cambios.

2. **Cache de drivers:** El registry cachea drivers por node_id. Si la fila
   `nodes` cambia, el driver cacheado puede quedar desactualizado. Mitigación:
   el cache se invalida si el `kind` del nodo cambia.

3. **Errores del driver:** `DriverError` se traduce a `HTTPException` en los
   wrappers. El status_code se preserva (502 para errores de backend, 409
   para conflictos, etc.).


## W2.6: Identidad de recursos multinodo (F2-1/F2-2)

**Decisión:** El vmid es único por instancia de nubecita, a través de TODOS sus
nodos. Así `ref_id` sin `node_id` queda inequívoco y no hay que tocar 12 WHERE.

### Justificación

1. **Menos superficie de error:** Las queries `WHERE kind='vm' AND ref_id=?` no
   necesitan agregar `AND node_id=?`. Un vmid identifica una única VM viva.

2. **Federación (W7):** Los recursos de nodos remotos usarán otra columna
   (`remote_id` o similar) con su identificador en el sistema de origen. El
   `ref_id` local sigue siendo único en nubecita.

3. **Costo aceptable:** Los vmids de clusters PVE independientes no pueden
   solaparse en el rango del pool (6100-6300). Con un solo cluster esto no
   importa; con múltiples clusters, se particionan los rangos por nodo.

### Implementación

1. **`_next_vmid(node)`:** El candidato no puede estar en:
   - El set global de vmids vivos del ledger (todos los nodos), NI
   - `exists_map(strict=True)` del nodo destino
   
   Si el driver falla, error (no adivinar).

2. **Índice único parcial:**
   ```sql
   CREATE UNIQUE INDEX IF NOT EXISTS ux_resources_vm_live
   ON resources(ref_id)
   WHERE kind='vm' AND status NOT IN ('deleted','failed')
   ```
   
   Si prod tiene duplicados vivos, el CREATE falla. En ese caso NO romper el
   boot: logear un error con los duplicados y seguir.

### Tests

- **test_drivers.py:** Test con 2 nodos fake donde pve-2 ya tiene el vmid 6100
  en su backend pero no en el ledger. `_next_vmid` para pve-2 no devuelve 6100.

- **test_lifecycle.py:** Test con una DB que tenga duplicados (boot+log) y con
  una DB limpia (índice existe, INSERT duplicado vivo falla).


## W2.6/W2.7 — cold review W2 + segunda pasada propia

Findings de la review W2 cerrados (evidencia real en docs/hardening/w2.6-red.txt):
- F2-3 asercion F-3 restaurada: el rollback DEBE destruir (mutacion sin destroy -> FAIL).
- F2-4 ratchet pve: exclusion por AST de decoradores @app.*, no por regex (el bypass /admin/nodes/{node_id}/qemu/... ahora cuenta).
- F2-5 404 restaurado para VM en ledger pero ausente del backend (antes de W2: 404; W2: 502).
- F2-1/F2-2 vmid unico por instancia: _next_vmid excluye ledger global + exists_map(strict) del nodo destino; indice unico parcial ux_resources_vm_live (si prod tiene duplicados vivos, boot sigue y loguea la lista: verificado con DB sintetica).

Encontrado en la verificacion propia (no lo vio ni el builder ni el revisor):
- test_drivers.py tenia un  en la mitad: 11 tests (cache GPU, ruteo multinodo, _next_vmid, indice unico) NUNCA corrian. Corregido; ahora 40 tests.
  Con los 40 corriendo contra 2231a70, solo 1 falla (driver caido en _next_vmid): los tests de F2-1/F2-2 no prueban el bug que dicen cerrar porque llaman _next_vmid(node_id=pve-2) directo.
- create_vm seguia llamando _next_vmid() SIN node_id -> siempre chequeaba el backend de pve-1 aunque el scheduler eligiera otro nodo. Corregido + test.
- W1 agrego failed a TERMINAL pero 10 lectores de VMs seguian con status!=deleted (failed contaba como viva: bloqueaba el reuso del vmid en el INSERT de create_vm, admin actions devolvian 409/502 en vez de 404, gateway/consola la resolvian) y 2 sweeps buscaban solo deleted. Migrados a NOT IN (deleted,failed) / IN (...). 
- OCCUPIES_NODE ya no incluye failed (cambio deliberado de test_lifecycle: el rollback destruye la VM, no ocupa capacidad).
Rojo real de estos 3 en ~/nubecita-hardening/w27-red.txt del sandbox (4 FAIL + 1 ERROR antes, 5 OK despues).


## W3: Cola durable de provisioning (sobrevive a la muerte del proceso)

**Fecha:** 2026-12-02
**Branch:** feat/scheduler

### Problema (A-8, CONFIRMED)

`create_vm` hacía `asyncio.create_task(_provision_vm_bg(...))`. Si el proceso
moría (deploy, OOM) con la fila en `provisioning`:
- nadie la reconciliaba;
- la cuota del cliente quedaba trabada;
- la GPU quedaba reservada;
- la VM podía quedar viva en el backend sin facturar.

### Solución

#### 1. Tabla `jobs` (migración idempotente)

Nueva tabla con columnas:
- `id`, `kind` ('provision_vm'), `resource_ref` (vmid), `client_id`, `node_id`
- `payload` (JSON del VMCreate + ip + host_id + mapping_id)
- `state` ('queued','running','done','failed')
- `attempts`, `lease_owner`, `lease_until` (epoch REAL), `last_error`
- `created_at`, `updated_at`

Índice único parcial `UNIQUE(kind, resource_ref)` para estados no terminales.

#### 2. `jobqueue.py` (módulo chico, sin FastAPI)

- `enqueue()`: en la MISMA transacción que el INSERT de la fila `provisioning`
- `claim()`: CAS atómico (un solo UPDATE) que toma un job `queued`, o uno
  `running` con lease vencido (dueño muerto). Incrementa `attempts`.
- `renew()`: CAS sobre `lease_owner` y `state='running'`
- `finish()`: CAS sobre owner. Un dueño que perdió el lease NO puede escribir.
- `MAX_ATTEMPTS = 3`. Al superarlo, el job pasa a `failed` y se hace rollback.

#### 3. Worker en el proceso

Loop de fondo en startup:
1. `claim()` → ejecutar `_provision_vm_bg` con el payload → `finish()`
2. Owner = `hostname:pid:uuid` por proceso
3. Renueva el lease cada `lease_s/3` con una task paralela
4. Si `renew()` devuelve False, cancela la ejecución (abortar es más seguro)

#### 4. Decisión de idempotencia ante reintento

**Decisión:** Si en el reintento el vmid ya existe en el backend (porque el
intento anterior lo creó parcialmente), lo destruimos y recreamos.

**Justificación:** Recrear es más seguro que adoptar, porque una VM a medio
crear no es confiable:
- Puede tener config incompleta (CPU, RAM, disco mal configurados)
- El networking puede estar roto (IP no asignada, bridge incorrecto)
- Las claves SSH pueden no estar inyectadas
- El mapping de GPU puede estar mal

Una VM adoptada a ciegas podría:
- Dar acceso al cliente equivocado (si el mapping SSH no está)
- Funcionar mal y generar tickets de soporte
- Consumir GPU sin que el ledger lo sepa

Destruir y recrear garantiza consistencia completa.

#### 5. Reconcile de huérfanos (filas previas a la cola)

Al boot y cada N ticks, toda fila `provisioning` sin job no terminal asociado
y con `created_at` > 15 min:
- transición a `failed` con `status_reason='orphan_provisioning'`
- rollback: ensure_gone strict (si el backend falla, NO marca failed y
  reintenta después), release_gpu si hay `gpu_mapping`, sshgw_down

Nunca toca filas con job vivo.

#### 6. Qué pasa en deploy con filas `provisioning` en vuelo

El reconcile de huérfanos espera 15 minutos antes de marcarlas. Esto da tiempo
para que:
1. El nuevo proceso levante y el worker reclame el job con lease vencido
2. El provisioning se complete normalmente

Si después de 15 minutos la fila sigue en `provisioning` sin job activo, es
porque:
- El job se creó pre-W3 (antes de la migración) → se marca `failed`
- El job desapareció por corrupción → se marca `failed`

En ambos casos, el rollback destruye la VM y libera recursos.

### Formal: TLA+ del claim/lease/finish

Especificaciones en `formal/tla/`:
- `JobLease.tla` + `JobLease.cfg` (Fixed): pasa sin violaciones
- `JobLease_Buggy_NoCAS.cfg`: claim sin CAS → viola AtMostOneExecutor
- `JobLease_Buggy_NoOwnerCheck.cfg`: finish sin chequear owner → viola OnlyHolderWrites

Invariantes verificados:
- A lo sumo un owner vivo ejecuta un job
- Solo el holder actual escribe el resultado
- Un job `done` no vuelve a correr

El stall (proceso vivo con heartbeat congelado) está modelado como acción
explícita. El fix aborta cuando `renew()` devuelve False.

### Riesgos de deploy

1. **Migraciones idempotentes:** La tabla `jobs` se crea con `IF NOT EXISTS`.
   El índice único parcial también. No rompe el boot.

2. **Filas `provisioning` existentes:** El reconcile de huérfanos las maneja
   después de 15 minutos. Mientras tanto, el worker no las toca porque no
   tienen job asociado.

3. **Worker único:** El worker corre en el mismo proceso que la API. Si hay
   múltiples instancias (scale-out), cada una tiene su worker. Los leases CAS
   garantizan que solo una procesa cada job.

4. **Pérdida de jobs:** Si el INSERT del job falla pero el INSERT del recurso
   se committea... no puede pasar: están en la MISMA transacción. Si una
   falla, el rollback deshace ambas.

### Tests

Ver `test_jobqueue.py`:
- Encolado atómico con la fila
- Dos owners compiten por claim: uno gana
- Lease vencido tomado por otro owner
- Crash simulado con recovery
- MAX_ATTEMPTS agotado → recurso `failed`, GPU liberada
- Huérfano sin job > 15 min → `failed` + rollback
- Huérfano con backend caído: no cambia nada
- Fila `provisioning` con job vivo: no se toca
- create_vm response igual que antes

Evidencia de rojo en `docs/hardening/w3-red.txt`.


## W3.3 — cold review W3 (Claude Code, sesion fresca)

Veredicto revisor: NO sin fixes. Verificado OK por el revisor: claim concurrente (gana uno), zombie no puede finish,
fence dentro de la transaccion, reconcile no toca jobs queued, MAX_ATTEMPTS = 3 ejecuciones exactas, huerfano con backend caido no se toca.
Mutantes sobrevivientes del revisor -> matados con test_w33.py:
- sacar strict=True del reintento: ahora MATADO (backend caido en reintento no crea).
- sacar provision_task.cancel(): ahora MATADO (perder el lease cancela la ejecucion).
Corrida de mutantes propia (~/nubecita-hardening/w33-mutants.txt): strict MATADO, cancel MATADO, fence-en-transaccion MATADO,
pre-check de fence SOBREVIVE — esperado: es una optimizacion (evita side effects de mas); la garantia la da el fence en transaccion.
Abierto (documentado, no bloqueante): el modelo TLA+ cubre la escritura del job/recurso, no los side effects en el backend de un
zombie cancelado a mitad; la mitigacion es el ensure_gone strict del siguiente intento + reconcile de huerfanos. Renew sin estados
nuevos es esperado (idempotente con lease valido).


## W4: Multinodo dedicado F1 + huecos de estado restantes

**Fecha:** 2026-12-02
**Branch:** feat/scheduler

### Resumen

W4 cierra los huecos de estado del mapa A que quedaban abiertos e implementa
la funcionalidad F1 de multinodo dedicado.

### Qué se cambió

#### 1. A-19: WS broadcast filtrado por client_id

**Antes:** `_resource_event_broadcast` enviaba a TODOS los clientes conectados,
exponiendo client_id y vmids ajenos.

**Después:** Cada cliente solo recibe eventos de sus propios recursos. Los
admins reciben todo. Test: `test_w4.py::TestWSBroadcastPrivacy`.

#### 2. A-12: last_used_at throttling (60s)

**Antes:** Cada request API actualizaba `last_used_at` (write por request).

**Después:** Solo actualiza si pasaron más de 60 segundos. Reduce contención
SQLite en hot path de auth.

#### 3. A-21: create_service INSERT antes de Nomad submit

**Antes:** Se hacía POST a Nomad y después INSERT. Si el INSERT fallaba, el
job quedaba corriendo sin fila en el ledger. No había UNIQUE sobre ref_id.

**Después:**
- Migración agrega índice único `ux_resources_service_live` sobre (client_id, kind, ref_id).
- INSERT con BEGIN IMMEDIATE primero, POST a Nomad después.
- Si Nomad falla, se marca el servicio como 'deleted' con status_reason.
- Duplicado del mismo nombre da 409.

#### 4. A-4/A-5: Cuota y crédito atómicos en create_vm

**Antes:** `_check_vm_quota` hacía el check en una transacción separada del
INSERT → dos requests concurrentes podían superar max_vms.

**Después:** BEGIN IMMEDIATE + count de VMs vivas + check de crédito + INSERT,
todo en la misma transacción. Test: `test_w4.py::TestQuotaAtomic`.

#### 5. F1: Multinodo dedicado

- **Alta de nodos:** POST /admin/nodes con probe automático. Si el probe falla,
  el nodo queda 'offline' con el motivo en 'health'. El token NO se guarda en
  la DB (solo token_ref como referencia a variable de entorno).

- **Heartbeat:** Loop `node_heartbeat_loop` que hace probe() de cada nodo
  online/drain cada N ticks (default 60s). Si falla K veces seguidas (default 3),
  el nodo pasa a 'offline'. NUNCA se tocan las VMs del nodo.

- **Drain:** status='drain' hace que el scheduler no elija el nodo, pero las VMs
  existentes siguen operando normalmente.

- **Red por nodo:** Columnas `net_bridge`, `net_gw`, `net_prefix` por nodo (default
  a las constantes globales BRIDGE/CLOUD_GW/VM_NET_PREFIX). La IP se sigue
  derivando del vmid (único por instancia).

### Decisiones de diseño

#### 1. No hay reserva contable de crédito

**Decisión:** El chequeo de crédito verifica que el saldo cubra el costo de 1
hora de la nueva VM, pero no reserva nada.

**Justificación:** Simplicidad. El billing corre cada minuto y detiene VMs con
saldo 0. El check atómico previene crear N VMs con saldo para 1 (el segundo
create ve la cuota consumida por el primero).

#### 2. Token de nodo como referencia, no valor

**Decisión:** `token_ref` es el nombre de una variable de entorno (ej:
`PVE_TOKEN__pve2`), no el token mismo.

**Justificación:** No guardar secretos en la DB. El admin debe setear la
variable de entorno en el proceso antes de que el driver la use.

#### 3. Heartbeat NO toca VMs

**Decisión:** Cuando un nodo pasa a 'offline' por heartbeat, sus VMs quedan
intactas (no se migran, no se paran).

**Justificación:** El nodo puede estar caído para nubecita pero las VMs siguen
corriendo. Migración/parada es decisión manual del admin.

### Tests

Ver `test_w4.py`:
- WS broadcast privacy (cliente vs admin)
- last_used_at throttling
- Servicio duplicado → 409
- Cuota concurrente respeta max_vms
- Scheduler distribuye entre nodos
- Nodo en drain no es seleccionado
- Nodos llenos → 409
- GPU solo va a nodo con GPU libre

Evidencia de rojo en `docs/hardening/w4-red.txt`.

### Qué queda abierto

| Hallazgo | Estado | Notas |
|----------|--------|-------|
| A-22 | ABIERTO | Cloudflare tunnel read-modify-write — bajo riesgo actual |

### Mutation testing (scripts/mutants_w4.sh)

4 mutantes definidos, 4 matados:

| Mutación | Resultado | Test que lo mata |
|----------|-----------|------------------|
| Sacar BEGIN IMMEDIATE de create_vm | MATADO | test_begin_immediate_in_create_vm |
| Romper chequeo de crédito atómico | MATADO | test_credit_check_inside_transaction |
| Quitar filtro client_id en broadcast WS | MATADO | test_client_only_receives_own_events |
| Scheduler acepta nodos drain | MATADO | test_drain_only_node_rejected |

Corrida completa:
```
$ ./scripts/mutants_w4.sh
sacar BEGIN IMMEDIATE de create_vm: MATADO
romper chequeo de credito atomico: MATADO
quitar filtro client_id en broadcast WS: MATADO
scheduler acepta nodos drain: MATADO
```


## W4.2: Bugs e2e multinodo (test_w42.py)

**Fecha:** 2026-12-02
**Branch:** feat/scheduler

### Resumen

W4.2 corrige 3 bugs encontrados por test_w42.py (e2e multinodo real contra la app):
1. GPU en el nodo equivocado (multinodo roto para GPU)
2. Crédito no agregado (A-5 a medias)
3. Heartbeat no testeable y nodos offline nunca vuelven

### Bug 1: GPU en el nodo equivocado

**Qué pasaba:**
- `_scheduler_candidates_async` solo consultaba `free_gpus` si `nodes.gpus > 0`
- `_claim_free_gpu` y `_release_gpu` siempre iban a "pve-1" hardcodeado

**Fix:**
- Con `need_gpu`, consultar `free_gpus` al driver de CADA nodo candidato (el driver es
  la verdad, no la columna `nodes.gpus`)
- `_claim_free_gpu(prefer_model, node_id)` y `_release_gpu(mapping_id, node_id)` usan
  el driver del nodo pasado
- Todos los call-sites de `_release_gpu` actualizados para pasar `node_id`

### Bug 2: Crédito no agregado

**Qué pasaba:**
- 5 POST en ráfaga con saldo para 1,5 VM-hora creaban 5 VMs
- El check solo verificaba el costo de la VM nueva, no el costo agregado

**Fix:**
- Dentro de la misma transacción BEGIN IMMEDIATE:
  - Calcular costo de TODAS las VMs vivas del cliente (en LIVE_FOR_QUOTA ∪ BILLABLE)
  - Verificar `saldo >= Σ(costo VMs vivas) + costo(nueva)`
- HTTP 402 para créditos insuficientes, 403 para cuota excedida

### Bug 3: Heartbeat no testeable y nodos offline nunca vuelven

**Qué pasaba:**
- La lógica vivía en un `while True` con `sleep` → no testeable
- Solo seleccionaba `status IN ('online','drain')` → nodos offline por heartbeat nunca
  se volvían a probar

**Fix:**
- Extraer `async def _heartbeat_tick()` con la lógica de una vuelta
- El tick también prueba nodos `offline` con `health LIKE 'probe_failed%'`
  (caídos por heartbeat, no por admin)
- Un probe OK sobre un nodo offline-por-heartbeat lo devuelve a `online`
- Nodos offline por admin o en drain conservan su status
- NUNCA se tocan las VMs

### Tests

Ver `test_w42.py`:
- `test_gpu_se_reserva_en_el_nodo_elegido`: GPU se reserva en pve-2, no pve-1
- `test_rafaga_credito_alcanza_para_una`: 5 POST concurrentes solo crean 1 VM
- `test_offline_sin_tocar_vms_y_vuelve`: nodo vuelve a online tras recuperarse

Evidencia de rojo→verde en `docs/hardening/w4.2-red.txt`.

### Mutation testing (W4.2)

3 mutantes adicionales, todos matados:

| Mutación | Resultado | Test que lo mata |
|----------|-----------|------------------|
| _claim_free_gpu vuelve a "pve-1" fijo | MATADO | test_gpu_se_reserva_en_el_nodo_elegido |
| Crédito solo mira la VM nueva | MATADO | test_rafaga_credito_alcanza_para_una |
| Tick no reconsulta nodos offline | MATADO | test_offline_sin_tocar_vms_y_vuelve |


## W4.3: Cierre de cold review W4 + bloqueante F1

**Fecha:** 2026-12-02
**Branch:** feat/scheduler

### Resumen

W4.3 cierra los hallazgos de la cold review W4 (w4-review.md):
- B1: Token multinodo en ProxmoxDriver (bloqueante F1)
- B2: Heartbeat CAS para evitar pisar decisiones del admin
- B3: 3 mutantes sobrevivientes de la review

### B1: Token multinodo en ProxmoxDriver

**Problema verificado en el código:**
- `self._token_val = _PVE_TOKEN_VAL` usaba el global siempre
- `self._node_name = "proxmox"` estaba fijo
- Por eso el procedimiento de docs/operar-nodos.md NO funcionaba

**Fix:**
- **Token:** Si hay `token_ref`, se lee el env con ese nombre (formato completo
  `user@realm!tokenid=uuid`). Si falta token_ref, solo para pve-1 y por compat,
  se usan los globales actuales. El header queda byte-idéntico al de hoy.
  Un nodo con token_ref que apunta a un env inexistente falla con motivo claro
  (no cae al token global).

- **token_ref restringido:** Solo acepta `^(PVE_TOKEN__|HARVESTER_TOKEN__)[A-Za-z0-9_]+$`
  o `HARVESTER_TOKEN_VAL` (legacy). Otros valores dan 400 (evita exfiltración
  de secretos arbitrarios vía probe a endpoint malicioso).

- **pve_node:** Nueva columna (default 'proxmox', migración idempotente). En el
  alta, si viene vacío, se autodescubre con `GET /nodes` en el probe. Si hay
  exactamente un nodo, se usa ese; si hay más, error con la lista.

**Test:** `TestMultinodoHeadersViaFakeServer` - servidor HTTP fake en localhost
que registra el header Authorization y responde `/nodes` y `/version`. Se dan
de alta 2 nodos PVE con tokens distintos y se verifica que cada uno manda SU
token y usa SU pve_node en los paths.

### B2: Heartbeat CAS para evitar pisar al admin

**Problema de la review:**
El tick puede pisar una decisión manual del admin si el nodo estaba `offline`
por heartbeat, el tick lee la fila, el admin cambia el `health` manualmente,
y luego el tick termina con probe OK y escribe `status='online'`.

**Fix:**
- La recuperación usa `WHERE id=? AND status='offline' AND health LIKE 'probe_failed%'`
  (CAS sobre el estado leído)
- El pase a offline usa `WHERE id=? AND status IN ('online','drain')`
- Si el admin cambió el health/status entre el SELECT y el UPDATE, el tick
  no pisa la decisión del admin

**Test determinista:** `TestHeartbeatCAS.test_recovery_uses_cas_on_health` -
el admin cambia el health durante el probe (monkeypatch). El tick no pisa al admin.

### B3: Mutantes sobrevivientes

| Mutante | Test que lo mata |
|---------|------------------|
| `_row_node_id` devuelve None | `TestRowNodeIdNone.test_historic_row_without_node_id_uses_pve1` |
| Heartbeat recovery sin CAS | `TestHeartbeatCAS.test_recovery_uses_cas_on_health` |
| 402/403 invertidos | `Test402vs403Codes.test_402_in_atomic_check` |

### Documentación actualizada

- `docs/operar-nodos.md`: Procedimiento corregido con token_ref y pve_node

### No verificado

- **PVE real multinodo:** El test usa servidor fake local. La operación contra
  PVE real queda NO verificada (requiere un segundo nodo PVE físico).

### Tests

Ver `test_w43.py` - 16 tests que FALLAN en d35c29f (el commit base).
Evidencia de rojo en `docs/hardening/w4.3-red.txt`.

### Mutation testing (W4.3)

3 mutantes adicionales, todos matados (ver `scripts/mutants_w4.sh`).


## W5: Sistema de agentes para máquinas dedicadas (F2)

**Fecha:** 2026-12-02
**Branch:** feat/scheduler

### Resumen

W5 implementa el sistema de agentes que permite sumar cualquier máquina
dedicada (Linux/Windows/macOS) al pool de nubecita con un solo comando.

### Qué se cambió

#### 1. Enrolamiento con token de un solo uso

- `POST /admin/agent-tokens`: admin genera token con TTL (default 1h)
- `POST /agent/enroll`: agente consume token (CAS) y recibe credencial
- El consumo del token es atómico: dos enrolls concurrentes dan exactamente 1 éxito

#### 2. Canal solo saliente (pull)

- `POST /agent/heartbeat`: actualiza last_seen e inventario
- `POST /agent/poll`: long-poll para comandos (25s default)
- `POST /agent/ack`: confirma ejecución de comando

#### 3. Tablas nuevas

- `agent_enroll_tokens`: tokens de enrolamiento (hash, expires_at, used_at)
- `agent_credentials`: credenciales de agentes (hash por nodo)
- `agent_commands`: cola de comandos (pending → leased → done/failed/cancelled)
- `agent_inventory`: último heartbeat del agente

#### 4. `drivers/agent.py`: AgentDriver

- Implementa `NodeDriver` (W2)
- Las operaciones encolan comandos y esperan ack con timeout
- `exists_map(strict=True)` falla si el heartbeat es muy viejo

#### 5. Agente de referencia: `agent/nubecita_agent.py`

- Python stdlib + httpx
- `nubecita-agent enroll --server URL --token T`
- `nubecita-agent run`
- Runtimes: `FakeRuntime` (tests), `QemuRuntime` (Linux KVM)

### Decisiones de diseño

#### 1. Token de enrolamiento con CAS

**Decisión:** El consumo del token usa CAS atómico.

**Justificación:** Dos agentes con el mismo token (copy-paste accidental)
crearían dos nodos apuntando a la misma máquina física. El CAS garantiza
que solo uno tenga éxito.

#### 2. Heartbeat NO escribe status directamente

**Decisión:** El heartbeat actualiza agent_inventory pero NUNCA
resources.status.

**Justificación:** Cualquier efecto sobre el ledger pasa por lifecycle
y el reconcile existente. Esto mantiene el invariante del ratchet
(0 writes de status fuera de lifecycle).

#### 3. Fencing del ack tardío

**Decisión:** Un ack con lease vencido se rechaza (409).

**Justificación:** Si el timeout canceló el comando y otro agente lo
reclamó, un ack tardío del primer agente no debe tener efecto.
Esto se modela en TLA+ (formal/tla/AgentCommands.tla).

#### 4. SSH modo reverse NO implementado

**Decisión:** El modo reverse (túnel saliente del agente para NAT) queda
diseñado pero NO implementado en W5.

**Justificación:** El modo direct (el agente reporta IP:puerto en el
heartbeat) cubre el caso común. El modo reverse requiere más trabajo
(túnel SSH inverso, gestión de puertos dinámicos).

### Qué queda NO verificado

| Item | Estado | Notas |
|------|--------|-------|
| KVM real | NO verificado | /dev/kvm no existe en CI; verificar manualmente |
| Windows (Hyper-V) | NO implementado | Documentado en docs/agente-otros-os.md |
| macOS (Lima) | NO implementado | Documentado en docs/agente-otros-os.md |
| NAT reverse | NO implementado | Diseñado, no implementado |

### Tests

Ver `test_w5.py` - 15 tests:
- Enrolamiento: token válido/inválido/expirado/reusado
- Concurrencia: 10 threads con mismo token → exactamente 1 éxito
- Seguridad: credencial de agente NO sirve para /vm ni /admin/*
- Ack de comando ajeno → 403
- Ack tardío (lease vencido) → 409 (fencing)
- Heartbeat con vmid ajeno se ignora

### Formal: TLA+ (formal/tla/AgentCommands.tla)

Invariantes:
- NoDoubleEffect: un comando tiene efecto a lo sumo una vez
- NoStaleAck: un ack tardío o reasignado no tiene efecto

Configuraciones:
- AgentCommands.cfg (Fixed): pasa sin violaciones
- AgentCommands_Buggy.cfg (BugNoFence=TRUE): viola NoDoubleEffect

### Mutation testing (scripts/mutants_w5.sh)

5 mutantes definidos, 4 matados + 1 verificado por ratchet:

| Mutación | Resultado |
|----------|-----------|
| Sacar CAS del enroll | MATADO |
| Sacar chequeo de nodo en ack | MATADO |
| Sacar fencing del ack tardío | MATADO |
| Heartbeat escribe status | Verificado por ratchet (baseline 0) |
| exists_map(strict) ignora antigüedad | MATADO |


## W5.1 — Cliente → Nodo Agent E2E

### Problema
El camino del cliente hacia un nodo agent NO funcionaba:
1. El provisioning llamaba `create_lxc()` que AgentDriver no tiene
2. El agente reportaba `ssh_reach = {"host": "127.0.0.1"}` fijo
3. No existía `_ssh_target_for_vm()` para resolver destinos SSH en agentes

### Decisiones

**D-5.1.1: Dispatch por capacidad del driver**
- El provisioning detecta `drv.kind == "agent"` y usa `create_vm(spec)` para agentes
- El path Proxmox sigue usando `create_lxc(data)` byte-idéntico al código pre-W5.1
- No hay `if kind == 'agent'` desparramado; la lógica está en un solo lugar

**D-5.1.2: IP de salida real del agente**
- El agente detecta su IP de salida con el truco del socket UDP connect (no envía nada)
- Soporta `--advertise-host` para override en entornos con NAT complejos
- El server rechaza loopback explícitamente (127.0.0.1, localhost)

**D-5.1.3: `_ssh_target_for_vm(vmid)`**
- Nueva función que resuelve destino SSH para cualquier VM
- Nodos agent: lee `ssh_reach` del último heartbeat
- Nodos PVE: IP derivada del vmid (como antes)

**D-5.1.4: `_require_supported_node()` en vez de `_require_pve_row()`**
- Nueva función que permite nodos PVE y agent
- Otros backends (harvester) siguen bloqueados hasta su e2e

### Riesgos

**R-5.1.1: Agente con IP incorrecta** (BAJO)
- Mitigación: el server rechaza loopback; el agente puede usar --advertise-host
- Si la IP es incorrecta, SSH falla pero la VM sigue corriendo

**R-5.1.2: Heartbeat viejo** (BAJO)
- Si el heartbeat tiene >120s, `_ssh_target_for_vm` devuelve `None`
- El gateway SSH falla con error claro, no con timeout

### Mutantes verificados
1. `provisioning agente usa create_lxc`: MATADO por test_w51
2. `_ssh_target_for_vm ignora heartbeat`: MATADO por test_w51
3. `delete en agente no llega al runtime`: MATADO por test_w51
4. `heartbeat escribe resources.status`: MATADO por test_w5 (ratchet)

## W5.2 — verificacion propia de W5.1 (no lo vio el builder)
- gw_user (lo que consume gateway/gwssh para el SSH del usuario) seguia devolviendo vmIp_of(): para VMs en
  nodos agent el gateway apuntaba a una IP de la red PVE. Ahora usa _ssh_target_for_vm (host+port) y gwssh
  conecta con -p PORT. La clave "ip" se mantiene (compat) y apunta al mismo host.
- El spec a los agentes mandaba ssh_key (string) y el runtime lee ssh_keys (lista): la clave del usuario se
  perdia. Ademas faltaba la clave de salto del gateway. Ahora ssh_keys = [claves del cliente, clave de salto].
- vmIp_of tenia una query muerta a clients.subnet que en DBs sin esa columna tira OperationalError y rompia
  gw_user entero. Eliminada (el resultado nunca se usaba).
- NO verificado en real: SSH end-to-end usuario -> gateway -> agente -> VM (no hay KVM ni host agente real).

## W5.3 — cierre de la cold review W5 (veredicto revisor: aprobado con observaciones)

- F1/F3 (review): el rechazo de loopback no tenia test, y ssh_reach.host se guardaba sin validar (el revisor lo
  dio por "no explotable" por las comillas en gwssh). Riesgo real mas alla de la inyeccion: un agente hostil
  podia apuntar el gateway SSH (que corre con la clave de salto, como root) a cualquier host interno
  (169.254.169.254, la red de VMs PVE, loopback del gateway). Fix: _valid_ssh_reach_entry valida al guardar
  y al leer (IP literal, sin loopback/link-local/multicast/unspecified/reservada, fuera de VM_NET_PREFIX/24,
  puerto int 1..65535, solo vmids propios). gwssh valida host/puerto y usa "--" antes del destino.
  test_w53.py (22 rojos contra 81d5946), 7/7 mutantes MATADO (scripts/mutants_w53.sh).
- Efecto colateral detectado: el agente sin DNS resolvible cae a 0.0.0.0 y ahora el server lo rechaza (correcto);
  test_w51 usa advertise_host (equivale a --advertise-host).
- F2 (rate limit en /agent/enroll): no se implementa; token de 256 bits. Queda como pendiente operativo.
- F4: limites de confianza documentados para el admin en docs/sumar-maquina.md.
- TLA+ AgentCommands: lo corre ci/check.py (el revisor no lo ejecuto, CI si).
- NO verificado en real: KVM, SSH completo usuario->gateway->agente->VM, Windows, Mac, NAT reverse.
  Deteccion de "ack ok sin crear": depende del reconcile contra el inventario del agente; no verificado e2e.

## W6.1 — Dueño-primero con agente real

### Decisiones

1. **OwnerPolicy como protocolo**: El agente acepta un `owner_policy` que implementa
   `.state() -> (bool, str)`. Esto permite múltiples fuentes de detección:
   - `ManualFlag`: archivo en disco, controlado por `pause-now`/`resume-now`
   - `Schedule`: ventanas horarias configurables
   - `LinuxIdle`: best-effort via loginctl o /proc/loadavg
   - `Combined`: cualquiera activo ⇒ activo

2. **Antiflapping con contador**: Se agregó `inactive_heartbeat_count` a `agent_inventory`.
   El resume solo se ejecuta después de `OWNER_INACTIVE_THRESHOLD` heartbeats inactivos
   consecutivos (default 3). Cualquier heartbeat activo resetea el contador.

3. **Deduplicación de comandos**: Antes de encolar suspend/resume, se verifica que no
   exista un comando pending/leased para el mismo vmid. Esto evita N suspends/resumes
   por heartbeat.

4. **Retry de operaciones fallidas**: Si un resume falla (ack con ok=False), el VM
   queda paused. En el siguiente heartbeat (si sigue inactive y supera el threshold),
   se re-encola el resume. Ídem para suspend fallido mientras el dueño está activo.

5. **QemuRuntime con QMP**: Se agregó `-qmp unix:<vm_dir>/qmp.sock,server,nowait` al
   argv de QEMU. `suspend()` envía `{"execute":"stop"}`, `resume()` envía
   `{"execute":"cont"}`.

6. **UI wording**: El pill de `paused` muestra como title "Pausada: la máquina donde
   corre la está usando su dueño; vuelve sola". El checkbox dice "Interrumpible (más
   barato: se puede pausar si el dueño de la máquina la necesita)".

### Qué queda NO verificado en real

- **QMP real**: El test usa FakeRuntime con _qmp mockeado. La implementación real
  del protocolo QMP (socket Unix, greeting, capabilities) no está ejercitada en tests.

- **Idle real**: LinuxIdle usa loginctl y /proc/loadavg; en el sandbox no hay sesiones
  reales ni carga representativa.

- **Windows/Mac**: OwnerPolicy tiene Schedule y ManualFlag que son portables, pero
  LinuxIdle es solo Linux. En Mac/Windows usaría ManualFlag o una policy custom.

- **Timing del heartbeat**: El test usa heartbeats inmediatos; en real hay 30s entre
  heartbeats. El flapping real depende del timing del dueño vs los intervalos.

### Mutantes cubiertos

Todos en `scripts/mutants_w6.sh`:
- heartbeat sin owner_active → matado por test_agente_real_reporta_owner_y_pausa
- sin dedup de suspend → matado por test_sin_suspend_duplicados
- resume sin threshold → matado por test_antiflapping_resume_tras_N
- sin reintento de resume → matado por test_resume_fallido_se_reintenta
- suspend sin QMP → matado por test_qmp_stop_cont

## W6.2 — verificacion propia de W6.1
- 2 de los 5 mutantes de W6.1 reemplazaban un COMENTARIO (no mutaban nada) y sobrevivian. Reescritos para
  mutar codigo real (dedup con estado imposible; threshold con == en vez de >=). 10/10 MATADO.
- El dedup de suspend/resume usaba args_json LIKE "%\"vmid\": N%": un suspend activo de la VM 61010 bloqueaba el
  de la 6101 (que quedaba sin pausar con el dueño activo). Ahora json_extract exacto. test_w62.py (rojo en
  docs/hardening/w6.2-red.txt).


## W7: Federación invisible entre nubecitas (F4)

**Fecha:** 2026-12-02
**Branch:** feat/scheduler

### Resumen

W7 implementa la federación P2P entre instancias de nubecita:
- Identidad de instancia (clave Ed25519)
- Peering bilateral (tabla fed_peers)
- Firma de requests HTTP entre instancias
- Endpoints /fed/v1/* para delegaciones
- Ledger bilateral firmado

### Qué se cambió

#### 1. `federation.py` — Módulo de federación

- Generación y persistencia de clave Ed25519 de instancia (0600)
- `GET /fed/v1/identity`: devuelve instance_id y public_key
- Firma de requests salientes y verificación de respuestas
- `user_ref_for()`: HMAC opaco del username
- Validación de `ssh_reach` devuelto por providers

#### 2. Tablas nuevas

- `fed_peers`: peers conocidos con acuerdo
- `fed_delegations`: VMs delegadas a/desde peers
- `fed_ledger`: asientos de uso firmados
- `fed_nonces`: replay protection
- `fed_advertisements`: cache de advertisements

#### 3. `drivers/federated.py` — FederatedDriver

- Implementa `NodeDriver` para nodos virtuales que representan peers
- Delega operaciones vía HTTP firmado a `/fed/v1/delegations/*`
- El scheduler lo ve como un nodo más con `origin=federated`

#### 4. Cambios en scheduler.py

- Hard filter: `origin=federated` solo para pedidos interrumpibles
- Score: federated > local (se prefiere local)

#### 5. Endpoints admin

- `POST/PATCH/GET /admin/federation/peers`: gestión de peers
- `GET /admin/federation/peers/{id}/balance`: balance del ledger
- `POST /admin/federation/peers/{id}/settlement`: genera acta

#### 6. Endpoints de federación

- `GET /fed/v1/identity`: público
- `GET /fed/v1/advertisement`: capacidad disponible (auth requerida)
- `POST /fed/v1/delegations`: crear delegación
- `GET/POST /fed/v1/delegations/{id}/*`: operaciones sobre delegaciones
- `POST /fed/v1/usage-reports`: recibir reportes de uso

### Decisiones de diseño

#### 1. Clave de instancia en archivo, no en DB

**Decisión:** La clave Ed25519 se genera al boot si no existe, en un archivo
configurable con permisos 0600. NUNCA va en la DB.

**Justificación:** La clave privada es material criptográfico crítico. Un
backup de la DB no debería incluir la clave de firmado.

#### 2. Solo HTTP firmado, no mTLS

**Decisión:** Firma HTTP (headers X-Fed-*) en lugar de mTLS.

**Justificación:** Más simple de depurar con curl y de atravesar proxies
universitarios. La firma cubre el body además del transporte.

#### 3. user_ref opaco (HMAC)

**Decisión:** El provider nunca ve el email/username del usuario. Solo un
HMAC opaco que permite trazabilidad sin exponer identidad.

**Justificación:** Mínima exposición de datos personales al provider.

#### 4. VMs federadas siempre interrumpibles

**Decisión:** El scheduler NUNCA manda una VM no interrumpible a un nodo
federado.

**Justificación:** El SLA de una VM no interrumpible no se puede garantizar
en hardware ajeno.

#### 5. Ledger bilateral, no blockchain

**Decisión:** Cadena de asientos firmados por ambas partes, guardada
localmente por cada par.

**Justificación:** N=2..20 instituciones no justifica consenso global. Las
contrapartes son instituciones reales con acuerdo firmado.

### Dependencia nueva

- `cryptography` para Ed25519: `pip install cryptography`

### Tests

- `test_w7.py`: 31 tests unitarios
- `test_w7_e2e.py`: 8 tests e2e con 2 instancias reales

### Formal: TLA+ (`formal/tla/FedLedger.tla`)

Invariantes:
- `NoEntryWithoutBothSigs`: un asiento "confirmed" tiene ambas firmas
- `ChainIntegrity`: seq es monótono
- `NoDoubleCharge`: idempotencia por delegation_id y seq

Configuraciones:
- `FedLedger.cfg` (Fixed): pasa sin violaciones
- `FedLedger_Buggy.cfg` (BugNoSeqCheck=TRUE): viola `NoDoubleCharge`

### Mutation testing (`scripts/mutants_w7.sh`)

8 mutantes definidos:
1. No verificar firma → MATADO
2. No chequear nonce → MATADO
3. Scheduler acepta no-interrumpible en federado → MATADO
4. Delegación no idempotente → MATADO
5. Ledger sin chequeo de seq → MATADO
6. Provider ignora max_debt → MATADO
7. Consumer acepta ssh_reach sin validar → MATADO
8. Peer opera delegación ajena → MATADO

### Qué queda NO verificado en real

- **Dos nubecitas reales en redes distintas**: el test usa localhost
- **HTTPS real**: el test usa HTTP con `FED_ALLOW_HTTP_FOR_TESTS=1`
- **SSH real cruzando instituciones**: el test usa FakeDriver
- **Latencia de red**: el test asume ~0 latencia
- **Firma de acta por UI**: solo genera el JSON
- **Settlement en plata**: fuera del alcance
- **Re-federar a un tercer par (transit)**: prohibido en v1

### Fuera del MVP (documentado)

- Directorio de federación (hace falta el 3er par)
- Invitaciones por UI
- Firma del acta por UI
- Settlement en plata
- Transit/re-exportación de capacidad
- GPU en federación
- Datos/volúmenes compartidos


## W7.1: Federación real (cliente → consumer → provider → VM)

**Fecha:** 2026-12-02
**Branch:** feat/scheduler

### Resumen

W7.1 completa el camino real de un cliente de nubecita A que crea una VM que
se ejecuta físicamente en nubecita B. Levanta DOS nubecitas reales con uvicorn
(DBs y claves propias) y verifica el flujo completo.

### Qué se cambió

#### 1. FederatedDriver completo

- `drivers/federated.py`: HTTP firmado al par para create/start/stop/delete
- Verifica firma de respuestas (OBLIGATORIO)
- `_get_delegation_by_local_vmid()` para operaciones sobre VMs existentes

#### 2. Integración con scheduler y POST /vm

- `federated` registrado en `_PROVIDER_KINDS`
- `_next_vmid` maneja nodos federated (vmid local, no consulta backend)
- `_ssh_target_for_vm` branch para nodos federated (lee ssh_reach de delegación)
- `_require_supported_node` acepta kind='federated'
- `_provision_vm_bg` branch federated que crea delegación y hace polling

#### 3. Provider usa el camino real (job queue)

- `fed_create_delegation` usa BEGIN IMMEDIATE + INSERT + jobqueue.enqueue
- El worker ejecuta `_provision_vm_bg` con el driver del nodo local
- Responde `status: provisioning`; consumer hace polling

#### 4. Respuestas firmadas en /fed/v1/*

- `_fed_signed_response()` helper para firmar JSON
- Todos los endpoints de federación firman sus respuestas
- Consumer verifica firma de respuesta (sin firma → DriverError 401)

#### 5. UsageReports (ledger bilateral)

- Provider emite reportes cada `FED_USAGE_INTERVAL` segundos
- Firma con su clave de instancia sobre `compute_entry_hash`
- Consumer verifica firma Y cadena de hashes (`prev_hash`)
- Consumer contra-firma y devuelve la contra-firma
- Ambos guardan el asiento con las dos firmas

#### 6. Refresco de delegaciones (paused)

- `_fed_heartbeat_tick()` consulta GET /fed/v1/delegations para cada delegación
- Refleja estado (running, paused, stopped, failed) vía lifecycle
- Par muerto: `FED_PEER_DEAD_SECONDS` → VM failed vía `peer_lost`

#### 7. Evento lifecycle `peer_lost`

- Nuevo evento: running/paused/stopped → failed
- Para VMs federadas cuando el par no responde

### Decisiones de diseño

#### 1. vmid local para VMs federadas

**Decisión:** El consumer asigna un vmid LOCAL de su pool para la VM federada.
El provider asigna otro vmid (también local) para la VM física.

**Justificación:** El vmid del consumer es para su ledger y facturación. El
vmid del provider es para su backend (agente/PVE). No hace falta sincronizarlos.

#### 2. Tope de deuda con costo estimado

**Decisión:** `deuda + costo_estimado > max_debt`, no solo `deuda >= max_debt`.

**Justificación:** Evita que el consumer pueda siempre crear una VM más cuando
la deuda actual está justo en el límite.

#### 3. Polling desde consumer durante provisioning

**Decisión:** Después de crear la delegación, el consumer hace polling de
GET /fed/v1/delegations/{id} hasta running o failed.

**Justificación:** El provider puede tardar en provisionar (crear VM, esperar
arranque). El consumer no puede bloquear su request indefinidamente.

### Tests

- `test_w71.py`: 10 tests con dos nubecitas reales (uvicorn, DBs propias)
- Evidencia de rojo en `docs/hardening/w7.1-red.txt`

### Mutation testing (`scripts/mutants_w7.sh`)

7 mutantes adicionales para W7.1:
1. federated fuera de PROVIDER_KINDS → MATADO
2. consumer acepta respuesta sin firma → MATADO
3. consumer no verifica firma UsageReport → MATADO
4. consumer no verifica prev_hash → MATADO
5. refresco no refleja paused → MATADO
6. par muerto no falla VM → MATADO
7. tope deuda sin costo estimado → MATADO

### Qué queda NO verificado en real

- **Dos instituciones en redes distintas:** el test usa localhost
- **HTTPS real:** el test usa `FED_ALLOW_HTTP_FOR_TESTS=1`
- **SSH real cruzando redes:** el gateway SSH no está configurado en el test
- **Settlement real:** solo se verifica que el ledger tiene asientos confirmados
- **GPU en federación:** fuera del alcance
- **Transit (delegación a un tercer par):** prohibido en v1


## W7.2: Cierre de cold review W7 (federación con par hostil)

**Fecha:** 2026-12-02
**Branch:** feat/scheduler

### Resumen

W7.2 cierra los hallazgos de la cold review W7 (w7-review.md):
- #2.1 (HIGH): Consumer valida UsageReports contra uso esperado
- #1 (MEDIUM): Response replay bloqueado con binding al request_nonce
- #3.1 (MEDIUM): Tope de deuda incluye delegaciones vivas + BEGIN IMMEDIATE
- #6.1 (MEDIUM): VMs huérfanas se limpian cuando el par vuelve
- Varios (LOW): ssh_keys sanitizadas, ssh_reach validado al guardar, re-peering

### Qué se cambió

#### 1. Validación de UsageReports (Item 1 - HIGH)

- El consumer calcula créditos esperados: `periodo_horas × vm_hourly_cost × credit_rate`
- Si `credits > esperado × (1 + FED_USAGE_TOLERANCE)`: status='disputed', sin contra-firma, 409
- El balance ahora incluye `disputed_credits` separado (no suma a confirmed)
- También se rechaza:
  - Período futuro (> now + 60s)
  - Período solapado con asientos existentes
  - cpu/ram que no coinciden con la delegación

#### 2. Response Replay Protection (Item 2 - MEDIUM)

- `sign_response` ahora firma: `"response\n{method}\n{path}\n{request_nonce}\n{date}\n{nonce}\n{bodyhash}"`
- El consumer verifica que el request_nonce sea el que mandó
- Verifica skew (`FED_MAX_SKEW_SECONDS`)
- Verifica path y método
- `/fed/v1/advertisement` también usa este formato

#### 3. Tope de deuda en ráfaga (Item 3 - MEDIUM)

- El chequeo de deuda está DENTRO de la transacción BEGIN IMMEDIATE
- La deuda incluye:
  - `ledger_debt`: créditos confirmados + pendientes del ledger
  - `live_cost`: estimación de delegaciones vivas (1 hora de costo cada una)
  - `estimated_cost`: costo estimado de la nueva delegación

#### 4. VM huérfana cuando el par vuelve (Item 4 - MEDIUM)

- Consumer: al marcar `failed` por par muerto, deja la delegación en `orphaned_pending_delete`
- Cuando el par vuelve (heartbeat federado), envía delete y marca `deleted`
- Provider: si una delegación no recibe consultas por `FED_DELEGATION_LEASE_SECONDS`, la borra

#### 5. Sanitización de ssh_keys (Item 5a - LOW)

- `_sanitize_ssh_keys` valida cada línea:
  - Solo acepta `ssh-ed25519|ssh-rsa|ecdsa-sha2-*` seguido de base64 y comentario
  - Rechaza opciones (command=, environment=, from=, etc.)
  - Rechaza saltos de línea dentro de la clave
- Las claves inválidas se descartan con log

#### 6. Validación de ssh_reach al guardar (Item 5b - LOW)

- Se llama `_valid_ssh_reach_entry` antes de guardar en `fed_delegations.ssh_reach_json`
- Ya existía validación al leer; ahora también al escribir

#### 7. Rotación de clave de instancia (Item 5c - LOW)

- PATCH `/admin/federation/peers/{id}` acepta `public_key`
- Procedimiento documentado: borrar clave, reiniciar, re-registrar con PATCH

### Decisiones de diseño

#### 1. Tolerancia de créditos configurable

**Decisión:** `FED_USAGE_TOLERANCE` (default 5%) permite pequeñas diferencias por redondeo/timing.

**Justificación:** El provider y consumer pueden tener relojes ligeramente desincronizados.
Un 5% de margen absorbe diferencias de segundos sin permitir fraude significativo.

#### 2. Status 'disputed' vs rechazo

**Decisión:** Un asiento disputado se GUARDA (sin contra-firma) en vez de rechazarse sin rastro.

**Justificación:** Permite auditoría posterior. El admin puede ver los asientos disputados
y decidir si amerita investigación o re-negociación con el par.

#### 3. Limpieza de huérfanos asíncrona

**Decisión:** La limpieza de delegaciones `orphaned_pending_delete` corre en el heartbeat tick,
no bloqueando el marcado como failed.

**Justificación:** Marcar la VM como failed debe ser rápido para notificar al cliente.
El cleanup puede esperar al siguiente heartbeat.

### Status falso del provider (Item 5e - OUT OF SCOPE)

**Decisión:** El provider puede declarar status falso (ej: "running" cuando está "paused").

**Justificación:** El provider ve y controla las VMs que corren en su hardware. La mitigación
es el tope de deuda + la disputa del punto 1 + el acta mensual. No hay forma técnica de
verificar el estado real sin acceso al hardware.

**Documentado como límite de confianza en federacion.md.**

### Tests

Ver `test_w72.py` - 9 tests:
- TestInflatedCredits: credits ×20 → disputed
- TestResponseReplay: respuesta reinyectada → rechazada
- TestDebtBurst: 6 requests paralelos con tope para 2 → exactamente 2
- TestOrphanedVM: kill B, A marca failed, levantar B → cleanup
- TestSSHKeysSanitization: claves con opciones → descartadas
- TestKeyRotation: rotar clave, PATCH → funciona
- TestPeerRoleMutant: role=provider no puede crear delegación
- TestShareEnabledMutant: share_enabled=false → 409
- TestMaxCpuMutant: cpu > max_cpu → 409

Evidencia de rojo en `docs/hardening/w7.2-red.txt`.

### Mutation testing (`scripts/mutants_w7.sh`)

9 mutantes adicionales para W7.2, todos MATADOS:
1. sin chequeo credits vs esperado
2. respuesta sin binding al request_nonce
3. deuda sin delegaciones vivas
4. sin BEGIN IMMEDIATE (verificado por test de ráfaga)
5. sin limpieza al volver el par
6. ssh_keys sin sanitizar
7. role sin validar
8. share_enabled sin validar
9. max_cpu sin validar

### Qué queda NO verificado en real

- **Timing real del lease:** el test usa valores pequeños (segundos)
- **Disputa real:** solo se verifica que el status queda 'disputed'
- **Settlement con acta:** solo se genera el JSON
- **Provider-side lease expiration:** requiere esperar FED_DELEGATION_LEASE_SECONDS
