#!/usr/bin/env python3
"""CI checks para cloudapi (nubecita). Corre en el worktree del commit a deployar.

Usage: python3 ci/check.py <worktree_dir>
Sale con codigo 0 si todo pasa, 1 si algo falla (el hook no deploya).

Checks:
  1) py_compile de app.py, scheduler.py, lifecycle.py y worker/inject_worker.py
  2) node --check del script principal de web/index.html
  3) bash -n de los scripts del gateway SSH (gateway/)
  4) test_scheduler.py (placement puro)
  5) test_lifecycle.py (máquina de estados)
  6) test_billing.py (billing + créditos)
  7) test_harvester.py (si existe)
  8) test_tickets.py (E2E ticketera)
  9) ratchet: 0 UPDATE resources SET status fuera de lifecycle.py
  10) Lean export --check y lake build (si disponible)
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile


VENV_PYTHON = "/tmp/nubevenv/bin/python"


def get_python():
    """Devuelve el path al python a usar."""
    if os.path.exists(VENV_PYTHON):
        return VENV_PYTHON
    return sys.executable


def run_test(wt, test_file, name, failures, skipped):
    """Corre un test y registra el resultado."""
    path = os.path.join(wt, test_file)
    if not os.path.exists(path):
        skipped.append(f"{name}: archivo no existe")
        return
    python = get_python()
    r = subprocess.run([python, path], capture_output=True, text=True, cwd=wt, timeout=120)
    if r.returncode != 0:
        failures.append(f"{name}: {(r.stdout + r.stderr).strip()[-500:]}")
    else:
        print(f"  OK: {name}")


def check_ratchet_status_writes(wt, failures):
    """Ratchet: 0 UPDATE resources SET status para VMs fuera de lifecycle.py.

    Los containers (kind='container') todavía usan UPDATE directo — el hardening
    de containers queda para W2. El ratchet solo cuenta writes de VMs.
    """
    app_path = os.path.join(wt, "app.py")
    if not os.path.exists(app_path):
        return
    with open(app_path) as f:
        lines = f.readlines()

    vm_writes = 0
    for i, line in enumerate(lines, 1):
        if re.search(r'UPDATE\s+resources\s+SET\s+status', line, re.IGNORECASE):
            # Excluir writes de containers
            if "kind='container'" in line or 'kind="container"' in line:
                continue
            vm_writes += 1

    if vm_writes > 0:
        failures.append(f"ratchet: {vm_writes} 'UPDATE resources SET status' para VMs en app.py (debe ser 0, usar lifecycle.transition)")


def check_lean(wt, failures, skipped):
    """Verifica Lean: export --check y lake build."""
    # Verificar si lean está disponible
    elan_bin = os.path.expanduser("~/.elan/bin")
    lean_path = os.path.join(elan_bin, "lean")
    lake_path = os.path.join(elan_bin, "lake")
    
    if not os.path.exists(lean_path):
        skipped.append("Lean: ~/.elan/bin/lean no encontrado")
        return
    
    # Verificar export_state_tables.py --check
    export_script = os.path.join(wt, "scripts", "export_state_tables.py")
    if os.path.exists(export_script):
        python = get_python()
        r = subprocess.run([python, export_script, "--check"], 
                          capture_output=True, text=True, cwd=wt)
        if r.returncode != 0:
            failures.append(f"Lean export --check: {r.stderr.strip()[:200]}")
        else:
            print("  OK: Lean export --check")
    else:
        skipped.append("Lean export: scripts/export_state_tables.py no existe")
    
    # Verificar lake build
    lean_dir = os.path.join(wt, "formal", "lean")
    if os.path.exists(os.path.join(lean_dir, "lakefile.lean")):
        env = os.environ.copy()
        env["PATH"] = f"{elan_bin}:{env.get('PATH', '')}"
        r = subprocess.run([lake_path, "build"], capture_output=True, text=True, 
                          cwd=lean_dir, env=env, timeout=120)
        if r.returncode != 0:
            failures.append(f"Lean lake build: {r.stderr.strip()[:200]}")
        else:
            print("  OK: Lean lake build")
    else:
        skipped.append("Lean lake: formal/lean/lakefile.lean no existe")


def main():
    wt = sys.argv[1] if len(sys.argv) > 1 else "."
    failures = []
    skipped = []

    print("=== CI Check ===")
    print(f"Python: {get_python()}")
    print()

    # 1) python compile
    print("1. Python compile:")
    for rel in ("app.py", "scheduler.py", "lifecycle.py", os.path.join("worker", "inject_worker.py")):
        path = os.path.join(wt, rel)
        if not os.path.exists(path):
            continue
        r = subprocess.run([get_python(), "-m", "py_compile", path],
                           capture_output=True, text=True)
        if r.returncode != 0:
            failures.append(f"py_compile {rel}: {r.stderr.strip()[:300]}")
        else:
            print(f"  OK: {rel}")

    # 2) SPA node --check
    print("\n2. SPA node --check:")
    html = os.path.join(wt, "web", "index.html")
    if os.path.exists(html):
        text = open(html, encoding="utf-8").read()
        scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",
                             text, re.S)
        body = max(scripts, key=len) if scripts else ""
        node = shutil.which("node") or "/root/.local/share/pi-node/current/bin/node"
        if body.strip():
            fd, js = tempfile.mkstemp(suffix=".js")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(body)
                nr = subprocess.run([node, "--check", js],
                                    capture_output=True, text=True)
                if nr.returncode != 0:
                    failures.append(f"node --check SPA: {nr.stderr.strip()[:300]}")
                else:
                    print("  OK: web/index.html")
            finally:
                os.unlink(js)
        else:
            failures.append("SPA: no se encontro script inline en web/index.html")
    else:
        skipped.append("web/index.html no existe")

    # 3) gateway SSH scripts (bash -n)
    print("\n3. Gateway scripts (bash -n):")
    gwd = os.path.join(wt, "gateway")
    if os.path.isdir(gwd):
        for fn in sorted(os.listdir(gwd)):
            p = os.path.join(gwd, fn)
            if not os.path.isfile(p):
                continue
            r = subprocess.run(["bash", "-n", p], capture_output=True, text=True)
            if r.returncode != 0:
                failures.append(f"bash -n gateway/{fn}: {r.stderr.strip()[:300]}")
            else:
                print(f"  OK: gateway/{fn}")
    else:
        skipped.append("gateway/ no existe")

    # 4-8) Tests
    print("\n4-8. Tests:")
    tests = [
        ("test_scheduler.py", "test_scheduler"),
        ("test_lifecycle.py", "test_lifecycle"),
        ("test_billing.py", "test_billing"),
        ("test_harvester.py", "test_harvester"),
        ("test_tickets.py", "test_tickets"),
    ]
    for test_file, name in tests:
        try:
            run_test(wt, test_file, name, failures, skipped)
        except subprocess.TimeoutExpired:
            failures.append(f"{name}: timeout (120s)")
        except Exception as e:
            failures.append(f"{name}: {e}")

    # 9) Ratchet
    print("\n9. Ratchet (status writes):")
    check_ratchet_status_writes(wt, failures)
    if not any("ratchet" in f for f in failures):
        print("  OK: no direct UPDATE resources SET status en app.py")

    # 10) Lean
    print("\n10. Lean:")
    check_lean(wt, failures, skipped)

    # Resultado final
    print("\n" + "=" * 40)
    if skipped:
        print("SKIPPED:")
        for s in skipped:
            print(f"  - {s}")
    if failures:
        print("FAILURES:")
        for f in failures:
            print(f"  - {f}")
        print(f"\nCI FAIL: {len(failures)} failures, {len(skipped)} skipped")
        return 1
    print(f"CI OK: {len(skipped)} skipped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
