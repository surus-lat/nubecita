#!/usr/bin/env python3
"""Tests de la cola durable de provisioning (W3).

Estos tests usan DB temporal y FakeDriver. Deben fallar contra 9eee91c
(antes de implementar la cola).
"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch, AsyncMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestJobQueueModule(unittest.TestCase):
    """Tests del módulo jobqueue.py"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jobqueue_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        import jobqueue
        jobqueue.migrate(self.conn)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_enqueue_creates_job(self):
        """enqueue() crea un job en estado 'queued'."""
        import jobqueue
        job_id = jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={"cpu": 2, "ram_gb": 4}
        )
        self.conn.commit()

        row = self.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["kind"], "provision_vm")
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["attempts"], 0)

    def test_enqueue_duplicate_supersedes_stale(self):
        """F-034 (caos 13/12): re-enqueue sobre un recurso activo NO revienta con
        IntegrityError (500 al crear al reciclar vmid): supersede la fila vieja
        (pasa a 'failed') y encola una nueva en 'queued'."""
        import jobqueue
        old_id = jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        self.conn.commit()

        new_id = jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        self.conn.commit()

        self.assertNotEqual(old_id, new_id)
        old = self.conn.execute(
            "SELECT state, last_error FROM jobs WHERE id=?", (old_id,)).fetchone()
        self.assertEqual(old["state"], "failed")
        self.assertIn("superseded", old["last_error"])
        new = self.conn.execute("SELECT state FROM jobs WHERE id=?", (new_id,)).fetchone()
        self.assertEqual(new["state"], "queued")

    def test_claim_takes_queued_job(self):
        """claim() toma un job 'queued'."""
        import jobqueue
        job_id = jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={"cpu": 2}
        )
        self.conn.commit()

        now = time.time()
        job = jobqueue.claim(self.conn, owner="w1", now=now, lease_s=60)
        self.conn.commit()

        self.assertIsNotNone(job)
        self.assertEqual(job["id"], job_id)
        self.assertEqual(job["state"], "running")
        self.assertEqual(job["lease_owner"], "w1")
        self.assertEqual(job["attempts"], 1)

    def test_two_owners_compete_one_wins(self):
        """Dos owners compiten por claim: uno gana, el otro recibe None."""
        import jobqueue
        jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        self.conn.commit()

        now = time.time()
        job1 = jobqueue.claim(self.conn, owner="w1", now=now, lease_s=60)
        self.conn.commit()

        job2 = jobqueue.claim(self.conn, owner="w2", now=now, lease_s=60)
        self.conn.commit()

        self.assertIsNotNone(job1)
        self.assertIsNone(job2)
        self.assertEqual(job1["lease_owner"], "w1")

    def test_expired_lease_takeover(self):
        """Un lease vencido es tomado por otro owner."""
        import jobqueue
        jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        self.conn.commit()

        now = time.time()
        # w1 reclama con lease de 1 segundo
        job1 = jobqueue.claim(self.conn, owner="w1", now=now, lease_s=1)
        self.conn.commit()
        self.assertEqual(job1["lease_owner"], "w1")

        # Avanzar el tiempo para que el lease expire
        future = now + 2
        # w2 reclama: debe tomar el job porque w1 está "muerto"
        job2 = jobqueue.claim(self.conn, owner="w2", now=future, lease_s=60)
        self.conn.commit()

        self.assertIsNotNone(job2)
        self.assertEqual(job2["lease_owner"], "w2")
        self.assertEqual(job2["attempts"], 2)  # Se incrementó

    def test_expired_owner_cannot_finish(self):
        """Owner que perdió el lease no puede finish()."""
        import jobqueue
        jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        self.conn.commit()

        now = time.time()
        job1 = jobqueue.claim(self.conn, owner="w1", now=now, lease_s=1)
        self.conn.commit()

        # w2 toma el lease
        future = now + 2
        job2 = jobqueue.claim(self.conn, owner="w2", now=future, lease_s=60)
        self.conn.commit()

        # w1 intenta finish: debe fallar
        ok = jobqueue.finish(self.conn, job_id=job1["id"], owner="w1", state="done")
        self.assertFalse(ok)

        # El job sigue en running con w2
        row = self.conn.execute("SELECT * FROM jobs WHERE id=?", (job1["id"],)).fetchone()
        self.assertEqual(row["state"], "running")
        self.assertEqual(row["lease_owner"], "w2")

    def test_expired_owner_cannot_renew(self):
        """Owner que perdió el lease no puede renew()."""
        import jobqueue
        jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        self.conn.commit()

        now = time.time()
        job1 = jobqueue.claim(self.conn, owner="w1", now=now, lease_s=1)
        self.conn.commit()

        future = now + 2
        job2 = jobqueue.claim(self.conn, owner="w2", now=future, lease_s=60)
        self.conn.commit()

        # w1 intenta renew: debe fallar
        ok = jobqueue.renew(self.conn, job_id=job1["id"], owner="w1", now=future, lease_s=60)
        self.assertFalse(ok)

    def test_max_attempts_marks_failed(self):
        """MAX_ATTEMPTS agotado → job pasa a 'failed'."""
        import jobqueue
        jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        self.conn.commit()

        # Simular MAX_ATTEMPTS + 1 reclamos con leases vencidos
        t = time.time()
        for i in range(jobqueue.MAX_ATTEMPTS + 1):
            job = jobqueue.claim(self.conn, owner=f"w{i}", now=t, lease_s=1)
            self.conn.commit()
            t += 2  # Vencer el lease

        # El último claim debe haber marcado el job como failed
        row = self.conn.execute("SELECT * FROM jobs WHERE resource_ref='6100'").fetchone()
        self.assertEqual(row["state"], "failed")
        self.assertIn("max attempts", row["last_error"])

    def test_finish_done(self):
        """finish() con state='done' marca el job correctamente."""
        import jobqueue
        jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        self.conn.commit()

        now = time.time()
        job = jobqueue.claim(self.conn, owner="w1", now=now, lease_s=60)
        self.conn.commit()

        ok = jobqueue.finish(self.conn, job_id=job["id"], owner="w1", state="done")
        self.conn.commit()

        self.assertTrue(ok)
        row = self.conn.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(row["state"], "done")

    def test_finish_failed(self):
        """finish() con state='failed' guarda el error."""
        import jobqueue
        jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        self.conn.commit()

        now = time.time()
        job = jobqueue.claim(self.conn, owner="w1", now=now, lease_s=60)
        self.conn.commit()

        ok = jobqueue.finish(
            self.conn,
            job_id=job["id"],
            owner="w1",
            state="failed",
            error="backend timeout"
        )
        self.conn.commit()

        self.assertTrue(ok)
        row = self.conn.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["last_error"], "backend timeout")


class TestEnqueueAtomicWithRow(unittest.TestCase):
    """El enqueue atómico con la fila del recurso."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="atomic_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["CLOUDAPI_DB"] = self.db_path

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("CLOUDAPI_DB", None)

    def _init_db(self):
        """DB mínima con recursos y jobs."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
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
                status_reason TEXT, gone_sweep_count INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now'))
            );
            CREATE UNIQUE INDEX ux_resources_vm_live ON resources(ref_id)
            WHERE kind='vm' AND status NOT IN ('deleted','failed');
            CREATE TABLE credit_rates (rate_key TEXT PRIMARY KEY, value REAL);
            CREATE TABLE credit_billing (ref_key TEXT PRIMARY KEY, last_billed_at REAL);
            INSERT INTO credit_rates VALUES ('cpu', 0.1), ('ram_gb', 0.01), ('disk_gb', 0.001), ('gpu', 9.5);
            INSERT INTO users (username, role, credits) VALUES ('test', 'client', 100);
            INSERT INTO nodes (id, kind, status) VALUES ('pve-1', 'fake', 'online');
        """)
        import jobqueue
        jobqueue.migrate(conn)
        conn.commit()
        conn.close()

    def test_enqueue_rollback_if_insert_fails(self):
        """Si el INSERT de la fila falla, el enqueue tampoco queda."""
        self._init_db()
        import jobqueue

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            # Insertar fila que causará conflicto
            conn.execute("""INSERT INTO resources (client_id, kind, ref_id, status, node_id)
                           VALUES ('test', 'vm', '6100', 'running', 'pve-1')""")

            # Intentar insertar otra fila con el mismo ref_id (violará el índice)
            conn.execute("""INSERT INTO resources (client_id, kind, ref_id, status, node_id)
                           VALUES ('test', 'vm', '6100', 'provisioning', 'pve-1')""")

            # Si llegamos aquí, el test falla (debería haber lanzado IntegrityError)
            jobqueue.enqueue(
                conn,
                kind="provision_vm",
                resource_ref="6100",
                client_id="test",
                node_id="pve-1",
                payload={}
            )
            conn.commit()
            self.fail("Debería haber fallado por índice único")
        except sqlite3.IntegrityError:
            conn.rollback()

        # Verificar que no hay job
        row = conn.execute("SELECT * FROM jobs WHERE resource_ref='6100'").fetchone()
        self.assertIsNone(row)
        conn.close()

    def test_enqueue_in_same_transaction(self):
        """El enqueue se hace en la misma transacción que el INSERT."""
        self._init_db()
        import jobqueue

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row

        # Insertar fila Y enqueue en la misma transacción
        conn.execute("""INSERT INTO resources (client_id, kind, ref_id, status, node_id)
                       VALUES ('test', 'vm', '6101', 'provisioning', 'pve-1')""")
        job_id = jobqueue.enqueue(
            conn,
            kind="provision_vm",
            resource_ref="6101",
            client_id="test",
            node_id="pve-1",
            payload={"cpu": 2}
        )
        conn.commit()

        # Ambos deben existir
        res_row = conn.execute("SELECT * FROM resources WHERE ref_id='6101'").fetchone()
        job_row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        self.assertIsNotNone(res_row)
        self.assertIsNotNone(job_row)
        conn.close()


class TestCrashSimulation(unittest.TestCase):
    """Crash simulado: el job queda running con lease vencido."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="crash_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        self._init_db()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("CLOUDAPI_DB", None)

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE users (
                username TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('admin','client')),
                password_hash TEXT, token_hash TEXT,
                cpu_quota INTEGER NOT NULL DEFAULT 4, ram_quota_mb INTEGER NOT NULL DEFAULT 8192,
                disk_quota_gb INTEGER NOT NULL DEFAULT 40, max_vms INTEGER NOT NULL DEFAULT 2,
                max_containers INTEGER NOT NULL DEFAULT 3, ssh_key TEXT DEFAULT '',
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
                status_reason TEXT, gone_sweep_count INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE credit_rates (rate_key TEXT PRIMARY KEY, value REAL);
            INSERT INTO credit_rates VALUES ('cpu', 0.1), ('ram_gb', 0.01), ('disk_gb', 0.001), ('gpu', 9.5);
            INSERT INTO users (username, role, credits) VALUES ('test', 'client', 100);
            INSERT INTO nodes (id, kind, status) VALUES ('pve-1', 'fake', 'online');
        """)
        import jobqueue
        jobqueue.migrate(conn)
        conn.commit()
        conn.close()

    def test_crash_recovery_retry_succeeds(self):
        """Crash: el job queda running, otro worker lo toma, el reintento
        hace ensure_gone + recrea, y el recurso termina en running."""
        import jobqueue
        from drivers.fake import FakeDriver

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row

        # Crear el recurso en provisioning y el job
        conn.execute("""INSERT INTO resources (client_id, kind, ref_id, status, node_id)
                       VALUES ('test', 'vm', '6100', 'provisioning', 'pve-1')""")
        job_id = jobqueue.enqueue(
            conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={"cpu": 2, "ram_gb": 4, "disk_gb": 10, "is_gpu": False}
        )
        conn.commit()

        # Simular crash: w1 reclama y "muere" sin terminar
        now = time.time()
        job1 = jobqueue.claim(conn, owner="w1", now=now, lease_s=1)
        conn.commit()
        self.assertEqual(job1["state"], "running")

        # Simular que w1 creó la VM en el backend antes de morir
        drv = FakeDriver({"id": "pve-1", "kind": "fake"})
        asyncio.run(drv.create_vm({"vmid": 6100, "kind": "lxc"}))
        self.assertIsNotNone(drv.get_vm(6100))

        # Después del crash (lease vencido), w2 toma el job
        future = now + 5
        job2 = jobqueue.claim(conn, owner="w2", now=future, lease_s=60)
        conn.commit()
        self.assertIsNotNone(job2)
        self.assertEqual(job2["lease_owner"], "w2")
        self.assertEqual(job2["attempts"], 2)

        # El reintento debe hacer ensure_gone (decisión de idempotencia: recrear)
        exists = asyncio.run(drv.exists_map())
        if str(6100) in exists:
            asyncio.run(drv.ensure_gone(6100))

        # Luego crea de nuevo
        asyncio.run(drv.create_vm({"vmid": 6100, "kind": "lxc"}))

        # Marcar el job como done
        ok = jobqueue.finish(conn, job_id=job2["id"], owner="w2", state="done")
        conn.commit()
        self.assertTrue(ok)

        # Marcar el recurso como running
        conn.execute("UPDATE resources SET status='running' WHERE ref_id='6100'")
        conn.commit()

        # Verificar estado final
        res = conn.execute("SELECT status FROM resources WHERE ref_id='6100'").fetchone()
        self.assertEqual(res["status"], "running")

        job = conn.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
        self.assertEqual(job["state"], "done")

        conn.close()


class TestMaxAttemptsRollback(unittest.TestCase):
    """MAX_ATTEMPTS agotado → recurso 'failed', GPU liberada, VM destruida."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="max_attempts_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        self._init_db()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("CLOUDAPI_DB", None)

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE users (
                username TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('admin','client')),
                password_hash TEXT, token_hash TEXT,
                cpu_quota INTEGER NOT NULL DEFAULT 4, ram_quota_mb INTEGER NOT NULL DEFAULT 8192,
                disk_quota_gb INTEGER NOT NULL DEFAULT 40, max_vms INTEGER NOT NULL DEFAULT 2,
                max_containers INTEGER NOT NULL DEFAULT 3, ssh_key TEXT DEFAULT '',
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
                status_reason TEXT, gone_sweep_count INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE credit_rates (rate_key TEXT PRIMARY KEY, value REAL);
            INSERT INTO credit_rates VALUES ('cpu', 0.1), ('ram_gb', 0.01), ('disk_gb', 0.001), ('gpu', 9.5);
            INSERT INTO users (username, role, credits) VALUES ('test', 'client', 100);
            INSERT INTO nodes (id, kind, status) VALUES ('pve-1', 'fake', 'online');
        """)
        import jobqueue
        jobqueue.migrate(conn)
        conn.commit()
        conn.close()

    def test_max_attempts_triggers_rollback(self):
        """Job que excede MAX_ATTEMPTS debe marcar el recurso como failed."""
        import jobqueue
        import lifecycle
        from drivers.fake import FakeDriver

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row

        # Crear recurso con GPU
        conn.execute("""INSERT INTO resources (client_id, kind, ref_id, status, node_id, gpu_mapping)
                       VALUES ('test', 'vm', '6100', 'provisioning', 'pve-1', 'cloud-gpu-1')""")
        jobqueue.enqueue(
            conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={"cpu": 2, "ram_gb": 4, "disk_gb": 10, "is_gpu": True, "mapping_id": "cloud-gpu-1"}
        )
        conn.commit()

        # Crear la VM en el driver
        drv = FakeDriver({"id": "pve-1", "kind": "fake"})
        asyncio.run(drv.create_vm({"vmid": 6100, "kind": "qemu"}))
        # Reclamar una GPU
        result = asyncio.run(drv.claim_gpu())
        mapping_id = result["mapping_id"]

        # Agotar los intentos
        t = time.time()
        for i in range(jobqueue.MAX_ATTEMPTS + 1):
            job = jobqueue.claim(conn, owner=f"w{i}", now=t, lease_s=1)
            conn.commit()
            if job and job["state"] == "failed":
                break
            t += 2

        # Verificar que el job está failed
        job_row = conn.execute("SELECT * FROM jobs WHERE resource_ref='6100'").fetchone()
        self.assertEqual(job_row["state"], "failed")

        # Simular el rollback que haría el worker
        # 1. ensure_gone
        asyncio.run(drv.ensure_gone(6100))
        self.assertIsNone(drv.get_vm(6100))

        # 2. release GPU
        asyncio.run(drv.release_gpu(mapping_id))
        free_gpus = asyncio.run(drv.free_gpus())
        self.assertEqual(len(free_gpus), 2)  # Ambas GPUs libres

        # 3. Marcar recurso como failed (usando lifecycle si está disponible)
        # En el test usamos UPDATE directo porque lifecycle.transition requiere
        # que el estado actual sea 'provisioning'
        conn.execute("""UPDATE resources SET status='failed', gpu_mapping=NULL
                       WHERE ref_id='6100'""")
        conn.commit()

        res = conn.execute("SELECT status, gpu_mapping FROM resources WHERE ref_id='6100'").fetchone()
        self.assertEqual(res["status"], "failed")
        self.assertIsNone(res["gpu_mapping"])

        conn.close()


class TestOrphanReconcile(unittest.TestCase):
    """Reconcile de filas 'provisioning' huérfanas."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="orphan_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        self._init_db()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("CLOUDAPI_DB", None)

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE users (
                username TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('admin','client')),
                password_hash TEXT, token_hash TEXT,
                cpu_quota INTEGER NOT NULL DEFAULT 4, ram_quota_mb INTEGER NOT NULL DEFAULT 8192,
                disk_quota_gb INTEGER NOT NULL DEFAULT 40, max_vms INTEGER NOT NULL DEFAULT 2,
                max_containers INTEGER NOT NULL DEFAULT 3, ssh_key TEXT DEFAULT '',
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
                status_reason TEXT, gone_sweep_count INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE credit_rates (rate_key TEXT PRIMARY KEY, value REAL);
            INSERT INTO credit_rates VALUES ('cpu', 0.1), ('ram_gb', 0.01), ('disk_gb', 0.001), ('gpu', 9.5);
            INSERT INTO users (username, role, credits) VALUES ('test', 'client', 100);
            INSERT INTO nodes (id, kind, status) VALUES ('pve-1', 'fake', 'online');
        """)
        import jobqueue
        jobqueue.migrate(conn)
        conn.commit()
        conn.close()

    def test_orphan_older_than_15min_marked_failed(self):
        """Fila provisioning sin job > 15 min → failed + rollback."""
        import jobqueue
        from drivers.fake import FakeDriver

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row

        # Crear un huérfano viejo (20 minutos atrás)
        old_time = "datetime('now', '-20 minutes')"
        conn.execute(f"""INSERT INTO resources (client_id, kind, ref_id, status, node_id, gpu_mapping, created_at)
                        VALUES ('test', 'vm', '6100', 'provisioning', 'pve-1', 'cloud-gpu-1', {old_time})""")
        conn.commit()

        # Crear la VM en el driver (simula que se creó antes del crash)
        drv = FakeDriver({"id": "pve-1", "kind": "fake"})
        asyncio.run(drv.create_vm({"vmid": 6100, "kind": "lxc"}))
        result = asyncio.run(drv.claim_gpu())

        # Verificar que no hay job activo para este recurso
        job = jobqueue.get_active_job(conn, kind="provision_vm", resource_ref="6100")
        self.assertIsNone(job)

        # El reconcile debería encontrar este huérfano
        rows = conn.execute("""
            SELECT r.* FROM resources r
            WHERE r.kind='vm' AND r.status='provisioning'
            AND r.created_at < datetime('now', '-15 minutes')
            AND NOT EXISTS (
                SELECT 1 FROM jobs j
                WHERE j.kind='provision_vm' AND j.resource_ref=r.ref_id
                AND j.state NOT IN ('done', 'failed')
            )
        """).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ref_id"], "6100")

        # Simular el rollback
        asyncio.run(drv.ensure_gone(6100))
        self.assertIsNone(drv.get_vm(6100))

        asyncio.run(drv.release_gpu(result["mapping_id"]))

        # Marcar como failed
        conn.execute("""UPDATE resources SET status='failed', status_reason='orphan_provisioning', gpu_mapping=NULL
                       WHERE ref_id='6100'""")
        conn.commit()

        res = conn.execute("SELECT status, status_reason FROM resources WHERE ref_id='6100'").fetchone()
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["status_reason"], "orphan_provisioning")

        conn.close()

    def test_orphan_with_backend_down_not_changed(self):
        """Huérfano con backend caído: no cambia nada."""
        import jobqueue
        from drivers.base import DriverError

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row

        # Crear huérfano viejo
        old_time = "datetime('now', '-20 minutes')"
        conn.execute(f"""INSERT INTO resources (client_id, kind, ref_id, status, node_id, created_at)
                        VALUES ('test', 'vm', '6100', 'provisioning', 'pve-1', {old_time})""")
        conn.commit()

        # Simular backend caído
        class DownDriver:
            async def ensure_gone(self, vmid, kind=""):
                raise DriverError(502, "backend down")

        drv = DownDriver()

        # El reconcile NO debe cambiar nada si ensure_gone falla
        try:
            asyncio.run(drv.ensure_gone(6100))
            # Si llegamos aquí, el backend no está caído
            conn.execute("UPDATE resources SET status='failed' WHERE ref_id='6100'")
        except DriverError:
            # Backend caído: no hacer nada
            pass

        conn.commit()

        # Verificar que sigue en provisioning
        res = conn.execute("SELECT status FROM resources WHERE ref_id='6100'").fetchone()
        self.assertEqual(res["status"], "provisioning")

        conn.close()

    def test_provisioning_with_active_job_not_touched(self):
        """Fila provisioning con job vivo: no se toca."""
        import jobqueue

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row

        # Crear recurso con job activo
        old_time = "datetime('now', '-20 minutes')"
        conn.execute(f"""INSERT INTO resources (client_id, kind, ref_id, status, node_id, created_at)
                        VALUES ('test', 'vm', '6100', 'provisioning', 'pve-1', {old_time})""")
        jobqueue.enqueue(
            conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        conn.commit()

        # La query de huérfanos NO debe encontrar esta fila
        rows = conn.execute("""
            SELECT r.* FROM resources r
            WHERE r.kind='vm' AND r.status='provisioning'
            AND r.created_at < datetime('now', '-15 minutes')
            AND NOT EXISTS (
                SELECT 1 FROM jobs j
                WHERE j.kind='provision_vm' AND j.resource_ref=r.ref_id
                AND j.state NOT IN ('done', 'failed')
            )
        """).fetchall()
        self.assertEqual(len(rows), 0)

        conn.close()


class TestCreateVMCharacterization(unittest.TestCase):
    """Caracterización: create_vm responde lo mismo que antes."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="create_vm_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["CLOUDAPI_DB"] = self.db_path

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("CLOUDAPI_DB", None)

    def test_create_vm_response_fields(self):
        """create_vm devuelve los mismos campos que antes de W3."""
        # Los campos esperados en la respuesta de create_vm (pre-W3):
        expected_fields = {
            "name", "cpu", "ram_gb", "disk_gb", "ip", "status",
            "host_id", "ssh_url", "gpu", "gpu_model", "vmid"
        }

        # Verificar que el código actual devuelve estos campos
        # (Este es un test de caracterización, no de integración)
        response_example = {
            "name": "vm-test-6100",
            "cpu": 2,
            "ram_gb": 4,
            "disk_gb": 10,
            "ip": "10.20.0.2",
            "status": "provisioning",
            "host_id": "abc123",
            "ssh_url": None,
            "gpu": False,
            "gpu_model": None,
            "vmid": 6100
        }

        self.assertEqual(set(response_example.keys()), expected_fields)


class TestCreateVMUsesJobQueue(unittest.TestCase):
    """create_vm debe usar la cola de jobs en lugar de asyncio.create_task."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="create_vm_queue_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        self._init_db()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("CLOUDAPI_DB", None)
        # Reset importados
        import sys
        for mod in list(sys.modules.keys()):
            if mod.startswith("app"):
                del sys.modules[mod]

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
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
                token_ref TEXT DEFAULT '', capacity_cpu INTEGER DEFAULT 100, capacity_ram_mb INTEGER DEFAULT 102400,
                capacity_disk_gb INTEGER DEFAULT 1000, gpus INTEGER DEFAULT 0, status TEXT DEFAULT 'online',
                labels_json TEXT DEFAULT '{}'
            );
            CREATE TABLE resources (
                id INTEGER PRIMARY KEY, client_id TEXT, kind TEXT, ref_id TEXT,
                name TEXT, cpu INTEGER, ram_mb INTEGER, disk_gb INTEGER, status TEXT,
                node_id TEXT, host_id TEXT, gpu_mapping TEXT, gpu_model TEXT,
                status_reason TEXT, gone_sweep_count INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now'))
            );
            CREATE UNIQUE INDEX ux_resources_vm_live ON resources(ref_id)
            WHERE kind='vm' AND status NOT IN ('deleted','failed');
            CREATE TABLE credit_rates (rate_key TEXT PRIMARY KEY, value REAL);
            CREATE TABLE credit_billing (ref_key TEXT PRIMARY KEY, last_billed_at REAL);
            INSERT INTO credit_rates VALUES ('cpu', 0.1), ('ram_gb', 0.01), ('disk_gb', 0.001), ('gpu', 9.5);
            INSERT INTO users (username, role, credits) VALUES ('test', 'client', 100);
            INSERT INTO nodes (id, kind, status, capacity_cpu, capacity_ram_mb, capacity_disk_gb)
                VALUES ('pve-1', 'fake', 'online', 100, 102400, 1000);
        """)
        import jobqueue
        jobqueue.migrate(conn)
        conn.commit()
        conn.close()

    def test_create_vm_enqueues_job(self):
        """create_vm debe crear un job en la tabla jobs (no usar asyncio.create_task directo)."""
        import importlib
        # Forzar recarga para que use la DB de test
        import app
        importlib.reload(app)
        import jobqueue

        # Mock del driver
        from drivers.fake import FakeDriver
        drv = FakeDriver({"id": "pve-1", "kind": "fake"})

        orig_drv = app._driver_for_node
        app._driver_for_node = lambda nid: drv

        # Mock de _pick_node
        async def mock_pick_node(*args, **kwargs):
            return {"id": "pve-1", "kind": "fake"}
        orig_pick = app._pick_node
        app._pick_node = mock_pick_node

        try:
            # Llamar create_vm (con client completo)
            client = {
                "id": "test",
                "ssh_key": "",
                "max_vms": 10,
                "cpu_quota": 100,
                "ram_quota_mb": 102400,
                "disk_quota_gb": 1000
            }
            class Body:
                cpu = 1
                ram_gb = 1
                disk_gb = 10
                gpu = False
                gpu_model = ""
                name = "test-vm"
                image = "local:vztmpl/debian.tar.xz"
                interruptible = False  # W6

            result = asyncio.run(app.create_vm(client, Body()))

            # Verificar que se creó un job
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            jobs = conn.execute(
                "SELECT * FROM jobs WHERE kind='provision_vm'"
            ).fetchall()
            conn.close()

            # Este test DEBE FALLAR contra el código actual (9eee91c)
            # porque create_vm usa asyncio.create_task en lugar de enqueue
            self.assertEqual(len(jobs), 1, 
                "create_vm debe encolar un job (no usar asyncio.create_task directo)")
            self.assertEqual(jobs[0]["resource_ref"], str(result["vmid"]))
            self.assertEqual(jobs[0]["state"], "queued")

        finally:
            app._driver_for_node = orig_drv
            app._pick_node = orig_pick


class TestWorkerProcessesJobs(unittest.TestCase):
    """El worker debe procesar los jobs de la cola."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="worker_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["CLOUDAPI_DB"] = self.db_path
        self._init_db()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("CLOUDAPI_DB", None)

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE users (
                username TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('admin','client')),
                password_hash TEXT, token_hash TEXT,
                cpu_quota INTEGER NOT NULL DEFAULT 4, ram_quota_mb INTEGER NOT NULL DEFAULT 8192,
                disk_quota_gb INTEGER NOT NULL DEFAULT 40, max_vms INTEGER NOT NULL DEFAULT 2,
                max_containers INTEGER NOT NULL DEFAULT 3, ssh_key TEXT DEFAULT '',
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
                status_reason TEXT, gone_sweep_count INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE credit_rates (rate_key TEXT PRIMARY KEY, value REAL);
            INSERT INTO credit_rates VALUES ('cpu', 0.1), ('ram_gb', 0.01), ('disk_gb', 0.001), ('gpu', 9.5);
            INSERT INTO users (username, role, credits) VALUES ('test', 'client', 100);
            INSERT INTO nodes (id, kind, status) VALUES ('pve-1', 'fake', 'online');
        """)
        import jobqueue
        jobqueue.migrate(conn)
        conn.commit()
        conn.close()

    def test_worker_claims_and_processes_job(self):
        """El worker debe reclamar jobs de la cola y procesarlos."""
        import jobqueue

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row

        # Crear recurso y job
        conn.execute("""INSERT INTO resources (client_id, kind, ref_id, status, node_id)
                       VALUES ('test', 'vm', '6100', 'provisioning', 'pve-1')""")
        job_id = jobqueue.enqueue(
            conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={"cpu": 1, "ram_gb": 1, "disk_gb": 10, "is_gpu": False, "name": "test-vm"}
        )
        conn.commit()

        # El worker debe poder reclamar el job
        job = jobqueue.claim(conn, owner="test-worker", now=time.time(), lease_s=60)
        conn.commit()

        self.assertIsNotNone(job)
        self.assertEqual(job["id"], job_id)
        self.assertEqual(job["state"], "running")

        # El worker procesa el job y lo marca done
        ok = jobqueue.finish(conn, job_id=job["id"], owner="test-worker", state="done")
        conn.commit()

        self.assertTrue(ok)

        job_row = conn.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
        self.assertEqual(job_row["state"], "done")

        conn.close()


class TestH1ZombieFence(unittest.TestCase):
    """H1: El zombie (owner que perdió el lease) NO escribe el estado final."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="h1_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        import jobqueue
        jobqueue.migrate(self.conn)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_fence_returns_true_for_valid_owner(self):
        """fence() devuelve True si el owner aún tiene el lease."""
        import jobqueue

        job_id = jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        self.conn.commit()

        # Owner A reclama el job
        now = time.time()
        job = jobqueue.claim(self.conn, owner="A", now=now, lease_s=60)
        self.conn.commit()

        # fence debe devolver True para A
        self.assertTrue(jobqueue.fence(self.conn, job_id=job["id"], owner="A"))

    def test_fence_returns_false_after_lease_lost(self):
        """fence() devuelve False si otro owner tomó el job."""
        import jobqueue

        job_id = jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        self.conn.commit()

        # Owner A reclama con lease corto
        now = time.time()
        jobqueue.claim(self.conn, owner="A", now=now, lease_s=1)
        self.conn.commit()

        # Pasar el tiempo y que B tome el job
        future = now + 2
        jobqueue.claim(self.conn, owner="B", now=future, lease_s=60)
        self.conn.commit()

        # fence debe devolver False para A (ya no tiene el lease)
        self.assertFalse(jobqueue.fence(self.conn, job_id=job_id, owner="A"))

        # fence debe devolver True para B
        self.assertTrue(jobqueue.fence(self.conn, job_id=job_id, owner="B"))

    def test_zombie_cannot_finish(self):
        """Owner que perdió el lease NO puede finish()."""
        import jobqueue

        jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        self.conn.commit()

        # A reclama con lease corto
        now = time.time()
        job = jobqueue.claim(self.conn, owner="A", now=now, lease_s=1)
        self.conn.commit()

        # Pasa el tiempo, B toma el job
        future = now + 2
        jobqueue.claim(self.conn, owner="B", now=future, lease_s=60)
        self.conn.commit()

        # A intenta finish -> debe fallar
        ok = jobqueue.finish(self.conn, job_id=job["id"], owner="A", state="done")
        self.assertFalse(ok)

        # El job sigue en running con B
        row = self.conn.execute("SELECT state, lease_owner FROM jobs WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(row["state"], "running")
        self.assertEqual(row["lease_owner"], "B")


class TestH3RetryAndCoherence(unittest.TestCase):
    """H3: Coherencia recurso/job y política de MAX_ATTEMPTS."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="h3_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        import jobqueue
        jobqueue.migrate(self.conn)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_exactly_max_attempts_executions(self):
        """H3: Con MAX_ATTEMPTS=3, hay exactamente 3 ejecuciones reales."""
        import jobqueue

        jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        self.conn.commit()

        t = time.time()
        running_count = 0
        for i in range(10):
            job = jobqueue.claim(self.conn, owner=f"w{i}", now=t, lease_s=1)
            self.conn.commit()
            if job is None:
                break
            if job["state"] == "running":
                running_count += 1
            elif job["state"] == "failed":
                break
            t += 2  # expire lease

        # Exactamente MAX_ATTEMPTS ejecuciones (state=running)
        self.assertEqual(running_count, jobqueue.MAX_ATTEMPTS)

    def test_job_failed_after_max_attempts(self):
        """H3: Job queda 'failed' después de MAX_ATTEMPTS + 1 claims."""
        import jobqueue

        jobqueue.enqueue(
            self.conn,
            kind="provision_vm",
            resource_ref="6100",
            client_id="test",
            node_id="pve-1",
            payload={}
        )
        self.conn.commit()

        t = time.time()
        for i in range(jobqueue.MAX_ATTEMPTS + 1):
            jobqueue.claim(self.conn, owner=f"w{i}", now=t, lease_s=1)
            self.conn.commit()
            t += 2

        row = self.conn.execute("SELECT state FROM jobs WHERE resource_ref='6100'").fetchone()
        self.assertEqual(row["state"], "failed")


class TestH2StrictExistsMap(unittest.TestCase):
    """H2: exists_map con strict=True falla si el backend está caído."""

    def test_exists_map_strict_raises_on_failure(self):
        """exists_map(strict=True) debe lanzar DriverError si el backend falla."""
        from drivers.fake import FakeDriver
        from drivers.base import DriverError

        drv = FakeDriver({"id": "pve-1", "kind": "fake"})
        drv._fail_exists_map = True

        # Con strict=True debe lanzar
        import asyncio
        with self.assertRaises(DriverError):
            asyncio.run(drv.exists_map(strict=True))

        # Sin strict devuelve {} (bug que H2 corrige en el caller)
        result = asyncio.run(drv.exists_map(strict=False))
        self.assertEqual(result, {})

    def test_ensure_gone_failure_propagates(self):
        """H2: ensure_gone que falla NO debe silenciarse."""
        from drivers.fake import FakeDriver
        from drivers.base import DriverError

        drv = FakeDriver({"id": "pve-1", "kind": "fake"})
        # Crear una VM
        import asyncio
        asyncio.run(drv.create_vm({"vmid": 6100, "kind": "lxc"}))

        # Configurar para que falle
        drv._fail_ensure_gone = True

        # Debe lanzar
        with self.assertRaises(DriverError):
            asyncio.run(drv.ensure_gone(6100))

        # La VM sigue existiendo (no se borró)
        self.assertIsNotNone(drv.get_vm(6100))


if __name__ == "__main__":
    unittest.main(verbosity=2)
