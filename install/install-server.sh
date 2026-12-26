#!/usr/bin/env bash
# Instalador de servidor Nubecita (Ubuntu/Debian) — sin dependencias BSL.
# Uso: curl -fsSL https://.../install-server.sh | sudo bash
set -euo pipefail

APP_DIR="${NUBECITA_APP_DIR:-/opt/nubecita}"
DATA_DIR="${NUBECITA_DATA_DIR:-/var/lib/nubecita}"
CONF_DIR="/etc/nubecita"
PORT="${NUBECITA_PORT:-8000}"
REPO_URL="${NUBECITA_REPO_URL:-https://github.com/surus-lat/nubecita.git}"
BRANCH="${NUBECITA_BRANCH:-main}"

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "Ejecutá este instalador como root (ej: sudo bash $0)" >&2
  exit 1
fi

echo "[1/5] Instalando dependencias base (python3, venv, git, openssh-client)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip git curl openssh-client ca-certificates

if ! command -v docker >/dev/null 2>&1; then
  echo "[!] Docker no encontrado. Instalando docker.io para servicios en contenedores..."
  apt-get install -y -qq docker.io || echo "[!] No se pudo instalar docker.io automáticamente; podés instalarlo luego."
fi

echo "[2/5] Preparando código en ${APP_DIR}..."
mkdir -p "$APP_DIR" "$DATA_DIR" "$CONF_DIR" /opt/sshgw
if [[ -d "${APP_DIR}/.git" ]]; then
  git -C "$APP_DIR" fetch --depth 1 origin "$BRANCH"
  git -C "$APP_DIR" checkout -q "$BRANCH"
  git -C "$APP_DIR" reset --hard "origin/${BRANCH}"
  git -C "$APP_DIR" submodule update --init --recursive
elif [[ -f "./app.py" && -f "./requirements.txt" ]]; then
  cp -a . "$APP_DIR/"
else
  git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
  git -C "$APP_DIR" submodule update --init --recursive
fi

echo "[3/5] Creando virtualenv e instalando requerimientos Python..."
python3 -m venv "${APP_DIR}/venv"
"${APP_DIR}/venv/bin/pip" install --quiet --upgrade pip
"${APP_DIR}/venv/bin/pip" install --quiet -r "${APP_DIR}/requirements.txt"

ENV_FILE="${CONF_DIR}/nubecita.env"
if [[ ! -f "$ENV_FILE" ]]; then
  ADMIN_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  cat >"$ENV_FILE" <<EOF
CLOUDAPI_DB=${DATA_DIR}/nubecita.db
CONTAINER_BACKEND=docker
ADMIN_SECRET=${ADMIN_SECRET}
CLOUD_DOMAIN=localhost:${PORT}
SSH_DOMAIN=localhost
EOF
  chmod 600 "$ENV_FILE"
  echo "[i] Secreto admin generado en ${ENV_FILE}"
fi

echo "[4/5] Configurando servicio systemd nubecita.service..."
cat >/etc/systemd/system/nubecita.service <<EOF
[Unit]
Description=Nubecita Cloud Control Plane
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
EnvironmentFile=${CONF_DIR}/nubecita.env
ExecStart=${APP_DIR}/venv/bin/uvicorn app:app --host 0.0.0.0 --port ${PORT}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now nubecita.service

echo "[5/5] Verificando /api/health..."
for _ in $(seq 1 20); do
  if curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
    echo "OK: Nubecita arriba en http://0.0.0.0:${PORT} (consola: /consola)"
    exit 0
  fi
  sleep 1
done

echo "[!] El servicio tardó en responder; revisá: journalctl -u nubecita -n 50" >&2
exit 1
