#!/usr/bin/env python3
"""Un solo sitio: landing en /, consola SPA en /consola, assets por allowlist."""
import os, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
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

    def test_landing_copy_and_lead_form_are_production_ready(self):
        r = self.c.get("/")
        self.assertIn("una capacidad propia de tu institución", r.text)
        self.assertIn("fetch('/api/leads'", r.text)
        self.assertNotIn("Mockup navegable", r.text)
        self.assertNotIn("no envía ni almacena datos", r.text)

    def test_consola_is_spa(self):
        for p in ("/consola", "/consola/"):
            r = self.c.get(p)
            self.assertEqual(r.status_code, 200, p)
            self.assertIn('id="login"', r.text, p)

    def test_landing_assets(self):
        for p, ct in (("/support.js", "javascript"), ("/assets/favicon.svg", "svg"), ("/assets/og.png", "png"), ("/assets/consola.png", "png"), ("/assets/consola-evidencia.webp", "webp")):
            r = self.c.get(p)
            self.assertEqual(r.status_code, 200, p)
            self.assertIn(ct, r.headers["content-type"], p)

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
