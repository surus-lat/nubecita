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

Guardar el token (formato: `cloud-api@pam!nubecita=<uuid>`).

### 2. Configurar el token en nubecita

En el servidor de nubecita, agregar la variable de entorno:

```bash
export PVE_TOKEN__pve2="cloud-api@pam!nubecita=<uuid>"
```

El nombre `PVE_TOKEN__pve2` debe coincidir con `token_ref` del paso siguiente.

### 3. Registrar el nodo

```bash
curl -X POST https://nubecita.example/admin/nodes \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "id": "pve-2",
    "kind": "pve",
    "endpoint": "https://pve2.example:8006",
    "token_ref": "PVE_TOKEN__pve2",
    "capacity_cpu": 32,
    "capacity_ram_mb": 65536,
    "capacity_disk_gb": 500,
    "gpus": 2,
    "net_bridge": "vmbr0",
    "net_gw": "10.21.1.1",
    "net_prefix": "10.21.1"
  }'
```

Si el probe es exitoso, el nodo queda `online`. Si falla, queda `offline` con
el motivo en el campo `health`.

### 4. Verificar

```bash
curl https://nubecita.example/admin/nodes \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

El nodo debe aparecer con `status: "online"`.

### 5. (Opcional) Poner en drain

Para que el nodo no reciba VMs nuevas pero siga operando las existentes:

```bash
curl -X PUT https://nubecita.example/admin/nodes/pve-2 \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"status": "drain"}'
```

## Notas

- El token NO se guarda en la DB; solo la referencia (`token_ref`).
- El scheduler elige el nodo automáticamente según capacidad y ocupación.
- El usuario nunca elige nodo; solo pide recursos (CPU/RAM/disco/GPU).
- Si el heartbeat falla 3 veces seguidas, el nodo pasa a `offline` automáticamente.
- Cuando un nodo está offline, sus VMs siguen corriendo pero no se crean nuevas ahí.

## Límites

- Máximo 200 VMs por nodo (rango de vmids 6100-6299).
- La IP se deriva del vmid: `{net_prefix}.{vmid - 6100 + 2}`.
- El rango de vmid no puede exceder la /24 (máx 253 hosts).
