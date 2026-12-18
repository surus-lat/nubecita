"""Bake de plantillas (fast path < 5 min) — caso real 2026-12-18.

Un deploy de AI endpoint con GPU tardaba ~40 min porque CADA VM descargaba
el artefacto (~35G), verificaba sha256 y hacía `docker load` dentro del
guest. El threshold acordado con Moni es 5 minutos: ninguna red achica eso
por VM. Fix generalista en tres piezas:

1. Guard condicional en el cloud-init: si la imagen docker ya está presente,
   el fetch completo (curl+sha256+load) se saltea. Mismo script para
   plantilla cold y horneada — sin casos especiales por endpoint.
2. Plantillas horneadas (POST /ai/images/{id}/bake, admin): una VM builder
   carga la imagen UNA sola vez y queda como plantilla PVE.
3. El provisioning clonea desde la plantilla horneada cuando existe
   (template_vmid en el bootstrap de la VM).

Estas pruebas fijan (a) el guard, (b) el modo bake, (c) el lookup de
plantilla horneada y (d) la URL interna del artefacto.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="nubecita_bake_")
os.environ["CLOUDAPI_DB"] = os.path.join(_TMP, "cloud.db")
os.environ["FEDERATION_DB"] = os.path.join(_TMP, "federation.db")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import app  # noqa: E402  (importar app corre install(): crea ai_baked_templates)
import ai_endpoints_backend as aib  # noqa: E402
import ai_endpoints as ai_spec  # noqa: E402
from drivers.proxmox import ProxmoxDriver  # noqa: E402


def _mk_spec():
    """ImageSpec real (dataclass) — misma forma que valida el manifest."""
    return ai_spec.ImageSpec(
        id="basalt-qwen4-35b", name="basalt",
        image="registry.internal/basalt-qwen4:0.2",
        artifact="basalt-qwen4-35b-0.2.tar", sha256="a" * 64,
        gpu=1, gpu_model="A5000", disk_gb=100,
        env={"PORT": "8000"}, command=["--model", "/models/x"],
        health_path="/health", api="openai", model="basalt",
    )


class ConditionalFetchTests(unittest.TestCase):
    """El fetch completo sólo corre si la imagen NO está precargada."""

    def test_fetch_guarded_by_image_presence(self):
        s = aib._ai_vm_user_data(_mk_spec(),
                                 artifact_url="http://10.0.0.9:8088/ai/artifacts/tok")
        guard = "if ! docker image inspect"
        self.assertIn(guard, s)
        self.assertIn("curl -fL", s)
        self.assertIn("docker load -i /tmp/nubecita-ai-image.tar", s)
        # el fetch queda DENTRO del guard
        self.assertLess(s.index(guard), s.index("curl -fL"))
        # modo endpoint (no bake): engine y GPU sí
        self.assertIn("docker run -d", s)
        self.assertIn("GPU_REQUIRED", s)

    def test_bake_mode_skips_gpu_and_engine(self):
        s = aib._ai_vm_user_data(_mk_spec(),
                                 artifact_url="http://10.0.0.9:8088/ai/artifacts/tok",
                                 bake=True)
        self.assertIn("if ! docker image inspect", s)
        self.assertIn("docker load -i /tmp/nubecita-ai-image.tar", s)
        self.assertNotIn("docker run -d", s)
        self.assertNotIn("GPU_REQUIRED", s)

    def test_pull_fallback_without_artifact(self):
        s = aib._ai_vm_user_data(_mk_spec(), artifact_url="")
        self.assertIn("docker pull", s)
        self.assertNotIn("curl -fL", s)


class BakedTemplateLookupTests(unittest.TestCase):
    """_baked_template_vmid: sólo plantillas 'done' activan el fast path."""

    def setUp(self):
        with app.db() as c:
            c.execute("DELETE FROM ai_baked_templates")

    def _insert(self, image_id, status, template_vmid=0, builder_vmid=0):
        with app.db() as c:
            c.execute(
                "INSERT INTO ai_baked_templates (image_id, template_vmid, "
                "builder_vmid, node_id, status, error, created_at, updated_at) "
                "VALUES (?, ?, ?, 'pve-1', ?, '', 1, 1)",
                (image_id, template_vmid, builder_vmid, status))

    def test_done_row_returns_vmid(self):
        self._insert("img1", "done", template_vmid=9500, builder_vmid=9501)
        self.assertEqual(aib._baked_template_vmid("img1"), 9500)

    def test_baking_row_returns_zero(self):
        self._insert("img2", "baking", builder_vmid=9502)
        self.assertEqual(aib._baked_template_vmid("img2"), 0)

    def test_missing_row_returns_zero(self):
        self.assertEqual(aib._baked_template_vmid("no-existe"), 0)


class ArtifactDownloadUrlTests(unittest.TestCase):
    """_artifact_download_url: base interna si existe, fallback público."""

    def setUp(self):
        self.reg = Path(_TMP) / "reg"
        self.reg.mkdir(exist_ok=True)
        (self.reg / "basalt-qwen4-35b-0.2.tar").write_bytes(b"x")

    def test_internal_base_url_wins(self):
        env = {"NUBECITA_ARTIFACT_BASE_URL": "http://10.20.0.20:8088"}
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(aib, "_registry_root", return_value=self.reg), \
             mock.patch.object(aib, "_register_artifact", return_value="tok123"):
            url = aib._artifact_download_url(_mk_spec())
        self.assertEqual(url, "http://10.20.0.20:8088/ai/artifacts/tok123")

    def test_public_fallback_when_no_internal_base(self):
        env = dict(os.environ)
        env.pop("NUBECITA_ARTIFACT_BASE_URL", None)
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(aib, "_registry_root", return_value=self.reg), \
             mock.patch.object(aib, "_register_artifact", return_value="tok9"):
            url = aib._artifact_download_url(_mk_spec())
        self.assertTrue(url.startswith("https://"), url)
        self.assertTrue(url.endswith("/ai/artifacts/tok9"), url)

    def test_no_artifact_means_no_url(self):
        import dataclasses
        s = dataclasses.replace(_mk_spec(), artifact="")
        self.assertEqual(aib._artifact_download_url(s), "")


class CloneLinkedTests(unittest.IsolatedAsyncioTestCase):
    """clone_qemu(linked=True) => full=0 (clone enlazado, instantáneo).

    El fast path desde plantilla horneada no puede pagar un full clone de
    100G+ (conversión del disco = minutos). El cold path sigue full.
    """

    async def _clone(self, linked):
        drv = ProxmoxDriver.__new__(ProxmoxDriver)
        drv._node_name = "proxmox"
        captured = {}

        async def _post(path, data):
            captured["data"] = data
            return {"data": "UPID:x"}

        drv._post = _post
        await drv.clone_qemu(9500, 6101, "vm", linked=linked)
        return captured["data"]

    async def test_linked_sends_full_zero(self):
        data = await self._clone(linked=True)
        self.assertEqual(data["full"], "0")

    async def test_default_is_full_clone(self):
        data = await self._clone(linked=False)
        self.assertEqual(data["full"], "1")


class TestGuestExecForm(unittest.TestCase):
    """Regresión real 18/12: el poll del horneado jamás veía BAKED.

    httpx 0.28 + AsyncClient: `data=[lista de tuplas]` arma un
    IteratorByteStream (sync) y CADA guest_exec reventaba con
    "Attempted to send an sync request with an AsyncClient instance."
    — el bake completo giró ~60 min sondeando status sin comprobar nunca
    el marker. El form ahora va urlencodeado vía content=.
    """

    def test_form_body_repite_parametro_command(self):
        from drivers.proxmox import _exec_form_body
        self.assertEqual(
            _exec_form_body(["bash", "-c", "echo BAKED"]),
            "command=bash&command=-c&command=echo+BAKED")

    def test_form_body_es_async_safe(self):
        # content=str/bytes => ByteStream (async-safe); list-of-tuples no.
        import httpx
        from drivers.proxmox import _exec_form_body
        client = httpx.AsyncClient()
        req = client.build_request(
            "POST", "https://x.test/", content=_exec_form_body(["bash"]))
        self.assertIsInstance(req.stream, httpx.AsyncByteStream)
        req2 = client.build_request(
            "POST", "https://x.test/", data=[("command", "bash")])
        self.assertNotIsInstance(req2.stream, httpx.AsyncByteStream)


class TestPveStatusNormalization(unittest.TestCase):
    """PVE reporta 500 'does not exist' para config ausente: se normaliza
    a 404 para que 'no existe' no se confunda con error transitorio."""

    def test_missing_config_is_404(self):
        from drivers.proxmox import _pve_http_status
        self.assertEqual(
            _pve_http_status(500, "Configuration file 'nodes/p/q/6100.conf' "
                                  "does not exist"), 404)

    def test_other_500_stays_500(self):
        from drivers.proxmox import _pve_http_status
        self.assertEqual(_pve_http_status(500, "internal error"), 500)
        self.assertEqual(_pve_http_status(503, "busy"), 503)


if __name__ == "__main__":
    unittest.main()