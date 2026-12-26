"""W6.2: el dedup de suspend/resume compara el vmid exacto (antes LIKE '%"vmid": 61%' matcheaba 610)."""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import json, os, sys, tempfile, unittest

os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ["ADMIN_TOKEN"] = os.environ["CLOUDAPI_ADMIN_TOKEN"] = "adm-w62"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import asyncio, logging  # noqa: E402
import app  # noqa: E402


class DedupExacto(unittest.TestCase):
    def test_vmid_prefijo_no_bloquea_otro(self):
        log = logging.getLogger("t")
        with app.db() as c:
            for t in ("resources", "agent_commands"):
                c.execute(f"DELETE FROM {t}")
            c.execute("DELETE FROM nodes WHERE id='ag-62'")
            c.execute("INSERT INTO nodes (id, kind, endpoint, status, labels_json) "
                      "VALUES ('ag-62','agent','','online',?)", (json.dumps({"class": "shared"}),))
            for vmid in ("6101", "61010"):
                c.execute("INSERT INTO resources (client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,node_id,"
                          "host_id,interruptible) VALUES ('u','vm',?,'x',1,1024,8,'running','ag-62','h'||?,1)",
                          (vmid, vmid))
            # ya hay un suspend activo para 61010; 6101 es prefijo de ese texto
            c.execute("INSERT INTO agent_commands (node_id, op, args_json, state, created_at) "
                      "VALUES ('ag-62','suspend',?,'pending',datetime('now'))", (json.dumps({"vmid": 61010}),))
        asyncio.run(app._process_owner_active("ag-62", log))
        with app.db() as c:
            got = sorted(json.loads(r[0])["vmid"] for r in c.execute(
                "SELECT args_json FROM agent_commands WHERE node_id='ag-62' AND op='suspend'"))
        self.assertEqual(got, [6101, 61010], "6101 debe recibir su suspend y 61010 no duplicarse")


if __name__ == "__main__":
    unittest.main(verbosity=2)
