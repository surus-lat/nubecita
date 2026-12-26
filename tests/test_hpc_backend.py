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
                # Simula reciclaje de vmid: una fila vieja con OTRO host_id.
                c.execute(
                    "INSERT INTO resources "
                    "(client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,"
                    " host_id,node_id,gpu_mapping,gpu_model,managed_by) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (client["id"], "vm", str(vmid), "old-" + body.name,
                     body.cpu, body.ram_gb, body.disk_gb, "deleted",
                     f"stale-{vmid}", "", "", "", ""))
                live_host_id = f"live-{vmid}"
                c.execute(
                    "INSERT INTO resources "
                    "(client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,"
                    " host_id,node_id,gpu_mapping,gpu_model,managed_by) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (client["id"], "vm", str(vmid), body.name, body.cpu,
                     body.ram_gb, body.disk_gb, "running", live_host_id,
                     "", "", "", ctx.get("managed_by", "")))
            hpc_backend.note_vm_ip(vmid, ip)
            cls.created_vms.append(vmid)
            return {"vmid": vmid, "host_id": live_host_id,
                    "status": "provisioning", "node_id": ""}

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

    def test_fresh_cluster_applies_config_before_controller_bridge(self):
        """Sin controller_ip persistido, el primer avance debe aplicar config.

        Construir el bridge antes de aplicar config siempre fallaba en un
        clúster recién creado (controller_ip=''), aunque las VMs ya corrieran.
        """
        c = self._make_cluster(name="fresh", compute_count=1)
        applied = []

        class ConfigBridge:
            def apply_config(self, conf, munge_key="", controller_ip="",
                             gres_conf=""):
                applied.append((controller_ip, conf))

        original = hpc_backend._bridge_for_vm
        hpc_backend._bridge_for_vm = lambda vm, cluster: ConfigBridge()
        try:
            _run(hpc_backend._advance_cluster(c["id"]))
        finally:
            hpc_backend._bridge_for_vm = original
        with app.db() as db:
            row = db.execute(
                "SELECT controller_ip, config_applied_at FROM hpc_clusters "
                "WHERE id=?", (c["id"],)).fetchone()
        self.assertTrue(row["controller_ip"])
        self.assertGreater(row["config_applied_at"], 0)
        self.assertEqual(len(applied), 2)
        self.assertEqual(applied[0][0], row["controller_ip"])
        self.assertIn("NodeName=", applied[0][1])

    def test_pending_job_does_not_expose_future_start_time(self):
        """Slurm da StartTime estimado para PENDING; no es un inicio real."""
        c = self._make_cluster(name="pend", compute_count=1)
        body = hpc_backend.JobCreate(name="wait", command="sleep 10",
                                     cpus=1, mem_mb=128, walltime_s=60)
        j = _run(hpc_backend._submit_job_impl(
            c["id"], body, {"id": c["client_id"]}))
        _run(hpc_backend._dispatch_jobs(c["id"]))
        old_override = hpc_backend._BRIDGE_OVERRIDE
        bridge = slurm_bridge.MemorySlurmBridge()
        hpc_backend._BRIDGE_OVERRIDE = bridge
        original = bridge.job_state
        bridge.job_state = lambda sid, **kw: {
            "state": "PENDING", "nodes": "", "started_at":
            hpc_backend._now() + 120, "finished_at": 0}
        try:
            _run(hpc_backend._dispatch_jobs(c["id"]))
        finally:
            bridge.job_state = original
            hpc_backend._BRIDGE_OVERRIDE = old_override
        with app.db() as db:
            row = db.execute("SELECT started_at FROM hpc_jobs WHERE id=?",
                             (j["id"],)).fetchone()
        self.assertFalse(row["started_at"])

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

    def test_cluster_vms_use_host_id_returned_by_create_vm(self):
        """Al reciclar vmid, no anunciar el host_id de la fila vieja."""
        c = self._make_cluster(name="host-id-recycled", compute_count=1)
        vms = c["vms"]
        self.assertEqual(len(vms), 2)
        for vm in vms:
            self.assertTrue(vm["host_id"].startswith("live-"), vm)
            self.assertNotIn("stale-", vm["host_id"], vm)

    def test_short_job_without_seen_running_still_bills_real_time(self):
        """Un job que termina entre polls no debe liquidarse con runtime 0.

        El shim recupera JobId + StartTime/EndTime de scontrol; el backend
        debe persistirlos antes de settle_job aunque nunca haya observado el
        estado RUNNING.
        """
        cid = self._make_cluster(name="short1")["id"]
        bridge = slurm_bridge.MemorySlurmBridge()
        self._to_running(cid, bridge)
        r = self._submit(cid, walltime_s=600)
        self.assertEqual(r.status_code, 201, r.text)
        jid = r.json()["id"]
        # Primer dispatch: deja el job enviado y con sesión tmux (como el
        # shim real). Después forzamos el caso en el que aún no conocemos el
        # JobId de Slurm y lo recuperamos de scontrol al consultar un job que
        # terminó entre polls.
        _run(hpc_backend._dispatch_jobs(cid))
        with app.db() as c:
            c.execute("UPDATE hpc_jobs SET slurm_job_id=0 WHERE id=?", (jid,))
        end = hpc_backend._now()
        start = end - 60
        # Simulamos que un poll previo lo vio RUNNING y sólo pudo guardar
        # el fallback de reloj local. El StartTime real posterior debe
        # reemplazarlo, no quedar por debajo de finished_at.
        with app.db() as c:
            c.execute("UPDATE hpc_jobs SET started_at=? WHERE id=?",
                      (end, jid))

        def completed(*a, **kw):
            return {"slurm_job_id": 42, "state": "COMPLETED",
                    "started_at": start, "finished_at": end,
                    "nodes": "cmp-short1-001", "exit_code": "0:0"}
        bridge.job_state = completed
        _run(hpc_backend._dispatch_jobs(cid))

        with app.db() as c:
            j = c.execute("SELECT * FROM hpc_jobs WHERE id=?", (jid,)).fetchone()
            bal = c.execute("SELECT credits FROM users WHERE "
                            "username='acme'").fetchone()[0]
        self.assertEqual(j["state"], "succeeded")
        self.assertEqual(j["slurm_job_id"], 42)
        self.assertEqual(int(j["started_at"]), int(start))
        self.assertEqual(int(j["finished_at"]), int(end))
        self.assertGreater(j["credits_charged"], 0)
        self.assertAlmostEqual(
            j["credits_charged"] + j["credits_refunded"],
            j["credits_held"], places=5)
        self.assertAlmostEqual(bal, 1000 - j["credits_charged"], places=5)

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


class HPCShellUserDataSSHTest(unittest.TestCase):
    """Con cicustom + script bash, PVE ignora `sshkeys`: van en el script."""

    def test_shell_user_data_includes_jump_key_once(self):
        ud = "#!/bin/bash\nset -e\necho hpc\n"
        out = app._inject_ssh_keys_into_shell_user_data(
            ud, ["ssh-ed25519 AAAATEST jump-6100", "ssh-ed25519 AAAATEST jump-6100"])
        self.assertIn("install -d -m 700 /root/.ssh", out)
        self.assertIn("ssh-ed25519 AAAATEST jump-6100", out)
        self.assertEqual(out.count("ssh-ed25519 AAAATEST jump-6100"), 1)
        self.assertIn("chmod 600 /root/.ssh/authorized_keys", out)
        self.assertTrue(out.startswith("#!/bin/bash\n"))

    def test_cloud_config_user_data_is_not_modified(self):
        ud = "#cloud-config\nssh_authorized_keys:\n  - ssh-ed25519 AAAA old\n"
        self.assertEqual(
            app._inject_ssh_keys_into_shell_user_data(ud, ["ssh-ed25519 NEW key"]),
            ud)


class HPCQemuProvisioningTest(unittest.TestCase):
    """Un clúster HPC CPU en Proxmox debe usar QEMU, nunca el camino LXC."""

    def test_hpc_cpu_uses_qemu_on_proxmox(self):
        from unittest.mock import patch

        qemu_calls = []
        lxc_calls = []

        class PVEOnlyDriver:
            kind = "pve"
            node_id = "pve-1"

            async def create_lxc(self, data):
                lxc_calls.append(data)
                raise app.drivers.DriverError(500, "HPC no debe usar LXC")

        async def fake_qemu(vmid, client, body, name, ip, mapping_id,
                            node_id="pve-1", template_vid=0, user_data=""):
            qemu_calls.append({"vmid": vmid, "user_data": user_data})
            return "running"

        async def noop(*a, **kw):
            return None

        def cf_noop(*a, **kw):
            return None

        body = app.VMCreate(
            cpu=2, ram_gb=2, disk_gb=10, name="ctl-qemu-test",
            image="ubuntu-24.04", gpu=False, gpu_model="",
            interruptible=True, template="ubuntu-24.04", ssh_keys=[],
        )
        with app.db() as c:
            c.execute("DELETE FROM resources WHERE kind='vm' AND ref_id='7999'")
            c.execute(
                "INSERT INTO resources "
                "(client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,"
                " node_id,managed_by) VALUES "
                "('acme','vm','7999','ctl-qemu-test',2,2048,10,"
                " 'provisioning','pve-1','hpc:hc-qemu-test')")
        drv = PVEOnlyDriver()
        try:
            with patch.object(app, "_driver_for_node", lambda nid: drv), \
                 patch.object(app, "_create_qemu_gpu_vm", fake_qemu), \
                 patch.object(app, "_sshgw_local_setup", noop), \
                 patch.object(app, "cf_set_ssh_host", cf_noop), \
                 patch.object(app, "sshgw_down", noop):
                _run(app._provision_vm_bg(
                    "acme", 7999, "ctl-qemu-test", "10.99.0.9/24",
                    "h7999", False, "", body, node={"id": "pve-1"},
                    managed_by="hpc:hc-qemu-test",
                    hpc_user_data="#!/bin/bash\necho hpc\n"))
        finally:
            with app.db() as c:
                c.execute("DELETE FROM resources WHERE kind='vm' AND ref_id='7999'")
        self.assertEqual(len(qemu_calls), 1)
        self.assertIn("echo hpc", qemu_calls[0]["user_data"])
        self.assertEqual(lxc_calls, [])


if __name__ == "__main__":
    unittest.main()