#!/bin/bash
# Mutation check W3.3: cada mutante del codigo de produccion debe ser matado por test_w33/test_w32.
cd ~/nubecita-wt-scheduler
PY=/tmp/nubevenv/bin/python
OUT=~/nubecita-hardening/w33-mutants.txt; : > $OUT
mut() { # nombre, old, new
  D=$(mktemp -d); git worktree add -q $D HEAD; cp test_w33.py test_w32.py $D/
  ( cd $D && python3 - "$2" "$3" <<'EOF'
import sys; s=open("app.py").read(); old,new=sys.argv[1],sys.argv[2]
assert s.count(old)==1, (s.count(old), old); open("app.py","w").write(s.replace(old,new))
EOF
  )
  ( cd $D && $PY test_w33.py >/dev/null 2>&1 && $PY test_w32.py >/dev/null 2>&1 ) && r=SOBREVIVE || r=MATADO
  echo "$1: $r" | tee -a $OUT
  git worktree remove --force $D
}
mut "sacar strict del reintento" 'existing = await drv.exists_map(strict=True)  # H2: strict=True' 'existing = await drv.exists_map()'
mut "sacar cancel de provision_task" '                provision_task.cancel()
            raise asyncio.CancelledError()' '                pass
            raise asyncio.CancelledError()'
mut "sacar fence en transaccion" '            if not can_commit(c):' '            if False:'
mut "sacar pre-check de fence" '    if can_commit is not None and not can_commit():' '    if False:'
