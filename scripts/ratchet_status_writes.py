"""Ratchet AST (F-4): cuenta strings SQL que hacen UPDATE resources ... SET ... status,
juntando constantes y f-strings adyacentes, sin importar saltos de línea.

Uso: python scripts/ratchet_status_writes.py <app.py> -> imprime N y exit 0
"""
import ast
import re
import sys

PAT = re.compile(r"UPDATE\s+resources\b.*?\bSET\b[^;]*?\bstatus\s*=", re.I | re.S)


def _flat(node):
    """Texto estático de un nodo string (Constant, JoinedStr, BinOp '+')."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_flat(v) if not isinstance(v, ast.FormattedValue) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _flat(node.left), _flat(node.right)
        if a is not None and b is not None:
            return a + b
    return None


def count(path):
    tree = ast.parse(open(path, encoding="utf-8").read(), path)
    hits = []
    seen = set()
    for node in ast.walk(tree):
        txt = _flat(node)
        if txt and PAT.search(txt):
            # evitar doble conteo de sub-nodos de un BinOp ya contado
            key = (node.lineno, node.col_offset)
            if any(isinstance(node, ast.Constant) and (node.lineno, node.col_offset) != k and k[0] == node.lineno for k in seen):
                continue
            seen.add(key)
            hits.append(node.lineno)
    # un BinOp y sus Constant hijas pueden matchear ambos: dedupe por línea
    return sorted(set(hits))


if __name__ == "__main__":
    lines = count(sys.argv[1])
    print(len(lines), " ".join(map(str, lines)))
