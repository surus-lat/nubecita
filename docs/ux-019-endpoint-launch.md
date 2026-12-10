# UX/UI Spec — Lanzamiento de AI endpoints Bare-Metal e Instantáneos (`Refs #19`)

## 1. Objetivo de Experiencia

`ResourceLaunchWizard.tsx` hoy expone primitivas de infraestructura (`Tiny / Small / Medium / GPU`, `cpu`, `ram_gb`, `disk_gb`, `ssh_key`). Para levantar un modelo desde **Hugging Face** o **ModelScope**, el usuario pega el `model_id`, ve si hay acelerador compatible y recibe una URL OpenAI-compatible sin configurar discos ni llaves SSH.

La UI se suma como **pestaña hermana de primer nivel** (`VM / Servidor` · `Contenedor` · **`AI endpoints`**) reutilizando `CostEstimator.tsx` y `StatusPill.tsx`.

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


---

## 4. Requerimientos por Tipo de Modelo (Catálogo DL `2026-12-08`)

La pestaña **`AI endpoints`** (tanto en `ResourceLaunchWizard.tsx` como en `web/index.html` `#clLlmPane`) expone presets directos y valida los requerimientos del catálogo DL actualizado:

| Tipo / Pipeline | Ejemplos del catálogo | Endpoint | Motores | Requerimientos mínimos |
|---|---|---|---|---|
| `text-generation` (Chat / Code / Reasoning) | `Qwen/Qwen3-0.6B`, `openbmb/MiniCPM5-15B-A2.5B`, `Amazon-FMR/Ergo` | `/v1/chat/completions` | `llm-asm-cpu-os` (`T1`, 0 GB), `vllm-container`, `llamacpp-microvm` | `0-3B`: 2 GB RAM (0 GB disco `.asmbin`); `12-32B`: 1x 24 GB VRAM; `32-70B+`: 2-4x GPU TP + 8-16 GB `/dev/shm` + 20-60 GB disco |
| `image-text-to-text` (VLM) | `Qwen/Qwen4-35B-A3B`, `ibm-granite/granite-docling-v2-2b`, `deepseek-ai/DeepSeek-V4.1-Flash-1017` | `/v1/chat/completions` | `vllm-container`, `llamacpp-microvm` | `requires_mmproj=True` (tower visual / CLIP / SigLIP) + +1.5-4 GB VRAM; no elegible para `llm.asm` |
| `image-to-text` (OCR) | `llamaindex/OCRia-nano-1` | `/v1/chat/completions` | `audio-onnx-container`, `vllm-container` | ONNX Runtime CPU/CUDA EP, 2-4 GB RAM, 10 GB disco |
| `feature-extraction` (Embeddings) | `mistralai/Mistral-Multimodal-Embed-1B` | `/v1/embeddings` | `vllm-container`, `llamacpp-microvm`, `audio-onnx-container` | Modo `--task embed`; 1B-3B en 4 GB VRAM; multimodal requiere `mmproj` |
| `automatic-speech-recognition` (ASR) | `CohereLabs/cohere-transcribe-2.0`, `mistralai/Voxtral-Mini-4B-Realtime-Arabic` | `/v1/audio/transcriptions` | `audio-onnx-container` | Frontend mel/conformer + `ffmpeg`; 0-3B en 4 GB VRAM/CPU; realtime 4B en >= 8 GB VRAM |
| `text-to-image` (Diffusion) | `black-forest-labs/FLUX.1-dev`, `tencent/HunyuanImage-3.0` | `/v1/images/generations` | `diffusers-container` | GPU CUDA/ROCm >= 16-24 GB VRAM, 16 GB RAM, 35+ GB disco; modelos `gated` requieren `HF_TOKEN` |
| `text-to-speech` (TTS) | `Ekam/Libra-TTS`, `bosonai/higgs-tts-3-4b`, `fishaudio/drama-3` | `/v1/audio/speech` | `audio-onnx-container` | Vocoder/codec en GPU >= 8 GB VRAM o ONNX CPU (0-3B); artefactos MLX rechazados en Linux/PVE |

## 5. Badges de placement gpu-mux (2026-12-09)

La pestaña **AI endpoints** (`#clLlmPane`) muestra, además de motor/tier, el resultado del planner:

- **Pre-flight** (`/models/resolve`): `placement_action` (`boot_cpu_standalone` | `reuse_lease` | `boot_lease`),
  `lease_id` + `slot_id` y `vram_quota_mb` alineada a 2 MiB cuando aplica.
- **Tabla “Mis AI endpoints”**: columna Placement con acción, lease, slot y cuota por endpoint.
- El borrado de un endpoint reclama su slot; si el lease queda vacío, `GET /leases` lo muestra con
  `idle_since_epoch` hasta su evicción por TTL (300 s, Stage 3b del planner).
