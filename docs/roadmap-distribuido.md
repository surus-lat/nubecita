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
**Estado: hecho en rama (no deployado)**

- S0.1 scheduler.py: ✅ HECHO
  - reemplaza _pick_node;
  - hard filters: online, no drain, kind implementado, capacidad, GPU si se pide;
  - score: dedicado > compartido, propio > federado, menor ocupación;
  - caps/labels por nodo; tests puros.
  - Corrige need_gpu ignorado.
- S0.2 fix billing: ✅ HECHO — el loop detecta kind real (qemu/lxc) antes del stop (W1 A-13).
- S0.3 drivers/: ✅ HECHO — interfaz NodeDriver formal + ProxmoxDriver + FakeDriver (W2).
- S0.4 cola durable de provisioning: ✅ HECHO — tabla jobs con leases CAS, reconcile de huérfanos (W3).

## F1 — Multi-nodo dedicado real (3–4 sem)
**Estado: hecho en rama (no deployado)**

- Alta de nodos por admin: ✅ POST /admin/nodes con probe automático (W4).
- Heartbeat automático: ✅ loop que hace probe() de cada nodo, offline tras K fallos (W4).
- Drain: ✅ status='drain' excluye el nodo del scheduler sin tocar VMs existentes (W4).
- Red por nodo: ✅ columnas net_bridge, net_gw, net_prefix por nodo (W4).
- Cuota/crédito atómicos: ✅ BEGIN IMMEDIATE + check en la misma transacción (W4 A-4/A-5).
- Gate: scheduler reparte 20 VMs entre nodos; drain redirige; nodos llenos dan 409.

## F2 — Cualquier máquina dedicada se suma con un comando (6–8 sem)
**Estado: implementado en rama (W5)**

- nubecita-agent (kind=agent): ✅ HECHO
  - enroll token de un uso (CAS), TTL 1h por defecto;
  - canal solo saliente (heartbeat, poll, ack);
  - AgentDriver implementa NodeDriver.
- El agente levanta la MISMA VM Linux en:
  - Linux: KVM/QEMU ✅ implementado (`QemuRuntime`);
  - Windows: Hyper-V ❌ NO implementado (documentado en docs/agente-otros-os.md);
  - macOS: Lima ❌ NO implementado (documentado en docs/agente-otros-os.md).
- Gateway SSH:
  - modo direct ✅ (el agente reporta ssh_reach en heartbeat);
  - modo reverse (túnel saliente) ❌ NO implementado (diseñado, no implementado).
- Gate: una workstation Linux se suma en <5 min y recibe VMs del wizard sin que el usuario sepa.

## F3 — Tilde "interrumpible" (3–4 sem)
- Nodos compartidos-con-dueño (aulas, workstations en uso): idle/horario/dueño-primero; checkpoint o aviso + parada.
- Precio menor en créditos.
- Gate: VM interrumpible en una PC de aula se pausa cuando vuelve el dueño, sin intervención.

## F4 — Federación invisible (6–8 sem)
**Estado: implementado en rama (W7)**

- Driver kind=federated: si no hay capacidad propia, el scheduler pide a una nubecita par con acuerdo. ✅
- Acuerdo de peering + cuotas + ventanas + ledger bilateral firmado + acta mensual. ✅
- Toggle admin "compartir con <par>", con tope de CPU/RAM. ✅
- Para el usuario: "lista", costo en créditos, badge discreto de origen. ✅
- Gate: UNRN <-> CITECCA, VM creada en el par cuando la propia está llena. ✅ (e2e con FakeDriver)
- NO implementado: GPU en federación, datos/volúmenes, settlement en plata.

Estimaciones = de diseño, no medidas.
