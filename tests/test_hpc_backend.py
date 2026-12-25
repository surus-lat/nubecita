"""Pruebas del backend HPC/Slurm (sin VMs ni nodos reales).

Cubre: hold-and-refund de créditos, ciclo de vida del clúster
(provisioning→running), dispatch de jobs contra MemorySlurmBridge,
cancelación, borrado de clúster, y las funciones puras (slurm_conf,
cloud-init, plan_gpu_node, estimate).
"""
import asyncio
import json
import os
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix="nubecita_hpc_")
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
os.environ["CLOUDAPI_DB"] = os.path.join(_TMP, "cloud.db")
os.environ["FEDERATION_DB"] = os.path.join(_TMP, "federation.db")
os.environ.setdefault("NUBECITA_AI_IMAGE_REGISTRY", os.path.join(_TMP, "reg"))
os.makedirs(os.environ["NUBECITA_AI_IMAGE_REGISTRY"], exist_ok=True)
with open(os.path.join(os.environ["NUBECITA_AI_IMAGE_REGISTRY"],
                       "manifest.json"), "w", encoding="utf-8") as f:
    json.dump({"images": []}, f)

from fastapi.testclient import TestClient  # noqa: E402
import app  # noqa: E402
import hpc_backend  # noqa: E402
import slurm_bridge  # noqa: E402


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class HPCTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with app.db() as c:
            c.execute("INSERT OR IGNORE INTO users (username,role,credits) "
                      "VALUES ('acme','client',1000)")
            c.execute("UPDATE users SET credits=1000 WHERE username='acme'")
        app.app.dependency_overrides[app.current_client] = lambda: {
            "id": "acme", "username": "acme", "role": "client",
            "token_scopes": None,
        }
        cls.client = TestClient(app.app)

        # Fake del alta de VM: fila en resources + IP registrada.
        cls._vmid = 7000
        cls.created_vms = []
        cls.deleted_vms = []

        async def fake_create_vm(client, body):
            cls._vmid += 1
            vmid = cls._vmid
            ctx = app.AI_VM_CONTEXT.get() or {}
            ip = f"10.99.0.{vmid % 250}"
            with app.db() as c:
                c.execute("DELETE FROM resources WHERE kind='vm' AND ref_id=?",
                          (str(vmid),))
                c.execute(
                    "INSERT INTO resources "
                    "(client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,"
                    " node_id, gpu_mapping,gpu_model,managed_by) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (client["id"], "vm", str(vmid), body.name, body.cpu,
                     body.ram_gb, body.disk_gb, "running", "", "", "",
                     ctx.get("managed_by", "")))
            hpc_backend.note_vm_ip(vmid, ip)
            cls.created_vms.append(vmid)
            return {"vmid": vmid, "status": "provisioning", "node_id": ""}

        async def fake_delete_vm(vmid, client):
            cls.deleted_vms.append(int(vmid))
            with app.db() as c:
                c.execute("UPDATE resources SET status='deleted' "
                          "WHERE kind='vm' AND ref_id=?", (str(vmid),))
            return {"vmid": int(vmid), "status": "deleted"}

        async def fake_admin_vm_action(vmid, action, client_id=None):
            return {"vmid": int(vmid), "status": action}

        app.create_vm = fake_create_vm
        app.delete_vm = fake_delete_vm
        app._admin_vm_action = fake_admin_vm_action

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()

    def setUp(self):
        with app.db() as c:
            for t in ("hpc_jobs", "hpc_clusters", "hpc_vms", "hpc_vm_ips"):
                c.execute(f"DELETE FROM {t}")
            c.execute("DELETE FROM resources WHERE kind='vm'")
            c.execute("DELETE FROM credit_events WHERE reason LIKE 'hpc %'")
            c.execute("UPDATE users SET credits=1000 WHERE username='acme'")
        hpc_backend._BRIDGE_OVERRIDE = None

    # ── helpers ────────────────────────────────────────────────────────────
    def _make_cluster(self, name="t1", gpu=0, gpu_model="", gpu_vram_mb=0,
                      compute_count=2):
        r = self.client.post("/hpc/clusters", json={
            "name": name, "compute_count": compute_count, "cpu": 4,
            "ram_gb": 8, "disk_gb": 20, "gpu": gpu, "gpu_model": gpu_model,
            "gpu_vram_mb": gpu_vram_mb})
        assert r.status_code == 201, r.text
        return r.json()

    def _to_running(self, cid, bridge):
        """Avanza el worker: aplica config y marca running."""
        hpc_backend._BRIDGE_OVERRIDE = bridge
        vms = hpc_backend._cluster_vms(cid)
        bridge.nodes_list = [{"name": v["name"], "state": "idle"}
                             for v in vms if v["role"] == "compute"]
        _run(hpc_backend._advance_cluster(cid))   # aplica config
        _run(hpc_backend._advance_cluster(cid))   # health => running

    # ── funciones puras ────────────────────────────────────────────────────
    def test_slurm_conf_y_user_data(self):
        vms = [
            {"role": "controller", "name": "ctl-x", "cpu": 2, "ram_mb": 2048,
             "gpus": 0, "gpu_model": "", "gpu_vram_mb": 0, "ip": "10.0.0.2"},
            {"role": "compute", "name": "cmp-x-001", "cpu": 4, "ram_mb": 8192,
             "gpus": 0, "gpu_model": "", "gpu_vram_mb": 0, "ip": "10.0.0.11"},
            {"role": "compute", "name": "cmp-x-002", "cpu": 4, "ram_mb": 8192,
             "gpus": 1, "gpu_model": "rtx-4090", "gpu_vram_mb": 24576,
             "ip": "10.0.0.12"},
        ]
        conf = hpc_backend.slurm_conf("hc1", vms, "10.0.0.2")
        self.assertIn("slurmctld", conf)
        self.assertIn("NodeName=cmp-x-001", conf)
        self.assertIn("NodeName=cmp-x-002", conf)
        self.assertIn("PartitionName", conf)
        ud_c = hpc_backend.controller_user_data({"id": "hc1"}, vms, "tok")
        ud_m = hpc_backend.compute_user_data({"id": "hc1"}, vms, "tok")
        self.assertIn("slurmctld", ud_c)
        self.assertIn("slurmd", ud_m)
        self.assertIn("nubecita-slurm-shim", ud_c)

    def test_plan_gpu_node_best_fit(self):
        vms = [
            {"role": "controller", "name": "ctl", "gpus": 0, "gpu_vram_mb": 0},
            {"role": "compute", "name": "s", "gpus": 1, "gpu_vram_mb": 8192},
            {"role": "compute", "name": "l", "gpus": 1, "gpu_vram_mb": 24576},
        ]
        job = {"id": "j1", "gpus": 1, "gpu_vram_mb": 6000}
        self.assertEqual(hpc_backend.plan_gpu_node(job, vms, []), "s")
        # nodo 's' ocupado => cae al siguiente best-fit
        self.assertEqual(
            hpc_backend.plan_gpu_node(job, vms,
                                      [{"id": "j0", "gpus": 1,
                                        "bound_node": "s"}]), "l")
        # sin GPU => Slurm decide
        self.assertIsNone(hpc_backend.plan_gpu_node(
            {"id": "j2", "gpus": 0}, vms, []))

    def test_estimate_monotonico(self):
        base = hpc_backend.estimate_job_credits(
            {"cpus": 2, "mem_mb": 1024, "gpus": 0, "walltime_s": 3600,
             "gpu_model": ""})
        bigger = hpc_backend.estimate_job_credits(
            {"cpus": 4, "mem_mb": 2048, "gpus": 0, "walltime_s": 3600,
             "gpu_model": ""})
        self.assertGreater(bigger, base)
        self.assertGreater(base, 0)

    # ── ciclo de vida del clúster ──────────────────────────────────────────
    def test_cluster_create_and_running(self):
        d = self._make_cluster()
        cid = d["id"]
        self.assertEqual(d["status"], "provisioning")
        self.assertEqual(len(d["vms"]), 3)  # 1 ctl + 2 compute
        bridge = slurm_bridge.MemorySlurmBridge()
        self._to_running(cid, bridge)
        with app.db() as c:
            row = c.execute("SELECT * FROM hpc_clusters WHERE id=?",
                            (cid,)).fetchone()
        self.assertEqual(row["status"], "running")
        self.assertTrue(row["controller_ip"])
        self.assertEqual(len(bridge.configs_applied), 3)  # una por VM
        self.assertIn("slurmctld", bridge.configs_applied[0]["slurm_conf"])
        r = self.client.get(f"/hpc/clusters/{cid}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "running")

    def test_cluster_create_gpu_user_data(self):
        d = self._make_cluster(name="gpu1", gpu=1, gpu_model="rtx-4090",
                               gpu_vram_mb=24576)
        with app.db() as c:
            row = c.execute("SELECT gpu,gpu_model,gpu_vram_mb FROM "
                            "hpc_clusters WHERE id=?", (d["id"],)).fetchone()
        self.assertEqual(row["gpu"], 1)
        self.assertEqual(row["gpu_model"], "rtx-4090")

    # ── jobs: hold & refund ────────────────────────────────────────────────
    def _submit(self, cid, **over):
        body = {"command": "echo hola", "cpus": 2, "mem_mb": 1024,
                "walltime_s": 3600}
        body.update(over)
        r = self.client.post(f"/hpc/clusters/{cid}/jobs", json=body)
        return r

    def test_job_hold_and_settle_refund(self):
        cid = self._make_cluster(name="jobs1")["id"]
        bridge = slurm_bridge.MemorySlurmBridge()
        self._to_running(cid, bridge)

        with app.db() as c:
            before = c.execute("SELECT credits FROM users WHERE "
                               "username='acme'").fetchone()[0]
        r = self._submit(cid)
        self.assertEqual(r.status_code, 201, r.text)
        job = r.json()
        self.assertEqual(job["state"], "queued")
        held = job["credits_held"]
        self.assertGreater(held, 0)
        with app.db() as c:
            after = c.execute("SELECT credits FROM users WHERE "
                              "username='acme'").fetchone()[0]
        self.assertAlmostEqual(before - after, held, places=5)
        with app.db() as c:
            ev = c.execute("SELECT delta FROM credit_events WHERE "
                           "reason=? ORDER BY rowid DESC LIMIT 1",
                           (f"hpc hold {job['id']}",)).fetchone()
        self.assertAlmostEqual(ev["delta"], -held, places=5)

        # dispatch => slurm la acepta
        _run(hpc_backend._dispatch_jobs(cid))
        with app.db() as c:
            sj = c.execute("SELECT * FROM hpc_jobs WHERE id=?",
                           (job["id"],)).fetchone()
        self.assertTrue(sj["slurm_job_id"])
        self.assertEqual(len(bridge.submits), 1)
        self.assertEqual(bridge.submits[0]["cpus"], 2)

        # running con 30 min de walltime real => cobra media hora
        bridge.simulate(sj["slurm_job_id"], "RUNNING")
        _run(hpc_backend._dispatch_jobs(cid))
        with app.db() as c:
            c.execute("UPDATE hpc_jobs SET started_at=? WHERE id=?",
                      (hpc_backend._now() - 1800, job["id"]))
        bridge.simulate(sj["slurm_job_id"], "COMPLETED")
        _run(hpc_backend._dispatch_jobs(cid))
        with app.db() as c:
            j = c.execute("SELECT * FROM hpc_jobs WHERE id=?",
                          (job["id"],)).fetchone()
            bal = c.execute("SELECT credits FROM users WHERE "
                            "username='acme'").fetchone()[0]
        self.assertEqual(j["state"], "succeeded")
        self.assertGreater(j["credits_charged"], 0)
        self.assertAlmostEqual(j["credits_charged"] + j["credits_refunded"],
                               held, places=5)
        self.assertAlmostEqual(bal, 1000 - j["credits_charged"], places=5)
        with app.db() as c:
            ref = c.execute("SELECT delta FROM credit_events WHERE reason=?",
                            (f"hpc refund {job['id']}",)).fetchone()
        self.assertAlmostEqual(ref["delta"], j["credits_refunded"], places=5)

    def test_job_interactive_kind(self):
        cid = self._make_cluster(name="inter1")["id"]
        bridge = slurm_bridge.MemorySlurmBridge()
        self._to_running(cid, bridge)
        r = self._submit(cid, interactive=True, name="shell")
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["kind"], "interactive")
        with app.db() as c:
            j = c.execute("SELECT kind FROM hpc_jobs WHERE id=?",
                          (r.json()["id"],)).fetchone()
        self.assertEqual(j["kind"], "interactive")

    def test_job_over_capacity_422(self):
        cid = self._make_cluster(name="cap1")["id"]
        r = self._submit(cid, cpus=999)
        self.assertEqual(r.status_code, 422)

    def test_insufficient_credits_402(self):
        cid = self._make_cluster(name="broke1")["id"]
        bridge = slurm_bridge.MemorySlurmBridge()
        self._to_running(cid, bridge)
        with app.db() as c:
            c.execute("UPDATE users SET credits=0.0001 WHERE username='acme'")
        r = self._submit(cid, walltime_s=3600 * 24)
        self.assertEqual(r.status_code, 402)
        blob = json.dumps(r.json())
        self.assertIn("insufficient_credits", blob)

    def test_cancel_refunds(self):
        cid = self._make_cluster(name="cxl1")["id"]
        bridge = slurm_bridge.MemorySlurmBridge()
        self._to_running(cid, bridge)
        r = self._submit(cid)
        jid = r.json()["id"]
        rr = self.client.post(f"/hpc/jobs/{jid}/cancel")
        self.assertEqual(rr.status_code, 200, rr.text)
        with app.db() as c:
            j = c.execute("SELECT * FROM hpc_jobs WHERE id=?", (jid,)).fetchone()
            bal = c.execute("SELECT credits FROM users WHERE "
                            "username='acme'").fetchone()[0]
        self.assertEqual(j["state"], "canceled")
        self.assertAlmostEqual(bal, 1000.0, places=5)  # hold nuncastarted => full refund

    # ── borrado de clúster ─────────────────────────────────────────────────
    def test_delete_cluster_cancels_and_refunds(self):
        cid = self._make_cluster(name="del1")["id"]
        bridge = slurm_bridge.MemorySlurmBridge()
        self._to_running(cid, bridge)
        r = self._submit(cid)
        _run(hpc_backend._dispatch_jobs(cid))
        rr = self.client.delete(f"/hpc/clusters/{cid}")
        self.assertEqual(rr.status_code, 200, rr.text)
        self.assertEqual(rr.json()["status"], "deleted")
        with app.db() as c:
            j = c.execute("SELECT state FROM hpc_jobs WHERE id=?",
                          (r.json()["id"],)).fetchone()
            bal = c.execute("SELECT credits FROM users WHERE "
                            "username='acme'").fetchone()[0]
        self.assertEqual(j["state"], "canceled")
        self.assertAlmostEqual(bal, 1000.0, places=5)
        self.assertEqual(len(self.deleted_vms), 3)

    def test_stop_start(self):
        cid = self._make_cluster(name="st1")["id"]
        bridge = slurm_bridge.MemorySlurmBridge()
        self._to_running(cid, bridge)
        r = self.client.post(f"/hpc/clusters/{cid}/stop")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "stopped")
        r = self.client.post(f"/hpc/clusters/{cid}/start")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "running")

    def test_limits_route(self):
        r = self.client.get("/hpc/limits")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["scope_required"], "hpc")
        self.assertIn("queued", r.json()["job_states"])


if __name__ == "__main__":
    unittest.main()