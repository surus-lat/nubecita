#!/usr/bin/env python3
"""Tests e2e de paridad con la visión de nubecita.surus.lat:
- instaladores (/install/*) y descarga del agente stdlib-only
- preflight + enroll (dedicated vs shared) + capacidades + owner_active
- GPU dispatch en nodos agente (sin tocar Proxmox)
- inyección real de llaves SSH (PUT /vm/{vmid}/ssh-keys -> update_ssh_keys)
- leads institucionales (POST /api/leads, GET/PATCH /admin/leads)
"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio
import hashlib
import importlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent"))

import nubecita_agent as na


class TestAgentStdlibAndQemuAccounting(unittest.TestCase):
    def test_preflight_cli_returns_valid_json(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        agent_py = os.path.join(repo_root, "agent", "nubecita_agent.py")
        r = subprocess.run([sys.executable, agent_py, "preflight", "--json"],
                           capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertIn("os", data)
        self.assertIn("cpu", data)
        self.assertIn("ram_mb", data)
        self.assertIn("disk_gb", data)
        self.assertIn("capabilities", data)

    def test_qemu_runtime_subtracts_running_vms_and_updates_ssh_keys(self):
        with tempfile.TemporaryDirectory() as td:
            rt = na.QemuRuntime(vm_dir=td)
            vm_dir = rt._vm_path(9001)
            vm_dir.mkdir(parents=True, exist_ok=True)
            rt._save_spec(9001, {"vmid": 9001, "name": "vm1", "cpu": 2, "ram_mb": 4096, "disk_gb": 20, "ssh_keys": ["ssh-ed25519 AAAA k1"]})
            # Mark VM 9001 running with current pid for deterministic accounting check
            rt._pids[9001] = os.getpid()
            rt._pid_file(9001).write_text(str(os.getpid()))
            with patch.object(na, "_detect_cpu_count", return_value=8), \
                 patch.object(na, "_detect_ram_free_mb", return_value=12288), \
                 patch.object(na, "_detect_disk_free_gb", return_value=180):
                cap = rt.free_capacity()
            self.assertEqual(cap["cpu_free"], 6)
            self.assertEqual(cap["ram_free_mb"], 12288)
            self.assertEqual(cap["disk_free_gb"], 180)
            # Update SSH keys rewrites spec + iso seed
            with patch.object(rt, "_create_cloudinit_iso", return_value=None) as m_iso:
                res = rt.update_ssh_keys(9001, ["ssh-ed25519 BBBB k2"])
            self.assertTrue(res.get("ok"), res)
            self.assertTrue(m_iso.called)
            self.assertEqual(rt._load_spec(9001)["ssh_keys"], ["ssh-ed25519 BBBB k2"])

    def test_fake_runtime_gpu_and_ssh_keys(self):
        rt = na.FakeRuntime()
        rt._capacity["gpus"] = [{"addr": "01:00.0", "model": "RTX-4090", "in_use_by": None}]
        ag = na.Agent("http://127.0.0.1:8000", "n-gpu", "tok", rt)
        ok, res = ag.execute_command({
            "id": 1, "op": "create_vm",
            "args": {"vmid": 100, "name": "ml", "cpu": 2, "ram_mb": 4096, "disk_gb": 20},
        })
        self.assertTrue(ok, res)
        ok_g, res_g = ag.execute_command({"id": 2, "op": "claim_gpu", "args": {"prefer_model": "RTX-4090"}})
        self.assertTrue(ok_g, res_g)
        self.assertEqual(rt.free_capacity()["gpus"][0]["in_use_by"], "claimed")
        ok2, res2 = ag.execute_command({"id": 3, "op": "update_ssh_keys", "args": {"vmid": 100, "ssh_keys": ["ssh-ed25519 X"]}})
        self.assertTrue(ok2, res2)
        self.assertEqual(rt._specs[100]["ssh_keys"], ["ssh-ed25519 X"])


class TestVisionParityEndpoints(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        os.environ["CLOUDAPI_DB"] = self.tmp.name
        os.environ["ADMIN_TOKEN"] = "adm-vision-secret"
        os.environ["CLOUDAPI_ADMIN_TOKEN"] = "adm-vision-secret"
        os.environ["CONTAINER_BACKEND"] = "docker"
        os.environ.pop("NOMAD_HOST", None)

        import app as app_mod
        importlib.reload(app_mod)
        self.app = app_mod
        from fastapi.testclient import TestClient
        self.client = TestClient(self.app.app)

        self.adm = {"Authorization": "Bearer adm-vision-secret"}
        cr = self.client.post("/admin/clients", headers=self.adm, json={
            "id": "u1", "cpu_quota": 32, "ram_quota_mb": 65536, "disk_quota_gb": 500, "max_vms": 10, "max_containers": 10,
        })
        self.assertEqual(cr.status_code, 200, cr.text)
        self.tok = cr.json()["token"]
        self.hdr = {"Authorization": f"Bearer {self.tok}"}
        cu = self.client.put("/admin/users/u1/credits", headers=self.adm, json={"amount": 500, "reason": "test"})
        self.assertEqual(cu.status_code, 200, cu.text)

    def tearDown(self):
        os.environ.pop("CONTAINER_BACKEND", None)
        os.environ.pop("ADMIN_TOKEN", None)
        os.environ.pop("CLOUDAPI_ADMIN_TOKEN", None)
        try:
            os.unlink(self.tmp.name)
        except OSError:
            pass

    def test_installers_and_agent_script_endpoints(self):
        for path in ("/install/agent.sh", "/install/agent.ps1", "/install/server.sh", "/agent/nubecita_agent.py"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertTrue(len(r.text) > 100, path)
        self.assertEqual(self.client.get("/install/nope.sh").status_code, 404)
        self.assertEqual(self.client.get("/install/..%2fapp.py").status_code, 404)

    def test_enroll_shared_vs_dedicated_and_admin_nodes_view(self):
        et = self.client.post("/admin/agent-tokens", headers=self.adm, json={"ttl_seconds": 3600}).json()
        bad = self.client.post("/agent/enroll", json={
            "token": et["token"], "hostname": "pc-bad", "node_class": "magical",
        })
        self.assertEqual(bad.status_code, 422)

        ok = self.client.post("/agent/enroll", json={
            "token": et["token"], "hostname": "pc-shared-1", "node_class": "shared",
            "cpu": 8, "ram_mb": 16384, "disk_gb": 200,
            "gpus": [{"addr": "01:00.0", "model": "RTX-4090"}],
            "capabilities": {"os": "linux", "kvm": True, "schedule": "19:00-08:00"},
        })
        self.assertEqual(ok.status_code, 200, ok.text)
        nid = ok.json()["node_id"]
        cred = ok.json()["credential"]
        self.assertTrue(nid.startswith("agent-pc-shared-1-"))

        # Heartbeat reports owner_active
        hb = self.client.post("/agent/heartbeat", headers={"Authorization": f"Bearer {cred}"}, json={
            "cpu_free": 6, "ram_free_mb": 12288, "disk_free_gb": 150,
            "gpus": [{"addr": "01:00.0", "model": "RTX-4090", "in_use_by": None}],
            "owner_active": True, "owner_reason": "idle_off",
        })
        self.assertEqual(hb.status_code, 200)

        nodes = self.client.get("/admin/nodes", headers=self.adm).json()
        me = next(n for n in nodes if n["id"] == nid)
        self.assertEqual(me["kind"], "agent")
        self.assertEqual(me["labels"]["class"], "shared")
        self.assertTrue(me["owner_active"])
        self.assertEqual(me["owner_reason"], "idle_off")
        self.assertFalse(me["tunnel_connected"])

    def test_agent_gpu_vm_creation_and_ssh_keys_injection_without_pve(self):
        et = self.client.post("/admin/agent-tokens", headers=self.adm, json={"ttl_seconds": 3600}).json()
        enr = self.client.post("/agent/enroll", json={
            "token": et["token"], "hostname": "ag-gpu", "node_class": "dedicated",
            "cpu": 16, "ram_mb": 32768, "disk_gb": 500,
            "gpus": [{"addr": "01:00.0", "model": "RTX-4090"}],
        }).json()
        nid = enr["node_id"]
        cred = enr["credential"]
        # Mark any pre-existing default PVE node offline so scheduler picks our agent node
        with sqlite3.connect(self.tmp.name) as c:
            c.execute("UPDATE nodes SET status='offline' WHERE id != ?", (nid,))

        # Create VM with GPU on agent node: patch AgentDriver class (new instances created per call)
        import drivers.agent as ag_mod
        import drivers.proxmox as pve_mod
        import jobqueue
        with patch.object(ag_mod.AgentDriver, "claim_gpu", new=AsyncMock(return_value={"mapping_id": "01:00.0", "gpu": {"addr": "01:00.0", "model": "RTX-4090"}})), \
             patch.object(ag_mod.AgentDriver, "next_free_id", new=AsyncMock(return_value=7100)), \
             patch.object(ag_mod.AgentDriver, "create_vm", new=AsyncMock(return_value={"ip": "10.0.0.50"})) as m_create, \
             patch.object(ag_mod.AgentDriver, "status", new=AsyncMock(return_value={"status": "running", "ip": "10.0.0.50"})), \
             patch.object(pve_mod.ProxmoxDriver, "clone_qemu", side_effect=AssertionError("Proxmox must NOT be called")), \
             patch.object(pve_mod.ProxmoxDriver, "create_lxc", side_effect=AssertionError("Proxmox must NOT be called")):
            r = self.client.post("/vm", headers=self.hdr, json={
                "name": "train-gpu", "cpu": 4, "ram_gb": 8, "disk_gb": 40,
                "gpu": True, "gpu_model": "RTX-4090",
            })
            self.assertEqual(r.status_code, 200, r.text)
            vmid = r.json()["vmid"]
            with self.app.db() as c:
                job = jobqueue.claim(c, owner="t-e2e", now=time.time(), lease_s=60)
            self.assertIsNotNone(job, "create_vm must enqueue provisioning job")
            payload = job["payload"] if isinstance(job["payload"], dict) else json.loads(job["payload"])
            asyncio.run(self.app._provision_vm_from_job(job, payload, owner="t-e2e"))
        self.assertTrue(m_create.called)
        spec_sent = m_create.call_args[0][0]
        self.assertTrue(spec_sent["gpu"])
        self.assertEqual(spec_sent["gpu_model"], "RTX-4090")

        # GET /vm reflects node_class / ssh_via
        vms = self.client.get("/vm", headers=self.hdr).json()
        vm = next(v for v in vms if v["ref_id"] == str(vmid))
        self.assertEqual(vm["node_class"], "dedicated")
        self.assertFalse(vm["interruptible"])

        # Upload client SSH key via PUT /me/ssh-keys, then push to VM via PUT /vm/{vmid}/ssh-keys
        uk = self.client.put("/me/ssh-keys", headers=self.hdr,
                             json={"ssh_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITESTBLOBTESTBLOBTESTBLOBTESTBLOBTESTBLOBTEST test@lab"})
        self.assertEqual(uk.status_code, 200, uk.text)
        with patch.object(ag_mod.AgentDriver, "inject_ssh", new=AsyncMock(return_value=None)) as m_inj:
            rk = self.client.put(f"/vm/{vmid}/ssh-keys", headers=self.hdr)
        self.assertEqual(rk.status_code, 200, rk.text)
        m_inj.assert_awaited_once()
        # Verify cred was created for agent
        self.assertTrue(bool(cred))

    def test_institutional_leads_flow(self):
        # Invalid email -> 422
        r_bad = self.client.post("/api/leads", json={"email": "not-an-email", "institution": "UNR"})
        self.assertEqual(r_bad.status_code, 422)

        # Create lead
        r1 = self.client.post("/api/leads", json={"email": "lab@unr.edu.ar", "institution": "UNR FCEIA"})
        self.assertEqual(r1.status_code, 200, r1.text)
        lead_id = r1.json()["id"]
        self.assertFalse(r1.json().get("duplicate", False))

        # Duplicate lead is idempotent
        r2 = self.client.post("/api/leads", json={"email": "LAB@unr.edu.ar", "institution": "UNR FCEIA"})
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.json()["duplicate"])
        self.assertEqual(r2.json()["id"], lead_id)

        # Admin auth required
        self.assertEqual(self.client.get("/admin/leads").status_code, 403)
        leads = self.client.get("/admin/leads", headers=self.adm).json()
        self.assertEqual(len(leads), 1)
        self.assertEqual(leads[0]["institution"], "UNR FCEIA")

        # Update status
        p = self.client.patch(f"/admin/leads/{lead_id}", headers=self.adm, json={"status": "contacted"})
        self.assertEqual(p.status_code, 200)
        self.assertEqual(p.json()["status"], "contacted")
        self.assertEqual(self.client.patch(f"/admin/leads/{lead_id}", headers=self.adm, json={"status": "bogus"}).status_code, 422)
        self.assertEqual(self.client.patch("/admin/leads/99999", headers=self.adm, json={"status": "archived"}).status_code, 404)


if __name__ == "__main__":
    unittest.main()
