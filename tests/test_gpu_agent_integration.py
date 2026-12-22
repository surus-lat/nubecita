#!/usr/bin/env python3
"""Tests para integración GPU del agente (detección, capacidad y heartbeat)."""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent.nubecita_agent as na
from drivers.agent import AgentDriver


class TestGpuSysfs(unittest.TestCase):
    def _fake_pci(self, root: Path):
        bus = root / "bus" / "pci" / "devices"
        groups = root / "kernel" / "iommu_groups" / "7" / "devices"
        groups.mkdir(parents=True)
        drv_dir = root / "fake-drivers"
        drv_dir.mkdir()

        funcs = [
            ("0000:01:00.0", "0x10de", "0x030000", "0x0de3"),
            ("0000:01:00.1", "0x10de", "0x040300", "0x0bea"),
        ]
        for addr, vendor, pci_class, device in funcs:
            d = bus / addr
            d.mkdir(parents=True)
            (d / "vendor").write_text(vendor + "\n")
            (d / "class").write_text(pci_class + "\n")
            (d / "device").write_text(device + "\n")
            drv = drv_dir / "nouveau"
            drv.mkdir(exist_ok=True)
            os.symlink(drv, d / "driver")
            os.symlink(d, groups / addr)
            os.symlink(groups.parent, d / "iommu_group")
        return drv_dir

    def test_detecta_gt635m_y_bloquea_si_no_vfio(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._fake_pci(root)
            with mock.patch.object(na, "_lspci_gpu_model", return_value=""):
                gpus = na._detect_gpus_sysfs(root)
            self.assertEqual(len(gpus), 1)
            gpu = gpus[0]
            self.assertEqual(gpu["addr"], "0000:01:00.0")
            self.assertEqual(gpu["model"], "GeForce GT 635M")
            self.assertEqual(gpu["source"], "sysfs")
            self.assertFalse(gpu["passthrough_ready"])
            self.assertIn("driver del host", gpu["passthrough_blocker"])

    def test_marca_reclamable_solo_con_todas_las_funciones_vfio(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drv_dir = self._fake_pci(root)
            vfio = drv_dir / "vfio-pci"
            vfio.mkdir()
            for dev in (root / "kernel" / "iommu_groups" / "7" / "devices").iterdir():
                real = Path(os.path.realpath(dev))
                (real / "driver").unlink()
                os.symlink(vfio, real / "driver")
            with mock.patch.object(na, "_lspci_gpu_model", return_value=""):
                gpus = na._detect_gpus_sysfs(root)
            self.assertTrue(gpus[0]["passthrough_ready"])
            self.assertEqual(gpus[0]["passthrough_blocker"], "")


    def test_guard_detecta_salida_nvidia_activa(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pci = root / "bus" / "pci" / "devices" / "0000:01:00.0"
            pci.mkdir(parents=True)
            drm = root / "class" / "drm"
            card = drm / "card0"
            card.mkdir(parents=True)
            os.symlink(pci, card / "device")
            conn = drm / "card0-eDP-1"
            conn.mkdir()
            (conn / "status").write_text("connected\n")
            (conn / "enabled").write_text("enabled\n")
            self.assertTrue(na._gpu_drives_active_display("0000:01:00.0", root))

    def test_guard_ignora_intel_y_nvidia_sin_salida(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pci = root / "bus" / "pci" / "devices" / "0000:01:00.0"
            pci.mkdir(parents=True)
            drm = root / "class" / "drm"
            card = drm / "card0"
            card.mkdir(parents=True)
            os.symlink(pci, card / "device")
            conn = drm / "card0-HDMI-A-1"
            conn.mkdir()
            (conn / "status").write_text("disconnected\n")
            (conn / "enabled").write_text("disabled\n")
            self.assertFalse(na._gpu_drives_active_display("0000:01:00.0", root))

    def _fake_video_fn(self, root: Path, addr: str, vendor: str,
                       driver: str, outputs: list[tuple[str, str, str]]):
        """Crea una controladora PCI de video y sus conectores DRM."""
        dev = root / "bus" / "pci" / "devices" / addr
        dev.mkdir(parents=True)
        (dev / "vendor").write_text(vendor + "\n")
        (dev / "class").write_text("0x030000\n")
        (dev / "device").write_text("0x0166\n")
        drv = root / "fake-drivers" / driver
        drv.mkdir(parents=True, exist_ok=True)
        os.symlink(drv, dev / "driver")
        card_name = "card" + str(len(list((root / "class" / "drm").glob("card[0-9]*"))))
        card = root / "class" / "drm" / card_name
        card.mkdir(parents=True)
        os.symlink(dev, card / "device")
        for suffix, status, enabled in outputs:
            conn = root / "class" / "drm" / f"{card_name}-{suffix}"
            conn.mkdir()
            (conn / "status").write_text(status + "\n")
            (conn / "enabled").write_text(enabled + "\n")
        return dev

    def test_video_fallback_detecta_igpu_con_panel_conectado(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._fake_video_fn(
                root, "0000:00:02.0", "0x8086", "i915",
                [("LVDS-1", "connected", "disabled")],
            )
            with mock.patch.object(na, "_lspci_gpu_model", return_value=""):
                fallback = na._video_fallback(root)
            self.assertIsNotNone(fallback)
            self.assertEqual(fallback["addr"], "0000:00:02.0")
            self.assertEqual(fallback["driver"], "i915")
            self.assertEqual(fallback["connector"], "card0-LVDS-1")

    def test_video_fallback_igpu_con_driver_de_firmware(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._fake_video_fn(
                root, "0000:00:02.0", "0x8086", "simpledrm",
                [("eDP-1", "connected", "enabled")],
            )
            fallback = na._video_fallback(root)
            self.assertIsNotNone(fallback)
            self.assertEqual(fallback["vendor"], "0x8086")
            self.assertEqual(fallback["connector"], "card0-eDP-1")

    def test_display_activo_no_depende_de_un_solo_campo_drm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._fake_video_fn(
                root, "0000:01:00.0", "0x10de", "nouveau",
                [("VGA-2", "disconnected", "enabled")],
            )
            self.assertTrue(na._gpu_drives_active_display("0000:01:00.0", root))

    def test_video_fallback_no_promete_video_sin_salida_conectada(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._fake_video_fn(
                root, "0000:00:02.0", "0x8086", "i915",
                [("LVDS-1", "disconnected", "disabled")],
            )
            self.assertIsNone(na._video_fallback(root))

    def test_nvidia_functions_incluye_path_y_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._fake_pci(root)
            with mock.patch.object(na, "NUBECITA_SYSFS_ROOT", root), \
                 mock.patch.object(na, "_lspci_gpu_model", return_value=""):
                funcs = na._nvidia_pci_functions()
            self.assertTrue(funcs)
            self.assertIn("path", funcs[0])
            self.assertIn("model", funcs[0])

    def test_setup_preserva_video_con_igpu_y_sigue_vfio(self):
        funcs = [{"addr": "0000:01:00.0", "id": "10de:0de3", "class": 3,
                  "driver": "nouveau", "path": "/fake", "model": "GT 635M"}]
        fallback = {"addr": "0000:00:02.0", "vendor": "0x8086",
                    "driver": "i915", "model": "Intel HD", "connector": "card1-LVDS-1"}
        with mock.patch.object(na, "_nvidia_pci_functions", return_value=funcs), \
             mock.patch.object(na, "gpu_setup_status", return_value={"gpus": []}), \
             mock.patch.object(na, "_gpu_drives_active_display", return_value=True), \
             mock.patch.object(na, "_video_fallback", return_value=fallback), \
             mock.patch.object(na, "_cpu_vendor", return_value="genuineintel"), \
             mock.patch.object(na.os, "geteuid", return_value=0), \
             mock.patch.object(na.platform, "system", return_value="Linux"), \
             mock.patch.object(na, "_write_if_changed", return_value=False) as m_write, \
             mock.patch.object(na, "_ensure_line", return_value=False), \
             mock.patch.object(na, "_run_root_step", return_value=(0, "")), \
             mock.patch.object(na.shutil, "which", return_value=None):
            report = na.configure_gpu_passthrough(apply=True)
        self.assertTrue(report["ok"])
        self.assertTrue(report["display_preserved"])
        self.assertEqual(report["video_fallback"]["addr"], "0000:00:02.0")
        self.assertTrue(any("video local se conserva" in w for w in report["warnings"]))
        grub_writes = [
            c for c in m_write.call_args_list
            if "99-nubecita-gpu.cfg" in str(c.args[0])
        ]
        self.assertTrue(grub_writes)
        self.assertIn("intel_iommu=on", grub_writes[0].args[1])

    def test_setup_bloquea_si_no_hay_respaldo_de_video(self):
        funcs = [{"addr": "0000:01:00.0", "id": "10de:0de3", "class": 3,
                  "driver": "nouveau", "path": "/fake", "model": "GT 635M"}]
        with mock.patch.object(na, "_nvidia_pci_functions", return_value=funcs), \
             mock.patch.object(na, "gpu_setup_status", return_value={"gpus": []}), \
             mock.patch.object(na, "_gpu_drives_active_display", return_value=True), \
             mock.patch.object(na, "_video_fallback", return_value=None), \
             mock.patch.object(na.os, "geteuid", return_value=0), \
             mock.patch.object(na.platform, "system", return_value="Linux"):
            report = na.configure_gpu_passthrough(apply=True)
        self.assertFalse(report["ok"])
        self.assertFalse(report["display_preserved"])
        self.assertIn("video local", report["error"])
        self.assertEqual(report["changes"], [])

    def test_gpu_inventory_no_reclamable_si_falta_passthrough(self):
        d = AgentDriver({"id": "agent-test", "hostname": "test"})
        hb = {
            "free_capacity_json": json.dumps({"gpus": [
                {"model": "GT 635M", "addr": "0000:01:00.0",
                 "in_use_by": None, "passthrough_ready": False}
            ]})
        }
        with mock.patch.object(d, "_get_last_heartbeat", return_value=hb):
            self.assertEqual(asyncio.run(d.free_gpus()), [])

    def test_gpu_inventory_preserva_nodos_antiguos_sin_flag(self):
        d = AgentDriver({"id": "agent-test", "hostname": "test"})
        hb = {"free_capacity_json": json.dumps({"gpus": [
            {"model": "RTX 3090", "addr": "0000:01:00.0", "in_use_by": None}
        ]})}
        with mock.patch.object(d, "_get_last_heartbeat", return_value=hb):
            free = asyncio.run(d.free_gpus())
        self.assertEqual(len(free), 1)
        self.assertNotIn("passthrough_ready", free[0])
        # La compatibilidad se aplica en el filtro, sin reescribir el heartbeat.


class _GpuRuntime:
    def inventory(self):
        return {}

    def free_capacity(self):
        return {
            "cpu_free": 4, "ram_free_mb": 4096, "disk_free_gb": 100,
            "gpus": [
                {"model": "GT 635M", "addr": "0000:01:00.0",
                 "driver": "vfio-pci", "passthrough_ready": True},
                {"model": "GT 730", "addr": "0000:02:00.0",
                 "driver": "nouveau", "passthrough_ready": False},
            ],
        }


class _Owner:
    def state(self):
        return False, "idle_off"


class TestHeartbeatGpuCapabilities(unittest.TestCase):
    def test_heartbeat_incluye_deteccion_y_passthrough_por_separado(self):
        a = object.__new__(na.Agent)
        a.runtime = _GpuRuntime()
        a._owner_policy = _Owner()
        a.server = "http://example.invalid"
        a.node_id = "agent-test"
        a.token = "x"
        a._headers = lambda: {}
        a._url = lambda path: f"http://example.invalid{path}"
        a._get_ssh_reach = lambda inv: True
        captured = {}

        def fake_request(method, url, headers=None, body=None, timeout=30):
            captured.update(body)
            return {"ok": True}

        with mock.patch.object(na, "_http_request", side_effect=fake_request), \
             mock.patch.object(na, "collect_gpu_metrics", return_value={}):
            a.heartbeat()

        self.assertEqual(captured["capabilities"]["gpu_count"], 2)
        self.assertEqual(captured["capabilities"]["gpu_passthrough_count"], 1)
        self.assertEqual(captured["capabilities"]["gpu_pending_count"], 1)
        self.assertEqual(captured["capabilities"]["gpu_drivers"], ["nouveau", "vfio-pci"])
        self.assertEqual(len(captured["gpus"]), 2)


if __name__ == "__main__":
    unittest.main()
