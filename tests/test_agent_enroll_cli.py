#!/usr/bin/env python3
"""Tests del CLI del agente: enroll persiste --runtime/--advertise-host y
cmd_run reutiliza los valores guardados cuando no hay flags.

Sin red, sin KVM: preflight y HTTP están parcheados con fake data.
"""
import argparse
import importlib.util
import json
import stat
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAKE_PREFLIGHT = {
    "os": "linux",
    "arch": "x86_64",
    "cpu": 4,
    "ram_mb": 8192,
    "disk_gb": 100,
    "gpus": [],
    "runtime": "fake",
    "ok": True,
    "checks": [{"name": "kvm", "ok": True, "detail": "fake"}],
    "capabilities": {"kvm": True, "qemu": True},
}

FAKE_ENROLL_RESULT = {"node_id": "node-1", "credential": "***"}


def load_module():
    spec = importlib.util.spec_from_file_location(
        "nubecita_agent_enroll_test", ROOT / "agent" / "nubecita_agent.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_args(**overrides):
    base = dict(
        server="http://srv.example:9000",
        token="***",
        node_class="dedicated",
        schedule=None,
        idle_seconds=300,
        no_tunnel=False,
        runtime="auto",
        advertise_host=None,
        json=False,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


class EnrollCliTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config_dir = Path(self.tmp.name) / "config"
        self.config_file = self.config_dir / "config.json"
        self.addCleanup(self.tmp.cleanup)

    def _patch_env(self, config=None):
        if config is not None:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            self.config_file.write_text(json.dumps(config))
        return (
            mock.patch.object(self.mod, "CONFIG_DIR", self.config_dir),
            mock.patch.object(self.mod, "CONFIG_FILE", self.config_file),
            mock.patch.object(self.mod, "run_preflight", return_value=dict(FAKE_PREFLIGHT)),
            mock.patch.object(self.mod, "_http_request", return_value=dict(FAKE_ENROLL_RESULT)),
        )

    def test_enroll_persists_installer_args(self):
        """Enroll con los flags exactos del instalador guarda runtime y host, modo 600."""
        patches = self._patch_env()
        with patches[0], patches[1], patches[2], patches[3]:
            self.mod.cmd_enroll(
                make_args(runtime="fake", advertise_host="10.0.0.9")
            )
        config = json.loads(self.config_file.read_text())
        self.assertEqual(config["runtime"], "fake")
        self.assertEqual(config["advertise_host"], "10.0.0.9")
        self.assertEqual(config["node_id"], "node-1")
        mode = stat.S_IMODE(self.config_file.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_enroll_defaults_without_flags(self):
        """Enroll sin flags persiste runtime=auto y advertise_host=''."""
        patches = self._patch_env()
        with patches[0], patches[1], patches[2], patches[3]:
            self.mod.cmd_enroll(make_args())
        config = json.loads(self.config_file.read_text())
        self.assertEqual(config["runtime"], "auto")
        self.assertEqual(config["advertise_host"], "")

    def test_cmd_run_uses_stored_values_without_flags(self):
        """cmd_run sin flags usa runtime y advertise_host guardados en config."""
        stored = {
            "server": "http://srv.example:9000",
            "node_id": "node-1",
            "credential": "***",
            "node_class": "dedicated",
            "schedule": "",
            "idle_seconds": 300,
            "tunnel": False,
            "runtime": "fake",
            "advertise_host": "10.0.0.9",
        }
        captured = {}

        class FakeAgent:
            def __init__(self, server, node_id, credential, runtime,
                         advertise_host=None, owner_policy=None, tunnel_enabled=False):
                captured["server"] = server
                captured["node_id"] = node_id
                captured["credential"] = credential
                captured["runtime"] = runtime
                captured["advertise_host"] = advertise_host
                captured["owner_policy"] = owner_policy
                captured["tunnel_enabled"] = tunnel_enabled

            def run(self):
                captured["ran"] = True

            def stop(self):
                pass

        class FakeRuntimeStub:
            pass

        patches = self._patch_env(config=stored)
        with patches[0], patches[1], patches[2], patches[3], \
             mock.patch.object(self.mod, "Agent", FakeAgent), \
             mock.patch.object(self.mod, "FakeRuntime", FakeRuntimeStub):
            args = make_args(runtime=None, advertise_host=None)
            args.no_tunnel = True
            self.mod.cmd_run(args)

        self.assertTrue(captured.get("ran"))
        self.assertEqual(captured["advertise_host"], "10.0.0.9")
        self.assertIsInstance(captured["runtime"], FakeRuntimeStub)
        self.assertEqual(captured["node_id"], "node-1")


class UserAgentTest(unittest.TestCase):
    """Cloudflare 1010: todo request debe salir con User-Agent no-urllib."""

    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def _patch_urlopen(self, captured):
        class FakeResponse:
            def read(self):
                return b"{}"

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None):
            captured["req"] = req
            return FakeResponse()

        return mock.patch.object(urllib.request, "urlopen", fake_urlopen)

    @staticmethod
    def _headers_of(req):
        # Request.capitalize() guarda "User-Agent" como "User-agent"; normalizamos.
        return {k.lower(): v for k, v in req.headers.items()}

    def test_http_request_sends_agent_user_agent(self):
        captured = {}
        with self._patch_urlopen(captured):
            result = self.mod._http_request(
                "POST", "https://x.test/agent/enroll", body={}
            )
        self.assertEqual(result, {})
        headers = self._headers_of(captured["req"])
        self.assertEqual(headers.get("user-agent"), "nubecita-agent/1.0")
        self.assertEqual(headers.get("accept"), "application/json")

    def test_caller_user_agent_is_preserved(self):
        captured = {}
        with self._patch_urlopen(captured):
            self.mod._http_request(
                "POST", "https://x.test/agent/enroll",
                headers={"User-Agent": "custom/2.0"}, body={},
            )
        headers = self._headers_of(captured["req"])
        self.assertEqual(headers.get("user-agent"), "custom/2.0")

    def test_agent_headers_include_user_agent(self):
        agent = self.mod.Agent("https://srv.test", "node-1", "cred", runtime=object())
        headers = agent._headers()
        self.assertEqual(headers["User-Agent"], "nubecita-agent/1.0")
        self.assertTrue(headers["Authorization"].startswith("Bearer "))


if __name__ == "__main__":
    unittest.main()