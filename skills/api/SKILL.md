---
name: nubecita-api-user
description: "Use when calling Nubecita APIs. Discover, auth, plan, run."
version: 0.1.0
author: Hermes Agent
license: internal
metadata:
  hermes:
    tags:
      - nubecita
      - api
      - cli
      - automation
      - vms
      - services
    related_skills:
      - nubecita-admin-ops
      - nubecita-developer
      - nubecita-ai-endpoints
      - nubecita-site-ops
---

# Nubecita API user

## When to use

Usar cuando una persona, script o agente necesita **consumir la API Core de Nubecita**: descubrir una instancia, autenticarse, consultar cuota/costos, planificar o crear VMs y servicios, administrar recursos propios, reservar capacidad, usar tokens self-service o abrir tickets.

No usar para:

- `/admin/*`: pasar a `nubecita-admin-ops`.
- `/ai/*` o inferencia OpenAI-compatible: pasar a `nubecita-ai-endpoints`.
- Cambios de código, migraciones o tests del repo: pasar a `nubecita-developer`.
- Cambios de landing o consola: pasar a `nubecita-site-ops`; copy/README/sitio: `nubecita-website-ops`.

La API Core, los AI endpoints y el device flow tienen contratos de error distintos. No aplicar el envelope de uno a otro.

## Mecánica verificada

### 1. Fijar instancia y credenciales sin exponer secretos

Pedir o confirmar siempre la instancia destino. No asumir producción para una operación mutante.

```bash
export NUBECITA_URL='https://nubecita.lat'   # o la instancia indicada, sin slash final
read -rsp 'Nubecita token: ' NUBECITA_TOKEN; echo; export NUBECITA_TOKEN
```

Enviar el token con el esquema Bearer. Los ejemplos usan `curl --oauth2-bearer "${NUBECITA_TOKEN}"` (curl >= 7.61), equivalente al header de autorización Bearer.
En llamadas al dominio público puede ser necesario un `User-Agent` de navegador, por ejemplo `curl -A 'Mozilla/5.0'`; el README advierte que el borde puede rechazar clientes sin él.

Nunca pegar tokens en comandos compartidos, URLs, tickets, logs, archivos del repo ni respuestas. No usar una API key de AI como token Core: son credenciales diferentes.

### 2. Descubrir antes de actuar

```bash
curl -sS -A 'Mozilla/5.0' "$NUBECITA_URL/.well-known/nubecita.json"
curl -sS -A 'Mozilla/5.0' "$NUBECITA_URL/llms.txt"
curl -sS -A 'Mozilla/5.0' "$NUBECITA_URL/openapi.json"
```

Precedencia práctica:

1. `openapi.json` para paths, métodos y schemas vigentes.
2. El manifiesto para convenciones de agentes: device flow, scopes, errores, paginación, dry-runs, idempotencia y rate limits.
3. `llms.txt` como resumen operativo. No hardcodear tarifas ni capacidades: consultar `/quota`, `/me/rates` y el manifiesto de la instancia.

Verificar `GET /health` antes de diagnosticar una falla de aplicación.

### 3. Autenticar un agente

**Preferir device flow (RFC 8628), con aprobación humana:**

1. `POST /auth/device/code` con `{"client_name":"hermes-agent"}`.
2. Mostrar al usuario `verification_uri` y `user_code`. No aprobar en su nombre.
3. Consultar `POST /auth/device/token` con `device_code` y el grant type de device code publicado por el manifiesto, respetando `interval` (normalmente 2 s).
4. Mientras la respuesta sea `authorization_pending`, esperar. Un código vence a los 600 s y el intercambio exitoso es de un solo uso. Guardar `access_token` como secreto.

`/auth/device/authorize` es el paso autenticado de aprobación del usuario. Los errores de este flujo son OAuth planos, por ejemplo `{"error":"authorization_pending"}`, no el envelope Core.

**Alternativa CLI del repo:** si hay un checkout, `cli/nubecita.py` implementa login por device flow o token. Lee `NUBECITA_URL` (default local `http://127.0.0.1:8000`) y `NUBECITA_CREDENTIALS` (default `~/.config/nubecita/credentials.json`) y guarda credenciales con permisos `0600`. Consultar `python3 cli/nubecita.py --help` para la sintaxis vigente.

Evitar `POST /api/login` para automatización: autentica una sesión web y rota el token web del usuario. Preferir un token acotado:

```bash
curl -sS -A 'Mozilla/5.0' -X POST "$NUBECITA_URL/me/tokens" \
  --oauth2-bearer "${NUBECITA_TOKEN}" \
  -H 'Content-Type: application/json' \
  -d '{"label":"hermes-automation","scopes":["vm","service","read"],"spend_limit":100,"max_replicas":2}'
```

El texto del token nuevo se devuelve una sola vez. Scopes Core verificados: `vm`, `service`, `read`; `scopes: null` conserva acceso total por compatibilidad. `spend_limit` limita créditos y `max_replicas` limita réplicas por servicio. Usar el mínimo privilegio posible; para AI se necesita además el scope `ai` en la skill correspondiente.

### 4. Inspeccionar antes de crear

```bash
curl -sS -A 'Mozilla/5.0' --oauth2-bearer "${NUBECITA_TOKEN}" "$NUBECITA_URL/quota"
curl -sS -A 'Mozilla/5.0' --oauth2-bearer "${NUBECITA_TOKEN}" "$NUBECITA_URL/me/rates"
curl -sS -A 'Mozilla/5.0' --oauth2-bearer "${NUBECITA_TOKEN}" "$NUBECITA_URL/me/credits"
curl -sS -A 'Mozilla/5.0' --oauth2-bearer "${NUBECITA_TOKEN}" "$NUBECITA_URL/templates"
```

Siempre hacer dry-run antes de una creación paga:

```bash
# VM: VMCreate usa ram_gb, no ram_mb.
curl -sS -A 'Mozilla/5.0' -X POST "$NUBECITA_URL/vm/plan" \
  --oauth2-bearer "${NUBECITA_TOKEN}" -H 'Content-Type: application/json' \
  -d '{"name":"demo-vm","cpu":2,"ram_gb":2,"disk_gb":10,"template":"ubuntu-24.04"}'

# Servicio: el plan calcula nombre final, costo total y blockers.
curl -sS -A 'Mozilla/5.0' -X POST "$NUBECITA_URL/service/plan" \
  --oauth2-bearer "${NUBECITA_TOKEN}" -H 'Content-Type: application/json' \
  -d '{"name":"demo-web","image":"nginx:alpine","cpu":1,"ram_mb":512,"replicas":2,"port":8080,"min_replicas":1,"max_replicas":3}'
```

Un dry-run **no crea ni reserva capacidad**. `/service/plan` puede devolver HTTP 200 con `blockers`; revisar también `quota`, `cost_per_hour` y `would_use`. Mostrar el costo y obtener confirmación antes de crear si el usuario no autorizó explícitamente el gasto.

### 5. Operar recursos propios

| Necesidad | Camino |
|---|---|
| VMs | `POST /vm`, `GET /vm`, `GET /vm/{vmid}`, `POST /vm/{vmid}/start`, `POST /vm/{vmid}/stop`, `DELETE /vm/{vmid}` |
| Exportar una VM | `GET /vm/{vmid}/export`; la CLI también ofrece `vm export` |
| Servicios | `POST /service`, `GET /service`, `GET /service/{job_id}`, `PUT /service/{job_id}`, `DELETE /service/{job_id}` |
| Ciclo/escala de servicio | `/service/job/{job_id}/start`, `/stop`, `/scale`; logs en `/service/job/logs` y métricas en `/service/{job_id}/metrics` |
| Reservas | `POST /reservations`, `GET /reservations`, `DELETE /reservations/{res_id}`; `start_at` y `end_at` son timestamps Unix y `end_at` debe ser posterior |
| Tickets | `POST /tickets`, `GET /tickets`, `GET /tickets/{tid}`, `POST /tickets/{tid}/replies` |
| Tokens propios | `GET /me/tokens`, `POST /me/tokens`, `PATCH /me/tokens/{token_id}`, `DELETE /me/tokens/{token_id}` |
| Claves SSH públicas | `GET/PUT /me/ssh-keys`; para una VM concreta, `PUT /vm/{vmid}/ssh-keys` |

Reglas importantes:

- `POST /vm` rechaza un body completamente vacío para evitar cargos accidentales. Exigir al menos un campo explícito.
- `POST /vm` deduplica por nombre y puede devolver la VM existente. `POST /service` **no es idempotente**: un nombre activo devuelve 409.
- Tras un timeout o 5xx, listar/consultar antes de repetir un POST.
- No operar VMs administradas por AI desde `/vm`: la API común las bloquea y dirige a `/ai/endpoints/{id}/start`, `/stop` o `DELETE /ai/endpoints/{id}`.
- Borrar, detener o escalar recursos tiene impacto operativo/económico. Confirmar el ID y el efecto solicitado; nunca borrar como "limpieza" implícita.
- No revocar el token actualmente autenticado desde `/me/tokens/{id}`; la API lo rechaza.

### 6. Paginar sin romper compatibilidad

`/vm`, `/service`, `/tickets` y `/me/tokens` aceptan `limit` (1..500) y `offset` (>=0). Al paginar, el default de `limit` es 100.

```bash
curl -sS -A 'Mozilla/5.0' -D /tmp/nubecita.headers \
  --oauth2-bearer "${NUBECITA_TOKEN}" \
  "$NUBECITA_URL/vm?limit=100&offset=0"
```

Leer `X-Total-Count`, `X-Next-Offset` y `Link` además del body. `/vm` y `/service` devuelven `items,total,count,limit,offset,next,links`; `/tickets` conserva la clave `tickets` y `/me/tokens` la clave `tokens`, ambos con metadatos de página.

Sin parámetros de paginación se conservan las formas legacy: `/vm` y `/service` devuelven el array completo; tickets y tokens conservan sus envelopes históricos. No asumir que una respuesta paginada es una lista.

### 7. Manejar errores por contrato

En Core REST, inspeccionar HTTP, `code`, `detail`, `next`, `request_id` y, en validación, `fields`. Conservar `request_id`/`X-Request-ID` para soporte.

| Situación | Acción |
|---|---|
| 401 `missing_token` / `invalid client token` | Rehacer autenticación; no reintentar el mismo token |
| 402 `insufficient_credits` / `token_spend_limit` | Reducir consumo, recargar o usar un token con presupuesto adecuado |
| 403 `scope_denied` | Crear un token con el scope requerido |
| 403 `quota_exceeded` | Consultar `/quota`; reducir recursos o pedir ampliación |
| 404 | Listar IDs válidos; no inventar identificadores |
| 409 | Inspeccionar el recurso existente/estado antes de reintentar |
| 422 `validation_error` | Corregir exactamente los `fields` señalados |
| 429 | Esperar `Retry-After` y, si existe, `next.retry_after_seconds`; no martillar |
| 5xx/timeout | Backoff y lectura de estado antes de cualquier nuevo POST |

Los AI endpoints usan `{"error":{"code",...}}`; el device flow usa `error` OAuth plano. Seguir `next` sólo si coincide con la intención del usuario, especialmente si propone crear otro token o modificar recursos.

## Verificación

Antes de dar por terminado un consumo:

1. Confirmar instancia, identidad y scopes; nunca imprimir el token.
2. Leer manifiesto/OpenAPI y ejecutar al menos un GET autenticado (`/quota` o `/me/tokens?limit=1&offset=0`).
3. Para una creación, ejecutar `/vm/plan` o `/service/plan`, revisar blockers/costo y recién después crear si fue autorizado.
4. Después de mutar, leer el recurso por ID y reportar estado real (`provisioning`, `running`, `stopped`, `failed`, etc.), URL/ID y costo informado. No confundir aceptación HTTP con disponibilidad.
5. Probar el caso negativo relevante sin filtrar secretos: token ausente/inválido, scope insuficiente o página vacía. Conservar `request_id` si hay error.
6. Si se creó algo sólo para una prueba y el usuario pidió limpieza, detener/borrar por el camino correcto y verificar el estado final. No dejar recursos facturando por omisión.
7. Reportar comandos y respuestas reales, no una simulación.

## Git

Esta skill no modifica el repo ni despliega. Los cambios de CLI/código van por `nubecita-developer`; una release o cambio de infraestructura va por `nubecita-admin-ops`. Nunca commitear credenciales, respuestas con tokens, artefactos temporales ni datos de clientes. Cualquier push requiere confirmación humana explícita y sigue la política de rama + PR de `nubecita-developer`.