---
name: nubecita-developer
description: "Use when changing Nubecita code. Branch, test, and ship."
version: 0.1.0
author: Hermes Agent
license: internal
metadata:
  hermes:
    tags:
      - nubecita
      - development
      - fastapi
      - testing
      - ci
      - code-review
    related_skills:
      - nubecita-api-user
      - nubecita-admin-ops
      - nubecita-ai-endpoints
      - nubecita-site-ops
      - nubecita-website-ops
      - sandbox-repo-work
      - git-push-policy
      - test-driven-development
      - requesting-code-review
      - systematic-debugging
---

# Nubecita developer

## When to use

Usar para cambios de ingeniería en `surus-lat/nubecita`: API Core, auth/tokens, billing/cuotas, VMs/servicios, drivers, agente, AI endpoints backend, CLI, migraciones, tests, docs técnicas y CI.

No usar para:

- Sólo landing/copy/README/sitio: `nubecita-website-ops`.
- Sólo landing visual o consola `web/`: `nubecita-site-ops`.
- Operar cuentas, nodos o releases en vivo: `nubecita-admin-ops`.
- Consumir la API o publicar un endpoint AI sin cambiar código: `nubecita-api-user` / `nubecita-ai-endpoints`.

Los cambios de UI necesarios para acompañar una API se coordinan con la skill dueña; no se duplica su procedimiento.

## Mecánica verificada

### 1. Trabajar sólo en el sandbox

El repo de trabajo es `~/nubecita` **dentro del sandbox**, accedido con `ct134`. Todo read/write/git/test del repo se ejecuta allí; no usar un checkout del host.

```bash
ct134 'cd ~/nubecita && pwd && git status --short --branch && git rev-parse --show-toplevel && git log -1 --oneline'
ct134 'cd ~/nubecita && git ls-files | sed -n "1,180p"'
```

Estado previamente observado: rama `feat/agent-friendliness`, basada en `origin/main` y ahead 1 en el commit `7a19f93`; untracked ajenos `gpu-mux/` y `nubecita_agent.py`. Ese estado puede cambiar: volver a inspeccionarlo y **nunca borrar, mover ni stagear trabajo ajeno**. Si esos untracked siguen presentes, dejarlos fuera de commits y PRs.

`rg` no está instalado en el sandbox. Usar `git ls-files`, `grep` y `sed`; no gastar turnos reintentando `rg`.

Para trabajo nuevo, confirmar la base y crear una rama:

```bash
ct134 'cd ~/nubecita && git fetch origin --prune && git switch -c feat/<slug> origin/main'
```

Si el usuario pide continuar una rama existente, no rebasar ni recrearla: inspeccionar `git log --oneline origin/main..HEAD`, `git diff --stat origin/main...HEAD` y el working tree primero.

### 2. Ubicar el cambio

| Archivo/directorio | Responsabilidad |
|---|---|
| `app.py` | FastAPI Core: auth, tokens, cuotas/créditos, VMs, servicios, admin, discovery, paginación, errores y montaje de AI |
| `ai_endpoints.py` | Manifiestos/validación de imágenes, artefactos, nombres, URLs y helpers puros |
| `ai_endpoints_backend.py` | `/ai/*`, lifecycle, proxy OpenAI-compatible, auth `ai`, autostop y bake |
| `agent/nubecita_agent.py` | Agente de máquinas, QEMU/cloud-init, inventario y runtime de AI en VMs |
| `drivers/`, `worker/`, `gateway/` | Proxmox/Harvester, inyección de claves/límites y acceso SSH |
| `cli/nubecita.py` | CLI oficial stdlib-only |
| `tests/` | Regresión de Core, agente, AI, ecosistema y sitio |
| `ci/check.py` | Gate local/pre-receive: `py_compile`, `node --check` y `bash -n` |
| `docs/`, `README.md` | Operación y contratos; contrastar docs históricas con código |
| `web/`, `website/` | Consola y landing; delegar su edición a las skills dueñas |

Antes de editar, buscar definiciones y tests con `grep -nE` y leer el flujo completo. No diseñar desde un nombre de endpoint solamente.

### 3. Preservar los contratos

**Core agent-first**

- Discovery: `/.well-known/nubecita.json`, `/llms.txt`, `/openapi.json`.
- Device flow: `/auth/device/code`, `/authorize`, `/token`; errores OAuth planos.
- Bearer con scopes `vm`, `service`, `read`; tokens self-service en `/me/tokens` con `spend_limit` y `max_replicas`.
- Dry-runs `/vm/plan` y `/service/plan`; el plan no reserva ni crea.
- Paginación opt-in `limit/offset` en `/vm`, `/service`, `/tickets`, `/me/tokens`, con `X-Total-Count` y `X-Next-Offset`. Sin parámetros se preservan las formas legacy.
- Errores Core al nivel raíz: `code`, `detail`, `next`, `request_id`; 429 con `Retry-After`.
- Idempotencia: `POST /vm` deduplica por nombre; `POST /service` devuelve 409 si el nombre activo existe.

**AI**

- Envelope de inferencia: `{"error":{"code",...}}`; no reemplazarlo por el envelope Core.
- Rutas efectivas de management: `/ai/images` y `/ai/endpoints`; proxy `/ai/v1` (también hay aliases `/ai/proxy/v1` y `/ai/stream/v1`). No reintroducir rutas `/api/ai/*` de documentación vieja.
- Tokens de usuario con scope `ai` y selección por `x-nubecita-ai-endpoint` o `model`; compatibilidad con API keys legacy por hash. Un token sin scope `ai` debe dar 403 `scope_denied`.
- El Engine corre dentro de una VM QEMU configurada por cloud-init. No agregar un comando que cree el Engine directamente en el host. Mantener reenvío por VM y túneles sólo para puertos de specs vivos; no abrir puertos arbitrarios.
- Las VMs AI-managed se controlan por `/ai/endpoints/{id}`, no por el camino común `/vm`.

**Datos y compatibilidad**

- Las migraciones SQLite son idempotentes y corren al arrancar. Seguir el patrón existente, probar contra DB temporal y considerar que un rollback de código no revierte datos.
- No exponer `token_hash`, `password_hash`, claves privadas, paths internos del registry ni artefactos en respuestas públicas.
- No cambiar shapes legacy, defaults de facturación, scopes o semántica de borrado sin test y sin documentar el impacto.

### 4. Desarrollar con regresión

1. Reproducir el bug o escribir primero el test que falla (`test-driven-development`).
2. Elegir la suite dueña:
   - `tests/test_agent_friendliness.py`: discovery, errores, dry-run, paginación y rate limits.
   - `tests/test_ai_endpoints_backend.py`: CRUD/lifecycle, proxy, auth y traducción de protocolos.
   - `tests/test_console_ai_ux.py`: UX/backend contract de AI endpoints.
   - `tests/test_ecosystem_15.py`: integración del ecosistema cubierto por esa suite.
   - `tests/test_site.py` y tests de tickets: sitio/ticketera según corresponda.
3. Usar DBs temporales, fakes de drivers y motores locales como las suites existentes. Nunca apuntar tests a producción ni depender de Docker/PVE reales salvo que el test lo declare explícitamente.
4. Implementar el cambio mínimo y actualizar tests/docs/discovery si cambia el contrato.
5. Revisar el diff por seguridad, compatibilidad, secretos y efectos de billing antes de correr el gate.

### 5. Ejecutar tests reales

El intérprete verificado es `/tmp/nubevenv/bin/python` (symlink a `python3`). Los tests con imports directos necesitan el worktree y `tests/` en `PYTHONPATH`.

```bash
# Contrato agent-first
ct134 'cd ~/nubecita && PYTHONPATH="$PWD:$PWD/tests" /tmp/nubevenv/bin/python -m pytest tests/test_agent_friendliness.py -q'

# AI backend
ct134 'cd ~/nubecita && PYTHONPATH="$PWD:$PWD/tests" /tmp/nubevenv/bin/python -m unittest test_ai_endpoints_backend -v'

# UX de AI endpoints (suite puntual indicada)
ct134 'cd ~/nubecita && PYTHONPATH="$PWD:$PWD/tests" /tmp/nubevenv/bin/python -m unittest test_console_ai_ux.AIEndpointUXTest -v'

# Ecosistema
ct134 'cd ~/nubecita && PYTHONPATH="$PWD:$PWD/tests" /tmp/nubevenv/bin/python -m unittest test_ecosystem_15 -v'

# Sitio, desde tests/ para reproducir la invocación indicada
ct134 'cd ~/nubecita/tests && /tmp/nubevenv/bin/python -m pytest test_site.py -q'
```

Ejecutar las suites AI/ecosistema en procesos separados evita compartir estado global de imports entre módulos. Si un test falla, leer el traceback y corregir la causa; no borrar el test ni cambiar la expectativa sin justificar el cambio de contrato.

Antes de entregar o pushear, correr también el gate del repo:

```bash
ct134 'cd ~/nubecita && python3 ci/check.py && python3 tests/test_tickets.py'
```

El gate completo puede tardar varios minutos. Ejecutarlo como job en background con notificación si corresponde, y esperar el resultado real. `ci/check.py` cubre compilación/sintaxis, no reemplaza las suites funcionales.

### 6. Revisar y preparar el commit

```bash
ct134 'cd ~/nubecita && git diff --check && git status --short && git diff --stat && git diff -- app.py ai_endpoints.py ai_endpoints_backend.py tests'
```

Revisar también archivos nuevos y staged. Stagear sólo paths intencionales, nunca `git add -A` a ciegas. El mensaje debe describir el cambio final, por ejemplo `fix(api): preserve scoped token limits` o `feat(ai): validate endpoint lifecycle`.

Solicitar revisión con `requesting-code-review` para cambios de auth, billing, provisioning, túneles, migraciones o contratos públicos. Para un bug difícil, usar `systematic-debugging` y conservar una regresión.

## Verificación

Una entrega de desarrollo está completa sólo cuando:

1. El diff contiene únicamente el cambio solicitado y no toca untracked ajenos.
2. Los tests focalizados pasaron con salida real; el gate `ci/check.py` y los tests de tickets pasaron o se reporta exactamente qué quedó sin correr.
3. Se verificaron los contratos afectados: discovery/OpenAPI, envelopes, paginación legacy/opt-in, scopes, errores y estados asincrónicos.
4. No hay secretos, paths privados, artefactos, DBs ni datos de clientes en el diff.
5. Se explica qué cambió, qué se verificó y qué riesgo/compatibilidad queda. No afirmar que una rama está verde sin haber ejecutado las suites.

## Git

Rama + PR por defecto; nunca push directo a `main`/`master`. Antes de **cualquier** push:

```bash
ct134 'cd ~/nubecita && git remote -v && git status --short --branch'
ct134 'cd ~/nubecita && git log --oneline origin/<rama-destino>..HEAD'
ct134 'cd ~/nubecita && git diff --stat origin/<rama-destino>...HEAD'
```

Mostrar repo, remoto y origen→destino, commits y diffstat; pedir confirmación humana explícita en el chat. Después de aprobar, usar `git push -u origin <rama>` y abrir PR con `gh` si está disponible. No force-push salvo pedido explícito, y entonces `--force-with-lease`.

Si el remoto tiene hooks de despliegue, tratar el push como release y coordinar con `nubecita-admin-ops`. En un repo público, commit/PR sólo describen el cambio final: sin prompts, trazas, paths internos, screenshots de QA ni narración del proceso.