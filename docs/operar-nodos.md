# Cómo sumar un nodo Proxmox dedicado

Este documento explica cómo un admin agrega un nodo Proxmox a nubecita.

## Requisitos previos

1. Acceso SSH root al nodo Proxmox.
2. Acceso admin a la API de nubecita.
3. Token API de Proxmox con permisos sobre VMs/CTs.

## Pasos

### 1. Crear el token API en Proxmox

En el nodo Proxmox:

```bash
# Crear usuario si no existe
pveum user add cloud-api@pam
# Crear token
pveum user token add cloud-api@pam nubecita --privsep 0
```

Guardar el token (formato COMPLETO: `cloud-api@pam!nubecita=<uuid>`).

### 2. Configurar el token en nubecita

En el servidor de nubecita, agregar la variable de entorno:

```bash
# El nombre DEBE empezar con PVE_TOKEN__ (patrón obligatorio)
export PVE_TOKEN__pve2="cloud-api@pam!nubecita=<uuid>"
```

El nombre `PVE_TOKEN__pve2` debe coincidir EXACTAMENTE con `token_ref` del paso siguiente.

**IMPORTANTE (W4.3 B1):**
- El valor de la variable debe ser el token COMPLETO: `user@realm!tokenid=uuid`
- El nombre de la variable debe seguir el patrón `PVE_TOKEN__<suffix>` o `HARVESTER_TOKEN__<suffix>`
- Otros nombres de variable NO están permitidos (evita exfiltración de secretos)

### 3. Obtener el nombre del nodo en PVE

Si el host PVE es standalone (no cluster), el nombre del nodo en PVE puede ser diferente a "proxmox".
Para verificar:

```bash
# En el host PVE:
pvecm nodes  # Si es cluster
# o ver el nombre en la UI de PVE, o:
cat /etc/pve/corosync.conf | grep nodeid  # El nombre está asociado al nodeid
```

Si hay UN solo nodo, nubecita lo autodescubre. Si hay múltiples nodos en el cluster,
hay que especificar `pve_node` en el alta.

### 4. Registrar el nodo

```bash
curl -X POST https://nubecita.example/admin/nodes \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "id": "pve-2",
    "kind": "pve",
    "endpoint": "https://pve2.example:8006",
    "token_ref": "PVE_TOKEN__pve2",
    "pve_node": "myhost",
    "capacity_cpu": 32,
    "capacity_ram_mb": 65536,
    "capacity_disk_gb": 500,
    "gpus": 2,
    "net_bridge": "vmbr0",
    "net_gw": "10.21.1.1",
    "net_prefix": "10.21.1"
  }'
```

**Campos importantes:**
- `token_ref`: referencia a la variable de entorno (ej: `PVE_TOKEN__pve2`)
- `pve_node`: nombre del nodo en PVE (si vacío, se autodescubre con GET /nodes)

Si el probe es exitoso, el nodo queda `online`. Si falla, queda `offline` con
el motivo en el campo `health`.

### 5. Verificar

```bash
curl https://nubecita.example/admin/nodes \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

El nodo debe aparecer con `status: "online"`.

### 6. (Opcional) Poner en drain

Para que el nodo no reciba VMs nuevas pero siga operando las existentes:

```bash
curl -X PUT https://nubecita.example/admin/nodes/pve-2 \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"status": "drain"}'
```

## Notas

- El token NO se guarda en la DB; solo la referencia (`token_ref`).
- Cada nodo usa SU PROPIO token (definido en `token_ref`).
- `pve_node` define el nombre del nodo en PVE para los paths `/nodes/{node}/...`.
- El scheduler elige el nodo automáticamente según capacidad y ocupación.
- El usuario nunca elige nodo; solo pide recursos (CPU/RAM/disco/GPU).
- Si el heartbeat falla 3 veces seguidas, el nodo pasa a `offline` automáticamente.
- Cuando un nodo está offline, sus VMs siguen corriendo pero no se crean nuevas ahí.

## Límites

- Máximo 200 VMs por nodo (rango de vmids 6100-6299).
- La IP se deriva del vmid: `{net_prefix}.{vmid - 6100 + 2}`.
- El rango de vmid no puede exceder la /24 (máx 253 hosts).

## Troubleshooting

### "nodo X: variable Y no definida o vacía"
La variable de entorno `token_ref` no está configurada en el servidor de nubecita.
Verificar con `echo $PVE_TOKEN__xxx` y reiniciar el servicio si se agregó después.

### "nodo X: falta token_ref"
El nodo no es `pve-1` y no tiene `token_ref` configurado. Solo `pve-1` puede usar
los tokens globales por compatibilidad.

### "pve_node vacío y hay múltiples nodos en el cluster"
El probe detectó múltiples nodos en el cluster PVE. Hay que especificar `pve_node`
explícitamente en el alta con el nombre del nodo correcto.
