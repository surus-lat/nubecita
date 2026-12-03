#!/usr/bin/env bash
# Instalador multiplataforma de nubecita-agent (Linux x86_64/arm64 y macOS).
# Uso:
#   curl -fsSL https://tu-nubecita/install-agent.sh | bash -s -- \
#     --server https://tu-nubecita --token TOKEN [--class dedicated|shared] [--schedule "19:00-08:00"]
set -euo pipefail

SERVER=""
TOKEN=""
NODE_CLASS="dedicated"
SCHEDULE=""
IDLE_SECONDS=""
RUNTIME="auto"
ADVERTISE_HOST=""
NO_SERVICE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --server) SERVER="$2"; shift 2 ;;
    --token) TOKEN="$2"; shift 2 ;;
    --class) NODE_CLASS="$2"; shift 2 ;;
    --schedule) SCHEDULE="$2"; shift 2 ;;
    --idle-seconds) IDLE_SECONDS="$2"; shift 2 ;;
    --runtime) RUNTIME="$2"; shift 2 ;;
    --advertise-host) ADVERTISE_HOST="$2"; shift 2 ;;
    --no-service) NO_SERVICE=1; shift ;;
    -h|--help)
      echo "Uso: $0 --server URL [--token TOKEN] [--class dedicated|shared] [--schedule HH:MM-HH:MM] [--idle-seconds N] [--runtime auto|qemu|lima|fake] [--no-service]"
      exit 0
      ;;
    *) echo "Argumento desconocido: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$SERVER" ]]; then
  echo "Falta --server URL (ej: https://nubecita.mi-uni.edu.ar)" >&2
  exit 2
fi
SERVER="${SERVER%/}"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Se requiere Python 3.10+ instalado en PATH." >&2
  exit 1
fi

OS="$(uname -s)"
if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
  LIB_DIR="/opt/nubecita-agent"
  BIN_DIR="/usr/local/bin"
else
  LIB_DIR="${HOME}/.local/share/nubecita-agent"
  BIN_DIR="${HOME}/.local/bin"
fi
mkdir -p "$LIB_DIR" "$BIN_DIR"

echo "[1/4] Descargando nubecita_agent.py desde ${SERVER}..."
curl -fsSL "${SERVER}/agent/nubecita_agent.py" -o "${LIB_DIR}/nubecita_agent.py"
chmod 755 "${LIB_DIR}/nubecita_agent.py"

cat >"${BIN_DIR}/nubecita-agent" <<EOF
#!/usr/bin/env bash
exec python3 "${LIB_DIR}/nubecita_agent.py" "\$@"
EOF
chmod 755 "${BIN_DIR}/nubecita-agent"

echo "[2/4] Ejecutando preflight del equipo..."
"${BIN_DIR}/nubecita-agent" preflight || true

if [[ -n "$TOKEN" ]]; then
  echo "[3/4] Enrolando máquina (${NODE_CLASS}) en ${SERVER}..."
  ENROLL_ARGS=(enroll --server "$SERVER" --token "$TOKEN" --class "$NODE_CLASS" --runtime "$RUNTIME")
  [[ -n "$SCHEDULE" ]] && ENROLL_ARGS+=(--schedule "$SCHEDULE")
  [[ -n "$IDLE_SECONDS" ]] && ENROLL_ARGS+=(--idle-seconds "$IDLE_SECONDS")
  [[ -n "$ADVERTISE_HOST" ]] && ENROLL_ARGS+=(--advertise-host "$ADVERTISE_HOST")
  "${BIN_DIR}/nubecita-agent" "${ENROLL_ARGS[@]}"
else
  echo "[3/4] Sin --token; omitiendo enroll (podés correr luego: ${BIN_DIR}/nubecita-agent enroll --server ${SERVER} --token ...)"
fi

if [[ "$NO_SERVICE" -eq 0 && -n "$TOKEN" ]]; then
  echo "[4/4] Configurando servicio en segundo plano (${OS})..."
  if [[ "$OS" == "Linux" ]] && command -v systemctl >/dev/null 2>&1; then
    if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
      cat >/etc/systemd/system/nubecita-agent.service <<EOF
[Unit]
Description=Nubecita Compute Agent
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=${BIN_DIR}/nubecita-agent run
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
      systemctl daemon-reload
      systemctl enable --now nubecita-agent.service
    else
      mkdir -p "${HOME}/.config/systemd/user"
      cat >"${HOME}/.config/systemd/user/nubecita-agent.service" <<EOF
[Unit]
Description=Nubecita Compute Agent
After=network-online.target

[Service]
Type=simple
ExecStart=${BIN_DIR}/nubecita-agent run
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF
      systemctl --user daemon-reload || true
      systemctl --user enable --now nubecita-agent.service || true
    fi
  elif [[ "$OS" == "Darwin" ]]; then
    PLIST="${HOME}/Library/LaunchAgents/lat.surus.nubecita-agent.plist"
    mkdir -p "${HOME}/Library/LaunchAgents"
    cat >"$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>lat.surus.nubecita-agent</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/env</string>
    <string>python3</string>
    <string>${LIB_DIR}/nubecita_agent.py</string>
    <string>run</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict>
</plist>
EOF
    launchctl unload "$PLIST" 2>/dev/null || true
    launchctl load "$PLIST"
  fi
fi

echo "Listo. CLI instalado en ${BIN_DIR}/nubecita-agent"
