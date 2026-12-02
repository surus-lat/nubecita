#!/bin/bash
# Mutation check W6: cada mutante del codigo de produccion debe ser matado por test_w6.
cd ~/nubecita-wt-scheduler
PY=/tmp/nubevenv/bin/python
OUT=docs/hardening/w6-mutants.txt; : > $OUT

mut() { # nombre, file, old, new
  local name="$1" file="$2" old="$3" new="$4"
  D=$(mktemp -d); cp -r . $D/ 2>/dev/null
  ( cd $D && python3 - "$old" "$new" "$file" <<'PYEOF'
import sys
old, new, fn = sys.argv[1], sys.argv[2], sys.argv[3]
s=open(fn).read()
count=s.count(old)
if count!=1:
    print(f"count={count} for: {old[:80]}...", file=sys.stderr)
    sys.exit(1)
open(fn,"w").write(s.replace(old,new))
PYEOF
  ) 2>&1
  if [ $? -ne 0 ]; then
    echo "$name: ERROR (pattern not found)" | tee -a $OUT
    rm -rf $D
    return
  fi
  ( cd $D && $PY test_w6.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "$name: $r" | tee -a $OUT
  rm -rf $D
}

# 1. Scheduler acepta shared sin interruptible
mut "scheduler acepta shared sin interruptible" "scheduler.py" \
    'if c.labels.get("class", "dedicated") == "shared" and not req.interruptible:' \
    'if False and c.labels.get("class", "dedicated") == "shared" and not req.interruptible:'

# 2. Suspend a VM no interrumpible (defensa en profundidad)
mut "suspend a VM no interrumpible" "app.py" \
    'WHERE node_id=? AND kind='\''vm'\'' AND status='\''running'\'' AND interruptible=1' \
    'WHERE node_id=? AND kind='\''vm'\'' AND status='\''running'\'' /* mutant: sin interruptible=1 */'

# 3. Paused antes del ack (viola W1)
mut "paused antes del ack" "app.py" \
    'if body.ok:
        op = row["op"]' \
    'if True:  # mutant: siempre actualiza
        op = row["op"]'

# 4. Paused facturable (viola BILLABLE)
mut "paused facturable" "lifecycle.py" \
    "BILLABLE: frozenset[str] = frozenset({'running'})" \
    "BILLABLE: frozenset[str] = frozenset({'running', 'paused'})  # mutant"

# 5. Sin descuento interrumpible
mut "sin descuento interrumpible" "app.py" \
    'if interruptible:
        discount = CREDIT_RATES.get("interruptible_discount", 0.5)
        return base * discount' \
    'if False:  # mutant: sin descuento
        discount = CREDIT_RATES.get("interruptible_discount", 0.5)
        return base * discount'

# ═══════════════════════════════════════════════════════════════════════════
# W6.1 Mutants — deben ser matados por test_w61.py
# ═══════════════════════════════════════════════════════════════════════════

mut61() { # nombre, file, old, new
  local name="$1" file="$2" old="$3" new="$4"
  D=$(mktemp -d); cp -r . $D/ 2>/dev/null
  ( cd $D && python3 - "$old" "$new" "$file" <<'PYEOF'
import sys
old, new, fn = sys.argv[1], sys.argv[2], sys.argv[3]
s=open(fn).read()
count=s.count(old)
if count!=1:
    print(f"count={count} for: {old[:80]}...", file=sys.stderr)
    sys.exit(1)
open(fn,"w").write(s.replace(old,new))
PYEOF
  ) 2>&1
  if [ $? -ne 0 ]; then
    echo "$name: ERROR (pattern not found)" | tee -a $OUT
    rm -rf $D
    return
  fi
  ( cd $D && $PY test_w61.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "$name: $r" | tee -a $OUT
  rm -rf $D
}

# 1. Heartbeat del agente sin owner_active
mut61 "heartbeat sin owner_active" "agent/nubecita_agent.py" \
    '"owner_active": owner_active,' \
    '# mutant: sin owner_active'

# 2. Sin dedup de suspend
mut61 "sin dedup de suspend" "app.py" \
    "WHERE node_id=? AND op='suspend' AND state IN ('pending', 'leased')" \
    "WHERE node_id=? AND op='suspend' AND state IN ('__never__')"

# 3. Resume en el primer heartbeat inactivo (sin threshold)
mut61 "resume sin threshold" "app.py" \
    'elif not body.owner_active and inactive_count >= OWNER_INACTIVE_THRESHOLD:' \
    'elif not body.owner_active:  # mutant: sin threshold'

# 4. Sin reintento de resume
mut61 "sin reintento de resume" "app.py" \
    'elif not body.owner_active and inactive_count >= OWNER_INACTIVE_THRESHOLD:' \
    'elif not body.owner_active and inactive_count == OWNER_INACTIVE_THRESHOLD:'

# 5. QemuRuntime.suspend sin QMP (retorna vacío)
mut61 "suspend sin QMP" "agent/nubecita_agent.py" \
    'result = self._qmp(vmid, "stop")' \
    'result = {}  # mutant: sin QMP'

echo "--- Resumen ---"
cat $OUT
