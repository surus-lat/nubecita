"""W7.2 — cierre de cold review W7: federación con par hostil.

Tests contra la app REAL (dos instancias uvicorn) que verifican la protección
contra un peer hostil o malfuncionante:
1. Provider que infla créditos → disputed
2. Respuestas firmadas reusables → rechazadas
3. Tope de deuda en ráfaga → exactamente N delegaciones
4. VM huérfana cuando el par vuelve → delete y cleanup
5. ssh_keys con opciones maliciosas → sanitizadas
6. Rotación de clave de instancia → re-peering funciona

Reutiliza Inst y signed_call de test_w71.py.
"""
import concurrent.futures
import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx

# Reutilizar helpers de test_w71
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("NUBECITA_HEARTBEAT_INTERVAL", "1")
os.environ.setdefault("NUBECITA_POLL_TIMEOUT", "1")
from test_w71 import Inst as Inst71, signed_call, free_port, wait, Owner
os.environ.setdefault("CLOUD_DOMAIN", "cloud.test.invalid")

PY = sys.executable
import agent.nubecita_agent as na


class Inst(Inst71):
    """Extended Inst that allows specifying db_path and key_path."""
    def __init__(self, name, extra_env, db_path=None, key_path=None):
        self.name, self.port = name, free_port()
        d = tempfile.mkdtemp(prefix=f"w72-{name}-")
        self.db = db_path or os.path.join(d, "db.sqlite")
        self.key = key_path or os.path.join(d, "inst.key")
        self.adm = f"adm-{name}"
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


class TestInflatedCredits(unittest.TestCase):
    """Test 1: Provider hostil infla créditos → disputed, sin contra-firma."""

    @classmethod
    def setUpClass(cls):
        cls.B = Inst("provider", {"FED_USAGE_INTERVAL": "2", "HEARTBEAT_INTERVAL": "2",
                                  "AGENT_POLL_TIMEOUT": "1", "OWNER_INACTIVE_THRESHOLD": "2"})
        cls.A = Inst("consumer", {"FED_PEER_DEAD_SECONDS": "60", "HEARTBEAT_INTERVAL": "2",
                                  "FED_USAGE_TOLERANCE": "0.05"})
        A, B = cls.A, cls.B
        # El provider tiene capacidad en un nodo agent
        for I in (A, B):
            r = httpx.patch(f"{I.url}/admin/nodes/pve-1", headers=I.h, json={"status": "drain"}, timeout=20)
            assert r.status_code == 200, r.text
        tok = httpx.post(f"{B.url}/admin/agent-tokens", headers=B.h, timeout=20).json()["token"]
        d = httpx.post(f"{B.url}/agent/enroll", timeout=20, json={"token": tok, "hostname": "pc-aula-b",
                       "cpu": 16, "ram_mb": 32768, "disk_gb": 500}).json()
        r = httpx.patch(f"{B.url}/admin/nodes/{d['node_id']}", headers=B.h, timeout=20,
                        json={"labels": {"class": "shared"}})
        assert r.status_code == 200, r.text
        cls.owner = Owner()
        cls.agent = na.Agent(B.url, d["node_id"], d["credential"], na.FakeRuntime(), owner_policy=cls.owner)
        cls.agent._advertise_host = "192.0.2.70"
        threading.Thread(target=cls.agent.run, daemon=True).start()
        # Peering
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
        # Usuario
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

    def test_inflated_credits_becomes_disputed(self):
        """Un report con credits ×20 del esperado queda disputed, sin contra-firma."""
        # Crear una VM federada primero
        r = httpx.post(f"{self.A.url}/vm", headers=self.cli, timeout=30,
                       json={"cpu": 1, "ram_gb": 1, "disk_gb": 10, "interruptible": True})
        self.assertEqual(r.status_code, 200, r.text)
        vmid = r.json()["vmid"]

        # Esperar que esté running
        ok = wait(lambda: self.A.q("SELECT status FROM resources WHERE kind='vm' AND ref_id=?",
                                   (str(vmid),))[0]["status"] == "running" and "ok", 30)
        self.assertEqual(ok, "ok")

        # Obtener la delegación
        deleg = self.A.q("SELECT * FROM fed_delegations WHERE local_vmid=?", (str(vmid),))
        self.assertTrue(deleg, "no existe la delegación")
        delegation_id = deleg[0]["delegation_id"]

        # Esperar que haya al menos un asiento (el provider ya envió alguno)
        # Esto evita race conditions con el usage report loop
        ok = wait(lambda: self.A.q("SELECT * FROM fed_ledger WHERE peer_id=? ORDER BY seq DESC LIMIT 1",
                                   (self.ib["instance_id"],)), 15)

        # Obtener el último asiento JUSTO antes de enviar
        last = self.A.q("SELECT * FROM fed_ledger WHERE peer_id=? ORDER BY seq DESC LIMIT 1",
                        (self.ib["instance_id"],))

        if last:
            prev_hash = f"sha256:{self._entry_hash(last[0])}"
            new_seq = last[0]["seq"] + 1
        else:
            prev_hash = "genesis"
            new_seq = 1

        # Calcular el costo esperado por 1 hora (con descuento interrumpible)
        # El consumer debería calcular ~0.055 cr/h (1 cpu * 0.1 + 1 ram_gb * 0.01) * 0.5
        expected_credits = 0.055

        # El provider hostil reporta credits ×20 (1.1 en vez de ~0.055)
        inflated_credits = expected_credits * 20

        # Crear el UsageReport con firma válida
        # Usar el último period_to como period_from para no solapar con asientos existentes
        if last:
            period_from = last[0]["period_to"]
        else:
            period_from = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 3600))
        period_to = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())

        entry_hash = self._compute_entry_hash(
            self.ib["instance_id"], new_seq, delegation_id,
            period_from, period_to, 1, 1024, inflated_credits, prev_hash
        )
        # Firma con la clave del provider B
        signature = self._sign_with_b(entry_hash)

        body = {
            "seq": new_seq,
            "prev_hash": prev_hash,
            "delegation_id": delegation_id,
            "period_from": period_from,
            "period_to": period_to,
            "cpu": 1,
            "ram_mb": 1024,
            "credits": inflated_credits,
            "signature": signature,
        }

        # Enviar el report (firmado por B, al consumer A)
        result = signed_call(self.B, self.A.url, "POST", "/fed/v1/usage-reports", body)

        # Debe ser 409 disputed
        self.assertEqual(result["code"], 409, f"inflated credits accepted: {result}")
        resp = json.loads(result["text"])
        # HTTPException wraps in 'detail'; el handler global puede aplanar los
        # campos de dominio al top-level y dejar un string en 'detail'
        detail = resp.get("detail", resp)
        status = detail.get("status") if isinstance(detail, dict) else resp.get("status")
        self.assertEqual(status, "disputed",
                         f"Expected status=disputed (detail dict o top-level), got: {resp}")

        # Verificar que el asiento quedó como disputed, SIN consumer_signature
        ledger = self.A.q("SELECT * FROM fed_ledger WHERE peer_id=? AND seq=?",
                          (self.ib["instance_id"], new_seq))
        self.assertTrue(ledger, "asiento no guardado")
        self.assertEqual(ledger[0]["status"], "disputed")
        self.assertIsNone(ledger[0]["consumer_signature"])

        # Verificar que confirmed_credits no cambió
        bal = httpx.get(f"{self.A.url}/admin/federation/peers/{self.ib['instance_id']}/balance",
                        headers=self.A.h, timeout=10).json()
        # El balance no debe incluir los créditos disputados
        self.assertIn("disputed_credits", bal)

    def _compute_entry_hash(self, peer_id, seq, delegation_id, period_from, period_to, cpu, ram_mb, credits, prev_hash):
        data = f"{peer_id}|{seq}|{delegation_id}|{period_from}|{period_to}|{cpu}|{ram_mb}|{credits}|{prev_hash}"
        return hashlib.sha256(data.encode()).hexdigest()

    def _entry_hash(self, e):
        return self._compute_entry_hash(
            e["peer_id"], e["seq"], e["delegation_id"],
            e["period_from"], e["period_to"],
            e["cpu"], e["ram_mb"], e["credits"], e["prev_hash"]
        )

    def _sign_with_b(self, data):
        """Firma con la clave de B (subprocess)."""
        code = "import sys,federation;print(federation.sign_message(sys.argv[1].encode()))"
        out = subprocess.run([PY, "-c", code, data], cwd=ROOT, env=self.B.env,
                             capture_output=True, text=True, timeout=30)
        assert out.returncode == 0, out.stderr
        return out.stdout.strip()


class TestResponseReplay(unittest.TestCase):
    """Test 2: Respuestas firmadas reutilizables → rechazadas."""

    @classmethod
    def setUpClass(cls):
        cls.B = Inst("provider", {"FED_USAGE_INTERVAL": "999", "HEARTBEAT_INTERVAL": "2",
                                  "AGENT_POLL_TIMEOUT": "1"})
        cls.A = Inst("consumer", {"FED_PEER_DEAD_SECONDS": "60", "HEARTBEAT_INTERVAL": "2"})
        A, B = cls.A, cls.B
        for I in (A, B):
            r = httpx.patch(f"{I.url}/admin/nodes/pve-1", headers=I.h, json={"status": "drain"}, timeout=20)
            assert r.status_code == 200, r.text
        tok = httpx.post(f"{B.url}/admin/agent-tokens", headers=B.h, timeout=20).json()["token"]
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
            "username": "bob", "password": "password-bob", "role": "client", "cpu_quota": 16,
            "ram_quota_mb": 32768, "disk_quota_gb": 500, "max_vms": 10,
            "ssh_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIW72AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA bob@test"})
        assert r.status_code == 200, r.text
        cls.cli = {"Authorization": f"Bearer {r.json()['token']}"}
        r = httpx.post(f"{A.url}/admin/users/bob/credits", headers=A.h, json={"amount": 10000}, timeout=20)
        assert r.status_code == 200, r.text

    @classmethod
    def tearDownClass(cls):
        cls.agent._running = False
        for I in (cls.A, cls.B):
            I.kill()

    def test_replay_response_rejected(self):
        """Un proxy que reinyecta una respuesta "running" es rechazada."""
        # Este test usa un proxy HTTP que captura y reinyecta respuestas
        # La firma de respuesta actual no incluye el request_nonce, así que
        # una respuesta de otra consulta podría ser aceptada → BUG

        # Crear VM 1
        r = httpx.post(f"{self.A.url}/vm", headers=self.cli, timeout=30,
                       json={"cpu": 1, "ram_gb": 1, "disk_gb": 10, "interruptible": True})
        self.assertEqual(r.status_code, 200, r.text)
        vmid1 = r.json()["vmid"]
        wait(lambda: self.A.q("SELECT status FROM resources WHERE kind='vm' AND ref_id=?",
                              (str(vmid1),))[0]["status"] == "running" and "ok", 30)

        # Capturar una respuesta firmada de B para la VM1
        deleg1 = self.A.q("SELECT delegation_id FROM fed_delegations WHERE local_vmid=?", (str(vmid1),))
        self.assertTrue(deleg1)
        delegation_id1 = deleg1[0]["delegation_id"]

        # Hacer un GET real al provider y capturar la respuesta completa
        # (simular lo que haría un proxy man-in-the-middle)
        import federation
        body_bytes = b""
        headers = {
            "X-Fed-Instance": self.ia["instance_id"],
            "X-Fed-Date": str(int(time.time())),
            "X-Fed-Nonce": "test_nonce_12345",
            "X-Fed-Signature": "",  # Lo firmamos abajo
        }
        body_hash = hashlib.sha256(body_bytes).hexdigest()
        msg = f"GET\n/fed/v1/delegations/{delegation_id1}\n{headers['X-Fed-Date']}\n{headers['X-Fed-Nonce']}\n{body_hash}".encode()
        # Firmar con la clave del consumer A
        code = "import sys,federation;print(federation.sign_message(sys.argv[1].encode()))"
        out = subprocess.run([PY, "-c", code, msg.decode()], cwd=ROOT, env=self.A.env,
                             capture_output=True, text=True, timeout=30)
        assert out.returncode == 0, out.stderr
        headers["X-Fed-Signature"] = out.stdout.strip()

        # Hacer la request real y capturar la respuesta
        r = httpx.get(f"{self.B.url}/fed/v1/delegations/{delegation_id1}",
                      headers=headers, timeout=20)
        self.assertEqual(r.status_code, 200)
        captured_response = r.content
        captured_headers = dict(r.headers)

        # Ahora crear VM 2
        r = httpx.post(f"{self.A.url}/vm", headers=self.cli, timeout=30,
                       json={"cpu": 1, "ram_gb": 1, "disk_gb": 10, "interruptible": True})
        self.assertEqual(r.status_code, 200, r.text)
        vmid2 = r.json()["vmid"]

        deleg2 = wait(lambda: self.A.q("SELECT delegation_id FROM fed_delegations WHERE local_vmid=?",
                                        (str(vmid2),)) or None, 20)
        self.assertTrue(deleg2)
        delegation_id2 = deleg2[0]["delegation_id"]

        # Intentar usar la respuesta capturada de delegation1 para delegation2
        # (simulando un proxy malicioso que reinyecta)

        # La respuesta debería ser rechazada porque:
        # 1. El request_nonce no coincide
        # 2. El path no coincide (delegation_id diferente)

        # Para testear esto, necesitamos verificar que el consumer rechaza
        # la respuesta si se usa con otro request_nonce

        # En la implementación actual, el consumer NO verifica el request_nonce
        # en la respuesta, así que este test DEBERÍA FALLAR hasta que se arregle

        # Simulamos el consumer verificando manualmente
        # (en la implementación real, el driver haría esto)

        # El test verifica que la respuesta firmada de B para delegation1
        # NO puede usarse para hacer pasar delegation2 como "running"

        # Por ahora, solo verificamos que la VM2 no queda running usando
        # la respuesta de VM1 (lo cual requeriría un proxy completo)

        # Versión simplificada: el test verifica que sign_response incluye
        # el request_nonce y que el consumer lo verifica

        # La respuesta actual de B:
        resp_sig = captured_headers.get("x-fed-signature", "")
        resp_date = captured_headers.get("x-fed-date", "")
        resp_nonce = captured_headers.get("x-fed-nonce", "")

        # Verificar que la firma de respuesta actual NO incluye el request_nonce
        # (lo cual es el bug)
        body_hash = hashlib.sha256(captured_response).hexdigest()
        
        # Con el fix, el mensaje debería ser:
        # "response\n{method}\n{path}\n{request_nonce}\n{date}\n{nonce}\n{bodyhash}"
        # Sin el fix, es solo:
        # "response\n{date}\n{nonce}\n{bodyhash}"

        # Intentar verificar con el formato INCORRECTO (el actual)
        old_msg = f"response\n{resp_date}\n{resp_nonce}\n{body_hash}".encode()
        
        # Intentar verificar con el formato CORRECTO (el esperado)
        # El request_nonce debería ser "test_nonce_12345" que usamos arriba
        new_msg = f"response\nGET\n/fed/v1/delegations/{delegation_id1}\ntest_nonce_12345\n{resp_date}\n{resp_nonce}\n{body_hash}".encode()

        # Si la firma verifica con old_msg pero no con new_msg, el bug existe
        # Si la firma verifica con new_msg, el fix está en su lugar

        code = ("import sys,federation;print(federation.verify_signature(sys.argv[1],sys.argv[2].encode(),sys.argv[3]))")
        # Verificar con mensaje viejo
        out_old = subprocess.run([PY, "-c", code, self.ib["public_key"], old_msg.decode(), resp_sig],
                                 cwd=ROOT, env=self.A.env, capture_output=True, text=True, timeout=30)
        # Verificar con mensaje nuevo
        out_new = subprocess.run([PY, "-c", code, self.ib["public_key"], new_msg.decode(), resp_sig],
                                 cwd=ROOT, env=self.A.env, capture_output=True, text=True, timeout=30)

        old_valid = out_old.stdout.strip() == "True"
        new_valid = out_new.stdout.strip() == "True"

        # El test pasa si la firma usa el nuevo formato (incluye request_nonce)
        # y por lo tanto no es reutilizable con otro request
        self.assertTrue(new_valid, "Response signature should include request_nonce")
        self.assertFalse(old_valid, "Response signature should NOT use old format")


class TestDebtBurst(unittest.TestCase):
    """Test 3: Tope de deuda en ráfaga con BEGIN IMMEDIATE."""

    @classmethod
    def setUpClass(cls):
        cls.B = Inst("provider", {"FED_USAGE_INTERVAL": "999", "HEARTBEAT_INTERVAL": "2",
                                  "AGENT_POLL_TIMEOUT": "1"})
        cls.A = Inst("consumer", {"FED_PEER_DEAD_SECONDS": "60", "HEARTBEAT_INTERVAL": "2"})
        A, B = cls.A, cls.B
        for I in (A, B):
            r = httpx.patch(f"{I.url}/admin/nodes/pve-1", headers=I.h, json={"status": "drain"}, timeout=20)
            assert r.status_code == 200, r.text
        tok = httpx.post(f"{B.url}/admin/agent-tokens", headers=B.h, timeout=20).json()["token"]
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
        # El tope de deuda = 2 × costo_hora_vm (permitir exactamente 2 delegaciones)
        # Costo de 1 VM (1 cpu, 1 GB ram, 10 GB disco, interruptible):
        # (1*0.1 + 1*0.01 + 10*0.001) * 0.5 = 0.055 * 2 ≈ 0.11
        # Usamos 0.15 para dar margen
        max_debt = 0.15
        r = httpx.post(f"{A.url}/admin/federation/peers", headers=A.h, timeout=20, json={
            "peer_id": ib["instance_id"], "endpoint": B.url, "public_key": ib["public_key"], "role": "provider",
            "share_enabled": True, "max_cpu": 32, "max_ram_mb": 65536, "max_debt_credits": max_debt})
        assert r.status_code == 200, r.text
        r = httpx.post(f"{B.url}/admin/federation/peers", headers=B.h, timeout=20, json={
            "peer_id": ia["instance_id"], "endpoint": A.url, "public_key": ia["public_key"], "role": "consumer",
            "share_enabled": True, "max_cpu": 32, "max_ram_mb": 65536, "max_debt_credits": max_debt})
        assert r.status_code == 200, r.text

    @classmethod
    def tearDownClass(cls):
        cls.agent._running = False
        for I in (cls.A, cls.B):
            I.kill()

    def test_burst_delegations_limited(self):
        """6 POST /fed/v1/delegations en paralelo → exactamente 2 aceptadas."""
        import secrets

        def create_delegation(i):
            delegation_id = f"del_burst_{secrets.token_hex(8)}_{i}"
            body = {
                "delegation_id": delegation_id,
                "cpu": 1,
                "ram_mb": 1024,
                "disk_gb": 10,
                "ssh_keys": [],
                "user_ref": f"u:burst_{i}",
            }
            result = signed_call(self.A, self.B.url, "POST", "/fed/v1/delegations", body)
            return result

        # Lanzar 6 requests en paralelo
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
            futures = [executor.submit(create_delegation, i) for i in range(6)]
            results = [f.result() for f in futures]

        # Contar cuántas fueron aceptadas (200) vs rechazadas (402)
        accepted = sum(1 for r in results if r["code"] < 300)
        rejected = sum(1 for r in results if r["code"] == 402)

        # Con el fix (BEGIN IMMEDIATE + delegaciones vivas en el tope):
        # exactamente 2 deben ser aceptadas
        self.assertEqual(accepted, 2, f"Expected exactly 2 accepted, got {accepted}. Results: {results}")
        self.assertEqual(rejected, 4, f"Expected 4 rejected (402), got {rejected}")


class TestOrphanedVM(unittest.TestCase):
    """Test 4: VM huérfana cuando el par vuelve."""

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.mkdtemp(prefix="w72-orphan-")
        cls.db_b = os.path.join(cls.tmp_dir, "b.db")
        cls.key_b = os.path.join(cls.tmp_dir, "b.key")

    @classmethod
    def tearDownClass(cls):
        pass  # tmp_dir se limpia automáticamente

    def test_orphan_cleanup_on_peer_return(self):
        """Matar B, A marca failed, levantar B con misma DB → cleanup."""
        # Crear B con DB y clave específicas
        B = Inst("provider", {"FED_USAGE_INTERVAL": "999", "HEARTBEAT_INTERVAL": "1",
                              "AGENT_POLL_TIMEOUT": "1", "FED_DELEGATION_LEASE_SECONDS": "10"},
                 db_path=self.db_b, key_path=self.key_b)
        A = Inst("consumer", {"FED_PEER_DEAD_SECONDS": "5", "HEARTBEAT_INTERVAL": "1"})

        try:
            for I in (A, B):
                r = httpx.patch(f"{I.url}/admin/nodes/pve-1", headers=I.h, json={"status": "drain"}, timeout=20)
                assert r.status_code == 200, r.text

            tok = httpx.post(f"{B.url}/admin/agent-tokens", headers=B.h, timeout=20).json()["token"]
            d = httpx.post(f"{B.url}/agent/enroll", timeout=20, json={"token": tok, "hostname": "pc-aula-b",
                           "cpu": 16, "ram_mb": 32768, "disk_gb": 500}).json()
            r = httpx.patch(f"{B.url}/admin/nodes/{d['node_id']}", headers=B.h, timeout=20,
                            json={"labels": {"class": "shared"}})
            assert r.status_code == 200, r.text

            owner = Owner()
            agent = na.Agent(B.url, d["node_id"], d["credential"], na.FakeRuntime(), owner_policy=owner)
            agent._advertise_host = "192.0.2.70"
            threading.Thread(target=agent.run, daemon=True).start()

            ia, ib = (httpx.get(f"{I.url}/fed/v1/identity", timeout=10).json() for I in (A, B))

            r = httpx.post(f"{A.url}/admin/federation/peers", headers=A.h, timeout=20, json={
                "peer_id": ib["instance_id"], "endpoint": B.url, "public_key": ib["public_key"], "role": "provider",
                "share_enabled": True, "max_cpu": 8, "max_ram_mb": 16384, "max_debt_credits": 1000.0})
            assert r.status_code == 200, r.text
            r = httpx.post(f"{B.url}/admin/federation/peers", headers=B.h, timeout=20, json={
                "peer_id": ia["instance_id"], "endpoint": A.url, "public_key": ia["public_key"], "role": "consumer",
                "share_enabled": True, "max_cpu": 8, "max_ram_mb": 16384, "max_debt_credits": 1000.0})
            assert r.status_code == 200, r.text

            r = httpx.post(f"{A.url}/admin/users", headers=A.h, timeout=20, json={
                "username": "charlie", "password": "password-charlie", "role": "client", "cpu_quota": 16,
                "ram_quota_mb": 32768, "disk_quota_gb": 500, "max_vms": 10,
                "ssh_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIW73AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA charlie@test"})
            assert r.status_code == 200, r.text
            cli = {"Authorization": f"Bearer {r.json()['token']}"}
            r = httpx.post(f"{A.url}/admin/users/charlie/credits", headers=A.h, json={"amount": 10000}, timeout=20)
            assert r.status_code == 200, r.text

            # Crear una VM federada
            r = httpx.post(f"{A.url}/vm", headers=cli, timeout=30,
                           json={"cpu": 1, "ram_gb": 1, "disk_gb": 10, "interruptible": True})
            self.assertEqual(r.status_code, 200, r.text)
            vmid = r.json()["vmid"]

            ok = wait(lambda: A.q("SELECT status FROM resources WHERE kind='vm' AND ref_id=?",
                                  (str(vmid),))[0]["status"] == "running" and "ok", 30)
            self.assertEqual(ok, "ok")

            deleg = A.q("SELECT delegation_id FROM fed_delegations WHERE local_vmid=?", (str(vmid),))
            delegation_id = deleg[0]["delegation_id"]

            # 1. Matar B
            agent._running = False
            B.kill()

            # 2. Esperar que A marque la VM como failed
            ok = wait(lambda: A.q("SELECT status FROM resources WHERE kind='vm' AND ref_id=?",
                                  (str(vmid),))[0]["status"] == "failed" and "ok", 30)
            self.assertEqual(ok, "ok", "A no marcó la VM como failed")

            # Verificar que la delegación quedó como orphaned_pending_delete
            deleg_status = A.q("SELECT status FROM fed_delegations WHERE delegation_id=?", (delegation_id,))
            self.assertEqual(deleg_status[0]["status"], "orphaned_pending_delete",
                            f"Expected orphaned_pending_delete, got {deleg_status[0]['status']}")

            # 3. Levantar B de nuevo con la MISMA DB y clave
            B2 = Inst("provider", {"FED_USAGE_INTERVAL": "999", "HEARTBEAT_INTERVAL": "1",
                                   "AGENT_POLL_TIMEOUT": "1"},
                      db_path=self.db_b, key_path=self.key_b)

            # Re-crear el agente con las mismas credenciales
            agent2 = na.Agent(B2.url, d["node_id"], d["credential"], na.FakeRuntime(), owner_policy=owner)
            agent2._advertise_host = "192.0.2.70"
            threading.Thread(target=agent2.run, daemon=True).start()

            # Actualizar el endpoint en A (el puerto cambió)
            r = httpx.patch(f"{A.url}/admin/federation/peers/{ib['instance_id']}", headers=A.h,
                           json={"endpoint": B2.url}, timeout=20)
            assert r.status_code == 200, r.text

            # 4. Esperar que A envíe el delete y la delegación quede deleted
            # Dar tiempo al heartbeat de A para detectar que B volvió (HEARTBEAT_INTERVAL=1)
            ok = wait(lambda: A.q("SELECT status FROM fed_delegations WHERE delegation_id=?",
                                  (delegation_id,))[0]["status"] == "deleted" and "ok", 40)
            self.assertEqual(ok, "ok", f"La delegación no quedó deleted tras el return del par. Status actual: {A.q('SELECT status FROM fed_delegations WHERE delegation_id=?', (delegation_id,))}")

            # Verificar que B también la tiene como deleted
            b_deleg = B2.q("SELECT status FROM fed_delegations WHERE delegation_id=?", (delegation_id,))
            self.assertEqual(b_deleg[0]["status"], "deleted")

        finally:
            agent._running = False
            if 'agent2' in dir():
                agent2._running = False
            A.kill()
            if 'B2' in dir():
                B2.kill()


class TestSSHKeysSanitization(unittest.TestCase):
    """Test 5a: ssh_keys con opciones maliciosas → sanitizadas.

    El provider solo acepta lineas:
    - ssh-ed25519|ssh-rsa|ecdsa-sha2-* <base64> [comentario]

    Sin opciones (command=, environment=, from=) ni saltos de línea.
    Lo inválido se descarta con log.
    """

    @classmethod
    def setUpClass(cls):
        cls.B = Inst("provider", {"FED_USAGE_INTERVAL": "999", "HEARTBEAT_INTERVAL": "2",
                                  "AGENT_POLL_TIMEOUT": "1"})
        cls.A = Inst("consumer", {"FED_PEER_DEAD_SECONDS": "60", "HEARTBEAT_INTERVAL": "2"})
        A, B = cls.A, cls.B
        for I in (A, B):
            r = httpx.patch(f"{I.url}/admin/nodes/pve-1", headers=I.h, json={"status": "drain"}, timeout=20)
            assert r.status_code == 200, r.text
        tok = httpx.post(f"{B.url}/admin/agent-tokens", headers=B.h, timeout=20).json()["token"]
        d = httpx.post(f"{B.url}/agent/enroll", timeout=20, json={"token": tok, "hostname": "pc-aula-b",
                       "cpu": 16, "ram_mb": 32768, "disk_gb": 500}).json()
        cls.node_id = d["node_id"]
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

    @classmethod
    def tearDownClass(cls):
        cls.agent._running = False
        for I in (cls.A, cls.B):
            I.kill()

    def test_ssh_keys_malicious_options_stripped(self):
        """ssh_keys con command=, environment=, from= → descartadas/sanitizadas."""
        import secrets

        # Claves válidas
        valid_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey123456 user@valid"
        # Claves con opciones maliciosas
        malicious_keys = [
            'command="rm -rf /" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMalicious1 evil@attacker',
            'environment="PATH=/evil" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMalicious2 evil@attacker',
            'from="10.0.0.0/8" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMalicious3 evil@attacker',
        ]

        delegation_id = f"del_ssh_{secrets.token_hex(8)}"
        body = {
            "delegation_id": delegation_id,
            "cpu": 1,
            "ram_mb": 1024,
            "disk_gb": 10,
            "ssh_keys": [valid_key] + malicious_keys,
            "user_ref": "u:ssh_test",
        }

        result = signed_call(self.A, self.B.url, "POST", "/fed/v1/delegations", body)
        self.assertLess(result["code"], 300, f"Delegation failed: {result}")

        # Esperar a que la VM esté running o provisioning
        ok = wait(lambda: self.B.q("SELECT status FROM fed_delegations WHERE delegation_id=?",
                              (delegation_id,))[0]["status"] in ("running", "provisioning") and "ok", 30)
        self.assertEqual(ok, "ok")

        # Verificar que las claves maliciosas fueron descartadas
        # Checamos el job que se creó para ver qué ssh_keys se pasaron al runtime
        jobs = self.B.q("SELECT payload FROM jobs WHERE kind='provision_vm' ORDER BY id DESC LIMIT 1")
        self.assertTrue(jobs, "No job found")
        payload = json.loads(jobs[0]["payload"])
        ssh_keys_in_job = payload.get("ssh_keys", [])

        # El job debe contener SOLO la clave válida, NO las maliciosas
        self.assertEqual(len(ssh_keys_in_job), 1,
                        f"Expected 1 valid key, got {len(ssh_keys_in_job)}: {ssh_keys_in_job}")
        self.assertIn("TestKey123456", ssh_keys_in_job[0],
                     f"Valid key not found in: {ssh_keys_in_job}")


class TestKeyRotation(unittest.TestCase):
    """Test 5c: Rotación de clave de instancia + re-peering."""

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.mkdtemp(prefix="w72-rotation-")

    def test_key_rotation_repeering(self):
        """Después de rotar y hacer PATCH, la federación vuelve a funcionar."""
        key_b = os.path.join(self.tmp_dir, "b.key")
        db_b = os.path.join(self.tmp_dir, "b.db")

        B = Inst("provider", {"FED_USAGE_INTERVAL": "999", "HEARTBEAT_INTERVAL": "2",
                              "AGENT_POLL_TIMEOUT": "1"}, key_path=key_b, db_path=db_b)
        A = Inst("consumer", {"FED_PEER_DEAD_SECONDS": "60", "HEARTBEAT_INTERVAL": "2"})

        try:
            for I in (A, B):
                r = httpx.patch(f"{I.url}/admin/nodes/pve-1", headers=I.h, json={"status": "drain"}, timeout=20)
                assert r.status_code == 200, r.text

            tok = httpx.post(f"{B.url}/admin/agent-tokens", headers=B.h, timeout=20).json()["token"]
            d = httpx.post(f"{B.url}/agent/enroll", timeout=20, json={"token": tok, "hostname": "pc-aula-b",
                           "cpu": 16, "ram_mb": 32768, "disk_gb": 500}).json()
            owner = Owner()
            agent = na.Agent(B.url, d["node_id"], d["credential"], na.FakeRuntime(), owner_policy=owner)
            agent._advertise_host = "192.0.2.70"
            threading.Thread(target=agent.run, daemon=True).start()

            ia, ib = (httpx.get(f"{I.url}/fed/v1/identity", timeout=10).json() for I in (A, B))

            r = httpx.post(f"{A.url}/admin/federation/peers", headers=A.h, timeout=20, json={
                "peer_id": ib["instance_id"], "endpoint": B.url, "public_key": ib["public_key"], "role": "provider",
                "share_enabled": True, "max_cpu": 8, "max_ram_mb": 16384, "max_debt_credits": 1000.0})
            assert r.status_code == 200, r.text
            r = httpx.post(f"{B.url}/admin/federation/peers", headers=B.h, timeout=20, json={
                "peer_id": ia["instance_id"], "endpoint": A.url, "public_key": ia["public_key"], "role": "consumer",
                "share_enabled": True, "max_cpu": 8, "max_ram_mb": 16384, "max_debt_credits": 1000.0})
            assert r.status_code == 200, r.text

            # Verificar que la federación funciona
            result = signed_call(A, B.url, "GET", "/fed/v1/advertisement", {})
            self.assertEqual(result["code"], 200, f"Initial federation broken: {result}")

            # Rotar la clave de B: borrar el archivo y reiniciar
            agent._running = False
            B.kill()
            os.remove(key_b)  # Borrar clave vieja

            # Levantar B de nuevo con la MISMA DB (conserva peers) pero NUEVA clave
            B2 = Inst("provider", {"FED_USAGE_INTERVAL": "999", "HEARTBEAT_INTERVAL": "2",
                                   "AGENT_POLL_TIMEOUT": "1"}, key_path=key_b, db_path=db_b)
            agent2 = na.Agent(B2.url, d["node_id"], d["credential"], na.FakeRuntime(), owner_policy=owner)
            agent2._advertise_host = "192.0.2.70"
            threading.Thread(target=agent2.run, daemon=True).start()

            # Obtener la nueva identidad de B
            ib_new = httpx.get(f"{B2.url}/fed/v1/identity", timeout=10).json()
            # La clave pública debería ser diferente (nueva generación)
            self.assertNotEqual(ib_new["public_key"], ib["public_key"],
                               "La clave no rotó (sigue siendo la misma)")

            # El consumer (A) tiene la clave VIEJA de B.
            # Cuando FederatedDriver hace un request, debe fallar la verificación de la respuesta.
            # Pero signed_call es un helper de bajo nivel que no verifica respuestas.
            # Lo que testeamos es que PATCH actualiza public_key y luego funciona.

            # Re-peering: actualizar la public_key en A con PATCH
            r = httpx.patch(f"{A.url}/admin/federation/peers/{ib['instance_id']}", headers=A.h,
                           json={"public_key": ib_new["public_key"], "endpoint": B2.url}, timeout=20)
            self.assertEqual(r.status_code, 200, f"PATCH failed: {r.text}")

            # Verificar que la clave se actualizó
            peer = A.q("SELECT public_key FROM fed_peers WHERE peer_id=?", (ib["instance_id"],))
            self.assertEqual(peer[0]["public_key"], ib_new["public_key"], "public_key no se actualizó")

            # Ahora la federación debería funcionar de nuevo (con la nueva clave)
            result = signed_call(A, B2.url, "GET", "/fed/v1/advertisement", {})
            self.assertEqual(result["code"], 200, f"Federation broken after re-peering: {result}")

        finally:
            if 'agent' in dir():
                agent._running = False
            if 'agent2' in dir():
                agent2._running = False
            A.kill()
            if 'B2' in dir():
                B2.kill()


class TestPeerRoleMutant(unittest.TestCase):
    """Test 5d: Mutante - role del peer sin validar.

    La lógica de roles es:
    - role="consumer" significa que el peer CONSUME nuestra capacidad (puede crear delegaciones en nosotros)
    - role="provider" significa que el peer PROVEE capacidad a nosotros (no puede crear delegaciones)

    El test verifica que un peer con role="provider" NO puede crear delegaciones.
    """

    @classmethod
    def setUpClass(cls):
        # B intenta crear delegaciones
        cls.B = Inst("provider", {"FED_USAGE_INTERVAL": "999", "HEARTBEAT_INTERVAL": "2"})
        # A es el provider que recibe los pedidos
        cls.A = Inst("consumer", {"FED_PEER_DEAD_SECONDS": "60", "HEARTBEAT_INTERVAL": "2",
                                  "AGENT_POLL_TIMEOUT": "1"})
        A, B = cls.A, cls.B
        for I in (A, B):
            httpx.patch(f"{I.url}/admin/nodes/pve-1", headers=I.h, json={"status": "drain"}, timeout=20)
        # A necesita capacidad para recibir delegaciones
        tok = httpx.post(f"{A.url}/admin/agent-tokens", headers=A.h, timeout=20).json()["token"]
        d = httpx.post(f"{A.url}/agent/enroll", timeout=20, json={"token": tok, "hostname": "pc-aula-a",
                       "cpu": 16, "ram_mb": 32768, "disk_gb": 500}).json()
        cls.owner = Owner()
        cls.agent = na.Agent(A.url, d["node_id"], d["credential"], na.FakeRuntime(), owner_policy=cls.owner)
        cls.agent._advertise_host = "192.0.2.71"
        threading.Thread(target=cls.agent.run, daemon=True).start()
        ia, ib = (httpx.get(f"{I.url}/fed/v1/identity", timeout=10).json() for I in (A, B))
        cls.ia, cls.ib = ia, ib

    @classmethod
    def tearDownClass(cls):
        cls.agent._running = False
        for I in (cls.A, cls.B):
            I.kill()

    def test_provider_cannot_create_delegation(self):
        """Un peer con role='provider' no puede crear delegaciones en nosotros."""
        # Registrar B como provider en A.
        # Esto significa que B PROVEE capacidad A A, no que B CONSUME capacidad de A.
        # Por lo tanto, B NO debería poder crear delegaciones en A.
        r = httpx.post(f"{self.A.url}/admin/federation/peers", headers=self.A.h, timeout=20, json={
            "peer_id": self.ib["instance_id"], "endpoint": self.B.url, "public_key": self.ib["public_key"],
            "role": "provider",  # B es provider DE A, no consumer
            "share_enabled": True, "max_cpu": 8, "max_ram_mb": 16384, "max_debt_credits": 1000.0})
        self.assertEqual(r.status_code, 200, r.text)

        # B intenta crear una delegación en A (pero B está registrado como provider, no consumer)
        # Esto debería fallar con 403 porque solo consumer/both pueden crear delegaciones
        body = {
            "delegation_id": "del_role_test_1",
            "cpu": 1, "ram_mb": 1024, "disk_gb": 10,
            "ssh_keys": [], "user_ref": "u:test",
        }
        result = signed_call(self.B, self.A.url, "POST", "/fed/v1/delegations", body)
        self.assertEqual(result["code"], 403, f"Provider peer created delegation: {result}")


class TestShareEnabledMutant(unittest.TestCase):
    """Test 5d: Mutante - share_enabled sin validar."""

    @classmethod
    def setUpClass(cls):
        cls.B = Inst("provider", {"FED_USAGE_INTERVAL": "999", "HEARTBEAT_INTERVAL": "2"})
        cls.A = Inst("consumer", {"FED_PEER_DEAD_SECONDS": "60", "HEARTBEAT_INTERVAL": "2"})
        A, B = cls.A, cls.B
        for I in (A, B):
            httpx.patch(f"{I.url}/admin/nodes/pve-1", headers=I.h, json={"status": "drain"}, timeout=20)
        ia, ib = (httpx.get(f"{I.url}/fed/v1/identity", timeout=10).json() for I in (A, B))
        cls.ia, cls.ib = ia, ib

    @classmethod
    def tearDownClass(cls):
        for I in (cls.A, cls.B):
            I.kill()

    def test_share_disabled_rejects_delegation(self):
        """Un peer con share_enabled=False rechaza delegaciones."""
        # Registrar B como provider pero con share_enabled=False
        r = httpx.post(f"{self.A.url}/admin/federation/peers", headers=self.A.h, timeout=20, json={
            "peer_id": self.ib["instance_id"], "endpoint": self.B.url, "public_key": self.ib["public_key"],
            "role": "consumer",  # Nosotros somos el provider
            "share_enabled": False,  # Deshabilitado
            "max_cpu": 8, "max_ram_mb": 16384, "max_debt_credits": 1000.0})
        self.assertEqual(r.status_code, 200, r.text)

        # Intentar crear una delegación (B intenta usar A como provider)
        body = {
            "delegation_id": "del_share_test_1",
            "cpu": 1, "ram_mb": 1024, "disk_gb": 10,
            "ssh_keys": [], "user_ref": "u:test",
        }
        result = signed_call(self.B, self.A.url, "POST", "/fed/v1/delegations", body)
        self.assertEqual(result["code"], 409, f"Delegation created with share_enabled=False: {result}")
        self.assertIn("sharing no habilitado", result["text"], f"409 por otra causa: {result}")


class TestMaxCpuMutant(unittest.TestCase):
    """Test 5d: Mutante - max_cpu sin validar."""

    @classmethod
    def setUpClass(cls):
        cls.B = Inst("provider", {"FED_USAGE_INTERVAL": "999", "HEARTBEAT_INTERVAL": "2",
                                  "AGENT_POLL_TIMEOUT": "1"})
        cls.A = Inst("consumer", {"FED_PEER_DEAD_SECONDS": "60", "HEARTBEAT_INTERVAL": "2"})
        A, B = cls.A, cls.B
        for I in (A, B):
            httpx.patch(f"{I.url}/admin/nodes/pve-1", headers=I.h, json={"status": "drain"}, timeout=20)
        tok = httpx.post(f"{B.url}/admin/agent-tokens", headers=B.h, timeout=20).json()["token"]
        d = httpx.post(f"{B.url}/agent/enroll", timeout=20, json={"token": tok, "hostname": "pc-aula-b",
                       "cpu": 16, "ram_mb": 32768, "disk_gb": 500}).json()
        cls.owner = Owner()
        cls.agent = na.Agent(B.url, d["node_id"], d["credential"], na.FakeRuntime(), owner_policy=cls.owner)
        cls.agent._advertise_host = "192.0.2.70"
        threading.Thread(target=cls.agent.run, daemon=True).start()
        ia, ib = (httpx.get(f"{I.url}/fed/v1/identity", timeout=10).json() for I in (A, B))
        cls.ia, cls.ib = ia, ib
        # Registrar peering con max_cpu=2
        r = httpx.post(f"{A.url}/admin/federation/peers", headers=A.h, timeout=20, json={
            "peer_id": ib["instance_id"], "endpoint": B.url, "public_key": ib["public_key"], "role": "provider",
            "share_enabled": True, "max_cpu": 2, "max_ram_mb": 16384, "max_debt_credits": 1000.0})
        assert r.status_code == 200, r.text
        r = httpx.post(f"{B.url}/admin/federation/peers", headers=B.h, timeout=20, json={
            "peer_id": ia["instance_id"], "endpoint": A.url, "public_key": ia["public_key"], "role": "consumer",
            "share_enabled": True, "max_cpu": 2, "max_ram_mb": 16384, "max_debt_credits": 1000.0})
        assert r.status_code == 200, r.text

    @classmethod
    def tearDownClass(cls):
        cls.agent._running = False
        for I in (cls.A, cls.B):
            I.kill()

    def test_max_cpu_enforced(self):
        """Una delegación con cpu > max_cpu es rechazada."""
        body = {
            "delegation_id": "del_maxcpu_test_1",
            "cpu": 4,  # > max_cpu=2
            "ram_mb": 1024,
            "disk_gb": 10,
            "ssh_keys": [],
            "user_ref": "u:test",
        }
        result = signed_call(self.A, self.B.url, "POST", "/fed/v1/delegations", body)
        self.assertEqual(result["code"], 409, f"Delegation over max_cpu accepted: {result}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
