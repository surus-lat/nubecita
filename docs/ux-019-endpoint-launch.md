# UX/UI Spec — Lanzamiento de Endpoints LLM Bare-Metal e Instantáneos (`Refs #19`)

## 1. Objetivo de Experiencia

Hoy `ResourceLaunchWizard.tsx` expone primitivas de infraestructura (`Tiny / Small / Medium / GPU`, `cpu`, `ram_gb`, `disk_gb`, `ssh_key`). Cuando un usuario quiere **levantar un LLM desde Hugging Face o ModelScope**, no quiere calcular discos ni llaves SSH: quiere pegar el ID del modelo, ver cuánto cuesta/si entra en GPU, apretar un botón y recibir una URL compatible con OpenAI en segundos.

La UI se integra como una **pestaña hermana de primer nivel** en el wizard (`VM / Servidor` · `Contenedor` · **`Endpoint LLM`**), reutilizando `CostEstimator.tsx`, `StatusPill.tsx` y el sistema visual existente.

---

## 2. Flujo en 3 Pantallas (Revelación Progresiva)

### Pantalla 1 — Input único de modelo + Pre-flight en vivo
1. **Input principal:**
   - Selector rápido de fuente (`Auto` / `Hugging Face` / `ModelScope`) + campo único con placeholder: `Pegá un model ID o URL (ej. Qwen/Qwen3.5-35B-A3B-GGUF)`.
   - 3–4 **chips sugeridos** verificados en cache del cluster (arranque <2s): `Qwen3.5-35B-A3B (Q4_K_M)` · `Qwen3-0.6B (Q8_0)` · `Llama-3.1-8B-Instruct`.
2. **Card de Pre-flight en vivo (`GET /models/resolve?id=...`, debounce 400ms):**
   - Muestra arquitectura detectada, selector de cuantización disponible (`Q4_K_M`, `Q8_0`, `FP16`) y VRAM requerida (`20.5 GiB`).
   - **Badge automático de runtime elegido:**
     - ⚡ **Bare-Metal GPU (`Zero-Linux`)**: *"Corre directo en GPU sin sistema operativo. Ahorra 100% disco OS y ~90% RAM host. Listo en ~2s (si está en cache)."*
     - 🐧 **Container GPU (`vLLM`)**: *"Fallback automático: la arquitectura del modelo o la GPU disponible requiere runtime Linux estándar. Listo en ~45s."* (Nunca un error críptico).
     - 🔴 **Sin capacidad compatible**: explica el cuello exacto (ej. *"Requiere 22 GiB VRAM; máximo libre actual: 16 GiB"*) y ofrece botón `Reservar ventana` (`/reservations`).
3. **Bloque `CostEstimator.tsx` adaptado:**
   - Muestra tarifa por hora de GPU + desglose visual del ahorro (`$0/hr disco OS · $0.01/hr staging` vs VM completa).
4. **Acordeón `<details>` "Opciones avanzadas" (colapsado por defecto):**
   - Override manual de runtime (`Auto` | `Bare-Metal UEFI` | `Container vLLM`).
   - Contexto máximo (`4K` | `16K` | `64K`).
   - Nombre del endpoint y política de acceso (`Privado con API Key` vs `Link público con rate-limit`).
5. **CTA único:** `Levantar endpoint` (sin pedir `ssh_key`, `disk_gb` ni `cpu`).

### Pantalla 2 — Progreso Real por Fases (SSE / WS)
Reemplaza al spinner genérico por 4 pasos observables (`GET /endpoints/{id}/events`):
1. `✓ Asignando acelerador compatible (GPU Ampere SM86 · node-lab-03)`
2. `⏳ Preparando pesos GGUF` — si hay cache hit: `Cache hit local (0s)`; si descarga: barra con `MB/s` y porcentaje (`42% · 8.6 / 20.5 GiB · 210 MB/s`).
3. `⏳ Booteando runtime bare-metal (528 KB EFI)` — o `Iniciando contenedor vLLM` si hubo fallback.
4. `⏳ Verificando /v1/models (:8080)` -> pasa a `Running`.

### Pantalla 3 — Vista de Endpoint Activo + Playground
En la tabla/card de recursos, un `kind='endpoint'` muestra una vista orientada a API:
- **Header:** `StatusPill` (`Running · Bare-Metal GPU`), modelo (`Qwen3.5-35B-A3B · Q4_K_M`), chip de hardware (`RTX 3090 · 0 MB Linux`) y telemetría en vivo (`64 °C · VRAM 21.4/24 GB · 204 tok/s`).
- **Credenciales listas para copiar:**
  - `Base URL`: `https://api.nubecita.surus.lat/endpoints/{id}/v1` + botón `Copiar`.
  - `API Key`: `nb_ep_••••••` + botones `Revelar / Copiar / Rotar`.
- **Snippets en tabs (`curl` / `Python OpenAI` / `TypeScript`):** listos para copiar con `base_url` y `model` pre-rellenados.
- **Mini Playground embebido:** caja de prompt + stream SSE en vivo contra `/endpoints/{id}/v1/chat/completions` para validar el modelo en 1 click sin salir del browser.
- **Acciones:** `Pausar / Reanudar`, `Cambiar cuantización`, `Ver métricas` y aviso discreto cuando corre en nodo compartido (*"Si el dueño vuelve a usar la PC, migramos tu endpoint en ~2s sin perder la URL"*).

---

## 3. Contratos API para Frontend (`web-react/src/api.ts`)

| Método | Ruta | Uso en UI |
|--------|------|-----------|
| `GET` | `/models/resolve?id=...&quant=...` | Pre-flight en Pantalla 1 (arch, GGUFs, VRAM, runtime elegido, costo/hr) |
| `GET` | `/runtimes` | Lista capacidades declaradas de motores disponibles en el cluster |
| `POST` | `/endpoints` | Crea endpoint; devuelve `{id, job_id, runtime_plan, status: "provisioning"}` |
| `GET` | `/endpoints` | Lista endpoints del usuario con estado, URL base y telemetría |
| `GET` | `/endpoints/{id}/events` | Stream SSE de progreso por fase (descarga GGUF, boot, healthcheck) |
| `POST` | `/endpoints/{id}/rotate-key` | Rota la API Key del endpoint sin reiniciar la VM |
| `POST` | `/endpoints/{id}/v1/chat/completions` | Proxy OpenAI SSE usado tanto por clientes externos como por el Playground |
