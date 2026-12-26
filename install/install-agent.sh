#!/usr/bin/env bash
# Instalador multiplataforma de nubecita-agent (Linux x86_64/arm64 y macOS).
# Uso:
#   curl -fsSL https://tu-nubecita/install-agent.sh | bash -s -- \
#     --server https://tu-nubecita --token TOKEN [--class dedicated|shared] [--schedule "19:00-08:00"] [--bootstrap] [--gpu-passthrough|--gpu-passthrough-headless]
set -euo pipefail

SERVER=""
TOKEN=""
NODE_CLASS="dedicated"
SCHEDULE=""
IDLE_SECONDS=""
RUNTIME="auto"
ADVERTISE_HOST=""
NO_SERVICE=0
BOOTSTRAP=0
GPU_PASSTHROUGH=0
GPU_FORCE_ACTIVE_DISPLAY=0
GPU_OPTOUT=0
BASE_IMAGE_URL="https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img"
SUMS_URL="${BASE_IMAGE_URL%/*}/SHA256SUMS"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --server) SERVER="$2"; shift 2 ;;
    --token) TOKEN="$2"; shift 2 ;;
    --class) NODE_CLASS="$2"; shift 2 ;;
    --schedule) SCHEDULE="$2"; shift 2 ;;
    --idle-seconds) IDLE_SECONDS="$2"; shift 2 ;;
    --runtime) RUNTIME="$2"; shift 2 ;;
    --advertise-host) ADVERTISE_HOST="$2"; shift 2 ;;
    --bootstrap) BOOTSTRAP=1; shift ;;
    --gpu-passthrough) GPU_PASSTHROUGH=1; shift ;;
    --gpu-passthrough-headless) GPU_PASSTHROUGH=1; GPU_FORCE_ACTIVE_DISPLAY=1; shift ;;
    --no-gpu-passthrough) GPU_OPTOUT=1; shift ;;
    --base-image-url) BASE_IMAGE_URL="$2"; SUMS_URL="${BASE_IMAGE_URL%/*}/SHA256SUMS"; shift 2 ;;
    --no-service) NO_SERVICE=1; shift ;;
    -h|--help)
      echo "Uso: $0 --server URL [--token TOKEN] [--class dedicated|shared] [--schedule HH:MM-HH:MM] [--idle-seconds N] [--runtime auto|qemu|fake] [--bootstrap] [--gpu-passthrough|--gpu-passthrough-headless] [--base-image-url URL] [--no-service]"
      echo "Con --bootstrap (Linux) se instalan dependencias y la imagen base Ubuntu noble antes del enroll."
      echo "Con --gpu-passthrough se integra la GPU NVIDIA para VMs (IOMMU/VFIO) y se preserva el video local en una iGPU con salida conectada."
      echo "Con --gpu-passthrough-headless se fuerza sin video de respaldo (sólo para equipos sin pantalla)."
      echo "--bootstrap detecta la GPU NVIDIA y activa --gpu-passthrough salvo --no-gpu-passthrough."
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

has_nvidia_gpu() {
  local v
  for v in /sys/bus/pci/devices/*/vendor; do
    [[ -r "$v" ]] || continue
    [[ "$(cat "$v" 2>/dev/null)" == "0x10de" ]] && return 0
  done
  return 1
}

# En un onboarding completo (--bootstrap) la GPU NVIDIA se integra por
# defecto. El admin puede pedirla explícitamente con --gpu-passthrough o
# excluirla con --no-gpu-passthrough.
if [[ "$OS" == "Linux" && "$GPU_OPTOUT" -eq 0 ]]; then
  if [[ "$GPU_PASSTHROUGH" -eq 1 ]]; then
    BOOTSTRAP=1
  elif [[ "$BOOTSTRAP" -eq 1 ]] && has_nvidia_gpu; then
    GPU_PASSTHROUGH=1
  fi
elif [[ "$GPU_PASSTHROUGH" -eq 1 ]]; then
  echo "--gpu-passthrough sólo aplica a Linux (detectado: ${OS})." >&2
  exit 1
fi

if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
  LIB_DIR="/opt/nubecita-agent"
  BIN_DIR="/usr/local/bin"
else
  LIB_DIR="${HOME}/.local/share/nubecita-agent"
  BIN_DIR="${HOME}/.local/bin"
fi
mkdir -p "$LIB_DIR" "$BIN_DIR"

# Paths que usará el nodo (respetan overrides del entorno).
VM_DIR="${NUBECITA_VM_DIR:-/var/lib/nubecita/vms}"
IMAGE_FILE="${NUBECITA_BASE_IMAGE:-/var/lib/nubecita/images/ubuntu-24.04.qcow2}"
IMG_DIR="$(dirname "$IMAGE_FILE")"

TOTAL_STEPS=4
[[ "$BOOTSTRAP" -eq 1 ]] && TOTAL_STEPS=$((TOTAL_STEPS + 1))
[[ "$GPU_PASSTHROUGH" -eq 1 ]] && TOTAL_STEPS=$((TOTAL_STEPS + 1))
STEP=0
next() { STEP=$((STEP + 1)); echo "[${STEP}/${TOTAL_STEPS}] $*"; }

fetch_to_file() {
  local url="$1" dest="$2"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$url" -o "$dest"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "$dest" "$url"
  else
    echo "Se necesita curl o wget para descargar ${url}." >&2
    return 1
  fi
}

as_root() {
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    "$@"
  else
    if ! command -v sudo >/dev/null 2>&1; then
      echo "Se necesita sudo para instalar dependencias como root." >&2
      exit 1
    fi
    sudo "$@"
  fi
}

BOOT_TMP=()
cleanup_boot_tmp() {
  local f
  for f in ${BOOT_TMP[@]+"${BOOT_TMP[@]}"}; do rm -f "$f"; done
}
trap cleanup_boot_tmp EXIT

run_bootstrap() {
  if [[ "$(uname -m)" != "x86_64" ]]; then
    echo "--bootstrap por ahora sólo soporta x86_64 (detectado: $(uname -m))." >&2
    exit 1
  fi
  local need=0
  command -v curl >/dev/null 2>&1 || need=1
  command -v qemu-system-x86_64 >/dev/null 2>&1 || need=1
  command -v qemu-img >/dev/null 2>&1 || need=1
  command -v lspci >/dev/null 2>&1 || need=1
  if ! command -v genisoimage >/dev/null 2>&1 && ! command -v mkisofs >/dev/null 2>&1 \
     && ! command -v xorriso >/dev/null 2>&1 && ! command -v cloud-localds >/dev/null 2>&1; then
    need=1
  fi
  local PKGS=(curl qemu-system-x86 qemu-utils genisoimage pciutils kmod)
  if [[ "$need" -eq 1 ]]; then
    if ! command -v apt-get >/dev/null 2>&1; then
      echo "Faltan dependencias (${PKGS[*]}) y no existe apt-get para instalarlas." >&2
      exit 1
    fi
    echo "Instalando dependencias: ${PKGS[*]}"
    as_root apt-get update
    as_root apt-get install -y "${PKGS[@]}"
  fi

  as_root install -d -o "$(id -un)" -g "$(id -gn)" -m 755 "$IMG_DIR" "$VM_DIR"

  if [[ -f "$IMAGE_FILE" ]]; then
    echo "Imagen base ya presente: ${IMAGE_FILE} (se omite la descarga)."
    return 0
  fi

  local base expected actual tmp_img tmp_sums
  base="$(basename "$BASE_IMAGE_URL")"
  tmp_sums="$(mktemp)"
  BOOT_TMP+=("$tmp_sums")
  echo "Descargando ${SUMS_URL}..."
  fetch_to_file "$SUMS_URL" "$tmp_sums"
  expected="$(awk -v f="$base" '$2 == f || $2 == "*" f { print $1; exit }' "$tmp_sums")"
  if [[ -z "$expected" ]]; then
    echo "SHA256SUMS no lista ${base}; no se puede verificar la imagen. Abortando." >&2
    exit 1
  fi
  tmp_img="$(mktemp "${IMG_DIR}/.img-XXXXXX")"
  BOOT_TMP+=("$tmp_img")
  echo "Descargando imagen base ${BASE_IMAGE_URL}..."
  fetch_to_file "$BASE_IMAGE_URL" "$tmp_img"
  actual="$(sha256sum "$tmp_img" | awk '{ print $1 }')"
  if [[ "$actual" != "$expected" ]]; then
    echo "SHA256 no coincide (obtenido ${actual}, esperado ${expected}). Abortando." >&2
    exit 1
  fi
  chmod 644 "$tmp_img"
  mv -f "$tmp_img" "$IMAGE_FILE"
  echo "Imagen base lista en ${IMAGE_FILE}."
}

if [[ "$BOOTSTRAP" -eq 1 ]]; then
  if [[ "$OS" == "Linux" ]]; then
    next "Preparando nodo con QEMU e imagen base (--bootstrap)"
    run_bootstrap
  else
    echo "Aviso: --bootstrap sólo aplica a Linux; se omite en ${OS}." >&2
    BOOTSTRAP=0
  fi
fi

next "Descargando nubecita_agent.py desde ${SERVER}..."
fetch_to_file "${SERVER}/agent/nubecita_agent.py" "${LIB_DIR}/nubecita_agent.py"
chmod 755 "${LIB_DIR}/nubecita_agent.py"

cat >"${BIN_DIR}/nubecita-agent" <<EOF
#!/usr/bin/env bash
exec python3 "${LIB_DIR}/nubecita_agent.py" "\$@"
EOF
chmod 755 "${BIN_DIR}/nubecita-agent"

if [[ "$GPU_PASSTHROUGH" -eq 1 ]]; then
  next "Integrando GPU NVIDIA para VMs (IOMMU/VFIO)"
  gpu_setup_args=(setup-gpu --apply)
  if [[ "$GPU_FORCE_ACTIVE_DISPLAY" -eq 1 ]]; then
    gpu_setup_args+=(--force-active-display)
  fi
  if ! as_root "${BIN_DIR}/nubecita-agent" "${gpu_setup_args[@]}"; then
    echo "No se pudo preparar la GPU. El resto del nodo puede seguir, pero no se anunciará como asignable." >&2
    exit 1
  fi
fi

apply_boot_env() {
  local unit="$1"
  if [[ "$BOOTSTRAP" -eq 1 ]]; then
    sed -i "s|^#BOOT_ENV\$|Environment=NUBECITA_BASE_IMAGE=${IMAGE_FILE}\nEnvironment=NUBECITA_VM_DIR=${VM_DIR}|" "$unit"
  else
    sed -i "/^#BOOT_ENV\$/d" "$unit"
  fi
}

next "Ejecutando preflight del equipo..."
if [[ "$BOOTSTRAP" -eq 1 ]]; then
  PREFLIGHT_JSON="$(mktemp)"
  BOOT_TMP+=("$PREFLIGHT_JSON")
  "${BIN_DIR}/nubecita-agent" preflight --json >"$PREFLIGHT_JSON"
  if ! python3 - "$PREFLIGHT_JSON" <<'PYEOF'
import json, sys

data = json.load(open(sys.argv[1]))
caps = data.get("capabilities", {})
ok = data.get("ok") is True and caps.get("base_image_present") is True
print(json.dumps(data, indent=2, ensure_ascii=False))
sys.exit(0 if ok else 1)
PYEOF
  then
    echo "Preflight con --bootstrap insuficiente (ok/base_image_present). Abortando antes de enrollar:" >&2
    cat "$PREFLIGHT_JSON" >&2 || true
    exit 1
  fi
else
  "${BIN_DIR}/nubecita-agent" preflight || true
fi

if [[ -n "$TOKEN" ]]; then
  next "Enrolando máquina (${NODE_CLASS}) en ${SERVER}..."
  ENROLL_ARGS=(enroll --server "$SERVER" --token "$TOKEN" --class "$NODE_CLASS" --runtime "$RUNTIME")
  [[ -n "$SCHEDULE" ]] && ENROLL_ARGS+=(--schedule "$SCHEDULE")
  [[ -n "$IDLE_SECONDS" ]] && ENROLL_ARGS+=(--idle-seconds "$IDLE_SECONDS")
  [[ -n "$ADVERTISE_HOST" ]] && ENROLL_ARGS+=(--advertise-host "$ADVERTISE_HOST")
  "${BIN_DIR}/nubecita-agent" "${ENROLL_ARGS[@]}"
else
  next "Sin --token; omitiendo enroll"
  echo "      Podés correr luego: ${BIN_DIR}/nubecita-agent enroll --server ${SERVER} --token «redacted-secret»"
fi

if [[ "$NO_SERVICE" -eq 0 && -n "$TOKEN" ]]; then
  next "Configurando servicio en segundo plano (${OS})..."
  if [[ "$OS" == "Linux" ]] && command -v systemctl >/dev/null 2>&1; then
    if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
      UNIT="/etc/systemd/system/nubecita-agent.service"
      cat >"$UNIT" <<EOF
[Unit]
Description=Nubecita Compute Agent
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=${BIN_DIR}/nubecita-agent run
Restart=always
RestartSec=5
#BOOT_ENV

[Install]
WantedBy=multi-user.target
EOF
      apply_boot_env "$UNIT"
      systemctl daemon-reload
      systemctl enable --now nubecita-agent.service
    else
      mkdir -p "${HOME}/.config/systemd/user"
      UNIT="${HOME}/.config/systemd/user/nubecita-agent.service"
      cat >"$UNIT" <<EOF
[Unit]
Description=Nubecita Compute Agent
After=network-online.target

[Service]
Type=simple
ExecStart=${BIN_DIR}/nubecita-agent run
Restart=always
RestartSec=5
#BOOT_ENV

[Install]
WantedBy=default.target
EOF
      apply_boot_env "$UNIT"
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
