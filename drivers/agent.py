"""AgentDriver: nodos tipo 'agent' (W5) — se encolan comandos en agent_commands
y se espera el ack del agente; el estado se responde desde agent_inventory."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Optional

from .base import DriverError


class AgentDriver:
    kind = "agent"
    IMPLEMENTED = True

    # Timeout por defecto para esperar ack (segundos)
    DEFAULT_ACK_TIMEOUT = 120
    # Umbral de antigüedad de heartbeat para strict=True (segundos)
    HEARTBEAT_STALE_THRESHOLD = 120

    def __init__(self, node_row: dict):
        self._node_row = node_row
        self._node_id = node_row.get("id", "agent-1")
        self._node_name = node_row.get("hostname") or self._node_id
        self._db_module = None

    @property
    def node_id(self) -> str:
        return self._node_id

    @property
    def node_name(self) -> str:
        return self._node_name

    def _get_db(self):
        if self._db_module is None:
            import app
            self._db_module = app
        return self._db_module.db

    def _enqueue_command(self, op: str, args: dict) -> int:
        db = self._get_db()
        with db() as c:
            cur = c.execute(
                """INSERT INTO agent_commands (node_id, op, args_json, state, created_at)
                   VALUES (?, ?, ?, 'pending', datetime('now'))""",
                (self._node_id, op, json.dumps(args))
            )
            return cur.lastrowid

    async def _wait_ack(self, command_id: int, timeout: float = None) -> dict:
        """Espera el ack; al vencer el timeout cancela el comando y lanza 504."""
        timeout = timeout or self.DEFAULT_ACK_TIMEOUT
        deadline = time.time() + timeout
        db = self._get_db()

        while time.time() < deadline:
            with db() as c:
                row = c.execute(
                    "SELECT state, result_json FROM agent_commands WHERE id=?",
                    (command_id,)
                ).fetchone()

            if row:
                state = row["state"]
                if state == "done":
                    result = json.loads(row["result_json"] or "{}")
                    return result
                elif state == "failed":
                    result = json.loads(row["result_json"] or "{}")
                    raise DriverError(502, result.get("error", "agent command failed"))
                elif state == "cancelled":
                    raise DriverError(504, "command was cancelled")

            await asyncio.sleep(0.5)

        # Cancelar para que un ack tardío no tenga efecto (CAS: solo si sigue pending/leased)
        with db() as c:
            c.execute(
                """UPDATE agent_commands SET state='cancelled'
                   WHERE id=? AND state IN ('pending', 'leased')""",
                (command_id,)
            )

        raise DriverError(504, f"timeout waiting for agent ack (cmd={command_id})")

    def _get_last_heartbeat(self) -> Optional[dict]:
        db = self._get_db()
        with db() as c:
            row = c.execute(
                """SELECT last_seen, inventory_json, free_capacity_json
                   FROM agent_inventory WHERE node_id=?""",
                (self._node_id,)
            ).fetchone()
        return dict(row) if row else None

    def _heartbeat_age(self) -> float:
        """Segundos desde el último heartbeat (inf si nunca)."""
        hb = self._get_last_heartbeat()
        if not hb or not hb.get("last_seen"):
            return float("inf")
        import app
        try:
            ts = app.lifecycle.parse_utc_datetime(hb["last_seen"])
            return time.time() - ts
        except Exception:
            return float("inf")

    async def exists_map(self, strict: bool = False) -> dict[str, str]:
        """Mapa vmid(str)->'qemu' del reporte del agente; strict+stale → 503."""
        if strict:
            age = self._heartbeat_age()
            if age > self.HEARTBEAT_STALE_THRESHOLD:
                raise DriverError(503, f"agent heartbeat stale ({age:.0f}s > {self.HEARTBEAT_STALE_THRESHOLD}s)")

        hb = self._get_last_heartbeat()
        if not hb:
            return {}

        inv = json.loads(hb.get("inventory_json") or "{}")
        return {str(vmid): "qemu" for vmid, state in inv.items() if state != "absent"}

    async def status(self, vmid: int, kind: str = "") -> dict:
        hb = self._get_last_heartbeat()
        if not hb:
            return {"status": "absent"}

        inv = json.loads(hb.get("inventory_json") or "{}")
        state = inv.get(str(vmid), "absent")
        return {"status": state, "vmid": vmid}

    async def detect_kind(self, vmid: int, fallback: str = "") -> str:
        exists = await self.exists_map()
        if str(vmid) in exists:
            return "qemu"
        return fallback or "ninguno"

    async def create_vm(self, spec: dict) -> dict:
        cmd_id = self._enqueue_command("create_vm", spec)
        result = await self._wait_ack(cmd_id)
        return result

    async def start(self, vmid: int, kind: str = "") -> dict:
        cmd_id = self._enqueue_command("start", {"vmid": vmid})
        result = await self._wait_ack(cmd_id)
        return result

    async def stop(self, vmid: int, kind: str = "") -> dict:
        cmd_id = self._enqueue_command("stop", {"vmid": vmid})
        result = await self._wait_ack(cmd_id)
        return result

    async def restart(self, vmid: int, kind: str = "") -> dict:
        cmd_id = self._enqueue_command("restart", {"vmid": vmid})
        result = await self._wait_ack(cmd_id)
        return result

    async def suspend(self, vmid: int, kind: str = "") -> dict:
        cmd_id = self._enqueue_command("suspend", {"vmid": vmid})
        result = await self._wait_ack(cmd_id)
        return result

    async def resume(self, vmid: int, kind: str = "") -> dict:
        cmd_id = self._enqueue_command("resume", {"vmid": vmid})
        result = await self._wait_ack(cmd_id)
        return result

    async def destroy(self, vmid: int, kind: str = "") -> None:
        cmd_id = self._enqueue_command("delete", {"vmid": vmid})
        await self._wait_ack(cmd_id)

    async def ensure_gone(self, vmid: int, kind: str = "") -> None:
        """Si hubo al menos un heartbeat, enviar siempre el delete: el agente
        lo ejecuta idempotente y no quedan VMs huérfanas (el inventario del
        heartbeat no es precondición fiable entre alta y baja del resource)."""
        if not self._get_last_heartbeat():
            return

        cmd_id = self._enqueue_command("delete", {"vmid": vmid})
        await self._wait_ack(cmd_id)

    async def free_gpus(self) -> list[dict]:
        hb = self._get_last_heartbeat()
        if not hb:
            return []

        cap = json.loads(hb.get("free_capacity_json") or "{}")
        gpus = cap.get("gpus", [])
        return [
            g for g in gpus
            if g.get("in_use_by") is None and g.get("passthrough_ready", True)
        ]

    async def gpu_inventory(self) -> list:
        """Inventario completo de GPUs, incluidas las pendientes de VFIO."""
        hb = self._get_last_heartbeat()
        if not hb:
            return []

        cap = json.loads(hb.get("free_capacity_json") or "{}")
        out = []
        for g in cap.get("gpus", []):
            item = dict(g)
            item.setdefault("node_id", self.node_id)
            item.setdefault("passthrough_ready", True)
            out.append(item)
        return out

    async def claim_gpu(self, prefer_model: str = "") -> dict:
        cmd_id = self._enqueue_command("claim_gpu", {"prefer_model": prefer_model})
        result = await self._wait_ack(cmd_id)
        return result

    async def release_gpu(self, mapping_id: str) -> None:
        cmd_id = self._enqueue_command("release_gpu", {"mapping_id": mapping_id})
        await self._wait_ack(cmd_id)

    async def probe(self) -> dict:
        age = self._heartbeat_age()
        if age > self.HEARTBEAT_STALE_THRESHOLD:
            raise DriverError(503, f"agent heartbeat stale ({age:.0f}s)")

        hb = self._get_last_heartbeat()
        if not hb:
            raise DriverError(503, "agent never sent heartbeat")

        cap = json.loads(hb.get("free_capacity_json") or "{}")
        return {
            "node": self._node_name,
            "cpu_free": cap.get("cpu_free", 0),
            "ram_free_mb": cap.get("ram_free_mb", 0),
            "disk_free_gb": cap.get("disk_free_gb", 0),
            "heartbeat_age_s": age,
        }

    async def next_free_id(self, kind: str = "qemu", base: int = 6100,
                           limit: int = 200, used: set = None) -> int:
        used = used or set()
        exists = await self.exists_map()
        for i in range(base, base + limit):
            if str(i) not in used and str(i) not in exists:
                return i
        raise DriverError(500, "no hay vmid libre en el rango")

    async def inject_ssh(self, vmid: int, keys: str) -> dict:
        key_list = [k.strip() for k in (keys or "").splitlines() if k.strip()]
        cmd_id = self._enqueue_command("update_ssh_keys", {"vmid": vmid, "ssh_keys": key_list})
        return await self._wait_ack(cmd_id)

    async def exec_command(self, vmid: int, cmd: str) -> dict:
        cmd_id = self._enqueue_command("exec", {"vmid": vmid, "cmd": cmd})
        result = await self._wait_ack(cmd_id)
        return result

    # Sin equivalente en este backend: el user-data cloud-init lo aplica el
    # agente en create(); los tmpfs del host y la salud eléctrica no aplican.

    async def write_cloudinit_snippet(self, vmid: int, content: str) -> str:
        raise DriverError(501, "write_cloudinit_snippet: el driver agent aplica user-data en create(); el snippet es mecanismo del worker PVE")

    async def inject_tmpfs_service(self, vmid: int) -> dict:
        return {"ok": True, "skipped": True}

    async def gpu_health(self) -> dict:
        # Fail-open: la salud eléctrica por sysfs no existe acá
        return {}

    async def export_vm(self, vmid: int, kind: str = "", dest_path: Optional[str] = None) -> dict:
        """Solicita al agente exportar el disco qcow2 de la VM (tested exit capability)."""
        cmd_id = self._enqueue_command("export_vm", {"vmid": vmid, "dest_path": dest_path or ""})
        return await self._wait_ack(cmd_id, timeout=180)