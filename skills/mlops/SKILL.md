---
name: nubecita-ai-endpoints
description: "Use when creating AI endpoints on Nubecita. Ship and verify."
version: 0.1.0
author: Hermes Agent
license: internal
metadata:
  hermes:
    tags:
      - nubecita
      - ai-endpoints
      - llm
      - inference
      - openai-compatible
      - lifecycle
    related_skills:
      - nubecita-api-user
      - nubecita-admin-ops
      - nubecita-developer
      - nubecita-site-ops
      - nubecita-website-ops
      - inference-fundamentals
      - inference-production
      - sandbox-repo-work
      - git-push-policy
---

# Nubecita AI endpoints

## When to use

Usar para el flujo completo de **publicar y operar un AI endpoint en Nubecita**: preparar una imagen autocontenida y su manifiesto, validar/publicar el catálogo, hornear una plantilla si corresponde, crear el endpoint, esperar readiness, consumir la API OpenAI-compatible y administrar start/stop/autostop/delete.

No usar para cambios de código del backend (`nubecita-developer`), administración general de cuentas/nodos (`nubecita-admin-ops`) ni edición de la consola (`nubecita-site-ops`). La inferencia y el management de AI tienen auth y errores propios; no mezclarlos con la API Core.

## Mecánica verificada

### 1. Entender la arquitectura y elegir el contrato

Un AI endpoint es una imagen OCI autocontenida (motor + modelo) que corre en una **VM QEMU administrada por Nubecita**, no como un contenedor creado directamente en el host. El agente configura cloud-init, publica el puerto del Engine por VM y limita túneles a puertos presentes en specs de VMs vivas.

Valores verificados en el código:

- Registry por defecto: `/var/lib/nubecita/ai-registry`; override: `NUBECITA_AI_IMAGE_REGISTRY`.
- Dominio público AI: `AI_PUBLIC_DOMAIN`, default `nubecita.lat`.
- Al crear, `autostop_minutes: 0` desactiva el autostop; si se omite, se usa el valor de la imagen o 15 minutos; máximo 10080 minutos.
- Artefactos de bootstrap con TTL configurable (`NUBECITA_AI_ARTIFACT_TTL`, default 14400 s).

Elegir `api` en el manifiesto:

| Valor | Comportamiento |
|---|---|
| `responses` | Intenta Responses nativo; puede caer a Chat Completions cuando el motor no lo implementa |
| `openai` | Motor Chat Completions; el proxy puede traducir Responses a chat |
| `chat_completions` | Alias aceptado y normalizado a `openai` |

La imagen debe exponer `health_path` y el protocolo elegido. Para Responses streaming nativo se necesita `api=responses`; el fallback de Chat Completions rechaza `stream=true`.

### 2. Preparar y validar la imagen de catálogo

El registry admite un `manifest.json` raíz con `{"images":[...]}` y/o un `manifest.json` por subdirectorio. Ejemplo mínimo:

```json
{
  "images": [
    {
      "id": "qwen-demo",
      "name": "Qwen demo",
      "description": "Motor y modelo de demostración",
      "image": "nubecita/qwen-demo:1",
      "engine": "llama.cpp",
      "model": "qwen-demo",
      "api": "openai",
      "port": 8080,
      "health_path": "/health",
      "resources": {"cpu": 2, "ram_mb": 4096, "disk_gb": 10, "gpu": 0},
      "artifact": "qwen-demo.tar",
      "sha256": "<64 hex minúsculas>",
      "autostop_minutes": 15,
      "visibility": "public"
    }
  ]
}
```

Reglas del validador:

- `id`: minúsculas/números y `._-`, hasta 63; `image` obligatoria.
- `resources`: CPU >= 1, RAM >= 256 MB, disco >= 1 GB; esta versión admite `gpu` 0 o 1. `vram_mb` requiere GPU.
- `artifact` debe ser relativo y resolver dentro del registry, incluso tras symlinks. Si hay artefacto, `sha256` es obligatorio.
- `env` sólo acepta nombres de variables válidos; `command` es una lista de strings.
- Sin artefacto, el catálogo considera la imagen disponible porque se asume presente en los nodos. Verificar esa suposición antes de publicar.

Para artefacto local:

```bash
docker save -o qwen-demo.tar nubecita/qwen-demo:1
sha256sum qwen-demo.tar
```

Validar con el código del repo, sin iniciar el servidor:

```bash
ct134 'cd ~/nubecita && PYTHONPATH="$PWD" python3 - <<"PY"
from pathlib import Path
import ai_endpoints as ae
root = Path("/ruta/al/registry")
registry = ae.ImageRegistry.load(root)
for image in registry.public():
    print(image["id"], image["api"], image["resources"])
PY'
```

Si hay errores de manifiesto, corregirlos antes de publicar. No poner secretos en el manifest ni commitear el tar por defecto.

**Publicar no es hacer git push.** Entregar manifest + artefacto al operador por el canal aprobado para que los instale bajo el registry configurado (`nubecita-admin-ops`). Después comprobar `GET /ai/images`: `available: true` significa que el artefacto existe o que la imagen fue declarada como preinstalada. El catálogo público omite paths internos y hashes.

### 3. Hornear una plantilla sólo si aporta

Para imágenes con artefacto que se benefician de una plantilla PVE, un admin puede usar:

```bash
curl -sS -A 'Mozilla/5.0' -X POST \
  --oauth2-bearer "${ADMIN_TOKEN}" \
  "$NUBECITA_URL/ai/images/qwen-demo/bake?node_id=pve-1"
curl -sS -A 'Mozilla/5.0' --oauth2-bearer "${ADMIN_TOKEN}" \
  "$NUBECITA_URL/ai/images/qwen-demo/bake"
```

El bake clona un builder sin GPU, carga/verifica la imagen, la convierte en template y guarda `template_vmid`. Tarda aproximadamente 20 minutos y corre fuera de la cola normal. Un reinicio marca los bakes `baking` como fallidos: no prometer reanudación automática. `DELETE /ai/images/{image_id}/bake` elimina una plantilla terminada; no se puede ejecutar mientras el bake está en curso. Si ya está `done`, el POST devuelve `duplicate: true`.

### 4. Crear y operar el endpoint

Crear un token de usuario con scope `ai` mediante `POST /me/tokens` (ver `nubecita-api-user`):

```json
{"label":"ai-publisher","scopes":["ai","read"],"spend_limit":100}
```

Guardar el token una sola vez en `AI_TOKEN`. Luego:

```bash
# Catálogo y capacidad del usuario
curl -sS -A 'Mozilla/5.0' --oauth2-bearer "${AI_TOKEN}" "$NUBECITA_URL/ai/images"
curl -sS -A 'Mozilla/5.0' --oauth2-bearer "${AI_TOKEN}" "$NUBECITA_URL/quota"

# Alta: 201; name es opcional y autostop_minutes admite 0..10080
curl -sS -A 'Mozilla/5.0' -X POST "$NUBECITA_URL/ai/endpoints" \
  --oauth2-bearer "${AI_TOKEN}" -H 'Content-Type: application/json' \
  -d '{"image_id":"qwen-demo","name":"qwen-prod","autostop_minutes":15}'
```

Los endpoints nuevos **no generan `api_key` propia**. No esperar ni inventar `nbai_...`; esa clave pertenece al modelo legacy. El nombre, si se informa, debe tener 2–42 caracteres, minúsculas/números/guiones y empezar/terminar en alfanumérico. Un nombre duplicado del mismo usuario devuelve 409.

Consultar `GET /ai/endpoints/{id}` hasta `running`. Puede pasar por `provisioning`/`starting`; si queda `failed` o `stopped`, leer `error`, nodo y estado antes de reintentar. Operaciones:

| Acción | Endpoint |
|---|---|
| Listar | `GET /ai/endpoints` |
| Detalle/estado | `GET /ai/endpoints/{id}` |
| Mini-chat de consola | `POST /ai/endpoints/{id}/chat` con `{"message":"..."}` (1..8000 caracteres) |
| Detener | `POST /ai/endpoints/{id}/stop` |
| Iniciar | `POST /ai/endpoints/{id}/start` |
| Borrar | `DELETE /ai/endpoints/{id}` |

El mini-chat exige `running` (409 si no), devuelve 503 si no hay motor registrado y 502 si falla la comunicación. No usar `/vm` para start/stop/delete de estas VMs: la API común las rechaza y redirige al recurso AI.

### 5. Consumir inferencia

La respuesta de management incluye `url`. En el código inspeccionado se serializa como `https://<CLOUD_DOMAIN>/ai/v1`; el diseño público documentado usa `https://<org>.<AI_PUBLIC_DOMAIN>/ai/v1`, donde la organización hoy equivale al username. El proxy exige un Host de organización de **un solo label** bajo `AI_PUBLIC_DOMAIN` o `CLOUD_DOMAIN`.

Antes de entregar una URL, comprobar el enrutamiento real del borde: usar la `url` devuelta si es accesible o la forma de organización configurada. Verificar DNS/TLS wildcard y preservación de `Host`; no asumir que una URL serializada prueba conectividad. La superficie pública es `/ai/v1/...`, no `/api/ai/...`.

Con token nativo scope `ai`, seleccionar el endpoint de forma determinista con `x-nubecita-ai-endpoint: <id>`; también se admite `model` con ID o nombre. El motor recibe el modelo configurado en la imagen.

```bash
# Descubrimiento del motor a través del proxy
curl -sS -A 'Mozilla/5.0' "$AI_BASE/models" \
  --oauth2-bearer "${AI_TOKEN}" \
  -H "x-nubecita-ai-endpoint: $ENDPOINT_ID"

# Responses
curl -sS -A 'Mozilla/5.0' -X POST "$AI_BASE/responses" \
  --oauth2-bearer "${AI_TOKEN}" \
  -H "x-nubecita-ai-endpoint: $ENDPOINT_ID" \
  -H 'Content-Type: application/json' \
  -d '{"model":"'"$ENGINE_MODEL"'","input":"Explicá qué es una nube privada en una frase."}'

# Chat Completions
curl -sS -A 'Mozilla/5.0' -X POST "$AI_BASE/chat/completions" \
  --oauth2-bearer "${AI_TOKEN}" \
  -H "x-nubecita-ai-endpoint: $ENDPOINT_ID" \
  -H 'Content-Type: application/json' \
  -d '{"model":"'"$ENGINE_MODEL"'","messages":[{"role":"user","content":"Hola"}]}'
```

`AI_BASE` es la base `/ai/v1` verificada, `ENDPOINT_ID` sale del alta y `ENGINE_MODEL` del detalle/catálogo o de `/models`. `Authorization: Bearer` es preferido; el proxy también acepta `x-api-key`, pero no enviar credenciales innecesarias. Para SDK OpenAI:

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url=os.environ["AI_BASE"],
    api_key=os.environ["AI_TOKEN"],
    default_headers={"x-nubecita-ai-endpoint": os.environ["ENDPOINT_ID"]},
)
resp = client.responses.create(
    model=os.environ["ENGINE_MODEL"],
    input="Hola",
)
print(resp.output_text)
```

Para endpoints legacy, la API key `nbai_...` selecciona el endpoint por su hash; conservar compatibilidad sin documentarla como el mecanismo de los endpoints nuevos.

### 6. Diagnosticar errores AI

El proxy devuelve `{"error":{"message","type","code"}}`:

| HTTP/code | Causa/acción |
|---|---|
| 401 `invalid_api_key` | Falta credencial o el token/key no existe |
| 403 `scope_denied` | El token nativo no contiene scope `ai` |
| 404 `host_not_found` / `endpoint_not_found` | Host sin organización válida o falta selector de endpoint |
| 409 `endpoint_not_running` | Ejecutar start y esperar `running` |
| 503 `no_backend` / `node_unavailable` | Endpoint sin destino o nodo/túnel no disponible; revisar nodo en admin |
| 502 `upstream_error` / `invalid_upstream_response` | Falla o respuesta inválida del motor; inspeccionar health/logs con el operador |
| 400 `responses_streaming_unsupported` | Usar `stream=false` o una imagen con `api=responses` |

El autostop se renueva sólo cuando el motor responde. Un endpoint detenido puede devolver 409 hasta completar start. No reintentar en bucle una request paga sin backoff.

## Verificación

Checklist de publicación:

1. Validar el manifest con `ImageRegistry.load`; verificar `sha256`, recursos, health path y API elegida.
2. Confirmar `GET /ai/images` y `available: true` en la instancia destino.
3. Si se usó bake, esperar `done` y conservar `template_vmid`; no confundir `baking` con listo.
4. Crear con token scope `ai`, guardar ID/nombre/URL y esperar `running` mediante GET. No imprimir tokens.
5. Probar `/ai/v1/models` y una llamada mínima a Responses o Chat Completions con selector de endpoint. Validar contenido, no sólo status 200.
6. Probar el mini-chat si el usuario lo necesita y verificar que un token sin scope `ai` recibe 403 sin exponer información.
7. Medir latencia/error y confirmar costo/autostop. Entregar base URL, modelo, mecanismo de auth y ejemplo sin credenciales.
8. Detener/borrar sólo si fue solicitado y verificar el estado final. Un endpoint detenido o borrado de prueba no debe seguir consumiendo recursos.
9. Reportar evidencia real. DNS/TLS, capacidad GPU y facturación no se consideran probados sólo porque el create devolvió 201.

## Git

Los manifests, scripts de build y tests de soporte se versionan como cambio de repo; los artefactos grandes y secretos van por el canal de runtime aprobado, no en commits por defecto. Cambios de `ai_endpoints*.py`, agente o proxy van por `nubecita-developer`; instalación de registry, bake, nodos y release van por `nubecita-admin-ops`; cambios de la UI de AI endpoints van por `nubecita-site-ops`.

Rama + PR por defecto, sin push directo a `main`/`master`. Antes de cualquier push mostrar repo, origen→destino, commits y diffstat y obtener confirmación humana explícita. Commits/PRs públicos describen sólo el cambio final, sin prompts, trazas, paths internos ni secretos.