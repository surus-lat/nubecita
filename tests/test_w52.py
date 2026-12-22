"""W5.2: el gateway SSH (gw_user, que consume gateway/gwssh) resuelve el destino real de una VM en
un nodo agent, y la VM recibe la clave del cliente (y la de salto) via el spec al agente."""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import json, os, sys, tempfile, unittest

os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ["ADMIN_TOKEN"] = os.environ["CLOUDAPI_ADMIN_TOKEN"] = "adm-w52"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


class GwUserAgent(unittest.TestCase):
    def setUp(self):
        with app.db() as c:
            c.execute("DELETE FROM resources"); c.execute("DELETE FROM agent_inventory")
            c.execute("DELETE FROM nodes WHERE id='ag-1'")
            c.execute("INSERT INTO nodes (id, kind, endpoint, status) VALUES ('ag-1','agent','','online')")
            c.execute("INSERT INTO resources (client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,node_id,host_id) "
                      "VALUES ('u','vm','6177','x',1,1024,8,'running','ag-1','hag6177')")
            c.execute("INSERT INTO agent_inventory (node_id,last_seen,inventory_json,free_capacity_json,ssh_reach_json) "
                      "VALUES ('ag-1',datetime('now'),'{}','{}',?)",
                      (json.dumps({"default": {"host": "192.0.2.10", "port": 22}, "6177": {"host": "192.0.2.10", "port": 2277}}),))

    def test_gw_user_devuelve_destino_del_agente(self):
        r = TestClient(app.app, client=("127.0.0.1", 5000)).get("/internal/gw-user/hag6177")
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual((d["host"], d["port"]), ("192.0.2.10", 2277))
        self.assertEqual(d["ip"], "192.0.2.10", "gwssh viejo usa 'ip': tambien debe apuntar al agente")

    def test_gwssh_usa_el_puerto(self):
        g = open(os.path.join(os.path.dirname(app.__file__), "gateway", "gwssh")).read()
        self.assertIn('-p "$PORT"', g)


class SpecKeys(unittest.TestCase):
    def test_spec_al_agente_lleva_ssh_keys_lista(self):
        import inspect
        src = inspect.getsource(app._provision_vm_bg)
        i = src.index('if getattr(drv, "kind", "") == "agent"')
        block = src[i:i + 2500]
        self.assertIn('"ssh_keys": keys', block)
        self.assertNotIn('"ssh_key":', block, "el runtime del agente lee ssh_keys, no ssh_key")


if __name__ == "__main__":
    unittest.main(verbosity=2)
