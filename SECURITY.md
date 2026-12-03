# Política de seguridad, SBOM y VEX

## Reporte de vulnerabilidades

No abras issues públicos para vulnerabilidades activas. Escribí a `security@surus.lat` indicando componente, pasos de reproducción e impacto estimado. Confirmamos recepción en <= 48 h hábiles.

## Modelo de confianza y superficie

- **Control plane (`app.py`):** tokens de usuario y credenciales de agente se almacenan únicamente como hashes SHA-256 (`token_hash`, `credential_hash`). Los enroll tokens son de un solo uso con CAS atómico (`used_at IS NULL`) y TTL acotado.
- **Agentes y gateway SSH:** canal exclusivamente saliente (`/agent/heartbeat`, `/agent/poll`, `WS /agent/tunnel`). Los agentes hostiles no pueden alterar `resources.status` directamente ni reportar VMIDs ajenos.
- **Federación (`drivers/federated.py`):** toda respuesta entre pares se firma criptográficamente y se verifica en ledger bilateral.

## Trazabilidad de cadena de suministro (CRA / NIS2)

Cada release genera automáticamente:
- **SBOM SPDX 2.3 JSON:** `python3 scripts/generate_sbom.py --out-dir dist --version <ver>`
- **OpenVEX JSON:** declaración de afectación de vulnerabilidades del artefacto empaquetado.
- **Gate LBoM en `ci/check.py`:** bloquea la entrada de componentes con licencias incompatibles.
