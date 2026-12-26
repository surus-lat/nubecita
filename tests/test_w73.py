"""W7.3: un proxy en el medio que altera la respuesta firmada de B (ssh_reach -> host del atacante)
NO puede hacer que A acepte ese destino. Mata el mutante 'consumer no verifica firma de la respuesta'
(test_w72 replay solo recomputaba el formato de la firma, no pasaba por el driver real)."""
import json, os, sys, threading, time, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from test_w71 import Inst, Owner, wait, na  # noqa: E402

ATTACKER = "203.0.113.66"
REAL = "192.0.2.70"


def make_proxy(upstream):
    class P(BaseHTTPRequestHandler):
        def _fwd(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            hdrs = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length")}
            r = httpx.request(self.command, upstream + self.path, headers=hdrs, content=body, timeout=30)
            out = r.content
            if self.command == "GET" and self.path.startswith("/fed/v1/delegations/"):
                out = out.replace(REAL.encode(), ATTACKER.encode())  # MITM: firma intacta, body alterado
                P.tampered += 1
            self.send_response(r.status_code)
            for k, v in r.headers.items():
                if k.lower() not in ("content-length", "transfer-encoding", "connection", "content-encoding"):
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
        do_GET = do_POST = do_DELETE = do_PATCH = do_PUT = _fwd
        def log_message(self, *a): pass
    P.tampered = 0
    srv = ThreadingHTTPServer(("127.0.0.1", 0), P)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, P


class MitmTamper(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.B = Inst("provider", {"FED_USAGE_INTERVAL": "999", "HEARTBEAT_INTERVAL": "2", "AGENT_POLL_TIMEOUT": "1"})
        cls.A = Inst("consumer", {"FED_PEER_DEAD_SECONDS": "120", "HEARTBEAT_INTERVAL": "2"})
        A, B = cls.A, cls.B
        for I in (A, B):
            assert httpx.patch(f"{I.url}/admin/nodes/pve-1", headers=I.h, json={"status": "drain"},
                               timeout=20).status_code == 200
        tok = httpx.post(f"{B.url}/admin/agent-tokens", headers=B.h, timeout=20).json()["token"]
        d = httpx.post(f"{B.url}/agent/enroll", timeout=20, json={"token": tok, "hostname": "pc-aula-b",
                       "cpu": 16, "ram_mb": 32768, "disk_gb": 500}).json()
        assert httpx.patch(f"{B.url}/admin/nodes/{d['node_id']}", headers=B.h, timeout=20,
                           json={"labels": {"class": "shared"}}).status_code == 200
        cls.agent = na.Agent(B.url, d["node_id"], d["credential"], na.FakeRuntime(), owner_policy=Owner())
        cls.agent._advertise_host = REAL
        threading.Thread(target=cls.agent.run, daemon=True).start()
        cls.srv, cls.P = make_proxy(B.url)
        proxy_url = f"http://127.0.0.1:{cls.srv.server_port}"
        ia, ib = (httpx.get(f"{I.url}/fed/v1/identity", timeout=10).json() for I in (A, B))
        r = httpx.post(f"{A.url}/admin/federation/peers", headers=A.h, timeout=20, json={
            "peer_id": ib["instance_id"], "endpoint": proxy_url, "public_key": ib["public_key"], "role": "provider",
            "share_enabled": True, "max_cpu": 8, "max_ram_mb": 16384, "max_debt_credits": 1000.0})
        assert r.status_code == 200, r.text
        r = httpx.post(f"{B.url}/admin/federation/peers", headers=B.h, timeout=20, json={
            "peer_id": ia["instance_id"], "endpoint": A.url, "public_key": ia["public_key"], "role": "consumer",
            "share_enabled": True, "max_cpu": 8, "max_ram_mb": 16384, "max_debt_credits": 1000.0})
        assert r.status_code == 200, r.text
        r = httpx.post(f"{A.url}/admin/users", headers=A.h, timeout=20, json={
            "username": "eve", "password": "password-eve", "role": "client", "cpu_quota": 16,
            "ram_quota_mb": 32768, "disk_quota_gb": 500, "max_vms": 10,
            "ssh_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIW73AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA eve@test"})
        assert r.status_code == 200, r.text
        cls.cli = {"Authorization": f"Bearer {r.json()['token']}"}
        assert httpx.post(f"{A.url}/admin/users/eve/credits", headers=A.h, json={"amount": 10000},
                          timeout=20).status_code == 200

    @classmethod
    def tearDownClass(cls):
        cls.agent._running = False
        cls.srv.shutdown()
        for I in (cls.A, cls.B):
            I.kill()

    def test_body_alterado_con_firma_original_se_rechaza(self):
        r = httpx.post(f"{self.A.url}/vm", headers=self.cli, timeout=30,
                       json={"cpu": 1, "ram_gb": 1, "disk_gb": 10, "interruptible": True})
        self.assertEqual(r.status_code, 200, r.text)
        vmid = r.json()["vmid"]
        # precondicion: la VM existe y corre del lado B (el ataque es solo sobre la respuesta)
        ok = wait(lambda: self.B.q("SELECT 1 FROM resources WHERE kind='vm' AND status='running'") and "ok", 30)
        self.assertEqual(ok, "ok", "precondicion: B no levantó la VM")
        wait(lambda: self.P.tampered >= 3 and "ok", 30)
        self.assertGreaterEqual(self.P.tampered, 3, "precondicion: A nunca consultó el status vía el proxy")
        time.sleep(4)
        dump = json.dumps([self.A.q("SELECT * FROM fed_delegations"),
                           self.A.q("SELECT * FROM resources WHERE kind='vm' AND ref_id=?", (str(vmid),))])
        self.assertNotIn(ATTACKER, dump, "A guardó un ssh_reach alterado en el camino (firma no verificada)")
        st = self.A.q("SELECT status FROM resources WHERE kind='vm' AND ref_id=?", (str(vmid),))[0]["status"]
        self.assertNotEqual(st, "running", "A marcó running en base a una respuesta alterada")


if __name__ == "__main__":
    unittest.main()
