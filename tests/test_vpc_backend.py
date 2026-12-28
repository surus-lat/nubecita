"""Tests del módulo vpc_backend (NUBECITA-VPC): IPAM transaccional,
renderer nftables puro (deny por default + peerings) y backwards-compat
de ServiceCreate. Sin Docker ni red real."""
import os
os.environ.setdefault("CLOUD_DOMAIN", "cloud.test.invalid")
import sqlite3
import tempfile
import unittest

import vpc_backend as v


def _db() -> sqlite3.Connection:
    fd, path = tempfile.mkstemp(prefix="nubecita_vpc_test_")
    os.close(fd)
    conn = sqlite3.connect(path)
    v.init_schema(conn)
    return conn


class TestIPAM(unittest.TestCase):
    def setUp(self):
        self.conn = _db()

    def test_create_vpc_asigna_subnet_del_pool_en_orden(self):
        a = v.create_vpc(self.conn, "c1", "tenant-a")
        b = v.create_vpc(self.conn, "c2", "tenant-b")
        self.assertEqual(a["cidr"], "10.21.1.0/24")
        self.assertEqual(b["cidr"], "10.21.2.0/24")
        self.assertEqual(a["gateway_ip"], "10.21.1.1")

    def test_create_vpc_no_solapa_subnets(self):
        v.create_vpc(self.conn, "c1", "tenant-a", cidr="10.21.5.0/24")
        with self.assertRaises(v.VpcError):
            v.create_vpc(self.conn, "c2", "tenant-b", cidr="10.21.5.0/24")
        with self.assertRaises(v.VpcError):
            v.create_vpc(self.conn, "c3", "tenant-c", cidr="10.20.0.0/24")  # fuera del pool

    def test_auto_asignacion_saltifica_indices_ocupados(self):
        v.create_vpc(self.conn, "c1", "tenant-a", cidr="10.21.1.0/24")
        v.create_vpc(self.conn, "c2", "tenant-b", cidr="10.21.3.0/24")
        c = v.create_vpc(self.conn, "c3", "tenant-c")
        self.assertEqual(c["cidr"], "10.21.2.0/24")

    def test_allocate_asigna_primera_libre_y_no_repite(self):
        a = v.create_vpc(self.conn, "c1", "tenant-a")
        i1 = v.allocate_ip(self.conn, a["id"], name="db")
        i2 = v.allocate_ip(self.conn, a["id"], name="web")
        self.assertEqual(i1["ip"], "10.21.1.16")
        self.assertEqual(i2["ip"], "10.21.1.17")
        with self.assertRaises(v.VpcError):
            v.reserve_ip(self.conn, a["id"], "10.21.1.16")  # ya tomada

    def test_release_devuelve_la_ip_al_pool(self):
        a = v.create_vpc(self.conn, "c1", "tenant-a")
        v.allocate_ip(self.conn, a["id"], name="db")
        used = v.allocate_ip(self.conn, a["id"], name="web")
        self.assertTrue(v.release_ip(self.conn, used["ip"]))
        again = v.allocate_ip(self.conn, a["id"], name="cache")
        self.assertEqual(again["ip"], used["ip"])  # reutiliza la liberada

    def test_gateway_reservado_no_se_asigna_ni_se_libera(self):
        a = v.create_vpc(self.conn, "c1", "tenant-a")
        with self.assertRaises(v.VpcError):
            v.reserve_ip(self.conn, a["id"], "10.21.1.1")   # gateway
        with self.assertRaises(v.VpcError):
            v.reserve_ip(self.conn, a["id"], "10.21.1.2")   # infra
        with self.assertRaises(v.VpcError):
            v.reserve_ip(self.conn, a["id"], "10.21.9.9")   # fuera de la VPC
        with self.assertRaises(v.VpcError):
            v.release_ip(self.conn, "10.21.1.1")            # reserved != leased

    def test_ips_se_asignan_dentro_del_rango(self):
        a = v.create_vpc(self.conn, "c1", "tenant-a")
        lo, hi = v.VPC_HOST_START, v.VPC_HOST_END
        for _ in range(hi - lo + 1):
            v.allocate_ip(self.conn, a["id"])
        ips = [r["ip"] for r in v.list_ips(self.conn, a["id"]) if r["state"] == "leased"]
        self.assertEqual(len(ips), hi - lo + 1)
        for ip in ips:
            self.assertTrue(v.ip_in_vpc(ip, a["cidr"]))
        with self.assertRaises(v.VpcError):
            v.allocate_ip(self.conn, a["id"])  # pool agotado


class TestPeerings(unittest.TestCase):
    def setUp(self):
        self.conn = _db()
        self.a = v.create_vpc(self.conn, "c1", "tenant-a")
        self.b = v.create_vpc(self.conn, "c2", "tenant-b")

    def test_loop_prohibido(self):
        with self.assertRaises(v.VpcError):
            v.add_peering(self.conn, self.a["id"], self.a["id"])

    def test_proto_y_puertos_validados(self):
        with self.assertRaises(v.VpcError):
            v.add_peering(self.conn, self.a["id"], self.b["id"], proto="ssh")
        with self.assertRaises(v.VpcError):
            v.add_peering(self.conn, self.a["id"], self.b["id"],
                          port_from=100, port_to=50)

    def test_ttl_vencido_desaparece_de_active(self):
        v.add_peering(self.conn, self.a["id"], self.b["id"], ttl_hours=1)
        futuro = "2999-01-01 00:00:00"
        self.assertEqual(v.active_peerings(self.conn, now=futuro), [])
        self.assertEqual(len(v.active_peerings(self.conn)), 1)

    def test_revoke(self):
        p = v.add_peering(self.conn, self.a["id"], self.b["id"])
        self.assertTrue(v.revoke_peering(self.conn, p["id"]))
        self.assertFalse(v.revoke_peering(self.conn, p["id"]))


class TestRendererNft(unittest.TestCase):
    """El renderer es FUNCIÓN PURA: DB (listas) -> texto. Nada de side effects."""

    def _state(self):
        vpcs = [{"id": 1, "cidr": "10.21.1.0/24"}, {"id": 2, "cidr": "10.21.2.0/24"},
                {"id": 3, "cidr": "10.21.3.0/24"}]
        peerings = [{"src_cidr": "10.21.1.0/24", "dst_cidr": "10.21.2.0/24",
                     "proto": "tcp", "port_from": 5432, "port_to": 5432,
                     "direction": "src_to_dst"}]
        return vpcs, peerings

    def test_intra_vpc_permitido(self):
        vpcs, peerings = self._state()
        txt = v.render_nftables(vpcs, peerings)
        for cidr in ("10.21.1.0/24", "10.21.2.0/24", "10.21.3.0/24"):
            self.assertIn(f"ip saddr {cidr} ip daddr {cidr} accept", txt)

    def test_deny_por_default_entre_vpcs(self):
        vpcs, peerings = self._state()
        txt = v.render_nftables(vpcs, peerings)
        # sin peering entre 1 y 3: drop en ambos sentidos
        self.assertIn("ip saddr 10.21.1.0/24 ip daddr 10.21.3.0/24 drop", txt)
        self.assertIn("ip saddr 10.21.3.0/24 ip daddr 10.21.1.0/24 drop", txt)

    def test_peering_solo_su_puerto_y_sentido(self):
        vpcs, peerings = self._state()
        txt = v.render_nftables(vpcs, peerings)
        self.assertIn("ip saddr 10.21.1.0/24 ip daddr 10.21.2.0/24 tcp dport 5432 accept", txt)
        # el drop del par 1<->2 existe pero VA DESPUÉS del accept (first-match)
        i_acc = txt.index("tcp dport 5432 accept")
        i_drop = txt.index("ip saddr 10.21.1.0/24 ip daddr 10.21.2.0/24 drop")
        self.assertLess(i_acc, i_drop)
        # sentido inverso no está abierto: solo drop 2->1
        self.assertNotIn("ip saddr 10.21.2.0/24 ip daddr 10.21.1.0/24 tcp dport 5432 accept", txt)
        self.assertIn("ip saddr 10.21.2.0/24 ip daddr 10.21.1.0/24 drop", txt)

    def test_peering_bidireccional_abre_ambos_sentidos(self):
        vpcs, _ = self._state()
        peerings = [{"src_cidr": "10.21.1.0/24", "dst_cidr": "10.21.2.0/24",
                     "proto": "any", "port_from": 0, "port_to": 65535,
                     "direction": "bidirectional"}]
        txt = v.render_nftables(vpcs, peerings)
        self.assertIn("ip saddr 10.21.1.0/24 ip daddr 10.21.2.0/24 accept", txt)
        self.assertIn("ip saddr 10.21.2.0/24 ip daddr 10.21.1.0/24 accept", txt)

    def test_table_y_hook(self):
        vpcs, peerings = self._state()
        txt = v.render_nftables(vpcs, peerings)
        self.assertIn("table inet nubecita_vpc {", txt)
        self.assertIn("type filter hook forward priority filter + 1", txt)

    def test_es_pura_mismo_input_mismo_output(self):
        vpcs, peerings = self._state()
        self.assertEqual(v.render_nftables(vpcs, peerings),
                         v.render_nftables(vpcs, peerings))


class TestNftApplyGate(unittest.TestCase):
    def test_default_no_aplica(self):
        os.environ.pop("VPC_NFT_APPLY", None)
        self.assertFalse(v.nft_apply_enabled())
        out = v.apply_ruleset("table inet t { }")
        self.assertFalse(out["applied"])
        self.assertIn("dry-run", out["reason"])

    def test_gate_on(self):
        os.environ["VPC_NFT_APPLY"] = "1"
        try:
            self.assertTrue(v.nft_apply_enabled())
        finally:
            os.environ.pop("VPC_NFT_APPLY", None)


class TestServiceCreateBackwardsCompat(unittest.TestCase):
    """ServiceCreate debe seguir aceptando payloads viejos (sin vpc/volumes/stateful)
    y los nuevos campos deben ser opcionales."""

    @classmethod
    def setUpClass(cls):
        import app as app_mod
        cls.app_mod = app_mod

    def test_payload_viejo_valida(self):
        m = self.app_mod.ServiceCreate(name="svc", image="nginx:alpine", port=80)
        self.assertIsNone(m.vpc)
        self.assertIsNone(m.volumes)
        self.assertIsNone(m.stateful)
        dumped = m.model_dump(exclude_none=True)
        for k in ("vpc", "volumes", "stateful"):
            self.assertNotIn(k, dumped)  # no ensucia payloads downstream

    def test_payload_nuevo_valida(self):
        m = self.app_mod.ServiceCreate(
            name="svc", image="nginx:alpine",
            vpc="mi-vpc", volumes={"/data": "/var/lib/data"}, stateful=True)
        self.assertEqual(m.vpc, "mi-vpc")
        self.assertEqual(m.volumes, {"/data": "/var/lib/data"})
        self.assertTrue(m.stateful)


class TestDefaultVPC(unittest.TestCase):
    """NUBECITA-VPC: VPC default por tenant (creación idempotente + pool + gateway)."""

    def setUp(self):
        self.conn = _db()

    def test_ensure_default_vpc_crea_y_es_idempotente(self):
        a = v.ensure_default_vpc(self.conn, "c1")
        b = v.ensure_default_vpc(self.conn, "c1")
        self.assertIsNotNone(a)
        self.assertEqual(a["name"], "default")
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(a["cidr"], b["cidr"])
        n = self.conn.execute("SELECT COUNT(*) FROM vpcs WHERE client_id='c1'").fetchone()[0]
        self.assertEqual(n, 1)

    def test_ensure_default_vpc_saltifica_subnets_ocupadas(self):
        v.create_vpc(self.conn, "c1", "tenant-a", cidr="10.21.1.0/24")
        d = v.ensure_default_vpc(self.conn, "c2")
        self.assertEqual(d["cidr"], "10.21.2.0/24")

    def test_default_vpc_reserva_gateway(self):
        d = v.ensure_default_vpc(self.conn, "c1")
        st = self.conn.execute("SELECT state FROM vpc_ips WHERE vpc_id=? AND name='gateway'",
                               (d["id"],)).fetchone()[0]
        self.assertEqual(st, "reserved")

    def test_default_vpc_asigna_ips_a_services(self):
        d = v.ensure_default_vpc(self.conn, "c1")
        i1 = v.allocate_ip(self.conn, d["id"], name="svc-a")
        self.assertTrue(i1["ip"].startswith("10.21."))
        self.assertNotEqual(i1["ip"], d["gateway_ip"])


    def test_release_ip_devuelve_la_lease_al_pool(self):
        # NUBECITA-VPC: al borrar un service la lease se libera y la IP se reasigna
        vpc = v.ensure_default_vpc(self.conn, "c1")
        lease = v.allocate_ip(self.conn, vpc["id"], "svc-1", "service", "svc-1")
        self.assertTrue(v.release_ip(self.conn, lease["ip"]))
        lease2 = v.allocate_ip(self.conn, vpc["id"], "svc-2", "service", "svc-2")
        self.assertEqual(lease2["ip"], lease["ip"])  # la IP liberada vuelve al pool


if __name__ == "__main__":
    unittest.main()