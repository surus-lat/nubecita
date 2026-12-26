# AI endpoints (MVP)

Los AI endpoints permiten exponer un modelo como API OpenAI-compatible sin
elegir servidor, GPU, motor ni parámetros de arranque. La elección del cliente
es una **imagen autocontenida del catálogo**; la imagen ya contiene motor y
modelo.

> Esta es una primera versión para demostrar la visión. Las limitaciones y el
> trabajo pendiente están en `docs/ai-endpoints-backlog.md`. La autoría,
> build y publicación de imágenes del catálogo están en
> `docs/ai-image-authoring.md`.

## 1. Arquitectura

El Engine **no corre directamente en el host de nubecita**. Cada endpoint usa
una VM administrada por el mismo plano de VMs GPU de nubecita:

```text
crear endpoint
  → reservar CPU/RAM/disco/GPU y una VM
  → scheduler + driver del nodo (agente o Proxmox)
  → cloud-init/bootstrap dentro de la VM
  → docker run de la imagen autocontenida dentro del guest
  → health check del Engine
  → publicación del puerto por túnel/IP privada
  → endpoint running
```

En nodos con `kind="agent"`, el agente existente administra QEMU/VFIO desde el
host. **No se instala un agente de nubecita dentro de la VM** y no se usa el
camino bare-metal/`gpu-mux` en este MVP. En Proxmox se reutiliza el flujo de VM
GPU y cloud-init.

`stop`, `delete` y el autostop operan sobre la VM asociada (`vmid`), no sobre
un contenedor del host. La facturación corresponde a una sola VM; no se
cobra además un recurso `ai_endpoint` para endpoints nuevos.

## 2. Configurar el registro local de imágenes

```bash
export NUBECITA_AI_IMAGE_REGISTRY=/var/lib/nubecita/ai-registry
mkdir -p "$NUBECITA_AI_IMAGE_REGISTRY/artifacts"
```

Se puede usar un `manifest.json` en la raíz con `{"images": [...]}` o un
`manifest.json` por subdirectorio. Los artefactos se referencian por path
relativo al registry y nunca pueden escapar de ese directorio.

Ejemplo de imagen con GPU:

```json
{
  "images": [
    {
      "id": "llama-qwen-7b",
      "name": "Qwen 7B en llama.cpp",
      "description": "Chat general en una GPU de nubecita",
      "image": "nubecita/llama-qwen:0.1",
      "engine": "llama.cpp",
      "model": "Qwen/Qwen2.5-7B-Instruct",
      "api": "openai",
      "port": 8080,
      "health_path": "/health",
      "artifact": "artifacts/llama-qwen-0.1.tar",
      "sha256": "<sha256-opcional-del-tar>",
      "resources": {
        "cpu": 8,
        "ram_mb": 16384,
        "disk_gb": 30,
        "gpu": 1,
        "gpu_model": "RTX A5000",
        "vram_mb": 16000
      },
      "command": ["--ctx", "8192"],
      "autostop_minutes": 15
    }
  ]
}
```

- `api: "responses"`: el motor expone Responses nativo.
- `api: "openai"`: el motor expone Chat Completions (`llama.cpp`
  OpenAI-compatible). nubecita traduce `/v1/responses` en el borde. Se acepta
  el alias `chat_completions`.
- `artifact` es opcional. Si está, el bootstrap de la VM hace `docker load`
  antes de arrancar. Si no está, la VM debe poder hacer `docker pull` de la
  imagen declarada.
- `command` se agrega después de la imagen; no permite seleccionar otro motor.

El archivo de artefacto es un `docker save` de la imagen autocontenida:

```bash
docker save -o "$NUBECITA_AI_IMAGE_REGISTRY/artifacts/llama-qwen-0.1.tar" \
  nubecita/llama-qwen:0.1
sha256sum "$NUBECITA_AI_IMAGE_REGISTRY/artifacts/llama-qwen-0.1.tar"
```

## 3. API de gestión

Las rutas usan la autenticación normal de nubecita (token de API o sesión):

```text
GET    /ai/images
POST   /ai/endpoints
GET    /ai/endpoints
GET    /ai/endpoints/{id}
POST   /ai/endpoints/{id}/stop
DELETE /ai/endpoints/{id}
```

Crear:

```bash
curl -sS -X POST "$NUBECITA/api/ai/endpoints" \
  -H "Authorization: Bearer $NUBECITA_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"image_id":"llama-qwen-7b","name":"qwen-prod"}'
```

La respuesta incluye una sola vez `api_key` (`nbai_...`) y la URL pública.
`autostop_minutes: 0` desactiva el autostop para ese endpoint. El catálogo y
los endpoints también están disponibles en la sección **AI Endpoints** del
panel web.

## 4. URL pública de inferencia

La ruta administrativa `/ai/endpoints` no es la URL pública del modelo. La
superficie de inferencia es:

```text
https://<org>.nubecita.lat/ai/v1/<recurso>
```

Ejemplos:

```text
POST https://<org>.nubecita.lat/ai/v1/responses
POST https://<org>.nubecita.lat/ai/v1/chat/completions
GET  https://<org>.nubecita.lat/ai/v1/models
```

`AI_PUBLIC_DOMAIN` define el dominio público (default `nubecita.lat`) y está
separado de `CLOUD_DOMAIN`. Para que esas URLs funcionen en producción, el
operador debe configurar DNS wildcard `*.nubecita.lat`, certificado TLS
wildcard y el proxy inverso que preserve el header `Host` hacia la app.

La API key del endpoint reemplaza al token de nubecita y viaja en
`Authorization: Bearer` o `X-API-Key`. Como la API key identifica el endpoint
dentro de la organización, no hace falta incluir el nombre del endpoint en el
path.

```bash
curl -sS "$ENDPOINT_URL/responses" \
  -H "Authorization: Bearer $AI_ENDPOINT_KEY" \
  -H 'content-type: application/json' \
  -d '{"input":"Explicá qué es una nube privada en una frase."}'
```

`ENDPOINT_URL` es la base `https://<org>.nubecita.lat/ai/v1`; con el SDK de
OpenAI se usa esa base como `base_url`.

Limitaciones actuales:

- Streaming de Responses nativo se proxyea como SSE progresivo. El fallback de
  Chat Completions rechaza `stream=true`.
- La organización pública equivale hoy al username del cliente.
- El registro local requiere que el operador cargue imágenes/artefactos antes
  de ofrecerlos en el catálogo.
- DNS/TLS wildcard y proxy público se validan por separado del código de la
  app.