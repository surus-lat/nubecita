"""ProxmoxDriver: NodeDriver para Proxmox VE — encapsula TODAS las llamadas a
la API de PVE (pve_get/pve_post/pve_delete/pve_put/pve_get_sync de app.py).

W4.3 B1 multinodo: token por token_ref (env restringido a PVE_TOKEN__*/
HARVESTER_TOKEN__* o HARVESTER_TOKEN_VAL); pve_node por fila (default
'proxmox'); sin token_ref solo pve-1 usa los globales por compat."""
from __future__ import annotations

import asyncio
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

import httpx
from urllib.parse import urlencode

from .base import DriverError


# Defaults de migración: fallback si la fila `nodes` no tiene endpoint/token
_PVE_HOST = os.environ.get("PVE_HOST", "https://pve.example:8006")
_PVE_NODE = "proxmox"
_PVE_USER = "root@pam"
_PVE_TOKEN = "cloud-api"
_PVE_TOKEN_VAL = os.environ.get("PVE_TOKEN_VAL", "")

GPU_VENDOR = "0x10de"  # NVIDIA
GPU_MAP_PREFIX = "cloud-gpu"

# W4.3 B1: patrón permitido para token_ref (evita exfiltración de secretos arbitrarios)
_TOKEN_REF_PATTERN = re.compile(r"^(PVE_TOKEN__|HARVESTER_TOKEN__)[A-Za-z0-9_]+$")
_TOKEN_REF_LEGACY = "HARVESTER_TOKEN_VAL"


def _resolve_token(node_row: dict) -> str:
    """Token listo para Authorization. token_ref => debe matchear el patrón o
    ser legacy, y el env debe existir (si no, falla claro, sin caer al global).
    Sin token_ref: globales solo para pve-1 (compat)."""
    token_ref = node_row.get("token_ref", "").strip()
    node_id = node_row.get("id", "pve-1")

    if token_ref:
        if token_ref != _TOKEN_REF_LEGACY and not _TOKEN_REF_PATTERN.match(token_ref):
            raise DriverError(400, f"token_ref '{token_ref}' no permitido; "
                                   f"debe coincidir con PVE_TOKEN__* o HARVESTER_TOKEN__* "
                                   f"(evita exfiltración de secretos)")

        val = os.environ.get(token_ref, "")
        if not val:
            raise DriverError(503, f"nodo {node_id}: variable {token_ref} no definida o vacía")

        return val

    if node_id == "pve-1":
        return _PVE_TOKEN_VAL

    raise DriverError(503, f"nodo {node_id}: falta token_ref (no hay default para nodos != pve-1)")


def _build_auth_header(token_val: str) -> str:
    """Formato completo (user@realm!tokenid=uuid) va directo; sin '!'/'=' se
    asume legacy (solo uuid) y se construye con los globales."""
    if "!" in token_val and "=" in token_val:
        return f"PVEAPIToken={token_val}"

    return f"PVEAPIToken={_PVE_USER}!{_PVE_TOKEN}={token_val}"


def _exec_form_body(command) -> str:
    # Bug real 18/12: httpx 0.28 + AsyncClient solo acepta data=dict o
    # content=str/bytes; data=[lista de tuplas] revienta con "Attempted to
    # send an sync request with an AsyncClient instance." — el form de
    # agent/exec se arma urlencodeado a mano y va vía content=.
    return urlencode([("command", str(c)) for c in command])


def _pve_http_status(status_code: int, text: str) -> int:
    # PVE reporta 500 (no 404) cuando el config de la VM no existe; sin
    # normalizar, "no existe" era indistinguible de un error transitorio.
    if status_code == 500 and "does not exist" in text:
        return 404
    return status_code


class ProxmoxDriver:
    kind = "pve"
    IMPLEMENTED = True

    def __init__(self, node_row: dict):
        self._node_row = node_row
        self._node_id = node_row.get("id", "pve-1")
        self._base_url = (node_row.get("endpoint") or "").rstrip("/") or _PVE_HOST
        self._node_name = node_row.get("pve_node") or _PVE_NODE
        self._token_val = _resolve_token(node_row)

    @property
    def node_id(self) -> str:
        return self._node_id

    @property
    def node_name(self) -> str:
        return self._node_name

    @property
    def base_url(self) -> str:
        return self._base_url

    def _headers(self) -> dict:
        return {"Authorization": _build_auth_header(self._token_val)}

    # F-060 (caos 23/12): errores de CONEXIÓN a PVE se propagaban sin catchear
    # → 500 crudo. Ahora: GET/DELETE/PUT reintentan con backoff; POST solo
    # reintenta si la conexión NUNCA se estableció (sin riesgo de duplicar el
    # side-effect). Transporte tras agotar reintentos → 502/503, nunca 500.
    _F060_RETRYABLE_POST = (httpx.ConnectError, httpx.ConnectTimeout)

    async def _request(self, method: str, path: str, *,
                       data: dict | None = None, timeout: int = 120) -> dict:
        url = f"{self._base_url}/api2/json{path}"
        attempts = 3
        last: Exception | None = None
        r = None
        for i in range(attempts):
            try:
                async with httpx.AsyncClient(verify=False, timeout=timeout) as c:
                    r = await getattr(c, method)(
                        url, headers=self._headers(),
                        **({"data": data} if data is not None else {}))
                break
            except httpx.RequestError as e:
                last = e
                retryable = method != "post" or isinstance(e, self._F060_RETRYABLE_POST)
                if not retryable or i == attempts - 1:
                    break
                await asyncio.sleep(0.5 * (i + 1))
        if last is not None:
            raise DriverError(
                502,
                f"PVE conexión: error de transporte ({type(last).__name__}): {last}",
                http_status=503)
        if r.status_code >= 400:
            raise DriverError(502, f"PVE error {r.status_code}: {r.text[:200]}",
                             http_status=_pve_http_status(r.status_code, r.text))
        return r.json()

    async def _get(self, path: str) -> dict:
        return await self._request("get", path, timeout=30)

    async def _post(self, path: str, data: dict) -> dict:
        return await self._request("post", path, data=data)

    async def _delete(self, path: str) -> dict:
        return await self._request("delete", path)

    async def _put(self, path: str, data: dict) -> dict:
        return await self._request("put", path, data=data)

    def _get_sync(self, path: str) -> dict:
        # GET síncrono (para probe/system_info, que son sync)
        url = f"{self._base_url}/api2/json{path}"
        req = urllib.request.Request(url, headers=self._headers())
        try:
            ctx = ssl._create_unverified_context()
            with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raise DriverError(502, f"PVE {e.code}")

    async def exists_map(self, strict: bool = False) -> dict[str, str]:
        out = {}
        try:
            res = await self._get("/cluster/resources")
        except DriverError:
            if strict:
                raise
            return out
        data = res.get("data") if isinstance(res, dict) else None
        if strict and not isinstance(data, list):
            raise DriverError(502, "PVE /cluster/resources sin lista de data")
        items = data if isinstance(data, list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            t = item.get("type")
            if t in ("lxc", "qemu") and item.get("vmid") is not None:
                out[str(item["vmid"])] = t
        return out

    async def detect_kind(self, vmid: int, fallback: str = "") -> str:
        kind = (await self.exists_map()).get(str(vmid))
        return kind or "ninguno"

    async def status(self, vmid: int, kind: str = "") -> dict:
        if not kind:
            kind = await self.detect_kind(vmid, "lxc")
            if kind == "ninguno":
                return {"status": "absent"}
        try:
            st = await self._get(f"/nodes/{self._node_name}/{kind}/{vmid}/status/current")
            return st.get("data", {}) or {}
        except DriverError as e:
            # "absent" SOLO si PVE respondió 404. Los errores transitorios se
            # propagan: antes TODOS viraban a "absent" y un 5xx momentáneo
            # mataba builders sanos durante el horneado (caso real 18/12).
            if e.http_status == 404:
                return {"status": "absent"}
            raise

    async def next_free_id(self, kind: str = "lxc", base: int = 6100,
                           limit: int = 200, used: set = None) -> int:
        used = used or set()
        for i in range(base, base + limit):
            if str(i) in used:
                continue
            try:
                await self._get(f"/nodes/{self._node_name}/{kind}/{i}/config")
                continue  # existe
            except DriverError:
                pass
            # si es QEMU, también verificar que no hay LXC
            if kind == "qemu":
                try:
                    await self._get(f"/nodes/{self._node_name}/lxc/{i}/config")
                    continue
                except DriverError:
                    pass
            return i
        # F-067 (chaos 24/12): agotar el rango es TRANSITORIO bajo backlog del
        # worker serial — 429 reintentable, nunca 500 crudo (internal_error).
        raise DriverError(429, "no hay vmid libre en el rango 6100-6299 (backlog de provisioning)")

    async def make_template(self, vmid: int) -> dict:
        return await self._post(f"/nodes/{self._node_name}/qemu/{vmid}/template", {})

    async def guest_exec(self, vmid: int, command: list) -> dict:
        """Ejecuta un comando en el guest vía QEMU guest agent; devuelve
        {"pid": N} (el resultado se lee con guest_exec_status)."""
        url = (f"{self._base_url}/api2/json"
               f"/nodes/{self._node_name}/qemu/{vmid}/agent/exec")
        async with httpx.AsyncClient(verify=False, timeout=60) as c:
            r = await c.post(
                url,
                headers={**self._headers(),
                         "Content-Type": "application/x-www-form-urlencoded"},
                content=_exec_form_body(command))
        if r.status_code >= 400:
            raise DriverError(502, f"PVE guest-exec {vmid} error {r.status_code}: {r.text[:200]}")
        return {"pid": int((r.json().get("data") or {}).get("pid") or 0)}

    async def guest_exec_status(self, vmid: int, pid: int) -> dict:
        path = (f"/nodes/{self._node_name}/qemu/{vmid}/agent/exec-status"
                f"?pid={int(pid)}")
        res = await self._get(path)
        return res.get("data") or {}

    async def start(self, vmid: int, kind: str = "") -> dict:
        if not kind:
            kind = await self.detect_kind(vmid, "lxc")
            if kind == "ninguno":
                raise DriverError(404, f"VM {vmid} no existe en PVE")
        resp = await self._post(f"/nodes/{self._node_name}/{kind}/{vmid}/status/start", {})
        return {"vmid": vmid, "status": "starting",
                "upid": str((resp or {}).get("data") or "")}

    async def stop(self, vmid: int, kind: str = "") -> dict:
        if not kind:
            kind = await self.detect_kind(vmid, "lxc")
            if kind == "ninguno":
                raise DriverError(404, f"VM {vmid} no existe en PVE")
        await self._post(f"/nodes/{self._node_name}/{kind}/{vmid}/status/stop", {})
        return {"vmid": vmid, "status": "stopping"}

    async def wait_stopped(self, vmid: int, kind: str = "qemu",
                           timeout: int = 60) -> None:
        """stop() es fire-and-forget: acciones que exigen VM detenida (p.ej.
        convertir a plantilla) revientan con 500 si corren apenas después.
        Los errores de status son transitorios: se ignoran y se sigue esperando."""
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            try:
                st = await self.status(vmid, kind)
                if st.get("status") != "running":
                    return
            except DriverError:
                pass
            await asyncio.sleep(2)
        # Sin raise: si la VM sigue viva, make_template/llamador real
        # superficies el error con su propio mensaje de PVE.

    async def restart(self, vmid: int, kind: str = "") -> dict:
        await self.stop(vmid, kind)
        for _ in range(10):
            await asyncio.sleep(2)
            st = await self.status(vmid, kind)
            if st.get("status") == "stopped":
                break
        await self.start(vmid, kind)
        return {"vmid": vmid, "status": "restarting"}

    async def destroy(self, vmid: int, kind: str = "") -> None:
        if not kind:
            kind = await self.detect_kind(vmid, "lxc")
            if kind == "ninguno":
                return  # ya no existe
        try:
            await self._delete(f"/nodes/{self._node_name}/{kind}/{vmid}")
        except DriverError as e:
            if "does not exist" not in e.detail:
                raise

    async def _vm_exists(self, vmid: int) -> bool:
        return str(vmid) in await self.exists_map()

    def _missing(self, e: DriverError) -> bool:
        det = str(e.detail)
        return "does not exist" in det or "404" in det or "403" in det

    async def _gone(self, kind: str, vmid: int, retries: int = 14) -> bool:
        for _ in range(retries):
            if not await self._vm_exists(vmid):
                return True
            await asyncio.sleep(5)
        return False

    async def ensure_gone(self, vmid: int, kind: str = "") -> None:
        """Garantiza que la VM no existe (stop + delete + verify). El kind del
        ledger NO es de fiar: se detecta el kind real en PVE."""
        real = await self.detect_kind(vmid, kind or "lxc")
        if real == "ninguno":
            return
        kind = real
        try:
            await self._post(f"/nodes/{self._node_name}/{kind}/{vmid}/status/stop", {})
            stopped = False
            for _ in range(10):
                try:
                    st = await self._get(f"/nodes/{self._node_name}/{kind}/{vmid}/status/current")
                except DriverError as e:
                    if self._missing(e):
                        if not await self._vm_exists(vmid):
                            return
                        kind = (await self.exists_map()).get(str(vmid), kind)
                        stopped = True  # kind re-detectado: seguir al destroy
                        break
                    raise
                if (st.get("data") or {}).get("status") == "stopped":
                    stopped = True
                    break
                await asyncio.sleep(3)
            if not stopped and kind == "qemu":
                # F-049: el stop graceful puede tardar más que la espera (VMs
                # QEMU con docker adentro). Escalar a forceStop ANTES del
                # destroy: si la VM llega al delete todavía 'running', PVE
                # responde 400 y queda HUÉRFANA con el ledger ya cerrado.
                await self._post(f"/nodes/{self._node_name}/{kind}/{vmid}/status/stop",
                                 {"forceStop": 1})
                for _ in range(20):
                    try:
                        st = await self._get(f"/nodes/{self._node_name}/{kind}/{vmid}/status/current")
                    except DriverError as e:
                        if self._missing(e):
                            return
                        raise
                    if (st.get("data") or {}).get("status") == "stopped":
                        break
                    await asyncio.sleep(3)
        except DriverError as e:
            if self._missing(e):
                if not await self._vm_exists(vmid):
                    return
            elif "not running" not in str(e.detail).lower():
                raise
        for attempt in range(2):
            try:
                await self._delete(f"/nodes/{self._node_name}/{kind}/{vmid}")
                break
            except DriverError as e:
                if self._missing(e):
                    if not await self._vm_exists(vmid):
                        return
                    real2 = (await self.exists_map()).get(str(vmid))
                    if real2 and real2 != kind:
                        kind = real2
                        continue
                    raise
                if attempt == 0 and "running" in str(e.detail).lower():
                    await asyncio.sleep(3)
                    continue
                raise
        if not await self._gone(kind, vmid):
            raise DriverError(500, f"la VM {vmid} sigue existiendo en PVE tras el borrado")

    async def _all_qemu_configs(self) -> dict:
        """vmid -> config dict para todas las QEMU del cluster."""
        try:
            res = await self._get("/cluster/resources")
            data = res.get("data")
            vms = data if isinstance(data, list) else []
        except DriverError:
            return {}
        out = {}
        for v in vms:
            if not isinstance(v, dict) or v.get("type") != "qemu":
                continue
            try:
                c = await self._get(f"/nodes/{self._node_name}/qemu/{v['vmid']}/config")
                out[v["vmid"]] = c.get("data", {}) or {}
            except DriverError:
                pass
        return out

    async def _pci_mappings(self) -> dict:
        """mapping id -> {addr, node} para los mappings PCI cloud-gpu*."""
        try:
            res = await self._get("/cluster/mapping/pci")
        except DriverError:
            return {}
        out = {}
        for m in res.get("data", []):
            if not m.get("id", "").startswith(GPU_MAP_PREFIX):
                continue
            for entry in m.get("map", []):
                kv = dict(p.split("=", 1) for p in entry.split(",") if "=" in p)
                out[m["id"]] = {"addr": kv.get("path"), "node": kv.get("node")}
        return out

    def _gpu_model_label(self, device: str, device_name: str) -> str:
        name = (device_name or "").strip()
        m = re.search(r"\[([^\]]+)\]", name)
        if m:
            return m.group(1).strip()
        if name:
            return name
        return f"GPU {device}"

    async def gpu_inventory(self) -> list:
        """[{addr, name, model, in_use_by: vmid|mapping|None}] en vivo."""
        try:
            pci = await self._get(f"/nodes/{self._node_name}/hardware/pci")
            gpus = [d for d in pci.get("data", [])
                    if d.get("vendor") == GPU_VENDOR
                    and str(d.get("class", "")).startswith("0x03")]
        except DriverError:
            return []
        qemu = await self._all_qemu_configs()
        owner_by_addr, vm_by_mapping = {}, {}
        for vmid, cfg in qemu.items():
            for k, v in cfg.items():
                if not str(k).startswith("hostpci"):
                    continue
                s = str(v)
                if "mapping=" in s:
                    vm_by_mapping[s.split("mapping=")[1].split(",")[0]] = vmid
                else:
                    for p in s.split(","):
                        p = p.strip()
                        if p.count(":") == 2:
                            owner_by_addr[p] = vmid
        mappings = await self._pci_mappings()
        addr_by_mapping = {mid: info["addr"] for mid, info in mappings.items() if info.get("addr")}
        out = []
        for g in gpus:
            addr = g["id"]
            vm = owner_by_addr.get(addr)
            if vm is None:
                mid = next((m for m, a in addr_by_mapping.items() if a == addr), None)
                if mid is not None:
                    vm = vm_by_mapping.get(mid)
            out.append({
                "addr": addr, 
                "name": g.get("device_name", ""),
                "model": self._gpu_model_label(g.get("device", ""), g.get("device_name", "")),
                "device": g.get("device", ""),
                "subsystem_device": g.get("subsystem_device", ""),
                "iommu": g.get("iommugroup"), 
                "in_use_by": vm
            })
        return out

    async def free_gpus(self) -> list[dict]:
        inv = await self.gpu_inventory()
        return [g for g in inv if g["in_use_by"] is None]

    def _gpu_pick_order(self, free: list, prefer_model: str) -> list:
        if not prefer_model:
            return free
        want = [g for g in free if g.get("model") == prefer_model]
        rest = [g for g in free if g.get("model") != prefer_model]
        return want + rest

    async def claim_gpu(self, prefer_model: str = "", avoid_addrs: set | None = None) -> dict:
        """Reserva una GPU libre: crea el mapping PCI y devuelve {gpu, mapping_id}.

        avoid_addrs: BDFs a excluir además de NUBECITA_GPU_AVOID (claims
        multi-GPU secuenciales dentro de una mismarequest no re-eligen la misma)."""
        inv = await self.gpu_inventory()
        # NUBECITA_GPU_AVOID="bdf1,bdf2": BDFs a evitar al reclamar (default
        # vacío => sin filtrado).
        avoid = {a.strip() for a in os.environ.get("NUBECITA_GPU_AVOID", "").split(",") if a.strip()}
        if avoid_addrs:
            avoid |= {str(a) for a in avoid_addrs}
        free = self._gpu_pick_order([g for g in inv if g["in_use_by"] is None and g["addr"] not in avoid], prefer_model)
        if not free:
            raise DriverError(409, "no hay GPUs disponibles en el cluster")
        for g in free:
            map_id = f"{GPU_MAP_PREFIX}-{g['addr'].replace(':', '-').replace('.', '-')}"
            device = (g.get("device") or "").removeprefix("0x")
            subsys = (g.get("subsystem_device") or "").removeprefix("0x")
            vendor = GPU_VENDOR.removeprefix("0x")
            entry = (f"node={self._node_name},path={g['addr']},id={vendor}:{device},"
                     f"subsystem-id={vendor}:{subsys},iommugroup={g['iommu']}")
            try:
                await self._post("/cluster/mapping/pci", {"id": map_id, "map": entry})
            except DriverError as e:
                det = str(e.detail)
                if "already defined" in det:
                    maps = await self._pci_mappings()
                    info = maps.get(map_id, {})
                    referenced = False
                    for cfg in (await self._all_qemu_configs()).values():
                        for kk, vv in cfg.items():
                            if str(kk).startswith("hostpci") and f"mapping={map_id}" in str(vv):
                                referenced = True
                                break
                        if referenced:
                            break
                    if referenced:
                        continue
                    if info.get("addr") != g["addr"]:
                        await self._delete(f"/cluster/mapping/pci/{map_id}")
                        continue
                    return {"gpu": g, "mapping_id": map_id}
                continue
            maps = await self._pci_mappings()
            if maps.get(map_id, {}).get("addr") != g["addr"]:
                await self._delete(f"/cluster/mapping/pci/{map_id}")
                continue
            return {"gpu": g, "mapping_id": map_id}
        raise DriverError(409, "no hay GPUs disponibles en el cluster")

    async def set_qemu_config(self, vmid: int, options: dict) -> None:
        # F-063(b): re-anexión de hostpci al arrancar endpoints AI detenidos.
        # Vive acá por el ratchet W2.5: llamadas crudas a la API de nodos PVE
        # viven SOLO en drivers/.
        await self._put(f"/nodes/{self._node_name}/qemu/{vmid}/config", options)

    async def delete_pci_mapping(self, mapping_id: str) -> bool:
        """True si el mapping ya no existe (borrado o ausente)."""
        try:
            await self._delete(f"/cluster/mapping/pci/{mapping_id}")
        except DriverError:
            pass  # ya no existe
        try:
            return mapping_id not in await self._pci_mappings()
        except DriverError:
            return False

    async def release_gpu(self, mapping_id: str) -> None:
        """La VM pasa a BDF crudo y recién se borra el mapping: si se borra
        primero, las VMs con hostpci apuntando a él quedan con 'PCI device
        mapping not found' y no arrancan nunca."""
        # Regla dura: el mapping SOLO se borra si TODAS las VMs que lo
        # referencian fueron reescritas al BDF crudo con éxito; si una
        # reescritura falla, el mapping SE CONSERVA para que la VM siga
        # booteando (bug real 2026-12-18: VM 6101 quedó irrecuperable).
        rewrite_ok = True
        try:
            addr = (await self._pci_mappings()).get(mapping_id, {}).get("addr")
            if addr:
                for vmid, cfg in (await self._all_qemu_configs()).items():
                    for k, v in cfg.items():
                        if str(k).startswith("hostpci") and f"mapping={mapping_id}" in str(v):
                            raw = str(v).replace(f"mapping={mapping_id}", addr)
                            try:
                                await self._put(
                                    f"/nodes/{self._node_name}/qemu/{vmid}/config",
                                    {k: raw},
                                )
                            except DriverError:
                                rewrite_ok = False  # el mapping DEBE quedar vivo
                            break
        except Exception:
            rewrite_ok = False  # sin certeza: conservador, no borrar el mapping
        if rewrite_ok:
            try:
                await self._delete(f"/cluster/mapping/pci/{mapping_id}")
            except DriverError:
                pass  # ya no existe

    async def probe(self) -> dict:
        st = self._get_sync(f"/nodes/{self._node_name}/status")
        d = st.get("data") or {}
        mem = d.get("memory") or {}
        # PVE devuelve cpu como FLOAT (uso actual) y loadavg como string
        cpu = d.get("cpu")
        try:
            load_1min = float(str(d.get("loadavg", "")).split()[0])
        except (ValueError, IndexError):
            load_1min = None
        return {
            "node": d.get("node") or d.get("nodename"),
            "mem_used": mem.get("used"),
            "mem_total": mem.get("total"),
            "cpu_used": cpu if isinstance(cpu, (int, float)) else None,
            "cpu_load_1min": load_1min,
        }

    async def wait_task(self, upid: str, timeout: int = 180) -> dict:
        t0 = time.time()
        last = {}
        while time.time() - t0 < timeout:
            up_enc = urllib.parse.quote(upid, safe=":")
            try:
                j = await self._get(f"/nodes/{self._node_name}/tasks/{up_enc}/status")
            except DriverError as e:
                last = {"note": f"task status no consultable: {e.detail}"}
                await asyncio.sleep(1)
                continue
            d = j.get("data") or {}
            if not isinstance(d, dict):
                break
            es = d.get("exitstatus")
            if es == "OK":
                return d
            if es:
                # exitstatus NO vacío = la tarea terminó con error: PVE reporta
                # el TEXTO del error acá. NO exigir endtime: PVE 8 no lo
                # retorna y cada tarea fallida gastaba el timeout entero.
                raise DriverError(502, f"tarea PVE falló: {es[:300]}")
            await asyncio.sleep(2)
        return last

    async def wait_config(self, vmid: int, expected: dict, timeout: int = 90) -> dict:
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                resp = await self._get(f"/nodes/{self._node_name}/qemu/{vmid}/config")
            except DriverError:
                await asyncio.sleep(2)
                continue
            cfg = resp.get("data") if isinstance(resp, dict) else None
            if not isinstance(cfg, dict):
                await asyncio.sleep(2)
                continue
            ok = True
            for k, v in expected.items():
                actual = str(cfg.get(k, ""))
                if str(v) not in actual:
                    ok = False
            if ok:
                return cfg
            await asyncio.sleep(2)
        raise DriverError(502, f"VM {vmid}: PVE no aplicó {expected} en {timeout}s")

    async def create_lxc(self, data: dict) -> dict:
        return await self._post(f"/nodes/{self._node_name}/lxc", data)

    async def clone_qemu(self, template_vmid: int, new_vmid: int, name: str,
                         linked: bool = False) -> dict:
        """linked=True: clone ENLAZADO (backing file sobre el template) —
        instantáneo y thin. Default False = full (histórico)."""
        return await self._post(f"/nodes/{self._node_name}/qemu/{template_vmid}/clone", {
            "newid": str(new_vmid), "full": "0" if linked else "1",
            "target": self._node_name,
            "name": re.sub(r"-+$", "", (name or "")[:15]) or f"vm{new_vmid}"
        })

    async def configure_qemu(self, vmid: int, data: dict) -> dict:
        return await self._post(f"/nodes/{self._node_name}/qemu/{vmid}/config", data)

    async def resize_disk(self, vmid: int, disk: str, size_gb: int) -> dict:
        return await self._put(f"/nodes/{self._node_name}/qemu/{vmid}/resize", {
            "size": f"{size_gb}G", "disk": disk
        })

    async def get_config(self, vmid: int, kind: str = "qemu") -> dict:
        resp = await self._get(f"/nodes/{self._node_name}/{kind}/{vmid}/config")
        return resp.get("data", {}) or {}

    async def get_agent_interfaces(self, vmid: int) -> list:
        try:
            netr = await self._get(f"/nodes/{self._node_name}/qemu/{vmid}/agent/network-get-interfaces")
            ifaces = netr.get("data") or []
            if isinstance(ifaces, dict):
                ifaces = ifaces.get("interfaces", [])
            return ifaces
        except DriverError:
            return []

    # Operaciones de host vía el worker cloud-inject (root en el nodo): la API
    # REST de PVE no puede escribir archivos dentro de un LXC, fijar user-data
    # cloud-init (F-048: 400 'Unknown option' en 'cloudinit') ni leer el sysfs
    # de GPUs. El token se lee del env en cada llamada; el ratchet
    # (scripts/ratchet_pve_calls.py) verifica que INJECT_HOST/INJECT_TOKEN no
    # aparezcan fuera de drivers/.

    @staticmethod
    def _worker_cfg() -> tuple:
        return (os.environ.get("INJECT_HOST", "http://inject.example:8090"),
                os.environ.get("INJECT_TOKEN", ""))

    async def _worker_post(self, path: str, payload: dict, timeout: int = 90,
                           attempts: int = 1, backoff: int = 0,
                           err_prefix: str = "worker") -> dict:
        """POST al worker del host. attempts>1 con backoff creciente: el worker
        puede estar reiniciando. Errores de red se reintentan; HTTP >=400
        fallan directo (no son transitorios)."""
        host, token = self._worker_cfg()
        if not token:
            raise DriverError(502, "INJECT_TOKEN sin configurar: no se puede hablar con el worker del host")
        last_err = None
        r = None
        for attempt in range(max(1, attempts)):
            try:
                async with httpx.AsyncClient(verify=False, timeout=timeout) as c:
                    r = await c.post(f"{host}{path}",
                                     headers={"Authorization": f"Bearer {token}"},
                                     json=payload)
                break
            except httpx.HTTPError as e:
                last_err = e
                if attempt < attempts - 1:
                    await asyncio.sleep(backoff * (attempt + 1))
        if r is None:
            raise DriverError(502, f"{err_prefix}: worker del host inalcanzable: {last_err}")
        if r.status_code >= 400:
            raise DriverError(502, f"{err_prefix} falló: {r.text[:200]}")
        try:
            j = r.json()
        except ValueError:
            return {}
        return j if isinstance(j, dict) else {}

    async def inject_ssh(self, vmid: int, keys: str) -> dict:
        """El worker REEMPLAZA authorized_keys: el llamador pasa la unión
        completa de claves. No-op sin keys o sin INJECT_TOKEN."""
        keys = (keys or "").strip()
        if not keys or not self._worker_cfg()[1]:
            return {"ok": True, "skipped": True}
        r = await self._worker_post("/inject", {"ct": str(vmid), "key": keys},
                                    timeout=90, attempts=4, backoff=5,
                                    err_prefix="inject SSH")
        return r or {"ok": True}

    async def write_cloudinit_snippet(self, vmid: int, content: str) -> str:
        """F-048: PVE 8.4 NO tiene la opción 'cloudinit' (400 'Unknown
        option'); el mecanismo es cicustom=user=<storage>:snippets/<archivo>."""
        r = await self._worker_post(
            "/snippet",
            {"name": f"nubecita-cd-{vmid}.yaml", "content": content},
            timeout=60, attempts=3, backoff=3, err_prefix="snippet cloud-init")
        volid = (r or {}).get("volid")
        if not volid:
            raise DriverError(502, "worker /snippet devolvió respuesta sin volid")
        return volid

    async def inject_tmpfs_service(self, vmid: int) -> dict:
        """systemd dimensiona /dev/shm, /run y /run/user/0 contra la RAM del
        HOST antes de que lxcfs sirva el valor del container; el service
        remonta a proporción de la RAM real del container en cada boot.
        Requiere el container corriendo (pct push). No-op sin INJECT_TOKEN."""
        if not self._worker_cfg()[1]:
            return {"ok": True, "skipped": True}
        r = await self._worker_post("/tmpfs", {"ct": str(vmid)}, timeout=90,
                                    err_prefix="inject tmpfs")
        return r or {"ok": True}

    async def gpu_health(self) -> dict:
        """Salud eléctrica de las GPUs del host vía el worker (/gpu_health).
        Fail-OPEN: si el worker no responde, ninguna GPU se marca muerta."""
        host, token = self._worker_cfg()
        if not token:
            return {}
        try:
            async with httpx.AsyncClient(verify=False, timeout=10) as c:
                r = await c.post(f"{host}/gpu_health",
                                 headers={"Authorization": f"Bearer {token}"})
            if r.status_code != 200:
                return {}
            j = r.json()
            return j if isinstance(j, dict) else {}
        except (httpx.HTTPError, ValueError):
            return {}

    async def exec_command(self, vmid: int, cmd: str) -> dict:
        raise DriverError(501, "exec_command no soportado en ProxmoxDriver")

    def system_info(self) -> dict:
        res = self._get_sync("/cluster/resources")
        data = res.get("data")
        items = data if isinstance(data, list) else []
        node = next((n for n in items if n.get("type") == "node"
                     and n.get("node") == self._node_name), None)
        if node:
            return {
                "status": node.get("status"),
                "cpu": node.get("cpu"),
                "memory_used": node.get("mem"),
                "memory_total": node.get("maxmem"),
                "disk_used": node.get("disk"),
                "disk_total": node.get("maxdisk"),
            }
        return {"error": f"nodo {self._node_name} no encontrado en cluster/resources"}

    async def configure(self, vmid: int, kind: str, data: dict) -> dict:
        return await self._post(f"/nodes/{self._node_name}/{kind}/{vmid}/config", data)

    async def export_vm(self, vmid: int, kind: str = "", dest_path: Optional[str] = None) -> dict:
        """Backup vzdump exportable de una VM/LXC (tested exit capability)."""
        k = kind or await self.detect_kind(vmid, "qemu")
        if k == "ninguno":
            raise DriverError(404, f"VM {vmid} no existe en PVE")
        storage = os.environ.get("PVE_BACKUP_STORAGE", "local")
        res = await self._post(f"/nodes/{self._node_name}/vzdump", {
            "vmid": str(vmid),
            "storage": storage,
            "mode": "snapshot",
            "compress": "zstd",
        })
        upid = res.get("data")
        if upid:
            await self.wait_task(upid, timeout=300)
        return {"vmid": vmid, "format": "vzdump-zst", "storage": storage, "upid": upid or ""}