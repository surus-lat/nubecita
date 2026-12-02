"""Tests de regresion de la cold review W1 (F-1, F-2, F-3, F-4, F-6, F-7). Uso: python test_w1_review.py"""
import asyncio, importlib, os, sqlite3, sys, tempfile, textwrap

os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ.setdefault("CLOUDAPI_ADMIN_TOKEN", "x")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lifecycle  # noqa: E402

fails = []
def check(name, cond):
    print(("OK  " if cond else "FAIL") + " " + name)
    if not cond:
        fails.append(name)

def mem():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE resources (client_id TEXT, kind TEXT, ref_id TEXT, status TEXT, gpu_mapping TEXT, status_reason TEXT, gone_sweep_count INTEGER DEFAULT 0, cpu INT, ram_mb INT)")
    return c

# F-1: extra_set no puede tocar status ni columnas arbitrarias
c = mem(); c.execute("INSERT INTO resources (client_id,kind,ref_id,status) VALUES ('c1','vm','1','provisioning')")
for bad in ({"status": "deleted"}, {"client_id": "otro"}, {"status=status, client_id": 1}):
    try:
        lifecycle.transition(c, client_id="c1", kind="vm", ref_id="1", event="provision_ok", extra_set=bad)
        check(f"F-1 extra_set {list(bad)} rechazado", False)
    except ValueError:
        check(f"F-1 extra_set {list(bad)} rechazado", True)
check("F-1 estado intacto tras rechazos", c.execute("SELECT status FROM resources").fetchone()[0] == "provisioning")

# F-7: container_set no resucita deleted
c = mem(); c.execute("INSERT INTO resources (client_id,kind,ref_id,status) VALUES ('c1','container','j','deleted')")
check("F-7 stop sobre deleted no aplica", lifecycle.container_set(c, client_id="c1", ref_id="j", status="stopped") is False)
check("F-7 sigue deleted", c.execute("SELECT status FROM resources").fetchone()[0] == "deleted")

# F-4: ratchet AST detecta multilinea / concatenacion / f-string
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))
import ratchet_status_writes as rs  # noqa: E402
src = textwrap.dedent('''
    def f(c, s):
        c.execute("""UPDATE resources
                     SET status='running' WHERE x=1""")
        c.execute("UPDATE " + "resources SET status='x'")
        c.execute(f"UPDATE resources SET cpu=1, status='{s}'")
        c.execute("UPDATE resources SET gpu_mapping=NULL")
''')
p = tempfile.mktemp(suffix=".py"); open(p, "w").write(src)
check("F-4 ratchet detecta 3 de 3 evasiones (y no el update sin status)", len(rs.count(p)) == 3)

# Cargar app con DB temporal para F-2/F-3/F-6
import app  # noqa: E402

class Log:
    def __init__(self): self.w = []
    def warning(self, m): self.w.append(m)
    error = info = warning

def seed_running(vmid="501"):
    with app.db() as c:
        c.execute("DELETE FROM resources")
        c.execute("INSERT INTO resources (client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status) VALUES ('c1','vm',?,'v',1,512,8,'running')", (vmid,))

def status(vmid="501"):
    with app.db() as c:
        return c.execute("SELECT status FROM resources WHERE ref_id=?", (vmid,)).fetchone()[0]

async def run_reconcile(fake, n=4):
    orig = app.pve_get
    app.pve_get = fake
    try:
        for _ in range(n):
            await app._reconcile_running_vs_pve(Log())
    finally:
        app.pve_get = orig

# F-2a: PVE caido (HTTPException) 4 sweeps -> sigue running
seed_running()
async def down(path, *a, **k): raise app.HTTPException(502, "pve down")
asyncio.run(run_reconcile(down))
check("F-2 PVE caido x4 no marca deleted", status() == "running")
# F-2b: PVE responde lista vacia (permisos recortados) -> sigue running
seed_running()
async def empty(path, *a, **k): return {"data": []}
asyncio.run(run_reconcile(empty))
check("F-2 lista vacia x4 no marca deleted", status() == "running")
# F-2c: respuesta sin data -> sigue running
seed_running()
async def nodata(path, *a, **k): return {"errors": "permission"}
asyncio.run(run_reconcile(nodata))
check("F-2 respuesta sin data x4 no marca deleted", status() == "running")
# F-2d: control positivo: PVE sano con OTRA vm, la 501 ausente x3 -> deleted
seed_running()
async def other(path, *a, **k): return {"data": [{"type": "qemu", "vmid": 999}]}
asyncio.run(run_reconcile(other, 3))
check("F-2 control: ausente real x3 -> deleted", status() == "deleted")

# F-3: provisioning GPU que no llega a running SIN excepcion -> rollback completo
calls = []
async def fake_create(vmid, client, body, name, ip, mapping_id): return "stopped"
async def fake_release(m): calls.append(("release", m))
async def fake_post(path, data=None, *a, **k): calls.append(("post", path)); return {}
async def fake_delete(path, *a, **k): calls.append(("delete", path)); return {}
async def fake_local(vmid, host_id): pass
async def nosleep(*a, **k): pass
saved = {n: getattr(app, n) for n in ("_create_qemu_gpu_vm", "_release_gpu", "pve_post", "pve_delete", "_sshgw_local_setup", "sshgw_down", "cf_set_ssh_host")}
app._create_qemu_gpu_vm, app._release_gpu, app.pve_post, app.pve_delete = fake_create, fake_release, fake_post, fake_delete
app._sshgw_local_setup = fake_local
app.sshgw_down = lambda *a, **k: calls.append(("sshgw_down",))
app.cf_set_ssh_host = lambda *a, **k: None
with app.db() as c:
    c.execute("DELETE FROM resources")
    c.execute("INSERT INTO resources (client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,gpu_mapping) VALUES ('c1','vm','777','g',1,512,8,'provisioning','gpu-a')")
class B: cpu=1; ram_gb=1; disk_gb=8; image="x"
try:
    asyncio.run(app._provision_vm_bg("c1", 777, "g", "10.20.0.7/16", "h777", True, "gpu-a", B()))
finally:
    for n, f in saved.items(): setattr(app, n, f)
check("F-3 GPU liberada al no llegar a running", ("release", "gpu-a") in calls)
check("F-3 VM destruida en PVE", any(c[0] == "delete" and c[1].endswith("/qemu/777") for c in calls))
check("F-3 sshgw revertido", ("sshgw_down",) in calls)
check("F-3 ledger failed", status("777") == "failed")

# F-6: restart con ledger 'stopped' y PVE que termina running -> ledger running
with app.db() as c:
    c.execute("DELETE FROM resources")
    c.execute("INSERT INTO resources (client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,node_id) VALUES ('c1','vm','601','r',1,512,8,'stopped','pve-1')")
    c.execute("UPDATE users SET credits=100 WHERE username='c1'")
    if not c.execute("SELECT 1 FROM users WHERE username='c1'").fetchone():
        pass
seq = iter(["stopped"] + ["running"] * 30)
async def g(path, *a, **k): return {"data": {"status": next(seq)}}
async def p(path, data=None, *a, **k): return {}
saved = (app.pve_get, app.pve_post, app.asyncio.sleep, app._user_credits, app._require_pve_row)
app.pve_get, app.pve_post, app.asyncio.sleep = g, p, nosleep
app._user_credits = lambda u: 100.0
app._require_pve_row = lambda *a, **k: None
try:
    r = asyncio.run(app._admin_vm_action(601, "restart"))
finally:
    app.pve_get, app.pve_post, app.asyncio.sleep, app._user_credits, app._require_pve_row = saved
check("F-6 restart sobre ledger stopped -> running", status("601") == "running")

if fails:
    print(f"\n{len(fails)} FAIL"); sys.exit(1)
print("\nOK test_w1_review")
