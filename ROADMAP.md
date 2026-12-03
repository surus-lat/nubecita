# Roadmap de nubecita

Ver la especificación de tesis y fases fundacionales en [`docs/roadmap-distribuido.md`](docs/roadmap-distribuido.md).

## Estado actual por capa

### Fundaciones y operación multi-nodo (`F0`–`F4`)
- **Scheduler puro + cola durable (`scheduler.py`, `jobqueue.py`):** ✅ implementado y verificado con Lean/TLA+.
- **Drivers desacoplados (`drivers/`):**
  - `ProxmoxDriver` (`kind=pve`): ✅ producción.
  - `AgentDriver` (`kind=agent`): ✅ Linux KVM/QEMU + `preflight` (CPU/RAM/disco/GPU burn-in/PCIe) + `reverse_tunnel` WebSocket.
  - `IncusDriver` (`kind=incus`): ✅ Incus 7.0 LTS (Apache-2.0, multi-tenancy por `project`, VMs + OCI + export).
  - `FederatedDriver` (`kind=federated`): ✅ federación con ledger firmado e interrumpibles.
- **Contenedores Apache-2.0 (`containers.py`):** ✅ `DockerContainerDriver` por defecto + `IncusContainerDriver` + `NomadContainerDriver` solo opt-in legacy.

### Capacidades de plataforma y cumplimiento (Issue #15)
- **Identidad federada CLI:** ✅ OIDC Device Authorization Flow (`POST /auth/device/code|authorize|token`) + `cli/nubecita.py login`.
- **Reservas anticipadas (patrón Blazar):** ✅ `POST/GET/DELETE /reservations` integradas con la capacidad disponible del scheduler.
- **Observabilidad día cero:** ✅ telemetría GPU en heartbeat + `GET /metrics` (formato Prometheus/VictoriaMetrics) + `GET /admin/gpu-telemetry` (detección de GPUs ociosas `<10%`).
- **Plantillas de VM:** ✅ catálogo `GET /templates` (`ubuntu-24.04`, `nvidia-cuda-12.4`, `vllm-inference`, `jupyterlab-gpu`).
- **Salida verificada (SCS tested exit):** ✅ `GET /vm/{vmid}/export` en drivers operativos.
- **Supply chain:** ✅ SBOM SPDX 2.3 + OpenVEX (`scripts/generate_sbom.py`) + gate de licencias prohibidas en `ci/check.py`.

### Próximos hitos
- Agente nativo Windows (Hyper-V) y macOS (Lima) en paridad con KVM.
- CI con KVM anidado real (OSISM / CHI-in-a-Box) para e2e QEMU.
- Provider OpenTofu sobre la API REST e integración SkyPilot / dstack.
- Mapeo de organizaciones virtuales federadas (patrón EGI) a cuotas locales y proxy eduGAIN/SATOSA.
