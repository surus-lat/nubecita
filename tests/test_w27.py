"""W2.7: regresion 'failed es terminal en todos lados' + create_vm usa el nodo destino para _next_vmid."""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio, os, sys, tempfile, unittest

os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ.setdefault("CLOUDAPI_ADMIN_TOKEN", "x")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402
import lifecycle  # noqa: E402


def put(status, vmid="6100", node="pve-1", kind="vm", client="c1", cpu=4):
    with app.db() as c:
        c.execute("INSERT INTO resources (client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,node_id) "
                  "VALUES (?,?,?,?,?,?,?,?,?)", (client, kind, vmid, "x", cpu, 1024, 10, status, node))


class FailedIsTerminal(unittest.TestCase):
    def setUp(self):
        with app.db() as c:
            c.execute("DELETE FROM resources")

    def test_failed_no_ocupa_capacidad(self):
        put("failed", cpu=8)
        self.assertEqual(app._node_assigned("pve-1")["cpu"], 0)
        self.assertNotIn("failed", lifecycle.OCCUPIES_NODE)

    def test_vmid_de_failed_se_puede_reinsertar(self):
        # el INSERT ... WHERE NOT EXISTS de create_vm no debe tratar 'failed' como vivo
        put("failed")
        src = open(app.__file__, encoding="utf-8").read()
        self.assertNotIn("SELECT 1 FROM resources WHERE kind='vm' AND ref_id=? AND status != 'deleted'", src)

    def test_ningun_lector_vm_trata_failed_como_vivo(self):
        import re
        bad = [i for i, l in enumerate(open(app.__file__, encoding="utf-8"), 1)
               if "kind='vm'" in l and re.search(r"status\s*!=\s*'deleted'", l)]
        self.assertEqual(bad, [], f"lectores de VM con status!='deleted' (failed quedaria vivo): {bad}")

    def test_admin_action_404_sobre_failed(self):
        put("failed", vmid="6200")
        with self.assertRaises(app.HTTPException) as cx:
            asyncio.run(app._admin_vm_action(6200, "start", client_id="c1"))
        self.assertEqual(cx.exception.status_code, 404)


class CreateUsaNodoDestino(unittest.TestCase):
    def test_create_vm_pasa_node_id(self):
        src = open(app.__file__, encoding="utf-8").read()
        self.assertIn('_next_vmid(kind="qemu" if is_qemu_vm else "lxc", node_id=node["id"])', src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
