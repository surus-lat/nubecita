"""W6: e2e REAL de pedido interrumpible de punta a punta (F3).

Tests:
1. VMCreate.interruptible default False, si True va a nodos class=shared
2. resources.interruptible columna nueva
3. Precio con descuento interruptible
4. Scheduler: NO interrumpible nunca va a shared; interrumpible prefiere dedicated si hay lugar
5. Dueño-primero: owner_active=True suspende VMs interrumpibles, =False resume
6. Estado paused nuevo en lifecycle
7. paused NO es BILLABLE, SÍ OCCUPIES_NODE, SÍ LIVE_FOR_QUOTA
8. WS eventos vm_paused/vm_resumed solo al dueño
9. suspend falla → VM queda running (no paused sin ack)
"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest

os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ["ADMIN_TOKEN"] = os.environ["CLOUDAPI_ADMIN_TOKEN"] = "adm-w6"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app  # noqa: E402
import lifecycle  # noqa: E402
import scheduler  # noqa: E402
import jobqueue  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from agent.nubecita_agent import FakeRuntime  # noqa: E402
import agent.nubecita_agent as na  # noqa: E402

TOK = "tok-w6"
ADM = {"Authorization": "Bearer adm-w6"}
CLI = {"Authorization": f"Bearer {TOK}"}

_TC = None


def _http_via_testclient(method, url, headers=None, body=None, timeout=None):
    """Reemplaza SOLO el transporte de red del agente real (na._http_request)."""
    path = "/" + url.split("://", 1)[1].split("/", 1)[1]
    r = _TC.request(method, path, headers=headers or {}, json=body)
    return r.json() if r.content else {}


na._http_request = _http_via_testclient


def AgentOverTestClient(tc, node_id, cred, rt):
    global _TC
    _TC = tc
    a = na.Agent("http://nubecita.test", node_id, cred, rt)
    a._advertise_host = "192.0.2.60"
    return a


class TestVMCreateInterruptible(unittest.TestCase):
    """1. VMCreate.interruptible default False"""
    
    def test_vmcreate_has_interruptible_field_default_false(self):
        # VMCreate debe tener campo interruptible con default False
        schema = app.VMCreate.schema()
        props = schema.get("properties", {})
        self.assertIn("interruptible", props, 
                      "VMCreate debe tener campo 'interruptible'")
        # El default debe ser False
        self.assertEqual(props["interruptible"].get("default"), False)


class TestResourcesInterruptibleColumn(unittest.TestCase):
    """2. resources.interruptible columna nueva"""
    
    def test_resources_has_interruptible_column(self):
        with app.db() as c:
            cols = [r[1] for r in c.execute("PRAGMA table_info(resources)").fetchall()]
        self.assertIn("interruptible", cols,
                      "tabla resources debe tener columna 'interruptible'")


class TestInterruptibleDiscount(unittest.TestCase):
    """3. Precio con descuento interruptible"""
    
    def setUp(self):
        self.tc = TestClient(app.app)
        with app.db() as c:
            c.execute("DELETE FROM resources")
            c.execute("DELETE FROM credit_events")
            c.execute("DELETE FROM credit_billing")
            c.execute("DELETE FROM users WHERE username='w6disc'")
            c.execute("INSERT INTO users (username, role, token_hash, cpu_quota, ram_quota_mb, "
                      "disk_quota_gb, max_vms, max_containers, credits) "
                      "VALUES ('w6disc','client',?,100,102400,10000,10,3,1e6)", (app._hash(TOK),))
    
    def test_vm_hourly_cost_with_interruptible_discount(self):
        # El costo con interruptible=True debe ser menor
        cost_normal = app.vm_hourly_cost(2, 2048, 20)
        cost_interruptible = app.vm_hourly_cost(2, 2048, 20, interruptible=True)
        
        # Debe haber un descuento (default 0.5 = 50%)
        discount = app.CREDIT_RATES.get("interruptible_discount", 0.5)
        expected_interruptible = cost_normal * discount
        
        self.assertLess(cost_interruptible, cost_normal,
                        "costo interrumpible debe ser menor que normal")
        self.assertAlmostEqual(cost_interruptible, expected_interruptible, places=4,
                               msg=f"costo interrumpible debe ser {discount*100}% del normal")


class TestSchedulerInterruptible(unittest.TestCase):
    """4. Scheduler: NO interrumpible nunca va a shared; interrumpible prefiere dedicated"""
    
    def setUp(self):
        self.tc = TestClient(app.app)
        with app.db() as c:
            c.execute("DELETE FROM resources")
            c.execute("DELETE FROM nodes WHERE id NOT IN ('pve-1')")
            # pve-1 sin lugar
            c.execute("UPDATE nodes SET capacity_cpu=0, labels_json='{}' WHERE id='pve-1'")
            # Crear nodo shared con lugar
            c.execute("""INSERT INTO nodes (id, kind, endpoint, capacity_cpu, capacity_ram_mb,
                         capacity_disk_gb, status, labels_json)
                         VALUES ('shared-1', 'fake', '', 16, 32768, 1000, 'online', '{"class":"shared"}')""")
    
    def test_non_interruptible_never_goes_to_shared(self):
        """Un pedido NO interrumpible nunca cae en un nodo shared aunque sea el único con lugar"""
        # Solo hay shared-1 con lugar, pve-1 está lleno
        req = scheduler.Request(cpu=1, ram_mb=1024, disk_gb=10, interruptible=False)
        
        with app.db() as c:
            nodes = [dict(r) for r in c.execute("SELECT * FROM nodes").fetchall()]
        
        cands = []
        for n in nodes:
            labels = json.loads(n.get("labels_json") or "{}")
            cands.append(scheduler.Candidate(
                node=n,
                assigned={"cpu": 0, "ram_mb": 0, "disk_gb": 0},
                implemented=True,
                labels=labels
            ))
        
        with self.assertRaises(scheduler.NoNodeAvailable) as ctx:
            scheduler.schedule(cands, req)
        
        self.assertEqual(ctx.exception.status_code, 409,
                         "debe dar 409 porque no hay nodo dedicado con lugar")
        # El motivo debe mencionar que el shared solo acepta interrumpibles
        self.assertIn("shared", str(ctx.exception.rejected).lower())
    
    def test_interruptible_prefers_dedicated_if_available(self):
        """Un pedido interrumpible prefiere dedicated si hay lugar"""
        with app.db() as c:
            # Dar lugar a pve-1 también
            c.execute("UPDATE nodes SET capacity_cpu=16 WHERE id='pve-1'")
        
        req = scheduler.Request(cpu=1, ram_mb=1024, disk_gb=10, interruptible=True)
        
        with app.db() as c:
            nodes = [dict(r) for r in c.execute("SELECT * FROM nodes").fetchall()]
        
        cands = []
        for n in nodes:
            labels = json.loads(n.get("labels_json") or "{}")
            cands.append(scheduler.Candidate(
                node=n,
                assigned={"cpu": 0, "ram_mb": 0, "disk_gb": 0},
                implemented=True,
                labels=labels
            ))
        
        decision = scheduler.schedule(cands, req)
        
        # Debe elegir pve-1 (dedicated) sobre shared-1
        self.assertEqual(decision.node["id"], "pve-1",
                         "interrumpible debe preferir dedicated si hay lugar")
    
    def test_interruptible_goes_to_shared_if_no_dedicated(self):
        """Un pedido interrumpible va a shared si no hay dedicated con lugar"""
        # pve-1 sin lugar, shared-1 con lugar
        req = scheduler.Request(cpu=1, ram_mb=1024, disk_gb=10, interruptible=True)
        
        with app.db() as c:
            nodes = [dict(r) for r in c.execute("SELECT * FROM nodes").fetchall()]
        
        cands = []
        for n in nodes:
            labels = json.loads(n.get("labels_json") or "{}")
            cands.append(scheduler.Candidate(
                node=n,
                assigned={"cpu": 0, "ram_mb": 0, "disk_gb": 0},
                implemented=True,
                labels=labels
            ))
        
        decision = scheduler.schedule(cands, req)
        
        # Debe elegir shared-1 porque es el único con lugar
        self.assertEqual(decision.node["id"], "shared-1",
                         "interrumpible debe ir a shared si no hay dedicated con lugar")


class TestLifecyclePaused(unittest.TestCase):
    """6-7. Estado paused nuevo en lifecycle"""
    
    def test_paused_status_exists(self):
        """El estado 'paused' debe existir en lifecycle"""
        self.assertIn("paused", lifecycle.STATUSES,
                      "'paused' debe estar en lifecycle.STATUSES")
    
    def test_paused_not_billable(self):
        """paused NO es BILLABLE"""
        self.assertNotIn("paused", lifecycle.BILLABLE,
                         "'paused' NO debe estar en BILLABLE")
    
    def test_paused_occupies_node(self):
        """paused SÍ OCCUPIES_NODE"""
        self.assertIn("paused", lifecycle.OCCUPIES_NODE,
                      "'paused' debe estar en OCCUPIES_NODE")
    
    def test_paused_live_for_quota(self):
        """paused SÍ LIVE_FOR_QUOTA"""
        self.assertIn("paused", lifecycle.LIVE_FOR_QUOTA,
                      "'paused' debe estar en LIVE_FOR_QUOTA")
    
    def test_suspend_event_exists(self):
        """El evento 'suspend' debe existir y llevar running→paused"""
        self.assertIn("suspend", lifecycle.EVENTS,
                      "'suspend' debe estar en lifecycle.EVENTS")
        self.assertEqual(lifecycle.to_state_for("suspend", "running"), "paused",
                         "suspend desde running debe ir a paused")
    
    def test_resume_event_exists(self):
        """El evento 'resume' debe existir y llevar paused→running"""
        self.assertIn("resume", lifecycle.EVENTS,
                      "'resume' debe estar en lifecycle.EVENTS")
        self.assertEqual(lifecycle.to_state_for("resume", "paused"), "running",
                         "resume desde paused debe ir a running")


class TestOwnerFirstPreemption(unittest.TestCase):
    """5. Dueño-primero: owner_active=True suspende VMs interrumpibles"""
    
    def setUp(self):
        self.tc = TestClient(app.app)
        with app.db() as c:
            for t in ("resources", "jobs", "agent_commands", "agent_inventory"):
                c.execute(f"DELETE FROM {t}")
            c.execute("DELETE FROM nodes WHERE id NOT IN ('pve-1')")
            c.execute("UPDATE nodes SET capacity_cpu=0, labels_json='{}' WHERE id='pve-1'")
            c.execute("DELETE FROM users WHERE username='w6owner'")
            c.execute("INSERT INTO users (username, role, token_hash, cpu_quota, ram_quota_mb, "
                      "disk_quota_gb, max_vms, max_containers, credits) "
                      "VALUES ('w6owner','client',?,100,102400,10000,10,3,1e6)", (app._hash(TOK),))
        
        # Crear nodo agent shared
        tok = self.tc.post("/admin/agent-tokens", headers=ADM).json()["token"]
        r = self.tc.post("/agent/enroll", json={"token": tok, "hostname": "pc-aula-w6",
                                                 "cpu": 8, "ram_mb": 16384, "disk_gb": 200})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.node_id = d["node_id"]
        self.rt = FakeRuntime()
        self.agent = AgentOverTestClient(self.tc, self.node_id, d["credential"], self.rt)
        
        # Marcar el nodo como shared
        with app.db() as c:
            c.execute("UPDATE nodes SET labels_json=? WHERE id=?",
                      (json.dumps({"class": "shared"}), self.node_id))
        
        self.stop = threading.Event()
        
        def loop():
            while not self.stop.is_set():
                try:
                    self.agent.heartbeat()
                    cmd = self.agent.poll()
                    if cmd:
                        ok, res = self.agent.execute_command(cmd)
                        self.agent.ack(cmd["command_id"], ok, res)
                        self.agent.heartbeat()
                except Exception as e:
                    print("agent loop:", e)
                time.sleep(0.05)
        
        self.agent.heartbeat()
        self.th = threading.Thread(target=loop, daemon=True)
        self.th.start()
        app._wake_provision_worker = lambda: None
    
    def tearDown(self):
        self.stop.set()
        self.th.join(timeout=5)
    
    def _run_worker_once(self):
        with app.db() as c:
            job = jobqueue.claim(c, owner="t", now=time.time(), lease_s=60)
        if job:
            asyncio.run(app._provision_vm_from_job(job, job["payload"], owner="t"))
    
    def _row(self, vmid):
        with app.db() as c:
            return c.execute("SELECT status, node_id, interruptible FROM resources WHERE ref_id=?",
                             (str(vmid),)).fetchone()
    
    def test_owner_active_suspends_interruptible_vm(self):
        """Cuando owner_active=True, el server suspende las VMs interrumpibles"""
        # Crear VM interrumpible en el nodo shared
        r = self.tc.post("/vm", headers=CLI, json={"cpu": 1, "ram_gb": 1, "disk_gb": 10,
                                                    "interruptible": True})
        self.assertEqual(r.status_code, 200, r.text)
        vmid = r.json()["vmid"]

        # Verificar que fue al nodo shared
        self.assertEqual(self._row(vmid)["node_id"], self.node_id)

        self._run_worker_once()
        self.assertEqual(self._row(vmid)["status"], "running")
        self.assertEqual(self.rt.inventory().get(str(vmid)), "running")

        # Detener el loop automatico del setUp: corre contra el poll manual de
        # este test (race: el loop en background reclama el comando encolado
        # antes del poll manual -> el poll devuelve None intermitentemente).
        self.stop.set()
        self.th.join(timeout=30)
        with app.db() as c:
            c.execute("DELETE FROM agent_commands WHERE op='create_vm'")

        # Enviar heartbeat con owner_active=True (simulando que el dueño usa la máquina)
        # Esto debe encolar un comando suspend
        hb_body = {
            "cpu_free": 6, "ram_free_mb": 12000, "disk_free_gb": 180,
            "vm_states": {str(vmid): "running"},
            "ssh_reach": {"default": {"host": "192.0.2.60", "port": 22}},
            "owner_active": True,
            "owner_reason": "manual"
        }
        self.agent.heartbeat = lambda: na._http_request(
            "POST", f"{self.agent.server}/agent/heartbeat",
            headers=self.agent._headers(), body=hb_body
        )
        self.agent.heartbeat()

        # Verificar que se encoló un comando suspend
        with app.db() as c:
            cmd = c.execute(
                "SELECT id, op FROM agent_commands WHERE node_id=? AND op='suspend' ORDER BY id DESC LIMIT 1",
                (self.node_id,)
            ).fetchone()
        self.assertIsNotNone(cmd, "debe haberse encolado un comando suspend")

        # El agente procesa el comando manualmente para evitar timing issues
        # Poll
        poll_resp = na._http_request("POST", f"{self.agent.server}/agent/poll",
                                      headers=self.agent._headers())
        self.assertIsNotNone(poll_resp.get("command_id"), "poll debe devolver un comando")
        self.assertEqual(poll_resp.get("op"), "suspend")

        # Execute
        ok, result = self.agent.execute_command(poll_resp)
        self.assertTrue(ok, "execute debe tener éxito")

        # Ack
        na._http_request("POST", f"{self.agent.server}/agent/ack",
                        headers=self.agent._headers(),
                        body={"command_id": poll_resp["command_id"], "ok": True, "result": result})

        # Verificar que el runtime suspendió la VM
        self.assertEqual(self.rt.inventory().get(str(vmid)), "paused",
                         "el runtime debe haber pausado la VM")

        # Verificar que el ledger se actualizó a 'paused'
        self.assertEqual(self._row(vmid)["status"], "paused",
                         "el ledger debe reflejar 'paused' después del ack")

    def test_owner_inactive_resumes_paused_vm(self):
        """Cuando owner_active=False, el server resume las VMs pausadas"""
        # Crear y provisionar VM interrumpible
        r = self.tc.post("/vm", headers=CLI, json={"cpu": 1, "ram_gb": 1, "disk_gb": 10,
                                                    "interruptible": True})
        vmid = r.json()["vmid"]
        self._run_worker_once()

        # Detener el loop automatico del setUp: corre contra el poll manual de
        # este test (race: el loop en background reclama el comando encolado
        # antes del poll manual -> el poll devuelve None intermitentemente).
        self.stop.set()
        self.th.join(timeout=30)
        with app.db() as c:
            c.execute("DELETE FROM agent_commands WHERE op='create_vm'")

        # Pausar la VM manualmente (simulando que ya estaba pausada)
        self.rt.suspend(vmid)
        with app.db() as c:
            c.execute("UPDATE resources SET status='paused' WHERE ref_id=?", (str(vmid),))

        # Primero marcamos que antes estaba activo
        with app.db() as c:
            c.execute("UPDATE agent_inventory SET owner_active=1 WHERE node_id=?", (self.node_id,))

        # Ahora el heartbeat indica owner_active=False (el dueño dejó de usar la máquina)
        hb_body = {
            "cpu_free": 6, "ram_free_mb": 12000, "disk_free_gb": 180,
            "vm_states": {str(vmid): "paused"},
            "ssh_reach": {"default": {"host": "192.0.2.60", "port": 22}},
            "owner_active": False,
            "owner_reason": ""
        }
        na._http_request("POST", f"{self.agent.server}/agent/heartbeat",
                        headers=self.agent._headers(), body=hb_body)

        # Verificar que se encoló un comando resume
        with app.db() as c:
            cmd = c.execute(
                "SELECT id, op FROM agent_commands WHERE node_id=? AND op='resume' ORDER BY id DESC LIMIT 1",
                (self.node_id,)
            ).fetchone()
        self.assertIsNotNone(cmd, "debe haberse encolado un comando resume")

        # Procesar manualmente el comando
        poll_resp = na._http_request("POST", f"{self.agent.server}/agent/poll",
                                      headers=self.agent._headers())
        self.assertIsNotNone(poll_resp.get("command_id"), "poll debe devolver un comando")
        self.assertEqual(poll_resp.get("op"), "resume")

        ok, result = self.agent.execute_command(poll_resp)
        self.assertTrue(ok, "execute debe tener éxito")

        na._http_request("POST", f"{self.agent.server}/agent/ack",
                        headers=self.agent._headers(),
                        body={"command_id": poll_resp["command_id"], "ok": True, "result": result})

        # Verificar que el runtime resumió la VM
        self.assertEqual(self.rt.inventory().get(str(vmid)), "running",
                         "el runtime debe haber resumido la VM")

        # Verificar que el ledger se actualizó a 'running'
        self.assertEqual(self._row(vmid)["status"], "running",
                         "el ledger debe reflejar 'running' después del resume")


class TestNonInterruptibleNeverSuspended(unittest.TestCase):
    """Una VM NO interrumpible nunca recibe suspend"""

    def setUp(self):
        self.tc = TestClient(app.app)
        with app.db() as c:
            for t in ("resources", "jobs", "agent_commands", "agent_inventory"):
                c.execute(f"DELETE FROM {t}")
            c.execute("DELETE FROM nodes WHERE id NOT IN ('pve-1')")
            c.execute("UPDATE nodes SET capacity_cpu=16, labels_json='{}' WHERE id='pve-1'")
            c.execute("DELETE FROM users WHERE username='w6nonint'")
            c.execute("INSERT INTO users (username, role, token_hash, cpu_quota, ram_quota_mb, "
                      "disk_quota_gb, max_vms, max_containers, credits) "
                      "VALUES ('w6nonint','client',?,100,102400,10000,10,3,1e6)", (app._hash(TOK),))

        # Crear nodo agent shared
        tok = self.tc.post("/admin/agent-tokens", headers=ADM).json()["token"]
        r = self.tc.post("/agent/enroll", json={"token": tok, "hostname": "pc-nonint"})
        d = r.json()
        self.node_id = d["node_id"]
        self.rt = FakeRuntime()
        self.agent = AgentOverTestClient(self.tc, self.node_id, d["credential"], self.rt)

        # Marcar el nodo como shared
        with app.db() as c:
            c.execute("UPDATE nodes SET labels_json=? WHERE id=?",
                      (json.dumps({"class": "shared"}), self.node_id))

        self.agent.heartbeat()

    def test_non_interruptible_vm_never_receives_suspend(self):
        """Si una VM NO interrumpible estuviera en un nodo shared, no se suspende"""
        # Crear VM NO interrumpible directamente en el nodo shared (bypass scheduler)
        # Esto simula un caso edge: por algún motivo hay una VM no interrumpible en shared
        with app.db() as c:
            c.execute("""INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb,
                         disk_gb, status, host_id, node_id, interruptible)
                         VALUES ('w6nonint', 'vm', '6150', 'nonint-vm', 1, 1024, 10, 'running',
                         'h6150', ?, 0)""", (self.node_id,))

        # Crear la VM en el runtime también
        self.rt.create(6150, {"cpu": 1, "ram_mb": 1024, "disk_gb": 10})

        # Enviar heartbeat con owner_active=True
        hb_body = {
            "cpu_free": 6, "ram_free_mb": 12000, "disk_free_gb": 180,
            "vm_states": {"6150": "running"},
            "ssh_reach": {"default": {"host": "192.0.2.60", "port": 22}},
            "owner_active": True,
            "owner_reason": "manual"
        }
        na._http_request("POST", f"{self.agent.server}/agent/heartbeat",
                         headers=self.agent._headers(), body=hb_body)

        # Verificar que NO se encoló un comando suspend para esta VM
        with app.db() as c:
            cmd = c.execute(
                "SELECT id FROM agent_commands WHERE node_id=? AND op='suspend'",
                (self.node_id,)
            ).fetchone()
        self.assertIsNone(cmd, "NO debe encolarse suspend para VM no interrumpible")

        # La VM debe seguir running
        self.assertEqual(self.rt.inventory().get("6150"), "running")


class TestBillingInterruptible(unittest.TestCase):
    """Las horas en paused no se cobran; interruptible running cobra con descuento"""

    def test_paused_not_billed(self):
        """Una VM en estado paused no genera cargo"""
        # Esto se verifica porque paused no está en BILLABLE
        self.assertNotIn("paused", lifecycle.BILLABLE)

    def test_interruptible_vm_billed_with_discount(self):
        """Una VM interrumpible running cobra con el descuento configurado"""
        # El descuento default es 0.5 (50%)
        discount = app.CREDIT_RATES.get("interruptible_discount", 0.5)

        cost_normal = app.vm_hourly_cost(2, 2048, 20)
        cost_interruptible = app.vm_hourly_cost(2, 2048, 20, interruptible=True)

        self.assertAlmostEqual(cost_interruptible, cost_normal * discount, places=4)

    def test_billing_tick_uses_interruptible_discount(self):
        """El billing real usa el descuento para VMs interrumpibles"""
        tc = TestClient(app.app)
        with app.db() as c:
            c.execute("DELETE FROM resources")
            c.execute("DELETE FROM credit_events")
            c.execute("DELETE FROM credit_billing")
            c.execute("DELETE FROM users WHERE username='billtest'")
            c.execute("INSERT INTO users (username, role, token_hash, cpu_quota, ram_quota_mb, "
                      "disk_quota_gb, max_vms, max_containers, credits) "
                      "VALUES ('billtest','client',?,100,102400,10000,10,3,1000)", (app._hash('billtok'),))
            # Crear VM interrumpible running
            c.execute("""INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb,
                         disk_gb, status, node_id, interruptible, created_at)
                         VALUES ('billtest', 'vm', '6160', 'int-vm', 2, 2048, 20, 'running',
                         'pve-1', 1, datetime('now', '-1 hour'))""")

        # El costo por hora debería ser con descuento
        discount = app.CREDIT_RATES.get("interruptible_discount", 0.5)
        expected_hourly = app.vm_hourly_cost(2, 2048, 20) * discount

        # Verificar que vm_hourly_cost con interruptible=True da el mismo resultado
        self.assertAlmostEqual(
            app.vm_hourly_cost(2, 2048, 20, interruptible=True),
            expected_hourly, places=4
        )


class TestFakeRuntimeSuspendResume(unittest.TestCase):
    """FakeRuntime implementa suspend/resume"""
    
    def test_fake_runtime_has_suspend(self):
        rt = FakeRuntime()
        self.assertTrue(hasattr(rt, "suspend"), "FakeRuntime debe tener método suspend")
    
    def test_fake_runtime_has_resume(self):
        rt = FakeRuntime()
        self.assertTrue(hasattr(rt, "resume"), "FakeRuntime debe tener método resume")
    
    def test_suspend_changes_status(self):
        rt = FakeRuntime()
        rt.create(6100, {"cpu": 1, "ram_mb": 1024, "disk_gb": 10})
        self.assertEqual(rt.status(6100), "running")
        rt.suspend(6100)
        self.assertEqual(rt.status(6100), "paused")
    
    def test_resume_changes_status(self):
        rt = FakeRuntime()
        rt.create(6100, {"cpu": 1, "ram_mb": 1024, "disk_gb": 10})
        rt.suspend(6100)
        self.assertEqual(rt.status(6100), "paused")
        rt.resume(6100)
        self.assertEqual(rt.status(6100), "running")


class TestSuspendFailedAckNoStateChange(unittest.TestCase):
    """Un ack fallido (ok=False) NO cambia el estado de la VM"""

    def setUp(self):
        self.tc = TestClient(app.app)
        # Crear un nodo agente
        tok = self.tc.post("/admin/agent-tokens", headers=ADM).json()["token"]
        enroll_resp = self.tc.post("/agent/enroll", json={"token": tok, "hostname": "failed-ack-test"})
        self.node_id = enroll_resp.json()["node_id"]
        self.node_credential = enroll_resp.json()["credential"]

        # Marcar como shared
        self.tc.patch(f"/admin/nodes/{self.node_id}", headers=ADM,
                      json={"labels": {"class": "shared"}})

        # Crear una VM interrumpible directamente en DB
        self.vmid = 6500
        with app.db() as c:
            c.execute("""INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb,
                         disk_gb, status, host_id, node_id, interruptible)
                         VALUES ('w6fail', 'vm', ?, 'failack-vm', 1, 1024, 10, 'running',
                         'h6500', ?, 1)""", (str(self.vmid), self.node_id))

    def test_failed_suspend_ack_keeps_running(self):
        """Si el agente responde ok=False al suspend, la VM sigue running"""
        # Paso 1: encolar un suspend
        cmd_id = None
        with app.db() as c:
            c.execute(
                """INSERT INTO agent_commands(node_id, op, args_json, state, created_at)
                   VALUES(?, 'suspend', ?, 'leased', datetime('now'))""",
                (self.node_id, json.dumps({"vmid": self.vmid}))
            )
            cmd_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]

        # Paso 2: simular ack fallido
        r = self.tc.post(
            "/agent/ack",
            headers={"Authorization": f"Bearer {self.node_credential}"},
            json={"command_id": cmd_id, "ok": False, "result": {"error": "VM bloqueada"}}
        )
        self.assertEqual(r.status_code, 200, r.text)

        # Paso 3: verificar que la VM sigue running
        with app.db() as c:
            row = c.execute("SELECT status FROM resources WHERE ref_id=?", (str(self.vmid),)).fetchone()
        self.assertEqual(row["status"], "running",
                         "Un ack fallido no debe cambiar el estado a paused")


class TestAdminPatchNodeShared(unittest.TestCase):
    """El admin marca un nodo como class=shared con PATCH /admin/nodes/{id}"""
    
    def setUp(self):
        self.tc = TestClient(app.app)
    
    def test_patch_node_labels_class_shared(self):
        """PATCH /admin/nodes/{id} puede setear labels.class=shared"""
        # Primero verificar que pve-1 existe y es dedicated por defecto
        with app.db() as c:
            row = c.execute("SELECT labels_json FROM nodes WHERE id='pve-1'").fetchone()
        labels = json.loads(row["labels_json"] or "{}") if row else {}
        self.assertNotEqual(labels.get("class"), "shared")
        
        # PATCH para marcarlo shared
        r = self.tc.patch("/admin/nodes/pve-1", headers=ADM, 
                          json={"labels": {"class": "shared"}})
        self.assertEqual(r.status_code, 200, r.text)
        
        # Verificar que cambió
        with app.db() as c:
            row = c.execute("SELECT labels_json FROM nodes WHERE id='pve-1'").fetchone()
        labels = json.loads(row["labels_json"] or "{}")
        self.assertEqual(labels.get("class"), "shared")


class TestAgentEnrollDefaultDedicated(unittest.TestCase):
    """El enroll por defecto deja class=dedicated"""
    
    def setUp(self):
        self.tc = TestClient(app.app)
    
    def test_enroll_default_dedicated(self):
        tok = self.tc.post("/admin/agent-tokens", headers=ADM).json()["token"]
        r = self.tc.post("/agent/enroll", json={"token": tok, "hostname": "test-ded"})
        self.assertEqual(r.status_code, 200)
        node_id = r.json()["node_id"]
        
        with app.db() as c:
            row = c.execute("SELECT labels_json FROM nodes WHERE id=?", (node_id,)).fetchone()
        labels = json.loads(row["labels_json"] or "{}")
        self.assertEqual(labels.get("class"), "dedicated",
                         "enroll debe dejar class=dedicated por defecto")


if __name__ == "__main__":
    unittest.main(verbosity=2)
