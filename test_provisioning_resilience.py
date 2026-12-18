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
import sys
import tempfile
import time
import unittest
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="nubecita_prov_res_")
os.environ["CLOUDAPI_DB"] = os.path.join(_TMP, "cloud.db")
os.environ["FEDERATION_DB"] = os.path.join(_TMP, "federation.db")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import app  # noqa: E402
import ai_endpoints_backend as aib  # noqa: E402
from drivers.base import DriverError  # noqa: E402
from drivers.proxmox import ProxmoxDriver  # noqa: E402
from fastapi import HTTPException  # noqa: E402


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
        drv = _driver_with_task_responses([
            {"data": {"status": "stopped", "endtime": 1,
                      "exitstatus": "command 'qemu-img resize ... 100G' failed: got timeout"}},
        ])
        t0 = time.monotonic()
        with self.assertRaises(DriverError) as cm:
            await drv.wait_task("UPID:x:resize", timeout=30)
        self.assertLess(time.monotonic() - t0, 5)  # inmediato, no el timeout entero
        self.assertIn("got timeout", str(cm.exception.detail))

    async def test_ok_task_returns_final_status(self):
        drv = _driver_with_task_responses([
            {"data": {"status": "stopped", "endtime": 1, "exitstatus": "OK"}},
        ])
        out = await drv.wait_task("UPID:x", timeout=5)
        self.assertEqual(out["exitstatus"], "OK")

    async def test_running_task_keeps_polling(self):
        drv = _driver_with_task_responses([
            {"data": {"status": "running", "exitstatus": None}},
            {"data": {"status": "stopped", "endtime": 2, "exitstatus": "OK"}},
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
        with mock.patch("asyncio.sleep", new=_nosleep):
            with self.assertRaises(HTTPException) as cm:
                await app._start_qemu_vm_fail_fast(drv, 123)
        self.assertEqual(cm.exception.status_code, 502)
        self.assertEqual(drv.start_calls, 2)  # acotado: no infinito
        self.assertIn("no arrancó", str(cm.exception.detail))
        self.assertIn("got timeout", str(cm.exception.detail))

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


if __name__ == "__main__":
    unittest.main(verbosity=2)