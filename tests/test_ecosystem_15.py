#!/usr/bin/env python3
"""Suite de tests para Issue #15 (IncusDriver, export VM, reservas Blazar,
OIDC device flow, telemetría GPU/Prometheus, plantillas, burn-in y SBOM/LBoM).
"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _setup_isolated_app(tmp_dir: str):
    os.environ.setdefault("CLOUDAPI_DB", os.path.join(tmp_dir, "eco15.db"))
    import app as app_mod
    import jobqueue
    import drivers

    db_path = os.path.join(tmp_dir, "eco15.db")
    app_mod.DB = db_path
    app_mod.ADMIN_TOKEN = "adm-test-15"
    drivers.registry.clear_cache()

    app_mod._init_db()
    app_mod._init_users()
    app_mod._migrate_users()
    app_mod._credit_rates_init()
    app_mod._migrate_user_tokens()
    app_mod._migrate_nodes()
    app_mod._migrate_agent_tables()
    app_mod._migrate_federation()
    app_mod._migrate_tickets()
    app_mod._PROVIDER_KINDS["fake"] = drivers.fake.FakeDriver
    with app_mod.db() as c:
        c.execute("DELETE FROM nodes WHERE id='pve-1'")
        jobqueue.migrate(c)
    return app_mod


def _seed_user(app_mod, username: str, token: str, credits: float = 1000.0):
    with app_mod.db() as c:
        c.execute(
            "INSERT OR REPLACE INTO users (username, role, token_hash, cpu_quota, ram_quota_mb, disk_quota_gb, max_vms, credits) "
            "VALUES (?, 'client', ?, 32, 65536, 500, 10, ?)",
            (username, app_mod._hash(token), credits),
        )
        c.execute(
            "INSERT OR REPLACE INTO clients (id, token_hash, cpu_quota, ram_quota_mb, disk_quota_gb, max_vms, ssh_key) "
            "VALUES (?, ?, 32, 65536, 500, 10, 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA test@user')",
            (username, app_mod._hash(token)),
        )
        c.execute(
            "INSERT OR REPLACE INTO user_tokens (username, token_hash, label) VALUES (?, ?, 'seed')",
            (username, app_mod._hash(token)),
        )
    return {"Authorization": f"Bearer {token}"}


class TestIncusDriverAndContainers(unittest.TestCase):
    def test_incus_driver_full_lifecycle_gpu_and_export(self):
        from drivers.incus import IncusDriver
        from drivers.registry import driver_for

        seen_projects = []
        state = {"created": None, "power": "Running", "deleted": False}

        def handler(request: httpx.Request) -> httpx.Response:
            if "project" in request.url.params:
                seen_projects.append(request.url.params["project"])
            path = request.url.path
            method = request.method
            if path == "/1.0/resources" and method == "GET":
                return httpx.Response(200, json={
                    "type": "sync",
                    "metadata": {
                        "cpu": {"total": 16},
                        "memory": {"used": 1024, "total": 32768},
                        "gpu": {"cards": [{"pci_address": "0000:01:00.0", "product": "RTX-4090", "vendor": "NVIDIA"}]},
                    },
                })
            if path == "/1.0/instances" and method == "POST":
                state["created"] = json.loads(request.content)
                return httpx.Response(202, json={"type": "async", "operation": "/1.0/operations/op-1"})
            if path == "/1.0/instances" and method == "GET":
                items = []
                if state["created"] and not state["deleted"]:
                    items.append({"name": state["created"]["name"], "type": state["created"]["type"]})
                return httpx.Response(200, json={"type": "sync", "metadata": items})
            if path == "/1.0/operations/op-1/wait":
                return httpx.Response(200, json={"type": "sync", "metadata": {"status_code": 200, "return": 0}})
            if path == "/1.0/instances/nb-7201/state" and method == "GET":
                if state["deleted"]:
                    return httpx.Response(404, text="not found")
                return httpx.Response(200, json={"type": "sync", "metadata": {"status": state["power"]}})
            if path == "/1.0/instances/nb-7201/state" and method == "PUT":
                body = json.loads(request.content)
                state["power"] = "Stopped" if body["action"] == "stop" else "Running"
                return httpx.Response(202, json={"type": "async", "operation": "/1.0/operations/op-1"})
            if path == "/1.0/instances/nb-7201/exec" and method == "POST":
                return httpx.Response(202, json={"type": "async", "operation": "/1.0/operations/op-1"})
            if path == "/1.0/instances/nb-7201/backups" and method == "POST":
                return httpx.Response(202, json={"type": "async", "operation": "/1.0/operations/op-1"})
            if path == "/1.0/instances/nb-7201/backups/export-7201/export" and method == "GET":
                return httpx.Response(200, content=b"FAKE-INCUS-TAR-GZ-DATA")
            if path == "/1.0/instances/nb-7201/backups/export-7201" and method == "DELETE":
                return httpx.Response(202, json={"type": "async", "operation": "/1.0/operations/op-1"})
            if path == "/1.0/instances/nb-7201" and method == "DELETE":
                state["deleted"] = True
                return httpx.Response(202, json={"type": "async", "operation": "/1.0/operations/op-1"})
            if path == "/1.0/instances/nb-7201" and method == "GET":
                return httpx.Response(200, json={"type": "sync", "metadata": state["created"] or {}})
            return httpx.Response(404, text=f"unexpected {method} {path}")

        row = {
            "id": "incus-1",
            "kind": "incus",
            "endpoint": "https://incus.local:8443",
            "capabilities_json": json.dumps({"project": "unrn"}),
        }
        reg_drv = driver_for(row)
        self.assertIsInstance(reg_drv, IncusDriver)

        drv = IncusDriver(row, transport=httpx.MockTransport(handler))

        async def _run():
            probe = await drv.probe()
            self.assertEqual(probe["project"], "unrn")
            gpus = await drv.free_gpus()
            self.assertEqual(len(gpus), 1)
            claim = await drv.claim_gpu("RTX-4090")
            self.assertEqual(claim["mapping_id"], "0000:01:00.0")
            self.assertEqual(await drv.free_gpus(), [])

            res = await drv.create_vm({
                "vmid": 7201, "name": "incus-gpu", "cpu": 4, "ram_mb": 8192, "disk_gb": 20,
                "gpu": True, "mapping_id": claim["mapping_id"], "ssh_keys": ["ssh-ed25519 AAAA test"],
            })
            self.assertEqual(res["status"], "running")
            self.assertEqual((await drv.exists_map())["7201"], "qemu")
            self.assertEqual((await drv.stop(7201))["status"], "stopped")
            self.assertEqual((await drv.start(7201))["status"], "running")
            await drv.inject_ssh(7201, "ssh-ed25519 AAAA k2")

            with tempfile.TemporaryDirectory() as td:
                exp = await drv.export_vm(7201, dest_path=os.path.join(td, "out.tar.gz"))
                self.assertEqual(exp["size_bytes"], len(b"FAKE-INCUS-TAR-GZ-DATA"))
                self.assertTrue(os.path.exists(exp["path"]))

            await drv.ensure_gone(7201)
            await drv.release_gpu(claim["mapping_id"])
            self.assertEqual(len(await drv.free_gpus()), 1)

        asyncio.run(_run())
        self.assertTrue(all(p == "unrn" for p in seen_projects))
        self.assertEqual(state["created"]["devices"]["gpu0"]["pci"], "0000:01:00.0")

    def test_incus_container_driver_apache2(self):
        import containers

        drv = containers.IncusContainerDriver(incus_bin="incus", project="docencia")
        calls = []

        async def fake_run(argv, timeout=60.0):
            calls.append(argv)
            if "list" in argv:
                return 0, json.dumps([
                    {"name": "nb-svc1-0", "status": "Running", "config": {"user.nubecita.service": "svc1"}}
                ]), ""
            if "console" in argv:
                return 0, "server listening on :8000", ""
            if "version" in argv:
                return 0, "7.0", ""
            return 0, "", ""

        with patch.object(containers, "_run_cmd", side_effect=fake_run), \
             patch("shutil.which", return_value="/usr/bin/incus"):
            async def _run():
                res = await drv.deploy("svc1", "c1", "vllm/vllm-openai:latest", cpu=2, ram_mb=2048, port=8000)
                self.assertEqual(res["backend"], "incus")
                st = await drv.status("svc1")
                self.assertEqual(st["status"], "running")
                self.assertIn("listening", await drv.logs("svc1"))
                self.assertEqual((await drv.health())["version"], "7.0")
                await drv.stop("svc1")
            asyncio.run(_run())
        self.assertTrue(any("--project" in c and "docencia" in c for c in calls))


class TestIssue15PlatformFeatures(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.app = _setup_isolated_app(self._tmp.name)
        self.client = TestClient(self.app.app)
        self.admin_hdr = {"Authorization": f"Bearer {self.app.ADMIN_TOKEN}"}

    def tearDown(self):
        self._tmp.cleanup()

    def test_scheduler_min_compute_cap_and_agent_burn_in(self):
        import scheduler
        from agent import nubecita_agent as ag

        fake_metrics = [{
            "index": "0", "addr": "0000:01:00.0", "model": "RTX 4090",
            "util_pct": 12.0, "mem_used_mb": 512.0, "mem_total_mb": 24576.0,
            "temp_c": 48.0, "compute_cap": "8.9", "pcie_gen": "4", "pcie_width": "16",
        }]
        with patch.object(ag, "collect_gpu_metrics", return_value=fake_metrics), \
             patch.object(ag, "detect_gpus", return_value=[{"addr": "0000:01:00.0", "model": "RTX 4090"}]):
            pf = ag.run_preflight(vm_dir=self._tmp.name)
        self.assertEqual(pf["capabilities"]["gpu_compute_cap"], "8.9")
        self.assertTrue(pf["capabilities"]["gpu_pcie_ok"])
        self.assertTrue(pf["capabilities"]["gpu_burn_ok"])

        cands = [
            scheduler.Candidate(
                node={"id": "old-gpu", "status": "online", "capacity_cpu": 8, "capacity_ram_mb": 16384, "capacity_disk_gb": 200},
                assigned={"cpu": 0, "ram_mb": 0, "disk_gb": 0},
                free_gpus=1,
                labels={"class": "dedicated", "origin": "local", "gpu_compute_cap": "7.5"},
            ),
            scheduler.Candidate(
                node={"id": "new-gpu", "status": "online", "capacity_cpu": 8, "capacity_ram_mb": 16384, "capacity_disk_gb": 200},
                assigned={"cpu": 0, "ram_mb": 0, "disk_gb": 0},
                free_gpus=1,
                labels={"class": "dedicated", "origin": "local", "gpu_compute_cap": "8.9"},
            ),
        ]
        dec = scheduler.schedule(cands, scheduler.Request(cpu=2, ram_mb=4096, disk_gb=20, gpu=True, min_compute_cap="8.0"))
        self.assertEqual(dec.node["id"], "new-gpu")

    def test_gpu_telemetry_metrics_and_idle_detection(self):
        # Enroll node via API with burn-in caps
        tok_r = self.client.post("/admin/agent-tokens", headers=self.admin_hdr, json={"ttl_seconds": 3600})
        self.assertEqual(tok_r.status_code, 200)
        enr = self.client.post("/agent/enroll", json={
            "token": tok_r.json()["token"],
            "hostname": "gpu-lab-01",
            "node_class": "dedicated",
            "cpu": 16, "ram_mb": 65536, "disk_gb": 500,
            "gpus": [{"addr": "0000:01:00.0", "model": "RTX-4090"}],
            "capabilities": {"gpu_compute_cap": "8.9", "gpu_pcie_ok": True, "gpu_burn_ok": True},
        })
        self.assertEqual(enr.status_code, 200)
        nid = enr.json()["node_id"]
        cred = enr.json()["credential"]

        # Seed a running GPU VM on this node so idle GPU detection (<10%) triggers
        _seed_user(self.app, "u_gpu", "tok_gpu")
        with self.app.db() as c:
            c.execute(
                "INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb, disk_gb, status, node_id, gpu_mapping) "
                "VALUES ('u_gpu', 'vm', '7501', 'train', 4, 8192, 20, 'running', ?, '0000:01:00.0')",
                (nid,),
            )

        hb = self.client.post(
            "/agent/heartbeat",
            headers={"Authorization": f"Bearer {cred}"},
            json={
                "cpu_free": 12, "ram_free_mb": 57344, "disk_free_gb": 480,
                "vm_states": {"7501": "running"},
                "gpu_metrics": [{
                    "index": "0", "addr": "0000:01:00.0", "model": "RTX-4090",
                    "util_pct": 2.5, "mem_used_mb": 400.0, "mem_total_mb": 24576.0, "temp_c": 41.0,
                }],
            },
        )
        self.assertEqual(hb.status_code, 200)

        m = self.client.get("/metrics")
        self.assertEqual(m.status_code, 200)
        self.assertIn("nubecita_nodes_total", m.text)
        self.assertIn("nubecita_gpu_utilization_pct", m.text)
        self.assertIn("nubecita_gpu_idle_reserved", m.text)
        self.assertIn(" 1\n", m.text)

        adm = self.client.get("/admin/gpu-telemetry", headers=self.admin_hdr)
        self.assertEqual(adm.status_code, 200)
        self.assertEqual(len(adm.json()["idle_reserved_gpus"]), 1)
        self.assertEqual(adm.json()["idle_reserved_gpus"][0]["node_id"], nid)

    def test_blazar_reservations_protect_capacity_and_templates(self):
        import drivers
        with self.app.db() as c:
            c.execute(
                "INSERT OR REPLACE INTO nodes (id, kind, endpoint, capacity_cpu, capacity_ram_mb, capacity_disk_gb, gpus, status, labels_json) "
                "VALUES ('fake-rsv', 'fake', '', 8, 16384, 200, 1, 'online', '{\"class\":\"dedicated\",\"origin\":\"local\"}')"
            )
        hdr_alice = _seed_user(self.app, "alice", "tok_alice")
        hdr_bob = _seed_user(self.app, "bob", "tok_bob")

        # Catalogo de templates y validación
        tpl_r = self.client.get("/templates")
        self.assertEqual(tpl_r.status_code, 200)
        ids = {t["id"] for t in tpl_r.json()["templates"]}
        self.assertTrue({"ubuntu-24.04", "nvidia-cuda-12.4", "vllm-inference", "jupyterlab-gpu"}.issubset(ids))

        bad_tpl = self.client.post("/vm", headers=hdr_bob, json={"cpu": 1, "ram_gb": 1, "disk_gb": 10, "template": "inexistente"})
        self.assertEqual(bad_tpl.status_code, 400)
        gpu_req = self.client.post("/vm", headers=hdr_bob, json={"cpu": 1, "ram_gb": 1, "disk_gb": 16, "template": "vllm-inference", "gpu": False})
        self.assertEqual(gpu_req.status_code, 400)

        now = time.time()
        r1 = self.client.post("/reservations", headers=hdr_alice, json={
            "cpu": 6, "ram_gb": 12, "disk_gb": 100, "gpu_count": 1,
            "start_at": now - 30, "end_at": now + 3600, "node_id": "fake-rsv", "reason": "Cursada IA",
        })
        self.assertEqual(r1.status_code, 200, r1.text)
        res_id = r1.json()["id"]

        # Reserva solapada que excede capacidad debe dar 409
        r_over = self.client.post("/reservations", headers=hdr_bob, json={
            "cpu": 4, "ram_gb": 4, "disk_gb": 20, "gpu_count": 0,
            "start_at": now, "end_at": now + 1800, "node_id": "fake-rsv",
        })
        self.assertEqual(r_over.status_code, 409)

        # Bob pide 4 CPUs (8 - 6 reservados por Alice = 2 libres para Bob) -> 409
        bob_vm = self.client.post("/vm", headers=hdr_bob, json={"cpu": 4, "ram_gb": 2, "disk_gb": 10})
        self.assertEqual(bob_vm.status_code, 409)

        # Alice cancela la reserva -> Bob ahora puede
        c_r = self.client.delete(f"/reservations/{res_id}", headers=hdr_alice)
        self.assertEqual(c_r.status_code, 200)
        bob_ok = self.client.post("/vm", headers=hdr_bob, json={"cpu": 4, "ram_gb": 2, "disk_gb": 10})
        self.assertEqual(bob_ok.status_code, 200, bob_ok.text)

    def test_vm_export_endpoint_tested_exit(self):
        import drivers
        with self.app.db() as c:
            c.execute(
                "INSERT OR REPLACE INTO nodes (id, kind, endpoint, capacity_cpu, capacity_ram_mb, capacity_disk_gb, gpus, status) "
                "VALUES ('fake-exp', 'fake', '', 8, 16384, 200, 0, 'online')"
            )
        hdr = _seed_user(self.app, "u_exp", "tok_exp")
        hdr_other = _seed_user(self.app, "u_other", "tok_other")

        drv = drivers.driver_for({"id": "fake-exp", "kind": "fake"})
        asyncio.run(drv.create_vm({"vmid": 7601, "cpu": 1, "ram_mb": 1024, "disk_gb": 10}))
        with self.app.db() as c:
            c.execute(
                "INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb, disk_gb, status, node_id) "
                "VALUES ('u_exp', 'vm', '7601', 'exp-vm', 1, 1024, 10, 'running', 'fake-exp')"
            )

        # Otro usuario no puede exportar
        r404 = self.client.get("/vm/7601/export", headers=hdr_other)
        self.assertEqual(r404.status_code, 404)

        r200 = self.client.get("/vm/7601/export", headers=hdr)
        self.assertEqual(r200.status_code, 200)
        self.assertTrue(r200.content.startswith(b"QFI\xfb"))

    def test_oidc_device_flow_and_cli_credentials(self):
        from cli import nubecita as cli_mod

        hdr = _seed_user(self.app, "oidc_user", "tok_oidc_web")
        dc = self.client.post("/auth/device/code", json={"client_name": "cli-lab"})
        self.assertEqual(dc.status_code, 200)
        dcode = dc.json()["device_code"]
        ucode = dc.json()["user_code"]

        # Pendiente antes de autorizar
        p1 = self.client.post("/auth/device/token", json={"device_code": dcode})
        self.assertEqual(p1.status_code, 400)
        self.assertEqual(p1.json()["error"], "authorization_pending")

        # Autorización web
        auth = self.client.post("/auth/device/authorize", headers=hdr, json={"user_code": ucode})
        self.assertEqual(auth.status_code, 200)

        # Canje por access_token
        p2 = self.client.post("/auth/device/token", json={"device_code": dcode})
        self.assertEqual(p2.status_code, 200)
        cli_tok = p2.json()["access_token"]
        self.assertEqual(p2.json()["username"], "oidc_user")

        # El token emitido autentica endpoints reales
        me = self.client.get("/me/credits", headers={"Authorization": f"Bearer {cli_tok}"})
        self.assertEqual(me.status_code, 200)

        # Single-use: segundo canje expira
        p3 = self.client.post("/auth/device/token", json={"device_code": dcode})
        self.assertEqual(p3.status_code, 400)

        # CLI parser + save credentials 0600
        creds_file = Path(self._tmp.name) / "creds.json"
        rc = cli_mod.main(["--credentials", str(creds_file), "--token", cli_tok, "login", "--username", "oidc_user"])
        self.assertEqual(rc, 0)
        self.assertTrue(creds_file.exists())
        self.assertEqual(json.loads(creds_file.read_text())["token"], cli_tok)

    def test_sbom_vex_and_banned_lbom_gate(self):
        from scripts import generate_sbom as sbom

        repo_root = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        self.assertEqual(sbom.check_banned_lbom(repo_root), [])
        spdx = sbom.build_spdx(repo_root, "0.1.0")
        vex = sbom.build_vex("0.1.0")
        self.assertEqual(spdx["spdxVersion"], "SPDX-2.3")
        names = {p["name"] for p in spdx["packages"]}
        self.assertIn("nubecita-agent", names)
        self.assertEqual(vex["statements"][0]["status"], "not_affected")

        # Simular dependencia prohibida (MinIO / Nomad) en manifiesto temporal
        fake_repo = Path(self._tmp.name) / "badrepo"
        fake_repo.mkdir()
        (fake_repo / "requirements.txt").write_text("fastapi==0.115.0\nminio==7.2.0\n", encoding="utf-8")
        viols = sbom.check_banned_lbom(fake_repo)
        self.assertTrue(any("minio" in v for v in viols))


if __name__ == "__main__":
    unittest.main()
