"""W6.1: dueño-primero con el AGENTE REAL (sin reemplazar heartbeat) + antiflapping + sin duplicados + reintento.
Contrato nuevo que este test fija:
  - agent.nubecita_agent.Agent(..., owner_policy=P) ; P.state() -> (bool owner_active, str reason)
  - Agent.heartbeat() manda owner_active/owner_reason de P.
  - QemuRuntime.suspend/resume llaman self._qmp(vmid, "stop"|"cont").
"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import json, os, sys, tempfile, time, unittest

os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ["ADMIN_TOKEN"] = os.environ["CLOUDAPI_ADMIN_TOKEN"] = "adm-w61"
os.environ["OWNER_INACTIVE_THRESHOLD"] = "3"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import asyncio  # noqa: E402
import app, jobqueue  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import agent.nubecita_agent as na  # noqa: E402

TOK = "tok-w61"
ADM = {"Authorization": "Bearer adm-w61"}
CLI = {"Authorization": f"Bearer {TOK}"}
_TC = None


def _http(method, url, headers=None, body=None, timeout=None):
    path = "/" + url.split("://", 1)[1].split("/", 1)[1]
    r = _TC.request(method, path, headers=headers or {}, json=body)
    return r.json() if r.content else {}


na._http_request = _http
app.AGENT_POLL_TIMEOUT = 0


class Owner:
    def __init__(self): self.active, self.reason = False, "idle_off"
    def state(self): return (self.active, self.reason)


class FlakyRT(na.FakeRuntime):
    fail_resume = 0
    def resume(self, vmid):
        if self.fail_resume > 0:
            self.fail_resume -= 1
            return {"vmid": vmid, "error": "resume fallo (simulado)"}
        return super().resume(vmid)


class OwnerFirstRealAgent(unittest.TestCase):
    def setUp(self):
        global _TC
        self.tc = _TC = TestClient(app.app)
        with app.db() as c:
            for t in ("resources", "jobs", "agent_commands", "agent_inventory"):
                c.execute(f"DELETE FROM {t}")
            c.execute("DELETE FROM nodes WHERE id NOT IN ('pve-1')")
            c.execute("UPDATE nodes SET capacity_cpu=0, labels_json='{}' WHERE id='pve-1'")
            c.execute("DELETE FROM users WHERE username='w61'")
            c.execute("INSERT INTO users (username, role, token_hash, cpu_quota, ram_quota_mb, disk_quota_gb, "
                      "max_vms, max_containers, credits) VALUES ('w61','client',?,100,102400,10000,10,3,1e6)",
                      (app._hash(TOK),))
        tok = self.tc.post("/admin/agent-tokens", headers=ADM).json()["token"]
        d = self.tc.post("/agent/enroll", json={"token": tok, "hostname": "pc-aula", "cpu": 8,
                                                 "ram_mb": 16384, "disk_gb": 200}).json()
        self.node = d["node_id"]
        with app.db() as c:
            c.execute("UPDATE nodes SET labels_json=? WHERE id=?", (json.dumps({"class": "shared"}), self.node))
        self.rt, self.owner = FlakyRT(), Owner()
        self.agent = na.Agent("http://nubecita.test", self.node, d["credential"], self.rt, owner_policy=self.owner)
        self.agent._advertise_host = "192.0.2.61"
        app._wake_provision_worker = lambda: None
        self.agent.heartbeat()
        r = self.tc.post("/vm", headers=CLI, json={"cpu": 1, "ram_gb": 1, "disk_gb": 10, "interruptible": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.vmid = r.json()["vmid"]
        with app.db() as c:
            job = jobqueue.claim(c, owner="t", now=time.time(), lease_s=60)
        import threading
        th = threading.Thread(target=self._drain_loop, daemon=True); self._stop = False; th.start()
        asyncio.run(app._provision_vm_from_job(job, job["payload"], owner="t"))
        self._stop = True; th.join(5)
        self.assertEqual(self.status(), "running")

    def _drain_loop(self):
        while not self._stop:
            self.drain(); time.sleep(0.05)

    def drain(self):
        """El agente REAL procesa todo lo pendiente (poll/execute/ack)."""
        for _ in range(20):
            cmd = self.agent.poll()
            if not cmd or not cmd.get("command_id"):
                return
            ok, res = self.agent.execute_command(cmd)
            self.agent.ack(cmd["command_id"], ok, res)

    def tick(self):
        self.agent.heartbeat(); self.drain()

    def status(self):
        with app.db() as c:
            return c.execute("SELECT status FROM resources WHERE ref_id=?", (str(self.vmid),)).fetchone()[0]

    def n_cmds(self, op):
        with app.db() as c:
            return c.execute("SELECT COUNT(*) FROM agent_commands WHERE node_id=? AND op=?",
                             (self.node, op)).fetchone()[0]

    def test_agente_real_reporta_owner_y_pausa(self):
        self.owner.active, self.owner.reason = True, "manual"
        self.tick()
        self.assertEqual(self.status(), "paused", "el heartbeat REAL del agente no llevo owner_active")
        self.assertEqual(self.rt.inventory().get(str(self.vmid)), "paused")

    def test_sin_suspend_duplicados(self):
        self.owner.active = True
        for _ in range(5):
            self.agent.heartbeat()  # sin drenar: el dueño sigue activo 5 heartbeats
        self.assertEqual(self.n_cmds("suspend"), 1, "un suspend por VM, no uno por heartbeat")

    def test_antiflapping_resume_tras_N(self):
        self.owner.active = True; self.tick()
        self.assertEqual(self.status(), "paused")
        self.owner.active = False
        self.tick(); self.tick()
        self.assertEqual(self.status(), "paused", "resumio antes de N=3 heartbeats inactivos")
        self.tick()
        self.assertEqual(self.status(), "running")

    def test_flap_reinicia_cuenta(self):
        self.owner.active = True; self.tick()
        self.owner.active = False; self.tick(); self.tick()
        self.owner.active = True; self.tick()
        self.owner.active = False; self.tick(); self.tick()
        self.assertEqual(self.status(), "paused", "la cuenta de inactividad no se reinicio con el flap")

    def test_resume_fallido_se_reintenta(self):
        self.owner.active = True; self.tick()
        self.rt.fail_resume = 1
        self.owner.active = False
        for _ in range(3):
            self.tick()
        self.assertEqual(self.status(), "paused", "con resume fallido no puede marcarse running")
        for _ in range(3):
            self.tick()
        self.assertEqual(self.status(), "running", "el resume fallido nunca se reintento")


class QemuSuspend(unittest.TestCase):
    def test_qmp_stop_cont(self):
        calls = []
        rt = na.QemuRuntime.__new__(na.QemuRuntime)
        rt._qmp = lambda vmid, cmd: calls.append((vmid, cmd)) or {"return": {}}
        rt.suspend(6100); rt.resume(6100)
        self.assertEqual(calls, [(6100, "stop"), (6100, "cont")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
