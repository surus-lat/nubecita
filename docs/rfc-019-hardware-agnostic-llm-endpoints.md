# RFC-019: Arquitectura Hardware-Agnóstica para Endpoints LLM Bare-Metal y Contenerizados (`Refs #19`)

**Estado:** Propuesta / Plan de Implementación (Branch `feat/issue-19-baremetal-llm-plan`, recalibrado con field test A5000 2026-12-05)  
**Issue:** `surus-lat/nubecita#19`  
**Objetivo:** Permitir que un usuario levante un endpoint OpenAI-compatible en `nubecita` a partir de un ID de **Hugging Face** o **ModelScope**, usando runtimes bare-metal Zero-Linux (`llm.asm` u otros) únicamente cuando el hardware, firmware exacto y tamaño de artefacto alcanzan tier verificado de inferencia (`T1`), y degradando empíricamente a runtimes estándar (`vLLM`, `llama.cpp`) en el mismo nodo cuando solo existe tier `T0` (consola/red).

---

## 0. Calibración Empírica de Campo (Proxmox VE + NVIDIA RTX A5000 GA102, 2026-12-05)

Antes de implementar código de producción, se ejecutó un field test en hardware real (VM 9102 sobre PVE con `RTX A5000` en VFIO passthrough, `Qwen3-0.6B-Q8_0`, ISO El Torito de 714 MB, GSP `610.43.02`):

| Capa | Resultado en A5000 real | Impacto en arquitectura |
|---|---|---|
| `M0` UEFI boot -> shell `m0>` en `COM1` (`serial0=socket`) | **PASS** | `serial0=socket` + comandos `selftest/gpu/net` pasan a ser superficie oficial de probe |
| TUI GOP `1280x800` + HUD | **PASS** | Disponible vía noVNC (`:8006`) para diagnóstico visual `T0` |
| Stack de red `e1000` (ARP/IPv4/ICMP/DHCP/TCP) | **PASS** (HTTP `:8080` sin listener porque no arranca el engine) | Confirmado `nic_model="e1000"` + DHCP/LAN |
| `VBIOS FWSEC-FRTS`, selftests `R610/GMMUv2/Radix3`, `GSP.DAT` (`CRC32=0DEF2D78`) | **PASS** | El motor valida hash/CRC32 estricto contra la versión GSP pineada |
| `M1` (`SEC2 BooterLoad -> GSP-RM`) | **FAIL** (`SEC2_MB0=000000008028E000`, `SEC2_CPUCTL=0000000000000020`) | GA10x bare-metal queda clasificado en **`T0` (no `T1`)**; inferencia degrada a `vllm-container` / `llamacpp-microvm` |
| Toolchain de build (`nasm`) | `2.16.03` falla en `loader.asm`; compila solo con **`nasm <= 2.15.05`** | Builder reproducible debe pinear `nasm <= 2.15.x` + `--extract-only` del `.run` NVIDIA |

---

## 1. Principios de Arquitectura

1. **Agnóstico al acelerador y al firmware (`AcceleratorSpec` + `FirmwareSpec`)**: Ningún módulo de control plane (`app.py`, `scheduler.py`) puede asumir NVIDIA/CUDA ni solo `compute_cap`. Todo nodo declara `(vendor, arch_family, model, compute_cap, vram_mb, pcie_addr)` y su `FirmwareSpec` (`gsp_version`, `vbios_era`, `blob_tag`, `blob_crc32`, `toolchain_pin`). En un mismo cluster conviven versiones GSP distintas (ej. `550.54.10`, `595.112.07`, `610.43.02`).
2. **Tiers de capacidad empíricos (`T0` vs `T1`)**:
   - **`T0`**: UEFI/consola serial + red `e1000` + selftests hardware (`M0`). Útil para bring-up y diagnóstico, **no** elegible para servir tráfico de inferencia.
   - **`T1`**: Inferencia completa + API OpenAI `:8080` verificada (`M1 + M2` o runtime Linux/contenedor).
   - Todo pedido de endpoint productivo exige `required_tier="T1"`. Si un motor bare-metal solo alcanza `T0` en esa tarjeta/firmware, `RuntimePlanner` hace fallback automático y auditable a `vllm-container` o `llamacpp-microvm`.
3. **Agnóstico al origen y entrega de pesos (`ModelSourceAdapter` + `WeightDeliveryStrategy`)**:
   - Modelos pequeños (`<= ~1 GB`): **`embedded-iso-block`** (ISO El Torito con `.asmbin` + GSP) o arranque `-kernel elf -initrd asmbin` (~85 ms) — ambos validados para VM de 0 GB de disco.
   - Modelos grandes (`>4 GiB`) vía `EFI_BLOCK_IO_PROTOCOL` o `nbd-http-stream`: quedan explícitamente marcados como **hito no verificado en hardware real (`milestone_unverified`)** y requieren spike dedicado antes de habilitarse en producción.
4. **Agnóstico al hipervisor (`ComputeLaunchSpec` + `ProbeSpec`)**: El planner emite un contrato neutro; `ProxmoxDriver`, `AgentDriver` e `IncusDriver` lo traducen manejando sus pitfalls nativos.
5. **Stateless + Dueño-primero**: Al no existir disco writable del tenant, ante `owner_active=true` en nodos compartidos se re-instancia en otro nodo elegible y se actualiza el target del túnel.

---

## 2. Arquitectura en 5 Capas

```
Usuario (UI / CLI / API)
   │  POST /endpoints { model_id: "hf:Qwen/Qwen3-0.6B-GGUF", quant: "Q8_0", runtime: "auto" }
   ▼
[Capa 1] ModelSourceAdapter + ModelArtifactResolver
   │  Resuelve HF / ModelScope / OCI -> ModelManifest (family, format, size_bytes, sha256, min_vram_mb)
   ▼
[Capa 2] RuntimePlanner + EngineRegistry (T0 vs T1) + Scheduler
   │  Cruza ModelManifest x EngineCapability (FirmwareRule + max_verified_model_mb) x NodeRuntimeView
   │  required_tier="T1" -> en GA10x actual degrada a vllm-container / llamacpp-microvm con razón explícita
   ▼
[Capa 3] JobQueue + WeightDeliveryStrategy
   │  <=1 GB bare-metal: embedded-iso-block (subida obligatoria a <storage>/template/iso/ en PVE)
   │  T1 Linux/Container: host-cache-block / oci-volume  |  >4 GiB BlockIO/NBD: [MILESTONE UNVERIFIED]
   ▼
[Capa 4] ComputeLaunchSpec -> NodeDriver (Proxmox / Agent QemuRuntime / Incus)
   │  PVE: 2-pass config (qm create + pvesh set), q35+ovmf, rombar=0, serial0=socket, e1000, ide2 boot
   │  Probe: serial0=socket (T0/baremetal) o HTTP /v1/models (T1)
   ▼
[Capa 5] EndpointGateway + TunnelManager (tunnel.py -> /endpoints/{id}/v1/*)
      Reenvía SSE streaming + expone acceso diagnóstico (noVNC / terminal serial) para T0
```

---

## 3. Contratos y Abstracciones (`runtimes/contracts.py`)

- `FirmwareSpec`: `gsp_version`, `vbios_era`, `blob_tag`, `blob_crc32`, `blob_sha256`, `toolchain_pin`.
- `AcceleratorSpec`: incluye `firmware: FirmwareSpec` junto a `vendor`, `arch_family`, `model`, `compute_cap`, `vram_mb`, `pcie_addr`.
- `AcceleratorRule`: permite filtrar por `gpu_models`, `gsp_versions`, `blob_crc32s` y declara `verified_tier: Literal["T0", "T1"]`.
- `EngineCapability`: agrega `max_verified_model_mb` (ej. `1024` MB para `embedded-iso-block`), `machine_type`, `pci_rombar`, `toolchain_pin` y `probe: ProbeSpec`.
- `ProbeSpec`: `kind="serial_socket" | "http" | "qmp"`, `target`, `serial_commands=("selftest", "gpu", "net")`.

---

## 4. Flujo Técnico y Pitfalls Reales de `NodeDriver` (Proxmox VE + QEMU)

### Pitfalls verificados en producción que `ProxmoxDriver` debe encapsular
1. **Directorio de ISOs en PVE:** Proxmox solo indexa imágenes en **`<storage>/template/iso/`** (no `<storage>/iso/`); subir a la ruta incorrecta provoca `qm set --ide2` con `exit 255`. `WeightDeliverySpec.pve_storage_subdir` codifica `"template/iso"`.
2. **Creación en dos pasadas:** El endpoint de creación de VM no expone `bios`, `hostpci0` ni `efidisk0` en una sola llamada -> `ProxmoxDriver` debe aplicar una segunda pasada vía `PUT /nodes/{node}/qemu/{vmid}/config` (`pvesh set`).
3. **Configuración VFIO bare-metal exacta:**
   - `machine: q35`, `bios: ovmf`, sin disco OS (`0 GB`).
   - `hostpci0: <bdf>,rombar=0,pcie=1` (`rombar=0` obligatorio porque `llm.asm` lee el VBIOS desde `BAR0`; es esperable ver `vfio-pci ... Enabling HDA controller` en el journal del host).
   - `serial0: socket` para probe sin guest agent (`qm terminal <vmid>`).
   - `net0: e1000` (con MAC determinista si DHCP estático, o user-mode `restrict=on` cuando no requiera LAN).
   - `ide2: <storage>:iso/<nombre>.iso,media=cdrom` + `boot: order=ide2`.
4. **Builder reproducible (si el nodo o worker genera ISOs):**
   - Pinear **`nasm <= 2.15.05`** (en Debian 13 `2.16.03` falla `loader.asm` con `-Werror`).
   - Extraer `gsp_ga10x.bin` con `nvidia.run --extract-only` sin instalar driver en el host de build.

### Superficie de Probe (`serial0=socket`)
Para runtimes bare-metal sin Linux ni HTTP listener (`T0` o arranque temprano), el `NodeDriver` implementa `probe_serial()` enviando `selftest`, `gpu` y `net` al socket `serial0` y parseando el prompt `m0>` antes de declarar el recurso listo o diagnosticar fallas como `M1 ERR: BooterLoad failed`.

---

## 5. Matriz de Hardware y Estado Real

| Acelerador / Firmware | Tier verificado hoy | Motor elegido (`required_tier="T1"`) | Bring-up disponible (`required_tier="T0"`) |
|---|---|---|---|
| NVIDIA GA10x (`RTX A5000`, `GSP 610.43.02`) | **`T0`** (M0+TUI+e1000 OK; M1 falla) | Fallback automático a `vllm-container` / `llamacpp-microvm` | `llm-asm-uefi` (`<=1 GB` ISO, `rombar=0`, `serial0=socket`) |
| NVIDIA Ada (`RTX 4090 / L40S`, `SM89`) | **`T1` solo bajo Linux** | `vllm-container` / `llamacpp-microvm` | Pendiente driver `nvidia_ad10x/` |
| AMD RDNA3 / CDNA3 (`gfx1100`/`gfx942`) | **`T1` bajo Linux/ROCm** | `vllm-container` | — |
| Intel / CPU AVX2 | **`T1` bajo Linux/MicroVM** | `llamacpp-microvm` | — |

---

## 6. Roadmap de Implementación (PRs Incrementales)

- **PR-19A (Este PR — Plan + Contratos calibrados)**: RFC-019, UX spec, `runtimes/contracts.py` (`T0/T1`, `FirmwareSpec`, `ProbeSpec`) + `test_issue_19_contracts.py` en CI.
- **PR-19B (Resolver HF/ModelScope + Builder Reproducible)**: `runtimes/resolver.py`, `GET /models/resolve`, cache SHA-256 + builder `nasm 2.15.05` en contenedor aislado.
- **PR-19C (`ProxmoxDriver` / `QemuRuntime` Bare-Metal `T0` + Probe Serial)**: subida a `template/iso/`, configuración PVE en 2 pasadas (`q35`, `ovmf`, `rombar=0`, `serial0=socket`), y gateway diagnóstico.
- **PR-19D (Spike >4 GiB BlockIO/NBD + Activación `T1` por Firmware)**: validar streaming >4 GiB y activar regla `verified_tier="T1"` apenas upstream resuelva `M1/M2` en GA10x o AD10x.
- **PR-19E (UI/UX en `web-react`)**: pestaña `"AI endpoints"` en `ResourceLaunchWizard.tsx`, badge transparente `T0 -> Fallback` vs `T1`, progreso por fases y playground SSE.

---

## 7. Actualización Empírica 2026-12-08 (Cluster SURUS: KVM Bare-Metal CPU + NVRM ABI)

Ver detalle completo en `docs/cluster-field-tests-2026-12-08.md`.

- **`llm-asm-cpu-os` (`multiboot-baremetal`, `T1`)**: validado end-to-end en `proxmox.surus.lat` (EPYC 7352, KVM, **0 GB disco**, `Qwen3-0.6B Q8_0` `.asmbin`): boot en **149.52 ms**, prefill **338.53 tok/s**, decode **42.18 tok/s** (16 vCPU).
- **`llm-asm-linux-nvrm` (`linux-vm`, `T0`)**: separado y gateado por `FirmwareSpec.nvrm_abi` tras verificar en `cluster.surus.lat` (Driver `590.48.01`) que `00-engine/bin/llm-asm inspect/vram-plan` funciona sin deps dinámicas pero `asm-llm-gpu` (ioctls `/dev/nvidia*`) requiere ABI exacta.
- **Implementación agregada en este branch**: `runtimes/resolver.py`, `runtimes/launch_builder.py`, `runtimes/probe.py`, `ProxmoxDriver.provision_two_pass_qemu()` y `test_issue_19_runtimes.py`.


## 8. Extensión al Catálogo DL Completo y Pestaña de Despliegue Rápido (2026-12-08)

- `ModelManifest` y `EngineCapability` soportan `pipeline_tag`, `requires_mmproj`, `gated`, `min_gpus`, `shm_mb` y `api_endpoint`, junto con dos motores adicionales en `EngineRegistry`: `diffusers-container` (`text-to-image`) y `audio-onnx-container` (`automatic-speech-recognition`, `text-to-speech`, `image-to-text`, `feature-extraction`).
- `EngineCapability.compatible_accelerator()` agrega VRAM multi-GPU (`min_gpus=2|4|8`) para modelos `32-70B+` del catálogo DL (`Qwen4-35B-A3B`, `Amazon-FMR/Ergo`, `DeepSeek-V4.1-Flash`).
- `app.py` expone `GET /runtimes`, `GET /models/resolve`, `POST /endpoints`, `GET /endpoints` y `DELETE /endpoints/{ep_id}`. En `web/index.html` esta superficie se presenta como **Runtimes LLM**, separada de la pestaña **AI endpoints** que administra los endpoints OCI productivos.

## 9. Integración gpu-mux: `GpuHostLease` + `EndpointSlot` (2026-12-09, PR #20)

Fuente: `surus-lat/gpu-mux` como **git submodule** en `gpu-mux/` pineado en `bb6e18c` (MIT, stdlib
puro, `dependencies=[]`): el paquete se importa desde `gpu-mux/src` (path insertado en `app.py` y
`runtimes/mux_client.py`, con error explícito si el submódulo no está inicializado). Actualizar =
`git submodule update --remote gpu-mux` + commit del nuevo pin. `requirements.txt` y el SBOM
(`scripts/generate_sbom.py --check`) quedan limpios. Clonar con `git clone --recurse-submodules`;
`install/install-server.sh` ya corre `git submodule update --init` tras clonar/actualizar.

- **Planner de 3 etapas** (`BestFitLeasePlanner`): Stage 1 CPU-first (`<=2048 MiB`, solo `engine=auto`),
  Stage 2 reuse Best-Fit de un `GpuHostLease` `READY` no exclusivo con VRAM residual suficiente,
  Stage 3 `boot_lease` Best-Fit en GPU libre y Stage 3b evicción de leases idle sin slots
  (`idle_ttl_seconds=300`). Reserva de sistema: 768 MiB bare-metal / 1024 MiB userland.
- **Cuotas `SlotQuota`** alineadas a páginas GDDR6X de 2 MiB (`PAGE_SIZE_MB=2`): pesos + KV + scratch
  + guarda GMMU 4 MiB, con piso en `estimated_vram_mb`. El total siempre es múltiplo de 2 MiB.
- **Engine `gpumux-uefi`** (prioridad 95, bajo `llm-asm-uefi` 100): `BOOTX64_GPUMUX.EFI` Ring-0
  `GPUMUX_OS`, diskless (ESP FAT32 USB + OVMF 4M), entrega `http-put` de pesos post-boot vía
  `/admin/slots/<0..7>/weights` con `X-Expected-Sha256`, `max_slots=8`. Tier `T0` verificado en
  OVMF/QEMU TCG (Bearer + `/admin/status`, 12288 páginas de 2 MiB); bring-up físico RTX 3090 (M4) pendiente.
- **Persistencia**: tabla `gpu_leases` + columnas `placement_action`, `lease_id`, `slot_id`,
  `vram_quota_mb` en `llm_endpoints`. Al persistir se clampea `max_slots=min(lease.max_slots, eng.max_slots)`
  y `exclusive` si el engine es de un solo slot. `DELETE /endpoints/{id}` reclama el slot y marca
  `idle_since_epoch` cuando el lease queda sin slots. `GET /leases` expone el estado.
- **Cliente admin** (`runtimes/mux_client.py`): paths exactos Ring-0 (22 y 18 chars), `Host: <guest_ip>:8080`,
  `Authorization: Bearer <token>`, `X-Endpoint-Id` en data-plane. Probe serial nuevo:
  `parse_gpumux_serial_output` (extrae `bearer_token`/`http_host` de `NET: Bearer ...` / `NET: http://...`).
- **Launch builders**: `build_pve_two_pass_spec` soporta `mapping_ids` → `hostpci0..K` y ESP diskless
  (`scsi0` ro); `build_qemu_kvm_cmd` suma `esp_img_path`/`ovmf_vars_path`/`hostfwd_port`
  (`qemu-xhci` + `usb-storage` + `e1000`), patrón espejado de `gpu-mux` `boot_gpumux.py`.

Tests: `TestGpuMuxIntegration` en `test_issue_19_runtimes.py` (Stage 1/2/3, probe, launch builder,
wire contract del cliente admin, API boot→reuse→`/leases`→reclaim). Regresión `test_issue_19_contracts.py`
intacta.

## 10. Convivencia con los AI endpoints administrados (actualización 2026-12-26)

`main` incorporó después del plan original los **AI endpoints administrados**: imágenes OCI
(motor + modelo), manifiesto validado, VM QEMU, proxy OpenAI (`/ai/v1`), API keys, cuotas,
facturación, autostop y warm pool. Este PR actualiza su rama contra `main` y conserva esa
superficie completa; no la reemplaza ni crea una segunda API pública con el mismo nombre.

| Superficie | Responsabilidad |
|---|---|
| **AI endpoints** (`/ai/endpoints`, `/ai/v1`) | Producto administrado para clientes: manifest OCI, ciclo de vida, proxy, auth, cuotas y warm pool. |
| **Runtimes LLM** (`/runtimes`, `/models/resolve`, `/endpoints`, `/leases`) | Plano de ejecución y diagnóstico de este RFC: selección empírica de runtime, fallback T0/T1, bare-metal y gpu-mux. |
| **`gpu-mux/`** | Submódulo de `surus-lat/gpu-mux`; aporta leases/slots sin vendorizar código en el superproyecto. |

En la consola, **AI endpoints** y **Runtimes LLM** son pestañas separadas y enlazadas entre sí:
el operador puede administrar el producto existente o inspeccionar/desplegar un runtime sin
mezclar contratos, tablas ni ciclos de facturación. La unificación de ejecución —por ejemplo,
que un AI endpoint administrado pueda elegir `runtime=gpumux` y heredar el mismo proxy y
billing— queda como incremento posterior; este PR sólo declara la convivencia y el contrato de
coexistencia, no ese puente como implementado.
