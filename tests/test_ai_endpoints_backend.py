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
            json={"input": "hola"},
        )
        # La auth pasó (401/403/404 serían error de token): llega al túnel,
        # que sin backend real responde 503 node_unavailable.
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
            json={"input": "hola"},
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
            json={"input": "hola"},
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
            json={"input": "hola"},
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
            json={"input": "hola"},
        )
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


if __name__ == "__main__":
    unittest.main()
