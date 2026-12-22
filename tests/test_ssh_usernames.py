"""Tests del formato SSH {org}-{6}: composición, unicidad atómica, gateway,
respuestas de API y conservación de reglas Cloudflare. Uso: python test_ssh_usernames.py"""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import os
import re
import sqlite3
import sys
import tempfile
import unittest

os.environ["CLOUDAPI_DB"] = tempfile.mktemp(suffix=".db")
os.environ.setdefault("CLOUDAPI_ADMIN_TOKEN", "x")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402

NEW_SHAPE = re.compile(r"^[a-z0-9-]{1,25}-[a-z0-9]{6}$")


class HostIdComposition(unittest.TestCase):
    def test_slug_mas_sufijo_6(self):
        for _ in range(50):
            h = app._ssh_host_id("Acme Corp")
            self.assertRegex(h, r"^acme-corp-[a-z0-9]{6}$")
            self.assertLessEqual(len(h), 32)

    def test_sufijo_aleatorio_de_6(self):
        ids = {app._ssh_host_id("acme") for _ in range(200)}
        self.assertTrue(all(NEW_SHAPE.match(i) for i in ids))
        self.assertGreater(len(ids), 100, "el sufijo debe ser aleatorio")

    def test_slug_con_guiones_no_se_reparte(self):
        h = app._ssh_host_id("acme-org")
        self.assertRegex(h, r"^acme-org-[a-z0-9]{6}$")

    def test_org_larga_se_trunca_a_25(self):
        h = app._ssh_host_id("a" * 80)
        self.assertRegex(h, r"^a{25}-[a-z0-9]{6}$")
        self.assertEqual(len(h), 32)

    def test_org_maligna_saneada(self):
        for bad in ["'; rm -rf / #", "$(whoami)", "a b\tc", "../../etc/passwd", "ACME!!", "-x--y-"]:
            h = app._ssh_host_id(bad)
            self.assertRegex(h, NEW_SHAPE)
            self.assertLessEqual(len(h), 32)
            self.assertTrue(app._ssh_user_safe(h))

    def test_slug_vacio_fallback_determinista(self):
        self.assertEqual(app._ssh_org_prefix(""), "vm")
        self.assertEqual(app._ssh_org_prefix("!!!"), "vm")
        self.assertRegex(app._ssh_host_id("!!!"), r"^vm-[a-z0-9]{6}$")


class UnicidadDB(unittest.TestCase):
    def setUp(self):
        with app.db() as c:
            c.execute("DELETE FROM resources")

    def _insert(self, host_id, ref):
        with app.db() as c:
            c.execute(
                "INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb, disk_gb, status, host_id, node_id) "
                "VALUES ('u','vm',?,?,1,1024,8,'running',?,'pve-1')",
                (ref, ref, host_id))

    def test_indice_unique_para_formato_nuevo(self):
        self._insert("acme-aaaaaa", "9001")
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert("acme-aaaaaa", "9002")

    def test_mismo_sufijo_distinto_org_ok(self):
        self._insert("acme-aaaaaa", "9001")
        self._insert("otra-aaaaaa", "9002")

    def test_legacy_duplicados_no_rompen(self):
        self._insert("abc123", "9001")  # legacy: sin guion, fuera del índice
        self._insert("abc123", "9002")  # duplicado legacy permitido (startup safe)

    def test_precheck_reintenta_colision(self):
        self._insert("acme-aaaaaa", "9001")
        seq = ["acme-aaaaaa", "acme-bbbbbb"]
        saved = app._ssh_host_id
        app._ssh_host_id = lambda u: seq.pop(0)
        try:
            self.assertEqual(app._gen_host_id("acme"), "acme-bbbbbb")
        finally:
            app._ssh_host_id = saved


class GatewayLookup(unittest.TestCase):
    def setUp(self):
        with app.db() as c:
            c.execute("DELETE FROM resources")
            c.execute(
                "INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb, disk_gb, status, host_id, node_id) "
                "VALUES ('acme','vm','9100','v',1,1024,8,'running','acme-org-x7k2m9','pve-1')")

    def test_lookup_por_host_id_completo(self):
        with app.db() as c:
            r = c.execute("SELECT ref_id FROM resources WHERE kind='vm' AND host_id=? AND status='running'",
                          ("acme-org-x7k2m9",)).fetchone()
            self.assertIsNotNone(r, "el gateway resuelve por el host_id COMPLETO")
            p = c.execute("SELECT ref_id FROM resources WHERE kind='vm' AND host_id=? AND status='running'",
                          ("acme-org",)).fetchone()
            self.assertIsNone(p, "no se re-parsea el org por splitting")

    def test_charset_y_limite_32(self):
        self.assertTrue(app._ssh_user_safe("abc123"))     # legacy 6 chars
        self.assertTrue(app._ssh_user_safe("h6177"))
        self.assertTrue(app._ssh_user_safe("acme-org-x7k2m9"))
        self.assertFalse(app._ssh_user_safe("a" * 33))
        self.assertFalse(app._ssh_user_safe("Acme"))
        self.assertFalse(app._ssh_user_safe("a b"))
        self.assertFalse(app._ssh_user_safe(""))


class DominioYRespuestas(unittest.TestCase):
    def test_ssh_domain_default(self):
        self.assertEqual(app.SSH_DOMAIN, "ssh.nubecita.lat")
        self.assertEqual(app.SSH_LEGACY_DOMAIN, "ssh.surus.lat")

    def test_brand_expone_ssh_domain(self):
        self.assertEqual(app.brand()["ssh_domain"], "ssh.nubecita.lat")

    def test_ssh_url_usa_host_id_completo(self):
        src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py")).read()
        self.assertIn('ssh_url = f"ssh {host_id}@{SSH_DOMAIN}"', src)


class CloudflareRules(unittest.TestCase):
    def setUp(self):
        self.saved = (app._cf_tunnel_ingress, app._cf_request)
        self.put = None

    def tearDown(self):
        app._cf_tunnel_ingress, app._cf_request = self.saved

    def _run(self, ingress):
        app._cf_tunnel_ingress = lambda: [dict(r) for r in ingress]

        def fake_req(method, path, body=None):
            self.put = body
            return {"success": True}

        app._cf_request = fake_req
        app.cf_set_ssh_host("cualquier-host")
        return self.put["config"]["ingress"]

    def test_legacy_preservada_y_nueva_agregada(self):
        out = self._run([
            {"hostname": app.CLOUD_DOMAIN, "service": "http://localhost:8088"},
            {"hostname": "ssh.surus.lat", "service": "ssh://10.20.0.20:2222"},
            {"hostname": "old.cloud.test.invalid", "service": "ssh://10.20.0.21:22"},
            {"service": "http_status:404"},
        ])
        ssh_rules = sorted(r["hostname"] for r in out if str(r.get("service", "")).startswith("ssh://"))
        self.assertEqual(ssh_rules, ["ssh.nubecita.lat", "ssh.surus.lat"])
        self.assertTrue(any(r.get("hostname") == app.CLOUD_DOMAIN
                            and str(r.get("service", "")).startswith("http://") for r in out))
        self.assertEqual(sum(1 for r in out if str(r.get("service", "")).startswith("http_status")), 1)

    def test_sin_legacy_no_se_inventa(self):
        out = self._run([{"hostname": app.CLOUD_DOMAIN, "service": "http://localhost:8088"}])
        ssh_rules = [r["hostname"] for r in out if str(r.get("service", "")).startswith("ssh://")]
        self.assertEqual(ssh_rules, ["ssh.nubecita.lat"])

    def test_idempotente(self):
        out1 = self._run([
            {"hostname": app.CLOUD_DOMAIN, "service": "http://localhost:8088"},
            {"hostname": "ssh.surus.lat", "service": "ssh://10.20.0.20:2222"},
        ])
        out2 = self._run(out1)
        key = lambda out: sorted((str(r.get("hostname")), str(r.get("service"))) for r in out)
        self.assertEqual(key(out1), key(out2))

    def test_legacy_deshabilitada_explicita(self):
        saved = app.SSH_LEGACY_DOMAIN
        app.SSH_LEGACY_DOMAIN = ""
        try:
            out = self._run([{"hostname": "ssh.surus.lat", "service": "ssh://10.20.0.20:2222"}])
            ssh_rules = [r for r in out if str(r.get("service", "")).startswith("ssh://")]
            self.assertEqual(ssh_rules, [{"hostname": "ssh.nubecita.lat",
                                          "service": f"ssh://{app.GATEWAY_IP}:2222"}])
        finally:
            app.SSH_LEGACY_DOMAIN = saved

    # ── orden: la regla SSH exacta debe gana a cualquier wildcard http ──

    def test_reglas_ssh_delante_de_wildcards(self):
        out = self._run([
            {"hostname": app.CLOUD_DOMAIN, "service": "http://localhost:8088"},
            {"hostname": "example.nubecita.lat", "service": "http://localhost:8088"},
            {"hostname": "*.nubecita.lat", "service": "http://localhost:8088"},
            {"hostname": "ssh.surus.lat", "service": "ssh://10.20.0.20:2222"},
            {"service": "http_status:404"},
        ])
        first_ssh = next(i for i, r in enumerate(out)
                         if str(r.get("service", "")).startswith("ssh://"))
        first_wild = next(i for i, r in enumerate(out)
                          if str(r.get("hostname", "")).startswith("*"))
        self.assertLess(first_ssh, first_wild,
                        "la regla SSH exacta debe ir ANTES que *.nubecita.lat")
        self.assertEqual(out[first_ssh]["hostname"], "ssh.nubecita.lat")
        # wildcards y apex http preservadas, catch-all única al final
        self.assertTrue(any(r.get("hostname") == "*.nubecita.lat" for r in out))
        self.assertTrue(any(r.get("hostname") == app.CLOUD_DOMAIN for r in out))
        self.assertEqual(sum(1 for r in out if str(r.get("service", "")).startswith("http_status")), 1)
        self.assertEqual(out[-1].get("service"), "http_status:404")

    def test_autocorrege_ingress_buggy_previo(self):
        # corrida previa del código defectuoso: ssh.nubecita.lat appendeada
        # DESPUÉS de la wildcard -> queda shadoweada. Debe autocorregirse.
        out = self._run([
            {"hostname": app.CLOUD_DOMAIN, "service": "http://localhost:8088"},
            {"hostname": "*.nubecita.lat", "service": "http://localhost:8088"},
            {"hostname": "ssh.nubecita.lat", "service": "ssh://10.20.0.20:2222"},
            {"service": "http_status:404"},
        ])
        idx = next(i for i, r in enumerate(out)
                   if r.get("hostname") == "ssh.nubecita.lat")
        wild = next(i for i, r in enumerate(out)
                    if str(r.get("hostname", "")).startswith("*"))
        self.assertLess(idx, wild, "regla SSH reinsertada al frente")
        self.assertEqual(sum(1 for r in out if r.get("hostname") == "ssh.nubecita.lat"), 1)
        self.assertEqual(out[idx]["service"], f"ssh://{app.GATEWAY_IP}:2222")

    def test_http_exacta_para_ssh_domain_se_reemplaza(self):
        # una regla http:// exacta sobre ssh.nubecita.lat shadowearía la ssh://
        # si se dejara: debe reemplazarse explícitamente, no convivir.
        out = self._run([
            {"hostname": app.CLOUD_DOMAIN, "service": "http://localhost:8088"},
            {"hostname": "ssh.nubecita.lat", "service": "http://localhost:8088"},
            {"hostname": "*.nubecita.lat", "service": "http://localhost:8088"},
        ])
        exactas = [r for r in out if r.get("hostname") == "ssh.nubecita.lat"]
        self.assertEqual(len(exactas), 1)
        self.assertTrue(str(exactas[0].get("service", "")).startswith("ssh://"))

    def test_idempotencia_con_wildcards(self):
        base = [
            {"hostname": app.CLOUD_DOMAIN, "service": "http://localhost:8088"},
            {"hostname": "*.nubecita.lat", "service": "http://localhost:8088"},
            {"hostname": "ssh.surus.lat", "service": "ssh://10.20.0.20:2222"},
        ]
        out1 = self._run(base)
        out2 = self._run(out1)
        self.assertEqual(out1, out2, "dos corridas seguidas dejan el mismo ingress")

    def test_duplicados_administrados_se_colapsan(self):
        out = self._run([
            {"hostname": app.CLOUD_DOMAIN, "service": "http://localhost:8088"},
            {"hostname": app.SSH_DOMAIN, "service": "ssh://10.20.0.20:2222"},
            {"hostname": "*.nubecita.lat", "service": "http://localhost:8088"},
            {"hostname": app.SSH_DOMAIN, "service": "ssh://127.0.0.1:9999"},
            {"hostname": "ssh.surus.lat", "service": "ssh://10.20.0.20:2222"},
            {"hostname": "ssh.surus.lat", "service": "ssh://10.20.0.20:2222"},
            {"service": "http_status:404"},
        ])
        self.assertEqual(sum(1 for r in out if r.get("hostname") == app.SSH_DOMAIN), 1)
        self.assertEqual(sum(1 for r in out if r.get("hostname") == "ssh.surus.lat"), 1)
        self.assertEqual(out[0]["hostname"], app.SSH_DOMAIN)
        self.assertEqual(out[1]["hostname"], "ssh.surus.lat")
        self.assertEqual(out[0]["service"], f"ssh://{app.GATEWAY_IP}:2222")
        self.assertEqual(sum(1 for r in out if str(r.get("service", "")).startswith("http_status")), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
