"""Ratchet AST (W2): cuenta llamadas a pve_get/pve_post/pve_delete/pve_put/pve_get_sync
y strings con '/nodes/{' fuera de drivers/proxmox.py.

Uso: python scripts/ratchet_pve_calls.py <file.py> -> imprime líneas que violan
"""
import ast
import re
import sys

PVE_FUNCS = {"pve_get", "pve_post", "pve_delete", "pve_put", "pve_get_sync"}
NODE_PATH_PAT = re.compile(r"/nodes/\{")
# Patrón para rutas FastAPI que NO son llamadas a PVE
FASTAPI_ROUTE_PAT = re.compile(r"^/admin/nodes/\{|^/nodes/\{node_id")


def _extract_strings(node):
    """Extrae strings de un nodo (Constant, JoinedStr, BinOp)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [(node.lineno, node.value)]
    if isinstance(node, ast.JoinedStr):
        txt = "".join(
            v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{}"
            for v in node.values
        )
        return [(node.lineno, txt)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _extract_strings(node.left) + _extract_strings(node.right)
    return []


def count_pve_calls(path):
    """Cuenta llamadas a pve_* functions."""
    tree = ast.parse(open(path, encoding="utf-8").read(), path)
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = None
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            if name in PVE_FUNCS:
                hits.append((node.lineno, f"call:{name}"))
    return hits


def count_node_paths(path):
    """Cuenta strings con /nodes/{ pattern (excluyendo rutas FastAPI)."""
    tree = ast.parse(open(path, encoding="utf-8").read(), path)
    hits = []
    for node in ast.walk(tree):
        for lineno, txt in _extract_strings(node):
            if NODE_PATH_PAT.search(txt):
                # Ignorar rutas FastAPI (decoradores @app.*)
                if FASTAPI_ROUTE_PAT.search(txt):
                    continue
                hits.append((lineno, f"path:/nodes/{{"))
    return sorted(set(hits))


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "app.py"
    calls = count_pve_calls(path)
    paths = count_node_paths(path)
    
    all_hits = sorted(set(calls + paths), key=lambda x: x[0])
    
    for lineno, kind in all_hits:
        print(f"{path}:{lineno} {kind}")
    
    print(f"Total: {len(all_hits)} (calls: {len(calls)}, paths: {len(paths)})")
    return len(all_hits)


if __name__ == "__main__":
    sys.exit(main())
