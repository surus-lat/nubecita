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
    path = os.path.join(wt, "tests", test_file)
    if not os.path.exists(path):
        skipped.append(f"{name}: archivo no existe")
        return
    python = get_python()
    env = dict(os.environ, PYTHONPATH=wt)
    r = subprocess.run([python, path], capture_output=True, text=True, cwd=wt, timeout=120, env=env)
    if r.returncode != 0:
        failures.append(f"{name}: {(r.stdout + r.stderr).strip()[-500:]}")
    else:
        print(f"  OK: {name}")


def check_ratchet_status_writes(wt, failures):
    """Ratchet (AST, F-4): 0 strings SQL 'UPDATE resources ... SET ... status='
    fuera de lifecycle.py. Junta f-strings y concatenaciones, multilinea incluida.
    Baseline 0: solo puede quedarse en 0."""
    sys.path.insert(0, os.path.join(wt, "scripts"))
    import ratchet_status_writes as rs
    hits = []
    for fn in sorted(os.listdir(wt)):
        if fn.endswith(".py") and fn != "lifecycle.py" and not fn.startswith("test_"):
            for ln in rs.count(os.path.join(wt, fn)):
                hits.append(f"{fn}:{ln}")
    if hits:
        failures.append("ratchet: writes de status fuera de lifecycle.py (usar lifecycle.transition/container_set): " + ", ".join(hits))


def check_ratchet_pve_calls(wt, failures):
    """Ratchet (W2): cuenta llamadas a pve_get/pve_post/pve_delete/pve_put/pve_get_sync
    y strings con '/nodes/{' fuera de drivers/proxmox.py.

    W2 migración en progreso: las funciones pve_* en app.py son wrappers que
    internamente usan el driver. El ratchet cuenta las llamadas para tracking
    pero NO falla el CI (baseline progresivo, meta final: 0).

    Nota: el scope de W2 es crear la capa de abstracción, no migrar todos los
    call-sites. La migración completa es trabajo futuro (ver docs/drivers.md).
    """
    scripts_dir = os.path.join(wt, "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        import ratchet_pve_calls as rpc
    except ImportError:
        return  # Script no existe aún

    hits = []
    for fn in sorted(os.listdir(wt)):
        path = os.path.join(wt, fn)
        # Solo archivos .py en el directorio raíz, excluyendo:
        # - drivers/ (los drivers pueden usar pve_* internamente)
        # - test_* (los tests pueden mockear pve_*)
        if not fn.endswith(".py"):
            continue
        if fn.startswith("test_"):
            continue
        if fn in ("lifecycle.py", "scheduler.py"):
            continue  # Módulos puros que no usan PVE
        # Solo app.py y otros archivos de producción
        if fn not in ("app.py",):
            continue

        for lineno, kind in (rpc.count_pve_calls(path)
                             + rpc.count_node_paths(path)
                             + rpc.count_worker_refs(path)):
            hits.append(f"{fn}:{lineno} {kind}")

    # W2.5: ratchet bloqueante — 0 violations fuera de drivers/
    if hits:
        failures.append(f"ratchet pve_*/nodes/worker: {len(hits)} violations fuera de drivers/ (meta: 0): " + ", ".join(hits[:5]))


def check_tla(wt, failures, skipped):
    """Verifica TLA+: corre run_tlc.sh si Java está disponible."""
    import shutil

    # Verificar si java está disponible
    java_path = shutil.which("java")
    if not java_path:
        skipped.append("TLA+: java no encontrado")
        return

    # Verificar si el script existe
    tla_dir = os.path.join(wt, "formal", "tla")
    script = os.path.join(tla_dir, "run_tlc.sh")
    if not os.path.exists(script):
        skipped.append("TLA+: formal/tla/run_tlc.sh no existe")
        return

    # Verificar si el jar existe
    jar = os.path.expanduser("~/tools/tla2tools.jar")
    if not os.path.exists(jar):
        skipped.append("TLA+: ~/tools/tla2tools.jar no encontrado")
        return

    # Correr run_tlc.sh
    env = os.environ.copy()
    env["TLA2TOOLS"] = jar
    try:
        r = subprocess.run(["bash", "run_tlc.sh"], capture_output=True, text=True,
                          cwd=tla_dir, env=env, timeout=180)
        if r.returncode != 0:
            failures.append(f"TLA+ run_tlc.sh: {(r.stdout + r.stderr).strip()[-500:]}")
        else:
            print("  OK: TLA+ run_tlc.sh")
    except subprocess.TimeoutExpired:
        failures.append("TLA+ run_tlc.sh: timeout (180s)")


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


def check_unittest_main_placement(wt, failures):
    """H5: unittest.main() debe estar al FINAL del archivo.

    Para cada test_*.py con unittest.main(), verifica:
    1. No hay 'class Test*' ni 'def test_*' de nivel módulo después del if __name__
    2. El número de tests reportado por unittest >= cantidad de 'def test_' del archivo.
    """
    import ast

    tests_dir = os.path.join(wt, "tests")
    for fn in sorted(os.listdir(tests_dir)):
        if not fn.startswith("test_") or not fn.endswith(".py"):
            continue
        path = os.path.join(wt, fn)
        try:
            with open(path, encoding="utf-8") as f:
                content = f.read()
        except Exception:
            continue

        # Buscar unittest.main() en el archivo
        if "unittest.main(" not in content:
            continue

        # Parse AST para verificar posición
        try:
            tree = ast.parse(content)
        except SyntaxError:
            continue

        # Encontrar la línea del if __name__ == "__main__"
        main_line = None
        for node in ast.walk(tree):
            if isinstance(node, ast.If):
                # Buscar if __name__ == "__main__"
                if isinstance(node.test, ast.Compare):
                    left = node.test.left
                    if isinstance(left, ast.Name) and left.id == "__name__":
                        for stmt in node.body:
                            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                                func = stmt.value.func
                                if isinstance(func, ast.Attribute) and func.attr == "main":
                                    main_line = node.lineno
                                    break

        if main_line is None:
            continue

        # Buscar clases Test* o def test_* después de main_line
        after_main = []
        for node in tree.body:
            if node.lineno > main_line:
                if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                    after_main.append(f"class {node.name} (line {node.lineno})")
                elif isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                    after_main.append(f"def {node.name} (line {node.lineno})")

        if after_main:
            failures.append(
                f"{fn}: unittest.main() en línea {main_line} pero hay tests DESPUÉS: {', '.join(after_main[:3])}"
            )
            continue

        # Contar def test_ en el archivo
        test_count = len([
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")
        ])

        # Correr el test y verificar que corre >= test_count tests
        python = get_python()
        env = dict(os.environ, PYTHONPATH=wt)
        r = subprocess.run([python, path], capture_output=True, text=True, cwd=wt, timeout=120, env=env)
        output = r.stdout + r.stderr
        # Buscar "Ran N tests"
        import re as re_mod
        m = re_mod.search(r"Ran (\d+) tests?", output)
        if m:
            ran = int(m.group(1))
            if ran < test_count:
                failures.append(
                    f"{fn}: tiene {test_count} def test_* pero solo corrieron {ran} (unittest.main mal ubicado?)"
                )


def main():
    wt = sys.argv[1] if len(sys.argv) > 1 else "."
    failures = []
    skipped = []

    print("=== CI Check ===")
    print(f"Python: {get_python()}")
    print()

    # 1) python compile
    print("1. Python compile:")
    for rel in ("app.py", "scheduler.py", "lifecycle.py", "tunnel.py", "containers.py", "autoscaler.py", "activator.py", "proxy.py", "ai_endpoints.py", "ai_endpoints_backend.py", "ai_warm_pool.py", "hpc_backend.py", os.path.join("drivers", "incus.py"), os.path.join("runtimes", "contracts.py"), os.path.join("runtimes", "probe.py"), os.path.join("runtimes", "launch_builder.py"), os.path.join("runtimes", "mux_client.py"), os.path.join("gpu-mux", "src", "gpu_mux", "contracts.py"), os.path.join("gpu-mux", "src", "gpu_mux", "planner.py"), os.path.join("cli", "nubecita.py"), os.path.join("scripts", "generate_sbom.py"), os.path.join("agent", "nubecita_agent.py"), os.path.join("worker", "inject_worker.py")):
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
        ("test_w1_review.py", "test_w1_review"),
        ("test_w27.py", "test_w27"),
        ("test_w32.py", "test_w32"),
        ("test_w33.py", "test_w33"),
        ("test_sync0212.py", "test_sync0212"),  # sync 02/12: vmid reciclado no destruye la VM nueva
        ("test_drivers.py", "test_drivers"),
        ("test_jobqueue.py", "test_jobqueue"),  # W3
        ("test_w4.py", "test_w4"),  # W4
        ("test_w42.py", "test_w42"),  # W4.2
        ("test_w43.py", "test_w43"),  # W4.3
        ("test_w5.py", "test_w5"),  # W5: agentes
        ("test_w51.py", "test_w51"),  # W5.1: e2e cliente->agente
        ("test_w52.py", "test_w52"),  # W5.2: gateway SSH hacia agentes
        ("test_w53.py", "test_w53"),  # W5.3: agente hostil vs gateway SSH
        ("test_w6.py", "test_w6"),    # W6: pedido interrumpible
        ("test_w61.py", "test_w61"),  # W6.1: dueño-primero con agente real
        ("test_w62.py", "test_w62"),  # W6.2: dedup vmid exacto
        ("test_w7.py", "test_w7"),  # W7: federación
        ("test_w7_e2e.py", "test_w7_e2e"),  # W7: e2e federación
        ("test_w71.py", "test_w71"),  # W7.1: federación real (dos nubecitas)
        ("test_w72.py", "test_w72"),  # W7.2: federación con par hostil
        ("test_w73.py", "test_w73"),  # W7.3: MITM altera respuesta firmada
        ("test_harvester.py", "test_harvester"),
        ("test_tickets.py", "test_tickets"),
        ("test_site.py", "test_site"),  # landing en / + consola en /consola
        ("test_tunnel.py", "test_tunnel"),  # F2: túnel TCP/SSH sobre WebSocket
        ("test_containers.py", "test_containers"),  # Apache-2.0 Docker container driver
        ("test_vision_e2e.py", "test_vision_e2e"),  # paridad de visión: enroll/GPU/SSH/leads/installers
        ("test_ecosystem_15.py", "test_ecosystem_15"),  # issue #15: Incus/export/reservas/OIDC/metrics/SBOM
        ("test_issue_19_contracts.py", "test_issue_19_contracts"),  # issue #19: runtimes hardware-agnósticos
        ("test_issue_19_runtimes.py", "test_issue_19_runtimes"),  # issue #19: planner/gpu-mux + API de runtimes
        ("test_ai_endpoints_manifest.py", "test_ai_endpoints_manifest"),  # AI endpoints: validación de manifiestos
        ("test_ai_endpoints_backend.py", "test_ai_endpoints_backend"),  # AI endpoints: CRUD/cuotas/autostop/proxy/streaming
        ("test_ai_vm_isolation.py", "test_ai_vm_isolation"),  # Aislamiento AI: /vm no expone VMs de soporte; start del endpoint
        ("test_ai_endpoints_agent.py", "test_ai_endpoints_agent"),  # AI endpoints: contrato VM/QEMU/túnel del agente
        ("test_provisioning_resilience.py", "test_provisioning_resilience"),  # provisioning: wait_task/start fail-fast/liveness VM (caso 2026-12-18)
        ("test_ai_bake.py", "test_ai_bake"),  # AI: bake de plantillas + fetch condicional (fast path < 5 min)
        ("test_ai_warm_pool.py", "test_ai_warm_pool"),  # AI: warm pool GPU (adopcion/evict/backoff) — deploy < 5 min
        ("test_hpc_backend.py", "test_hpc_backend"),  # HPC: clústeres Slurm por usuario (billing hold&refund, estado, API)
        ("test_hpc_console_e2e.py", "test_hpc_console_e2e"),  # HPC: e2e desde la consola de usuario (pestaña Computo)
    ]
    for test_file, name in tests:
        try:
            run_test(wt, test_file, name, failures, skipped)
        except subprocess.TimeoutExpired:
            failures.append(f"{name}: timeout (120s)")
        except Exception as e:
            failures.append(f"{name}: {e}")

    # 9) Ratchet (status writes)
    print("\n9. Ratchet (status writes):")
    check_ratchet_status_writes(wt, failures)
    if not any("ratchet" in f and "status" in f for f in failures):
        print("  OK: no direct UPDATE resources SET status en app.py")

    # 10) Ratchet (pve_* calls) - W2
    print("\n10. Ratchet (pve_* fuera de drivers/):")
    check_ratchet_pve_calls(wt, failures)
    if not any("ratchet W2" in f for f in failures):
        print("  OK: no pve_*/nodes/ fuera de drivers/")

    # 11) Lean
    print("\n11. Lean:")
    check_lean(wt, failures, skipped)

    # 12) TLA+ (W3)
    print("\n12. TLA+ (JobLease):")
    check_tla(wt, failures, skipped)

    # 13) unittest.main() placement (H5)
    print("\n13. unittest.main() placement (H5):")
    check_unittest_main_placement(wt, failures)
    if not any("unittest.main" in f for f in failures):
        print("  OK: unittest.main() al final de todos los test_*.py")

    # 14) LBoM + SBOM/VEX (issue #15)
    print("\n14. LBoM + SBOM/VEX:")
    sbom_script = os.path.join(wt, "scripts", "generate_sbom.py")
    if os.path.exists(sbom_script):
        sr = subprocess.run([get_python(), sbom_script, "--repo-root", wt, "--check"],
                            capture_output=True, text=True, timeout=30)
        if sr.returncode != 0:
            failures.append(f"LBoM/SBOM check: {(sr.stdout + sr.stderr).strip()[:300]}")
        else:
            print(f"  OK: {sr.stdout.strip()}")
    else:
        skipped.append("scripts/generate_sbom.py no existe")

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
