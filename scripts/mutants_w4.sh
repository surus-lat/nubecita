#!/bin/bash
# Mutation check W4: cada mutante del codigo de produccion debe ser matado por test_w4.
cd ~/nubecita-wt-scheduler
PY=/tmp/nubevenv/bin/python
OUT=docs/hardening/w4-mutants.txt; : > $OUT
mut() { # nombre, old, new
  D=$(mktemp -d); git worktree add -q $D HEAD; cp test_w4.py $D/
  ( cd $D && python3 - "$2" "$3" <<'PYEOF'
import sys; s=open("app.py").read(); old,new=sys.argv[1],sys.argv[2]
assert s.count(old)==1, f"count={s.count(old)} for: {old}"; open("app.py","w").write(s.replace(old,new))
PYEOF
  )
  ( cd $D && $PY test_w4.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "$1: $r" | tee -a $OUT
  git worktree remove --force $D
}

mut_sched() { # nombre, old, new -- mutacion en scheduler.py
  D=$(mktemp -d); git worktree add -q $D HEAD; cp test_w4.py $D/
  ( cd $D && python3 - "$2" "$3" <<'PYEOF'
import sys; s=open("scheduler.py").read(); old,new=sys.argv[1],sys.argv[2]
assert s.count(old)==1, f"count={s.count(old)} for: {old}"; open("scheduler.py","w").write(s.replace(old,new))
PYEOF
  )
  ( cd $D && $PY test_w4.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "$1: $r" | tee -a $OUT
  git worktree remove --force $D
}

# A-4: Quitar BEGIN IMMEDIATE de create_vm (atomicidad de cuota)
# Usamos un patrón único que incluye el comentario
mut "sacar BEGIN IMMEDIATE de create_vm" \
    '# A-4: BEGIN IMMEDIATE toma el lock de escritura ANTES de leer
            c.execute("BEGIN IMMEDIATE")' \
    '# A-4: mutant removed BEGIN IMMEDIATE
            pass'

# A-5: Cambiar SELECT credits para leer valor incorrecto
mut "romper chequeo de credito atomico" \
    'credit_row = c.execute("SELECT credits FROM users WHERE username=?",' \
    'credit_row = c.execute("SELECT 9999 as credits FROM users WHERE username=?",'

# A-19: Quitar filtro de client_id en broadcast WS
mut "quitar filtro client_id en broadcast WS" \
    'if sub.get("role") == "admin" or sub.get("username") == client_id:' \
    'if True:  # mutant: broadcast to all'

# F1: scheduler ignora nodos drenados
mut_sched "scheduler acepta nodos drain" \
    'if n.get("status") != "online":' \
    'if False:  # mutant: accept offline/drain nodes'

# ═══════════════════════════════════════════════════════════════════════════
# W4.2: Mutantes de los 3 bugs corregidos
# ═══════════════════════════════════════════════════════════════════════════

# W4.2 Mutante 1: _claim_free_gpu vuelve a "pve-1" fijo
# usamos Python para multilinea
D=$(mktemp -d); git worktree add -q $D HEAD; cp test_w42.py $D/
( cd $D && python3 - <<'PYEOF'
s=open("app.py").read()
old = '''if not node_id:
        raise HTTPException(500, "_claim_free_gpu requiere node_id")
    drv = _driver_for_node(node_id)'''
new = '''# mutant: vuelve a pve-1 fijo
    drv = _driver_for_node("pve-1")'''
assert s.count(old)==1, f"count={s.count(old)} for claim_gpu"
open("app.py","w").write(s.replace(old,new))
PYEOF
)
( cd $D && $PY test_w42.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
echo "W4.2 GPU fijo pve-1: $r" | tee -a $OUT
git worktree remove --force $D

# W4.2 Mutante 2: el crédito solo mira la VM nueva
D=$(mktemp -d); git worktree add -q $D HEAD; cp test_w42.py $D/
( cd $D && python3 - <<'PYEOF'
s=open("app.py").read()
old = "total_cost = existing_cost + new_vm_cost"
new = "total_cost = new_vm_cost  # mutant: ignorar VMs existentes"
assert s.count(old)==1, f"count={s.count(old)} for credit"
open("app.py","w").write(s.replace(old,new))
PYEOF
)
( cd $D && $PY test_w42.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
echo "W4.2 credito solo nueva: $r" | tee -a $OUT
git worktree remove --force $D

# W4.2 Mutante 3: el tick no reconsulta los nodos offline
# Esta mutación es multilinea; usamos Python directamente
D=$(mktemp -d); git worktree add -q $D HEAD; cp test_w42.py $D/
( cd $D && python3 - <<'PYEOF'
import sys; s=open("app.py").read()
old = '''rows = c.execute("""SELECT * FROM nodes WHERE status IN ('online', 'drain')
                           OR (status = 'offline' AND health LIKE 'probe_failed%')""").fetchall()'''
new = 'rows = c.execute("SELECT * FROM nodes WHERE status IN (\'online\', \'drain\')").fetchall()  # mutant'
assert s.count(old)==1, f"count={s.count(old)} for tick offline"
open("app.py","w").write(s.replace(old,new))
PYEOF
)
( cd $D && $PY test_w42.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
echo "W4.2 tick sin offline: $r" | tee -a $OUT
git worktree remove --force $D

# ═══════════════════════════════════════════════════════════════════════════
# W4.3: Mutantes de los 3 bugs de la cold review (B3)
# ═══════════════════════════════════════════════════════════════════════════

# W4.3 Mutante 1: _row_node_id devuelve None (debe devolver pve-1 para filas históricas)
D=$(mktemp -d); git worktree add -q $D HEAD; cp test_w43.py $D/
( cd $D && python3 - <<'PYEOF'
s=open("app.py").read()
old = '''def _row_node_id(row) -> str:
    """Nodo dueño de una fila del ledger (default pve-1 para filas históricas)."""
    try:
        return (row["node_id"] if "node_id" in row.keys() else None) or "pve-1"
    except Exception:
        return "pve-1"'''
new = '''def _row_node_id(row) -> str:
    """Nodo dueño de una fila del ledger (default pve-1 para filas históricas)."""
    try:
        return row["node_id"] if "node_id" in row.keys() else None  # mutant: no default
    except Exception:
        return None'''
assert s.count(old)==1, f"count={s.count(old)} for _row_node_id"
open("app.py","w").write(s.replace(old,new))
PYEOF
)
( cd $D && $PY test_w43.py TestRowNodeIdNone >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
echo "W4.3 _row_node_id devuelve None: $r" | tee -a $OUT
git worktree remove --force $D

# W4.3 Mutante 2: heartbeat recovery sin CAS (pisa decisión del admin)
D=$(mktemp -d); git worktree add -q $D HEAD; cp test_w43.py $D/
( cd $D && python3 - <<'PYEOF'
s=open("app.py").read()
old = "WHERE id=? AND status='offline' AND health LIKE 'probe_failed%'"
new = "WHERE id=?  /* mutant: sin CAS */"
assert s.count(old)==1, f"count={s.count(old)} for heartbeat CAS"
open("app.py","w").write(s.replace(old,new))
PYEOF
)
( cd $D && $PY test_w43.py TestHeartbeatCAS >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
echo "W4.3 heartbeat sin CAS: $r" | tee -a $OUT
git worktree remove --force $D

# W4.3 Mutante 3: 402 y 403 invertidos (crédito da 403, cuota da 402)
D=$(mktemp -d); git worktree add -q $D HEAD; cp test_w43.py $D/
( cd $D && python3 - <<'PYEOF'
s=open("app.py").read()
old = "raise HTTPException(402 if is_credit_error else 403, quota_error)"
new = "raise HTTPException(403 if is_credit_error else 402, quota_error)  # mutant: invertidos"
assert s.count(old)==1, f"count={s.count(old)} for 402/403"
open("app.py","w").write(s.replace(old,new))
PYEOF
)
( cd $D && $PY test_w43.py Test402vs403Codes >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
echo "W4.3 402/403 invertidos: $r" | tee -a $OUT
git worktree remove --force $D

echo "--- Resumen ---"
cat $OUT
