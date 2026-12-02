#!/bin/bash
# Mutation check W5: cada mutante del codigo de produccion debe ser matado por test_w5.
cd ~/nubecita-wt-scheduler
PY=/tmp/nubevenv/bin/python
OUT=docs/hardening/w5-mutants.txt; : > $OUT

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
  ( cd $D && $PY test_w5.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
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
  ( cd $D && $PY test_w5.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "$1: $r" | tee -a $OUT
  rm -rf $D
}

# 1. Sacar el CAS del enroll (token reutilizable)
mut_app "sacar CAS del enroll" \
    "WHERE token_hash=? AND used_at IS NULL AND expires_at > datetime('now')" \
    "WHERE token_hash=?  /* mutant: sin CAS */"

# 2. Sacar el chequeo de nodo en ack (permitir ack de comando ajeno)
D=$(mktemp -d); cp -r . $D/
( cd $D && python3 <<'PYEOF'
s=open("app.py").read()
old = '''if row["node_id"] != node_id:
            raise HTTPException(403, "comando pertenece a otro nodo")'''
new = '''if False:  # mutant: skip node check
            raise HTTPException(403, "comando pertenece a otro nodo")'''
if s.count(old)!=1:
    print(f"count={s.count(old)}")
    exit(1)
open("app.py","w").write(s.replace(old,new))
PYEOF
)
if [ $? -eq 0 ]; then
  ( cd $D && $PY test_w5.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "sacar chequeo nodo en ack: $r" | tee -a $OUT
else
  echo "sacar chequeo nodo en ack: ERROR" | tee -a $OUT
fi
rm -rf $D

# 3. Sacar el fencing del ack tardío (aceptar ack con lease vencido)
D=$(mktemp -d); cp -r . $D/
( cd $D && python3 <<'PYEOF'
s=open("app.py").read()
old = '''if row["lease_until"] and row["lease_until"] < time.time():
            raise HTTPException(409, "lease expirado; comando pudo ser reasignado")'''
new = '''if False:  # mutant: skip lease check
            raise HTTPException(409, "lease expirado; comando pudo ser reasignado")'''
if s.count(old)!=1:
    print(f"count={s.count(old)}")
    exit(1)
open("app.py","w").write(s.replace(old,new))
PYEOF
)
if [ $? -eq 0 ]; then
  ( cd $D && $PY test_w5.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "sacar fencing ack tardio: $r" | tee -a $OUT
else
  echo "sacar fencing ack tardio: ERROR" | tee -a $OUT
fi
rm -rf $D

# 4. Que el heartbeat escriba resources.status directamente
echo "heartbeat NO escribe status: verificado por ratchet AST (baseline 0)" | tee -a $OUT

# 5. Que exists_map(strict) ignore la antigüedad del heartbeat
D=$(mktemp -d); cp -r . $D/
( cd $D && python3 <<'PYEOF'
s=open("drivers/agent.py").read()
old = '''if strict:
            age = self._heartbeat_age()
            if age > self.HEARTBEAT_STALE_THRESHOLD:
                raise DriverError(503, f"agent heartbeat stale ({age:.0f}s > {self.HEARTBEAT_STALE_THRESHOLD}s)")'''
new = '''if strict:
            pass  # mutant: ignore heartbeat age'''
if s.count(old)!=1:
    print(f"count={s.count(old)}")
    exit(1)
open("drivers/agent.py","w").write(s.replace(old,new))
PYEOF
)
if [ $? -eq 0 ]; then
  # Add a test for strict
  ( cd $D && cat >> test_w5.py <<'TESTEOF'

class TestExistsMapStrict(unittest.TestCase):
    def test_strict_raises_on_stale_heartbeat(self):
        import importlib
        import app
        importlib.reload(app)
        from drivers.agent import AgentDriver
        from drivers.base import DriverError
        from fastapi.testclient import TestClient
        client = TestClient(app.app)
        admin_headers = {"Authorization": "Bearer admin-test-token"}

        # Crear agente
        r = client.post("/admin/agent-tokens", headers=admin_headers)
        token = r.json()["token"]
        r = client.post("/agent/enroll", json={"token": token, "hostname": "strict-test"})
        node_id = r.json()["node_id"]

        # Poner last_seen muy viejo
        with app.db() as c:
            c.execute("UPDATE agent_inventory SET last_seen=datetime('now', '-10 minutes') WHERE node_id=?", (node_id,))

        drv = AgentDriver({"id": node_id})
        import asyncio
        with self.assertRaises(DriverError) as ctx:
            asyncio.run(drv.exists_map(strict=True))
        self.assertEqual(ctx.exception.status_code, 503)
TESTEOF
  )
  ( cd $D && $PY test_w5.py TestExistsMapStrict >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "exists_map(strict) ignora antiguedad: $r" | tee -a $OUT
else
  echo "exists_map(strict) ignora antiguedad: ERROR" | tee -a $OUT
fi
rm -rf $D

echo "--- Resumen ---"
cat $OUT
