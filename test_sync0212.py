"""Regresion caos 02/12: vmid reciclado (filas 'deleted'/'failed' viejas del mismo ref_id).
El provisioning nuevo NO debe destruir la VM recien creada ni tocar filas historicas."""
import asyncio, os, sys, tempfile, unittest

os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ.setdefault("CLOUDAPI_ADMIN_TOKEN", "x")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app  # noqa: E402
import lifecycle  # noqa: E402


class Drv:
    def __init__(self): self.gone = []
    async def ensure_gone(self, vmid, kind="lxc"): self.gone.append(vmid)
    async def exists_map(self, strict=False): return {}
    def __getattr__(self, n):
        async def f(*a, **k):
            if n == "status": return {"status": "running"}
            return {}
        return f


class RecycledVmid(unittest.TestCase):
    def setUp(self):
        with app.db() as c:
            c.execute("DELETE FROM resources")
            for st in ("deleted", "failed", "deleted"):  # historia del vmid 6177
                c.execute("INSERT INTO resources (client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,node_id,host_id) "
                          "VALUES ('c1','vm','6177','old',1,1024,8,?,'pve-1','hold')", (st,))
            c.execute("INSERT INTO resources (client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,node_id,host_id) "
                      "VALUES ('c1','vm','6177','nueva',1,1024,8,'provisioning','pve-1','h6177')")
        self.drv = Drv()
        self.saved = {n: getattr(app, n) for n in ("_driver_for_node", "sshgw_up", "_sshgw_local_setup",
                                                    "sshgw_down", "cf_del_ssh_host", "cf_set_ssh_host") if hasattr(app, n)}
        self.saved_sleep = app.asyncio.sleep
        app._driver_for_node = lambda nid: self.drv
        async def anoop(*a, **k): return None
        def noop(*a, **k): return None
        app.sshgw_up = anoop; app._sshgw_local_setup = anoop  # sin /opt/sshgw en el sandbox
        app.sshgw_down = noop; app.cf_del_ssh_host = noop; app.cf_set_ssh_host = noop
        app.asyncio.sleep = anoop

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(app, n, v)
        app.asyncio.sleep = self.saved_sleep

    def rows(self):
        with app.db() as c:
            return [r["status"] for r in c.execute("SELECT status FROM resources WHERE ref_id='6177' ORDER BY rowid")]

    def run_bg(self):
        body = app.VMCreate(cpu=1, ram_gb=1, disk_gb=8)
        try:
            asyncio.run(app._provision_vm_bg("c1", 6177, "nueva", "10.20.0.77/24", "h6177", False, None, body,
                                             node={"id": "pve-1", "kind": "pve"}))
        except Exception:
            pass

    def test_provisioning_nuevo_queda_running_y_no_se_destruye(self):
        self.run_bg()
        self.assertEqual(self.rows(), ["deleted", "failed", "deleted", "running"], self.rows())
        self.assertNotIn(6177, self.drv.gone, "destruyó la VM recien creada por leer una fila vieja")

    def test_delete_toca_solo_la_fila_viva(self):
        self.run_bg()
        with app.db() as c:
            lifecycle.transition(c, client_id="c1", kind="vm", ref_id="6177", event="cleanup_failed",
                                 expected="deleted", rowid=-1)
        self.assertEqual(self.rows()[:3], ["deleted", "failed", "deleted"], "reabrió filas historicas")


if __name__ == "__main__":
    unittest.main()
