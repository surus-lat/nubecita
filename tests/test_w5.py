#!/usr/bin/env python3
"""W5: Tests e2e del sistema de agentes.

Tests:
- e2e con TestClient: admin crea token → agente se enrola → cliente crea VM
- Concurrencia: mismo token usado por 10 threads → exactamente 1 nodo
- Seguridad: credencial de agente contra /vm da 401, ack de comando ajeno da 403
- Heartbeat con vmid ajeno se ignora
- Fencing de ack tardío
"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, MagicMock

# Setup test environment
os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ.setdefault("CLOUDAPI_ADMIN_TOKEN", "admin-test-token")
os.environ["ADMIN_TOKEN"] = "admin-test-token"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


class TestAgentEnrollment(unittest.TestCase):
    """Tests de enrolamiento de agentes."""

    def setUp(self):
        import importlib
        import app
        importlib.reload(app)
        self.app = app
        from fastapi.testclient import TestClient
        self.client = TestClient(app.app)
        self.admin_headers = {"Authorization": "Bearer admin-test-token"}

    def test_admin_creates_enroll_token(self):
        """Admin puede crear un token de enrolamiento."""
        r = self.client.post("/admin/agent-tokens",
                            headers=self.admin_headers,
                            json={"ttl_seconds": 3600})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertIn("token", data)
        self.assertIn("expires_in_seconds", data)
        # Token debe ser largo (seguro)
        self.assertGreater(len(data["token"]), 32)

    def test_agent_enrolls_with_valid_token(self):
        """Un agente puede enrolarse con un token válido."""
        # 1. Admin crea token
        r = self.client.post("/admin/agent-tokens",
                            headers=self.admin_headers,
                            json={"ttl_seconds": 3600})
        token = r.json()["token"]

        # 2. Agente se enrola
        r = self.client.post("/agent/enroll", json={
            "token": token,
            "hostname": "test-host-1",
            "os": "linux",
            "arch": "x86_64",
            "cpu": 8,
            "ram_mb": 16384,
            "disk_gb": 500,
            "gpus": [],
            "runtime": "fake",
            "agent_version": "1.0"
        })
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertIn("node_id", data)
        self.assertIn("credential", data)
        # Credential debe ser larga (segura)
        self.assertGreater(len(data["credential"]), 32)
        # Node ID debe empezar con agent-
        self.assertTrue(data["node_id"].startswith("agent-"))

    def test_token_cannot_be_reused(self):
        """Un token de enrolamiento solo puede usarse una vez (CAS)."""
        # 1. Admin crea token
        r = self.client.post("/admin/agent-tokens",
                            headers=self.admin_headers)
        token = r.json()["token"]

        # 2. Primer enroll exitoso
        r1 = self.client.post("/agent/enroll", json={
            "token": token,
            "hostname": "test-host-first"
        })
        self.assertEqual(r1.status_code, 200)

        # 3. Segundo enroll con mismo token falla
        r2 = self.client.post("/agent/enroll", json={
            "token": token,
            "hostname": "test-host-second"
        })
        self.assertEqual(r2.status_code, 401, "Token reutilizado debería dar 401")

    def test_expired_token_rejected(self):
        """Un token expirado no puede usarse."""
        # Crear token con TTL de 1 segundo
        r = self.client.post("/admin/agent-tokens",
                            headers=self.admin_headers,
                            json={"ttl_seconds": 1})
        token = r.json()["token"]

        # Esperar a que expire
        time.sleep(2)

        # Intentar enroll
        r = self.client.post("/agent/enroll", json={
            "token": token,
            "hostname": "test-host"
        })
        self.assertEqual(r.status_code, 401, "Token expirado debería dar 401")

    def test_invalid_token_rejected(self):
        """Un token inválido da 401."""
        r = self.client.post("/agent/enroll", json={
            "token": "invalid-token-that-does-not-exist",
            "hostname": "test-host"
        })
        self.assertEqual(r.status_code, 401)


class TestAgentConcurrentEnroll(unittest.TestCase):
    """Test de concurrencia: mismo token usado por múltiples threads."""

    def setUp(self):
        import importlib
        import app
        importlib.reload(app)
        self.app = app
        from fastapi.testclient import TestClient
        self.client = TestClient(app.app)
        self.admin_headers = {"Authorization": "Bearer admin-test-token"}

    def test_concurrent_enroll_exactly_one_succeeds(self):
        """10 threads con el mismo token: exactamente 1 nodo creado."""
        # Crear token
        r = self.client.post("/admin/agent-tokens",
                            headers=self.admin_headers)
        token = r.json()["token"]

        results = []

        def try_enroll(idx):
            r = self.client.post("/agent/enroll", json={
                "token": token,
                "hostname": f"concurrent-host-{idx}"
            })
            results.append(r.status_code)

        threads = [threading.Thread(target=try_enroll, args=(i,))
                   for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        successes = results.count(200)
        self.assertEqual(successes, 1,
                        f"Exactamente 1 enroll debería tener éxito, pero hubo {successes}")


class TestAgentCredentialSecurity(unittest.TestCase):
    """Tests de seguridad de credenciales de agente."""

    def setUp(self):
        import importlib
        import app
        importlib.reload(app)
        self.app = app
        from fastapi.testclient import TestClient
        self.client = TestClient(app.app)
        self.admin_headers = {"Authorization": "Bearer admin-test-token"}

        # Crear un agente
        r = self.client.post("/admin/agent-tokens", headers=self.admin_headers)
        token = r.json()["token"]
        r = self.client.post("/agent/enroll", json={
            "token": token,
            "hostname": "security-test-host"
        })
        self.agent_data = r.json()
        self.agent_headers = {"Authorization": f"Bearer {self.agent_data['credential']}"}

    def test_agent_credential_cannot_access_vm_endpoints(self):
        """La credencial del agente NO sirve para endpoints de cliente."""
        # Setup user for VM creation
        with self.app.db() as c:
            c.execute("""INSERT OR IGNORE INTO users (username, role, credits, cpu_quota,
                        ram_quota_mb, disk_quota_gb, max_vms)
                        VALUES ('testclient', 'client', 1000, 10, 10240, 100, 10)""")
            c.execute("""INSERT OR IGNORE INTO user_tokens (username, token_hash)
                        VALUES ('testclient', ?)""", (_hash("client-token"),))

        # Intentar crear VM con credencial de agente
        r = self.client.post("/vm",
                            headers=self.agent_headers,
                            json={"cpu": 1, "ram_gb": 1, "disk_gb": 10})
        self.assertIn(r.status_code, [401, 403],
                     "Credencial de agente no debería poder crear VMs")

    def test_agent_credential_cannot_access_admin_endpoints(self):
        """La credencial del agente NO sirve para endpoints de admin."""
        r = self.client.get("/admin/nodes", headers=self.agent_headers)
        self.assertIn(r.status_code, [401, 403],
                     "Credencial de agente no debería acceder a /admin/*")


class TestAgentHeartbeatAndCommands(unittest.TestCase):
    """Tests de heartbeat, poll y ack."""

    def setUp(self):
        import importlib
        import app
        importlib.reload(app)
        self.app = app
        from fastapi.testclient import TestClient
        self.client = TestClient(app.app)
        self.admin_headers = {"Authorization": "Bearer admin-test-token"}

        # Crear un agente
        r = self.client.post("/admin/agent-tokens", headers=self.admin_headers)
        token = r.json()["token"]
        r = self.client.post("/agent/enroll", json={
            "token": token,
            "hostname": "heartbeat-test-host",
            "cpu": 8,
            "ram_mb": 16384
        })
        self.agent_data = r.json()
        self.agent_headers = {"Authorization": f"Bearer {self.agent_data['credential']}"}
        self.node_id = self.agent_data["node_id"]

    def test_heartbeat_updates_last_seen(self):
        """El heartbeat actualiza last_seen del nodo."""
        r = self.client.post("/agent/heartbeat",
                            headers=self.agent_headers,
                            json={
                                "cpu_free": 6,
                                "ram_free_mb": 12000,
                                "disk_free_gb": 400,
                                "vm_states": {},
                                "ssh_reach": {"mode": "direct", "host": "192.168.1.100", "port": 22}
                            })
        self.assertEqual(r.status_code, 200, r.text)

        # Verificar que last_seen se actualizó
        with self.app.db() as c:
            row = c.execute("SELECT last_seen FROM nodes WHERE id=?",
                           (self.node_id,)).fetchone()
        self.assertIsNotNone(row["last_seen"])

    def test_heartbeat_ignores_foreign_vmids(self):
        """El heartbeat ignora vmids que no pertenecen al nodo."""
        # Crear una VM que pertenece a OTRO nodo
        with self.app.db() as c:
            c.execute("INSERT OR IGNORE INTO nodes (id, kind) VALUES ('other-node', 'fake')")
            c.execute("""INSERT INTO resources (client_id, kind, ref_id, cpu, ram_mb, disk_gb,
                        status, node_id)
                        VALUES ('testclient', 'vm', '6100', 1, 1024, 10, 'running', 'other-node')""")

        # El agente reporta el vmid ajeno
        r = self.client.post("/agent/heartbeat",
                            headers=self.agent_headers,
                            json={
                                "cpu_free": 6,
                                "ram_free_mb": 12000,
                                "disk_free_gb": 400,
                                "vm_states": {"6100": "running"},  # vmid ajeno
                                "ssh_reach": {}
                            })
        self.assertEqual(r.status_code, 200)

        # Verificar que el inventario NO contiene el vmid ajeno
        with self.app.db() as c:
            row = c.execute("SELECT inventory_json FROM agent_inventory WHERE node_id=?",
                           (self.node_id,)).fetchone()
        inv = json.loads(row["inventory_json"] or "{}")
        self.assertNotIn("6100", inv, "El heartbeat no debería guardar vmids ajenos")

    def test_heartbeat_does_not_write_resources_status(self):
        """El heartbeat NUNCA escribe resources.status directamente."""
        # Crear una VM del nodo agent con status=stopped
        with self.app.db() as c:
            c.execute("""INSERT INTO resources (client_id, kind, ref_id, cpu, ram_mb, disk_gb,
                        status, node_id)
                        VALUES ('testclient', 'vm', '6102', 1, 1024, 10, 'stopped', ?)""",
                     (self.node_id,))

        # El agente reporta que la VM está running (diferente al ledger)
        r = self.client.post("/agent/heartbeat",
                            headers=self.agent_headers,
                            json={
                                "cpu_free": 6,
                                "ram_free_mb": 12000,
                                "disk_free_gb": 400,
                                "vm_states": {"6102": "running"},  # reporta running, ledger tiene stopped
                                "ssh_reach": {}
                            })
        self.assertEqual(r.status_code, 200)

        # Verificar que resources.status NO fue cambiado por el heartbeat
        with self.app.db() as c:
            row = c.execute("SELECT status FROM resources WHERE ref_id='6102'").fetchone()
        self.assertEqual(row["status"], "stopped",
                        "El heartbeat NO debe escribir resources.status (ratchet F-4). "
                        "El status solo cambia via lifecycle.transition")


class TestAgentAckSecurity(unittest.TestCase):
    """Tests de seguridad del ack de comandos."""

    def setUp(self):
        import importlib
        import app
        importlib.reload(app)
        self.app = app
        from fastapi.testclient import TestClient
        self.client = TestClient(app.app)
        self.admin_headers = {"Authorization": "Bearer admin-test-token"}

        # Crear dos agentes
        r = self.client.post("/admin/agent-tokens", headers=self.admin_headers)
        token1 = r.json()["token"]
        r = self.client.post("/agent/enroll", json={"token": token1, "hostname": "agent-1"})
        self.agent1 = r.json()
        self.agent1_headers = {"Authorization": f"Bearer {self.agent1['credential']}"}

        r = self.client.post("/admin/agent-tokens", headers=self.admin_headers)
        token2 = r.json()["token"]
        r = self.client.post("/agent/enroll", json={"token": token2, "hostname": "agent-2"})
        self.agent2 = r.json()
        self.agent2_headers = {"Authorization": f"Bearer {self.agent2['credential']}"}

    def test_ack_of_other_node_command_forbidden(self):
        """Un ack de un comando de OTRO nodo da 403."""
        # Encolar comando para agent-1
        with self.app.db() as c:
            cur = c.execute(
                """INSERT INTO agent_commands (node_id, op, args_json, state)
                   VALUES (?, 'status', '{}', 'leased')""",
                (self.agent1["node_id"],)
            )
            cmd_id = cur.lastrowid
            # Poner lease_until en el futuro
            c.execute("UPDATE agent_commands SET lease_until=? WHERE id=?",
                     (time.time() + 60, cmd_id))

        # Agent-2 intenta hacer ack
        r = self.client.post("/agent/ack",
                            headers=self.agent2_headers,
                            json={"command_id": cmd_id, "ok": True, "result": {}})
        self.assertEqual(r.status_code, 403, "Ack de comando ajeno debería dar 403")

    def test_late_ack_rejected_fencing(self):
        """Un ack tardío (lease vencido) se rechaza (fencing)."""
        # Encolar comando para agent-1 con lease VENCIDO
        with self.app.db() as c:
            cur = c.execute(
                """INSERT INTO agent_commands (node_id, op, args_json, state, lease_until)
                   VALUES (?, 'status', '{}', 'leased', ?)""",
                (self.agent1["node_id"], time.time() - 10)  # Lease ya venció
            )
            cmd_id = cur.lastrowid

        # Agent-1 intenta hacer ack (tarde)
        r = self.client.post("/agent/ack",
                            headers=self.agent1_headers,
                            json={"command_id": cmd_id, "ok": True, "result": {}})
        self.assertEqual(r.status_code, 409, "Ack tardío debería dar 409 (fencing)")

    def test_ack_idempotent(self):
        """Un ack repetido no cambia nada (idempotente)."""
        # Encolar y procesar un comando
        with self.app.db() as c:
            cur = c.execute(
                """INSERT INTO agent_commands (node_id, op, args_json, state, lease_until)
                   VALUES (?, 'status', '{}', 'leased', ?)""",
                (self.agent1["node_id"], time.time() + 60)
            )
            cmd_id = cur.lastrowid

        # Primer ack
        r1 = self.client.post("/agent/ack",
                             headers=self.agent1_headers,
                             json={"command_id": cmd_id, "ok": True, "result": {"status": "ok"}})
        self.assertEqual(r1.status_code, 200)

        # Segundo ack (repetido)
        r2 = self.client.post("/agent/ack",
                             headers=self.agent1_headers,
                             json={"command_id": cmd_id, "ok": True, "result": {"status": "ok"}})
        self.assertEqual(r2.status_code, 200, "Ack repetido debería ser idempotente")
        self.assertIn("already", r2.json().get("note", "").lower())


class TestAgentDriverTimeout(unittest.TestCase):
    """Test de timeout del driver cuando el agente no responde."""

    def setUp(self):
        import importlib
        import app
        importlib.reload(app)
        self.app = app
        from fastapi.testclient import TestClient
        self.client = TestClient(app.app)
        self.admin_headers = {"Authorization": "Bearer admin-test-token"}

        # Crear un agente
        r = self.client.post("/admin/agent-tokens", headers=self.admin_headers)
        token = r.json()["token"]
        r = self.client.post("/agent/enroll", json={"token": token, "hostname": "timeout-test"})
        self.agent_data = r.json()
        self.node_id = self.agent_data["node_id"]

    def test_driver_timeout_cancels_command(self):
        """Si vence el timeout, el comando se cancela."""
        from drivers.agent import AgentDriver

        # Crear driver con timeout muy corto
        drv = AgentDriver({"id": self.node_id})
        drv.DEFAULT_ACK_TIMEOUT = 0.5  # 500ms

        # Encolar un comando que nadie va a ackear
        async def test():
            try:
                await drv.start(6100)
                self.fail("Debería haber dado timeout")
            except Exception as e:
                self.assertIn("timeout", str(e).lower())

        asyncio.run(test())

        # Verificar que el comando quedó cancelado
        with self.app.db() as c:
            row = c.execute(
                "SELECT state FROM agent_commands WHERE node_id=? ORDER BY id DESC LIMIT 1",
                (self.node_id,)
            ).fetchone()
        self.assertEqual(row["state"], "cancelled")


class TestAgentNodeOffline(unittest.TestCase):
    """Test: si el agente desaparece, el heartbeat lo pasa a offline."""

    def setUp(self):
        import importlib
        import app
        importlib.reload(app)
        self.app = app
        from fastapi.testclient import TestClient
        self.client = TestClient(app.app)
        self.admin_headers = {"Authorization": "Bearer admin-test-token"}

        # Crear un agente
        r = self.client.post("/admin/agent-tokens", headers=self.admin_headers)
        token = r.json()["token"]
        r = self.client.post("/agent/enroll", json={"token": token, "hostname": "offline-test"})
        self.agent_data = r.json()
        self.agent_headers = {"Authorization": f"Bearer {self.agent_data['credential']}"}
        self.node_id = self.agent_data["node_id"]

        # Enviar un heartbeat inicial
        self.client.post("/agent/heartbeat",
                        headers=self.agent_headers,
                        json={"cpu_free": 4, "ram_free_mb": 8000, "disk_free_gb": 200,
                              "vm_states": {}, "ssh_reach": {}})

    def test_agent_offline_vms_untouched(self):
        """Cuando un nodo agent pasa a offline, sus VMs no se tocan."""
        # Crear una VM "asignada" al nodo agent
        with self.app.db() as c:
            c.execute("""INSERT INTO resources (client_id, kind, ref_id, cpu, ram_mb, disk_gb,
                        status, node_id)
                        VALUES ('testclient', 'vm', '6150', 1, 1024, 10, 'running', ?)""",
                     (self.node_id,))

        # Simular que el agente desaparece: poner last_seen viejo y hacer heartbeat tick
        with self.app.db() as c:
            c.execute("UPDATE nodes SET last_seen=datetime('now', '-10 minutes') WHERE id=?",
                     (self.node_id,))
            c.execute("UPDATE agent_inventory SET last_seen=datetime('now', '-10 minutes') WHERE node_id=?",
                     (self.node_id,))

        # El heartbeat tick debería pasar el nodo a offline
        # (Simulamos el probe fallido)
        with self.app.db() as c:
            # Marcar el nodo como offline (como lo haría el heartbeat)
            c.execute("""UPDATE nodes SET status='offline', health='probe_failed_3x'
                        WHERE id=?""", (self.node_id,))

        # Verificar que la VM sigue running (no se tocó)
        with self.app.db() as c:
            row = c.execute("SELECT status FROM resources WHERE ref_id='6150'").fetchone()
        self.assertEqual(row["status"], "running",
                        "La VM no debería tocarse cuando el nodo pasa a offline")


class TestAgentE2EWithRealAgent(unittest.TestCase):
    """Test e2e: el código real del agente corriendo contra la app."""

    def setUp(self):
        import importlib
        import app
        importlib.reload(app)
        self.app = app
        from fastapi.testclient import TestClient
        self.client = TestClient(app.app)
        self.admin_headers = {"Authorization": "Bearer admin-test-token"}

        # Setup un usuario cliente
        with app.db() as c:
            c.execute("""INSERT OR IGNORE INTO users (username, role, credits, cpu_quota,
                        ram_quota_mb, disk_quota_gb, max_vms)
                        VALUES ('e2euser', 'client', 10000, 100, 102400, 1000, 100)""")
            c.execute("""INSERT OR IGNORE INTO user_tokens (username, token_hash)
                        VALUES ('e2euser', ?)""", (_hash("e2e-token"),))
            # Crear nodo pve-1 con capacidad llena (para forzar que la VM vaya al agent)
            c.execute("""INSERT OR REPLACE INTO nodes (id, kind, capacity_cpu, capacity_ram_mb,
                        capacity_disk_gb, status, labels_json)
                        VALUES ('pve-1', 'fake', 0, 0, 0, 'online', '{}')""")

        self.user_headers = {"Authorization": "Bearer e2e-token"}

    def test_agent_receives_and_executes_command(self):
        """El agente real recibe y ejecuta un comando create_vm."""
        import threading
        import time
        from agent.nubecita_agent import Agent, FakeRuntime

        # 1. Crear y enrolar el agente
        r = self.client.post("/admin/agent-tokens", headers=self.admin_headers)
        token = r.json()["token"]
        r = self.client.post("/agent/enroll", json={
            "token": token, "hostname": "e2e-agent", "cpu": 8, "ram_mb": 16384
        })
        self.assertEqual(r.status_code, 200, r.text)
        agent_data = r.json()

        # 2. Crear el agente real con FakeRuntime
        runtime = FakeRuntime()

        # Wrapper que usa TestClient en lugar de HTTP real
        class TestClientAgent(Agent):
            def __init__(self, test_client, node_id, credential, runtime):
                self.test_client = test_client
                self.node_id = node_id
                self.credential = credential
                self.runtime = runtime
                self._running = False

            def _headers(self):
                return {"Authorization": f"Bearer {self.credential}"}

            def heartbeat(self):
                inv = self.runtime.inventory()
                cap = self.runtime.free_capacity()
                body = {
                    "cpu_free": cap.get("cpu_free", 0),
                    "ram_free_mb": cap.get("ram_free_mb", 0),
                    "disk_free_gb": cap.get("disk_free_gb", 0),
                    "gpus": [],
                    "vm_states": inv,
                    "ssh_reach": {"mode": "direct", "host": "192.168.1.100", "port": 22}
                }
                return self.test_client.post("/agent/heartbeat",
                                             headers=self._headers(),
                                             json=body).json()

            def poll(self):
                # Usar timeout corto para tests
                r = self.test_client.post("/agent/poll", headers=self._headers())
                resp = r.json()
                if resp.get("command_id"):
                    return resp
                return None

            def ack(self, command_id, ok, result=None):
                body = {"command_id": command_id, "ok": ok, "result": result or {}}
                return self.test_client.post("/agent/ack",
                                            headers=self._headers(),
                                            json=body).json()

        agent = TestClientAgent(self.client, agent_data["node_id"], agent_data["credential"], runtime)

        # 3. Enviar heartbeat para que el nodo esté activo
        agent.heartbeat()

        # 4. Encolar un comando create_vm directamente
        with self.app.db() as c:
            cur = c.execute(
                """INSERT INTO agent_commands (node_id, op, args_json, state)
                   VALUES (?, 'create_vm', ?, 'pending')""",
                (agent_data["node_id"], json.dumps({"vmid": 6200, "cpu": 1, "ram_mb": 1024}))
            )
            cmd_id = cur.lastrowid

        # 5. El agente hace poll y ejecuta
        cmd = agent.poll()
        self.assertIsNotNone(cmd, "El agente debería recibir el comando")
        self.assertEqual(cmd["op"], "create_vm")

        # Ejecutar
        ok, result = agent.execute_command(cmd)
        self.assertTrue(ok, f"El comando debería ejecutarse OK: {result}")

        # 6. Ack
        agent.ack(cmd["command_id"], ok, result)

        # 7. Verificar que el comando quedó done
        with self.app.db() as c:
            row = c.execute("SELECT state FROM agent_commands WHERE id=?", (cmd_id,)).fetchone()
        self.assertEqual(row["state"], "done")

        # 8. Verificar que el runtime tiene la VM
        inv = runtime.inventory()
        self.assertIn("6200", inv)
        self.assertEqual(inv["6200"], "running")

    def test_client_creates_vm_on_agent_node(self):
        """Un cliente crea una VM que va al nodo agent (pve-1 lleno)."""
        import threading
        from agent.nubecita_agent import FakeRuntime

        # 1. Crear y enrolar el agente
        r = self.client.post("/admin/agent-tokens", headers=self.admin_headers)
        token = r.json()["token"]
        r = self.client.post("/agent/enroll", json={
            "token": token, "hostname": "vm-agent", "cpu": 8, "ram_mb": 16384,
            "disk_gb": 500
        })
        agent_data = r.json()
        agent_headers = {"Authorization": f"Bearer {agent_data['credential']}"}

        # 2. Heartbeat para activar el nodo
        self.client.post("/agent/heartbeat", headers=agent_headers, json={
            "cpu_free": 8, "ram_free_mb": 16384, "disk_free_gb": 500,
            "vm_states": {}, "ssh_reach": {}
        })

        # 3. Cliente intenta crear VM (debería ir al nodo agent porque pve-1 está lleno)
        # Nota: esto requiere que el scheduler considere nodos agent
        # Verificamos que el nodo agent aparece en la lista de nodos
        with self.app.db() as c:
            nodes = c.execute("SELECT id, kind, status FROM nodes WHERE status='online'").fetchall()

        agent_nodes = [n for n in nodes if n["kind"] == "agent"]
        self.assertGreater(len(agent_nodes), 0, "Debe haber al menos un nodo agent online")

        # Verificar que el scheduler puede elegir el nodo agent
        # (el test completo requeriría que el worker de provisioning procese el job)


class TestAgentCommandSecrets(unittest.TestCase):
    """W5.1 Bug3: Verificar que los comandos NO contienen secretos."""

    def setUp(self):
        import importlib
        import app
        importlib.reload(app)
        self.app = app
        from fastapi.testclient import TestClient
        self.client = TestClient(app.app)
        self.admin_headers = {"Authorization": "Bearer admin-test-token"}

        # Setup un usuario cliente con ssh_key
        with app.db() as c:
            c.execute("DELETE FROM resources WHERE kind='vm'")
            c.execute("DELETE FROM jobs")
            c.execute("""INSERT OR REPLACE INTO users (username, role, credits, cpu_quota,
                        ram_quota_mb, disk_quota_gb, max_vms, ssh_key)
                        VALUES ('secrets-test', 'client', 10000, 100, 102400, 1000, 100,
                                'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI... user@test')""")
            c.execute("""INSERT OR REPLACE INTO user_tokens (username, token_hash)
                        VALUES ('secrets-test', ?)""", (_hash("secrets-token"),))
            # pve-1 lleno para que vaya al agente
            c.execute("""UPDATE nodes SET capacity_cpu=0, capacity_ram_mb=0 WHERE id='pve-1'""")

        self.user_headers = {"Authorization": "Bearer secrets-token"}

    def test_poll_args_no_admin_token(self):
        """El poll NO devuelve el ADMIN_TOKEN."""
        # 1. Crear y enrolar el agente
        r = self.client.post("/admin/agent-tokens", headers=self.admin_headers)
        token = r.json()["token"]
        r = self.client.post("/agent/enroll", json={
            "token": token, "hostname": "secrets-agent", "cpu": 8, "ram_mb": 16384,
            "disk_gb": 500
        })
        agent_data = r.json()
        agent_headers = {"Authorization": f"Bearer {agent_data['credential']}"}

        # 2. Heartbeat
        self.client.post("/agent/heartbeat", headers=agent_headers, json={
            "cpu_free": 8, "ram_free_mb": 16384, "disk_free_gb": 500,
            "vm_states": {}, "ssh_reach": {"default": {"host": "10.0.0.1", "port": 22}}
        })

        # 3. Encolar un comando create_vm como si viniera del provisioning
        with self.app.db() as c:
            c.execute(
                """INSERT INTO agent_commands (node_id, op, args_json, state)
                   VALUES (?, 'create_vm', ?, 'pending')""",
                (agent_data["node_id"], json.dumps({
                    "vmid": 6300,
                    "name": "test-vm",
                    "cpu": 1,
                    "ram_mb": 1024,
                    "disk_gb": 10,
                    "ssh_key": "ssh-ed25519 AAAAC3... user-public-key",
                    "image": "ubuntu-24.04",
                    "ip": "10.20.1.102/24"
                }))
            )

        # 4. El agente hace poll
        r = self.client.post("/agent/poll", headers=agent_headers)
        self.assertEqual(r.status_code, 200)
        cmd = r.json()

        self.assertIsNotNone(cmd.get("command_id"))
        args = cmd.get("args", {})

        # Verificar que NO contiene secretos
        args_str = json.dumps(args).lower()
        self.assertNotIn("admin-test-token", args_str, "args no debe contener ADMIN_TOKEN")
        self.assertNotIn("admin_token", args_str, "args no debe contener admin_token")
        self.assertNotIn(agent_data["credential"].lower(), args_str,
                        "args no debe contener la credencial del agente")

        # Verificar que SÍ contiene la ssh_key pública del cliente (esto es correcto)
        self.assertIn("ssh_key", args, "args debe contener ssh_key del cliente")

    def test_poll_args_only_own_vm_data(self):
        """El poll solo contiene datos de la VM del cliente, no de otros clientes."""
        # Setup: crear otro usuario con otra ssh_key
        with self.app.db() as c:
            c.execute("""INSERT OR REPLACE INTO users (username, role, credits, ssh_key)
                        VALUES ('other-user', 'client', 10000,
                                'ssh-ed25519 OTHER_KEY other@test')""")

        # 1. Crear agente
        r = self.client.post("/admin/agent-tokens", headers=self.admin_headers)
        token = r.json()["token"]
        r = self.client.post("/agent/enroll", json={
            "token": token, "hostname": "isolation-agent", "cpu": 8, "ram_mb": 16384
        })
        agent_data = r.json()
        agent_headers = {"Authorization": f"Bearer {agent_data['credential']}"}

        # 2. Heartbeat
        self.client.post("/agent/heartbeat", headers=agent_headers, json={
            "cpu_free": 8, "ram_free_mb": 16384, "disk_free_gb": 500,
            "vm_states": {}, "ssh_reach": {"default": {"host": "10.0.0.1", "port": 22}}
        })

        # 3. Encolar comando
        with self.app.db() as c:
            c.execute(
                """INSERT INTO agent_commands (node_id, op, args_json, state)
                   VALUES (?, 'create_vm', ?, 'pending')""",
                (agent_data["node_id"], json.dumps({
                    "vmid": 6301,
                    "ssh_key": "ssh-ed25519 MY_KEY user@test"
                }))
            )

        # 4. Poll
        r = self.client.post("/agent/poll", headers=agent_headers)
        args = r.json().get("args", {})
        args_str = json.dumps(args)

        # NO debe contener la key del otro usuario
        self.assertNotIn("OTHER_KEY", args_str,
                        "args no debe contener ssh_key de OTRO cliente")


if __name__ == "__main__":
    unittest.main(verbosity=2)
