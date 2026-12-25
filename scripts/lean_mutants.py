#!/usr/bin/env python3
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


MUTANTS = [
    ("('provision_ok', 'provisioning'): 'running'",
     "('provision_ok', 'provisioning'): 'failed'",
     "provision_ok -> failed"),

    ("('start', 'stopped'): 'running',",
     "# ('start', 'stopped'): 'running',  # MUTADO",
     "eliminar start -> running"),

    ("('stop', 'running'): 'stopped'",
     "('stop', 'running'): 'provisioning'",
     "stop -> provisioning"),

    ("('cleanup_failed', 'deleted'): 'deleting'",
     "('cleanup_failed', 'deleted'): 'running'",
     "cleanup_failed -> running"),

    ("('force_delete', 'failed'): 'deleted'",
     "('stop', 'failed'): 'deleted'",
     "failed + stop -> deleted"),
]


def run_mutant(original_content, mutation, name):
    old_text, new_text, desc = mutation

    mutated = original_content.replace(old_text, new_text)
    if mutated == original_content:
        return False, f"Mutación no aplicada: {desc} (texto no encontrado)"

    lifecycle_path = os.path.join(ROOT, "lifecycle.py")
    with open(lifecycle_path, "w") as f:
        f.write(mutated)

    try:
        export_script = os.path.join(ROOT, "scripts", "export_state_tables.py")
        r = subprocess.run([sys.executable, export_script],
                          capture_output=True, text=True, cwd=ROOT)
        if r.returncode != 0:
            return False, f"export falló: {r.stderr[:100]}"

        lean_dir = os.path.join(ROOT, "formal", "lean")
        env = os.environ.copy()
        env["PATH"] = os.path.expanduser("~/.elan/bin") + ":" + env.get("PATH", "")

        lake_dir = os.path.join(lean_dir, ".lake")
        if os.path.exists(lake_dir):
            shutil.rmtree(lake_dir)

        r = subprocess.run(["lake", "build"], capture_output=True, text=True,
                          cwd=lean_dir, env=env, timeout=60)

        if r.returncode == 0:
            return False, f"Lean NO falló con mutación: {desc}"
        return True, f"Lean falló correctamente: {desc}"

    except subprocess.TimeoutExpired:
        return False, f"timeout en mutación: {desc}"
    except Exception as e:
        return False, f"error: {e}"


def main():
    lifecycle_path = os.path.join(ROOT, "lifecycle.py")

    with open(lifecycle_path) as f:
        original = f.read()

    passed = 0
    failed = 0
    results = []

    try:
        for i, mutation in enumerate(MUTANTS, 1):
            print(f"Mutante {i}/{len(MUTANTS)}: {mutation[2]}...", end=" ", flush=True)
            ok, msg = run_mutant(original, mutation, f"mutant_{i}")
            if ok:
                passed += 1
                print("✓")
            else:
                failed += 1
                print("✗")
            results.append((ok, msg))
    finally:
        with open(lifecycle_path, "w") as f:
            f.write(original)

        export_script = os.path.join(ROOT, "scripts", "export_state_tables.py")
        subprocess.run([sys.executable, export_script], capture_output=True, cwd=ROOT)

    print()
    print(f"Resultado: {passed}/{len(MUTANTS)} mutantes detectados")
    print()
    for ok, msg in results:
        prefix = "✓" if ok else "✗"
        print(f"  {prefix} {msg}")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())