import ast
import re
import sys

PVE_FUNCS = {"pve_get", "pve_post", "pve_delete", "pve_put", "pve_get_sync"}
NODE_PATH_PAT = re.compile(r"/nodes/\{")
WORKER_IDENTS = {"INJECT_HOST", "INJECT_TOKEN"}


def _extract_strings(node):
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
    route_strings = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for deco in node.decorator_list:
            if not isinstance(deco, ast.Call):
                continue
            func = deco.func
            if not isinstance(func, ast.Attribute):
                continue
            if not isinstance(func.value, ast.Name) or func.value.id != "app":
                continue
            if deco.args:
                for lineno, txt in _extract_strings(deco.args[0]):
                    route_strings.add((lineno, txt))
    return route_strings


def count_pve_calls(path):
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
    tree = ast.parse(open(path, encoding="utf-8").read(), path)
    fastapi_routes = _get_fastapi_route_strings(tree)
    hits = []
    for node in ast.walk(tree):
        for lineno, txt in _extract_strings(node):
            if NODE_PATH_PAT.search(txt):
                if (lineno, txt) in fastapi_routes:
                    continue
                hits.append((lineno, f"path:/nodes/{{"))
    return sorted(set(hits))


def count_worker_refs(path):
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