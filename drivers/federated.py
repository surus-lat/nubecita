"""FederatedDriver: driver para nodos tipo 'federated' (W7.1).

Los nodos federated representan capacidad en otra nubecita (par federado).
El driver hace llamadas HTTP firmadas al par para crear/start/stop/delete VMs.

Implementa NodeDriver.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Optional

from .base import DriverError, NodeDriver


class FederatedDriver:
    """Driver para nodos tipo 'federated' (capacidad en otra nubecita).

    Las operaciones hacen HTTP firmado al par. El estado se sincroniza
    via el heartbeat del nodo (refresco de delegaciones).
    """
    kind = "federated"
    IMPLEMENTED = True

    # Timeout para requests al par
    REQUEST_TIMEOUT = 30

    def __init__(self, node_row: dict):
        self._node_row = node_row
        self._node_id = node_row.get("id", "federated-unknown")
        # El endpoint del par está en nodes.endpoint (igual que harvester)
        self._endpoint = node_row.get("endpoint", "")
        # Derivar peer_id del node_id (federated-{peer_id})
        if self._node_id.startswith("federated-"):
            self._peer_id = self._node_id[len("federated-"):]
        else:
            self._peer_id = self._node_id
        # Lazy import de módulos
        self._app_module = None
        self._fed_module = None

    @property
    def node_id(self) -> str:
        return self._node_id

    @property
    def peer_id(self) -> str:
        return self._peer_id

    def _get_app(self):
        if self._app_module is None:
            import app
            self._app_module = app
        return self._app_module

    def _get_federation(self):
        if self._fed_module is None:
            import federation
            self._fed_module = federation
        return self._fed_module

    def _get_peer_row(self) -> Optional[dict]:
        """Obtiene la fila del par de fed_peers."""
        app = self._get_app()
        with app.db() as c:
            row = c.execute(
                "SELECT * FROM fed_peers WHERE peer_id=?",
                (self._peer_id,)
            ).fetchone()
        return dict(row) if row else None

    async def _request(self, method: str, path: str, body: dict = None) -> dict:
        """Request HTTP firmado al par.

        W7.1: Verifica la firma de la respuesta. Sin firma -> DriverError.
        W7.2: Verifica que la firma incluya method/path/request_nonce (anti-replay).
        """
        import httpx
        fed = self._get_federation()

        body_bytes = json.dumps(body).encode() if body else b""
        headers = fed.sign_request(method, path, body_bytes)
        request_nonce = headers["X-Fed-Nonce"]  # Guardar para verificar respuesta
        headers["Content-Type"] = "application/json"

        peer = self._get_peer_row()
        if not peer:
            raise DriverError(500, f"peer {self._peer_id} no encontrado")

        url = f"{peer['endpoint']}{path}"

        # W7.1: verificar TLS salvo en tests
        verify = not fed.FED_ALLOW_HTTP_FOR_TESTS

        async with httpx.AsyncClient(verify=verify, timeout=self.REQUEST_TIMEOUT) as client:
            try:
                if method == "GET":
                    r = await client.get(url, headers=headers)
                elif method == "POST":
                    r = await client.post(url, headers=headers, content=body_bytes)
                elif method == "DELETE":
                    r = await client.delete(url, headers=headers)
                else:
                    raise DriverError(500, f"método HTTP no soportado: {method}")
            except httpx.ConnectError as e:
                raise DriverError(503, f"par inalcanzable: {e}")
            except httpx.TimeoutException:
                raise DriverError(504, "timeout conectando al par")

        if r.status_code >= 400:
            raise DriverError(r.status_code, f"par respondió {r.status_code}: {r.text[:200]}")

        # W7.1: verificar firma de la respuesta (OBLIGATORIO)
        resp_sig = r.headers.get("X-Fed-Signature")
        resp_date = r.headers.get("X-Fed-Date", "")
        resp_nonce = r.headers.get("X-Fed-Nonce", "")

        if not resp_sig:
            raise DriverError(401, "respuesta del par sin firma")

        # W7.2: Verificar la firma con method/path/request_nonce (anti-replay)
        body_hash = hashlib.sha256(r.content).hexdigest()
        msg = f"response\n{method}\n{path}\n{request_nonce}\n{resp_date}\n{resp_nonce}\n{body_hash}".encode()

        # Verificar skew
        try:
            resp_ts = int(resp_date)
            if abs(time.time() - resp_ts) > fed.FED_MAX_SKEW_SECONDS:
                raise DriverError(401, f"respuesta con skew excesivo ({abs(time.time() - resp_ts)}s > {fed.FED_MAX_SKEW_SECONDS}s)")
        except ValueError:
            raise DriverError(401, "respuesta con fecha inválida")

        if not fed.verify_signature(peer["public_key"], msg, resp_sig):
            raise DriverError(401, "firma de respuesta del par inválida")

        try:
            return r.json()
        except Exception:
            return {"raw": r.text}

    def _get_delegation_by_local_vmid(self, vmid: int) -> Optional[dict]:
        """Busca la delegación por local_vmid."""
        app = self._get_app()
        with app.db() as c:
            row = c.execute(
                """SELECT * FROM fed_delegations WHERE local_vmid=? AND peer_id=?""",
                (str(vmid), self._peer_id)
            ).fetchone()
        return dict(row) if row else None

    # ─── Ciclo de vida (HTTP firmado al par) ──────────────────────────────

    async def create_vm(self, spec: dict) -> dict:
        """Crea una VM vía delegación al par.
        
        spec debe tener: vmid, name, cpu, ram_mb, disk_gb, ssh_keys, delegation_id
        """
        delegation_id = spec.get("delegation_id")
        if not delegation_id:
            raise DriverError(400, "spec.delegation_id requerido para nodo federated")
        
        body = {
            "delegation_id": delegation_id,
            "cpu": spec["cpu"],
            "ram_mb": spec["ram_mb"],
            "disk_gb": spec["disk_gb"],
            "ssh_keys": spec.get("ssh_keys", []),
            "user_ref": spec.get("user_ref", ""),
        }
        
        result = await self._request("POST", "/fed/v1/delegations", body)
        return {"status": result.get("status", "provisioning"), "ssh_reach": result.get("ssh_reach", {})}

    async def start(self, vmid: int, kind: str = "") -> dict:
        """Arranca una VM del par."""
        deleg = self._get_delegation_by_local_vmid(vmid)
        if not deleg:
            raise DriverError(404, f"delegación no encontrada para vmid {vmid}")
        
        result = await self._request("POST", f"/fed/v1/delegations/{deleg['delegation_id']}/start", {})
        return result

    async def stop(self, vmid: int, kind: str = "") -> dict:
        """Detiene una VM del par."""
        deleg = self._get_delegation_by_local_vmid(vmid)
        if not deleg:
            raise DriverError(404, f"delegación no encontrada para vmid {vmid}")
        
        result = await self._request("POST", f"/fed/v1/delegations/{deleg['delegation_id']}/stop", {})
        return result

    async def destroy(self, vmid: int, kind: str = "") -> None:
        """Destruye una VM del par."""
        deleg = self._get_delegation_by_local_vmid(vmid)
        if not deleg:
            return  # Ya no existe
        
        await self._request("POST", f"/fed/v1/delegations/{deleg['delegation_id']}/delete", {})

    async def ensure_gone(self, vmid: int, kind: str = "") -> None:
        """Garantiza que la VM del par no existe."""
        await self.destroy(vmid, kind)

    async def status(self, vmid: int, kind: str = "") -> dict:
        """Estado de una VM del par (via GET delegations)."""
        deleg = self._get_delegation_by_local_vmid(vmid)
        if not deleg:
            return {"status": "absent"}
        
        try:
            result = await self._request("GET", f"/fed/v1/delegations/{deleg['delegation_id']}", None)
            return {"status": result.get("status", "unknown"), "ssh_reach": result.get("ssh_reach", {})}
        except DriverError:
            return {"status": deleg.get("status", "unknown")}

    async def exists_map(self, strict: bool = False) -> dict[str, str]:
        """Mapa vmid->kind de las VMs delegadas a este par."""
        app = self._get_app()
        with app.db() as c:
            rows = c.execute(
                """SELECT local_vmid FROM fed_delegations 
                   WHERE peer_id=? AND status NOT IN ('deleted', 'failed')""",
                (self._peer_id,)
            ).fetchall()
        return {str(r["local_vmid"]): "federated" for r in rows if r["local_vmid"]}

    # ─── Capacidad (desde advertisement cacheado) ─────────────────────────

    async def probe(self) -> dict:
        """Estado del par (consulta advertisement)."""
        try:
            result = await self._request("GET", "/fed/v1/advertisement", None)
            cap = result.get("capacity", {})
            return {
                "node": self._node_id,
                "cpu_free": cap.get("free_cpu", 0),
                "ram_free_mb": cap.get("free_ram_mb", 0),
                "disk_free_gb": cap.get("free_disk_gb", 0),
            }
        except DriverError as e:
            raise DriverError(503, f"par no responde: {e.detail}")

    async def free_gpus(self) -> list[dict]:
        """Los nodos federados no ofrecen GPUs."""
        return []

    async def next_free_id(self, kind: str = "federated", base: int = 6100,
                          limit: int = 200, used: set = None) -> int:
        """El vmid local lo asigna el consumer, no el par."""
        raise DriverError(500, "next_free_id no aplica a nodos federated")

    # ─── Operaciones no soportadas ────────────────────────────────────────

    async def suspend(self, vmid: int, kind: str = "") -> dict:
        """La pausa de VMs federadas la decide el par (W6)."""
        raise DriverError(501, "suspend no soportado en nodos federated (el par decide)")

    async def resume(self, vmid: int, kind: str = "") -> dict:
        """La reanudación de VMs federadas la decide el par (W6)."""
        raise DriverError(501, "resume no soportado en nodos federated (el par decide)")

    async def create_lxc(self, data: dict) -> dict:
        """Los nodos federated no crean LXC directamente."""
        raise DriverError(501, "create_lxc no soportado en nodos federated")

    async def restart(self, vmid: int, kind: str = "") -> dict:
        """Restart no soportado (usar stop+start)."""
        raise DriverError(501, "restart no soportado en nodos federated")

    # ─── Operaciones de host: no aplican al par federado ───────────────────
    # El par gestiona su propio cloud-init y sus propios tmpfs; la salud de
    # sus GPUs no viaja en el heartbeat (si algún día viaja, se implementa acá).

    async def write_cloudinit_snippet(self, vmid: int, content: str) -> str:
        raise DriverError(501, "write_cloudinit_snippet: el par federado gestiona su propio cloud-init")

    async def inject_tmpfs_service(self, vmid: int) -> dict:
        return {"ok": True, "skipped": True}

    async def gpu_health(self) -> dict:
        return {}
