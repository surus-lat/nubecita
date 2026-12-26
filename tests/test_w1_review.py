"""Tests de regresion de la cold review W1 (F-1, F-2, F-3, F-4, F-6, F-7). Uso: python test_w1_review.py"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio, importlib, os, sqlite3, sys, tempfile, textwrap

os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ.setdefault("CLOUDAPI_ADMIN_TOKEN", "x")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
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
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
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
import drivers  # noqa: E402

class Log:
    def __init__(self): self.w = []
    def warning(self, m): self.w.append(m)
    error = info = warning

def seed_running(vmid="501"):
    with app.db() as c:
        c.execute("DELETE FROM resources")
        c.execute("INSERT INTO resources (client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,node_id) VALUES ('c1','vm',?,'v',1,512,8,'running','pve-1')", (vmid,))

def status(vmid="501"):
    with app.db() as c:
        return c.execute("SELECT status FROM resources WHERE ref_id=?", (vmid,)).fetchone()[0]


class FakeDriverF2:
    """Fake driver para F-2 que simula comportamiento del backend."""
    def __init__(self, behavior):
        self._behavior = behavior  # 'down', 'empty', 'nodata', 'other'
        self.node_id = "pve-1"
        self.kind = "fake"

    async def exists_map(self, strict=False):
        if self._behavior == "down":
            raise drivers.DriverError(502, "pve down")
        if self._behavior == "empty":
            return {}  # Lista vacia
        if self._behavior == "nodata":
            if strict:
                raise drivers.DriverError(502, "sin data")
            return {}
        if self._behavior == "other":
            return {"999": "qemu"}  # Solo otra VM, no la 501
        return {}


async def run_reconcile_f2(behavior, n=4):
    drv = FakeDriverF2(behavior)
    orig = app._driver_for_node
    app._driver_for_node = lambda nid: drv
    try:
        for _ in range(n):
            await app._reconcile_running_vs_pve(Log())
    finally:
        app._driver_for_node = orig


# F-2a: PVE caido (DriverError) 4 sweeps -> sigue running
seed_running()
asyncio.run(run_reconcile_f2("down"))
check("F-2 PVE caido x4 no marca deleted", status() == "running")
# F-2b: PVE responde lista vacia (permisos recortados) -> sigue running
seed_running()
asyncio.run(run_reconcile_f2("empty"))
check("F-2 lista vacia x4 no marca deleted", status() == "running")
# F-2c: respuesta sin data -> sigue running
seed_running()
asyncio.run(run_reconcile_f2("nodata"))
check("F-2 respuesta sin data x4 no marca deleted", status() == "running")
# F-2d: control positivo: PVE sano con OTRA vm, la 501 ausente x3 -> deleted
seed_running()
asyncio.run(run_reconcile_f2("other", 3))
check("F-2 control: ausente real x3 -> deleted", status() == "deleted")

# F-3: provisioning GPU que no llega a running SIN excepcion -> rollback completo
calls = []


class FakeDriverF3:
    """Fake driver para F-3."""
    def __init__(self):
        self.node_id = "pve-1"
        self.kind = "fake"

    async def stop(self, vmid, kind=""):
        calls.append(("stop", vmid, kind))

    async def destroy(self, vmid, kind=""):
        calls.append(("destroy", vmid, kind))

    async def ensure_gone(self, vmid, kind=""):
        calls.append(("ensure_gone", vmid, kind))


async def fake_create(vmid, client, body, name, ip, mapping_id, node_id="pve-1"):
    return "stopped"


async def fake_release(m, node_id=""):
    calls.append(("release", m, node_id))


async def fake_local(vmid, host_id):
    pass


async def nosleep(*a, **k):
    pass


saved = {n: getattr(app, n) for n in ("_create_qemu_gpu_vm", "_release_gpu", "_sshgw_local_setup", "sshgw_down", "cf_set_ssh_host", "_driver_for_node")}
app._create_qemu_gpu_vm = fake_create
app._release_gpu = fake_release
app._sshgw_local_setup = fake_local
app.sshgw_down = lambda *a, **k: calls.append(("sshgw_down",))
app.cf_set_ssh_host = lambda *a, **k: None
app._driver_for_node = lambda nid: FakeDriverF3()
with app.db() as c:
    c.execute("DELETE FROM resources")
    c.execute("INSERT INTO resources (client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,gpu_mapping,node_id) VALUES ('c1','vm','777','g',1,512,8,'provisioning','gpu-a','pve-1')")


class B:
    cpu = 1
    ram_gb = 1
    disk_gb = 8
    image = "x"


try:
    asyncio.run(app._provision_vm_bg("c1", 777, "g", "10.20.0.7/16", "h777", True, "gpu-a", B()))
finally:
    for n, f in saved.items():
        setattr(app, n, f)
# W4.2: _release_gpu ahora recibe node_id
check("F-3 GPU liberada al no llegar a running", any(c[:2] == ("release", "gpu-a") for c in calls))
# F-052 (20/12): el rollback usa ensure_gone (stop+espera+destroy encapsulados)
# en vez de stop→destroy pegados, que tenía race con PVE ('container is running').
has_gone = any(c[0] == "ensure_gone" and c[1] == 777 for c in calls)
check("F-3 VM limpiada via driver (ensure_gone)", has_gone)
check("F-3 sshgw revertido", ("sshgw_down",) in calls)
check("F-3 ledger failed", status("777") == "failed")

# F-6: restart con ledger 'stopped' y PVE que termina running -> ledger running


class FakeDriverF6:
    """Fake driver para F-6."""
    def __init__(self):
        self.node_id = "pve-1"
        self.kind = "fake"
        self._seq = iter(["stopped"] + ["running"] * 30)

    async def status(self, vmid, kind=""):
        return {"status": next(self._seq)}

    async def start(self, vmid, kind=""):
        pass

    async def stop(self, vmid, kind=""):
        pass

    async def restart(self, vmid, kind=""):
        pass


with app.db() as c:
    c.execute("DELETE FROM resources")
    c.execute("INSERT INTO resources (client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,node_id) VALUES ('c1','vm','601','r',1,512,8,'stopped','pve-1')")
    c.execute("UPDATE users SET credits=100 WHERE username='c1'")
    if not c.execute("SELECT 1 FROM users WHERE username='c1'").fetchone():
        pass
saved = (app._driver_for_node, app._driver_for_resource, app.asyncio.sleep, app._user_credits, app._require_pve_row)
drv_f6 = FakeDriverF6()
app._driver_for_node = lambda nid: drv_f6
app._driver_for_resource = lambda row: drv_f6
app.asyncio.sleep = nosleep
app._user_credits = lambda u: 100.0
app._require_pve_row = lambda *a, **k: None
try:
    r = asyncio.run(app._admin_vm_action(601, "restart"))
finally:
    app._driver_for_node, app._driver_for_resource, app.asyncio.sleep, app._user_credits, app._require_pve_row = saved
check("F-6 restart sobre ledger stopped -> running", status("601") == "running")

if fails:
    print(f"\n{len(fails)} FAIL"); sys.exit(1)
print("\nOK test_w1_review")
