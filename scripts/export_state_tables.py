#!/usr/bin/env python3
"""Exporta las tablas de estado de lifecycle.py a Lean para verificación formal.

Usage:
    python scripts/export_state_tables.py           # Genera formal/lean/Nubecita/Generated.lean
    python scripts/export_state_tables.py --check   # Exit 1 si hay drift
"""
import os
import sys
from typing import get_args

# Agregar el directorio raíz al path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lifecycle


def generate_lean_code() -> str:
    """Genera el código Lean con las tablas de estado."""
    statuses = get_args(lifecycle.Status)
    events = get_args(lifecycle.Event)

    lines = [
        "-- Auto-generated from lifecycle.py by scripts/export_state_tables.py",
        "-- DO NOT EDIT MANUALLY",
        "",
        "namespace Nubecita",
        "",
        "-- Estados posibles de un recurso",
        "inductive Status where",
    ]
    for s in statuses:
        lines.append(f"  | {s}")
    lines.append("  deriving DecidableEq, Repr")
    lines.append("")

    lines.append("-- Eventos que disparan transiciones")
    lines.append("inductive Event where")
    for e in events:
        lines.append(f"  | {e}")
    lines.append("  deriving DecidableEq, Repr")
    lines.append("")

    # Lista de transiciones
    lines.append("-- Tabla de transiciones: (evento, estado_origen) -> estado_destino")
    lines.append("def transitions : List (Event × Status × Status) := [")
    trans_lines = []
    for (ev, frm), to in sorted(lifecycle.TRANSITIONS.items()):
        trans_lines.append(f"  (Event.{ev}, Status.{frm}, Status.{to})")
    lines.append(",\n".join(trans_lines))
    lines.append("]")
    lines.append("")

    # Conjuntos con nombre
    lines.append("-- Conjuntos con nombre")
    for name, states in [
        ("TERMINAL", lifecycle.TERMINAL),
        ("LIVE_FOR_QUOTA", lifecycle.LIVE_FOR_QUOTA),
        ("OCCUPIES_NODE", lifecycle.OCCUPIES_NODE),
        ("BILLABLE", lifecycle.BILLABLE),
        ("SSH_REACHABLE", lifecycle.SSH_REACHABLE),
    ]:
        states_str = ", ".join(f"Status.{s}" for s in sorted(states))
        lines.append(f"def {name.lower()} : List Status := [{states_str}]")
    lines.append("")

    # Funciones auxiliares
    lines.append("""-- Función de transición
def transitionTo (e : Event) (s : Status) : Option Status :=
  transitions.findSome? fun (ev, from_, to_) =>
    if ev == e && from_ == s then some to_ else none

-- ¿El estado tiene salida?
def hasExit (s : Status) : Bool :=
  transitions.any fun (_, from_, _) => from_ == s

-- ¿El evento se usa?
def eventUsed (e : Event) : Bool :=
  transitions.any fun (ev, _, _) => ev == e

-- ¿Puede alcanzar un terminal?
partial def canReachTerminal (s : Status) (visited : List Status := []) : Bool :=
  if terminal.contains s then true
  else if visited.contains s then false
  else
    let next := transitions.filterMap fun (_, from_, to_) =>
      if from_ == s then some to_ else none
    next.any (canReachTerminal · (s :: visited))

end Nubecita
""")

    return "\n".join(lines)


def main():
    output_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "formal", "lean", "Nubecita", "Generated.lean"
    )

    new_content = generate_lean_code()

    if "--check" in sys.argv:
        # Modo check: verificar que el archivo existente coincide
        if not os.path.exists(output_path):
            print(f"ERROR: {output_path} no existe")
            sys.exit(1)
        with open(output_path) as f:
            existing = f.read()
        if existing != new_content:
            print(f"DRIFT: {output_path} no coincide con lifecycle.py")
            print("Regenera con: python scripts/export_state_tables.py")
            sys.exit(1)
        print(f"OK: {output_path} está sincronizado")
        sys.exit(0)

    # Modo generar
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w") as f:
        f.write(new_content)
    print(f"Generated: {output_path}")


if __name__ == "__main__":
    main()
