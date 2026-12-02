#!/bin/bash
# Mutation check W5.1: cada mutante del codigo de produccion debe ser matado por test_w51.
cd ~/nubecita-wt-scheduler
PY=/tmp/nubevenv/bin/python
OUT=docs/hardening/w51-mutants.txt; : > $OUT

mut_app() { # nombre, old, new
  D=$(mktemp -d); cp -r . $D/ 2>/dev/null
  ( cd $D && python3 - "$2" "$3" <<'PYEOF'
import sys
old, new = sys.argv[1], sys.argv[2]
s=open("app.py").read()
count=s.count(old)
if count!=1:
    print(f"count={count} for: {old[:80]}...", file=sys.stderr)
    sys.exit(1)
open("app.py","w").write(s.replace(old,new))
PYEOF
  ) 2>&1
  if [ $? -ne 0 ]; then
    echo "$1: ERROR (pattern not found)" | tee -a $OUT
    rm -rf $D
    return
  fi
  ( cd $D && $PY test_w51.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "$1: $r" | tee -a $OUT
  rm -rf $D
}

mut_drv() { # nombre, old, new
  D=$(mktemp -d); cp -r . $D/ 2>/dev/null
  ( cd $D && python3 - "$2" "$3" <<'PYEOF'
import sys
old, new = sys.argv[1], sys.argv[2]
s=open("drivers/agent.py").read()
count=s.count(old)
if count!=1:
    print(f"count={count} for: {old[:80]}...", file=sys.stderr)
    sys.exit(1)
open("drivers/agent.py","w").write(s.replace(old,new))
PYEOF
  ) 2>&1
  if [ $? -ne 0 ]; then
    echo "$1: ERROR (pattern not found)" | tee -a $OUT
    rm -rf $D
    return
  fi
  ( cd $D && $PY test_w51.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "$1: $r" | tee -a $OUT
  rm -rf $D
}

# 1. El provisioning en agente vuelve a usar create_lxc (Bug1 fix mutante)
D=$(mktemp -d); cp -r . $D/
( cd $D && python3 <<'PYEOF'
s=open("app.py").read()
# Buscar el bloque de provisioning para agentes y reemplazarlo
old = '''if getattr(drv, "kind", "") == "agent":
                # W5.1: provisioning para nodos agent — usa create_vm del driver
                spec = {
                    "vmid": vmid,
                    "name": name,
                    "cpu": body.cpu,
                    "ram_mb": body.ram_gb * 1024,
                    "disk_gb": body.disk_gb,
                    "ssh_key": client["ssh_key"] or "",
                    "image": body.image,
                    "ip": ip,
                }
                try:
                    result = await drv.create_vm(spec)
                    observed = result.get("status", "running")
                except drivers.DriverError as e:
                    raise HTTPException(e.status_code, e.detail)
            else:'''
new = '''if False:  # mutant: siempre usa path PVE
                pass
            else:'''
if s.count(old)!=1:
    print(f"count={s.count(old)}")
    exit(1)
open("app.py","w").write(s.replace(old,new))
PYEOF
)
if [ $? -eq 0 ]; then
  ( cd $D && $PY test_w51.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "provisioning agente usa create_lxc: $r" | tee -a $OUT
else
  echo "provisioning agente usa create_lxc: ERROR" | tee -a $OUT
fi
rm -rf $D

# 2. _ssh_target_for_vm ignora el heartbeat (Bug2 fix mutante)
D=$(mktemp -d); cp -r . $D/
( cd $D && python3 <<'PYEOF'
s=open("app.py").read()
old = '''if node_kind == "agent":
        # Leer ssh_reach del heartbeat del agente
        with db() as c:
            inv = c.execute("SELECT ssh_reach_json FROM agent_inventory WHERE node_id=?",
                           (node_id,)).fetchone()
        if not inv or not inv["ssh_reach_json"]:
            return None
        ssh_reach = json.loads(inv["ssh_reach_json"] or "{}")'''
new = '''if node_kind == "agent":
        # mutant: ignora el heartbeat, siempre devuelve None
        return None
        ssh_reach = {}'''
if s.count(old)!=1:
    print(f"count={s.count(old)}")
    exit(1)
open("app.py","w").write(s.replace(old,new))
PYEOF
)
if [ $? -eq 0 ]; then
  ( cd $D && $PY test_w51.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "_ssh_target_for_vm ignora heartbeat: $r" | tee -a $OUT
else
  echo "_ssh_target_for_vm ignora heartbeat: ERROR" | tee -a $OUT
fi
rm -rf $D

# 3. El delete en agente no llega al runtime (Bug1 delete mutante)
D=$(mktemp -d); cp -r . $D/
( cd $D && python3 <<'PYEOF'
s=open("app.py").read()
old = '''# W5.1: usar el driver del nodo para destruir la VM
    node_id = _row_node_id(r)
    drv = _driver_for_node(node_id)
    try:
        await drv.ensure_gone(vmid, api)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)'''
new = '''# mutant: no llamar al driver para destruir
    node_id = _row_node_id(r)
    # drv = _driver_for_node(node_id)
    # await drv.ensure_gone(vmid, api)
    pass'''
if s.count(old)!=1:
    print(f"count={s.count(old)}")
    exit(1)
open("app.py","w").write(s.replace(old,new))
PYEOF
)
if [ $? -eq 0 ]; then
  ( cd $D && $PY test_w51.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "delete en agente no llega al runtime: $r" | tee -a $OUT
else
  echo "delete en agente no llega al runtime: ERROR" | tee -a $OUT
fi
rm -rf $D

# 4. Heartbeat hace UPDATE resources (mutante real del heartbeat)
D=$(mktemp -d); cp -r . $D/
( cd $D && python3 <<'PYEOF'
s=open("app.py").read()
old = '''c.execute(
            """UPDATE agent_inventory SET
               last_seen=datetime('now'),
               inventory_json=?,
               free_capacity_json=?,
               ssh_reach_json=?
               WHERE node_id=?""",
            (json.dumps(valid_states),'''
new = '''# mutant: heartbeat escribe resources.status
        for vmid_s, state in valid_states.items():
            c.execute("UPDATE resources SET status=? WHERE ref_id=?", (state, vmid_s))
        c.execute(
            """UPDATE agent_inventory SET
               last_seen=datetime('now'),
               inventory_json=?,
               free_capacity_json=?,
               ssh_reach_json=?
               WHERE node_id=?""",
            (json.dumps(valid_states),'''
if s.count(old)!=1:
    print(f"count={s.count(old)}")
    exit(1)
open("app.py","w").write(s.replace(old,new))
PYEOF
)
if [ $? -eq 0 ]; then
  ( cd $D && $PY test_w5.py TestAgentHeartbeatAndCommands >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "heartbeat escribe resources.status: $r" | tee -a $OUT
else
  echo "heartbeat escribe resources.status: ERROR" | tee -a $OUT
fi
rm -rf $D

echo "--- Resumen ---"
cat $OUT
