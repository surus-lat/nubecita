# UX/UI Spec — Lanzamiento de Endpoints LLM Bare-Metal e Instantáneos (`Refs #19`)

## 1. Objetivo de Experiencia

`ResourceLaunchWizard.tsx` hoy expone primitivas de infraestructura (`Tiny / Small / Medium / GPU`, `cpu`, `ram_gb`, `disk_gb`, `ssh_key`). Para levantar un modelo desde **Hugging Face** o **ModelScope**, el usuario pega el `model_id`, ve si hay acelerador compatible y recibe una URL OpenAI-compatible sin configurar discos ni llaves SSH.

La UI se suma como **pestaña hermana de primer nivel** (`VM / Servidor` · `Contenedor` · **`Endpoint LLM`**) reutilizando `CostEstimator.tsx` y `StatusPill.tsx`.

---

## 2. Flujo en 3 Pantallas (con Transparencia de Tier `T0` / `T1`)

### Pantalla 1 — Input único + Pre-flight empírico
1. **Input único:** selector (`Auto` / `Hugging Face` / `ModelScope`) + campo `model_id` (ej. `Qwen/Qwen3-0.6B-GGUF`) + chips de modelos cacheados.
2. **Card de Pre-flight en vivo (`GET /models/resolve?id=...`):**
   - Muestra arquitectura, selector de cuantización (`Q4_K_M`, `Q8_0`), tamaño real y VRAM requerida.
   - **Badge transparente según tier verificado (`T0` vs `T1`):**
     - ⚡ **Bare-Metal GPU (`T1` verificado)**: *"Corre directo en GPU sin Linux. 0 GB disco OS. Listo en ~2s."* (solo cuando el par `(GPU, firmware GSP)` tiene `verified_tier="T1"`).
     - 🐧 **Container GPU (`vLLM` — Fallback empírico)**: *"El perfil bare-metal actual para esta GPU (ej. GA10x GSP 610.43.02) está en tier T0 (consola/red; M1 pendiente); se despliega automáticamente en vLLM verificado en el mismo nodo."*
     - 🛠️ **Modo Bring-up / Lab (`T0`)** *(solo bajo `<details>` "Opciones avanzadas")*: permite lanzar explícitamente `llm-asm-uefi` en tier `T0` para pruebas de hardware/VBIOS, abriendo consola serial (`serial0=socket`) y VGA GOP (`noVNC :8006`) en vez de API `:8080`.
3. **Bloque `CostEstimator.tsx`:** tarifa GPU/hora + comparación transparente del overhead de host.
4. **CTA único:** `Levantar endpoint`.

### Pantalla 2 — Progreso Real por Fases (`GET /endpoints/{id}/events`)
1. `✓ Asignando acelerador compatible (modelo GPU · firmware GSP)`
2. `⏳ Preparando pesos` (`Cache hit local` o progreso `MB/s + %`; en PVE sube ISO a `<storage>/template/iso/`)
3. `⏳ Configurando VM/Contenedor` (en PVE: segunda pasada `q35 + ovmf + rombar=0 + serial0=socket`)
4. `⏳ Verificando health` (`/v1/models` para `T1`; probe serial `m0>` para `T0`)

### Pantalla 3 — Endpoint Activo + Playground (o Consola `T0`)
- **En endpoints `T1`:** `StatusPill`, telemetría VRAM/°C, `Base URL` (`https://api.nubecita.surus.lat/endpoints/{id}/v1`), API Key rotativa, snippets (`curl` / Python / TS) y **Playground SSE embebido**.
- **En instancias `T0` (bring-up):** acceso directo a terminal serial `COM1` (`serial0=socket` / `qm terminal`) + enlace a pantalla GOP `1280x800` (`noVNC`) y salida del último `selftest` / error `M1` si ocurrió.

---

## 3. Contratos API para Frontend (`web-react/src/api.ts`)

| Método | Ruta | Uso en UI |
|---|---|---|
| `GET` | `/models/resolve?id=...&quant=...` | Pre-flight: arquitectura, GGUFs, VRAM, `achieved_tier`, `fallback_used` y razón |
| `GET` | `/runtimes` | Lista motores declarados en `EngineRegistry` con sus reglas de firmware y tiers `T0/T1` |
| `POST` | `/endpoints` | Crea endpoint (`required_tier="T1"` por defecto; `"T0"` opcional en avanzadas) |
| `GET` | `/endpoints` | Lista endpoints del usuario con estado, URL base, tier y telemetría |
| `GET` | `/endpoints/{id}/events` | Stream SSE de progreso (descarga/ISO, boot, health) |
| `GET` | `/endpoints/{id}/console` | Acceso serial (`serial0=socket`) / noVNC para diagnóstico `T0` |
| `POST` | `/endpoints/{id}/v1/chat/completions` | Proxy OpenAI SSE para clientes y Playground |
