# Nubecita Federation Tunnel Setup

Configuración de túneles SSH reversos para federación de instancias nubecita.

## Arquitectura

```
Servidor federado (ej: UNRN)      Servidor principal (nubecita.lat)
┌─────────────────────┐           ┌─────────────────────┐
│ nubecita :8000      │           │ nubecita            │
│         ▲           │           │         │           │
│         │           │    SSH    │         ▼           │
│ autossh ───────────────────────────▶ localhost:9001   │
│ (túnel reverso)     │           │ (proxy target)      │
└─────────────────────┘           └─────────────────────┘
```

## Setup

### 1. En el servidor principal (nubecita.lat)

```bash
sudo ./setup-proxy-user.sh
```

### 2. En cada servidor federado

```bash
sudo ./setup-tunnel.sh 9001  # usar puerto único por org
```

### 3. Configurar federation.json en nubecita.lat

```bash
sudo mkdir -p /etc/nubecita
sudo cat > /etc/nubecita/federation.json << JSON
{
  "unrn.edu.ar": "http://localhost:9001"
}
JSON
```

## Puertos asignados

| Org | Dominio email | Puerto | Estado |
|-----|---------------|--------|--------|
| UNRN | unrn.edu.ar | 9001 | pendiente |

## Troubleshooting

Ver logs del túnel:
```bash
journalctl -u nubecita-tunnel@9001 -f
```

Testear conectividad desde nubecita.lat:
```bash
curl http://localhost:9001/api/health
```

Ver conexiones activas:
```bash
ss -tlnp | grep 9001
```
