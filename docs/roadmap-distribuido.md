# nubecita — roadmap ajustado (2026-12-02)

## Principio rector
El usuario pide CPU/RAM/disco/GPU (opcional) y recibe una máquina Linux con SSH. Nunca elige nodo, OS, backend ni institución.
Única perilla extra: "interrumpible" (más barato, más capacidad).
Cada fase se mide contra eso: si agrega una decisión al usuario, está mal.

Consecuencias de diseño:
- Producto = VM Linux idéntica en cualquier host (PVE, Harvester, agente Linux/Windows/macOS). HTCondor/batch NO es el centro; queda como opción futura.
- Scheduler automático = el corazón. Hard filters + score, sin input del usuario.
- Disco local al nodo de la VM (simple, sin red de storage). Si el nodo muere, la VM muere: se comunica en el SLA, no en la UX.
- No-interrumpible -> solo nodos dedicados. Interrumpible -> también compartidos y federados.

## F0 — Fundaciones invisibles (2–3 sem). Sin cambio de UX, todo en el repo actual
- S0.1 scheduler.py (PR 1, ARRANCADO):
  - reemplaza _pick_node;
  - hard filters: online, no drain, kind implementado, capacidad, GPU si se pide;
  - score: dedicado > compartido, propio > federado, menor ocupación;
  - caps/labels por nodo; tests puros.
  - Corrige need_gpu ignorado.
- S0.2 fix billing: el loop frena todo como lxc aunque sea qemu (app.py ~298).
- S0.3 drivers/: interfaz NodeDriver formal + PVEProvider completo (move-only, sin reescribir).
- S0.4 cola durable de provisioning: cierra el hueco de filas provisioning huérfanas si muere el proceso.

## F1 — Multi-nodo dedicado real (3–4 sem)
- 2º nodo (Harvester e2e según runbook, o 2º PVE) elegido automáticamente por el scheduler.
- IPAM por cliente (clients.subnet hoy sin uso).
- Gate: crear 20 VMs sin indicar nodo -> se reparten por capacidad; drain de un nodo -> las nuevas van al otro.

## F2 — Cualquier máquina dedicada se suma con un comando (6–8 sem)
- nubecita-agent (kind=agent): enroll token de un uso, solo saliente 443, heartbeat, pull de trabajo.
- El agente levanta la MISMA VM Linux en:
  - Linux: KVM/QEMU;
  - Windows: Hyper-V;
  - macOS: Lima/Virtualization.framework.
- Gateway SSH modo reverse para nodos detrás de NAT. El usuario no nota la diferencia.
- Gate: una workstation Windows y una Mac se suman en <5 min y reciben VMs del wizard sin que el usuario sepa.

## F3 — Tilde "interrumpible" (3–4 sem)
- Nodos compartidos-con-dueño (aulas, workstations en uso): idle/horario/dueño-primero; checkpoint o aviso + parada.
- Precio menor en créditos.
- Gate: VM interrumpible en una PC de aula se pausa cuando vuelve el dueño, sin intervención.

## F4 — Federación invisible (6–8 sem)
- Driver kind=federated: si no hay capacidad propia, el scheduler pide a una nubecita par con acuerdo.
- Acuerdo de peering + cuotas + ventanas + ledger bilateral firmado + acta mensual.
- Toggle admin "compartir X GPU-h de noche".
- Para el usuario: "lista", costo en créditos, badge discreto de origen.
- Gate: UNRN <-> CITECCA, VM creada en el par cuando la propia está llena.

Estimaciones = de diseño, no medidas.
