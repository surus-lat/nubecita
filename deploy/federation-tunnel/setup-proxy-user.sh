#!/bin/bash
# Setup del usuario que recibe los túneles en nubecita.lat
# Ejecutar como root en el servidor principal
set -e

PROXY_USER="nubecita-proxy"

echo "=== Setup usuario proxy en nubecita.lat ==="

# 1. Crear usuario restringido
if ! id "$PROXY_USER" &>/dev/null; then
    echo "[1/3] Creando usuario $PROXY_USER..."
    useradd -r -m -s /usr/sbin/nologin "$PROXY_USER"
else
    echo "[1/3] Usuario $PROXY_USER ya existe"
fi

# 2. Configurar SSH
SSH_DIR="/home/$PROXY_USER/.ssh"
AUTH_KEYS="$SSH_DIR/authorized_keys"
echo "[2/3] Configurando SSH..."
mkdir -p "$SSH_DIR"
touch "$AUTH_KEYS"
chown -R "$PROXY_USER:$PROXY_USER" "$SSH_DIR"
chmod 700 "$SSH_DIR"
chmod 600 "$AUTH_KEYS"

# 3. Instrucciones
echo ""
echo "=== SIGUIENTE PASO ==="
echo "Agregar las claves públicas de los servidores federados a:"
echo "  $AUTH_KEYS"
echo ""
echo "Formato recomendado (restringir a solo port forwarding):"
echo "  restrict,port-forwarding,permitopen=\"localhost:*\" ssh-ed25519 AAAA... nubecita-tunnel@unrn"
echo ""
echo "Verificar que /etc/ssh/sshd_config tenga:"
echo "  GatewayPorts no"
echo "  AllowTcpForwarding yes"
