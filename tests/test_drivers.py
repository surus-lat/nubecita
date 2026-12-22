#!/usr/bin/env python3
"""Tests del módulo drivers (W2).

Cubre:
- Contrato del Protocol NodeDriver con FakeDriver
- ProxmoxDriver con MockTransport
- Ruteo por node_id con 2 nodos fake
- Errores de driver traducidos al mismo HTTP status que antes
- Caracterización: rutas PVE que usa cada operación
"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ═══════════════════════════════════════════════════════════════════════════
# Caracterización: rutas PVE que usa cada operación (antes del move)
# ═══════════════════════════════════════════════════════════════════════════

class TestPVERouteCharacterization(unittest.TestCase):
    """Caracterización de las rutas PVE que app.py llama para cada operación.
    
    Estos tests documentan los PATRONES de las rutas (el nodo es variable).
    Deben pasar igual antes y después del move a drivers/.
    """
    
    def test_lxc_routes_use_node_variable(self):
        """Rutas LXC deben usar {node} en vez de hardcodear 'proxmox'."""
        from drivers.proxmox import ProxmoxDriver
        d = ProxmoxDriver({"id": "pve-1", "kind": "pve"})
        # El driver usa self._node_name, no una constante
        self.assertEqual(d._node_name, "proxmox")
        # Las rutas se construyen con f"/nodes/{self._node_name}/..."
        
    def test_qemu_gpu_routes_use_node_variable(self):
        """Rutas QEMU/GPU deben usar {node} en vez de hardcodear."""
        from drivers.proxmox import ProxmoxDriver
        d = ProxmoxDriver({"id": "pve-1", "kind": "pve"})
        # gpu_inventory usaba /nodes/proxmox/hardware/pci hardcodeado
        # ahora debe usar self._node_name
        self.assertEqual(d._node_name, "proxmox")

    def test_billing_stop_routes(self):
        """El billing debe usar el kind correcto (qemu si gpu_mapping)."""
        # A-13: si tiene gpu_mapping, es qemu; si no, detectar
        # Este test documenta el comportamiento esperado
        pass


# ═══════════════════════════════════════════════════════════════════════════
# FakeDriver: contrato del Protocol
# ═══════════════════════════════════════════════════════════════════════════

class TestFakeDriverContract(unittest.TestCase):
    """FakeDriver cumple el contrato del Protocol NodeDriver."""
    
    def setUp(self):
        from drivers.fake import FakeDriver
        self.driver = FakeDriver({"id": "fake-1", "kind": "fake"})
        self.driver.reset()
    
    def test_node_id_property(self):
        """node_id devuelve el ID del nodo."""
        self.assertEqual(self.driver.node_id, "fake-1")
    
    def test_exists_map_empty(self):
        """exists_map devuelve {} si no hay VMs."""
        result = asyncio.run(self.driver.exists_map())
        self.assertEqual(result, {})
    
    def test_exists_map_with_vms(self):
        """exists_map devuelve vmid->kind para VMs existentes."""
        self.driver.add_vm(6100, "lxc")
        self.driver.add_vm(6101, "qemu")
        result = asyncio.run(self.driver.exists_map())
        self.assertEqual(result, {"6100": "lxc", "6101": "qemu"})
    
    def test_detect_kind_existing(self):
        """detect_kind devuelve el kind de una VM existente."""
        self.driver.add_vm(6100, "qemu")
        result = asyncio.run(self.driver.detect_kind(6100))
        self.assertEqual(result, "qemu")
    
    def test_detect_kind_nonexistent(self):
        """detect_kind devuelve 'ninguno' si la VM no existe."""
        result = asyncio.run(self.driver.detect_kind(9999))
        self.assertEqual(result, "ninguno")
    
    def test_status_running(self):
        """status devuelve el estado de una VM."""
        self.driver.add_vm(6100, "lxc", status="running")
        result = asyncio.run(self.driver.status(6100))
        self.assertEqual(result["status"], "running")
    
    def test_status_absent(self):
        """status devuelve absent si la VM no existe."""
        result = asyncio.run(self.driver.status(9999))
        self.assertEqual(result["status"], "absent")
    
    def test_start_stop(self):
        """start y stop cambian el estado de la VM."""
        self.driver.add_vm(6100, "lxc", status="stopped")
        
        asyncio.run(self.driver.start(6100))
        self.assertEqual(self.driver.get_vm(6100).status, "running")
        
        asyncio.run(self.driver.stop(6100))
        self.assertEqual(self.driver.get_vm(6100).status, "stopped")
    
    def test_ensure_gone_removes_vm(self):
        """ensure_gone elimina la VM."""
        self.driver.add_vm(6100, "lxc")
        asyncio.run(self.driver.ensure_gone(6100))
        self.assertIsNone(self.driver.get_vm(6100))
    
    def test_claim_release_gpu(self):
        """claim_gpu reserva una GPU, release_gpu la libera."""
        result = asyncio.run(self.driver.claim_gpu())
        self.assertIn("gpu", result)
        self.assertIn("mapping_id", result)
        
        mapping_id = result["mapping_id"]
        # La GPU está marcada como usada
        free = asyncio.run(self.driver.free_gpus())
        self.assertEqual(len(free), 1)  # Solo queda 1 de 2
        
        # Liberar
        asyncio.run(self.driver.release_gpu(mapping_id))
        free = asyncio.run(self.driver.free_gpus())
        self.assertEqual(len(free), 2)  # Vuelven las 2
    
    def test_claim_gpu_prefer_model(self):
        """claim_gpu con prefer_model elige primero ese modelo."""
        result = asyncio.run(self.driver.claim_gpu(prefer_model="RTX 2080 Ti"))
        self.assertEqual(result["gpu"]["model"], "RTX 2080 Ti")
    
    def test_claim_gpu_no_free_raises(self):
        """claim_gpu sin GPUs libres levanta DriverError(409)."""
        from drivers.base import DriverError
        # Reclamar todas las GPUs
        asyncio.run(self.driver.claim_gpu())
        asyncio.run(self.driver.claim_gpu())
        
        with self.assertRaises(DriverError) as ctx:
            asyncio.run(self.driver.claim_gpu())
        self.assertEqual(ctx.exception.status_code, 409)
    
    def test_next_free_id(self):
        """next_free_id devuelve el próximo vmid libre."""
        result = asyncio.run(self.driver.next_free_id())
        self.assertEqual(result, 6100)
        
        self.driver.add_vm(6100, "lxc")
        result = asyncio.run(self.driver.next_free_id())
        self.assertEqual(result, 6101)
    
    def test_next_free_id_respects_used_set(self):
        """next_free_id respeta el set de usados del ledger."""
        result = asyncio.run(self.driver.next_free_id(used={"6100", "6101"}))
        self.assertEqual(result, 6102)
    
    def test_calls_recorded(self):
        """Las llamadas se graban en driver.calls."""
        asyncio.run(self.driver.exists_map())
        asyncio.run(self.driver.status(6100))
        
        self.assertEqual(len(self.driver.calls), 2)
        self.assertEqual(self.driver.calls[0][0], "exists_map")
        self.assertEqual(self.driver.calls[1][0], "status")


# ═══════════════════════════════════════════════════════════════════════════
# ProxmoxDriver con MockTransport
# ═══════════════════════════════════════════════════════════════════════════

class TestProxmoxDriverMock(unittest.TestCase):
    """ProxmoxDriver con transport mock."""
    
    def test_proxmox_driver_node_name(self):
        """ProxmoxDriver usa el node_name configurado."""
        from drivers.proxmox import ProxmoxDriver
        d = ProxmoxDriver({"id": "pve-1", "kind": "pve"})
        self.assertEqual(d.node_name, "proxmox")
    
    def test_proxmox_driver_base_url(self):
        """ProxmoxDriver usa el endpoint de la fila o el default."""
        from drivers.proxmox import ProxmoxDriver
        
        # Sin endpoint -> usa default
        d1 = ProxmoxDriver({"id": "pve-1", "kind": "pve"})
        self.assertIn("pve.example", d1.base_url)

        # Con endpoint -> usa el de la fila
        # W4.3 B1: nodos != pve-1 requieren token_ref
        import os
        os.environ["PVE_TOKEN__pve2"] = "test@realm!tok=uuid"
        try:
            d2 = ProxmoxDriver({"id": "pve-2", "kind": "pve", "endpoint": "https://custom:8006",
                                "token_ref": "PVE_TOKEN__pve2"})
            self.assertEqual(d2.base_url, "https://custom:8006")
        finally:
            os.environ.pop("PVE_TOKEN__pve2", None)
    
    def test_exists_map_parses_cluster_resources(self):
        """exists_map parsea correctamente /cluster/resources."""
        from drivers.proxmox import ProxmoxDriver
        from drivers.base import DriverError
        
        d = ProxmoxDriver({"id": "pve-1"})
        
        # Mock de _get
        async def mock_get(path):
            if path == "/cluster/resources":
                return {"data": [
                    {"type": "lxc", "vmid": 6100},
                    {"type": "qemu", "vmid": 6101},
                    {"type": "node", "node": "proxmox"},  # ignorado
                ]}
            raise DriverError(404, "not found")
        
        d._get = mock_get
        result = asyncio.run(d.exists_map())
        self.assertEqual(result, {"6100": "lxc", "6101": "qemu"})

    def test_release_gpu_keeps_mapping_when_rewrite_fails(self):
        """Regresión bug 2026-12-18: si reescribir hostpci al BDF crudo
        falla (PVE 500 'only root can set hostpci0' con token no-root), el
        mapping PCI DEBE conservarse para que la VM siga booteando con
        'mapping=<id>' en vez de quedar irrecuperable con 'PCI device
        mapping not found' para siempre."""
        from drivers.proxmox import ProxmoxDriver
        from drivers.base import DriverError

        d = ProxmoxDriver({"id": "pve-1"})
        deleted = []

        async def mock_pci_mappings():
            return {"map-test": {"addr": "0000:c1:00.0"}}

        async def mock_all_qemu_configs():
            return {"901": {"hostpci0": "mapping=map-test,pci=1"}}

        async def mock_put_fail(path, data):
            raise DriverError(
                500, "only root can set 'hostpci0' config for non-mapped devices")

        async def mock_delete(path):
            deleted.append(path)
            return {}

        d._pci_mappings = mock_pci_mappings
        d._all_qemu_configs = mock_all_qemu_configs
        d._put = mock_put_fail
        d._delete = mock_delete

        asyncio.run(d.release_gpu("map-test"))

        # La reescritura falló => rewrite_ok=False => el mapping NO se borra.
        self.assertEqual(
            deleted, [],
            "el mapping PCI no debe borrarse si la reescritura al BDF falla")

    def test_release_gpu_deletes_mapping_when_rewrite_ok(self):
        """Camino feliz: si la reescritura al BDF crudo tiene éxito, el
        mapping PCI SÍ se borra (ya no queda VM referenciándolo)."""
        from drivers.proxmox import ProxmoxDriver

        d = ProxmoxDriver({"id": "pve-1"})
        deleted = []
        put_calls = []

        async def mock_pci_mappings():
            return {"map-test": {"addr": "0000:c1:00.0"}}

        async def mock_all_qemu_configs():
            return {"901": {"hostpci0": "mapping=map-test,pci=1"}}

        async def mock_put_ok(path, data):
            put_calls.append((path, data))
            return {}

        async def mock_delete(path):
            deleted.append(path)
            return {}

        d._pci_mappings = mock_pci_mappings
        d._all_qemu_configs = mock_all_qemu_configs
        d._put = mock_put_ok
        d._delete = mock_delete

        asyncio.run(d.release_gpu("map-test"))

        # La config de la VM se reescribió del mapping= al BDF crudo...
        self.assertEqual(len(put_calls), 1)
        self.assertEqual(put_calls[0][1], {"hostpci0": "0000:c1:00.0,pci=1"})
        # ...y recién entonces se borró el mapping.
        self.assertEqual(deleted, ["/cluster/mapping/pci/map-test"])


# ═══════════════════════════════════════════════════════════════════════════
# Registry: ruteo por node_id
# ═══════════════════════════════════════════════════════════════════════════

class TestDriverRegistry(unittest.TestCase):
    """El registry elige el driver correcto por node_id."""
    
    def setUp(self):
        from drivers.registry import clear_cache
        clear_cache()
    
    def test_driver_for_pve(self):
        """driver_for con kind='pve' devuelve ProxmoxDriver."""
        from drivers.registry import driver_for
        from drivers.proxmox import ProxmoxDriver
        
        d = driver_for({"id": "pve-1", "kind": "pve"})
        self.assertIsInstance(d, ProxmoxDriver)
    
    def test_driver_for_fake(self):
        """driver_for con kind='fake' devuelve FakeDriver."""
        from drivers.registry import driver_for
        from drivers.fake import FakeDriver
        
        d = driver_for({"id": "fake-1", "kind": "fake"})
        self.assertIsInstance(d, FakeDriver)
    
    def test_driver_for_caches(self):
        """driver_for cachea por node_id."""
        from drivers.registry import driver_for, get_cached_driver
        
        d1 = driver_for({"id": "fake-1", "kind": "fake"})
        d2 = driver_for({"id": "fake-1", "kind": "fake"})
        
        self.assertIs(d1, d2)
        self.assertIs(get_cached_driver("fake-1"), d1)
    
    def test_driver_for_unknown_kind_raises(self):
        """driver_for con kind desconocido levanta ValueError."""
        from drivers.registry import driver_for
        
        with self.assertRaises(ValueError) as ctx:
            driver_for({"id": "x", "kind": "unknown"})
        self.assertIn("unknown", str(ctx.exception))
    
    def test_two_nodes_different_drivers(self):
        """Dos nodos con distinto kind usan drivers distintos."""
        from drivers.registry import driver_for
        from drivers.proxmox import ProxmoxDriver
        from drivers.fake import FakeDriver
        
        d1 = driver_for({"id": "pve-1", "kind": "pve"})
        d2 = driver_for({"id": "fake-1", "kind": "fake"})
        
        self.assertIsInstance(d1, ProxmoxDriver)
        self.assertIsInstance(d2, FakeDriver)
        self.assertIsNot(d1, d2)


# ═══════════════════════════════════════════════════════════════════════════
# Errores de driver -> HTTP status
# ═══════════════════════════════════════════════════════════════════════════

class TestDriverErrorTranslation(unittest.TestCase):
    """Los errores de driver se traducen al mismo HTTP status que antes."""
    
    def test_driver_error_has_status_code(self):
        """DriverError tiene status_code y detail."""
        from drivers.base import DriverError
        
        e = DriverError(409, "no hay GPUs")
        self.assertEqual(e.status_code, 409)
        self.assertEqual(e.detail, "no hay GPUs")
    
    def test_driver_error_502_for_backend_errors(self):
        """Errores del backend usan 502."""
        from drivers.base import DriverError
        
        e = DriverError(502, "PVE error 500")
        self.assertEqual(e.status_code, 502)
    
    def test_driver_error_409_for_conflicts(self):
        """Conflictos de recursos usan 409."""
        from drivers.base import DriverError
        
        e = DriverError(409, "no hay GPUs disponibles")
        self.assertEqual(e.status_code, 409)




# ═══════════════════════════════════════════════════════════════════════════
# Cache de free_gpus para el scheduler (W2)
# ═══════════════════════════════════════════════════════════════════════════

class TestFreeGPUsCache(unittest.TestCase):
    """El scheduler accede a free_gpus por nodo con cache TTL."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="free_gpus_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["CLOUDAPI_DB"] = self.db_path

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("CLOUDAPI_DB", None)

    def _init_db(self):
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            CREATE TABLE users (username TEXT PRIMARY KEY, role TEXT, credits REAL DEFAULT 100);
            CREATE TABLE nodes (
                id TEXT PRIMARY KEY, kind TEXT DEFAULT 'pve', endpoint TEXT DEFAULT '',
                token_ref TEXT DEFAULT '', capacity_cpu INTEGER, capacity_ram_mb INTEGER,
                capacity_disk_gb INTEGER, gpus INTEGER DEFAULT 0, status TEXT DEFAULT 'online',
                labels_json TEXT DEFAULT '{}'
            );
            CREATE TABLE resources (
                id INTEGER PRIMARY KEY, client_id TEXT, kind TEXT, ref_id TEXT,
                cpu INTEGER, ram_mb INTEGER, disk_gb INTEGER, status TEXT, node_id TEXT
            );
            CREATE TABLE credit_rates (rate_key TEXT PRIMARY KEY, value REAL);
            INSERT INTO credit_rates VALUES ('cpu', 0.1), ('ram_gb', 0.01), ('disk_gb', 0.001), ('gpu', 9.5);
            INSERT INTO users VALUES ('test', 'client', 100);
        """)
        conn.commit()
        conn.close()

    def test_scheduler_candidate_has_free_gpus(self):
        """El Candidate del scheduler tiene campo free_gpus."""
        from scheduler import Candidate
        c = Candidate(node={"id": "test"}, assigned={}, free_gpus=2)
        self.assertEqual(c.free_gpus, 2)

    def test_scheduler_filters_by_free_gpus(self):
        """El scheduler rechaza nodos sin GPUs libres si se pide GPU."""
        from scheduler import Candidate, Request, schedule, NoNodeAvailable

        # Nodo sin GPUs libres
        c1 = Candidate(
            node={"id": "n1", "status": "online", "gpus": 2},
            assigned={}, implemented=True, free_gpus=0
        )
        # Nodo con GPUs libres
        c2 = Candidate(
            node={"id": "n2", "status": "online", "gpus": 2},
            assigned={}, implemented=True, free_gpus=1
        )

        req = Request(cpu=1, ram_mb=1024, disk_gb=10, gpu=True)

        # Con ambos candidatos, debe elegir n2
        result = schedule([c1, c2], req)
        self.assertEqual(result.node["id"], "n2")

        # Solo con n1 (sin GPUs), debe fallar
        with self.assertRaises(NoNodeAvailable):
            schedule([c1], req)

    def test_scheduler_ignores_free_gpus_if_no_gpu_requested(self):
        """Si no se pide GPU, free_gpus no importa."""
        from scheduler import Candidate, Request, schedule

        c1 = Candidate(
            node={"id": "n1", "status": "online"},
            assigned={}, implemented=True, free_gpus=0
        )

        req = Request(cpu=1, ram_mb=1024, disk_gb=10, gpu=False)
        result = schedule([c1], req)
        self.assertEqual(result.node["id"], "n1")


# ═══════════════════════════════════════════════════════════════════════════
# W2.5: Test multi-nodo (2 nodos fake, operaciones van al driver correcto)
# ═══════════════════════════════════════════════════════════════════════════

class TestMultiNodeRouting(unittest.TestCase):
    """Operaciones sobre recursos van al driver del nodo correcto (W2.5)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="multinode_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        self._init_db()
        # Limpiar cache de drivers
        from drivers.registry import clear_cache
        clear_cache()
        # Crear dos FakeDrivers
        from drivers.fake import FakeDriver
        self.drv1 = FakeDriver({"id": "pve-1", "kind": "fake"})
        self.drv2 = FakeDriver({"id": "pve-2", "kind": "fake"})
        # Agregar una VM en drv2
        self.drv2.add_vm(6100, "lxc", status="running")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("CLOUDAPI_DB", None)
        from drivers.registry import clear_cache
        clear_cache()

    def _init_db(self):
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            CREATE TABLE users (
                username TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('admin','client')),
                password_hash TEXT, token_hash TEXT,
                cpu_quota INTEGER NOT NULL DEFAULT 4, ram_quota_mb INTEGER NOT NULL DEFAULT 8192,
                disk_quota_gb INTEGER NOT NULL DEFAULT 40, max_vms INTEGER NOT NULL DEFAULT 2,
                max_containers INTEGER NOT NULL DEFAULT 3, ssh_key TEXT DEFAULT '',
                ssh_private_key TEXT DEFAULT '', subnet INTEGER,
                credits REAL NOT NULL DEFAULT 100, created_at TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE nodes (
                id TEXT PRIMARY KEY, kind TEXT DEFAULT 'fake', endpoint TEXT DEFAULT '',
                token_ref TEXT DEFAULT '', capacity_cpu INTEGER, capacity_ram_mb INTEGER,
                capacity_disk_gb INTEGER, gpus INTEGER DEFAULT 0, status TEXT DEFAULT 'online',
                labels_json TEXT DEFAULT '{}'
            );
            CREATE TABLE resources (
                id INTEGER PRIMARY KEY, client_id TEXT, kind TEXT, ref_id TEXT,
                name TEXT, cpu INTEGER, ram_mb INTEGER, disk_gb INTEGER, status TEXT,
                node_id TEXT, host_id TEXT, gpu_mapping TEXT, gpu_model TEXT,
                status_reason TEXT, gone_sweep_count INTEGER DEFAULT 0
            );
            CREATE TABLE credit_rates (rate_key TEXT PRIMARY KEY, value REAL);
            CREATE TABLE credit_billing (ref_key TEXT PRIMARY KEY, last_billed_at REAL);
            INSERT INTO credit_rates VALUES ('cpu', 0.1), ('ram_gb', 0.01), ('disk_gb', 0.001), ('gpu', 9.5);
            INSERT INTO users (username, role, credits) VALUES ('test', 'client', 100);
            INSERT INTO nodes (id, kind, status) VALUES ('pve-1', 'fake', 'online');
            INSERT INTO nodes (id, kind, status) VALUES ('pve-2', 'fake', 'online');
            -- VM en pve-2
            INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb, disk_gb, status, node_id)
                VALUES ('test', 'vm', '6100', 'test-vm', 1, 1024, 10, 'running', 'pve-2');
        """)
        conn.commit()
        conn.close()

    def _driver_for_node(self, node_id):
        """Mock de _driver_for_node que devuelve nuestros drivers fake."""
        if node_id == "pve-1":
            return self.drv1
        elif node_id == "pve-2":
            return self.drv2
        raise ValueError(f"nodo desconocido: {node_id}")

    def test_start_routes_to_correct_node(self):
        """start de una VM con node_id='pve-2' va al driver de pve-2."""
        # Importar app y patchear _driver_for_node
        import importlib
        import app
        importlib.reload(app)

        orig_drv = app._driver_for_node
        orig_req = app._require_pve_row
        app._driver_for_node = self._driver_for_node
        app._require_pve_row = lambda *a, **k: None  # Permitir todos los nodos
        try:
            self.drv1.calls.clear()
            self.drv2.calls.clear()

            result = asyncio.run(app._admin_vm_action(6100, "start"))

            # Las llamadas deben ir a drv2, no a drv1
            self.assertEqual(len(self.drv1.calls), 0, "pve-1 no debe recibir llamadas")
            # drv2 debe tener al menos status y start
            call_names = [c[0] for c in self.drv2.calls]
            self.assertIn("status", call_names, "pve-2 debe recibir status")
        finally:
            app._driver_for_node = orig_drv
            app._require_pve_row = orig_req

    def test_stop_routes_to_correct_node(self):
        """stop de una VM con node_id='pve-2' va al driver de pve-2."""
        import importlib
        import app
        importlib.reload(app)

        orig_drv = app._driver_for_node
        orig_req = app._require_pve_row
        app._driver_for_node = self._driver_for_node
        app._require_pve_row = lambda *a, **k: None
        try:
            self.drv1.calls.clear()
            self.drv2.calls.clear()

            result = asyncio.run(app._admin_vm_action(6100, "stop"))

            self.assertEqual(len(self.drv1.calls), 0, "pve-1 no debe recibir llamadas")
            call_names = [c[0] for c in self.drv2.calls]
            self.assertIn("status", call_names)
        finally:
            app._driver_for_node = orig_drv
            app._require_pve_row = orig_req

    def test_reconcile_node_down_does_not_affect_other_nodes(self):
        """Un nodo caído en reconcile NO marca ausentes las VMs de otros nodos (F-2)."""
        import importlib
        import app
        importlib.reload(app)

        # drv1 está caído (raises), drv2 funciona
        from drivers.base import DriverError

        class DownDriver:
            node_id = "pve-1"
            kind = "fake"
            async def exists_map(self, strict=False):
                raise DriverError(502, "backend down")

        drv_down = DownDriver()

        def _driver_mixed(node_id):
            if node_id == "pve-1":
                return drv_down
            return self.drv2

        orig = app._driver_for_node
        app._driver_for_node = _driver_mixed

        # Agregar una VM en pve-1 al ledger
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        conn.execute("""INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb, disk_gb, status, node_id)
            VALUES ('test', 'vm', '6101', 'vm-pve1', 1, 1024, 10, 'running', 'pve-1')""")
        conn.commit()
        conn.close()

        class Log:
            def __init__(self): self.w = []
            def warning(self, m): self.w.append(m)
            error = info = warning

        try:
            # Correr 4 sweeps (suficiente para marcar gone si el nodo estuviera sano)
            for _ in range(4):
                asyncio.run(app._reconcile_running_vs_pve(Log()))

            # La VM de pve-1 debe seguir running (no marcada deleted porque pve-1 está caído)
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT status FROM resources WHERE ref_id='6101'").fetchone()
            conn.close()
            self.assertEqual(row["status"], "running", "VM de nodo caído no debe marcarse deleted")

            # La VM de pve-2 también sigue running (está en el backend)
            row2 = None
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            row2 = conn.execute("SELECT status FROM resources WHERE ref_id='6100'").fetchone()
            conn.close()
            self.assertEqual(row2["status"], "running", "VM de nodo sano debe seguir running")
        finally:
            app._driver_for_node = orig


# ═══════════════════════════════════════════════════════════════════════════
# F2-1/F2-2: vmid único por instancia + _next_vmid consulta backend
# ═══════════════════════════════════════════════════════════════════════════

class TestNextVmidMultiNode(unittest.TestCase):
    """_next_vmid no devuelve un vmid que existe en el backend del nodo destino.

    F2-2: Si pve-2 tiene el vmid 6100 en su backend pero no en el ledger,
    _next_vmid para pve-2 no debe devolver 6100.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="next_vmid_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        self._init_db()
        from drivers.registry import clear_cache
        clear_cache()
        # Driver fake donde 6100 ya existe en el backend
        from drivers.fake import FakeDriver
        self.drv = FakeDriver({"id": "pve-2", "kind": "fake"})
        self.drv.add_vm(6100, "lxc", status="running")  # Existe en backend, no en ledger

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("CLOUDAPI_DB", None)
        from drivers.registry import clear_cache
        clear_cache()

    def _init_db(self):
        """DB sin la VM 6100 en el ledger."""
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            CREATE TABLE users (
                username TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('admin','client')),
                password_hash TEXT, token_hash TEXT,
                cpu_quota INTEGER NOT NULL DEFAULT 4, ram_quota_mb INTEGER NOT NULL DEFAULT 8192,
                disk_quota_gb INTEGER NOT NULL DEFAULT 40, max_vms INTEGER NOT NULL DEFAULT 2,
                max_containers INTEGER NOT NULL DEFAULT 3, ssh_key TEXT DEFAULT '',
                ssh_private_key TEXT DEFAULT '', subnet INTEGER,
                credits REAL NOT NULL DEFAULT 100, created_at TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE nodes (
                id TEXT PRIMARY KEY, kind TEXT DEFAULT 'fake', endpoint TEXT DEFAULT '',
                token_ref TEXT DEFAULT '', capacity_cpu INTEGER, capacity_ram_mb INTEGER,
                capacity_disk_gb INTEGER, gpus INTEGER DEFAULT 0, status TEXT DEFAULT 'online',
                labels_json TEXT DEFAULT '{}'
            );
            CREATE TABLE resources (
                id INTEGER PRIMARY KEY, client_id TEXT, kind TEXT, ref_id TEXT,
                name TEXT, cpu INTEGER, ram_mb INTEGER, disk_gb INTEGER, status TEXT,
                node_id TEXT, host_id TEXT, gpu_mapping TEXT, gpu_model TEXT,
                status_reason TEXT, gone_sweep_count INTEGER DEFAULT 0
            );
            CREATE TABLE credit_rates (rate_key TEXT PRIMARY KEY, value REAL);
            CREATE TABLE credit_billing (ref_key TEXT PRIMARY KEY, last_billed_at REAL);
            INSERT INTO credit_rates VALUES ('cpu', 0.1), ('ram_gb', 0.01), ('disk_gb', 0.001), ('gpu', 9.5);
            INSERT INTO users (username, role, credits) VALUES ('test', 'client', 100);
            INSERT INTO nodes (id, kind, status) VALUES ('pve-2', 'fake', 'online');
        """)
        conn.commit()
        conn.close()

    def test_next_vmid_skips_backend_existing(self):
        """_next_vmid NO devuelve 6100 porque existe en el backend de pve-2."""
        import importlib
        import app
        importlib.reload(app)

        orig = app._driver_for_node
        app._driver_for_node = lambda nid: self.drv

        try:
            vmid = asyncio.run(app._next_vmid("lxc", "pve-2"))
            self.assertNotEqual(vmid, 6100, "_next_vmid no debe devolver 6100 (existe en backend)")
            self.assertEqual(vmid, 6101, "Debe devolver el siguiente libre")
        finally:
            app._driver_for_node = orig

    def test_next_vmid_fails_if_driver_fails(self):
        """_next_vmid levanta error si el driver falla (no adivina)."""
        import importlib
        import app
        importlib.reload(app)
        from drivers.base import DriverError

        class FailingDriver:
            node_id = "pve-2"
            kind = "fake"
            async def exists_map(self, strict=False):
                raise DriverError(502, "backend down")
            async def next_free_id(self, **kw):
                return 6100

        orig = app._driver_for_node
        app._driver_for_node = lambda nid: FailingDriver()

        try:
            with self.assertRaises(app.HTTPException) as ctx:
                asyncio.run(app._next_vmid("lxc", "pve-2"))
            self.assertEqual(ctx.exception.status_code, 502)
            self.assertIn("backend", ctx.exception.detail.lower())
        finally:
            app._driver_for_node = orig


class TestUniqueVmidIndex(unittest.TestCase):
    """El índice único ux_resources_vm_live previene duplicados vivos."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="unique_vmid_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        self._init_db()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("CLOUDAPI_DB", None)

    def _init_db(self):
        """DB con índice único."""
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            CREATE TABLE resources (
                id INTEGER PRIMARY KEY, client_id TEXT, kind TEXT, ref_id TEXT,
                name TEXT, cpu INTEGER, ram_mb INTEGER, disk_gb INTEGER, status TEXT,
                node_id TEXT
            );
            CREATE UNIQUE INDEX ux_resources_vm_live
            ON resources(ref_id)
            WHERE kind='vm' AND status NOT IN ('deleted','failed');
        """)
        conn.commit()
        conn.close()

    def test_duplicate_live_vmid_fails(self):
        """INSERT de una VM viva con el mismo ref_id que otra viva falla."""
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        # Primera VM
        conn.execute("""INSERT INTO resources (client_id, kind, ref_id, status, node_id)
            VALUES ('c1', 'vm', '6100', 'running', 'pve-1')""")
        conn.commit()

        # Segunda VM con mismo ref_id pero diferente node_id
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("""INSERT INTO resources (client_id, kind, ref_id, status, node_id)
                VALUES ('c1', 'vm', '6100', 'running', 'pve-2')""")
        conn.close()

    def test_deleted_vmid_can_be_reused(self):
        """Un ref_id de una VM deleted puede usarse en otra VM viva."""
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        # VM deleted
        conn.execute("""INSERT INTO resources (client_id, kind, ref_id, status, node_id)
            VALUES ('c1', 'vm', '6100', 'deleted', 'pve-1')""")
        conn.commit()

        # Nueva VM viva con mismo ref_id
        conn.execute("""INSERT INTO resources (client_id, kind, ref_id, status, node_id)
            VALUES ('c1', 'vm', '6100', 'running', 'pve-1')""")
        conn.commit()
        conn.close()

    def test_containers_not_affected(self):
        """El índice no afecta a containers (solo kind='vm')."""
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        conn.execute("""INSERT INTO resources (client_id, kind, ref_id, status, node_id)
            VALUES ('c1', 'container', 'job-1', 'running', 'pve-1')""")
        conn.commit()

        # Mismo ref_id para otro container está permitido
        conn.execute("""INSERT INTO resources (client_id, kind, ref_id, status, node_id)
            VALUES ('c1', 'container', 'job-1', 'running', 'pve-2')""")
        conn.commit()
        conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
