#!/usr/bin/env python3
"""Tests del agente para AI endpoints ejecutados DENTRO de VMs.

No hay despliegue de Docker en el host: el agente sólo configura la VM QEMU
con cloud-init y publica el puerto del Engine por loopback.
"""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class AIAgentVMTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "nubecita_agent_ai_test", ROOT / "agent" / "nubecita_agent.py"
        )
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_no_host_engine_create_command(self):
        self.assertFalse(hasattr(self.mod.Agent, "ai_endpoint_create"))

    def test_qemu_argv_forwards_engine_port_per_vm(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = self.mod.QemuRuntime(base_image="/tmp/base.qcow2", vm_dir=tmp)
            spec = {
                "cpu": 4, "ram_mb": 8192, "disk_gb": 40,
                "engine_host_port": 30000, "engine_port": 8000,
            }
            argv = rt._qemu_argv(6100, spec)
            netdev = argv[argv.index("-netdev") + 1]
            self.assertIn("hostfwd=tcp:127.0.0.1:2200-:22", netdev)
            self.assertIn(
                "hostfwd=tcp:127.0.0.1:30000-:8000", netdev,
            )
            # Una VM sin Engine no expone puertos adicionales.
            plain = rt._qemu_argv(6101, {"cpu": 1, "ram_mb": 512})
            self.assertNotIn("30000", plain[plain.index("-netdev") + 1])

    def test_cloudinit_uses_supplied_user_data_and_ssh_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = self.mod.QemuRuntime(base_image="/tmp/base.qcow2", vm_dir=tmp)
            rt._vm_path(6100).mkdir(parents=True)
            spec = {
                "user_data": "#cloud-config\nruncmd:\n  - [ bash, /opt/nubecita-ai/bootstrap.sh ]\n",
                "ssh_keys": ["ssh-ed25519 AAAATEST user@example"],
            }
            with mock.patch.object(self.mod.subprocess, "run"), \
                 mock.patch.object(self.mod, "_find_iso_tool", return_value="genisoimage"):
                rt._create_cloudinit_iso(6100, spec)
            user_data = (rt._vm_path(6100) / "user-data").read_text()
            self.assertIn("nubecita-ai/bootstrap.sh", user_data)
            self.assertIn("ssh_authorized_keys:", user_data)
            self.assertIn("ssh-ed25519 AAAATEST user@example", user_data)

    def test_tunnel_allows_engine_port_only_from_live_vm_spec(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = self.mod.QemuRuntime(base_image="/tmp/base.qcow2", vm_dir=tmp)
            rt._vm_path(6100).mkdir(parents=True)
            rt._save_spec(6100, {"engine_host_port": 30000, "engine_port": 8000})
            rt.inventory = lambda: {"6100": "running", "6101": "absent"}
            agent = self.mod.Agent("http://127.0.0.1:9", "node-test", "cred", rt)
            ports = agent._allowed_tunnel_ports()
            self.assertIn(30000, ports)
            # No permite un puerto arbitrario que no esté en el spec de una VM.
            self.assertNotIn(39999, ports)


if __name__ == "__main__":
    unittest.main()
