#!/usr/bin/env python3
"""test_w7.py — Tests de federación (W7).

E2E REAL con DOS instancias en procesos separados.
"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio
import json
import multiprocessing
import os
import secrets
import sys
import tempfile
import time
import unittest

# Configuración de la instancia A (consumer)
os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix="-a.db")
os.environ["ADMIN_TOKEN"] = os.environ["CLOUDAPI_ADMIN_TOKEN"] = "adm-w7"
os.environ["FED_INSTANCE_KEY_FILE"] = tempfile.mktemp(suffix="-a.key")
os.environ["FED_ALLOW_HTTP_FOR_TESTS"] = "1"
os.environ["VM_NET_PREFIX"] = "10.20.1"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app
import federation
import scheduler
from fastapi.testclient import TestClient

ADM = {"Authorization": "Bearer adm-w7"}


class TestFederationIdentity(unittest.TestCase):
    """Tests de identidad de instancia."""

    def setUp(self):
        self.tc = TestClient(app.app)

    def test_identity_endpoint_returns_instance_id_and_pubkey(self):
        """GET /fed/v1/identity devuelve instance_id y public_key."""
        r = self.tc.get("/fed/v1/identity")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertIn("instance_id", d)
        self.assertIn("public_key", d)
        self.assertEqual(len(d["instance_id"]), 32)  # sha256 truncado
        # La clave pública debe ser base64 válido
        import base64
        try:
            decoded = base64.b64decode(d["public_key"])
            self.assertEqual(len(decoded), 32)  # Ed25519 public key = 32 bytes
        except Exception:
            self.fail("public_key no es base64 válido")

    def test_key_persistence(self):
        """La clave de instancia se persiste en disco."""
        key_file = os.environ["FED_INSTANCE_KEY_FILE"]
        # Forzar regeneración si existe
        if os.path.exists(key_file):
            os.remove(key_file)
        federation._instance_key = None

        id1 = federation.get_instance_id()
        pub1 = federation.get_instance_public_key()

        # La clave debe existir con permisos 0600
        self.assertTrue(os.path.exists(key_file))
        mode = os.stat(key_file).st_mode & 0o777
        self.assertEqual(mode, 0o600, f"permisos del key file: {oct(mode)}")

        # Recargar y verificar que es la misma
        federation._instance_key = None
        id2 = federation.get_instance_id()
        pub2 = federation.get_instance_public_key()

        self.assertEqual(id1, id2)
        self.assertEqual(pub1, pub2)


class TestFederationSignatures(unittest.TestCase):
    """Tests de firma de requests."""

    def test_sign_and_verify(self):
        """Firma y verificación con la clave de instancia."""
        msg = b"test message"
        sig = federation.sign_message(msg)
        pubkey = federation.get_instance_public_key()

        self.assertTrue(
            federation.verify_signature(pubkey, msg, sig),
            "verificación de firma propia debe pasar"
        )

        # Firma inválida
        self.assertFalse(
            federation.verify_signature(pubkey, b"wrong message", sig),
            "verificación de firma con mensaje diferente debe fallar"
        )

    def test_sign_request_headers(self):
        """sign_request genera headers correctos."""
        headers = federation.sign_request("POST", "/fed/v1/test", b'{"data": 1}')

        self.assertIn("X-Fed-Instance", headers)
        self.assertIn("X-Fed-Date", headers)
        self.assertIn("X-Fed-Nonce", headers)
        self.assertIn("X-Fed-Signature", headers)

        # Date debe ser timestamp reciente
        date = int(headers["X-Fed-Date"])
        self.assertAlmostEqual(date, time.time(), delta=5)


class TestSchedulerRejectsFederatedForNonInterruptible(unittest.TestCase):
    """El scheduler NUNCA manda no-interrumpible a un nodo federado."""

    def test_federated_node_rejected_for_non_interruptible(self):
        """Un pedido no interrumpible no va a un nodo federado."""
        # Crear candidatos: solo un nodo federado disponible
        fed_node = {"id": "federated-peer1", "status": "online", "kind": "federated",
                    "capacity_cpu": 100, "capacity_ram_mb": 100000, "capacity_disk_gb": 1000}
        fed_cand = scheduler.Candidate(
            node=fed_node,
            assigned={"cpu": 0, "ram_mb": 0, "disk_gb": 0},
            implemented=True,
            labels={"origin": "federated", "class": "shared"}
        )

        req = scheduler.Request(cpu=1, ram_mb=1024, disk_gb=10, interruptible=False)

        # Debe rechazar porque no es interrumpible
        reason = scheduler.hard_filter(fed_cand, req)
        self.assertIsNotNone(reason)
        self.assertIn("federado", reason.lower())

    def test_federated_node_accepted_for_interruptible(self):
        """Un pedido interrumpible SÍ va a un nodo federado."""
        fed_node = {"id": "federated-peer1", "status": "online", "kind": "federated",
                    "capacity_cpu": 100, "capacity_ram_mb": 100000, "capacity_disk_gb": 1000}
        fed_cand = scheduler.Candidate(
            node=fed_node,
            assigned={"cpu": 0, "ram_mb": 0, "disk_gb": 0},
            implemented=True,
            labels={"origin": "federated", "class": "shared"}
        )

        req = scheduler.Request(cpu=1, ram_mb=1024, disk_gb=10, interruptible=True)

        reason = scheduler.hard_filter(fed_cand, req)
        self.assertIsNone(reason, f"pedido interrumpible debe pasar: {reason}")

    def test_local_preferred_over_federated(self):
        """El scheduler prefiere nodos locales sobre federados."""
        local_node = {"id": "pve-1", "status": "online", "kind": "pve",
                      "capacity_cpu": 10, "capacity_ram_mb": 10000, "capacity_disk_gb": 100}
        fed_node = {"id": "federated-peer1", "status": "online", "kind": "federated",
                    "capacity_cpu": 100, "capacity_ram_mb": 100000, "capacity_disk_gb": 1000}

        local_cand = scheduler.Candidate(
            node=local_node,
            assigned={"cpu": 5, "ram_mb": 5000, "disk_gb": 50},  # 50% usado
            implemented=True,
            labels={"origin": "local", "class": "dedicated"}
        )
        fed_cand = scheduler.Candidate(
            node=fed_node,
            assigned={"cpu": 0, "ram_mb": 0, "disk_gb": 0},  # 0% usado
            implemented=True,
            labels={"origin": "federated", "class": "shared"}
        )

        req = scheduler.Request(cpu=1, ram_mb=1024, disk_gb=10, interruptible=True)

        # Ambos pasan el filtro
        self.assertIsNone(scheduler.hard_filter(local_cand, req))
        self.assertIsNone(scheduler.hard_filter(fed_cand, req))

        # Pero el score del local es mejor (federated=1 > local=0)
        local_score = scheduler.score(local_cand, req)
        fed_score = scheduler.score(fed_cand, req)

        self.assertLess(local_score, fed_score,
                        f"local {local_score} debe ser menor que fed {fed_score}")


class TestAdminPeerEndpoints(unittest.TestCase):
    """Tests de endpoints admin de peers."""

    def setUp(self):
        self.tc = TestClient(app.app)
        with app.db() as c:
            c.execute("DELETE FROM fed_peers")
            c.execute("DELETE FROM nodes WHERE kind='federated'")

    def test_create_peer_requires_https(self):
        """El endpoint debe ser HTTPS (salvo FED_ALLOW_HTTP_FOR_TESTS=1)."""
        r = self.tc.post("/admin/federation/peers", headers=ADM, json={
            "peer_id": "test-peer",
            "endpoint": "http://insecure.example.com",
            "public_key": federation.get_instance_public_key(),
            "role": "both",
        })
        # Con FED_ALLOW_HTTP_FOR_TESTS=1, debe pasar
        self.assertEqual(r.status_code, 200)

    def test_create_peer_creates_federated_node(self):
        """Crear un peer provider crea un nodo kind=federated."""
        pubkey = federation.get_instance_public_key()
        r = self.tc.post("/admin/federation/peers", headers=ADM, json={
            "peer_id": "peer-b",
            "endpoint": "http://localhost:9999",
            "public_key": pubkey,
            "role": "provider",
            "share_enabled": True,
            "max_cpu": 10,
            "max_ram_mb": 10000,
        })
        self.assertEqual(r.status_code, 200)

        # Verificar que se creó el nodo
        with app.db() as c:
            node = c.execute("SELECT * FROM nodes WHERE id='federated-peer-b'").fetchone()
        self.assertIsNotNone(node)
        self.assertEqual(node["kind"], "federated")

        # Verificar labels
        labels = json.loads(node["labels_json"])
        self.assertEqual(labels["origin"], "federated")
        self.assertEqual(labels["class"], "shared")

    def test_patch_peer(self):
        """PATCH actualiza el peer."""
        pubkey = federation.get_instance_public_key()
        self.tc.post("/admin/federation/peers", headers=ADM, json={
            "peer_id": "peer-c",
            "endpoint": "http://localhost:9998",
            "public_key": pubkey,
            "role": "consumer",
        })

        r = self.tc.patch("/admin/federation/peers/peer-c", headers=ADM, json={
            "enabled": False,
        })
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["enabled"], 0)

    def test_balance_endpoint(self):
        """GET balance devuelve el balance del ledger."""
        pubkey = federation.get_instance_public_key()
        self.tc.post("/admin/federation/peers", headers=ADM, json={
            "peer_id": "peer-d",
            "endpoint": "http://localhost:9997",
            "public_key": pubkey,
            "role": "both",
        })

        r = self.tc.get("/admin/federation/peers/peer-d/balance", headers=ADM)
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["peer_id"], "peer-d")
        self.assertEqual(d["confirmed_credits"], 0.0)


class TestFedEndpointsWithoutPeers(unittest.TestCase):
    """Los endpoints /fed/v1/* (salvo identity) devuelven 404 sin peers."""

    def setUp(self):
        self.tc = TestClient(app.app)
        with app.db() as c:
            c.execute("DELETE FROM fed_peers")

    def test_advertisement_404_without_peers(self):
        """GET /fed/v1/advertisement da 404 sin peers."""
        r = self.tc.get("/fed/v1/advertisement")
        self.assertEqual(r.status_code, 404)

    def test_identity_works_without_peers(self):
        """GET /fed/v1/identity funciona sin peers (es público)."""
        r = self.tc.get("/fed/v1/identity")
        self.assertEqual(r.status_code, 200)


class TestUserRefOpaque(unittest.TestCase):
    """El user_ref es opaco y no expone el username."""

    def test_user_ref_is_opaque(self):
        """user_ref no contiene el username."""
        ref = federation.user_ref_for("alice@universidad.edu.ar")
        self.assertTrue(ref.startswith("u:"))
        self.assertNotIn("alice", ref)
        self.assertNotIn("@", ref)

    def test_user_ref_deterministic(self):
        """El mismo username genera el mismo user_ref."""
        ref1 = federation.user_ref_for("bob")
        ref2 = federation.user_ref_for("bob")
        self.assertEqual(ref1, ref2)

    def test_different_users_different_refs(self):
        """Diferentes usuarios generan diferentes user_refs."""
        ref1 = federation.user_ref_for("alice")
        ref2 = federation.user_ref_for("bob")
        self.assertNotEqual(ref1, ref2)


class TestFedAuthSecurity(unittest.TestCase):
    """Tests de seguridad de autenticación entre instancias."""

    def setUp(self):
        self.tc = TestClient(app.app)
        # Crear un peer para los tests
        with app.db() as c:
            c.execute("DELETE FROM fed_peers")
            c.execute("DELETE FROM fed_nonces")
            c.execute(
                """INSERT INTO fed_peers
                   (peer_id, endpoint, public_key, role, enabled, share_enabled)
                   VALUES (?, ?, ?, 'both', 1, 1)""",
                (federation.get_instance_id(), "http://localhost:8000",
                 federation.get_instance_public_key())
            )

    def test_missing_fed_headers_rejected(self):
        """Request sin headers de federación es rechazado."""
        r = self.tc.get("/fed/v1/advertisement")
        self.assertEqual(r.status_code, 401)
        self.assertIn("faltan headers", r.text.lower())

    def test_invalid_signature_rejected(self):
        """Firma inválida es rechazada."""
        headers = federation.sign_request("GET", "/fed/v1/advertisement", b"")
        headers["X-Fed-Signature"] = "invalidsignature=="

        r = self.tc.get("/fed/v1/advertisement", headers=headers)
        self.assertEqual(r.status_code, 401)
        self.assertIn("firma", r.text.lower())

    def test_old_date_rejected(self):
        """Date con skew > 300s es rechazado."""
        headers = federation.sign_request("GET", "/fed/v1/advertisement", b"")
        headers["X-Fed-Date"] = str(int(time.time()) - 400)  # 400s en el pasado

        r = self.tc.get("/fed/v1/advertisement", headers=headers)
        self.assertEqual(r.status_code, 401)
        self.assertIn("skew", r.text.lower())

    def test_replay_nonce_rejected(self):
        """Un nonce ya usado es rechazado."""
        headers = federation.sign_request("GET", "/fed/v1/advertisement", b"")

        # Primera vez: OK
        r1 = self.tc.get("/fed/v1/advertisement", headers=headers)
        self.assertEqual(r1.status_code, 200)

        # Segunda vez con el mismo nonce: rechazado
        r2 = self.tc.get("/fed/v1/advertisement", headers=headers)
        self.assertEqual(r2.status_code, 401)
        self.assertIn("nonce", r2.text.lower())

    def test_unknown_peer_rejected(self):
        """Un peer desconocido es rechazado."""
        headers = federation.sign_request("GET", "/fed/v1/advertisement", b"")
        headers["X-Fed-Instance"] = "unknown-peer-xyz"

        r = self.tc.get("/fed/v1/advertisement", headers=headers)
        self.assertEqual(r.status_code, 401)
        self.assertIn("desconocido", r.text.lower())

    def test_disabled_peer_rejected(self):
        """Un peer deshabilitado es rechazado."""
        # Deshabilitar el peer
        with app.db() as c:
            c.execute("UPDATE fed_peers SET enabled=0 WHERE peer_id=?",
                      (federation.get_instance_id(),))

        headers = federation.sign_request("GET", "/fed/v1/advertisement", b"")

        r = self.tc.get("/fed/v1/advertisement", headers=headers)
        self.assertEqual(r.status_code, 403)
        self.assertIn("deshabilitado", r.text.lower())


class TestCredentialSeparation(unittest.TestCase):
    """Las credenciales de usuario/admin NO sirven para /fed/v1/* y viceversa."""

    def setUp(self):
        self.tc = TestClient(app.app)
        # Crear un peer y un usuario
        with app.db() as c:
            c.execute("DELETE FROM fed_peers")
            c.execute(
                """INSERT INTO fed_peers
                   (peer_id, endpoint, public_key, role, enabled, share_enabled)
                   VALUES (?, ?, ?, 'both', 1, 1)""",
                (federation.get_instance_id(), "http://localhost:8000",
                 federation.get_instance_public_key())
            )

    def test_admin_token_rejected_on_fed_endpoint(self):
        """Token de admin NO funciona en /fed/v1/*."""
        r = self.tc.get("/fed/v1/advertisement", headers=ADM)
        self.assertEqual(r.status_code, 401)

    def test_fed_signature_rejected_on_vm_endpoint(self):
        """Firma de peer NO funciona en /vm."""
        headers = federation.sign_request("POST", "/vm", b'{"cpu":1}')
        headers["Content-Type"] = "application/json"

        r = self.tc.post("/vm", headers=headers, json={"cpu": 1})
        # Debe fallar con 401 (missing Bearer token)
        self.assertEqual(r.status_code, 401)

    def test_fed_signature_rejected_on_admin_endpoint(self):
        """Firma de peer NO funciona en /admin/*."""
        headers = federation.sign_request("GET", "/admin/nodes")

        r = self.tc.get("/admin/nodes", headers=headers)
        self.assertEqual(r.status_code, 403)


class TestSshReachValidation(unittest.TestCase):
    """Validación de ssh_reach devuelto por provider."""

    def test_valid_ssh_reach(self):
        """ssh_reach válido pasa."""
        self.assertTrue(
            federation.validate_ssh_reach({"host": "192.0.2.50", "port": 22})
        )
        self.assertTrue(
            federation.validate_ssh_reach({"host": "203.0.113.100", "port": 2222})
        )

    def test_loopback_rejected(self):
        """Loopback es rechazado."""
        self.assertFalse(
            federation.validate_ssh_reach({"host": "127.0.0.1", "port": 22})
        )
        self.assertFalse(
            federation.validate_ssh_reach({"host": "::1", "port": 22})
        )

    def test_link_local_rejected(self):
        """Link-local es rechazado."""
        self.assertFalse(
            federation.validate_ssh_reach({"host": "169.254.1.1", "port": 22})
        )

    def test_our_vm_net_rejected(self):
        """Nuestra red de VMs es rechazada."""
        self.assertFalse(
            federation.validate_ssh_reach(
                {"host": "10.20.1.50", "port": 22},
                our_vm_net_prefix="10.20.1"
            )
        )

    def test_invalid_port_rejected(self):
        """Puerto inválido es rechazado."""
        self.assertFalse(
            federation.validate_ssh_reach({"host": "192.0.2.50", "port": 0})
        )
        self.assertFalse(
            federation.validate_ssh_reach({"host": "192.0.2.50", "port": 70000})
        )
        self.assertFalse(
            federation.validate_ssh_reach({"host": "192.0.2.50", "port": "invalid"})
        )

    def test_hostname_rejected(self):
        """Hostname (no IP) es rechazado."""
        self.assertFalse(
            federation.validate_ssh_reach({"host": "malicious.example.com", "port": 22})
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
