---
name: nubecita-admin-ops
description: "Use when running Nubecita. Manage users, nodes, deploys."
version: 0.1.0
author: Hermes Agent
license: internal
metadata:
  hermes:
    tags:
      - nubecita
      - admin
      - operations
      - infrastructure
      - deployment
      - proxmox
    related_skills:
      - nubecita-api-user
      - nubecita-developer
      - nubecita-ai-endpoints
      - nubecita-site-ops
      - nubecita-website-ops
      - sandbox-repo-work
      - git-push-policy
      - systematic-debugging
---

# Nubecita admin operations

## When to use

Usar para **operar una instancia de Nubecita con credenciales administrativas**: usuarios/clientes, cuotas, créditos y tarifas, tokens, inventario, acciones sobre recursos, nodos Proxmox/Harvester/agentes, salud del plano de control, tickets administrativos, federación y releases de aplicación o sitio.

No usar para consumo ordinario de recursos propios (`nubecita-api-user`), cambios de código (`nubecita-developer`), ciclo de AI endpoints (`nubecita-ai-endpoints`) ni edición de landing/consola (`nubecita-site-ops`, `nubecita-website-ops`).

Toda mutación de producción requiere destino, alcance y autorización explícitos. Leer primero, cambiar después y verificar con una lectura posterior.

## Mecánica verificada

### 1. Acceso y preflight seguro

```bash
export NUBECITA_URL='https://nubecita.example'  # instancia confirmada
: "${ADMIN_TOKEN:?definir ADMIN_TOKEN en el entorno, sin imprimirlo}"
admin_curl() {
  curl -sS -A 'Mozilla/5.0' --oauth2-bearer "${ADMIN_TOKEN}" "$@"
}
admin_curl "$NUBECITA_URL/health"
admin_curl "$NUBECITA_URL/admin/overview"
admin_curl "$NUBECITA_URL/admin/system"
```

La API admin usa HTTP Bearer y `ADMIN_TOKEN`; ausencia o valor incorrecto devuelve 403 `invalid admin token`. El código tiene un default inseguro `change-me`: verificar que producción lo haya reemplazado sin mostrar el secreto. No confundir este token con tokens de usuario ni con `PVE_TOKEN__*`.

Antes de cambiar algo:

1. Identificar entorno, instancia, objeto y blast radius.
2. Guardar una línea base con los GET relevantes.
3. Para acciones destructivas o de release, confirmar respaldo y camino de recuperación.
4. Ejecutar una sola mutación acotada, leer el resultado y volver a consultar.
5. No volcar hashes, contraseñas, tokens, claves privadas ni datos innecesarios de clientes.

### 2. Cuentas, cuotas, créditos y tokens

| Tarea | Endpoint verificado |
|---|---|
| Vista agregada de usuarios | `GET /admin/users?full=true` |
| Crear usuario admin/client | `POST /admin/users` |
| Consultar cuota y uso | `GET /admin/quota/{client_id}` |
| Actualizar cuota | `PUT /admin/users/{username}/quota` |
| Listar/revocar un token | `GET /admin/users/{username}/tokens`, `DELETE /admin/users/{username}/tokens/{token_id}` |
| Ver saldo y eventos | `GET /admin/users/{username}/credits` |
| Sumar créditos | `POST /admin/users/{username}/credits` con `amount` > 0 y `reason` |
| Fijar saldo absoluto | `PUT /admin/users/{username}/credits` con `amount` >= 0 y `reason` |
| Cambiar password o clave SSH | `POST /admin/users/{username}/password`, `PUT/POST /admin/users/{username}/ssh-key` |
| Eliminar usuario | `DELETE /admin/users/{username}`; destructivo, confirmar antes |

`GET /admin/users?full=true` agrega uso, VMs, costo por hora, horas restantes y hasta 25 eventos por cliente sin consultas N+1. Las cuotas usan `cpu_quota`, `ram_quota_mb`, `disk_quota_gb`, `max_vms` y `max_containers`.

Precauciones:

- `POST /admin/users` con role `client` devuelve un token una sola vez. Entregarlo por un canal seguro; no reproducirlo en el chat.
- `POST /admin/clients/{client_id}/token` es una rotación de emergencia: **revoca todos los tokens web/API anteriores**. No usarlo para crear un token adicional.
- `POST /admin/users/{username}/credits` suma; `PUT` reemplaza el saldo. Confirmar cuál se necesita y usar `reason` auditable.
- `/admin/clients` y sus aliases son compatibilidad histórica; preferir `/admin/users` salvo que se mantenga un cliente legacy. Para reportes, `GET /admin/usage` agrega consumo por usuario y `GET/PATCH /admin/leads` opera leads comerciales, no cuentas; minimizar la exposición de datos personales.

### 3. Inventario, recursos y tarifas

```bash
admin_curl "$NUBECITA_URL/admin/resources"
admin_curl "$NUBECITA_URL/admin/nodes"
admin_curl "$NUBECITA_URL/admin/rates"
admin_curl "$NUBECITA_URL/admin/gpu-telemetry"
```

- `/admin/resources` incluye estado vivo de VMs y marca `drift` cuando difiere del ledger. Investigar drift antes de reconciliar o borrar.
- Acciones puntuales: `POST /admin/vm/{vmid}/start|stop|restart` y `DELETE /admin/resource/{kind}/{ref_id}`.
- `POST /admin/vms/reconcile` tiene alcance global: usarlo sólo con una razón concreta, después de revisar recursos/nodos. No como primer paso de troubleshooting.
- `/admin/rates` controla CPU, RAM, disco y GPU, incluidos overrides por modelo. `PUT /admin/rates` impacta la facturación desde el próximo tick; leer tarifas actuales, simular el efecto y confirmar.
- Las VMs administradas por AI se operan por `nubecita-ai-endpoints`, no por acciones genéricas de VM salvo una intervención de emergencia coordinada.

### 4. Nodos Proxmox/Harvester

Procedimiento PVE resumido de `docs/operar-nodos.md`:

1. Crear en PVE un token con permisos sobre VMs/CTs. No copiar su valor a la base de Nubecita.
2. En el servidor de Nubecita, configurar una variable `PVE_TOKEN__<sufijo>` con el token completo. Para Harvester, `HARVESTER_TOKEN__<sufijo>`. Reiniciar el servicio si la variable se agregó después del arranque.
3. Registrar el nodo con `POST /admin/nodes`, usando `token_ref` igual al **nombre** de la variable:

```json
{
  "id": "pve-2",
  "kind": "pve",
  "endpoint": "https://pve2.example:8006",
  "token_ref": "PVE_TOKEN__pve2",
  "pve_node": "myhost",
  "capacity_cpu": 32,
  "capacity_ram_mb": 65536,
  "capacity_disk_gb": 500,
  "gpus": 2,
  "net_bridge": "vmbr0",
  "net_gw": "10.21.1.1",
  "net_prefix": "10.21.1"
}
```

4. Verificar `GET /admin/nodes`: probe exitoso deja `online`; si falla queda `offline` con el motivo en `health`. `pve_node` puede autodescubrirse sólo si hay un nodo PVE; en un cluster hay que informarlo.
5. Usar `POST /admin/nodes/{node_id}/probe` para diagnóstico puntual y `PUT /admin/nodes/{node_id}` para capacidad o estado.

Reglas:

- `token_ref` sólo admite `PVE_TOKEN__*`, `HARVESTER_TOKEN__*` o el legacy permitido por código. Nunca aceptar una variable arbitraria: evita exfiltración de secretos.
- `POST /admin/nodes` hace upsert por ID. Leer antes para no pisar un nodo existente.
- `status: "drain"` evita nuevas asignaciones sin detener workloads existentes. `offline` tampoco implica apagar las VMs, pero impide crear ahí.
- Tres heartbeats fallidos marcan offline. Límite documentado: 200 VMs por nodo, vmids 6100–6299; IP derivada como `{net_prefix}.{vmid - 6100 + 2}` dentro de una /24.
- Harvester nace offline pendiente de validación manual. `kind: "fake"` es para tests, no capacidad real.

### 5. Enrolamiento de máquinas/agentes

1. Leer `docs/sumar-maquina.md` y confirmar que el dueño del hardware acepta el modelo de confianza: el host puede inspeccionar discos/memoria de sus VMs.
2. Crear un token de un solo uso con `POST /admin/agent-tokens` (`ttl_seconds`, default 3600). Se persiste sólo su hash y el token no vuelve a aparecer.
3. Entregar token e instalador al operador por un canal seguro. Instaladores publicados: `GET /install/agent.sh`, `/install/agent.ps1` y `/install/server.sh`; nombres desconocidos devuelven 404.
4. Verificar el nodo/agente en `/admin/nodes` y su inventario/heartbeat antes de habilitar scheduling.

El agente usa conexiones salientes y enrolamiento con TTL. El body de enrolamiento declara hostname, OS/arquitectura, CPU/RAM/disco, GPUs, runtime (`kvm`, `hyperv`, `lima` o `fake`), clase (`dedicated`/`shared`) y capacidades. No abrir puertos entrantes por costumbre ni reutilizar tokens vencidos.

### 6. Tickets y federación

- Soporte: `GET /admin/tickets`, `GET /admin/tickets/{tid}`, `POST /admin/tickets/{tid}/replies`, `PUT/PATCH /admin/tickets/{tid}`. `DELETE` es destructivo y requiere confirmación.
- Federación: leer `docs/federacion.md` antes de tocar peers. Alta bilateral con `POST /admin/federation/peers`, consulta con `GET /admin/federation/peers` y balance con `GET /admin/federation/peers/{peer_id}/balance`. Las solicitudes entrantes se revisan en `GET /admin/federation/requests` y se resuelven con `POST /admin/federation/requests/{request_id}/approve` o `/reject` sólo después de validar el acuerdo.
- Sólo VMs **interrumpibles** y CPU/RAM se federan en el MVP; no GPU ni discos persistentes. Configurar en ambos lados acuerdo, rol, límites, precio y deuda. El proveedor ve un `user_ref` opaco y hardware propio; la confianza sigue siendo explícita.
- `POST /admin/federation/peers/{peer_id}/settlement` genera el acta, **no transfiere dinero**. Ante discrepancias de ledger, preservar evidencia y coordinar admins; no reescribir asientos.

### 7. Releases y despliegue

Nubecita es **repo primero**: nunca editar producción a mano. Hay tres superficies:

| Superficie | Mecanismo verificado | Dueño del contenido |
|---|---|---|
| App FastAPI + consola `/consola` | Push al remoto de despliegue: pre-receive corre `ci/check.py`; post-receive hace backup, copia verificada por md5, restart, health check y rollback automático si no levanta | `nubecita-developer`; UI de consola en `nubecita-site-ops` |
| Landing `website/public/**` | Push a `main` con cambios de esa ruta dispara GitHub Actions y `wrangler pages deploy` al proyecto `nubecita-web` | `nubecita-site-ops` / `nubecita-website-ops` |
| AI registry/templates | Artefactos de runtime bajo `NUBECITA_AI_IMAGE_REGISTRY`; bake admin separado | `nubecita-ai-endpoints` |

Para una release de aplicación:

1. Confirmar commit exacto, entorno y ventana. Verificar que el cambio tenga tests y gate local reales; pedir a `nubecita-developer` la evidencia si no existe.
2. Inspeccionar remoto y destino. No asumir que `origin` despliega ni que el commit remoto es el que está corriendo. Consultar `git ls-remote <remoto> <rama>` y, si es posible, el estado actual del servicio.
3. Mostrar antes del push: repo, remoto/rama origen→destino, `git log --oneline <destino>..HEAD` y `git diff --stat <destino>...HEAD`.
4. Obtener confirmación humana explícita para el push. Un push a un remoto con hooks de producción es también una autorización de deploy, no sólo de Git.
5. Tras el push, verificar `/health`, `/api/health`, `/consola`, `/.well-known/nubecita.json`, `/admin/system`, `/admin/nodes` y un flujo de negocio no destructivo. Para landing, verificar la URL pública y sus assets.
6. Si el hook hace rollback por health check, confirmar que volvió el servicio. Si el health pasa pero hay regresión funcional, no afirmar que el rollback automático la cubre: detener, reunir evidencia y promover un revert/redeploy del último commit bueno con nueva aprobación.

El rollback automático del hook cubre falla de arranque; no garantiza reversión de migraciones, datos o regresiones semánticas. No restaurar backups ni editar SQLite sin un plan específico y autorizado.

## Verificación

Para cada operación admin:

- Dejar constancia de instancia, acción, objeto y hora, sin secretos.
- Comparar el GET posterior con la línea base. Para usuarios: cuota/tokens/saldo; para nodos: `status`, `health`, capacidad y workloads; para recursos: ledger vs estado vivo.
- En releases, guardar resultado de tests/gate, commit desplegado, health checks y smoke test. Distinguir "push aceptado", "proceso reiniciado" y "servicio verificado".
- Ante errores, conservar `request_id`, revisar `/admin/system`, nodos y logs permitidos. Usar `systematic-debugging`; no repetir mutaciones a ciegas.
- Nunca reportar éxito a partir sólo del código HTTP de la mutación.

## Git

Rama + PR por defecto; nunca push directo a `main`/`master`. Antes de cualquier push, incluso de una rama, mostrar repo, origen→destino, commits y diffstat y obtener confirmación humana en el chat. No usar force salvo pedido explícito y `--force-with-lease`.

En un repo público, commits y PRs describen únicamente el cambio final: sin prompts, trazas, paths internos, screenshots de QA, secretos ni narración del proceso. Los cambios de landing/consola se entregan a las skills dueñas; no mezclarlos en una release de backend sin coordinación.