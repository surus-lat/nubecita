"""Driver Incus 7.0 LTS (Apache-2.0, sin CLA) para nubecita.

Implementa NodeDriver contra la REST API de Incus (`/1.0/...`):
  - Soporta VMs (`type=virtual-machine`) y contenedores OCI/sistema (`type=container`).
  - Multi-tenancy por `project` (`?project=<name>`, configurable en `caps_json.project`).
  - MTLS opcional (cert/key) o socket Unix (`unix:///var/lib/incus/unix.socket`).
  - Export de instancia (`export_vm`) via `/1.0/instances/{name}/backups` (principio SCS
    tested exit capability).
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
from typing import Any, Optional

import httpx

from .base import Capabilities, DriverError


def _parse_token_ref(token_ref: str) -> dict:
    if not token_ref:
        return {}
    if token_ref.strip().startswith("{"):
        try:
            v = json.loads(token_ref)
            return v if isinstance(v, dict) else {}
        except ValueError:
            return {}
    return {"token": token_ref.strip()}


def _parse_caps(node_row: dict) -> dict:
    raw = node_row.get("capabilities_json") or node_row.get("caps_json") or "{}"
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else {}
    except (ValueError, TypeError):
        return {}


class IncusDriver:
    """Driver para nodos Incus (Perfil 1: 1-5 nodos, Apache-2.0)."""

    IMPLEMENTED = True
    kind = "incus"

    def __init__(self, node_row: dict, transport: Any = None):
        self._row = dict(node_row)
        self._node_id = self._row.get("id", "incus-1")
        self._endpoint = (self._row.get("endpoint") or "https://127.0.0.1:8443").rstrip("/")
        caps = _parse_caps(self._row)
        tref = _parse_token_ref(self._row.get("token_ref") or "")
        self._project = (
            caps.get("project")
            or tref.get("project")
            or os.environ.get("NUBECITA_INCUS_PROJECT", "default")
        )
        self._cert = tref.get("cert") or os.environ.get("INCUS_CLIENT_CERT")
        self._key = tref.get("key") or os.environ.get("INCUS_CLIENT_KEY")
        self._verify = bool(tref.get("verify_tls", os.environ.get("INCUS_TLS_VERIFY", "0") == "1"))
        self._bearer = tref.get("token") or ""
        self._transport = transport
        self._gpu_lock = asyncio.Lock()
        self._gpu_claims: dict[str, str] = {}  # mapping_id -> node/instance ref

    @property
    def node_id(self) -> str:
        return self._node_id

    @property
    def node_name(self) -> str:
        return self._row.get("node_name") or self._node_id

    @property
    def project(self) -> str:
        return self._project

    @property
    def capabilities(self) -> Capabilities:
        caps = _parse_caps(self._row)
        return Capabilities(
            kinds=frozenset({"vm", "container"}),
            gpu_vendor=caps.get("gpu_vendor", ""),
            gpu_count=int(self._row.get("gpus") or caps.get("gpu_count") or 0),
            os="linux",
            arch=caps.get("arch", "x86_64"),
            interruptible=False,
            network_reach="direct",
        )

    def _client(self, timeout: float = 30.0) -> httpx.AsyncClient:
        headers = {}
        if self._bearer:
            headers["Authorization"] = f"Bearer {self._bearer}"
        kwargs: dict[str, Any] = {
            "timeout": timeout,
            "headers": headers,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
            kwargs["base_url"] = "http://incus.local" if self._endpoint.startswith("unix://") else self._endpoint
            return httpx.AsyncClient(**kwargs)

        if self._endpoint.startswith("unix://"):
            uds_path = self._endpoint[len("unix://"):]
            kwargs["transport"] = httpx.AsyncHTTPTransport(uds=uds_path)
            kwargs["base_url"] = "http://localhost"
        else:
            kwargs["base_url"] = self._endpoint
            kwargs["verify"] = self._verify
            if self._cert and self._key:
                kwargs["cert"] = (self._cert, self._key)
        return httpx.AsyncClient(**kwargs)

    def _with_project(self, path: str) -> str:
        if path.startswith("/1.0/resources") or path.startswith("/1.0/operations"):
            return path
        sep = "&" if "?" in path else "?"
        return f"{path}{sep}project={self._project}"

    async def _req(self, method: str, path: str, json_body: Optional[dict] = None,
                   wait_op: bool = True, timeout: float = 60.0) -> dict:
        url = self._with_project(path)
        try:
            async with self._client(timeout=timeout) as cli:
                resp = await cli.request(method, url, json=json_body)
                if resp.status_code >= 400:
                    raise DriverError(
                        502 if resp.status_code >= 500 else resp.status_code,
                        f"Incus {method} {path} -> {resp.status_code}: {resp.text[:250]}",
                    )
                data = resp.json() if resp.content else {}
                if wait_op and data.get("type") == "async" and data.get("operation"):
                    op_id = data["operation"].rstrip("/").split("/")[-1]
                    wresp = await cli.get(f"/1.0/operations/{op_id}/wait?timeout={int(timeout)}")
                    if wresp.status_code >= 400:
                        raise DriverError(502, f"Incus op wait {op_id} -> {wresp.status_code}")
                    wdata = wresp.json()
                    meta = wdata.get("metadata") or {}
                    if meta.get("status_code", 200) >= 400 or meta.get("err"):
                        raise DriverError(502, f"Incus op {op_id} falló: {meta.get('err') or meta.get('status')}")
                    return meta
                return data.get("metadata") if "metadata" in data else data
        except httpx.HTTPError as e:
            raise DriverError(502, f"Error HTTP contra Incus ({self._endpoint}): {e}")

    @staticmethod
    def _inst_name(vmid: int) -> str:
        return f"nb-{vmid}"

    @staticmethod
    def _vmid_from_name(name: str) -> Optional[int]:
        if name.startswith("nb-") and name[3:].isdigit():
            return int(name[3:])
        if name.isdigit():
            return int(name)
        return None

    async def _resolve_instance_name(self, vmid: int) -> str:
        candidate = self._inst_name(vmid)
        try:
            await self._req("GET", f"/1.0/instances/{candidate}", wait_op=False)
            return candidate
        except DriverError:
            # Fallback por si la instancia se llamó solo con el número
            return str(vmid)

    async def create_vm(self, spec: dict) -> dict:
        vmid = int(spec["vmid"])
        name = self._inst_name(vmid)
        inst_type = "container" if spec.get("kind") in ("lxc", "container") else "virtual-machine"
        cpu = int(spec.get("cpu", 1))
        ram_mb = int(spec.get("ram_mb", 1024))
        disk_gb = int(spec.get("disk_gb", 10))
        image = spec.get("image") or spec.get("template") or "ubuntu/24.04/cloud"
        if not image or image.isdigit():
            image = "ubuntu/24.04/cloud"

        ssh_keys = spec.get("ssh_keys") or []
        if isinstance(ssh_keys, str):
            ssh_keys = [k.strip() for k in ssh_keys.splitlines() if k.strip()]

        config: dict[str, Any] = {
            "limits.cpu": str(cpu),
            "limits.memory": f"{ram_mb}MiB",
            "user.nubecita_vmid": str(vmid),
            "user.nubecita_name": str(spec.get("name") or name),
        }
        if ssh_keys:
            keys_yaml = "\n".join(f"  - {k}" for k in ssh_keys)
            config["cloud-init.user-data"] = f"#cloud-config\nssh_authorized_keys:\n{keys_yaml}\n"

        devices: dict[str, Any] = {
            "root": {
                "type": "disk",
                "path": "/",
                "pool": spec.get("storage") or "default",
                "size": f"{disk_gb}GiB",
            }
        }
        if spec.get("gpu") and spec.get("mapping_id"):
            devices["gpu0"] = {
                "type": "gpu",
                "pci": str(spec["mapping_id"]),
            }

        source: dict[str, Any]
        if ":" in image and not image.startswith("ubuntu/"):
            # OCI image reference (e.g. docker.io/library/nginx:alpine)
            source = {"type": "image", "protocol": "oci", "server": "https://docker.io", "alias": image}
            if inst_type == "virtual-machine":
                source = {"type": "image", "protocol": "simplestreams", "server": "https://images.linuxcontainers.org", "alias": "ubuntu/24.04/cloud"}
        else:
            source = {
                "type": "image",
                "protocol": "simplestreams",
                "server": "https://images.linuxcontainers.org",
                "alias": image,
            }

        payload = {
            "name": name,
            "type": inst_type,
            "config": config,
            "devices": devices,
            "source": source,
            "start": True,
        }
        await self._req("POST", "/1.0/instances", json_body=payload, wait_op=True, timeout=180.0)
        return {"vmid": vmid, "status": "running", "ssh_url": None, "instance": name, "project": self._project}

    async def _state_action(self, vmid: int, action: str) -> dict:
        name = await self._resolve_instance_name(vmid)
        await self._req(
            "PUT",
            f"/1.0/instances/{name}/state",
            json_body={"action": action, "timeout": 30, "force": action == "stop"},
            wait_op=True,
        )
        mapping = {"start": "running", "stop": "stopped", "restart": "running"}
        return {"vmid": vmid, "status": mapping.get(action, "unknown")}

    async def start(self, vmid: int, kind: str = "") -> dict:
        return await self._state_action(vmid, "start")

    async def stop(self, vmid: int, kind: str = "") -> dict:
        return await self._state_action(vmid, "stop")

    async def restart(self, vmid: int, kind: str = "") -> dict:
        return await self._state_action(vmid, "restart")

    async def status(self, vmid: int, kind: str = "") -> dict:
        name = self._inst_name(vmid)
        try:
            meta = await self._req("GET", f"/1.0/instances/{name}/state", wait_op=False)
        except DriverError as e:
            if e.status_code == 404:
                return {"status": "absent"}
            raise
        raw = str(meta.get("status", "")).lower()
        norm = "running" if raw == "running" else ("stopped" if raw in ("stopped", "frozen") else raw or "unknown")
        return {"status": norm, "raw": meta}

    async def destroy(self, vmid: int, kind: str = "") -> None:
        name = self._inst_name(vmid)
        try:
            st = await self.status(vmid, kind)
        except DriverError:
            return
        if st.get("status") == "absent":
            return
        if st.get("status") == "running":
            try:
                await self._req("PUT", f"/1.0/instances/{name}/state",
                                json_body={"action": "stop", "timeout": 15, "force": True}, wait_op=True)
            except DriverError:
                pass
        try:
            await self._req("DELETE", f"/1.0/instances/{name}", wait_op=True)
        except DriverError as e:
            if e.status_code != 404:
                raise

    async def ensure_gone(self, vmid: int, kind: str = "") -> None:
        await self.destroy(vmid, kind)
        st = await self.status(vmid, kind)
        if st.get("status") != "absent":
            raise DriverError(502, f"Incus instancia nb-{vmid} sigue presente tras destroy")

    async def exists_map(self, strict: bool = False) -> dict[str, str]:
        try:
            items = await self._req("GET", "/1.0/instances?recursion=1", wait_op=False)
        except DriverError:
            if strict:
                raise
            return {}
        out: dict[str, str] = {}
        for inst in (items or []):
            vmid = self._vmid_from_name(str(inst.get("name", "")))
            if vmid is None:
                continue
            itype = "lxc" if inst.get("type") == "container" else "qemu"
            out[str(vmid)] = itype
        return out

    async def detect_kind(self, vmid: int, fallback: str = "") -> str:
        emap = await self.exists_map(strict=False)
        return emap.get(str(vmid), fallback or "ninguno")

    async def next_free_id(self, kind: str = "lxc", base: int = 6100,
                           limit: int = 200, used: Optional[set] = None) -> int:
        used_set = set(str(u) for u in (used or set()))
        emap = await self.exists_map(strict=False)
        used_set.update(emap.keys())
        for cand in range(base, base + limit):
            if str(cand) not in used_set:
                return cand
        raise DriverError(409, f"sin vmids libres en Incus rango {base}..{base + limit - 1}")

    async def free_gpus(self) -> list[dict]:
        try:
            res = await self._req("GET", "/1.0/resources", wait_op=False)
        except DriverError:
            return []
        cards = ((res or {}).get("gpu") or {}).get("cards") or []
        out = []
        for idx, card in enumerate(cards):
            addr = card.get("pci_address") or f"gpu-{idx}"
            if addr in self._gpu_claims:
                continue
            model = card.get("product") or (card.get("nvidia") or {}).get("model") or "GPU"
            out.append({
                "addr": addr,
                "model": model,
                "vendor": card.get("vendor") or "",
                "in_use_by": None,
            })
        return out

    async def claim_gpu(self, prefer_model: str = "") -> dict:
        async with self._gpu_lock:
            gpus = await self.free_gpus()
            if not gpus:
                raise DriverError(409, f"sin GPUs libres en nodo Incus {self._node_id}")
            chosen = None
            if prefer_model:
                for g in gpus:
                    if prefer_model.lower() in (g.get("model") or "").lower():
                        chosen = g
                        break
            chosen = chosen or gpus[0]
            mid = chosen["addr"]
            self._gpu_claims[mid] = self._node_id
            return {"gpu": chosen, "mapping_id": mid}

    async def release_gpu(self, mapping_id: str) -> None:
        async with self._gpu_lock:
            self._gpu_claims.pop(mapping_id, None)

    async def probe(self) -> dict:
        res = await self._req("GET", "/1.0/resources", wait_op=False)
        mem = (res or {}).get("memory") or {}
        cpu = (res or {}).get("cpu") or {}
        return {
            "node": self._node_id,
            "backend": "incus",
            "project": self._project,
            "mem_used": int(mem.get("used") or 0),
            "mem_total": int(mem.get("total") or 0),
            "cpus_total": int(cpu.get("total") or 0),
            "cpu_load_1min": 0.0,
        }

    async def system_info(self) -> dict:
        return await self.probe()

    async def inject_ssh(self, vmid: int, keys: str) -> dict:
        clean_keys = "\n".join(k.strip() for k in (keys or "").splitlines() if k.strip())
        if not clean_keys:
            return {"ok": True, "injected": 0}
        cmd = (
            "mkdir -p /root/.ssh && chmod 700 /root/.ssh && "
            f"printf '%s\\n' {json.dumps(clean_keys)} > /root/.ssh/authorized_keys && "
            "chmod 600 /root/.ssh/authorized_keys"
        )
        return await self.exec_command(vmid, cmd)

    # ─── Operaciones de host: Incus no tiene worker PVE ─────────────────
    # Incus aplica cloud-init vía su propia config de instancia; los tmpfs de
    # LXC PVE y el sysfs de GPUs del host no aplican a este backend.

    async def write_cloudinit_snippet(self, vmid: int, content: str) -> str:
        raise DriverError(501, "write_cloudinit_snippet: incus aplica user-data en la config de la instancia; el snippet es mecanismo del worker PVE")

    async def inject_tmpfs_service(self, vmid: int) -> dict:
        return {"ok": True, "skipped": True}

    async def gpu_health(self) -> dict:
        return {}

    async def exec_command(self, vmid: int, cmd: str) -> dict:
        name = self._inst_name(vmid)
        meta = await self._req(
            "POST",
            f"/1.0/instances/{name}/exec",
            json_body={
                "command": ["sh", "-c", cmd],
                "wait-for-websocket": False,
                "interactive": False,
                "record-output": True,
            },
            wait_op=True,
        )
        rc = int((meta.get("metadata") or meta).get("return", 0))
        return {"stdout": "", "stderr": "", "exit_code": rc}

    async def export_vm(self, vmid: int, kind: str = "", dest_path: Optional[str] = None) -> dict:
        """Exporta la instancia como backup tar.gz descargable (principio SCS tested exit capability)."""
        name = self._inst_name(vmid)
        backup_name = f"export-{vmid}"
        await self._req(
            "POST",
            f"/1.0/instances/{name}/backups",
            json_body={"name": backup_name, "instance_only": True, "optimized_storage": False},
            wait_op=True,
            timeout=180.0,
        )
        url = self._with_project(f"/1.0/instances/{name}/backups/{backup_name}/export")
        out_path = dest_path or os.path.join(tempfile.gettempdir(), f"nubecita-vm-{vmid}.tar.gz")
        try:
            async with self._client(timeout=180.0) as cli:
                resp = await cli.get(url)
                if resp.status_code >= 400:
                    raise DriverError(502, f"Incus backup export falló: {resp.status_code}")
                with open(out_path, "wb") as f:
                    f.write(resp.content)
        finally:
            try:
                await self._req("DELETE", f"/1.0/instances/{name}/backups/{backup_name}", wait_op=True)
            except DriverError:
                pass
        return {
            "vmid": vmid,
            "format": "incus-backup-tar.gz",
            "path": out_path,
            "size_bytes": os.path.getsize(out_path),
        }

    # Métodos W2.5 adicionales
    async def create_lxc(self, data: dict) -> dict:
        spec = dict(data)
        spec["kind"] = "container"
        return await self.create_vm(spec)

    async def create_qemu_gpu(self, vmid: int, name: str, cpu: int, ram_mb: int,
                              disk_gb: int, mapping_id: str, ssh_keys: list,
                              ip: str, gw: str, bridge: str,
                              template_vmid: int, storage: str) -> str:
        res = await self.create_vm({
            "vmid": vmid, "name": name, "cpu": cpu, "ram_mb": ram_mb, "disk_gb": disk_gb,
            "gpu": True, "mapping_id": mapping_id, "ssh_keys": ssh_keys,
            "ip": ip, "gw": gw, "bridge": bridge, "storage": storage, "kind": "qemu",
        })
        return res.get("status", "running")

    async def wait_task(self, upid: str, timeout: int = 180) -> dict:
        return await self._req("GET", f"/1.0/operations/{upid}/wait?timeout={timeout}", wait_op=False)

    async def get_config(self, vmid: int, kind: str = "qemu") -> dict:
        name = self._inst_name(vmid)
        return await self._req("GET", f"/1.0/instances/{name}", wait_op=False)

    async def configure(self, vmid: int, kind: str, data: dict) -> dict:
        name = self._inst_name(vmid)
        return await self._req("PATCH", f"/1.0/instances/{name}", json_body=data, wait_op=True)

    async def resize_disk(self, vmid: int, disk: str, size_gb: int) -> dict:
        name = self._inst_name(vmid)
        return await self._req(
            "PATCH",
            f"/1.0/instances/{name}",
            json_body={"devices": {"root": {"type": "disk", "path": "/", "size": f"{size_gb}GiB"}}},
            wait_op=True,
        )

    async def get_agent_interfaces(self, vmid: int) -> list:
        st = await self.status(vmid)
        net = (st.get("raw") or {}).get("network") or {}
        return [{"name": k, **v} for k, v in net.items()]
