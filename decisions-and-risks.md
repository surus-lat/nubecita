
## W5.1 — Cliente → Nodo Agent E2E

### Problema
El camino del cliente hacia un nodo agent NO funcionaba:
1. El provisioning llamaba `create_lxc()` que AgentDriver no tiene
2. El agente reportaba `ssh_reach = {"host": "127.0.0.1"}` fijo
3. No existía `_ssh_target_for_vm()` para resolver destinos SSH en agentes

### Decisiones

**D-5.1.1: Dispatch por capacidad del driver**
- El provisioning detecta `drv.kind == "agent"` y usa `create_vm(spec)` para agentes
- El path Proxmox sigue usando `create_lxc(data)` byte-idéntico al código pre-W5.1
- No hay `if kind == 'agent'` desparramado; la lógica está en un solo lugar

**D-5.1.2: IP de salida real del agente**
- El agente detecta su IP de salida con el truco del socket UDP connect (no envía nada)
- Soporta `--advertise-host` para override en entornos con NAT complejos
- El server rechaza loopback explícitamente (127.0.0.1, localhost)

**D-5.1.3: `_ssh_target_for_vm(vmid)`**
- Nueva función que resuelve destino SSH para cualquier VM
- Nodos agent: lee `ssh_reach` del último heartbeat
- Nodos PVE: IP derivada del vmid (como antes)

**D-5.1.4: `_require_supported_node()` en vez de `_require_pve_row()`**
- Nueva función que permite nodos PVE y agent
- Otros backends (harvester) siguen bloqueados hasta su e2e

### Riesgos

**R-5.1.1: Agente con IP incorrecta** (BAJO)
- Mitigación: el server rechaza loopback; el agente puede usar --advertise-host
- Si la IP es incorrecta, SSH falla pero la VM sigue corriendo

**R-5.1.2: Heartbeat viejo** (BAJO)
- Si el heartbeat tiene >120s, `_ssh_target_for_vm` devuelve `None`
- El gateway SSH falla con error claro, no con timeout

### Mutantes verificados
1. `provisioning agente usa create_lxc`: MATADO por test_w51
2. `_ssh_target_for_vm ignora heartbeat`: MATADO por test_w51
3. `delete en agente no llega al runtime`: MATADO por test_w51
4. `heartbeat escribe resources.status`: MATADO por test_w5 (ratchet)
