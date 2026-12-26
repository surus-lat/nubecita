"""W3.3: matan los 2 mutantes sobrevivientes de la review W3 (strict en el reintento, cancel de la provision_task)."""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio, os, sys, tempfile, unittest

os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ.setdefault("CLOUDAPI_ADMIN_TOKEN", "x")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402
import drivers  # noqa: E402
import jobqueue  # noqa: E402


class RetryStrict(unittest.TestCase):
    def test_backend_caido_en_reintento_no_crea(self):
        calls = []

        class Drv:
            async def exists_map(self, strict=False):
                if strict:
                    raise drivers.DriverError(502, "pve down")
                return {}  # el modo laxo miente: "no existe nada"
            async def ensure_gone(self, *a, **k): calls.append("ensure_gone")
            def __getattr__(self, n):
                async def f(*a, **k): calls.append(n); return {}
                return f

        created = []
        saved = (app._driver_for_node, app._provision_vm_bg)
        app._driver_for_node = lambda nid: Drv()
        async def bg(*a, **k): created.append(a[1])
        app._provision_vm_bg = bg
        job = {"id": 1, "resource_ref": "6160", "client_id": "c1", "node_id": "pve-1"}
        payload = {"name": "r", "ip": "10.20.0.60/24", "host_id": "h", "is_gpu": False, "mapping_id": None,
                   "cpu": 1, "ram_gb": 1, "disk_gb": 8}
        try:
            with self.assertRaises(Exception):
                asyncio.run(app._provision_vm_from_job(job, payload, owner="A"))
        finally:
            app._driver_for_node, app._provision_vm_bg = saved
        self.assertEqual(created, [], "con el backend caido el reintento NO debe crear la VM")


class CancelOnLeaseLoss(unittest.TestCase):
    def test_perder_lease_cancela_la_provision_task(self):
        saved = jobqueue.renew
        jobqueue.renew = lambda *a, **k: False
        state = {}

        async def scenario():
            async def long_provision():
                try:
                    await asyncio.sleep(10)
                    state["finished"] = True
                except asyncio.CancelledError:
                    state["cancelled"] = True
                    raise
            t = asyncio.create_task(long_provision())
            r = asyncio.create_task(app._renew_lease_loop(1, "A", 3.0, 0.01, t))
            try:
                await r
            except asyncio.CancelledError:
                pass
            try:
                await t
            except asyncio.CancelledError:
                pass

        try:
            asyncio.run(scenario())
        finally:
            jobqueue.renew = saved
        self.assertTrue(state.get("cancelled"), "al perder el lease la provision_task debe cancelarse")
        self.assertNotIn("finished", state)


if __name__ == "__main__":
    unittest.main(verbosity=2)
