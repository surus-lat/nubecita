"""Ratchet AST (W2): cuenta llamadas a pve_get/pve_post/pve_delete/pve_put/pve_get_sync
y strings con '/nodes/{' fuera de drivers/proxmox.py.

W2.6 F2-4: La exclusión de rutas FastAPI ahora es por AST (detecta si el string
es el primer argumento de un decorador @app.<método>), no por regex de string.

Uso: python scripts/ratchet_pve_calls.py <file.py> -> imprime líneas que violan
"""
import ast
import re
import sys

PVE_FUNCS = {"pve_get", "pve_post", "pve_delete", "pve_put", "pve_get_sync"}
NODE_PATH_PAT = re.compile(r"/nodes/\{")

# El worker cloud-inject del host (INJECT_HOST/INJECT_TOKEN) es mecanismo de
# un solo backend: su transporte vive en drivers/proxmox.py. Estas referencias
# fuera de drivers/ reintroducen dependencia de un backend puntual en el
# código de producción — el mismo lock-in que ya penaliza este ratchet.
WORKER_IDENTS = {"INJECT_HOST", "INJECT_TOKEN"}

# W2.6: HTTP clients que podrían usarse para bypass fuera de drivers/
HTTP_CLIENT_MODULES = {"httpx", "requests", "urllib.request"}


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


def _get_fastapi_route_strings(tree):
    """Devuelve un set de (lineno, string) que son rutas de decoradores @app.<method>(...)

    W2.6 F2-4: detecta por AST si el string es el primer argumento de un Call cuyo
    func es Attribute sobre `app`, dentro de decorator_list.
    """
    route_strings = set()

    for node in ast.walk(tree):
        # Solo funciones/métodos con decoradores
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for deco in node.decorator_list:
            # Buscamos @app.get("/path"), @app.post("/path"), etc.
            if not isinstance(deco, ast.Call):
                continue
            func = deco.func
            if not isinstance(func, ast.Attribute):
                continue
            # func.value debe ser Name 'app'
            if not isinstance(func.value, ast.Name) or func.value.id != "app":
                continue
            # El primer argumento es la ruta
            if deco.args:
                first_arg = deco.args[0]
                for lineno, txt in _extract_strings(first_arg):
                    route_strings.add((lineno, txt))

    return route_strings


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
    """Cuenta strings con /nodes/{ pattern (excluyendo rutas FastAPI por AST).

    W2.6 F2-4: La exclusión es por AST (decoradores @app.<method>), no por regex.
    Un string "/admin/nodes/{node_id}/qemu/1/status/stop" pasado a httpx CUENTA.
    """
    tree = ast.parse(open(path, encoding="utf-8").read(), path)

    # Obtener strings que son rutas de decoradores FastAPI
    fastapi_routes = _get_fastapi_route_strings(tree)

    hits = []
    for node in ast.walk(tree):
        for lineno, txt in _extract_strings(node):
            if NODE_PATH_PAT.search(txt):
                # Excluir SOLO si es una ruta de decorador FastAPI (por AST)
                if (lineno, txt) in fastapi_routes:
                    continue
                hits.append((lineno, f"path:/nodes/{{"))
    return sorted(set(hits))


def count_worker_refs(path):
    """Cuenta referencias al worker del host (INJECT_HOST/INJECT_TOKEN) fuera
    de drivers/: identificadores y strings que los mencionen.

    El transporte del worker vive en ProxmoxDriver; app.py solo delega vía
    drivers. Si esto vuelve a aparecer fuera de drivers/, el transporte se
    filtró de vuelta al código de producción.
    """
    tree = ast.parse(open(path, encoding="utf-8").read(), path)
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in WORKER_IDENTS:
            hits.append((node.lineno, f"worker:{node.id}"))
        elif isinstance(node, ast.Attribute) and node.attr in WORKER_IDENTS:
            hits.append((node.lineno, f"worker:{node.attr}"))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            for w in WORKER_IDENTS:
                if w in node.value:
                    hits.append((node.lineno, f"worker:{w}"))
                    break
    return sorted(set(hits))


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "app.py"
    calls = count_pve_calls(path)
    paths = count_node_paths(path)
    workers = count_worker_refs(path)

    all_hits = sorted(set(calls + paths + workers), key=lambda x: x[0])
    
    for lineno, kind in all_hits:
        print(f"{path}:{lineno} {kind}")
    
    print(f"Total: {len(all_hits)} (calls: {len(calls)}, paths: {len(paths)}, worker: {len(workers)})")
    return len(all_hits)


if __name__ == "__main__":
    sys.exit(main())
