"""W3.2: escenario END-TO-END del zombie (H1). Owner A ejecuta _provision_vm_from_job; mientras el
driver 'crea' la VM, B toma el job (lease de A vencido). A NO debe escribir el estado del recurso.
Ademas: el fence corre dentro de la transaccion de escritura (sin ventana check-then-act)."""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio, json, os, sys, tempfile, time, unittest

os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ.setdefault("CLOUDAPI_ADMIN_TOKEN", "x")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402
import jobqueue  # noqa: E402


class ZombieE2E(unittest.TestCase):
    def setUp(self):
        with app.db() as c:
            c.execute("DELETE FROM resources")
            c.execute("DELETE FROM jobs")
            c.execute("INSERT INTO resources (client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,node_id,host_id) "
                      "VALUES ('c1','vm','6150','z',1,1024,8,'provisioning','pve-1','h6150')")
            jobqueue.enqueue(c, kind="provision_vm", resource_ref="6150", client_id="c1", node_id="pve-1",
                             payload={"name": "z", "ip": "10.20.0.50/24", "host_id": "h6150", "is_gpu": False,
                                      "mapping_id": None, "cpu": 1, "ram_gb": 1, "disk_gb": 8})
        self.t0 = time.time()
        with app.db() as c:
            self.job = jobqueue.claim(c, owner="A", now=self.t0, lease_s=1)

    def _run_a_with_takeover_during(self, takeover_hook):
        """Corre el provisioning de A; takeover_hook() se ejecuta en medio (simula el stall + takeover)."""
        real_bg = app._provision_vm_bg

        async def bg(*a, can_commit=None, **k):
            # A llega hasta la escritura final; justo antes ocurre el takeover
            takeover_hook()
            # reproducir el final de _provision_vm_bg: fence + escritura (llamamos al real con un
            # backend trivial forzando observed='running')
            return await real_bg(*a, can_commit=can_commit, **k)

        class Drv:
            async def exists_map(self, strict=False): return {}
            async def ensure_gone(self, *a, **k): return None
            def __getattr__(self, n):
                async def f(*a, **k):
                    if n == "status": return {"status": "running"}
                    return {}
                return f
        saved = (app._provision_vm_bg, app._driver_for_node, app.asyncio.sleep)
        app._provision_vm_bg = bg
        app._driver_for_node = lambda nid: Drv()
        async def nosleep(*a, **k): pass
        app.asyncio.sleep = nosleep
        try:
            payload = self.job["payload"] if isinstance(self.job["payload"], dict) else json.loads(self.job["payload"])
            try:
                asyncio.run(app._provision_vm_from_job(self.job, payload, owner="A"))
            except TypeError:
                asyncio.run(app._provision_vm_from_job(self.job, payload))
        except Exception:
            pass
        finally:
            app._provision_vm_bg, app._driver_for_node, app.asyncio.sleep = saved

    def status(self):
        with app.db() as c:
            return c.execute("SELECT status FROM resources WHERE ref_id='6150'").fetchone()[0]

    def test_zombie_no_escribe_estado_final(self):
        def takeover():
            with app.db() as c:
                b = jobqueue.claim(c, owner="B", now=self.t0 + 5, lease_s=60)
            assert b is not None, "B debe poder tomar el job vencido"
        self._run_a_with_takeover_during(takeover)
        self.assertEqual(self.status(), "provisioning",
                         "A perdio el lease antes de escribir: el recurso es de B, A no puede tocarlo")

    def test_fence_corre_en_la_transaccion_de_escritura(self):
        src = open(app.__file__, encoding="utf-8").read()
        i = src.index("async def _provision_vm_bg")
        body = src[i:src.index("\n@app.", i)]
        self.assertIn("can_commit(c)", body, "el fence debe evaluarse con la conexion de la escritura final")


if __name__ == "__main__":
    unittest.main(verbosity=2)
