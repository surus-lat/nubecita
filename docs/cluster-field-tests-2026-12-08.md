# Field Test Bare-Metal LLM en Cluster SURUS (`llm.asm`, 2026-12-08)

Pruebas reales ejecutadas sobre `proxmox.surus.lat` (AMD EPYC 7352 24-Core, KVM) y `cluster.surus.lat` (VM 100, 4x RTX 3090 Driver `590.48.01`) usando `https://github.com/alesha-pro/llm.asm` como referencia para `nubecita` (`Refs #19`, PR #20).

---

## 1. Resumen de Resultados

| Target `llm.asm` | Entorno | Resultado | Tier observado | Hallazgo clave para `nubecita` |
|---|---|---|---|---|
| `02-baremetal-os` (`asm-llm-os.elf`, 62 KB) | `proxmox.surus.lat` KVM (`-enable-kvm -cpu host -m 2G`, **0 GB disco**) | **PASS (Inferencia completa)** | **`T1`** | Cold boot **147.57–149.52 ms**; Qwen3-0.6B Q8_0 (`614 MiB`) **338.53 tok/s** prefill, **42.18 tok/s** decode en 16 vCPU |
| `00-engine/baremetal` (`BOOTX64_QWEN35.EFI`) | `sandbox` (`ubuntu:22.04`, `nasm 2.15.05`) | **Build PASS** (`q35_bm.bin` requiere `MODEL` `.asmbin`) | **`T0`** | Confirmado pin `nasm<=2.15.05`; mantiene `llm-asm-uefi` en `T0` |
| `00-engine/bin/llm-asm` (`inspect` / `vram-plan`) | `cluster.surus.lat` (4x RTX 3090, `590.48.01`) | **PASS (0 deps dinámicas)** | **`T0`** | `Qwen3-0.6B-Q8_0.gguf`: `610M`, `fits_fp16=1`, `required_fp16_bytes=1640128512` |
| `00-engine/bin/asm-llm-gpu --gpu 3` (ioctls `/dev/nvidia*`) | `cluster.surus.lat` (Driver `590.48.01`, ~511 MiB RAM libre) | **FAIL / Colgó userspace VM100** | **Bloqueado por ABI** | ioctls crudos NVRM requieren ABI exacta; `590.48.01` incompatible -> `FirmwareSpec.nvrm_abi` |

---

## 2. Mediciones Reales en KVM Bare-Metal (`proxmox.surus.lat`)

Artefactos:
- Kernel: `02-baremetal-os` compilado con `make os FAST_Q8=1` en `ubuntu:22.04` (`nasm 2.15.05`), `62 KB` (`build/asm-llm-os.elf`).
- Pesos: `Qwen/Qwen3-0.6B` (`rev=c1899de289a04d12100db370d81485cdf75e47ca`) exportado a `models/qwen3-0.6b-q8_0.asmbin` (`643,469,504` bytes, SHA-256 `14dc92c18dfd4182be6627558f716b9e7c5ebf9bc657b0ff700304e5a6502796`).
- Disco: **0 GB** (kernel + initrd cargados directo en RAM vía `-kernel` / `-initrd`).

### Corrida A — 8 vCPUs (`-smp 8 -m 2G`)
```text
CPU   : AMD EPYC 7352 24-Core Processor (AVX2+FMA, TSC 2304 MHz)
SMP   : 8/8 x86-64 cores online (APIC INIT-SIPI-SIPI, lock-free)
RAM   : 2047 MiB | Arena: 3 MiB | Boot: 147.57 ms
Model : Qwen3-0.6B Q8_0 (614 MiB @ 0x00448000, 28L, ctx=2048)
Prompt: What is 2+2? -> 2 + 2 = 4.
[asm-llm-os] prefill: 19 tok in 104.74 ms (181.40 tok/s)
[asm-llm-os] decode : 8 tok in 175.05 ms (39.99 tok/s, cores=8) ctx=29/2048
[asm-llm-os] boot   : ready 147.57 ms | boot->1st-tok 275.69 ms
```

### Corrida B — 16 vCPUs (`-smp 16 -m 2G`)
```text
SMP   : 16/16 x86-64 cores online (APIC INIT-SIPI-SIPI, lock-free)
RAM   : 2047 MiB | Arena: 3 MiB | Boot: 149.52 ms
[asm-llm-os] prefill: 24 tok in 70.90 ms (338.53 tok/s)
[asm-llm-os] decode : 30 tok in 711.20 ms (42.18 tok/s, cores=16) ctx=54/2048
[asm-llm-os] boot   : ready 149.52 ms | boot->1st-tok 251.46 ms
```

---

## 3. Traducción directa a `nubecita`

1. **`llm-asm-cpu-os` (`T1`, `multiboot-baremetal`)**: registrado en `runtimes/contracts.py` con `0 GB` disco, formato `.asmbin`, `toolchain_pin="nasm==2.15.05"`, y probe serial `asm-llm>`.
2. **`llm-asm-linux-nvrm` (`T0`, `linux-vm`)**: separado de `llm-asm-uefi` y gateado por `FirmwareSpec.nvrm_abi` para evitar ejecutar binarios con ioctls `/dev/nvidia*` sobre drivers incompatibles (ej. `590.48.01`).
3. **Módulos implementados**: `runtimes/resolver.py` (HF/ModelScope stdlib), `runtimes/launch_builder.py` (PVE 2 pasadas + QEMU/KVM CLI), `runtimes/probe.py` (`m0>` + `asm-llm>`), y `ProxmoxDriver.provision_two_pass_qemu()`.
