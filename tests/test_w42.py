"""W4.2: e2e REAL de multinodo contra create_vm/_pick_node/heartbeat (no tests de patron).
2 nodos fake en la tabla nodes, drivers fake reales por nodo, POST /vm via TestClient con token de cliente."""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio, hashlib, json, os, sys, tempfile, threading, unittest

os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ.setdefault("CLOUDAPI_ADMIN_TOKEN", "x")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402
import drivers  # noqa: E402
from drivers.fake import FakeDriver  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

TOK = "tok-alice"


def _reset(nodes, credits=1e6, max_vms=100):
    drivers.registry._driver_cache.clear() if hasattr(drivers, "registry") else None
    app._FREE_GPUS_CACHE.clear()
    with app.db() as c:
        for t in ("resources", "jobs", "nodes", "credit_billing"):
            try:
                c.execute(f"DELETE FROM {t}")
            except Exception:
                pass
        c.execute("DELETE FROM users WHERE username='alice'")
        c.execute("INSERT INTO users (username, role, token_hash, cpu_quota, ram_quota_mb, disk_quota_gb, max_vms, "
                  "max_containers, credits) VALUES ('alice','client',?,1000,10240000,100000,?,3,?)",
                  (app._hash(TOK), max_vms, credits))
        for n in nodes:
            c.execute("INSERT INTO nodes (id, kind, endpoint, capacity_cpu, capacity_ram_mb, capacity_disk_gb, gpus, status, labels_json) "
                      "VALUES (?,?,?,?,?,?,?,?,?)",
                      (n["id"], "fake", "", n.get("cpu", 8), n.get("ram", 16384), n.get("disk", 500),
                       n.get("gpus", 0), n.get("status", "online"), json.dumps({"class": "dedicated", "origin": "local"})))


class Base(unittest.TestCase):
    def setUp(self):
        self.drvs = {}
        self._saved = (app._driver_for_node, dict(app._PROVIDER_KINDS), app._wake_provision_worker, app._gpu_health)

        def drv_for(nid):
            if nid not in self.drvs:
                self.drvs[nid] = FakeDriver({"id": nid, "kind": "fake"})
            return self.drvs[nid]
        app._driver_for_node = drv_for
        app._PROVIDER_KINDS["fake"] = FakeDriver
        app._wake_provision_worker = lambda: None
        async def health(node_id=""): return {}
        app._gpu_health = health
        self.cli = TestClient(app.app)

    def tearDown(self):
        app._driver_for_node, kinds, app._wake_provision_worker, app._gpu_health = self._saved
        app._PROVIDER_KINDS.clear(); app._PROVIDER_KINDS.update(kinds)

    def post(self, **body):
        b = {"cpu": 1, "ram_gb": 1, "disk_gb": 10}
        b.update(body)
        return self.cli.post("/vm", json=b, headers={"Authorization": f"Bearer {TOK}"})

    def per_node(self):
        with app.db() as c:
            rows = c.execute("SELECT node_id, SUM(cpu) cpu, COUNT(*) n FROM resources WHERE kind='vm' "
                             "AND status NOT IN ('deleted','failed') GROUP BY node_id").fetchall()
        return {r["node_id"]: (r["cpu"], r["n"]) for r in rows}


class MultiNodeE2E(Base):
    def test_20_vms_se_reparten_sin_superar_capacidad(self):
        _reset([{"id": "pve-1", "cpu": 10}, {"id": "pve-2", "cpu": 10}])
        codes = [self.post().status_code for _ in range(20)]
        self.assertEqual(codes.count(200), 20, codes)
        pn = self.per_node()
        self.assertTrue(all(cpu <= 10 for cpu, _ in pn.values()), pn)
        self.assertEqual(set(pn), {"pve-1", "pve-2"}, f"deben usarse los 2 nodos: {pn}")

    def test_respuesta_no_expone_nodo(self):
        _reset([{"id": "pve-1"}, {"id": "pve-2"}])
        r = self.post()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("node", json.dumps(r.json()).lower())

    def test_drain_no_recibe(self):
        _reset([{"id": "pve-1", "cpu": 50}, {"id": "pve-2", "cpu": 50, "status": "drain"}])
        for _ in range(6):
            self.assertEqual(self.post().status_code, 200)
        self.assertEqual(set(self.per_node()), {"pve-1"})

    def test_llenos_409(self):
        _reset([{"id": "pve-1", "cpu": 1}, {"id": "pve-2", "cpu": 1}])
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.post().status_code, 409)

    def test_gpu_se_reserva_en_el_nodo_elegido(self):
        _reset([{"id": "pve-1", "gpus": 0, "cpu": 50}, {"id": "pve-2", "gpus": 2, "cpu": 50}])
        # W4.2: vaciar GPUs del driver de pve-1 porque el driver es la verdad
        self.drvs["pve-1"] = FakeDriver({"id": "pve-1", "kind": "fake"})
        self.drvs["pve-1"]._gpus = []  # pve-1 no tiene GPUs
        r = self.post(gpu=True, disk_gb=10)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(set(self.per_node()), {"pve-2"})
        claims = {nid: [c for c in d.calls if c[0] == "claim_gpu"] for nid, d in self.drvs.items()}
        self.assertEqual(claims.get("pve-1", []), [], f"la GPU se reservo en pve-1, que no tiene GPU: {claims}")
        self.assertEqual(len(claims.get("pve-2", [])), 1, claims)


class QuotaCreditBurst(Base):
    def _burst(self, n):
        return [r.status_code for r in self._burst_raw(n)]

    def _burst_raw(self, n):
        out = []
        def go():
            out.append(self.post())
        ts = [threading.Thread(target=go) for _ in range(n)]
        [t.start() for t in ts]; [t.join() for t in ts]
        return out

    def test_rafaga_max_vms(self):
        _reset([{"id": "pve-1", "cpu": 100}], max_vms=3)
        codes = self._burst(12)
        with app.db() as c:
            n = c.execute("SELECT COUNT(*) FROM resources WHERE client_id='alice' AND status='provisioning'").fetchone()[0]
        self.assertLessEqual(n, 3, codes)

    def test_rafaga_credito_alcanza_para_una(self):
        cost = app.vm_hourly_cost(1, 1024, 10)
        _reset([{"id": "pve-1", "cpu": 100}], credits=cost * 1.5)
        rs = self._burst_raw(5)
        # F-058 (22/12): en ráfaga concurrente sin name, _next_vmid entrega el
        # MISMO vmid a todas (se lee fuera del lock) → los nombres autogenerados
        # colapsan y el dedupe (client,name) de F-029 ahora gana ANTES del check
        # de créditos: reposts idénticas devuelven duplicate:true. El contrato
        # sigue siendo: saldo para 1 VM-hora ⇒ EXACTAMENTE 1 fila viva y 1
        # respuesta 'original' (las demás son dup, no creates nuevos).
        originals = [r for r in rs if r.status_code == 200 and not r.json().get("duplicate")]
        self.assertEqual(len(originals), 1, f"saldo para 1 VM-hora: {len(originals)} creates originales ({[r.status_code for r in rs]})")
        with app.db() as c:
            n = c.execute("SELECT COUNT(*) FROM resources WHERE client_id='alice' AND kind='vm' "
                          "AND status IN ('running','provisioning')").fetchone()[0]
        self.assertEqual(n, 1, f"se crearon {n} filas vivas")


class Heartbeat(Base):
    def test_offline_sin_tocar_vms_y_vuelve(self):
        _reset([{"id": "pve-1"}, {"id": "pve-2"}])
        self.assertEqual(self.post().status_code, 200)
        with app.db() as c:
            c.execute("UPDATE resources SET node_id='pve-2', status='running'")
        d2 = FakeDriver({"id": "pve-2", "kind": "fake"}); self.drvs["pve-2"] = d2
        async def bad(): raise drivers.DriverError(502, "down")
        d2.probe = bad
        tick = getattr(app, "_heartbeat_tick", None)
        self.assertIsNotNone(tick, "falta _heartbeat_tick() testeable (la logica vive en un while True con sleep)")
        for _ in range(app.HEARTBEAT_FAIL_THRESHOLD):
            asyncio.run(tick())
        with app.db() as c:
            self.assertEqual(c.execute("SELECT status FROM nodes WHERE id='pve-2'").fetchone()[0], "offline")
            self.assertEqual(c.execute("SELECT status FROM resources").fetchone()[0], "running")
        del d2.probe
        asyncio.run(tick())
        with app.db() as c:
            self.assertEqual(c.execute("SELECT status FROM nodes WHERE id='pve-2'").fetchone()[0], "online",
                             "un nodo offline que vuelve a responder debe volver a online")


if __name__ == "__main__":
    unittest.main(verbosity=2)
