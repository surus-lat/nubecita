"""E2E HPC arrancando desde la consola de usuario.

Tres capas, en el mismo orden en que las recorre una persona:
  1. WIRING estático de web/index.html: la pestaña se llama "Computo" y la
     sección HPC vive DENTRO del mismo pane que VMs y servicios (sin nav HPC
     propio); el render lazy se dispara al entrar a la pestaña.
  2. Funciones JS puras del bloque HPC_TESTABLE (extraídas y ejecutadas con
     Node, sin DOM): lo que la persona ve (pills, cards, tabla de jobs).
  3. Recorrido completo por la API que la consola consume (exactamente las
     rutas que llaman sus botones): crear clúster → running → enviar job →
     hold de créditos → running → succeeded → liquidación con reembolso →
     logs → borrar clúster. Cierra con la invariant del ledger
     (users.credits == SUM(credit_events.delta)).
"""
import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")

# ── entorno aislado ANTES de importar app (mismo patrón que test_hpc_backend) ──
_TMP = tempfile.mkdtemp(prefix="nubecita_hpc_e2e_")
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
os.environ["CLOUDAPI_DB"] = os.path.join(_TMP, "cloud.db")
os.environ["FEDERATION_DB"] = os.path.join(_TMP, "federation.db")
# Registro propio y vacío: si esta suite se importa junto a la de AI
# endpoints, no debe pisar el manifiesto temporal que esa suite ya preparó.
os.environ["NUBECITA_AI_IMAGE_REGISTRY"] = os.path.join(_TMP, "ai-registry")
os.makedirs(os.environ["NUBECITA_AI_IMAGE_REGISTRY"], exist_ok=True)
with open(os.path.join(os.environ["NUBECITA_AI_IMAGE_REGISTRY"],
                       "manifest.json"), "w", encoding="utf-8") as f:
    json.dump({"images": []}, f)

from fastapi.testclient import TestClient  # noqa: E402
import app  # noqa: E402
import hpc_backend  # noqa: E402
import slurm_bridge  # noqa: E402


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _hpc_block():
    b, e = "/* HPC_TESTABLE_BEGIN */", "/* HPC_TESTABLE_END */"
    if b not in HTML or e not in HTML:
        raise AssertionError("No se encontró el bloque testeable de HPC")
    return HTML.split(b, 1)[1].split(e, 1)[0]


class ConsoleWiringTest(unittest.TestCase):
    """La consola de usuario expone HPC dentro de la pestaña 'Computo'."""

    def test_nav_tab_is_computo_without_standalone_hpc(self):
        self.assertRegex(HTML, r'\{k:"vms",lbl:"Computo"')
        nav = HTML.split("const CLIENT_NAV=[", 1)[1].split("];", 1)[0]
        self.assertNotIn('k:"hpc"', nav)  # sin entrada de nav propia
        panes = HTML.split("const CLIENT_PANES=[", 1)[1].split("];", 1)[0]
        self.assertNotIn("clHpcPane", panes)  # sin pane aparte

    def test_hpc_section_lives_inside_vms_pane(self):
        pane = HTML.split('<div id="clVmsPane"', 1)[1]
        pane = pane.split('<div id="clAiPane"', 1)[0]
        for marker in ('id="hpcRoot"', 'id="hpcDetail"', 'id="hpcCreateWrap"',
                       "hpcOpenCreate()", "Clústeres HPC (Slurm)"):
            self.assertIn(marker, pane)
        # el aviso de logs efímeros debe acompañar a la sección
        self.assertIn("desaparecen al borrarlo", pane)

    def test_lazy_render_on_computo_tab(self):
        self.assertRegex(HTML,
                         r'if\(t==="vms"\)\{hpcRender\(\);hpcStartPoll\(\);\}')
        # y polling detenido al salir
        self.assertIn("hpcStopPoll()", HTML)


class HpcConsoleJsTest(unittest.TestCase):
    """Ejecuta las funciones puras del bloque HPC con Node (sin DOM)."""

    @classmethod
    def setUpClass(cls):
        if not NODE:
            raise unittest.SkipTest("node no está disponible")
        cls.block = _hpc_block()

    def _js(self, body):
        prelude = r"""
const assert = require('node:assert/strict');
function esc(s){return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
"""
        proc = subprocess.run(
            [NODE, "-e", prelude + "\n" + self.block + "\n" + body],
            text=True, capture_output=True, cwd=ROOT)
        if proc.returncode:
            raise AssertionError((proc.stderr or proc.stdout).strip())

    def test_pill_mapping(self):
        self._js(r"""
            assert.match(hpcPill("queued"), /pill provisioning/);
            assert.match(hpcPill("running"), /pill running/);
            assert.match(hpcPill("succeeded"), /pill running/);
            assert.match(hpcPill("failed"), /pill deleted/);
            assert.match(hpcPill("preempted"), /pill stopped/);
        """)

    def test_cluster_card_shows_shape_and_actions(self):
        self._js(r"""
            const c = {id:'hc-abc', name:'mi-cluster', status:'running',
                       compute_count:2, cpu:4, ram_gb:8, gpu:1,
                       gpu_model:'rtx-4090', error:''};
            const html = hpcClusterCard(c);
            assert.match(html, /mi-cluster/);
            assert.match(html, /pill running/);
            assert.match(html, /2 nodo\(s\)/);
            assert.match(html, /rtx-4090/);
            assert.match(html, /Apagar/);       // running => ofrece apagar
            assert.match(html, /Borrar/);
            const stopped = hpcClusterCard({...c, status:'stopped', error:'x'});
            assert.match(stopped, /Prender/);
            assert.match(stopped, /pill stopped/);
        """)

    def test_job_table_exposes_billing_and_cancel(self):
        self._js(r"""
            const run = {id:'hj-1', kind:'batch', state:'running', cpus:2,
                         mem_mb:512, gpus:1, walltime_s:600,
                         credits_held:0.5, credits_charged:0, credits_refunded:0,
                         reason:'', name:'train'};
            const done = {...run, id:'hj-2', state:'succeeded',
                          credits_charged:0.31, credits_refunded:0.19};
            const html = hpcJobsTable([run, done]);
            assert.match(html, /hj-1/);
            assert.match(html, /train/);
            assert.match(html, /pill running/);
            assert.match(html, /pill succeeded|pill running/);  // estado mapeado
            assert.match(html, /0\.500 \/ 0\.000 \/ 0\.000/);   // hold/cargo/reemb
            assert.match(html, /Cancelar/);                     // running cancelable
            assert.doesNotMatch(html.split('hj-2')[1] || '', /Cancelar/);
            const empty = hpcJobsTable([]);
            assert.match(empty, /Sin jobs/);
        """)

    def test_controller_ssh_and_interactive_access_are_exposed(self):
        self._js(r"""
            const ctl = hpcCtlHtml({controller:{ip:'10.0.0.2',
                host_id:'vm-123', ssh:'ssh vm-123@ssh.test'}});
            assert.match(ctl, /10\.0\.0\.2/);
            assert.match(ctl, /ssh vm-123@ssh\.test/);
            assert.match(ctl, /SSH/);
            const j = {id:'hj-pty', kind:'interactive', state:'running',
                       cpus:1, mem_mb:1024, gpus:0, walltime_s:600,
                       credits_held:0.1, credits_charged:0,
                       credits_refunded:0, reason:'',
                       access:{ssh:'ssh -t vm-123@ssh.test tmux attach -t nubjob-hj-pty',
                               attach:'tmux attach -t nubjob-hj-pty'}};
            const html = hpcJobsTable([j]);
            assert.match(html, /SSH\+tmux/);
            assert.match(html, /tmux attach -t nubjob-hj-pty/);
            const noSsh = hpcJobsTable([{...j, access:{attach:'tmux attach -t s'}}]);
            assert.match(noSsh, /dentro de la controladora/);
        """)

    def test_polling_keeps_open_job_form(self):
        # El submit/cancel no puede destruir el formulario ni los logs abiertos.
        self.assertIn("hpcRefreshJobs(hpcSel)", HTML)
        self.assertIn('document.getElementById("hpcJCmd")', HTML)
        self.assertNotIn('cacheBust("/hpc");await hpcRenderCluster(cid);await hpcRender(true);',
                         HTML)


class UserConsoleJourneyTest(unittest.TestCase):
    """El recorrido completo que hace la consola, ruta por ruta."""

    @classmethod
    def setUpClass(cls):
        with app.db() as c:
            c.execute("INSERT OR IGNORE INTO users (username,role,credits) "
                      "VALUES ('acme','client',1000)")
            c.execute("UPDATE users SET credits=1000 WHERE username='acme'")
            # el saldo necesita su evento para la invariant del ledger
            c.execute("INSERT INTO credit_events (username,delta,reason) "
                      "SELECT 'acme',1000,'saludo inicial' WHERE NOT EXISTS "
                      "(SELECT 1 FROM credit_events WHERE reason='saludo inicial')")
        app.app.dependency_overrides[app.current_client] = lambda: {
            "id": "acme", "username": "acme", "role": "client",
            "token_scopes": None,
        }
        cls.client = TestClient(app.app)

        cls._vmid = 8000

        async def fake_create_vm(client, body):
            cls._vmid += 1
            vmid = cls._vmid
            ctx = app.AI_VM_CONTEXT.get() or {}
            ip = f"10.98.0.{vmid % 250}"
            with app.db() as c:
                c.execute("DELETE FROM resources WHERE kind='vm' AND ref_id=?",
                          (str(vmid),))
                c.execute(
                    "INSERT INTO resources "
                    "(client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,"
                    " node_id, gpu_mapping,gpu_model,managed_by) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (client["id"], "vm", str(vmid), body.name, body.cpu,
                     body.ram_gb, body.disk_gb, "running", "", "", "",
                     ctx.get("managed_by", "")))
            hpc_backend.note_vm_ip(vmid, ip)
            return {"vmid": vmid, "status": "provisioning", "node_id": ""}

        async def fake_delete_vm(vmid, client):
            with app.db() as c:
                c.execute("UPDATE resources SET status='deleted' "
                          "WHERE kind='vm' AND ref_id=?", (str(vmid),))
            return {"vmid": int(vmid), "status": "deleted"}

        async def fake_admin_vm_action(vmid, action, client_id=None):
            return {"vmid": int(vmid), "status": action}

        app.create_vm = fake_create_vm
        app.delete_vm = fake_delete_vm
        app._admin_vm_action = fake_admin_vm_action

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()

    def setUp(self):
        with app.db() as c:
            for t in ("hpc_jobs", "hpc_clusters", "hpc_vms", "hpc_vm_ips"):
                c.execute(f"DELETE FROM {t}")
            c.execute("DELETE FROM resources WHERE kind='vm'")
            c.execute("DELETE FROM credit_events WHERE reason LIKE 'hpc %'")
            c.execute("UPDATE users SET credits=1000 WHERE username='acme'")
        hpc_backend._BRIDGE_OVERRIDE = None
        self.bridge = slurm_bridge.MemorySlurmBridge()
        hpc_backend._BRIDGE_OVERRIDE = self.bridge

    def _credits(self):
        with app.db() as c:
            return c.execute("SELECT credits FROM users WHERE "
                             "username='acme'").fetchone()[0]

    def test_full_journey_as_the_console_drives_it(self):
        cli = self.client

        # ── 1. la pestaña Computo abre: lista vacía ────────────────────────
        r = cli.get("/hpc/clusters")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["clusters"], [])
        r = cli.get("/hpc/limits")
        self.assertEqual(r.status_code, 200)

        # ── 2. botón «+ Crear clúster» ─────────────────────────────────────
        r = cli.post("/hpc/clusters", json={
            "name": "demo", "compute_count": 2, "cpu": 4, "ram_gb": 8,
            "disk_gb": 20, "gpu": 0})
        self.assertEqual(r.status_code, 201, r.text)
        cid = r.json()["id"]

        # ── 3. el worker (poll 5s de la consola) lleva el clúster a running ─
        vms = hpc_backend._cluster_vms(cid)
        self.bridge.nodes_list = [{"name": v["name"], "state": "idle"}
                                  for v in vms if v["role"] == "compute"]
        _run(hpc_backend._advance_cluster(cid))   # aplica slurm.conf+munge
        _run(hpc_backend._advance_cluster(cid))   # health => running
        r = cli.get(f"/hpc/clusters/{cid}")
        self.assertEqual(r.json()["status"], "running")
        self.assertEqual(len(r.json()["vms"]), len(vms))

        # ── 4. «Enviar job» (batch): retiene créditos al enviar ────────────
        before = self._credits()
        r = cli.post(f"/hpc/clusters/{cid}/jobs", json={
            "command": "python train.py --epochs 3", "cpus": 2,
            "mem_mb": 512, "gpus": 0, "walltime_s": 3600})
        self.assertEqual(r.status_code, 201, r.text)
        jid = r.json()["id"]
        held = r.json()["credits_held"]
        self.assertGreater(held, 0)
        self.assertAlmostEqual(self._credits(), before - held, places=5)
        with app.db() as c:
            hold = c.execute("SELECT delta FROM credit_events WHERE "
                             "reason LIKE 'hpc hold%' ORDER BY id DESC "
                             "LIMIT 1").fetchone()
        self.assertAlmostEqual(hold[0], -held, places=5)

        # ── 5. dispatch => el job corre (el worker trackea el estado) ──────
        _run(hpc_backend._dispatch_jobs(cid))
        r = cli.get(f"/hpc/jobs/{jid}")
        self.assertEqual(r.json()["state"], "queued")  # enviado a Slurm
        self.bridge.simulate(r.json()["slurm_job_id"], "RUNNING")
        _run(hpc_backend._dispatch_jobs(cid))
        self.assertEqual(cli.get(f"/hpc/jobs/{jid}").json()["state"],
                         "running")
        # simulamos 15 minutos de entrenamiento real (started_at atrás)
        with app.db() as c:
            c.execute("UPDATE hpc_jobs SET started_at=? WHERE id=?",
                      (hpc_backend._now() - 900, jid))

        # ── 6. termina: liquidación con cargo real + reembolso ─────────────
        self.bridge.simulate(r.json()["slurm_job_id"], "COMPLETED")
        _run(hpc_backend._dispatch_jobs(cid))
        j = cli.get(f"/hpc/jobs/{jid}").json()
        self.assertEqual(j["state"], "succeeded")
        self.assertGreater(j["credits_charged"], 0)
        self.assertAlmostEqual(j["credits_charged"] + j["credits_refunded"],
                               held, places=5)
        # el hold se libera: saldo == 1000 - cargo real
        self.assertAlmostEqual(self._credits(), 1000 - j["credits_charged"],
                               places=5)

        # ── 7. «Logs» del job (viven en el clúster) ────────────────────────
        r = cli.get(f"/hpc/jobs/{jid}/logs?tail=50")
        self.assertEqual(r.status_code, 200)
        self.assertIn("demo", r.json()["text"])

        # ── 8. «Borrar» clúster + invariant del ledger ─────────────────────
        r = cli.delete(f"/hpc/clusters/{cid}")
        self.assertEqual(r.status_code, 200, r.text)
        with app.db() as c:
            bal = c.execute("SELECT credits FROM users WHERE "
                            "username='acme'").fetchone()[0]
            ledger = c.execute("SELECT SUM(delta) FROM credit_events").fetchone()[0]
        self.assertAlmostEqual(bal, ledger, places=5)  # users.credits == SUM(delta)

    def test_interactive_job_and_logs_gone(self):
        cli = self.client
        r = cli.post("/hpc/clusters", json={
            "name": "demo2", "compute_count": 1, "cpu": 2, "ram_gb": 4,
            "disk_gb": 20, "gpu": 0})
        cid = r.json()["id"]
        vms = hpc_backend._cluster_vms(cid)
        self.bridge.nodes_list = [{"name": v["name"], "state": "idle"}
                                  for v in vms if v["role"] == "compute"]
        _run(hpc_backend._advance_cluster(cid))
        _run(hpc_backend._advance_cluster(cid))

        r = cli.post(f"/hpc/clusters/{cid}/jobs", json={
            "command": "bash", "interactive": True, "walltime_s": 600})
        self.assertEqual(r.status_code, 201, r.text)
        jid = r.json()["id"]
        self.assertEqual(r.json()["kind"], "interactive")
        _run(hpc_backend._dispatch_jobs(cid))
        # En producción host_id lo publica el ledger de VMs al aprovisionar.
        with hpc_backend._app().db() as c:
            c.execute("UPDATE hpc_vms SET host_id='vm-ctrl-test' "
                      "WHERE cluster_id=? AND role='controller'", (cid,))
        job = cli.get(f"/hpc/jobs/{jid}").json()
        self.assertIn(job["state"], ("queued", "running"))
        # El frontend recibe el comando real de acceso, no lo deduce:
        # SSH por el gateway de Nubecita + tmux attach en la controladora.
        self.assertIn("ssh", job["access"])
        self.assertIn("tmux attach -t", job["access"]["ssh"])
        self.assertIn("tmux attach -t", job["access"]["attach"])
        cluster = cli.get(f"/hpc/clusters/{cid}").json()
        self.assertTrue(cluster["controller"]["host_id"])
        self.assertIn("ssh", cluster["controller"])
        self.assertIn(cluster["controller"]["host_id"],
                      cluster["controller"]["ssh"])

        # borrar el clúster => logs_gone 410 (promesa de la consola)
        cli.delete(f"/hpc/clusters/{cid}")
        r = cli.get(f"/hpc/jobs/{jid}/logs")
        self.assertEqual(r.status_code, 410)
        self.assertIn("logs_gone", r.text)


    def test_submit_wakes_stopped_cluster(self):
        cli = self.client
        r = cli.post("/hpc/clusters", json={
            "name": "tibio", "compute_count": 1, "cpu": 2, "ram_gb": 4,
            "disk_gb": 20, "gpu": 0})
        cid = r.json()["id"]
        vms = hpc_backend._cluster_vms(cid)
        self.bridge.nodes_list = [{"name": v["name"], "state": "idle"}
                                  for v in vms if v["role"] == "compute"]
        _run(hpc_backend._advance_cluster(cid))
        _run(hpc_backend._advance_cluster(cid))
        # el usuario lo apaga (queda tibio)
        self.assertEqual(cli.post(f"/hpc/clusters/{cid}/stop", json={})
                         .status_code, 200)
        # enviar un job lo despierta solo y queda en cola (no 409)
        r = cli.post(f"/hpc/clusters/{cid}/jobs", json={
            "command": "true", "walltime_s": 600})
        self.assertEqual(r.status_code, 201, r.text)
        self.assertTrue(r.json().get("waking"))
        jid = r.json()["id"]
        self.assertEqual(cli.get(f"/hpc/clusters/{cid}").json()["status"],
                         "running")
        _run(hpc_backend._dispatch_jobs(cid))
        self.assertIn(cli.get(f"/hpc/jobs/{jid}").json()["state"],
                      ("queued", "running"))


if __name__ == "__main__":
    unittest.main()