#!/bin/bash
# QUÉ HACE: despliega /opt/nubecita en CT137 al commit pedido (default origin/main).
# Backup del árbol vivo y de las SQLite antes de tocar nada; reset --hard al commit;
# reinstala deps idempotente; restart + health check; rollback automático del backup
# si la app no levanta. No toca /etc/nubecita, el venv ni ssh-gateway.
set -euo pipefail
REF="${1:-origin/main}"
cd /opt/nubecita
git fetch origin --prune
NEW=$(git rev-parse "$REF")
OLD=$(git rev-parse HEAD)
TS=$(date -u +%Y%m%d-%H%M%S)
mkdir -p /root/backups
tar -czf "/root/backups/nubecita-app-$TS.tar.gz" -C /opt nubecita
tar -czf "/root/backups/nubecita-db-$TS.tar.gz" -C /var/lib nubecita
git reset --hard "$NEW"
echo "$NEW" > BUILD_INFO
/opt/nubecita-venv/bin/python -m pip install -r requirements.txt --quiet --disable-pip-version-check
systemctl restart nubecita.service
CODE=000
for _ in $(seq 1 20); do
  CODE=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:8088/health || true)
  [ "$CODE" = 200 ] && break
  sleep 2
done
if [ "$CODE" != 200 ]; then
  echo "health FAILED ($CODE) — rollback a $OLD"
  systemctl stop nubecita.service || true
  rm -rf /opt/nubecita
  tar -xzf "/root/backups/nubecita-app-$TS.tar.gz" -C /opt
  tar -xzf "/root/backups/nubecita-db-$TS.tar.gz" -C /var/lib
  systemctl start nubecita.service
  CODE2=000
  for _ in $(seq 1 20); do
    CODE2=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:8088/health || true)
    [ "$CODE2" = 200 ] && break
    sleep 2
  done
  [ "$CODE2" = 200 ] || { echo "rollback health FAILED ($CODE2)"; exit 1; }
  exit 1
fi
echo "DEPLOYED $OLD -> $NEW (health $CODE)"
