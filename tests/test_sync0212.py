"""Regresion caos 02/12: vmid reciclado (filas 'deleted'/'failed' viejas del mismo ref_id).
El provisioning nuevo NO debe destruir la VM recien creada ni tocar filas historicas."""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio, os, sys, tempfile, unittest

os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ.setdefault("CLOUDAPI_ADMIN_TOKEN", "x")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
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


class BakedTemplateNoEsHuerfana(unittest.TestCase):
    """Regresion 19/12 (prod 20:15 UTC): el startup reconcile DESTRUYO la
    plantilla horneada 6100 (bake done) porque el pool rotativo solo dejaba
    filas 'deleted' viejas de ese vmid en el ledger -> deploy de AI endpoint
    cayo a PVE 500. reconcile_deleted_vms debe excluirla."""

    def setUp(self):
        with app.db() as c:
            c.execute("DELETE FROM resources")
            c.execute("CREATE TABLE IF NOT EXISTS ai_baked_templates ("
                      "image_id TEXT PRIMARY KEY, template_vmid INTEGER DEFAULT 0, "
                      "builder_vmid INTEGER DEFAULT 0, node_id TEXT, status TEXT, "
                      "error TEXT DEFAULT '', created_at REAL, updated_at REAL)")
            c.execute("DELETE FROM ai_baked_templates")
            c.execute("INSERT INTO resources (client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,node_id,host_id) "
                      "VALUES ('c1','vm','6100','old-pool',1,1024,8,'deleted','pve-1','h6100')")
        self.gone = []
        self.saved = {}
        for n in ("_pve_existing_in_range", "_pve_ensure_gone"):
            if hasattr(app, n):
                self.saved[n] = getattr(app, n)

        async def fake_existing(strict=False, node_id="pve-1"):
            return {"6100": "qemu"}

        async def fake_gone(kind, vmid, node_id="pve-1"):
            self.gone.append((kind, vmid))

        app._pve_existing_in_range = fake_existing
        app._pve_ensure_gone = fake_gone

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(app, n, v)

    def _bake(self, status="done", tpl=6100, builder=6100):
        with app.db() as c:
            c.execute("INSERT INTO ai_baked_templates "
                      "(image_id,template_vmid,builder_vmid,node_id,status,error,created_at,updated_at) "
                      "VALUES ('img-test',?,?,'pve-1',?,'',0,0)", (tpl, builder, status))

    def test_plantilla_horneada_sobrevive(self):
        self._bake()
        r = asyncio.run(app.reconcile_deleted_vms())
        self.assertEqual(self.gone, [], "destruyo la plantilla horneada: %r" % (r,))
        self.assertEqual(r["borradas"], [])

    def test_vmid_horneado_en_baking_sobrevive(self):
        self._bake(status="baking", tpl=0, builder=6100)
        r = asyncio.run(app.reconcile_deleted_vms())
        self.assertEqual(self.gone, [], "destruyo el builder en bake: %r" % (r,))

    def test_vmid_no_horneado_si_se_destruye(self):
        self._bake(tpl=9999, builder=9999)  # horneado de OTRO vmid: no protege 6100
        r = asyncio.run(app.reconcile_deleted_vms())
        self.assertEqual(self.gone, [("qemu", 6100)], "no destruyo un huerfano real")


if __name__ == "__main__":
    unittest.main()
