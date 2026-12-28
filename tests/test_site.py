#!/usr/bin/env python3
"""Un solo sitio: landing en /, consola SPA en /consola, assets por allowlist."""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import os, sys, tempfile, unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
os.environ.setdefault("CLOUDAPI_DB", os.path.join(tempfile.mkdtemp(prefix="site_test_"), "t.db"))
os.environ.setdefault("FEDERATION_DB", os.path.join(tempfile.mkdtemp(prefix="site_fed_"), "f.db"))

import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


class SiteRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = TestClient(app.app)

    def test_root_is_landing(self):
        r = self.c.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn('href="/consola"', r.text)
        self.assertNotIn('id="login"', r.text)

    def test_consola_is_spa(self):
        for p in ("/consola", "/consola/"):
            r = self.c.get(p)
            self.assertEqual(r.status_code, 200, p)
            self.assertIn('id="login"', r.text, p)

    def test_landing_assets(self):
        for p, ct in (
            ("/support.js", "javascript"),
            ("/background-integration.js", "javascript"),
            ("/device-graph.js", "javascript"),
            ("/nubecita-story.js", "javascript"),
            ("/assets/favicon.svg", "svg"),
            ("/assets/og.png", "png"),
            ("/assets/consola.png", "png"),
        ):
            r = self.c.get(p)
            self.assertEqual(r.status_code, 200, p)
            self.assertIn(ct, r.headers["content-type"], p)

    def test_landing_identical_and_org_subdomain_routing(self):
        import re, shutil, subprocess
        from pathlib import Path
        landing_disk = Path(HERE, "website", "public", "index.html").read_text(encoding="utf-8")
        root_html = self.c.get("/").text
        self.assertEqual(root_html, landing_disk)
        self.assertIn("Activar la central de la institución", root_html)
        self.assertIn("Vincular otros equipos de cómputo", root_html)
        self.assertIn("Catálogo de modelos", root_html)
        self.assertIn("Servicios elásticos", root_html)
        self.assertIn("Clústeres Slurm", root_html)

        spa_html = self.c.get("/consola").text
        self.assertIn("Capacidad propia de IA", spa_html)
        self.assertIn("NUBECITA", spa_html)
        self.assertNotIn("Consola nubeCITA", spa_html)
        self.assertNotIn("Servicio de cómputo CITA", spa_html)

        node = shutil.which("node")
        if node:
            gw_html = Path(HERE, "website", "public", "consola", "index.html").read_text(encoding="utf-8")
            script = re.search(r"<script>(.*?)</script>", gw_html, re.S).group(1)
            probe = script + """
const assert = require('node:assert/strict');
assert.equal(resolveOrgInstance('ana@acme.com.ar').url, 'https://acme.nubecita.lat');
assert.equal(resolveOrgInstance('docente@unrn.edu.ar').url, 'https://unrn.nubecita.lat');
assert.equal(resolveOrgInstance('it@sede.hospital.gob.ar').url, 'https://hospital.nubecita.lat');
assert.equal(resolveOrgInstance('marian@surus.lat').url, 'https://surus.nubecita.lat');
assert.equal(resolveOrgInstance('user@uba.ar').url, 'https://uba.nubecita.lat');
assert.ok(resolveOrgInstance('juan@gmail.com').error);
"""
            r = subprocess.run([node, "-e", probe], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_no_arbitrary_files(self):
        for p in ("/assets/..%2F..%2Fapp.py", "/assets/index.html", "/assets/nope.png"):
            self.assertEqual(self.c.get(p).status_code, 404, p)

    def test_spa_absolute_paths_still_served(self):
        self.assertEqual(self.c.get("/app-admin.js").status_code, 200)
        self.assertEqual(self.c.get("/api/health").json()["ok"], True)

    def test_root_falls_back_to_console_without_landing(self):
        orig = app.LANDING_DIR
        app.LANDING_DIR = tempfile.mkdtemp()
        try:
            self.assertIn('id="login"', self.c.get("/").text)
        finally:
            app.LANDING_DIR = orig


if __name__ == "__main__":
    unittest.main(verbosity=2)
