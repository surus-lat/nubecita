#!/usr/bin/env python3
"""R1 multi-GPU: manifiestos gpu=0..N, claims all-or-nothing, hostpci0..N-1,
detach/reattach multi-GPU y flags de engine (--gpu 0,1 --gpu-mode pool).

Sin nodos reales ni Docker: driver fakeado vía app._driver_for_node, igual
que test_provisioning_resilience.py / test_ai_endpoints_backend.py.
"""
import asyncio
import json
import os
import secrets
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="nubecita_multi_gpu_")
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
os.environ["CLOUDAPI_DB"] = os.path.join(_TMP, "cloud.db")
os.environ["FEDERATION_DB"] = os.path.join(_TMP, "federation.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ai_endpoints as ai_spec  # noqa: E402
import ai_endpoints_backend as aib  # noqa: E402
import app  # noqa: E402
from drivers import DriverError  # noqa: E402


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro) if False else \
        asyncio.new_event_loop().run_until_complete(coro)


class _GpuDrv:
    """Driver fake con N mappings PCI y GPU claims programables."""

    def __init__(self, free_addrs=None, claim_fail_nth=None, dead_addrs=()):
        # free_addrs: BDFs libres; claim_fail_nth: si es k, el claim k-ésimo falla
        self.free = list(free_addrs or [])
        self.claim_fail_nth = claim_fail_nth
        self.dead = set(dead_addrs)
        self.claims = 0
        self.released = []
        self.deleted_mappings = []
        self.configs = {}
        self.mapping_owner = {}  # mapping_id -> addr

    async def claim_gpu(self, prefer_model="", avoid_addrs=None):
        avoid = avoid_addrs or set()
        for addr in list(self.free):
            if addr in avoid:
                continue
            self.free.remove(addr)
            self.claims += 1
            if self.claim_fail_nth and self.claims == self.claim_fail_nth:
                self.free.append(addr)
                raise DriverError("no hay más GPUs libres", 409)
            mid = f"cloud-gpu-{addr.replace(':', '-').replace('.', '-')}-{self.claims}"
            self.mapping_owner[mid] = addr
            return {"mapping_id": mid, "gpu": {"addr": addr, "model": "RTX A5000",
                                               "alive": addr not in self.dead}}
        raise DriverError("no hay GPUs libres", 409)

    async def release_gpu(self, mapping_id):
        self.released.append(mapping_id)
        self.free.append(self.mapping_owner.get(mapping_id, "x"))

    async def _pci_mappings(self):
        return set(self.mapping_owner)

    async def _all_qemu_configs(self):
        return self.configs

    async def delete_pci_mapping(self, mapping_id):
        self.deleted_mappings.append(mapping_id)
        return True

    async def set_qemu_config(self, vmid, cfg):
        self.configs.setdefault(str(vmid), {}).update(cfg)
        return True


class TestManifestMultiGpu(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.valid = {
            "id": "multi-gpu-img",
            "name": "Img multi-GPU",
            "description": "d",
            "image": "nubecita/x:0.1",
            "engine": "basalt",
            "model": "m",
            "api": "openai",
            "port": 8830,
            "health_path": "/health",
            "command": ["--gpu", "0", "--port", "8830"],
            "resources": {"cpu": 8, "ram_mb": 32768, "disk_gb": 100,
                          "gpu": 2, "gpu_model": "RTX A5000", "vram_mb": 24576},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _load(self, gpu):
        self.valid["resources"]["gpu"] = gpu
        (self.root / "manifest.json").write_text(json.dumps({"images": [self.valid]}))
        return ai_spec.ImageRegistry.load(self.root).get(self.valid["id"])

    def test_gpu_two_is_accepted(self):
        spec = self._load(2)
        self.assertEqual(spec.gpu, 2)

    def test_gpu_above_max_rejected(self):
        with self.assertRaises(ai_spec.ManifestError):
            self._load(ai_spec.MAX_IMAGE_GPUS + 1)

    def test_gpu_zero_still_ok(self):
        self.valid["resources"]["vram_mb"] = 0
        self.assertEqual(self._load(0).gpu, 0)


class TestEngineParamsAlias(unittest.TestCase):
    def setUp(self):
        self.spec = ai_spec.ImageSpec(
            id="x", name="x", description="d", image="i:1", engine="basalt",
            model="m", api="openai", port=8830, health_path="/health",
            cpu=8, ram_mb=32768, disk_gb=100, gpu=2, gpu_model="", vram_mb=0,
            command=["--gpu", "0", "--port", "8830", "--max-context", "131072"],
            limits={"max_context": {"min": 8192, "max": 131072},
                    "max_running": {"min": 1, "max": 4}})

    def test_alias_validated_and_applied(self):
        params = ai_spec.validate_engine_params(self.spec, {"model_alias": "cita-agent"})
        self.assertEqual(params, {"model_alias": "cita-agent"})
        out = ai_spec.apply_engine_params(self.spec, params)
        self.assertIn("--alias", out.command)
        self.assertEqual(out.command[out.command.index("--alias") + 1], "cita-agent")

    def test_alias_replaces_existing(self):
        spec = ai_spec.ImageSpec(**{**self.spec.__dict__,
                                    "command": self.spec.command + ["--alias", "old"]})
        out = ai_spec.apply_engine_params(
            spec, ai_spec.validate_engine_params(spec, {"model_alias": "nuevo"}))
        self.assertEqual(out.command.count("--alias"), 1)
        self.assertEqual(out.command[out.command.index("--alias") + 1], "nuevo")

    def test_bad_alias_rejected(self):
        for bad in ("", "con espacios", "x" * 65, 123, "--flag"):
            with self.assertRaises(ValueError):
                ai_spec.validate_engine_params(self.spec, {"model_alias": bad})

    def test_unknown_param_rejected(self):
        with self.assertRaises(ValueError):
            ai_spec.validate_engine_params(self.spec, {"gpu": 2})


class TestGpuMappingStore(unittest.TestCase):
    def test_roundtrip_single(self):
        self.assertEqual(app._parse_gpu_mappings("m1"), ["m1"])
        self.assertEqual(app._store_gpu_mappings(["m1"]), "m1")

    def test_roundtrip_multi(self):
        s = app._store_gpu_mappings(["m1", "m2"])
        self.assertEqual(app._parse_gpu_mappings(s), ["m1", "m2"])
        self.assertTrue(s.startswith("["))

    def test_empty(self):
        self.assertEqual(app._parse_gpu_mappings(""), [])
        self.assertEqual(app._parse_gpu_mappings(None), [])
        self.assertEqual(app._store_gpu_mappings([]), "")


class TestClaimAllOrNothing(unittest.TestCase):
    def _claim(self, drv, n):
        async def fake_health(nid):
            return {}
        with mock.patch.object(app, "_driver_for_node", lambda nid: drv), \
             mock.patch.object(app, "_gpu_health", fake_health):
            return _run(app._claim_free_gpus(n, "", "pve-1"))

    def test_two_gpus_claimed_distinct(self):
        drv = _GpuDrv(free_addrs=["0000:a1:00.0", "0000:c1:00.0"])
        got = self._claim(drv, 2)
        self.assertEqual([g["gpu"]["addr"] for g in got],
                         ["0000:a1:00.0", "0000:c1:00.0"])
        self.assertNotEqual(got[0]["mapping_id"], got[1]["mapping_id"])

    def test_partial_failure_releases_first(self):
        drv = _GpuDrv(free_addrs=["0000:a1:00.0", "0000:c1:00.0"], claim_fail_nth=2)
        with self.assertRaises(Exception):
            self._claim(drv, 2)
        self.assertEqual(len(drv.released), 1)

    def test_single_claim_backwards_compatible(self):
        drv = _GpuDrv(free_addrs=["0000:a1:00.0"])
        async def fake_health(nid):
            return {}
        with mock.patch.object(app, "_driver_for_node", lambda nid: drv), \
             mock.patch.object(app, "_gpu_health", fake_health):
            got = _run(app._claim_free_gpu("", "pve-1"))
        self.assertEqual(got["gpu"]["addr"], "0000:a1:00.0")


class TestAiDetachReattachMultiGpu(unittest.TestCase):
    def test_detach_removes_all_mappings(self):
        drv = _GpuDrv()
        drv.configs = {"7001": {"hostpci0": "mapping=m-a,rombar=0",
                                "hostpci1": "mapping=m-b,rombar=0"}}
        with mock.patch.object(app, "_driver_for_node", lambda nid: drv):
            released = _run(app._ai_gpu_detach_for_stop(7001, "pve-1"))
        self.assertEqual(sorted(released.split(",")), ["m-a", "m-b"])
        self.assertEqual(sorted(drv.deleted_mappings), ["m-a", "m-b"])

    def test_reattach_reuses_both_mappings(self):
        drv = _GpuDrv()
        drv.mapping_owner = {"m-a": "a", "m-b": "c"}
        drv.configs = {"7001": {"hostpci0": "mapping=m-a,rombar=0",
                                "hostpci1": "mapping=m-b,rombar=0"}}
        with mock.patch.object(app, "_driver_for_node", lambda nid: drv):
            got = _run(app._ai_gpu_reattach_for_start(7001, "pve-1", want=2))
        self.assertEqual(sorted(app._parse_gpu_mappings(got)), ["m-a", "m-b"])
        self.assertEqual(drv.claims, 0)
        cfg = drv.configs["7001"]
        self.assertIn("mapping=m-a", cfg["hostpci0"])
        self.assertIn("mapping=m-b", cfg["hostpci1"])

    def test_reattach_claims_deficit(self):
        drv = _GpuDrv(free_addrs=["0000:c1:00.0"])
        drv.mapping_owner = {"m-a": "a"}
        # hostpci1 quedó con un mapping viejo que ya no existe
        drv.configs = {"7001": {"hostpci0": "mapping=m-a,rombar=0",
                                "hostpci1": "mapping=m-viejo,rombar=0"}}
        async def fake_health(nid):
            return {}
        with mock.patch.object(app, "_driver_for_node", lambda nid: drv), \
             mock.patch.object(app, "_gpu_health", fake_health):
            got = _run(app._ai_gpu_reattach_for_start(7001, "pve-1", want=2))
        maps = sorted(app._parse_gpu_mappings(got))
        self.assertEqual(len(maps), 2)
        self.assertIn("m-a", maps)
        # el slot roto fue sobreescrito (nada stale en la config)
        self.assertNotIn("m-viejo", drv.configs["7001"]["hostpci1"])

    def test_reattach_zero_gpu_noop(self):
        drv = _GpuDrv()
        with mock.patch.object(app, "_driver_for_node", lambda nid: drv):
            got = _run(app._ai_gpu_reattach_for_start(7001, "pve-1", want=0))
        self.assertEqual(got, "")
        self.assertEqual(drv.claims, 0)


class TestUserDataMultiGpu(unittest.TestCase):
    def _spec(self, gpu, cmd=None):
        return ai_spec.ImageSpec(
            id="q", name="q", description="d", image="img:1", engine="basalt",
            model="m", api="openai", port=8830, health_path="/health",
            cpu=8, ram_mb=32768, disk_gb=100, gpu=gpu,
            gpu_model="RTX A5000", vram_mb=24576 if gpu else 0,
            command=cmd or ["--gpu", "0", "--port", "8830", "--max-context", "131072"],
            limits={})

    def test_two_gpus_pool_flags(self):
        ud = aib._ai_vm_user_data(self._spec(2))
        self.assertIn("--gpu 0,1", ud)
        self.assertIn("--gpu-mode pool", ud)
        self.assertIn("GPU_REQUIRED=2", ud)

    def test_single_gpu_unchanged(self):
        ud = aib._ai_vm_user_data(self._spec(1))
        self.assertIn("--gpu 0", ud)
        self.assertNotIn("--gpu-mode", ud)
        self.assertNotIn("0,1", ud)

    def test_bake_untouched(self):
        ud = aib._ai_vm_user_data(self._spec(2), bake=True)
        self.assertNotIn("--gpu-mode", ud)

    def test_gpu_all_rewritten(self):
        ud = aib._ai_vm_user_data(
            self._spec(2, cmd=["--gpu", "all", "--port", "8830"]))
        self.assertIn("--gpu 0,1", ud)
        self.assertIn("--gpu-mode pool", ud)

    def test_alias_from_engine_params(self):
        spec = ai_spec.ImageSpec(**{**self._spec(2).__dict__, "limits": {}})
        spec = ai_spec.apply_engine_params(spec, {"model_alias": "cita-agent"})
        ud = aib._ai_vm_user_data(spec)
        self.assertIn("--alias", ud)
        self.assertIn("cita-agent", ud)


class TestVmCreateGpuInt(unittest.TestCase):
    def test_bool_still_accepted(self):
        self.assertEqual(app.VMCreate(gpu=True).gpu, 1)
        self.assertEqual(app.VMCreate(gpu=False).gpu, 0)

    def test_int_n(self):
        self.assertEqual(app.VMCreate(gpu=2).gpu, 2)

    def test_string_number(self):
        self.assertEqual(app.VMCreate(gpu="2").gpu, 2)


if __name__ == "__main__":
    unittest.main()