# RFC-019: Arquitectura Hardware-Agnóstica para Endpoints LLM Bare-Metal y Contenerizados (`Refs #19`)

**Estado:** Propuesta / Plan de Implementación (Branch `feat/issue-19-baremetal-llm-plan`)  
**Issue:** `surus-lat/nubecita#19`  
**Objetivo:** Permitir que un usuario levante un endpoint OpenAI-compatible en `nubecita` a partir de un ID de **Hugging Face** o **ModelScope**, usando runtimes bare-metal Zero-Linux (`llm.asm` u otros) cuando el hardware y el modelo son elegibles —reduciendo ~95% de CPU/RAM/disco de host— y cayendo de forma transparente a runtimes estándar (`vLLM`, `llama.cpp`) cuando no lo son, manteniendo una arquitectura modular, mantenible y agnóstica al acelerador e hipervisor.

---

## 1. Principios de Arquitectura

1. **Agnóstico al acelerador (`AcceleratorSpec`)**: Ningún módulo de control plane (`app.py`, `scheduler.py`) puede asumir NVIDIA/CUDA ni hardcodear modelos (`"RTX 3090"`, `"SM86"`). Todo nodo declara dispositivos físicos tipados (`vendor`, `arch_family`, `compute_cap`, `vram_mb`, `pcie_addr`, `driver_capabilities`).
2. **Agnóstico al motor de inferencia (`EngineCapability`)**: `llm.asm` es un `InferenceEngine` más dentro de un registro declarativo (`llm-asm-uefi`, `llamacpp-microvm`, `vllm-container`, `rocm-vllm-container`, etc.). El `RuntimePlanner` cruza requisitos del modelo contra capacidades declaradas de motores y nodos; sumar `SM89` bare-metal o `AMD RDNA3` es registrar una capacidad nueva, sin `if/else` en el core.
3. **Agnóstico al origen y entrega de pesos (`ModelSourceAdapter` + `WeightDeliveryStrategy`)**: Resolver `hf:` / `ms:` / `oci:` está desacoplado de cómo llegan los bytes al guest (cache read-only deduplicado por SHA-256 en host, bloque `NBD/HTTP` zero-disk, o volumen OCI).
4. **Agnóstico al hipervisor (`ComputeLaunchSpec`)**: El plano de ejecución emite un `ComputeLaunchSpec` neutro (`boot_mode`, `firmware`, `readonly_blocks`, `passthrough_devices`, `nic_model`, `expose_ports`). Cada `NodeDriver` (`AgentDriver`, `ProxmoxDriver`, `IncusDriver`) traduce ese spec a su hipervisor o falla cerrado (`DriverError(501)`) antes del placement.
5. **Stateless + Dueño-primero**: Un endpoint bare-metal no posee rootfs mutable; ante `owner_active=true` en nodos compartidos, se re-instancia en otro nodo en <2s y el gateway swappea el target del túnel sin pérdida de estado.

---

## 2. Arquitectura en 5 Capas

```
Usuario (UI / CLI / API)
   │  POST /endpoints { model_id: "hf:Qwen/Qwen3.5-35B-A3B-GGUF", quant: "Q4_K_M", runtime: "auto" }
   ▼
[Capa 1] ModelSourceAdapter + ModelArtifactResolver  (control plane)
   │  Resuelve HF / ModelScope / OCI -> ModelManifest (arch, family, format, sha256, bytes, min_vram_mb)
   ▼
[Capa 2] RuntimePlanner + EngineRegistry + Scheduler (control plane)
   │  Cruza ModelManifest x EngineCapability[] x NodeCandidate[] (AcceleratorSpec + DriverCapabilities)
   │  Elige (engine, node, weight_delivery, overhead) -> o fallback transparente (ej. vllm-container)
   ▼
[Capa 3] JobQueue + WeightDeliveryStrategy           (control plane -> nodo)
   │  v1: SharedHostCacheBlock (SHA256 dedup, readonly)
   │  v2: NbdHttpStreamBlock (0 GB en disco del nodo, range-requests HTTP -> EFI_BLOCK_IO_PROTOCOL)
   ▼
[Capa 4] ComputeLaunchSpec -> NodeDriver             (QemuRuntime / Proxmox / Incus)
   │  boot_mode="uefi-baremetal" -> OVMF + BOOTX64.EFI + readonly block + vfio-pci + nic e1000
   │  boot_mode="oci-container"  -> GPU CDI/runtime + vLLM container
   ▼
[Capa 5] EndpointGateway + TunnelManager             (tunnel.py -> /endpoints/{id}/v1/*)
      Reenvía SSE streaming HTTP/1.1 al :8080 del guest vía túnel WebSocket saliente
```

---

## 3. Contratos y Abstracciones (`runtimes/contracts.py`)

| Tipo | Responsabilidad | Campos clave |
|------|-----------------|--------------|
| `AcceleratorSpec` | Describe cualquier acelerador físico del nodo | `vendor` (`nvidia\|amd\|intel\|apple\|cpu`), `arch_family` (`ampere\|ada\|hopper\|blackwell\|rdna3\|cdna3\|xe`), `compute_cap`, `vram_mb`, `pcie_addr`, `pcie_gen` |
| `ModelManifest` | Metadata canónica independiente de HF/ModelScope | `source`, `model_id`, `family`, `architecture`, `artifact_format` (`gguf\|safetensors\|onnx`), `quantization`, `artifact_url`, `sha256`, `size_bytes`, `estimated_vram_mb`, `context_length` |
| `EngineCapability` | Manifiesto declarativo de un motor de inferencia | `engine_id`, `boot_mode`, `supported_vendors`, `accelerator_rules` (`vendor/arch_family/min_cc/max_cc`), `supported_families`, `supported_formats`, `overhead_cpu`, `overhead_ram_mb`, `overhead_os_disk_gb`, `nic_model`, `api_port`, `priority` |
| `WeightDeliverySpec` | Estrategia de entrega de pesos sin acoplar al motor | `strategy` (`host-cache-block\|nbd-http-stream\|oci-volume`), `uri`, `sha256`, `readonly` |
| `ComputeLaunchSpec` | Contrato neutro hacia `NodeDriver` | `boot_mode`, `firmware` (`ovmf\|bios\|none`), `efi_image_ref`, `readonly_blocks`, `passthrough_pci`, `nic_model`, `cpu`, `ram_mb`, `os_disk_gb`, `expose_ports` |
| `RuntimePlan` | Salida auditable del `RuntimePlanner` | `engine_id`, `node_id`, `weight_delivery`, `launch_spec`, `fallback_used`, `reason` |

### Regla de Extensibilidad (Cero `if` por GPU o Motor)
Cuando `alesha-pro/llm.asm` complete el driver bare-metal de Ada (`SM89`, RTX 4090 / L40S) o se agregue soporte AMD RDNA3:
1. Solo se agrega una regla `AcceleratorRule(vendor="nvidia", arch_family="ada", min_cc="8.9", max_cc="8.9")` al manifiesto de `llm-asm-uefi` (o un perfil `amd-rdna3-uefi`).
2. `RuntimePlanner`, `scheduler.py`, `app.py` y el frontend **no cambian una línea**.

---

## 4. Flujo Técnico Detallado: Creación de un Endpoint

### Fase A — Pre-flight y Resolución (`GET /models/resolve?id=hf:...`)
1. El control plane normaliza el ID (`hf:org/repo`, URL completa de Hugging Face, `ms:org/repo` o URL de ModelScope).
2. `ModelSourceAdapter.fetch_metadata()` consulta solo archivos de cabecera (`config.json` + listado de archivos del repo — unos pocos KB, cacheado en SQLite TTL 15m).
3. Identifica `model_type` / `architectures` (ej. `qwen3_5_moe`, `qwen3`, `llama`) y los archivos `.gguf` disponibles con su cuantización (`Q4_K_M`, `Q8_0`, etc.) y tamaño.
4. `RuntimePlanner.preview()` evalúa contra los nodos online del cluster qué motores son elegibles ahora mismo y calcula VRAM requerida (`size_bytes * 1.15 + kv_cache_overhead`) y costo/hora estimado.

### Fase B — Creación (`POST /endpoints`)
1. Autenticación (`current_client`), verificación de créditos (`_user_credits > 0`) y cuotas.
2. Selección determinista (`RuntimePlanner.select()`):
   - Prioriza motores ordenados por `priority` y menor `overhead` (`llm-asm-uefi`: `priority=100`, 1-2 vCPU, 1024-1536 MB RAM, 0 GB OS disk).
   - Verifica que el nodo candidato tenga:
     - `AcceleratorSpec` compatible con las `AcceleratorRule` del motor y `vram_mb >= estimated_vram_mb`.
     - `NodeDriver` con `boot_mode` dentro de `driver.supported_boot_modes()`.
     - Reserva libre suficiente (`_active_reserved_for_node`) y cumplimiento de `owner_active == False`.
   - Si ningún nodo cumple para bare-metal y `runtime == "auto"`, selecciona el siguiente motor elegible (ej. `vllm-container` o `llamacpp-microvm`) registrando `fallback_used=True` y `reason`.
3. Inserta la fila en `resources` (`kind='endpoint'`, `status='provisioning'`) y `endpoints` (metadata: `model_id`, `engine_id`, `api_port=8080`, `model_sha256`, `endpoint_token_hash`, `fallback_reason`), y encola el job durable en `jobqueue`.

### Fase C — Preparación de Pesos y Arranque en el Nodo
El agente del nodo (`agent/nubecita_agent.py`) recibe el `ComputeLaunchSpec` y ejecuta:

1. **Entrega de pesos (`WeightDeliveryStrategy`)**:
   - **v1 (`host-cache-block`)**: Verifica `/var/lib/nubecita/models/{sha256}.gguf`. Si no existe, descarga por HTTPS con reintentos + range-requests y chequea SHA-256, emitiendo eventos de progreso (`downloading_weights: 42% · 185 MB/s`) en el heartbeat. Múltiples endpoints del mismo modelo comparten el bloque `readonly` sin duplicar disco.
   - **v2 (`nbd-http-stream`)**: Levanta `nbdkit curl` / cache LRU HTTP range-requests en `127.0.0.1:<nbd_port>`, permitiendo **0 GB de disco local** en nodos con SSD chico.
   - **Conversión offline (solo si el repo no tiene GGUF)**: Un worker efímero (`convert-gguf` aislado) convierte `safetensors -> gguf` una vez hacia el cache del cluster antes de programar el nodo GPU; la VM bare-metal nunca ejecuta Python.
2. **Construcción de ESP mínima (`esp.img`, ~2 MB en `tmpfs`)**:
   - Contiene `EFI/BOOT/BOOTX64.EFI` (binario verificado por SHA-256 del engine) + config de red/puerto.
3. **Lanzamiento del Hipervisor (`QemuRuntime` / `ProxmoxDriver` / `IncusDriver`)**:
   - **QEMU/KVM bare-metal**:
     - `-bios /usr/share/OVMF/OVMF_CODE.fd` (sin SecureBoot).
     - `-smp 2 -m 1536M` (con hugepages 2M si están disponibles).
     - `-device vfio-pci,host=<pcie_addr>,multifunction=on,x-vga=on`.
     - `-device e1000,netdev=net0` + `-netdev user,id=net0,hostfwd=tcp:127.0.0.1:<host_api_port>-:8080` (aislado: sin bridge LAN directo ni acceso al host).
     - `-drive file=esp.img,format=raw,if=virtio,readonly=on` + `-drive file=<gguf_or_nbd>,format=raw,if=virtio,readonly=on`.
   - **Aislamiento de salida**: La VM bare-metal corre con `-netdev user,restrict=on` (sin salida a internet ni LAN privada del host; solo recibe tráfico entrante por `hostfwd` desde loopback del agente).
4. **Healthcheck**: El agente sondea `http://127.0.0.1:<host_api_port>/v1/models` hasta obtener `200 OK` y reporta `running` en el heartbeat.

### Fase D — Proxy OpenAI SSE y Telemetría (`tunnel.py` + `/metrics`)
1. El cliente consume `https://api.nubecita.surus.lat/endpoints/{id}/v1/chat/completions` con su API Key.
2. `app.py` verifica ownership/saldo, obtiene `local_port = await tunnel_manager.ensure_forward(node_id, host_api_port)` y hace streaming SSE directo al `:8080` del guest.
3. `agent` reporta en `/agent/heartbeat` temperatura, VRAM usada, `P0` state y `util_pct` (vía NVML/sysfs en host o `/v1/metrics` del guest), alimentando `GET /metrics` (`Prometheus`) y la UI.

### Fase E — Migración Stateless ante `owner_active=true`
Como el guest no tiene disco writable ni estado persistente:
1. Al activarse `owner_active=true` en el nodo compartido, el control plane selecciona otro nodo elegible y encola un re-spawn paralelo.
2. Apenas el nuevo nodo responde `200 OK` en `/v1/models`, `app.py` actualiza atómicamente `(node_id, host_api_port)` del endpoint y libera la GPU del nodo anterior.

---

## 5. Matriz de Hardware y Motores Soportados

| Acelerador | Arch / CC | Motor v1 (`runtime="auto"`) | Overhead Host (CPU / RAM / OS Disk) | Estado en `llm.asm` / Stack |
|------------|-----------|-----------------------------|-------------------------------------|-----------------------------|
| NVIDIA Ampere (RTX 3090, A10, GA10x) | `ampere` / `8.6` | `llm-asm-uefi` (si familia/GGUF compat.) | 2 vCPU / 1.5 GB / 0 GB | Verificado bare-metal UEFI |
| NVIDIA Ada (RTX 4090, L40S) | `ada` / `8.9` | `vllm-container` (v1) -> `llm-asm-uefi` (cuando complete `nvidia_ad10x/`) | 4 vCPU / 8 GB / 20 GB (luego 2/1.5/0) | `nvidia_ad10x` listo en Linux NVRM; pendiente EFI |
| NVIDIA Hopper / Blackwell | `hopper`/`blackwell` (`9.0`/`12.0`) | `vllm-container` / `sglang-container` | 4 vCPU / 8 GB / 20 GB | Declarado por regla `min_cc` |
| AMD RDNA3 / CDNA3 | `rdna3`/`cdna3` (`gfx1100`/`gfx942`) | `rocm-vllm-container` (futuro `amd-uefi`) | 4 vCPU / 8 GB / 20 GB | Pluggable vía `AcceleratorSpec(vendor="amd")` |
| Intel Arc / CPU AVX2 | `xe` / `x86_64` | `llamacpp-microvm` | 2-4 vCPU / 4 GB / 2 GB | Fallback universal CPU/iGPU |

---

## 6. Seguridad, Aislamiento y Límites

1. **VFIO Reset & IOMMU**: Exigir grupo IOMMU aislado + FLR (Function Level Reset) limpio antes de reasignar GPU entre tenants.
2. **Red restringida**: El guest bare-metal corre detrás de `user,restrict=on` (sin salida a internet ni LAN); los pesos se descargan y verifican por SHA-256 en el host, jamás dentro del EFI no confiable.
3. **Verificación de artefactos**: `BOOTX64.EFI` pineado por SHA-256 en el control plane; `.gguf` validado por cabecera mágica (`GGUF`) + tamaño + hash antes de exponerlo por `EFI_BLOCK_IO_PROTOCOL`.
4. **Aislamiento de API**: Cada endpoint recibe un `endpoint_id` + token Bearer revocable; nunca se expone el puerto del agente ni el túnel raw.

---

## 7. Roadmap de Implementación (PRs Incrementales)

- **PR-19A (Este PR — Plan + Contratos)**: RFC-019, spec UX/UI, `runtimes/contracts.py` + `test_issue_19_contracts.py` en CI.
- **PR-19B (Resolver HF/ModelScope + Cache GGUF)**: `runtimes/resolver.py` + `GET /models/resolve` + descarga verificada en `agent/nubecita_agent.py` con eventos de progreso.
- **PR-19C (Boot UEFI Bare-Metal en `QemuRuntime` + `ProxmoxDriver` / `IncusDriver`)**: soporte `ComputeLaunchSpec(boot_mode="uefi-baremetal")` en drivers, `esp.img`, `vfio-pci`, `e1000` + `restrict=on`.
- **PR-19D (Gateway OpenAI SSE + Migración Stateless + Billing)**: `/endpoints`, `/endpoints/{id}/v1/*` vía `tunnel.py`, tarifas diferenciadas, migración rápida por `owner_active`.
- **PR-19E (UI/UX en `web-react`)**: modo `"Endpoint LLM (Instantáneo)"` en `ResourceLaunchWizard.tsx`, barra de 4 fases, playground SSE y telemetría en vivo.
