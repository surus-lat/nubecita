#!/usr/bin/env bash
# Empaqueta nubecita como paquete Debian (.deb) autocontenido en dist/.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="${1:-0.1.0}"
OUT_DIR="${ROOT}/dist"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

PKG="nubecita_${VERSION}_all"
PKG_DIR="${STAGE}/${PKG}"

mkdir -p "${PKG_DIR}/DEBIAN" \
         "${PKG_DIR}/opt/nubecita" \
         "${PKG_DIR}/usr/bin" \
         "${PKG_DIR}/etc/nubecita" \
         "${PKG_DIR}/lib/systemd/system" \
         "${PKG_DIR}/var/lib/nubecita" \
         "${PKG_DIR}/opt/sshgw"

for item in app.py scheduler.py lifecycle.py jobqueue.py federation.py tunnel.py containers.py requirements.txt; do
  cp "${ROOT}/${item}" "${PKG_DIR}/opt/nubecita/"
done
for dir in drivers agent gateway worker web website; do
  cp -a "${ROOT}/${dir}" "${PKG_DIR}/opt/nubecita/"
done

cat >"${PKG_DIR}/usr/bin/nubecita-agent" <<'EOF'
#!/usr/bin/env bash
exec python3 /opt/nubecita/agent/nubecita_agent.py "$@"
EOF
chmod 755 "${PKG_DIR}/usr/bin/nubecita-agent"

cat >"${PKG_DIR}/lib/systemd/system/nubecita.service" <<'EOF'
[Unit]
Description=Nubecita Cloud Control Plane
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/nubecita
EnvironmentFile=-/etc/nubecita/nubecita.env
ExecStart=/opt/nubecita/venv/bin/uvicorn app:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

cat >"${PKG_DIR}/DEBIAN/control" <<EOF
Package: nubecita
Version: ${VERSION}
Section: admin
Priority: optional
Architecture: all
Depends: python3 (>= 3.10), python3-venv, openssh-client, curl
Recommends: docker.io, qemu-system-x86, qemu-utils, genisoimage
Maintainer: SURUS <hola@surus.lat>
Description: Nubecita sovereign cloud control plane and compute node agent
 Unifica servidores y GPUs distribuidas en una nube propia de autoservicio
 (VMs, contenedores Docker sin Nomad, túnel SSH saliente y federación P2P).
EOF

cat >"${PKG_DIR}/DEBIAN/postinst" <<'EOF'
#!/usr/bin/env bash
set -e
mkdir -p /var/lib/nubecita /etc/nubecita /opt/sshgw
if [[ ! -f /etc/nubecita/nubecita.env ]]; then
  SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  cat >/etc/nubecita/nubecita.env <<ENV
CLOUDAPI_DB=/var/lib/nubecita/nubecita.db
CONTAINER_BACKEND=docker
ADMIN_SECRET=${SECRET}
CLOUD_DOMAIN=localhost:8000
SSH_DOMAIN=localhost
ENV
  chmod 600 /etc/nubecita/nubecita.env
fi
if [[ ! -x /opt/nubecita/venv/bin/uvicorn ]]; then
  python3 -m venv /opt/nubecita/venv
  /opt/nubecita/venv/bin/pip install --quiet -r /opt/nubecita/requirements.txt || true
fi
if command -v systemctl >/dev/null 2>&1; then
  systemctl daemon-reload || true
fi
EOF
chmod 755 "${PKG_DIR}/DEBIAN/postinst"

mkdir -p "$OUT_DIR"
dpkg-deb --build --root-owner-group "$PKG_DIR" "${OUT_DIR}/${PKG}.deb"
echo "OK: ${OUT_DIR}/${PKG}.deb"
