"""Warm pool de endpoints IA GPU: flag, CAS de acquire, adopción y limpieza.

Sin nodos reales ni Docker: el driver se fakea y la confirmación de salud de
la VM warm se stubbsea (salvo el test de _confirm_healthy, que usa un servidor
HTTP local). Mismo patrón que test_ai_endpoints_backend.py: env vars a rutas
temporales ANTES de `import app` (el import corre ai_warm_pool.install()).

Los vmids de test viven en 9101-9199 (fuera del rango real 6100+) y los
endpoint ids empiezan con 'ep-wp-' para no chocar con otras suites.
"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio
import os
import secrets
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

_TMP = tempfile.mkdtemp(prefix="nubecita_warm_pool_")
os.environ["CLOUDAPI_DB"] = os.path.join(_TMP, "cloud.db")
os.environ["FEDERATION_DB"] = os.path.join(_TMP, "federation.db")

import app  # noqa: E402  (el import corre ai_warm_pool.install(): crea ai_warm_pool)
import ai_endpoints_backend as aib  # noqa: E402
import ai_warm_pool as wp  # noqa: E402

_CLIENT = {"id": "wp-client-" + secrets.token_hex(4), "role": "admin"}
_SPEC = SimpleNamespace(id="gpu-img-test", gpu=True, gpu_model="RTX A5000",
                        port=8080, health_path="/health", cpu=4, ram_mb=8192,
                        disk_gb=115)


class _FakeDrv:
    """Driver fake: status configurable + registro de destrucciones."""

    def __init__(self, status="running", fail=None):
        self.status_result = status
        self.fail = fail
        self.gone = []

    async def status(self, vmid, api):
        if self.fail is not None:
            raise self.fail
        return {"status": self.status_result}

    async def ensure_gone(self, vmid, api):
        self.gone.append(int(vmid))
        return {"status": "deleted"}


def _insert_warm(vmid, status="ready", image_id="gpu-img-test",
                 ip="10.20.9.2/24", mapping="map-test-1", node_id="pve-1"):
    now = time.time()
    with app.db() as c:
        c.execute("INSERT OR REPLACE INTO ai_warm_pool "
                  "(vmid, image_id, node_id, ip, gpu_mapping, status, error,"
                  " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                  (vmid, image_id, node_id, ip, mapping, status, "", now, now))


def _new_endpoint():
    ep_id = "ep-wp-" + secrets.token_hex(6)
    now = time.time()
    with app.db() as c:
        c.execute(
            "INSERT INTO ai_endpoints (id, client_id, name, image_id, image, engine,"
            " model, api, port, cpu, ram_mb, disk_gb, gpu, gpu_model, api_key_hash,"
            " status, autostop_minutes, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ep_id, _CLIENT["id"], "wp-" + secrets.token_hex(4), _SPEC.id,
             "nubecita/gpu-test:latest", "llama.cpp", "test", "responses", 8080,
             4, 8192, 115, 1, "RTX A5000", "hash-" + ep_id, "provisioning", 15,
             now, now))
    return ep_id


class WarmPoolTest(unittest.TestCase):
    """Re-apunta app.DB a una DB privada de la clase.

    Las otras suites mutan el estado global (test_drivers hace reload de app
    y hace pop de CLOUDAPI_DB; el registry se lee del env en cada operación),
    así que esta clase se aísla: DB propia + esquemas creados con los mismos
    install() que usa el arranque real.
    """

    @classmethod
    def setUpClass(cls):
        cls._prev_db = app.DB
        # El pool es opt-in (default 0 = desactivado): estos tests lo ejercitan,
        # así que lo habilitan a nivel de clase y restauran el valor al salir.
        cls._prev_pool_flag = os.environ.get("NUBECITA_AI_WARM_POOL_SIZE")
        os.environ["NUBECITA_AI_WARM_POOL_SIZE"] = "1"
        cls._dir = tempfile.mkdtemp(prefix="nubecita_wp_class_")
        app.DB = os.path.join(cls._dir, "cloud.db")
        # resources la crea el schema de app.py en el arranque (import-time);
        # en esta DB privada se recrea con las columnas que usa el pool.
        with app.db() as c:
            c.execute("""
                CREATE TABLE IF NOT EXISTS resources (
                    client_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    ref_id TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    cpu INTEGER NOT NULL DEFAULT 0,
                    ram_mb INTEGER NOT NULL DEFAULT 0,
                    disk_gb INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT '',
                    host_id TEXT NOT NULL DEFAULT '',
                    gpu_mapping TEXT NOT NULL DEFAULT '',
                    gpu_model TEXT NOT NULL DEFAULT '',
                    node_id TEXT NOT NULL DEFAULT '',
                    interruptible INTEGER NOT NULL DEFAULT 0,
                    managed_by TEXT NOT NULL DEFAULT ''
                )""")
        aib.install(app)  # esquema ai_endpoints + ai_baked_templates
        wp.install(app)   # esquema ai_warm_pool

    @classmethod
    def tearDownClass(cls):
        app.DB = cls._prev_db
        if cls._prev_pool_flag is None:
            os.environ.pop("NUBECITA_AI_WARM_POOL_SIZE", None)
        else:
            os.environ["NUBECITA_AI_WARM_POOL_SIZE"] = cls._prev_pool_flag
        shutil.rmtree(cls._dir, ignore_errors=True)

    def setUp(self):
        # DB privada por clase pero filas persistentes entre tests: se limpian
        # las propias (vmids 9101-9199, endpoints ep-wp-*, imagen gpu-img-test).
        with app.db() as c:
            c.execute("DELETE FROM ai_warm_pool WHERE vmid BETWEEN 9101 AND 9199")
            c.execute("DELETE FROM resources WHERE ref_id BETWEEN '9101' AND '9199'")
            c.execute("DELETE FROM ai_endpoints WHERE id LIKE 'ep-wp-%'")
            c.execute("DELETE FROM ai_baked_templates WHERE image_id='gpu-img-test'")
        wp._warming_images.clear()

    def tearDown(self):
        self.setUp()

    def _patch(self, obj, name, value):
        """Monkeypatch con restauración automática."""
        orig = getattr(obj, name)
        setattr(obj, name, value)
        self.addCleanup(lambda: setattr(obj, name, orig))

    # ── feature flag ──────────────────────────────────────────────────────
    def test_pool_size_flag(self):
        orig = os.environ.get("NUBECITA_AI_WARM_POOL_SIZE")
        try:
            os.environ["NUBECITA_AI_WARM_POOL_SIZE"] = "0"
            self.assertFalse(wp.enabled())
            self.assertEqual(wp.pool_size(), 0)
            os.environ["NUBECITA_AI_WARM_POOL_SIZE"] = "3"
            self.assertTrue(wp.enabled())
            self.assertEqual(wp.pool_size(), 3)
            os.environ["NUBECITA_AI_WARM_POOL_SIZE"] = "basura"
            self.assertEqual(wp.pool_size(), 0)  # fallback al default (pool opt-in)
        finally:
            if orig is None:
                os.environ.pop("NUBECITA_AI_WARM_POOL_SIZE", None)
            else:
                os.environ["NUBECITA_AI_WARM_POOL_SIZE"] = orig

    # ── acquire: CAS ready -> assigned ────────────────────────────────────
    def test_acquire_cas(self):
        _insert_warm(9101, "ready")
        _insert_warm(9102, "ready")
        first = asyncio.run(wp.acquire("gpu-img-test"))
        second = asyncio.run(wp.acquire("gpu-img-test"))
        third = asyncio.run(wp.acquire("gpu-img-test"))
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertIsNone(third)  # no hay más ready
        self.assertNotEqual(first["vmid"], second["vmid"])
        self.assertEqual({first["vmid"], second["vmid"]}, {9101, 9102})
        with app.db() as c:
            rows = {r["vmid"]: r["status"] for r in c.execute(
                "SELECT vmid, status FROM ai_warm_pool WHERE image_id='gpu-img-test'")}
        self.assertEqual(rows, {9101: "assigned", 9102: "assigned"})

    def test_acquire_ignores_no_ready(self):
        _insert_warm(9103, "warming")
        _insert_warm(9104, "assigned")
        self.assertIsNone(asyncio.run(wp.acquire("gpu-img-test")))
        self.assertIsNone(asyncio.run(wp.acquire("otra-imagen")))

    # ── adopción: camino caliente ─────────────────────────────────────────
    def test_try_adopt_happy_path(self):
        ep_id = _new_endpoint()
        _insert_warm(9101, "ready", ip="10.20.9.7/24")
        self._patch(app, "_check_vm_quota", lambda *a, **k: None)
        # Rollback hermético: si algo falla, la limpieza usa el driver fake.
        self._patch(app, "_driver_for_node", lambda node_id: _FakeDrv())

        async def _healthy(*a, **k):
            return True
        self._patch(wp, "_confirm_healthy", _healthy)

        adopted = asyncio.run(wp.try_adopt(_CLIENT, ep_id, _SPEC,
                                           cpu=4, ram_gb=8, disk_gb=115))
        self.assertTrue(adopted)
        with app.db() as c:
            res = c.execute("SELECT * FROM resources WHERE ref_id='9101'").fetchone()
            ep = c.execute("SELECT * FROM ai_endpoints WHERE id=?", (ep_id,)).fetchone()
            pool = c.execute("SELECT * FROM ai_warm_pool WHERE vmid=9101").fetchone()
        self.assertIsNotNone(res)
        self.assertEqual(res["client_id"], _CLIENT["id"])
        self.assertEqual(res["status"], "running")
        self.assertEqual(res["managed_by"], f"ai:{ep_id}")
        self.assertEqual(res["gpu_mapping"], "map-test-1")
        self.assertEqual(res["node_id"], "pve-1")
        self.assertEqual(res["ram_mb"], 8 * 1024)
        self.assertEqual(ep["status"], "running")
        self.assertEqual(int(ep["vmid"]), 9101)
        self.assertEqual(ep["upstream_host"], "10.20.9.7")
        self.assertEqual(int(ep["host_port"]), 8080)
        self.assertEqual(ep["error"], "")
        self.assertEqual(pool["status"], "assigned")

    def test_try_adopt_quota_gate_before_pool(self):
        """Cuota excedida => False SIN tocar el pool (la VM warm sobrevive)."""
        from fastapi import HTTPException
        ep_id = _new_endpoint()
        _insert_warm(9101, "ready")
        self._patch(app, "_check_vm_quota",
                    lambda *a, **k: (_ for _ in ()).throw(HTTPException(403, "cuota")))
        adopted = asyncio.run(wp.try_adopt(_CLIENT, ep_id, _SPEC,
                                           cpu=4, ram_gb=8, disk_gb=115))
        self.assertFalse(adopted)
        with app.db() as c:
            pool = c.execute("SELECT status FROM ai_warm_pool WHERE vmid=9101").fetchone()
            res = c.execute("SELECT COUNT(*) n FROM resources WHERE ref_id='9101'").fetchone()
        self.assertEqual(pool["status"], "ready")  # sigue disponible
        self.assertEqual(res["n"], 0)

    def test_try_adopt_no_warm_falls_back(self):
        ep_id = _new_endpoint()
        self._patch(app, "_check_vm_quota", lambda *a, **k: None)
        self.assertFalse(asyncio.run(wp.try_adopt(
            _CLIENT, ep_id, _SPEC, cpu=4, ram_gb=8, disk_gb=115)))

    def test_try_adopt_disabled_flag(self):
        ep_id = _new_endpoint()
        _insert_warm(9101, "ready")
        orig = os.environ.get("NUBECITA_AI_WARM_POOL_SIZE")
        os.environ["NUBECITA_AI_WARM_POOL_SIZE"] = "0"
        try:
            self.assertFalse(asyncio.run(wp.try_adopt(
                _CLIENT, ep_id, _SPEC, cpu=4, ram_gb=8, disk_gb=115)))
        finally:
            if orig is None:
                os.environ.pop("NUBECITA_AI_WARM_POOL_SIZE", None)
            else:
                os.environ["NUBECITA_AI_WARM_POOL_SIZE"] = orig
        with app.db() as c:
            pool = c.execute("SELECT status FROM ai_warm_pool WHERE vmid=9101").fetchone()
        self.assertEqual(pool["status"], "ready")

    def test_try_adopt_health_fail_rolls_back(self):
        """Adopción con engine insano => resources borrada, pool failed, False."""
        ep_id = _new_endpoint()
        _insert_warm(9101, "ready")
        self._patch(app, "_check_vm_quota", lambda *a, **k: None)
        self._patch(app, "_driver_for_node", lambda node_id: _FakeDrv())

        async def _sick(*a, **k):
            return False
        self._patch(wp, "_confirm_healthy", _sick)

        adopted = asyncio.run(wp.try_adopt(_CLIENT, ep_id, _SPEC,
                                           cpu=4, ram_gb=8, disk_gb=115))
        self.assertFalse(adopted)
        with app.db() as c:
            res = c.execute("SELECT COUNT(*) n FROM resources WHERE ref_id='9101'").fetchone()
            pool = c.execute("SELECT status FROM ai_warm_pool WHERE vmid=9101").fetchone()
        self.assertEqual(res["n"], 0)  # rollback de la fila del cliente
        self.assertEqual(pool["status"], "failed")

    # ── limpieza / reconciliación ─────────────────────────────────────────
    def test_cleanup_warm_destroys_and_releases(self):
        drv = _FakeDrv()
        released = []
        self._patch(app, "_driver_for_node", lambda node_id: drv)

        async def _release(mapping_id, node_id=""):
            released.append(mapping_id)
        self._patch(app, "_release_gpu", _release)

        asyncio.run(wp._cleanup_warm(9101, "map-1", "pve-1"))
        self.assertEqual(drv.gone, [9101])
        self.assertEqual(released, ["map-1"])
        # vmid=0 es no-op (nada que limpiar)
        asyncio.run(wp._cleanup_warm(0, "", "pve-1"))
        self.assertEqual(drv.gone, [9101])

    def test_evict_dead(self):
        # VM muerta (stopped) => liberada + marcada failed.
        _insert_warm(9101, "ready")
        # VM viva => intacta.
        _insert_warm(9102, "ready")
        drv = _FakeDrv(status="stopped")
        released = []
        self._patch(app, "_driver_for_node", lambda node_id: drv)

        async def _release(mapping_id, node_id=""):
            released.append(mapping_id)
        self._patch(app, "_release_gpu", _release)

        asyncio.run(wp._evict_dead())
        with app.db() as c:
            rows = {r["vmid"]: r["status"] for r in c.execute(
                "SELECT vmid, status FROM ai_warm_pool WHERE vmid IN (9101, 9102)")}
        # 9101 muerta; 9102 también la ve 'stopped' (mismo driver fake): ambas
        # se liberan. Para probar el caso vivo se usa un driver por nodo.
        self.assertEqual(rows[9101], "failed")
        self.assertEqual(sorted(drv.gone), [9101, 9102])
        self.assertEqual(released, ["map-test-1", "map-test-1"])

    def test_evict_dead_keeps_running_and_transient(self):
        _insert_warm(9101, "ready")
        drv = _FakeDrv(status="running")
        self._patch(app, "_driver_for_node", lambda node_id: drv)
        asyncio.run(wp._evict_dead())
        with app.db() as c:
            st = c.execute("SELECT status FROM ai_warm_pool WHERE vmid=9101").fetchone()["status"]
        self.assertEqual(st, "ready")  # viva: no se toca
        self.assertEqual(drv.gone, [])

        # Error transitorio (no 404) => no se toca (se reintenta después).
        drv2 = _FakeDrv(fail=RuntimeError("API 500 transitorio"))
        self._patch(app, "_driver_for_node", lambda node_id: drv2)
        asyncio.run(wp._evict_dead())
        with app.db() as c:
            st = c.execute("SELECT status FROM ai_warm_pool WHERE vmid=9101").fetchone()["status"]
        self.assertEqual(st, "ready")
        self.assertEqual(drv2.gone, [])

    # ── health check de la VM warm ────────────────────────────────────────
    def test_confirm_healthy_loaded_true(self):
        class _H(BaseHTTPRequestHandler):
            def do_GET(self):
                raw = b'{"status":"ok","loaded":true}'
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            ok = asyncio.run(wp._confirm_healthy("127.0.0.1", port, "/health", 0, "n"))
            self.assertTrue(ok)
        finally:
            srv.shutdown()
            srv.server_close()

    # ── el loop de mantenimiento llena el pool ────────────────────────────
    def test_maintain_spawns_warm_when_empty(self):
        now = time.time()
        with app.db() as c:
            c.execute("INSERT INTO ai_baked_templates (image_id, template_vmid,"
                      " builder_vmid, node_id, status, error, created_at, updated_at)"
                      " VALUES ('gpu-img-test', 6100, 0, 'pve-1', 'done', '', ?, ?)",
                      (now, now))
        spawned = []

        async def _fake_warm(image_id, template_vmid, node_id, spec):
            spawned.append((image_id, template_vmid, node_id))
        self._patch(wp, "_warm_one", _fake_warm)

        # El registry se lee del env en cada operación (_load_registry); se
        # fakea para no depender del manifiesto global ni contaminar otras
        # suites que corren en el mismo proceso.
        class _FakeRegistry:
            def get(self, image_id):
                return _SPEC if image_id == "gpu-img-test" else None
        self._patch(aib, "_load_registry", lambda: _FakeRegistry())

        # El driver real de un nodo inexistente tiraría transitorio en
        # _evict_dead; se fakea para que el test no dependa del cluster.
        def _transient(node_id):
            raise RuntimeError("API 500 transitorio")
        self._patch(app, "_driver_for_node", _transient)

        # _maintain hace create_task(_warm_one(...)): el task vive en el loop
        # de asyncio.run, así que se le da un tick DENTRO de la misma corrutina.
        async def _run():
            await wp._maintain()
            await asyncio.sleep(0.05)
        asyncio.run(_run())
        self.assertEqual(spawned, [("gpu-img-test", 6100, "pve-1")])

        # Con una VM ready ya en el pool NO se spawnea otra (pool_size=1).
        spawned.clear()
        _insert_warm(9101, "ready")
        asyncio.run(_run())
        self.assertEqual(spawned, [])

    def test_maintain_backoff_skips_recent_failure(self):
        # Un fallo reciente frena los reintentos durante el backoff (default
        # 600 s); vencido, reintenta. Sin esto, un cluster sin GPUs libres
        # reintentaría cada _interval segundos con su stack de excepción.
        now = time.time()
        with app.db() as c:
            c.execute("INSERT INTO ai_baked_templates (image_id, template_vmid,"
                      " builder_vmid, node_id, status, error, created_at, updated_at)"
                      " VALUES ('gpu-img-test', 6100, 0, 'pve-1', 'done', '', ?, ?)",
                      (now, now))
        spawned = []

        async def _fake_warm(image_id, template_vmid, node_id, spec):
            spawned.append((image_id, template_vmid, node_id))
            # Imita el contrato del real: el guard anti-doble-spawn se libera
            # al terminar (acá: al volver de la corrutina fake).
            wp._warming_images.discard(image_id)
        self._patch(wp, "_warm_one", _fake_warm)

        class _FakeRegistry:
            def get(self, image_id):
                return _SPEC if image_id == "gpu-img-test" else None
        self._patch(aib, "_load_registry", lambda: _FakeRegistry())

        def _transient(node_id):
            raise RuntimeError("API 500 transitorio")
        self._patch(app, "_driver_for_node", _transient)

        async def _run():
            await wp._maintain()
            await asyncio.sleep(0.05)
        asyncio.run(_run())
        self.assertEqual(spawned, [("gpu-img-test", 6100, "pve-1")])

        # Fallo hace 10 s: dentro del backoff => NO reintenta (fila failed,
        # sin ready/warming: el único motivo del skip puede ser el backoff).
        spawned.clear()
        _insert_warm(9101, "ready")
        with app.db() as c:
            c.execute("UPDATE ai_warm_pool SET status='failed', updated_at=? "
                      "WHERE vmid=9101", (time.time() - 10,))
        asyncio.run(_run())
        self.assertEqual(spawned, [])

        # Backoff vencido (fallo hace 601 s > 600 s default) => reintenta.
        with app.db() as c:
            c.execute("UPDATE ai_warm_pool SET updated_at=? WHERE vmid=9101",
                      (time.time() - 601,))
        asyncio.run(_run())
        self.assertEqual(spawned, [("gpu-img-test", 6100, "pve-1")])


if __name__ == "__main__":
    unittest.main()