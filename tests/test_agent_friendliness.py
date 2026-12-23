#!/usr/bin/env python3
"""Contrato agent-first: discovery, errores accionables, dry-run y paginación.

Estos tests fijan lo que un agente autónomo necesita antes de operar:
1) descubrir capacidades sin leer el código;
2) recibir code + next + request_id ante un error;
3) simular VM/servicio sin crear recursos;
4) paginar y seguir links/ids canónicos.
"""
import os

os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
os.environ.setdefault(
    "CLOUDAPI_DB", os.path.join(tempfile.mkdtemp(prefix="agent_test_"), "a.db")
)
os.environ.setdefault(
    "FEDERATION_DB", os.path.join(tempfile.mkdtemp(prefix="agent_fed_"), "f.db")
)

import app as app_mod  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def _seed_user(username: str, token: str, credits: float = 1000.0,
               cpu_quota: int = 32, ram_quota_mb: int = 65536,
               max_containers: int = 10):
    with app_mod.db() as c:
        c.execute(
            "INSERT OR REPLACE INTO users "
            "(username, role, token_hash, cpu_quota, ram_quota_mb, disk_quota_gb, "
            " max_vms, max_containers, credits) "
            "VALUES (?, 'client', ?, ?, ?, 500, 10, ?, ?)",
            (username, app_mod._hash(token), cpu_quota, ram_quota_mb,
             max_containers, credits),
        )
        c.execute(
            "INSERT OR REPLACE INTO clients "
            "(id, token_hash, cpu_quota, ram_quota_mb, disk_quota_gb, max_vms, ssh_key) "
            "VALUES (?, ?, ?, ?, 500, 10, 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA test@user')",
            (username, app_mod._hash(token), cpu_quota, ram_quota_mb),
        )
        c.execute(
            "INSERT OR REPLACE INTO user_tokens (username, token_hash, label) "
            "VALUES (?, ?, 'agent-test')",
            (username, app_mod._hash(token)),
        )
    return {"Authorization": f"Bearer {token}"}


class AgentFriendlinessTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app_mod.ADMIN_TOKEN = "adm-agent-test"
        app_mod._init_db()
        app_mod._init_users()
        app_mod._migrate_users()
        app_mod._credit_rates_init()
        app_mod._migrate_user_tokens()
        app_mod._migrate_nodes()
        app_mod._migrate_agent_tables()
        app_mod._migrate_federation()
        app_mod._migrate_tickets()
        cls.client = TestClient(app_mod.app)
        cls.hdr = _seed_user("agentalice", "tok-agentalice")

    def test_manifest_and_llms_are_agent_discoverable(self):
        r = self.client.get("/.well-known/nubecita.json")
        self.assertEqual(r.status_code, 200, r.text)
        m = r.json()
        self.assertEqual(m["version"], "1.1")
        self.assertIn("/openapi.json", m["openapi"])
        self.assertEqual(m["auth"]["recommended"], "device_flow")
        self.assertEqual(
            m["auth"]["methods"]["device_flow"]["poll"]["path"],
            "/auth/device/token",
        )
        self.assertIn("code", m["errors"]["fields"])
        self.assertIn("/vm", m["pagination"]["endpoints"])
        dry = {e["path"] for e in m["dry_run"]["endpoints"]}
        self.assertEqual(dry, {"/vm/plan", "/service/plan"})
        self.assertEqual(m["idempotency"]["vm"].split()[0], "POST")

        txt = self.client.get("/llms.txt")
        self.assertEqual(txt.status_code, 200)
        self.assertIn("/.well-known/nubecita.json", txt.text)
        self.assertIn("/vm/plan", txt.text)
        self.assertIn("Retry-After", txt.text)

    def test_error_envelope_is_consistent_and_actionable(self):
        r = self.client.get("/quota")
        self.assertEqual(r.status_code, 401, r.text)
        body = r.json()
        self.assertEqual(body["code"], "missing_token")
        self.assertIn("Bearer", body["detail"])
        self.assertEqual(body["next"]["action"], "authenticate")
        self.assertEqual(body["request_id"], r.headers.get("x-request-id"))

        nf = self.client.get("/definitely-not-a-route")
        self.assertEqual(nf.status_code, 404)
        self.assertEqual(nf.json()["code"], "not_found")

        bad = self.client.post("/service/plan", headers=self.hdr, json={})
        self.assertEqual(bad.status_code, 422, bad.text)
        vb = bad.json()
        self.assertEqual(vb["code"], "validation_error")
        self.assertIn("fields", vb)
        self.assertTrue({f["field"] for f in vb["fields"]})

    def test_service_plan_matches_create_name_and_replicated_quota(self):
        payload = {"name": "Demo API", "image": "nginx:1.27", "cpu": 1,
                   "ram_mb": 512, "replicas": 2}
        with app_mod.db() as c:
            before = c.execute(
                "SELECT COUNT(*) FROM resources WHERE client_id='agentalice'"
            ).fetchone()[0]
        r = self.client.post("/service/plan", headers=self.hdr, json=payload)
        self.assertEqual(r.status_code, 200, r.text)
        plan = r.json()
        with app_mod.db() as c:
            after = c.execute(
                "SELECT COUNT(*) FROM resources WHERE client_id='agentalice'"
            ).fetchone()[0]
        self.assertEqual(before, after, "dry-run no debe insertar recursos")
        self.assertTrue(plan["dry_run"])
        self.assertTrue(plan["can_create"], plan["blockers"])
        self.assertTrue(plan["plan"]["name"].startswith("agentalice-"))
        self.assertEqual(plan["plan"]["name"], plan["plan"]["job_id"])
        self.assertIn(plan["plan"]["name"], plan["plan"]["service_url"])
        self.assertEqual(plan["plan"]["resources"]["cpu_total"], 2)
        self.assertEqual(plan["plan"]["resources"]["ram_mb_total"], 1024)
        self.assertEqual(plan["next"], {"method": "POST", "path": "/service"})

        hdr = _seed_user("agentlimited", "tok-agentlimited")
        created = self.client.post("/me/tokens", headers=hdr, json={
            "label": "read-only-planner", "scopes": ["service", "read"],
            "max_replicas": 1,
        })
        self.assertEqual(created.status_code, 200, created.text)
        api_hdr = {"Authorization": f"Bearer {created.json()['token']}"}
        limited = self.client.post(
            "/service/plan", headers=api_hdr,
            json={"name": "x", "image": "nginx", "replicas": 2},
        )
        self.assertEqual(limited.status_code, 200, limited.text)
        body = limited.json()
        self.assertFalse(body["can_create"])
        self.assertIn("replicas_limit", {b["code"] for b in body["blockers"]})

    def test_vm_plan_checks_without_creating(self):
        with app_mod.db() as c:
            before = c.execute(
                "SELECT COUNT(*) FROM resources WHERE kind='vm'"
            ).fetchone()[0]
        r = self.client.post(
            "/vm/plan", headers=self.hdr,
            json={"cpu": 2, "ram_gb": 4, "disk_gb": 20},
        )
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        with app_mod.db() as c:
            after = c.execute(
                "SELECT COUNT(*) FROM resources WHERE kind='vm'"
            ).fetchone()[0]
        self.assertEqual(before, after)
        self.assertTrue(body["dry_run"])
        self.assertTrue(body["can_create"], body["blockers"])
        self.assertFalse(body["capacity"]["checked"])
        self.assertEqual(body["next"], {"method": "POST", "path": "/vm"})

        bad = self.client.post(
            "/vm/plan", headers=self.hdr,
            json={"cpu": 0, "ram_gb": 1, "disk_gb": 10},
        )
        self.assertEqual(bad.status_code, 200, bad.text)
        self.assertIn("validation_error", {b["code"] for b in bad.json()["blockers"]})

    def test_list_pagination_and_canonical_ids(self):
        with app_mod.db() as c:
            c.execute("DELETE FROM resources WHERE client_id='agentalice'")
            for i in range(3):
                c.execute(
                    "INSERT INTO resources (client_id, kind, ref_id, name, status, cpu, ram_mb) "
                    "VALUES ('agentalice','container',?,?, 'running',1,512)",
                    (f"svc-{i}", f"agentalice-svc-{i}"),
                )
            c.execute(
                "INSERT INTO resources (client_id, kind, ref_id, name, status, cpu, ram_mb, disk_gb) "
                "VALUES ('agentalice','vm','6101','vm-one','running',1,1024,10)"
            )

        legacy = self.client.get("/service", headers=self.hdr)
        self.assertIsInstance(legacy.json(), list)
        self.assertTrue(all("job_id" in x for x in legacy.json()))

        r = self.client.get("/service?limit=2&offset=0", headers=self.hdr)
        self.assertEqual(r.status_code, 200, r.text)
        page = r.json()
        self.assertEqual(page["total"], 3)
        self.assertEqual(page["count"], 2)
        self.assertEqual(page["next"]["offset"], 2)
        self.assertEqual(r.headers["x-total-count"], "3")
        self.assertEqual(r.headers["x-next-offset"], "2")
        self.assertIn("offset=2", page["links"]["next"])
        self.assertTrue(all(x["links"]["self"] == f"/service/{x['job_id']}" for x in page["items"]))

        one = self.client.get("/service/svc-1", headers=self.hdr)
        self.assertEqual(one.status_code, 200, one.text)
        self.assertEqual(one.json()["job_id"], "svc-1")
        self.assertEqual(one.json()["links"]["self"], "/service/svc-1")
        missing = self.client.get("/service/no-such-job", headers=self.hdr)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["code"], "not_found")
        self.assertEqual(missing.json()["next"]["action"], "list_valid_ids")

        r2 = self.client.get("/service?limit=2&offset=2", headers=self.hdr)
        self.assertEqual(r2.json()["count"], 1)

        vms = self.client.get("/vm?limit=1", headers=self.hdr)
        self.assertEqual(vms.status_code, 200, vms.text)
        vp = vms.json()
        self.assertEqual(vp["items"][0]["vm_id"], "6101")
        self.assertEqual(vp["items"][0]["links"]["self"], "/vm/6101")
        self.assertIsInstance(self.client.get("/vm", headers=self.hdr).json(), list)

        vm = self.client.get("/vm/6101", headers=self.hdr)
        self.assertEqual(vm.status_code, 200, vm.text)
        self.assertEqual(vm.json()["vm_id"], "6101")
        self.assertEqual(vm.json()["links"]["self"], "/vm/6101")

    def test_dry_run_reports_quota_before_create(self):
        hdr = _seed_user("agentquota", "tok-agentquota",
                         credits=0, cpu_quota=1, max_containers=1)
        r = self.client.post("/vm/plan", headers=hdr,
                             json={"cpu": 2, "ram_gb": 2, "disk_gb": 20})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertFalse(body["can_create"])
        codes = {b["code"] for b in body["blockers"]}
        self.assertIn("quota_exceeded", codes)
        self.assertIn("insufficient_credits", codes)

        s = self.client.post("/service/plan", headers=hdr,
                             json={"name": "quota-svc", "image": "nginx", "cpu": 2})
        self.assertEqual(s.status_code, 200, s.text)
        self.assertFalse(s.json()["can_create"])
        self.assertIn("quota_exceeded", {b["code"] for b in s.json()["blockers"]})

    def test_tickets_pagination_keeps_legacy_shape(self):
        with app_mod.db() as c:
            c.execute("DELETE FROM tickets WHERE username='agentalice'")
            for i in range(3):
                c.execute(
                    "INSERT INTO tickets (username, title, description) "
                    "VALUES ('agentalice', ?, 'detalle')",
                    (f"ticket-{i}",),
                )
        legacy = self.client.get("/tickets", headers=self.hdr)
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(set(legacy.json()), {"tickets"})
        self.assertEqual(len(legacy.json()["tickets"]), 3)

        r = self.client.get("/tickets?limit=1&offset=1", headers=self.hdr)
        self.assertEqual(r.status_code, 200, r.text)
        page = r.json()
        self.assertEqual(page["total"], 3)
        self.assertEqual(page["count"], 1)
        self.assertEqual(page["tickets"][0]["title"], "ticket-1")
        self.assertEqual(page["next"]["offset"], 2)
        self.assertEqual(r.headers["x-total-count"], "3")

    def test_rate_limit_response_has_retry_metadata(self):
        app_mod._LOGIN_ATTEMPTS.clear()
        try:
            r = None
            for _ in range(app_mod.LOGIN_RATE_MAX + 1):
                r = self.client.post(
                    "/api/login",
                    json={"username": "nobody", "password": "definitely-wrong"},
                )
            self.assertEqual(r.status_code, 429, r.text)
            body = r.json()
            self.assertEqual(body["code"], "rate_limited")
            self.assertEqual(body["next"]["action"], "retry_after")
            self.assertEqual(r.headers.get("retry-after"), str(app_mod.LOGIN_RATE_WINDOW))
        finally:
            app_mod._LOGIN_ATTEMPTS.clear()


if __name__ == "__main__":
    unittest.main(verbosity=2)
