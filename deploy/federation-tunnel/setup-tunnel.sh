#!/bin/bash
# Setup script para túnel SSH reverso de nubecita
# Ejecutar como root en el servidor que tiene el deployment de nubecita (ej: UNRN)
set -e

TUNNEL_USER="nubecita-tunnel"
REMOTE_HOST="nubecita.lat"
LOCAL_PORT="${1:-9001}"

echo "=== Nubecita Tunnel Setup ==="
echo "Este servidor se conectará a $REMOTE_HOST"
echo "El backend local :8000 será accesible en $REMOTE_HOST:$LOCAL_PORT"
echo ""

# 1. Crear usuario dedicado
if ! id "$TUNNEL_USER" &>/dev/null; then
    echo "[1/5] Creando usuario $TUNNEL_USER..."
    useradd -r -m -s /bin/false "$TUNNEL_USER"
else
    echo "[1/5] Usuario $TUNNEL_USER ya existe"
fi

# 2. Generar SSH key si no existe
SSH_DIR="/home/$TUNNEL_USER/.ssh"
KEY_FILE="$SSH_DIR/id_ed25519"
if [ ! -f "$KEY_FILE" ]; then
    echo "[2/5] Generando SSH key..."
    mkdir -p "$SSH_DIR"
    ssh-keygen -t ed25519 -f "$KEY_FILE" -N "" -C "nubecita-tunnel@$(hostname)"
    chown -R "$TUNNEL_USER:$TUNNEL_USER" "$SSH_DIR"
    chmod 700 "$SSH_DIR"
    chmod 600 "$KEY_FILE"
else
    echo "[2/5] SSH key ya existe"
fi

# 3. Instalar autossh si no está
if ! command -v autossh &>/dev/null; then
    echo "[3/5] Instalando autossh..."
    apt-get update && apt-get install -y autossh
else
    echo "[3/5] autossh ya instalado"
fi

# 4. Copiar systemd unit
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
echo "[4/5] Instalando systemd service..."
cp "$SCRIPT_DIR/nubecita-tunnel@.service" /etc/systemd/system/
systemctl daemon-reload

# 5. Mostrar la clave pública
echo ""
echo "=== ACCIÓN REQUERIDA ==="
echo "Agregar esta clave pública en $REMOTE_HOST:/home/nubecita-proxy/.ssh/authorized_keys"
echo ""
cat "${KEY_FILE}.pub"
echo ""
echo "Luego ejecutar:"
echo "  systemctl enable --now nubecita-tunnel@$LOCAL_PORT"
echo ""
echo "Para verificar:"
echo "  systemctl status nubecita-tunnel@$LOCAL_PORT"
echo "  journalctl -u nubecita-tunnel@$LOCAL_PORT -f"
