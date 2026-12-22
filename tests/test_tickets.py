#!/usr/bin/env python3
"""E2E de la ticketera contra una DB de test aislada (uvicorn en puerto efímero).

Fixes aplicados (causa raíz en map-nubecita-B-dry.md §0):
- Puerto efímero (bind a 0 y leer el puerto del socket)
- Health-check valida JSON
- req() tolera body no-JSON
- Login admin usa credenciales admin seed por env (SEED_ADMIN_USER/SEED_ADMIN_PASSWORD)
"""
import json, os, signal, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request

APP = os.environ.get("TEST_APP_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VENV_PYTHON = "/tmp/nubevenv/bin/python"
os.environ.setdefault("CLOUD_DOMAIN", "cloud.test.invalid")


def find_free_port():
    """Encuentra un puerto libre usando bind a 0."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def main():
    tmp = tempfile.mkdtemp(prefix="tickets_test_")
    
    # Puerto efímero
    PORT = find_free_port()
    
    # Credenciales admin seed
    ADMIN_USER = "testadmin"
    ADMIN_PASSWORD = "testadminpw123"
    ADMIN_TOKEN = "admin-tok-" + str(PORT)
    
    env = dict(os.environ)
    env["CLOUDAPI_DB"] = os.path.join(tmp, "test.db")
    env["ADMIN_TOKEN"] = ADMIN_TOKEN
    env["SEED_ADMIN_USER"] = ADMIN_USER
    env["SEED_ADMIN_PASSWORD"] = ADMIN_PASSWORD
    
    # Usar el python del venv si existe, si no python3 del sistema
    python = VENV_PYTHON if os.path.exists(VENV_PYTHON) else "python3"
    
    proc = subprocess.Popen(
        [python, "-m", "uvicorn", "app:app", "--port", str(PORT)],
        cwd=APP, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    rc = 1
    try:
        # Health-check con validación de JSON
        health_ok = False
        for _ in range(30):
            time.sleep(0.5)
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/health", timeout=2) as f:
                    body = f.read()
                    # Validar que es JSON válido
                    data = json.loads(body)
                    if data.get("ok") or "status" in data:
                        health_ok = True
                        break
            except (urllib.error.URLError, json.JSONDecodeError):
                continue
        if proc.poll() is not None:
            print("SERVER DIED:\n" + proc.stdout.read())
            return 1
        if not health_ok:
            print("HEALTH CHECK FAILED: server no respondió JSON válido en /api/health")
            return 1

        failures = []

        def req(path, method="GET", body=None, tok=None):
            """Request helper que tolera body no-JSON."""
            r = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}",
                                       method=method,
                                       data=json.dumps(body).encode() if body is not None else None)
            r.add_header("Content-Type", "application/json")
            if tok:
                r.add_header("Authorization", f"Bearer {tok}")
            try:
                with urllib.request.urlopen(r) as f:
                    raw = f.read()
                    try:
                        return f.status, json.loads(raw)
                    except json.JSONDecodeError:
                        return f.status, {"_raw": raw.decode()[:500]}
            except urllib.error.HTTPError as e:
                raw = e.read() or b"{}"
                try:
                    return e.code, json.loads(raw)
                except json.JSONDecodeError:
                    return e.code, {"_raw": raw.decode()[:500]}

        def check(name, cond, extra=""):
            print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:200]) if extra else ""))
            if not cond:
                failures.append(name)

        admin = ADMIN_TOKEN

        # Login admin (con credenciales seed)
        s, d = req("/api/login", "POST", {"username": ADMIN_USER, "password": ADMIN_PASSWORD})
        check("login admin", s == 200 and d.get("role") == "admin", (s, d))
        
        # Login cliente (semilla demo: test)
        s, d = req("/api/login", "POST", {"username": "test", "password": "test"})
        check("login cliente", s == 200 and d.get("role") == "client", (s, d))
        client = d.get("token", "")

        # sin token
        s, d = req("/tickets")
        check("tickets sin token -> 401", s == 401, s)
        s, d = req("/admin/tickets")
        check("admin tickets sin token -> 403", s == 403, s)

        # crear reporte
        s, d = req("/tickets", "POST",
                  {"title": "VM se queda en provisioning",
                   "description": "creé una VM y sigue en provisioning hace 20 min",
                   "category": "recursos"}, client)
        check("crear ticket", s == 200 and d.get("status") == "open" and d.get("id"), (s, d))
        tid = d.get("id")
        if not tid:
            print("RESULT: FAIL (no ticket creado, abort)")
            return 1

        # validaciones
        s, d = req("/tickets", "POST", {"title": "", "description": "x"}, client)
        check("title vacío -> 400", s == 400, s)
        s, d = req("/tickets", "POST", {"title": "x", "description": ""}, client)
        check("description vacía -> 400", s == 400, s)
        s, d = req("/tickets", "POST", {"title": "x", "description": "y", "category": "noexiste"}, client)
        check("categoría inválida -> bug", s == 200 and d.get("category") == "bug", (s, d))

        # lista propia
        s, d = req("/tickets", "GET", None, client)
        check("lista propia", s == 200 and len(d.get("tickets", [])) >= 1
              and d["tickets"][0]["n_replies"] is not None, (s, d))

        # detalle propio
        s, d = req(f"/tickets/{tid}", "GET", None, client)
        check("detalle propio", s == 200 and d.get("replies") == [], (s, d))

        # aislamiento entre usuarios
        s, d = req("/admin/users", "POST",
                  {"username": "test2", "password": "password123", "role": "client"}, admin)
        check("crear cliente test2", s == 200 and d.get("username") == "test2", (s, d))
        s, d = req("/admin/clients/test2/token", "POST", None, admin)
        check("token test2", s == 200 and d.get("token"), s)
        tok2 = d.get("token", "")
        s, d = req(f"/tickets/{tid}", "GET", None, tok2)
        check("aislamiento: test2 no lee ticket de test", s == 404, (s, d))
        s, d = req(f"/tickets/{tid}/replies", "POST", {"body": "hola"}, tok2)
        check("aislamiento: test2 no responde", s == 404, (s, d))

        # respuesta del cliente
        s, d = req(f"/tickets/{tid}/replies", "POST", {"body": "aca detallo más"}, client)
        check("reply cliente", s == 200, (s, d))
        s, d = req(f"/tickets/{tid}/replies", "POST", {"body": "   "}, client)
        check("reply vacío -> 400", s == 400, s)

        # admin: lista + counts
        s, d = req("/admin/tickets", "GET", None, admin)
        check("admin list", s == 200 and len(d.get("tickets", [])) >= 2
              and d.get("counts", {}).get("open") is not None, (s, d))
        s, d = req("/admin/tickets?status=open", "GET", None, admin)
        check("admin filtro status", s == 200
              and all(t["status"] == "open" for t in d.get("tickets", [])), (s, d))

        # admin: detalle
        s, d = req(f"/admin/tickets/{tid}", "GET", None, admin)
        check("admin detalle con reply", s == 200 and len(d.get("replies", [])) == 1, (s, d))

        # admin: cambio de estado + nota
        s, d = req(f"/admin/tickets/{tid}", "PATCH",
                  {"status": "in_progress", "admin_note": "revisando"}, admin)
        check("admin PATCH estado+nota", s == 200 and d.get("status") == "in_progress"
              and d.get("admin_note") == "revisando", (s, d))
        s, d = req(f"/admin/tickets/{tid}", "PATCH", {"status": "nope"}, admin)
        check("admin estado inválido -> 400", s == 400, s)
        s, d = req(f"/admin/tickets/{tid}", "PATCH", {"admin_note": "nota v2"}, admin)
        check("admin PATCH solo nota", s == 200 and d.get("status") == "in_progress"
              and d.get("admin_note") == "nota v2", (s, d))

        # admin: reply
        s, d = req(f"/admin/tickets/{tid}/replies", "POST", {"body": "lo estamos revisando"}, admin)
        check("admin reply", s == 200 and any(r["username"] == "admin" for r in d.get("replies", [])), (s, d))

        # cliente ve la nota y el reply del admin
        s, d = req(f"/tickets/{tid}", "GET", None, client)
        check("cliente ve admin_note", s == 200 and d.get("admin_note") == "nota v2", (s, d))
        check("cliente ve reply admin", any(r["username"] == "admin" for r in d.get("replies", [])),
              d.get("replies"))

        # cerrar: sin más replies
        s, d = req(f"/admin/tickets/{tid}", "PATCH", {"status": "closed"}, admin)
        check("admin close", s == 200 and d.get("status") == "closed", (s, d))
        s, d = req(f"/tickets/{tid}/replies", "POST", {"body": "sigue mal"}, client)
        check("reply en cerrado -> 400", s == 400, (s, d))

        # admin token malo: 403
        s, d = req(f"/admin/tickets/{tid}", "GET", None, "wrongtok")
        check("admin token malo -> 403", s == 403, s)

        print()
        if failures:
            print(f"RESULT: FAIL ({len(failures)}) -> {', '.join(failures)}")
            return 1
        print(f"RESULT: ALL PASS (db {os.path.join(tmp, 'test.db')}, port {PORT})")
        return 0
    finally:
        try:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
