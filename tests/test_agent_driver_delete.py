import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from drivers.agent import AgentDriver


class TestAgentDriverEnsureGone(unittest.TestCase):
    def _driver(self, heartbeat):
        d = AgentDriver({"id": "agent-test"})
        d._get_last_heartbeat = lambda: heartbeat
        self.calls = []
        d._enqueue_command = lambda op, args: self.calls.append((op, args)) or 7

        async def wait_ack(command_id):
            return {}

        d._wait_ack = wait_ack
        return d

    def test_heartbeat_empty_inventory_still_sends_delete(self):
        d = self._driver({"last_seen": "now", "inventory_json": "{}"})
        asyncio.run(d.ensure_gone(6100))
        self.assertEqual(self.calls, [("delete", {"vmid": 6100})])

    def test_no_heartbeat_is_noop(self):
        d = self._driver(None)
        asyncio.run(d.ensure_gone(6100))
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
