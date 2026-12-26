"""Regresión: QEMU no puede combinar -nographic con -daemonize."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent"))
import nubecita_agent as na  # noqa: E402


class TestQemuArgv(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = na.QemuRuntime(base_image="/tmp/base.qcow2", vm_dir=self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_daemon_argv_has_no_nographic(self):
        argv = self.runtime._qemu_argv(6100, {"cpu": 1, "ram_mb": 1024, "disk_gb": 10})
        self.assertIn("-daemonize", argv)
        self.assertNotIn("-nographic", argv)
        self.assertIn("-qmp", argv)


if __name__ == "__main__":
    unittest.main()
