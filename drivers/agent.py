"""AgentDriver: driver para nodos tipo 'agent' (W5).

Los nodos agent son máquinas dedicadas que corren el agente nubecita-agent.
El driver NO hace llamadas HTTP directas: encola comandos en agent_commands
y espera el ack del agente (que hace poll/ack).

Implementa NodeDriver.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Optional

from .base import DriverError, NodeDriver


class AgentDriver:
    """Driver para nodos tipo 'agent'.

    Las operaciones encolan un comando y esperan el ack con timeout.
    El estado (exists_map, status) se responde desde agent_inventory
    (último heartbeat del agente).
    """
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
        # Importamos db() de app.py al momento de usar para evitar ciclos
        self._db_module = None

    @property
    def node_id(self) -> str:
        return self._node_id

    @property
    def node_name(self) -> str:
        return self._node_name

    def _get_db(self):
        """Obtiene el context manager db() de app.py (lazy import)."""
        if self._db_module is None:
            import app
            self._db_module = app
        return self._db_module.db

    # ─── Helpers de comandos ──────────────────────────────────────────────

    def _enqueue_command(self, op: str, args: dict) -> int:
        """Encola un comando para el agente y devuelve el command_id."""
        db = self._get_db()
        with db() as c:
            cur = c.execute(
                """INSERT INTO agent_commands (node_id, op, args_json, state, created_at)
                   VALUES (?, ?, ?, 'pending', datetime('now'))""",
                (self._node_id, op, json.dumps(args))
            )
            return cur.lastrowid

    async def _wait_ack(self, command_id: int, timeout: float = None) -> dict:
        """Espera el ack de un comando con timeout.

        Si vence el timeout, cancela el comando y lanza DriverError(504).
        """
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

        # Timeout: cancelar el comando para que un ack tardío no tenga efecto
        with db() as c:
            # CAS: solo cancelar si sigue pending o leased
            c.execute(
                """UPDATE agent_commands SET state='cancelled'
                   WHERE id=? AND state IN ('pending', 'leased')""",
                (command_id,)
            )

        raise DriverError(504, f"timeout waiting for agent ack (cmd={command_id})")

    # ─── Consultas desde agent_inventory ──────────────────────────────────

    def _get_last_heartbeat(self) -> Optional[dict]:
        """Obtiene el último heartbeat del agente."""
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
        # last_seen es datetime string
        import app
        try:
            ts = app.lifecycle.parse_utc_datetime(hb["last_seen"])
            return time.time() - ts
        except Exception:
            return float("inf")

    async def exists_map(self, strict: bool = False) -> dict[str, str]:
        """Mapa vmid(str)->kind de lo que el agente reporta.

        strict=True con heartbeat viejo da DriverError(503).
        """
        if strict:
            age = self._heartbeat_age()
            if age > self.HEARTBEAT_STALE_THRESHOLD:
                raise DriverError(503, f"agent heartbeat stale ({age:.0f}s > {self.HEARTBEAT_STALE_THRESHOLD}s)")

        hb = self._get_last_heartbeat()
        if not hb:
            return {}

        inv = json.loads(hb.get("inventory_json") or "{}")
        # inv tiene formato {vmid: "running"|"stopped"|"absent"}
        # exists_map devuelve vmid->kind; para agent, kind siempre es "qemu"
        return {str(vmid): "qemu" for vmid, state in inv.items() if state != "absent"}

    async def status(self, vmid: int, kind: str = "") -> dict:
        """Estado de una VM desde el último heartbeat."""
        hb = self._get_last_heartbeat()
        if not hb:
            return {"status": "absent"}

        inv = json.loads(hb.get("inventory_json") or "{}")
        state = inv.get(str(vmid), "absent")
        return {"status": state, "vmid": vmid}

    async def detect_kind(self, vmid: int, fallback: str = "") -> str:
        """Kind de la VM (siempre 'qemu' para agent)."""
        exists = await self.exists_map()
        if str(vmid) in exists:
            return "qemu"
        return fallback or "ninguno"

    # ─── Ciclo de vida (encolan comandos) ─────────────────────────────────

    async def create_vm(self, spec: dict) -> dict:
        """Crea una VM vía el agente."""
        cmd_id = self._enqueue_command("create_vm", spec)
        result = await self._wait_ack(cmd_id)
        return result

    async def start(self, vmid: int, kind: str = "") -> dict:
        """Arranca una VM."""
        cmd_id = self._enqueue_command("start", {"vmid": vmid})
        result = await self._wait_ack(cmd_id)
        return result

    async def stop(self, vmid: int, kind: str = "") -> dict:
        """Detiene una VM."""
        cmd_id = self._enqueue_command("stop", {"vmid": vmid})
        result = await self._wait_ack(cmd_id)
        return result

    async def restart(self, vmid: int, kind: str = "") -> dict:
        """Reinicia una VM."""
        cmd_id = self._enqueue_command("restart", {"vmid": vmid})
        result = await self._wait_ack(cmd_id)
        return result

    async def suspend(self, vmid: int, kind: str = "") -> dict:
        """W6: Suspende (pausa) una VM running."""
        cmd_id = self._enqueue_command("suspend", {"vmid": vmid})
        result = await self._wait_ack(cmd_id)
        return result

    async def resume(self, vmid: int, kind: str = "") -> dict:
        """W6: Reanuda una VM pausada."""
        cmd_id = self._enqueue_command("resume", {"vmid": vmid})
        result = await self._wait_ack(cmd_id)
        return result

    async def destroy(self, vmid: int, kind: str = "") -> None:
        """Destruye una VM."""
        cmd_id = self._enqueue_command("delete", {"vmid": vmid})
        await self._wait_ack(cmd_id)

    async def ensure_gone(self, vmid: int, kind: str = "") -> None:
        """Garantiza que la VM no existe.

        El inventario del heartbeat no es una precondición fiable: el
        servidor filtra VMIDs que ya no tienen resource activo y un
        heartbeat puede llegar entre el alta y la baja de ese resource.
        Si hubo al menos un heartbeat, enviar siempre el delete: el agente
        lo ejecuta de forma idempotente y así no quedan VMs huérfanas.
        """
        if not self._get_last_heartbeat():
            return

        cmd_id = self._enqueue_command("delete", {"vmid": vmid})
        await self._wait_ack(cmd_id)

    # ─── GPU ──────────────────────────────────────────────────────────────

    async def free_gpus(self) -> list[dict]:
        """GPUs libres desde el último heartbeat."""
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
        """Reserva una GPU vía el agente."""
        cmd_id = self._enqueue_command("claim_gpu", {"prefer_model": prefer_model})
        result = await self._wait_ack(cmd_id)
        return result

    async def release_gpu(self, mapping_id: str) -> None:
        """Libera una GPU vía el agente."""
        cmd_id = self._enqueue_command("release_gpu", {"mapping_id": mapping_id})
        await self._wait_ack(cmd_id)

    # ─── Capacidad y salud ────────────────────────────────────────────────

    async def probe(self) -> dict:
        """Estado del nodo desde el heartbeat."""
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
        """Siguiente vmid libre (consulta exists_map + used del ledger)."""
        used = used or set()
        exists = await self.exists_map()
        for i in range(base, base + limit):
            if str(i) not in used and str(i) not in exists:
                return i
        raise DriverError(500, "no hay vmid libre en el rango")

    # ─── Operaciones opcionales (no-op o via comando) ─────────────────────

    async def inject_ssh(self, vmid: int, keys: str) -> dict:
        """Actualiza las claves SSH autorizadas vía el agente."""
        key_list = [k.strip() for k in (keys or "").splitlines() if k.strip()]
        cmd_id = self._enqueue_command("update_ssh_keys", {"vmid": vmid, "ssh_keys": key_list})
        return await self._wait_ack(cmd_id)

    async def exec_command(self, vmid: int, cmd: str) -> dict:
        """Ejecutar comando en la VM (si el agente lo soporta)."""
        cmd_id = self._enqueue_command("exec", {"vmid": vmid, "cmd": cmd})
        result = await self._wait_ack(cmd_id)
        return result

    # ─── Operaciones de host: el agente NO tiene worker PVE ───────────────
    # El user-data cloud-init lo aplica el agente en create() (ISO propia);
    # los tmpfs de LXC y la salud eléctrica del host no aplican a este backend.

    async def write_cloudinit_snippet(self, vmid: int, content: str) -> str:
        raise DriverError(501, "write_cloudinit_snippet: el driver agent aplica user-data en create(); el snippet es mecanismo del worker PVE")

    async def inject_tmpfs_service(self, vmid: int) -> dict:
        return {"ok": True, "skipped": True}

    async def gpu_health(self) -> dict:
        # Fail-open: el hardware del agente se anuncia por heartbeat; la salud
        # eléctrica por sysfs no existe acá.
        return {}

    async def export_vm(self, vmid: int, kind: str = "", dest_path: Optional[str] = None) -> dict:
        """Solicita al agente exportar el disco qcow2 de la VM (tested exit capability)."""
        cmd_id = self._enqueue_command("export_vm", {"vmid": vmid, "dest_path": dest_path or ""})
        return await self._wait_ack(cmd_id, timeout=180)
