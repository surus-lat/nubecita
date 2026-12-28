"""Pruebas del backend de AI endpoints (sin Docker ni nodos reales)."""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import asyncio
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_TMP = tempfile.mkdtemp(prefix="nubecita_ai_backend_")
_REGISTRY = os.path.join(_TMP, "registry")
os.makedirs(_REGISTRY)
os.environ["CLOUDAPI_DB"] = os.path.join(_TMP, "cloud.db")
os.environ["FEDERATION_DB"] = os.path.join(_TMP, "federation.db")
os.environ["NUBECITA_AI_IMAGE_REGISTRY"] = _REGISTRY
with open(os.path.join(_REGISTRY, "manifest.json"), "w", encoding="utf-8") as f:
    json.dump({"images": [{
        "id": "llama-demo",
        "name": "Llama demo",
        "image": "nubecita/llama-demo:latest",
        "engine": "llama.cpp",
        "model": "demo",
        "cpu": 1,
        "ram_mb": 1024,
        "disk_gb": 10,
    }]}, f)

from fastapi.testclient import TestClient  # noqa: E402
import app  # noqa: E402
import ai_endpoints_backend  # noqa: E402


class _FakeDriver:
    def __init__(self):
        self.calls = []
        self.instances = {}
        self.deleted = []

    def status(self, vmid, api):
        return {"status": "running"}

    def ensure_gone(self, vmid, api):
        self.deleted.append(str(vmid))
        return {"status": "deleted"}

    def ai_endpoint_create(self, **args):
        self.calls.append(("create", args))
        eid = args["endpoint_id"]
        self.instances[eid] = {"host_port": 45678}
        return {
            "ok": True,
            "status": "running",
            "host_port": 45678,
            "gpu_mapping": "",
            "gpu_model": "",
        }

    def ai_endpoint_stop(self, **args):
        self.calls.append(("stop", args))
        return {"ok": True, "status": "stopped"}

    def ai_endpoint_delete(self, **args):
        self.calls.append(("delete", args))
        self.instances.pop(args["endpoint_id"], None)
        self.deleted.append(args["endpoint_id"])
        return {"ok": True, "status": "deleted"}


class _EngineHandler(BaseHTTPRequestHandler):
    """Motor llama.cpp simulado: responde 404 en /v1/responses y sí en chat."""

    calls = []
    native_stream = False

    def _handle(self):
        size = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(size)
        type(self).calls.append({
            "method": self.command,
            "path": self.path,
            "body": body,
            "authorization": self.headers.get("authorization"),
            "headers": {k.lower(): v for k, v in self.headers.items()},
        })
        if self.path == "/v1/responses" and type(self).native_stream:
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("cache-control", "no-cache")
            self.end_headers()
            self.wfile.write(
                b'event: response.output_text.delta\n'
                b'data: {"type":"response.output_text.delta","delta":"Hola"}\n\n'
                b'event: response.completed\n'
                b'data: {"type":"response.completed","response":{"id":"resp_demo"}}\n\n'
            )
            self.wfile.flush()
        elif self.path == "/v1/chat/completions":
            payload = {
                "id": "chatcmpl-demo",
                "object": "chat.completion",
                "created": 123,
                "model": "demo",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "Hola desde chat"},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
            }
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif self.path == "/v1/models":
            raw = json.dumps({"object": "list", "data": [{"id": "demo"}]}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        else:
            raw = json.dumps({"error": "not found"}).encode()
            self.send_response(404)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    do_GET = _handle
    do_POST = _handle

    def log_message(self, *args):
        pass


class AIEndpointsBackendTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.driver = _FakeDriver()
        app._driver_for_node = lambda node_id: cls.driver
        with app.db() as c:
            c.execute("INSERT OR IGNORE INTO users (username,role) VALUES ('acme','client')")
            c.execute("UPDATE nodes SET status='offline' WHERE id!='agent-1'")
            c.execute(
                "INSERT OR REPLACE INTO nodes "
                "(id,kind,endpoint,capacity_cpu,capacity_ram_mb,capacity_disk_gb,gpus,status,capabilities_json) "
                "VALUES ('agent-1','agent','x',100,100000,1000,0,'online','{}')"
            )
        app.app.dependency_overrides[app.current_client] = lambda: {
            "id": "acme",
            "username": "acme",
            "role": "client",
            "max_containers": 10,
            "cpu_quota": 100,
            "ram_quota_mb": 100000,
            "disk_quota_gb": 1000,
        }
        cls.client = TestClient(app.app)

        # El alta real de VM es asíncrona y vive en app.py.  Para estas pruebas
        # de contrato simulamos el worker: crea el recurso VM administrado y
        # deja el endpoint listo para el plano de datos.
        async def fake_create_vm(client, body):
            ctx = app.AI_VM_CONTEXT.get() or {}
            eid = ctx.get("ai_endpoint_id")
            vmid = 6200
            with app.db() as c:
                c.execute("DELETE FROM resources WHERE kind='vm' AND ref_id=?", (str(vmid),))
                c.execute(
                    "INSERT INTO resources "
                    "(client_id,kind,ref_id,name,cpu,ram_mb,disk_gb,status,node_id,"
                    " gpu_mapping,gpu_model,managed_by) "
                    "VALUES (?,'vm',?,?,?,?,?,?, 'agent-1','','',?)",
                    (client["id"], str(vmid), body.name, body.cpu, body.ram_gb,
                     body.disk_gb, "running", ctx.get("managed_by", "")),
                )
            ai_endpoints_backend._update_endpoint(
                eid, status="running", node_id="agent-1", host_port=45678,
                vmid=vmid, upstream_host="",
            )
            return {"vmid": vmid, "status": "provisioning", "node_id": "agent-1"}

        async def fake_vm_stop(vmid, client):
            with app.db() as c:
                ok = app.lifecycle.transition(
                    c, client_id=client["id"], kind="vm", ref_id=str(vmid),
                    event="stop", expected="running",
                )
            return {"vmid": int(vmid), "status": "stopped", "ok": bool(ok)}

        async def fake_vm_delete(vmid, client):
            with app.db() as c:
                app.lifecycle.transition_any_client(
                    c, kind="vm", ref_id=str(vmid), event="force_delete",
                )
            return {"vmid": int(vmid), "status": "deleted"}

        app.create_vm = fake_create_vm
        app.client_vm_stop = fake_vm_stop
        app.delete_vm = fake_vm_delete

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()

    def setUp(self):
        # Otras suites pueden cambiar el manifiesto global al importarse.
        # Cada test vuelve a fijar el registro aislado de esta suite.
        os.environ["NUBECITA_AI_IMAGE_REGISTRY"] = _REGISTRY
        self.driver.calls = []
        self.driver.instances = {}
        self.driver.deleted = []
        with app.db() as c:
            c.execute("DELETE FROM ai_endpoints")
            c.execute("DELETE FROM resources WHERE kind IN ('ai_endpoint','vm')")
            c.execute("DELETE FROM credit_billing WHERE ref_key LIKE 'ai_endpoint:%' OR ref_key LIKE 'vm:%'")

    def _use_client(self, username):
        """Cambia el cliente autenticado y restaura acme al terminar el test."""
        app.app.dependency_overrides[app.current_client] = lambda: {
            "id": username,
            "username": username,
            "role": "client",
            "max_containers": 10,
            "cpu_quota": 100,
            "ram_quota_mb": 100000,
            "disk_quota_gb": 1000,
        }

        def _restore():
            app.app.dependency_overrides[app.current_client] = lambda: {
                "id": "acme",
                "username": "acme",
                "role": "client",
                "max_containers": 10,
                "cpu_quota": 100,
                "ram_quota_mb": 100000,
                "disk_quota_gb": 1000,
            }
        self.addCleanup(_restore)

    def _create(self, name, visibility=None):
        body = {"image_id": "llama-demo", "name": name}
        if visibility is not None:
            body["visibility"] = visibility
        r = self.client.post("/ai/endpoints", json=body)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def test_images_and_crud(self):
        r = self.client.get("/ai/images")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["images"][0]["id"], "llama-demo")

        r = self.client.post("/ai/endpoints", json={"image_id": "llama-demo", "name": "demo"})
        self.assertEqual(r.status_code, 201, r.text)
        body = r.json()
        self.assertEqual(body["url"], "https://cloud.test.invalid/ai/v1")
        self.assertNotIn("api_key", body)  # 22/12: el alta ya no genera API key
        self.assertEqual(body["status"], "running")
        self.assertEqual(body["visibility"], "private")
        self.assertTrue(body["is_owner"])
        self.assertTrue(body["can_manage"])
        endpoint_id = body["id"]

        r = self.client.get("/ai/endpoints")
        self.assertEqual(r.status_code, 200)
        self.assertEqual([x["id"] for x in r.json()["endpoints"]], [endpoint_id])

        r = self.client.get(f"/ai/endpoints/{endpoint_id}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["url"], "https://cloud.test.invalid/ai/v1")

        r = self.client.post(f"/ai/endpoints/{endpoint_id}/stop")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "stopped")
        with app.db() as c:
            res = c.execute(
                "SELECT status,gpu_mapping,managed_by FROM resources "
                "WHERE kind='vm' AND ref_id=(SELECT CAST(vmid AS TEXT) FROM ai_endpoints WHERE id=?)",
                (endpoint_id,),
            ).fetchone()
            self.assertEqual(res["status"], "stopped")
            self.assertEqual(res["gpu_mapping"], "")
            self.assertEqual(res["managed_by"], f"ai:{endpoint_id}")

        r = self.client.delete(f"/ai/endpoints/{endpoint_id}")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "deleted")
        self.assertEqual(self.client.get("/ai/endpoints").json()["endpoints"], [])
        self.assertEqual(self.driver.instances, {})

    def test_create_sin_imagen_da_404(self):
        r = self.client.post("/ai/endpoints", json={"image_id": "no-existe", "name": "x"})
        self.assertEqual(r.status_code, 404)

    def _grant_legacy_key(self, endpoint_id):
        """Pone una API key legacy al endpoint (como las de antes del 22/12)."""
        key = "nbai_legacy_" + str(endpoint_id)
        with app.db() as c:
            c.execute("UPDATE ai_endpoints SET api_key_hash=? WHERE id=?",
                      (ai_endpoints_backend.ai_spec.hash_api_key(key), endpoint_id))
        return key

    def _user_token(self, username, scopes):
        """Token de usuario nativo (tabla user_tokens) con los scopes dados."""
        import hashlib
        tok = "nb-usertok-" + username
        th = hashlib.sha256(tok.encode()).hexdigest()
        with app.db() as c:
            c.execute("INSERT OR IGNORE INTO users (username,role) VALUES (?,?)",
                      (username, "client"))
            c.execute("INSERT OR REPLACE INTO user_tokens (username, token_hash, scopes)"
                      " VALUES (?,?,?)",
                      (username, th, json.dumps(scopes) if scopes else None))
        return tok

    def test_proxy_con_token_usuario_scope_ai(self):
        # El token de usuario autentica como aitok-ai: su endpoint privado
        # propio sigue siendo usable sin necesidad de compartirlo.
        self._use_client("aitok-ai")
        r = self.client.post("/ai/endpoints", json={
            "image_id": "llama-demo", "name": "usertok",
        })
        self.assertEqual(r.status_code, 201, r.text)
        ep_id = r.json()["id"]
        self.assertNotIn("api_key", r.json())
        tok = self._user_token("aitok-ai", ["ai", "read"])
        r = self.client.post(
            "/ai/proxy/v1/responses",
            headers={"host": "aitok-ai.cloud.test.invalid",
                     "authorization": "Bearer " + tok,
                     "x-nubecita-ai-endpoint": ep_id},
            json={"model": "usertok", "input": "hola"},
        )
        # nubecita-routing: el header x-nubecita-ai-endpoint se ignora
        # (backward compat); rutea por model="usertok" (name). La auth y la
        # selección pasaron: llega al túnel, que sin backend real responde
        # 503 node_unavailable.
        self.assertEqual(r.status_code, 503, r.text)
        self.assertEqual(r.json()["error"]["code"], "node_unavailable")

    def test_endpoint_privado_no_se_ve_ni_usa_desde_otro_usuario(self):
        ep = self._create("privado")
        self._use_client("alice")
        r = self.client.get("/ai/endpoints")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["endpoints"], [])
        r = self.client.get(f"/ai/endpoints/{ep['id']}")
        self.assertEqual(r.status_code, 404, r.text)

        tok = self._user_token("alice", ["ai"])
        r = self.client.post(
            "/ai/proxy/v1/responses",
            headers={"host": "alice.cloud.test.invalid",
                     "authorization": "Bearer " + tok,
                     "x-nubecita-ai-endpoint": ep["id"]},
            json={"model": ep["name"], "input": "hola"},
        )
        self.assertEqual(r.status_code, 404, r.text)
        self.assertEqual(r.json()["error"]["code"], "endpoint_not_found")

    def test_endpoint_publico_se_ve_y_usa_desde_otro_usuario(self):
        ep = self._create("publico", visibility="public")
        self.assertEqual(ep["visibility"], "public")
        self._use_client("alice")
        r = self.client.get("/ai/endpoints")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()["endpoints"]
        self.assertEqual([x["id"] for x in body], [ep["id"]])
        self.assertFalse(body[0]["is_owner"])
        self.assertFalse(body[0]["can_manage"])
        self.assertEqual(body[0]["owner"], "acme")

        r = self.client.get(f"/ai/endpoints/{ep['id']}")
        self.assertEqual(r.status_code, 200, r.text)

        tok = self._user_token("alice", ["ai"])
        r = self.client.post(
            "/ai/proxy/v1/responses",
            headers={"host": "alice.cloud.test.invalid",
                     "authorization": "Bearer " + tok,
                     "x-nubecita-ai-endpoint": ep["id"]},
            json={"model": ep["name"], "input": "hola"},
        )
        # Pasó la autorización de uso compartido: sólo falta el túnel real.
        self.assertEqual(r.status_code, 503, r.text)
        self.assertEqual(r.json()["error"]["code"], "node_unavailable")

    def test_visibilidad_editable_por_el_dueno_y_revocable(self):
        ep = self._create("cambia")
        r = self.client.patch(
            f"/ai/endpoints/{ep['id']}", json={"visibility": "public"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["visibility"], "public")

        self._use_client("alice")
        r = self.client.get(f"/ai/endpoints/{ep['id']}")
        self.assertEqual(r.status_code, 200, r.text)
        # Un endpoint público es usable, pero no administrable por otros.
        r = self.client.patch(
            f"/ai/endpoints/{ep['id']}", json={"visibility": "private"},
        )
        self.assertEqual(r.status_code, 404, r.text)

        self._use_client("acme")
        r = self.client.patch(
            f"/ai/endpoints/{ep['id']}", json={"visibility": "private"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["visibility"], "private")

        self._use_client("alice")
        r = self.client.get(f"/ai/endpoints/{ep['id']}")
        self.assertEqual(r.status_code, 404, r.text)
        tok = self._user_token("alice", ["ai"])
        r = self.client.post(
            "/ai/proxy/v1/responses",
            headers={"host": "alice.cloud.test.invalid",
                     "authorization": "Bearer " + tok,
                     "x-nubecita-ai-endpoint": ep["id"]},
            json={"model": ep["name"], "input": "hola"},
        )
        self.assertEqual(r.status_code, 404, r.text)
        self.assertEqual(r.json()["error"]["code"], "endpoint_not_found")

    def test_admin_puede_ver_y_editar_visibilidad_ajena(self):
        ep = self._create("ajeno-admin")
        # Registra la restauración del cliente normal al terminar el test.
        self._use_client("root")
        app.app.dependency_overrides[app.current_client] = lambda: {
            "id": "root", "username": "root", "role": "admin",
        }
        r = self.client.get("/ai/endpoints")
        self.assertEqual(r.status_code, 200, r.text)
        row = next(x for x in r.json()["endpoints"] if x["id"] == ep["id"])
        self.assertFalse(row["is_owner"])
        self.assertTrue(row["can_manage"])
        r = self.client.patch(
            f"/ai/endpoints/{ep['id']}", json={"visibility": "public"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["can_manage"])
        self.assertEqual(r.json()["visibility"], "public")

    def test_visibilidad_invalida_da_422_y_default_es_privado(self):
        ep = self._create("default")
        self.assertEqual(ep["visibility"], "private")
        r = self.client.patch(
            f"/ai/endpoints/{ep['id']}", json={"visibility": "world"},
        )
        self.assertEqual(r.status_code, 422, r.text)
        r = self.client.patch(
            f"/ai/endpoints/{ep['id']}", json={"visibility": "public"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        # Un segundo PATCH con el mismo valor es idempotente.
        r2 = self.client.patch(
            f"/ai/endpoints/{ep['id']}", json={"visibility": "public"},
        )
        self.assertEqual(r.status_code, 200, r2.text)
        self.assertEqual(r2.json()["visibility"], "public")

    def test_endpoint_publico_se_resuelve_por_nombre(self):
        ajeno = self._create("compartido-publico", visibility="public")
        self._use_client("alice")
        tok = self._user_token("alice", ["ai"])
        r = self.client.post(
            "/ai/proxy/v1/responses",
            headers={"host": "alice.cloud.test.invalid",
                     "authorization": "Bearer " + tok},
            json={"model": "compartido-publico", "input": "hola"},
        )
        self.assertEqual(r.status_code, 503, r.text)
        self.assertEqual(r.json()["error"]["code"], "node_unavailable")
        self.assertTrue(ajeno["id"].startswith("ep-"))

    def test_proxy_token_usuario_sin_scope_ai_da_403(self):
        r = self.client.post("/ai/endpoints", json={"image_id": "llama-demo", "name": "noscope"})
        self.assertEqual(r.status_code, 201, r.text)
        ep_id = r.json()["id"]
        tok = self._user_token("aitok-nos", ["read"])
        r = self.client.post(
            "/ai/proxy/v1/responses",
            headers={"host": "acme.cloud.test.invalid", "authorization": "Bearer " + tok,
                     "x-nubecita-ai-endpoint": ep_id},
            json={"input": "hola"},
        )
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["error"]["code"], "scope_denied")

    def test_proxy_token_usuario_sin_endpoint_da_404(self):
        tok = self._user_token("aitok-noep", ["ai"])
        r = self.client.post(
            "/ai/proxy/v1/responses",
            headers={"host": "acme.cloud.test.invalid", "authorization": "Bearer " + tok},
            json={"model": "no-existe-ep", "input": "hola"},
        )
        # model presente pero sin match → 404 endpoint_not_found.
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["error"]["code"], "endpoint_not_found")

    def test_proxy_token_desconocido_da_401(self):
        r = self.client.post("/ai/endpoints", json={"image_id": "llama-demo", "name": "noauth"})
        self.assertEqual(r.status_code, 201, r.text)
        r = self.client.post(
            "/ai/proxy/v1/responses",
            headers={"host": "acme.cloud.test.invalid", "authorization": "Bearer nb-inexistente"},
            json={"input": "hola"},
        )
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.json()["error"]["code"], "invalid_api_key")

    def test_proxy_falla_sin_tunel(self):
        r = self.client.post("/ai/endpoints", json={"image_id": "llama-demo", "name": "proxy"})
        self.assertEqual(r.status_code, 201, r.text)
        host = "acme.cloud.test.invalid"
        r = self.client.post(
            "/ai/proxy/v1/responses",
            headers={"host": host, "authorization": "Bearer " + self._grant_legacy_key(r.json()["id"])},
            json={"input": "hola"},
        )
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["error"]["code"], "node_unavailable")

    def test_responses_cae_a_chat_y_traduce(self):
        _EngineHandler.calls = []
        engine = ThreadingHTTPServer(("127.0.0.1", 0), _EngineHandler)
        thread = threading.Thread(target=engine.serve_forever, daemon=True)
        thread.start()
        old_forward = app.tunnel_manager.ensure_forward

        async def fake_forward(node_id, host_port):
            return engine.server_port

        app.tunnel_manager.ensure_forward = fake_forward
        try:
            r = self.client.post(
                "/ai/endpoints", json={"image_id": "llama-demo", "name": "proxy"},
            )
            self.assertEqual(r.status_code, 201, r.text)
            key = self._grant_legacy_key(r.json()["id"])
            r = self.client.post(
                "/ai/v1/responses",
                headers={"host": "acme.nubecita.lat", "authorization": "Bearer " + key},
                json={
                    "instructions": "Respondé breve",
                    "input": [{"role": "user", "content": [
                        {"type": "input_text", "text": "Hola"},
                    ]}],
                    "max_output_tokens": 42,
                },
            )
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertEqual(body["object"], "response")
            self.assertEqual(body["output_text"], "Hola desde chat")
            self.assertEqual(body["usage"]["total_tokens"], 10)
            self.assertEqual(body["output"][0]["content"][0]["type"], "output_text")

            chat_calls = [c for c in _EngineHandler.calls
                          if c["path"] == "/v1/chat/completions"]
            self.assertEqual(len(chat_calls), 1)
            chat_payload = json.loads(chat_calls[0]["body"])
            self.assertEqual(chat_payload["model"], "demo")
            self.assertEqual(chat_payload["max_tokens"], 42)
            self.assertEqual(chat_payload["messages"], [
                {"role": "system", "content": "Respondé breve"},
                {"role": "user", "content": "Hola"},
            ])
            self.assertIsNone(chat_calls[0]["authorization"])
            self.assertTrue(any(c["path"] == "/v1/responses" for c in _EngineHandler.calls))

            # Otros paths OpenAI se proxyean transparentemente.
            r = self.client.get(
                "/ai/proxy/v1/models",
                headers={"host": "acme.cloud.test.invalid", "authorization": "Bearer " + key},
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["data"][0]["id"], "demo")
        finally:
            app.tunnel_manager.ensure_forward = old_forward
            engine.shutdown()
            engine.server_close()
            thread.join(timeout=2)

    def test_responses_streaming_nativo_es_progresivo(self):
        _EngineHandler.calls = []
        _EngineHandler.native_stream = True
        engine = ThreadingHTTPServer(("127.0.0.1", 0), _EngineHandler)
        thread = threading.Thread(target=engine.serve_forever, daemon=True)
        thread.start()
        old_forward = app.tunnel_manager.ensure_forward

        async def fake_forward(node_id, host_port):
            return engine.server_port

        app.tunnel_manager.ensure_forward = fake_forward
        try:
            r = self.client.post(
                "/ai/endpoints", json={"image_id": "llama-demo", "name": "stream"},
            )
            self.assertEqual(r.status_code, 201, r.text)
            key = self._grant_legacy_key(r.json()["id"])
            with self.client.stream(
                "POST", "/ai/stream/v1/responses",
                headers={"host": "acme.cloud.test.invalid",
                         "authorization": "Bearer " + key},
                json={"input": "hola", "stream": True},
            ) as r:
                self.assertEqual(r.status_code, 200)
                self.assertIn("text/event-stream", r.headers["content-type"])
                raw = b"".join(r.iter_bytes())
            self.assertIn(b"response.output_text.delta", raw)
            self.assertIn(b"response.completed", raw)
            # No debe existir fallback a chat cuando el motor soporta Responses.
            self.assertFalse(any(c["path"] == "/v1/chat/completions"
                                 for c in _EngineHandler.calls))
        finally:
            _EngineHandler.native_stream = False
            app.tunnel_manager.ensure_forward = old_forward
            engine.shutdown()
            engine.server_close()
            thread.join(timeout=2)

    def test_autostop_por_inactividad(self):
        r = self.client.post(
            "/ai/endpoints", json={"image_id": "llama-demo", "name": "auto"},
        )
        self.assertEqual(r.status_code, 201, r.text)
        endpoint_id = r.json()["id"]
        with app.db() as c:
            c.execute(
                "UPDATE ai_endpoints SET last_request_at=0, autostop_minutes=1 WHERE id=?",
                (endpoint_id,),
            )
        stopped = asyncio.run(ai_endpoints_backend.autostop_once())
        self.assertEqual(stopped, 1)
        r = self.client.get(f"/ai/endpoints/{endpoint_id}")
        self.assertEqual(r.json()["status"], "stopped")

    def test_autostop_cuenta_desde_running(self):
        # La ventana de inactividad se mide desde running_at (cuando el
        # endpoint quedó sirviendo), no desde created_at: el provisioning de
        # minutos no debe comerse la ventana de autostop.
        r = self.client.post(
            "/ai/endpoints", json={"image_id": "llama-demo", "name": "auto2"},
        )
        self.assertEqual(r.status_code, 201, r.text)
        endpoint_id = r.json()["id"]
        now = ai_endpoints_backend._now()
        with app.db() as c:
            c.execute(
                "UPDATE ai_endpoints SET last_request_at=NULL, running_at=?, "
                "created_at=?, autostop_minutes=15 WHERE id=?",
                (now - 60, now - 3600, endpoint_id),
            )
        stopped = asyncio.run(ai_endpoints_backend.autostop_once())
        self.assertEqual(stopped, 0)  # corrió hace 60s, ventana 15min
        with app.db() as c:
            c.execute("UPDATE ai_endpoints SET running_at=? WHERE id=?",
                      (now - 3600, endpoint_id))
        stopped = asyncio.run(ai_endpoints_backend.autostop_once())
        self.assertEqual(stopped, 1)  # corrió hace 1h > ventana


    # ---- nubecita-routing (2026-12-27): routing por model, validaciones,
    # /ai/v1/models y fix del fallback /responses -------------------------

    def _start_engine(self):
        _EngineHandler.calls = []
        engine = ThreadingHTTPServer(("127.0.0.1", 0), _EngineHandler)
        thread = threading.Thread(target=engine.serve_forever, daemon=True)
        thread.start()
        return engine, thread

    def _insert_row(self, *, name, model, alias="", status="running",
                    upstream_host="", host_port=0, node_id="agent-1", api_key_hash="",
                    visibility="public"):
        """Fila de endpoint directa en la DB (para casos que la API de alta
        no permite: duplicados, colisiones de alias, etc.).

        `visibility` default "public": los tests de routing usan tokens de
        usuarios varios y necesitan que la fila sea visible para cualquiera
        (reconcilio nubecita-routing × PR #76 visibilidad compartida)."""
        import secrets
        eid = "ep-t-" + secrets.token_hex(4)
        now = ai_endpoints_backend._now()
        with app.db() as c:
            c.execute(
                "INSERT INTO ai_endpoints (id, client_id, name, image_id, image,"
                " engine, model, api, port, node_id, host_port, cpu, ram_mb,"
                " disk_gb, gpu, gpu_model, api_key_hash, status, error,"
                " autostop_minutes, created_at, updated_at, engine_params,"
                " vmid, upstream_host, visibility)"
                " VALUES (?, 'acme', ?, 'llama-demo', 'img', 'llama.cpp', ?,"
                " 'openai', 8080, ?, ?, 1, 1024, 10, 0, '', ?, ?, '', 0, ?, ?,"
                " ?, 0, ?, ?)",
                (eid, name, model, node_id, host_port, api_key_hash, status,
                 now, now,
                 json.dumps({"model_alias": alias}) if alias else "",
                 upstream_host, visibility),
            )
        return eid

    def _user_headers(self, tok):
        return {"host": "acme.nubecita.lat", "authorization": "Bearer " + tok}

    def test_routing_solo_por_model_sin_header(self):
        # Routing OK por name (sin header ni backend): 503 no_backend/no
        # node_unavailable, NUNCA 404 endpoint_not_found.
        r = self.client.post("/ai/endpoints", json={"image_id": "llama-demo", "name": "sin-hdr", "visibility": "public"})
        self.assertEqual(r.status_code, 201, r.text)
        tok = self._user_token("aitok-hdr", ["ai"])
        r = self.client.post(
            "/ai/v1/chat/completions",
            headers=self._user_headers(tok),
            json={"model": "sin-hdr", "messages": [{"role": "user", "content": "hola"}]},
        )
        self.assertEqual(r.status_code, 503, r.text)
        self.assertNotEqual(r.json()["error"]["code"], "endpoint_not_found")

    def test_routing_chat_roundtrip_y_headers_sanitizados(self):
        # Round-trip real chat/completions ruteando SOLO por name, y checks
        # de sanitización de headers forward-eados al engine.
        engine, thread = self._start_engine()
        try:
            r = self.client.post("/ai/endpoints", json={"image_id": "llama-demo", "name": "rt-ep", "visibility": "public"})
            self.assertEqual(r.status_code, 201, r.text)
            with app.db() as c:
                c.execute("UPDATE ai_endpoints SET upstream_host='127.0.0.1', host_port=? WHERE id=?",
                          (engine.server_port, r.json()["id"]))
            tok = self._user_token("aitok-rt", ["ai"])
            # backward compat: con header x-nubecita-ai-endpoint (incluso
            # erróneo) + model válido → rutea igual por model.
            hdrs = self._user_headers(tok)
            hdrs["x-nubecita-ai-endpoint"] = "ep-inventado"
            hdrs["connection"] = "keep-alive"
            hdrs["keep-alive"] = "timeout=5"
            hdrs["te"] = "trailers"
            hdrs["transfer-encoding"] = "chunked"
            hdrs["x-nubecita-track"] = "x"
            r = self.client.post(
                "/ai/v1/chat/completions", headers=hdrs,
                json={"model": "rt-ep", "messages": [{"role": "user", "content": "hola"}]},
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["choices"][0]["message"]["content"], "Hola desde chat")
            chat = [c for c in _EngineHandler.calls if c["path"] == "/v1/chat/completions"]
            self.assertEqual(len(chat), 1)
            fwd = chat[0]["headers"]
            # host/connection/content-length los re-agrega httpx (son suyos,
            # no del cliente); el resto no debe filtrar del cliente.
            for h in ("x-nubecita-ai-endpoint", "x-nubecita-track",
                      "keep-alive", "te", "transfer-encoding", "authorization",
                      "cookie", "x-api-key"):
                self.assertNotIn(h, fwd, f"el header {h} no debe llegar al engine")
        finally:
            engine.shutdown()
            engine.server_close()
            thread.join(timeout=2)

    def test_routing_prioridad_name_model_alias(self):
        # (a) name gana sobre columna model aunque otra fila tenga model==sel
        # (b) columna model gana sobre engine_params.model_alias
        engine, thread = self._start_engine()
        try:
            # E1 sin backend (503 si gana); E2 con model=="prio" y backend.
            self._insert_row(name="prio", model="m-one")  # sin destino
            self._insert_row(name="e-two", model="prio",
                             upstream_host="127.0.0.1", host_port=engine.server_port)
            tok = self._user_token("aitok-prio", ["ai"])
            r = self.client.post(
                "/ai/v1/chat/completions", headers=self._user_headers(tok),
                json={"model": "prio", "messages": [{"role": "user", "content": "hola"}]},
            )
            # Gana E1 por name → sin destino → 503 (si ganara E2 por model, 200).
            self.assertEqual(r.status_code, 503, r.text)
            # E3 con model=="shared-3" y backend; E4 con alias=="shared-3" sin backend.
            self._insert_row(name="e-three", model="shared-3",
                             upstream_host="127.0.0.1", host_port=engine.server_port)
            self._insert_row(name="e-four", model="m-four", alias="shared-3")
            r = self.client.post(
                "/ai/v1/chat/completions", headers=self._user_headers(tok),
                json={"model": "shared-3", "messages": [{"role": "user", "content": "hola"}]},
            )
            # Gana E3 por columna model → round-trip 200 (si ganara E4 por
            # alias, 503).
            self.assertEqual(r.status_code, 200, r.text)
        finally:
            engine.shutdown()
            engine.server_close()
            thread.join(timeout=2)

    def test_routing_ambiguo_da_409(self):
        # Dos filas con el mismo model_alias → 409 model_ambiguous (sin
        # fetchone silencioso).
        self._insert_row(name="amb-a", model="m-a", alias="ambig")
        self._insert_row(name="amb-b", model="m-b", alias="ambig")
        tok = self._user_token("aitok-amb", ["ai"])
        r = self.client.post(
            "/ai/v1/chat/completions", headers=self._user_headers(tok),
            json={"model": "ambig", "messages": [{"role": "user", "content": "hola"}]},
        )
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"]["code"], "model_ambiguous")

    def test_body_invalido_y_model_ausente_da_400(self):
        tok = self._user_token("aitok-body", ["ai"])
        hdrs = self._user_headers(tok)
        hdrs["content-type"] = "application/json"
        r = self.client.post("/ai/v1/chat/completions", headers=hdrs, data=b"{nope")
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["error"]["code"], "invalid_json")
        r = self.client.post("/ai/v1/chat/completions", headers=hdrs,
                             data=json.dumps([1, 2, 3]))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["error"]["code"], "invalid_json")
        # model ausente en JSON objeto → 400 model_required (≠ 404).
        r = self.client.post("/ai/v1/chat/completions", headers=self._user_headers(tok),
                             json={"messages": []})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["error"]["code"], "model_required")

    def test_models_lista_openai_style(self):
        r = self.client.post("/ai/endpoints", json={"image_id": "llama-demo", "name": "cat-a"})
        self.assertEqual(r.status_code, 201, r.text)
        ep_id = r.json()["id"]
        self._insert_row(name="cat-b", model="m-cat-b")
        tok = self._user_token("aitok-cat", ["ai"])
        # Sin token → 401 de siempre.
        r = self.client.get("/ai/v1/models", headers={"host": "acme.nubecita.lat"})
        self.assertEqual(r.status_code, 401)
        # Token sin scope ai → 403.
        tok_no = self._user_token("aitok-cat-no", ["read"])
        r = self.client.get("/ai/v1/models", headers=self._user_headers(tok_no))
        self.assertEqual(r.status_code, 403)
        # Token scope ai → TODOS los endpoints no deleted (semántica sin
        # scoping por cliente que ya tenía el routing).
        r = self.client.get("/ai/v1/models", headers=self._user_headers(tok))
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["object"], "list")
        ids = {d["id"] for d in body["data"]}
        self.assertEqual(ids, {"cat-a", "cat-b"})
        entry = next(d for d in body["data"] if d["id"] == "cat-a")
        self.assertEqual(entry["object"], "model")
        self.assertEqual(entry["nubecita_endpoint_id"], ep_id)
        self.assertIn("cat-a", entry["routable_as"])
        # Endpoint API key → sólo su endpoint.
        key = self._grant_legacy_key(ep_id)
        r = self.client.get("/ai/v1/models", headers={"host": "acme.nubecita.lat",
                                                      "authorization": "Bearer " + key})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([d["id"] for d in r.json()["data"]], ["cat-a"])

    def test_duplicados_name_model_da_409(self):
        r = self.client.post("/ai/endpoints", json={"image_id": "llama-demo", "name": "dup-a"})
        self.assertEqual(r.status_code, 201, r.text)
        # name duplicado → 409.
        r = self.client.post("/ai/endpoints", json={"image_id": "llama-demo", "name": "dup-a"})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("name", r.text)
        # model duplicado (las imágenes del manifest comparten model="demo").
        r = self.client.post("/ai/endpoints", json={"image_id": "llama-demo", "name": "dup-b"})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("model", r.text)
        # Liberando el model, el alta vuelve a pasar.
        with app.db() as c:
            c.execute("UPDATE ai_endpoints SET model='demo-libre' WHERE name='dup-a'")
        r = self.client.post("/ai/endpoints", json={"image_id": "llama-demo", "name": "dup-b"})
        self.assertEqual(r.status_code, 201, r.text)

    def test_duplicados_alias_helper(self):
        # El chequeo de model_alias también cubre aliases heredados.
        from fastapi import HTTPException
        self._insert_row(name="al-owner", model="m-al", alias="mi-alias")
        with app.db() as c:
            with self.assertRaises(HTTPException) as ctx:
                ai_endpoints_backend._assert_identifiers_free(
                    c, name="x", model="y", alias="mi-alias")
            self.assertEqual(ctx.exception.status_code, 409)

    def test_responses_roundtrip_con_upstream_host(self):
        # Regresión del 502: el fallback a chat del camino /responses debe ir
        # a base_url (upstream_host), no a 127.0.0.1:{host_port}.
        engine, thread = self._start_engine()
        try:
            r = self.client.post("/ai/endpoints", json={"image_id": "llama-demo", "name": "resp-rt", "visibility": "public"})
            self.assertEqual(r.status_code, 201, r.text)
            # upstream_host="localhost": base_url y 127.0.0.1 resuelven igual
            # acá, así que el fix se verifica por la URL que usa el fallback.
            with app.db() as c:
                c.execute("UPDATE ai_endpoints SET upstream_host='localhost', host_port=?"
                          " WHERE id=?", (engine.server_port, r.json()["id"]))
            import httpx
            recorded = {}
            old_post = httpx.AsyncClient.post

            async def spy_post(self, url, **kw):
                recorded["url"] = str(url)
                return await old_post(self, url, **kw)

            httpx.AsyncClient.post = spy_post
            try:
                tok = self._user_token("aitok-resp", ["ai"])
                r = self.client.post(
                    "/ai/v1/responses", headers=self._user_headers(tok),
                    json={"model": "resp-rt", "input": "hola", "max_output_tokens": 42},
                )
            finally:
                httpx.AsyncClient.post = old_post
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertEqual(body["object"], "response")
            self.assertEqual(body["output_text"], "Hola desde chat")
            self.assertEqual(recorded.get("url"),
                             f"http://localhost:{engine.server_port}/v1/chat/completions")
        finally:
            engine.shutdown()
            engine.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
