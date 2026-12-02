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

echo "--- Resumen ---"
cat $OUT
