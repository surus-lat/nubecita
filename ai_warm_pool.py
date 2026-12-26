"""Pool caliente (warm pool) de endpoints IA con GPU — vendor-neutral.

El cold provisioning de un endpoint IA GPU tarda ~6 min: ~3 min de init de
hardware VFIO/GPU en el host (firmware + arranque QEMU con la GPU pasada
través) + ~2 min de carga del modelo. Ninguno es código: son física e I/O.

Este módulo pre-provisiona VMs GPU desde plantillas horneadas (bake) con el
Engine YA cargado y deja una o más listas ("warm"). Cuando la consola crea un
endpoint, en vez de cold-provisionar se ADOPTA una VM warm: reasignar su fila
`resources` al cliente y apuntar el endpoint => < 60 s.

Diseño (limpio y vendor-neutral):
- Todo pasa por el driver del nodo (`_driver_for_node`): nada de primitivas
  PVE en este módulo. Funciona con cualquier driver que cumpla `NodeDriver`.
- Las VMs warm NO tienen fila `resources` mientras están warm: la GPU queda
  retenida por el mapping PCI (in_use_by) y el vmid por `exists_map` del
  driver; ningún reconciler toca VMs fuera del ledger, así que son seguras.
- La adopción crea la fila `resources` del cliente (billing/cuota/GPU
  arrancan ahí) y no toca el cold path: si no hay VM warm, `_create_impl`
  cae a `create_vm` como siempre.
- Feature flag: `NUBECITA_AI_WARM_POOL_SIZE` (default 0 = opt-in; >0 habilita).
  El SLA de provisioning <5min lo cumple el COLD path por sí solo (19/12); el
  pool es un acelerador opcional y consume una GPU en idle mientras lo usás.
- Re-warm diferido: la reposición corre en background cada
  `NUBECITA_AI_WARM_POOL_INTERVAL` segundos, nunca en el camino del deploy.

Sin gpuworks: el pool es agnóstico del proveedor y de la infra de GPU.
"""
import asyncio
import logging
import os
import re
import time
from typing import Any, Optional

import httpx

import ai_endpoints as ai_spec

_m: Any = None
log = logging.getLogger("nubecita.ai_warm_pool")

# Estados de una VM warm.
WARMING = "warming"   # se está provisionando
READY = "ready"       # engine healthy, lista para adoptar
ASSIGNED = "assigned" # adoptada por un endpoint (la fila resources ya es del cliente)
FAILED = "failed"     # provisioning/adopción falló (se re-limpia y reintenta)

# Imágenes con una warm-provisioning en vuelo (guard anti-doble-spawn, proceso único).
_warming_images: set = set()


# ─────────────────────────────── install / schema ───────────────────────────
def install(app_module: Any) -> None:
    """Engancha el módulo a la app y crea su esquema. Idempotente."""
    global _m
    _m = app_module
    _ensure_schema()
    log.info("ai_warm_pool instalado (pool_size=%d, enabled=%s)", pool_size(), enabled())


def _app() -> Any:
    if _m is None:
        raise RuntimeError("ai_warm_pool.no instalado (falta install())")
    return _m


def _aib() -> Any:
    """El backend de AI endpoints (colgado como atributo del módulo app)."""
    return _app().ai_endpoints_backend


def _ensure_schema() -> None:
    m = _app()
    with m.db() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS ai_warm_pool (
                vmid        INTEGER PRIMARY KEY,
                image_id    TEXT NOT NULL,
                node_id     TEXT NOT NULL DEFAULT '',
                ip          TEXT NOT NULL DEFAULT '',
                gpu_mapping TEXT NOT NULL DEFAULT '',
                status      TEXT NOT NULL DEFAULT 'warming',
                error       TEXT NOT NULL DEFAULT '',
                created_at  REAL NOT NULL DEFAULT 0,
                updated_at  REAL NOT NULL DEFAULT 0
            )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_warm_pool_lookup "
                  "ON ai_warm_pool(image_id, status)")


# ─────────────────────────────── config / flags ─────────────────────────────
def pool_size() -> int:
    """Cuántas VMs warm mantener por imagen horneada. 0 desactiva el pool."""
    try:
        return max(0, int(os.environ.get("NUBECITA_AI_WARM_POOL_SIZE", "0")))
    except ValueError:
        return 0


def enabled() -> bool:
    return pool_size() > 0


def _interval() -> float:
    try:
        return max(5.0, float(os.environ.get("NUBECITA_AI_WARM_POOL_INTERVAL", "30")))
    except ValueError:
        return 30.0


def _engine_timeout() -> float:
    """Cuánto esperar a que el Engine cargue el modelo al provisionar una warm."""
    try:
        return float(os.environ.get("NUBECITA_AI_WARM_ENGINE_TIMEOUT", "600"))
    except ValueError:
        return 600.0


def _retry_backoff() -> float:
    """Espera mínima entre reintentos de warm-provisioning de una imagen.

    Evita que un fallo persistente (p. ej. el cluster sin GPUs libres)
    reintente cada `NUBECITA_AI_WARM_POOL_INTERVAL` segundos arrastrando su
    stack de excepción. 0 desactiva el backoff.
    """
    try:
        return max(0.0, float(os.environ.get("NUBECITA_AI_WARM_POOL_RETRY_BACKOFF", "600")))
    except ValueError:
        return 600.0


def counts() -> dict:
    """Conteo por estado (para logs / consola)."""
    m = _app()
    with m.db() as c:
        rows = c.execute("SELECT status, COUNT(*) n FROM ai_warm_pool GROUP BY status").fetchall()
    return {r["status"]: r["n"] for r in rows}


# ─────────────────────────────── loop de mantenimiento ──────────────────────
async def manager_loop() -> None:
    """Loop en background: mantiene `pool_size` VMs warm por imagen horneada.

    No bloquea nunca el camino del deploy: la reposición es diferida.
    """
    await asyncio.sleep(5)  # dar tiempo a que la app termine de arrancar
    while True:
        try:
            await _maintain()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("warm pool: ciclo de mantenimiento falló")
        await asyncio.sleep(_interval())


async def _maintain() -> None:
    if not enabled():
        return
    m = _app()
    await _evict_dead()
    try:
        registry = _aib()._load_registry()
    except Exception as e:
        log.warning("warm pool: no se pudo cargar el registro de imágenes: %s", e)
        return
    with m.db() as c:
        baked = c.execute(
            "SELECT image_id, template_vmid, node_id FROM ai_baked_templates "
            "WHERE status='done' AND template_vmid>0").fetchall()
    N = pool_size()
    for row in baked:
        image_id = row["image_id"]
        template_vmid = int(row["template_vmid"])
        node_id = row["node_id"]
        spec = registry.get(image_id)
        if spec is None or not spec.gpu:
            continue  # solo imágenes GPU se benefician del pool
        with m.db() as c:
            ready = c.execute("SELECT COUNT(*) n FROM ai_warm_pool "
                              "WHERE image_id=? AND status='ready'", (image_id,)).fetchone()["n"]
            warming = c.execute("SELECT COUNT(*) n FROM ai_warm_pool "
                                "WHERE image_id=? AND status='warming'", (image_id,)).fetchone()["n"]
            last_fail = c.execute(
                "SELECT MAX(updated_at) t FROM ai_warm_pool "
                "WHERE image_id=? AND status='failed'", (image_id,)).fetchone()["t"]
        if ready >= N or warming > 0 or image_id in _warming_images:
            continue  # completo / ya se está llenando
        backoff = _retry_backoff()
        if backoff > 0 and last_fail and time.time() - float(last_fail) < backoff:
            continue  # fallo reciente: dar aire antes de reintentar (evita spam)
        _warming_images.add(image_id)
        asyncio.create_task(_warm_one(image_id, template_vmid, node_id, spec))


# ─────────────────────────────── provision de una VM warm ───────────────────
async def _warm_one(image_id: str, template_vmid: int, node_id: str,
                    spec: ai_spec.ImageSpec) -> None:
    """Provisiona una VM warm: clone + GPU + start + espera a que el Engine cargue."""
    m = _app()
    aib = _aib()
    now = time.time()
    vmid = 0
    mapping_id = ""
    try:
        vmid = await m._next_vmid(kind="qemu", node_id=node_id)
        with m.db() as c:
            # ON CONFLICT (mismo vmid reutilizado tras una eviction): reinicia
            # el intento (status/error/clock) pero conserva ip/gpu_mapping
            # hasta que el provisioning nuevo los reescriba al terminar.
            c.execute("INSERT INTO ai_warm_pool "
                      "(vmid,image_id,node_id,status,created_at,updated_at) "
                      "VALUES (?,?,?,?,?,?) "
                      "ON CONFLICT(vmid) DO UPDATE SET image_id=excluded.image_id, "
                      "node_id=excluded.node_id, status=excluded.status, error='', "
                      "created_at=excluded.created_at, updated_at=excluded.updated_at",
                      (vmid, image_id, node_id, WARMING, now, now))
        # GPU: el mapping la retiene (in_use_by) aunque no haya fila resources.
        claimed = await m._claim_free_gpu(spec.gpu_model or "", node_id=node_id)
        mapping_id = claimed["mapping_id"]
        ip = f"{m.VM_NET_PREFIX}.{vmid - m.VM_ID_BASE + 2}/24"
        upstream = ip.split("/")[0]
        artifact_url = aib._artifact_download_url(spec)
        # Fast path: plantilla horneada (imagen ya precargada) => user-data con
        # fetch condicional (bake=False se saltea la descarga si la imagen existe).
        user_data = aib._ai_vm_user_data(
            spec, artifact_url, ip=ip, gw=m.CLOUD_GW,
            dns=os.environ.get("NUBECITA_VM_NAMESERVER", ""), bake=False)
        disk_gb = max(int(spec.disk_gb), aib._ai_min_disk_gib(spec) or 40, 8)
        ram_gb = max(1, (int(spec.ram_mb) + 1023) // 1024)
        cpu = max(1, int(spec.cpu))
        name = re.sub(r"[^a-z0-9-]+", "-", f"ai-warm-{image_id}-{vmid}".lower()).strip("-")[:60]
        body = m.VMCreate(
            cpu=cpu, ram_gb=ram_gb, disk_gb=disk_gb, name=name,
            image=os.environ.get("NUBECITA_AI_VM_IMAGE", "ubuntu-24.04"),
            gpu=bool(spec.gpu), gpu_model=spec.gpu_model or "",
            interruptible=False, template="ubuntu-24.04", ssh_keys=[])
        client = {"id": "ai-warm-pool", "role": "admin", "ssh_key": ""}
        await m._create_qemu_gpu_vm(vmid, client, body, name, ip, mapping_id,
                                    node_id=node_id, template_vid=template_vmid,
                                    user_data=user_data)
        # Esperar a que el Engine cargue el modelo (el cuello real del cold path).
        await _wait_engine_healthy(upstream, int(spec.port),
                                   spec.health_path or "/health",
                                   _engine_timeout(), vmid, node_id)
        with m.db() as c:
            c.execute("UPDATE ai_warm_pool SET status=?, ip=?, gpu_mapping=?, error='', updated_at=? "
                      "WHERE vmid=?", (READY, ip, mapping_id, time.time(), vmid))
        log.info("warm pool: VM %s ready (image=%s node=%s ip=%s)", vmid, image_id, node_id, ip)
    except Exception as e:
        log.exception("warm pool: falló el provisioning de VM (image=%s)", image_id)
        await _cleanup_warm(vmid, mapping_id, node_id)
        if vmid:
            with m.db() as c:
                c.execute("UPDATE ai_warm_pool SET status=?, error=?, updated_at=? WHERE vmid=?",
                          (FAILED, str(e)[:300], time.time(), vmid))
    finally:
        _warming_images.discard(image_id)


async def _wait_engine_healthy(upstream_host: str, port: int, health_path: str,
                               timeout: float, vmid: int, node_id: str) -> None:
    """Espera (poll) a que el Engine responda health con el modelo cargado.

    Replica `_wait_for_ai_vm_endpoint` pero sin endpoint_id: sondea la IP de la
    VM warm directamente. Lanza si el VM muere o expira el timeout.
    """
    m = _app()
    aib = _aib()
    deadline = time.monotonic() + timeout
    last_error = ""
    checks = 0
    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as hc:
        while time.monotonic() < deadline:
            checks += 1
            if vmid and checks % aib._VM_LIVENESS_CHECK_EVERY == 0:
                if not await aib._vm_still_running(node_id, vmid):
                    raise RuntimeError(f"VM {vmid} detenida durante el warm provisioning")
            try:
                base = f"http://{upstream_host}:{int(port)}"
                resp = await hc.get(base + (health_path or "/health"))
                if 200 <= resp.status_code < 400:
                    ready = True
                    try:
                        payload = resp.json()
                        if isinstance(payload, dict) and "loaded" in payload:
                            ready = bool(payload["loaded"])
                    except Exception:
                        pass
                    if ready:
                        return
                    last_error = "engine sin modelo cargado"
                else:
                    last_error = f"HTTP {resp.status_code}"
            except Exception as e:
                last_error = str(e)
            await asyncio.sleep(3)
    raise RuntimeError(f"engine no quedó healthy en {int(timeout)}s: {last_error}")


# ─────────────────────────────── adopción (camino caliente) ─────────────────
async def try_adopt(client: dict, endpoint_id: str, spec: ai_spec.ImageSpec,
                    cpu: int, ram_gb: int, disk_gb: int) -> bool:
    """Intenta servir este endpoint desde el pool warm. True si lo adopta.

    Si hay una VM warm lista para `spec.id`, la re-parenta al cliente (fila
    `resources` nueva, billing/cuota/GPU desde ahora) y apunta el endpoint a
    ella. Cualquier tropiezo devuelve False => el caller cae al cold path.
    """
    m = _app()
    if not enabled():
        return False
    aib = _aib()
    image_id = spec.id
    gpu_model = spec.gpu_model or ""

    # Cuota de RECURSOS antes de tocar el pool (misma gate que create_vm). Si
    # excede, no reservamos nada: el cold path dará el mismo error al cliente.
    # Los créditos los gestiona el billing en runtime (como ya hace), no acá.
    try:
        m._check_vm_quota(client, cpu, ram_gb, disk_gb)
    except Exception:
        return False

    warm = await acquire(image_id)
    if not warm:
        return False
    vmid = int(warm["vmid"])
    node_id = warm["node_id"]
    ip = warm["ip"]
    mapping = warm["gpu_mapping"]
    upstream = ip.split("/")[0] if ip else ""
    row_created = False
    try:
        host_id = m._gen_host_id()
        name = re.sub(r"[^a-z0-9-]+", "-", f"ai-{endpoint_id[:8]}".lower()).strip("-")[:60]
        with m.db() as c:
            cur = c.execute(
                "INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb, disk_gb, "
                "status, host_id, gpu_mapping, gpu_model, node_id, interruptible, managed_by) "
                "SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,? WHERE NOT EXISTS ("
                "  SELECT 1 FROM resources WHERE kind='vm' AND ref_id=? "
                "  AND status NOT IN ('deleted','failed'))",
                (client["id"], "vm", str(vmid), name, cpu, ram_gb * 1024, disk_gb, "running",
                 host_id, mapping, gpu_model, node_id, 0, f"ai:{endpoint_id}", str(vmid)))
            row_created = bool(cur.rowcount)
        if not row_created:
            raise RuntimeError(f"vmid {vmid} ya tiene fila resources (conflictivo)")

        # Apuntar el endpoint a la VM warm (mismo destino que fija el worker).
        aib._update_endpoint(endpoint_id, node_id=node_id, host_port=int(spec.port),
                             vmid=vmid, upstream_host=upstream, error="")
        # Confirmación barata: el engine debería estar cargado de antemano.
        if not await _confirm_healthy(upstream, int(spec.port),
                                      spec.health_path or "/health", vmid, node_id):
            raise RuntimeError("engine warm no responde health en la adopción")
        aib._update_endpoint(endpoint_id, status="running", error="")
        log.info("warm pool: endpoint %s adoptó VM %s (image=%s) — cold path evitado",
                 endpoint_id, vmid, image_id)
        return True
    except Exception as e:
        log.warning("warm pool: adopción falló para endpoint %s (%s); cold path",
                    endpoint_id, e)
        if row_created:
            with m.db() as c:
                c.execute("DELETE FROM resources WHERE kind='vm' AND ref_id=? AND managed_by=?",
                          (str(vmid), f"ai:{endpoint_id}"))
        await _cleanup_warm(vmid, mapping, node_id)
        with m.db() as c:
            c.execute("UPDATE ai_warm_pool SET status=?, error=?, updated_at=? WHERE vmid=?",
                      (FAILED, str(e)[:300], time.time(), vmid))
        return False


async def acquire(image_id: str) -> Optional[dict]:
    """Reserva (CAS) una VM warm lista para `image_id`. None si no hay."""
    m = _app()
    with m.db() as c:
        rows = c.execute(
            "SELECT vmid, node_id, ip, gpu_mapping FROM ai_warm_pool "
            "WHERE image_id=? AND status='ready' ORDER BY updated_at", (image_id,)).fetchall()
    for row in rows:
        vmid = int(row["vmid"])
        with m.db() as c:
            cur = c.execute("UPDATE ai_warm_pool SET status='assigned', updated_at=? "
                            "WHERE vmid=? AND status='ready'", (time.time(), vmid))
            if cur.rowcount:
                return {"vmid": vmid, "node_id": row["node_id"],
                        "ip": row["ip"], "gpu_mapping": row["gpu_mapping"]}
    return None


async def _confirm_healthy(upstream_host: str, port: int, health_path: str,
                           vmid: int, node_id: str) -> bool:
    """Confirmación rápida (~15 s) de que el engine warm sigue healthy."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(4.0, connect=2.0)) as hc:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                resp = await hc.get(f"http://{upstream_host}:{int(port)}" + (health_path or "/health"))
                if 200 <= resp.status_code < 400:
                    try:
                        payload = resp.json()
                        if isinstance(payload, dict) and payload.get("loaded") is False:
                            return False
                    except Exception:
                        pass
                    return True
            except Exception:
                pass
            await asyncio.sleep(2)
    return False


# ─────────────────────────────── limpieza / reconciliación ──────────────────
async def _cleanup_warm(vmid: int, mapping_id: str, node_id: str) -> None:
    """Destruye la VM warm (best-effort) y libera su GPU."""
    m = _app()
    if not vmid:
        return
    try:
        drv = m._driver_for_node(node_id)
        await drv.ensure_gone(vmid, "qemu")
    except Exception:
        log.warning("warm pool: no se pudo destruir la VM %s", vmid, exc_info=True)
    if mapping_id:
        try:
            await m._release_gpu(mapping_id, node_id=node_id)
        except Exception:
            pass


async def _evict_dead() -> None:
    """Reconcilia las VMs warm contra el backend: las muertas se liberan.

    Solo actúa sobre señales claras (stopped / 404); ante errores transitorios
    del driver no toca nada (se reintenta en el próximo ciclo).
    """
    m = _app()
    with m.db() as c:
        rows = c.execute("SELECT vmid, node_id, gpu_mapping, status, created_at "
                         "FROM ai_warm_pool WHERE status IN ('ready','assigned','warming')").fetchall()
    stale_after = 2 * _engine_timeout()
    for row in rows:
        vmid = int(row["vmid"])
        node_id = row["node_id"]
        status = row["status"]
        try:
            drv = m._driver_for_node(node_id)
            st = await drv.status(vmid, "qemu")
            running = st.get("status") == "running"
        except Exception as e:
            # 404 / no existe => muerta; otro error => transitorio, no tocar.
            if getattr(e, "status_code", None) != 404 and "404" not in str(e):
                continue
            running = False
        if running:
            continue
        if status == "warming" and (time.time() - float(row["created_at"] or 0)) < stale_after:
            continue  # le doy tiempo a terminar
        await _cleanup_warm(vmid, row["gpu_mapping"], node_id)
        with m.db() as c:
            c.execute("UPDATE ai_warm_pool SET status='failed', updated_at=? WHERE vmid=?",
                      (time.time(), vmid))
        log.warning("warm pool: VM %s muerta (status=%s); liberada", vmid, status)


# ─────────────────────────────── helpers de diagnóstico ─────────────────────
def warm_vms_for(image_id: str) -> list:
    """VMs warm (cualquier estado) de una imagen — para tests/consola."""
    m = _app()
    with m.db() as c:
        rows = c.execute("SELECT * FROM ai_warm_pool WHERE image_id=? ORDER BY vmid",
                         (image_id,)).fetchall()
    return [dict(r) for r in rows]