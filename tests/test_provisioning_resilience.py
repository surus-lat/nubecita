"""Resiliencia del provisioning — caso real 2026-12-18 (deploy GPU colgado).

Tres bugs encadenados dejaron un AI endpoint de GPU en 'provisioning' 3 horas:

1. wait_task comparaba exitstatus contra el literal "FAILED", pero PVE
   reporta ahí el TEXTO del error → una tarea fallida nunca se detectaba y
   cada intento gastaba el timeout entero.
2. _create_qemu_gpu_vm se tragaba el fallo de start (except DriverError:
   pass) → el flujo seguía como si la VM hubiera arrancado.
3. _wait_for_ai_vm_endpoint nunca comprobaba que la VM siguiera viva →
   sondeó un engine imposible durante el timeout entero (10800s en prod).

Este archivo fija los tres fixes.
"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="nubecita_prov_res_")
os.environ["CLOUDAPI_DB"] = os.path.join(_TMP, "cloud.db")
os.environ["FEDERATION_DB"] = os.path.join(_TMP, "federation.db")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app  # noqa: E402
import ai_endpoints_backend as aib  # noqa: E402
from drivers.base import DriverError  # noqa: E402
from drivers.proxmox import ProxmoxDriver  # noqa: E402
from fastapi import HTTPException  # noqa: E402


# F-063(b) 2026-12-24: los helpers de GPU de stop/start hablan con PVE real;
# en los tests de flujos de provisioning se neutralizan (no es lo que ejercita
# este archivo: ejercita resiliencia de create/start/stop, no la anexión GPU).
async def _noop_ai_gpu_detach(*a, **k):
    return ""


async def _noop_ai_gpu_reattach(*a, **k):
    return ""


app._ai_gpu_detach_for_stop = _noop_ai_gpu_detach
app._ai_gpu_reattach_for_start = _noop_ai_gpu_reattach


async def _nosleep(*args, **kwargs):
    return None


def _driver_with_task_responses(responses):
    """ProxmoxDriver sin red: _get devuelve una secuencia guionada."""
    drv = ProxmoxDriver.__new__(ProxmoxDriver)
    drv._node_name = "proxmox"
    seq = list(responses)

    async def _get(path, **kwargs):
        if seq:
            return seq.pop(0)
        return {"data": {"status": "running"}}  # nunca termina

    drv._get = _get
    return drv


class WaitTaskFailureTests(unittest.IsolatedAsyncioTestCase):
    """Fix 1: wait_task debe detectar el fallo de una tarea PVE."""

    async def test_error_text_in_exitstatus_is_detected(self):
        # Caso real: qemu-img resize con "got timeout" en exitstatus.
        # OJO: el /tasks/<upid>/status de PVE 8 NO retorna "endtime" —
        # el mock replica la respuesta real (exitstatus + status, sin
        # endtime); exigir endtime hacía que el fallo se detectara 5 min
        # tarde (timeout entero) en vez de inmediato.
        drv = _driver_with_task_responses([
            {"data": {"status": "stopped",
                      "exitstatus": "command 'qemu-img resize ... 100G' failed: got timeout"}},
        ])
        t0 = time.monotonic()
        with self.assertRaises(DriverError) as cm:
            await drv.wait_task("UPID:x:resize", timeout=30)
        self.assertLess(time.monotonic() - t0, 5)  # inmediato, no el timeout entero
        self.assertIn("got timeout", str(cm.exception.detail))

    async def test_ok_task_returns_final_status(self):
        drv = _driver_with_task_responses([
            {"data": {"status": "stopped", "exitstatus": "OK"}},
        ])
        out = await drv.wait_task("UPID:x", timeout=5)
        self.assertEqual(out["exitstatus"], "OK")

    async def test_running_task_keeps_polling(self):
        drv = _driver_with_task_responses([
            {"data": {"status": "running", "exitstatus": None}},
            {"data": {"status": "stopped", "exitstatus": "OK"}},
        ])
        with mock.patch("asyncio.sleep", new=_nosleep):
            out = await drv.wait_task("UPID:x", timeout=5)
        self.assertEqual(out["exitstatus"], "OK")


class _StartStub:
    def __init__(self, failures, status_after="stopped"):
        self.start_calls = 0
        self.failures = failures
        self.status_after = status_after

    async def start(self, vmid, kind=""):
        self.start_calls += 1
        if self.start_calls <= self.failures:
            raise DriverError(502, "command '/usr/bin/kvm ...' failed: got timeout")
        return {"vmid": vmid, "status": "starting"}

    async def status(self, vmid, kind=""):
        return {"status": self.status_after}


class StartFailFastTests(unittest.IsolatedAsyncioTestCase):
    """Fix 2: el start de la VM debe ser fail-fast con reintento acotado."""

    async def test_successful_start_does_not_retry(self):
        drv = _StartStub(failures=0)
        with mock.patch("asyncio.sleep", new=_nosleep):
            await app._start_qemu_vm_fail_fast(drv, 123)
        self.assertEqual(drv.start_calls, 1)

    async def test_two_failures_raise_502_with_reason(self):
        drv = _StartStub(failures=2)
        with mock.patch("asyncio.sleep", new=_nosleep), \
                mock.patch.object(app.log, "error") as mlog:
            with self.assertRaises(HTTPException) as cm:
                await app._start_qemu_vm_fail_fast(drv, 123)
        self.assertEqual(cm.exception.status_code, 502)
        self.assertEqual(drv.start_calls, 2)  # acotado: no infinito
        detail = str(cm.exception.detail)
        self.assertIn("reintentá", detail)
        self.assertNotIn("got timeout", detail)
        self.assertTrue(mlog.called, "el motivo interno debe ir al journal")

    async def test_error_but_vm_running_is_accepted(self):
        drv = _StartStub(failures=1, status_after="running")
        with mock.patch("asyncio.sleep", new=_nosleep):
            await app._start_qemu_vm_fail_fast(drv, 123)
        self.assertEqual(drv.start_calls, 1)  # no hizo falta reintento

    async def test_first_failure_retries_and_succeeds(self):
        drv = _StartStub(failures=1)
        with mock.patch("asyncio.sleep", new=_nosleep):
            await app._start_qemu_vm_fail_fast(drv, 123)
        self.assertEqual(drv.start_calls, 2)


class _AliveDriver:
    def __init__(self, status):
        self._status = status

    async def status(self, vmid, kind=""):
        if isinstance(self._status, DriverError):
            raise self._status
        return {"status": self._status}


class VmLivenessTests(unittest.IsolatedAsyncioTestCase):
    """Fix 3: el health-wait debe enterarse si la VM murió/desapareció."""

    @classmethod
    def setUpClass(cls):
        # app.DB es global: en corrida conjunta otra suite lo puede dejar
        # apuntando a un directorio borrado (test_drivers re-reload app sin
        # CLOUDAPI_DB) → DB propia por clase, patrón WarmPoolTest.
        cls._prev_db = app.DB
        cls._dir = tempfile.mkdtemp(prefix="nubecita_vml_class_")
        app.DB = os.path.join(cls._dir, "cloud.db")

    @classmethod
    def tearDownClass(cls):
        app.DB = cls._prev_db
        shutil.rmtree(cls._dir, ignore_errors=True)

    def setUp(self):
        # Tabla mínima para _endpoint_status (db() no crea el esquema).
        with app.db() as c:
            c.execute("CREATE TABLE IF NOT EXISTS ai_endpoints "
                      "(id TEXT PRIMARY KEY, status TEXT, error TEXT, vmid INTEGER)")

    async def test_stopped_vm_counts_as_dead(self):
        with mock.patch.object(app, "_driver_for_node", lambda nid: _AliveDriver("stopped")):
            self.assertFalse(await aib._vm_still_running("pve-1", 123))

    async def test_running_vm_counts_as_alive(self):
        with mock.patch.object(app, "_driver_for_node", lambda nid: _AliveDriver("running")):
            self.assertTrue(await aib._vm_still_running("pve-1", 123))

    async def test_missing_vm_counts_as_dead(self):
        err = DriverError(404, "VM 123 does not exist")
        with mock.patch.object(app, "_driver_for_node", lambda nid: _AliveDriver(err)):
            self.assertFalse(await aib._vm_still_running("pve-1", 123))

    async def test_transient_api_error_is_ignored(self):
        err = DriverError(503, "pve no responde")
        with mock.patch.object(app, "_driver_for_node", lambda nid: _AliveDriver(err)):
            self.assertTrue(await aib._vm_still_running("pve-1", 123))

    async def test_without_vmid_check_is_skipped(self):
        self.assertTrue(await aib._vm_still_running("pve-1", 0))

    async def test_wait_fails_fast_when_vm_dies(self):
        # El zombi real: 3h sondeando una VM stopped. Con el fix debe
        # fallar en el primer chequeo de liveness, no en el timeout entero.
        with mock.patch.object(app, "_driver_for_node", lambda nid: _AliveDriver("stopped")):
            with mock.patch.object(aib, "_VM_LIVENESS_CHECK_EVERY", 1):
                with mock.patch.dict(os.environ, {"NUBECITA_AI_STARTUP_TIMEOUT": "600"}):
                    with mock.patch("asyncio.sleep", new=_nosleep):
                        t0 = time.monotonic()
                        with self.assertRaises(RuntimeError) as cm:
                            await aib._wait_for_ai_vm_endpoint(
                                "ep-x", "pve-1", 8080, upstream_host="10.99.0.1", vmid=123)
                        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 10)
        self.assertIn("dejó de correr", str(cm.exception))

    async def test_wait_times_out_when_vm_alive_but_engine_dead(self):
        # VM viva + engine muerto → debe agotar el timeout (no fail-fast),
        # con el error original de health.
        with mock.patch.object(app, "_driver_for_node", lambda nid: _AliveDriver("running")):
            with mock.patch.dict(os.environ, {"NUBECITA_AI_STARTUP_TIMEOUT": "0.01"}):
                with mock.patch("asyncio.sleep", new=_nosleep):
                    with self.assertRaises(RuntimeError) as cm:
                        await aib._wait_for_ai_vm_endpoint(
                            "ep-x", "pve-1", 1, upstream_host="127.0.0.1", vmid=0)
        self.assertIn("no quedó healthy", str(cm.exception))


class TestDiskSizing(unittest.TestCase):
    """El disco se dimensiona desde el tamaño REAL del artefacto.

    Caso real 2026-12-18: spec de 100G + artefacto de 33 GiB => el pico
    del flujo docker-save (tar + imagen extraída) superó el disco y
    `docker load` murió con ENOSPC a mitad de la extracción."""

    def test_min_disk_for_real_artifact(self):
        # basalt-qwen4-35b: 35.548.423.680 bytes ≈ 33.12 GiB → 115G
        self.assertEqual(aib._min_disk_gib_for_artifact(35_548_423_680), 115)

    def test_min_disk_scales_with_artifact(self):
        self.assertEqual(aib._min_disk_gib_for_artifact(1024 ** 3), 18)
        self.assertEqual(aib._min_disk_gib_for_artifact(100 * 1024 ** 3), 315)

    def test_spec_without_artifact_needs_nothing(self):
        class _S:
            artifact = ""
        self.assertEqual(aib._ai_min_disk_gib(_S()), 0)

    def test_spec_artifact_missing_from_registry_is_zero(self):
        class _S:
            artifact = "no-existe.tar"

            def artifact_path(self, root):
                return Path(root) / "no-existe.tar"

        with mock.patch.dict(os.environ, {"NUBECITA_AI_IMAGE_REGISTRY": _TMP}):
            self.assertEqual(aib._ai_min_disk_gib(_S()), 0)

    def test_spec_artifact_present_sizes_from_real_bytes(self):
        class _S:
            artifact = "img.tar"

            def artifact_path(self, root):
                return Path(root) / "img.tar"

        p = os.path.join(_TMP, "img.tar")
        with open(p, "wb") as f:
            f.seek(10 * 1024 ** 3 - 1)  # archivo sparse de ~10 GiB
            f.write(b"\0")
        try:
            with mock.patch.dict(os.environ, {"NUBECITA_AI_IMAGE_REGISTRY": _TMP}):
                self.assertEqual(aib._ai_min_disk_gib(_S()), 45)  # 30+15
        finally:
            os.unlink(p)


class StartFailFastSanitizeTests(unittest.IsolatedAsyncioTestCase):
    """Reactivación de AI endpoints (caso real: VM 6101).

    Tres bugs encadenados producían 'la VM 6101 dejó de correr durante el
    provisioning (último error del Engine: nodo sin túnel activo)':
    1. _start_impl esperaba al Engine por el TÚNEL del nodo ignorando el
       upstream_host de la fila → 'nodo sin túnel activo' con VM+Engine
       sanos.
    2. Nadie esperaba la TAREA de start (drv.start descartaba el UPID): el
       polling de estado ve 'running' en cuanto existe el proceso QEMU y
       PVE mataba el arranque ('got timeout', GPU VFIO) ~90s después →
       ledger falso + mensaje críptico.
    3. str(e) crudo (vmid, túnel, engine, PVE) a la columna error y al
       cuerpo HTTP → detalles del host de cómputo expuestos al usuario.
    """

    def test_public_ai_error_strips_host_details(self):
        details = (
            "la VM 6101 dejó de correr durante el provisioning "
            "(último error del Engine: nodo sin túnel activo)",
            "el Engine no quedó healthy en 300s: nodo sin túnel activo",
            "command \'/usr/bin/kvm -vga std\' failed: got timeout",
            "la VM 6101 no arrancó en PVE: got timeout",
        )
        for detail in details:
            for subject in ("el endpoint", "la VM"):
                msg = app._public_ai_error(RuntimeError(detail), subject=subject)
                for leak in ("6101", "Engine", "túnel", "tunel", "PVE",
                             "kvm", "nodo", "provisioning", "qemu"):
                    self.assertNotIn(leak, msg, "fuga %r en %r" % (leak, msg))
                self.assertTrue(msg.startswith(subject))
                self.assertIn("reintentá", msg)

    async def test_driver_start_returns_upid(self):
        drv = ProxmoxDriver.__new__(ProxmoxDriver)
        drv._node_name = "proxmox"
        posted = {}

        async def fake_post(path, *args, **kwargs):
            posted["path"] = path
            return {"data": "UPID:proxmox:task:1"}

        drv._post = fake_post
        res = await drv.start(123, "qemu")
        self.assertEqual(res.get("upid"), "UPID:proxmox:task:1")
        self.assertIn("status/start", posted["path"])

    async def test_start_impl_uses_row_upstream_host(self):
        row = {"id": "ep-x", "status": "stopped", "vmid": 6101,
               "node_id": "pve-1", "host_port": 8830,
               "upstream_host": "10.20.1.3", "client_id": "c1"}
        captured = {}

        async def fake_wait(ep_id, node_id, host_port, upstream_host,
                            health_path="/health", vmid=0):
            captured["upstream_host"] = upstream_host

        async def fake_start(vmid, user):
            return {"vmid": vmid, "status": "running"}

        with mock.patch.object(aib, "_row_for_user", lambda *a, **k: dict(row)), \
                mock.patch.object(aib, "_update_endpoint", lambda *a, **k: None), \
                mock.patch.object(aib, "_set_resource_state", lambda *a, **k: None), \
                mock.patch.object(aib, "_prepare_vm_bootstrap", lambda *a, **k: {}), \
                mock.patch.object(aib, "_wait_for_ai_vm_endpoint", fake_wait), \
                mock.patch.object(aib, "_endpoint_status", lambda *a, **k: "running"), \
                mock.patch.object(aib, "_serialize", lambda r, **k: dict(r)), \
                mock.patch.object(app, "client_vm_start", fake_start), \
                mock.patch.object(app, "db") as mock_db:
            cursor = mock.MagicMock()
            cursor.execute.return_value.fetchone.return_value = {**row, "status": "running"}
            mock_db.return_value.__enter__.return_value = cursor
            res = await aib._start_impl("ep-x", {"id": "c1"})
        self.assertEqual(captured.get("upstream_host"), "10.20.1.3")
        self.assertEqual(res["status"], "running")

    async def test_start_impl_sanitizes_error_column(self):
        row = {"id": "ep-x", "status": "stopped", "vmid": 6101,
               "node_id": "pve-1", "host_port": 8830,
               "upstream_host": "10.20.1.3", "client_id": "c1"}
        seen = []

        async def fake_start(vmid, user):
            return {"vmid": vmid, "status": "running"}

        async def boom(*a, **k):
            raise RuntimeError("la VM 6101 dejó de correr durante el "
                               "provisioning (último error del Engine: "
                               "nodo sin túnel activo)")

        with mock.patch.object(aib, "_row_for_user", lambda *a, **k: dict(row)), \
                mock.patch.object(aib, "_update_endpoint",
                                  lambda *a, **k: seen.append(k)), \
                mock.patch.object(aib, "_set_resource_state", lambda *a, **k: None), \
                mock.patch.object(aib, "_prepare_vm_bootstrap", lambda *a, **k: {}), \
                mock.patch.object(aib, "_wait_for_ai_vm_endpoint", boom), \
                mock.patch.object(app, "client_vm_start", fake_start):
            with self.assertRaises(HTTPException) as cm:
                await aib._start_impl("ep-x", {"id": "c1"})
        writes = [kw for kw in seen if kw.get("error")]
        self.assertTrue(writes, "no se escribió ningún error")
        detail = str(cm.exception.detail)
        for msg in [str(w["error"]) for w in writes] + [detail]:
            for leak in ("6101", "Engine", "túnel", "tunel", "nodo",
                         "provisioning"):
                self.assertNotIn(leak, msg, "fuga %r en %r" % (leak, msg))
            self.assertIn("reintentá", msg)

    async def test_admin_vm_action_waits_start_task(self):
        row = {"id": "ep-x", "client_id": "c1", "kind": "vm", "ref_id": 6101,
               "status": "stopped", "gpu_mapping": "host=0000:c1:00.0",
               "node_id": "pve-1", "managed_by": ""}
        drv = mock.MagicMock()
        drv.status = mock.AsyncMock(return_value={"status": "stopped"})
        drv.start = mock.AsyncMock(return_value={
            "vmid": 6101, "status": "starting", "upid": "UPID:x"})
        drv.wait_task = mock.AsyncMock(side_effect=DriverError(
            500, "command \'/usr/bin/kvm -vga std\' failed: got timeout"))
        with mock.patch.object(app, "_driver_for_resource", lambda r: drv), \
                mock.patch.object(app, "_vm_api_kind", lambda r: "qemu"), \
                mock.patch.object(app, "_user_credits", lambda cid: 100), \
                mock.patch.object(app, "_require_pve_row", lambda r, v: None), \
                mock.patch.object(app, "db") as mock_db:
            cursor = mock.MagicMock()
            cursor.execute.return_value.fetchone.return_value = dict(row)
            mock_db.return_value.__enter__.return_value = cursor
            with self.assertRaises(HTTPException) as cm:
                await app.client_vm_start(6101, {"id": "c1",
                                                 "_ai_internal": True})
        drv.wait_task.assert_awaited_once()
        detail = str(cm.exception.detail)
        for leak in ("kvm", "got timeout", "6101"):
            self.assertNotIn(leak, detail)
        self.assertIn("reintentá", detail)


if __name__ == "__main__":
    unittest.main(verbosity=2)