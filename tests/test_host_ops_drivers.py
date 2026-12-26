"""Operaciones de host en drivers/: el transporte del worker cloud-inject
(inject SSH, tmpfs, snippet cloud-init, gpu_health) vive en
drivers/proxmox.py; app.py solo delega vía el driver del nodo y los demás
drivers tienen implementación explícita (no-op / 501). Este test fija el
contrato y el ratchet."""
import asyncio, json, os, sys, tempfile, unittest
from unittest import mock

os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ.setdefault("CLOUDAPI_ADMIN_TOKEN", "x")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app  # noqa: E402
import drivers  # noqa: E402
from drivers.base import DriverError  # noqa: E402
from drivers.fake import FakeDriver  # noqa: E402
from drivers.proxmox import ProxmoxDriver  # noqa: E402
from fastapi import HTTPException  # noqa: E402

NODE_ROW = {"id": "pve-1", "kind": "pve", "endpoint": "", "token_ref": "", "pve_node": ""}


class _FakeResp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


def _patch_httpx(resp=None, exc=None, log=None):
    """Patchea httpx.AsyncClient en drivers.proxmox con un cliente falso."""
    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            if log is not None:
                log.append((url, headers, json))
            if exc is not None:
                raise exc
            return resp or _FakeResp()

    return mock.patch.object(drivers.proxmox.httpx, "AsyncClient", _FakeClient)


class _Env(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ("INJECT_HOST", "INJECT_TOKEN")}
        os.environ["INJECT_HOST"] = "http://worker.test:8090"

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class TestProxmoxDriverWorker(_Env):
    def setUp(self):
        super().setUp()
        self.drv = ProxmoxDriver(dict(NODE_ROW))

    def test_sin_token_inject_y_tmpfs_son_noop(self):
        os.environ.pop("INJECT_TOKEN", None)
        self.assertEqual(asyncio.run(self.drv.inject_ssh(101, "k1"))["skipped"], True)
        self.assertEqual(asyncio.run(self.drv.inject_tmpfs_service(101))["skipped"], True)
        self.assertEqual(asyncio.run(self.drv.gpu_health()), {})

    def test_sin_token_snippet_falla_502(self):
        os.environ.pop("INJECT_TOKEN", None)
        with self.assertRaises(DriverError) as cm:
            asyncio.run(self.drv.write_cloudinit_snippet(101, "ud"))
        self.assertEqual(cm.exception.status_code, 502)
        self.assertIn("INJECT_TOKEN sin configurar", cm.exception.detail)

    def test_inject_ssh_postea_worker_con_bearer(self):
        os.environ["INJECT_TOKEN"] = "sekret"
        log = []
        with _patch_httpx(resp=_FakeResp(payload={"ok": True}), log=log):
            r = asyncio.run(self.drv.inject_ssh(101, "k1\nk2"))
        self.assertEqual(r, {"ok": True})
        url, headers, body = log[0]
        self.assertEqual(url, "http://worker.test:8090/inject")
        self.assertEqual(headers["Authorization"], "Bearer sekret")
        self.assertEqual(body, {"ct": "101", "key": "k1\nk2"})

    def test_inject_ssh_http_500_es_drivererror_502(self):
        os.environ["INJECT_TOKEN"] = "t"
        with _patch_httpx(resp=_FakeResp(status=500, payload={"x": 1})):
            with self.assertRaises(DriverError) as cm:
                asyncio.run(self.drv.inject_ssh(101, "k"))
        self.assertEqual(cm.exception.status_code, 502)
        self.assertIn("inject SSH falló", cm.exception.detail)

    def test_inject_ssh_reintenta_errores_de_red(self):
        os.environ["INJECT_TOKEN"] = "t"
        import httpx

        async def _nosleep(*a):
            return None

        log = []
        with mock.patch("asyncio.sleep", new=_nosleep):
            with _patch_httpx(exc=httpx.HTTPError("boom"), log=log):
                with self.assertRaises(DriverError) as cm:
                    asyncio.run(self.drv.inject_ssh(101, "k"))
        self.assertIn("inalcanzable", cm.exception.detail)
        self.assertEqual(len(log), 4)  # 4 intentos, como el comportamiento histórico

    def test_snippet_devuelve_volid(self):
        os.environ["INJECT_TOKEN"] = "t"
        log = []
        with _patch_httpx(resp=_FakeResp(payload={"volid": "local:snippets/nubecita-cd-101.yaml"}), log=log):
            volid = asyncio.run(self.drv.write_cloudinit_snippet(101, "ud"))
        self.assertEqual(volid, "local:snippets/nubecita-cd-101.yaml")
        url, _, body = log[0]
        self.assertEqual(url, "http://worker.test:8090/snippet")
        self.assertEqual(body["name"], "nubecita-cd-101.yaml")

    def test_snippet_sin_volid_es_502(self):
        os.environ["INJECT_TOKEN"] = "t"
        with _patch_httpx(resp=_FakeResp(payload={"ok": True})):
            with self.assertRaises(DriverError) as cm:
                asyncio.run(self.drv.write_cloudinit_snippet(101, "ud"))
        self.assertEqual(cm.exception.status_code, 502)

    def test_tmpfs_postea_worker(self):
        os.environ["INJECT_TOKEN"] = "t"
        log = []
        with _patch_httpx(resp=_FakeResp(payload={"ok": True}), log=log):
            r = asyncio.run(self.drv.inject_tmpfs_service(101))
        self.assertEqual(r, {"ok": True})
        self.assertEqual(log[0][0], "http://worker.test:8090/tmpfs")
        self.assertEqual(log[0][2], {"ct": "101"})

    def test_gpu_health_fail_open(self):
        os.environ["INJECT_TOKEN"] = "t"
        with _patch_httpx(resp=_FakeResp(payload={"0000:01:00.0": {"alive": True}})):
            self.assertEqual(asyncio.run(self.drv.gpu_health())["0000:01:00.0"]["alive"], True)
        import httpx
        with _patch_httpx(exc=httpx.HTTPError("x")):
            self.assertEqual(asyncio.run(self.drv.gpu_health()), {})
        with _patch_httpx(resp=_FakeResp(status=503)):
            self.assertEqual(asyncio.run(self.drv.gpu_health()), {})


class TestOtrosDrivers(_Env):
    def test_fake_registra_las_tres(self):
        f = FakeDriver({"id": "fake-1", "kind": "fake"})
        self.assertTrue(asyncio.run(f.write_cloudinit_snippet(5, "ud")).startswith("fake:"))
        self.assertEqual(asyncio.run(f.inject_tmpfs_service(5))["ok"], True)
        self.assertEqual(asyncio.run(f.gpu_health()), {})
        names = {c[0] for c in f.calls}
        self.assertTrue({"write_cloudinit_snippet", "inject_tmpfs_service", "gpu_health"} <= names)

    def test_agent_incus_federated_tienen_contrato_completo(self):
        from drivers.agent import AgentDriver
        from drivers.incus import IncusDriver
        from drivers.federated import FederatedDriver
        for cls, row in ((AgentDriver, {"id": "agent-1", "kind": "agent"}),
                         (IncusDriver, {"id": "incus-1", "kind": "incus"}),
                         (FederatedDriver, {"id": "federated-x", "kind": "federated"})):
            d = cls(dict(row))
            with self.assertRaises(DriverError) as cm:
                asyncio.run(d.write_cloudinit_snippet(1, "ud"))
            self.assertEqual(cm.exception.status_code, 501, cls.__name__)
            self.assertEqual(asyncio.run(d.inject_tmpfs_service(1)), {"ok": True, "skipped": True})
            self.assertEqual(asyncio.run(d.gpu_health()), {})


class TestAppWrappersDelegan(unittest.TestCase):
    def _run(self, coro):
        return asyncio.run(coro)

    def test_inject_ssh_union_service_key_y_delega(self):
        f = FakeDriver({"id": "fake-1", "kind": "fake"})
        with mock.patch.object(app, "_driver_for_vmid", return_value=f), \
             mock.patch.object(app, "service_key_pub", return_value="ssh-ed25519 SVC"):
            self._run(app.inject_ssh(101, "ssh-ed25519 USER"))
        call = next(c for c in f.calls if c[0] == "inject_ssh")
        keys = call[2].split("\n")
        self.assertIn("ssh-ed25519 USER", keys)
        self.assertIn("ssh-ed25519 SVC", keys)

    def test_inject_ssh_traduce_drivererror_a_httpexception(self):
        class _Boom(FakeDriver):
            async def inject_ssh(self, vmid, keys):
                raise DriverError(502, "inject SSH falló: boom")
        f = _Boom({"id": "fake-1", "kind": "fake"})
        with mock.patch.object(app, "_driver_for_vmid", return_value=f), \
             mock.patch.object(app, "service_key_pub", return_value=""):
            with self.assertRaises(HTTPException) as cm:
                self._run(app.inject_ssh(101, "k"))
        self.assertEqual(cm.exception.status_code, 502)

    def test_write_cloudinit_snippet_devuelve_volid_del_driver(self):
        f = FakeDriver({"id": "fake-1", "kind": "fake"})
        with mock.patch.object(app, "_driver_for_vmid", return_value=f):
            volid = self._run(app.write_cloudinit_snippet(101, "ud"))
        self.assertEqual(volid, "fake:snippets/nubecita-cd-101.yaml")

    def test_gpu_health_delega_y_fail_open(self):
        f = FakeDriver({"id": "fake-1", "kind": "fake"})
        f._gpu_health_data = {"0000:01:00.0": {"alive": False}}
        with mock.patch.object(app, "_driver_for_node", return_value=f):
            self.assertEqual(self._run(app._gpu_health("fake-1"))["0000:01:00.0"]["alive"], False)

        class _Boom(FakeDriver):
            async def gpu_health(self):
                raise RuntimeError("worker caído")
        with mock.patch.object(app, "_driver_for_node", return_value=_Boom({"id": "x", "kind": "fake"})):
            self.assertEqual(self._run(app._gpu_health("")), {})

        class _SinMetodo:
            pass
        with mock.patch.object(app, "_driver_for_node", return_value=_SinMetodo()):
            self.assertEqual(self._run(app._gpu_health("")), {})


class TestRatchetWorker(unittest.TestCase):
    def test_count_worker_refs_detecta_y_app_esta_limpio(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "rpc", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "scripts", "ratchet_pve_calls.py"))
        rpc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rpc)

        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as t:
            t.write("import os\nH = os.environ.get('INJECT_HOST', '')\nT = os.environ.get('INJECT_TOKEN')\n")
            tmp = t.name
        try:
            hits = rpc.count_worker_refs(tmp)
            self.assertGreaterEqual(len(hits), 2)
        finally:
            os.unlink(tmp)
        # app.py no puede volver a referenciar el worker directamente
        self.assertEqual(rpc.count_worker_refs(os.path.join(repo, "app.py")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)