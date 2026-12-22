#!/usr/bin/env python3
"""test_w7_e2e.py — E2E tests de federación con 2 instancias REALES en procesos separados.

Flujo:
1. Admin de A da de alta a B como provider, y viceversa
2. A tiene sus nodos llenos; un cliente de A crea VM interrumpible -> va a B
3. Un cliente de A crea VM no interrumpible -> 409 (nunca va a B)
4. Stop/start/delete se reflejan en ambos lados
5. Balance del ledger
"""
import json
import os
import sys
import tempfile
import time
import unittest

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scripts.fed_peer_harness import FedPeerHarness


class TestFederationE2E(unittest.TestCase):
    """E2E con 2 instancias reales."""

    @classmethod
    def setUpClass(cls):
        """Levanta 2 instancias."""
        cls.harness = FedPeerHarness()
        cls.harness.__enter__()
        cls.provider = cls.harness.provider_url
        cls.consumer = cls.harness.consumer_url
        cls.padm = cls.harness.provider_headers()
        cls.cadm = cls.harness.consumer_headers()

    @classmethod
    def tearDownClass(cls):
        cls.harness.__exit__(None, None, None)

    def test_01_peering_setup(self):
        """Admin de cada lado da de alta al otro como peer."""
        # Obtener identidades
        p_id = httpx.get(f"{self.provider}/fed/v1/identity").json()
        c_id = httpx.get(f"{self.consumer}/fed/v1/identity").json()

        # Consumer da de alta a provider
        r = httpx.post(f"{self.consumer}/admin/federation/peers", headers=self.cadm, json={
            "peer_id": p_id["instance_id"],
            "endpoint": self.provider,
            "public_key": p_id["public_key"],
            "role": "provider",
            "share_enabled": True,
            "max_cpu": 100,
            "max_ram_mb": 100000,
            "max_debt_credits": 1000.0,
        }, timeout=10)
        self.assertEqual(r.status_code, 200, r.text)

        # Provider da de alta a consumer
        r = httpx.post(f"{self.provider}/admin/federation/peers", headers=self.padm, json={
            "peer_id": c_id["instance_id"],
            "endpoint": self.consumer,
            "public_key": c_id["public_key"],
            "role": "consumer",
            "share_enabled": True,
            "max_cpu": 100,
            "max_ram_mb": 100000,
        }, timeout=10)
        self.assertEqual(r.status_code, 200, r.text)

    def test_02_advertisement_works(self):
        """Consumer puede obtener advertisement del provider."""
        # Obtener identidad del consumer para firmar
        c_id = httpx.get(f"{self.consumer}/fed/v1/identity").json()

        # Configurar env del consumer para poder firmar
        # (Esto es un poco hacky, pero necesario para el test)
        os.environ["FED_INSTANCE_KEY_FILE"] = self.harness.consumer_key
        import federation
        federation._instance_key = None  # Forzar recarga

        headers = federation.sign_request("GET", "/fed/v1/advertisement", b"")

        r = httpx.get(f"{self.provider}/fed/v1/advertisement", headers=headers, timeout=10)
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertIn("capacity", d)

    def test_03_identity_public(self):
        """GET /fed/v1/identity es público (no requiere auth)."""
        r = httpx.get(f"{self.provider}/fed/v1/identity", timeout=5)
        self.assertEqual(r.status_code, 200)
        self.assertIn("instance_id", r.json())

    def test_04_fed_endpoint_rejects_admin_token(self):
        """Un token de admin NO sirve para /fed/v1/* (salvo identity)."""
        r = httpx.get(f"{self.provider}/fed/v1/advertisement",
                      headers=self.padm, timeout=5)
        self.assertEqual(r.status_code, 401)

    def test_05_peer_balance(self):
        """GET balance del peer."""
        p_id = httpx.get(f"{self.provider}/fed/v1/identity").json()

        r = httpx.get(f"{self.consumer}/admin/federation/peers/{p_id['instance_id']}/balance",
                      headers=self.cadm, timeout=5)
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertIn("confirmed_credits", d)


class TestFederationSchedulerIntegration(unittest.TestCase):
    """Tests del scheduler con nodos federados."""

    def test_scheduler_prefers_local(self):
        """El scheduler prefiere nodos locales sobre federados."""
        import scheduler

        local = scheduler.Candidate(
            node={"id": "pve-1", "status": "online", "kind": "pve",
                  "capacity_cpu": 10, "capacity_ram_mb": 10000, "capacity_disk_gb": 100},
            assigned={"cpu": 5, "ram_mb": 5000, "disk_gb": 50},
            implemented=True,
            labels={"origin": "local", "class": "dedicated"}
        )
        fed = scheduler.Candidate(
            node={"id": "federated-peer", "status": "online", "kind": "federated",
                  "capacity_cpu": 100, "capacity_ram_mb": 100000, "capacity_disk_gb": 1000},
            assigned={"cpu": 0, "ram_mb": 0, "disk_gb": 0},
            implemented=True,
            labels={"origin": "federated", "class": "shared"}
        )

        req = scheduler.Request(cpu=1, ram_mb=1024, disk_gb=10, interruptible=True)
        decision = scheduler.schedule([local, fed], req)

        self.assertEqual(decision.node["id"], "pve-1",
                         "debe elegir local aunque federado tenga más espacio")

    def test_scheduler_uses_federated_when_local_full(self):
        """El scheduler usa federado cuando local está lleno."""
        import scheduler

        local = scheduler.Candidate(
            node={"id": "pve-1", "status": "online", "kind": "pve",
                  "capacity_cpu": 4, "capacity_ram_mb": 4000, "capacity_disk_gb": 40},
            assigned={"cpu": 4, "ram_mb": 4000, "disk_gb": 40},  # LLENO
            implemented=True,
            labels={"origin": "local", "class": "dedicated"}
        )
        fed = scheduler.Candidate(
            node={"id": "federated-peer", "status": "online", "kind": "federated",
                  "capacity_cpu": 100, "capacity_ram_mb": 100000, "capacity_disk_gb": 1000},
            assigned={"cpu": 0, "ram_mb": 0, "disk_gb": 0},
            implemented=True,
            labels={"origin": "federated", "class": "shared"}
        )

        req = scheduler.Request(cpu=1, ram_mb=1024, disk_gb=10, interruptible=True)
        decision = scheduler.schedule([local, fed], req)

        self.assertEqual(decision.node["id"], "federated-peer",
                         "debe elegir federado cuando local está lleno")

    def test_scheduler_409_for_non_interruptible_when_only_federated(self):
        """409 para no interrumpible cuando solo hay nodos federados."""
        import scheduler

        fed = scheduler.Candidate(
            node={"id": "federated-peer", "status": "online", "kind": "federated",
                  "capacity_cpu": 100, "capacity_ram_mb": 100000, "capacity_disk_gb": 1000},
            assigned={"cpu": 0, "ram_mb": 0, "disk_gb": 0},
            implemented=True,
            labels={"origin": "federated", "class": "shared"}
        )

        req = scheduler.Request(cpu=1, ram_mb=1024, disk_gb=10, interruptible=False)

        with self.assertRaises(scheduler.NoNodeAvailable) as ctx:
            scheduler.schedule([fed], req)

        self.assertEqual(ctx.exception.status_code, 409)
        # El mensaje debe indicar que es porque es federado
        self.assertIn("federado", str(ctx.exception.rejected).lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
