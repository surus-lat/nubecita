# Matriz Issue #15 — Informe ecosistema HCI/cloud abierto vs. nubecita

Referencia: [Issue #15](https://github.com/surus-lat/nubecita/issues/15) y informe *"Hiperconvergencia, Cloud y Neocloud Abiertas"*.

## Decisión de tesis
Se mantiene la tesis de [`docs/roadmap-distribuido.md`](roadmap-distribuido.md): producto de autoservicio sobre cómputo ocioso y heterogéneo (dedicado + compartido/interrumpible + federado). Las herramientas del informe entran como **backends opcionales** o capacidades del control plane, nunca convirtiendo a nubecita en una meta-distribución K8s+Ceph.

## Estado de cada ítem

| Ítem | Estado | Implementación en repo |
|---|---|---|
| Sacar Nomad (BSL 1.1) del empaquetado | Implementado | `containers.py` usa `DockerContainerDriver` (y `IncusContainerDriver`) Apache-2.0 por defecto |
| Preflight real en enrolamiento de agente | Implementado | `agent/nubecita_agent.py` (`run_preflight`: CPU, RAM, disco, KVM, GPU) |
| Canal saliente para nodos tras NAT/CGNAT | Implementado | `tunnel.py` + `WS /agent/tunnel` + `_ssh_target_for_vm` |
| `IncusDriver` (Incus 7.0 LTS, Apache-2.0) | Implementado | `drivers/incus.py` + `drivers/registry.py` + `IncusContainerDriver` |
| Burn-in / PCIe / compute capability de GPU | Implementado | `agent/nubecita_agent.py` (`_gpu_burn_and_caps`) + `scheduler.py` (`min_compute_cap`) |
| Telemetría real de GPU y detección ociosa | Implementado | Heartbeat `gpu_metrics` + `GET /metrics` (VictoriaMetrics/Prom) + `GET /admin/gpu-telemetry` |
| Reservas anticipadas (patrón Blazar) | Implementado | Tabla `reservations` + `POST/GET/DELETE /reservations` + reserva de capacidad en `_scheduler_candidates_async` |
| Plantillas de VM (`CUDA`, `vLLM`, `Jupyter`) | Implementado | `GET /templates` + `template` en `POST /vm` |
| Exportar VM (`tested exit capability`) | Implementado | `GET /vm/{vmid}/export` + `export_vm` en `ProxmoxDriver`, `IncusDriver`, `AgentDriver`, `FakeDriver` |
| Identidad federada CLI (Device Auth Flow) | Implementado | `POST /auth/device/code|authorize|token` + `cli/nubecita.py` (`login`, `vm`, `templates`, `reservations`) |
| SBOM (SPDX 2.3) + OpenVEX por release | Implementado | `scripts/generate_sbom.py` |
| Gate de licencias prohibidas (LBoM) en CI | Implementado | `ci/check.py` + `scripts/generate_sbom.py` |
| Gobernanza abierta fuera de SURUS/UNRN | Implementado | `CONTRIBUTING.md`, `ROADMAP.md`, `SECURITY.md` |
| CI con KVM anidado real | Pendiente infra | Requiere runner CI con `/dev/kvm` habilitado |
| Provider OpenTofu + backend SkyPilot/dstack | Roadmap próximo | API REST ya estable para construir provider externo |
| eduGAIN / SATOSA + mapeo VOs (EGI) | Roadmap próximo | Device Flow ya listo para acoplar issuer OIDC institucional |

## Nota de verificación comercial
Las cifras de mercado y benchmarks citados en el informe original (p. ej. tasas de salida de VMware atribuídas a CloudBolt 2026 o benchmarks de terceros) figuran como **NO VERIFICADOS** hasta contrastar contra su fuente primaria antes de incluirse en material comercial.
