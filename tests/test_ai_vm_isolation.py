"""Aislamiento AI endpoints / VMs (20/12/2026).

La VM que soporta un AI endpoint (resources.managed_by='ai:<endpoint>')
no es una VM de cliente:
  - GET /vm no la lista;
  - GET /vm/{id} → 404 (anti-enumeracion, igual que una VM inexistente);
  - POST /vm/{id}/start|stop y DELETE /vm/{id} → 422 con puntero a
    /ai/endpoints/{id} (la API generica no puede mantener consistentes
    las dos filas; solo el backend AI sabe).
El endpoint tiene ademas su propia ruta de arranque
(POST /ai/endpoints/{id}/start) que levanta su VM de soporte y espera
al motor, reutilizando el mecanismo de provisioning (estado transitorio
'starting', abortable con stop).

Harness clonado de test_ai_endpoints_backend.py (mismas env vars).
"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio
import json
import os
import tempfile
import time
import unittest
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="nubecita_ai_iso_")
_REGISTRY = os.path.join(_TMP, "registry")
os.makedirs(_REGISTRY)
os.environ["CLOUDAPI_DB"] = os.path.join(_TMP, "cloud.db")
os.environ["FEDERATION_DB"] = os.path.join(_TMP, "federation.db")
os.environ["NUBECITA_AI_IMAGE_REGISTRY"] = _REGISTRY
with open(os.path.join(_REGISTRY, "manifest.json"), "w", encoding="utf-8") as f:
    json.dump({"images": [{
        "id": "demo",
        "name": "Demo",
        "image": "nubecita/demo:latest",
        "engine": "llama.cpp",
        "model": "demo",
        "cpu": 1,
        "ram_mb": 1024,
        "disk_gb": 10,
    }]}, f)

from fastapi import HTTPException  # noqa: E402
import app  # noqa: E402
import ai_endpoints_backend as ai  # noqa: E402

CLIENT_ID = "7"  # clients.id es TEXT; el backend compara a nivel Python
CLIENT = {"id": CLIENT_ID, "role": "client"}
INTERNAL = {"id": CLIENT_ID, "_ai_internal": True}


def _insert_resource(vmid, managed_by=""):
    with app.db() as c:
        cols = [r[1] for r in c.execute("PRAGMA table_info(resources)")]
        data = {"client_id": CLIENT_ID, "kind": "vm", "ref_id": str(vmid),
                "name": "vm-" + str(vmid), "status": "stopped", "host_id": ""}
        if "managed_by" in cols:
            data["managed_by"] = managed_by
        names = ",".join(data)
        marks = ",".join("?" * len(data))
        c.execute("INSERT INTO resources (%s) VALUES (%s)" % (names, marks),
                  tuple(data.values()))


def _insert_endpoint(status="stopped", vmid=6101):
    now = time.time()
    with app.db() as c:
        cols = [r[1] for r in c.execute("PRAGMA table_info(ai_endpoints)")]
        data = {"id": "ep-iso1", "client_id": CLIENT_ID, "name": "iso",
                "image_id": "demo", "image": "nubecita/demo:latest",
                "engine": "llama.cpp", "model": "demo", "api": "openai",
                "port": 8080, "node_id": "pve-1", "host_port": 8830,
                "cpu": 1, "ram_mb": 1024, "disk_gb": 10, "gpu": 0,
                "gpu_model": "", "api_key_hash": "h", "status": status,
                "error": "", "autostop_minutes": 15,
                "last_request_at": None, "running_at": 0,
                "created_at": now, "updated_at": now}
        if "vmid" in cols:
            data["vmid"] = vmid
        names = ",".join(data)
        marks = ",".join("?" * len(data))
        c.execute("INSERT INTO ai_endpoints (%s) VALUES (%s)" % (names, marks),
                  tuple(data.values()))


class AIVMIsolationTest(unittest.TestCase):
    def setUp(self):
        with app.db() as c:
            c.execute("DELETE FROM resources WHERE client_id=?", (CLIENT_ID,))
            c.execute("DELETE FROM ai_endpoints WHERE client_id=?", (CLIENT_ID,))

    # ── la API generica /vm no expone las VMs de soporte ────────────────

    def test_list_vms_hides_ai_managed_vms(self):
        _insert_resource(6100)
        _insert_resource(6101, managed_by="ai:ep-x")
        out = app.list_vms(request=None, response=None, client=CLIENT)
        refs = [str(r["ref_id"]) for r in out]
        self.assertIn("6100", refs)
        self.assertNotIn("6101", refs)

    def test_get_vm_404_for_ai_managed(self):
        _insert_resource(6101, managed_by="ai:ep-x")
        with self.assertRaises(HTTPException) as cm:
            app.get_vm(6101, client=CLIENT)
        self.assertEqual(cm.exception.status_code, 404)

    def test_start_stop_reject_ai_managed_vms(self):
        _insert_resource(6101, managed_by="ai:ep-x")
        with mock.patch.object(app, "_admin_vm_action", mock.AsyncMock()) as m:
            for fn in (app.client_vm_start, app.client_vm_stop):
                with self.assertRaises(HTTPException) as cm:
                    asyncio.run(fn(6101, CLIENT))
                self.assertEqual(cm.exception.status_code, 422)
            m.assert_not_awaited()

    def test_delete_rejects_ai_managed_vm(self):
        _insert_resource(6101, managed_by="ai:ep-x")
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(app.delete_vm(6101, CLIENT))
        self.assertEqual(cm.exception.status_code, 422)

    # ── el arranque es del endpoint, no de /vm ──────────────────────────

    def test_start_route_registered(self):
        # FastAPI 0.139 incluye routers como objetos _IncludedRouter (anidados,
        # no planos en app.routes): la prueba end-to-end es que la ruta exista
        # detras del auth — 401 (falta token) prueba registro; un 404
        # {"detail":"Not Found"} significaria ruta inexistente.
        from fastapi.testclient import TestClient
        c = TestClient(app.app)
        r = c.post("/ai/endpoints/ep-nope/start")
        self.assertEqual(r.status_code, 401, r.text)
        r2 = c.post("/ai/endpoints/ep-nope/stop")
        self.assertEqual(r2.status_code, 401, r2.text)

    def test_start_boots_vm_waits_and_marks_running(self):
        _insert_endpoint("stopped")

        async def fake_wait(endpoint_id, node_id, host_port, upstream_host="",
                            health_path="/health", vmid=0):
            self.assertEqual((node_id, host_port, vmid), ("pve-1", 8830, 6101))
            ai._update_endpoint(endpoint_id, status="running", running_at=123.0)

        with mock.patch.object(app, "client_vm_start", mock.AsyncMock()) as start_mock, \
             mock.patch.object(ai, "_wait_for_ai_vm_endpoint", fake_wait), \
             mock.patch.object(ai, "_prepare_vm_bootstrap",
                               lambda eid: {"health_path": "/health"}):
            out = asyncio.run(ai._start_impl("ep-iso1", CLIENT))
        self.assertEqual(out["status"], "running")
        # la llamada interna a /vm lleva el marcador y salta el guard
        start_mock.assert_awaited_once_with(6101, INTERNAL)
        with app.db() as c:
            row = c.execute("SELECT status,last_request_at,running_at "
                            "FROM ai_endpoints WHERE id='ep-iso1'").fetchone()
        self.assertEqual(row["status"], "running")
        # autostop cuenta desde running_at: last_request_at queda NULL
        self.assertIsNone(row["last_request_at"])
        self.assertEqual(row["running_at"], 123.0)

    def test_start_failure_reverts_to_stopped(self):
        _insert_endpoint("stopped")

        async def boom(*a, **k):
            raise RuntimeError("engine mudo")

        with mock.patch.object(app, "client_vm_start", mock.AsyncMock()), \
             mock.patch.object(ai, "_wait_for_ai_vm_endpoint", boom), \
             mock.patch.object(ai, "_prepare_vm_bootstrap", lambda eid: {}):
            with self.assertRaises(HTTPException) as cm:
                asyncio.run(ai._start_impl("ep-iso1", CLIENT))
        self.assertEqual(cm.exception.status_code, 502)
        # revierte a 'stopped' (reanudable), no a 'failed'
        self.assertEqual(ai._endpoint_status("ep-iso1"), "stopped")
        with app.db() as c:
            row = c.execute("SELECT error FROM ai_endpoints "
                            "WHERE id='ep-iso1'").fetchone()
        self.assertIn("reintentá", row["error"])
        self.assertNotIn("engine mudo", row["error"])

    def test_start_rejects_non_stopped_states(self):
        _insert_endpoint("provisioning")
        with mock.patch.object(app, "client_vm_start", mock.AsyncMock()) as m:
            with self.assertRaises(HTTPException) as cm:
                asyncio.run(ai._start_impl("ep-iso1", CLIENT))
        self.assertEqual(cm.exception.status_code, 409)
        m.assert_not_awaited()

    def test_start_running_is_idempotent(self):
        _insert_endpoint("running")
        with mock.patch.object(app, "client_vm_start", mock.AsyncMock()) as m:
            out = asyncio.run(ai._start_impl("ep-iso1", CLIENT))
        self.assertEqual(out["status"], "running")
        m.assert_not_awaited()

    def test_stop_allows_starting_and_carries_marker(self):
        _insert_endpoint("starting")
        with mock.patch.object(app, "client_vm_stop", mock.AsyncMock()) as stop_mock:
            out = asyncio.run(ai._stop_impl("ep-iso1", CLIENT))
        self.assertEqual(out["status"], "stopped")
        stop_mock.assert_awaited_once_with(6101, INTERNAL)


if __name__ == "__main__":
    unittest.main()