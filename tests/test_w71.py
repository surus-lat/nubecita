"""W7.1 — criterio de aceptación de la federación: DOS nubecitas reales (procesos uvicorn separados,
DBs y claves propias) y el camino REAL del cliente: POST /vm -> scheduler -> cola W3 -> FederatedDriver
-> HTTP firmado -> provider -> su scheduler/driver. NO se puede modificar.

Contratos que fija (env):
  provider: FED_USAGE_INTERVAL (s) = cada cuánto emite UsageReports.
  consumer: FED_PEER_DEAD_SECONDS (s) = sin respuesta del par -> VMs federadas failed.
            HEARTBEAT_INTERVAL (s)   = refresco de nodos/delegaciones (reflejo de paused).
"""
import json, os, socket, sqlite3, subprocess, sys, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx

os.environ.setdefault("NUBECITA_HEARTBEAT_INTERVAL", "1")
os.environ.setdefault("NUBECITA_POLL_TIMEOUT", "1")
os.environ.setdefault("CLOUD_DOMAIN", "cloud.test.invalid")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
sys.path.insert(0, ROOT)
import agent.nubecita_agent as na  # noqa: E402  (agente REAL, corre contra el provider por HTTP)


class Owner:
    def __init__(self): self.active = False
    def state(self): return (self.active, "manual" if self.active else "idle_off")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]


class Inst:
    def __init__(self, name, extra_env):
        self.name, self.port = name, free_port()
        d = tempfile.mkdtemp(prefix=f"w71-{name}-")
        self.db, self.key, self.adm = os.path.join(d, "db.sqlite"), os.path.join(d, "inst.key"), f"adm-{name}"
        env = dict(os.environ, CLOUDAPI_DB=self.db, ADMIN_TOKEN=self.adm, CLOUDAPI_ADMIN_TOKEN=self.adm,
                   FED_INSTANCE_KEY_FILE=self.key, FED_ALLOW_HTTP_FOR_TESTS="1", CREDIT_BILL_INTERVAL="1",
                   PYTHONPATH=ROOT, **extra_env)
        self.env = env
        self.log = open(os.path.join(d, "out.log"), "w")
        self.p = subprocess.Popen([PY, "-c", f"import uvicorn, app; uvicorn.run(app.app, host='127.0.0.1', "
                                             f"port={self.port}, log_level='warning')"],
                                  cwd=ROOT, env=env, stdout=self.log, stderr=subprocess.STDOUT)
        self.url = f"http://127.0.0.1:{self.port}"
        for _ in range(150):
            try:
                if httpx.get(self.url + "/api/health", timeout=1).status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError(f"{name} no levantó")
        self.h = {"Authorization": f"Bearer {self.adm}"}

    def q(self, sql, args=()):
        c = sqlite3.connect(self.db, timeout=10); c.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in c.execute(sql, args).fetchall()]
        finally:
            c.close()

    def x(self, sql, args=()):
        c = sqlite3.connect(self.db, timeout=10)
        try:
            c.execute(sql, args); c.commit()
        finally:
            c.close()

    def signed(self, method, path, body):
        """Request firmado con la clave REAL de esta instancia (usa su propio federation.sign_request)."""
        code = ("import json,sys,httpx,federation;b=json.dumps(json.loads(sys.argv[3])).encode();"
                "h=federation.sign_request(sys.argv[1],sys.argv[2],b);h['Content-Type']='application/json';"
                "r=httpx.request(sys.argv[1],sys.argv[4]+sys.argv[2],headers=h,content=b,timeout=20);"
                "print(json.dumps({'code':r.status_code,'text':r.text}))")
        return code

    def kill(self):
        if self.p.poll() is None:
            self.p.kill(); self.p.wait(10)


def signed_call(signer, target_url, method, path, body):
    code = signer.signed(method, path, body)
    out = subprocess.run([PY, "-c", code, method, path, json.dumps(body), target_url], cwd=ROOT,
                         env=signer.env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def wait(fn, t=30, step=0.3):
    end = time.time() + t
    last = None
    while time.time() < end:
        last = fn()
        if last:
            return last
        time.sleep(step)
    return last


class Federation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.B = Inst("provider", {"FED_USAGE_INTERVAL": "2", "HEARTBEAT_INTERVAL": "2",
                                  "AGENT_POLL_TIMEOUT": "1", "OWNER_INACTIVE_THRESHOLD": "2"})
        cls.A = Inst("consumer", {"FED_PEER_DEAD_SECONDS": "6", "HEARTBEAT_INTERVAL": "2"})
        A, B = cls.A, cls.B
        for I in (A, B):  # sin capacidad propia en pve-1
            r = httpx.patch(f"{I.url}/admin/nodes/pve-1", headers=I.h, json={"status": "drain"}, timeout=20)
            assert r.status_code == 200, r.text
        # el provider tiene UNA maquina sumada con el agente real (FakeRuntime), clase shared (aula)
        tok = httpx.post(f"{B.url}/agent-tokens".replace("/agent-tokens", "/admin/agent-tokens"),
                         headers=B.h, timeout=20).json()["token"]
        d = httpx.post(f"{B.url}/agent/enroll", timeout=20, json={"token": tok, "hostname": "pc-aula-b",
                       "cpu": 16, "ram_mb": 32768, "disk_gb": 500}).json()
        r = httpx.patch(f"{B.url}/admin/nodes/{d['node_id']}", headers=B.h, timeout=20,
                        json={"labels": {"class": "shared"}})
        assert r.status_code == 200, r.text
        cls.owner = Owner()
        cls.agent = na.Agent(B.url, d["node_id"], d["credential"], na.FakeRuntime(), owner_policy=cls.owner)
        cls.agent._advertise_host = "192.0.2.70"
        threading.Thread(target=cls.agent.run, daemon=True).start()
        ia, ib = (httpx.get(f"{I.url}/fed/v1/identity", timeout=10).json() for I in (A, B))
        cls.ia, cls.ib = ia, ib
        r = httpx.post(f"{A.url}/admin/federation/peers", headers=A.h, timeout=20, json={
            "peer_id": ib["instance_id"], "endpoint": B.url, "public_key": ib["public_key"], "role": "provider",
            "share_enabled": True, "max_cpu": 8, "max_ram_mb": 16384, "max_debt_credits": 1000.0})
        assert r.status_code == 200, r.text
        r = httpx.post(f"{B.url}/admin/federation/peers", headers=B.h, timeout=20, json={
            "peer_id": ia["instance_id"], "endpoint": A.url, "public_key": ia["public_key"], "role": "consumer",
            "share_enabled": True, "max_cpu": 8, "max_ram_mb": 16384, "max_debt_credits": 1000.0})
        assert r.status_code == 200, r.text
        r = httpx.post(f"{A.url}/admin/users", headers=A.h, timeout=20, json={
            "username": "ana", "password": "password-ana", "role": "client", "cpu_quota": 16,
            "ram_quota_mb": 32768, "disk_quota_gb": 500, "max_vms": 10,
            "ssh_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIW71AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA ana@test"})
        assert r.status_code == 200, r.text
        cls.cli = {"Authorization": f"Bearer {r.json()['token']}"}
        r = httpx.post(f"{A.url}/admin/users/ana/credits", headers=A.h, json={"amount": 10000}, timeout=20)
        assert r.status_code == 200, r.text

    @classmethod
    def tearDownClass(cls):
        cls.agent._running = False
        for I in (cls.A, cls.B):
            I.kill()

    # helpers
    def a_vm(self, vmid):
        rows = self.A.q("SELECT * FROM resources WHERE kind='vm' AND ref_id=?", (str(vmid),))
        return rows[0] if rows else None

    def b_vm_for(self, vmid):
        """La VM del provider que respalda la VM vmid del consumer."""
        d = self.A.q("SELECT delegation_id FROM fed_delegations WHERE local_vmid=?", (str(vmid),))
        if not d:
            return None
        bd = self.B.q("SELECT local_vmid FROM fed_delegations WHERE delegation_id=?", (d[0]["delegation_id"],))
        if not bd:
            return None
        rows = self.B.q("SELECT * FROM resources WHERE kind='vm' AND ref_id=?", (bd[0]["local_vmid"],))
        return rows[0] if rows else None

    def credits(self):
        return self.A.q("SELECT credits FROM users WHERE username='ana'")[0]["credits"]

    def create(self, interruptible=True):
        return httpx.post(f"{self.A.url}/vm", headers=self.cli, timeout=30,
                          json={"cpu": 1, "ram_gb": 1, "disk_gb": 10, "interruptible": interruptible})

    # ── tests (orden importa: test_1.. comparten la VM federada) ──
    def test_1_no_interrumpible_nunca_sale(self):
        r = self.create(interruptible=False)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(self.B.q("SELECT COUNT(*) n FROM fed_delegations")[0]["n"], 0)

    def test_2_interrumpible_corre_en_el_par_y_ssh_apunta_al_par(self):
        r = self.create()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("node_id", r.json())
        vmid = r.json()["vmid"]
        type(self).vmid = vmid
        a = wait(lambda: (self.a_vm(vmid) or {}).get("status") in ("running", "failed") and self.a_vm(vmid), 40)
        self.assertEqual(a["status"], "running", f"consumer: {a}")
        b = self.b_vm_for(vmid)
        self.assertIsNotNone(b, "el provider no tiene la VM")
        self.assertEqual(b["status"], "running")
        self.assertTrue(b["client_id"].startswith("fed:"), b)
        g = httpx.get(f"{self.A.url}/internal/gw-user/{a['host_id']}", timeout=10)
        self.assertEqual(g.status_code, 200, g.text)
        self.assertTrue(g.json()["host"].startswith("192.0.2."), g.json())

    def test_3_stop_start_se_reflejan_en_el_par(self):
        vmid = self.vmid
        r = httpx.post(f"{self.A.url}/vm/{vmid}/stop", headers=self.cli, timeout=30)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(wait(lambda: self.b_vm_for(vmid)["status"] == "stopped" and "ok", 20), "ok")
        r = httpx.post(f"{self.A.url}/vm/{vmid}/start", headers=self.cli, timeout=30)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(wait(lambda: self.b_vm_for(vmid)["status"] == "running" and "ok", 20), "ok")

    def test_4_pausa_del_par_se_refleja_y_no_se_cobra(self):
        vmid = self.vmid
        self.owner.active = True  # vuelve el dueño de la PC del aula del lado B (W6 real)
        self.assertEqual(wait(lambda: self.b_vm_for(vmid)["status"] == "paused" and "ok", 20), "ok",
                         "precondicion: el provider no pausó (W6)")
        self.assertEqual(wait(lambda: self.a_vm(vmid)["status"] == "paused" and "ok", 20), "ok",
                         f"consumer no reflejó la pausa: {self.a_vm(vmid)}")
        c0 = self.credits(); time.sleep(4); c1 = self.credits()
        self.assertEqual(c0, c1, "se cobró una VM federada pausada")
        self.owner.active = False
        self.assertEqual(wait(lambda: self.a_vm(vmid)["status"] == "running" and "ok", 20), "ok")

    def test_5_usage_report_contrafirmado_en_ambos_lados(self):
        ok = wait(lambda: self.A.q("SELECT * FROM fed_ledger WHERE consumer_signature IS NOT NULL "
                                   "AND provider_signature IS NOT NULL"), 20)
        self.assertTrue(ok, "no llegó ningún UsageReport contra-firmado al consumer")
        bl = self.B.q("SELECT * FROM fed_ledger WHERE consumer_signature IS NOT NULL")
        self.assertTrue(bl, "el provider no guardó la contra-firma (el ledger debe estar en ambos lados)")
        bal = httpx.get(f"{self.A.url}/admin/federation/peers/{self.ib['instance_id']}/balance",
                        headers=self.A.h, timeout=10).json()
        self.assertGreater(bal["confirmed_credits"], 0, bal)

    def test_6_report_con_firma_falsa_o_cadena_rota_se_rechaza(self):
        """Cada defensa aislada: (a) cadena correcta + firma falsa, (b) firma REAL de B + cadena rota.
        El emisor de B sigue corriendo: si el seq quedo viejo (409 seq) se reintenta con el ultimo asiento."""
        import federation as fedmod
        d = self.A.q("SELECT delegation_id FROM fed_delegations WHERE local_vmid=?", (str(self.vmid),))[0]

        def attempt(kind):
            for _ in range(8):
                last = self.A.q("SELECT * FROM fed_ledger ORDER BY seq DESC LIMIT 1")[0]
                good_prev = "sha256:" + fedmod.compute_entry_hash(
                    last["peer_id"], last["seq"], last["delegation_id"], last["period_from"], last["period_to"],
                    last["cpu"], last["ram_mb"], last["credits"], last["prev_hash"])
                base = {"seq": last["seq"] + 1, "delegation_id": d["delegation_id"],
                        "period_from": "2026-11-01T00:00:00", "period_to": "2026-11-01T01:00:00",
                        "cpu": 1, "ram_mb": 1024, "credits": 0.01}
                if kind == "firma":
                    body = dict(base, prev_hash=good_prev, signature="AAAA")
                else:
                    bad_prev = "sha256:no-cierra"
                    h = fedmod.compute_entry_hash(self.ib["instance_id"], base["seq"], base["delegation_id"],
                                                  base["period_from"], base["period_to"], base["cpu"],
                                                  base["ram_mb"], base["credits"], bad_prev)
                    out = subprocess.run(
                        [PY, "-c", "import sys,federation;print(federation.sign_message(sys.argv[1].encode()))", h],
                        cwd=ROOT, env=self.B.env, capture_output=True, text=True, timeout=60)
                    assert out.returncode == 0, out.stderr[-1000:]
                    body = dict(base, prev_hash=bad_prev, signature=out.stdout.strip().splitlines()[-1])
                r = signed_call(self.B, self.A.url, "POST", "/fed/v1/usage-reports", body)
                if r["code"] == 409 and "seq incorrecto" in r["text"]:
                    continue
                return r, body["seq"]
            self.fail("no se pudo aislar el chequeo: el seq siempre quedo viejo")

        for kind in ("firma", "cadena"):
            r, seq = attempt(kind)
            self.assertGreaterEqual(r["code"], 400, f"{kind} invalida aceptada: {r}")
            self.assertFalse(self.A.q("SELECT 1 FROM fed_ledger WHERE seq=? AND period_from='2026-11-01T00:00:00'",
                                      (seq,)), f"{kind}: quedo un asiento con el report invalido")

    def test_7_retry_de_delegacion_no_duplica(self):
        body = {"delegation_id": "del_w71_retry", "cpu": 1, "ram_mb": 1024, "disk_gb": 10,
                "ssh_keys": [], "user_ref": "u:opaco"}
        n0 = len(self.B.q("SELECT 1 FROM resources WHERE kind='vm' AND status NOT IN ('deleted','failed')"))
        r1 = signed_call(self.A, self.B.url, "POST", "/fed/v1/delegations", body)
        r2 = signed_call(self.A, self.B.url, "POST", "/fed/v1/delegations", body)
        self.assertLess(r1["code"], 300, r1); self.assertLess(r2["code"], 300, r2)
        n1 = len(self.B.q("SELECT 1 FROM resources WHERE kind='vm' AND status NOT IN ('deleted','failed')"))
        self.assertEqual(n1, n0 + 1, "un retry creó una segunda VM")

    def test_8_respuesta_sin_firma_del_par_se_rechaza(self):
        """Un 'provider' que responde sin X-Fed-Signature no puede hacer correr una VM del consumer."""
        class Rogue(BaseHTTPRequestHandler):
            def _ok(self):
                b = json.dumps({"delegation_id": "x", "status": "running",
                                "ssh_reach": {"host": "203.0.113.9", "port": 22},
                                "capacity": {"cpu_free": 64, "ram_free_mb": 65536, "disk_free_gb": 900}}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
            do_GET = do_POST = _ok
            def log_message(self, *a): pass
        srv = HTTPServer(("127.0.0.1", 0), Rogue)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            rid = "rogue0000000000000000000000000000"[:32]
            r = httpx.post(f"{self.A.url}/admin/federation/peers", headers=self.A.h, timeout=20, json={
                "peer_id": rid, "endpoint": f"http://127.0.0.1:{srv.server_port}", "role": "provider",
                "public_key": self.ib["public_key"], "share_enabled": True, "max_cpu": 64, "max_ram_mb": 65536,
                "max_debt_credits": 1000.0})
            self.assertEqual(r.status_code, 200, r.text)
            # B deja de compartir: el único par con lugar es el rogue
            httpx.patch(f"{self.A.url}/admin/federation/peers/{self.ib['instance_id']}", headers=self.A.h,
                        json={"enabled": False}, timeout=20)
            r = self.create()
            if r.status_code == 200:
                vmid = r.json()["vmid"]
                st = wait(lambda: (self.a_vm(vmid) or {}).get("status") in ("running", "failed") and
                          self.a_vm(vmid)["status"], 30)
                self.assertNotEqual(st, "running", "VM 'running' en base a una respuesta sin firma")
        finally:
            srv.shutdown()
            httpx.patch(f"{self.A.url}/admin/federation/peers/{rid}", headers=self.A.h,
                        json={"enabled": False}, timeout=20)
            httpx.patch(f"{self.A.url}/admin/federation/peers/{self.ib['instance_id']}", headers=self.A.h,
                        json={"enabled": True}, timeout=20)

    def test_9_tope_de_deuda_frena_nuevas(self):
        httpx.patch(f"{self.B.url}/admin/federation/peers/{self.ia['instance_id']}", headers=self.B.h,
                    json={"max_debt_credits": 0.0001}, timeout=20)
        n0 = self.B.q("SELECT COUNT(*) n FROM fed_delegations")[0]["n"]
        r = self.create()
        if r.status_code == 200:
            vmid = r.json()["vmid"]
            st = wait(lambda: (self.a_vm(vmid) or {}).get("status") in ("running", "failed") and
                      self.a_vm(vmid)["status"], 30)
            self.assertNotEqual(st, "running")
        self.assertEqual(self.B.q("SELECT COUNT(*) n FROM fed_delegations")[0]["n"], n0,
                         "el provider aceptó una delegación por encima del tope de deuda")

    def test_zz_par_muerto_falla_la_vm_y_deja_de_cobrar(self):
        vmid = self.vmid
        self.B.kill()
        self.assertEqual(wait(lambda: self.a_vm(vmid)["status"] == "failed" and "ok", 40), "ok",
                         f"VM federada con par muerto: {self.a_vm(vmid)}")
        c0 = self.credits(); time.sleep(3)
        self.assertEqual(c0, self.credits(), "se sigue cobrando una VM federada con el par muerto")


if __name__ == "__main__":
    unittest.main(verbosity=2)
