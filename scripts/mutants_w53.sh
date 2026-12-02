#!/bin/bash
# Mutantes W5.3: validacion de ssh_reach (server) y guard de gwssh. Todos deben dar MATADO con test_w53.py.
cd ~/nubecita-wt-scheduler
PY=/tmp/nubevenv/bin/python
mut() { # nombre, archivo, old, new
  D=$(mktemp -d); git worktree add -q $D HEAD
  for f in test_w53.py; do cp $f $D/; done
  ( cd $D && python3 - "$2" "$3" "$4" <<'EOF'
import sys; p,old,new=sys.argv[1:4]; s=open(p).read()
assert s.count(old)==1, (s.count(old), old); open(p,"w").write(s.replace(old,new))
EOF
  ) || { echo "$1: ANCLA_ROTA"; git worktree remove --force $D; return; }
  ( cd $D && $PY test_w53.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "$1: $r"
  git worktree remove --force $D
}
mut "sin rechazo de loopback" app.py "    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:" "    if ip.is_multicast:"
mut "sin chequeo red interna VMs" app.py "        if ip.version == 4 and ip in ipaddress.ip_network(" "        if False and ip in ipaddress.ip_network("
mut "heartbeat guarda ssh_reach crudo" app.py "json.dumps(_sanitize_ssh_reach(body.ssh_reach, set(my_vmids)))" "json.dumps(body.ssh_reach)"
mut "lectura sin revalidar" app.py "        return _valid_ssh_reach_entry(vm_reach)" "        return {\"host\": vm_reach.get(\"host\"), \"port\": vm_reach.get(\"port\", 22)} if vm_reach.get(\"host\") else None"
mut "puerto sin rango" app.py "    if not (1 <= port <= 65535):" "    if False:"
mut "gwssh sin guard de host" gateway/gwssh 'case "$IP" in -*|*[!0-9a-fA-F.:]*) echo "destino invalido" >&2; exit 1 ;; esac' ':'
mut "gwssh sin separador --" gateway/gwssh '  exec ssh "${SSHOPTS[@]}" -tt -- root@"$IP"' '  exec ssh "${SSHOPTS[@]}" -tt root@"$IP"'
