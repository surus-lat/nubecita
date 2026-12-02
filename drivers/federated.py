"""FederatedDriver: driver para nodos virtuales que representan peers federados (W7).

Un peer con role=provider aparece como un nodo kind=federated en la tabla nodes.
El scheduler lo ve como cualquier otro nodo, pero con labels:
  - origin=federated
  - class=shared (solo pedidos interrumpibles)

Implementa NodeDriver delegando operaciones al peer vía /fed/v1/*.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Optional

import httpx

from .base import DriverError, NodeDriver


class FederatedDriver:
    """Driver para nodos tipo 'federated' (peers de otra nubecita).
    
    Las operaciones se delegan al peer vía HTTP firmado.
    El estado se consulta desde el último advertisement cacheado.
    """
    kind = "federated"
    IMPLEMENTED = True
    
    # Timeout para requests al peer (segundos)
    DEFAULT_TIMEOUT = 30
    
    def __init__(self, node_row: dict):
        self._node_row = node_row
        self._node_id = node_row.get("id", "federated-1")
        self._peer_id = node_row.get("peer_id") or self._node_id.replace("federated-", "")
        self._endpoint = node_row.get("endpoint", "")
        # Lazy import para evitar ciclos
        self._db_module = None
        self._fed_module = None
    
    @property
    def node_id(self) -> str:
        return self._node_id
    
    @property
    def node_name(self) -> str:
        return self._peer_id
    
    def _get_db(self):
        if self._db_module is None:
            import app
            self._db_module = app
        return self._db_module.db
    
    def _get_fed(self):
        if self._fed_module is None:
            import federation
            self._fed_module = federation
        return self._fed_module
    
    def _get_peer_row(self) -> Optional[dict]:
        """Obtiene la fila del peer de fed_peers."""
        db = self._get_db()
        with db() as c:
            row = c.execute(
                "SELECT * FROM fed_peers WHERE peer_id=?",
                (self._peer_id,)
            ).fetchone()
        return dict(row) if row else None
    
    async def _request(self, method: str, path: str, body: dict = None) -> dict:
        """Hace un request firmado al peer."""
        fed = self._get_fed()
        peer = self._get_peer_row()
        if not peer:
            raise DriverError(500, f"peer {self._peer_id} no existe en fed_peers")
        if not peer.get("enabled"):
            raise DriverError(503, f"peer {self._peer_id} está deshabilitado")
        
        endpoint = peer.get("endpoint", "")
        if not endpoint:
            raise DriverError(500, f"peer {self._peer_id} no tiene endpoint")
        
        url = f"{endpoint}{path}"
        body_bytes = json.dumps(body).encode() if body else b""
        
        # Firmar el request
        headers = fed.sign_request(method, path, body_bytes)
        headers["Content-Type"] = "application/json"
        
        try:
            async with httpx.AsyncClient(verify=False, timeout=self.DEFAULT_TIMEOUT) as client:
                r = await client.request(
                    method, url,
                    headers=headers,
                    content=body_bytes if body else None
                )
            
            if r.status_code >= 400:
                detail = r.text[:200] if r.text else f"HTTP {r.status_code}"
                raise DriverError(r.status_code, f"peer {self._peer_id}: {detail}")
            
            # Verificar firma de la respuesta
            resp_body = r.content
            resp_sig = r.headers.get("X-Fed-Signature")
            resp_date = r.headers.get("X-Fed-Date")
            resp_nonce = r.headers.get("X-Fed-Nonce")
            resp_instance = r.headers.get("X-Fed-Instance")
            
            if resp_sig and resp_date and resp_nonce:
                body_hash = hashlib.sha256(resp_body).hexdigest()
                msg = f"response\n{resp_date}\n{resp_nonce}\n{body_hash}".encode()
                peer_pubkey = peer.get("public_key", "")
                if peer_pubkey and not fed.verify_signature(peer_pubkey, msg, resp_sig):
                    raise DriverError(401, f"firma de respuesta inválida del peer {self._peer_id}")
            
            return r.json() if r.content else {}
            
        except httpx.HTTPError as e:
            raise DriverError(502, f"error conectando a peer {self._peer_id}: {e}")
    
    # ─── Consultas de advertisement ───────────────────────────────────────
    
    async def _get_advertisement(self) -> dict:
        """Obtiene el advertisement del peer (cacheado o fetch)."""
        db = self._get_db()
        
        # Ver si hay cache reciente
        with db() as c:
            row = c.execute(
                """SELECT advertisement_json, fetched_at FROM fed_advertisements 
                   WHERE peer_id=? AND fetched_at > datetime('now', '-15 minutes')""",
                (self._peer_id,)
            ).fetchone()
        
        if row:
            return json.loads(row["advertisement_json"])
        
        # Fetch fresco
        try:
            adv = await self._request("GET", "/fed/v1/advertisement")
            with db() as c:
                c.execute(
                    """INSERT OR REPLACE INTO fed_advertisements (peer_id, advertisement_json, fetched_at)
                       VALUES (?, ?, datetime('now'))""",
                    (self._peer_id, json.dumps(adv))
                )
            return adv
        except DriverError:
            # Usar cache viejo si existe
            with db() as c:
                row = c.execute(
                    "SELECT advertisement_json FROM fed_advertisements WHERE peer_id=?",
                    (self._peer_id,)
                ).fetchone()
            if row:
                return json.loads(row["advertisement_json"])
            raise
    
    async def exists_map(self, strict: bool = False) -> dict[str, str]:
        """Mapa de delegaciones activas en el peer."""
        db = self._get_db()
        
        # Consultar delegaciones locales que están en este peer
        with db() as c:
            rows = c.execute(
                """SELECT delegation_id, local_vmid FROM fed_delegations 
                   WHERE peer_id=? AND status IN ('running', 'stopped', 'paused')""",
                (self._peer_id,)
            ).fetchall()
        
        return {r["local_vmid"]: "qemu" for r in rows if r.get("local_vmid")}
    
    async def status(self, vmid: int, kind: str = "") -> dict:
        """Estado de una delegación."""
        db = self._get_db()
        
        with db() as c:
            row = c.execute(
                """SELECT * FROM fed_delegations 
                   WHERE peer_id=? AND local_vmid=?""",
                (self._peer_id, str(vmid))
            ).fetchone()
        
        if not row:
            return {"status": "absent", "vmid": vmid}
        
        # Mapear status de delegación a status de VM
        status_map = {
            "pending": "provisioning",
            "running": "running",
            "stopped": "stopped",
            "paused": "paused",
            "deleted": "absent",
            "failed": "failed",
        }
        return {
            "status": status_map.get(row["status"], row["status"]),
            "vmid": vmid,
            "delegation_id": row["delegation_id"],
        }
    
    # ─── Ciclo de vida (delegan al peer) ──────────────────────────────────
    
    async def create_vm(self, spec: dict) -> dict:
        """Crea una delegación en el peer."""
        fed = self._get_fed()
        db = self._get_db()
        
        # Generar delegation_id único
        import secrets
        delegation_id = f"del_{secrets.token_hex(12)}"
        
        # Preparar datos para el peer
        body = {
            "delegation_id": delegation_id,
            "cpu": spec.get("cpu", 1),
            "ram_mb": spec.get("ram_mb", 1024),
            "disk_gb": spec.get("disk_gb", 10),
            "ssh_keys": spec.get("ssh_keys", []),
            "user_ref": spec.get("user_ref", "unknown"),
        }
        
        # Enviar al peer
        result = await self._request("POST", "/fed/v1/delegations", body)
        
        # Guardar la delegación localmente
        with db() as c:
            c.execute(
                """INSERT INTO fed_delegations 
                   (delegation_id, peer_id, user_ref, cpu, ram_mb, disk_gb, 
                    status, local_vmid, ssh_reach_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (delegation_id, self._peer_id, body["user_ref"],
                 body["cpu"], body["ram_mb"], body["disk_gb"],
                 "running", str(spec.get("vmid", 0)),
                 json.dumps(result.get("ssh_reach", {})))
            )
        
        return {
            "vmid": spec.get("vmid"),
            "status": "running",
            "delegation_id": delegation_id,
            "ssh_reach": result.get("ssh_reach"),
        }
    
    async def start(self, vmid: int, kind: str = "") -> dict:
        """Start de una delegación."""
        db = self._get_db()
        
        with db() as c:
            row = c.execute(
                "SELECT delegation_id FROM fed_delegations WHERE peer_id=? AND local_vmid=?",
                (self._peer_id, str(vmid))
            ).fetchone()
        
        if not row:
            raise DriverError(404, f"delegación no encontrada para vmid {vmid}")
        
        result = await self._request("POST", f"/fed/v1/delegations/{row['delegation_id']}/start")
        
        with db() as c:
            c.execute(
                "UPDATE fed_delegations SET status='running', updated_at=datetime('now') WHERE delegation_id=?",
                (row["delegation_id"],)
            )
        
        return {"vmid": vmid, "status": "running"}
    
    async def stop(self, vmid: int, kind: str = "") -> dict:
        """Stop de una delegación."""
        db = self._get_db()
        
        with db() as c:
            row = c.execute(
                "SELECT delegation_id FROM fed_delegations WHERE peer_id=? AND local_vmid=?",
                (self._peer_id, str(vmid))
            ).fetchone()
        
        if not row:
            raise DriverError(404, f"delegación no encontrada para vmid {vmid}")
        
        result = await self._request("POST", f"/fed/v1/delegations/{row['delegation_id']}/stop")
        
        with db() as c:
            c.execute(
                "UPDATE fed_delegations SET status='stopped', updated_at=datetime('now') WHERE delegation_id=?",
                (row["delegation_id"],)
            )
        
        return {"vmid": vmid, "status": "stopped"}
    
    async def restart(self, vmid: int, kind: str = "") -> dict:
        """Restart de una delegación."""
        await self.stop(vmid, kind)
        return await self.start(vmid, kind)
    
    async def destroy(self, vmid: int, kind: str = "") -> None:
        """Delete de una delegación."""
        db = self._get_db()
        
        with db() as c:
            row = c.execute(
                "SELECT delegation_id FROM fed_delegations WHERE peer_id=? AND local_vmid=?",
                (self._peer_id, str(vmid))
            ).fetchone()
        
        if not row:
            return  # Ya no existe
        
        try:
            await self._request("POST", f"/fed/v1/delegations/{row['delegation_id']}/delete")
        except DriverError:
            pass  # El peer puede haber borrado primero
        
        with db() as c:
            c.execute(
                "UPDATE fed_delegations SET status='deleted', updated_at=datetime('now') WHERE delegation_id=?",
                (row["delegation_id"],)
            )
    
    async def ensure_gone(self, vmid: int, kind: str = "") -> None:
        """Garantiza que la delegación no existe."""
        await self.destroy(vmid, kind)
    
    # ─── GPU (no soportado en federación MVP) ─────────────────────────────
    
    async def free_gpus(self) -> list[dict]:
        """GPUs no soportadas en federación MVP."""
        return []
    
    async def claim_gpu(self, prefer_model: str = "") -> dict:
        raise DriverError(501, "GPU no soportada en federación")
    
    async def release_gpu(self, mapping_id: str) -> None:
        pass
    
    # ─── Capacidad y salud ────────────────────────────────────────────────
    
    async def probe(self) -> dict:
        """Probe del peer vía GET /fed/v1/advertisement."""
        try:
            adv = await self._get_advertisement()
            return {
                "node": self._peer_id,
                "status": "online",
                "capacity": adv.get("capacity", {}),
            }
        except DriverError as e:
            raise DriverError(503, f"peer {self._peer_id} no responde: {e.detail}")
    
    async def next_free_id(self, kind: str = "qemu", base: int = 6100,
                          limit: int = 200, used: set = None) -> int:
        """Siguiente vmid libre (consulta exists_map + used del ledger)."""
        used = used or set()
        exists = await self.exists_map()
        for i in range(base, base + limit):
            if str(i) not in used and str(i) not in exists:
                return i
        raise DriverError(500, "no hay vmid libre en el rango")
    
    async def detect_kind(self, vmid: int, fallback: str = "") -> str:
        """Kind de la VM (siempre 'qemu' para federación)."""
        return "qemu"
    
    # ─── Operaciones no soportadas ────────────────────────────────────────
    
    async def inject_ssh(self, vmid: int, keys: str) -> dict:
        return {"ok": True, "note": "ssh keys managed by provider"}
    
    async def exec_command(self, vmid: int, cmd: str) -> dict:
        raise DriverError(501, "exec_command no soportado en federación")


