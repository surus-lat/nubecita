# Cómo sumar una máquina dedicada a nubecita

Este documento explica cómo agregar una computadora personal, workstation o servidor
al pool de nubecita para que ejecute VMs de usuarios.

## Requisitos

- Linux con KVM (o Windows con Hyper-V, o macOS con Lima)
- Conexión a internet (el agente se comunica hacia afuera, no necesita puertos abiertos)
- Python 3.8+

## Pasos

### 1. Generar un token de enrolamiento

Un administrador genera el token desde la API:

```bash
curl -X POST https://nubecita.example/admin/agent-tokens \
     -H "Authorization: Bearer $ADMIN_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"ttl_seconds": 3600}'
```

Esto devuelve un token de un solo uso que expira en 1 hora.

### 2. Enrolar la máquina

En la máquina que querés sumar, ejecutá:

```bash
# Descargar el agente (un solo archivo Python)
curl -O https://nubecita.example/agent/nubecita_agent.py
chmod +x nubecita_agent.py

# Enrolar (reemplazá el token)
./nubecita_agent.py enroll --server https://nubecita.example --token TU_TOKEN
```

Esto:
- Registra la máquina en nubecita
- Guarda la credencial en `~/.config/nubecita-agent/config.json` (permisos 0600)

### 3. Ejecutar el agente

```bash
./nubecita_agent.py run
```

O como servicio systemd:

```bash
sudo tee /etc/systemd/system/nubecita-agent.service << EOF
[Unit]
Description=nubecita agent
After=network.target

[Service]
Type=simple
User=$USER
ExecStart=/path/to/nubecita_agent.py run
Restart=always

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl enable --now nubecita-agent
```

## Listo

La máquina aparece automáticamente en el pool de nubecita.
Los usuarios pueden crear VMs sin saber en qué nodo corren.

## Notas

- El agente se comunica SOLO hacia afuera (no necesita puertos abiertos)
- Si la máquina desaparece, sus VMs quedan intactas (no se migran ni se borran)
- El token de enrolamiento es de un solo uso
