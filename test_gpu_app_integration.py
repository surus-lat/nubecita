#!/usr/bin/env python3
"""Integración GPU: inventario multi-nodo, heartbeat, /api/gpus y admin."""
import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="nubecita-gpu-app-")
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
os.environ["CLOUDAPI_DB"] = os.path.join(_TMP, "cloud.db")
os.environ.setdefault("NUBECITA_SKIP_LIFESPAN", "1")

import app
from drivers.agent import AgentDriver


class _PveDriver:
    async def gpu_inventory(self):
        return [{
            "addr": "0000:03:00.0",
            "model": "RTX 3090",
            "name": "RTX 3090",
            "in_use_by": None,
        }]


class TestGpuAppIntegration(unittest.TestCase):
    def setUp(self):
        app._init_db()
        with app.db() as c:
            c.execute("DELETE FROM nodes")
            c.execute("DELETE FROM agent_inventory")
            c.execute(
                "INSERT INTO nodes (id, kind, status, capabilities_json) VALUES "
                "('pve-1','pve','online','{}'),"
                "('agent-marian','agent','online','{\"class\":\"shared\"}')"
            )
            c.execute(
                "INSERT INTO agent_inventory (node_id, inventory_json, free_capacity_json) "
                "VALUES ('agent-marian','{}',?)",
                (json.dumps({"gpus": [
                    {"model": "GeForce GT 635M", "addr": "0000:01:00.0",
                     "in_use_by": None, "passthrough_ready": False,
                     "passthrough_blocker": "driver del host: nouveau"}
                ]}),)
            )

    def test_gpu_inventory_recorre_pve_y_agente(self):
        def fake_driver(node_id):
            if node_id == "pve-1":
                return _PveDriver()
            if node_id == "agent-marian":
                return AgentDriver({"id": "agent-marian", "hostname": "laptop"})
            raise KeyError(node_id)

        async def fake_health(node_id=""):
            return {}

        with mock.patch.object(app, "_driver_for_node", side_effect=fake_driver), \
             mock.patch.object(app, "_gpu_health", side_effect=fake_health):
            inv = asyncio.run(app.gpu_inventory())
            free = asyncio.run(app.gpus_available())

        self.assertEqual({g["model"] for g in inv}, {"RTX 3090", "GeForce GT 635M"})
        gt = next(g for g in inv if g["model"] == "GeForce GT 635M")
        self.assertFalse(gt["passthrough_ready"])
        self.assertEqual(gt["node_id"], "agent-marian")
        self.assertEqual(free, ["RTX 3090"])

    def test_heartbeat_actualiza_count_y_caps_admin(self):
        async def noop(node_id, log):
            return None

        body = app.AgentHeartbeatBody(
            gpus=[
                {"model": "GeForce GT 635M", "addr": "0000:01:00.0",
                 "passthrough_ready": True, "in_use_by": None},
                {"model": "GeForce GT 730", "addr": "0000:02:00.0",
                 "passthrough_ready": False, "in_use_by": None},
            ],
            capabilities={"gpu_count": 2, "gpu_passthrough_count": 1},
            owner_active=True,
        )
        with mock.patch.object(app, "_process_owner_active", side_effect=noop):
            result = asyncio.run(app.agent_heartbeat(body, agent={"node_id": "agent-marian"}))
        self.assertEqual(result, {"ok": True})

        with app.db() as c:
            row = c.execute(
                "SELECT gpus, capabilities_json FROM nodes WHERE id='agent-marian'"
            ).fetchone()
        caps = json.loads(row["capabilities_json"])
        self.assertEqual(row["gpus"], 2)
        self.assertEqual(caps["class"], "shared")
        self.assertEqual(caps["gpu_passthrough_count"], 1)

        node = next(n for n in app._nodes_admin_view() if n["id"] == "agent-marian")
        self.assertEqual(node["gpu_passthrough"], 1)
        self.assertEqual(node["gpu_pending"], 1)
        self.assertEqual(len(node["gpu_inventory"]), 2)


if __name__ == "__main__":
    unittest.main()
