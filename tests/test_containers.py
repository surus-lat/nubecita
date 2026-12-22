#!/usr/bin/env python3
"""Tests para DockerContainerDriver (containers.py) y endpoints /service sin Nomad."""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio
import importlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import containers


class _FakeProc:
    def __init__(self, rc=0, stdout=b"", stderr=b""):
        self.returncode = rc
        self._out = stdout
        self._err = stderr

    async def communicate(self):
        return self._out, self._err


class TestDockerContainerDriverUnit(unittest.TestCase):
    def test_create_service_and_rollback_on_partial_failure(self):
        calls = []

        async def _fake_exec(*args, **kwargs):
            calls.append(args)
            # args: ("docker", "run", ...) or ("docker", "port", ...) or ("docker", "rm", ...)
            if args[:2] == ("docker", "run"):
                if "nb-web-1" in args:
                    return _FakeProc(1, b"", b"image pull failed")
                return _FakeProc(0, b"cid-0\n", b"")
            if args[:2] == ("docker", "port"):
                return _FakeProc(0, b"0.0.0.0:32768\n", b"")
            if args[:2] == ("docker", "ps"):
                return _FakeProc(0, b"nb-web-0\n", b"")
            if args[:2] == ("docker", "rm"):
                return _FakeProc(0, b"nb-web-0\n", b"")
            return _FakeProc(0, b"", b"")

        drv = containers.DockerContainerDriver(docker_bin="docker")
        with patch("asyncio.create_subprocess_exec", side_effect=_fake_exec):
            with self.assertRaises(containers.ContainerError) as ctx:
                asyncio.run(drv.create_service("web", "nginx:alpine", 1, 256, replicas=2, port=80, client_id="c1"))
        self.assertIn("docker_submit_failed", ctx.exception.detail)
        # Verify rollback removed replica 0
        self.assertTrue(any(c[:2] == ("docker", "rm") and "nb-web-0" in c for c in calls))

    def test_create_list_ports_logs_scale_delete(self):
        existing = []

        async def _fake_exec(*args, **kwargs):
            if args[:2] == ("docker", "run"):
                name = [a.split("=", 1)[1] if a.startswith("--name=") else None for a in args]
                cname = args[args.index("--name") + 1]
                existing.append(cname)
                return _FakeProc(0, f"id-{cname}\n".encode(), b"")
            if args[:2] == ("docker", "port"):
                return _FakeProc(0, b"0.0.0.0:49152\n", b"")
            if args[:2] == ("docker", "ps"):
                rows = [json.dumps({"ID": c, "Names": c}) for c in existing]
                return _FakeProc(0, ("\n".join(rows) + ("\n" if rows else "")).encode(), b"")
            if args[:2] == ("docker", "inspect"):
                info = [{
                    "Config": {"Image": "nginx:alpine", "Labels": {
                        "nubecita.image": "nginx:alpine", "nubecita.port": "80", "nubecita.client": "cli1",
                    }},
                    "HostConfig": {"NanoCpus": 1000000000, "Memory": 268435456},
                }]
                return _FakeProc(0, json.dumps(info).encode(), b"")
            if args[:2] == ("docker", "logs"):
                cname = args[-1]
                return _FakeProc(0, f"ready {cname}\n".encode(), b"")
            if args[:2] == ("docker", "stop"):
                return _FakeProc(0, b"", b"")
            if args[:2] == ("docker", "start"):
                return _FakeProc(0, b"", b"")
            if args[:2] == ("docker", "rm"):
                for a in args[3:]:
                    if a in existing:
                        existing.remove(a)
                return _FakeProc(0, b"", b"")
            return _FakeProc(0, b"", b"")

        drv = containers.DockerContainerDriver(docker_bin="docker")
        with patch("asyncio.create_subprocess_exec", side_effect=_fake_exec):
            res = asyncio.run(drv.create_service("api", "nginx:alpine", 1, 256, replicas=1, port=80, client_id="c1"))
            self.assertEqual(res["ports"], [49152])
            asyncio.run(drv.scale_service("api", 3))
            self.assertEqual(len(existing), 3)
            asyncio.run(drv.scale_service("api", 1))
            self.assertEqual(len(existing), 1)
            logs = asyncio.run(drv.logs("api"))
            self.assertIn("ready nb-api-0", logs)
            asyncio.run(drv.delete_service("api"))
            self.assertEqual(existing, [])


class TestDockerServiceEndpoints(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        os.environ["CLOUDAPI_DB"] = self.tmp.name
        os.environ["ADMIN_TOKEN"] = "adm-docker-test"
        os.environ["CLOUDAPI_ADMIN_TOKEN"] = "adm-docker-test"
        os.environ["CONTAINER_BACKEND"] = "docker"
        os.environ.pop("NOMAD_HOST", None)
        import app as app_mod
        importlib.reload(app_mod)
        self.app = app_mod
        from fastapi.testclient import TestClient
        self.client = TestClient(self.app.app)

        cr = self.client.post("/admin/clients",
                              headers={"Authorization": "Bearer adm-docker-test"},
                              json={"id": "cli1", "cpu_quota": 16, "ram_quota_mb": 32768,
                                    "disk_quota_gb": 200, "max_vms": 10, "max_containers": 10})
        self.assertEqual(cr.status_code, 200, cr.text)
        self.tok = cr.json()["token"]
        self.hdr = {"Authorization": f"Bearer {self.tok}"}

    def tearDown(self):
        os.environ.pop("CONTAINER_BACKEND", None)
        try:
            os.unlink(self.tmp.name)
        except OSError:
            pass

    def test_docker_service_full_lifecycle(self):
        with patch.object(self.app.docker_driver, "create_service", new=AsyncMock(return_value={"job_id": "app1", "ports": [39001]})):
            r = self.client.post("/service", headers=self.hdr, json={
                "name": "app1", "image": "nginx:alpine", "cpu": 1, "ram_mb": 256, "replicas": 1, "port": 80,
            })
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        job_id = data["job_id"]
        self.assertEqual(data["backend"], "docker")
        self.assertEqual(data["ports"], [39001])

        with patch.object(self.app.docker_driver, "service_ports", new=AsyncMock(return_value=[39001])):
            svcs = self.client.get("/service", headers=self.hdr).json()
        self.assertEqual(len(svcs), 1)
        self.assertEqual(svcs[0]["ports"], [39001])

        with patch.object(self.app.docker_driver, "logs", new=AsyncMock(return_value="listening on 80")):
            lg = self.client.get(f"/service/job/logs?job_id={job_id}", headers=self.hdr)
        self.assertEqual(lg.status_code, 200)
        self.assertIn("listening", lg.json()["logs"])

        with patch.object(self.app.docker_driver, "stop_service", new=AsyncMock(return_value=None)):
            st = self.client.post(f"/service/job/{job_id}/stop", headers=self.hdr)
        self.assertEqual(st.status_code, 200)
        self.assertEqual(st.json()["status"], "stopped")

        with patch.object(self.app.docker_driver, "start_service", new=AsyncMock(return_value=None)):
            up = self.client.post(f"/service/job/{job_id}/start", headers=self.hdr)
        self.assertEqual(up.status_code, 200)
        self.assertEqual(up.json()["status"], "running")

        with patch.object(self.app.docker_driver, "_ps_service", new=AsyncMock(return_value=[f"nb-{job_id}-0"])), \
             patch.object(self.app.docker_driver, "scale_service", new=AsyncMock(return_value=None)):
            sc = self.client.post(f"/service/job/{job_id}/scale", headers=self.hdr, json={"replicas": 2})
        self.assertEqual(sc.status_code, 200)
        self.assertEqual(sc.json()["replicas"], 2)

        with patch.object(self.app.docker_driver, "delete_service", new=AsyncMock(return_value=None)):
            dl = self.client.delete(f"/service/{job_id}", headers=self.hdr)
        self.assertEqual(dl.status_code, 200)

    def test_docker_submit_failure_rolls_back_ledger(self):
        with patch.object(self.app.docker_driver, "create_service",
                          new=AsyncMock(side_effect=containers.ContainerError(502, "daemon down"))):
            r = self.client.post("/service", headers=self.hdr, json={
                "name": "bad1", "image": "nginx:alpine", "cpu": 1, "ram_mb": 256, "replicas": 1,
            })
        self.assertEqual(r.status_code, 502)
        with sqlite3.connect(self.tmp.name) as c:
            row = c.execute("SELECT status, status_reason FROM resources WHERE ref_id='cli1-bad1'").fetchone()
        self.assertEqual(row[0], "deleted")
        self.assertIn("docker_submit_failed", row[1] or "")


if __name__ == "__main__":
    unittest.main()
