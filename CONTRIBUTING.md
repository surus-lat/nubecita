# Contribuir a nubecita

`nubecita` es software abierto (Apache-2.0) diseñado para transformar hardware ocioso y heterogéneo (workstations, PCs de aula, servidores institucionales Proxmox/Incus) en una nube autoservicio con federación verificable entre pares (universidades, laboratorios, centros de cómputo).

## Principios de contribución

1. **Tesis de producto (`docs/roadmap-distribuido.md`):** el usuario pide CPU, RAM, disco, GPU opcional y "interrumpible"; nunca elige nodo, OS ni backend.
2. **Sin dependencias BSL/propietarias en la base (regla LBoM):** no aceptamos dependencias core bajo BSL 1.1 (Nomad, Terraform, Vault, Omni), AGPLv3 (MinIO CE) ni licencias propietarias por GPU/socket. `ci/check.py` valida el LBoM en cada PR.
3. **Agente `stdlib-only`:** `agent/nubecita_agent.py` y `cli/nubecita.py` deben correr con Python estándar (3.10+) sin `pip install`.
4. **Invariantes formales y ratchets:**
   - Todo cambio de `resources.status` pasa por `lifecycle.py` (ratchet bloqueante en CI).
   - Ningún call-site `pve_*` nuevo fuera de `drivers/proxmox.py`.
   - Toda máquina de estados nueva se valida contra `formal/lean` y `formal/tla`.

## Flujo de desarrollo

```bash
# 1. Crear rama desde main
git checkout -b feat/mi-cambio

# 2. Correr suite completa de CI antes de abrir PR
python3 ci/check.py .
python3 scripts/generate_sbom.py --check
```

## Cómo sumar un driver de infraestructura

Implementá el `Protocol NodeDriver` (`drivers/base.py`), registrá el `kind` en `drivers/registry.py` y agregá tests unitarios + contrato `export_vm` (capacidad de salida probada). Ver `drivers/incus.py` como referencia.

## Gobernanza abierta

El roadmap y las decisiones de arquitectura viven en `ROADMAP.md` y `docs/`. Toda institución par (ej. UNRN, CITECCA u otras universidades) puede abrir issues, enviar PRs de drivers, plantillas o políticas de federación con revisión abierta en GitHub.
