#!/usr/bin/env python3
"""Mutation testing para la tabla de transiciones de lifecycle.py.

Aplica mutaciones a la tabla Python y verifica que Lean falla en cada una.
Las mutaciones deben romper al menos un teorema.

Usage: python scripts/lean_mutants.py
"""
import os
import shutil
import subprocess
import sys
import tempfile

# Agregar el directorio raíz al path
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


MUTANTS = [
    # Mutación 1: provision_ok va a failed en vez de running
    ("('provision_ok', 'provisioning'): 'running'",
     "('provision_ok', 'provisioning'): 'failed'",
     "provision_ok -> failed"),

    # Mutación 2: eliminar la transición de start
    ("('start', 'stopped'): 'running',",
     "# ('start', 'stopped'): 'running',  # MUTADO",
     "eliminar start -> running"),

    # Mutación 3: una transición vuelve a provisioning (viola teorema 1)
    ("('stop', 'running'): 'stopped'",
     "('stop', 'running'): 'provisioning'",
     "stop -> provisioning"),

    # Mutación 4: deleted puede ir a running (viola terminal)
    ("('cleanup_failed', 'deleted'): 'deleting'",
     "('cleanup_failed', 'deleted'): 'running'",
     "cleanup_failed -> running"),

    # Mutación 5: failed puede salir con stop (viola terminal_failed_only_force)
    ("('force_delete', 'failed'): 'deleted'",
     "('stop', 'failed'): 'deleted'",
     "failed + stop -> deleted"),
]


def run_mutant(original_content, mutation, name):
    """Aplica una mutación y verifica que Lean falla."""
    old_text, new_text, desc = mutation

    # Aplicar mutación
    mutated = original_content.replace(old_text, new_text)
    if mutated == original_content:
        return False, f"Mutación no aplicada: {desc} (texto no encontrado)"

    # Escribir lifecycle.py mutado
    lifecycle_path = os.path.join(ROOT, "lifecycle.py")
    with open(lifecycle_path, "w") as f:
        f.write(mutated)

    try:
        # Regenerar Lean
        export_script = os.path.join(ROOT, "scripts", "export_state_tables.py")
        r = subprocess.run([sys.executable, export_script],
                          capture_output=True, text=True, cwd=ROOT)
        if r.returncode != 0:
            return False, f"export falló: {r.stderr[:100]}"

        # Correr lake build
        lean_dir = os.path.join(ROOT, "formal", "lean")
        env = os.environ.copy()
        env["PATH"] = os.path.expanduser("~/.elan/bin") + ":" + env.get("PATH", "")

        # Limpiar build previo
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

    # Guardar original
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
        # SIEMPRE restaurar el original
        with open(lifecycle_path, "w") as f:
            f.write(original)

        # Regenerar Lean con el original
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
