#!/usr/bin/env python3
"""Tests del módulo lifecycle: tabla de transiciones, CAS, conjuntos."""
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import lifecycle


class TestStateMachine(unittest.TestCase):
    """Tests de la tabla de transiciones."""

    def test_all_statuses_declared(self):
        """Todos los estados de STATUSES aparecen en al menos una transición."""
        all_in_trans = set()
        for (ev, frm), to in lifecycle.TRANSITIONS.items():
            all_in_trans.add(frm)
            all_in_trans.add(to)
        for s in lifecycle.STATUSES:
            self.assertIn(s, all_in_trans, f"estado {s!r} no está en ninguna transición")

    def test_all_events_used(self):
        """Todos los eventos de EVENTS tienen al menos una transición."""
        events_in_trans = {ev for ev, _ in lifecycle.TRANSITIONS.keys()}
        for e in lifecycle.EVENTS:
            self.assertIn(e, events_in_trans, f"evento {e!r} no tiene transiciones")

    def test_terminals_have_no_exit(self):
        """Los estados terminales no tienen transiciones de salida (excepto cleanup_failed)."""
        for (ev, frm), to in lifecycle.TRANSITIONS.items():
            if frm in lifecycle.TERMINAL:
                # deleted puede re-abrirse con cleanup_failed
                if frm == 'deleted' and ev == 'cleanup_failed':
                    continue
                # failed solo puede ir a deleted con force_delete
                if frm == 'failed' and ev == 'force_delete':
                    continue
                self.fail(f"terminal {frm!r} tiene transición {ev!r} -> {to!r}")

    def test_nothing_goes_back_to_provisioning(self):
        """Ninguna transición lleva de vuelta a provisioning."""
        for (ev, frm), to in lifecycle.TRANSITIONS.items():
            if to == 'provisioning':
                self.fail(f"transición {ev!r} desde {frm!r} vuelve a provisioning")

    def test_every_active_reaches_terminal(self):
        """Todo estado activo puede alcanzar un terminal."""
        def can_reach_terminal(state, visited=None):
            if visited is None:
                visited = set()
            if state in lifecycle.TERMINAL:
                return True
            if state in visited:
                return False
            visited.add(state)
            for (ev, frm), to in lifecycle.TRANSITIONS.items():
                if frm == state and can_reach_terminal(to, visited):
                    return True
            return False
        
        for s in lifecycle.STATUSES:
            if s not in lifecycle.TERMINAL:
                self.assertTrue(can_reach_terminal(s), 
                    f"estado {s!r} no puede alcanzar un terminal")

    def test_provisioning_transitions(self):
        """Transiciones desde provisioning."""
        self.assertEqual(lifecycle.to_state_for('provision_ok', 'provisioning'), 'running')
        self.assertEqual(lifecycle.to_state_for('provision_fail', 'provisioning'), 'failed')
        self.assertEqual(lifecycle.to_state_for('delete_request', 'provisioning'), 'deleting')

    def test_running_transitions(self):
        """Transiciones desde running."""
        self.assertEqual(lifecycle.to_state_for('stop', 'running'), 'stopped')
        self.assertEqual(lifecycle.to_state_for('billing_stop', 'running'), 'stopped')
        self.assertEqual(lifecycle.to_state_for('delete_request', 'running'), 'deleting')
        self.assertEqual(lifecycle.to_state_for('gone_from_backend', 'running'), 'deleted')

    def test_stopped_transitions(self):
        """Transiciones desde stopped."""
        self.assertEqual(lifecycle.to_state_for('start', 'stopped'), 'running')
        self.assertEqual(lifecycle.to_state_for('delete_request', 'stopped'), 'deleting')

    def test_deleting_transitions(self):
        """Transiciones desde deleting."""
        self.assertEqual(lifecycle.to_state_for('delete_complete', 'deleting'), 'deleted')

    def test_cleanup_failed_reopens_deleted(self):
        """deleted puede re-abrirse a deleting con cleanup_failed."""
        self.assertEqual(lifecycle.to_state_for('cleanup_failed', 'deleted'), 'deleting')

    def test_force_delete_from_any(self):
        """force_delete funciona desde cualquier estado no-deleted."""
        for s in ['provisioning', 'running', 'stopped', 'deleting', 'failed']:
            self.assertEqual(lifecycle.to_state_for('force_delete', s), 'deleted',
                f"force_delete desde {s!r} debería ir a deleted")


class TestSets(unittest.TestCase):
    """Tests de los conjuntos con nombre."""

    def test_live_for_quota(self):
        # W6: paused cuenta para cuota (la VM sigue reservada)
        self.assertEqual(lifecycle.LIVE_FOR_QUOTA, {'running', 'provisioning', 'paused'})

    def test_occupies_node(self):
        # W2.7: failed NO ocupa nodo (el rollback de provisioning ya destruyo la VM en el backend)
        # W6: paused ocupa capacidad del nodo
        self.assertEqual(lifecycle.OCCUPIES_NODE, {'provisioning', 'running', 'stopped', 'paused', 'deleting'})

    def test_billable(self):
        # W6: paused NO es facturable (el dueño está usando la máquina)
        self.assertEqual(lifecycle.BILLABLE, {'running'})

    def test_ssh_reachable_excludes_deleting(self):
        """A-20: SSH no debe alcanzar VMs en deleting."""
        self.assertNotIn('deleting', lifecycle.SSH_REACHABLE)
        self.assertIn('running', lifecycle.SSH_REACHABLE)
        self.assertIn('stopped', lifecycle.SSH_REACHABLE)

    def test_terminal(self):
        self.assertEqual(lifecycle.TERMINAL, {'deleted', 'failed'})


class TestTransitionCAS(unittest.TestCase):
    """Tests de la función transition() con CAS."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lifecycle_test_")
        self.db_path = os.path.join(self.tmp, "test.db")
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("""CREATE TABLE resources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            ref_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'provisioning',
            status_reason TEXT,
            gpu_mapping TEXT
        )""")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _insert_resource(self, client_id, kind, ref_id, status):
        self.conn.execute(
            "INSERT INTO resources (client_id, kind, ref_id, status) VALUES (?,?,?,?)",
            (client_id, kind, ref_id, status))
        self.conn.commit()

    def _get_status(self, client_id, kind, ref_id):
        row = self.conn.execute(
            "SELECT status FROM resources WHERE client_id=? AND kind=? AND ref_id=?",
            (client_id, kind, ref_id)).fetchone()
        return row["status"] if row else None

    def test_transition_success(self):
        """Transición exitosa cambia el estado."""
        self._insert_resource("user1", "vm", "6100", "provisioning")
        ok = lifecycle.transition(
            self.conn, client_id="user1", kind="vm", ref_id="6100",
            event="provision_ok")
        self.conn.commit()
        self.assertTrue(ok)
        self.assertEqual(self._get_status("user1", "vm", "6100"), "running")

    def test_transition_wrong_state_returns_false(self):
        """Transición desde estado incorrecto no modifica y devuelve False."""
        self._insert_resource("user1", "vm", "6100", "stopped")
        ok = lifecycle.transition(
            self.conn, client_id="user1", kind="vm", ref_id="6100",
            event="provision_ok")  # solo válido desde provisioning
        self.conn.commit()
        self.assertFalse(ok)
        self.assertEqual(self._get_status("user1", "vm", "6100"), "stopped")

    def test_transition_unknown_event_raises(self):
        """Evento desconocido lanza ValueError."""
        self._insert_resource("user1", "vm", "6100", "running")
        with self.assertRaises(ValueError) as ctx:
            lifecycle.transition(
                self.conn, client_id="user1", kind="vm", ref_id="6100",
                event="unknown_event")
        self.assertIn("desconocido", str(ctx.exception))

    def test_transition_with_extra_set(self):
        """extra_set permite actualizar columnas adicionales."""
        self._insert_resource("user1", "vm", "6100", "provisioning")
        self.conn.execute(
            "UPDATE resources SET gpu_mapping='gpu-1' WHERE ref_id='6100'")
        self.conn.commit()
        
        ok = lifecycle.transition(
            self.conn, client_id="user1", kind="vm", ref_id="6100",
            event="provision_fail",
            extra_set={"gpu_mapping": None})
        self.conn.commit()
        
        self.assertTrue(ok)
        row = self.conn.execute(
            "SELECT status, gpu_mapping FROM resources WHERE ref_id='6100'").fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(row["gpu_mapping"])

    def test_concurrent_transitions_cas_semantics(self):
        """CAS garantiza que solo la primera transición aplica."""
        # El test verifica la semántica CAS: si el estado cambia entre
        # que leemos y escribimos, la transición falla.
        # Usamos transiciones secuenciales para verificar la semántica.
        self._insert_resource("user1", "vm", "6100", "running")

        # Primera transición: stop (running -> stopped)
        ok1 = lifecycle.transition(
            self.conn, client_id="user1", kind="vm", ref_id="6100",
            event="stop")
        self.conn.commit()
        self.assertTrue(ok1)
        self.assertEqual(self._get_status("user1", "vm", "6100"), "stopped")

        # Segunda transición: intentar stop de nuevo (ya está stopped)
        ok2 = lifecycle.transition(
            self.conn, client_id="user1", kind="vm", ref_id="6100",
            event="stop")  # stop solo aplica desde running
        self.conn.commit()
        self.assertFalse(ok2, "stop desde stopped debería fallar")

        # El estado no cambió
        self.assertEqual(self._get_status("user1", "vm", "6100"), "stopped")

    def test_concurrent_access_no_corruption(self):
        """Accesos concurrentes no corrompen el estado."""
        self._insert_resource("user1", "vm", "6100", "running")

        results = []

        def do_transition(conn_path, event, name):
            conn = sqlite3.connect(conn_path)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            ok = lifecycle.transition(
                conn, client_id="user1", kind="vm", ref_id="6100",
                event=event)
            conn.commit()
            conn.close()
            results.append((name, ok))

        threads = []
        for i in range(5):
            t = threading.Thread(target=do_transition,
                               args=(self.db_path, "stop", f"stop_{i}"))
            threads.append(t)

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Al menos una debería haber ganado (la primera en llegar)
        successes = [r for r in results if r[1]]
        self.assertGreaterEqual(len(successes), 1,
            f"Al menos una transición debería haber aplicado: {results}")

        # El estado final debe ser válido
        final = self._get_status("user1", "vm", "6100")
        self.assertEqual(final, "stopped")

    def test_transition_any_client(self):
        """transition_any_client funciona sin client_id."""
        self._insert_resource("user1", "vm", "6100", "deleting")
        ok = lifecycle.transition_any_client(
            self.conn, kind="vm", ref_id="6100", event="delete_complete")
        self.conn.commit()
        self.assertTrue(ok)
        self.assertEqual(self._get_status("user1", "vm", "6100"), "deleted")


class TestHelpers(unittest.TestCase):
    """Tests de helpers de tiempo."""

    def test_utc_now(self):
        """utc_now devuelve epoch sin usar TZ local."""
        import calendar, time
        expected = calendar.timegm(time.gmtime())
        got = lifecycle.utc_now()
        self.assertAlmostEqual(expected, got, delta=2)

    def test_parse_utc_datetime(self):
        """parse_utc_datetime interpreta el string como UTC."""
        # 2024-01-15 12:00:00 UTC
        s = "2024-01-15 12:00:00"
        epoch = lifecycle.parse_utc_datetime(s)
        # Verificar que es UTC, no local
        import calendar
        expected = calendar.timegm((2024, 1, 15, 12, 0, 0, 0, 0, 0))
        self.assertEqual(epoch, expected)


class TestSQLHelpers(unittest.TestCase):
    """Tests de helpers SQL."""

    def test_sql_in_set(self):
        s = lifecycle.sql_in_set(frozenset({'running', 'stopped'}))
        self.assertIn("'running'", s)
        self.assertIn("'stopped'", s)
        self.assertIn("IN", s)

    def test_sql_not_in_set(self):
        s = lifecycle.sql_not_in_set(frozenset({'deleted'}))
        self.assertIn("'deleted'", s)
        self.assertIn("NOT IN", s)


if __name__ == "__main__":
    unittest.main(verbosity=2)
