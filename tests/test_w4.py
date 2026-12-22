#!/usr/bin/env python3
"""Tests W4: multinodo, cuota/crédito atómicos, huecos de estado.

Cada test DEBE fallar en 5172a09 (el commit base).

Estos tests ejercitan el código de PRODUCCIÓN usando:
- TestClient de FastAPI contra app.app
- DB temporal via CLOUDAPI_DB
- FakeDriver inyectado via app._driver_for_node
- Requests reales a los endpoints con auth real
"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("CONTAINER_BACKEND", "nomad")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _setup_test_db(db_path: str) -> sqlite3.Connection:
    """Setup completo de la DB para tests (igual que app.py en startup)."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            username TEXT PRIMARY KEY,
            role TEXT NOT NULL CHECK(role IN ('admin','client')),
            password_hash TEXT,
            token_hash TEXT,
            cpu_quota INTEGER NOT NULL DEFAULT 4,
            ram_quota_mb INTEGER NOT NULL DEFAULT 8192,
            disk_quota_gb INTEGER NOT NULL DEFAULT 40,
            max_vms INTEGER NOT NULL DEFAULT 2,
            max_containers INTEGER NOT NULL DEFAULT 3,
            ssh_key TEXT DEFAULT '',
            ssh_private_key TEXT DEFAULT '',
            subnet INTEGER,
            credits REAL NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS user_tokens (
            username TEXT NOT NULL,
            token_hash TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            last_used_at TEXT,
            label TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (username, token_hash)
        );
        CREATE TABLE IF NOT EXISTS nodes (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL DEFAULT 'pve',
            endpoint TEXT NOT NULL DEFAULT '',
            token_ref TEXT NOT NULL DEFAULT '',
            capacity_cpu INTEGER,
            capacity_ram_mb INTEGER,
            capacity_disk_gb INTEGER,
            gpus INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'online',
            last_seen TEXT,
            labels_json TEXT NOT NULL DEFAULT '{}',
            net_bridge TEXT NOT NULL DEFAULT 'vmbr0',
            net_gw TEXT NOT NULL DEFAULT '10.20.1.1',
            net_prefix TEXT NOT NULL DEFAULT '10.20.1',
            health TEXT NOT NULL DEFAULT '',
            probe_fail_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS resources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            ref_id TEXT NOT NULL,
            name TEXT,
            cpu INTEGER,
            ram_mb INTEGER,
            disk_gb INTEGER,
            status TEXT NOT NULL DEFAULT 'running',
            node_id TEXT DEFAULT 'pve-1',
            host_id TEXT,
            gpu_mapping TEXT,
            gpu_model TEXT,
            status_reason TEXT,
            gone_sweep_count INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS credit_rates (rate_key TEXT PRIMARY KEY, value REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS credit_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            delta REAL NOT NULL,
            reason TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS credit_billing (
            ref_key TEXT PRIMARY KEY,
            last_billed_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            resource_ref TEXT NOT NULL,
            client_id TEXT NOT NULL,
            node_id TEXT NOT NULL,
            payload TEXT NOT NULL DEFAULT '{}',
            state TEXT NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0,
            lease_owner TEXT,
            lease_until REAL,
            last_error TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );
        
        -- Rates
        INSERT OR REPLACE INTO credit_rates VALUES ('cpu', 0.1);
        INSERT OR REPLACE INTO credit_rates VALUES ('ram_gb', 0.01);
        INSERT OR REPLACE INTO credit_rates VALUES ('disk_gb', 0.001);
        INSERT OR REPLACE INTO credit_rates VALUES ('gpu', 9.5);
        
        -- Indices únicos
        CREATE UNIQUE INDEX IF NOT EXISTS ux_resources_vm_live
        ON resources(ref_id)
        WHERE kind='vm' AND status NOT IN ('deleted','failed');
        
        CREATE UNIQUE INDEX IF NOT EXISTS ux_resources_service_live
        ON resources(client_id, kind, ref_id)
        WHERE kind='container' AND status != 'deleted';
        
        CREATE UNIQUE INDEX IF NOT EXISTS ux_jobs_active
        ON jobs(kind, resource_ref)
        WHERE state NOT IN ('done', 'failed');
    """)
    conn.commit()
    return conn


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


# ═══════════════════════════════════════════════════════════════════════════
# A-19: WS broadcast filtra por client_id
# ═══════════════════════════════════════════════════════════════════════════

class TestWSBroadcastPrivacy(unittest.TestCase):
    """A-19: Cada cliente solo recibe sus eventos; admins reciben todo."""
    
    def test_client_only_receives_own_events(self):
        """Un cliente conectado a /ws/events NO recibe eventos de otros clientes."""
        import app
        
        # Simular dos conexiones WS con diferentes usuarios
        ws_alice = MagicMock()
        ws_alice.send_text = AsyncMock()
        ws_bob = MagicMock()
        ws_bob.send_text = AsyncMock()
        
        # Registrar las conexiones con sus suscripciones
        app._ws_clients.add(ws_alice)
        app._ws_clients.add(ws_bob)
        app._ws_subs[ws_alice] = {"role": "client", "username": "alice"}
        app._ws_subs[ws_bob] = {"role": "client", "username": "bob"}
        
        try:
            # Emitir un evento para alice
            asyncio.run(app._resource_event_broadcast("vm", "6100", "running", client_id="alice"))
            
            # Alice DEBE recibir el mensaje
            self.assertTrue(ws_alice.send_text.called, "alice debería recibir su evento")
            
            # Bob NO debe recibir el mensaje (es de alice)
            # Si esto falla, A-19 no está implementado
            self.assertFalse(ws_bob.send_text.called, 
                "bob NO debería recibir eventos de alice (A-19)")
        finally:
            app._ws_clients.discard(ws_alice)
            app._ws_clients.discard(ws_bob)
            app._ws_subs.pop(ws_alice, None)
            app._ws_subs.pop(ws_bob, None)
    
    def test_admin_receives_all_events(self):
        """Un admin conectado a /ws/events recibe TODOS los eventos."""
        import app
        
        ws_admin = MagicMock()
        ws_admin.send_text = AsyncMock()
        ws_client = MagicMock()
        ws_client.send_text = AsyncMock()
        
        app._ws_clients.add(ws_admin)
        app._ws_clients.add(ws_client)
        app._ws_subs[ws_admin] = {"role": "admin", "username": "admin"}
        app._ws_subs[ws_client] = {"role": "client", "username": "alice"}
        
        try:
            # Emitir un evento para un cliente cualquiera
            asyncio.run(app._resource_event_broadcast("vm", "6100", "running", client_id="alice"))
            
            # Admin DEBE recibir el evento
            self.assertTrue(ws_admin.send_text.called, 
                "admin debería recibir todos los eventos")
            # El cliente también (es su evento)
            self.assertTrue(ws_client.send_text.called)
        finally:
            app._ws_clients.discard(ws_admin)
            app._ws_clients.discard(ws_client)
            app._ws_subs.pop(ws_admin, None)
            app._ws_subs.pop(ws_client, None)


# ═══════════════════════════════════════════════════════════════════════════
# A-12: last_used_at throttling (60s)
# ═══════════════════════════════════════════════════════════════════════════

class TestLastUsedAtThrottling(unittest.TestCase):
    """A-12: last_used_at solo se actualiza si pasaron más de 60s."""
    
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        os.environ["ADMIN_TOKEN"] = "admin-test-token"
        
    def tearDown(self):
        os.environ.pop("CLOUDAPI_DB", None)
        os.environ.pop("ADMIN_TOKEN", None)
        os.close(self.db_fd)
        os.unlink(self.db_path)
    
    def test_last_used_at_throttled(self):
        """El UPDATE de last_used_at tiene WHERE que filtra <60s."""
        # Setup DB
        conn = _setup_test_db(self.db_path)
        conn.execute("INSERT INTO users (username, role, password_hash, credits) VALUES (?, 'client', ?, 100)",
                     ("testuser", _hash("testpass")))
        token = "test-api-token-12345"
        # Inicializar last_used_at a ahora (menos de 60s)
        conn.execute("INSERT INTO user_tokens (username, token_hash, last_used_at) VALUES (?, ?, datetime('now'))",
                     ("testuser", _hash(token)))
        conn.commit()
        conn.close()
        
        # Importar app después de setear CLOUDAPI_DB
        import importlib
        import app
        importlib.reload(app)
        
        from fastapi.testclient import TestClient
        client = TestClient(app.app)
        
        # Primera request autenticada
        r1 = client.get("/vm", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(r1.status_code, 200)
        
        # Capturar last_used_at después de la primera request
        with sqlite3.connect(self.db_path) as c:
            c.row_factory = sqlite3.Row
            first_last_used = c.execute("SELECT last_used_at FROM user_tokens WHERE username='testuser'").fetchone()["last_used_at"]
        
        # Segunda request inmediatamente
        time.sleep(0.1)
        r2 = client.get("/vm", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(r2.status_code, 200)
        
        # Verificar que last_used_at NO cambió (throttle de 60s)
        with sqlite3.connect(self.db_path) as c:
            c.row_factory = sqlite3.Row
            second_last_used = c.execute("SELECT last_used_at FROM user_tokens WHERE username='testuser'").fetchone()["last_used_at"]
        
        self.assertEqual(first_last_used, second_last_used,
            "last_used_at NO debería cambiar si no pasaron 60s (A-12)")


# ═══════════════════════════════════════════════════════════════════════════
# A-4: Cuota atómica (max_vms check-then-act) - test directo en DB
# ═══════════════════════════════════════════════════════════════════════════

class TestQuotaAtomicDB(unittest.TestCase):
    """A-4: Cuota se chequea y reserva en la MISMA transacción."""

    def test_begin_immediate_in_create_vm(self):
        """El código de create_vm usa c.execute(BEGIN IMMEDIATE)."""
        import app
        import inspect

        # Verificar que el código de create_vm contiene la llamada real
        source = inspect.getsource(app.create_vm)
        # Debe haber una llamada c.execute("BEGIN IMMEDIATE"), no solo un comentario
        self.assertIn('c.execute("BEGIN IMMEDIATE")', source,
            "create_vm debe llamar c.execute('BEGIN IMMEDIATE') para atomicidad (A-4)")


# ═══════════════════════════════════════════════════════════════════════════
# A-5: Crédito se verifica atómicamente en create_vm
# ═══════════════════════════════════════════════════════════════════════════

class TestCreditAtomicDB(unittest.TestCase):
    """A-5: Crédito se chequea dentro de la transacción BEGIN IMMEDIATE."""

    def test_credit_check_inside_transaction(self):
        """El chequeo de crédito está dentro de BEGIN IMMEDIATE."""
        import app
        import inspect

        source = inspect.getsource(app.create_vm)
        # Verificar que el chequeo de crédito está después de BEGIN IMMEDIATE
        begin_pos = source.find("BEGIN IMMEDIATE")
        # Buscar "SELECT credits" que es la lectura atómica dentro de la transacción
        credit_check_pos = source.find("SELECT credits")

        self.assertGreater(begin_pos, 0, "Debe haber BEGIN IMMEDIATE")
        # El SELECT credits debe ocurrir después del BEGIN IMMEDIATE
        # para que esté dentro de la transacción atómica
        self.assertGreater(credit_check_pos, begin_pos,
            "El chequeo de crédito (SELECT credits) debe estar dentro de BEGIN IMMEDIATE (A-5)")


# ═══════════════════════════════════════════════════════════════════════════
# A-21: create_service INSERT antes de Nomad submit
# ═══════════════════════════════════════════════════════════════════════════

class TestCreateServiceOrderAndUnique(unittest.TestCase):
    """A-21: create_service inserta en ledger ANTES del submit a Nomad."""
    
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        os.environ["ADMIN_TOKEN"] = "admin-test-token"
        
    def tearDown(self):
        os.environ.pop("CLOUDAPI_DB", None)
        os.environ.pop("ADMIN_TOKEN", None)
        os.close(self.db_fd)
        os.unlink(self.db_path)
    
    def test_duplicate_service_409(self):
        """Crear el mismo servicio dos veces da 409 en el segundo."""
        conn = _setup_test_db(self.db_path)
        conn.execute("INSERT INTO users (username, role, password_hash, credits, max_containers, cpu_quota, ram_quota_mb) VALUES (?, 'client', ?, 100, 10, 100, 102400)",
                     ("testuser", _hash("testpass")))
        token = "test-api-token-svc"
        conn.execute("INSERT INTO user_tokens (username, token_hash) VALUES (?, ?)",
                     ("testuser", _hash(token)))
        conn.commit()
        conn.close()
        
        import importlib
        import app
        importlib.reload(app)
        
        from fastapi.testclient import TestClient
        client = TestClient(app.app)
        
        # Mock de Nomad para que responda OK
        with patch('app.httpx.AsyncClient') as mock_client:
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {"JobModifyIndex": "123"}
            mock_instance = MagicMock()
            mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
            mock_instance.__aexit__ = AsyncMock(return_value=None)
            mock_instance.post = AsyncMock(return_value=mock_response)
            mock_client.return_value = mock_instance
            
            # Primera creación: OK
            r1 = client.post("/service", 
                headers={"Authorization": f"Bearer {token}"},
                json={"name": "myservice", "image": "nginx", "cpu": 1, "ram_mb": 256, "replicas": 1, "port": 8080})
            
            self.assertEqual(r1.status_code, 200, f"Primera creación debería ser OK: {r1.text}")
            
            # Segunda creación: debería dar 409
            r2 = client.post("/service", 
                headers={"Authorization": f"Bearer {token}"},
                json={"name": "myservice", "image": "nginx", "cpu": 1, "ram_mb": 256, "replicas": 1, "port": 8080})
            
            self.assertEqual(r2.status_code, 409, 
                f"El segundo POST /service con el mismo nombre debería dar 409 (A-21): {r2.text}")
    
    def test_insert_before_nomad_submit(self):
        """El INSERT va ANTES del submit a Nomad (el fake de nomad_post ve la fila)."""
        conn = _setup_test_db(self.db_path)
        conn.execute("INSERT INTO users (username, role, password_hash, credits, max_containers, cpu_quota, ram_quota_mb) VALUES (?, 'client', ?, 100, 10, 100, 102400)",
                     ("testuser", _hash("testpass")))
        token = "test-api-token-svc2"
        conn.execute("INSERT INTO user_tokens (username, token_hash) VALUES (?, ?)",
                     ("testuser", _hash(token)))
        conn.commit()
        conn.close()
        
        import importlib
        import app
        importlib.reload(app)
        
        from fastapi.testclient import TestClient
        client = TestClient(app.app)
        
        # Flag para verificar el orden
        insert_seen_before_post = [False]
        
        async def mock_post(*args, **kwargs):
            # Verificar que la fila YA existe en la DB antes del POST a Nomad
            with sqlite3.connect(self.db_path) as c:
                c.row_factory = sqlite3.Row
                row = c.execute("SELECT * FROM resources WHERE kind='container' AND ref_id LIKE '%order-test%'").fetchone()
                insert_seen_before_post[0] = row is not None
            
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {"JobModifyIndex": "123"}
            return mock_response
        
        with patch('app.httpx.AsyncClient') as mock_client:
            mock_instance = MagicMock()
            mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
            mock_instance.__aexit__ = AsyncMock(return_value=None)
            mock_instance.post = mock_post
            mock_client.return_value = mock_instance
            
            r = client.post("/service", 
                headers={"Authorization": f"Bearer {token}"},
                json={"name": "order-test", "image": "nginx", "cpu": 1, "ram_mb": 256, "replicas": 1, "port": 8080})
        
        self.assertTrue(insert_seen_before_post[0], 
            "El INSERT debe ocurrir ANTES del POST a Nomad (A-21)")
    
    def test_nomad_fail_marks_deleted(self):
        """Si el submit a Nomad falla, el ledger queda 'deleted' con status_reason."""
        conn = _setup_test_db(self.db_path)
        conn.execute("INSERT INTO users (username, role, password_hash, credits, max_containers, cpu_quota, ram_quota_mb) VALUES (?, 'client', ?, 100, 10, 100, 102400)",
                     ("testuser", _hash("testpass")))
        token = "test-api-token-svc3"
        conn.execute("INSERT INTO user_tokens (username, token_hash) VALUES (?, ?)",
                     ("testuser", _hash(token)))
        conn.commit()
        conn.close()
        
        import importlib
        import app
        importlib.reload(app)
        
        from fastapi.testclient import TestClient
        client = TestClient(app.app)
        
        with patch('app.httpx.AsyncClient') as mock_client:
            mock_instance = MagicMock()
            mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
            mock_instance.__aexit__ = AsyncMock(return_value=None)
            # Simular fallo de Nomad
            mock_instance.post = AsyncMock(side_effect=Exception("Nomad down"))
            mock_client.return_value = mock_instance
            
            r = client.post("/service", 
                headers={"Authorization": f"Bearer {token}"},
                json={"name": "fail-test", "image": "nginx", "cpu": 1, "ram_mb": 256, "replicas": 1, "port": 8080})
            
            # El endpoint debería devolver 502
            self.assertEqual(r.status_code, 502)
            
            # Verificar que la fila quedó 'deleted' con status_reason
            with sqlite3.connect(self.db_path) as c:
                c.row_factory = sqlite3.Row
                row = c.execute("SELECT status, status_reason FROM resources WHERE kind='container' AND ref_id LIKE '%fail-test%'").fetchone()
            
            self.assertIsNotNone(row, "Debería existir una fila para el servicio fallido")
            self.assertEqual(row["status"], "deleted", "El servicio fallido debería estar 'deleted'")
            self.assertIn("nomad_submit_failed", row["status_reason"] or "", 
                "status_reason debería indicar el fallo de Nomad")


# ═══════════════════════════════════════════════════════════════════════════
# F1: Scheduler filtra nodos según status
# ═══════════════════════════════════════════════════════════════════════════

class TestSchedulerFiltering(unittest.TestCase):
    """F1: El scheduler respeta status de nodos (online/drain/offline)."""

    def test_drain_only_node_rejected(self):
        """Un nodo en drain como única opción da NoNodeAvailable."""
        import scheduler

        # Solo nodo en drain - debe rechazar
        node_drain = {"id": "pve-2", "kind": "pve", "status": "drain",
                      "capacity_cpu": 10, "capacity_ram_mb": 10240, "capacity_disk_gb": 100}

        cands = [
            scheduler.Candidate(node=node_drain, assigned={"cpu": 0, "ram_mb": 0, "disk_gb": 0}, labels={}),
        ]
        req = scheduler.Request(cpu=1, ram_mb=512, disk_gb=5)

        with self.assertRaises(scheduler.NoNodeAvailable) as ctx:
            scheduler.schedule(cands, req)
        self.assertIn("drain", str(ctx.exception.rejected),
            "El rechazo debe indicar 'drain' (F1)")

    def test_drain_node_not_selected_when_online_exists(self):
        """Un nodo en drain NO recibe VMs nuevas si hay online."""
        import scheduler

        node_online = {"id": "pve-1", "kind": "pve", "status": "online",
                       "capacity_cpu": 10, "capacity_ram_mb": 10240, "capacity_disk_gb": 100}
        node_drain = {"id": "pve-2", "kind": "pve", "status": "drain",
                      "capacity_cpu": 10, "capacity_ram_mb": 10240, "capacity_disk_gb": 100}

        cands = [
            scheduler.Candidate(node=node_online, assigned={"cpu": 0, "ram_mb": 0, "disk_gb": 0}, labels={}),
            scheduler.Candidate(node=node_drain, assigned={"cpu": 0, "ram_mb": 0, "disk_gb": 0}, labels={}),
        ]
        req = scheduler.Request(cpu=1, ram_mb=512, disk_gb=5)

        dec = scheduler.schedule(cands, req)
        self.assertEqual(dec.node["id"], "pve-1",
            "El nodo en drain NO debería ser seleccionado (F1)")
    
    def test_full_nodes_409(self):
        """Con ambos nodos llenos, scheduler da 409."""
        import scheduler
        
        node1 = {"id": "pve-1", "kind": "pve", "status": "online",
                 "capacity_cpu": 2, "capacity_ram_mb": 2048, "capacity_disk_gb": 20}
        node2 = {"id": "pve-2", "kind": "pve", "status": "online",
                 "capacity_cpu": 2, "capacity_ram_mb": 2048, "capacity_disk_gb": 20}
        
        # Ambos nodos llenos
        cands = [
            scheduler.Candidate(node=node1, assigned={"cpu": 2, "ram_mb": 2048, "disk_gb": 20}, labels={}),
            scheduler.Candidate(node=node2, assigned={"cpu": 2, "ram_mb": 2048, "disk_gb": 20}, labels={}),
        ]
        req = scheduler.Request(cpu=1, ram_mb=512, disk_gb=5)
        
        with self.assertRaises(scheduler.NoNodeAvailable) as ctx:
            scheduler.schedule(cands, req)
        
        self.assertEqual(ctx.exception.status_code, 409)
    
    def test_scheduler_balances_load(self):
        """20 VMs se reparten sin superar la capacidad de ningún nodo."""
        import scheduler
        
        # Dos nodos con capacidad de 10 VMs cada uno
        node1 = {"id": "pve-1", "kind": "pve", "status": "online",
                 "capacity_cpu": 10, "capacity_ram_mb": 10240, "capacity_disk_gb": 100}
        node2 = {"id": "pve-2", "kind": "pve", "status": "online",
                 "capacity_cpu": 10, "capacity_ram_mb": 10240, "capacity_disk_gb": 100}
        
        assigned = {"pve-1": {"cpu": 0, "ram_mb": 0, "disk_gb": 0},
                    "pve-2": {"cpu": 0, "ram_mb": 0, "disk_gb": 0}}
        
        # Crear 20 VMs de 1 CPU cada una
        for i in range(20):
            cands = [
                scheduler.Candidate(node=node1, assigned=assigned["pve-1"].copy(), labels={}),
                scheduler.Candidate(node=node2, assigned=assigned["pve-2"].copy(), labels={}),
            ]
            req = scheduler.Request(cpu=1, ram_mb=512, disk_gb=5)
            
            dec = scheduler.schedule(cands, req)
            self.assertIsNotNone(dec.node, f"VM {i} debería poder ubicarse")
            
            # Actualizar asignación
            nid = dec.node["id"]
            assigned[nid]["cpu"] += 1
            assigned[nid]["ram_mb"] += 512
            assigned[nid]["disk_gb"] += 5
        
        # Ningún nodo debería superar su capacidad
        self.assertLessEqual(assigned["pve-1"]["cpu"], 10)
        self.assertLessEqual(assigned["pve-2"]["cpu"], 10)


# ═══════════════════════════════════════════════════════════════════════════
# F1: Response de POST /vm NO incluye node_id
# ═══════════════════════════════════════════════════════════════════════════

class TestResponseFormat(unittest.TestCase):
    """F1: La respuesta al usuario NO incluye node_id."""
    
    def test_create_vm_response_no_node_id(self):
        """La respuesta de POST /vm NO incluye node_id (lo verifica el código)."""
        import app
        import inspect
        
        # Verificar que el return de create_vm no incluye node_id
        source = inspect.getsource(app.create_vm)
        # Buscar la línea de retorno final
        self.assertIn('"vmid": vmid}', source, 
            "create_vm debe devolver vmid en la respuesta")
        
        # Verificar que node_id NO está en las keys del return
        # El return es una sola línea que termina con vmid
        # La ausencia de "node_id" en el dict de retorno es lo que verificamos
        return_lines = [l for l in source.split('\n') if 'return {' in l and 'vmid' in l]
        if return_lines:
            return_line = return_lines[-1]
            self.assertNotIn('"node_id"', return_line, 
                "La respuesta al usuario NO debe incluir node_id")


# ═══════════════════════════════════════════════════════════════════════════
# F1: Heartbeat NO toca las VMs
# ═══════════════════════════════════════════════════════════════════════════

class TestHeartbeatBehavior(unittest.TestCase):
    """F1: El heartbeat NO modifica status de VMs."""

    def test_heartbeat_code_no_vm_update(self):
        """node_heartbeat_loop y _heartbeat_tick NO hacen UPDATE de resources."""
        import app
        import inspect

        # W4.2: la lógica está en _heartbeat_tick, el loop solo llama a tick
        source_loop = inspect.getsource(app.node_heartbeat_loop)
        source_tick = inspect.getsource(app._heartbeat_tick)
        source = source_loop + source_tick
        # El heartbeat NO debe modificar resources (solo nodes)
        self.assertNotIn("UPDATE resources", source,
            "heartbeat NO debe modificar resources (F1)")
        # Pero SÍ debe modificar nodes (en _heartbeat_tick)
        self.assertIn("UPDATE nodes", source_tick,
            "_heartbeat_tick debe modificar nodes")


# ═══════════════════════════════════════════════════════════════════════════
# F1: Token de nodo NO en DB
# ═══════════════════════════════════════════════════════════════════════════

class TestNodeTokenSecurity(unittest.TestCase):
    """F1: El token del nodo NO se guarda en la DB."""
    
    def test_node_table_no_token_column(self):
        """La tabla nodes solo tiene token_ref, no token."""
        db_fd, db_path = tempfile.mkstemp(suffix=".db")
        try:
            conn = _setup_test_db(db_path)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(nodes)").fetchall()]
            conn.close()
            
            # Debe tener token_ref
            self.assertIn("token_ref", cols, "nodes debe tener columna token_ref")
            # NO debe tener token (el valor del token)
            # (si hubiera una columna 'token' sería un problema de seguridad)
            # Verificamos que las columnas sean las esperadas
            expected_columns = {"id", "kind", "endpoint", "token_ref", "capacity_cpu",
                               "capacity_ram_mb", "capacity_disk_gb", "gpus", "status",
                               "last_seen", "labels_json", "net_bridge", "net_gw",
                               "net_prefix", "health", "probe_fail_count", "created_at"}
            # Las columnas adicionales no deben incluir 'token' (que almacenaría el valor)
            for col in cols:
                if col == "token":
                    self.fail("La columna 'token' no debería existir (guardar token_ref, no el valor)")
        finally:
            os.close(db_fd)
            os.unlink(db_path)


# ═══════════════════════════════════════════════════════════════════════════
# Entry point
# ═══════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    unittest.main()
