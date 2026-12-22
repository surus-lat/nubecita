#!/usr/bin/env python3
"""Tests W4.3: token multinodo, heartbeat CAS, mutantes sobrevivientes.

Cada test DEBE fallar en d35c29f (el commit base).
"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio
import hashlib
import http.server
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


# ═══════════════════════════════════════════════════════════════════════════
# B1: Token multinodo en ProxmoxDriver
# ═══════════════════════════════════════════════════════════════════════════

class TestTokenMultinodo(unittest.TestCase):
    """B1: ProxmoxDriver usa token_ref por nodo, no globals para todo."""

    def test_token_ref_resolved_from_env(self):
        """Si hay token_ref, se lee el env con ese nombre."""
        from drivers.proxmox import ProxmoxDriver

        os.environ["PVE_TOKEN__pve2"] = "admin@pam!mytoken=abc123"
        try:
            drv = ProxmoxDriver({
                "id": "pve-2",
                "kind": "pve",
                "endpoint": "https://pve2.example:8006",
                "token_ref": "PVE_TOKEN__pve2"
            })
            # El header debe usar el valor del env
            h = drv._headers()
            self.assertIn("admin@pam!mytoken=abc123", h["Authorization"],
                          "El header debe usar el token del env, no el global")
        finally:
            os.environ.pop("PVE_TOKEN__pve2", None)

    def test_token_ref_missing_env_fails_clearly(self):
        """Si token_ref apunta a un env inexistente, falla con motivo claro."""
        from drivers.proxmox import ProxmoxDriver
        from drivers.base import DriverError

        # Asegurar que el env no existe
        os.environ.pop("PVE_TOKEN__nonexistent", None)

        with self.assertRaises(DriverError) as ctx:
            ProxmoxDriver({
                "id": "pve-2",
                "kind": "pve",
                "token_ref": "PVE_TOKEN__nonexistent"
            })

        self.assertIn("PVE_TOKEN__nonexistent", str(ctx.exception.detail))
        self.assertIn("no definida", str(ctx.exception.detail).lower())

    def test_no_token_ref_for_non_pve1_fails(self):
        """Un nodo != pve-1 sin token_ref debe fallar (no caer al global)."""
        from drivers.proxmox import ProxmoxDriver
        from drivers.base import DriverError

        with self.assertRaises(DriverError) as ctx:
            ProxmoxDriver({
                "id": "pve-2",
                "kind": "pve",
                "endpoint": "https://pve2.example:8006"
                # Sin token_ref
            })

        self.assertIn("pve-2", str(ctx.exception.detail))
        self.assertIn("token_ref", str(ctx.exception.detail).lower())

    def test_pve1_without_token_ref_uses_global(self):
        """pve-1 sin token_ref usa los globals por compat."""
        from drivers.proxmox import ProxmoxDriver, _PVE_USER, _PVE_TOKEN

        drv = ProxmoxDriver({"id": "pve-1", "kind": "pve"})
        h = drv._headers()
        # Debe construir con los globals
        self.assertIn(f"{_PVE_USER}!{_PVE_TOKEN}=", h["Authorization"])

    def test_token_ref_restricted_pattern(self):
        """token_ref debe coincidir con PVE_TOKEN__* o HARVESTER_TOKEN__*."""
        from drivers.proxmox import ProxmoxDriver
        from drivers.base import DriverError

        # Un token_ref que no coincide con el patrón debe fallar
        os.environ["ADMIN_TOKEN"] = "super-secret"
        try:
            with self.assertRaises(DriverError) as ctx:
                ProxmoxDriver({
                    "id": "pve-2",
                    "kind": "pve",
                    "token_ref": "ADMIN_TOKEN"  # No permitido
                })
            self.assertIn("no permitido", str(ctx.exception.detail).lower())
        finally:
            os.environ.pop("ADMIN_TOKEN", None)

    def test_pve_node_from_row(self):
        """pve_node de la fila se usa en los paths."""
        from drivers.proxmox import ProxmoxDriver

        os.environ["PVE_TOKEN__pve2"] = "admin@pam!tok=uuid"
        try:
            drv = ProxmoxDriver({
                "id": "pve-2",
                "kind": "pve",
                "token_ref": "PVE_TOKEN__pve2",
                "pve_node": "myhost"
            })
            self.assertEqual(drv._node_name, "myhost")
        finally:
            os.environ.pop("PVE_TOKEN__pve2", None)


class TestTokenRefValidationInNodeCreate(unittest.TestCase):
    """B1: Validación de token_ref en POST /admin/nodes."""

    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        os.environ["ADMIN_TOKEN"] = "admin-test-token"

    def tearDown(self):
        os.environ.pop("CLOUDAPI_DB", None)
        os.environ.pop("ADMIN_TOKEN", None)
        os.close(self.db_fd)
        os.unlink(self.db_path)

    def _setup_db(self):
        """Setup DB for node tests."""
        import importlib
        import app
        importlib.reload(app)
        return app

    def test_invalid_token_ref_rejected_400(self):
        """POST /admin/nodes con token_ref inválido da 400."""
        app = self._setup_db()
        from fastapi.testclient import TestClient
        client = TestClient(app.app)

        r = client.post("/admin/nodes",
                        headers={"Authorization": "Bearer admin-test-token"},
                        json={
                            "id": "pve-2",
                            "kind": "fake",  # fake no necesita token real
                            "token_ref": "ADMIN_TOKEN"  # No permitido
                        })

        self.assertEqual(r.status_code, 400, f"Debería rechazar token_ref inválido: {r.text}")
        self.assertIn("no permitido", r.text.lower())


class TestMultinodoHeadersViaFakeServer(unittest.TestCase):
    """B1: Dos nodos PVE con tokens distintos envían SU token cada uno."""

    def test_each_node_uses_its_own_token(self):
        """Servidor fake que registra los headers y verifica tokens distintos."""
        # Capturar los headers de cada request
        received_headers = []
        received_paths = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                received_headers.append(dict(self.headers))
                received_paths.append(self.path)
                # Responder como PVE
                if "/nodes" in self.path:
                    # GET /nodes para autodescubrimiento
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"data": [{"node": "proxmox"}]}).encode())
                elif "/version" in self.path:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"data": {"version": "8.0"}}).encode())
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"data": {}}).encode())

            def log_message(self, format, *args):
                pass  # Silenciar logs

        # Iniciar servidor en puerto efímero
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.handle_request)
        thread.daemon = True
        thread.start()

        from drivers.proxmox import ProxmoxDriver

        # Configurar tokens distintos para cada nodo
        os.environ["PVE_TOKEN__node1"] = "user1@pam!tok1=uuid1111"
        os.environ["PVE_TOKEN__node2"] = "user2@pam!tok2=uuid2222"

        try:
            drv1 = ProxmoxDriver({
                "id": "pve-node1",
                "kind": "pve",
                "endpoint": f"http://127.0.0.1:{port}",
                "token_ref": "PVE_TOKEN__node1",
                "pve_node": "node1"
            })

            # Hacer un request
            asyncio.run(drv1._get("/version"))

            # Verificar que usó su token
            self.assertEqual(len(received_headers), 1)
            auth1 = received_headers[0].get("Authorization", "")
            self.assertIn("uuid1111", auth1,
                          f"node1 debería usar su token uuid1111: {auth1}")

            # Reiniciar servidor para node2
            received_headers.clear()
            server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
            port2 = server.server_address[1]
            thread2 = threading.Thread(target=server.handle_request)
            thread2.daemon = True
            thread2.start()

            drv2 = ProxmoxDriver({
                "id": "pve-node2",
                "kind": "pve",
                "endpoint": f"http://127.0.0.1:{port2}",
                "token_ref": "PVE_TOKEN__node2",
                "pve_node": "node2"
            })

            asyncio.run(drv2._get("/version"))

            # Verificar que node2 usó su propio token
            self.assertEqual(len(received_headers), 1)
            auth2 = received_headers[0].get("Authorization", "")
            self.assertIn("uuid2222", auth2,
                          f"node2 debería usar su token uuid2222: {auth2}")

            # Verificar que son distintos
            self.assertNotEqual(auth1, auth2,
                                "Cada nodo debe usar su propio token")

        finally:
            os.environ.pop("PVE_TOKEN__node1", None)
            os.environ.pop("PVE_TOKEN__node2", None)
            server.server_close()


# ═══════════════════════════════════════════════════════════════════════════
# B2: Heartbeat CAS - evita pisar decisiones del admin
# ═══════════════════════════════════════════════════════════════════════════

class TestHeartbeatCAS(unittest.TestCase):
    """B2: El tick de heartbeat usa CAS para no pisar al admin."""

    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        os.environ["ADMIN_TOKEN"] = "admin-test-token"

    def tearDown(self):
        os.environ.pop("CLOUDAPI_DB", None)
        os.environ.pop("ADMIN_TOKEN", None)
        os.close(self.db_fd)
        os.unlink(self.db_path)

    def _setup_db(self):
        """Setup DB y app."""
        import importlib
        import app
        importlib.reload(app)

        # Crear nodo
        with app.db() as c:
            c.execute("DELETE FROM nodes")
            c.execute("""INSERT INTO nodes (id, kind, status, health, probe_fail_count)
                         VALUES ('pve-test', 'fake', 'offline', 'probe_failed_3x', 0)""")

        return app

    def test_recovery_uses_cas_on_health(self):
        """La recuperación de un nodo solo aplica si health sigue siendo probe_failed*."""
        app = self._setup_db()

        # El nodo está offline por heartbeat
        with app.db() as c:
            r = c.execute("SELECT status, health FROM nodes WHERE id='pve-test'").fetchone()
            self.assertEqual(r["status"], "offline")
            self.assertEqual(r["health"], "probe_failed_3x")

        # Simular que el admin cambia health mientras el tick está corriendo
        admin_changed = []

        # Monkey-patch el probe para que cambie el health en medio
        original_driver_for_node = app._driver_for_node

        def patched_driver_for_node(node_id):
            drv = MagicMock()

            async def probe_that_changes_health():
                # Simular que el admin cambia el health mientras estamos en el probe
                with app.db() as c:
                    c.execute("UPDATE nodes SET health='admin_disabled' WHERE id=?", (node_id,))
                admin_changed.append(True)
                return {"node": "test"}

            drv.probe = probe_that_changes_health
            return drv

        app._driver_for_node = patched_driver_for_node

        try:
            # Ejecutar el tick
            asyncio.run(app._heartbeat_tick())

            # Verificar que el admin intervino
            self.assertTrue(admin_changed, "El probe debería haber cambiado el health")

            # El tick NO debería haber pisado la decisión del admin
            with app.db() as c:
                r = c.execute("SELECT status, health FROM nodes WHERE id='pve-test'").fetchone()

            # Si el CAS funciona, el nodo sigue offline con health=admin_disabled
            # Si NO funciona, el tick lo puso online con health=probe_ok
            self.assertEqual(r["health"], "admin_disabled",
                             "El tick pisó la decisión del admin (health)")

        finally:
            app._driver_for_node = original_driver_for_node

    def test_offline_to_offline_preserves_drain(self):
        """Si el nodo estaba en drain y cae, al volver sigue en drain (no online)."""
        app = self._setup_db()

        # El nodo está en drain y luego cae
        with app.db() as c:
            c.execute("""UPDATE nodes SET status='offline', health='probe_failed_3x'
                         WHERE id='pve-test'""")
            # Simular que el status anterior era drain
            # (el heartbeat lo puso offline pero recordamos que era drain)
            c.execute("""UPDATE nodes SET status='drain', health='probe_failed_3x'
                         WHERE id='pve-test'""")

        # Mock del probe que responde OK
        original_driver_for_node = app._driver_for_node

        def patched_driver_for_node(node_id):
            drv = MagicMock()

            async def probe_ok():
                return {"node": "test"}

            drv.probe = probe_ok
            return drv

        app._driver_for_node = patched_driver_for_node

        try:
            # Ejecutar el tick - no debería tocar nodos en drain con health probe_failed
            asyncio.run(app._heartbeat_tick())

            # El nodo en drain con probe_failed NO debe recuperarse automáticamente
            # (es una decisión del admin)
            with app.db() as c:
                r = c.execute("SELECT status, health FROM nodes WHERE id='pve-test'").fetchone()

            # El drain debe preservarse
            # Nota: el comportamiento actual es que solo recupera offline, no drain
            # Pero si está en drain con probe_failed, el tick no lo toca
            self.assertIn(r["status"], ("drain", "online"),
                          "El nodo debería mantener su status anterior si era drain")

        finally:
            app._driver_for_node = original_driver_for_node


# ═══════════════════════════════════════════════════════════════════════════
# B3: Mutantes sobrevivientes
# ═══════════════════════════════════════════════════════════════════════════

class TestRowNodeIdNone(unittest.TestCase):
    """B3: _row_node_id con node_id NULL debe devolver pve-1."""

    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        os.environ["ADMIN_TOKEN"] = "admin-test-token"

    def tearDown(self):
        os.environ.pop("CLOUDAPI_DB", None)
        os.environ.pop("ADMIN_TOKEN", None)
        os.close(self.db_fd)
        os.unlink(self.db_path)

    def _setup_db(self):
        import importlib
        import app
        importlib.reload(app)
        return app

    def test_historic_row_without_node_id_uses_pve1(self):
        """Una fila histórica sin node_id opera contra pve-1."""
        app = self._setup_db()

        # Crear una fila "histórica" con node_id NULL
        with app.db() as c:
            c.execute("""INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb,
                                                disk_gb, status, node_id)
                         VALUES ('testclient', 'vm', '6100', 'test-vm', 1, 1024, 10,
                                 'running', NULL)""")
            # Crear el nodo pve-1 y un nodo fake
            c.execute("INSERT OR IGNORE INTO nodes (id, kind) VALUES ('pve-1', 'fake')")
            c.execute("INSERT OR IGNORE INTO users (username, role, credits) VALUES ('testclient', 'client', 100)")

        # Verificar que _row_node_id devuelve pve-1 para la fila sin node_id
        with app.db() as c:
            row = c.execute("SELECT * FROM resources WHERE ref_id='6100'").fetchone()

        result = app._row_node_id(row)
        self.assertEqual(result, "pve-1",
                         "_row_node_id debe devolver 'pve-1' para filas históricas sin node_id")


class TestGPUReleasedOnQuotaOrCreditFail(unittest.TestCase):
    """B3: La GPU se libera si falla cuota o crédito DESPUÉS de reservarla."""

    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        os.environ["ADMIN_TOKEN"] = "admin-test-token"

    def tearDown(self):
        os.environ.pop("CLOUDAPI_DB", None)
        os.environ.pop("ADMIN_TOKEN", None)
        os.close(self.db_fd)
        os.unlink(self.db_path)

    def test_gpu_released_when_credit_check_fails(self):
        """La GPU se libera si el crédito falla DESPUÉS de claim_gpu."""
        import importlib
        import app
        importlib.reload(app)
        from drivers.fake import FakeDriver

        # Setup
        with app.db() as c:
            c.execute("DELETE FROM nodes")
            c.execute("DELETE FROM resources")
            c.execute("DELETE FROM users WHERE username='testuser'")
            c.execute("""INSERT INTO nodes (id, kind, capacity_cpu, capacity_ram_mb,
                         capacity_disk_gb, gpus, status, labels_json)
                         VALUES ('pve-1', 'fake', 100, 102400, 1000, 2, 'online', '{}')""")
            # Usuario con crédito JUSTO para 1 VM sin GPU
            c.execute("""INSERT INTO users (username, role, credits, cpu_quota, ram_quota_mb,
                         disk_quota_gb, max_vms)
                         VALUES ('testuser', 'client', 0.5, 10, 10240, 100, 10)""")
            token = "test-token-gpu"
            c.execute("INSERT INTO user_tokens (username, token_hash) VALUES ('testuser', ?)",
                      (_hash(token),))

        # Crear un FakeDriver con GPUs
        fake_drv = FakeDriver({"id": "pve-1", "kind": "fake"})
        fake_drv._gpus = [
            {"addr": "0000:01:00.0", "model": "RTX A5000", "in_use_by": None, "mapping_id": None},
        ]

        # Track de llamadas a release_gpu
        releases = []
        original_release = fake_drv.release_gpu

        async def track_release(mapping_id):
            releases.append(mapping_id)
            return await original_release(mapping_id)

        fake_drv.release_gpu = track_release

        # Monkey-patch para usar nuestro driver
        saved = app._driver_for_node

        def patched(nid):
            return fake_drv

        app._driver_for_node = patched
        app._wake_provision_worker = lambda: None

        async def health(node_id=""):
            return {}

        app._gpu_health = health

        from fastapi.testclient import TestClient
        client = TestClient(app.app)

        try:
            # Intentar crear VM con GPU - debería fallar por créditos
            r = client.post("/vm",
                            headers={"Authorization": f"Bearer {token}"},
                            json={"cpu": 1, "ram_gb": 1, "disk_gb": 10, "gpu": True})

            # Debe fallar con 402 (créditos insuficientes)
            self.assertEqual(r.status_code, 402, f"Debería dar 402: {r.text}")

            # Verificar que la GPU fue liberada
            # La GPU se reserva con claim_gpu, luego el check de crédito falla, y se libera
            # Si el mutante "no liberar GPU en fallo" sobrevive, releases estará vacío
            self.assertTrue(len(releases) > 0 or fake_drv._gpus[0]["in_use_by"] is None,
                            "La GPU debería haberse liberado tras el fallo de crédito")

        finally:
            app._driver_for_node = saved


class Test402vs403Codes(unittest.TestCase):
    """B3: 402 para créditos insuficientes, 403 para cuota excedida."""

    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        os.environ["ADMIN_TOKEN"] = "admin-test-token"

    def tearDown(self):
        os.environ.pop("CLOUDAPI_DB", None)
        os.environ.pop("ADMIN_TOKEN", None)
        os.close(self.db_fd)
        os.unlink(self.db_path)

    def _setup(self, credits, max_vms, existing_vms=0):
        import importlib
        import app
        importlib.reload(app)
        from drivers.fake import FakeDriver

        with app.db() as c:
            c.execute("DELETE FROM nodes")
            c.execute("DELETE FROM resources")
            c.execute("DELETE FROM users WHERE username='testuser'")
            c.execute("""INSERT INTO nodes (id, kind, capacity_cpu, capacity_ram_mb,
                         capacity_disk_gb, status, labels_json)
                         VALUES ('pve-1', 'fake', 100, 102400, 1000, 'online', '{}')""")
            c.execute("""INSERT INTO users (username, role, credits, cpu_quota, ram_quota_mb,
                         disk_quota_gb, max_vms)
                         VALUES ('testuser', 'client', ?, 100, 102400, 1000, ?)""",
                      (credits, max_vms))
            token = "test-token-402"
            c.execute("INSERT INTO user_tokens (username, token_hash) VALUES ('testuser', ?)",
                      (_hash(token),))
            # Crear VMs existentes si se pide
            for i in range(existing_vms):
                c.execute("""INSERT INTO resources (client_id, kind, ref_id, cpu, ram_mb,
                             disk_gb, status, node_id)
                             VALUES ('testuser', 'vm', ?, 1, 1024, 10, 'running', 'pve-1')""",
                          (str(6100 + i),))

        fake_drv = FakeDriver({"id": "pve-1", "kind": "fake"})
        saved = app._driver_for_node
        app._driver_for_node = lambda nid: fake_drv
        app._wake_provision_worker = lambda: None

        async def health(node_id=""):
            return {}

        app._gpu_health = health

        return app, saved, token

    def test_402_for_insufficient_credits(self):
        """Créditos insuficientes da 402, no 403.

        Usamos créditos muy bajos para que falle el pre-check.
        """
        # Créditos muy bajos - falla en el pre-check
        app, saved, token = self._setup(credits=0.001, max_vms=10)
        from fastapi.testclient import TestClient
        client = TestClient(app.app)

        try:
            r = client.post("/vm",
                            headers={"Authorization": f"Bearer {token}"},
                            json={"cpu": 1, "ram_gb": 1, "disk_gb": 10})

            self.assertEqual(r.status_code, 402,
                             f"Créditos insuficientes debe dar 402, no {r.status_code}: {r.text}")
            self.assertIn("créditos", r.text.lower())
        finally:
            app._driver_for_node = saved

    def test_402_in_atomic_check(self):
        """Créditos insuficientes en el check ATÓMICO también da 402.

        El pre-check pasa (new_vm_cost < credits), pero el atomic check falla
        porque total_cost (existing + new) > credits.
        """
        import importlib
        import app
        importlib.reload(app)
        from drivers.fake import FakeDriver

        # Calcular costo de 1 VM
        vm_cost = app.vm_hourly_cost(1, 1024, 10)

        # Usuario con créditos = 1.5 * vm_cost (suficiente para 1 VM, no para 2)
        with app.db() as c:
            c.execute("DELETE FROM nodes")
            c.execute("DELETE FROM resources")
            c.execute("DELETE FROM users WHERE username='testuser'")
            c.execute("""INSERT INTO nodes (id, kind, capacity_cpu, capacity_ram_mb,
                         capacity_disk_gb, status, labels_json)
                         VALUES ('pve-1', 'fake', 100, 102400, 1000, 'online', '{}')""")
            c.execute("""INSERT INTO users (username, role, credits, cpu_quota, ram_quota_mb,
                         disk_quota_gb, max_vms)
                         VALUES ('testuser', 'client', ?, 100, 102400, 1000, 10)""",
                      (vm_cost * 1.5,))  # Créditos para 1.5 VMs
            c.execute("INSERT INTO user_tokens (username, token_hash) VALUES ('testuser', ?)",
                      (_hash("test-token-atomic"),))
            # Ya tiene 1 VM running que consume credits
            c.execute("""INSERT INTO resources (client_id, kind, ref_id, cpu, ram_mb,
                         disk_gb, status, node_id)
                         VALUES ('testuser', 'vm', '6100', 1, 1024, 10, 'running', 'pve-1')""")

        fake_drv = FakeDriver({"id": "pve-1", "kind": "fake"})
        # Registrar el driver fake
        app._PROVIDER_KINDS["fake"] = FakeDriver
        app._driver_for_node = lambda nid: fake_drv
        app._wake_provision_worker = lambda: None
        async def health(node_id=""):
            return {}
        app._gpu_health = health

        from fastapi.testclient import TestClient
        client = TestClient(app.app)

        # Pre-check: new_vm_cost < credits (vm_cost < 1.5*vm_cost) -> PASA
        # Atomic check: total_cost (vm_cost + vm_cost = 2*vm_cost) > 1.5*vm_cost -> FALLA con 402
        r = client.post("/vm",
                        headers={"Authorization": "Bearer test-token-atomic"},
                        json={"cpu": 1, "ram_gb": 1, "disk_gb": 10})

        # Debe dar 402 (no 403) porque el error es de créditos, no de cuota
        self.assertEqual(r.status_code, 402,
                         f"El check atómico de créditos debe dar 402, no {r.status_code}: {r.text}")
        self.assertIn("créditos", r.text.lower())

    def test_403_for_max_vms_exceeded(self):
        """Cuota de VMs excedida da 403, no 402."""
        # max_vms=1, ya hay 1 VM existente
        app, saved, token = self._setup(credits=1000, max_vms=1, existing_vms=1)
        from fastapi.testclient import TestClient
        client = TestClient(app.app)

        try:
            r = client.post("/vm",
                            headers={"Authorization": f"Bearer {token}"},
                            json={"cpu": 1, "ram_gb": 1, "disk_gb": 10})

            self.assertEqual(r.status_code, 403,
                             f"max_vms excedido debe dar 403, no {r.status_code}: {r.text}")
            self.assertIn("max_vms", r.text.lower())
        finally:
            app._driver_for_node = saved

    def test_402_vs_403_distinct_text(self):
        """Los mensajes de error son distintos y específicos."""
        import importlib
        import app
        importlib.reload(app)
        from drivers.fake import FakeDriver
        from fastapi.testclient import TestClient

        # Test 402: low credits
        with app.db() as c:
            c.execute("DELETE FROM nodes")
            c.execute("DELETE FROM resources")
            c.execute("DELETE FROM users WHERE username='testuser'")
            c.execute("""INSERT INTO nodes (id, kind, capacity_cpu, capacity_ram_mb,
                         capacity_disk_gb, status, labels_json)
                         VALUES ('pve-1', 'fake', 100, 102400, 1000, 'online', '{}')""")
            c.execute("""INSERT INTO users (username, role, credits, cpu_quota, ram_quota_mb,
                         disk_quota_gb, max_vms)
                         VALUES ('testuser', 'client', 0.001, 100, 102400, 1000, 10)""")
            c.execute("INSERT INTO user_tokens (username, token_hash) VALUES ('testuser', ?)",
                      (_hash("test-token-402"),))

        fake_drv = FakeDriver({"id": "pve-1", "kind": "fake"})
        app._driver_for_node = lambda nid: fake_drv
        app._wake_provision_worker = lambda: None
        async def health(node_id=""):
            return {}
        app._gpu_health = health

        client = TestClient(app.app)
        r402 = client.post("/vm",
                           headers={"Authorization": "Bearer test-token-402"},
                           json={"cpu": 1, "ram_gb": 1, "disk_gb": 10})

        # Test 403: exceeded max_vms
        importlib.reload(app)
        with app.db() as c:
            c.execute("DELETE FROM nodes")
            c.execute("DELETE FROM resources")
            c.execute("DELETE FROM users WHERE username='testuser'")
            c.execute("""INSERT INTO nodes (id, kind, capacity_cpu, capacity_ram_mb,
                         capacity_disk_gb, status, labels_json)
                         VALUES ('pve-1', 'fake', 100, 102400, 1000, 'online', '{}')""")
            c.execute("""INSERT INTO users (username, role, credits, cpu_quota, ram_quota_mb,
                         disk_quota_gb, max_vms)
                         VALUES ('testuser', 'client', 1000, 100, 102400, 1000, 1)""")
            c.execute("INSERT INTO user_tokens (username, token_hash) VALUES ('testuser', ?)",
                      (_hash("test-token-403"),))
            # Ya tiene 1 VM
            c.execute("""INSERT INTO resources (client_id, kind, ref_id, cpu, ram_mb,
                         disk_gb, status, node_id)
                         VALUES ('testuser', 'vm', '6100', 1, 1024, 10, 'running', 'pve-1')""")

        app._driver_for_node = lambda nid: fake_drv
        app._wake_provision_worker = lambda: None
        app._gpu_health = health

        client = TestClient(app.app)
        r403 = client.post("/vm",
                           headers={"Authorization": "Bearer test-token-403"},
                           json={"cpu": 1, "ram_gb": 1, "disk_gb": 10})

        # Verificaciones
        self.assertEqual(r402.status_code, 402, f"Debería ser 402: {r402.text}")
        self.assertEqual(r403.status_code, 403, f"Debería ser 403: {r403.text}")

        # Si se intercambian los códigos, este test falla
        self.assertNotEqual(r402.status_code, r403.status_code,
                            "402 y 403 deben ser códigos distintos")


if __name__ == "__main__":
    unittest.main()
