"""W5.1: e2e REAL del camino del cliente hacia un nodo agent.
POST /vm (cliente, sin nodo) -> scheduler elige el nodo agent (pve-1 lleno) -> job en la cola ->
worker real (_provision_vm_from_job) -> AgentDriver encola comando -> agente REAL (nubecita_agent.Agent
con FakeRuntime) hace poll/exec/ack en un thread -> fila running. Despues stop/start/delete por API."""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio, json, os, sys, tempfile, threading, time, unittest

os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ["ADMIN_TOKEN"] = os.environ["CLOUDAPI_ADMIN_TOKEN"] = "adm-w51"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402
import jobqueue  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from agent.nubecita_agent import FakeRuntime  # noqa: E402
import agent.nubecita_agent as na  # noqa: E402

TOK = "tok-w51"
ADM = {"Authorization": "Bearer adm-w51"}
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
    # W5.3: nubecita.test no resuelve -> el agente caeria a 0.0.0.0 (rechazado por el server, correcto).
    # Equivale a --advertise-host de un admin en una red sin DNS.
    a._advertise_host = "192.0.2.50"
    return a


class ClientToAgentE2E(unittest.TestCase):
    def setUp(self):
        self.tc = TestClient(app.app)
        with app.db() as c:
            for t in ("resources", "jobs", "agent_commands", "agent_inventory"):
                c.execute(f"DELETE FROM {t}")
            c.execute("DELETE FROM nodes WHERE id!='pve-1'")
            # pve-1 sin lugar: todo debe ir al agente
            c.execute("UPDATE nodes SET capacity_cpu=0 WHERE id='pve-1'")
            c.execute("DELETE FROM users WHERE username='w51'")
            c.execute("INSERT INTO users (username, role, token_hash, cpu_quota, ram_quota_mb, disk_quota_gb, max_vms, "
                      "max_containers, credits) VALUES ('w51','client',?,100,1024000,10000,10,3,1e6)", (app._hash(TOK),))
        tok = self.tc.post("/admin/agent-tokens", headers=ADM).json()["token"]
        r = self.tc.post("/agent/enroll", json={"token": tok, "hostname": "pc-aula-1", "os": "linux", "arch": "x86_64",
                                                 "cpu": 8, "ram_mb": 16384, "disk_gb": 200, "gpus": [],
                                                 "runtime": "fake", "agent_version": "w51"})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.node_id = d["node_id"]
        self.rt = FakeRuntime()
        self.agent = AgentOverTestClient(self.tc, self.node_id, d["credential"], self.rt)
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
                except Exception as e:  # noqa: BLE001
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
        self.assertIsNotNone(job, "create_vm debe haber encolado un job")
        asyncio.run(app._provision_vm_from_job(job, job["payload"] if isinstance(job["payload"], dict)
                                               else json.loads(job["payload"]), owner="t"))

    def _row(self, vmid):
        with app.db() as c:
            return c.execute("SELECT status, node_id FROM resources WHERE ref_id=?", (str(vmid),)).fetchone()

    def test_cliente_crea_opera_y_borra_vm_en_agente(self):
        r = self.tc.post("/vm", headers=CLI, json={"cpu": 1, "ram_gb": 1, "disk_gb": 10})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("node", json.dumps(r.json()).lower(), "el cliente no debe ver el nodo")
        vmid = r.json()["vmid"]
        self.assertEqual(self._row(vmid)["node_id"], self.node_id, "pve-1 lleno: debe ir al agente")
        self._run_worker_once()
        self.assertEqual(self._row(vmid)["status"], "running")
        self.assertEqual(self.rt.inventory().get(str(vmid)), "running", "la VM debe existir en el runtime del agente")

        r = self.tc.post(f"/vm/{vmid}/stop", headers=CLI)
        self.assertIn(r.status_code, (200, 202), r.text)
        self.assertEqual(self.rt.inventory().get(str(vmid)), "stopped")
        r = self.tc.post(f"/vm/{vmid}/start", headers=CLI)
        self.assertIn(r.status_code, (200, 202), r.text)
        self.assertEqual(self.rt.inventory().get(str(vmid)), "running")
        r = self.tc.delete(f"/vm/{vmid}", headers=CLI)
        self.assertIn(r.status_code, (200, 202), r.text)
        deadline = time.time() + 10
        while time.time() < deadline and self.rt.inventory().get(str(vmid)) not in (None, "absent"):
            time.sleep(0.1)
        self.assertIn(self.rt.inventory().get(str(vmid)), (None, "absent"), "delete debe llegar al agente")

    def test_ssh_del_usuario_apunta_al_agente(self):
        r = self.tc.post("/vm", headers=CLI, json={"cpu": 1, "ram_gb": 1, "disk_gb": 10})
        vmid = r.json()["vmid"]
        self._run_worker_once()
        tgt = app._ssh_target_for_vm(vmid) if hasattr(app, "_ssh_target_for_vm") else None
        self.assertIsNotNone(tgt, "falta _ssh_target_for_vm: el gateway SSH no sabe llegar a VMs de nodos agent")
        self.assertNotIn(tgt["host"], ("127.0.0.1", "localhost", ""),
                         "el destino SSH de una VM en un agente no puede ser el loopback del agente")


if __name__ == "__main__":
    unittest.main(verbosity=2)
