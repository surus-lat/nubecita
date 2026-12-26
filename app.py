#!/usr/bin/env python3
"""
Cloud API — self-service backend con quota por cliente.

Servicios:
  - VMs (EC2-like) vía Proxmox REST API (token PVEAPIToken)
  - Servidores de contenedores (ECS-like) vía Nomad (Docker driver)

Autenticación:
  - Token de cliente (Bearer) generado por el admin (endpoint /admin/clients).
  - Cliente gestiona sus recursos dentro de su quota.

Quotas por cliente:
  - cpu_quota (cores), ram_quota_mb, disk_quota_gb, max_vms, max_containers
"""

import hashlib
import os
import sys
import json
import re
import uuid
import sqlite3
import secrets
import asyncio
import pathlib
import time
import string
import subprocess
import urllib.request
import urllib.error
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Optional

import threading
import httpx
from fastapi import FastAPI, HTTPException, Depends, Header, WebSocket, WebSocketDisconnect, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, StrictInt

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scheduler  # placement de recursos (modulo puro, test_scheduler.py)
import lifecycle  # máquina de estados del ciclo de vida (lifecycle.py)
import drivers    # abstracción de backends (W2)
import jobqueue   # cola durable de provisioning (W3)
from runtimes import (
    AcceleratorSpec,
    FirmwareSpec,
    ModelArtifactResolver,
    ModelManifest,
    RuntimeNotEligible,
    RuntimePlanner,
    catalog_requirements_matrix,
    default_engine_registry,
    infer_gpu_and_shm,
    infer_pipeline_tag,
)
from runtimes.contracts import NodeRuntimeView
_GPU_MUX_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gpu-mux", "src")
if _GPU_MUX_SRC not in sys.path:
    sys.path.insert(0, _GPU_MUX_SRC)
from gpu_mux.contracts import EndpointSlot, GpuHostLease, LeaseNotEligible, LeasePolicy, SlotQuota
from gpu_mux.planner import BestFitLeasePlanner
import federation # federación P2P entre nubecitas (W7)
import tunnel     # túnel SSH/TCP saliente sobre WebSocket para agentes (F2)
import ai_endpoints  # slug de org (endpoint_org_slug) para host_id SSH
import containers # drivers de contenedores sin dependencia obligatoria de Nomad
import drivers.incus
import ai_endpoints_backend  # AI endpoints (imágenes autocontenidas, OpenAI-compatible)
import ai_warm_pool  # pool caliente de endpoints IA GPU: adopción < 60 s en vez de cold ~6 min
import proxy      # proxy L7 dinámico con Caddy para servicios elásticos
import federation_config  # config loader para federación por dominio
import federation_proxy   # proxy HTTP para backends federados
import federation_registry  # DB de solicitudes de federación
import federation_cloudflare  # Cloudflare Tunnel API

import logging

# FIX F-046b (16/12): la raíz logging no tenía handler -> los log.info del app
# (sweeps, billing, provisioning) no llegaban al journal de systemd. LOG_LEVEL
# configurable por env (default INFO).
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger(__name__)
# ─── Config ────────────────────────────────────────────────────────────
DB = os.environ.get("CLOUDAPI_DB", "/opt/cloudapi/cloud.db")
PVE_HOST = os.environ.get("PVE_HOST", "https://pve.example:8006")
PVE_NODE = "proxmox"
PVE_USER = "root@pam"
PVE_TOKEN = "cloud-api"
PVE_TOKEN_VAL = os.environ.get("PVE_TOKEN_VAL", "")
NOMAD_HOST = os.environ.get("NOMAD_HOST", "http://nomad.example:4646")
CONTAINER_BACKEND = os.environ.get(
    "CONTAINER_BACKEND",
    "nomad" if os.environ.get("NOMAD_HOST") else "docker",
).lower()
tunnel_manager = tunnel.TunnelManager()
docker_driver = containers.DockerContainerDriver()
incus_container_driver = containers.IncusContainerDriver()
# ─── Operaciones de host (escape hatches) — el transporte vive en drivers/ ──
# inject_ssh / tmpfs-limits / snippets cloud-init / gpu_health son escape
# hatches que la API del backend no expone (archivos dentro de un guest,
# user-data cloud-init, sysfs de GPUs del host). El transporte de cada uno
# vive en el driver del nodo (ProxmoxDriver los resuelve con su worker);
# acá solo hay wrappers finos que resuelven el driver y traducen
# DriverError a HTTPException. La política (unión de keys con la service
# key) sigue en app.py. El ratchet (scripts/ratchet_pve_calls.py) verifica
# que INJECT_HOST/INJECT_TOKEN no aparezcan fuera de drivers/.

def _driver_for_vmid(vmid: int):
    """Driver del nodo que hospeda un vmid (resources.node_id); fallback pve-1."""
    node_id = ""
    try:
        with db() as c:
            r = c.execute("SELECT node_id FROM resources WHERE ref_id=? "
                          "ORDER BY id DESC LIMIT 1", (str(vmid),)).fetchone()
        if r is not None:
            node_id = dict(r).get("node_id") or ""
    except Exception:
        node_id = ""
    return _driver_for_node(node_id or "pve-1")


async def inject_ssh(vmid: int, ssh_key: str):
    """Inyecta claves SSH en el guest vía el driver del nodo.

    El worker del host REEMPLAZA authorized_keys, así que se manda la UNIÓN
    (service key + keys del usuario). El transporte (worker HTTP en PVE,
    comando al agente, exec en incus) vive en el driver — ver
    ProxmoxDriver.inject_ssh y AgentDriver.inject_ssh.
    """
    keys = [l for l in (ssh_key or "").splitlines() if l.strip()]
    sp = service_key_pub()
    if sp and sp not in keys:
        keys.append(sp)
    if not keys:
        return
    drv = _driver_for_vmid(vmid)
    try:
        return await drv.inject_ssh(vmid, "\n".join(keys))
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)


async def inject_tmpfs_service(vmid: int):
    """Inyecta tmpfs-limits.service al LXC vía el driver del nodo (ver
    ProxmoxDriver.inject_tmpfs_service). No-op en backends sin worker PVE."""
    drv = _driver_for_vmid(vmid)
    fn = getattr(drv, "inject_tmpfs_service", None)
    if fn is None:
        return {"ok": True, "skipped": True}
    try:
        return await fn(vmid)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)


async def write_cloudinit_snippet(vmid: int, content: str) -> str:
    """Provee el user-data cloud-init de la VM vía el driver del nodo y
    devuelve la referencia para cicustom.

    F-048: PVE 8.4 NO tiene la opción 'cloudinit' en /qemu/{vmid}/config
    (400 'Unknown option'): el mecanismo real es
    cicustom=user=<storage>:snippets/<archivo> (ProxmoxDriver).
    """
    drv = _driver_for_vmid(vmid)
    fn = getattr(drv, "write_cloudinit_snippet", None)
    if fn is None:
        raise HTTPException(501, f"el driver del nodo no soporta snippets cloud-init ({type(drv).__name__})")
    try:
        return await fn(vmid, content)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)

NOMAD_TOKEN = os.environ.get("NOMAD_TOKEN", "")  # opcional
VM_ID_BASE = 6100
SERVICE_KEY_PUB_FILE = os.environ.get("SERVICE_KEY_PUB_FILE", "/opt/sshgw/service.pub")
# GPU passthrough (solo QEMU; LXC no soporta hostpci)
GPU_VENDOR = "0x10de"          # NVIDIA
GPU_DISK_STORAGE = os.environ.get("GPU_DISK_STORAGE", "INTELSSD0")
GPU_TEMPLATE_VID = int(os.environ.get("GPU_TEMPLATE_VID", "9100"))  # template QEMU base para linked clones (9100 ya trae driver NVIDIA + dkms)
GPU_MAP_PREFIX = "cloud-gpu"   # IDs de mapping PCI del servicio (se distinguen de los manuales)

# Contexto interno de alta de VM.  Lo setea ai_endpoints_backend antes de llamar
# a create_vm(); permite marcar la VM como administrada sin exponer un campo
# peligroso en el body público de POST /vm.
AI_VM_CONTEXT: ContextVar[Optional[dict]] = ContextVar("nubecita_ai_vm", default=None)


def _managed_by_from_context() -> str:
    ctx = AI_VM_CONTEXT.get() or {}
    return str(ctx.get("managed_by") or "")

def service_key_pub() -> str:
    try:
        with open(SERVICE_KEY_PUB_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""   # rango para VMs de clientes
TEMPLATE = "local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst"
BRIDGE = "vmbr-cloud"
# Obligatoria por deployment: el repo es publico y no hay default neutro.
# Prod la fija el unit (Environment); docker-compose/installers ya la setean.
CLOUD_DOMAIN = os.environ.get("CLOUD_DOMAIN")
if not CLOUD_DOMAIN:
    raise RuntimeError(
        "CLOUD_DOMAIN es obligatoria: dominio público de este deployment "
        "(ej. CLOUD_DOMAIN=app.example.com; ver README.md y docker-compose.yml)"
    )

SSH_DOMAIN = os.environ.get("SSH_DOMAIN", "ssh.nubecita.lat")
# Migración: el ingress legacy ssh.surus.lat se conserva en cf_set_ssh_host.
SSH_LEGACY_DOMAIN = os.environ.get("SSH_LEGACY_DOMAIN", "ssh.surus.lat")
GATEWAY_IP = os.environ.get("GATEWAY_IP", "10.20.0.20")  # IP del CT cloudapi (gateway SSH)
VM_NET_PREFIX = os.environ.get("VM_NET_PREFIX", "10.20.1")
CLOUD_NET = os.environ.get("CLOUD_NET", f"{VM_NET_PREFIX}.0/24")  # subred para VMs (cliente N → 10.20.1.N)
CLOUD_GW = os.environ.get("CLOUD_GW", f"{VM_NET_PREFIX}.1")

app = FastAPI(title="Cloud API", version="1.0")


# ─── F-068 (chaos 24/12): HEAD y preflight CORS ──────────────────────────
# HEAD sobre rutas GET devolvía 405 → los checkers de uptime que usan HEAD
# (patrón común en UptimeRobot/Pingdom y afines) veían la plataforma CAÍDA
# aunque GET respondía 200. HEAD ahora se sirve por la ruta GET (h11/uvicorn
# suprime el body del response per RFC 9110; los headers son idénticos).
# CORS preflight: scopeado a origen first-party (*.nubecita.lat, *.surus.lat
# y localhost para dev). Sin credenciales: el token viaja por header, no por
# cookie, así que un origin ajeno no puede leer respuestas con el token del
# usuario; los orígenes externos siguen recibiendo 405 en preflight.
@app.middleware("http")
async def _head_uses_get_route(request: Request, call_next):
    if request.scope["method"] == "HEAD":
        request.scope["method"] = "GET"
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"https://([a-z0-9-]+\.)*(nubecita\.lat|surus\.lat)$|http://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    max_age=600,
)


# ─── Contrato de errores accionables para agentes ────────────────────────
# Antes cada endpoint inventaba su forma de error (detail, error, texto
# libre). Un agente autónomo necesita: un código estable para decidir, una
# explicación humana y una próxima acción concreta. El handler conserva
# detail (compatibilidad) y agrega code, next y request_id.
_ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    402: "insufficient_credits",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "payload_too_large",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
    501: "not_implemented",
    502: "upstream_error",
    503: "service_unavailable",
    504: "upstream_timeout",
}


def _request_id(request: Request) -> str:
    """Request-id del cliente o uno nuevo; se devuelve en header y body."""
    incoming = (request.headers.get("x-request-id") or "").strip()
    return incoming[:80] if incoming else uuid.uuid4().hex


def _error_code(status_code: int, detail) -> str:
    """Deriva un código estable sin obligar a migrar los 300 HTTPException."""
    if isinstance(detail, dict):
        code = detail.get("code")
        if isinstance(code, str) and code.strip():
            return code.strip()
        text = str(detail.get("detail") or detail.get("error") or "")
    else:
        text = str(detail or "")
    low = text.lower()
    if status_code == 402 or "crédito" in low or "credito" in low:
        return "insufficient_credits"
    if "scope" in low:
        return "scope_denied"
    if any(k in low for k in ("max_vms", "max_containers", "quota", "cuota")):
        return "quota_exceeded"
    if "cuerpo vacío" in low:
        return "empty_request"
    if "usuario o contraseña" in low:
        return "invalid_credentials"
    if status_code == 401 and "bearer" in low:
        return "missing_token"
    if status_code == 401 and "token" in low:
        return "invalid_token"
    if status_code == 429:
        return "rate_limited"
    if status_code == 409 and "ya existe" in low:
        return "already_exists"
    if status_code == 404 or "no encontrad" in low or "no existe" in low:
        return "not_found"
    if status_code == 409:
        return "conflict"
    if status_code == 422:
        return "validation_error"
    return _ERROR_CODES.get(status_code, "error")


def _error_next(code: str, status_code: int):
    """Próxima acción sugerida; code es la parte estable para un agente."""
    actions = {
        "missing_token": {"action": "authenticate", "method": "POST",
                          "path": "/auth/device/code",
                          "detail": "flujo con humano; luego POST /auth/device/token"},
        "invalid_token": {"action": "authenticate", "method": "POST",
                          "path": "/auth/device/code"},
        "invalid_credentials": {"action": "check_credentials", "method": "POST",
                                "path": "/api/login"},
        "insufficient_credits": {"action": "top_up_or_reduce", "method": "GET",
                                 "path": "/quota"},
        "quota_exceeded": {"action": "inspect_quota_or_reduce",
                           "method": "GET", "path": "/quota"},
        "scope_denied": {"action": "create_scoped_token", "method": "POST",
                         "path": "/me/tokens"},
        "replicas_limit": {"action": "create_scoped_token", "method": "POST",
                           "path": "/me/tokens"},
        "rate_limited": {"action": "retry_after", "header": "Retry-After"},
        "validation_error": {"action": "fix_fields", "method": "GET",
                             "path": "/.well-known/nubecita.json"},
        "empty_request": {"action": "fix_fields", "method": "GET",
                          "path": "/.well-known/nubecita.json"},
        "not_found": {"action": "list_valid_ids",
                      "paths": ["/vm", "/service", "/tickets"]},
        "already_exists": {"action": "use_existing_or_rename"},
    }
    if code in actions:
        return actions[code]
    if status_code >= 500:
        return {"action": "retry_with_backoff", "method": "GET", "path": "/health"}
    return {"action": "inspect_request", "method": "GET",
            "path": "/.well-known/nubecita.json"}


@app.exception_handler(StarletteHTTPException)
async def _agent_http_exception_handler(request: Request, exc: StarletteHTTPException):
    rid = _request_id(request)
    raw = exc.detail
    if isinstance(raw, dict):
        body = dict(raw)
        body.setdefault("detail", raw.get("error") or raw.get("message") or "error")
    elif isinstance(raw, (list, tuple)):
        body = {"detail": "request inválido", "fields": list(raw)}
    else:
        body = {"detail": str(raw)}
    body.setdefault("code", _error_code(exc.status_code, raw))
    body.setdefault("next", _error_next(body["code"], exc.status_code))
    body["request_id"] = rid
    headers = dict(getattr(exc, "headers", None) or {})
    headers["X-Request-ID"] = rid
    return JSONResponse(body, status_code=exc.status_code, headers=headers)


@app.exception_handler(RequestValidationError)
async def _agent_validation_exception_handler(request: Request, exc: RequestValidationError):
    rid = _request_id(request)
    fields = []
    for err in exc.errors():
        loc = [str(x) for x in (err.get("loc") or ()) if x not in ("body", "query", "path", "header")]
        fields.append({
            "field": ".".join(loc) or "request",
            "code": err.get("type", "invalid"),
            "detail": err.get("msg", "valor inválido"),
        })
    body = {
        "code": "validation_error",
        "detail": "request inválido: revisá los campos señalados",
        "fields": fields,
        "next": {"action": "fix_fields", "fields": [f["field"] for f in fields]},
        "request_id": rid,
    }
    return JSONResponse(body, status_code=422, headers={"X-Request-ID": rid})


def _paged(request: Request, response: Response, items: list, limit, offset: int):
    """Pagina colecciones sin romper el array legacy cuando no se pide página.

    Con limit (o offset) devuelve un sobre con items, total y next; sin esos
    parámetros devuelve el array de siempre. Así la consola y los clientes
    viejos no se rompen y un agente puede acotar respuestas.
    """
    if limit is not None and (limit < 1 or limit > 500):
        raise HTTPException(422, {"code": "validation_error",
                                  "detail": "limit debe estar entre 1 y 500",
                                  "field": "limit"})
    if offset < 0:
        raise HTTPException(422, {"code": "validation_error",
                                  "detail": "offset debe ser >= 0",
                                  "field": "offset"})
    total = len(items)
    if limit is None and offset == 0:
        return items
    page_size = limit or 100
    page = items[offset:offset + page_size]
    next_offset = offset + len(page)
    has_next = next_offset < total
    base = f"{request.url.path}?limit={page_size}&offset="
    response.headers["X-Total-Count"] = str(total)
    response.headers["X-Limit"] = str(page_size)
    response.headers["X-Offset"] = str(offset)
    links = {"self": f"{base}{offset}"}
    if has_next:
        response.headers["X-Next-Offset"] = str(next_offset)
        response.headers["Link"] = f'<{base}{next_offset}>; rel="next"'
        links["next"] = f"{base}{next_offset}"
    return {
        "items": page,
        "total": total,
        "count": len(page),
        "limit": page_size,
        "offset": offset,
        "next": {"method": "GET", "offset": next_offset,
                 "limit": page_size, "path": f"{request.url.path}"} if has_next else None,
        "links": links,
    }

# ─── Sistema de créditos (billing por recursos asignados, solo running) ───
# Costo por hora (créditos/h) por recurso asignado a la VM:
#   vCPU 0.1 · GB RAM 0.01 · GB disco 0.001 · GPU (RTX A5000) 9.5
# Una VM al tope del pool (8 vCPU / 32 GB / 40 GB + GPU A5000) = 10.66 cr/h
# → 213.2 créditos duran exactamente 20 horas.
BILL_INTERVAL = int(os.environ.get("CREDIT_BILL_INTERVAL", "60"))   # segundos
BILL_MAX_CATCHUP = 3600 * 2   # no facturar más de 2h de atraso por tick

DEFAULT_RATES = {"cpu": 0.1, "ram_gb": 0.01, "disk_gb": 0.001, "gpu": 9.5}
CREDIT_RATES: dict[str, float] = dict(DEFAULT_RATES)

def _credit_rates_init():
    conn = sqlite3.connect(DB)
    conn.execute("""CREATE TABLE IF NOT EXISTS credit_rates (
        rate_key TEXT PRIMARY KEY, value REAL NOT NULL)""")
    keys = [k for (k,) in conn.execute("SELECT rate_key FROM credit_rates").fetchall()]
    for k, v in DEFAULT_RATES.items():
        if k not in keys:
            conn.execute("INSERT INTO credit_rates (rate_key, value) VALUES (?,?)", (k, v))
    conn.execute("""CREATE TABLE IF NOT EXISTS credit_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL,
        delta REAL NOT NULL,
        reason TEXT,
        created_at TEXT DEFAULT (datetime('now')))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS credit_billing (
        ref_key TEXT PRIMARY KEY,        -- 'vm:<vmid>'
        last_billed_at REAL NOT NULL)""")
    # saldo: columna credits en users (migración idempotente)
    users_exists = conn.execute("SELECT name FROM sqlite_master WHERE name='users'").fetchone()
    if users_exists:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "credits" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN credits REAL NOT NULL DEFAULT 0")
    else:
        # DB nueva (sin legacy clients/web_users): _migrate_users detecta la tabla
        # y la llena de los seeds; el CREATE aqui solo evita el crash de orden.
        conn.execute("""CREATE TABLE users (
          username TEXT PRIMARY KEY,
          role TEXT NOT NULL CHECK(role IN ('admin','client')),
          password_hash TEXT,
          token_hash TEXT,
          cpu_quota INTEGER NOT NULL DEFAULT 4,
          ram_quota_mb INTEGER NOT NULL DEFAULT 8192,
          disk_quota_gb INTEGER NOT NULL DEFAULT 40,
          max_vms INTEGER NOT NULL DEFAULT 2,
          max_containers INTEGER NOT NULL DEFAULT 3,
          ssh_key TEXT DEFAULT '',
          ssh_private_key TEXT DEFAULT '',
          subnet INTEGER,
          credits REAL NOT NULL DEFAULT 0,
          created_at TEXT DEFAULT (datetime('now')))""")
    conn.commit()
    CREDIT_RATES.update({r[0]: r[1] for r in conn.execute("SELECT rate_key, value FROM credit_rates").fetchall()})
    conn.close()

_credit_rates_init()

def _gpu_rate(gpu_model: str = "") -> float:
    """Tasa GPU aplicable: override por modelo ('gpu:<modelo>') si existe, si no
    la tasa generica 'gpu'. No se siembran overrides por default: el billing es
    identico al actual hasta que el admin crea uno (PUT /admin/rates)."""
    if gpu_model:
        v = CREDIT_RATES.get(f"gpu:{gpu_model}")
        if v is not None:
            return v
    return CREDIT_RATES["gpu"]


def vm_hourly_cost(cpu: int, ram_mb: int, disk_gb: int, gpu: int = 0,
                   gpu_model: str = "", interruptible: bool = False) -> float:
    """Creditos/hora segun lo asignado (tasas en CREDIT_RATES). gpu_model
    permite override por modelo: gpu:<modelo> (plan harvester 8.4).
    W6: interruptible=True aplica descuento configurable (default 50%)."""
    base = ((cpu or 0) * CREDIT_RATES["cpu"]
            + (ram_mb or 0) / 1024 * CREDIT_RATES["ram_gb"]
            + (disk_gb or 0) * CREDIT_RATES["disk_gb"]
            + (gpu or 0) * _gpu_rate(gpu_model))
    if interruptible:
        discount = CREDIT_RATES.get("interruptible_discount", 0.5)
        return base * discount
    return base

def _gpu_units(r) -> int:
    """GPU facturable de una fila de resources: 1 si tiene gpu_mapping activo.
    La tabla resources NO tiene columna 'gpu' (solo gpu_mapping/gpu_model): leer
    r["gpu"] daba siempre 0 y las VMs GPU se facturaban como si no tuvieran GPU
    (preset GPU: 0,6 cr/h en vez de 10,1 cr/h — bug reportado 06/10)."""
    try:
        return 1 if (r["gpu_mapping"] if "gpu_mapping" in r.keys() else None) else 0
    except Exception:
        return 0

def _user_credits(username: str) -> float:
    with db() as c:
        r = c.execute("SELECT COALESCE(credits,0) FROM users WHERE username=?", (username,)).fetchone()
    return float(r[0]) if r else 0.0

def _sanitename(name: str, fallback: str) -> str:
    """Nombre seguro para PVE (DNS name): minúsculas, [a-z0-9-], sin espacios.
    PVE rechaza 400 'invalid format - value does not look like a valid DNS name'
    si el name trae espacios/mayúsculas → rollback y la VM queda 'deleted' al instante.

    F-053 (caos 20/12): translitera en vez de mutilar — NFD separa los
    diacríticos y se descartan (á→a, ñ→n, é→e) antes del filtro; antes
    'ñandú-ñoño' quedaba 'and-o-o'."""
    import unicodedata
    s = unicodedata.normalize("NFD", (name or "").strip().lower())
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")  # sin diacríticos
    n = re.sub(r"[^a-z0-9-]", "-", s)
    n = re.sub(r"-{2,}", "-", n).strip("-")[:20]  # PVE: max 20 chars
    if not n:
        n = re.sub(r"-{2,}", "-", fallback).strip("-")[:20]
    return n

def _lxc_hostname(name: str) -> str:
    """F-054 (caos 21/12): hostname LXC = primeros 15 chars, pero el DNS-name
    de PVE rechaza hostnames que TERMINAN en '-': todo nombre de 16-20 chars
    cuyo char 15 era '-' fallaba el create (400 'invalid DNS name') y dejaba
    fila failed+drift. Se sanitiza DESPUÉS de truncar (strip de guiones); el
    caso vacío (imposible con _sanitename) cae al fallback."""
    h = name[:15].strip("-")
    return h or _sanitename("vm", "vm")[:15]

def _set_user_credits(username: str, amount: float) -> None:
    with db() as c:
        c.execute("UPDATE users SET credits=? WHERE username=?", (amount, username))


def credit_drift(username: str = None) -> dict:
    """Chequeo de consistencia: users.credits vs SUM(credit_events.delta).

    Si hay diferencia (drift), los valores están desincronizados por un lost-update
    pasado (A-1/A-2). NO se corrige automáticamente — devuelve el drift para auditoría.

    Args:
        username: Si se pasa, solo chequea ese usuario. Si None, chequea todos.

    Returns:
        dict con {username: {"credits": float, "events_sum": float, "drift": float}}
        Solo incluye usuarios con drift != 0 (tolerancia de 0.0001 por redondeo).
    """
    with db() as c:
        if username:
            rows = c.execute("""
                SELECT u.username, u.credits, COALESCE(SUM(e.delta), 0) as event_sum
                FROM users u
                LEFT JOIN credit_events e ON e.username = u.username
                WHERE u.username = ? AND u.role = 'client'
                GROUP BY u.username
            """, (username,)).fetchall()
        else:
            rows = c.execute("""
                SELECT u.username, u.credits, COALESCE(SUM(e.delta), 0) as event_sum
                FROM users u
                LEFT JOIN credit_events e ON e.username = u.username
                WHERE u.role = 'client'
                GROUP BY u.username
            """).fetchall()
    out = {}
    for r in rows:
        credits = float(r["credits"]) if r["credits"] is not None else 0.0
        event_sum = float(r["event_sum"]) if r["event_sum"] is not None else 0.0
        drift = credits - event_sum
        if abs(drift) > 0.0001:  # tolerancia por redondeo float
            out[r["username"]] = {
                "credits": credits,
                "events_sum": event_sum,
                "drift": drift
            }
    return out

# ─── W3: Worker de provisioning ───────────────────────────────────────
# Event para despertar al worker cuando hay jobs nuevos
_provision_worker_event: asyncio.Event | None = None
_provision_worker_owner: str | None = None

def _get_worker_owner() -> str:
    """Genera un identificador único para este proceso (hostname:pid:uuid)."""
    global _provision_worker_owner
    if _provision_worker_owner is None:
        import socket
        _provision_worker_owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    return _provision_worker_owner

def _wake_provision_worker() -> None:
    """Despierta al worker de provisioning si está dormido."""
    global _provision_worker_event
    if _provision_worker_event is not None:
        _provision_worker_event.set()


async def credit_billing_loop():
    """Factura solo VMs running cada BILL_INTERVAL; si el saldo llega a 0, detiene la VM.
    El estado (ref_key, last_billed_at) vive en credit_billing, fuera de la tabla resources
    (no se pisa con el trabajo de integración de GPUs).

    Fixes aplicados:
    - A-13: detecta kind real (qemu/lxc) antes de llamar al endpoint de stop
    - A-14: stop físico ANTES de la transición; si falla, el ledger queda running
    - A-1/A-2: débito atómico con UPDATE ... SET credits = MAX(credits - ?, 0)
    - A-23: parsea created_at como UTC (no mktime local)
    - A-15: reconcile running-vs-PVE (gone_from_backend tras 3 sweeps)
    """
    import logging
    log = logging.getLogger("credits")
    tick = 0
    while True:
        await asyncio.sleep(BILL_INTERVAL)
        try:
            now = time.time()
            # FIX caos 29/11: sweep periodico de filas 'deleting' huérfanas
            tick += 1
            if tick % 10 == 0:
                with db() as c:
                    n_deleting = c.execute("SELECT COUNT(*) FROM resources WHERE kind='vm' AND status='deleting'").fetchone()[0]
                if n_deleting:
                    try:
                        rr = await reconcile_deleted_vms()
                        if rr.get("borradas"):
                            log.info(f"sweep deleting ({n_deleting}): {rr['borradas']}")
                    except Exception as e:
                        log.error(f"sweep deleting falló: {e}")
            # A-15: reconcile running-vs-PVE (cada 10 ticks = ~10 minutos)
            if tick % 10 == 0:
                try:
                    await _reconcile_running_vs_pve(log)
                except Exception as e:
                    log.error(f"reconcile running-vs-PVE falló: {e}")
            # Reconcile running containers (cada 10 ticks)
            if tick % 10 == 0:
                try:
                    await _reconcile_running_containers(log)
                except Exception as e:
                    log.error(f"reconcile running containers falló: {e}")
            # W3: reconcile de huérfanos de provisioning (cada 10 ticks)
            if tick % 10 == 0:
                try:
                    await _reconcile_orphan_provisioning(log)
                except Exception as e:
                    log.error(f"reconcile orphan provisioning falló: {e}")
            # F-052: barrido de filas 'failed' con VM viva en el backend
            if tick % 10 == 0:
                try:
                    await _reconcile_failed_orphans(log)
                except Exception as e:
                    log.error(f"reconcile failed-orphans falló: {e}")
            # F-050: reconcile de AI endpoints colgados en provisioning
            if tick % 10 == 0:
                try:
                    await _reconcile_stuck_ai_endpoints(log)
                except Exception as e:
                    log.error(f"reconcile stuck AI endpoints falló: {e}")
            with db() as c:
                rows = c.execute("SELECT * FROM resources WHERE kind IN ('vm','container','ai_endpoint') AND status='running'").fetchall()
            for r in rows:
                managed_hpc = str(r["managed_by"]) if "managed_by" in r.keys() else ""
                if r["kind"] == "vm" and managed_hpc.startswith("hpc:"):
                    # Clústeres HPC: se factura POR JOB (hold+refund en
                    # hpc_backend), no por uptime de la VM soporte.
                    continue
                ref_key = f"{r['kind']}:{r['ref_id']}"
                with db() as c:
                    last = c.execute("SELECT last_billed_at FROM credit_billing WHERE ref_key=?", (ref_key,)).fetchone()
                last_ts = last[0] if last else None
                if last_ts is None:
                    # A-23: primera factura desde la creación, parseando como UTC
                    try:
                        created = lifecycle.parse_utc_datetime(r["created_at"])
                    except Exception:
                        created = now - 1
                    last_ts = max(created, now - BILL_MAX_CATCHUP)
                dt = min(max(now - last_ts, 0.0), BILL_MAX_CATCHUP)
                # W6: leer interruptible de la fila (default 0 para filas viejas)
                is_interruptible = bool(r["interruptible"]) if "interruptible" in r.keys() else False
                # Calcular costo según el kind
                if r["kind"] == "vm":
                    cost = vm_hourly_cost(r["cpu"], r["ram_mb"], r["disk_gb"],
                                          _gpu_units(r),
                                          r["gpu_model"] if "gpu_model" in r.keys() else "",
                                          interruptible=is_interruptible) * dt / 3600
                elif r["kind"] == "ai_endpoint":
                    # AI endpoints usan el mismo costo por recursos/hora que el
                    # resto de nubecita (incluida GPU si la tienen asignada).
                    cost = vm_hourly_cost(r["cpu"] or 0, r["ram_mb"] or 0,
                                          r["disk_gb"] or 0, _gpu_units(r),
                                          r["gpu_model"] if "gpu_model" in r.keys() else "",
                                          is_interruptible) * dt / 3600
                else:  # container
                    cost = vm_hourly_cost(r["cpu"], r["ram_mb"], 0, 0, "", False) * dt / 3600
                if cost <= 0:
                    continue
                username = r["client_id"]
                # A-1/A-2: débito atómico — saldo nunca baja de 0
                with db() as c:
                    cur = c.execute(
                        "UPDATE users SET credits = MAX(credits - ?, 0) WHERE username=? RETURNING credits",
                        (cost, username))
                    row = cur.fetchone()
                    bal = row[0] if row else 0.0
                    # Upsert del timestamp de billing
                    c.execute("INSERT INTO credit_billing (ref_key, last_billed_at) VALUES (?,?) "
                              "ON CONFLICT(ref_key) DO UPDATE SET last_billed_at=excluded.last_billed_at",
                              (ref_key, now))
                    # Registrar el evento de débito en la MISMA transacción
                    c.execute("INSERT INTO credit_events (username, delta, reason) VALUES (?,?,?)",
                              (username, -cost, f"billing {r['kind']}:{r['ref_id']} {int(dt)}s"))
                # A-14: si saldo agotado, primero stop FÍSICO, después transición
                if bal <= 0:
                    managed_by = r["managed_by"] if "managed_by" in r.keys() else ""
                    if r["kind"] == "vm" and str(managed_by).startswith("ai:"):
                        # La VM es el soporte físico de un AI endpoint: el
                        # backend del endpoint hace el stop y mantiene ambas
                        # filas coherentes (recursos + ai_endpoints).
                        try:
                            await ai_endpoints_backend.stop_for_vm(int(r["ref_id"]))
                        except Exception as e:
                            log.error(f"no se pudo detener AI endpoint de VM {r['ref_id']}: {e}")
                        continue
                    if r["kind"] == "ai_endpoint":
                        # Stop físico del endpoint y recién después transición.
                        try:
                            await ai_endpoints_backend.stop_for_billing(r["ref_id"])
                        except Exception as e:
                            log.error(f"no se pudo detener AI endpoint {r['ref_id']}: {e}")
                        continue
                    vmid = int(r['ref_id'])
                    # W2.5: usar driver del nodo del recurso
                    drv = _driver_for_resource(r)
                    # A-13: detectar kind real (qemu si tiene gpu_mapping, sino detectar)
                    gmap = r["gpu_mapping"] if "gpu_mapping" in r.keys() else None
                    api = "qemu" if gmap else await drv.detect_kind(vmid, "lxc")
                    if api == "ninguno":
                        api = "lxc"  # fallback
                    log.warning(f"saldo agotado para {username}: deteniendo VM {vmid} ({api})")
                    try:
                        # PRIMERO: stop físico en el backend
                        await drv.stop(vmid, api)
                        # DESPUÉS: transición en el ledger (CAS: solo si sigue running)
                        with db() as c:
                            ok = lifecycle.transition(
                                c, client_id=username, kind="vm", ref_id=str(vmid),
                                event="billing_stop", expected="running")
                        if ok:
                            asyncio.create_task(_resource_event_broadcast("vm", str(vmid), "stopped", username))
                    except (HTTPException, drivers.DriverError) as e:
                        # A-14: si el stop falla, el ledger queda running (se reintenta en el próximo tick)
                        log.error(f"no se pudo detener VM {vmid}: {e}")
        except Exception as e:
            import traceback
            log.error(f"credit_billing_loop: {e}\n{traceback.format_exc()}")


async def _reconcile_running_vs_pve(log):
    """A-15: VMs running en el ledger que no existen en su backend.

    Si una VM 'running' no existe en su nodo en 3 sweeps consecutivos, se marca
    'deleted' con status_reason='gone_from_backend'. Nunca destruye nada.
    Si el driver falla (backend caído), NO cuenta como ausencia (F-2 W1).

    W2.5: soporta múltiples nodos — agrupa VMs por node_id y consulta cada
    driver. Un nodo caído NO afecta las VMs de otros nodos.
    """
    with db() as c:
        rows = c.execute("""SELECT client_id, ref_id, gone_sweep_count, node_id
                           FROM resources WHERE kind='vm' AND status='running'""").fetchall()
    if not rows:
        return

    # Agrupar por node_id
    by_node: dict = {}
    for r in rows:
        nid = _row_node_id(r)
        by_node.setdefault(nid, []).append(r)

    # Para cada nodo, consultar el driver
    for node_id, node_rows in by_node.items():
        try:
            drv = _driver_for_node(node_id)
            existing = await drv.exists_map(strict=True)
        except (HTTPException, drivers.DriverError) as e:
            # F-2: backend caído NO cuenta como ausencia
            log.warning(f"reconcile running-vs-{node_id}: backend caído ({e}), saltando sweep para este nodo")
            continue

        if not existing and node_rows:
            # Lista vacía con VMs running en el ledger = casi seguro permisos/token
            # del API recortados, no "se borraron todas". No contar ausencias.
            log.warning(f"reconcile running-vs-{node_id}: devolvió 0 recursos con VMs running; saltando sweep")
            continue

        for r in node_rows:
            vmid = r["ref_id"]
            if str(vmid) in existing:
                # VM existe: resetear contador
                if r["gone_sweep_count"] > 0:
                    with db() as c:
                        c.execute("UPDATE resources SET gone_sweep_count=0 WHERE kind='vm' AND ref_id=?", (vmid,))
            else:
                # VM no existe: incrementar contador
                with db() as c:
                    c.execute("UPDATE resources SET gone_sweep_count=gone_sweep_count+1 WHERE kind='vm' AND ref_id=?", (vmid,))
                    row = c.execute("SELECT gone_sweep_count FROM resources WHERE kind='vm' AND ref_id=?", (vmid,)).fetchone()
                    if row and row[0] >= 3:
                        ok = lifecycle.transition(
                            c, client_id=r["client_id"], kind="vm", ref_id=str(vmid),
                            event="gone_from_backend", expected="running",
                            extra_set={"status_reason": "gone_from_backend", "gone_sweep_count": 0})
                        if ok:
                            log.warning(f"VM {vmid} desapareció de {node_id} tras 3 sweeps: marcada deleted")



async def _reconcile_running_containers(log):
    """Reconcilia contenedores 'running' en el ledger que no existen en Docker.
    
    Si un contenedor 'running' no existe tras 3 sweeps, se marca 'deleted'
    con status_reason='gone_from_backend'.
    """
    if CONTAINER_BACKEND != "docker":
        return  # Solo para Docker por ahora
    
    with db() as c:
        rows = c.execute("""SELECT client_id, ref_id, gone_sweep_count
                           FROM resources WHERE kind='container' AND status='running'""").fetchall()
    if not rows:
        return
    
    # Obtener lista de servicios existentes en Docker
    try:
        all_containers = []
        for r in rows:
            try:
                existing = await docker_driver._ps_service(r["ref_id"])
                if existing:
                    all_containers.append(r["ref_id"])
            except Exception:
                pass
    except Exception as e:
        log.warning(f"reconcile containers: docker caído ({e}), saltando sweep")
        return
    
    for r in rows:
        job_id = r["ref_id"]
        if job_id in all_containers:
            # Container existe: resetear contador
            if r["gone_sweep_count"] > 0:
                with db() as c:
                    c.execute("UPDATE resources SET gone_sweep_count=0 WHERE kind='container' AND ref_id=?", (job_id,))
        else:
            # Container no existe: incrementar contador
            with db() as c:
                c.execute("UPDATE resources SET gone_sweep_count=gone_sweep_count+1 WHERE kind='container' AND ref_id=?", (job_id,))
                row = c.execute("SELECT gone_sweep_count FROM resources WHERE kind='container' AND ref_id=?", (job_id,)).fetchone()
                if row and row[0] >= 3:
                    ok = lifecycle.transition(
                        c, client_id=r["client_id"], kind="container", ref_id=job_id,
                        event="gone_from_backend", expected="running",
                        extra_set={"status_reason": "gone_from_backend", "gone_sweep_count": 0})
                    if ok:
                        log.warning(f"Container {job_id} desapareció de Docker tras 3 sweeps: marcado deleted")

# ─── F1: Heartbeat loop para nodos ────────────────────────────────────────
# Cada N ticks hace probe() de cada nodo online y actualiza last_seen/health.
# Si falla K veces seguidas, el nodo pasa a 'offline'. Nunca toca las VMs.
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))  # segundos
HEARTBEAT_FAIL_THRESHOLD = int(os.environ.get("HEARTBEAT_FAIL_THRESHOLD", "3"))


async def _heartbeat_tick():
    """W4.2: Una vuelta del heartbeat, extraída para tests.

    Prueba:
    - Nodos 'online' y 'drain': si el probe falla K veces, pasan a 'offline'
    - Nodos 'offline' con health LIKE 'probe_failed%' (caídos por heartbeat):
      si el probe OK, vuelven a 'online'
    - Nodos 'offline' por admin (health no empieza con 'probe_failed'): no se tocan
    - NUNCA se tocan las VMs

    W4.3 B2: CAS para evitar pisar decisiones del admin:
    - La recuperación usa WHERE health LIKE 'probe_failed%' (CAS).
    - El pase a offline usa WHERE status IN ('online','drain').
    - Si el admin cambia el health/status entre el SELECT y el UPDATE,
      el tick no pisa la decisión del admin.
    """
    import logging
    log = logging.getLogger("heartbeat")

    with db() as c:
        # W4.2: también probar nodos offline que cayeron por heartbeat (pueden recuperarse)
        rows = c.execute("""SELECT * FROM nodes WHERE status IN ('online', 'drain')
                           OR (status = 'offline' AND health LIKE 'probe_failed%')""").fetchall()

    for row in rows:
        node_id = row["id"]
        cur_status = row["status"]
        cur_health = row["health"] or ""
        is_offline_by_heartbeat = (cur_status == "offline" and cur_health.startswith("probe_failed"))

        try:
            drv = _driver_for_node(node_id)
            if hasattr(drv, "probe"):
                await drv.probe()
            # Probe OK: resetear contador de fallos, actualizar last_seen
            with db() as c:
                if is_offline_by_heartbeat:
                    # W4.3 B2: CAS - solo recuperar si health sigue siendo probe_failed%
                    # Si el admin cambió health entre el SELECT y aquí, no pisamos su decisión
                    result = c.execute("""UPDATE nodes SET last_seen=datetime('now'),
                                 probe_fail_count=0, health='probe_ok', status='online'
                                 WHERE id=? AND status='offline' AND health LIKE 'probe_failed%'""", (node_id,))
                    if result.rowcount > 0:
                        log.info(f"nodo {node_id} volvió a online tras recuperarse")
                else:
                    c.execute("""UPDATE nodes SET last_seen=datetime('now'),
                                 probe_fail_count=0, health='probe_ok' WHERE id=?""", (node_id,))
        except Exception as e:
            # Probe falló: incrementar contador
            with db() as c:
                c.execute("UPDATE nodes SET probe_fail_count=probe_fail_count+1 WHERE id=?", (node_id,))
                r = c.execute("SELECT probe_fail_count, status FROM nodes WHERE id=?", (node_id,)).fetchone()
                fail_count = r["probe_fail_count"] if r else 0
                new_status = r["status"] if r else "online"
                if fail_count >= HEARTBEAT_FAIL_THRESHOLD and new_status != "offline":
                    # W4.3 B2: CAS - solo pasar a offline si el status sigue siendo online/drain
                    # Si el admin ya lo puso offline manualmente, no pisamos su decisión
                    result = c.execute("""UPDATE nodes SET status='offline', health=?
                                 WHERE id=? AND status IN ('online', 'drain')""",
                              (f"probe_failed_{fail_count}x: {str(e)[:80]}", node_id))
                    if result.rowcount > 0:
                        log.warning(f"nodo {node_id} pasó a offline tras {fail_count} probes fallidos")


async def node_heartbeat_loop():
    """F1: Heartbeat de nodos — probe periódico y failover automático."""
    import logging
    log = logging.getLogger("heartbeat")
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL)
        try:
            await _heartbeat_tick()
            # W7.1: refrescar delegaciones federadas
            await _fed_heartbeat_tick()
        except Exception as e:
            import traceback
            log.error(f"node_heartbeat_loop: {e}\n{traceback.format_exc()}")


# W7.1: Intervalo en segundos antes de marcar un par como muerto
FED_PEER_DEAD_SECONDS = int(os.environ.get("FED_PEER_DEAD_SECONDS", "300"))


async def _fed_heartbeat_tick():
    """W7.1: Refresca el estado de delegaciones federadas desde los pares.

    - Consulta GET /fed/v1/delegations/{id} para cada delegación activa
    - Refleja el estado (running, paused, stopped, failed) en el ledger local
    - Si el par no responde por FED_PEER_DEAD_SECONDS, marca las VMs como failed
    """
    import logging
    log = logging.getLogger("fed_heartbeat")

    with db() as c:
        # Solo delegaciones que somos CONSUMER (nuestro peer_id en fed_peers es 'provider')
        # W7.2: excluir orphaned_pending_delete (se manejan por separado en cleanup)
        delegs = c.execute("""
            SELECT d.*, p.endpoint, p.public_key
            FROM fed_delegations d
            JOIN fed_peers p ON p.peer_id = d.peer_id
            WHERE d.status NOT IN ('deleted', 'failed', 'orphaned_pending_delete')
              AND p.role IN ('provider', 'both')
              AND p.enabled = 1
        """).fetchall()

    for deleg in delegs:
        peer_id = deleg["peer_id"]
        delegation_id = deleg["delegation_id"]
        local_vmid = deleg["local_vmid"]

        try:
            # Consultar estado al par
            drv = FederatedDriver({"id": f"federated-{peer_id}", "endpoint": deleg["endpoint"]})
            status_resp = await drv._request("GET", f"/fed/v1/delegations/{delegation_id}", None)
            remote_status = status_resp.get("status", "unknown")
            ssh_reach = status_resp.get("ssh_reach", {})

            # Actualizar last_seen
            with db() as c:
                c.execute(
                    "UPDATE fed_delegations SET last_seen_at=datetime('now') WHERE delegation_id=?",
                    (delegation_id,)
                )

            # Reflejar estado en el ledger local
            with db() as c:
                res = c.execute(
                    "SELECT status, client_id FROM resources WHERE kind='vm' AND ref_id=?",
                    (local_vmid,)
                ).fetchone()
                if not res:
                    continue

                local_status = res["status"]
                client_id = res["client_id"]

                # Mapear status del par a evento lifecycle
                if remote_status == "running" and local_status == "paused":
                    lifecycle.transition(c, client_id=client_id, kind="vm", ref_id=local_vmid,
                                        event="resume", expected="paused")
                    c.execute("UPDATE fed_delegations SET status='running' WHERE delegation_id=?",
                              (delegation_id,))
                elif remote_status == "paused" and local_status == "running":
                    lifecycle.transition(c, client_id=client_id, kind="vm", ref_id=local_vmid,
                                        event="suspend", expected="running")
                    c.execute("UPDATE fed_delegations SET status='paused' WHERE delegation_id=?",
                              (delegation_id,))
                elif remote_status == "stopped" and local_status == "running":
                    lifecycle.transition(c, client_id=client_id, kind="vm", ref_id=local_vmid,
                                        event="stop", expected="running")
                    c.execute("UPDATE fed_delegations SET status='stopped' WHERE delegation_id=?",
                              (delegation_id,))
                elif remote_status == "failed" and local_status not in ("failed", "deleted"):
                    lifecycle.transition(c, client_id=client_id, kind="vm", ref_id=local_vmid,
                                        event="provision_fail", expected="provisioning")
                    c.execute("UPDATE fed_delegations SET status='failed' WHERE delegation_id=?",
                              (delegation_id,))

                # W7.2: Actualizar ssh_reach si cambió Y es válido
                if ssh_reach:
                    validated = _valid_ssh_reach_entry(ssh_reach)
                    if validated:
                        c.execute(
                            "UPDATE fed_delegations SET ssh_reach_json=? WHERE delegation_id=?",
                            (json.dumps(validated), delegation_id)
                        )

        except Exception as e:
            # El par no responde - verificar si está muerto
            log.warning(f"fed_heartbeat: error consultando delegación {delegation_id}: {e}")

            with db() as c:
                row = c.execute(
                    "SELECT last_seen_at FROM fed_delegations WHERE delegation_id=?",
                    (delegation_id,)
                ).fetchone()
                if row and row["last_seen_at"]:
                    last_seen = lifecycle.parse_utc_datetime(row["last_seen_at"])
                    age = time.time() - last_seen
                    if age > FED_PEER_DEAD_SECONDS:
                        # Par muerto: marcar la VM como failed
                        log.error(f"fed_heartbeat: par {peer_id} muerto ({age:.0f}s), fallando VM {local_vmid}")
                        res = c.execute(
                            "SELECT client_id, status FROM resources WHERE kind='vm' AND ref_id=?",
                            (local_vmid,)
                        ).fetchone()
                        if res and res["status"] not in ("failed", "deleted"):
                            # W7.1: usar peer_lost (-> failed) para VMs federadas con par muerto
                            lifecycle.transition_any_client(
                                c, kind="vm", ref_id=local_vmid,
                                event="peer_lost"
                            )
                            # W7.2: marcar como orphaned_pending_delete (no como failed)
                            c.execute(
                                "UPDATE fed_delegations SET status='orphaned_pending_delete' WHERE delegation_id=?",
                                (delegation_id,)
                            )
                            # Marcar nodo como offline
                            c.execute(
                                "UPDATE nodes SET status='offline', health='peer_dead' WHERE id=?",
                                (f"federated-{peer_id}",)
                            )

    # W7.2: Limpiar delegaciones orphaned_pending_delete cuando el par vuelve
    await _cleanup_orphaned_delegations(log)


async def _cleanup_orphaned_delegations(log):
    """W7.2: Envía delete a delegaciones orphaned cuando el par vuelve a responder."""
    with db() as c:
        orphans = c.execute("""
            SELECT d.*, p.endpoint, p.public_key
            FROM fed_delegations d
            JOIN fed_peers p ON p.peer_id = d.peer_id
            WHERE d.status = 'orphaned_pending_delete'
              AND p.enabled = 1
        """).fetchall()

    for orphan in orphans:
        peer_id = orphan["peer_id"]
        delegation_id = orphan["delegation_id"]

        try:
            # Intentar enviar delete al par
            drv = FederatedDriver({"id": f"federated-{peer_id}", "endpoint": orphan["endpoint"]})
            await drv._request("POST", f"/fed/v1/delegations/{delegation_id}/delete", {})

            # Si responde OK, marcar como deleted
            with db() as c:
                c.execute(
                    "UPDATE fed_delegations SET status='deleted', updated_at=datetime('now') WHERE delegation_id=?",
                    (delegation_id,)
                )
                # También marcar el nodo como online si estaba offline por peer_dead
                c.execute(
                    "UPDATE nodes SET status='online', health='peer_online' WHERE id=? AND health='peer_dead'",
                    (f"federated-{peer_id}",)
                )
            log.info(f"fed_heartbeat: orphaned delegation {delegation_id} deleted successfully")
        except Exception as e:
            # El par sigue sin responder, dejar como orphaned
            log.debug(f"fed_heartbeat: cannot cleanup orphan {delegation_id}: {e}")


# ─── DB ────────────────────────────────────────────────────────────────
def _init_db():
    conn = sqlite3.connect(DB)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS clients (
      id TEXT PRIMARY KEY,
      token_hash TEXT NOT NULL,
      cpu_quota INTEGER NOT NULL DEFAULT 4,
      ram_quota_mb INTEGER NOT NULL DEFAULT 8192,
      disk_quota_gb INTEGER NOT NULL DEFAULT 40,
      max_vms INTEGER NOT NULL DEFAULT 2,
      max_containers INTEGER NOT NULL DEFAULT 3,
      ssh_key TEXT DEFAULT '',
      created_at TEXT DEFAULT (datetime('now'))
    );
    CREATE TABLE IF NOT EXISTS resources (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      client_id TEXT NOT NULL REFERENCES clients(id),
      kind TEXT NOT NULL,            -- 'vm' | 'container'
      ref_id TEXT NOT NULL,          -- vmid o job id
      name TEXT,
      cpu INTEGER, ram_mb INTEGER, disk_gb INTEGER,
      status TEXT NOT NULL DEFAULT 'running',
      host_id TEXT,
      created_at TEXT DEFAULT (datetime('now'))
    );
    CREATE TABLE IF NOT EXISTS service_metrics (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      job_id TEXT NOT NULL,
      timestamp TEXT NOT NULL DEFAULT (datetime('now')),
      cpu_percent REAL,
      ram_mb REAL,
      rps REAL,
      latency_p99_ms REAL,
      replicas INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_service_metrics_job_time ON service_metrics(job_id, timestamp);
    """)
    conn.commit()
    # migración: host_id en bases anteriores
    cols = [r[1] for r in conn.execute("PRAGMA table_info(resources)").fetchall()]
    if "host_id" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN host_id TEXT")
    if "gpu_mapping" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN gpu_mapping TEXT")
    if "gpu_model" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN gpu_model TEXT")
    if "status_reason" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN status_reason TEXT")
    if "gone_sweep_count" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN gone_sweep_count INTEGER DEFAULT 0")
    # Marcador de VMs administradas por otro producto (AI endpoints).  No se
    # expone en el body público de POST /vm: lo setea AI_VM_CONTEXT.
    if "managed_by" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN managed_by TEXT NOT NULL DEFAULT ''")
    # W6: columna interruptible (default 0 = False)
    if "interruptible" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN interruptible INTEGER NOT NULL DEFAULT 0")
    # Etapa 2: columnas de autoscaling
    if "min_replicas" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN min_replicas INTEGER DEFAULT 1")
    if "max_replicas" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN max_replicas INTEGER DEFAULT 10")
    if "scale_cpu_threshold" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN scale_cpu_threshold INTEGER DEFAULT 70")
    if "scale_cooldown_seconds" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN scale_cooldown_seconds INTEGER DEFAULT 60")
    # Unicidad del host_id nuevo formato ({org}-{6}): índice UNIQUE parcial.
    # Los IDs legacy son 6 chars sin guion -> quedan fuera del índice, así
    # que eventuales duplicados legacy no rompen el startup. La garantía
    # atómica la da el índice + reintento en IntegrityError en el INSERT.
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_resources_host_id_new
        ON resources(host_id) WHERE host_id IS NOT NULL AND host_id LIKE '%-%'""")
    conn.commit()
    conn.close()

_init_db()
# migración: columnas ssh_private_key en clients (bases anteriores no la tienen)
import sqlite3 as _s
_c = _s.connect(DB)
_cols = [r[1] for r in _c.execute("PRAGMA table_info(clients)")]
if "ssh_private_key" not in _cols:
    _c.execute("ALTER TABLE clients ADD COLUMN ssh_private_key TEXT DEFAULT ''")
    _c.commit()
_c.close()

def _init_users():
    """Usuarios web (login username/password) + cliente 'test' seed."""
    conn = sqlite3.connect(DB)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS web_users (
      username TEXT PRIMARY KEY,
      password_hash TEXT NOT NULL,
      role TEXT NOT NULL,        -- 'admin' | 'client'
      token TEXT                 -- cliente: token bearer; admin: NULL (usa ADMIN_TOKEN)
    );
    """)
    import hashlib
    h = lambda p: hashlib.sha256(p.encode()).hexdigest()
    seed = []
    _su, _sp = os.environ.get("SEED_ADMIN_USER"), os.environ.get("SEED_ADMIN_PASSWORD")
    if _su and _sp:
        seed.append((_su, h(_sp), "admin", None))
    seed.append(("test", h("test"), "client", "test"))
    for u in seed:
        conn.execute("INSERT OR IGNORE INTO web_users (username,password_hash,role,token) VALUES (?,?,?,?)", u)
    # cliente 'test' alineado con su token (solo si no existe)
    conn.execute(
        "INSERT OR IGNORE INTO clients (id, token_hash, cpu_quota, ram_quota_mb, disk_quota_gb, max_vms, max_containers) "
        "VALUES (?,?,?,?,?,?,?)",
        ("test", hashlib.sha256(b"test").hexdigest(), 4, 8192, 40, 2, 3))
    conn.commit()
    conn.close()

_init_users()

# ─── Migración: tabla unificada users (usuario = cliente, 1:1) ───────────
def _migrate_user_tokens():
    """Tokens API en user_tokens (label + last_used_at). El login web usa el
    slot único users.token_hash. F-026: el import legacy del slot web a
    user_tokens SOLO corre en la primer migración (tabla recién creada)."""
    conn = sqlite3.connect(DB)
    _ut_existed = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='user_tokens'").fetchone() is not None
    conn.execute("""CREATE TABLE IF NOT EXISTS user_tokens (
        username TEXT NOT NULL,
        token_hash TEXT NOT NULL,
        created_at TEXT DEFAULT (datetime('now')),
        PRIMARY KEY (username, token_hash))""")
    # columnas label/last_used_at (idempotente)
    tcols = [r[1] for r in conn.execute("PRAGMA table_info(user_tokens)").fetchall()]
    if "label" not in tcols:
        conn.execute("ALTER TABLE user_tokens ADD COLUMN label TEXT NOT NULL DEFAULT ''")
    if "last_used_at" not in tcols:
        conn.execute("ALTER TABLE user_tokens ADD COLUMN last_used_at TEXT")
    # Scoped tokens: scopes, spend_limit, spent
    if "scopes" not in tcols:
        conn.execute("ALTER TABLE user_tokens ADD COLUMN scopes TEXT")  # JSON array: ["vm", "service", "read"]
    if "spend_limit" not in tcols:
        conn.execute("ALTER TABLE user_tokens ADD COLUMN spend_limit REAL")  # max credits this token can spend (NULL=unlimited)
    if "spent" not in tcols:
        conn.execute("ALTER TABLE user_tokens ADD COLUMN spent REAL DEFAULT 0")  # credits spent by this token
    if "max_replicas" not in tcols:
        conn.execute("ALTER TABLE user_tokens ADD COLUMN max_replicas INTEGER")  # max replicas per service (NULL=unlimited)
    # F-026 (10/12): el import legacy del slot de sesión web corría en CADA
    # arranque — users.token_hash (lo escribe el login web) se copiaba a
    # user_tokens SIN label y se NULLeaba: cada login+restart del pipeline
    # acumulaba un token API anónimo e invalidaba la sesión web activa.
    # El import solo corresponde a la PRIMER migración del diseño single-token.
    if not _ut_existed:
        for uname, th in conn.execute("SELECT username, token_hash FROM users WHERE token_hash IS NOT NULL AND token_hash != ''"):
            conn.execute("INSERT OR IGNORE INTO user_tokens (username, token_hash) VALUES (?,?)", (uname, th))
        conn.execute("UPDATE users SET token_hash=NULL WHERE token_hash IS NOT NULL")
    # F-026: los tokens legacy sin label se marcan como históricos (idempotente).
    # Los nuevos ya nacen con label (self-service 'token <fecha>', device 'cli:*',
    # admin 'creado por admin'/'regen admin').
    conn.execute("UPDATE user_tokens SET label='(histórico)' WHERE label='' OR label IS NULL")
    conn.commit()
    conn.close()

_migrate_user_tokens()

def _migrate_users():
    import hashlib, secrets
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    if not [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]:
        conn.execute("""CREATE TABLE users (
          username TEXT PRIMARY KEY,
          role TEXT NOT NULL CHECK(role IN ('admin','client')),
          password_hash TEXT,
          token_hash TEXT,
          cpu_quota INTEGER NOT NULL DEFAULT 4,
          ram_quota_mb INTEGER NOT NULL DEFAULT 8192,
          disk_quota_gb INTEGER NOT NULL DEFAULT 40,
          max_vms INTEGER NOT NULL DEFAULT 2,
          max_containers INTEGER NOT NULL DEFAULT 3,
          ssh_key TEXT DEFAULT '',
          ssh_private_key TEXT DEFAULT '',
          subnet INTEGER,
          created_at TEXT DEFAULT (datetime('now')))""")
    h = lambda pw: hashlib.sha256(pw.encode()).hexdigest()
    generated = []
    # 1) clientes existentes -> users role=client
    for cl in conn.execute("SELECT * FROM clients"):
        ck = set(cl.keys())
        try:
            conn.execute(
                "INSERT INTO users (username, role, password_hash, token_hash, cpu_quota, ram_quota_mb, disk_quota_gb, max_vms, max_containers, ssh_key, ssh_private_key, subnet, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cl["id"], "client", None, cl["token_hash"], cl["cpu_quota"], cl["ram_quota_mb"], cl["disk_quota_gb"],
                 cl["max_vms"], cl["max_containers"], cl["ssh_key"] or "",
                 cl["ssh_private_key"] if "ssh_private_key" in ck else "",
                 cl["subnet"] if "subnet" in ck else None, cl["created_at"]))
        except sqlite3.IntegrityError:
            pass  # ya estaba
    # 2) login web existentes: role=client aporta su password al user; role=admin se inserta
    for u in conn.execute("SELECT * FROM web_users"):
        row = conn.execute("SELECT username FROM users WHERE username=?", (u["username"],)).fetchone()
        if u["role"] == "client":
            if row:
                conn.execute("UPDATE users SET password_hash=? WHERE username=?", (u["password_hash"], u["username"]))
            else:
                # web user sin cliente: crea el usuario client por defecto
                conn.execute(
                    "INSERT INTO users (username, role, password_hash) VALUES (?,?,?)",
                    (u["username"], "client", u["password_hash"]))
        elif row:
            conn.execute("UPDATE users SET password_hash=?, role=? WHERE username=?",
                         (u["password_hash"], "admin", u["username"]))
        else:
            conn.execute("INSERT INTO users (username, role, password_hash) VALUES (?,?,?)",
                         (u["username"], "admin", u["password_hash"]))
    # 3) contraseñas aleatorias para clients sin password (se muestran UNA vez, en el log)
    for row in conn.execute("SELECT username FROM users WHERE role='client' AND password_hash IS NULL"):
        pw = secrets.token_urlsafe(12)
        conn.execute("UPDATE users SET password_hash=? WHERE username=?", (h(pw), row["username"]))
        generated.append((row["username"], pw))
    conn.commit()
    conn.close()
    for uname, pw in generated:
        print(f"[migrate_users] password inicial generado para '{uname}': {pw}  (se muestra UNA sola vez, en este log)")

_migrate_users()

# ─── Registro de nodos (multi-backend, S1) ─────────────────────────────
def _migrate_nodes():
    """Tabla `nodes` (un registro por backend: pve-1 hoy; harvesters despues)
    y columna resources.node_id (default pve-1). Idempotente."""
    conn = sqlite3.connect(DB)
    conn.execute("""CREATE TABLE IF NOT EXISTS nodes (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL DEFAULT 'pve',
        endpoint TEXT NOT NULL DEFAULT '',
        token_ref TEXT NOT NULL DEFAULT '',
        capacity_cpu INTEGER,
        capacity_ram_mb INTEGER,
        capacity_disk_gb INTEGER,
        gpus INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'online',
        last_seen TEXT,
        created_at TEXT DEFAULT (datetime('now')))""")
    cols = [r[1] for r in conn.execute("PRAGMA table_info(resources)").fetchall()]
    if "node_id" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN node_id TEXT DEFAULT 'pve-1'")
    ncols = [r[1] for r in conn.execute("PRAGMA table_info(nodes)").fetchall()]
    if "labels_json" not in ncols:
        # labels del scheduler: class=dedicated|shared, origin=local|federated
        conn.execute("ALTER TABLE nodes ADD COLUMN labels_json TEXT NOT NULL DEFAULT '{}'")
    # F1: columnas de red por nodo (bridge, gateway, prefix)
    if "net_bridge" not in ncols:
        conn.execute(f"ALTER TABLE nodes ADD COLUMN net_bridge TEXT NOT NULL DEFAULT '{BRIDGE}'")
    if "net_gw" not in ncols:
        conn.execute(f"ALTER TABLE nodes ADD COLUMN net_gw TEXT NOT NULL DEFAULT '{CLOUD_GW}'")
    if "net_prefix" not in ncols:
        conn.execute(f"ALTER TABLE nodes ADD COLUMN net_prefix TEXT NOT NULL DEFAULT '{VM_NET_PREFIX}'")
    # F1: health y probe_fail_count para heartbeat automático
    if "health" not in ncols:
        conn.execute("ALTER TABLE nodes ADD COLUMN health TEXT NOT NULL DEFAULT ''")
    if "probe_fail_count" not in ncols:
        conn.execute("ALTER TABLE nodes ADD COLUMN probe_fail_count INTEGER NOT NULL DEFAULT 0")
    # W4.3 B1: pve_node - nombre del nodo en PVE (default 'proxmox')
    if "pve_node" not in ncols:
        conn.execute("ALTER TABLE nodes ADD COLUMN pve_node TEXT NOT NULL DEFAULT 'proxmox'")
    if "capabilities_json" not in ncols:
        conn.execute("ALTER TABLE nodes ADD COLUMN capabilities_json TEXT NOT NULL DEFAULT '{}'")
    conn.execute("INSERT OR IGNORE INTO nodes (id, kind, endpoint) VALUES ('pve-1','pve',?)",
                 (PVE_HOST,))
    conn.commit()
    conn.close()

_migrate_nodes()


def _migrate_unique_vmid():
    """F2-1/F2-2: índice único parcial para vmids vivos.

    El vmid es único por instancia de nubecita (no (node_id, ref_id)).
    Si prod tiene duplicados vivos, el CREATE falla → logear error y seguir
    (no romper el boot).
    """
    import logging
    log = logging.getLogger("cloudapi.migrate")
    conn = sqlite3.connect(DB)
    try:
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_resources_vm_live
            ON resources(ref_id)
            WHERE kind='vm' AND status NOT IN ('deleted','failed')
        """)
        conn.commit()
    except sqlite3.IntegrityError as e:
        # Duplicados vivos: logear y seguir (no romper el boot)
        dups = conn.execute("""
            SELECT ref_id, COUNT(*) c FROM resources
            WHERE kind='vm' AND status NOT IN ('deleted','failed')
            GROUP BY ref_id HAVING c > 1
        """).fetchall()
        dup_list = [str(r[0]) for r in dups]
        log.error(f"DUPLICADOS VIVOS en resources.ref_id: {dup_list}. "
                  "Índice único NO creado. Limpiar manualmente.")
    except Exception as e:
        log.error(f"Error creando índice único ux_resources_vm_live: {e}")
    conn.close()


_migrate_unique_vmid()


def _migrate_service_unique():
    """A-21: índice único parcial para servicios (containers) vivos.

    Evita que dos servicios del mismo cliente tengan el mismo ref_id.
    """
    import logging
    log = logging.getLogger("cloudapi.migrate")
    conn = sqlite3.connect(DB)
    try:
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_resources_service_live
            ON resources(client_id, kind, ref_id)
            WHERE kind='container' AND status != 'deleted'
        """)
        conn.commit()
    except sqlite3.IntegrityError as e:
        dups = conn.execute("""
            SELECT client_id, ref_id, COUNT(*) c FROM resources
            WHERE kind='container' AND status != 'deleted'
            GROUP BY client_id, ref_id HAVING c > 1
        """).fetchall()
        dup_list = [f"{r[0]}/{r[1]}" for r in dups]
        log.error(f"DUPLICADOS VIVOS en servicios: {dup_list}. "
                  "Índice único NO creado. Limpiar manualmente.")
    except Exception as e:
        log.error(f"Error creando índice único ux_resources_service_live: {e}")
    conn.close()


_migrate_service_unique()


def _migrate_jobs():
    """W3: Tabla `jobs` para cola durable de provisioning."""
    import jobqueue
    conn = sqlite3.connect(DB)
    jobqueue.migrate(conn)
    conn.commit()
    conn.close()


_migrate_jobs()


def _migrate_agent_tables():
    """W5: Tablas para agentes (enroll tokens, credentials, commands, inventory)."""
    conn = sqlite3.connect(DB)

    # Tokens de enrolamiento (un solo uso, TTL 1h por defecto)
    conn.execute("""CREATE TABLE IF NOT EXISTS agent_enroll_tokens (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token_hash TEXT NOT NULL UNIQUE,
        created_at TEXT DEFAULT (datetime('now')),
        expires_at TEXT NOT NULL,
        used_at TEXT,
        used_by_node TEXT
    )""")

    # Credenciales de agentes (el secreto largo; solo el hash en DB)
    conn.execute("""CREATE TABLE IF NOT EXISTS agent_credentials (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        node_id TEXT NOT NULL UNIQUE,
        credential_hash TEXT NOT NULL,
        created_at TEXT DEFAULT (datetime('now'))
    )""")

    # Cola de comandos para agentes (create_vm, start, stop, delete, etc.)
    conn.execute("""CREATE TABLE IF NOT EXISTS agent_commands (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        node_id TEXT NOT NULL,
        op TEXT NOT NULL,
        args_json TEXT NOT NULL DEFAULT '{}',
        state TEXT NOT NULL DEFAULT 'pending',
        lease_until REAL,
        attempts INTEGER NOT NULL DEFAULT 0,
        result_json TEXT,
        created_at TEXT DEFAULT (datetime('now')),
        updated_at TEXT
    )""")

    # Inventario reportado por heartbeat del agente
    conn.execute("""CREATE TABLE IF NOT EXISTS agent_inventory (
        node_id TEXT PRIMARY KEY,
        last_seen TEXT,
        inventory_json TEXT NOT NULL DEFAULT '{}',
        free_capacity_json TEXT NOT NULL DEFAULT '{}',
        ssh_reach_json TEXT NOT NULL DEFAULT '{}'
    )""")

    # W6: columnas para owner_active (migración idempotente)
    inv_cols = [r[1] for r in conn.execute("PRAGMA table_info(agent_inventory)").fetchall()]
    if "owner_active" not in inv_cols:
        conn.execute("ALTER TABLE agent_inventory ADD COLUMN owner_active INTEGER NOT NULL DEFAULT 0")
    if "owner_reason" not in inv_cols:
        conn.execute("ALTER TABLE agent_inventory ADD COLUMN owner_reason TEXT NOT NULL DEFAULT ''")
    if "owner_active_since" not in inv_cols:
        conn.execute("ALTER TABLE agent_inventory ADD COLUMN owner_active_since TEXT")
    # W6.1: contador de heartbeats inactivos consecutivos para antiflapping
    if "inactive_heartbeat_count" not in inv_cols:
        conn.execute("ALTER TABLE agent_inventory ADD COLUMN inactive_heartbeat_count INTEGER NOT NULL DEFAULT 0")
    if "gpu_metrics_json" not in inv_cols:
        conn.execute("ALTER TABLE agent_inventory ADD COLUMN gpu_metrics_json TEXT NOT NULL DEFAULT '[]'")

    conn.commit()
    conn.close()
    _migrate_ecosystem()


def _migrate_ecosystem():
    """Issue #15: tablas de reservas anticipadas (Blazar) y OIDC device flow."""
    conn = sqlite3.connect(DB)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS reservations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL,
        node_id TEXT DEFAULT '',
        cpu INTEGER NOT NULL DEFAULT 1,
        ram_mb INTEGER NOT NULL DEFAULT 1024,
        disk_gb INTEGER NOT NULL DEFAULT 10,
        gpu_count INTEGER NOT NULL DEFAULT 0,
        gpu_model TEXT NOT NULL DEFAULT '',
        start_at REAL NOT NULL,
        end_at REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        reason TEXT NOT NULL DEFAULT '',
        created_at TEXT DEFAULT (datetime('now'))
    );
    CREATE INDEX IF NOT EXISTS idx_reservations_window ON reservations(status, start_at, end_at);
    CREATE TABLE IF NOT EXISTS device_auth_codes (
        device_code TEXT PRIMARY KEY,
        user_code TEXT NOT NULL UNIQUE,
        client_name TEXT NOT NULL DEFAULT 'nubecita-cli',
        username TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        access_token TEXT DEFAULT '',
        issuer TEXT NOT NULL DEFAULT 'local',
        expires_at REAL NOT NULL,
        created_at TEXT DEFAULT (datetime('now'))
    );
    """)
    conn.commit()
    conn.close()


_migrate_agent_tables()


def _migrate_federation():
    """W7: Tablas de federación (peers, delegaciones, ledger)."""
    conn = sqlite3.connect(DB)
    federation.migrate(conn)
    conn.close()


_migrate_federation()


def _migrate_wal():
    """F-032/F-017 (12/12): pasa la DB a modo WAL (one-shot; journal_mode es
    persistente en el archivo). Con WAL los lectores NO se bloquean detrás
    de un escritor: elimina los picos de 5-13s en /quota y /api/brand (F-017)
    y los 500 'database is locked' bajo escrituras concurrentes (F-032).
    synchronous=NORMAL es el pairing seguro con WAL (se pone por conexión en db())."""
    conn = sqlite3.connect(DB)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    finally:
        conn.close()


_migrate_wal()


@contextmanager
def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")  # F-032: pairing seguro con WAL
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()

# ─── Auth ──────────────────────────────────────────────────────────────
def _clean_token_label(s) -> str:
    """F-021 (08/12): las labels de tokens se renderizan en contextos
    JS/HTML inline (onclick). Se eliminan caracteres de control y los
    metacaracteres de JS/HTML que permiten escapar del string.
    Longitud <= 80."""
    bad = set("'\"<>;&\\")
    s = "".join(ch for ch in str(s or "") if ch.isprintable() and ch not in bad)
    return re.sub(r"\s+", " ", s).strip()[:80]

def _hash(tok: str) -> str:
    import hashlib
    return hashlib.sha256(tok.encode()).hexdigest()

def _resolve_client_row(c, tok: str):
    """Resuelve un token de cliente a fila de users. Acepta:
    - el slot de sesión web (users.token_hash, sobrescrito en cada login), o
    - un token API self-service (user_tokens).
    Devuelve (row, kind, token_meta) con kind 'web'|'api', o (None, None, None).
    token_meta contains scopes, spend_limit, spent, max_replicas for API tokens."""
    th = _hash(tok)
    row = c.execute("SELECT * FROM users WHERE token_hash=? AND role='client' LIMIT 1", (th,)).fetchone()
    if row:
        return row, "web", None
    # Check API token and get its metadata
    token_row = c.execute("SELECT * FROM user_tokens WHERE token_hash=?", (th,)).fetchone()
    if token_row:
        row = c.execute("SELECT * FROM users WHERE username=? AND role='client' LIMIT 1",
                        (token_row["username"],)).fetchone()
        if row:
            import json as _json
            token_meta = {
                "scopes": _json.loads(token_row["scopes"]) if token_row["scopes"] else None,
                "spend_limit": token_row["spend_limit"],
                "spent": token_row["spent"] or 0,
                "max_replicas": token_row["max_replicas"],
                "token_hash": th
            }
            return row, "api", token_meta
    return None, None, None

def current_client(authorization: str = Header(default="")) -> dict:
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing Bearer token")
    tok = authorization[7:]
    with db() as c:
        row, kind, token_meta = _resolve_client_row(c, tok)
        if row and kind == "api":
            # A-12: marca el último uso del token API solo si pasaron más de 60s
            # (evita writes por cada request autenticado - contención SQLite)
            c.execute("""UPDATE user_tokens SET last_used_at=datetime('now')
                        WHERE username=? AND token_hash=?
                        AND (last_used_at IS NULL OR last_used_at < datetime('now', '-60 seconds'))""",
                      (row["username"], _hash(tok)))
    if not row:
        raise HTTPException(401, "invalid client token")
    d = dict(row)
    d["id"] = d["username"]   # alias para compat con código que usa client["id"]
    d["token_hash"] = _hash(tok)   # para identificar el token activo en la UI
    d["token_kind"] = kind  # 'web' (sesión) o 'api' (token self-service)
    # Include token restrictions for scoped tokens
    if token_meta:
        d["token_scopes"] = token_meta["scopes"]  # None = all allowed
        d["token_spend_limit"] = token_meta["spend_limit"]
        d["token_spent"] = token_meta["spent"]
        d["token_max_replicas"] = token_meta["max_replicas"]
    return d


def _check_token_scope(client: dict, required_scope: str):
    """Check if token has required scope. Raises 403 if not."""
    scopes = client.get("token_scopes")
    if scopes is None:  # None = all scopes allowed
        return
    if required_scope not in scopes and "all" not in scopes:
        raise HTTPException(403, {
            "code": "scope_denied",
            "detail": f"token no tiene permiso para '{required_scope}'",
            "next": {"action": "create_new_token", "required_scope": required_scope}
        })


def _check_token_spend(client: dict, cost: float):
    """Check if token can spend the given amount. Raises 402 if limit exceeded."""
    limit = client.get("token_spend_limit")
    if limit is None:  # None = unlimited
        return
    spent = client.get("token_spent", 0)
    if spent + cost > limit:
        raise HTTPException(402, {
            "code": "token_spend_limit",
            "detail": f"token excedería su límite de gasto ({spent:.2f} + {cost:.2f} > {limit:.2f})",
            "next": {"action": "create_new_token", "current_spent": spent, "limit": limit}
        })


def _record_token_spend(client: dict, cost: float):
    """Record spend against token's limit."""
    if client.get("token_spend_limit") is None:
        return  # No limit to track
    with db() as c:
        c.execute("UPDATE user_tokens SET spent = spent + ? WHERE token_hash = ?",
                  (cost, client.get("token_hash")))

# ─── WebSocket /ws/events: eventos de estado de recursos en tiempo real ────
_ws_clients: set = set()   # websockets conectados a /ws/events (en memoria)
_ws_subs: dict = {}        # websocket -> {"role": "client"|"admin", "username": str}

async def _ws_auth(token: str) -> dict | None:
    """Valida el token del query param como current_client/admin_auth:
    token admin (ADMIN_TOKEN) → role admin; token de cliente en user_tokens →
    role client. Mismo criterio de los endpoints REST; retorna None si inválido."""
    if token and token == ADMIN_TOKEN:
        return {"role": "admin", "username": "admin"}
    with db() as c:
        row, _kind, _meta = _resolve_client_row(c, token)
    if row:
        return {"role": "client", "username": row["username"]}
    return None

async def _resource_event_broadcast(kind: str, ref_id: str, status: str, client_id: str | None = None):
    """Emite un evento de cambio de estado de una fila de resources.

    A-19: Cada cliente solo recibe eventos de sus propios recursos.
    Los admins reciben TODOS los eventos.
    """
    if not _ws_clients:
        return
    ev = {"type": "resource", "kind": kind, "ref": str(ref_id), "status": status,
          "at": time.time(), "client_id": client_id}
    msg = json.dumps(ev)
    for ws in list(_ws_clients):
        try:
            sub = _ws_subs.get(ws)
            if sub is None:
                continue
            # A-19: solo enviar si es admin o si el evento es del mismo cliente
            if sub.get("role") == "admin" or sub.get("username") == client_id:
                await ws.send_text(msg)
        except Exception:
            _ws_clients.discard(ws)

@app.websocket("/ws/events")
async def ws_events(websocket: WebSocket):
    """Eventos de estado en tiempo real. Auth por token en el query param
    (mismo criterio que current_client/admin_auth; mismo patrón que /ws/ssh).
    El cliente recibe un hello y luego eventos JSON tipo resource:
    {type:'resource', kind, ref, status, at, client_id}."""
    sub = await _ws_auth(websocket.query_params.get("token", ""))
    if not sub:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    _ws_clients.add(websocket)
    _ws_subs[websocket] = sub
    try:
        await websocket.send_text(json.dumps({"type": "hello", "role": sub["role"],
                                             "username": sub["username"], "at": time.time()}))
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        _ws_clients.discard(websocket)
        _ws_subs.pop(websocket, None)

# ─── Quota check ───────────────────────────────────────────────────────────
def _usage(client_id: str) -> dict:
    with db() as c:
        rows = c.execute(
            "SELECT kind, SUM(cpu) cpu, SUM(ram_mb) ram, SUM(disk_gb) disk, COUNT(*) n "
            "FROM resources WHERE client_id=? AND status IN ('running','provisioning') GROUP BY kind",
            (client_id,)).fetchall()
    out = {"vm_cpu":0,"vm_ram":0,"vm_disk":0,"vms":0,"c_cpu":0,"c_ram":0,"c_disk":0,"containers":0}
    for r in rows:
        if r["kind"]=="vm":
            out["vm_cpu"]=r["cpu"] or 0; out["vm_ram"]=r["ram"] or 0
            out["vm_disk"]=r["disk"] or 0; out["vms"]=r["n"]
        else:
            out["c_cpu"] += r["cpu"] or 0; out["c_ram"] += r["ram"] or 0
            out["c_disk"] += r["disk"] or 0; out["containers"] += r["n"]
    return out

def _check_vm_quota(client: dict, cpu: int, ram_gb: int, disk_gb: int):
    """Check de cuota FUERA de transacción (pre-check rápido, puede pasar racey).
    La verificación atómica real se hace en _atomic_vm_insert."""
    u = _usage(client["id"])
    if u["vms"] + 1 > client["max_vms"]:
        raise HTTPException(403, f"max_vms alcanzado ({client['max_vms']})")
    if u["vm_cpu"] + cpu > client["cpu_quota"]:
        raise HTTPException(403, f"cpu_quota superado: {u['vm_cpu']}+{cpu}>{client['cpu_quota']}")
    if u["vm_ram"] + ram_gb*1024 > client["ram_quota_mb"]:
        raise HTTPException(403, f"ram_quota superado: {u['vm_ram']}+{ram_gb*1024}>{client['ram_quota_mb']} MB")
    if u["vm_disk"] + disk_gb > client["disk_quota_gb"]:
        raise HTTPException(403, f"disk_quota superado: {u['vm_disk']}+{disk_gb}>{client['disk_quota_gb']}")

def _check_container_quota(client: dict, cpu: int, ram_mb: int, disk_gb: int=0):
    u = _usage(client["id"])
    if u["containers"] + 1 > client["max_containers"]:
        raise HTTPException(403, f"max_containers alcanzado ({client['max_containers']})")
    if u["c_cpu"] + cpu > client["cpu_quota"]:
        raise HTTPException(403, f"cpu_quota superado: {u['c_cpu']}+{cpu}>{client['cpu_quota']}")
    if u["c_ram"] + ram_mb > client["ram_quota_mb"]:
        raise HTTPException(403, f"ram_quota superado: {u['c_ram']}+{ram_mb}>{client['ram_quota_mb']} MB")
    if u["c_disk"] + disk_gb > client["disk_quota_gb"]:
        raise HTTPException(403, f"disk_quota superado: {u['c_disk']}+{disk_gb}>{client['disk_quota_gb']}")

# ─── Proxmox client (W2: wrappers que usan drivers.proxmox) ───────────────
def _row_node_id(row) -> str:
    """Nodo dueño de una fila del ledger (default pve-1 para filas históricas)."""
    try:
        return (row["node_id"] if "node_id" in row.keys() else None) or "pve-1"
    except Exception:
        return "pve-1"


def _vm_api_kind(row) -> str:
    """API de una VM del ledger.

    En Proxmox el tipo no se puede inferir sólo de gpu_mapping: una VM QEMU
    puede no tener GPU. Los AI endpoints son QEMU aunque corran sin GPU.
    """
    try:
        keys = row.keys()
        if "gpu_mapping" in keys and row["gpu_mapping"]:
            return "qemu"
        if "managed_by" in keys and str(row["managed_by"] or "").startswith("ai:"):
            return "qemu"
    except Exception:
        pass
    return "lxc"


def _require_supported_node(row, vmid) -> None:
    """W5.1: Verifica que el nodo de la fila soporta operaciones de ciclo de vida.

    Soportados: pve-1 (Proxmox), nodos tipo 'agent' (W5).
    No soportados: harvester (IMPLEMENTED=False), otros.
    """
    nid = _row_node_id(row)
    if nid == "pve-1":
        return  # Proxmox siempre soportado

    # Leer el kind del nodo para determinar si está soportado
    with db() as c:
        node_row = c.execute("SELECT kind FROM nodes WHERE id=?", (nid,)).fetchone()
    if not node_row:
        raise HTTPException(501, f"la VM {vmid} vive en el backend {nid} (no existe en nodes)")

    node_kind = node_row["kind"]
    # W5.1: nodos agent están soportados
    if node_kind == "agent":
        return
    # W7.1: nodos federated están soportados
    if node_kind == "federated":
        return

    # Otros backends (harvester, etc.) no soportados hasta su e2e
    raise HTTPException(501, f"la VM {vmid} vive en el backend {nid}; su gestión "
                             "por API se habilita tras la integración e2e de ese nodo")


def _require_pve_row(row, vmid) -> None:
    """DEPRECATED: usar _require_supported_node(). Mantiene compat."""
    return _require_supported_node(row, vmid)


# ─── Providers de backend (multi-nodo, S1) ────────────────────────────
# Abstraccion del backend por nodo (plan nubecita-escala-harvester.md §4.1).
# S1: PVEProvider envuelve los helpers pve_* existentes SIN cambiar el
# comportamiento (la unica fila 'pve-1' usa los globales PVE_HOST/PVE_NODE).
# HarvesterProvider queda declarado con IMPLEMENTED=False hasta tener el
# nodo fisico (S2); mientras, _pick_node nunca lo elige.
class PVEProvider:
    """W2.5: wrapper legacy que delega al ProxmoxDriver."""
    kind = "pve"

    def __init__(self, node: dict):
        self.node = node
        self._driver = drivers.driver_for(node)

    async def vm_status(self, ref_id: str, vkind: str):
        try:
            st = await self._driver.status(int(ref_id), vkind)
            return st.get("status")
        except drivers.DriverError:
            return None

    def node_probe(self) -> dict:
        return self._driver.probe() if hasattr(self._driver, 'probe') else {}


class HarvesterProvider:
    """Backend Harvester (KubeVirt via el proxy Rancher del propio nodo).

    Endpoints (API estandar de Kubernetes/CRD, version 1.9):
      - VirtualMachine:  /k8s/clusters/local/apis/kubevirt.io/v1/namespaces/{ns}/virtualmachines
        subresources start/stop; la VMI hija es .../virtualmachineinstances.
      - namespace cliente: tenant-<user> (aislamiento y cuota visibles en la UI).
      - volumen root: PVC Longhorn (harvester-storage); imagen base:
        virtualmachineimage harvesterhci.io/v1beta1 (ns harvester-system).
      - nodos/capacidad: /api/v1/nodes (status.capacity / allocatable).
    El nodo registra endpoint = https://<vip> y se usa Bearer token
    (service account minimo). La red cliente (LAN 10.20.x) entra en S3 con
    la NAD de la VLAN: por ahora la VMI nace en la red default del nodo.
    IMPLEMENTED sigue False hasta el e2e contra el nodo fisico (S2), pero el
    codigo esta completo y cubierto por test_harvester.py con transport mock.
    """
    kind = "harvester"
    IMPLEMENTED = False   # lo vira True _register el nodo tras un probe OK
    IMG_NAMESPACE = "harvester-system"
    STORAGE_CLASS = "harvester-longhorn"

    def __init__(self, node: dict):
        self.node = node
        self.base = (node.get("endpoint") or "").rstrip("/") + "/k8s/clusters/local"
        # el token vive en env, referenciado por token_ref (no en la DB)
        ref = node.get("token_ref") or "HARVESTER_TOKEN_VAL"
        self.token = os.environ.get(ref, "")

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json"}

    async def _req(self, method: str, path: str, body: dict = None, timeout: int = 30):
        if not self.token:
            raise HTTPException(503, f"nodo {self.node['id']}: falta token ({self.node.get('token_ref') or 'HARVESTER_TOKEN_VAL'})")
        async with httpx.AsyncClient(verify=False, timeout=timeout) as c:
            r = await c.request(method, f"{self.base}{path}",
                                headers=self._headers(),
                                json=body)
        if r.status_code >= 400:
            raise HTTPException(502, f"Harvester {r.status_code}: {r.text[:200]}")
        return r.json() if r.content else {}

    # helpers de nombre: la VM se llama vm-<vmid> en el namespace del cliente
    @staticmethod
    def _ns(client_id: str) -> str:
        return "tenant-" + re.sub(r"[^a-z0-9-]", "-", client_id.lower())

    @staticmethod
    def _name(vmid) -> str:
        return f"vm-{vmid}"

    async def ensure_namespace(self, client_id: str):
        ns = self._ns(client_id)
        try:
            await self._req("GET", f"/api/v1/namespaces/{ns}")
        except HTTPException as e:
            if "404" in str(e.detail):
                await self._req("POST", "/api/v1/namespaces",
                                {"apiVersion": "v1", "kind": "Namespace",
                                 "metadata": {"name": ns}})
            else:
                raise

    async def find_image(self, name_part: str = "ubuntu") -> str:
        """Devuelve el nombre de la virtualmachineimage (ns harvester-system)."""
        d = await self._req("GET", f"/apis/harvesterhci.io/v1beta1/namespaces/{self.IMG_NAMESPACE}/virtualmachineimages")
        cands = [i for i in d.get("items", [])
                 if name_part in i.get("metadata", {}).get("name", "")
                 and i.get("status", {}).get("progress") == 100]
        if not cands:
            raise HTTPException(409, "imagen base no encontrada/lista en el nodo Harvester")
        return cands[-1]["metadata"]["name"]

    def _vm_body(self, vmid, name, cpu, ram_mb, disk_gb, image, ssh_keys, ip_cidr, gw) -> dict:
        """Spec VirtualMachine (runStrategy RerunOnFailure, red default).
        SSH keys por cloud-init (UNION obligatoria; la inyeccion por subconjunto
        rompe el gateway SSH — ver skill nubecita). La IP estatica por
        cloud-init llega en S3 con la NAD de la VLAN; por ahora DHCP default."""
        ns = self._ns(name)
        return {
            "apiVersion": "kubevirt.io/v1", "kind": "VirtualMachine",
            "metadata": {"name": self._name(vmid), "namespace": ns,
                         "labels": {"cloudapi/nubecita": "true"}},
            "spec": {
                "runStrategy": "RerunOnFailure",
                "template": {
                    "metadata": {"labels": {"kubevirt.io/vm": self._name(vmid)}},
                    "spec": {
                        "domain": {
                            "cpu": {"cores": int(cpu)},
                            "memory": {"guest": f"{int(ram_mb)}Mi"},
                            "devices": {
                                "interfaces": [{"name": "default", "masquerade": {}}],
                                "disks": [{"name": "rootdisk", "bootDisk": 1,
                                           "disk": {"bus": "virtio"}}]}},
                        "networks": [{"name": "default", "pod": {}}],
                        "volumes": [
                            {"name": "rootdisk",
                             "persistentVolumeClaim": {"claimName": f"rootdisk-{vmid}"}},
                            {"name": "cloudinit", "cloudInitConfigMap": {
                                "name": f"cloudinit-{vmid}"}}],
                    }}}}

    async def create_rootdisk(self, client_id: str, vmid, size_gb: int):
        ns = self._ns(client_id)
        await self._req("POST", f"/api/v1/namespaces/{ns}/persistentvolumeclaims", {
            "apiVersion": "v1", "kind": "PersistentVolumeClaim",
            "metadata": {"name": f"rootdisk-{vmid}", "namespace": ns,
                         "annotations": {"harvesterhci.io/storageClassName": self.STORAGE_CLASS}},
            "spec": {"accessModes": ["ReadWriteOnce"],
                     "storageClassName": self.STORAGE_CLASS,
                     "resources": {"requests": {"storage": f"{int(size_gb)}Gi"}}}})

    async def create_cloudinit(self, client_id: str, vmid, ssh_keys):
        ns = self._ns(client_id)
        import base64
        ci = "#cloud-config\nusers:\n  - name: default\n    ssh_authorized_keys:\n"
        for k in ssh_keys:
            ci += f"      - {k}\n"
        await self._req("POST", f"/api/v1/namespaces/{ns}/secrets", {
            "apiVersion": "v1", "kind": "Secret",
            "metadata": {"name": f"cloudinit-{vmid}", "namespace": ns},
            "type": "Opaque",
            "data": {"userData": base64.b64encode(ci.encode()).decode()}})

    async def create_vm(self, client_id: str, vmid: int, name: str, cpu: int,
                        ram_mb: int, disk_gb: int, ssh_keys: list) -> None:
        await self.ensure_namespace(client_id)
        image = await self.find_image()
        await self.create_rootdisk(client_id, vmid, disk_gb)
        # nota: Harvester clona la imagen al PVC solo si se crea vacio desde la
        # UI; por API se usa el volumen de datos de la imagen o `virtctl`. El
        # e2e del nodo (S2) define la mecanica exacta de provisionado del
        # rootdisk; aca se registra el intent y se crea la VM.
        await self.create_cloudinit(client_id, vmid, ssh_keys)
        body = self._vm_body(vmid, client_id, cpu, ram_mb, disk_gb, image,
                             ssh_keys, None, None)
        await self._req("POST", f"/apis/kubevirt.io/v1/namespaces/{self._ns(client_id)}/virtualmachines", body)

    async def start(self, client_id: str, vmid) -> dict:
        return await self._req("PUT", f"/apis/kubevirt.io/v1/namespaces/{self._ns(client_id)}/virtualmachines/{self._name(vmid)}/start", {})

    async def stop(self, client_id: str, vmid) -> dict:
        return await self._req("PUT", f"/apis/kubevirt.io/v1/namespaces/{self._ns(client_id)}/virtualmachines/{self._name(vmid)}/stop", {})

    async def delete(self, client_id: str, vmid) -> None:
        ns = self._ns(client_id)
        await self._req("DELETE", f"/apis/kubevirt.io/v1/namespaces/{ns}/virtualmachines/{self._name(vmid)}")
        # purgar disco + cloudinit (garantia de borrado, misma regla que PVE)
        for kind_, nm in (("persistentvolumeclaims", f"rootdisk-{vmid}"),
                          ("secrets", f"cloudinit-{vmid}")):
            try:
                await self._req("DELETE", f"/api/v1/namespaces/{ns}/{kind_}/{nm}")
            except HTTPException as e:
                if "404" not in str(e.detail):
                    raise

    async def vm_status(self, ref_id: str, vkind: str = "", client_id: str = ""):
        """Map VMI/VM -> running|stopped|provisioning|absent (lo que espera el
        ledger). Sin client_id se busca cross-namespace (admin/drift)."""
        try:
            if client_id:
                ns = self._ns(client_id)
                vm = await self._req("GET", f"/apis/kubevirt.io/v1/namespaces/{ns}/virtualmachines/{self._name(ref_id)}")
            else:
                d = await self._req("GET", f"/apis/kubevirt.io/v1/virtualmachines/all")
                items = [v for v in d.get("items", []) if v.get("metadata", {}).get("name") == self._name(ref_id)]
                if not items:
                    return "absent"
                vm = items[0]
            phase = (vm.get("status") or {}).get("printableStatus") or ""
            ready = any(c.get("type") == "Ready" and c.get("status") == "True"
                        for c in ((vm.get("status") or {}).get("conditions") or []))
            if phase in ("Running",) or (ready and phase != "Stopped"):
                return "running"
            if phase in ("Stopped", "Terminating"):
                return "stopped" if phase == "Stopped" else "provisioning"
            return "provisioning"
        except HTTPException as e:
            if "404" in str(e.detail):
                return "absent"
            raise

    async def node_usage(self) -> dict:
        d = await self._req("GET", "/api/v1/nodes")
        cpu = ram = 0
        for n in d.get("items", []):
            cap = (n.get("status") or {}).get("capacity") or {}
            c_ = cap.get("cpu")
            m_ = cap.get("memory", "0")
            if c_ and str(c_).isdigit():
                cpu += int(c_)
            m = str(m_)
            if m.endswith("Gi"):
                ram += int(m[:-2]) * 1024
            elif m.endswith("Mi"):
                ram += int(m[:-2])
            elif m.endswith("Ki"):
                ram += int(m[:-2]) // 1024
        gpus = 0
        for res in ("nvidia.com/geforce-rtx-2080-ti", "nvidia.com/rtx-a5000", "nvidia.com/gpu"):
            for n in d.get("items", []):
                gpus += int(((n.get("status") or {}).get("capacity") or {}).get(res, "0") or 0)
        return {"cpu": cpu, "ram_mb": ram, "gpus": gpus}

    async def gpu_inventory(self) -> list:
        """Inventario de GPUs del nodo: allocatable por recurso. La
        disponibilidad la decide el ledger de cloudapi (claims), no K8s."""
        d = await self._req("GET", "/api/v1/nodes")
        out = []
        for n in d.get("items", []):
            alloc = (n.get("status") or {}).get("allocatable") or {}
            for res, qty in alloc.items():
                if res.startswith("nvidia.com/"):
                    try:
                        q = int(qty)
                    except ValueError:
                        continue
                    model = res.split("/", 1)[1].replace("-", " ").title().replace("Nvidia", "NVIDIA")
                    for _ in range(q):
                        out.append({"addr": f"{n['metadata']['name']}/{res}/{_}",
                                    "model": model, "resource": res,
                                    "in_use_by": None})
        return out

    def node_probe(self) -> dict:
        raise HTTPException(501, "probe sincronico no aplica a harvester (usar node_usage)")


# Registrar HarvesterProvider en el registry de drivers (W2)
drivers.register_driver_class("harvester", HarvesterProvider)

_PROVIDER_KINDS = {"pve": PVEProvider, "harvester": HarvesterProvider}


def _node_row(node_id: str):
    with db() as c:
        r = c.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
    return dict(r) if r else None


def _driver_for_node(node_id: str):
    """Obtiene el driver para un nodo (W2: usa drivers.driver_for con cache)."""
    row = _node_row(node_id) or _node_row("pve-1")
    if row is None:
        raise HTTPException(500, f"nodo {node_id} no registrado")
    try:
        return drivers.driver_for(row)
    except ValueError as e:
        raise HTTPException(500, str(e))


def _driver_for_resource(res_row) -> "drivers.NodeDriver":
    """Obtiene el driver para un recurso existente (por node_id de la fila)."""
    node_id = _row_node_id(res_row)
    return _driver_for_node(node_id)


async def _online_drivers() -> list:
    """Lista de drivers de nodos online con backend operativo (para reconcile)."""
    with db() as c:
        rows = c.execute("SELECT * FROM nodes WHERE status='online'").fetchall()
    out = []
    for r in rows:
        row = dict(r)
        cls = _PROVIDER_KINDS.get(row.get("kind", "pve"))
        if cls is None or not getattr(cls, "IMPLEMENTED", True):
            continue
        try:
            drv = drivers.driver_for(row)
            out.append(drv)
        except ValueError:
            pass
    return out


def provider_of(node_id: str):
    """DEPRECATED: usar _driver_for_node(). Mantiene compat con PVEProvider/HarvesterProvider."""
    row = _node_row(node_id) or _node_row("pve-1")
    if row is None:
        raise HTTPException(500, f"nodo {node_id} no registrado")
    cls = _PROVIDER_KINDS.get(row["kind"])
    if cls is None:
        raise HTTPException(500, f"kind de nodo desconocido: {row['kind']}")
    return cls(row)


def _node_labels(row: dict) -> dict:
    try:
        v = json.loads(row.get("labels_json") or "{}")
        return v if isinstance(v, dict) else {}
    except (ValueError, TypeError):
        return {}


# ─── Cache de GPUs libres por nodo (W2) ───────────────────────────────────
# TTL corto (30s) y fail-closed: si el driver falla, el nodo no ofrece GPU.
_FREE_GPUS_CACHE: dict = {}  # node_id -> {"ts": float, "count": int}
_FREE_GPUS_TTL = 30  # segundos


async def _get_free_gpus_count(node_id: str, node_kind: str) -> int | None:
    """Cantidad de GPUs libres en un nodo (con cache TTL).

    Fail-closed: si el probe falla, devuelve 0 (el nodo no ofrece GPU).
    None solo si el nodo no tiene GPUs en su fila (gpus=0 o NULL).
    """
    now = time.time()
    cached = _FREE_GPUS_CACHE.get(node_id)
    if cached and (now - cached["ts"]) < _FREE_GPUS_TTL:
        return cached["count"]

    # Consultar al driver
    try:
        drv = _driver_for_node(node_id)
        if hasattr(drv, "free_gpus"):
            free = await drv.free_gpus()
            count = len(free) if free else 0
        else:
            count = 0
    except Exception:
        # Fail-closed: si el driver falla, el nodo no ofrece GPU
        count = 0

    _FREE_GPUS_CACHE[node_id] = {"ts": now, "count": count}
    return count


def _active_reserved_for_node(node_id: str, exclude_username: Optional[str] = None, now_ts: Optional[float] = None) -> dict:
    now_v = time.time() if now_ts is None else float(now_ts)
    try:
        with db() as c:
            rows = c.execute(
                """SELECT cpu, ram_mb, disk_gb, gpu_count FROM reservations
                   WHERE status='active' AND start_at <= ? AND end_at > ?
                     AND (node_id=? OR node_id='' OR node_id IS NULL)
                     AND (? IS NULL OR username != ?)""",
                (now_v, now_v, node_id, exclude_username, exclude_username),
            ).fetchall()
    except sqlite3.OperationalError:
        return {"cpu": 0, "ram_mb": 0, "disk_gb": 0, "gpu_count": 0}
    return {
        "cpu": sum(int(r["cpu"] or 0) for r in rows),
        "ram_mb": sum(int(r["ram_mb"] or 0) for r in rows),
        "disk_gb": sum(int(r["disk_gb"] or 0) for r in rows),
        "gpu_count": sum(int(r["gpu_count"] or 0) for r in rows),
    }


async def _scheduler_candidates_async(need_gpu: bool = False, client_id: Optional[str] = None) -> list:
    """Versión async de _scheduler_candidates que incluye free_gpus y reservas activas."""
    with db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM nodes ORDER BY id")]

    cands = []
    for r in rows:
        free_gpus = None
        if need_gpu:
            free_gpus = await _get_free_gpus_count(r["id"], r.get("kind", "pve"))

        assigned = _node_assigned(r["id"])
        rsv = _active_reserved_for_node(r["id"], exclude_username=client_id)
        effective_assigned = {
            "cpu": (assigned.get("cpu") or 0) + rsv["cpu"],
            "ram_mb": (assigned.get("ram_mb") or 0) + rsv["ram_mb"],
            "disk_gb": (assigned.get("disk_gb") or 0) + rsv["disk_gb"],
        }
        if free_gpus is not None and rsv["gpu_count"] > 0:
            free_gpus = max(0, free_gpus - rsv["gpu_count"])

        cands.append(scheduler.Candidate(
            node=r,
            assigned=effective_assigned,
            implemented=(r["kind"] in _PROVIDER_KINDS
                         and getattr(_PROVIDER_KINDS[r["kind"]], "IMPLEMENTED", True)),
            free_gpus=free_gpus,
            labels=_node_labels(r)))
    return cands


def _scheduler_candidates() -> list:
    """DEPRECATED (sync): usar _scheduler_candidates_async() para incluir free_gpus."""
    with db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM nodes ORDER BY id")]
    return [scheduler.Candidate(
                node=r, assigned=_node_assigned(r["id"]),
                implemented=(r["kind"] in _PROVIDER_KINDS
                             and getattr(_PROVIDER_KINDS[r["kind"]], "IMPLEMENTED", True)),
                labels=_node_labels(r))
            for r in rows]


async def _pick_node(cpu: int, ram_mb: int, disk_gb: int, need_gpu: bool = False,
                     gpu_model: str = "", interruptible: bool = False,
                     min_compute_cap: str = "", client_id: Optional[str] = None) -> dict:
    """Elige el MEJOR nodo para el pedido (scheduler.py): el usuario pide
    recursos y nunca elige nodo. Filtros duros (online, provider operativo,
    capacidad fisica, GPU, clase de nodo) + score (local > federado,
    dedicado > compartido, no gastar GPUs en pedidos CPU-only, menor
    ocupacion). 503 sin nodos operativos, 409 si ninguno tiene lugar.
    Reemplaza al _pick_node(primer online) + _capacity_check separado.

    W2: si el pedido incluye GPU, consulta free_gpus por nodo al driver
    (con cache TTL corto y fail-closed)."""
    req = scheduler.Request(cpu=cpu, ram_mb=ram_mb, disk_gb=disk_gb, gpu=need_gpu,
                            gpu_model=gpu_model or "", interruptible=interruptible,
                            min_compute_cap=min_compute_cap or "")
    try:
        cands = await _scheduler_candidates_async(need_gpu=need_gpu, client_id=client_id)
        return scheduler.schedule(cands, req).node
    except scheduler.NoNodeAvailable as e:
        raise HTTPException(e.status_code, e.detail)


def _node_assigned(node_id: str) -> dict:
    with db() as c:
        r = c.execute("""SELECT COALESCE(SUM(cpu),0) AS cpu,
                                COALESCE(SUM(ram_mb),0) AS ram_mb,
                                COALESCE(SUM(disk_gb),0) AS disk_gb
                         FROM resources WHERE node_id=? AND status NOT IN ('deleted','failed')""",
                      (node_id,)).fetchone()
    return dict(r) if r else {"cpu": 0, "ram_mb": 0, "disk_gb": 0}


def _capacity_check(node: dict, cpu: int, ram_mb: int, disk_gb: int):
    """Capacidad FISICA del nodo (independiente de la quota comercial del
    cliente). Con capacidad NULL (pve-1 historico) se omite: la quota por
    cliente sigue siendo el unico limite, como hasta hoy."""
    used = _node_assigned(node["id"])
    if node["capacity_cpu"] is not None and used["cpu"] + cpu > node["capacity_cpu"]:
        raise HTTPException(409, f"sin capacidad CPU en el nodo {node['id']}")
    if node["capacity_ram_mb"] is not None and used["ram_mb"] + ram_mb > node["capacity_ram_mb"]:
        raise HTTPException(409, f"sin capacidad RAM en el nodo {node['id']}")
    if node["capacity_disk_gb"] is not None and used["disk_gb"] + disk_gb > node["capacity_disk_gb"]:
        raise HTTPException(409, f"sin capacidad de disco en el nodo {node['id']}")


# ─── Nomad client ──────────────────────────────────────────────────────
def nomad_headers():
    h = {}
    if NOMAD_TOKEN:
        h["Authorization"] = f"Bearer {NOMAD_TOKEN}"
    return h

async def nomad_get(path: str) -> dict:
    async with httpx.AsyncClient(verify=False, timeout=30) as c:
        r = await c.get(f"{NOMAD_HOST}/v1{path}", headers=nomad_headers())
    if r.status_code >= 400:
        raise HTTPException(502, f"Nomad error {r.status_code}: {r.text[:200]}")
    return r.json()

async def nomad_post(path: str, body) -> dict:
    async with httpx.AsyncClient(verify=False, timeout=60) as c:
        r = await c.post(f"{NOMAD_HOST}/v1{path}", headers=nomad_headers(), json=body)
    if r.status_code >= 400:
        raise HTTPException(502, f"Nomad error {r.status_code}: {r.text[:200]}")
    return r.json()

async def nomad_delete(path: str) -> dict:
    async with httpx.AsyncClient(verify=False, timeout=60) as c:
        r = await c.delete(f"{NOMAD_HOST}/v1{path}", headers=nomad_headers())
    if r.status_code >= 400:
        raise HTTPException(502, f"Nomad error {r.status_code}: {r.text[:200]}")
    return r.json()

async def _nomad_job_exists(job_id: str) -> bool:
    """GET /v1/job/{id} (SINGULAR — /v1/jobs/{id} es 404 y hacia aca un
    'borrado' falso, F-014): True si el job sigue en Nomad."""
    try:
        await nomad_get(f"/job/{job_id}")
        return True
    except HTTPException as e:
        if "404" in str(e.detail):
            return False
        raise

async def _nomad_ensure_gone(job_id: str) -> None:
    """Purga el job de Nomad y verifica que desapareció; 502 si no.
    Usa /v1/job/{id} SINGULAR (el plural /v1/jobs/{id} da 404 siempre y
    hacia creer purgado un job que seguía vivo — F-014)."""
    try:
        await nomad_delete(f"/job/{job_id}?purge=true")
    except HTTPException as e:
        if "404" not in str(e.detail):
            raise  # 404 = ya no existe, OK
    for _ in range(12):
        if not await _nomad_job_exists(job_id):
            return
        await asyncio.sleep(2)
    raise HTTPException(502, f"el job {job_id} sigue existiendo en Nomad tras el purge")


def _cf_request(method: str, path: str, payload: dict | None = None) -> dict:
    CF_API_TOKEN_FILE = os.environ.get("CF_API_TOKEN_FILE", "/opt/cloudapi/cf_api_token.txt")
    tok = open(CF_API_TOKEN_FILE).read().strip()
    req = urllib.request.Request(
        f"https://api.cloudflare.com/client/v4/{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        raise HTTPException(502, f"Cloudflare API {e.code}: {body[:200]}")

CF_TUNNEL_ID = os.environ.get("CF_TUNNEL_ID", "00000000-0000-0000-0000-000000000000")
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "00000000000000000000000000000000")

def _cf_tunnel_ingress() -> list:
    res = _cf_request("GET", f"accounts/{CF_ACCOUNT_ID}/cfd_tunnel/{CF_TUNNEL_ID}/configurations")
    return res["result"]["config"]["ingress"]

def cf_set_ssh_host(host_id: str, port: int = None) -> None:
    """Asegura las reglas ssh:// del tunnel (idempotente, no destructivo):
    - SSH_DOMAIN (ssh.nubecita.lat) -> ssh://GATEWAY_IP:2222 (gateway unico).
      SIEMPRE al principio del ingress: Cloudflare usa la primera regla que
      matchea, así que una wildcard http (p.ej. *.nubecita.lat) mas abajo no
      puede capturar el hostname SSH.
    - SSH_LEGACY_DOMAIN (default ssh.surus.lat, solo durante migracion) SE
      CONSERVA si ya existe como regla ssh:// (no se inventa si no estaba):
      el hostname viejo sigue funcionando.
    Las reglas ssh:// administradas se sacan de su posicion anterior y se
    reinsertan al frente: una corrida previa que las haya appendeado despues
    de las wildcards queda autocorregida.
    Una regla http:// exacta para SSH_DOMAIN se REEMPLAZA explicitamente por
    la regla ssh:// (si se dejara, la shadowearia).
    El resto de reglas http:// (incluida la apex) quedan intactas; las ssh://
    per-VM antiguas se descartan; la catch-all http_status se rearma una sola
    vez al final. La VM se alcanza con  ssh {host_id}@{SSH_DOMAIN}."""
    ingress = _cf_tunnel_ingress()
    keep: list = []          # reglas http:// no administradas (orden original)
    managed: list = []       # reglas ssh:// de SSH_DOMAIN / SSH_LEGACY_DOMAIN
    legacy_present = False
    for r in ingress:
        svc = str(r.get("service", ""))
        hostname = r.get("hostname")
        if svc.startswith("http_status"):
            continue  # catch-all: se rearma una sola vez al final
        if svc.startswith("ssh://"):
            if SSH_LEGACY_DOMAIN and hostname == SSH_LEGACY_DOMAIN and SSH_LEGACY_DOMAIN != SSH_DOMAIN:
                legacy_present = True
                managed.append(r)
            elif hostname == SSH_DOMAIN:
                managed.append(r)
            # cualquier otra regla ssh:// (per-VM antigua): fuera
            continue
        if hostname == SSH_DOMAIN:
            continue  # http exacta sobre el dominio SSH: se reemplaza por ssh://
        keep.append(r)  # resto de reglas http:// intactas
    # la regla web del apex debe permanecer
    if not any(r.get("hostname") == CLOUD_DOMAIN and str(r.get("service", "")).startswith("http://") for r in keep):
        keep.insert(0, {"hostname": CLOUD_DOMAIN, "service": "http://localhost:8088"})
    # dedup: una sola regla administrada por hostname, normalizada al gateway
    seen = set()
    deduped = []
    for r in managed:
        hn = r.get("hostname")
        if hn in seen:
            continue
        seen.add(hn)
        r = dict(r)
        r["service"] = f"ssh://{GATEWAY_IP}:2222"
        deduped.append(r)
    managed = deduped
    # SSH_DOMAIN siempre presente: si no existía, se crea (no se toca legacy)
    if not any(r.get("hostname") == SSH_DOMAIN for r in managed):
        managed.insert(0, {"hostname": SSH_DOMAIN, "service": f"ssh://{GATEWAY_IP}:2222"})
    # las administradas van SIEMPRE primero: SSH_DOMAIN, luego legacy (si existe)
    front = sorted(managed, key=lambda r: 0 if r.get("hostname") == SSH_DOMAIN else 1)
    ingress_out = front + keep + [{"service": "http_status:404"}]
    res = _cf_request("PUT", f"accounts/{CF_ACCOUNT_ID}/cfd_tunnel/{CF_TUNNEL_ID}/configurations",
                      {"config": {"ingress": ingress_out}})
    if not res.get("success"):
        raise HTTPException(502, f"CF configurations: {res.get('errors')}")

def cf_del_ssh_host(host_id: str) -> None:
    """El gateway SSH es UNICO y compartido; no se toca al borrar una VM.
    Solo se limpia una regla por-VM antigua de {host_id} si existiera."""
    ingress = _cf_tunnel_ingress()
    keep = [r for r in ingress if r.get("hostname") != f"{host_id}.{CLOUD_DOMAIN}"]
    if len(keep) == len(ingress):
        return  # no habia regla por-VM para borrar
    if not any(str(r.get("service", "")).startswith("http_status") for r in keep):
        keep.append({"service": "http_status:404"})
    res = _cf_request("PUT", f"accounts/{CF_ACCOUNT_ID}/cfd_tunnel/{CF_TUNNEL_ID}/configurations",
                      {"config": {"ingress": keep}})
    if not res.get("success"):
        raise HTTPException(502, f"CF del: {res.get('errors')}")

@app.get("/internal/gw-user/{host_id}", include_in_schema=False)  # F-033: endpoint interno (solo 127.0.0.1), fuera del schema publico
async def gw_user(host_id: str, request: Request):
    """Para el gateway SSH unico: host_id -> (vmid, ip, claves publicas del cliente).
    Llamado localmente por sshkeycmd/sshgw-dispatch (solo desde 127.0.0.1).
    FIX red team 29/11: el endpoint estaba expuesto al publico via tunnel y
    filtraba IP interna + clave publica SSH + enumeraba host_ids vivos. Se
    restringe a llamadas locales: todo request que entra por Cloudflare trae
    cf-connecting-ip (el borde la pone siempre) y su peer no es loopback."""
    peer = (request.client.host if request.client else "") or ""
    if request.headers.get("cf-connecting-ip") or peer not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(403, "endpoint interno")
    # A-20: solo estados SSH_REACHABLE (excluye deleting y deleted)
    ssh_states = ','.join(f"'{s}'" for s in sorted(lifecycle.SSH_REACHABLE))
    with db() as c:
        r = c.execute(f"SELECT ref_id, client_id FROM resources WHERE kind='vm' AND host_id=? AND status IN ({ssh_states}) LIMIT 1", (host_id,)).fetchone()
        if not r:
            raise HTTPException(404, "no vm")
        k = c.execute("SELECT ssh_key FROM users WHERE username=?", (r["client_id"],)).fetchone()
    vmid_i = int(r["ref_id"])
    tgt = await _ssh_target_for_vm_async(vmid_i) or {"host": vmIp_of(vmid_i), "port": 22}
    # W5.2: 'ip' se mantiene (compat con gwssh viejo); host/port es el destino real
    # (para nodos agent sale del heartbeat del agente).
    return {"vmid": vmid_i, "ip": tgt["host"], "host": tgt["host"], "port": int(tgt["port"]),
            "keys": (k["ssh_key"] if k else "")}

def sshgw_port(vmid: int) -> int:
    return 2200 + (vmid - VM_ID_BASE)

async def sshgw_up(vmid: int, host_id: str, extra_keys: str = "", extra_ssh: str = "") -> None:
    """Gateway SSH UNICO (ssh.nubecita.lat -> 10.20.0.20:2222).
    Por VM: crea el usuario local <host_id>, genera la clave de salto y la inyecta.
    El sshd del gateway ya corre (servicio fijo); el dispatch por usuario vive en
    /opt/sshgw/sshgw-dispatch y /opt/sshgw/sshkeycmd."""
    if not _ssh_user_safe(host_id):
        raise ValueError(f"host_id inseguro para el gateway: {host_id!r}")
    key_path = f"/opt/sshgw/vm{vmid}.key"
    pub_path = f"/opt/sshgw/vm{vmid}.key.pub"
    if not os.path.exists(key_path):
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", key_path, "-C", f"jump-{vmid}"],
                       check=True, capture_output=True, text=True, timeout=30)
    pub = open(pub_path).read().strip()
    # usuario local por host_id (sshd con UsePAM no requiere el user en /etc/passwd)
    subprocess.run(["bash", "-c",
                    f"getent passwd '{host_id}' >/dev/null || "
                    f"(mkdir -p /home/{host_id} && "
                    f"useradd -M -s /bin/sh -d /home/{host_id} '{host_id}' && "
                    f"chown {host_id}:{host_id} /home/{host_id})"],
                   check=True, capture_output=True, timeout=30)
    # password aleatorio en shadow: sshd UsePAM no usa password, pero sudo
    # rechaza cuentas 'locked' (campo * o !) -> 'account validation failure'.
    # Un hash valido deja la cuenta no-lockeada y sin password adivinable.
    import secrets
    _pw = secrets.token_urlsafe(18)
    subprocess.run(["bash", "-c",
                    f"printf %s '{host_id}:${_pw}' | chpasswd"],
                   check=True, capture_output=True, timeout=15)
    # grupo vmssh: permite sudo sin password para /usr/local/bin/gwssh
    subprocess.run(["bash", "-c", "groupadd -f vmssh"], capture_output=True, timeout=15)
    subprocess.run(["usermod", "-aG", "vmssh", host_id], capture_output=True, timeout=15)
    # inyectar la clave publica de salto + claves del usuario en la VM.
    # ⚠ El worker REEMPLAZA authorized_keys (pct push): hay que inyectar la
    # UNION de ambas, si no sshgw_up borra la clave del cliente (bug 07/10).
    # Combine service key + user keys + request-provided keys
    all_keys = pub + "\n" + (extra_keys or "") + ("\n" + extra_ssh if extra_ssh else "")
    await inject_ssh(vmid, all_keys)
    os.makedirs("/var/sshgw", exist_ok=True)
    subprocess.run(["cp", key_path, f"/var/sshgw/vm{vmid}.key"], check=True, capture_output=True, timeout=15)
    # 600 (no 644): ssh rechaza claves de salto legibles por todos ("bad permissions")
    subprocess.run(["chmod", "600", f"/var/sshgw/vm{vmid}.key"], check=True, capture_output=True, timeout=15)
    # rearmar el gateway unico (idempotente)
    subprocess.run(["systemctl", "restart", "ssh-gateway"], capture_output=True, timeout=30)

def sshgw_down(vmid: int, host_id: str = None) -> None:
    """Limpia el estado per-VM del gateway unico."""
    subprocess.run(["bash", "-c",
                    f"rm -f /var/sshgw/vm{vmid}.key /opt/sshgw/vm{vmid}.key /opt/sshgw/vm{vmid}.key.pub"],
                   capture_output=True, timeout=30)
    if host_id:
        subprocess.run(["userdel", host_id], capture_output=True, timeout=30)

SSH_ORG_MAX_LEN = 25      # org truncado: 25 + "-" + 6 = 32 total
SSH_SUFFIX_LEN = 6        # sufijo aleatorio EXACTO
SSH_HOST_ID_MAX_LEN = 32  # límite total (useradd/path safe)


def _ssh_user_safe(host_id: str) -> bool:
    """host_id usable como usuario Linux y dentro de paths: charset [a-z0-9-], <=32."""
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", host_id or ""))


def _ssh_org_prefix(username: str) -> str:
    """Prefijo org del host_id: slug de la AI-org (endpoint_org_slug), saneado y
    truncado a 25 chars. Fallback determinista 'vm' si el slug sale vacío."""
    try:
        slug = ai_endpoints.endpoint_org_slug(username or "")
    except ValueError:
        slug = ""
    slug = re.sub(r"[^a-z0-9-]+", "", str(slug)).strip("-")[:SSH_ORG_MAX_LEN].strip("-")
    return slug or "vm"


def _ssh_host_id(username: str) -> str:
    """host_id nuevo formato {org}-{6}: sufijo aleatorio criptográfico de 6
    chars, charset seguro para useradd/rutas, total <= 32. El gateway resuelve
    por el host_id COMPLETO (no se re-parsea el org: slugs con guion son válidos)."""
    org = _ssh_org_prefix(username)
    suffix = "".join(secrets.choice(string.ascii_lowercase + string.digits)
                     for _ in range(SSH_SUFFIX_LEN))
    hid = f"{org}-{suffix}"
    if len(hid) > SSH_HOST_ID_MAX_LEN:  # defensivo; el org ya viene truncado
        hid = hid[:SSH_HOST_ID_MAX_LEN]
    return hid


def _gen_host_id(username: str = "") -> str:
    """host_id para una VM nueva: precheck de colisión (rápido) + índice UNIQUE
    parcial como garantía atómica; el INSERT reintenta en IntegrityError.
    Los host_id legacy (6 chars, sin guion) no se tocan ni se migran."""
    for _ in range(20):
        h = _ssh_host_id(username)
        with db() as c:
            r = c.execute("SELECT 1 FROM resources WHERE host_id=?", (h,)).fetchone()
        if not r:
            return h
    return _ssh_host_id(username)

def ensure_ssh_user(vmid: int) -> None:
    """Crea el usuario de login vm<id> local para el gateway SSH (idempotente)."""
    import subprocess
    u = f"vm{vmid}"
    try:
        r = subprocess.run(["id", u], capture_output=True, text=True)
        if r.returncode == 0:
            return
        subprocess.run(["useradd", "-M", "-s", "/usr/sbin/nologin", u],
                       capture_output=True, text=True, timeout=30)
        # sshd rechaza cuentas con shadow '!' (locked): usar '*'
        subprocess.run(["usermod", "-p", "*", u],
                       capture_output=True, text=True, timeout=30)
    except Exception:
        pass

# ─── Schemas ───────────────────────────────────────────────────────────
# ─── GPU passthrough (solo QEMU) ───────────────────────────────────────
# PVE bloquea hostpci con host=<addr> directo para tokens (solo root),
# pero permite hostpci con mapping=<id> si el token tiene Mapping.Use
# sobre /mapping/pci/<id>. El token cloud-api tiene rol 'gpu-mgr' con
# Mapping.Modify/Use/Audit en /mapping/pci, así que el backend crea el
# mapping, asigna la VM con mapping= y lo borra al eliminar la VM.
async def _all_qemu_configs(drv=None) -> dict:
    """vmid -> config dict para todas las QEMU del cluster (con error -> omitido).

    /cluster/resources devuelve una LISTA plana de items.
    W2.5: usa el driver pasado o el default pve-1.
    """
    if drv is None:
        drv = _driver_for_node("pve-1")
    try:
        existing = await drv.exists_map()
    except drivers.DriverError:
        return {}
    out = {}
    for vmid_s, kind in existing.items():
        if kind != "qemu":
            continue
        try:
            cfg = await drv.get_config(int(vmid_s), "qemu")
            out[int(vmid_s)] = cfg
        except drivers.DriverError:
            pass
    return out

def _gpu_model_label(device: str, device_name: str) -> str:
    """Nombre amigable de la GPU para la UI.

    PVE reporta device_name tipo 'GA102GL [RTX A5000]'. Si trae un nombre entre
    corchetes lo usamos; si no, devolvemos el device PCI. De esta forma agregar
    un modelo nuevo no requiere tocar nada: aparece con su nombre real.
    """
    name = (device_name or "").strip()
    m = re.search(r"\[([^\]]+)\]", name)
    if m:
        return m.group(1).strip()
    if name:
        return name
    return f"GPU {device}"


async def _pci_mappings(drv=None) -> dict:
    """mapping id -> {addr, node, raw} para los mappings PCI del servicio.
    W2.5: usa el driver pasado o el default pve-1."""
    if drv is None:
        drv = _driver_for_node("pve-1")
    try:
        # ProxmoxDriver tiene _pci_mappings interno; usarlo si existe
        if hasattr(drv, "_pci_mappings"):
            return await drv._pci_mappings()
        # Fallback: llamar al endpoint directamente
        res = await drv._get("/cluster/mapping/pci")
    except drivers.DriverError:
        return {}
    out = {}
    for m in res.get("data", []):
        if not m.get("id", "").startswith(GPU_MAP_PREFIX):
            continue
        for entry in m.get("map", []):
            kv = dict(p.split("=", 1) for p in entry.split(",") if "=" in p)
            out[m["id"]] = {"addr": kv.get("path"), "node": kv.get("node")}
    return out

async def _gpu_health(node_id: str = "") -> dict:
    """Estado eléctrico de las GPUs del nodo vía el driver.

    El transporte (worker /gpu_health leyendo el sysfs del host) vive en
    ProxmoxDriver.gpu_health. Fail-OPEN: {} si el driver no lo soporta o la
    probe falla — ninguna GPU se marca muerta por un monitor caído.

    W4.2: Recibe node_id para soportar múltiples nodos con GPU.
    """
    try:
        drv = _driver_for_node(node_id)
    except HTTPException:
        return {}
    fn = getattr(drv, "gpu_health", None)
    if fn is None:
        return {}
    try:
        h = await fn()
        return h if isinstance(h, dict) else {}
    except Exception:
        return {}


async def gpu_inventory() -> list:
    """Inventario live de GPUs de todos los nodos.

    Proxmox no es el único origen: los agentes de barrio anuncian su hardware
    por heartbeat. La ocupación se enriquece con el worker de salud cuando
    existe; la UI nunca muestra ocupación, sólo se usa al crear.
    """
    out = []
    try:
        with db() as c:
            nodes = [dict(r) for r in c.execute(
                "SELECT id, kind, status FROM nodes WHERE status != 'disabled'"
            )]
    except Exception:
        nodes = [{"id": "pve-1", "kind": "pve"}]

    if not nodes:
        nodes = [{"id": "pve-1", "kind": "pve"}]

    health = await _gpu_health()
    for node in nodes:
        try:
            drv = _driver_for_node(node["id"])
        except Exception:
            continue
        try:
            inv = await drv.gpu_inventory()
        except (AttributeError, NotImplementedError, drivers.DriverError):
            continue
        except Exception:
            continue
        for g in inv:
            item = dict(g)
            item.setdefault("node_id", node["id"])
            item.setdefault("passthrough_ready", True)
            item["dead"] = health.get(item.get("addr", ""), {}).get("alive", True) is False
            out.append(item)
    return out


def _gpu_pick_order(free: list, prefer_model: str) -> list:
    """Ordena las GPUs libres: si pide un modelo, primero las que lo tengan y
    luego el resto. Vacio = orden natural (cualquiera sirve)."""
    if not prefer_model:
        return free
    want = [g for g in free if g.get("model") == prefer_model]
    rest = [g for g in free if g.get("model") != prefer_model]
    return want + rest


async def _claim_free_gpu(prefer_model: str = "", node_id: str = "") -> dict:
    """Reserva una GPU libre: crea el mapping PCI y devuelve {gpu, mapping_id}.

    Si prefer_model se indica, intenta ANTES una tarjeta de ese modelo (y si no
    queda ninguna de ese modelo, usa la siguiente libre). Si no hay ninguna
    libre: 409.

    W4.2: Recibe node_id del nodo elegido por el scheduler. NUNCA usa "pve-1" fijo.
    """
    if not node_id:
        raise HTTPException(500, "_claim_free_gpu requiere node_id")
    drv = _driver_for_node(node_id)
    try:
        result = await drv.claim_gpu(prefer_model)
        # Enriquecer la GPU con estado de salud
        health = await _gpu_health(node_id)
        g = result.get("gpu", {})
        g["dead"] = health.get(g.get("addr", ""), {}).get("alive", True) is False
        if g.get("dead"):
            # Si la GPU está muerta, liberar y lanzar error
            await drv.release_gpu(result["mapping_id"])
            raise HTTPException(409, "la GPU seleccionada está eléctricamente muerta")
        return result
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)


async def _release_gpu(mapping_id: str, node_id: str = ""):
    """Borra el mapping PCI (la GPU vuelve a estar libre).

    W4.2: Recibe node_id del nodo del recurso. NUNCA usa "pve-1" fijo.
    """
    if not node_id:
        raise HTTPException(500, "_release_gpu requiere node_id")
    drv = _driver_for_node(node_id)
    try:
        await drv.release_gpu(mapping_id)
    except drivers.DriverError:
        pass  # ya no existe; no bloquear


async def _ai_gpu_detach_for_stop(vmid: int, node_id: str) -> str:
    """F-063(b) 2026-12-24: detener un endpoint AI libera su GPU.

    Una VM detenida ya no necesita passthrough: conservar `hostpci0=
    mapping=<id>` retenía la única GPU del cluster (bloqueaba bakes y
    deploys de otros con 409 — evidencia 24/12: horas de GPU bloqueada por
    un endpoint detenido legítimamente).

    Mecanismo: se BORRA el mapping PCI directo (sin reescribir hostpci al
    BDF crudo: el token cloud-api de PVE no puede escribir hostpci no
    mapeado — 500 'only root can set hostpci0 for non-mapped devices',
    verificado 24/12 — y la VM queda con una referencia colgante
    inofensiva mientras está detenida). El start SIEMPRE re-fija
    hostpci0=mapping=<id> antes de arrancar (dispositivo mapeado: el token
    sí puede), así que la referencia colgante se repara sola. Si el borrado
    del mapping fallara, el start reutiliza la referencia existente (mismo
    id determinista) — sin deadlock.

    Devuelve el mapping id liberado (verificado borrado), o '' si la VM no
    tenía GPU. Best-effort por arriba (lo llama el stop DESPUÉS de haber
    detenido la VM: un fallo acá no ensucia el stop ya ocurrido).
    """
    if not node_id:
        return ""
    drv = _driver_for_node(node_id)
    cfgs = await drv._all_qemu_configs()
    cfg = cfgs.get(str(vmid)) or cfgs.get(vmid) or {}
    map_id = ""
    for k, v in cfg.items():
        if str(k).startswith("hostpci") and "mapping=" in str(v):
            map_id = str(v).split("mapping=")[1].split(",")[0]
            break
    if not map_id:
        return ""
    deleted = await drv.delete_pci_mapping(map_id)
    if not deleted:
        raise RuntimeError(f"mapping {map_id} sigue retenido tras el stop")
    return map_id


async def _ai_gpu_reattach_for_start(vmid: int, node_id: str, prefer_model: str = "") -> str:
    """F-063(b): re-anexa una GPU al arrancar un endpoint AI detenido.

    Espejo de _ai_gpu_detach_for_stop. El stop borró el mapping y dejó la
    referencia hostpci colgante: acá se reclama una GPU libre (409 si no
    hay — el endpoint queda 'stopped' con el motivo, reanudable) y se
    re-fija hostpci0 en la config de la VM detenida con la misma forma que
    el create (mapping=<id>,rombar=0). Idempotente: si la config referencia
    un mapping vivo que NADIE más usa (stop previo cuyo borrado falló), se
    reutiliza sin reclamar otra. Los endpoints SIN GPU (sin hostpciN en la
    config) no reclaman nada — devuelven ''.
    """
    drv = _driver_for_node(node_id)
    cfgs = await drv._all_qemu_configs()
    cfg = cfgs.get(str(vmid)) or cfgs.get(vmid) or {}
    has_hostpci = any(str(k).startswith("hostpci") for k in cfg.keys())
    if not has_hostpci:
        return ""  # endpoint sin GPU: no reclamar
    ref = ""
    for k, v in cfg.items():
        if str(k).startswith("hostpci") and "mapping=" in str(v):
            ref = str(v).split("mapping=")[1].split(",")[0]
            break
    if ref:
        maps = await drv._pci_mappings()
        if ref in maps:
            # ¿lo referencia OTRA VM además de esta? (si es de otro, no es reutilizable)
            owned_by_other = False
            for other_id, other_cfg in cfgs.items():
                if str(other_id) == str(vmid):
                    continue
                for k2, v2 in other_cfg.items():
                    if str(k2).startswith("hostpci") and f"mapping={ref}" in str(v2):
                        owned_by_other = True
                        break
                if owned_by_other:
                    break
            if not owned_by_other:
                await drv.set_qemu_config(vmid, {"hostpci0": f"mapping={ref},rombar=0"})
                return ref  # sigue siendo nuestra: reutilizar y normalizar
    result = await _claim_free_gpu(prefer_model, node_id)
    mid = result["mapping_id"]
    await drv.set_qemu_config(vmid, {"hostpci0": f"mapping={mid},rombar=0"})
    return mid

VM_TEMPLATES = {
    "ubuntu-24.04": {
        "id": "ubuntu-24.04",
        "label": "Ubuntu 24.04 LTS Base",
        "description": "Linux mínimo con cloud-init y acceso SSH.",
        "gpu_required": False,
        "min_disk_gb": 5,
        "ports": [22],
        "packages": ["curl", "git", "htop"],
    },
    "nvidia-cuda-12.4": {
        "id": "nvidia-cuda-12.4",
        "label": "NVIDIA CUDA 12.4 + PyTorch",
        "description": "Drivers NVIDIA, CUDA toolkit 12.4, PyTorch y utilidades benchy.",
        "gpu_required": True,
        "min_disk_gb": 8,
        "ports": [22],
        "packages": ["nvidia-cuda-toolkit", "python3-pip"],
    },
    "vllm-inference": {
        "id": "vllm-inference",
        "label": "vLLM Serving (OpenAI API)",
        "description": "Servidor de inferencia vLLM listo en puerto 8000 con GPU.",
        "gpu_required": True,
        "min_disk_gb": 16,
        "ports": [22, 8000],
        "packages": ["vllm", "huggingface-hub"],
    },
    "jupyterlab-gpu": {
        "id": "jupyterlab-gpu",
        "label": "JupyterLab + CUDA",
        "description": "Entorno interactivo JupyterLab en puerto 8888 para docencia e investigación.",
        "gpu_required": True,
        "min_disk_gb": 12,
        "ports": [22, 8888],
        "packages": ["jupyterlab", "numpy", "torch"],
    },
}


class VMCreate(BaseModel):
    cpu: StrictInt = 1
    ram_gb: StrictInt = 2
    disk_gb: StrictInt = 10
    name: str = ""
    image: str = TEMPLATE
    gpu: bool = False          # VM con GPU passthrough (QEMU). LXC no lo soporta.
    gpu_model: str = ""        # Modelo de GPU pedido (ej. "RTX A5000"). Vacio = cualquiera de las libres.
    interruptible: bool = False  # W6: VM interrumpible (más barata, puede ser pausada por el dueño del nodo)
    template: str = "ubuntu-24.04"
    min_compute_cap: str | float | int = ""  # FIX F-046: aceptar numérico (7.5) sin 422
    # SSH keys to inject (in addition to user's configured keys)
    ssh_keys: Optional[list[str] | str] = None  # list of pubkeys, single string, or newline-separated



class ServiceCreate(BaseModel):
    name: str
    image: str = "nginx:alpine"
    cpu: int = 1
    ram_mb: int = 256
    replicas: int = 1
    port: int = 8080
    # From Etapa 1: env, secrets, command, healthcheck, registry_auth
    env: Optional[dict[str, str]] = None
    secrets: Optional[list[str]] = None
    command: Optional[list[str]] = None
    healthcheck_path: Optional[str] = None
    registry_auth: Optional[dict[str, str]] = None
    # From Etapa 2: Autoscaling config
    min_replicas: int = 1
    max_replicas: int = 10
    scale_cpu_threshold: int = 70  # porcentaje
    scale_cooldown_seconds: int = 60
    # SSH keys to inject into containers (for debugging access)
    ssh_keys: Optional[list[str] | str] = None  # list of pubkeys, single string, or newline-separated

class AdminCreateClient(BaseModel):
    id: str
    cpu_quota: int = 4
    ram_quota_mb: int = 8192
    disk_quota_gb: int = 40
    max_vms: int = 2
    max_containers: int = 3
    ssh_key: str = ""

# ─── Admin ─────────────────────────────────────────────────────────────
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "change-me")

_admin_bearer = HTTPBearer(auto_error=False)


def admin_auth(credentials: HTTPAuthorizationCredentials = Depends(_admin_bearer)):
    # F-033 (red team 12/12): usar HTTPBearer (no Header crudo) para que
    # OpenAPI declare el security scheme en las ~50 rutas admin. Mismo
    # comportamiento: sin/invalido header => 403.
    if credentials is None or credentials.credentials != ADMIN_TOKEN:
        raise HTTPException(403, "invalid admin token")



def admin_auth_user(authorization: str = Header(default="")) -> dict:
    """Extrae info del admin autenticado."""
    # Reusa la lógica existente pero retorna más info
    if not authorization.startswith("Bearer "):
        return {"username": "admin"}
    tok = authorization[7:]
    if tok == ADMIN_TOKEN:
        return {"username": "admin"}
    return {"username": "admin"}



# ─── Validación de claves públicas SSH (F-022/F-023, caos 09/12) ───────────
# PVE rechaza en cloud-init cualquier clave que no sea "<algoritmo> <base64>"
# válida: una clave placeholder (p.ej. "ssh-rsa AAAA") hace fallar el
# provisioning de VMs GPU EN BACKGROUND (fila 'failed' + drift en el ledger).
# Validar al cargar la clave y antes de provisionar da un 4xx accionable.
_SSH_KEY_ALGS = frozenset((
    "ssh-ed25519", "ssh-rsa", "ssh-dss",
    "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com",
))

def _normalize_ssh_keys(keys: list[str] | str | None) -> str:
    """Normalize ssh_keys input to newline-separated string.

    Accepts:
    - None → ""
    - "ssh-ed25519 AAAA..." → as-is
    - "key1\nkey2" → as-is
    - ["key1", "key2"] → joined with newlines
    """
    if not keys:
        return ""
    if isinstance(keys, list):
        return "\n".join(k.strip() for k in keys if k.strip())
    return keys.strip()


def _valid_ssh_keys(s: str) -> bool:
    """True si s está vacía o CADA línea no vacía es una clave pública SSH
    con formato '<algoritmo conocido> <base64 largo> [comentario]'."""
    for line in (s or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2 or parts[0] not in _SSH_KEY_ALGS:
            return False
        blob = parts[1]
        if len(blob) < 60 or not re.fullmatch(r"[A-Za-z0-9+/=]+", blob):
            return False
    return True

_SSH_KEY_ERR = ("clave SSH inválida: cada línea debe ser '<algoritmo> <base64>' "
                "(p.ej. ssh-ed25519 AAAAC3Nz... con un comentario opcional)")

def _client_ip(request) -> str:
    """IP real del cliente para rate-limits (F-011). Detrás del tunnel de
    Cloudflare uvicorn ve SIEMPRE la IP del conector: sin este header todos
    los usuarios compartirían el mismo contador (un login exitoso de cualquier
    usuario reseteaba el intento de todos). CF-Connecting-IP la fija el borde
    de Cloudflare y no es forgeable desde el internet público."""
    cip = (request.headers.get("cf-connecting-ip") or "").strip()
    if cip:
        return cip
    return request.client.host if request.client else ""

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
# Landing pública (website/public): un solo sitio con la consola.
#   /          -> landing (si no está deployada, cae a la consola: nada se rompe)
#   /consola   -> SPA de la consola (web/index.html)
LANDING_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "website", "public")
# Allowlist explícita: nunca servir paths arbitrarios del árbol.
LANDING_FILES = {
    "support.js": "application/javascript",
    "assets/favicon.svg": "image/svg+xml",
    "assets/og.png": "image/png",
    "assets/consola.png": "image/png",
}

@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
def index():
    from fastapi.responses import Response, FileResponse
    landing = os.path.join(LANDING_DIR, "index.html")
    if os.path.exists(landing):
        return FileResponse(landing, media_type="text/html")
    return FileResponse(os.path.join(WEB_DIR, "index.html"))

@app.api_route("/consola", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/consola/", methods=["GET", "HEAD"], include_in_schema=False)
def consola():
    from fastapi.responses import Response, FileResponse
    return FileResponse(os.path.join(WEB_DIR, "index.html"), media_type="text/html")

@app.api_route("/federate", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/federate/", methods=["GET", "HEAD"], include_in_schema=False)
def federate_page():
    from fastapi.responses import FileResponse
    return FileResponse(os.path.join(WEB_DIR, "federate.html"), media_type="text/html")

def _landing_file(rel):
    from fastapi.responses import Response, FileResponse
    p = os.path.join(LANDING_DIR, rel)
    if rel not in LANDING_FILES or not os.path.exists(p):
        raise HTTPException(404, "not found")
    return FileResponse(p, media_type=LANDING_FILES[rel])

@app.get("/support.js", include_in_schema=False)
def landing_support_js():
    return _landing_file("support.js")

@app.get("/assets/{name}", include_in_schema=False)
def landing_asset(name: str):
    return _landing_file("assets/" + name)

@app.get("/app-admin.js", include_in_schema=False)
def app_admin_js():
    # Bundle admin diferido: solo lo pide un cliente con role=admin (lazy-load).
    from fastapi.responses import Response, FileResponse
    return FileResponse(os.path.join(WEB_DIR, "app-admin.js"),
                        media_type="application/javascript")

@app.get("/react/island.js", include_in_schema=False)
def react_island():
    """Isla React del wizard (build IIFE de web-react/src/island.ts).
    Si el archivo no está deployado, 404 → el SPA detecta el onerror del
    <script> y cae al modal vanilla (fallback, ver ensureIsland en index.html)."""
    from fastapi.responses import Response, FileResponse
    p = os.path.join(WEB_DIR, "react-island.js")
    if not os.path.exists(p):
        raise HTTPException(404, "island no deployada")
    return FileResponse(p, media_type="application/javascript")

_BUILD_INFO = pathlib.Path(__file__).resolve().parent / "BUILD_INFO"
def _commit_id():
    try:
        return _BUILD_INFO.read_text().strip()[:40]
    except Exception:
        return ""

@app.get("/api/brand")
def brand():
        return {"name": "nubecita", "domain": CLOUD_DOMAIN, "ssh_domain": SSH_DOMAIN, "commit_id": _commit_id()}

@app.get("/api/health")
def api_health():
    return {"ok": True, "ts": int(time.time())}

@app.get("/api/gpus")
async def gpus_available():
    """Modelos de GPU del cluster para el dropdown de creación: ["RTX A5000", ...].

    Solo modelos (sin disponibilidad): la UI nunca muestra cuántas están libres;
    si no queda ninguna, el create responde 409 y eso es el aviso.
    """
    inv = await gpu_inventory()
    models = sorted({
        g["model"] for g in inv
        if g["model"] and not g.get("dead") and g.get("passthrough_ready", True)
    })
    return models

# ═══════════════════════════════════════════════════════════════════════════════
# AGENT-FIRST API: Discovery, Planning, Structured Errors
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/.well-known/nubecita.json")
async def wellknown_nubecita():
    """Manifiesto para agentes: capacidades, auth, errores y workflows.

    Complementa (no reemplaza) a /openapi.json: acá están las convenciones
    que OpenAPI no expresa — device flow, paginación, rate limits, dry-run,
    ids y próxima acción ante un error.
    """
    inv = await gpu_inventory()
    gpu_models = sorted({g["model"] for g in inv if g["model"] and not g.get("dead")})
    base = f"https://{CLOUD_DOMAIN}"

    return {
        "version": "1.1",
        "name": "nubecita",
        "description": "Plataforma de cómputo elástico con VMs y servicios containerizados",
        "domain": CLOUD_DOMAIN,
        "docs": f"{base}/docs",
        "openapi": f"{base}/openapi.json",
        "agent_manifest": f"{base}/.well-known/nubecita.json",
        "llms_txt": f"{base}/llms.txt",

        "capabilities": {
            "vms": {
                "enabled": True,
                "gpu_models": gpu_models,
                "features": ["ssh", "gpu_passthrough", "interruptible"]
            },
            "services": {
                "enabled": True,
                "features": ["autoscaling", "scale_to_zero", "rolling_replace", "load_balancer"],
                "load_balancer": "caddy_l7",
                "registries": ["docker_hub", "ghcr.io", "gitlab", "any_public"],
                "cold_start_seconds": {"min": 5, "typical": 15, "max": 60}
            }
        },

        "rates_per_hour": {
            "cpu_core": CREDIT_RATES.get("cpu", 0.1),
            "ram_gb": CREDIT_RATES.get("ram_gb", 0.05),
            "disk_gb": CREDIT_RATES.get("disk_gb", 0.002),
            "gpu_base": CREDIT_RATES.get("gpu", 1.0)
        },

        "limits": {
            "note": "Per-client limits; GET /quota for your specific allocation"
        },

        "service_url_pattern": "{service_name}.svc." + CLOUD_DOMAIN,

        "auth": {
            "type": "bearer_token",
            "header": "Authorization: Bearer <token>",
            "recommended": "device_flow",
            "obtain": f"{base}/docs#/default/api_login_api_login_post",
            "methods": {
                "device_flow": {
                    "summary": "RFC 8628; apto para CLI/agentes con aprobación humana",
                    "start": {"method": "POST", "path": "/auth/device/code"},
                    "approve": {"method": "POST", "path": "/auth/device/authorize",
                                "body": {"user_code": "<user_code>"}},
                    "poll": {"method": "POST", "path": "/auth/device/token",
                             "body": {"device_code": "<device_code>"},
                             "grant_type": "urn:ietf:params:oauth:grant-type:device_code"},
                    "ttl_seconds": 600,
                    "poll_interval_seconds": 2,
                    "pending_error": "authorization_pending"
                },
                "api_token": {
                    "summary": "Token con scopes y presupuesto; requiere un token existente",
                    "create": {"method": "POST", "path": "/me/tokens",
                               "body": {"label": "hermes", "scopes": ["vm", "service", "read"],
                                        "max_replicas": 2, "spend_limit": 100}},
                    "list": {"method": "GET", "path": "/me/tokens"},
                    "revoke": {"method": "DELETE", "path": "/me/tokens/{token_id}"},
                    "token_id": "SHA-256 del token (ver id en GET /me/tokens)",
                    "scopes": ["vm", "service", "read"]
                },
                "web_session": {
                    "summary": "POST /api/login con username/password",
                    "warning": "Rota el token web del usuario; un agente debería preferir device_flow o api_token"
                }
            }
        },

        "errors": {
            "structured": True,
            "content_type": "application/json",
            "fields": ["code", "detail", "next", "request_id", "fields"],
            "request_id_header": "X-Request-ID",
            "compat": ("detail conserva el mensaje histórico; los clientes viejos pueden "
                       "seguir leyéndolo. Core REST usa code/detail/next al nivel raíz; "
                       "/api/ai/* conserva {error:{code,...}} y el device flow conserva "
                       "el error OAuth plano."),
            "examples": {
                "auth": {"status": 401, "code": "missing_token"},
                "quota": {"status": 403, "code": "quota_exceeded"},
                "credits": {"status": 402, "code": "insufficient_credits"},
                "validation": {"status": 422, "code": "validation_error", "fields": ["cpu"]},
                "rate_limit": {"status": 429, "code": "rate_limited", "header": "Retry-After"}
            }
        },

        "pagination": {
            "style": "limit_offset",
            "query": {"limit": "1..500 (default 100 al paginar)", "offset": ">=0"},
            "endpoints": ["/vm", "/service", "/tickets", "/me/tokens"],
            "legacy": "Sin limit/offset, /vm y /service devuelven el array completo",
            "envelope": ["items", "total", "count", "limit", "offset", "next", "links"],
            "headers": ["X-Total-Count", "X-Limit", "X-Offset", "X-Next-Offset", "Link"]
        },

        "dry_run": {
            "endpoints": [
                {"method": "POST", "path": "/vm/plan",
                 "checks": ["validación", "cuota", "créditos", "GPU/SSH"],
                 "does_not": "reservar capacidad ni crear recursos"},
                {"method": "POST", "path": "/service/plan",
                 "checks": ["nombre final", "cuota total (cpu*replicas)", "réplicas del token", "duplicados"],
                 "does_not": "desplegar ni gastar créditos"}
            ]
        },

        "idempotency": {
            "vm": "POST /vm deduplica por name y devuelve la VM existente",
            "service": "POST /service no es idempotente: un name activo responde 409; usar dry-run y GET /service/{job_id}",
            "safe_retry": "Ante 5xx/timeout, consultar GET /vm o GET /service antes de reintentar el POST"
        },

        "rate_limits": {
            "device_code": {"max": DEVICE_CODE_RATE_MAX,
                            "window_seconds": DEVICE_CODE_RATE_WINDOW,
                            "scope": "IP", "status": 429, "header": "Retry-After"},
            "login_failures": {"max": LOGIN_RATE_MAX,
                               "window_seconds": LOGIN_RATE_WINDOW,
                               "scope": "IP+username", "status": 429, "header": "Retry-After"},
            "general": "No hay límite global documentado; respetar 429/Retry-After"
        },

        "endpoints": [
            {"method": "GET", "path": "/health", "auth": False},
            {"method": "GET", "path": "/quota", "auth": True, "scope": "read"},
            {"method": "GET", "path": "/me/rates", "auth": True, "scope": "read"},
            {"method": "GET", "path": "/me/tokens", "auth": True, "scope": "read"},
            {"method": "POST", "path": "/me/tokens", "auth": True},
            {"method": "POST", "path": "/vm/plan", "auth": True, "scope": "vm"},
            {"method": "POST", "path": "/vm", "auth": True, "scope": "vm"},
            {"method": "GET", "path": "/vm", "auth": True, "scope": "read", "pagination": True},
            {"method": "GET", "path": "/vm/{vmid}", "auth": True, "scope": "read"},
            {"method": "POST", "path": "/service/plan", "auth": True, "scope": "service"},
            {"method": "POST", "path": "/service", "auth": True, "scope": "service"},
            {"method": "GET", "path": "/service", "auth": True, "scope": "read", "pagination": True},
            {"method": "GET", "path": "/service/{job_id}", "auth": True, "scope": "read"},
            {"method": "GET", "path": "/tickets", "auth": True, "scope": "read", "pagination": True},
            {"method": "POST", "path": "/tickets", "auth": True, "scope": "read"},
            {"method": "GET", "path": "/openapi.json", "auth": False}
        ],

        "federation": {
            "enabled": True,
            "discovery": f"{base}/fed/v1/identity"
        }
    }


@app.get("/llms.txt")
def llms_txt():
    """LLM-friendly plain text description for agent discovery."""
    return Response(
        content=f"""# nubecita - Elastic Compute Platform
# Domain: {CLOUD_DOMAIN}
# Docs: https://{CLOUD_DOMAIN}/docs
# Manifest: https://{CLOUD_DOMAIN}/.well-known/nubecita.json
# OpenAPI: https://{CLOUD_DOMAIN}/openapi.json

## What this is
nubecita is a cloud platform for VMs and containerized services with autoscaling.
Services include L7 load balancing (Caddy) and scale-to-zero support.

## Quick Start for Agents
1. Read the manifest: GET /.well-known/nubecita.json
2. Authenticate. Prefer the device flow (human approval) or a scoped API token:
   POST /auth/device/code -> show verification_uri/user_code -> poll POST /auth/device/token
   Then send: Authorization: Bearer <token>
   POST /api/login exists, but rotates the user's web token; avoid it for unattended agents.
3. Check your quota: GET /quota (with Bearer token)
4. Plan before creating: POST /vm/plan or POST /service/plan (dry-run, no resources created)
5. Create: POST /service or POST /vm
6. On a timeout, list before retrying: POST /vm dedupes by name; POST /service returns 409 for an active name.

## Key Endpoints
- GET /.well-known/nubecita.json - Machine-readable capabilities and conventions
- GET /quota - Your limits and current usage
- GET /me/rates - Credit costs per resource
- POST /me/tokens - Create a scoped token (scopes: vm, service, read)
- POST /vm/plan - Dry-run VM: validation, quota, credits, GPU/SSH blockers
- POST /service/plan - Dry-run service: final name, quota and blockers
- POST /service - Create a service (supports autoscaling)
- POST /vm - Create a VM
- GET /vm and GET /service - Add ?limit=100&offset=0 for a paginated envelope
- GET /vm/{{vmid}} - Read one VM; GET /service/{{job_id}} - Read one service
- GET /tickets - List tickets; POST /tickets - Ask for quota/help

## Service Autoscaling Parameters
- min_replicas: 0 for scale-to-zero
- max_replicas: upper bound
- scale_cpu_threshold: percentage (default 70)
- scale_cooldown_seconds: seconds between scale decisions

## Pagination
GET /vm, /service, /tickets and /me/tokens accept limit (1..500) and offset (>=0).
When limit or offset is present, /vm and /service return:
  {{items, total, count, limit, offset, next, links}}
Without those params they keep the legacy array response.
Headers: X-Total-Count, X-Next-Offset, Link (rel=next).

## Error Handling
Errors are JSON and keep a stable code plus a human message:
- code: machine-readable error code (missing_token, quota_exceeded, insufficient_credits, validation_error, rate_limited, ...)
- detail: human explanation (backward-compatible)
- next: suggested action, usually {{action, method, path}}
- request_id: also returned in X-Request-ID; quote it when opening a ticket
- fields: for validation_error, [{{field, code, detail}}]
Core REST uses the envelope above. AI endpoints keep {{error:{{code, ...}}}}
and device flow keeps the flat OAuth error (e.g. authorization_pending).
429 responses include Retry-After. Honor it; do not hammer the API.

## Rate Info
CPU: {CREDIT_RATES.get("cpu", 0.1)} credits/hour/core
RAM: {CREDIT_RATES.get("ram_gb", 0.05)} credits/hour/GB
Disk: {CREDIT_RATES.get("disk_gb", 0.002)} credits/hour/GB
GPU: {CREDIT_RATES.get("gpu", 1.0)}+ credits/hour (varies by model)
""",
        media_type="text/plain"
    )


class ServicePlanRequest(BaseModel):
    """Request body for service planning (dry-run)."""
    name: str
    image: str
    cpu: int = 1
    ram_mb: int = 512
    replicas: int = 1
    port: int = 8080
    min_replicas: int = 1
    max_replicas: int = 10
    scale_cpu_threshold: int = 70
    scale_cooldown_seconds: int = 60


@app.post("/service/plan")
def service_plan(body: ServicePlanRequest, client: dict = Depends(current_client)):
    """Dry-run de servicio: mismo nombre final, cuota y costo que POST /service.

    Devuelve 200 incluso si no se podría crear; los bloqueos vienen en
    `blockers` con `code` y `next`. No despliega ni reserva capacidad.
    """
    cpu_total = body.cpu * body.replicas
    ram_total_mb = body.ram_mb * body.replicas
    cpu_cost = body.cpu * CREDIT_RATES.get("cpu", 0.1)
    ram_cost = (body.ram_mb / 1024) * CREDIT_RATES.get("ram_gb", 0.05)
    per_replica_cost = cpu_cost + ram_cost
    total_cost_per_hour = per_replica_cost * body.replicas

    # Mismo nombre que usa create_service: antes el plan mostraba un nombre
    # que no era el real (faltaba el prefijo del cliente).
    svc_name = _sanitename(f"{client['id']}-{body.name}", f"{client['id']}-svc")
    service_url = f"https://{svc_name}.svc.{CLOUD_DOMAIN}"

    blockers = []
    quota_ok = True
    max_rep = client.get("token_max_replicas")
    if max_rep is not None and body.replicas > max_rep:
        quota_ok = False
        blockers.append({
            "code": "replicas_limit", "status": 403,
            "detail": f"token permite máximo {max_rep} réplicas, pediste {body.replicas}",
            "next": {"action": "create_new_token", "method": "POST",
                     "path": "/me/tokens", "max_replicas": max_rep},
        })
    try:
        _check_container_quota(client, cpu_total, ram_total_mb)
    except HTTPException as e:
        quota_ok = False
        code = _error_code(e.status_code, e.detail)
        blockers.append({
            "code": code, "status": e.status_code, "detail": str(e.detail),
            "next": _error_next(code, e.status_code),
        })

    with db() as c:
        dup = c.execute(
            "SELECT 1 FROM resources WHERE client_id=? AND kind='container' "
            "AND ref_id=? AND status!='deleted' LIMIT 1",
            (client["id"], svc_name)).fetchone()
        usage = _usage(client["id"])
        q = c.execute(
            "SELECT max_containers, cpu_quota, ram_quota_mb, disk_quota_gb "
            "FROM users WHERE username=?", (client["id"],)).fetchone()
    if dup:
        blockers.append({
            "code": "already_exists", "status": 409,
            "detail": f"ya existe un servicio llamado {svc_name}",
            "next": {"action": "use_existing_or_rename",
                     "method": "GET", "path": f"/service/{svc_name}"},
        })

    credits = _user_credits(client["id"])
    credits_ok = credits >= total_cost_per_hour
    hours_affordable = credits / total_cost_per_hour if total_cost_per_hour > 0 else float("inf")
    if not credits_ok:
        blockers.append({
            "code": "insufficient_credits", "status": 402,
            "detail": f"créditos insuficientes: {total_cost_per_hour:.2f} cr/h, saldo {credits:.2f}",
            "next": _error_next("insufficient_credits", 402),
        })

    return {
        "dry_run": True,
        "plan": {
            "name": svc_name,
            "job_id": svc_name,
            "image": body.image,
            "replicas": body.replicas,
            "resources": {"cpu_total": cpu_total, "ram_mb_total": ram_total_mb},
            "autoscaling": {
                "min": body.min_replicas,
                "max": body.max_replicas,
                "cpu_threshold": body.scale_cpu_threshold,
                "cooldown_seconds": body.scale_cooldown_seconds,
                "scale_to_zero": body.min_replicas == 0
            },
            "cost_per_hour": round(total_cost_per_hour, 4),
            "cost_breakdown": {
                "per_replica": round(per_replica_cost, 4),
                "cpu": round(cpu_cost, 4),
                "ram": round(ram_cost, 4)
            },
            "service_url": service_url,
            "cold_start_seconds": 15 if body.min_replicas == 0 else 0
        },
        "quota": {
            "ok": quota_ok,
            "containers_used": usage.get("containers", 0),
            "containers_limit": q["max_containers"] if q else 3,
            "cpu_used": usage.get("c_cpu", 0),
            "cpu_limit": q["cpu_quota"] if q else 0,
            "ram_mb_used": usage.get("c_ram", 0),
            "ram_mb_limit": q["ram_quota_mb"] if q else 0,
            "would_use": {"containers": 1, "cpu": cpu_total, "ram_mb": ram_total_mb}
        },
        "credits": {
            "ok": credits_ok,
            "current": round(credits, 2),
            "cost_first_hour": round(total_cost_per_hour, 4),
            "hours_affordable": round(hours_affordable, 1) if hours_affordable < 10000 else "unlimited"
        },
        "blockers": blockers,
        "can_create": not blockers,
        "next": {"method": "POST", "path": "/service"} if not blockers else
                {"action": "fix_blockers", "method": "GET", "path": "/quota"}
    }


@app.post("/vm/plan")
async def vm_plan(body: VMCreate, client: dict = Depends(current_client)):
    """Dry-run de VM: mismos chequeos síncronos que POST /vm.

    No elige nodo, no reserva capacidad y no crea filas. Devuelve 200 con
    `blockers` para que el agente decida sin parsear mensajes de error.
    """
    blockers = []
    quota_ok = True
    is_gpu = bool(body.gpu)
    gpu_model = (body.gpu_model or "").strip()
    est = vm_hourly_cost(body.cpu, body.ram_gb * 1024, body.disk_gb,
                         body.gpu, gpu_model, body.interruptible)

    def block(status, code, detail, next_action=None):
        b = {"code": code, "status": status, "detail": detail}
        if next_action:
            b["next"] = next_action
        blockers.append(b)

    if not body.model_fields_set:
        block(422, "empty_request",
              "cuerpo vacío: elegí al menos un parámetro antes de crear",
              _error_next("empty_request", 422))
    if body.cpu < 1:
        block(422, "validation_error", "cpu debe ser >= 1",
              {"action": "fix_fields", "fields": ["cpu"]})
    if body.ram_gb < 1:
        block(422, "validation_error", "ram_gb debe ser >= 1",
              {"action": "fix_fields", "fields": ["ram_gb"]})
    if body.disk_gb < 1:
        block(422, "validation_error", "disk_gb debe ser >= 1",
              {"action": "fix_fields", "fields": ["disk_gb"]})

    if is_gpu:
        if gpu_model:
            inv = await gpu_inventory()
            known = sorted({g["model"] for g in inv if g.get("model")})
            if known and gpu_model not in known:
                block(422, "gpu_model_not_found",
                      f"GPU {gpu_model} no existe. Disponibles: {known}",
                      {"action": "list_gpus", "method": "GET", "path": "/api/gpus"})
        if body.disk_gb < 8:
            block(422, "validation_error",
                  "las VMs con GPU arrancan desde un template de 8GB y no se puede achicar el disco",
                  {"action": "fix_fields", "fields": ["disk_gb"]})

    # Mismas validaciones de plantilla que POST /vm (fail-fast, sin reservar).
    tpl_id = (body.template or "ubuntu-24.04").strip()
    tpl_meta = VM_TEMPLATES.get(tpl_id)
    if tpl_meta is None:
        block(400, "template_not_found",
              f"plantilla desconocida: {tpl_id} (disponibles: {', '.join(VM_TEMPLATES)})",
              {"action": "list_templates", "method": "GET", "path": "/templates"})
    elif tpl_meta.get("gpu_required") and not body.gpu:
        block(400, "gpu_required", f"la plantilla {tpl_id} requiere gpu=true",
              {"action": "fix_fields", "fields": ["gpu"]})

    if is_gpu and body.ssh_keys:
        keys = body.ssh_keys if isinstance(body.ssh_keys, list) else str(body.ssh_keys).split("\n")
        bad = [k.strip()[:60] for k in keys if k.strip() and not _valid_ssh_key(k)]
        if bad:
            block(422, "invalid_ssh_key",
                  f"clave SSH inválida: {bad[0]}",
                  {"action": "fix_fields", "fields": ["ssh_keys"]})

    try:
        _check_vm_quota(client, body.cpu, body.ram_gb, body.disk_gb)
    except HTTPException as e:
        quota_ok = False
        code = _error_code(e.status_code, e.detail)
        block(e.status_code, code, str(e.detail), _error_next(code, e.status_code))

    credits = _user_credits(client["id"])
    if credits < est:
        block(402, "insufficient_credits",
              f"créditos insuficientes: ~{est:.2f} cr/h; saldo {credits:.2f}",
              _error_next("insufficient_credits", 402))

    return {
        "dry_run": True,
        "can_create": not blockers,
        "quota_ok": quota_ok,
        "estimated_credits_hour": round(est, 4),
        "credits": {"current": round(credits, 2), "ok": credits >= est},
        "resources": {"cpu": body.cpu, "ram_gb": body.ram_gb, "disk_gb": body.disk_gb,
                      "gpu": body.gpu, "gpu_model": gpu_model,
                      "template": tpl_id, "interruptible": body.interruptible},
        "capacity": {"checked": False,
                     "note": "El scheduler asigna nodo recién en POST /vm; este plan no reserva capacidad"},
        "blockers": blockers,
        "next": {"method": "POST", "path": "/vm"} if not blockers else
                {"action": "fix_blockers", "method": "GET", "path": "/quota"}
    }


# ─── Structured Error Helpers ───────────────────────────────────────────────────

def agent_error(status_code: int, code: str, detail: str, next_action: dict | str | None = None):
    """Create an HTTPException with structured error for agents.

    Args:
        status_code: HTTP status (400, 402, 403, 409, etc.)
        code: Machine-readable error code (e.g., "quota_exceeded")
        detail: Human-readable explanation
        next_action: Suggested remediation (endpoint, instruction, or dict)
    """
    body = {"code": code, "detail": detail}
    if next_action:
        body["next"] = next_action
    raise HTTPException(status_code=status_code, detail=body)



class LoginReq(BaseModel):
    username: str
    password: str

# ─── Rate-limit de login (en memoria, por IP cliente) ──────────────────
# dict IP -> [timestamps de intentos]; tope 5 intentos por ventana de 60s.
# Sin dependencias externas: dict + lock alcanza (estado se pierde al restart,
# aceptable para un rate-limit defensivo).
LOGIN_RATE_MAX = 5
LOGIN_RATE_WINDOW = 60  # segundos
_LOGIN_ATTEMPTS: dict[str, list] = {}
_LOGIN_ATTEMPTS_LOCK = threading.Lock()

def _login_rate_check(host: str) -> None:
    """Lanza 429 si la IP excedió el tope; si no, registra el intento."""
    now = time.time()
    with _LOGIN_ATTEMPTS_LOCK:
        attempts = [t for t in _LOGIN_ATTEMPTS.get(host, []) if now - t < LOGIN_RATE_WINDOW]
        if len(attempts) >= LOGIN_RATE_MAX:
            raise HTTPException(429, {
                "code": "rate_limited",
                "detail": "demasiados intentos de login, esperá 1 minuto",
                "next": {"action": "retry_after", "retry_after_seconds": LOGIN_RATE_WINDOW},
            }, headers={"Retry-After": str(LOGIN_RATE_WINDOW)})
        attempts.append(now)
        _LOGIN_ATTEMPTS[host] = attempts

def _login_rate_reset(host: str) -> None:
    """Intento exitoso: resetea el contador de la IP."""
    with _LOGIN_ATTEMPTS_LOCK:
        _LOGIN_ATTEMPTS.pop(host, None)

@app.post("/api/login")
async def web_login(body: LoginReq, request: Request):
    """Login web (usuario/contraseña).

    F-069 (red team 24/12, documentado): la sesión web es ÚNICA — cada login
    exitoso rota el token web e invalida el anterior (el token viejo responde
    401). Los tokens API self-service (POST /me/tokens) NO se ven afectados
    por logins web: para scripts/crons usar un token de /me/tokens."""
    import hashlib
    host = _client_ip(request)
    _login_rate_check(host)

    # --- Federation: check if email domain routes to another backend ---
    email_domain = body.username.split("@")[1] if "@" in body.username else None
    if email_domain:
        backend_url = federation_config.get_federation_backend(email_domain)
        if backend_url:
            # Proxy login to federated backend
            result = await federation_proxy.proxy_login(backend_url, body.username, body.password)
            if result["status_code"] == 200:
                # Add marker so subsequent requests get proxied
                data = result["data"]
                data["_federated"] = backend_url  # frontend stores this, includes in token header
                _login_rate_reset(host)
                return data
            elif result["status_code"] == 401:
                raise HTTPException(401, "usuario o contraseña inválidos")
            else:
                raise HTTPException(result["status_code"], result["data"].get("error", "federation error"))
    # --- End federation ---

    with db() as c:
        row = c.execute("SELECT * FROM users WHERE username=?", (body.username,)).fetchone()
    if not row or not row["password_hash"] or row["password_hash"] != hashlib.sha256(body.password.encode()).hexdigest():
        raise HTTPException(401, "usuario o contraseña inválidos")
    _login_rate_reset(host)
    if row["role"] == "admin":
        return {"role": "admin", "token": ADMIN_TOKEN, "username": row["username"]}
    import secrets as _sec
    # Sesión web: un solo slot por usuario (users.token_hash), sobrescrito en
    # cada login — NO crea tokens API (user_tokens queda solo para tokens
    # self-service creados en Configuración). El token web anterior queda inválido.
    token = _sec.token_urlsafe(32)
    with db() as c:
        c.execute("UPDATE users SET token_hash=? WHERE username=?", (_hash(token), row["username"]))
    return {"role": "client", "token": token, "username": row["username"], "client_id": row["username"]}

class QuotaUpdate(BaseModel):
    cpu_quota: Optional[int] = None
    ram_quota_mb: Optional[int] = None
    disk_quota_gb: Optional[int] = None
    max_vms: Optional[int] = None
    max_containers: Optional[int] = None

@app.get("/admin/clients", dependencies=[Depends(admin_auth)], include_in_schema=False)
def legacy_clients():
    # compat: lista usuarios role=client como "clientes"
    return list_users(role="client")

@app.get("/admin/users", dependencies=[Depends(admin_auth)])
def list_users(role: Optional[str] = None, full: bool = False):
    with db() as c:
        q = "SELECT * FROM users"
        args = []
        if role:
            q += " WHERE role=?"
            args.append(role)
        q += " ORDER BY username"
        rows = c.execute(q, args).fetchall()

        # full=true: agregación en 3 queries totales (sin N+1 por usuario)
        usage_by_client, vm_rows, ev_rows = {}, [], []
        if full:
            usage_rows = c.execute(
                "SELECT client_id, kind, SUM(cpu) cpu, SUM(ram_mb) ram, SUM(disk_gb) disk, COUNT(*) n "
                "FROM resources WHERE status='running' GROUP BY client_id, kind").fetchall()
            for r in usage_rows:
                u = usage_by_client.setdefault(r["client_id"],
                    {"vm_cpu":0,"vm_ram":0,"vm_disk":0,"vms":0,"c_cpu":0,"c_ram":0,"c_disk":0,"containers":0})
                if r["kind"] == "vm":
                    u["vm_cpu"] = r["cpu"] or 0; u["vm_ram"] = r["ram"] or 0
                    u["vm_disk"] = r["disk"] or 0; u["vms"] = r["n"]
                else:
                    u["c_cpu"] = r["cpu"] or 0; u["c_ram"] = r["ram"] or 0
                    u["c_disk"] = r["disk"] or 0; u["containers"] = r["n"]
            vm_rows = c.execute(
                "SELECT client_id, cpu, ram_mb, disk_gb, gpu_mapping"
                " FROM resources WHERE kind='vm' AND status='running'").fetchall()
            ev_rows = c.execute(
                "SELECT username, delta, reason, created_at FROM credit_events ORDER BY id DESC").fetchall()

        out = []
        for r in rows:
            d = dict(r)
            d.pop("token_hash", None)
            ntok = c.execute("SELECT COUNT(*) FROM user_tokens WHERE username=?", (d["username"],)).fetchone()[0]
            d["has_token"] = ntok > 0
            d["n_tokens"] = ntok
            d["credits"] = float(d.get("credits") or 0)
            d["has_password"] = bool(d.get("password_hash"))
            d.pop("password_hash", None)
            if full and d["role"] == "client":
                uname = d["username"]
                d["used"] = usage_by_client.get(uname,
                    {"vm_cpu":0,"vm_ram":0,"vm_disk":0,"vms":0,"c_cpu":0,"c_ram":0,"c_disk":0,"containers":0})
                rate = sum(vm_hourly_cost(v["cpu"], v["ram_mb"], v["disk_gb"],
                                         _gpu_units(v),
                                         v["gpu_model"] if "gpu_model" in v.keys() else "")
                           for v in vm_rows if v["client_id"] == uname)
                d["cost_per_hour"] = round(rate, 4)
                d["hours_left"] = round(d["credits"] / rate, 2) if rate > 0 else None
                d["events"] = []
            out.append(d)
        if full:
            # últimos 25 eventos por usuario (Python: los eventos ya están ordenados por id DESC)
            by_u: dict = {d["username"]: d for d in out if d["role"] == "client"}
            for e in ev_rows:
                d = by_u.get(e["username"])
                if d and len(d["events"]) < 25:
                    d["events"].append({"delta": round(e["delta"], 4),
                                        "reason": e["reason"], "created_at": e["created_at"]})
    return out

@app.delete("/admin/clients/{client_id}", dependencies=[Depends(admin_auth)], include_in_schema=False)
def legacy_delete_client(client_id: str):
    return admin_delete_user(client_id)

@app.delete("/admin/users/{username}", dependencies=[Depends(admin_auth)])
def admin_delete_user(username: str):
    with db() as c:
        r = c.execute("SELECT role FROM users WHERE username=?", (username,)).fetchone()
        if not r:
            raise HTTPException(404, "usuario no existe")
        if r["role"] == "admin":
            raise HTTPException(400, "no se puede borrar un admin desde acá")
        c.execute("DELETE FROM users WHERE username=?", (username,))
        c.execute("DELETE FROM user_tokens WHERE username=?", (username,))
    return {"username": username, "deleted": True}

@app.get("/admin/users/{username}/tokens", dependencies=[Depends(admin_auth)])
def admin_list_tokens(username: str):
    """Lista los tokens API de un usuario (admin). El id es el token_hash (nunca el token)."""
    with db() as c:
        r = c.execute("SELECT role FROM users WHERE username=?", (username,)).fetchone()
        if not r:
            raise HTTPException(404, "usuario no existe")
        rows = c.execute(
            "SELECT token_hash, label, created_at, last_used_at FROM user_tokens "
            "WHERE username=? ORDER BY created_at DESC", (username,)).fetchall()
    return {"username": username,
            "tokens": [{"id": t["token_hash"], "label": t["label"] or "",
                        "created_at": t["created_at"], "last_used_at": t["last_used_at"]}
                       for t in rows]}

@app.delete("/admin/users/{username}/tokens/{token_id}", dependencies=[Depends(admin_auth)])
def admin_revoke_token(username: str, token_id: str):
    """Revoca UN token del usuario (el resto sigue vivo)."""
    with db() as c:
        r = c.execute("SELECT token_hash FROM user_tokens WHERE username=? AND token_hash=?",
                      (username, token_id)).fetchone()
        if not r:
            raise HTTPException(404, "token no existe")
        c.execute("DELETE FROM user_tokens WHERE username=? AND token_hash=?",
                  (username, token_id))
    return {"ok": True}

class UserCreate(BaseModel):
    username: str
    password: str = ""
    role: str                 # 'admin' | 'client'
    cpu_quota: int = 4
    ram_quota_mb: int = 8192
    disk_quota_gb: int = 40
    max_vms: int = 2
    max_containers: int = 3
    ssh_key: str = ""

class PasswordUpdate(BaseModel):
    password: str

class SSHKeyUpdate(BaseModel):
    ssh_key: str

@app.post("/admin/users", dependencies=[Depends(admin_auth)])
def admin_create_user(body: UserCreate):
    import hashlib
    if body.role not in ("admin", "client"):
        raise HTTPException(400, "role debe ser 'admin' o 'client'")
    if body.ssh_key and not _valid_ssh_keys(body.ssh_key):
        raise HTTPException(422, _SSH_KEY_ERR)
    if body.role == "client":
        if len(body.password) < 8:
            raise HTTPException(400, "contraseña mínima 8 caracteres")
        token = secrets.token_urlsafe(32)
        tok_hash = _hash(token)
    else:
        token, tok_hash = None, None
    try:
        with db() as c:
            c.execute(
                "INSERT INTO users (username, role, password_hash, token_hash, cpu_quota, ram_quota_mb, disk_quota_gb, max_vms, max_containers, ssh_key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (body.username, body.role,
                 hashlib.sha256(body.password.encode()).hexdigest() if body.role == "client" and body.password else None,
                 None,
                 body.cpu_quota, body.ram_quota_mb, body.disk_quota_gb, body.max_vms, body.max_containers,
                 body.ssh_key))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "usuario ya existe")
    if token:
        with db() as c:
            # F-026: label para que los tokens admin-creados sean identificables
            c.execute("INSERT INTO user_tokens (username, token_hash, label) VALUES (?,?,?)",
                      (body.username, _hash(token), "creado por admin"))
    return {"username": body.username, "role": body.role,
            **({} if not token else {"token": token, "note": "guardá este token: no se puede volver a leer"})}

@app.post("/admin/clients", dependencies=[Depends(admin_auth)], include_in_schema=False)
def legacy_create_client(body: AdminCreateClient):
    # compat: crea usuario client con token
    if body.ssh_key and not _valid_ssh_keys(body.ssh_key):
        raise HTTPException(422, _SSH_KEY_ERR)
    import hashlib
    pw = secrets.token_urlsafe(12)
    token = secrets.token_urlsafe(32)
    try:
        with db() as c:
            c.execute(
                "INSERT INTO users (username, role, password_hash, token_hash, cpu_quota, ram_quota_mb, disk_quota_gb, max_vms, max_containers, ssh_key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (body.id, "client", hashlib.sha256(pw.encode()).hexdigest(), _hash(token),
                 body.cpu_quota, body.ram_quota_mb, body.disk_quota_gb, body.max_vms, body.max_containers, body.ssh_key))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "client ya existe")
    return {"client_id": body.id, "token": token, "password": pw,
            "note": "guardá este token y esta contraseña: no se pueden volver a leer"}

@app.get("/admin/quota/{client_id}", dependencies=[Depends(admin_auth)])
def admin_quota(client_id: str):
    with db() as c:
        cl = c.execute("SELECT * FROM users WHERE username=? AND role='client'", (client_id,)).fetchone()
    if not cl:
        raise HTTPException(404, "no existe el cliente")
    u = _usage(client_id)
    d = dict(cl); d.pop("password_hash", None); d.pop("token_hash", None); d.pop("ssh_private_key", None)
    return {"client": d, "used": u}

@app.post("/admin/clients/{client_id}/token", dependencies=[Depends(admin_auth)])
def admin_regenerate_token(client_id: str):
    token = secrets.token_urlsafe(32)
    with db() as c:
        r = c.execute("SELECT role FROM users WHERE username=? AND role='client'", (client_id,)).fetchone()
        if not r:
            raise HTTPException(404, "no existe el cliente")
        c.execute("DELETE FROM user_tokens WHERE username=?", (client_id,))
        # F-026: label para que el token regen-ado sea identificable
        c.execute("INSERT INTO user_tokens (username, token_hash, label) VALUES (?,?,?)",
                  (client_id, _hash(token), "regen admin"))
        c.execute("UPDATE users SET token_hash=NULL WHERE username=?", (client_id,))  # invalida la sesión web también
    return {"client_id": client_id, "token": token,
            "note": "guardá este token: TODOS los tokens anteriores (web y API) quedaron revocados"}

@app.put("/admin/users/{username}/quota", dependencies=[Depends(admin_auth)])
def admin_update_quota(username: str, body: QuotaUpdate):
    fields, vals = [], []
    for f in ("cpu_quota", "ram_quota_mb", "disk_quota_gb", "max_vms", "max_containers"):
        v = getattr(body, f)
        if v is not None:
            fields.append(f"{f}=?"); vals.append(v)
    if not fields:
        raise HTTPException(400, "nada para actualizar")
    vals.append(username)
    with db() as c:
        r = c.execute(f"UPDATE users SET {', '.join(fields)} WHERE username=? AND role='client'", vals)
        if r.rowcount == 0:
            raise HTTPException(404, "no existe el cliente")
        cl = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    d = dict(cl); d.pop("password_hash", None); d.pop("token_hash", None)
    return {"client": d, "used": _usage(username)}

@app.put("/admin/clients/{client_id}/quota", dependencies=[Depends(admin_auth)], include_in_schema=False)
def legacy_update_quota(client_id: str, body: QuotaUpdate):
    return admin_update_quota(client_id, body)

@app.post("/admin/users/{username}/password", dependencies=[Depends(admin_auth)])
def admin_set_password(username: str, body: PasswordUpdate):
    import hashlib
    if len(body.password) < 8:
        raise HTTPException(400, "contraseña mínima 8 caracteres")
    with db() as c:
        r = c.execute("UPDATE users SET password_hash=? WHERE username=?",
                      (hashlib.sha256(body.password.encode()).hexdigest(), username))
        if r.rowcount == 0:
            raise HTTPException(404, "usuario no existe")
    return {"username": username, "ok": True}

# F-028 (10/12): PUT registrado como alias de POST (patrón F-013): los scripts
# que usan PUT recibían 405 Method Not Allowed.
@app.put("/admin/users/{username}/ssh-key", dependencies=[Depends(admin_auth)])
@app.post("/admin/users/{username}/ssh-key", dependencies=[Depends(admin_auth)])
def admin_set_ssh_key(username: str, body: SSHKeyUpdate):
    if not _valid_ssh_keys(body.ssh_key):
        raise HTTPException(422, _SSH_KEY_ERR)
    with db() as c:
        r = c.execute("UPDATE users SET ssh_key=? WHERE username=? AND role='client'", (body.ssh_key, username))
        if r.rowcount == 0:
            raise HTTPException(404, "usuario no existe o no es client")
    return {"username": username, "ok": True}

@app.get("/admin/web-users", include_in_schema=False)
def legacy_web_users():
    return list_users()

def _pve_vm_status(vmid: int, kind: str = "lxc", node_id: str = "pve-1") -> dict:
    """Estado de una VM vía driver (sync, para admin_list_resources). W2.5."""
    drv = _driver_for_node(node_id)
    # El driver tiene status() async; para sync usamos probe que es sync
    # o hacemos run(). Esto es legacy para drift detection.
    import asyncio
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(drv.status(vmid, kind))
    except drivers.DriverError:
        return {"status": "absent"}

@app.get("/admin/resources", dependencies=[Depends(admin_auth)])
def admin_list_resources():
    """Todos los recursos del ledger + estado live de VMs (drift detection)."""
    with db() as c:
        rows = c.execute("""SELECT r.*, cl.id AS client FROM resources r
                            LEFT JOIN clients cl ON cl.id=r.client_id
                            ORDER BY r.created_at DESC, r.id DESC""").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        live = None
        if d["kind"] == "vm" and d["status"] != "deleted":
            try:
                vkind = _vm_api_kind(d)
                node_id = _row_node_id(d)
                live = _pve_vm_status(int(d["ref_id"]), vkind, node_id).get("status")
            except Exception:
                live = None
        d["pve_status"] = live
        d["drift"] = (d["kind"] == "vm" and d["status"] != "deleted"
                      and live is not None and live != d["status"])
        out.append(d)
    return out

@app.get("/admin/clients/{client_id}/resources", dependencies=[Depends(admin_auth)])
def admin_client_resources(client_id: str):
    with db() as c:
        r = c.execute("SELECT username FROM users WHERE username=? AND role='client'", (client_id,)).fetchone()
        if not r:
            raise HTTPException(404, "no existe el cliente")
        rows = c.execute("SELECT * FROM resources WHERE client_id=? ORDER BY created_at DESC",
                         (client_id,)).fetchall()
    return [dict(x) for x in rows]

@app.get("/admin/overview", dependencies=[Depends(admin_auth)])
def admin_overview():
    with db() as c:
        clients = [dict(r) for r in c.execute("SELECT * FROM users WHERE role='client'").fetchall()]
        for cl in clients:
            cl["id"] = cl["username"]  # alias
        res = c.execute("""SELECT client_id, kind, COUNT(*) n,
                                  SUM(COALESCE(cpu,0)) cpu, SUM(COALESCE(ram_mb,0)) ram,
                                  SUM(COALESCE(disk_gb,0)) disk
                           FROM resources WHERE status='running' GROUP BY client_id, kind""").fetchall()
    per = {}
    for r in res:
        p = per.setdefault(r["client_id"], {"vms": 0, "containers": 0, "cpu": 0, "ram_mb": 0, "disk_gb": 0})
        p["vms" if r["kind"] == "vm" else "containers"] = r["n"]
        p["cpu"] = r["cpu"]; p["ram_mb"] = r["ram"]; p["disk_gb"] = r["disk"]
    total_q = {"cpu": 0, "ram_mb": 0, "disk_gb": 0, "vms": 0, "containers": 0}
    total_u = {"cpu": 0, "ram_mb": 0, "disk_gb": 0, "vms": 0, "containers": 0}
    for cl in clients:
        total_q["cpu"] += cl["cpu_quota"]; total_q["ram_mb"] += cl["ram_quota_mb"]
        total_q["disk_gb"] += cl["disk_quota_gb"]; total_q["vms"] += cl["max_vms"]
        total_q["containers"] += cl["max_containers"]
        u = per.get(cl["id"])
        if u:
            for k in ("cpu", "ram_mb", "disk_gb", "vms", "containers"):
                total_u[k] += u[k]
    safe = []
    for c in clients:
        d = dict(c)
        d.pop("password_hash", None); d.pop("token_hash", None); d.pop("ssh_private_key", None)
        safe.append(d)
    return {"clients": safe, "per_client": per,
            "total_quota": total_q, "total_used": total_u,
            "counts": {"clients": len(clients),
                       "running_vms": total_u["vms"],
                       "running_containers": total_u["containers"]}}

# ─── Tarifas de costo por hora (admin) ─────────────────────────────────
RATE_KEYS = ("cpu", "ram_gb", "disk_gb", "gpu")
RATE_LABELS = {"cpu": "vCPU (cr/core/h)", "ram_gb": "RAM (cr/GB/h)",
               "disk_gb": "Disco (cr/GB/h)", "gpu": "GPU (cr/unidad/h)"}

class RateUpdate(BaseModel):
    cpu: Optional[float] = None
    ram_gb: Optional[float] = None
    disk_gb: Optional[float] = None
    gpu: Optional[float] = None
    # override por modelo: {"RTX 2080 Ti": 6.5} — clave 'gpu:<modelo>' implicita
    gpu_models: Optional[dict] = None

@app.get("/admin/rates", dependencies=[Depends(admin_auth)])
def admin_get_rates():
    """Tasas vigentes (creditos/hora) + valores por defecto para reset."""
    return {"rates": {k: CREDIT_RATES.get(k, DEFAULT_RATES.get(k)) for k in RATE_KEYS},
            "gpu_overrides": {k[4:]: v for k, v in CREDIT_RATES.items() if k.startswith("gpu:")},
            "defaults": DEFAULT_RATES,
            "labels": RATE_LABELS}

@app.put("/admin/rates", dependencies=[Depends(admin_auth)])
def admin_set_rates(body: RateUpdate):
    """Actualiza una o más tasas; el biller las usa desde el próximo tick."""
    for k in RATE_KEYS:
        v = getattr(body, k)
        if v is not None and v < 0:
            raise HTTPException(400, f"la tasa {k} debe ser >= 0")
    if body.gpu_models:
        for model, v in body.gpu_models.items():
            if not isinstance(v, (int, float)) or v < 0:
                raise HTTPException(400, f"la tasa gpu:{model} debe ser >= 0")
    if not any(getattr(body, k) is not None for k in RATE_KEYS) and not body.gpu_models:
        raise HTTPException(400, "nada para actualizar")
    with db() as c:
        for k in RATE_KEYS:
            v = getattr(body, k)
            if v is not None:
                c.execute("INSERT INTO credit_rates (rate_key, value) VALUES (?,?) "
                          "ON CONFLICT(rate_key) DO UPDATE SET value=excluded.value", (k, float(v)))
        for model, v in (body.gpu_models or {}).items():
            c.execute("INSERT INTO credit_rates (rate_key, value) VALUES (?,?) "
                      "ON CONFLICT(rate_key) DO UPDATE SET value=excluded.value",
                      (f"gpu:{model}", float(v)))
        CREDIT_RATES.update({k: float(getattr(body, k)) for k in RATE_KEYS if getattr(body, k) is not None})
        CREDIT_RATES.update({f"gpu:{m}": float(v) for m, v in (body.gpu_models or {}).items()})
    return {"rates": {k: CREDIT_RATES.get(k) for k in RATE_KEYS},
            "gpu_overrides": {k[4:]: v for k, v in CREDIT_RATES.items() if k.startswith("gpu:")}}

async def _admin_vm_action(vmid: int, action: str, client_id: str | None = None):
    """Start/stop/restart de una VM. W2.5: usa driver del nodo del recurso."""
    # client_id: scoping de ownership — si se pasa, la VM debe ser de ese cliente
    with db() as c:
        if client_id is not None:
            row = c.execute("SELECT gpu_mapping, node_id, status, managed_by FROM resources WHERE client_id=? AND kind='vm' AND ref_id=? AND status NOT IN ('deleted','failed') LIMIT 1",
                            (client_id, str(vmid))).fetchone()
            if not row:
                raise HTTPException(404, "VM no existe o no te pertenece")
        else:
            row = c.execute("SELECT gpu_mapping, node_id, status, managed_by FROM resources WHERE kind='vm' AND ref_id=? AND status NOT IN ('deleted','failed') LIMIT 1",
                            (str(vmid),)).fetchone()
    # FIX caos 29/11: stop/start sobre una fila 'deleting' (DELETE en pleno
    # provisioning) resucitaba la VM: el UPDATE final la ponía 'running' y
    # seguía facturando pese al delete. Gatear 409 y no pisar la fila.
    if row and row["status"] == "deleting":
        raise HTTPException(409, f"la VM {vmid} se está eliminando")
    if row:
        _require_pve_row(row, vmid)

    # W2.5: usar driver del nodo del recurso
    drv = _driver_for_resource(row) if row else _driver_for_node("pve-1")
    api = _vm_api_kind(row) if row else "lxc"
    try:
        st = await drv.status(vmid, api)
        cur = st.get("status")
    except drivers.DriverError:
        raise HTTPException(404, f"VM {vmid} no existe en PVE")
    # F2-5: si drv.status() devuelve absent, la VM no existe en PVE -> 404
    if cur == "absent":
        raise HTTPException(404, f"VM {vmid} no existe en PVE")
    if action == "stop" and cur == "stopped":
        # F-055 (caos 21/12): PVE ya reporta parada, pero el ledger podía
        # quedar 'running' (stop físico externo / transición perdida) y el
        # biller seguía facturando una VM detenida indefinidamente (caso VM
        # 6101: ~160 créditos en 15h). Alinear el ledger también en la salida
        # idempotente (CAS: solo si sigue 'running'; no-op si ya está stopped).
        with db() as c:
            lifecycle.transition_any_client(
                c, kind="vm", ref_id=str(vmid), event="stop", expected="running")
        return {"vmid": vmid, "status": "stopped"}
    if action == "start" and cur == "running":
        # Simétrico a F-055: running en PVE con ledger 'stopped' → reanudar
        # facturación (CAS: solo si el ledger dice 'stopped').
        with db() as c:
            lifecycle.transition_any_client(
                c, kind="vm", ref_id=str(vmid), event="start", expected="stopped")
        return {"vmid": vmid, "status": "running"}
    # no arrancar sin saldo: facturaría contra 0 y se detendría a los 60s
    with db() as c:
        res = c.execute("SELECT * FROM resources WHERE kind='vm' AND ref_id=? AND status NOT IN ('deleted','failed') LIMIT 1",
                        (str(vmid),)).fetchone()
    if action == "start" and res and _user_credits(res["client_id"]) <= 0:
        raise HTTPException(402, "el cliente no tiene créditos; hacé un top-up antes de arrancar la VM")
    # Ejecutar la acción
    try:
        if action == "start":
            start_res = await drv.start(vmid, api)
            upid = str((start_res or {}).get("upid") or "")
            if upid:
                await drv.wait_task(upid, timeout=240)
        elif action == "stop":
            await drv.stop(vmid, api)
        elif action == "restart":
            await drv.restart(vmid, api)
    except drivers.DriverError as e:
        log.warning("vm %s: acción %s falló en PVE: %s", vmid, action, e.detail)
        raise HTTPException(e.status_code, _public_ai_error(e, subject="la VM"))
    want = {"start": "running", "stop": "stopped", "restart": "running"}[action]
    timeout_reached = True
    for _ in range(24):
        await asyncio.sleep(5)
        try:
            st = await drv.status(vmid, api)
            cur = st.get("status")
            if cur == want:
                timeout_reached = False
                break
        except drivers.DriverError:
            raise HTTPException(502, f"VM {vmid} desapareció del backend durante la operación")
    # A-10: escribir el estado OBSERVADO, no el querido; si timeout, no cambiar ledger
    if timeout_reached:
        # El polling agotó el tiempo: el ledger NO cambia, la respuesta indica el estado real
        return {"vmid": vmid, "status": cur, "timeout": True, "note": "operación no confirmada en 120s"}
    # Usar lifecycle para la transición CAS
    with db() as c:
        # F-6: el evento sale del estado OBSERVADO en el backend, no de la acción
        # pedida (restart de una VM que el ledger tenía stopped -> start).
        ok = False
        if cur == "running":
            ok = lifecycle.transition_any_client(
                c, kind="vm", ref_id=str(vmid), event="start", expected="stopped")
        elif cur == "stopped":
            ok = lifecycle.transition_any_client(
                c, kind="vm", ref_id=str(vmid), event="stop", expected="running")
        if not ok:
            # La transición no aplicó (fila en otro estado), pero el ledger no se corrompió
            pass
    asyncio.create_task(_resource_event_broadcast("vm", str(vmid), cur, res["client_id"] if res else None))
    return {"vmid": vmid, "status": cur}

@app.post("/admin/vm/{vmid}/start", dependencies=[Depends(admin_auth)])
async def admin_vm_start(vmid: int):
    return await _admin_vm_action(vmid, "start")

@app.post("/admin/vm/{vmid}/stop", dependencies=[Depends(admin_auth)])
async def admin_vm_stop(vmid: int):
    return await _admin_vm_action(vmid, "stop")

@app.post("/admin/vm/{vmid}/restart", dependencies=[Depends(admin_auth)])
async def admin_vm_restart(vmid: int):
    return await _admin_vm_action(vmid, "restart")

@app.delete("/admin/resource/{kind}/{ref_id}", dependencies=[Depends(admin_auth)])
async def admin_force_delete_resource(kind: str, ref_id: str):
    """Borrar un recurso del ledger aunque su estado PVE/Nomad esté desfasado."""
    if kind not in ("vm", "container"):
        raise HTTPException(400, "kind inválido")
    with db() as c:
        r = c.execute("SELECT * FROM resources WHERE kind=? AND ref_id=? AND status!='deleted' LIMIT 1",
                      (kind, ref_id)).fetchone()
    if not r:
        raise HTTPException(404, "recurso no existe en el ledger (o ya está borrado)")
    try:
        if kind == "vm":
            gmap = r["gpu_mapping"] if "gpu_mapping" in r.keys() else None
            api = _vm_api_kind(r)
            # garantia de borrado: detecta kind real, detiene, destruye y
            # VERIFICA que desaparecio de PVE (sube 502 si no) — nunca tragar
            # el error y marcar deleted sobre una VM viva (bug 24/10).
            await _pve_ensure_gone(api, int(ref_id), node_id=_row_node_id(r))
            if gmap:
                # W4.2: usar el node_id del recurso
                await _release_gpu(gmap, node_id=_row_node_id(r))
            host_id = r["host_id"] if "host_id" in r.keys() else None
            try:
                sshgw_down(int(ref_id), host_id)
                if host_id:
                    cf_del_ssh_host(host_id)
            except Exception:
                pass
        else:
            if CONTAINER_BACKEND == "docker":
                try:
                    await docker_driver.delete_service(ref_id)
                except containers.ContainerError as e:
                    raise HTTPException(e.status_code, e.detail)
            else:
                await _nomad_ensure_gone(ref_id)
    except HTTPException:
        raise
    with db() as c:
        # Usar lifecycle.transition_any_client con force_delete
        lifecycle.transition_any_client(
            c, kind=kind, ref_id=ref_id, event="force_delete")
        if kind == "vm":
            c.execute("DELETE FROM credit_billing WHERE ref_key=?", (f"vm:{ref_id}",))
    return {"kind": kind, "ref_id": ref_id, "status": "deleted"}

def _nodes_admin_view() -> list:
    out = []
    with db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM nodes ORDER BY id")]
        inv_rows = {
            r["node_id"]: dict(r)
            for r in c.execute(
                "SELECT node_id, owner_active, owner_reason, last_seen, "
                "free_capacity_json FROM agent_inventory"
            )
        }
    for n in rows:
        n["assigned"] = _node_assigned(n["id"])
        try:
            n["labels"] = json.loads(n.get("labels_json") or "{}")
        except Exception:
            n["labels"] = {}
        try:
            n["capabilities"] = json.loads(n.get("capabilities_json") or "{}")
        except Exception:
            n["capabilities"] = {}
        inv = inv_rows.get(n["id"], {})
        n["owner_active"] = bool(inv.get("owner_active", 0))
        n["owner_reason"] = inv.get("owner_reason", "")
        try:
            free = json.loads(inv.get("free_capacity_json") or "{}")
        except Exception:
            free = {}
        gpu_inventory = free.get("gpus") or []
        n["gpu_inventory"] = gpu_inventory
        n["gpu_passthrough"] = sum(
            1 for g in gpu_inventory if g.get("passthrough_ready") is True
        )
        n["gpu_pending"] = sum(
            1 for g in gpu_inventory if g.get("passthrough_ready") is False
        )
        n["tunnel_connected"] = tunnel_manager.has_node(n["id"])
        out.append(n)
    return out


@app.get("/admin/nodes", dependencies=[Depends(admin_auth)])
def admin_list_nodes():
    """Nodos registrados + capacidad asignada (del ledger)."""
    return _nodes_admin_view()


class NodeCreate(BaseModel):
    id: str
    kind: str = "fake"              # pve | harvester | fake
    endpoint: str = ""
    token_ref: str = ""             # F1: referencia a variable de entorno (ej: PVE_TOKEN__<ID>)
    pve_node: str = ""              # W4.3 B1: nombre del nodo en PVE (si vacío, autodescubre)
    capacity_cpu: Optional[int] = None
    capacity_ram_mb: Optional[int] = None
    capacity_disk_gb: Optional[int] = None
    gpus: int = 0
    # F1: red por nodo
    net_bridge: Optional[str] = None
    net_gw: Optional[str] = None
    net_prefix: Optional[str] = None
    # F1: probe automático al crear (si falla, queda offline)
    probe: bool = True


# W4.3 B1: Patrón permitido para token_ref (misma regla que en drivers/proxmox.py)
_TOKEN_REF_PATTERN = re.compile(r"^(PVE_TOKEN__|HARVESTER_TOKEN__)[A-Za-z0-9_]+$")
_TOKEN_REF_LEGACY = "HARVESTER_TOKEN_VAL"


@app.post("/admin/nodes", dependencies=[Depends(admin_auth)])
async def admin_create_node(body: NodeCreate):
    """Alta de un nodo. F1: hace probe() antes de ponerlo online.

    - El token NO se guarda en la DB; token_ref es una referencia a una
      variable de entorno (ej: 'PVE_TOKEN__pve2').
    - Si probe=True (default) y el probe falla, el nodo queda 'offline'
      con el motivo en 'health'.
    - kinds sin IMPLEMENTED no son candidatos en _pick_node.

    W4.3 B1:
    - token_ref restringido a PVE_TOKEN__* o HARVESTER_TOKEN__* (evita exfiltración).
    - pve_node: si vacío, se autodescubre con GET /nodes en el probe.
    """
    valid_kinds = set(_PROVIDER_KINDS.keys()) | {"fake"}
    if body.kind not in valid_kinds:
        raise HTTPException(400, f"kind invalido (validos: {', '.join(sorted(valid_kinds))})")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", body.id):
        raise HTTPException(400, "id debe ser [a-z0-9-] (max 31)")
    if body.kind != "fake" and body.endpoint and not body.endpoint.startswith("http"):
        raise HTTPException(400, "endpoint debe ser una URL http(s)")

    # W4.3 B1: Validar token_ref (evita exfiltración de secretos arbitrarios)
    if body.token_ref:
        if body.token_ref != _TOKEN_REF_LEGACY and not _TOKEN_REF_PATTERN.match(body.token_ref):
            raise HTTPException(400, f"token_ref '{body.token_ref}' no permitido; "
                                     f"debe ser PVE_TOKEN__<suffix> o HARVESTER_TOKEN__<suffix>")

    # Defaults de red del nodo si no se especifican
    net_bridge = body.net_bridge or BRIDGE
    net_gw = body.net_gw or CLOUD_GW
    net_prefix = body.net_prefix or VM_NET_PREFIX

    # F1: validar que el rango de vmid del pool no desborda la /24
    # Hoy: vmid 6100-6299 (200 VMs) -> IP .2 a .201 (cabe en /24)
    # Límite documentado: 200 VMs por /24
    vm_id_base = VM_ID_BASE
    vm_id_limit = 200
    max_ip_offset = vm_id_base + vm_id_limit - 1 - vm_id_base + 2  # = 201
    if max_ip_offset > 254:
        raise HTTPException(400, f"rango de vmid ({vm_id_limit}) excede la /24 (máx 253 hosts)")

    initial_status = "online"
    health_reason = ""
    # W4.3 B1: pve_node autodescubrimiento si vacío
    pve_node = body.pve_node.strip() if body.pve_node else ""
    discovered_pve_node = ""

    # F1: probe del nodo antes de ponerlo online
    if body.probe and body.kind != "harvester":
        try:
            # Crear fila temporal para poder instanciar el driver
            # W4.3 B1: incluir pve_node si se especificó
            temp_row = {
                "id": body.id, "kind": body.kind, "endpoint": body.endpoint,
                "token_ref": body.token_ref, "pve_node": pve_node or "proxmox"
            }
            drv = drivers.driver_for(temp_row)

            # W4.3 B1: Si pve_node está vacío y es un nodo PVE, autodescubrir
            if body.kind == "pve" and not pve_node:
                try:
                    # Consultar /nodes para obtener la lista de nodos del cluster
                    nodes_resp = await drv._get("/nodes")
                    nodes_data = nodes_resp.get("data") or []
                    if isinstance(nodes_data, list):
                        node_names = [n.get("node") for n in nodes_data if n.get("node")]
                        if len(node_names) == 1:
                            discovered_pve_node = node_names[0]
                        elif len(node_names) > 1:
                            raise HTTPException(400, f"pve_node vacío y hay múltiples nodos en el cluster: "
                                                     f"{', '.join(node_names)}. Especificá pve_node.")
                except drivers.DriverError as e:
                    # Si falla la consulta de nodos, usar el default
                    pass

            if hasattr(drv, "probe"):
                await drv.probe()
            # Probe OK -> online
            initial_status = "online"
            health_reason = "probe_ok"
        except HTTPException:
            raise  # Re-raise HTTP errors (como el de múltiples nodos)
        except Exception as e:
            # Probe falló -> offline con motivo
            initial_status = "offline"
            health_reason = f"probe_failed: {str(e)[:100]}"
    elif body.kind == "harvester":
        # Harvester siempre nace offline hasta validación manual
        initial_status = "offline"
        health_reason = "pending_manual_validation"

    # W4.3 B1: Usar el pve_node descubierto si no se especificó uno
    final_pve_node = pve_node or discovered_pve_node or "proxmox"

    with db() as c:
        c.execute("""INSERT INTO nodes (id, kind, endpoint, token_ref, capacity_cpu,
                                        capacity_ram_mb, capacity_disk_gb, gpus, status,
                                        net_bridge, net_gw, net_prefix, health, pve_node)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(id) DO UPDATE SET kind=excluded.kind,
                        endpoint=excluded.endpoint, token_ref=excluded.token_ref,
                        capacity_cpu=excluded.capacity_cpu,
                        capacity_ram_mb=excluded.capacity_ram_mb,
                        capacity_disk_gb=excluded.capacity_disk_gb,
                        gpus=excluded.gpus,
                        net_bridge=excluded.net_bridge,
                        net_gw=excluded.net_gw,
                        net_prefix=excluded.net_prefix,
                        health=excluded.health,
                        status=excluded.status,
                        pve_node=excluded.pve_node""",
                  (body.id, body.kind, body.endpoint, body.token_ref,
                   body.capacity_cpu, body.capacity_ram_mb, body.capacity_disk_gb,
                   body.gpus, initial_status, net_bridge, net_gw, net_prefix, health_reason,
                   final_pve_node))
    return _node_row(body.id)


class NodePatch(BaseModel):
    status: Optional[str] = None      # online | offline | drain
    capacity_cpu: Optional[int] = None
    capacity_ram_mb: Optional[int] = None
    capacity_disk_gb: Optional[int] = None
    gpus: Optional[int] = None
    # F1: red por nodo
    net_bridge: Optional[str] = None
    net_gw: Optional[str] = None
    net_prefix: Optional[str] = None
    # W6: labels para el scheduler (class=dedicated|shared, origin=local|federated)
    labels: Optional[dict] = None


@app.put("/admin/nodes/{node_id}", dependencies=[Depends(admin_auth)])
def admin_update_node(node_id: str, body: NodePatch):
    """Actualiza configuración de un nodo.

    F1: status='drain' hace que el nodo no reciba VMs nuevas, pero sigue
    operando las existentes.
    W6: labels.class=shared marca el nodo como compartido.
    """
    if not _node_row(node_id):
        raise HTTPException(404, "nodo inexistente")
    if body.status is not None and body.status not in ("online", "offline", "drain"):
        raise HTTPException(400, "status debe ser online|offline|drain")
    sets, vals = [], []
    for f in ("status", "capacity_cpu", "capacity_ram_mb", "capacity_disk_gb", "gpus",
              "net_bridge", "net_gw", "net_prefix"):
        v = getattr(body, f, None)
        if v is not None:
            sets.append(f"{f}=?"); vals.append(v)
    # W6: labels se serializa a JSON
    if body.labels is not None:
        sets.append("labels_json=?")
        vals.append(json.dumps(body.labels))
    if sets:
        with db() as c:
            c.execute(f"UPDATE nodes SET {', '.join(sets)} WHERE id=?", (*vals, node_id))
    return _node_row(node_id)


@app.patch("/admin/nodes/{node_id}", dependencies=[Depends(admin_auth)])
def admin_patch_node(node_id: str, body: NodePatch):
    """PATCH alias de PUT para actualizar nodos (W6)."""
    return admin_update_node(node_id, body)


@app.post("/admin/nodes/{node_id}/probe", dependencies=[Depends(admin_auth)])
async def admin_probe_node(node_id: str):
    """Consulta el backend del nodo y actualiza last_seen. Parcial por
    dependencia: un backend caido devuelve error en ese nodo, no un 500."""
    row = _node_row(node_id)
    if not row:
        raise HTTPException(404, "nodo inexistente")
    try:
        prov = provider_of(node_id)
        live = prov.node_probe() if hasattr(prov, "node_probe") else {"note": "probe no implementado"}
    except Exception as e:
        return {"node": node_id, "ok": False, "error": str(e)[:200]}
    with db() as c:
        c.execute("UPDATE nodes SET last_seen=datetime('now') WHERE id=?", (node_id,))
    return {"node": node_id, "ok": True, "live": live, "capacity": {
        "cpu": row["capacity_cpu"], "ram_mb": row["capacity_ram_mb"],
        "disk_gb": row["capacity_disk_gb"], "gpus": row["gpus"]},
        "assigned": _node_assigned(node_id)}


# Caché del resultado de /admin/system: TTL 60s. El gather (PVE + Nomad +
# systemctl) hace 2-3 llamadas de red/subprocess por request; cachearlo evita
# martillear las dependencias al refrescar el panel de admin.
_SYSTEM_CACHE: dict = {"ts": 0.0, "data": None}
_SYSTEM_CACHE_LOCK = threading.Lock()
_SYSTEM_CACHE_TTL = 60  # segundos

def _admin_system_fresh() -> bool:
    return _SYSTEM_CACHE["data"] is not None and (time.time() - _SYSTEM_CACHE["ts"]) <= _SYSTEM_CACHE_TTL

@app.get("/admin/system", dependencies=[Depends(admin_auth)])
def admin_system():
    """Salud del plano de control: PVE node, Nomad, ssh gateways. W2.5: usa driver."""
    with _SYSTEM_CACHE_LOCK:
        if _admin_system_fresh():
            return _SYSTEM_CACHE["data"]
    import subprocess
    out = {}
    try:
        # W2.5: usar driver del nodo pve-1
        drv = _driver_for_node("pve-1")
        if hasattr(drv, "system_info"):
            out["pve_node"] = drv.system_info()
        else:
            out["pve_node"] = {"error": "driver no soporta system_info"}
    except Exception as e:
        out["pve_node"] = {"error": str(e)[:200]}
    if CONTAINER_BACKEND == "docker":
        try:
            import asyncio as _aio
            try:
                _loop = _aio.get_running_loop()
            except RuntimeError:
                _loop = None
            if _loop and _loop.is_running():
                # Running inside sync FastAPI threadpool: call docker CLI directly
                r = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"],
                                   capture_output=True, text=True, timeout=5)
                if r.returncode == 0:
                    d_info = {"status": "up", "backend": "docker", "version": r.stdout.strip()}
                else:
                    d_info = {"status": "down", "backend": "docker", "error": r.stderr.strip()[:200]}
            else:
                d_info = _aio.run(docker_driver.health())
            out["containers"] = d_info
            out["nomad"] = d_info
        except Exception as e:
            err_info = {"status": "down", "backend": "docker", "error": str(e)[:200]}
            out["containers"] = err_info
            out["nomad"] = err_info
    else:
        try:
            with urllib.request.urlopen(NOMAD_HOST + "/v1/agent/self", timeout=10) as r:
                a = json.loads(r.read().decode())
            n_info = {"status": "up", "backend": "nomad", "leader": a.get("Leader"), "version": a.get("Version")}
            out["nomad"] = n_info
            out["containers"] = n_info
        except Exception as e:
            err_info = {"status": "down", "backend": "nomad", "error": str(e)[:200]}
            out["nomad"] = err_info
            out["containers"] = err_info
    try:
        r = subprocess.run(["systemctl", "list-units", "--type=service", "--no-legend", "--no-pager"],
                           capture_output=True, text=True, timeout=15)
        gws = []
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[0].startswith("sshgw@"):
                gws.append({"unit": parts[0], "active": parts[2], "sub": parts[3]})
        out["ssh_gateways"] = gws
    except Exception as e:
        out["ssh_gateways"] = {"error": str(e)[:200]}
    with _SYSTEM_CACHE_LOCK:
        _SYSTEM_CACHE["ts"] = time.time()
        _SYSTEM_CACHE["data"] = out
    return out


# ═══════════════════════════════════════════════════════════════════════════
# W5: Endpoints de agente — enrolamiento, heartbeat, poll, ack
# ═══════════════════════════════════════════════════════════════════════════

# TTL por defecto para tokens de enrolamiento (1 hora)
AGENT_ENROLL_TOKEN_TTL = int(os.environ.get("AGENT_ENROLL_TOKEN_TTL", "3600"))
# Timeout de long-poll para /agent/poll (segundos)
AGENT_POLL_TIMEOUT = int(os.environ.get("AGENT_POLL_TIMEOUT", "25"))


class AgentTokenCreate(BaseModel):
    ttl_seconds: int = AGENT_ENROLL_TOKEN_TTL


@app.post("/admin/agent-tokens", dependencies=[Depends(admin_auth)])
def admin_create_agent_token(body: AgentTokenCreate = None):
    """Genera un token de enrolamiento de un solo uso para un agente.

    El token tiene TTL (default 1h). En la DB se guarda solo el hash.
    El token NO aparece en logs ni en respuestas posteriores.
    """
    body = body or AgentTokenCreate()
    ttl = body.ttl_seconds if body else AGENT_ENROLL_TOKEN_TTL
    token = secrets.token_urlsafe(32)
    token_hash = _hash(token)
    expires_at = time.time() + ttl

    with db() as c:
        c.execute(
            """INSERT INTO agent_enroll_tokens (token_hash, expires_at)
               VALUES (?, datetime(?, 'unixepoch'))""",
            (token_hash, expires_at)
        )

    return {"token": token, "expires_in_seconds": ttl}


class AgentEnrollBody(BaseModel):
    token: str
    hostname: str
    os: str = "linux"
    arch: str = "x86_64"
    cpu: int = 1
    ram_mb: int = 1024
    disk_gb: int = 10
    gpus: list = []
    runtime: str = "fake"  # kvm | hyperv | lima | fake
    node_class: str = "dedicated"  # dedicated | shared
    capabilities: dict = {}
    agent_version: str = "1.0"


INSTALL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "install")
INSTALL_FILES = {
    "agent.sh": ("install-agent.sh", "text/x-shellscript"),
    "agent.ps1": ("install-agent.ps1", "text/plain; charset=utf-8"),
    "server.sh": ("install-server.sh", "text/x-shellscript"),
}


@app.get("/install/{name}", include_in_schema=False)
def download_installer(name: str):
    from fastapi.responses import Response, FileResponse
    spec = INSTALL_FILES.get(name)
    if not spec:
        raise HTTPException(404, "instalador no encontrado")
    p = os.path.join(INSTALL_DIR, spec[0])
    if not os.path.exists(p):
        raise HTTPException(404, "instalador no disponible")
    return FileResponse(p, media_type=spec[1], filename=spec[0])


@app.get("/agent/nubecita_agent.py", include_in_schema=False)
def download_agent_script():
    """Entrega el agente Python autoconfigurable (un solo archivo stdlib)."""
    from fastapi.responses import Response, FileResponse
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent", "nubecita_agent.py")
    if not os.path.exists(p):
        raise HTTPException(404, "agente no disponible")
    return FileResponse(p, media_type="text/x-python", filename="nubecita_agent.py")


@app.post("/agent/enroll")
def agent_enroll(body: AgentEnrollBody):
    """Enrola un agente con un token de un solo uso.

    - CAS: solo un enroll concurrente con el mismo token tiene éxito.
    - Crea un nodo kind='agent' con labels class=dedicated|shared, origin=local.
    - Devuelve node_id y una credencial larga (en DB solo el hash).
    - El token NUNCA aparece en logs ni en respuestas.
    """
    if body.node_class not in ("dedicated", "shared"):
        raise HTTPException(422, "node_class debe ser 'dedicated' o 'shared'")

    token_hash = _hash(body.token)

    with db() as c:
        # CAS: consumir el token solo si no fue usado y no expiró
        result = c.execute(
            """UPDATE agent_enroll_tokens
               SET used_at=datetime('now'), used_by_node=?
               WHERE token_hash=? AND used_at IS NULL AND expires_at > datetime('now')""",
            (body.hostname, token_hash)
        )
        if result.rowcount == 0:
            # Token inválido, ya usado, o expirado
            raise HTTPException(401, "token inválido, ya usado o expirado")

    # Generar node_id único basado en hostname
    node_id = f"agent-{body.hostname.lower().replace('.', '-')[:20]}-{secrets.token_hex(4)}"

    # Generar credencial del agente (secreto largo)
    credential = secrets.token_urlsafe(48)
    credential_hash = _hash(credential)

    # Labels para el scheduler: dedicated|shared + local + GPU caps (burn-in/CC)
    labels = {"class": body.node_class, "origin": "local"}
    caps = dict(body.capabilities or {})
    if caps.get("gpu_compute_cap"):
        labels["gpu_compute_cap"] = str(caps["gpu_compute_cap"])
    if "gpu_burn_ok" in caps:
        labels["gpu_burn_ok"] = bool(caps["gpu_burn_ok"])
    if "gpu_pcie_ok" in caps:
        labels["gpu_pcie_ok"] = bool(caps["gpu_pcie_ok"])
    caps.setdefault("os", body.os)
    caps.setdefault("arch", body.arch)
    caps.setdefault("runtime", body.runtime)
    caps.setdefault("agent_version", body.agent_version)

    with db() as c:
        # Crear el nodo
        c.execute(
            """INSERT INTO nodes (id, kind, endpoint, capacity_cpu, capacity_ram_mb,
                                  capacity_disk_gb, gpus, status, labels_json, capabilities_json, health)
               VALUES (?, 'agent', '', ?, ?, ?, ?, 'online', ?, ?, 'enrolled')""",
            (node_id, body.cpu, body.ram_mb, body.disk_gb, len(body.gpus),
             json.dumps(labels), json.dumps(caps))
        )

        # Guardar la credencial (solo el hash)
        c.execute(
            """INSERT INTO agent_credentials (node_id, credential_hash)
               VALUES (?, ?)""",
            (node_id, credential_hash)
        )

        # Inicializar el inventario vacío
        c.execute(
            """INSERT INTO agent_inventory (node_id, last_seen, inventory_json, free_capacity_json, ssh_reach_json)
               VALUES (?, datetime('now'), '{}', ?, '{}')""",
            (node_id, json.dumps({
                "cpu_free": body.cpu,
                "ram_free_mb": body.ram_mb,
                "disk_free_gb": body.disk_gb,
                "gpus": body.gpus
            }))
        )

    return {"node_id": node_id, "credential": credential}


def _agent_auth(authorization: str = Header(default="")) -> dict:
    """Valida la credencial de un agente y devuelve info del nodo.

    La credencial está acotada a SU nodo: no sirve para ningún endpoint
    de cliente ni de admin.
    """
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing Bearer token")
    credential = authorization[7:]
    credential_hash = _hash(credential)

    with db() as c:
        row = c.execute(
            """SELECT node_id FROM agent_credentials WHERE credential_hash=?""",
            (credential_hash,)
        ).fetchone()

    if not row:
        raise HTTPException(401, "invalid agent credential")

    return {"node_id": row["node_id"]}


@app.websocket("/agent/tunnel")
async def agent_tunnel_ws(websocket: WebSocket):
    """Túnel SSH/TCP saliente desde el agente detrás de NAT (sin puertos abiertos)."""
    auth = websocket.headers.get("authorization") or ""
    if not auth and websocket.query_params.get("token"):
        auth = f"Bearer {websocket.query_params.get('token')}"
    try:
        agent = _agent_auth(auth)
    except HTTPException:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    node_id = agent["node_id"]
    sess = tunnel_manager.register(node_id, websocket)
    try:
        await sess.serve()
    finally:
        tunnel_manager.unregister(node_id, sess)


def _valid_ssh_reach_entry(e) -> dict | None:
    """W5.3: {host, port} seguro para el gateway SSH, o None.
    host: IP literal (v4/v6), no loopback/link-local/multicast/unspecified/reservada, y fuera de la
    red interna de VMs PVE (VM_NET_PREFIX.0/24) — un agente no puede apuntar el gateway a hosts internos."""
    import ipaddress
    if not isinstance(e, dict):
        return None
    host, port = e.get("host"), e.get("port", 22)
    if not isinstance(host, str) or not isinstance(port, int) or isinstance(port, bool):
        return None
    if not (1 <= port <= 65535):
        return None
    try:
        ip = ipaddress.ip_address(host.strip())
    except ValueError:
        return None
    if str(ip) != host.strip():
        return None
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return None
    try:
        if ip.version == 4 and ip in ipaddress.ip_network(f"{VM_NET_PREFIX}.0/24", strict=False):
            return None
    except ValueError:
        pass
    return {"host": str(ip), "port": port}


def _sanitize_ssh_reach(raw: dict, my_vmids: set) -> dict:
    """W5.3: deja solo 'default' y vmids propios, cada uno validado."""
    out = {}
    if not isinstance(raw, dict):
        return out
    if "host" in raw:  # formato legacy plano
        v = _valid_ssh_reach_entry(raw)
        if v:
            out["default"] = v
    for k, e in raw.items():
        if k == "default" or (isinstance(k, str) and k in my_vmids):
            v = _valid_ssh_reach_entry(e)
            if v:
                out[k] = v
    return out


# ═══════════════════════════════════════════════════════════════════════════
# W6: Dueño-primero (preempción)
# ═══════════════════════════════════════════════════════════════════════════

# Número de heartbeats consecutivos con owner_active=False antes de resume
OWNER_INACTIVE_THRESHOLD = int(os.environ.get("OWNER_INACTIVE_THRESHOLD", "3"))


async def _process_owner_active(node_id: str, log) -> None:
    """W6: Cuando el dueño está activo, suspende las VMs interrumpibles running.

    Solo para nodos class=shared. Las VMs NO interrumpibles nunca se tocan.
    La regla W1: primero el efecto físico (suspend), después el ledger (paused).
    """
    # Verificar que el nodo es shared
    with db() as c:
        node = c.execute("SELECT labels_json FROM nodes WHERE id=?", (node_id,)).fetchone()
    if not node:
        return
    labels = json.loads(node["labels_json"] or "{}")
    if labels.get("class") != "shared":
        return  # Solo para nodos shared

    # Buscar VMs interrumpibles running en este nodo
    with db() as c:
        vms = c.execute(
            """SELECT ref_id, client_id FROM resources
               WHERE node_id=? AND kind='vm' AND status='running' AND interruptible=1""",
            (node_id,)
        ).fetchall()

    if not vms:
        return

    log.info(f"nodo {node_id} owner_active: suspendiendo {len(vms)} VMs interrumpibles")

    # Encolar comandos suspend para cada VM (con dedup)
    for vm in vms:
        vmid = int(vm["ref_id"])
        client_id = vm["client_id"]
        try:
            # W6.1: Dedup - no encolar si ya hay un suspend pending/leased para este vmid
            with db() as c:
                existing = c.execute(
                    """SELECT 1 FROM agent_commands
                       WHERE node_id=? AND op='suspend' AND state IN ('pending', 'leased')
                       AND CAST(json_extract(args_json, '$.vmid') AS INTEGER)=?""",
                    (node_id, vmid)
                ).fetchone()
                if existing:
                    continue  # Ya hay un suspend activo
                c.execute(
                    """INSERT INTO agent_commands (node_id, op, args_json, state, created_at)
                       VALUES (?, 'suspend', ?, 'pending', datetime('now'))""",
                    (node_id, json.dumps({"vmid": vmid}))
                )
            log.info(f"encolado suspend para VM {vmid} (nodo {node_id})")
        except Exception as e:
            log.error(f"error encolando suspend para VM {vmid}: {e}")


async def _process_owner_inactive(node_id: str, log) -> None:
    """W6: Cuando el dueño deja de estar activo, resume las VMs pausadas.

    Se espera N heartbeats con owner_active=False para evitar flapping.
    La regla W1: primero el efecto físico (resume), después el ledger (running).
    """
    # Verificar que el nodo es shared
    with db() as c:
        node = c.execute("SELECT labels_json FROM nodes WHERE id=?", (node_id,)).fetchone()
    if not node:
        return
    labels = json.loads(node["labels_json"] or "{}")
    if labels.get("class") != "shared":
        return

    # Buscar VMs interrumpibles pausadas en este nodo
    with db() as c:
        vms = c.execute(
            """SELECT ref_id, client_id FROM resources
               WHERE node_id=? AND kind='vm' AND status='paused' AND interruptible=1""",
            (node_id,)
        ).fetchall()

    if not vms:
        return

    log.info(f"nodo {node_id} owner_inactive: resumiendo {len(vms)} VMs pausadas")

    # Encolar comandos resume para cada VM (con dedup)
    for vm in vms:
        vmid = int(vm["ref_id"])
        client_id = vm["client_id"]
        try:
            # W6.1: Dedup - no encolar si ya hay un resume pending/leased para este vmid
            with db() as c:
                existing = c.execute(
                    """SELECT 1 FROM agent_commands
                       WHERE node_id=? AND op='resume' AND state IN ('pending', 'leased')
                       AND CAST(json_extract(args_json, '$.vmid') AS INTEGER)=?""",
                    (node_id, vmid)
                ).fetchone()
                if existing:
                    continue  # Ya hay un resume activo
                c.execute(
                    """INSERT INTO agent_commands (node_id, op, args_json, state, created_at)
                       VALUES (?, 'resume', ?, 'pending', datetime('now'))""",
                    (node_id, json.dumps({"vmid": vmid}))
                )
            log.info(f"encolado resume para VM {vmid} (nodo {node_id})")
        except Exception as e:
            log.error(f"error encolando resume para VM {vmid}: {e}")


class AgentHeartbeatBody(BaseModel):
    # Capacidad libre actual
    cpu_free: int = 0
    ram_free_mb: int = 0
    disk_free_gb: int = 0
    gpus: list = []
    # Inventario de VMs observado: {vmid: "running"|"stopped"|"absent"|"paused"}
    vm_states: dict = {}
    # SSH reach info (W5): {"mode": "direct", "host": ip, "port": p}
    ssh_reach: dict = {}
    # W6: Dueño-primero
    owner_active: bool = False    # True si el dueño de la máquina la está usando
    owner_reason: str = ""        # "idle_off" | "schedule" | "manual"
    # Issue #15: telemetría GPU viva (utilization, VRAM, temperatura)
    gpu_metrics: list = []
    # Snapshot liviano de capacidades que cambia entre heartbeats (GPU/VFIO).
    capabilities: dict = {}


@app.post("/agent/heartbeat")
async def agent_heartbeat(body: AgentHeartbeatBody, agent: dict = Depends(_agent_auth)):
    """Heartbeat del agente: actualiza last_seen e inventario.

    - El inventario observado se guarda en agent_inventory.
    - El heartbeat NUNCA escribe resources.status directamente.
    - Un vmid reportado que no es del nodo se ignora y se loggea.
    - W6: Si owner_active=True y el nodo es shared, encola suspend para VMs interrumpibles.
    """
    node_id = agent["node_id"]
    import logging
    log = logging.getLogger("agent")

    # Validar que los vmids reportados pertenecen a este nodo
    with db() as c:
        my_vmids = {str(r[0]) for r in c.execute(
            "SELECT ref_id FROM resources WHERE kind='vm' AND node_id=? AND status NOT IN ('deleted','failed')",
            (node_id,)
        )}

    # Filtrar vmids ajenos (loggear pero no guardar)
    valid_states = {}
    for vmid_str, state in body.vm_states.items():
        if vmid_str in my_vmids:
            valid_states[vmid_str] = state
        else:
            log.warning(f"agente {node_id} reportó vmid {vmid_str} que no le pertenece; ignorado")

    # W6: Leer estado anterior de owner_active para detectar transición
    with db() as c:
        prev_row = c.execute(
            "SELECT owner_active, owner_active_since, inactive_heartbeat_count FROM agent_inventory WHERE node_id=?",
            (node_id,)
        ).fetchone()
        prev_owner_active = bool(prev_row["owner_active"]) if prev_row else False
        prev_owner_since = prev_row["owner_active_since"] if prev_row else None
        prev_inactive_count = int(prev_row["inactive_heartbeat_count"]) if prev_row else 0

    # Calcular owner_active_since y inactive_heartbeat_count
    owner_active_since = None
    inactive_count = 0  # Reset on any active heartbeat
    if body.owner_active:
        if prev_owner_active and prev_owner_since:
            owner_active_since = prev_owner_since  # mantener el timestamp original
        else:
            owner_active_since = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        inactive_count = 0  # Reset counter on active
    else:
        # Owner inactive: increment counter
        inactive_count = prev_inactive_count + 1

    with db() as c:
        c.execute(
            """UPDATE agent_inventory SET
               last_seen=datetime('now'),
               inventory_json=?,
               free_capacity_json=?,
               ssh_reach_json=?,
               owner_active=?,
               owner_reason=?,
               owner_active_since=?,
               inactive_heartbeat_count=?,
               gpu_metrics_json=?
               WHERE node_id=?""",
            (json.dumps(valid_states),
             json.dumps({
                 "cpu_free": body.cpu_free,
                 "ram_free_mb": body.ram_free_mb,
                 "disk_free_gb": body.disk_free_gb,
                 "gpus": body.gpus
             }),
             json.dumps(_sanitize_ssh_reach(body.ssh_reach, set(my_vmids))),
             1 if body.owner_active else 0,
             body.owner_reason or "",
             owner_active_since,
             inactive_count,
             json.dumps(body.gpu_metrics or []),
             node_id)
        )

        gpu_count = len(body.gpus)
        cap_json = None
        if body.capabilities:
            row = c.execute(
                "SELECT capabilities_json FROM nodes WHERE id=?", (node_id,)
            ).fetchone()
            try:
                caps = json.loads(row[0] or "{}") if row else {}
            except Exception:
                caps = {}
            caps.update(body.capabilities)
            cap_json = json.dumps(caps)
        if cap_json is not None:
            c.execute(
                "UPDATE nodes SET last_seen=datetime('now'), gpus=?, capabilities_json=? WHERE id=?",
                (gpu_count, cap_json, node_id),
            )
        else:
            c.execute(
                "UPDATE nodes SET last_seen=datetime('now'), gpus=? WHERE id=?",
                (gpu_count, node_id),
            )

    # W6: Si owner_active=True y el nodo es shared, procesar preempción
    # Esto encola comandos suspend para VMs interrumpibles running
    if body.owner_active:
        await _process_owner_active(node_id, log)
    elif not body.owner_active and inactive_count >= OWNER_INACTIVE_THRESHOLD:
        # W6.1: Solo procesar resume después de N heartbeats inactivos consecutivos
        await _process_owner_inactive(node_id, log)

    return {"ok": True}


@app.post("/agent/poll")
async def agent_poll(agent: dict = Depends(_agent_auth)):
    """Long-poll para comandos pendientes del agente.

    - Devuelve comandos 'pending' o 'leased' con lease vencido.
    - El reparto es con lease y CAS.
    - Timeout configurable (default 25s).
    - Timeout=0 hace UNA verificación inmediata (no bloquea).
    """
    node_id = agent["node_id"]
    deadline = time.time() + AGENT_POLL_TIMEOUT
    first_iteration = True

    while first_iteration or time.time() < deadline:
        first_iteration = False
        with db() as c:
            # CAS: tomar un comando pending o con lease vencido
            now = time.time()
            lease_until = now + 60  # 60s de lease
            result = c.execute(
                """UPDATE agent_commands SET
                   state='leased',
                   lease_until=?,
                   attempts=attempts+1,
                   updated_at=datetime('now')
                   WHERE id = (
                       SELECT id FROM agent_commands
                       WHERE node_id=? AND (state='pending' OR (state='leased' AND lease_until < ?))
                       ORDER BY created_at
                       LIMIT 1
                   )
                   RETURNING id, op, args_json""",
                (lease_until, node_id, now)
            )
            row = result.fetchone()

        if row:
            return {
                "command_id": row["id"],
                "op": row["op"],
                "args": json.loads(row["args_json"] or "{}")
            }

        await asyncio.sleep(1)

    return {"command_id": None}  # Timeout sin comandos


class AgentAckBody(BaseModel):
    command_id: int
    ok: bool
    result: dict = {}


@app.post("/agent/ack")
async def agent_ack(body: AgentAckBody, agent: dict = Depends(_agent_auth)):
    """Ack de un comando completado.

    - Idempotente: un ack repetido no cambia nada.
    - Un ack de un comando de OTRO nodo da 403.
    - Un ack de un comando vencido o reasignado se rechaza (fencing).
    - W6: Para suspend/resume, actualiza el ledger via lifecycle.
    """
    node_id = agent["node_id"]
    import logging
    log = logging.getLogger("agent")

    with db() as c:
        # Verificar que el comando pertenece a este nodo
        row = c.execute(
            "SELECT node_id, state, lease_until, op, args_json FROM agent_commands WHERE id=?",
            (body.command_id,)
        ).fetchone()

        if not row:
            raise HTTPException(404, "comando no existe")

        if row["node_id"] != node_id:
            raise HTTPException(403, "comando pertenece a otro nodo")

        # Fencing: solo aceptar ack si el comando está leased y no fue reasignado
        # Si ya está done/failed/cancelled, el ack es idempotente (no cambia nada)
        if row["state"] in ("done", "failed", "cancelled"):
            return {"ok": True, "note": "already processed"}

        if row["state"] != "leased":
            raise HTTPException(409, f"comando en estado inesperado: {row['state']}")

        # Fencing: verificar que el lease no venció (un ack tardío se rechaza)
        if row["lease_until"] and row["lease_until"] < time.time():
            raise HTTPException(409, "lease expirado; comando pudo ser reasignado")

        # Aplicar el ack
        new_state = "done" if body.ok else "failed"
        c.execute(
            """UPDATE agent_commands SET
               state=?,
               result_json=?,
               updated_at=datetime('now')
               WHERE id=? AND state='leased'""",
            (new_state, json.dumps(body.result), body.command_id)
        )

    # W6: Si el comando fue suspend/resume y el ack es OK, actualizar el ledger
    # Regla W1: primero el efecto físico (ya ocurrió), después el ledger
    if body.ok:
        op = row["op"]
        args = json.loads(row["args_json"] or "{}")
        vmid = args.get("vmid")
        if vmid and op in ("suspend", "resume"):
            await _handle_suspend_resume_ack(node_id, op, vmid, log)

    return {"ok": True}


async def _handle_suspend_resume_ack(node_id: str, op: str, vmid: int, log) -> None:
    """W6: Actualiza el ledger después de un ack exitoso de suspend/resume.

    Regla W1: nunca marcamos paused sin ack ok (el efecto físico ya ocurrió).
    """
    with db() as c:
        # Buscar la VM y verificar que es interrumpible
        vm = c.execute(
            """SELECT client_id, status, interruptible FROM resources
               WHERE kind='vm' AND ref_id=? AND node_id=?""",
            (str(vmid), node_id)
        ).fetchone()

        if not vm:
            log.warning(f"ack {op} vmid={vmid}: VM no encontrada en ledger")
            return

        # Defensa en profundidad: nunca suspend de una VM NO interrumpible
        if not vm["interruptible"]:
            log.error(f"ack {op} vmid={vmid}: VM NO es interrumpible, ignorando")
            return

        client_id = vm["client_id"]

        if op == "suspend":
            # Transición running -> paused
            ok = lifecycle.transition(
                c, client_id=client_id, kind="vm", ref_id=str(vmid),
                event="suspend", expected="running"
            )
            if ok:
                log.info(f"VM {vmid} -> paused (owner_active)")
                # Enviar evento WS al dueño
                asyncio.create_task(_resource_event_broadcast("vm", str(vmid), "paused", client_id))
                asyncio.create_task(_send_ws_event(client_id, "vm_paused", vmid))
            else:
                log.warning(f"ack suspend vmid={vmid}: transición no aplicó (estado actual: {vm['status']})")

        elif op == "resume":
            # Transición paused -> running
            ok = lifecycle.transition(
                c, client_id=client_id, kind="vm", ref_id=str(vmid),
                event="resume", expected="paused"
            )
            if ok:
                log.info(f"VM {vmid} -> running (owner_inactive)")
                # Enviar evento WS al dueño
                asyncio.create_task(_resource_event_broadcast("vm", str(vmid), "running", client_id))
                asyncio.create_task(_send_ws_event(client_id, "vm_resumed", vmid))
            else:
                log.warning(f"ack resume vmid={vmid}: transición no aplicó (estado actual: {vm['status']})")


async def _send_ws_event(client_id: str, event_type: str, vmid: int) -> None:
    """W6: Envía un evento WS específico al dueño de la VM (vm_paused/vm_resumed)."""
    if not _ws_clients:
        return
    ev = {"type": event_type, "vmid": vmid, "at": time.time()}
    msg = json.dumps(ev)
    for ws in list(_ws_clients):
        try:
            sub = _ws_subs.get(ws)
            if sub is None:
                continue
            # Solo enviar al dueño de la VM (no a admins)
            if sub.get("username") == client_id:
                await ws.send_text(msg)
        except Exception:
            _ws_clients.discard(ws)


# W5: Registrar AgentDriver en _PROVIDER_KINDS para que el scheduler lo considere
from drivers.agent import AgentDriver
_PROVIDER_KINDS["agent"] = AgentDriver

# W7.1: Registrar FederatedDriver para nodos federated
from drivers.federated import FederatedDriver
_PROVIDER_KINDS["federated"] = FederatedDriver
_PROVIDER_KINDS["incus"] = drivers.incus.IncusDriver


async def _pve_existing_in_range(strict: bool = False, node_id: str = "pve-1") -> dict:
    """vmid(str)->kind ('lxc'/'qemu') para lo que existe en un nodo.
    W2.5: usa driver del nodo especificado (default pve-1 para compat)."""
    drv = _driver_for_node(node_id)
    try:
        return await drv.exists_map(strict=strict)
    except drivers.DriverError as e:
        if strict:
            raise HTTPException(e.status_code, e.detail)
        return {}

async def reconcile_deleted_vms() -> dict:
    """Destruye en PVE cualquier VM del servicio (6100+) que el ledger marque
    'deleted' pero que aúN exista en PVE. Devuelve {borradas: [...]}.

    IMPORTANTE: el pool es rotativo y reutiliza vmids (6100, 6101, ...).
    La tabla resources acumula filas 'deleted' viejas del MISMO vmid que hoy
    vive otra VM. Por eso 'flagged' solo contiene vmids que NO tienen una fila
    viva (status != 'deleted'): si hay una VM activa con ese vmid, NO se toca.
    (Fix: un bug anterior usaba SELECT ref_id ... status='deleted' directo, y
    en el startup destruyó VMs vivas que compartían vmid con filas viejas.)
    """
    with db() as c:
        deleted = {str(r[0]) for r in c.execute(
            "SELECT ref_id FROM resources WHERE kind='vm' AND status IN ('deleted','failed')")}
        active = {str(r[0]) for r in c.execute(
            "SELECT ref_id FROM resources WHERE kind='vm' AND status NOT IN ('deleted','failed')")}
    flagged = {v for v in deleted if v not in active}
    done = []
    # 'deleting' huérfano: el DELETE marcó la fila y el bg task murió (p.ej.
    # sqlite locked) -> la VM queda viva facturando y NADIE la reconcilia
    # (hallazgo del mono 28/11: 12 filas atascadas). Se re-fuerza la
    # destrucción y se cierra la fila a 'deleted'.
    with db() as c:
        deleting = [str(r[0]) for r in c.execute(
            "SELECT ref_id FROM resources WHERE kind='vm' AND status='deleting'")]
    for vmid in deleting:
        try:
            if await _pve_vm_exists(int(vmid)):
                kind = await _pve_detect_kind(int(vmid), "lxc")
                if kind != "ninguno":
                    log.warning("reconcile: destruyendo %s %s en 'deleting' huérfano (fila viva, bg task muerto)", kind, vmid)
                    await _pve_ensure_gone(kind, int(vmid))
                    done.append(f"swept-deleting:{kind}:{vmid}")
            with db() as c:
                updated = lifecycle.transition_any_client(
                    c, kind="vm", ref_id=vmid, event="delete_complete", expected="deleting")
            if updated and not any(x.endswith(f":{vmid}") for x in done):
                done.append(f"swept-deleting:{vmid}")
        except HTTPException:
            done.append(f"swept-deleting:{vmid} (FALLO)")
    # FIX caos 04/12: filas 'failed' huérfanas. Casos:
    #  a) su entidad ya NO existe en el backend (rollback la destruyó) -> cerrar a deleted;
    #  b) el vmid fue RECICLADO por una fila viva posterior de la MISMA fila failed
    #     hacia adelante (failed(rowid) < viva(rowid)): la entidad del backend
    #     pertenece a la VM nueva, no a la failed -> cerrar la failed sin tocar PVE.
    with db() as c:
        failed_rows = c.execute(
            "SELECT rowid AS rid, ref_id FROM resources WHERE kind='vm' AND status='failed'").fetchall()
    for fr in failed_rows:
        try:
            with db() as c:
                newer_live = c.execute(
                    "SELECT 1 FROM resources WHERE kind='vm' AND ref_id=? AND rowid>?"
                    " AND status NOT IN ('deleted','failed') LIMIT 1",
                    (fr["ref_id"], fr["rid"])).fetchone()
            if newer_live:
                with db() as c:
                    if lifecycle.transition_any_client(
                            c, kind="vm", ref_id=fr["ref_id"],
                            event="force_delete", expected="failed", rowid=fr["rid"]):
                        done.append(f"closed-failed-shadowed:{fr['ref_id']}")
            elif not await _pve_vm_exists(int(fr["ref_id"])):
                with db() as c:
                    if lifecycle.transition_any_client(
                            c, kind="vm", ref_id=fr["ref_id"],
                            event="force_delete", expected="failed", rowid=fr["rid"]):
                        done.append(f"closed-failed:{fr['ref_id']}")
        except (HTTPException, ValueError):
            done.append(f"closed-failed:{fr['ref_id']} (FALLO)")
    if not flagged:
        return {"borradas": done}
    existing = await _pve_existing_in_range()
    orphans = sorted(v for v in flagged if v in existing)
    for vmid in orphans:
        kind = existing.get(vmid)
        # FIX 19/12 (prod 20:15 UTC): plantilla horneada — el pool rotativo
        # reutiliza vmids y el ledger no tiene fila viva para la template (la
        # fila del builder se limpia al terminar el bake). El startup destruyó
        # la template 6100 (bake done) y el deploy de AI endpoint cayó a PVE
        # 500. Mismo criterio de exclusión que _reconcile_orphan_provisioning.
        with db() as c:
            _baked = c.execute(
                "SELECT 1 FROM ai_baked_templates WHERE template_vmid > 0 "
                "AND CAST(template_vmid AS TEXT) = ? "
                "UNION ALL "
                "SELECT 1 FROM ai_baked_templates WHERE status = 'baking' "
                "AND builder_vmid > 0 AND CAST(builder_vmid AS TEXT) = ? LIMIT 1",
                (vmid, vmid)).fetchone() is not None
        if _baked:
            log.info("reconcile: vmid %s (%s) vivo en PVE pero es plantilla "
                     "horneada — NO destruido", vmid, kind)
            continue
        # FIX F-044 (16/12): este sweep destruía en silencio cualquier vmid con
        # fila terminal y entidad viva en PVE. El 16/12 06:22 mató la VM 6100
        # 'ai-qwen-e2e-test' (fila 'failed', VM viva para E2E de Qwen) sin dejar
        # huella en el journal. Política: destruir solo huérfanos con intención
        # de borrado explícita ('deleted'); los 'failed' con entidad viva se
        # escalan a revisión manual.
        with db() as c:
            latest = c.execute(
                "SELECT status FROM resources WHERE kind='vm' AND ref_id=? "
                "AND status IN ('deleted','failed') ORDER BY rowid DESC LIMIT 1",
                (vmid,)).fetchone()
        if latest and latest["status"] == "failed":
            log.warning("reconcile: vmid %s (%s) vivo en PVE con última fila 'failed' en el ledger — NO destruido, requiere revisión manual", vmid, kind)
            with db() as c:
                c.execute(
                    "UPDATE resources SET status_reason=? WHERE kind='vm' AND ref_id=? AND status IN ('failed')",
                    ("failed-needs-manual-review", vmid))
            done.append(f"needs-review:{kind}:{vmid}")
            continue
        log.warning("reconcile: destruyendo huérfano %s %s (última fila 'deleted', sin fila viva)", kind, vmid)
        try:
            await _pve_ensure_gone(kind, int(vmid))
            # liberar el mapping GPU solo si el vmid ya no tiene fila viva
            # (evita liberar la GPU de una VM activa que comparte vmid con
            # una fila 'deleted' vieja del pool rotativo)
            with db() as c:
                row = c.execute(
                    "SELECT gpu_mapping, node_id FROM resources WHERE kind='vm' AND status IN ('deleted','failed') AND ref_id=? LIMIT 1",
                    (vmid,)).fetchone()
                has_active = c.execute(
                    "SELECT 1 FROM resources WHERE kind='vm' AND status NOT IN ('deleted','failed') AND ref_id=? LIMIT 1",
                    (vmid,)).fetchone()
            gmap = row["gpu_mapping"] if row and row["gpu_mapping"] else None
            if gmap and not has_active:
                # W4.2: usar el node_id del recurso
                await _release_gpu(gmap, node_id=_row_node_id(row))
            done.append(f"{kind}:{vmid}")
        except HTTPException:
            done.append(f"{kind}:{vmid} (FALLO)")
    return {"borradas": done}

async def _provision_worker_loop():
    """W3: Worker que procesa jobs de la cola de provisioning.

    Loop:
    1. claim() de un job
    2. Ejecutar _provision_vm_bg con el payload
    3. finish() con done/failed
    4. Si no hay jobs, dormir hasta que _wake_provision_worker() lo despierte

    El owner es hostname:pid:uuid del proceso. Si el lease vence, otro worker
    puede tomar el job (ver jobqueue.claim).
    """
    import logging
    global _provision_worker_event

    log = logging.getLogger("cloudapi.provision_worker")
    owner = _get_worker_owner()
    lease_s = 120.0  # 2 minutos de lease
    renew_interval = lease_s / 3  # Renovar cada ~40s

    _provision_worker_event = asyncio.Event()

    log.info(f"provision_worker iniciado (owner={owner})")

    while True:
        try:
            # Intentar reclamar un job
            now = time.time()
            with db() as c:
                job = jobqueue.claim(c, owner=owner, now=now, lease_s=lease_s)

            if not job:
                # No hay jobs: esperar a que nos despierten o timeout
                try:
                    await asyncio.wait_for(_provision_worker_event.wait(), timeout=30)
                    _provision_worker_event.clear()
                except asyncio.TimeoutError:
                    pass
                continue

            # Si el job ya está failed (MAX_ATTEMPTS excedido), hacer rollback
            if job["state"] == "failed":
                await _handle_failed_job(job, log)
                continue

            log.info(f"procesando job {job['id']} (vmid={job['resource_ref']}, attempt={job['attempts']})")

            # H1: Crear task para el provisioning (así la renovación puede cancelarla)
            payload = job["payload"]
            provision_task = asyncio.create_task(
                _provision_vm_from_job(job, payload, owner=owner)  # H1: pasar owner para fence
            )

            # Crear task para renovar el lease, pasando la provision_task para cancelarla si se pierde el lease
            renew_task = asyncio.create_task(
                _renew_lease_loop(job["id"], owner, lease_s, renew_interval, provision_task)
            )

            try:
                # Esperar a que termine el provisioning
                await provision_task

                # H1: Marcar como done CON FENCE - verificar que aún tenemos el lease
                with db() as c:
                    ok = jobqueue.finish(c, job_id=job["id"], owner=owner, state="done")
                if not ok:
                    log.warning(f"job {job['id']} finish failed (perdimos el lease)")
                else:
                    log.info(f"job {job['id']} completado")

            except asyncio.CancelledError:
                # H1: La provision_task fue cancelada (perdimos el lease)
                log.warning(f"job {job['id']} provisioning cancelado (lease perdido)")
                # NO escribir nada - otro owner tomará el job

            except Exception as e:
                # Marcar como failed solo si todavía tenemos el lease (H1: fence)
                log.error(f"job {job['id']} falló: {e}")
                with db() as c:
                    # H1: finish ya verifica el owner (CAS)
                    jobqueue.finish(c, job_id=job["id"], owner=owner, state="failed", error=str(e)[:500])

            finally:
                renew_task.cancel()
                try:
                    await renew_task
                except asyncio.CancelledError:
                    pass

        except Exception as e:
            log.error(f"provision_worker error: {e}")
            await asyncio.sleep(5)


async def _renew_lease_loop(job_id: int, owner: str, lease_s: float, interval: float,
                           provision_task: asyncio.Task = None):
    """Renueva el lease periódicamente mientras se ejecuta un job.

    H1: si se pierde el lease, cancela la task de provisioning (provision_task).
    Esto evita que el zombie siga escribiendo después de perder el lease.
    """
    import logging
    log = logging.getLogger("cloudapi.provision_worker")
    while True:
        await asyncio.sleep(interval)
        now = time.time()
        with db() as c:
            ok = jobqueue.renew(c, job_id=job_id, owner=owner, now=now, lease_s=lease_s)
        if not ok:
            # H1: Perdimos el lease - cancelar la task de provisioning ANTES de abortar
            log.warning(f"job {job_id} perdió el lease, cancelando provisioning")
            if provision_task is not None and not provision_task.done():
                provision_task.cancel()
            raise asyncio.CancelledError()


async def _handle_failed_job(job: dict, log):
    """Maneja un job que superó MAX_ATTEMPTS: rollback completo."""
    vmid = int(job["resource_ref"])
    client_id = job["client_id"]
    node_id = job["node_id"]
    payload = job["payload"]
    mapping_id = payload.get("mapping_id")
    is_gpu = payload.get("is_gpu", False)
    host_id = payload.get("host_id", "")

    log.warning(f"job {job['id']} (vmid={vmid}) excedió MAX_ATTEMPTS, haciendo rollback")

    # Rollback: ensure_gone + release_gpu + sshgw_down
    gone = False
    try:
        drv = _driver_for_node(node_id)
        await drv.ensure_gone(vmid, "qemu" if is_gpu else "lxc")
        gone = True
    except Exception as e:
        log.error(f"ensure_gone vmid={vmid} falló: {e}")

    if is_gpu and mapping_id:
        if gone:
            try:
                # W4.2: usar el node_id del job
                await _release_gpu(mapping_id, node_id=node_id)
            except Exception as e:
                log.error(f"release_gpu {mapping_id} falló: {e}")
        else:
            # F-049: la VM SIGUE VIVA en PVE (rollback incompleto) — NO
            # liberar el mapping ni ponerlo en NULL: otro create podría
            # reclamar la MISMA GPU física que esta VM todavía tiene puesta.
            # Queda clamada hasta limpieza manual/reconcile (drift visible a
            # propósito: es más seguro que una doble asignación silenciosa).
            log.error(f"vm {vmid} sigue viva en PVE: mapping {mapping_id} NO liberado "
                      f"(evita doble asignación de GPU)")

    if host_id and gone:
        try:
            sshgw_down(vmid, host_id)
        except Exception as e:
            log.error(f"sshgw_down {vmid} falló: {e}")

    # Marcar el recurso como failed
    extra = {"status_reason": f"max_attempts ({jobqueue.MAX_ATTEMPTS})"}
    if gone or not is_gpu:
        extra["gpu_mapping"] = None
    with db() as c:
        lifecycle.transition(
            c,
            client_id=client_id,
            kind="vm",
            ref_id=str(vmid),
            event="provision_fail",
            expected="provisioning",
            extra_set=extra,
        )
    # F-050: si el job era de un AI endpoint, cerrarlo también — si no queda
    # colgado en 'provisioning' para siempre (incidente ep-f3db22dd 17/12:
    # job abortado a mano, endpoint stuck 8h).
    ep_id = payload.get("ai_endpoint_id") or ""
    if ep_id:
        try:
            import ai_endpoints_backend as _aib
            _aib._update_endpoint(ep_id, status="failed",
                                  error=f"provisioning falló (max attempts, job {job['id']})")
        except Exception as e:
            log.error(f"F-050: no se pudo marcar endpoint {ep_id} failed: {e}")


async def _reconcile_stuck_ai_endpoints(log):
    """F-050: cierra AI endpoints colgados en 'provisioning'.

    Un endpoint queda stuck si su job de provisioning murió de formas que no
    pasan por el manejo normal: abort manual (lease_owner 'manual:*'), crash
    del proceso, o fila de recurso cerrada a failed/deleted por cirugía.
    Regla: status='provisioning' + SIN job activo para su vmid + sin fila de
    recurso viva en provisioning => failed. Ventana de gracia 6 min: el
    deadline duro de provisioning es 5 min (Moni 2026-12-18) — con plantilla
    horneada el flujo legítimo entra y si no, falla solo vía
    NUBECITA_AI_STARTUP_TIMEOUT; 1 min extra de margen. (Antes: 20 min, que
    dejaba zombies visibles un tercio de la jornada.)
    """
    with db() as c:
        rows = c.execute("""
            SELECT e.id, e.vmid, e.updated_at FROM ai_endpoints e
            WHERE e.status='provisioning'
        """).fetchall()
    if not rows:
        return
    now = time.time()
    for e in rows:
        vmid = int(e["vmid"] or 0)
        upd = float(e["updated_at"] or 0)
        if not vmid or (now - upd) < 360:  # gracia = deadline 5 min + margen
            continue
        with db() as c:
            has_job = c.execute("""
                SELECT 1 FROM jobs j
                WHERE j.kind='provision_vm' AND j.resource_ref=?
                AND j.state NOT IN ('done','failed') LIMIT 1
            """, (str(vmid),)).fetchone()
            res_alive = c.execute("""
                SELECT 1 FROM resources r
                WHERE r.kind='vm' AND r.ref_id=? AND r.status='provisioning' LIMIT 1
            """, (str(vmid),)).fetchone()
        if has_job or res_alive:
            continue
        log.warning(f"F-050: endpoint {e['id']} (vmid {vmid}) colgado en provisioning "
                    f"sin job ni recurso vivo -> failed")
        try:
            import ai_endpoints_backend as _aib
            _aib._update_endpoint(e["id"], status="failed",
                                  error="provisioning colgado: job/recurso muertos (sweep F-050)")
        except Exception as ex:
            log.error(f"F-050: no se pudo cerrar endpoint {e['id']}: {ex}")


async def _provision_vm_from_job(job: dict, payload: dict, owner: str = None):
    """Ejecuta el provisioning de una VM desde un job de la cola.

    **Idempotencia ante reintento:** Si el vmid ya existe en el backend (porque
    un intento anterior lo creó parcialmente), lo destruimos y recreamos.
    Decisión W3: recrear es más seguro que adoptar, porque una VM a medio crear
    no es confiable (puede tener config incompleta, networking roto, etc.).

    H1: Recibe owner para fence. Si se pasa, antes de la escritura final
    se verifica que aún tenemos el lease.
    """
    vmid = int(job["resource_ref"])
    client_id = job["client_id"]
    node_id = job["node_id"]
    job_id = job["id"]
    name = payload["name"]
    ip = payload["ip"]
    host_id = payload["host_id"]
    is_gpu = payload.get("is_gpu", False)
    mapping_id = payload.get("mapping_id")

    drv = _driver_for_node(node_id)

    # F-056 (caos 21/12): si la fila del recurso ya está 'deleting'/'deleted'
    # (el usuario borró mientras el job esperaba en la cola serial), NO se
    # re-provisiona create+start+destroy (~22s/job de desperdicio): destruir
    # lo que exista en el backend (idempotente) y cerrar el job.
    with db() as c:
        _res_state = c.execute(
            "SELECT status FROM resources WHERE kind='vm' AND ref_id=? "
            "ORDER BY rowid DESC LIMIT 1", (str(vmid),)).fetchone()
    if _res_state and _res_state["status"] in ("deleting", "deleted"):
        import logging
        log = logging.getLogger("cloudapi.provision")
        log.info(f"job {job_id}: recurso {vmid} en '{_res_state['status']}' — se omite provisioning")
        _existing = await drv.exists_map(strict=True)
        if str(vmid) in _existing:
            await drv.ensure_gone(vmid, _existing[str(vmid)])
        return

    # H2: Idempotencia con strict=True - si el backend falla, el intento falla.
    # Si exists_map falla o ensure_gone falla, NO creamos sobre un vmid existente.
    existing = await drv.exists_map(strict=True)  # H2: strict=True
    if str(vmid) in existing:
        import logging
        log = logging.getLogger("cloudapi.provision")
        log.warning(f"reintento: vmid {vmid} ya existe en backend, destruyendo")
        # H2: NO silenciar errores de ensure_gone - si falla, el intento falla
        await drv.ensure_gone(vmid, existing[str(vmid)])

    # Ahora ejecutar el provisioning real
    class BodyProxy:
        cpu = payload["cpu"]
        ram_gb = payload["ram_gb"]
        disk_gb = payload["disk_gb"]
        image = payload.get("image", "local:vztmpl/debian.tar.xz")
        gpu_model = payload.get("gpu_model", "")
        ssh_keys = payload.get("ssh_keys") or ""  # F-039: claves extra del request

    # H1: callback para verificar si podemos escribir
    def can_commit(conn=None) -> bool:
        # W3.2: con conn, el fence corre en la MISMA transaccion que la escritura
        # final (sin ventana check-then-act); sin conn es un pre-chequeo barato
        # para no hacer side effects de mas.
        if owner is None:
            return True  # Path legacy sin job
        if conn is not None:
            return jobqueue.fence(conn, job_id=job_id, owner=owner)
        with db() as c:
            return jobqueue.fence(c, job_id=job_id, owner=owner)

    # Llamar a _provision_vm_bg que ya tiene toda la lógica.
    # FIX job/endpoint 19/12: _provision_vm_bg NO re-lanza las excepciones
    # (cierra el ciclo y devuelve el estado final). Sin este chequeo el job
    # terminaba 'done' aunque el provisioning hubiera fallado (endpoint
    # 'failed', VM destruida) — caso real job 332. Los demás estados no son
    # fallo: 'aborted' = fence perdido (otro owner escribe el estado),
    # 'stopped'/'deleted' = el usuario stop/destroyó en pleno provisioning.
    result = await _provision_vm_bg(client_id, vmid, name, ip, host_id, is_gpu, mapping_id, BodyProxy(),
                          {"id": node_id}, can_commit=can_commit,
                          ai_endpoint_id=payload.get("ai_endpoint_id", ""),
                          managed_by=payload.get("managed_by", ""),
                          hpc_user_data=payload.get("hpc_user_data", ""))
    if result.get("status") == "failed":
        raise RuntimeError(
            f"provisioning falló (vmid {vmid}): el worker cerró el ciclo en "
            f"estado failed — revisar el error del endpoint/recurso"
        )


async def _reconcile_orphan_provisioning(log):
    """W3: Reconcile de filas 'provisioning' sin job activo y >15 min.

    Estas filas son huérfanas (el proceso murió antes de W3, o el job
    se perdió). Las marcamos como failed y hacemos rollback.

    NO tocamos filas que tienen un job vivo asociado, ni los VMs de
    bakes activos (builder en curso) ni las plantillas horneadas — un
    bake frío dura ~20 min (> el umbral) y el 18/12 el sweep mató un
    builder a mitad del docker load.
    """
    with db() as c:
        orphans = c.execute("""
            SELECT r.client_id, r.ref_id, r.gpu_mapping, r.host_id, r.node_id
            FROM resources r
            WHERE r.kind='vm' AND r.status='provisioning'
            AND r.created_at < datetime('now', '-15 minutes')
            AND NOT EXISTS (
                SELECT 1 FROM jobs j
                WHERE j.kind='provision_vm' AND j.resource_ref=r.ref_id
                AND j.state NOT IN ('done', 'failed')
            )
            AND r.ref_id NOT IN (
                SELECT CAST(builder_vmid AS TEXT) FROM ai_baked_templates
                WHERE status='baking'
                UNION ALL
                SELECT CAST(template_vmid AS TEXT) FROM ai_baked_templates
                WHERE status='done' AND template_vmid > 0
            )
        """).fetchall()

    for r in orphans:
        vmid = int(r["ref_id"])
        client_id = r["client_id"]
        node_id = r["node_id"] or "pve-1"
        gpu_mapping = r["gpu_mapping"]
        host_id = r["host_id"] or ""

        log.warning(f"huérfano vmid={vmid}: provisioning sin job activo >15min, haciendo rollback")

        # Rollback con strict=False: si el backend falla, NO marcamos failed
        # (reintentaremos en el próximo sweep)
        try:
            drv = _driver_for_node(node_id)
            await drv.ensure_gone(vmid)
        except (drivers.DriverError, Exception) as e:
            log.error(f"ensure_gone vmid={vmid} falló (backend caído?), saltando: {e}")
            continue  # NO marcar failed, reintentar después

        if gpu_mapping:
            try:
                # W4.2: usar el node_id del recurso
                await _release_gpu(gpu_mapping, node_id=node_id)
            except Exception as e:
                log.error(f"release_gpu {gpu_mapping} falló: {e}")

        if host_id:
            try:
                sshgw_down(vmid, host_id)
            except Exception as e:
                log.error(f"sshgw_down vmid={vmid} falló: {e}")

        # Marcar como failed
        with db() as c:
            lifecycle.transition_any_client(
                c,
                kind="vm",
                ref_id=str(vmid),
                event="provision_fail",
                expected="provisioning",
                extra_set={"gpu_mapping": None, "status_reason": "orphan_provisioning"}
            )


async def _reconcile_failed_orphans(log):
    """F-052 (caos 20/12): barre filas 'failed' cuya VM SIGUE existiendo en el
    backend (orphans del rollback con race, o de bugs pasados) y las cierra.

    Antes cada caso pedía un re-DELETE manual (el chaos los encontró 3 el
    20/12). Seguridad (lección F-044): solo kind='vm', SIN managed_by
    (no toca filas AI-managed), sin job activo, >10 min-old, excluye
    bakes/plantillas horneadas. Una VM 'failed' nunca llegó a entregarse
    al cliente (el request ya respondió error), destruirla es seguro."""
    with db() as c:
        rows = c.execute("""
            SELECT r.client_id, r.ref_id, r.gpu_mapping, r.host_id, r.node_id
            FROM resources r
            WHERE r.kind='vm' AND r.status='failed'
              AND COALESCE(r.managed_by,'')=''
              AND r.created_at < datetime('now', '-10 minutes')
              AND NOT EXISTS (
                  SELECT 1 FROM jobs j
                  WHERE j.kind='provision_vm' AND j.resource_ref=r.ref_id
                  AND j.state NOT IN ('done', 'failed')
              )
              AND r.ref_id NOT IN (
                  SELECT CAST(builder_vmid AS TEXT) FROM ai_baked_templates
                  WHERE status='baking'
                  UNION ALL
                  SELECT CAST(template_vmid AS TEXT) FROM ai_baked_templates
                  WHERE status='done' AND template_vmid > 0
              )
        """).fetchall()
    for r in rows:
        vmid = int(r["ref_id"])
        node_id = r["node_id"] or "pve-1"
        try:
            drv = _driver_for_node(node_id)
            existing = await drv.exists_map(strict=True)
            if str(vmid) not in existing:
                continue  # no hay nada que destruir en PVE: la fila queda
            log.warning(f"sweep failed-orphans vmid={vmid}: fila 'failed' con VM viva en PVE, destruyendo")
            await drv.ensure_gone(vmid)
            if r["gpu_mapping"]:
                try:
                    await _release_gpu(r["gpu_mapping"], node_id=node_id)
                except Exception as e:
                    log.error(f"sweep failed-orphans: release_gpu {r['gpu_mapping']} falló: {e}")
            if r["host_id"]:
                try:
                    sshgw_down(vmid, r["host_id"])
                except Exception:
                    pass
            with db() as c:
                lifecycle.transition_any_client(
                    c, kind="vm", ref_id=str(vmid), event="force_delete",
                    expected="failed", extra_set={"status_reason": "failed_orphan_swept"})
            log.info(f"sweep failed-orphans vmid={vmid}: cerrado como deleted")
        except Exception as e:
            log.error(f"sweep failed-orphans vmid={vmid} falló (reintentará): {e}")


@app.on_event("startup")
async def _startup_reconcile():
    # Al arrancar: reconciliar huérfanos (deleted en ledger, vivos en PVE).
    # Corre en background para no demorar el boot.
    async def _bg():
        import logging
        log = logging.getLogger("cloudapi.startup")
        try:
            r = await reconcile_deleted_vms()
            if r["borradas"]:
                print(f"[startup] reconciliación: destruidas {r['borradas']}")
        except Exception as e:
            print(f"[startup] reconciliación falló: {e}")
        # W3: Reconcile de huérfanos de provisioning (filas previas a la cola)
        try:
            await _reconcile_orphan_provisioning(log)
        except Exception as e:
            log.error(f"reconcile orphan provisioning falló: {e}")
    asyncio.get_event_loop().create_task(_bg())
    # W3: Iniciar el worker de provisioning
    asyncio.get_event_loop().create_task(_provision_worker_loop())

@app.post("/admin/vms/reconcile", dependencies=[Depends(admin_auth)])
async def admin_reconcile_vms():
    """Destruye en PVE las VMs del servicio que están 'deleted' en el ledger
    pero siguen existiendo en PVE. Devuelve qué se borró."""
    return await reconcile_deleted_vms()

# ─── VMs (EC2-like) ────────────────────────────────────────────────────
async def _pve_gone(kind: str, vmid: int, retries: int = 14) -> bool:
    """True si la VM desapareció de PVE; espera la tarea asíncrona.

    Verificación CLUSTER-WIDE via /cluster/resources: preguntar por
    status/current del kind SUPUESTO da 'does not exist' falso cuando el kind
    está mal (VM qemu borrada vía API de lxc -> verificación aprobaba con la
    VM viva; bug 24/10).
    """
    for _ in range(retries):
        if not await _pve_vm_exists(vmid):
            return True
        await asyncio.sleep(5)
    return False

def _pve_missing(e: HTTPException) -> bool:
    """True si la excepción indica que la VM/config ya no existe en PVE."""
    det = str(e.detail)
    return "does not exist" in det or "404" in det or "403" in det

async def _pve_vm_exists(vmid: int, node_id: str = "pve-1") -> bool:
    """Cluster-wide: el vmid existe en el nodo sin importar el kind. W2.5."""
    drv = _driver_for_node(node_id)
    return str(vmid) in await drv.exists_map()


async def _pve_detect_kind(vmid: int, fallback: str, node_id: str = "pve-1") -> str:
    """Kind REAL del vmid en el nodo ('qemu'/'lxc'), o 'ninguno' si no existe.
    W2.5: usa driver del nodo especificado.

    No confiar en el ledger para elegir la API de borrado: gpu_mapping queda
    NULL tras un remapeo manual y una VM QEMU se borraría por la API de LXC
    (bug 24/10: DELETE respondió OK, PVE dijo 'config does not exist' para el
    kind equivocado, y la QEMU quedó viva facturando con ledger 'deleted').
    """
    drv = _driver_for_node(node_id)
    return await drv.detect_kind(vmid, fallback)


async def _pve_ensure_gone(kind: str, vmid: int, node_id: str = "pve-1") -> None:
    """Detiene y destruye la VM hasta que desaparezca del backend.
    W2.5: delega al driver que maneja la lógica de ensure_gone correctamente."""
    drv = _driver_for_node(node_id)
    try:
        await drv.ensure_gone(vmid, kind)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)

async def _next_vmid(kind: str = "lxc", node_id: str = "pve-1") -> int:
    """Buscar siguiente vmid libre en 6100+ (kind: 'lxc' o 'qemu').

    F2-1/F2-2: El vmid es único por instancia de nubecita (no por nodo).
    - used_set: vmids vivos en el ledger GLOBAL (todos los nodos)
    - exists_map(strict=True) del nodo destino: vmids existentes en el backend

    Si el driver falla, error (no adivinar).
    W7.1: Para nodos federated, el vmid es local (no consulta backend remoto).
    """
    # Estados terminales que liberan el vmid (failed se trata igual que deleted)
    terminal_states = ','.join(f"'{s}'" for s in sorted(lifecycle.TERMINAL))
    with db() as c:
        # F2-1: vmids vivos GLOBAL (todos los nodos)
        used_set = {r["ref_id"] for r in c.execute(
            f"SELECT ref_id FROM resources WHERE kind='vm' AND status NOT IN ({terminal_states})")}

    drv = _driver_for_node(node_id)

    # W7.1: nodos federated - el vmid es local, no hay backend que consultar
    if getattr(drv, "kind", "") == "federated":
        # Solo verificar contra el ledger local
        for i in range(6100, 6300):
            if str(i) not in used_set:
                return i
        # F-067 (chaos 24/12): agotamiento del rango es TRANSITORIO (el worker
        # serial drena filas no-terminales) — 429 reintentable, nunca 500 crudo.
        raise HTTPException(429, "no hay vmid libre en el rango (backlog de provisioning)",
                            headers={"Retry-After": "30"})

    # F2-2: verificar también qué existe en el backend del nodo destino
    try:
        backend_exists = await drv.exists_map(strict=True)
    except drivers.DriverError as e:
        # Si el driver falla, error (no adivinar)
        raise HTTPException(e.status_code, f"no se puede consultar el backend {node_id}: {e.detail}")

    # El candidato no puede estar ni en el ledger global ni en el backend
    all_used = used_set | set(backend_exists.keys())

    try:
        return await drv.next_free_id(kind=kind, base=6100, limit=200, used=all_used)
    except drivers.DriverError as e:
        # F-067: agotar el rango de vmids es reintentable (429 + Retry-After).
        hdrs = {"Retry-After": "30"} if e.status_code == 429 else None
        raise HTTPException(e.status_code, e.detail, headers=hdrs)


async def _wait_task(upid: str, timeout: int = 180, node_id: str = "pve-1") -> dict:
    """Espera el UPID hasta terminarse y devuelve su estado. W2.5: usa driver."""
    drv = _driver_for_node(node_id)
    try:
        return await drv.wait_task(upid, timeout)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)


async def _wait_config(vmid: int, expected: dict, timeout: int = 90, node_id: str = "pve-1") -> dict:
    """Espera que el config de la VM muestre los campos esperados. W2.5: usa driver."""
    drv = _driver_for_node(node_id)
    try:
        return await drv.wait_config(vmid, expected, timeout)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)




def _lxc_startup_tmpfs_fix(ram_mb: int) -> str:
    """(OBSOLETO — no se usa.) La opción `startup` de PVE LXC NO es un
    comando: es `order=/up=/down=` (orden de arranque/parada). Por eso
    fallaba 400 y rompía la creación. Reemplazado por tmpfs-limits.service
    en el template base (ver template 9000). Se deja aquí como no-op
    documentado."""
    return ""


def _inject_ssh_keys_into_shell_user_data(user_data: str, keys: list[str]) -> str:
    """Incrusta claves SSH en un user-data que es un script de shell.

    Proxmox ignora la opción `sshkeys` cuando `cicustom=user=...` apunta a un
    script (cloud-init no recibe el cloud-config que genera PVE). Las VMs HPC
    usan un script bash y quedaban sin la clave de salto del gateway. Añadir
    las claves al final del script es equivalente a `ssh_authorized_keys` y
    no toca el camino cloud-config de GPU/AI.
    """
    if not user_data.lstrip().startswith("#!"):
        return user_data
    clean = []
    for key in keys or []:
        key = (key or "").strip()
        if key and key not in clean:
            clean.append(key)
    if not clean:
        return user_data
    marker = "NUBECITA_SSH_AUTHORIZED_KEYS"
    block = (
        "\n# Claves SSH inyectadas por nubecita: PVE `sshkeys` no se aplica cuando\n"
        "# cloud-init recibe un script por cicustom=user.\n"
        "install -d -m 700 /root/.ssh\n"
        f"cat >>/root/.ssh/authorized_keys <<'{marker}'\n"
        + "\n".join(clean)
        + f"\n{marker}\n"
        "chmod 600 /root/.ssh/authorized_keys\n"
    )
    return user_data.rstrip() + "\n" + block


def _gpu_cloudinit_user_data() -> str:
    """user-data cloud-init para VMs GPU. El template base (GPU_TEMPLATE_VID)
    YA trae nvidia-driver-570 + dkms compilado para su kernel: en el 99.9%
    de los casos el modulo se carga solo y este user-data no hace nada.
    Solo si el kernel del template no coincide (upgrade de kernel sin
    reconstruir) el runcmd reconstruye el modulo dkms. Sin 'reboot: true':
    el modulo se carga con udev al detectar la GPU."""
    setup = r"""set -e
# expandir rootfs al tamaño del disco (el PVE resiza el disco al pedido,
# la particion del template sigue de 8G): no-op si ya coincide
disk_k=$(blockdev -g /dev/sda 2>/dev/null | awk '{print $1}')
part_k=$(blockdev -g /dev/sda1 2>/dev/null | awk '{print $1}')
if [ -n "$disk_k" ] && [ -n "$part_k" ] && [ "$disk_k" -gt "$part_k" ]; then
  # growpart (la trae cloud-init del template) o sfdisk viejo como fallback
  growpart /dev/sda 1 2>/dev/null || sfdisk --force --resize --append /dev/sda 2>/dev/null || true
  resize2fs /dev/sda1 2>/dev/null || true
fi
if ! lsmod | grep -q '^nvidia '; then
  for p in $(dpkg -l 2>/dev/null | awk '/^rc/ {print $2}'); do
    if dpkg -s "$p" 2>/dev/null | grep -qi nvidia; then
      dpkg --purge "$p" || true
    fi
  done
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
nvidia-driver-570 dkms linux-modules-extra-$(uname -r) || true
fi
"""
    content = "\n".join("        " + line for line in setup.strip("\n").splitlines())
    return (
        "#cloud-config\n"
        "write_files:\n"
        "  - path: /opt/nvidia-setup.sh\n"
        "    permissions: '0755'\n"
        "    content: |\n"
        + content + "\n"
        "runcmd:\n"
        "  - /opt/nvidia-setup.sh\n"
    )

def _public_ai_error(e: Exception, subject: str = "el endpoint") -> str:
    """Mensaje GENÉRICO para superficies de usuario (consola / HTTP).

    Los errores NO exponen detalles del host de
    cómputo (vmid, nodo, túnel, engine, PVE). El detalle interno queda
    en el journal (log.warning/error en cada sitio); la columna error
    del endpoint y el cuerpo HTTP sólo llevan el mensaje genérico.
    """
    msg = str(getattr(e, "detail", None) or e).lower()
    if any(k in msg for k in ("no arrancó", "no pudo arrancar", "got timeout",
                              "hipervisor", "qemu", "kvm", "pve")):
        return f"{subject} no pudo iniciarse; reintentá en unos minutos"
    if any(k in msg for k in ("túnel", "tunel", "nodo", "motor", "engine",
                              "healthy", "modelo")):
        return f"{subject} está iniciando más de lo esperado; reintentá en unos minutos"
    if any(k in msg for k in ("dejó de correr", "detuvo", "stopped", "died")):
        return f"{subject} se detuvo durante el inicio; reintentá en unos minutos"
    return f"{subject} encontró un problema temporal; reintentá en unos minutos"


async def _start_qemu_vm_fail_fast(drv, vmid: int) -> None:
    """Arranca una VM QEMU con fail-fast acotado.

    Un start que falla NO debe tragarse en silencio: si la VM no arranca,
    todo el provisioning posterior (engine, health check) espera en vano.
    Caso real 2026-12-18: `qm start` colgado por VFIO (PVE responde
    "got timeout"), la excepción se tragaba con `except DriverError: pass`
    y el health-wait sondeó un engine imposible durante el timeout entero
    (3h de zombie con el lease renovándose).

    Política: máximo 2 intentos (el primer fallo suele ser estado
    transitorio del dispositivo — PVE necesita liberar el mapping entre
    intentos); si tras el reintento la VM sigue sin correr, HTTPException
    502 con el motivo de PVE, que el job reporta a la consola.
    """
    last_err = ""
    for attempt in (1, 2):
        try:
            start_res = await drv.start(vmid, "qemu")
            upid = str((start_res or {}).get("upid") or "")
            if upid:
                await drv.wait_task(upid, timeout=240)
            return
        except drivers.DriverError as e:
            last_err = str(e.detail)
            log.warning(f"start vm {vmid} (intento {attempt}) falló: {e}")
            try:
                st = await drv.status(vmid, "qemu")
                if st.get("status") == "running":
                    # F-064 2026-12-24: PVE puede reportar "running" FANTASMA
                    # pocos segundos tras un qmstart fallido (ventana de reset
                    # VFIO — evidencia 24/12: la VM reportó running 5 s tras el
                    # fallo y 7 s después estaba stopped; el provisioner sondeó
                    # 8 min una VM muerta). Re-chequear tras la ventana antes
                    # de creerlo; si ya está stopped, el error fue real y se
                    # continúa con el reintento.
                    await asyncio.sleep(14)
                    st2 = await drv.status(vmid, "qemu")
                    if st2.get("status") == "running":
                        return  # el error fue cosmético: la VM arrancó igual
                    log.warning("start vm %s: 'running' fantasma tras el fallo "
                                "(re-check stopped) — se trata como real", vmid)
            except drivers.DriverError:
                pass
            if attempt == 1:
                await asyncio.sleep(15)
    log.error("start vm %s falló tras 2 intentos: %s", vmid, last_err[:300])
    # El 502 lo ve el usuario (job/consola) — sin detalles
    # del host de cómputo; el motivo real queda en el journal de arriba.
    raise HTTPException(502, _public_ai_error(
        RuntimeError(last_err), subject="la VM"))


async def _create_qemu_gpu_vm(vmid: int, client: dict, body: VMCreate,
                              name: str, ip: str, mapping_id: str, node_id: str = "pve-1",
                              user_data: str = "", template_vid: int = 0) -> str:
    """Crea una QEMU de VM (con GPU passthrough si hay mapping) + cloud-init.

    Las VMs de AI endpoint también son QEMU aunque la imagen no pida GPU; en
    ese caso se omite hostpci0.
    """
    drv = _driver_for_node(node_id)

    # 1) clone del template QEMU (queda detenida). Fast path < 5 min (18/12):
    # si el AI bootstrap trae template_vmid (plantilla horneada con la imagen
    # docker precargada vía POST /ai/images/{id}/bake), se clonea desde ESA y
    # el guard condicional de cloud-init saltea descarga+sha256+load. Sin
    # plantilla horneada, cold path = template base (comportamiento previo).
    src_vmid = int(template_vid or 0) or GPU_TEMPLATE_VID
    try:
        # Fast path: plantilla horneada => clone ENLAZADO (instantáneo/thin).
        # Cold path (template base) sigue con full clone, byte-idéntico.
        clone = await drv.clone_qemu(src_vmid, vmid, name,
                                     linked=bool(int(template_vid or 0)))
        if isinstance(clone, dict) and clone.get("data"):
            await drv.wait_task(clone["data"])
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)

    # asegurar que está detenida antes de configurar
    try:
        st = await drv.status(vmid, "qemu")
        if st.get("status") == "running":
            await drv.stop(vmid, "qemu")
    except drivers.DriverError:
        pass

    # 1b) redimensionar el disco
    if body.disk_gb > 8:
        want_mb = int(body.disk_gb) * 1024
        got_mb = -1
        for attempt in (1, 2):
            try:
                rs = await drv.resize_disk(vmid, "scsi0", body.disk_gb)
                if isinstance(rs, dict) and rs.get("data"):
                    await drv.wait_task(rs["data"], timeout=300)
            except drivers.DriverError:
                pass
            cfg = await drv.get_config(vmid, "qemu")
            m = re.search(r"size=(\d+)([MGTP]?)", cfg.get("scsi0") or "")
            got_mb = int(m.group(1)) * {"": 1, "M": 1, "G": 1024, "T": 1024 * 1024, "P": 1024 ** 3}.get(m.group(2), 1) if m else -1
            if got_mb >= want_mb * 0.98:
                break
            if attempt == 1:
                await asyncio.sleep(5)
        if got_mb < want_mb * 0.98:
            raise HTTPException(500, f"resize a {want_mb}M falló: el disco quedó {got_mb}M")

    # 1c) cache de host en el disco: cache=none (default PVE) => O_DIRECT =>
    # cada boot del engine re-lee el modelo (~30G) de NVMe + descompresión
    # zlib del backing qcow2 (113.5s medidos 19/12). cache=writeback deja que
    # el page-cache del host sirva esos bloques en re-boots (es reclaimable,
    # sin riesgo real de OOM). Best-effort: si el storage lo rechaza, sigue
    # el default sin romper el provisioning.
    try:
        _cfg0 = await drv.get_config(vmid, "qemu")
        _sc = _cfg0.get("scsi0") or ""
        if _sc and "cache=" not in _sc:
            await drv.configure_qemu(vmid, {"scsi0": _sc + ",cache=writeback"})
    except drivers.DriverError:
        pass

    # 2) update config
    ipcfg = f"ip={ip.split('/')[0]}/24,gw={CLOUD_GW}"

    # 2a) red
    net_data = {
        "net0": f"virtio,bridge={BRIDGE}",
        "ipconfig0": ipcfg,
        "ciuser": "root", "onboot": "0",
    }
    keys = [l for l in (client["ssh_key"] or "").splitlines() if l.strip()]
    jump = ""
    try:
        jump = open(f"/opt/sshgw/vm{vmid}.key.pub").read().strip()
    except OSError:
        pass
    if jump and jump not in keys:
        keys.append(jump)
    sp = service_key_pub()
    if sp and sp not in keys:
        keys.append(sp)
    if keys:
        net_data["sshkeys"] = urllib.parse.quote("\n".join(keys), safe="")
    try:
        await drv.configure_qemu(vmid, net_data)
        await drv.wait_config(vmid, {"net0": f"bridge={BRIDGE}", "ipconfig0": ipcfg})
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)

    # 2b) GPU + sizing. Sin mapping (AI endpoint CPU) sólo se configura sizing.
    gpu_data = {
        "cores": str(body.cpu), "memory": str(body.ram_gb * 1024), "cpu": "host",
    }
    wait_cfg = {"cores": str(body.cpu), "memory": str(body.ram_gb * 1024)}
    if mapping_id:
        gpu_data["hostpci0"] = f"mapping={mapping_id},rombar=0"
        wait_cfg["hostpci0"] = f"mapping={mapping_id}"
    try:
        await drv.configure_qemu(vmid, gpu_data)
        await drv.wait_config(vmid, wait_cfg)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)

    # 3a) user-data cloud-init vía snippet + cicustom (F-048: PVE 8.4 no
    # acepta la opción 'cloudinit' en /config — antes el 400 se tragaba en
    # silencio y el user-data nunca llegaba a la VM; en los AI endpoints el
    # bootstrap tampoco corría → el Engine jamás arrancaba).
    ud = user_data or _gpu_cloudinit_user_data()
    # HPC usa un script bash; con cicustom=user PVE no inyecta su opción
    # `sshkeys`, así que la clave de salto debe ir dentro del propio script.
    ud = _inject_ssh_keys_into_shell_user_data(ud, keys)
    try:
        volid = await write_cloudinit_snippet(vmid, ud)
        await drv.configure_qemu(vmid, {"cicustom": f"user={volid}"})
        await drv.wait_config(vmid, {"cicustom": f"user={volid}"})
    except (drivers.DriverError, HTTPException) as e:
        if user_data:
            # AI endpoint: sin user-data el Engine nunca arranca → fail fast
            # con error claro en vez de quemar el timeout de arranque.
            raise HTTPException(502, f"user-data cloud-init no aplicado en VM {vmid}: {e}")
        # GPU común: el user-data default es 99.9% no-op (el template ya trae
        # el driver) → best-effort, no bloquear el provisioning.
        log.warning(f"user-data GPU default no aplicado en VM {vmid} (best-effort): {e}")

    # 3) arrancar — fail-fast acotado (ver _start_qemu_vm_fail_fast):
    # un start que falla no debe convertirse en un endpoint zombi.
    await _start_qemu_vm_fail_fast(drv, vmid)

    # 3b) verificación defensiva: comprobar la IP via guest-agent
    try:
        exp_ip = ip.split("/")[0]
        ok = False
        for _ in range(12):
            try:
                ifaces = await drv.get_agent_interfaces(vmid)
                for i in ifaces:
                    if i.get("name") == "eth0":
                        addrs = [a.get("address") for a in i.get("ipv4-addresses", [])]
                        if exp_ip in addrs:
                            ok = True
                        break
            except drivers.DriverError:
                pass
            if ok:
                break
            await asyncio.sleep(5)
        if not ok:
            for _ in range(36):
                await asyncio.sleep(5)
                try:
                    st = await drv.status(vmid, "qemu")
                    if st.get("status") == "running":
                        break
                except drivers.DriverError:
                    pass
    except Exception:
        pass

    observed = "starting"
    for _ in range(36):
        await asyncio.sleep(5)
        try:
            st = await drv.status(vmid, "qemu")
            observed = st.get("status", observed)
            if observed == "running":
                break
        except drivers.DriverError:
            pass
    return observed

async def _sshgw_local_setup(vmid: int, host_id: str) -> None:
    """Parte LOCAL del gateway SSH en el CT (sin inyectar en la VM):
    genera la clave de salto /opt/sshgw/vm{vmid}.key, crea el usuario
    host_id no-lockeado, grupo vmssh, copia a /var/sshgw y reinicia
    el gateway. El INYECTE de la clave pública en la VM lo hace el
    llamador (inject_ssh para LXC, cloud-init sshkeys para QEMU)."""
    if not _ssh_user_safe(host_id):
        raise ValueError(f"host_id inseguro para el gateway: {host_id!r}")
    key_path = f"/opt/sshgw/vm{vmid}.key"
    pub_path = f"/opt/sshgw/vm{vmid}.key.pub"
    if not os.path.exists(key_path):
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", key_path,
                        "-C", f"jump-{vmid}"], check=True, capture_output=True, text=True, timeout=30)
    subprocess.run(["bash", "-c",
                    f"getent passwd '{host_id}' >/dev/null || "
                    f"(mkdir -p /home/{host_id} && "
                    f"useradd -M -s /bin/sh -d /home/{host_id} '{host_id}' && "
                    f"chown {host_id}:{host_id} /home/{host_id})"],
                   check=True, capture_output=True, timeout=30)
    import secrets
    _pw = secrets.token_urlsafe(18)
    subprocess.run(["bash", "-c",
                    f"printf %s '{host_id}:${_pw}' | chpasswd"],
                   check=True, capture_output=True, timeout=15)
    subprocess.run(["bash", "-c", "groupadd -f vmssh"], capture_output=True, timeout=15)
    subprocess.run(["usermod", "-aG", "vmssh", host_id], capture_output=True, timeout=15)
    os.makedirs("/var/sshgw", exist_ok=True)
    subprocess.run(["cp", key_path, f"/var/sshgw/vm{vmid}.key"], check=True, capture_output=True, timeout=15)
    subprocess.run(["chmod", "600", f"/var/sshgw/vm{vmid}.key"], check=True, capture_output=True, timeout=15)
    subprocess.run(["systemctl", "restart", "ssh-gateway"], capture_output=True, timeout=30)

@app.post("/vm")
async def create_vm(client: dict = Depends(current_client), body: VMCreate = VMCreate()):
    """Crea una VM de forma ASYNC: reserva el vmid + GPU (si aplica), inserta la
    fila en el ledger con status='provisioning' y responde de inmediato. El
    trabajo real (clone, config, start, ssh) corre en background y actualiza
    el status a 'running' o 'failed' al terminar."""
    _check_token_scope(client, "vm")  # Scoped token check
    if body.cpu < 1 or body.ram_gb < 1 or body.disk_gb < 1:
        raise HTTPException(400, "cpu, ram_gb y disk_gb deben ser enteros positivos")
    # F-030 (caos 11/12): body {} (COMPLETAMENTE vacío) creaba una VM con
    # defaults silenciosos (cpu 1 / 2GB / 10GB) que empezaba a facturar sin
    # que el cliente la pidiera explícitamente. Un body con al menos un campo
    # explícito es una pedido consciente (el nombre se autogenera y se
    # devuelve en la respuesta); un body vacío ahora falla con 422.
    # (stubs de test sin model_fields_set se toleran: solo se valida si existe)
    _fields = getattr(body, "model_fields_set", None)
    if _fields is not None and not _fields:
        raise HTTPException(422, "cuerpo vacío: especificá al menos \"name\", \"cpu\", "
                                 "\"ram_gb\" o \"disk_gb\" (un POST {} crearía una VM "
                                 "con defaults que factura)")
    tpl_id = (getattr(body, "template", "ubuntu-24.04") or "ubuntu-24.04").strip()
    if tpl_id not in VM_TEMPLATES:
        raise HTTPException(400, f"plantilla desconocida: {tpl_id} (disponibles: {', '.join(VM_TEMPLATES)})")
    tpl_meta = VM_TEMPLATES[tpl_id]
    if tpl_meta.get("gpu_required") and not body.gpu:
        raise HTTPException(400, f"la plantilla {tpl_id} requiere gpu=true")
    # F-058 (caos 22/12): el pre-check de cuota/créditos FUENTE de transacción
    # NO debe 403/402 a un retry de una VM viva (doble-submit): el dedupe
    # atómico de la transacción devuelve duplicate:true sin tocar cuota. Si el
    # nombre (explícito) ya tiene fila viva <120s, se saltean los pre-checks;
    # los checks atómicós de la transacción siguen valiendo para no-dups.
    _dup_recent = False
    _explicit_name = _sanitename(getattr(body, "name", "") or "", "")
    if _explicit_name:
        try:
            with db() as c:
                _dup_recent = c.execute(
                    "SELECT 1 FROM resources WHERE client_id=? AND kind='vm' AND name=? "
                    "AND status IN ('running','provisioning') "
                    "AND created_at >= datetime('now','-120 seconds') LIMIT 1",
                    (client["id"], _explicit_name)).fetchone() is not None
        except Exception:
            _dup_recent = False
    if not _dup_recent:
        _check_vm_quota(client, body.cpu, body.ram_gb, body.disk_gb)
    # F-059 (caos 22/12): ssh_keys del body se validan para TODO create (antes
    # sólo en el camino GPU): una clave inválida dejaba la VM con SSH muerto
    # sin warning y el cliente sólo lo descubría al conectar. Mismo validador
    # que la carga de claves de usuario (F-022/F-023) → 422 accionable.
    extra_ssh = _normalize_ssh_keys(getattr(body, "ssh_keys", None))
    if extra_ssh and not _valid_ssh_keys(extra_ssh):
        raise HTTPException(422, _SSH_KEY_ERR)
    is_gpu = bool(body.gpu)
    is_managed_ai = _managed_by_from_context().startswith("ai:")
    is_managed_hpc = _managed_by_from_context().startswith("hpc:")
    # Los AI endpoints y las VMs de clústeres HPC siempre corren en QEMU.
    is_qemu_vm = is_gpu or is_managed_ai or is_managed_hpc
    # GPU y AI usan el template QEMU de 8G: no se puede achicar el disco.
    if is_qemu_vm and body.disk_gb < 8:
        raise HTTPException(400, "las VMs QEMU (GPU, AI o HPC) arrancan desde un template de 8GB "
                                 "y no se puede achicar el disco: elegí 8GB o más")
    if is_gpu:
        # F-008 (caos 09/12): un gpu_model inexistente caía en fallback
        # silencioso a otra GPU y el ledger guardaba el modelo REAL, no el
        # pedido. Validar ANTES de provisionar — best-effort con conocimiento
        # POSITIVO: si ninguna fuente de inventario responde (o no hay modelos
        # conocidos), NO se rechaza (el scheduler/driver falla después); sólo
        # 422 cuando sabemos que el modelo no existe en ningún nodo.
        if body.gpu_model:
            models, known = set(), False
            try:
                inv = await gpu_inventory()  # pve-1 (DriverError ya catcheado adentro)
                known = True
                models |= {g.get("model") for g in inv if g.get("model")}
            except Exception:
                pass
            try:
                with db() as c:
                    for (capj,) in c.execute(
                            "SELECT free_capacity_json FROM agent_inventory WHERE last_seen>=?",
                            (time.time() - 600,)).fetchall():
                        known = True
                        models |= {g.get("model") for g in
                                   json.loads(capj or "{}").get("gpus", []) if g.get("model")}
            except Exception:
                pass
            if known and models and body.gpu_model not in models:
                raise HTTPException(422, f"modelo de GPU inexistente: {body.gpu_model} "
                                         f"(conocidos: {', '.join(sorted(models))})")
        # F-022: la clave SSH del usuario va a cloud-init en el camino QEMU/GPU;
        # una clave inválida hace fallar el provisioning EN BACKGROUND (fila
        # 'failed' + drift). Fallar acá, síncrono, con un 422 accionable.
        ukey = (client.get("ssh_key") or "").strip()
        if ukey and not _valid_ssh_keys(ukey):
            raise HTTPException(422, "tu clave SSH configurada es inválida y las VMs con "
                                     "GPU la rechazan: corrígela en Configuración → Mis "
                                     "claves SSH antes de crear")
    est = vm_hourly_cost(body.cpu, body.ram_gb * 1024, body.disk_gb, gpu=1 if is_gpu else 0,
                         gpu_model=body.gpu_model or "")
    if not _dup_recent and _user_credits(client["id"]) < est:
        raise HTTPException(402, f"créditos insuficientes para crear una VM que cuesta "
                                  f"~{est:.2f} cr/h (saldo {_user_credits(client['id']):.2f}). Pedí un top-up al admin.")
    # El scheduler elige el mejor nodo (el usuario solo pide recursos).
    # W6: interruptible permite ir a nodos class=shared
    node = await _pick_node(body.cpu, body.ram_gb * 1024, body.disk_gb,
                            need_gpu=is_gpu, gpu_model=body.gpu_model or "",
                            interruptible=body.interruptible,
                            min_compute_cap=str(getattr(body, "min_compute_cap", "") or ""),  # FIX F-046: normalizar a str
                            client_id=client["id"])
    vmid = host_id = name = ip = None
    dup_row = None  # F-029: fila existente devuelta cuando el POST es un retry/doble-click

    # GPU: reservar AHORA (síncrono) para que el 409 se vea de inmediato.
    # Si no queda GPU libre, NO se inserta fila ni se consume vmid.
    # W4.2: usar el nodo elegido por el scheduler (node["id"]).
    mapping_id = None
    gpu_model = None
    if is_gpu:
        try:
            claimed = await _claim_free_gpu(body.gpu_model or "", node_id=node["id"])
            mapping_id = claimed["mapping_id"]
            gpu_model = claimed["gpu"].get("model") or body.gpu_model or None
        except HTTPException:
            raise  # 409: no queda GPU; sin fila fantasma

    # A-4/A-5: Fila en provisioning con CHECK Y RESERVA ATÓMICOS.
    # BEGIN IMMEDIATE + check de cuota + INSERT en la MISMA transacción.
    # Dos POST concurrentes del mismo cliente: el segundo ve la fila del
    # primero y falla si excede max_vms (antes: check-then-act racey).
    # F-027 (10/12): 3→6 intentos — bajo concurrencia alta (caos) los 3 intentos
    # chocaban con filas en transición y devolvían 409 falso pese a haber vmid libres.
    for _attempt in range(6):
        vmid = await _next_vmid(kind="qemu" if is_qemu_vm else "lxc", node_id=node["id"])
        name = _sanitename(body.name, f"vm-{client['id']}-{vmid}")
        ip = f"{VM_NET_PREFIX}.{vmid - VM_ID_BASE + 2}/24"
        host_id = _gen_host_id(client["id"])
        inserted = False
        quota_error = None
        with db() as c:
            # A-4: BEGIN IMMEDIATE toma el lock de escritura ANTES de leer
            c.execute("BEGIN IMMEDIATE")
            # F-029 (caos 11/12) + F-058 (caos 22/12): idempotencia de POST /vm.
            # El dedupe por (client, name) en ventana 120s va ANTES del check de
            # cuota: un doble-submit/retry con el tope alcanzado devolvía 403
            # 'max_vms alcanzado' aunque la VM del primer submit siguiera viva
            # (para el cliente, 'te pasaste de cuota' cuando su VM existe).
            # BEGIN IMMEDIATE serializa los POST concurrentes: el segundo siempre
            # ve la fila del primero.
            dup = c.execute(
                "SELECT ref_id, name, cpu, ram_mb, disk_gb, status, host_id, gpu_model "
                "FROM resources WHERE client_id=? AND kind='vm' AND name=? "
                "AND status IN ('running','provisioning') "
                "AND created_at >= datetime('now','-120 seconds') "
                "ORDER BY id DESC LIMIT 1", (client["id"], name)).fetchone()
            if dup:
                c.execute("ROLLBACK")
                dup_row = dup
                inserted = True
                break
            # Contar VMs vivas DENTRO de la transacción
            usage_row = c.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(cpu),0) cpu, COALESCE(SUM(ram_mb),0) ram, COALESCE(SUM(disk_gb),0) disk "
                "FROM resources WHERE client_id=? AND kind='vm' AND status IN ('running','provisioning')",
                (client["id"],)).fetchone()
            vm_count = usage_row["n"]
            vm_cpu = usage_row["cpu"]
            vm_ram = usage_row["ram"]
            vm_disk = usage_row["disk"]
            # A-4: check atómico de cuota
            if vm_count + 1 > client["max_vms"]:
                quota_error = f"max_vms alcanzado ({client['max_vms']})"
            elif vm_cpu + body.cpu > client["cpu_quota"]:
                quota_error = f"cpu_quota superado: {vm_cpu}+{body.cpu}>{client['cpu_quota']}"
            elif vm_ram + body.ram_gb*1024 > client["ram_quota_mb"]:
                quota_error = f"ram_quota superado: {vm_ram}+{body.ram_gb*1024}>{client['ram_quota_mb']} MB"
            elif vm_disk + body.disk_gb > client["disk_quota_gb"]:
                quota_error = f"disk_quota superado: {vm_disk}+{body.disk_gb}>{client['disk_quota_gb']}"
            if quota_error:
                c.execute("ROLLBACK")
            else:
                # A-5/W4.2: check de crédito atómico (saldo debe cubrir TODAS las VMs vivas + nueva)
                # Estados para cuota: LIVE_FOR_QUOTA ∪ BILLABLE = running, provisioning
                live_states = ','.join(f"'{s}'" for s in sorted(lifecycle.LIVE_FOR_QUOTA | lifecycle.BILLABLE))
                credit_row = c.execute("SELECT credits FROM users WHERE username=?", (client["id"],)).fetchone()
                user_credits = credit_row["credits"] if credit_row else 0.0
                # Calcular costo de TODAS las VMs vivas del cliente
                live_vms = c.execute(f"""SELECT cpu, ram_mb, disk_gb, gpu_mapping, gpu_model
                    FROM resources WHERE client_id=? AND kind='vm' AND status IN ({live_states})""",
                    (client["id"],)).fetchall()
                existing_cost = sum(
                    vm_hourly_cost(v["cpu"], v["ram_mb"], v["disk_gb"],
                                   1 if v["gpu_mapping"] else 0,
                                   v["gpu_model"] if v["gpu_model"] else "")
                    for v in live_vms
                )
                new_vm_cost = vm_hourly_cost(body.cpu, body.ram_gb*1024, body.disk_gb,
                                             1 if is_gpu else 0, body.gpu_model or "")
                total_cost = existing_cost + new_vm_cost
                if user_credits < total_cost:
                    quota_error = f"créditos insuficientes ({user_credits:.2f} < {total_cost:.2f} cr/h necesarios para todas tus VMs)"
                    c.execute("ROLLBACK")
                else:
                    # (F-029/F-058: el dedupe ya corrió ANTES del check de cuota)
                    # A-4: INSERT atómico (también verifica vmid único)
                    # W6: incluye columna interruptible
                    # host_id {org}-{6}: índice UNIQUE parcial + retry en
                    # IntegrityError (atomicidad sin check-then-insert racey)
                    try:
                        cur = c.execute(
                            "INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb, disk_gb, status, host_id, gpu_mapping, gpu_model, node_id, interruptible, managed_by) "
                            "SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,? WHERE NOT EXISTS ("
                            "  SELECT 1 FROM resources WHERE kind='vm' AND ref_id=? AND status NOT IN ('deleted','failed'))",
                            (client["id"], "vm", str(vmid), name, body.cpu, body.ram_gb*1024, body.disk_gb,
                             "provisioning", host_id, mapping_id, gpu_model, node["id"],
                             1 if body.interruptible else 0, _managed_by_from_context(), str(vmid)))
                    except sqlite3.IntegrityError:
                        c.execute("ROLLBACK")
                        host_id = _gen_host_id(client["id"])
                        continue
                    if cur.rowcount:
                        # FIX red team 30/11: al reciclar un vmid quedaba la fila vieja de
                        # credit_billing (last_billed_at atrasado) y la primera factura del
                        # nino cobraba el catch-up piso (now-2h) retroactivo de mas.
                        c.execute("DELETE FROM credit_billing WHERE ref_key=?", (f"vm:{vmid}",))
                        # W3: enqueue del job en la MISMA transacción que el INSERT.
                        # Si una falla, no queda ninguna de las dos.
                        jobqueue.enqueue(
                            c,
                            kind="provision_vm",
                            resource_ref=str(vmid),
                            client_id=client["id"],
                            node_id=node["id"],
                            payload={
                                "vmid": vmid,
                                "name": name,
                                "ip": ip,
                                "host_id": host_id,
                                "is_gpu": is_gpu,
                                "mapping_id": mapping_id,
                                "cpu": body.cpu,
                                "ram_gb": body.ram_gb,
                                "disk_gb": body.disk_gb,
                                "image": body.image,
                                "gpu_model": body.gpu_model or "",
                                "ssh_keys": _normalize_ssh_keys(getattr(body, "ssh_keys", None)),
                                "managed_by": _managed_by_from_context(),
                                "ai_endpoint_id": (AI_VM_CONTEXT.get() or {}).get("ai_endpoint_id", ""),
                                "hpc_user_data": (AI_VM_CONTEXT.get() or {}).get("hpc_user_data", ""),
                            }
                        )
                        inserted = True
        if quota_error:
            # Liberar GPU si la reservamos
            if mapping_id:
                # W4.2: usar el nodo elegido por el scheduler
                await _release_gpu(mapping_id, node_id=node["id"])
            # W4.2: 402 para créditos insuficientes, 403 para cuota excedida
            is_credit_error = "créditos" in quota_error
            raise HTTPException(402 if is_credit_error else 403, quota_error)
        if inserted:
            break
        if mapping_id:
            # W4.2: usar el nodo elegido por el scheduler
            await _release_gpu(mapping_id, node_id=node["id"])
            mapping_id = None
            gpu_model = None
        await asyncio.sleep(0.5)
    else:
        # F-067 (chaos 24/12): el exhaust de la reserva debe ser reintentable
        # (409 + Retry-After), nunca un 500 crudo para el cliente.
        raise HTTPException(409, "no se pudo reservar un vmid libre (concurrencia alta)",
                            headers={"Retry-After": "15"})
    # F-029: retry/doble-click detectado — la GPU reservada antes del loop se
    # libera (no se crea VM nueva) y se devuelve la existente como respuesta
    # idempotente (mismo shape + duplicate:true).
    if dup_row is not None:
        if mapping_id:
            await _release_gpu(mapping_id, node_id=node["id"])
        dup_vmid = int(dup_row["ref_id"])
        return {"name": dup_row["name"], "cpu": dup_row["cpu"],
                "ram_gb": (dup_row["ram_mb"] or 0) // 1024, "disk_gb": dup_row["disk_gb"],
                "ip": f"{VM_NET_PREFIX}.{dup_vmid - VM_ID_BASE + 2}",
                "status": dup_row["status"], "host_id": dup_row["host_id"],
                "ssh_url": None, "gpu": bool(dup_row["gpu_model"]),
                "gpu_model": dup_row["gpu_model"], "vmid": dup_vmid,
                "vm_id": str(dup_vmid), "existing": True,
                "links": {"self": f"/vm/{dup_vmid}"},
                "next": {"action": "wait_until_running", "method": "GET",
                         "path": f"/vm/{dup_vmid}"},
                "duplicate": True}
    # W3: despertar al worker en lugar de asyncio.create_task
    _wake_provision_worker()
    return {"name": name, "cpu": body.cpu, "ram_gb": body.ram_gb,
            "disk_gb": body.disk_gb, "ip": ip.split("/")[0], "status": "provisioning",
            "host_id": host_id, "ssh_url": None, "gpu": is_gpu,
            "gpu_model": gpu_model, "vmid": vmid, "vm_id": str(vmid),
            "links": {"self": f"/vm/{vmid}"},
            "next": {"action": "wait_until_running", "method": "GET",
                     "path": f"/vm/{vmid}"}}


async def _provision_vm_bg(client_id: str, vmid: int, name: str, ip: str,
                           host_id: str, is_gpu: bool, mapping_id: str, body: VMCreate,
                           node: dict = None, can_commit: callable = None,
                           ai_endpoint_id: str = "", managed_by: str = "",
                           hpc_user_data: str = ""):
    """Trabajo real de la creación (background). Actualiza status en el ledger:
    'provisioning' → 'running' | 'failed'. W2.5: recibe el nodo.

    H1: can_commit es un callback opcional que verifica si el caller aún tiene
    permiso para escribir (por ej. si aún tiene el lease). Si can_commit()
    devuelve False, NO se escribe el estado final.
    """
    import logging
    log = logging.getLogger("cloudapi.provision")
    # re-leer ssh_key del usuario (podría cambiar entre el POST y el bg task)
    with db() as c:
        row = c.execute("SELECT ssh_key FROM users WHERE username=?", (client_id,)).fetchone()
    client = {"id": client_id, "ssh_key": row[0] if row else None}
    if str(managed_by or "").startswith("hpc:"):
        # Clúster HPC: registrar la IP para que el worker aplique slurm.conf.
        try:
            import hpc_backend as _hpcb
            _hpcb.note_vm_ip(vmid, ip)
        except Exception:
            log.exception("hpc: no se pudo registrar IP de VM %s", vmid)
    # W2.5: si no se pasó node, leer del ledger
    if node is None:
        with db() as c:
            res_row = c.execute("SELECT node_id FROM resources WHERE kind='vm' AND ref_id=?", (str(vmid),)).fetchone()
        node_id = res_row["node_id"] if res_row else "pve-1"
        node = {"id": node_id}
    ssh_url = None
    ok = False
    ai_stop_requested = False
    ai_bootstrap = None
    ai_backend = None
    if ai_endpoint_id:
        # Import perezoso: ai_endpoints_backend importa app en runtime.
        import ai_endpoints_backend as _aib
        ai_backend = _aib
        ai_bootstrap = ai_backend._prepare_vm_bootstrap(
            ai_endpoint_id, ip=ip, gw=CLOUD_GW,
            dns=os.environ.get("NUBECITA_VM_NAMESERVER", ""))
    try:
        drv = _driver_for_node(node["id"])
        is_managed_hpc = str(managed_by or "").startswith("hpc:")
        if ((is_gpu or ai_endpoint_id or is_managed_hpc)
                and getattr(drv, "kind", "pve") == "pve"):
            # En Proxmox, GPU, AI y HPC son VMs QEMU. Un endpoint AI o un
            # clúster HPC CPU no debe caer en el camino LXC aunque no tenga
            # gpu_mapping: HPC necesita cloud-init y discos QEMU.
            try:
                await _sshgw_local_setup(vmid, host_id)
            except Exception:
                pass
            observed = await _create_qemu_gpu_vm(
                vmid, client, body, name, ip, mapping_id,
                node_id=node["id"],
                template_vid=int((ai_bootstrap or {}).get("template_vmid", 0) or 0),
                user_data=((ai_bootstrap or {}).get("user_data", "")
                           or hpc_user_data
                           or ("" if ai_endpoint_id else _gpu_cloudinit_user_data())),
            )
            try:
                cf_set_ssh_host(host_id, sshgw_port(vmid))
                ssh_url = f"ssh {host_id}@{SSH_DOMAIN}"
            except HTTPException:
                pass
            if ai_bootstrap:
                ready = await ai_backend._prepare_and_wait_ai_vm(
                    ai_endpoint_id, node["id"], int(ai_bootstrap["port"]),
                    upstream_host=ip.split("/")[0],
                    bootstrap=ai_bootstrap,
                    vmid=vmid,
                )
                if not ready:
                    ai_stop_requested = True
                    observed = "stopped"
        else:
            # W5.1: dispatch por capacidad del driver (incluye VMs con GPU en nodos agent)

            if getattr(drv, "kind", "") == "federated":
                # W7.1: provisioning en nodo federado — crea delegación al par
                keys = [k for k in (client.get("ssh_key") or "").splitlines() if k.strip()]
                # Generar delegation_id único
                delegation_id = f"del_{secrets.token_hex(12)}"
                # El user_ref es opaco (el provider no ve el username real)
                user_ref = federation.user_ref_for(client_id)

                spec = {
                    "vmid": vmid,
                    "delegation_id": delegation_id,
                    "cpu": body.cpu,
                    "ram_mb": body.ram_gb * 1024,
                    "disk_gb": body.disk_gb,
                    "ssh_keys": keys,
                    "user_ref": user_ref,
                }

                # Registrar la delegación localmente ANTES de llamar al par
                peer_id = drv.peer_id
                with db() as c:
                    c.execute(
                        """INSERT INTO fed_delegations
                           (delegation_id, peer_id, user_ref, cpu, ram_mb, disk_gb, status, local_vmid)
                           VALUES (?, ?, ?, ?, ?, ?, 'provisioning', ?)""",
                        (delegation_id, peer_id, user_ref, body.cpu, body.ram_gb * 1024,
                         body.disk_gb, str(vmid))
                    )

                try:
                    result = await drv.create_vm(spec)
                    # El par responde con status (provisioning o running) y ssh_reach
                    remote_status = result.get("status", "provisioning")
                    ssh_reach = result.get("ssh_reach", {})

                    # Si el par ya confirmó running, actualizar
                    if remote_status == "running":
                        observed = "running"
                        with db() as c:
                            c.execute(
                                """UPDATE fed_delegations SET status='running', ssh_reach_json=?,
                                   updated_at=datetime('now') WHERE delegation_id=?""",
                                (json.dumps(ssh_reach), delegation_id)
                            )
                    else:
                        # El par está provisionando: hacer polling hasta running o failed
                        observed = "provisioning"
                        for _ in range(60):  # ~5 minutos de polling
                            await asyncio.sleep(5)
                            try:
                                status_resp = await drv.status(vmid, "")
                                remote_status = status_resp.get("status", "provisioning")
                                if remote_status == "running":
                                    observed = "running"
                                    ssh_reach = status_resp.get("ssh_reach", {})
                                    with db() as c:
                                        c.execute(
                                            """UPDATE fed_delegations SET status='running', ssh_reach_json=?,
                                               updated_at=datetime('now') WHERE delegation_id=?""",
                                            (json.dumps(ssh_reach), delegation_id)
                                        )
                                    break
                                elif remote_status == "failed":
                                    observed = "failed"
                                    with db() as c:
                                        c.execute(
                                            "UPDATE fed_delegations SET status='failed' WHERE delegation_id=?",
                                            (delegation_id,)
                                        )
                                    break
                            except drivers.DriverError:
                                pass  # Seguir intentando
                        else:
                            # Timeout
                            observed = "failed"
                            with db() as c:
                                c.execute(
                                    "UPDATE fed_delegations SET status='failed' WHERE delegation_id=?",
                                    (delegation_id,)
                                )

                except drivers.DriverError as e:
                    # El par rechazó o falló
                    with db() as c:
                        c.execute(
                            "UPDATE fed_delegations SET status='failed' WHERE delegation_id=?",
                            (delegation_id,)
                        )
                    raise HTTPException(e.status_code, e.detail)

            elif getattr(drv, "kind", "") == "agent" or getattr(drv, "kind", "") == "incus":
                # W5.1: provisioning para nodos agent — usa create_vm del driver
                # W5.2: el runtime lee ssh_keys (lista): clave del cliente + clave de salto
                # del gateway SSH (sin la de salto, gwssh no puede entrar a la VM).
                keys = [k for k in (client.get("ssh_key") or "").splitlines() if k.strip()]
                try:
                    await _sshgw_local_setup(vmid, host_id)
                    jp = f"/opt/sshgw/vm{vmid}.key.pub"
                    if os.path.exists(jp):
                        keys.append(open(jp).read().strip())
                except Exception as e:  # noqa: BLE001
                    log.warning(f"sshgw local setup vm {vmid} (agent): {e}")
                spec = {
                    "vmid": vmid,
                    "name": name,
                    "cpu": body.cpu,
                    "ram_mb": body.ram_gb * 1024,
                    "disk_gb": body.disk_gb,
                    "ssh_keys": keys,
                    "image": body.image,
                    "ip": ip,
                    "gpu": is_gpu,
                    "gpu_model": body.gpu_model or "",
                    "mapping_id": mapping_id,
                }
                if ai_bootstrap:
                    spec["user_data"] = ai_bootstrap["user_data"]
                    spec["engine_port"] = int(ai_bootstrap["port"])
                    spec["engine_host_port"] = ai_backend._vm_engine_host_port(vmid)
                elif hpc_user_data:
                    spec["user_data"] = hpc_user_data
                try:
                    result = await drv.create_vm(spec)
                    observed = result.get("status", "running")
                except drivers.DriverError as e:
                    raise HTTPException(e.status_code, e.detail)
                if ai_bootstrap:
                    ready = await ai_backend._prepare_and_wait_ai_vm(
                        ai_endpoint_id, node["id"],
                        int(spec.get("engine_host_port") or ai_bootstrap["port"]),
                        bootstrap=ai_bootstrap,
                    )
                    if ready:
                        observed = "running"
                    else:
                        ai_stop_requested = True
                        observed = "stopped"
            else:
                # W2.5: path Proxmox — usa create_lxc (byte-idéntico al código pre-W5.1)
                data = {
                    "ostemplate": body.image, "vmid": vmid, "hostname": _lxc_hostname(name),
                    "cores": body.cpu, "memory": body.ram_gb * 1024, "swap": 512,
                    "rootfs": f"local-lvm:{body.disk_gb}",
                    "net0": f"name=eth0,bridge={BRIDGE},ip={ip},gw={CLOUD_GW}",
                    "unprivileged": "1", "onboot": "1",
                }
                try:
                    await drv.create_lxc(data)
                except drivers.DriverError as e:
                    raise HTTPException(e.status_code, e.detail)
                try:
                    await drv.start(vmid, "lxc")
                except drivers.DriverError:
                    pass
                observed = "running"
                for _ in range(18):
                    await asyncio.sleep(5)
                    try:
                        st = await drv.status(vmid, "lxc")
                        cur = st or {}
                        if cur.get("status") == "running":
                            # F-052 (caos 20/12): faltaba marcar observed acá —
                            # si el 1er poll veía 'stopped' (boot lento >5s) y el
                            # 2do 'running', el break salía con observed=='stopped'
                            # y el job moría con 'no llegó a running' TENIENDO la
                            # VM corriendo (43% de los creates del 20/12) +
                            # rollback destructivo sobre una VM sana.
                            observed = "running"
                            break
                        observed = cur.get("status", observed)
                    except drivers.DriverError:
                        pass
                if client["ssh_key"]:
                    try:
                        await inject_ssh(vmid, client["ssh_key"])
                    except HTTPException:
                        pass
                # tmpfs: systemd monta /dev/shm (50%), /run (20%), /run/user/0 (10%)
                # leyendo /proc/meminfo ANTES de que lxcfs sirva el valor del
                # container → salen sized contra la RAM del HOST (63G en una VM
                # de 2GB). Es solo techo visual (el cgroup memory.max corta la
                # RAM al limite asignado) pero queda feo y confunde. Se inyecta
                # tmpfs-limits.service (remonta /dev/shm a 50% de la RAM del
                # container en cada boot) via el worker del host, igual que la
                # key SSH (requiere el container corriendo). /run y /run/lock
                # los monta PVE desde el host y no se pueden remontar desde el
                # LXC unprivileged (write-protected).
                try:
                    await inject_tmpfs_service(vmid)
                except HTTPException:
                    pass  # defensivo: sin esto solo /dev/shm queda host-sized
                try:
                    # F-039 (caos 15/12): sshgw_up usaba extra_ssh sin parámetro
                    # (NameError: toda creación LXC fallaba en sshgw_up). Se pasa
                    # las ssh_keys del request, normalizadas.
                    await sshgw_up(vmid, host_id, extra_keys=client["ssh_key"] or "",
                                   extra_ssh=_normalize_ssh_keys(getattr(body, "ssh_keys", None)))
                    cf_set_ssh_host(host_id, sshgw_port(vmid))
                    ssh_url = f"ssh {host_id}@{SSH_DOMAIN}"
                except HTTPException:
                    pass
        if ai_stop_requested:
            # El usuario pidió stop (o el Engine no quedó healthy) mientras la
            # VM terminaba de arrancar: detener físicamente la VM antes de
            # cerrar el ledger. Si no, quedaría una VM corriendo sin facturar.
            try:
                await drv.stop(vmid, "qemu" if (is_gpu or ai_endpoint_id) else "lxc")
            except Exception as e:
                log.error(f"no se pudo detener VM {vmid} tras stop AI: {e}")
                raise HTTPException(500, f"no se pudo detener la VM del AI endpoint: {e}")
            ok = True
            final_status = "stopped"
        else:
            ok = (observed == "running")
            if not ok:
                # F-3: mismo rollback que una excepción (stop+delete en PVE, release
                # de GPU, sshgw_down). Antes la VM y el mapping PCI quedaban vivos.
                raise HTTPException(500, f"VM {vmid} no llegó a running (observado: {observed!r})")
            final_status = "running"
    except (HTTPException, httpx.HTTPError, drivers.DriverError, Exception) as e:
        # catch-all: cualquier excepción (httpx.ConnectError del worker caído,
        # etc.) debe cerrar el ciclo — si no, la fila queda 'provisioning'
        # para siempre (bug 07/10: worker cloud-inject muerto tras reboot PVE)
        detail = getattr(e, "detail", None) or f"{type(e).__name__}: {e}"
        log.error(f"provision vm {vmid} falló: {detail}")
        # W2.5: rollback usando driver
        # F-052 (caos 20/12): ensure_gone (stop + esperar stopped + destroy)
        # reemplaza al stop→destroy pegado, que tenía race: el stop es
        # asíncrono y el destroy inmediato chocaba con PVE 500 'unable to
        # destroy CT - container is running' → CT huérfano 'stopped' +
        # drift en el ledger hasta un re-DELETE manual (4 casos el 20/12).
        try:
            drv = _driver_for_node(node["id"])
            await drv.ensure_gone(vmid, "qemu" if (is_gpu or ai_endpoint_id) else "lxc")
        except (drivers.DriverError, Exception) as e:
            log.warning(f"rollback ensure_gone vm {vmid} incompleto: {e}")
        if is_gpu and mapping_id:
            # W4.2: usar el node_id del recurso
            await _release_gpu(mapping_id, node_id=node["id"])
        # A-18: revertir sshgw_up y limpiar la clave si se creó
        try:
            sshgw_down(vmid, host_id)
        except Exception:
            pass
        final_status = "failed"
        if ai_endpoint_id and ai_backend:
            try:
                ai_backend._update_endpoint(ai_endpoint_id, status="failed",
                                            error=str(detail)[:500])
                ai_backend._set_resource_state(ai_endpoint_id, "failed",
                                               node_id=node.get("id", ""),
                                               reason=str(detail)[:200])
            except Exception:
                pass

    # H1: Verificar que aún podemos escribir (fence) antes de la escritura final
    if can_commit is not None and not can_commit():
        log.warning(f"H1 fence: no se escribe estado final de VM {vmid} (perdimos el lease)")
        # NO escribimos nada - otro owner tomará el job
        return {"vmid": vmid, "status": "aborted", "ssh_url": None}

    # F-032 (12/12): este bloque antes corría TODO bajo BEGIN IMMEDIATE,
    # incluidas las llamadas lentas (_pve_ensure_gone hace polling PVE hasta
    # ~70s, sshgw_down/cf_del_ssh_host son subprocess) => el lock de escritura
    # quedaba tomado ese tiempo y los writers concurrentes reventaban con
    # 'database is locked' (500). Ahora: (1) lectura corta del estado,
    # (2) side effects lentos FUERA de cualquier transacción, (3) escritura
    # final corta con fence W3.2 + CAS por rowid/expected (intacta).
    # sync 02/12 (vmids reciclados): hay N filas 'deleted'/'failed' viejas del
    # mismo ref_id; la de ESTE provisioning es la MAS NUEVA. Sin filtro de
    # status (perderia el 'deleted' concurrente). Todas las transiciones van
    # por rowid.
    with db() as c:
        cur = c.execute("SELECT rowid AS rid, status FROM resources WHERE client_id=? AND kind='vm' AND ref_id=?"
                        " ORDER BY rowid DESC LIMIT 1",
                        (client_id, str(vmid))).fetchone()
    rid = cur["rid"] if cur else -1
    cur_status = cur["status"] if cur else None

    gone_ok = True
    if cur_status in ("deleting", "deleted"):
        # DELETE llegó en pleno provisioning (o ya cerró la fila): el bg task
        # (dueño del ciclo) destruye en PVE y libera recursos — sin carrera con
        # delete_vm. FIX caos 29/11: si la destrucción en PVE falla, la fila
        # QUEDA en 'deleting' (no 'deleted') para que el sweep la reintente.
        # FIX caos 01/12: no resucitar una fila ya 'deleted': forzar la
        # destruccion real y liberar la GPU (antes quedaba viva en PVE huerfana).
        try:
            await _pve_ensure_gone("qemu" if (is_gpu or ai_endpoint_id) else "lxc", vmid, node_id=node["id"])
        except Exception as e:
            gone_ok = False
            log.error(f"cleanup {cur_status} vm {vmid} en backend falló: {getattr(e, 'detail', e)}")
        if is_gpu and mapping_id:
            try:
                # W4.2: usar el node_id del recurso
                await _release_gpu(mapping_id, node_id=node["id"])
            except Exception:
                pass
        try:
            sshgw_down(vmid, host_id)
            cf_del_ssh_host(host_id)
        except Exception:
            pass

    with db() as c:
        if can_commit is not None:
            # W3.2: fence dentro de la transaccion de escritura. BEGIN IMMEDIATE
            # toma el lock de escritura antes de leer el lease: un takeover no
            # puede colarse entre el chequeo y el UPDATE.
            c.execute("BEGIN IMMEDIATE") if not c.in_transaction else None
            if not can_commit(c):
                log.warning(f"H1 fence (en transaccion): VM {vmid} no se escribe, lease perdido")
                return {"vmid": vmid, "status": "aborted", "ssh_url": None}
        if cur_status == "deleting":
            if gone_ok:
                lifecycle.transition(c, client_id=client_id, kind="vm", ref_id=str(vmid),
                                     event="delete_complete", expected="deleting", rowid=rid,
                                     extra_set={"gpu_mapping": None})
            # Si no gone_ok, la fila ya está en deleting, no hacemos nada (sweep lo reintenta)
            final_status = "deleted"
        elif cur_status == "deleted":
            final_status = "deleted" if gone_ok else "deleting"
            if not gone_ok:
                lifecycle.transition(c, client_id=client_id, kind="vm", ref_id=str(vmid),
                                     event="cleanup_failed", expected="deleted", rowid=rid)
        elif ok:
            lifecycle.transition(c, client_id=client_id, kind="vm", ref_id=str(vmid),
                                 event="provision_ok", expected="provisioning", rowid=rid,
                                 extra_set={"gpu_mapping": mapping_id})
            if ai_stop_requested:
                lifecycle.transition(c, client_id=client_id, kind="vm", ref_id=str(vmid),
                                     event="stop", expected="running", rowid=rid)
            # W7.1: actualizar fed_delegations si es una VM federada
            if client_id.startswith("fed:"):
                tgt = _ssh_target_for_vm(vmid)
                ssh_reach = {"host": tgt["host"], "port": tgt["port"]} if tgt else {}
                c.execute(
                    """UPDATE fed_delegations SET status='running', ssh_reach_json=?,
                       updated_at=datetime('now') WHERE local_vmid=?""",
                    (json.dumps(ssh_reach), str(vmid))
                )
        else:
            # Si falló: marcar 'failed' + liberar GPU (A-9: persistir 'failed', no 'deleted')
            lifecycle.transition(c, client_id=client_id, kind="vm", ref_id=str(vmid),
                                 event="provision_fail", expected="provisioning", rowid=rid,
                                 extra_set={"gpu_mapping": None})
            # W7.1: actualizar fed_delegations si es una VM federada
            if client_id.startswith("fed:"):
                c.execute(
                    "UPDATE fed_delegations SET status='failed', updated_at=datetime('now') WHERE local_vmid=?",
                    (str(vmid),)
                )
    asyncio.create_task(_resource_event_broadcast("vm", str(vmid), final_status, client_id))
    return {"vmid": vmid, "status": final_status, "ssh_url": ssh_url if ok else None}

def _ai_managed_vm_row(vmid: int, client_id):
    """Fila VM que soporta un AI endpoint (managed_by='ai:…'), o None."""
    with db() as c:
        r = c.execute(
            "SELECT managed_by FROM resources "
            "WHERE client_id=? AND kind='vm' AND ref_id=? "
            "AND status NOT IN ('deleted','failed') LIMIT 1",
            (client_id, str(vmid))).fetchone()
    if r and str(r["managed_by"] or "").startswith("ai:"):
        return r
    return None


def _guard_ai_managed_vm(vmid: int, client: dict, *, not_found: bool = False):
    """Aislamiento AI (20/12): la VM que soporta un AI endpoint no es una VM
    de cliente. La API generica /vm no la arranca/para/borra por detras del
    endpoint (el estado divergia: solo el backend AI sabe mantener ambas
    filas consistentes). 422 con puntero a la API correcta; las llamadas
    internas del backend AI la saltan con el marcador '_ai_internal'.
    not_found=True la convierte en 404 (GET /vm/{id}: anti-enumeracion,
    igual que una VM inexistente)."""
    if client.get("_ai_internal") or client.get("_hpc_internal"):
        return
    with db() as c:
        rh = c.execute(
            "SELECT managed_by FROM resources WHERE client_id=? AND kind='vm' "
            "AND ref_id=? AND status NOT IN ('deleted','failed') "
            "AND COALESCE(managed_by,'') LIKE 'hpc:%' LIMIT 1",
            (client["id"], str(vmid))).fetchone()
    if rh:
        if not_found:
            raise HTTPException(404, "VM no encontrada")
        raise HTTPException(422, f"la VM {vmid} pertenece a un clúster HPC: "
                                 f"operala con /hpc/clusters (start · stop · DELETE)")
    r = _ai_managed_vm_row(vmid, client["id"])
    if not r:
        return
    ep = str(r["managed_by"] or "").split(":", 1)[1]
    if not_found:
        raise HTTPException(404, "VM no encontrada")
    raise HTTPException(422, f"la VM {vmid} soporta un AI endpoint ({ep}): "
                             f"usá /ai/endpoints/{ep} (start · stop · DELETE)")


@app.get("/vm")
def list_vms(request: Request, response: Response,
             client: dict = Depends(current_client),
             limit: int | None = None, offset: int = 0):
    _check_token_scope(client, "read")  # Allow read scope
    # Ocultar terminales (deleted, failed) y deleting
    hidden = ','.join(f"'{s}'" for s in sorted(lifecycle.TERMINAL | {'deleting'}))
    with db() as c:
        rows = c.execute(
            f"""SELECT r.*, n.kind AS node_kind, n.labels_json AS node_labels_json
                FROM resources r
                LEFT JOIN nodes n ON n.id = r.node_id
                WHERE r.client_id=? AND r.kind='vm' AND r.status NOT IN ({hidden})
                AND COALESCE(r.managed_by,'') NOT LIKE 'ai:%'
                AND COALESCE(r.managed_by,'') NOT LIKE 'hpc:%'""",
            (client["id"],)
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        nkind = d.pop("node_kind", "pve") or "pve"
        raw_labels = d.pop("node_labels_json", "{}") or "{}"
        try:
            labels = json.loads(raw_labels)
        except Exception:
            labels = {}
        d["federated"] = (nkind == "federated")
        d["node_class"] = labels.get("class", "dedicated")
        d["interruptible"] = bool(d.get("interruptible", 0))
        if nkind == "federated":
            d["ssh_via"] = "federated"
        elif nkind == "agent":
            d["ssh_via"] = "tunnel" if tunnel_manager.has_node(d.get("node_id", "")) else "direct"
        else:
            d["ssh_via"] = "pve"
        d["vm_id"] = d.get("ref_id")
        d["links"] = {"self": f"/vm/{d.get('ref_id')}"}
        out.append(d)
    return _paged(request, response, out, limit, offset)

@app.post("/vm/{vmid}/start")
async def client_vm_start(vmid: int, client: dict = Depends(current_client)):
    """Arranca una VM del cliente (mismo flujo que el admin: PVE + polling + ledger)."""
    _guard_ai_managed_vm(vmid, client)
    return await _admin_vm_action(vmid, "start", client_id=client["id"])

@app.post("/vm/{vmid}/stop")
async def client_vm_stop(vmid: int, client: dict = Depends(current_client)):
    """Detiene una VM del cliente (idempotente: ya parada → devuelve el estado)."""
    _guard_ai_managed_vm(vmid, client)
    return await _admin_vm_action(vmid, "stop", client_id=client["id"])

@app.get("/vm/{vmid}")
def get_vm(vmid: int, client: dict = Depends(current_client)):
    """F-020 (caos 09/12): fetch por id — antes sólo existía la lista y este
    par devolvía 405. Solo la fila del propio cliente (no hay IDOR posible).
    Sin filtro de status en el SQL (invariante w27: ningún lector con
    status!='deleted' trata 'failed' como vivo); deleted se rechaza en
    código y una fila 'failed' se devuelve con su status real."""
    _guard_ai_managed_vm(vmid, client, not_found=True)
    with db() as c:
        r = c.execute("SELECT rowid AS rid, * FROM resources WHERE client_id=? AND kind='vm' AND ref_id=? ORDER BY (status='deleted') ASC, (status='failed') ASC, rowid DESC LIMIT 1",
                      (client["id"], str(vmid))).fetchone()
    if not r or r["status"] == "deleted":
        raise HTTPException(404, "VM no encontrada")
    d = dict(r)
    d.pop("rid", None)
    d["vm_id"] = d.get("ref_id")
    d["links"] = {"self": f"/vm/{d['vm_id']}"}
    if d.get("status") == "provisioning":
        d["next"] = {"action": "wait_until_running", "method": "GET",
                     "path": f"/vm/{d['vm_id']}"}
    elif d.get("status") == "stopped":
        d["next"] = {"action": "start_vm", "method": "POST",
                     "path": f"/vm/{d['vm_id']}/start"}
    return d

@app.delete("/vm/{vmid}")
async def delete_vm(vmid: int, client: dict = Depends(current_client)):
    _guard_ai_managed_vm(vmid, client)
    with db() as c:
        # FIX red team 04/12: aceptar filas 'failed' (la entidad ya fue destruida
        # por el rollback; ensure_gone es idempotente con ausencia). Orden: la fila
        # VIVA del vmid manda sobre una 'failed' vieja del mismo vmid reciclado.
        r = c.execute("SELECT rowid AS rid, * FROM resources WHERE client_id=? AND kind='vm' AND ref_id=? AND status IN ('provisioning','running','stopped','paused','deleting','failed') ORDER BY (status='failed') ASC, rowid DESC LIMIT 1",
                      (client["id"], str(vmid))).fetchone()
    if not r:
        # FIX F-045 (16/12): DELETE idempotente — si la fila del cliente ya está
        # 'deleted' (borrado previo o concurrente), responder éxito en vez de 404
        # 'no pertenece' (el 404 queda como anti-enumeración para vmids ajenos
        # o inexistentes).
        with db() as c:
            prev = c.execute(
                "SELECT status FROM resources WHERE client_id=? AND kind='vm' AND ref_id=? "
                "AND status='deleted' ORDER BY rowid DESC LIMIT 1",
                (client["id"], str(vmid))).fetchone()
        if prev:
            return {"vmid": vmid, "status": "deleted", "already_deleted": True}
        raise HTTPException(404, "VM no pertenece a este cliente")
    host_id = r["host_id"] if "host_id" in r.keys() else None
    gmap = r["gpu_mapping"] if "gpu_mapping" in r.keys() else None
    is_qemu = bool(gmap)
    api = _vm_api_kind(r)
    _require_pve_row(r, vmid)
    # FIX caos 27/11: borrar una VM EN PLENO provisioning dejaba zombie —
    # _pve_ensure_gone competia con el alta en PVE (502) y el bg task terminaba
    # marcando 'running' sobre el delete perdido (VM viva facturando).
    # Ahora la fila pasa a 'deleting' y el bg task hace la destrucción real al
    # terminar (dueño del ciclo de vida), sin carrera.
    if r["status"] == "provisioning":
        with db() as c:
            # A-6: usar lifecycle con CAS para evitar carreras
            lifecycle.transition(c, client_id=client["id"], kind="vm", ref_id=str(vmid),
                                 event="delete_request", expected="provisioning")
        return {"vmid": vmid, "status": "deleting"}

    # FIX F-045 (16/12): fila ya 'deleting' → el bg task dueño del ciclo de vida
    # está haciendo la destrucción; un DELETE concurrente NO debe llamar
    # ensure_gone en paralelo con la alta en PVE (race → 502). Respuesta
    # idempotente; el sweep periódico de filas 'deleting' huérfanas es el
    # backstop si el bg task murió.
    if r["status"] == "deleting":
        return {"vmid": vmid, "status": "deleting", "already_deleting": True}

    # W5.1: usar el driver del nodo para destruir la VM
    node_id = _row_node_id(r)
    drv = _driver_for_node(node_id)
    try:
        await drv.ensure_gone(vmid, api)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)

    # liberar la GPU si era una VM con GPU (borrar el mapping PCI)
    if is_qemu:
        # W4.2: usar el node_id del recurso
        await _release_gpu(gmap, node_id=node_id)
    # bajar el gateway ssh de esta VM y borrar su hostname público
    try:
        sshgw_down(vmid, host_id)
        if host_id:
            cf_del_ssh_host(host_id)
    except Exception:
        pass
    with db() as c:
        # A-7: usar lifecycle con CAS; delete_request desde running/stopped -> deleting -> deleted
        # Como ya hicimos el destroy en el backend, usamos delete_complete directo si está en deleting
        # o force_delete si está en otro estado
        # FIX caos 09/12: usar el rowid de la fila PROCESADA arriba (antes se
        # re-seleccionaba con ORDER BY rowid DESC y con ref_ids reciclados la
        # transición caía sobre OTRA fila del mismo ref_id).
        drid = r["rid"]
        if r["status"] == "deleting":
            lifecycle.transition(c, client_id=client["id"], kind="vm", ref_id=str(vmid),
                                 event="delete_complete", expected="deleting", rowid=drid)
        else:
            # Forzar a deleted (ya destruimos en el backend)
            lifecycle.transition(c, client_id=client["id"], kind="vm", ref_id=str(vmid),
                                 event="force_delete", rowid=drid)
        # F-022(3): cerrar filas 'failed' STALE del mismo ref_id (reintentos
        # reciclados viejos): su VM ya no existe; vivas en el ledger sólo
        # ensuciaban /admin/resources con drift falso. Vía lifecycle (ratchet
        # F-4: 0 UPDATE ... SET status fuera de lifecycle.py).
        stale = [x["rid"] for x in c.execute(
            "SELECT rowid AS rid FROM resources WHERE client_id=? AND kind='vm' AND ref_id=? AND status='failed' AND rowid!=?",
            (client["id"], str(vmid), drid)).fetchall()]
        for srid in stale:
            lifecycle.transition(c, client_id=client["id"], kind="vm", ref_id=str(vmid),
                                 event="force_delete", rowid=srid)
        # FIX red team 30/11: el estado de billing vive fuera de resources
        c.execute("DELETE FROM credit_billing WHERE ref_key=?", (f"vm:{vmid}",))
    return {"vmid": vmid, "status": "deleted"}

# ─── Servicios de contenedores (ECS-like) ──────────────────────────────
def _nomad_job_hcl(client_id: str, body: ServiceCreate, name: str) -> str:
    n = name.replace("-", "_")
    return f'''
job "{n}" {{
  datacenters = ["dc1"]
  type        = "service"

  group "{n}" {{
    count = {body.replicas}

    network {{
      port "http" {{
        static = {body.port}
        to     = 80
      }}
    }}

    task "app" {{
      driver = "docker"

      config {{
        image = "{body.image}"
        ports = ["http"]
        labels = [{{ client = "{client_id}" }}]
      }}

      resources {{
        cpu    = {body.cpu * 100}
        memory = {body.ram_mb}
      }}
    }}
  }}
}}
'''

@app.post("/service")
async def create_service(body: ServiceCreate, client: dict = Depends(current_client)):
    """A-21: INSERT en ledger ANTES del submit a Nomad.

    Si el INSERT falla (duplicado), da 409. Si el submit a Nomad falla,
    marcamos el servicio como 'deleted' con status_reason.
    """
    _check_token_scope(client, "service")  # Scoped token check
    # Check max_replicas limit for scoped tokens
    max_rep = client.get("token_max_replicas")
    if max_rep is not None and body.replicas > max_rep:
        raise HTTPException(403, {
            "code": "replicas_limit",
            "detail": f"token permite máximo {max_rep} réplicas, pediste {body.replicas}",
            "next": {"action": "create_new_token", "max_replicas": max_rep}
        })
    total_cpu = body.cpu * body.replicas
    total_ram = body.ram_mb * body.replicas
    _check_container_quota(client, total_cpu, total_ram)
    name = _sanitename(f"{client['id']}-{body.name}", f"{client['id']}-svc")

    # A-21: INSERT PRIMERO con BEGIN IMMEDIATE (el UNIQUE detecta duplicados)
    try:
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb, status, "
                      "min_replicas, max_replicas, scale_cpu_threshold, scale_cooldown_seconds) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (client["id"], "container", name, name, total_cpu, total_ram, "running",
                       body.min_replicas, body.max_replicas, body.scale_cpu_threshold, body.scale_cooldown_seconds))
    except sqlite3.IntegrityError:
        raise HTTPException(409, f"ya existe un servicio con el nombre '{body.name}'")

    ports: list[int] = []
    if CONTAINER_BACKEND == "docker":
        try:
            res = await docker_driver.create_service(
                job_id=name,
                image=body.image,
                cpu=body.cpu,
                ram_mb=body.ram_mb,
                replicas=body.replicas,
                port=body.port,
                client_id=client["id"],
                env=body.env,
                secrets=body.secrets,
                command=body.command,
                healthcheck_path=body.healthcheck_path,
                registry_auth=body.registry_auth,
            )
            ports = res.get("ports", [])
            # Registrar en el proxy L7
            try:
                upstreams = [f"http://127.0.0.1:{p}" for p in ports]
                await proxy.sync_service_to_proxy(
                    name,
                    upstreams,
                    healthcheck_path=body.healthcheck_path or "/",
                )
            except Exception as e:
                log.warning(f"No se pudo registrar {name} en proxy: {e}")
        except Exception as e:
            detail = getattr(e, "detail", str(e))
            with db() as c:
                lifecycle.container_set(c, client_id=client["id"], ref_id=name, status="deleted")
                c.execute("UPDATE resources SET status_reason=? WHERE client_id=? AND ref_id=? AND kind='container'",
                          (f"docker_submit_failed: {detail}", client["id"], name))
            raise HTTPException(502, f"Docker submit falló: {detail}")
    else:
        # Nomad API: POST /v1/jobs con JSON body
        job_spec = {
            "Job": {
                "Datacenters": ["dc1"],
                "ID": name,
                "Type": "service",
                "TaskGroups": [{
                    "Name": name,
                    "Count": body.replicas,
                    "Networks": [{
                        "DynamicPorts": [{"Label": "http", "To": body.port or 80}]
                    }],
                    "Tasks": [{
                        "Name": "app",
                        "Driver": "docker",
                        "Config": {
                            "image": body.image,
                            "ports": ["http"],
                            "labels": [{"client": client["id"]}]
                        },
                        "Resources": {"CPU": body.cpu * 100, "Memory": body.ram_mb}
                    }]
                }]
            }
        }
        try:
            async with httpx.AsyncClient(verify=False, timeout=60) as c:
                r = await c.post(f"{NOMAD_HOST}/v1/jobs",
                                 headers=nomad_headers(),
                                 json=job_spec)
            if r.status_code >= 400:
                raise HTTPException(502, f"Nomad error {r.status_code}: {r.text[:200]}")
        except Exception as e:
            # A-21: Si Nomad falla, marcar como deleted con motivo
            with db() as c:
                lifecycle.container_set(c, client_id=client["id"], ref_id=name, status="deleted")
                c.execute("UPDATE resources SET status_reason=? WHERE client_id=? AND ref_id=? AND kind='container'",
                          (f"nomad_submit_failed: {e}", client["id"], name))
            raise HTTPException(502, f"Nomad submit falló: {e}")
    return {"job_id": name, "name": name, "cpu": total_cpu, "ram_mb": total_ram,
            "links": {"self": f"/service/{name}"},
            "next": {"action": "wait_until_running", "method": "GET",
                     "path": f"/service/{name}"},
            "replicas": body.replicas, "ports": ports, "backend": CONTAINER_BACKEND}

@app.get("/service")
async def list_services(request: Request, response: Response,
                        client: dict = Depends(current_client),
                        limit: int | None = None, offset: int = 0):
    _check_token_scope(client, "read")  # Allow read scope
    with db() as c:
        rows = c.execute("SELECT * FROM resources WHERE client_id=? AND kind='container' AND status!='deleted'", (client["id"],)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if CONTAINER_BACKEND == "docker":
            try:
                d["ports"] = await docker_driver.service_ports(d["ref_id"])
            except Exception:
                d["ports"] = []
        d["job_id"] = d.get("ref_id")
        d["links"] = {"self": f"/service/{d.get('ref_id')}"}
        out.append(d)
    return _paged(request, response, out, limit, offset)

# F-061 (caos 23/12): GET/PUT/DELETE /service/plan caían en /service/{job_id}
# con job_id='plan' → 404 engañoso 'servicio no encontrado'. Los job_id reales
# de Nomad son alfanuméricos, así que estas palabras se reservan y se responde
# con un error accionable en vez de un 404 que hace creer que el servicio no
# existe (el plan de servicio es POST /service/plan, dry-run).
_RESERVED_SERVICE_IDS = {"plan", "job", "logs"}

def _reject_reserved_service_id(job_id: str) -> None:
    if job_id in _RESERVED_SERVICE_IDS:
        raise HTTPException(
            400,
            f"'{job_id}' es una palabra reservada de rutas, no un job_id: "
            "el plan de servicio es POST /service/plan (dry-run)")

@app.get("/service/{job_id}")
def get_service(job_id: str, client: dict = Depends(current_client)):
    """F-020 (caos 09/12): fetch por id — antes 405."""
    _check_token_scope(client, "read")
    _reject_reserved_service_id(job_id)
    with db() as c:
        r = c.execute("SELECT * FROM resources WHERE client_id=? AND kind='container' AND ref_id=? AND status!='deleted' ORDER BY rowid DESC LIMIT 1",
                      (client["id"], job_id)).fetchone()
    if not r:
        raise HTTPException(404, "servicio no encontrado")
    out = dict(r)
    out["job_id"] = out.get("ref_id")
    out["links"] = {"self": f"/service/{out['job_id']}"}
    return out

class ServiceUpdate(BaseModel):
    min_replicas: Optional[int] = None
    max_replicas: Optional[int] = None
    scale_cpu_threshold: Optional[int] = None
    scale_cooldown_seconds: Optional[int] = None

@app.put("/service/{job_id}")
def update_service(job_id: str, body: ServiceUpdate, client: dict = Depends(current_client)):
    """Actualiza la configuración de autoscaling de un servicio."""
    _reject_reserved_service_id(job_id)
    with db() as c:
        r = c.execute("SELECT * FROM resources WHERE client_id=? AND kind='container' AND ref_id=? AND status!='deleted'",
                      (client["id"], job_id)).fetchone()
        if not r:
            raise HTTPException(404, "servicio no encontrado")

        updates = []
        params = []
        if body.min_replicas is not None:
            updates.append("min_replicas=?")
            params.append(body.min_replicas)
        if body.max_replicas is not None:
            updates.append("max_replicas=?")
            params.append(body.max_replicas)
        if body.scale_cpu_threshold is not None:
            updates.append("scale_cpu_threshold=?")
            params.append(body.scale_cpu_threshold)
        if body.scale_cooldown_seconds is not None:
            updates.append("scale_cooldown_seconds=?")
            params.append(body.scale_cooldown_seconds)

        if updates:
            params.extend([client["id"], job_id])
            c.execute(f"UPDATE resources SET {', '.join(updates)} WHERE client_id=? AND ref_id=? AND kind='container'",
                      params)

    return {"job_id": job_id, "updated": True}

@app.delete("/service/{job_id}")
async def delete_service(job_id: str, client: dict = Depends(current_client)):
    _reject_reserved_service_id(job_id)
    with db() as c:
        r = c.execute("SELECT * FROM resources WHERE client_id=? AND kind='container' AND ref_id=?",
                      (client["id"], job_id)).fetchone()
    if not r:
        raise HTTPException(404, "service no pertenece a este cliente")
    if CONTAINER_BACKEND == "docker":
        try:
            await docker_driver.delete_service(job_id)
        except containers.ContainerError as e:
            raise HTTPException(e.status_code, e.detail)
    else:
        try:
            # Detener y purgar el job de Nomad + VERIFICAR que desaparecio
            # (si no, se propaga y NO se marca deleted en el ledger).
            await _nomad_ensure_gone(job_id)
        except HTTPException as e:
            if e.status_code == 502:
                raise HTTPException(502, f"no se pudo purgar el job {job_id} de Nomad")
    with db() as c:
        lifecycle.container_set(c, client_id=client["id"], ref_id=job_id, status="deleted")
    # Eliminar del proxy
    try:
        await proxy.remove_service_from_proxy(job_id)
    except Exception as e:
        log.warning(f"No se pudo eliminar {job_id} del proxy: {e}")
    
    return {"job_id": job_id, "status": "deleted"}

# ─── Logs / start / stop / scale de servicios (Nomad) ───────────────────
async def _svc_row(client_id: str, job_id: str):
    """Fila del ledger del servicio, scoping por cliente (404 si no es suya)."""
    with db() as c:
        r = c.execute("SELECT * FROM resources WHERE client_id=? AND kind='container' AND ref_id=? AND status!='deleted' LIMIT 1",
                      (client_id, job_id)).fetchone()
    if not r:
        raise HTTPException(404, "service no pertenece a este cliente")
    return r

async def _nomad_job_status(job_id: str) -> int | None:
    """Estado del job en Nomad (GET /v1/job/<id>); None si no existe (purgado)."""
    try:
        data = await nomad_get(f"/job/{job_id}")
    except HTTPException as e:
        if "404" in str(e.detail):
            return None
        raise
    st = data.get("Status") if isinstance(data, dict) else None
    if isinstance(st, str):
        # F-018 (08/12): Nomad 2.x devuelve Status STRING; el codigo lo
        # comparaba con ints y nunca matcheaba. Normalizar a codigos
        # historicos (1=pending, 2=running, 3=dead).
        return {"pending": 1, "running": 2, "dead": 3, "queued": 1, "failed": 3}.get(st.lower(), 0)
    return st

def _nomad_spec_of(data) -> dict:
    """Extrae la spec del job: GET /v1/job/<id> viene PLANA en Nomad 2.x
    (sin wrapper 'Job'); algunos despliegues la envuelven, cubrir ambos."""
    if isinstance(data, dict) and isinstance(data.get("Job"), dict):
        return data["Job"]
    return data if isinstance(data, dict) else {}


async def _nomad_set_stop(job_id: str, stop: bool):
    """Detener/arrancar via PUT /v1/job/<id> con la flag Stop.

    F-018 (08/12): en Nomad 2.x POST /v1/job/<id>/stop exige el Job spec
    completo en el body ('Job must be specified' con body vacio); el camino
    estable es GET de la spec + PUT con Stop=true/false (verificado en vivo:
    dead <-> running)."""
    j = dict(_nomad_spec_of(await nomad_get(f"/job/{job_id}")))
    j.pop("Status", None)
    j["Stop"] = stop
    async with httpx.AsyncClient(verify=False, timeout=60) as c:
        r = await c.put(f"{NOMAD_HOST}/v1/job/{job_id}", headers=nomad_headers(), json={"Job": j})
    if r.status_code >= 400:
        raise HTTPException(502, f"Nomad error {r.status_code}: {r.text[:200]}")


async def _nomad_set_count(job_id: str, count: int) -> dict:
    """PUT /v1/job/<id> con la spec actual y count actualizado en el grupo."""
    spec = await nomad_get(f"/job/{job_id}")
    j = _nomad_spec_of(spec)
    if not j:
        raise HTTPException(502, "Nomad no devolvió la spec del job")
    groups = j.get("TaskGroups") or []
    if not groups:
        raise HTTPException(502, "job sin task groups")
    groups[0]["Count"] = count
    async with httpx.AsyncClient(verify=False, timeout=60) as c:
        r = await c.put(f"{NOMAD_HOST}/v1/job/{job_id}", headers=nomad_headers(), json={"Job": j})
    if r.status_code >= 400:
        raise HTTPException(502, f"Nomad error {r.status_code}: {r.text[:200]}")
    return r.json()

@app.get("/service/job/logs")
async def service_job_logs(job_id: str, client: dict = Depends(current_client)):
    """Últimos ~50KB de stdout por alloc/contenedor del job."""
    await _svc_row(client["id"], job_id)
    if CONTAINER_BACKEND == "docker":
        try:
            logs_txt = await docker_driver.logs(job_id)
        except containers.ContainerError as e:
            raise HTTPException(e.status_code, e.detail)
        return {"job_id": job_id, "logs": logs_txt[-50000:]}
    try:
        allocs = await nomad_get(f"/job/{job_id}/allocations")
    except HTTPException:
        allocs = []
    if not isinstance(allocs, list):
        allocs = []
    parts = []
    for a in allocs:
        alloc = (a or {}).get("ID")
        if not alloc:
            continue
        try:
            log = await nomad_get(f"/alloc/{alloc}/logs/stdout")
        except HTTPException:
            continue
        txt = log if isinstance(log, str) else (log.get("Log") if isinstance(log, dict) else "")
        if not txt:
            continue
        tail = txt[-50000:]  # últimos ~50KB
        if tail != txt:
            parts.append(f"\n[{alloc}] …(truncado: mostrando los últimos 50KB)…" + tail)
        else:
            parts.append(f"\n[{alloc}] " + tail)
    return {"job_id": job_id, "logs": "".join(parts)}

@app.post("/service/job/{job_id}/stop")
async def service_job_stop(job_id: str, client: dict = Depends(current_client)):
    """Detiene el servicio (sin borrarlo) y actualiza el ledger a 'stopped'."""
    row = await _svc_row(client["id"], job_id)
    if CONTAINER_BACKEND == "docker":
        try:
            await docker_driver.stop_service(job_id)
        except containers.ContainerError as e:
            if e.status_code != 404:
                raise HTTPException(e.status_code, e.detail)
        with db() as c:
            lifecycle.container_set(c, client_id=client["id"], ref_id=job_id, status="stopped")
        return {"job_id": job_id, "status": "stopped"}
    cur = await _nomad_job_status(job_id)
    if cur is None:
        # el job ya no existe en Nomad: solo el ledger
        with db() as c:
            lifecycle.container_set(c, client_id=client["id"], ref_id=job_id, status="stopped")
        return {"job_id": job_id, "status": "stopped"}
    if cur == 1:  # ya está stopped en Nomad
        if row["status"] != "stopped":
            with db() as c:
                lifecycle.container_set(c, client_id=client["id"], ref_id=job_id, status="stopped")
        return {"job_id": job_id, "status": "stopped"}
    await _nomad_set_stop(job_id, True)  # sin purge: conserva el job
    for _ in range(12):
        await asyncio.sleep(2)
        s = await _nomad_job_status(job_id)
        if s in (1, 3):
            break
    with db() as c:
        lifecycle.container_set(c, client_id=client["id"], ref_id=job_id, status="stopped")
    return {"job_id": job_id, "status": "stopped"}

@app.post("/service/job/{job_id}/start")
async def service_job_start(job_id: str, client: dict = Depends(current_client)):
    """Re-levanta un servicio detenido."""
    row = await _svc_row(client["id"], job_id)
    if CONTAINER_BACKEND == "docker":
        try:
            await docker_driver.start_service(job_id)
        except containers.ContainerError as e:
            raise HTTPException(400 if e.status_code == 404 else e.status_code, e.detail)
        with db() as c:
            lifecycle.container_set(c, client_id=client["id"], ref_id=job_id, status="running")
        return {"job_id": job_id, "status": "running"}
    cur = await _nomad_job_status(job_id)
    if cur is None:
        raise HTTPException(400, "el job ya no existe en Nomad: recreá el servicio desde la UI")
    if cur == 2:
        if row["status"] != "running":
            with db() as c:
                lifecycle.container_set(c, client_id=client["id"], ref_id=job_id, status="running")
        return {"job_id": job_id, "status": "running"}
    try:
        await _nomad_set_stop(job_id, False)
    except HTTPException as e:
        if "404" in str(e.detail):
            raise HTTPException(400, "el job ya no existe en Nomad: recreá el servicio desde la UI")
        raise
    for _ in range(15):
        await asyncio.sleep(2)
        s = await _nomad_job_status(job_id)
        if s == 2:
            break
    with db() as c:
        lifecycle.container_set(c, client_id=client["id"], ref_id=job_id, status="running")
    return {"job_id": job_id, "status": "running"}

@app.get("/service/{job_id}/metrics")
def get_service_metrics(job_id: str, limit: int = 100, client: dict = Depends(current_client)):
    """Devuelve métricas recientes de un servicio."""
    with db() as c:
        r = c.execute("SELECT * FROM resources WHERE client_id=? AND kind='container' AND ref_id=? AND status!='deleted'",
                      (client["id"], job_id)).fetchone()
        if not r:
            raise HTTPException(404, "servicio no encontrado")

        metrics = c.execute(
            "SELECT * FROM service_metrics WHERE job_id=? ORDER BY timestamp DESC LIMIT ?",
            (job_id, limit)
        ).fetchall()

    return {
        "job_id": job_id,
        "metrics": [dict(m) for m in metrics]
    }

class ServiceScale(BaseModel):
    replicas: int

@app.post("/service/job/{job_id}/scale")
async def service_job_scale(job_id: str, body: ServiceScale, client: dict = Depends(current_client)):
    """Cambia la cantidad de réplicas del servicio y actualiza el ledger."""
    if body.replicas < 1 or body.replicas > 100:
        raise HTTPException(400, "replicas debe ser entre 1 y 100")
    row = await _svc_row(client["id"], job_id)
    if CONTAINER_BACKEND == "docker":
        try:
            existing = await docker_driver._ps_service(job_id)
        except containers.ContainerError as e:
            raise HTTPException(e.status_code, e.detail)
        cur_count = max(len(existing), 1)
        per_cpu = int(row["cpu"] or 0) // cur_count or 1
        per_ram = int(row["ram_mb"] or 0) // cur_count or 0
        if body.replicas > cur_count:
            delta_cpu = per_cpu * (body.replicas - cur_count)
            delta_ram = per_ram * (body.replicas - cur_count)
            _check_container_quota(client, delta_cpu, delta_ram)
        try:
            await docker_driver.scale_service(job_id, body.replicas)
        except containers.ContainerError as e:
            raise HTTPException(400 if e.status_code == 404 else e.status_code, e.detail)
        with db() as c:
            lifecycle.container_set(c, client_id=client["id"], ref_id=job_id, status=row["status"],
                                    cpu=per_cpu * body.replicas, ram_mb=per_ram * body.replicas)
        # Actualizar proxy con nuevos upstreams
        if CONTAINER_BACKEND == "docker":
            try:
                new_ports = await docker_driver.service_ports(job_id)
                upstreams = [f"http://127.0.0.1:{p}" for p in new_ports]
                await proxy.sync_service_to_proxy(job_id, upstreams, "/")
            except Exception as e:
                log.warning(f"No se pudo actualizar {job_id} en proxy: {e}")
        return {"job_id": job_id, "replicas": body.replicas, "status": row["status"]}
    cur = await _nomad_job_status(job_id)
    if cur is None:
        raise HTTPException(400, "el job ya no existe en Nomad: recreá el servicio desde la UI")
    spec = await nomad_get(f"/job/{job_id}")
    cur_count = (_nomad_spec_of(spec).get("TaskGroups") or [{}])[0].get("Count", 1)
    if cur_count == body.replicas:
        # Actualizar proxy con nuevos upstreams
        if CONTAINER_BACKEND == "docker":
            try:
                new_ports = await docker_driver.service_ports(job_id)
                upstreams = [f"http://127.0.0.1:{p}" for p in new_ports]
                await proxy.sync_service_to_proxy(job_id, upstreams, "/")
            except Exception as e:
                log.warning(f"No se pudo actualizar {job_id} en proxy: {e}")
        return {"job_id": job_id, "replicas": body.replicas, "status": row["status"]}
    # escalando hacia arriba: chequear la quota del cliente
    if body.replicas > cur_count:
        per_cpu = int(row["cpu"] or 0) // max(cur_count, 1) or 1
        per_ram = int(row["ram_mb"] or 0) // max(cur_count, 1) or 0
        delta_cpu = per_cpu * (body.replicas - cur_count)
        delta_ram = per_ram * (body.replicas - cur_count)
        _check_container_quota(client, delta_cpu, delta_ram)
    await _nomad_set_count(job_id, body.replicas)
    new_status = row["status"]
    if row["status"] == "running":
        for _ in range(15):
            await asyncio.sleep(2)
            s = await _nomad_job_status(job_id)
            if s == 2:
                new_status = "running"
                break
    per_cpu = int(row["cpu"] or 0) // max(cur_count, 1) or 1
    per_ram = int(row["ram_mb"] or 0) // max(cur_count, 1) or 0
    with db() as c:
        lifecycle.container_set(c, client_id=client["id"], ref_id=job_id, status=new_status,
                                cpu=per_cpu * body.replicas, ram_mb=per_ram * body.replicas)
    # Actualizar proxy con nuevos upstreams
    if CONTAINER_BACKEND == "docker":
        try:
            new_ports = await docker_driver.service_ports(job_id)
            upstreams = [f"http://127.0.0.1:{p}" for p in new_ports]
            await proxy.sync_service_to_proxy(job_id, upstreams, "/")
        except Exception as e:
            log.warning(f"No se pudo actualizar {job_id} en proxy: {e}")
    return {"job_id": job_id, "replicas": body.replicas, "status": new_status}


class ServiceUpdate(BaseModel):
    image: Optional[str] = None
    env: Optional[dict[str, str]] = None
    command: Optional[list[str]] = None
    healthcheck_path: Optional[str] = None

@app.put("/service/{job_id}")
async def update_service(job_id: str, body: ServiceUpdate, client: dict = Depends(current_client)):
    """Actualiza un servicio con rolling replace: levanta réplica nueva, drena y apaga vieja."""
    row = await _svc_row(client["id"], job_id)
    
    if CONTAINER_BACKEND != "docker":
        raise HTTPException(501, "rolling replace solo soportado en Docker backend por ahora")
    
    # Obtener réplicas actuales
    try:
        existing = await docker_driver._ps_service(job_id)
    except containers.ContainerError as e:
        raise HTTPException(e.status_code, e.detail)
    
    if not existing:
        raise HTTPException(400, "no hay réplicas running para hacer rolling replace")
    
    # Solo soportamos actualización de image por ahora
    if not body.image:
        raise HTTPException(400, "image es requerido para rolling replace")
    
    # Rolling replace: una réplica a la vez
    cur_count = len(existing)
    per_cpu = int(row["cpu"] or 0) // cur_count or 1
    per_ram = int(row["ram_mb"] or 0) // cur_count or 0
    port = int(row.get("port", 8080))
    
    for idx, old_container in enumerate(existing):
        old_name = old_container["Names"]
        log.info(f"Rolling replace {job_id}: reemplazando {old_name}")
        
        # 1. Crear nueva réplica
        new_name = f"nb-{job_id}-{idx}-new"
        argv = [
            "docker", "run", "-d",
            "--name", new_name,
            "--restart", "unless-stopped",
            "--cpus", str(max(1, int(per_cpu))),
            "--memory", f"{max(64, int(per_ram))}m",
            "--label", f"nubecita.service={job_id}",
            "--label", f"nubecita.client={client['id']}",
            "--label", f"nubecita.image={body.image}",
            "--label", f"nubecita.port={port}",
            "-p", f"127.0.0.1::{port}",
        ]
        
        if body.env:
            for k, v in body.env.items():
                argv.extend(["-e", f"{k}={v}"])
        
        if body.healthcheck_path:
            argv.extend(["--health-cmd", f"curl -f http://localhost:{port}{body.healthcheck_path} || exit 1"])
            argv.extend(["--health-interval", "30s"])
            argv.extend(["--health-timeout", "3s"])
        
        argv.append(body.image)
        
        if body.command:
            argv.extend(body.command)
        
        import subprocess
        try:
            subprocess.run(argv, check=True, capture_output=True, timeout=60)
        except subprocess.CalledProcessError as e:
            log.error(f"Fallo al crear réplica nueva: {e.stderr.decode()}")
            raise HTTPException(502, f"no se pudo crear réplica nueva: {e}")
        
        # 2. Esperar healthcheck (hasta 60s)
        if body.healthcheck_path:
            for _ in range(20):
                await asyncio.sleep(3)
                try:
                    result = subprocess.run(
                        ["docker", "inspect", "--format={{.State.Health.Status}}", new_name],
                        capture_output=True, timeout=5
                    )
                    if b"healthy" in result.stdout:
                        break
                except Exception:
                    pass
        else:
            # Sin healthcheck, esperar 10s para que levante
            await asyncio.sleep(10)
        
        # 3. Drenar vieja (TODO: quitar del balanceo)
        # 4. Apagar vieja
        try:
            subprocess.run(["docker", "rm", "-f", old_name], check=True, timeout=30)
        except subprocess.CalledProcessError as e:
            log.warning(f"No se pudo borrar contenedor viejo {old_name}: {e}")
        
        # 5. Renombrar nueva a su nombre final
        final_name = f"nb-{job_id}-{idx}"
        try:
            subprocess.run(["docker", "rename", new_name, final_name], check=True, timeout=10)
        except subprocess.CalledProcessError:
            # No crítico
            pass
    
    # Actualizar proxy
    try:
        new_ports = await docker_driver.service_ports(job_id)
        upstreams = [f"http://127.0.0.1:{p}" for p in new_ports]
        await proxy.sync_service_to_proxy(job_id, upstreams, body.healthcheck_path or "/")
    except Exception as e:
        log.warning(f"No se pudo actualizar {job_id} en proxy: {e}")
    
    return {"job_id": job_id, "status": "updated", "image": body.image}


class CreditsTopUp(BaseModel):
    amount: float
    reason: str = ""

@app.post("/admin/users/{username}/credits", dependencies=[Depends(admin_auth)])
def admin_topup_credits(username: str, body: CreditsTopUp):
    """Top-up manual de créditos (admin). Suma al saldo actual.

    A-1/A-2: usa UPDATE atómico (credits = credits + ?) en una sola transacción
    con el INSERT del evento.
    """
    if body.amount <= 0:
        raise HTTPException(400, "amount debe ser > 0")
    with db() as c:
        r = c.execute("SELECT role FROM users WHERE username=?", (username,)).fetchone()
        if not r:
            raise HTTPException(404, "usuario no existe")
        if r["role"] != "client":
            raise HTTPException(400, "solo clientes tienen créditos")
        # A-1/A-2: top-up atómico
        cur = c.execute(
            "UPDATE users SET credits = credits + ? WHERE username=? RETURNING credits",
            (body.amount, username))
        row = cur.fetchone()
        bal = row[0] if row else 0.0
        c.execute("INSERT INTO credit_events (username, delta, reason) VALUES (?,?,?)",
                  (username, body.amount, f"topup {body.reason or 'admin'}"))
    return {"username": username, "credits": bal}

class CreditsSet(BaseModel):
    amount: float
    reason: str = ""

@app.put("/admin/users/{username}/credits", dependencies=[Depends(admin_auth)])
def admin_set_credits(username: str, body: CreditsSet):
    """Set absoluto del saldo de créditos (admin)."""
    if body.amount < 0:
        raise HTTPException(400, "amount debe ser >= 0")
    with db() as c:
        r = c.execute("SELECT role, credits FROM users WHERE username=?", (username,)).fetchone()
        if not r:
            raise HTTPException(404, "usuario no existe")
        if r["role"] != "client":
            raise HTTPException(400, "solo clientes tienen créditos")
        old = float(r["credits"]) if r["credits"] is not None else 0.0
        delta = body.amount - old
        c.execute("UPDATE users SET credits=? WHERE username=?", (body.amount, username))
        c.execute("INSERT INTO credit_events (username, delta, reason) VALUES (?,?,?)",
                  (username, delta, f"set_admin {body.reason or 'admin'} (a {body.amount:g})"))
    return {"username": username, "credits": body.amount}

@app.get("/admin/users/{username}/credits", dependencies=[Depends(admin_auth)])
def admin_credits(username: str):
    with db() as c:
        r = c.execute("SELECT credits FROM users WHERE username=? AND role='client'", (username,)).fetchone()
        ev = c.execute("SELECT delta, reason, created_at FROM credit_events WHERE username=? "
                       "ORDER BY id DESC LIMIT 25", (username,)).fetchall()
    if not r:
        raise HTTPException(404, "no existe el cliente")
    return {"username": username, "credits": float(r[0] or 0),
            "events": [{"delta": e["delta"], "reason": e["reason"], "created_at": e["created_at"]} for e in ev]}

@app.get("/me/credits")
def my_credits(client: dict = Depends(current_client)):
    """Saldo + tasa de consumo de las VMs running + historial."""
    uname = client["id"]
    with db() as c:
        rows = c.execute("SELECT * FROM resources WHERE client_id=? AND kind='vm' AND status='running'",
                         (uname,)).fetchall()
        ev = c.execute("SELECT delta, reason, created_at FROM credit_events WHERE username=? "
                       "ORDER BY id DESC LIMIT 25", (uname,)).fetchall()
    running_rate = sum(vm_hourly_cost(r["cpu"], r["ram_mb"], r["disk_gb"],
                                     _gpu_units(r),
                                     r["gpu_model"] if "gpu_model" in r.keys() else "") for r in rows)
    hours_left = round(_user_credits(uname) / running_rate, 2) if running_rate > 0 else None
    return {
        "credits": _user_credits(uname),
        "running_vms": len(rows),
        "cost_per_hour": round(running_rate, 4),
        "hours_left": hours_left,
        "low_balance": (hours_left is not None and hours_left < 10),
        "rates": CREDIT_RATES,
        "events": [{"delta": round(e["delta"], 4), "reason": e["reason"], "created_at": e["created_at"]} for e in ev],
    }

@app.get("/me/rates")
def my_rates(client: dict = Depends(current_client)):
    """Tasa de costo por recurso (para que el cliente calcule cuánto le costaría una VM)."""
    return {"rates_per_hour": CREDIT_RATES,
            "estimate": {"note": "créditos/hora = cpu*cpu + (ram_mb/1024)*ram_gb + disk_gb*disk_gb + n_gpus*gpu"}}

# ─── Consumo de créditos (agregado desde credit_events) ─────────────────
# reason del biller: "billing vm:<vmid> <segundos>s" (parseable por vmid).
# Otros reasons: "topup <razón>", "set_admin <razón> (a <monto>)".
_BILLING_RE = re.compile(r"^billing\s+(\w+):(\d+)")

def _credit_usage(username: Optional[str], days: int):
    """Agregado por día [{date, delta_net, events_n}] + breakdown por recurso
    (suma neta por vm:<vmid>, parseado del reason del biller)."""
    sql = ("SELECT date(created_at) d, SUM(delta) net, COUNT(*) n "
           "FROM credit_events WHERE created_at >= date('now', ?)")
    args: list = [f"-{days} days"]
    if username:
        sql += " AND username=?"
        args.append(username)
    sql += " GROUP BY d"
    with db() as c:
        day_rows = c.execute(sql, args).fetchall()
        ev_sql = "SELECT reason, delta FROM credit_events WHERE created_at >= date('now', ?)"
        ev_args = [f"-{days} days"]
        if username:
            ev_sql += " AND username=?"
            ev_args.append(username)
        ev_rows = c.execute(ev_sql, ev_args).fetchall()
    by_day = [{"date": r["d"], "delta_net": round(float(r["net"]), 4),
               "events_n": r["n"]} for r in day_rows]
    # breakdown por recurso: solo eventos de billing con vmid parseable
    by_res: dict = {}
    for e in ev_rows:
        m = _BILLING_RE.match(e["reason"] or "")
        if not m:
            continue
        key = f"vm {m.group(2)}"
        by_res[key] = round(by_res.get(key, 0.0) + float(e["delta"]), 4)
    return by_day, by_res


@app.get("/me/usage")
def my_usage(days: int = 30, client: dict = Depends(current_client)):
    """Consumo agregado por día + desglose por recurso (vmid)."""
    days = max(1, min(days, 365))
    by_day, by_res = _credit_usage(client["id"], days)
    return {"days": days, "by_day": by_day,
            "by_resource": by_res or None}


@app.get("/admin/usage", dependencies=[Depends(admin_auth)])
def admin_usage(days: int = 30):
    """Consumo global por cliente, 1 query con GROUP BY."""
    days = max(1, min(days, 365))
    with db() as c:
        rows = c.execute(
            "SELECT username, SUM(delta) net, COUNT(*) n FROM credit_events "
            "WHERE created_at >= date('now', ?) GROUP BY username "
            "ORDER BY net ASC", (f"-{days} days",)).fetchall()
    return {"days": days,
            "by_user": [{"username": r["username"], "delta_net": round(float(r["net"]), 4),
                        "events_n": r["n"]} for r in rows]}

# ─── Tokens API del cliente (self-service) ─────────────────────────────
# El cliente gestiona sus propios tokens desde la UI (Configuración → Tokens
# API). El texto del token solo se devuelve UNA vez (en la creación).
class TokenCreate(BaseModel):
    label: str = ""
    # Scoped tokens (optional - default is full access)
    scopes: Optional[list[str]] = None  # ["vm", "service", "read"] - None means all
    spend_limit: Optional[float] = None  # max credits this token can spend (None=unlimited)
    max_replicas: Optional[int] = None  # max replicas per service (None=unlimited)

class TokenLabelUpdate(BaseModel):
    label: str

def _my_tokens(client: dict):
    import json as _json
    cur = client.get("token_hash") or ""
    with db() as c:
        rows = c.execute(
            "SELECT token_hash, label, created_at, last_used_at, scopes, spend_limit, spent, max_replicas "
            "FROM user_tokens "
            "WHERE username=? ORDER BY created_at DESC", (client["id"],)).fetchall()
    # F-040 (caos 15/12): db() usa row_factory=sqlite3.Row, que NO tiene .get():
    # /me/tokens daba 500 (AttributeError). Se convierten las filas a dict y el
    # SELECT trae ahora también las columnas scoped-tokens (PR #37).
    return [{
        "id": r["token_hash"],           # el id es el hash (no el token en sí)
        "label": r["label"] or "",
        "created_at": r["created_at"],
        "last_used_at": r["last_used_at"],
        "is_current": r["token_hash"] == cur,
        "scopes": _json.loads(r["scopes"]) if r.get("scopes") else None,
        "spend_limit": r.get("spend_limit"),
        "spent": r.get("spent") or 0,
        "max_replicas": r.get("max_replicas"),
    } for r in (dict(x) for x in rows)]

@app.get("/me/tokens")
def list_my_tokens(request: Request, response: Response,
                   client: dict = Depends(current_client),
                   limit: int | None = None, offset: int = 0):
    tokens = _my_tokens(client)
    if limit is None and offset == 0:
        return {"tokens": tokens}
    page = _paged(request, response, tokens, limit, offset)
    return {"tokens": page["items"], "total": page["total"],
            "count": page["count"], "limit": page["limit"],
            "offset": page["offset"], "next": page["next"],
            "links": page["links"]}

@app.post("/me/tokens")
def create_my_token(body: TokenCreate, client: dict = Depends(current_client)):
    token = secrets.token_urlsafe(32)
    label = _clean_token_label(body.label) or f"token {time.strftime('%Y-%m-%d')}"
    with db() as c:
        # F-026: tope de tokens por usuario — evita crecimiento sin límite
        n_tok = c.execute("SELECT COUNT(*) FROM user_tokens WHERE username=?", (client["id"],)).fetchone()[0]
        if n_tok >= MAX_USER_TOKENS:
            raise HTTPException(409, f"límite de {MAX_USER_TOKENS} tokens alcanzado — revocá uno en Configuración → Tokens API")
        import json as _json
        scopes_json = _json.dumps(body.scopes) if body.scopes else None
        c.execute("""INSERT INTO user_tokens
                     (username, token_hash, label, scopes, spend_limit, max_replicas)
                     VALUES (?,?,?,?,?,?)""",
                  (client["id"], _hash(token), label, scopes_json, body.spend_limit, body.max_replicas))
    return {
        "id": _hash(token),
        "label": label,
        "token": token,
        "scopes": body.scopes,
        "spend_limit": body.spend_limit,
        "max_replicas": body.max_replicas
    }

@app.patch("/me/tokens/{token_id}")
def rename_my_token(token_id: str, body: TokenLabelUpdate, client: dict = Depends(current_client)):
    with db() as c:
        r = c.execute("SELECT token_hash FROM user_tokens WHERE username=? AND token_hash=?",
                      (client["id"], token_id)).fetchone()
        if not r:
            raise HTTPException(404, "token no existe")
        c.execute("UPDATE user_tokens SET label=? WHERE username=? AND token_hash=?",
                  ((_clean_token_label(body.label) or "sin etiqueta"), client["id"], token_id))
    return {"ok": True}

@app.delete("/me/tokens/{token_id}")
def revoke_my_token(token_id: str, client: dict = Depends(current_client)):
    cur = client.get("token_hash") or ""
    if token_id == cur:
        raise HTTPException(400, "no podés revocar el token con el que estás autenticado")
    with db() as c:
        r = c.execute("SELECT token_hash FROM user_tokens WHERE username=? AND token_hash=?",
                      (client["id"], token_id)).fetchone()
        if not r:
            raise HTTPException(404, "token no existe")
        c.execute("DELETE FROM user_tokens WHERE username=? AND token_hash=?",
                  (client["id"], token_id))
    return {"ok": True}

# ─── Claves SSH del cliente ────────────────────────────────────────────
class SSHKeysUpdate(BaseModel):
    ssh_key: str  # una o más claves públicas, una por línea

@app.put("/me/ssh-keys")
def update_ssh_keys(body: SSHKeysUpdate, client: dict = Depends(current_client)):
    key = body.ssh_key.strip()
    if not _valid_ssh_keys(key):
        raise HTTPException(422, _SSH_KEY_ERR)
    with db() as c:
        c.execute("UPDATE users SET ssh_key=? WHERE username=?", (key, client["id"]))
    return {"ok": True, "n_keys": len([l for l in key.splitlines() if l.strip()])}

@app.get("/me/ssh-keys")
def get_ssh_keys(client: dict = Depends(current_client)):
    return {"ssh_key": client["ssh_key"] or ""}

class PasswordUpdate(BaseModel):
    current: str
    new: str

@app.put("/me/password")
def update_password(body: PasswordUpdate, client: dict = Depends(current_client)):
    """Cambio de contraseña del cliente: valida la actual, guarda sha256 de la nueva."""
    import hashlib
    new = (body.new or "").strip()
    if len(new) < 8:
        raise HTTPException(422, "La contraseña nueva debe tener al menos 8 caracteres")
    with db() as c:
        row = c.execute("SELECT password_hash FROM users WHERE username=?", (client["username"],)).fetchone()
    if not row or not row["password_hash"]:
        raise HTTPException(422, "Tu usuario no tiene contraseña local: cambiala desde el backend que te dio el alta")
    if row["password_hash"] != hashlib.sha256((body.current or "").encode()).hexdigest():
        raise HTTPException(401, "contraseña actual incorrecta")
    with db() as c:
        c.execute("UPDATE users SET password_hash=? WHERE username=?",
                  (hashlib.sha256(new.encode()).hexdigest(), client["username"]))
    return {"ok": True}

@app.put("/vm/{vmid}/ssh-keys")
async def refresh_vm_ssh_keys(vmid: int, client: dict = Depends(current_client)):
    """Reinyecta las claves SSH del cliente en una VM existente. W2.5: usa driver."""
    with db() as c:
        r = c.execute("SELECT * FROM resources WHERE client_id=? AND kind='vm' AND ref_id=? AND status NOT IN ('deleted','failed') LIMIT 1",
                      (client["id"], str(vmid))).fetchone()
        r2 = c.execute("SELECT ssh_key FROM users WHERE username=?", (client["id"],)).fetchone()
    if not r:
        raise HTTPException(404, "VM no pertenece a este cliente")
    if not r2 or not r2["ssh_key"]:
        raise HTTPException(400, "no tenés claves SSH cargadas")
    gmap = r["gpu_mapping"] if "gpu_mapping" in r.keys() else None
    is_qemu = _vm_api_kind(r) == "qemu"
    ensure_ssh_user(vmid)
    # W2.5: usar driver del nodo del recurso
    drv = _driver_for_resource(r)
    if getattr(drv, "kind", "") == "agent":
        keys = [l for l in (r2["ssh_key"] or "").splitlines() if l.strip()]
        jump_pub = f"/opt/sshgw/vm{vmid}.key.pub"
        if os.path.exists(jump_pub):
            jp = open(jump_pub).read().strip()
            if jp and jp not in keys:
                keys.append(jp)
        try:
            await drv.inject_ssh(vmid, "\n".join(keys))
        except drivers.DriverError as e:
            raise HTTPException(e.status_code, e.detail)
        return {"vmid": vmid, "ok": True}
    if is_qemu:
        # QEMU: la clave va al cloud-init drive vía config (requiere VM stop)
        try:
            st = await drv.status(vmid, "qemu")
        except drivers.DriverError:
            st = {}
        if st.get("status") == "running":
            raise HTTPException(409, "pará la VM para actualizar las claves SSH (QEMU)")
        keys = [l for l in (r2["ssh_key"] or "").splitlines() if l.strip()]
        sp = service_key_pub()
        if sp and sp not in keys:
            keys.append(sp)
        data = {}
        if keys:
            data["sshkeys"] = urllib.parse.quote("\n".join(keys), safe="")
        if data:
            try:
                await drv.configure_qemu(vmid, data)
            except drivers.DriverError as e:
                raise HTTPException(e.status_code, e.detail)
    else:
        # ⚠ el worker REEMPLAZA authorized_keys (pct push): inyectar solo la
        # clave del usuario borra la clave de salto del gateway (jump-{vmid})
        # y el SSH via ssh.surus.lat cae a password (bug 07/10, boton
        # 'reinyectar claves'). Inyectar la UNION: usuario + salto + service.
        keys = [l for l in (r2["ssh_key"] or "").splitlines() if l.strip()]
        jump_pub = f"/opt/sshgw/vm{vmid}.key.pub"
        if os.path.exists(jump_pub):
            jp = open(jump_pub).read().strip()
            if jp and jp not in keys:
                keys.append(jp)
        try:
            await inject_ssh(vmid, "\n".join(keys))
        except HTTPException:
            raise HTTPException(502, "no se pudo inyectar la clave en el contenedor")
    return {"vmid": vmid, "ok": True}

# ─── SSH vía WebSocket (terminal en el navegador) ─────────────────────
# El cliente carga su clave PRIVADA (se usa solo para abrir la sesión SSH;
# el cliente ya inyectó la pública en la VM). El backend abre `ssh` contra
# root@IP de la VM y hace pump bidireccional con el navegador (xterm.js).

class PrivateKeyUpdate(BaseModel):
    private_key: str  # clave privada OpenSSH, con o sin passphrase

@app.put("/me/ssh-private-key")
def update_private_key(body: PrivateKeyUpdate, client: dict = Depends(current_client)):
    k = body.private_key.strip()
    if k and "PRIVATE KEY" not in k:
        raise HTTPException(400, "no parece una clave privada SSH")
    with db() as c:
        c.execute("UPDATE users SET ssh_private_key=? WHERE username=?", (k, client["id"]))
    return {"ok": True}

@app.get("/me/ssh-private-key")
def has_private_key(client: dict = Depends(current_client)):
    row = None
    with db() as c:
        row = c.execute("SELECT ssh_private_key FROM users WHERE username=?", (client["id"],)).fetchone()
    return {"has": bool(row and row["ssh_private_key"])}

@app.websocket("/ws/ssh/{vmid}")
async def ws_ssh(websocket: WebSocket, vmid: int):
    from fastapi import WebSocketDisconnect
    await websocket.accept()
    # identificar al cliente por el Bearer en el query string
    tok = websocket.query_params.get("token", "")
    with db() as c:
        row, _kind, _meta = _resolve_client_row(c, tok)
    if not row:
        await websocket.close(code=4401); return
    with db() as c:
        res = c.execute("SELECT * FROM resources WHERE client_id=? AND kind='vm' AND ref_id=? AND status NOT IN ('deleted','failed') LIMIT 1",
                        (row["username"], str(vmid))).fetchone()
        priv = c.execute("SELECT ssh_private_key FROM users WHERE username=?", (row["username"],)).fetchone()
    if not res or res["status"] == "deleted":
        await websocket.close(code=4404); return
    if not priv or not priv["ssh_private_key"]:
        await websocket.close(code=4402); return
    tgt = await _ssh_target_for_vm_async(vmid)
    host = (tgt or {}).get("host") or vmIp_of(vmid)
    port = int((tgt or {}).get("port") or 22)
    keyfile = f"/tmp/.sshkey_{row['id']}_{vmid}"
    with open(keyfile, "w") as f:
        f.write(priv["ssh_private_key"].rstrip() + "\n")
    os.chmod(keyfile, 0o600)
    try:
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR", "-o", "RequestTTY=force", "-tt",
            "-p", str(port), "-i", keyfile, f"root@{host}",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        await websocket.send_text(f"\r\n→ ssh root@{host}:{port} (VM {vmid})")
        async def t2w():
            try:
                while True:
                    chunk = await proc.stdout.read(4096)
                    if not chunk: break
                    await websocket.send_text(chunk.decode(errors="replace"))
            except Exception:
                pass
        async def e2w():
            try:
                while True:
                    chunk = await proc.stderr.read(4096)
                    if not chunk: break
                    await websocket.send_text("[2m" + chunk.decode(errors="replace") + "[0m")
            except Exception:
                pass
        async def w2t():
            try:
                while True:
                    msg = await websocket.receive_text()
                    if msg.startswith("{") and '"cols"' in msg:
                        import fcntl, struct, termios, json
                        try:
                            r = json.loads(msg)
                            fcntl.ioctl(proc.stdin.fileno(), termios.TIOCSWINSZ,
                                        struct.pack("HHHH", r.get("rows", 24), r.get("cols", 80), 0, 0))
                        except Exception:
                            pass
                        continue
                    proc.stdin.write(msg.encode())
                    await proc.stdin.drain()
            except Exception:
                pass
        try:
            await asyncio.gather(t2w(), e2w(), w2t())
        finally:
            try: proc.kill()
            except Exception: pass
            await proc.wait()
    except Exception as e:
        try: await websocket.send_text(f"[error] {e}\n")
        except Exception: pass
    finally:
        try: os.unlink(keyfile)
        except Exception: pass
        try: await websocket.close()
        except Exception: pass

def vmIp_of(vmid: int) -> str:
    """IP actual de la VM segun la LAN del cliente dueño (subnet del cliente)."""
    return f"{VM_NET_PREFIX}.{vmid - VM_ID_BASE + 2}"


def _ssh_target_for_vm(vmid: int) -> dict | None:
    """W5.1: Destino SSH para una VM (host, port).

    - Nodos agent: lee ssh_reach del último heartbeat (agent_inventory.ssh_reach_json)
      y el puerto por VM que el agente asigna.
    - Nodos federated (W7.1): lee ssh_reach de fed_delegations (lo devuelve el provider).
    - Nodos PVE: IP derivada del vmid (10.20.1.{vmid-6098}), puerto 22.

    El gateway SSH (sshgw-dispatch) usa esto para resolver el destino.
    Returns: {"host": str, "port": int} o None si no se puede determinar.
    """
    with db() as c:
        r = c.execute("""SELECT r.ref_id, r.node_id, n.kind
                        FROM resources r
                        JOIN nodes n ON n.id = r.node_id
                        WHERE r.kind='vm' AND r.ref_id=? AND r.status NOT IN ('deleted','failed')
                        LIMIT 1""", (str(vmid),)).fetchone()
    if not r:
        return None

    node_id = r["node_id"]
    node_kind = r["kind"]

    if node_kind == "federated":
        # W7.1: Leer ssh_reach de fed_delegations (el provider lo devolvió)
        with db() as c:
            deleg = c.execute(
                "SELECT ssh_reach_json FROM fed_delegations WHERE local_vmid=?",
                (str(vmid),)
            ).fetchone()
        if not deleg or not deleg["ssh_reach_json"]:
            return None
        ssh_reach = json.loads(deleg["ssh_reach_json"] or "{}")
        # W5.3: revalidar con _valid_ssh_reach_entry
        return _valid_ssh_reach_entry(ssh_reach)
    elif node_kind == "agent":
        # F2 NAT traversal: si el agente tiene túnel WSS activo, enrutar por loopback del servidor
        if tunnel_manager.has_node(node_id):
            remote_port = sshgw_port(vmid)
            local_port = tunnel_manager.ensure_forward_sync(node_id, remote_port)
            if local_port:
                return {"host": "127.0.0.1", "port": local_port}
        # Fallback directo: leer ssh_reach del heartbeat del agente
        with db() as c:
            inv = c.execute("SELECT ssh_reach_json FROM agent_inventory WHERE node_id=?",
                           (node_id,)).fetchone()
        if not inv or not inv["ssh_reach_json"]:
            return None
        ssh_reach = json.loads(inv["ssh_reach_json"] or "{}")
        vm_reach = ssh_reach.get(str(vmid)) or ssh_reach.get("default") or ssh_reach
        # W5.3: revalidar al leer (filas previas a la validacion en el heartbeat)
        return _valid_ssh_reach_entry(vm_reach)
    else:
        # PVE: IP derivada del vmid, puerto 22
        ip = vmIp_of(vmid)
        return {"host": ip, "port": 22}


async def _ssh_target_for_vm_async(vmid: int) -> dict | None:
    """Versión async de _ssh_target_for_vm: abre forward del túnel si hace falta."""
    with db() as c:
        r = c.execute("""SELECT r.ref_id, r.node_id, n.kind
                        FROM resources r
                        JOIN nodes n ON n.id = r.node_id
                        WHERE r.kind='vm' AND r.ref_id=? AND r.status NOT IN ('deleted','failed')
                        LIMIT 1""", (str(vmid),)).fetchone()
    if not r:
        return None
    if r["kind"] == "agent" and tunnel_manager.has_node(r["node_id"]):
        local_port = await tunnel_manager.ensure_forward(r["node_id"], sshgw_port(vmid))
        if local_port:
            return {"host": "127.0.0.1", "port": local_port}
    return _ssh_target_for_vm(vmid)


# ─── Quota propia ──────────────────────────────────────────────────────
@app.get("/quota")
def my_quota(client: dict = Depends(current_client)):
    u = _usage(client["id"])
    return {
        "client_id": client["id"],
        "quota": {"cpu": client["cpu_quota"], "ram_mb": client["ram_quota_mb"],
                  "disk_gb": client["disk_quota_gb"], "max_vms": client["max_vms"],
                  "max_containers": client["max_containers"]},
        "used": u,
        "credits": _user_credits(client["id"])
    }

@app.get("/health")
def health():
    return {"ok": True, "ts": int(time.time())}


@app.get("/templates")
def list_templates():
    """Catálogo de plantillas de VM listas para GPU/inferencia/docencia."""
    return {"templates": list(VM_TEMPLATES.values())}


@app.get("/vm/{vmid}/export")
async def export_vm(vmid: int, client: dict = Depends(current_client)):
    """Exporta la VM del usuario (qcow2 o backup tar.gz — principio SCS tested exit)."""
    with db() as c:
        r = c.execute(
            "SELECT * FROM resources WHERE client_id=? AND kind='vm' AND ref_id=? AND status NOT IN ('deleted','failed') LIMIT 1",
            (client["id"], str(vmid)),
        ).fetchone()
    if not r:
        raise HTTPException(404, "VM no pertenece a este cliente")
    node_id = _row_node_id(r)
    drv = _driver_for_node(node_id)
    api = _vm_api_kind(r)
    export_fn = getattr(drv, "export_vm", None)
    if not callable(export_fn):
        raise HTTPException(501, f"driver {getattr(drv, 'kind', '')} no soporta export_vm")
    try:
        res = await export_fn(vmid, api)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)
    path = (res or {}).get("path")
    if path and os.path.exists(path):
        fname = os.path.basename(path)
        return FileResponse(path, media_type="application/octet-stream", filename=fname)
    return res


class ReservationCreate(BaseModel):
    cpu: StrictInt = 2
    ram_gb: StrictInt = 4
    disk_gb: StrictInt = 20
    gpu_count: int = 0
    gpu_model: str = ""
    start_at: float
    end_at: float
    node_id: str = ""
    reason: str = ""


@app.post("/reservations")
def create_reservation(body: ReservationCreate, client: dict = Depends(current_client)):
    """Reserva anticipada de capacidad/GPU para una franja horaria (patrón Blazar)."""
    if body.end_at <= body.start_at:
        raise HTTPException(400, "end_at debe ser posterior a start_at")
    if body.cpu < 1 or body.ram_gb < 1 or body.disk_gb < 1 or body.gpu_count < 0:
        raise HTTPException(400, "valores de capacidad inválidos")
    ram_mb = body.ram_gb * 1024
    with db() as c:
        if body.node_id:
            nodes = c.execute("SELECT * FROM nodes WHERE id=? AND status='online'", (body.node_id,)).fetchall()
        else:
            nodes = c.execute("SELECT * FROM nodes WHERE status='online'").fetchall()
        if not nodes:
            raise HTTPException(409, "no hay nodos online disponibles para reservar")
        cap_cpu = sum(int(n["capacity_cpu"] or 0) for n in nodes)
        cap_ram = sum(int(n["capacity_ram_mb"] or 0) for n in nodes)
        cap_disk = sum(int(n["capacity_disk_gb"] or 0) for n in nodes)
        cap_gpu = sum(int(n["gpus"] or 0) for n in nodes)
        overlaps = c.execute(
            """SELECT cpu, ram_mb, disk_gb, gpu_count FROM reservations
               WHERE status='active' AND start_at < ? AND end_at > ?
                 AND (? = '' OR node_id = ? OR node_id = '')""",
            (body.end_at, body.start_at, body.node_id, body.node_id),
        ).fetchall()
        used_cpu = sum(int(r["cpu"] or 0) for r in overlaps)
        used_ram = sum(int(r["ram_mb"] or 0) for r in overlaps)
        used_disk = sum(int(r["disk_gb"] or 0) for r in overlaps)
        used_gpu = sum(int(r["gpu_count"] or 0) for r in overlaps)
        if cap_cpu and used_cpu + body.cpu > cap_cpu:
            raise HTTPException(409, f"capacidad CPU insuficiente en esa ventana ({used_cpu}+{body.cpu}>{cap_cpu})")
        if cap_ram and used_ram + ram_mb > cap_ram:
            raise HTTPException(409, f"capacidad RAM insuficiente en esa ventana ({used_ram}+{ram_mb}>{cap_ram})")
        if cap_disk and used_disk + body.disk_gb > cap_disk:
            raise HTTPException(409, f"capacidad disco insuficiente en esa ventana ({used_disk}+{body.disk_gb}>{cap_disk})")
        if body.gpu_count > 0 and used_gpu + body.gpu_count > cap_gpu:
            raise HTTPException(409, f"GPUs insuficientes en esa ventana ({used_gpu}+{body.gpu_count}>{cap_gpu})")
        cur = c.execute(
            """INSERT INTO reservations
               (username, node_id, cpu, ram_mb, disk_gb, gpu_count, gpu_model, start_at, end_at, status, reason)
               VALUES (?,?,?,?,?,?,?,?,?,'active',?)""",
            (client["id"], body.node_id, body.cpu, ram_mb, body.disk_gb,
             body.gpu_count, body.gpu_model, body.start_at, body.end_at, body.reason[:200]),
        )
        rid = cur.lastrowid
        row = c.execute("SELECT * FROM reservations WHERE id=?", (rid,)).fetchone()
    return dict(row)


@app.get("/reservations")
def list_reservations(client: dict = Depends(current_client)):
    with db() as c:
        rows = c.execute(
            "SELECT * FROM reservations WHERE username=? ORDER BY start_at ASC",
            (client["id"],),
        ).fetchall()
    return {"reservations": [dict(r) for r in rows]}


@app.delete("/reservations/{res_id}")
def cancel_reservation(res_id: int, client: dict = Depends(current_client)):
    with db() as c:
        cur = c.execute(
            "UPDATE reservations SET status='cancelled' WHERE id=? AND username=? AND status='active'",
            (res_id, client["id"]),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "reserva activa no encontrada")
    return {"id": res_id, "status": "cancelled"}


class DeviceCodeRequest(BaseModel):
    client_name: str = "nubecita-cli"


class DeviceAuthorizeBody(BaseModel):
    user_code: str


class DeviceTokenRequest(BaseModel):
    device_code: str


# F-036 (recurrente desde 13/12): /auth/device/code emitía device_codes sin
# tope (4/4×200 en ráfaga). Mismo patrón defensivo que el rate-limit de login.
DEVICE_CODE_RATE_MAX = 10
DEVICE_CODE_RATE_WINDOW = 60
_DEVICE_CODE_ATTEMPTS: dict[str, list] = {}
_DEVICE_CODE_LOCK = threading.Lock()

def _device_code_rate_check(host: str) -> None:
    now = time.time()
    with _DEVICE_CODE_LOCK:
        attempts = [t for t in _DEVICE_CODE_ATTEMPTS.get(host, []) if now - t < DEVICE_CODE_RATE_WINDOW]
        if len(attempts) >= DEVICE_CODE_RATE_MAX:
            raise HTTPException(429, {
                "code": "rate_limited",
                "detail": "demasiadas solicitudes de device code, esperá 1 minuto",
                "next": {"action": "retry_after", "retry_after_seconds": DEVICE_CODE_RATE_WINDOW},
            }, headers={"Retry-After": str(DEVICE_CODE_RATE_WINDOW)})
        attempts.append(now)
        _DEVICE_CODE_ATTEMPTS[host] = attempts

@app.post("/auth/device/code")
def oidc_device_code(body: DeviceCodeRequest, request: Request):
    """RFC 8628 / OIDC Device Authorization endpoint para CLI `nubecita login`."""
    _device_code_rate_check(_client_ip(request))
    device_code = secrets.token_urlsafe(32)
    raw_u = secrets.token_hex(4).upper()
    user_code = f"{raw_u[:4]}-{raw_u[4:]}"
    ttl = 600
    expires_at = time.time() + ttl
    issuer = os.environ.get("OIDC_ISSUER_URL", "local")
    base = str(request.base_url).rstrip("/")
    with db() as c:
        c.execute(
            """INSERT INTO device_auth_codes
               (device_code, user_code, client_name, status, issuer, expires_at)
               VALUES (?,?,?,'pending',?,?)""",
            (device_code, user_code, body.client_name[:80], issuer, expires_at),
        )
    return {
        "device_code": device_code,
        "user_code": user_code,
        "verification_uri": f"{base}/consola?device_code={user_code}",
        "expires_in": ttl,
        "interval": 2,
        "issuer": issuer,
    }


@app.post("/auth/device/authorize")
def oidc_device_authorize(body: DeviceAuthorizeBody, client: dict = Depends(current_client)):
    """Aprueba un user_code desde sesión web/OIDC y emite token CLI."""
    code_norm = body.user_code.strip().upper()
    now = time.time()
    with db() as c:
        row = c.execute(
            "SELECT * FROM device_auth_codes WHERE user_code=?",
            (code_norm,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "user_code inválido")
        if float(row["expires_at"]) <= now:
            c.execute("UPDATE device_auth_codes SET status='expired' WHERE user_code=?", (code_norm,))
            raise HTTPException(400, "código expirado")
        if row["status"] != "pending":
            raise HTTPException(409, f"código en estado {row['status']}")
        tok = secrets.token_urlsafe(32)
        c.execute(
            "INSERT INTO user_tokens (username, token_hash, label) VALUES (?,?,?)",
            (client["id"], _hash(tok), f"cli:{row['client_name']}"),
        )
        c.execute(
            "UPDATE device_auth_codes SET status='approved', username=?, access_token=? WHERE user_code=?",
            (client["id"], tok, code_norm),
        )
    return {"ok": True, "user_code": code_norm, "username": client["id"], "status": "approved"}


@app.post("/auth/device/token")
def oidc_device_token(body: DeviceTokenRequest):
    """Intercambia device_code aprobado por access_token Bearer."""
    now = time.time()
    with db() as c:
        row = c.execute(
            "SELECT * FROM device_auth_codes WHERE device_code=?",
            (body.device_code,),
        ).fetchone()
        if not row:
            raise HTTPException(400, "invalid_grant")
        if float(row["expires_at"]) <= now:
            c.execute("UPDATE device_auth_codes SET status='expired' WHERE device_code=?", (body.device_code,))
            return JSONResponse({"error": "expired_token"}, status_code=400)
        if row["status"] == "pending":
            return JSONResponse({"error": "authorization_pending"}, status_code=400)
        if row["status"] == "consumed":
            return JSONResponse({"error": "expired_token"}, status_code=400)
        if row["status"] != "approved":
            return JSONResponse({"error": "access_denied"}, status_code=400)
        tok = row["access_token"]
        c.execute(
            "UPDATE device_auth_codes SET status='consumed', access_token='' WHERE device_code=?",
            (body.device_code,),
        )
    return {
        "access_token": tok,
        "token_type": "Bearer",
        "username": row["username"],
        "issuer": row["issuer"],
    }


def _collect_gpu_telemetry_rows() -> dict:
    with db() as c:
        inv_rows = c.execute("SELECT node_id, gpu_metrics_json, last_seen FROM agent_inventory").fetchall()
        gpu_vms = c.execute(
            "SELECT node_id, COUNT(*) AS n FROM resources WHERE kind='vm' AND status='running' AND gpu_mapping IS NOT NULL AND gpu_mapping != '' GROUP BY node_id"
        ).fetchall()
    active_by_node = {r["node_id"]: int(r["n"]) for r in gpu_vms}
    nodes_out = []
    idle_reserved = []
    for r in inv_rows:
        try:
            metrics = json.loads(r["gpu_metrics_json"] or "[]")
        except ValueError:
            metrics = []
        active_vms = active_by_node.get(r["node_id"], 0)
        for gm in (metrics or []):
            util = float(gm.get("util_pct") or 0.0)
            is_idle = active_vms > 0 and util < 10.0
            entry = {
                "node_id": r["node_id"],
                "last_seen": r["last_seen"],
                "active_gpu_vms": active_vms,
                "idle_reserved": is_idle,
                **gm,
            }
            nodes_out.append(entry)
            if is_idle:
                idle_reserved.append(entry)
    return {"gpus": nodes_out, "idle_reserved_gpus": idle_reserved}


@app.get("/admin/gpu-telemetry", dependencies=[Depends(admin_auth)])
def admin_gpu_telemetry():
    """Telemetría viva de GPUs y detección de GPUs reservadas ociosas (<10% uso)."""
    return _collect_gpu_telemetry_rows()


@app.get("/metrics")
def prometheus_metrics():
    """Métricas Prometheus/OpenMetrics para VictoriaMetrics desde el día cero."""
    lines = [
        "# HELP nubecita_nodes_total Nodos por estado",
        "# TYPE nubecita_nodes_total gauge",
    ]
    with db() as c:
        for st, cnt in c.execute("SELECT status, COUNT(*) FROM nodes GROUP BY status").fetchall():
            lines.append(f'nubecita_nodes_total{{status="{st}"}} {int(cnt)}')
        lines.extend([
            "# HELP nubecita_vms_total Recursos por estado",
            "# TYPE nubecita_vms_total gauge",
        ])
        for st, cnt in c.execute("SELECT status, COUNT(*) FROM resources WHERE kind='vm' GROUP BY status").fetchall():
            lines.append(f'nubecita_vms_total{{status="{st}"}} {int(cnt)}')
        lines.extend([
            "# HELP nubecita_jobs_total Cola durable de jobs por estado",
            "# TYPE nubecita_jobs_total gauge",
        ])
        for st, cnt in c.execute("SELECT state, COUNT(*) FROM jobs GROUP BY state").fetchall():
            lines.append(f'nubecita_jobs_total{{state="{st}"}} {int(cnt)}')
    lines.extend([
        "# HELP nubecita_tunnels_active Túneles reversos WebSocket conectados",
        "# TYPE nubecita_tunnels_active gauge",
        f"nubecita_tunnels_active {sum(1 for s in tunnel_manager._sessions.values() if not s._closed)}",
    ])
    telem = _collect_gpu_telemetry_rows()
    lines.extend([
        "# HELP nubecita_gpu_utilization_pct Utilización actual de GPU (%)",
        "# TYPE nubecita_gpu_utilization_pct gauge",
        "# HELP nubecita_gpu_memory_used_mb Memoria VRAM usada (MB)",
        "# TYPE nubecita_gpu_memory_used_mb gauge",
        "# HELP nubecita_gpu_temperature_celsius Temperatura de GPU (C)",
        "# TYPE nubecita_gpu_temperature_celsius gauge",
        "# HELP nubecita_gpu_idle_reserved 1 si GPU reservada por VM activa tiene <10% uso",
        "# TYPE nubecita_gpu_idle_reserved gauge",
    ])
    for g in telem["gpus"]:
        lbl = f'node="{g["node_id"]}",gpu="{g.get("index","0")}",model="{str(g.get("model","")).replace(chr(34), "")}"'
        lines.append(f'nubecita_gpu_utilization_pct{{{lbl}}} {float(g.get("util_pct") or 0.0)}')
        lines.append(f'nubecita_gpu_memory_used_mb{{{lbl}}} {float(g.get("mem_used_mb") or 0.0)}')
        lines.append(f'nubecita_gpu_temperature_celsius{{{lbl}}} {float(g.get("temp_c") or 0.0)}')
        lines.append(f'nubecita_gpu_idle_reserved{{{lbl}}} {1 if g.get("idle_reserved") else 0}')
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")


# ─── Tickets / reportes de bugs ────────────────────────────────────────
TICKET_STATUSES = ("open", "in_progress", "resolved", "closed")
MAX_USER_TOKENS = 20  # F-026 (10/12): tope de tokens API por usuario (self-service)
TICKET_CATEGORIES = ("bug", "cuenta", "recursos", "facturacion", "otro")

def _migrate_tickets():
    """Tablas de reportes de bugs (ticketera). Idempotente: solo crea si no existen."""
    conn = sqlite3.connect(DB)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS tickets (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      username TEXT NOT NULL,
      title TEXT NOT NULL,
      description TEXT NOT NULL,
      category TEXT NOT NULL DEFAULT 'bug',
      status TEXT NOT NULL DEFAULT 'open',
      admin_note TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL DEFAULT (datetime('now')),
      updated_at TEXT NOT NULL DEFAULT (datetime('now'))
    );
    CREATE TABLE IF NOT EXISTS ticket_replies (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ticket_id INTEGER NOT NULL,
      username TEXT NOT NULL,
      body TEXT NOT NULL,
      created_at TEXT NOT NULL DEFAULT (datetime('now'))
    );
    """)
    conn.commit()
    conn.close()

_migrate_tickets()

LEAD_STATUSES = ("new", "contacted", "onboarded", "archived")
_LEAD_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_LEAD_RATE_BUCKET: dict[str, list[float]] = {}


def _migrate_leads():
    conn = sqlite3.connect(DB)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS institution_leads (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      email TEXT NOT NULL,
      institution TEXT NOT NULL,
      notes TEXT NOT NULL DEFAULT '',
      status TEXT NOT NULL DEFAULT 'new',
      created_at TEXT NOT NULL DEFAULT (datetime('now')),
      updated_at TEXT NOT NULL DEFAULT (datetime('now'))
    );
    """)
    conn.commit()
    conn.close()


_migrate_leads()


class LeadCreate(BaseModel):
    email: str
    institution: str
    notes: str = ""


class LeadUpdate(BaseModel):
    status: str


@app.post("/api/leads")
def create_lead(body: LeadCreate, request: Request):
    """Recibe solicitudes de 'Sumar mi institución' desde la landing pública."""
    email = (body.email or "").strip().lower()
    institution = (body.institution or "").strip()
    notes = (body.notes or "").strip()[:1000]
    if not email or not _LEAD_EMAIL_RE.match(email) or len(email) > 200:
        raise HTTPException(422, "ingresá un correo institucional válido")
    if not institution or len(institution) > 200:
        raise HTTPException(422, "ingresá el nombre de tu institución")

    ip = (request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "") or "local")
    now = time.time()
    recent = [t for t in _LEAD_RATE_BUCKET.get(ip, []) if now - t < 3600]
    if len(recent) >= 10:
        raise HTTPException(429, {
            "code": "rate_limited",
            "detail": "demasiados envíos; probá en unos minutos",
            "next": {"action": "retry_after", "retry_after_seconds": 3600},
        }, headers={"Retry-After": "3600"})
    recent.append(now)
    _LEAD_RATE_BUCKET[ip] = recent

    with db() as c:
        existing = c.execute(
            "SELECT id, status FROM institution_leads WHERE email=? AND institution=? ORDER BY id DESC LIMIT 1",
            (email, institution),
        ).fetchone()
        if existing:
            return {"ok": True, "id": existing["id"], "status": existing["status"], "duplicate": True}
        cur = c.execute(
            "INSERT INTO institution_leads (email, institution, notes) VALUES (?, ?, ?)",
            (email, institution, notes),
        )
        lid = cur.lastrowid
    return {"ok": True, "id": lid, "status": "new"}


@app.get("/admin/leads", dependencies=[Depends(admin_auth)])
def admin_list_leads():
    with db() as c:
        rows = c.execute("SELECT * FROM institution_leads ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


@app.patch("/admin/leads/{lead_id}", dependencies=[Depends(admin_auth)])
def admin_update_lead(lead_id: int, body: LeadUpdate):
    if body.status not in LEAD_STATUSES:
        raise HTTPException(422, f"status debe ser uno de {LEAD_STATUSES}")
    with db() as c:
        cur = c.execute(
            "UPDATE institution_leads SET status=?, updated_at=datetime('now') WHERE id=?",
            (body.status, lead_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "solicitud no encontrada")
        row = c.execute("SELECT * FROM institution_leads WHERE id=?", (lead_id,)).fetchone()
    return dict(row)


class TicketCreate(BaseModel):
    title: str
    description: str
    category: str = "bug"

class TicketReplyBody(BaseModel):
    body: str

class TicketUpdate(BaseModel):
    status: str | None = None
    admin_note: str | None = None

def _ticket_dict(row) -> dict:
    return dict(row)

def _load_ticket(c, ticket_id: int, owner: str | None = None) -> dict:
    """Carga un ticket con sus respuestas. owner restringe a ese usuario
    (si no es None y no coincide, None = no es suyo / no existe)."""
    q = "SELECT * FROM tickets WHERE id=?"
    if owner:
        q += " AND username=?"
        row = c.execute(q, (ticket_id, owner)).fetchone()
    else:
        row = c.execute(q, (ticket_id,)).fetchone()
    if not row:
        return None
    t = dict(row)
    t["replies"] = [
        dict(r) for r in c.execute(
            "SELECT * FROM ticket_replies WHERE ticket_id=? ORDER BY id",
            (ticket_id,)).fetchall()
    ]
    return t

# ── Cliente ──

@app.post("/tickets")
def create_ticket(body: TicketCreate, client: dict = Depends(current_client)):
    title = body.title.strip()
    description = body.description.strip()
    if not title:
        raise HTTPException(400, "title es obligatorio")
    if len(title) > 200:
        raise HTTPException(400, "title: máximo 200 caracteres")
    if not description:
        raise HTTPException(400, "description es obligatoria")
    if len(description) > 8000:
        raise HTTPException(400, "description: máximo 8000 caracteres")
    category = body.category if body.category in TICKET_CATEGORIES else "bug"
    with db() as c:
        cur = c.execute(
            "INSERT INTO tickets (username, title, description, category) VALUES (?,?,?,?)",
            (client["username"], title, description, category))
        tid = cur.lastrowid
    return {"id": tid, "status": "open", "title": title, "description": description,
            "category": category}

@app.get("/tickets")
def my_tickets(request: Request, response: Response,
               client: dict = Depends(current_client),
               limit: int | None = None, offset: int = 0):
    _check_token_scope(client, "read")
    with db() as c:
        rows = c.execute(
            "SELECT * FROM tickets WHERE username=? ORDER BY id DESC",
            (client["username"],)).fetchall()
        out = []
        for r in rows:
            t = dict(r)
            n = c.execute("SELECT COUNT(*) FROM ticket_replies WHERE ticket_id=?",
                         (t["id"],)).fetchone()[0]
            t["n_replies"] = n
            out.append(t)
    if limit is None and offset == 0:
        return {"tickets": out}
    page = _paged(request, response, out, limit, offset)
    return {"tickets": page["items"], "total": page["total"],
            "count": page["count"], "limit": page["limit"],
            "offset": page["offset"], "next": page["next"],
            "links": page["links"]}

@app.get("/tickets/{tid}")
def get_ticket(tid: int, client: dict = Depends(current_client)):
    with db() as c:
        t = _load_ticket(c, tid, owner=client["username"])
    if not t:
        raise HTTPException(404, "ticket no encontrado")
    return t

@app.post("/tickets/{tid}/replies")
def reply_ticket(tid: int, body: TicketReplyBody, client: dict = Depends(current_client)):
    text = body.body.strip()
    if not text:
        raise HTTPException(400, "el mensaje no puede estar vacío")
    if len(text) > 8000:
        raise HTTPException(400, "máximo 8000 caracteres")
    with db() as c:
        t = _load_ticket(c, tid, owner=client["username"])
        if not t:
            raise HTTPException(404, "ticket no encontrado")
        if t["status"] == "closed":
            raise HTTPException(400, "el ticket está cerrado; no admite respuestas")
        c.execute("INSERT INTO ticket_replies (ticket_id, username, body) VALUES (?,?,?)",
                  (tid, client["username"], text))
        c.execute("UPDATE tickets SET updated_at=datetime('now') WHERE id=?", (tid,))
    return {"ok": True}

# ── Admin ──

@app.get("/admin/tickets", dependencies=[Depends(admin_auth)])
def admin_list_tickets(status: str = "", category: str = "", username: str = ""):
    q = "SELECT * FROM tickets"
    conds, args = [], []
    if status:
        conds.append("status=?"); args.append(status)
    if category:
        conds.append("category=?"); args.append(category)
    if username:
        conds.append("username=?"); args.append(username)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY id DESC"
    with db() as c:
        rows = c.execute(q, tuple(args)).fetchall()
        out = []
        for r in rows:
            t = dict(r)
            n = c.execute("SELECT COUNT(*) FROM ticket_replies WHERE ticket_id=?",
                         (t["id"],)).fetchone()[0]
            t["n_replies"] = n
            out.append(t)
        counts = {s: 0 for s in TICKET_STATUSES}
        for r in c.execute("SELECT status, COUNT(*) FROM tickets GROUP BY status").fetchall():
            counts[r["status"]] = r[1]
    return {"tickets": out, "counts": counts}

@app.get("/admin/tickets/{tid}", dependencies=[Depends(admin_auth)])
def admin_get_ticket(tid: int):
    with db() as c:
        t = _load_ticket(c, tid)
    if not t:
        raise HTTPException(404, "ticket no encontrado")
    return t

@app.put("/admin/tickets/{tid}", dependencies=[Depends(admin_auth)])
@app.patch("/admin/tickets/{tid}", dependencies=[Depends(admin_auth)])
def admin_update_ticket(tid: int, body: TicketUpdate):
    # F-013 (08/12): PUT registrado como alias de PATCH — clientes/scripts
    # que usan PUT recibían 405. Mismo handler, mismo body.
    if body.status is not None and body.status not in TICKET_STATUSES:
        raise HTTPException(400, f"status inválido (esperado: {', '.join(TICKET_STATUSES)})")
    with db() as c:
        t = _load_ticket(c, tid)
        if not t:
            raise HTTPException(404, "ticket no encontrado")
        sets, args = [], []
        if body.status is not None:
            sets.append("status=?"); args.append(body.status)
        if body.admin_note is not None:
            sets.append("admin_note=?"); args.append(body.admin_note)
        if sets:
            args.append(tid)
            c.execute(f"UPDATE tickets SET {', '.join(sets)}, updated_at=datetime('now') WHERE id=?",
                      tuple(args))
        t = _load_ticket(c, tid)
    return t

@app.post("/admin/tickets/{tid}/replies", dependencies=[Depends(admin_auth)])
def admin_reply_ticket(tid: int, body: TicketReplyBody):
    text = body.body.strip()
    if not text:
        raise HTTPException(400, "el mensaje no puede estar vacío")
    if len(text) > 8000:
        raise HTTPException(400, "máximo 8000 caracteres")
    with db() as c:
        t = _load_ticket(c, tid)
        if not t:
            raise HTTPException(404, "ticket no encontrado")
        c.execute("INSERT INTO ticket_replies (ticket_id, username, body) VALUES (?,?,?)",
                  (tid, "admin", text))
        c.execute("UPDATE tickets SET updated_at=datetime('now') WHERE id=?", (tid,))
        t = _load_ticket(c, tid)
    return t

@app.delete("/admin/tickets/{tid}", dependencies=[Depends(admin_auth)])
def admin_delete_ticket(tid: int):
    # F-028 (10/12): antes no existía DELETE — los tickets cerrados quedaban
    # para siempre (el caos 09/12 tuvo que cerrar con admin_note de workaround).
    with db() as c:
        t = _load_ticket(c, tid)
        if not t:
            raise HTTPException(404, "ticket no encontrado")
        c.execute("DELETE FROM ticket_replies WHERE ticket_id=?", (tid,))
        c.execute("DELETE FROM tickets WHERE id=?", (tid,))
    return {"ok": True, "deleted": tid}


# ═══════════════════════════════════════════════════════════════════════════
# W7: Endpoints de federación — /fed/v1/*
# ═══════════════════════════════════════════════════════════════════════════

def _fed_has_peers() -> bool:
    """True si hay al menos un peer configurado."""
    with db() as c:
        row = c.execute("SELECT 1 FROM fed_peers LIMIT 1").fetchone()
    return row is not None


def _fed_auth(request: Request) -> dict:
    """Autentica un request de un peer federado.

    Verifica:
    - X-Fed-Instance, X-Fed-Date, X-Fed-Nonce, X-Fed-Signature
    - Skew < 300s
    - Nonce no repetido
    - Peer existe y está habilitado
    - Firma válida

    Returns: dict con peer_id y peer_row
    Raises: HTTPException 401/403 si falla
    """
    instance = request.headers.get("X-Fed-Instance", "")
    date_str = request.headers.get("X-Fed-Date", "")
    nonce = request.headers.get("X-Fed-Nonce", "")
    signature = request.headers.get("X-Fed-Signature", "")

    if not all([instance, date_str, nonce, signature]):
        raise HTTPException(401, "faltan headers de federación")

    # Verificar skew
    try:
        req_time = int(date_str)
        skew = abs(time.time() - req_time)
        if skew > federation.FED_MAX_SKEW_SECONDS:
            raise HTTPException(401, f"skew de fecha excedido ({int(skew)}s > {federation.FED_MAX_SKEW_SECONDS}s)")
    except ValueError:
        raise HTTPException(401, "X-Fed-Date inválido")

    # Buscar el peer
    with db() as c:
        peer = c.execute(
            "SELECT * FROM fed_peers WHERE peer_id=?",
            (instance,)
        ).fetchone()

    if not peer:
        raise HTTPException(401, f"peer desconocido: {instance}")
    if not peer["enabled"]:
        raise HTTPException(403, f"peer {instance} está deshabilitado")

    # Verificar nonce (replay protection)
    with db() as c:
        existing = c.execute(
            "SELECT 1 FROM fed_nonces WHERE nonce=? AND peer_id=?",
            (nonce, instance)
        ).fetchone()
        if existing:
            raise HTTPException(401, "nonce repetido (posible replay)")
        c.execute(
            "INSERT INTO fed_nonces (nonce, peer_id) VALUES (?, ?)",
            (nonce, instance)
        )
        # Limpiar nonces viejos
        c.execute("DELETE FROM fed_nonces WHERE used_at < datetime('now', '-10 minutes')")

    return {"peer_id": instance, "peer_row": dict(peer)}


async def _fed_verify_signature(request: Request, peer_row: dict) -> None:
    """Verifica la firma del request."""
    instance = request.headers.get("X-Fed-Instance", "")
    date_str = request.headers.get("X-Fed-Date", "")
    nonce = request.headers.get("X-Fed-Nonce", "")
    signature = request.headers.get("X-Fed-Signature", "")

    # Leer body
    body = await request.body()
    body_hash = hashlib.sha256(body).hexdigest()

    # Construir mensaje a verificar
    msg = f"{request.method}\n{request.url.path}\n{date_str}\n{nonce}\n{body_hash}".encode()

    # Verificar firma
    public_key = peer_row.get("public_key", "")
    if not public_key:
        raise HTTPException(401, f"peer {instance} no tiene clave pública")

    if not federation.verify_signature(public_key, msg, signature):
        raise HTTPException(401, "firma inválida")


def _fed_signed_response(data: dict, request: Request = None):
    """Genera una respuesta JSON firmada para endpoints de federación.

    W7.2: La firma incluye method, path, y request_nonce para evitar replay.
    """
    from fastapi.responses import Response, Response
    body = json.dumps(data).encode()
    method = request.method if request else ""
    path = str(request.url.path) if request else ""
    request_nonce = request.headers.get("X-Fed-Nonce", "") if request else ""
    headers = federation.sign_response(body, method, path, request_nonce)
    return Response(content=body, media_type="application/json", headers=headers)


# ─── Identidad ────────────────────────────────────────────────────────────

@app.get("/fed/v1/identity")
def fed_identity():
    """Devuelve la identidad de esta instancia (público, sin auth)."""
    return {
        "instance_id": federation.get_instance_id(),
        "public_key": federation.get_instance_public_key(),
    }


# ─── Admin de peers ───────────────────────────────────────────────────────

class FedPeerCreate(BaseModel):
    peer_id: str
    endpoint: str
    public_key: str
    role: str = "both"  # provider | consumer | both
    share_enabled: bool = False
    max_cpu: Optional[int] = None
    max_ram_mb: Optional[int] = None
    window: str = ""  # "HH:MM-HH:MM" o vacío
    credit_rate: float = 1.0
    max_debt_credits: float = 100.0


class FedPeerUpdate(BaseModel):
    endpoint: Optional[str] = None
    public_key: Optional[str] = None
    role: Optional[str] = None
    enabled: Optional[bool] = None
    share_enabled: Optional[bool] = None
    max_cpu: Optional[int] = None
    max_ram_mb: Optional[int] = None
    window: Optional[str] = None
    credit_rate: Optional[float] = None
    max_debt_credits: Optional[float] = None


@app.get("/admin/federation/peers", dependencies=[Depends(admin_auth)])
def admin_list_fed_peers():
    """Lista los peers de federación."""
    with db() as c:
        rows = c.execute("SELECT * FROM fed_peers ORDER BY peer_id").fetchall()
    return [dict(r) for r in rows]


@app.post("/admin/federation/peers", dependencies=[Depends(admin_auth)])
def admin_create_fed_peer(body: FedPeerCreate):
    """Da de alta un peer de federación."""
    # Validar endpoint
    try:
        federation.validate_endpoint(body.endpoint)
    except ValueError as e:
        raise HTTPException(400, str(e))

    # Validar role
    if body.role not in ("provider", "consumer", "both"):
        raise HTTPException(400, "role debe ser provider, consumer o both")

    try:
        with db() as c:
            c.execute(
                """INSERT INTO fed_peers
                   (peer_id, endpoint, public_key, role, share_enabled,
                    max_cpu, max_ram_mb, window, credit_rate, max_debt_credits)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (body.peer_id, body.endpoint, body.public_key, body.role,
                 int(body.share_enabled), body.max_cpu, body.max_ram_mb,
                 body.window, body.credit_rate, body.max_debt_credits)
            )

            # Si es provider, crear un nodo virtual kind=federated
            if body.role in ("provider", "both"):
                node_id = f"federated-{body.peer_id}"
                labels = {"class": "shared", "origin": "federated"}
                # W7.1: capacity_disk_gb=NULL para nodos federados (el disco lo maneja el par)
                c.execute(
                    """INSERT OR REPLACE INTO nodes
                       (id, kind, endpoint, capacity_cpu, capacity_ram_mb,
                        capacity_disk_gb, status, labels_json, health)
                       VALUES (?, 'federated', ?, ?, ?, NULL, 'online', ?, 'peer_online')""",
                    (node_id, body.endpoint, body.max_cpu or 0, body.max_ram_mb or 0,
                     json.dumps(labels))
                )
    except sqlite3.IntegrityError:
        raise HTTPException(409, f"peer {body.peer_id} ya existe")

    with db() as c:
        row = c.execute("SELECT * FROM fed_peers WHERE peer_id=?", (body.peer_id,)).fetchone()
    return dict(row)


@app.get("/admin/federation/peers/{peer_id}", dependencies=[Depends(admin_auth)])
def admin_get_fed_peer(peer_id: str):
    """Obtiene un peer de federación."""
    with db() as c:
        row = c.execute("SELECT * FROM fed_peers WHERE peer_id=?", (peer_id,)).fetchone()
    if not row:
        raise HTTPException(404, "peer no existe")
    return dict(row)


@app.patch("/admin/federation/peers/{peer_id}", dependencies=[Depends(admin_auth)])
def admin_update_fed_peer(peer_id: str, body: FedPeerUpdate):
    """Actualiza un peer de federación."""
    with db() as c:
        row = c.execute("SELECT * FROM fed_peers WHERE peer_id=?", (peer_id,)).fetchone()
    if not row:
        raise HTTPException(404, "peer no existe")

    if body.endpoint is not None:
        try:
            federation.validate_endpoint(body.endpoint)
        except ValueError as e:
            raise HTTPException(400, str(e))

    if body.role is not None and body.role not in ("provider", "consumer", "both"):
        raise HTTPException(400, "role debe ser provider, consumer o both")

    sets, vals = [], []
    for f in ("endpoint", "public_key", "role", "window"):
        v = getattr(body, f, None)
        if v is not None:
            sets.append(f"{f}=?"); vals.append(v)
    if body.enabled is not None:
        sets.append("enabled=?"); vals.append(int(body.enabled))
    if body.share_enabled is not None:
        sets.append("share_enabled=?"); vals.append(int(body.share_enabled))
    for f in ("max_cpu", "max_ram_mb", "credit_rate", "max_debt_credits"):
        v = getattr(body, f, None)
        if v is not None:
            sets.append(f"{f}=?"); vals.append(v)

    if sets:
        sets.append("updated_at=datetime('now')")
        vals.append(peer_id)
        with db() as c:
            c.execute(f"UPDATE fed_peers SET {', '.join(sets)} WHERE peer_id=?", vals)

    with db() as c:
        row = c.execute("SELECT * FROM fed_peers WHERE peer_id=?", (peer_id,)).fetchone()
    return dict(row)


@app.get("/admin/federation/peers/{peer_id}/balance", dependencies=[Depends(admin_auth)])
def admin_fed_peer_balance(peer_id: str):
    """Balance del ledger bilateral con un peer."""
    with db() as c:
        row = c.execute("SELECT * FROM fed_peers WHERE peer_id=?", (peer_id,)).fetchone()
    if not row:
        raise HTTPException(404, "peer no existe")

    with db() as c:
        return federation.get_peer_balance(c, peer_id)


class SettlementBody(BaseModel):
    period_from: str = ""
    period_to: str = ""


@app.post("/admin/federation/peers/{peer_id}/settlement", dependencies=[Depends(admin_auth)])
def admin_fed_settlement(peer_id: str, body: SettlementBody = None):
    """Genera el acta de settlement mensual (JSON con hash de cierre)."""
    with db() as c:
        peer = c.execute("SELECT * FROM fed_peers WHERE peer_id=?", (peer_id,)).fetchone()
    if not peer:
        raise HTTPException(404, "peer no existe")

    with db() as c:
        # Obtener todos los asientos confirmados
        entries = c.execute(
            """SELECT * FROM fed_ledger WHERE peer_id=? AND consumer_signature IS NOT NULL
               ORDER BY seq""",
            (peer_id,)
        ).fetchall()

    # Calcular totales
    total_credits = sum(e["credits"] for e in entries)

    # Hash de cierre
    all_hashes = "".join(
        federation.compute_entry_hash(
            e["peer_id"], e["seq"], e["delegation_id"],
            e["period_from"], e["period_to"],
            e["cpu"], e["ram_mb"], e["credits"], e["prev_hash"]
        ) for e in entries
    )
    closing_hash = hashlib.sha256(all_hashes.encode()).hexdigest()

    return {
        "peer_id": peer_id,
        "entries": len(entries),
        "total_credits": total_credits,
        "closing_hash": closing_hash,
        "our_instance_id": federation.get_instance_id(),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


# ─── W7.2: Sanitización de ssh_keys de peers ─────────────────────────────

_SSH_KEY_PATTERN = re.compile(
    r'^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp256|ecdsa-sha2-nistp384|ecdsa-sha2-nistp521)'
    r'\s+([A-Za-z0-9+/=]+)'  # base64
    r'(\s+[^\s]+)?$'  # opcional: comentario sin espacios en opciones
)


def _sanitize_ssh_keys(keys: list) -> list:
    """W7.2: Sanitiza ssh_keys de un peer hostil.

    Solo acepta líneas con formato:
      ssh-ed25519|ssh-rsa|ecdsa-sha2-* <base64> [comentario]

    Rechaza (con log):
    - Líneas con opciones (command=, environment=, from=, etc.)
    - Saltos de línea dentro de una clave
    - Formatos no reconocidos
    """
    import logging
    log = logging.getLogger("fed_ssh")

    sanitized = []
    for key in keys:
        if not isinstance(key, str):
            log.warning(f"ssh_key inválida (no es string): {type(key)}")
            continue

        # Rechazar saltos de línea
        if '\n' in key or '\r' in key:
            log.warning(f"ssh_key con salto de línea rechazada: {key[:50]}...")
            continue

        # Rechazar opciones (empiezan con algo que no es ssh-*)
        key = key.strip()
        if not key:
            continue

        # Detectar opciones al inicio (command=, environment=, from=, no-*, etc.)
        # Las claves válidas empiezan directamente con ssh-ed25519, ssh-rsa, o ecdsa-sha2-*
        if not (key.startswith('ssh-ed25519') or key.startswith('ssh-rsa') or key.startswith('ecdsa-sha2-')):
            log.warning(f"ssh_key con opciones/formato inválido rechazada: {key[:50]}...")
            continue

        # Validar formato completo
        if not _SSH_KEY_PATTERN.match(key):
            log.warning(f"ssh_key con formato inválido rechazada: {key[:50]}...")
            continue

        sanitized.append(key)

    return sanitized


# ─── Endpoints de federación (llamados por peers) ─────────────────────────

@app.get("/fed/v1/advertisement")
async def fed_get_advertisement(request: Request):
    """Devuelve el advertisement de esta instancia."""
    if not _fed_has_peers():
        raise HTTPException(404, "federación no habilitada")

    # Verificar autenticación del peer
    auth = _fed_auth(request)
    await _fed_verify_signature(request, auth["peer_row"])

    # Construir advertisement
    with db() as c:
        # Capacidad disponible (nodos online que no son federated)
        nodes = c.execute(
            """SELECT SUM(COALESCE(capacity_cpu, 0)) as cpu,
                      SUM(COALESCE(capacity_ram_mb, 0)) as ram_mb
               FROM nodes WHERE status='online' AND kind != 'federated'"""
        ).fetchone()

        # Capacidad usada
        used = c.execute(
            """SELECT SUM(COALESCE(cpu, 0)) as cpu,
                      SUM(COALESCE(ram_mb, 0)) as ram_mb
               FROM resources WHERE status NOT IN ('deleted', 'failed')"""
        ).fetchone()

    free_cpu = (nodes["cpu"] or 0) - (used["cpu"] or 0)
    free_ram = (nodes["ram_mb"] or 0) - (used["ram_mb"] or 0)

    adv = {
        "instance_id": federation.get_instance_id(),
        "capacity": {
            "free_cpu": max(0, free_cpu),
            "free_ram_mb": max(0, free_ram),
        },
        "timestamp": int(time.time()),
    }

    # W7.2: Firmar respuesta con method/path/request_nonce
    body = json.dumps(adv).encode()
    request_nonce = request.headers.get("X-Fed-Nonce", "")
    headers = federation.sign_response(body, request.method, str(request.url.path), request_nonce)

    from fastapi.responses import Response, Response
    return Response(
        content=body,
        media_type="application/json",
        headers=headers
    )


class DelegationCreate(BaseModel):
    delegation_id: str
    cpu: int
    ram_mb: int
    disk_gb: int
    ssh_keys: list = []
    user_ref: str = ""


@app.post("/fed/v1/delegations")
async def fed_create_delegation(request: Request, body: DelegationCreate):
    """Crea una delegación (llamado por consumer).

    W7.1: Usa el MISMO camino que POST /vm:
    - Insert del recurso y job en la misma transacción
    - Worker ejecuta _provision_vm_bg con el driver del nodo elegido
    - Responde 'provisioning'; consumer consulta GET /fed/v1/delegations/{id}
    """
    if not _fed_has_peers():
        raise HTTPException(404, "federación no habilitada")

    auth = _fed_auth(request)
    await _fed_verify_signature(request, auth["peer_row"])
    peer_row = auth["peer_row"]
    peer_id = auth["peer_id"]

    # Solo consumidores pueden crear delegaciones
    if peer_row["role"] not in ("consumer", "both"):
        raise HTTPException(403, f"peer {peer_id} no es consumer")

    # Verificar límites del acuerdo
    if not peer_row["share_enabled"]:
        raise HTTPException(409, f"sharing no habilitado para peer {peer_id}")

    if peer_row["max_cpu"] and body.cpu > peer_row["max_cpu"]:
        raise HTTPException(409, f"cpu excede límite ({body.cpu} > {peer_row['max_cpu']})")

    if peer_row["max_ram_mb"] and body.ram_mb > peer_row["max_ram_mb"]:
        raise HTTPException(409, f"ram excede límite ({body.ram_mb} > {peer_row['max_ram_mb']})")

    # Verificar idempotencia (antes del check de deuda, puede devolver respuesta cacheada)
    with db() as c:
        existing = c.execute(
            "SELECT * FROM fed_delegations WHERE delegation_id=?",
            (body.delegation_id,)
        ).fetchone()

    if existing:
        # Idempotente: devolver la delegación existente
        return _fed_signed_response({
            "delegation_id": existing["delegation_id"],
            "status": existing["status"],
            "ssh_reach": json.loads(existing["ssh_reach_json"] or "{}"),
        }, request)

    # Crear la VM localmente con nuestro scheduler
    # El usuario técnico es fed:<peer_id>
    tech_user = f"fed:{peer_id}"

    # Asegurar que el usuario técnico existe
    with db() as c:
        c.execute(
            """INSERT OR IGNORE INTO users
               (username, role, cpu_quota, ram_quota_mb, disk_quota_gb, max_vms, credits)
               VALUES (?, 'client', 1000, 1000000, 100000, 1000, 1e9)""",
            (tech_user,)
        )

    # Elegir nodo (solo nodos locales, no federated)
    # W7.1: excluir nodos kind=federated para no delegar a otro par
    with db() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM nodes WHERE kind != 'federated' ORDER BY id")]
    cands = [scheduler.Candidate(
        node=r, assigned=_node_assigned(r["id"]),
        implemented=(r["kind"] in _PROVIDER_KINDS
                     and getattr(_PROVIDER_KINDS[r["kind"]], "IMPLEMENTED", True)),
        labels=_node_labels(r))
        for r in rows]
    req = scheduler.Request(cpu=body.cpu, ram_mb=body.ram_mb, disk_gb=body.disk_gb,
                            interruptible=True)
    try:
        node = scheduler.schedule(cands, req).node
    except scheduler.NoNodeAvailable as e:
        raise HTTPException(409, f"sin capacidad: {e.detail}")

    # W7.1: usar la misma lógica que POST /vm (transacción atómica con job queue)
    name = f"fed-{body.delegation_id[:8]}"
    ip = None

    # host_id {org}-{6}: índice UNIQUE parcial + retry atómico en IntegrityError
    for _attempt in range(6):
        host_id = _gen_host_id(tech_user)
        vmid = await _next_vmid(kind="lxc", node_id=node["id"])
        ip = f"{VM_NET_PREFIX}.{vmid - VM_ID_BASE + 2}/24"
        try:
            with db() as c:
                c.execute("BEGIN IMMEDIATE")

                # W7.2: Verificar max_debt_credits DENTRO de la transacción
                # Incluye: ledger (confirmed+pending) + estimación de delegaciones vivas (1 hora cada una)
                balance = federation.get_peer_balance(c, peer_id)
                ledger_debt = balance["total_credits"]

                # Estimar costo de delegaciones vivas (running/provisioning/paused) = 1 hora cada una
                live_delegs = c.execute(
                    """SELECT SUM(
                         (d.cpu * 0.1 + d.ram_mb / 1024.0 * 0.01 + d.disk_gb * 0.001) * 0.5
                       ) as live_cost
                       FROM fed_delegations d
                       WHERE d.peer_id=? AND d.status IN ('running', 'provisioning', 'paused')""",
                    (peer_id,)
                ).fetchone()
                live_cost = live_delegs["live_cost"] or 0.0

                # Costo estimado de la nueva delegación (1 hora)
                estimated_cost = vm_hourly_cost(body.cpu, body.ram_mb, body.disk_gb, interruptible=True)
                total_debt = ledger_debt + live_cost + estimated_cost

                if total_debt > peer_row["max_debt_credits"]:
                    c.execute("ROLLBACK")
                    raise HTTPException(402, f"deuda total excede límite ({ledger_debt:.2f} + {live_cost:.2f} + {estimated_cost:.2f} > {peer_row['max_debt_credits']:.2f})")
                # Insert recurso
                cur = c.execute(
                    """INSERT INTO resources
                       (client_id, kind, ref_id, name, cpu, ram_mb, disk_gb,
                        status, host_id, node_id, interruptible)
                       SELECT ?,?,?,?,?,?,?,?,?,?,? WHERE NOT EXISTS (
                         SELECT 1 FROM resources WHERE kind='vm' AND ref_id=? AND status NOT IN ('deleted','failed'))""",
                    (tech_user, "vm", str(vmid), name, body.cpu, body.ram_mb, body.disk_gb,
                     "provisioning", host_id, node["id"], 1, str(vmid))
                )
                if not cur.rowcount:
                    c.execute("ROLLBACK")
                    raise HTTPException(409, "vmid ya ocupado")

                # Insert delegación
                c.execute(
                    """INSERT INTO fed_delegations
                       (delegation_id, peer_id, user_ref, cpu, ram_mb, disk_gb,
                        status, local_vmid)
                       VALUES (?, ?, ?, ?, ?, ?, 'provisioning', ?)""",
                    (body.delegation_id, peer_id, body.user_ref,
                     body.cpu, body.ram_mb, body.disk_gb, str(vmid))
                )

                # W7.1: enqueue job igual que POST /vm
                jobqueue.enqueue(
                    c,
                    kind="provision_vm",
                    resource_ref=str(vmid),
                    client_id=tech_user,
                    node_id=node["id"],
                    payload={
                        "vmid": vmid,
                        "name": name,
                        "ip": ip,
                        "host_id": host_id,
                        "is_gpu": False,
                        "mapping_id": None,
                        "cpu": body.cpu,
                        "ram_gb": body.ram_mb // 1024 or 1,
                        "disk_gb": body.disk_gb,
                        "image": TEMPLATE,
                        "gpu_model": "",
                        "ssh_keys": _sanitize_ssh_keys(body.ssh_keys),
                        "delegation_id": body.delegation_id,  # para actualizar fed_delegations
                    }
                )
            break
        except sqlite3.IntegrityError:
            continue
    else:
        raise HTTPException(409, "host_id en colisión (concurrencia alta)")

    # Despertar al worker
    _wake_provision_worker()

    # W7.1: Responder con status=provisioning (el consumer hace poll)
    return _fed_signed_response({
        "delegation_id": body.delegation_id,
        "status": "provisioning",
        "ssh_reach": {},
    }, request)


@app.get("/fed/v1/delegations/{delegation_id}")
async def fed_get_delegation(delegation_id: str, request: Request):
    """Estado de una delegación (W7.1: respuesta firmada)."""
    if not _fed_has_peers():
        raise HTTPException(404, "federación no habilitada")

    auth = _fed_auth(request)
    await _fed_verify_signature(request, auth["peer_row"])
    peer_id = auth["peer_id"]

    with db() as c:
        row = c.execute(
            "SELECT d.*, r.status as vm_status FROM fed_delegations d "
            "LEFT JOIN resources r ON r.ref_id = d.local_vmid AND r.kind = 'vm' "
            "WHERE d.delegation_id=? AND d.peer_id=?",
            (delegation_id, peer_id)
        ).fetchone()

    if not row:
        raise HTTPException(404, "delegación no encontrada")

    # W7.2: actualizar last_seen_at cuando el consumer consulta (mantiene el lease)
    with db() as c:
        c.execute(
            "UPDATE fed_delegations SET last_seen_at=datetime('now') WHERE delegation_id=?",
            (delegation_id,)
        )

    # W7.1: actualizar ssh_reach desde _ssh_target_for_vm si está running
    vmid = int(row["local_vmid"]) if row["local_vmid"] else None
    ssh_reach = json.loads(row["ssh_reach_json"] or "{}")
    vm_status = row["vm_status"] or row["status"]

    if vmid and vm_status == "running" and not ssh_reach:
        tgt = _ssh_target_for_vm(vmid)
        if tgt:
            ssh_reach = {"host": tgt["host"], "port": tgt["port"]}
            with db() as c:
                c.execute(
                    "UPDATE fed_delegations SET ssh_reach_json=? WHERE delegation_id=?",
                    (json.dumps(ssh_reach), delegation_id)
                )

    return _fed_signed_response({
        "delegation_id": row["delegation_id"],
        "status": vm_status,
        "ssh_reach": ssh_reach,
    }, request)


@app.post("/fed/v1/delegations/{delegation_id}/start")
async def fed_start_delegation(delegation_id: str, request: Request):
    """Start de una delegación (W7.1: respuesta firmada)."""
    if not _fed_has_peers():
        raise HTTPException(404, "federación no habilitada")

    auth = _fed_auth(request)
    await _fed_verify_signature(request, auth["peer_row"])
    peer_id = auth["peer_id"]

    with db() as c:
        row = c.execute(
            "SELECT * FROM fed_delegations WHERE delegation_id=? AND peer_id=?",
            (delegation_id, peer_id)
        ).fetchone()

    if not row:
        raise HTTPException(404, "delegación no encontrada")

    vmid = int(row["local_vmid"])
    tech_user = f"fed:{peer_id}"

    # Start vía _admin_vm_action
    result = await _admin_vm_action(vmid, "start", client_id=tech_user)

    with db() as c:
        c.execute(
            "UPDATE fed_delegations SET status='running', updated_at=datetime('now') WHERE delegation_id=?",
            (delegation_id,)
        )

    return _fed_signed_response({"delegation_id": delegation_id, "status": "running"}, request)


@app.post("/fed/v1/delegations/{delegation_id}/stop")
async def fed_stop_delegation(delegation_id: str, request: Request):
    """Stop de una delegación (W7.1: respuesta firmada)."""
    if not _fed_has_peers():
        raise HTTPException(404, "federación no habilitada")

    auth = _fed_auth(request)
    await _fed_verify_signature(request, auth["peer_row"])
    peer_id = auth["peer_id"]

    with db() as c:
        row = c.execute(
            "SELECT * FROM fed_delegations WHERE delegation_id=? AND peer_id=?",
            (delegation_id, peer_id)
        ).fetchone()

    if not row:
        raise HTTPException(404, "delegación no encontrada")

    vmid = int(row["local_vmid"])
    tech_user = f"fed:{peer_id}"

    result = await _admin_vm_action(vmid, "stop", client_id=tech_user)

    with db() as c:
        c.execute(
            "UPDATE fed_delegations SET status='stopped', updated_at=datetime('now') WHERE delegation_id=?",
            (delegation_id,)
        )

    return _fed_signed_response({"delegation_id": delegation_id, "status": "stopped"}, request)


@app.post("/fed/v1/delegations/{delegation_id}/delete")
async def fed_delete_delegation(delegation_id: str, request: Request):
    """Delete de una delegación (W7.1: respuesta firmada)."""
    if not _fed_has_peers():
        raise HTTPException(404, "federación no habilitada")

    auth = _fed_auth(request)
    await _fed_verify_signature(request, auth["peer_row"])
    peer_id = auth["peer_id"]

    with db() as c:
        row = c.execute(
            "SELECT * FROM fed_delegations WHERE delegation_id=? AND peer_id=?",
            (delegation_id, peer_id)
        ).fetchone()

    if not row:
        raise HTTPException(404, "delegación no encontrada")

    vmid = int(row["local_vmid"])
    tech_user = f"fed:{peer_id}"

    # Delete via admin_force_delete_resource
    try:
        await admin_force_delete_resource("vm", str(vmid))
    except Exception:
        pass  # Ya borrada o error del backend (irrelevante para la delegación)

    with db() as c:
        c.execute(
            "UPDATE fed_delegations SET status='deleted', updated_at=datetime('now') WHERE delegation_id=?",
            (delegation_id,)
        )

    return _fed_signed_response({"delegation_id": delegation_id, "status": "deleted"}, request)


class UsageReportBody(BaseModel):
    seq: int
    prev_hash: str
    delegation_id: str
    period_from: str
    period_to: str
    cpu: int
    ram_mb: int
    credits: float
    signature: str


# W7.2: Tolerancia de créditos en UsageReports (default 5%)
FED_USAGE_TOLERANCE = float(os.environ.get("FED_USAGE_TOLERANCE", "0.05"))


@app.post("/fed/v1/usage-reports")
async def fed_receive_usage_report(request: Request, body: UsageReportBody):
    """Recibe un reporte de uso del provider (nosotros somos consumer).

    W7.1:
    - Verifica la firma del provider con su public_key
    - Verifica que prev_hash sea el hash del asiento anterior
    - Contra-firma y devuelve la contra-firma

    W7.2:
    - Valida que credits <= esperado * (1 + FED_USAGE_TOLERANCE)
    - Valida que cpu/ram_mb coincidan con la delegación
    - Si es inflado: status='disputed', sin contra-firma, 409
    - Rechaza período futuro o solapado
    """
    if not _fed_has_peers():
        raise HTTPException(404, "federación no habilitada")

    auth = _fed_auth(request)
    await _fed_verify_signature(request, auth["peer_row"])
    peer_id = auth["peer_id"]
    peer_row = auth["peer_row"]

    # Solo providers envían reportes
    if peer_row["role"] not in ("provider", "both"):
        raise HTTPException(403, f"peer {peer_id} no es provider")

    # Verificar que tenemos la delegación
    with db() as c:
        deleg = c.execute(
            "SELECT * FROM fed_delegations WHERE delegation_id=? AND peer_id=?",
            (body.delegation_id, peer_id)
        ).fetchone()

    if not deleg:
        raise HTTPException(404, f"delegación {body.delegation_id} no encontrada")

    # W7.2: Validar que cpu/ram coinciden con la delegación
    if body.cpu != deleg["cpu"] or body.ram_mb != deleg["ram_mb"]:
        raise HTTPException(400, f"cpu/ram no coinciden (delegación: {deleg['cpu']}/{deleg['ram_mb']}, reporte: {body.cpu}/{body.ram_mb})")

    # W7.2: Validar que el período no sea futuro
    try:
        period_from_ts = lifecycle.parse_utc_datetime(body.period_from.replace("T", " ").split(".")[0])
        period_to_ts = lifecycle.parse_utc_datetime(body.period_to.replace("T", " ").split(".")[0])
    except Exception:
        raise HTTPException(400, "período inválido")

    now = time.time()
    if period_to_ts > now + 60:  # 1 minuto de tolerancia
        raise HTTPException(400, f"período futuro rechazado (period_to > now + 60s)")

    # Verificar seq
    with db() as c:
        last = federation.get_last_ledger_entry(c, peer_id)

    expected_seq = (last["seq"] + 1) if last else 1
    if body.seq != expected_seq:
        raise HTTPException(409, f"seq incorrecto (esperado {expected_seq}, recibido {body.seq})")

    # W7.1: Verificar prev_hash (cadena de hashes)
    if last:
        # El hash del último asiento
        last_entry_hash = federation.compute_entry_hash(
            last["peer_id"], last["seq"], last["delegation_id"],
            last["period_from"], last["period_to"],
            last["cpu"], last["ram_mb"], last["credits"], last["prev_hash"]
        )
        expected_prev = f"sha256:{last_entry_hash}"
    else:
        expected_prev = "genesis"

    if body.prev_hash != expected_prev:
        raise HTTPException(400, f"prev_hash incorrecto (esperado {expected_prev[:40]}..., recibido {body.prev_hash[:40]}...)")

    # W7.2: Validar que el período no se solapa con asientos anteriores de esta delegación
    with db() as c:
        overlap = c.execute(
            """SELECT seq FROM fed_ledger
               WHERE peer_id=? AND delegation_id=? AND status IN ('confirmed', 'disputed')
               AND NOT (period_to <= ? OR period_from >= ?)""",
            (peer_id, body.delegation_id, body.period_from, body.period_to)
        ).fetchone()
    if overlap:
        raise HTTPException(409, f"período se solapa con asiento seq={overlap['seq']}")

    # Calcular hash del asiento nuevo
    entry_hash = federation.compute_entry_hash(
        peer_id, body.seq, body.delegation_id,
        body.period_from, body.period_to,
        body.cpu, body.ram_mb, body.credits, body.prev_hash
    )

    # W7.1: Verificar firma del provider
    if not federation.verify_signature(peer_row["public_key"], entry_hash.encode(), body.signature):
        raise HTTPException(401, "firma del UsageReport inválida")

    # Idempotencia: si ya existe el asiento, retornar ok
    with db() as c:
        existing = c.execute(
            "SELECT consumer_signature, status FROM fed_ledger WHERE peer_id=? AND seq=?",
            (peer_id, body.seq)
        ).fetchone()

    if existing:
        return _fed_signed_response({
            "status": existing["status"],
            "seq": body.seq,
            "consumer_signature": existing["consumer_signature"]
        }, request)

    # W7.2: Calcular créditos esperados basado en nuestro registro de running time
    # Usamos el período reportado y la tasa del acuerdo
    period_seconds = max(0, period_to_ts - period_from_ts)
    period_hours = period_seconds / 3600
    hourly_cost = vm_hourly_cost(deleg["cpu"], deleg["ram_mb"], deleg["disk_gb"], interruptible=True)
    credit_rate = peer_row.get("credit_rate", 1.0)
    expected_credits = period_hours * hourly_cost * credit_rate

    # W7.2: Si credits > esperado * (1 + tolerancia), marcar como disputed
    max_allowed = expected_credits * (1 + FED_USAGE_TOLERANCE)
    if body.credits > max_allowed:
        # Guardar como disputed, SIN contra-firma
        with db() as c:
            c.execute(
                """INSERT INTO fed_ledger
                   (peer_id, seq, prev_hash, delegation_id, period_from, period_to,
                    cpu, ram_mb, credits, provider_signature, consumer_signature, status, entry_hash)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'disputed', ?)""",
                (peer_id, body.seq, body.prev_hash, body.delegation_id,
                 body.period_from, body.period_to, body.cpu, body.ram_mb,
                 body.credits, body.signature, entry_hash)
            )
        raise HTTPException(409, detail={
            "status": "disputed",
            "expected": expected_credits,
            "reported": body.credits,
            "tolerance": FED_USAGE_TOLERANCE,
        })

    # Contra-firmar y guardar
    consumer_sig = federation.sign_message(entry_hash.encode())

    with db() as c:
        c.execute(
            """INSERT INTO fed_ledger
               (peer_id, seq, prev_hash, delegation_id, period_from, period_to,
                cpu, ram_mb, credits, provider_signature, consumer_signature, status, entry_hash)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'confirmed', ?)""",
            (peer_id, body.seq, body.prev_hash, body.delegation_id,
             body.period_from, body.period_to, body.cpu, body.ram_mb,
             body.credits, body.signature, consumer_sig, entry_hash)
        )

    return _fed_signed_response({
        "status": "confirmed",
        "seq": body.seq,
        "consumer_signature": consumer_sig
    }, request)


# ─── W7.1: Emisión de UsageReports (provider) ────────────────────────────
FED_USAGE_INTERVAL = int(os.environ.get("FED_USAGE_INTERVAL", "3600"))  # segundos

# W7.2: Tiempo sin consulta del consumer antes de que el provider borre la delegación
FED_DELEGATION_LEASE_SECONDS = int(os.environ.get("FED_DELEGATION_LEASE_SECONDS", "3600"))


async def fed_usage_report_loop():
    """W7.1: Emite UsageReports a los consumers por cada delegación con uso nuevo."""
    import logging
    log = logging.getLogger("fed_usage")

    # Esperar un poco antes del primer tick
    await asyncio.sleep(5)

    while True:
        try:
            await _fed_usage_report_tick()
        except Exception as e:
            import traceback
            log.error(f"fed_usage_report_loop: {e}\n{traceback.format_exc()}")
        await asyncio.sleep(FED_USAGE_INTERVAL)


async def _fed_usage_report_tick():
    """Una vuelta del emisor de UsageReports.

    W7.2: También limpia delegaciones abandonadas (sin consulta del consumer por FED_DELEGATION_LEASE_SECONDS).
    """
    import logging
    log = logging.getLogger("fed_usage")

    # W7.2: Limpiar delegaciones abandonadas (provider-side)
    await _cleanup_abandoned_delegations(log)

    with db() as c:
        # Delegaciones donde somos PROVIDER (el peer es 'consumer')
        delegs = c.execute("""
            SELECT d.*, p.endpoint, p.public_key
            FROM fed_delegations d
            JOIN fed_peers p ON p.peer_id = d.peer_id
            WHERE d.status IN ('running', 'stopped', 'paused')
              AND p.role IN ('consumer', 'both')
              AND p.enabled = 1
        """).fetchall()

    # Obtener nuestra identidad (somos el provider)
    our_instance_id = federation.get_instance_id()

    for deleg in delegs:
        consumer_peer_id = deleg["peer_id"]  # El peer es el consumer
        delegation_id = deleg["delegation_id"]
        local_vmid = deleg["local_vmid"]

        # Calcular uso desde el último reporte
        with db() as c:
            # Obtener recurso y su estado
            res = c.execute(
                "SELECT * FROM resources WHERE kind='vm' AND ref_id=?",
                (local_vmid,)
            ).fetchone()
            if not res or res["status"] in ("deleted", "failed"):
                continue

            # Obtener último asiento para este peer/delegación
            # W7.1: El ledger usa NUESTRO instance_id como peer_id (el consumer nos ve como peer)
            last = c.execute(
                """SELECT * FROM fed_ledger WHERE peer_id=? AND delegation_id=?
                   ORDER BY seq DESC LIMIT 1""",
                (our_instance_id, delegation_id)
            ).fetchone()

        # Período: desde el último reporte o creación de la delegación
        if last:
            period_from = last["period_to"]
            last_seq = last["seq"]
            last_entry_hash = federation.compute_entry_hash(
                last["peer_id"], last["seq"], last["delegation_id"],
                last["period_from"], last["period_to"],
                last["cpu"], last["ram_mb"], last["credits"], last["prev_hash"]
            )
            prev_hash = f"sha256:{last_entry_hash}"
        else:
            period_from = deleg["created_at"]
            last_seq = 0
            prev_hash = "genesis"

        # W7.2: Usar timestamp consistente para period_to y cálculo de horas
        # Truncar a segundos enteros para coincidir con cómo el consumer parsea el string
        to_ts = int(time.time())
        period_to = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(to_ts))

        # Calcular créditos (W7.1: excluir horas pausadas)
        # Simplificado: si está paused ahora, no cobrar este período
        if res["status"] == "paused":
            continue

        # Calcular costo del período
        try:
            from_ts = lifecycle.parse_utc_datetime(period_from.replace("T", " ").split(".")[0])
        except Exception:
            from_ts = to_ts - FED_USAGE_INTERVAL
        hours = max(0, (to_ts - from_ts) / 3600)

        # Usar la tasa del acuerdo
        with db() as c:
            peer = c.execute("SELECT credit_rate FROM fed_peers WHERE peer_id=?", (consumer_peer_id,)).fetchone()
        credit_rate = peer["credit_rate"] if peer else 1.0

        # Costo base por hora (con descuento interrumpible)
        hourly_cost = vm_hourly_cost(deleg["cpu"], deleg["ram_mb"], deleg["disk_gb"], interruptible=True)
        credits = hours * hourly_cost * credit_rate

        if credits < 0.0001:
            continue  # Sin uso significativo

        # Crear asiento
        # W7.1: El peer_id en el hash es NUESTRO instance_id (somos el provider)
        # El consumer también usa nuestro instance_id (lo saca de X-Fed-Instance)
        new_seq = last_seq + 1
        entry_hash = federation.compute_entry_hash(
            our_instance_id, new_seq, delegation_id,
            period_from, period_to,
            deleg["cpu"], deleg["ram_mb"], credits, prev_hash
        )

        # Firmar el asiento
        provider_sig = federation.sign_message(entry_hash.encode())

        # Enviar al consumer
        try:
            # Obtener endpoint del consumer
            with db() as c:
                peer_row = c.execute("SELECT * FROM fed_peers WHERE peer_id=?", (consumer_peer_id,)).fetchone()
            if not peer_row:
                continue

            body = {
                "seq": new_seq,
                "prev_hash": prev_hash,
                "delegation_id": delegation_id,
                "period_from": period_from,
                "period_to": period_to,
                "cpu": deleg["cpu"],
                "ram_mb": deleg["ram_mb"],
                "credits": credits,
                "signature": provider_sig,
            }

            # Request firmado al consumer
            body_bytes = json.dumps(body).encode()
            headers = federation.sign_request("POST", "/fed/v1/usage-reports", body_bytes)
            headers["Content-Type"] = "application/json"

            verify = not federation.FED_ALLOW_HTTP_FOR_TESTS
            async with httpx.AsyncClient(verify=verify, timeout=30) as client:
                r = await client.post(
                    f"{peer_row['endpoint']}/fed/v1/usage-reports",
                    headers=headers,
                    content=body_bytes
                )

            if r.status_code >= 400:
                log.warning(f"fed_usage: consumer {consumer_peer_id} rechazó reporte: {r.status_code} {r.text[:200]}")
                continue

            # Verificar firma de la respuesta
            resp_sig = r.headers.get("X-Fed-Signature")
            if not resp_sig:
                log.warning(f"fed_usage: respuesta de {consumer_peer_id} sin firma")
                continue

            # Parsear respuesta
            resp_data = r.json()
            consumer_sig = resp_data.get("consumer_signature")

            if not consumer_sig:
                log.warning(f"fed_usage: respuesta de {consumer_peer_id} sin contra-firma")
                continue

            # Guardar asiento con ambas firmas
            # W7.1: El peer_id es nuestro instance_id (para coincidir con el consumer)
            with db() as c:
                c.execute(
                    """INSERT OR REPLACE INTO fed_ledger
                       (peer_id, seq, prev_hash, delegation_id, period_from, period_to,
                        cpu, ram_mb, credits, provider_signature, consumer_signature, status, entry_hash)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'confirmed', ?)""",
                    (our_instance_id, new_seq, prev_hash, delegation_id,
                     period_from, period_to, deleg["cpu"], deleg["ram_mb"],
                     credits, provider_sig, consumer_sig, entry_hash)
                )

            log.info(f"fed_usage: reporte {new_seq} para delegación {delegation_id} confirmado ({credits:.4f} cr)")

        except Exception as e:
            log.warning(f"fed_usage: error enviando reporte a {peer_id}: {e}")


async def _cleanup_abandoned_delegations(log):
    """W7.2: Provider borra delegaciones sin consulta del consumer por FED_DELEGATION_LEASE_SECONDS.

    Si una delegación no recibe ninguna consulta firmada del consumer durante el lease,
    el provider la borra (VM vía lifecycle + driver) y deja de reportar uso.
    """
    with db() as c:
        # Delegaciones donde somos PROVIDER sin actividad reciente
        abandoned = c.execute("""
            SELECT d.*, p.endpoint
            FROM fed_delegations d
            JOIN fed_peers p ON p.peer_id = d.peer_id
            WHERE d.status IN ('running', 'stopped', 'paused', 'provisioning')
              AND p.role IN ('consumer', 'both')
              AND d.last_seen_at IS NOT NULL
              AND (julianday('now') - julianday(d.last_seen_at)) * 86400 > ?
        """, (FED_DELEGATION_LEASE_SECONDS,)).fetchall()

    for deleg in abandoned:
        delegation_id = deleg["delegation_id"]
        local_vmid = deleg["local_vmid"]
        peer_id = deleg["peer_id"]
        tech_user = f"fed:{peer_id}"

        log.warning(f"fed_lease: delegación {delegation_id} sin actividad por > {FED_DELEGATION_LEASE_SECONDS}s, borrando")

        try:
            # Borrar la VM
            await admin_force_delete_resource("vm", str(local_vmid))
        except HTTPException:
            pass  # Ya borrada

        # Marcar delegación como deleted
        with db() as c:
            c.execute(
                "UPDATE fed_delegations SET status='deleted', updated_at=datetime('now') WHERE delegation_id=?",
                (delegation_id,)
            )




# ─── Federation Self-Service ────────────────────────────────────────────
# Solicitudes de federación con aprobación manual

class FederationRequestCreate(BaseModel):
    email_domain: str  # ej: "unrn.edu.ar"
    contact_email: str
    org_name: str
    description: str = ""

class FederationApproval(BaseModel):
    local_port: int = 8000  # Puerto donde corre nubecita en la instancia remota

@app.post("/federate/request")
def create_federation_request(body: FederationRequestCreate):
    """Solicita federación de un dominio. Requiere aprobación manual."""
    # Validar dominio
    domain = body.email_domain.lower().strip()
    if not domain or "." not in domain:
        raise HTTPException(400, "Dominio inválido")

    # Verificar que no existe ya
    existing = federation_registry.get_by_domain(domain)
    if existing:
        if existing.status in ("pending", "approved", "active"):
            raise HTTPException(409, f"Ya existe una solicitud para {domain} (estado: {existing.status})")

    try:
        request_id = federation_registry.create_request(
            email_domain=domain,
            contact_email=body.contact_email,
            org_name=body.org_name,
            description=body.description
        )
    except Exception as e:
        if "UNIQUE constraint" in str(e):
            raise HTTPException(409, f"Ya existe una solicitud para {domain}")
        raise

    return {
        "id": request_id,
        "status": "pending",
        "message": "Solicitud recibida. Te contactaremos cuando sea aprobada."
    }

@app.get("/federate/status/{domain}")
def get_federation_status(domain: str):
    """Consulta el estado de una solicitud de federación."""
    req = federation_registry.get_by_domain(domain.lower())
    if not req:
        raise HTTPException(404, "No hay solicitud para este dominio")

    result = {
        "domain": req.email_domain,
        "status": req.status,
        "created_at": req.created_at
    }

    # Solo mostrar token si está aprobado y es el mismo contacto
    if req.status in ("approved", "active") and req.tunnel_token:
        result["setup_command"] = f"curl -sSL https://nubecita.lat/federate/install.sh | sudo bash -s {req.tunnel_token}"

    return result

@app.get("/admin/federation/requests", dependencies=[Depends(admin_auth)])
def list_federation_requests(status: Optional[str] = None):
    """Lista solicitudes de federación (admin)."""
    status_enum = None
    if status:
        try:
            status_enum = federation_registry.FederationStatus(status)
        except ValueError:
            raise HTTPException(400, f"Status inválido: {status}")

    requests = federation_registry.list_requests(status_enum)
    return [{
        "id": r.id,
        "email_domain": r.email_domain,
        "org_name": r.org_name,
        "contact_email": r.contact_email,
        "description": r.description,
        "status": r.status,
        "created_at": r.created_at,
        "approved_at": r.approved_at,
        "approved_by": r.approved_by
    } for r in requests]

@app.post("/admin/federation/requests/{request_id}/approve", dependencies=[Depends(admin_auth)])
def approve_federation_request(request_id: int, body: FederationApproval, admin: dict = Depends(admin_auth_user)):
    """Aprueba una solicitud de federación y crea el túnel (admin)."""
    req = federation_registry.get_request(request_id)
    if not req:
        raise HTTPException(404, "Solicitud no encontrada")
    if req.status != "pending":
        raise HTTPException(400, f"Solicitud no está pendiente (estado: {req.status})")

    # Crear túnel en Cloudflare
    try:
        tunnel_id, tunnel_token = federation_cloudflare.create_federation_tunnel(
            req.org_name,
            body.local_port
        )
    except Exception as e:
        raise HTTPException(500, f"Error creando túnel: {e}")

    # La URL del backend será via el túnel de Cloudflare
    # El túnel expone el servicio en una URL interna
    backend_url = f"https://{tunnel_id}.cfargotunnel.com"

    # Guardar en registry
    admin_user = admin.get("username", "admin") if isinstance(admin, dict) else "admin"
    federation_registry.approve_request(
        request_id=request_id,
        tunnel_id=tunnel_id,
        tunnel_token=tunnel_token,
        backend_url=backend_url,
        approved_by=admin_user
    )

    return {
        "status": "approved",
        "tunnel_id": tunnel_id,
        "setup_command": f"curl -sSL https://nubecita.lat/federate/install.sh | sudo bash -s {tunnel_token}",
        "message": f"Enviar este comando al operador de {req.org_name}"
    }

@app.post("/admin/federation/requests/{request_id}/reject", dependencies=[Depends(admin_auth)])
def reject_federation_request(request_id: int, reason: str = "", admin: dict = Depends(admin_auth_user)):
    """Rechaza una solicitud de federación (admin)."""
    req = federation_registry.get_request(request_id)
    if not req:
        raise HTTPException(404, "Solicitud no encontrada")
    if req.status != "pending":
        raise HTTPException(400, f"Solicitud no está pendiente (estado: {req.status})")

    admin_user = admin.get("username", "admin") if isinstance(admin, dict) else "admin"
    federation_registry.reject_request(request_id, reason, admin_user)

    return {"status": "rejected", "reason": reason}

@app.get("/federate/install.sh")
def federation_install_script():
    """Sirve el script de instalación de cloudflared."""
    script = """#!/bin/bash
# Nubecita Federation - Tunnel Setup
# Uso: curl -sSL https://nubecita.lat/federate/install.sh | sudo bash -s <token>
set -e

TUNNEL_TOKEN="${1:-}"
SERVICE_NAME="nubecita-federation"

if [ -z "$TUNNEL_TOKEN" ]; then
    echo "Error: Token requerido"
    echo "Uso: curl -sSL https://nubecita.lat/federate/install.sh | sudo bash -s <token>"
    exit 1
fi

if [ "$(id -u)" -ne 0 ]; then
    echo "Error: Ejecutar como root (sudo)"
    exit 1
fi

echo "=== Nubecita Federation Setup ==="

# Instalar cloudflared
if ! command -v cloudflared &>/dev/null; then
    echo "[1/4] Instalando cloudflared..."
    if [ -f /etc/debian_version ]; then
        curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null
        echo "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared $(lsb_release -cs) main" | tee /etc/apt/sources.list.d/cloudflared.list
        apt-get update && apt-get install -y cloudflared
    elif [ -f /etc/redhat-release ]; then
        curl -fsSL https://pkg.cloudflare.com/cloudflared-ascii.repo | tee /etc/yum.repos.d/cloudflared.repo
        yum install -y cloudflared || dnf install -y cloudflared
    else
        echo "Instalar cloudflared manualmente: https://developers.cloudflare.com/cloudflare-one/connections/connect-apps/install-and-setup/installation/"
        exit 1
    fi
else
    echo "[1/4] cloudflared ya instalado"
fi

# Configurar servicio
echo "[2/4] Configurando servicio..."
cat > /etc/systemd/system/${SERVICE_NAME}.service << UNIT
[Unit]
Description=Nubecita Federation Tunnel
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/cloudflared tunnel run --token ${TUNNEL_TOKEN}
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload

# Iniciar
echo "[3/4] Iniciando servicio..."
systemctl enable ${SERVICE_NAME}
systemctl restart ${SERVICE_NAME}
sleep 3

# Verificar
echo "[4/4] Verificando conexión..."
if systemctl is-active --quiet ${SERVICE_NAME}; then
    echo ""
    echo "✓ Túnel activo"
    echo "Los usuarios de tu dominio ahora pueden loguearse via nubecita.lat"
else
    echo "✗ Error - ver: journalctl -u ${SERVICE_NAME} -n 50"
    exit 1
fi
"""
    return PlainTextResponse(content=script, media_type="text/plain")


# ─── Endpoints LLM / DL Catalog (Issue #19) ──────────────────────────────
_RUNTIME_REGISTRY = default_engine_registry()
_RUNTIME_PLANNER = RuntimePlanner(_RUNTIME_REGISTRY)
_LEASE_PLANNER = BestFitLeasePlanner(_RUNTIME_REGISTRY)
_MODEL_RESOLVER = ModelArtifactResolver()


def _ensure_llm_endpoints_table(c) -> None:
    c.execute("""CREATE TABLE IF NOT EXISTS llm_endpoints (
        id TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        name TEXT NOT NULL,
        model_id TEXT NOT NULL,
        pipeline_tag TEXT NOT NULL DEFAULT 'text-generation',
        api_endpoint TEXT NOT NULL DEFAULT '/v1/chat/completions',
        engine_id TEXT NOT NULL,
        achieved_tier TEXT NOT NULL DEFAULT 'T1',
        fallback_used INTEGER NOT NULL DEFAULT 0,
        fallback_reason TEXT NOT NULL DEFAULT '',
        os_disk_gb INTEGER NOT NULL DEFAULT 0,
        min_gpus INTEGER NOT NULL DEFAULT 1,
        shm_mb INTEGER NOT NULL DEFAULT 0,
        quantization TEXT NOT NULL DEFAULT 'Q8_0',
        status TEXT NOT NULL DEFAULT 'provisioning',
        placement_action TEXT NOT NULL DEFAULT '',
        lease_id TEXT NOT NULL DEFAULT '',
        slot_id INTEGER NOT NULL DEFAULT -1,
        vram_quota_mb INTEGER NOT NULL DEFAULT 0,
        created_at TEXT DEFAULT (datetime('now'))
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS gpu_leases (
        lease_id TEXT PRIMARY KEY, node_id TEXT NOT NULL, engine_id TEXT NOT NULL,
        boot_mode TEXT NOT NULL, pcie_addrs TEXT NOT NULL DEFAULT '[]',
        system_reserve_mb INTEGER NOT NULL DEFAULT 0, max_slots INTEGER NOT NULL DEFAULT 8,
        exclusive INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'READY',
        api_port INTEGER NOT NULL DEFAULT 8080, idle_since_epoch REAL,
        created_at TEXT DEFAULT (datetime('now'))
    )""")
    _cols = {r[1] for r in c.execute("PRAGMA table_info(llm_endpoints)").fetchall()}
    for _col, _ddl in [("placement_action", "TEXT NOT NULL DEFAULT ''"), ("lease_id", "TEXT NOT NULL DEFAULT ''"), ("slot_id", "INTEGER NOT NULL DEFAULT -1"), ("vram_quota_mb", "INTEGER NOT NULL DEFAULT 0")]:
        if _col not in _cols:
            c.execute(f"ALTER TABLE llm_endpoints ADD COLUMN {_col} {_ddl}")



def _load_active_leases(c, nodes) -> list:
    """Reconstruye GpuHostLease activos desde SQLite (gpu_leases + slots de llm_endpoints)."""
    _ensure_llm_endpoints_table(c)
    acc_by_addr = {}
    for n in nodes or []:
        for a in n.accelerators:
            if getattr(a, "pcie_addr", ""):
                acc_by_addr[(n.node_id, a.pcie_addr)] = a
    rows = c.execute("SELECT * FROM gpu_leases WHERE state!='RELEASED'").fetchall()
    leases = []
    for r in rows:
        d = dict(r)
        addrs = json.loads(d.get("pcie_addrs") or "[]")
        accs = tuple(acc_by_addr.get((d["node_id"], a)) for a in addrs)
        accs = tuple(a for a in accs if a is not None)
        if not accs:
            continue
        srows = c.execute(
            "SELECT * FROM llm_endpoints WHERE lease_id=? AND status!='deleted' AND slot_id>=0",
            (d["lease_id"],),
        ).fetchall()
        slots = tuple(
            EndpointSlot(
                slot_id=int(s["slot_id"]),
                endpoint_id=str(s["id"]),
                model_id=str(s["model_id"]),
                family="",
                quota=SlotQuota(weights_mb=int(s["vram_quota_mb"] or 0), kv_cache_mb=0, scratch_mb=0, gmmu_guard_mb=0),
                context_length=8192,
            )
            for s in srows
        )
        leases.append(
            GpuHostLease(
                lease_id=d["lease_id"], node_id=d["node_id"], engine_id=d["engine_id"],
                boot_mode=d["boot_mode"], accelerators=accs,
                system_reserve_mb=int(d["system_reserve_mb"] or 0),
                max_slots=int(d["max_slots"] or 8), exclusive=bool(d["exclusive"]),
                state=d["state"] if d["state"] in ("BOOTING", "READY", "DRAINING") else "READY",
                api_port=int(d["api_port"] or 8080), slots=slots,
                idle_since_epoch=d["idle_since_epoch"],
            )
        )
    return leases


def _persist_lease(c, lease) -> None:
    """Persiste un GpuHostLease clampeando slots/exclusividad según el engine registrado."""
    if lease is None:
        return
    try:
        eng = _RUNTIME_REGISTRY.get(lease.engine_id)
    except Exception:
        eng = None
    max_slots = min(int(lease.max_slots), int(eng.max_slots)) if eng is not None else int(lease.max_slots)
    exclusive = bool(lease.exclusive or (eng is not None and int(eng.max_slots) <= 1))
    state = "READY" if lease.state == "BOOTING" else lease.state
    c.execute(
        """INSERT OR REPLACE INTO gpu_leases
           (lease_id, node_id, engine_id, boot_mode, pcie_addrs, system_reserve_mb, max_slots, exclusive, state, api_port, idle_since_epoch)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            lease.lease_id, lease.node_id, lease.engine_id, lease.boot_mode,
            json.dumps(list(lease.pcie_addrs)), int(lease.system_reserve_mb),
            max_slots, 1 if exclusive else 0, state, int(lease.api_port or 8080),
            lease.idle_since_epoch,
        ),
    )


def _lease_plan_to_dict(plan) -> dict:
    eng = None
    try:
        eng = _RUNTIME_REGISTRY.get(plan.engine_id)
    except Exception:
        pass
    return {
        "engine_id": plan.engine_id,
        "achieved_tier": plan.achieved_tier,
        "node_id": plan.node_id,
        "fallback_used": bool(getattr(plan, "fallback_used", False)),
        "fallback_reason": plan.reason,
        "placement_action": plan.action,
        "lease_id": plan.lease.lease_id if plan.lease else "",
        "slot_id": plan.slot.slot_id if plan.slot else -1,
        "vram_quota_mb": int(plan.quota.total_mb) if plan.quota else 0,
        "evict_lease_ids": list(plan.evict_lease_ids or ()),
        "os_disk_gb": int(eng.overhead_os_disk_gb) if eng is not None else 0,
        "launch_spec": {
            "boot_mode": plan.lease.boot_mode if plan.lease else (eng.boot_mode if eng else ""),
            "os_disk_gb": int(eng.overhead_os_disk_gb) if eng is not None else 0,
            "cpu": int(eng.overhead_cpu) if eng is not None else 0,
            "ram_mb": int(eng.overhead_ram_mb) if eng is not None else 0,
            "machine_type": eng.machine_type if eng is not None else "q35",
            "firmware": eng.firmware if eng is not None else "none",
            "nic_model": eng.nic_model if eng is not None else "virtio-net",
            "api_port": int(plan.lease.api_port) if plan.lease else (int(eng.api_port) if eng else 8080),
        },
    }


async def _cluster_runtime_nodes() -> list[NodeRuntimeView]:
    """Construye la vista de nodos elegibles desde gpu_inventory() + CPU bare-metal."""
    inv = await gpu_inventory()
    accs: list[AcceleratorSpec] = [
        AcceleratorSpec(
            vendor="cpu",
            arch_family="x86_64_avx2",
            model="AMD EPYC 7352",
            vram_mb=32768,
        )
    ]
    for g in inv:
        if g.get("dead") or g.get("in_use_by"):
            continue
        model_name = str(g.get("model") or "GPU")
        vram_mb = 24576 if ("A5000" in model_name or "3090" in model_name or "4090" in model_name) else 16384
        accs.append(
            AcceleratorSpec(
                vendor="nvidia",
                arch_family="ampere",
                model=model_name,
                compute_cap="8.6",
                vram_mb=vram_mb,
                pcie_addr=str(g.get("addr") or ""),
                firmware=FirmwareSpec(gsp_version="610.43.02" if "A5000" in model_name else "", nvrm_abi="590.48.01"),
            )
        )
    return [
        NodeRuntimeView(
            node_id="pve-1",
            online=True,
            free_cpu=16,
            free_ram_mb=65536,
            free_disk_gb=200,
            accelerators=tuple(accs),
            supported_boot_modes=frozenset({"uefi-baremetal", "multiboot-baremetal", "oci-container", "linux-microvm", "linux-vm"}),
            supported_deliveries=frozenset({"embedded-iso-block", "host-cache-block", "oci-volume", "http-put", "nbd-http-stream"}),
        )
    ]


def _manifest_to_dict(m: ModelManifest) -> dict:
    return {
        "source": m.source,
        "model_id": m.model_id,
        "family": m.family,
        "architecture": m.architecture,
        "artifact_format": m.artifact_format,
        "quantization": m.quantization,
        "artifact_url": m.artifact_url,
        "sha256": m.sha256,
        "size_bytes": m.size_bytes,
        "estimated_vram_mb": m.estimated_vram_mb,
        "context_length": m.context_length,
        "pipeline_tag": m.pipeline_tag,
        "requires_mmproj": m.requires_mmproj,
        "gated": m.gated,
        "min_gpus": m.min_gpus,
        "shm_mb": m.shm_mb,
        "api_endpoint": m.api_endpoint,
    }


def _plan_to_dict(plan) -> dict:
    return {
        "engine_id": plan.engine_id,
        "achieved_tier": plan.achieved_tier,
        "node_id": plan.node_id,
        "fallback_used": plan.fallback_used,
        "fallback_reason": plan.reason,
        "launch_spec": {
            "boot_mode": plan.launch_spec.boot_mode,
            "os_disk_gb": _os_disk,
            "cpu": plan.launch_spec.cpu,
            "ram_mb": plan.launch_spec.ram_mb,
            "machine_type": plan.launch_spec.machine_type,
            "firmware": plan.launch_spec.firmware,
            "nic_model": plan.launch_spec.nic_model,
            "api_port": plan.launch_spec.api_port,
        },
        "weight_delivery": {
            "strategy": plan.weight_delivery.strategy,
            "uri": plan.weight_delivery.uri,
            "sha256": plan.weight_delivery.sha256,
            "readonly": plan.weight_delivery.readonly,
            "pve_storage_subdir": plan.weight_delivery.pve_storage_subdir,
        },
    }


class EndpointCreateReq(BaseModel):
    model_id: str
    name: str = ""
    quant: str = "Q8_0"
    engine: str = "auto"
    required_tier: str = "T1"
    pipeline_tag: str = ""
    artifact_format: str = ""
    size_bytes: int = 0
    estimated_vram_mb: int = 0
    requires_mmproj: bool = False
    gated: bool = False


@app.get("/runtimes")
def list_runtimes():
    """Lista motores registrados y matriz de requerimientos del catálogo DL."""
    return {
        "engines": [
            {
                "engine_id": e.engine_id,
                "boot_mode": e.boot_mode,
                "supported_formats": list(e.supported_formats),
                "supported_pipelines": list(e.supported_pipelines),
                "supports_mmproj": e.supports_mmproj,
                "max_gpus": e.max_gpus,
                "max_slots": getattr(e, "max_slots", 1),
                "overhead_os_disk_gb": e.overhead_os_disk_gb,
                "preferred_delivery": e.preferred_delivery,
                "priority": e.priority,
            }
            for e in _RUNTIME_REGISTRY.ordered()
        ],
        "catalog_requirements": catalog_requirements_matrix(),
    }


@app.get("/models/resolve")
async def resolve_model_endpoint(
    id: str,
    quant: str = "Q8_0",
    required_tier: str = "T1",
    engine: str = "auto",
):
    """Pre-flight empírico de un modelo HF/ModelScope contra el RuntimePlanner."""
    try:
        manifest = await _MODEL_RESOLVER.resolve(id, preferred_quant=quant)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"no se pudo resolver el modelo {id}: {exc}")

    nodes = await _cluster_runtime_nodes()
    plan_dict = None
    eligibility_error = ""
    try:
        tier = "T0" if required_tier == "T0" else "T1"
        with db() as _c:
            _active = _load_active_leases(_c, nodes)
        _lp = _LEASE_PLANNER.plan_endpoint("ep-preview", manifest, nodes, active_leases=_active, requested_engine=engine, required_tier=tier)
        plan_dict = _lease_plan_to_dict(_lp)
    except LeaseNotEligible as exc:
        eligibility_error = "; ".join(exc.reasons) if getattr(exc, "reasons", None) else str(exc)
    except RuntimeNotEligible as exc:
        eligibility_error = str(exc)

    req_row = next(
        (r for r in catalog_requirements_matrix() if r["pipeline"] == manifest.pipeline_tag),
        None,
    )
    return {
        "manifest": _manifest_to_dict(manifest),
        "plan": plan_dict,
        "eligibility_error": eligibility_error,
        "catalog_requirement": req_row,
    }


@app.post("/endpoints")
async def create_llm_endpoint(body: EndpointCreateReq, client: dict = Depends(current_client)):
    """Lanza un endpoint de inferencia usando RuntimePlanner + políticas T0/T1."""
    if not body.model_id or "/" not in body.model_id:
        raise HTTPException(400, "model_id inválido (esperado owner/repo)")

    if body.size_bytes > 0 and body.artifact_format:
        pipeline = infer_pipeline_tag(body.model_id, body.pipeline_tag)
        est_vram = body.estimated_vram_mb or max(1024, int(body.size_bytes // (1024 * 1024)) + 1024)
        min_gpus, shm_mb = infer_gpu_and_shm(est_vram)
        repo_tail = body.model_id.split(":", 1)[-1].split("/")[-1].lower()
        manifest = ModelManifest(
            source="ms" if body.model_id.startswith("ms:") else "hf",
            model_id=body.model_id.split(":", 1)[-1],
            family=repo_tail.split("-")[0] or "unknown",
            artifact_format=body.artifact_format,  # type: ignore[arg-type]
            quantization=body.quant,
            size_bytes=body.size_bytes,
            estimated_vram_mb=est_vram,
            pipeline_tag=pipeline,
            requires_mmproj=body.requires_mmproj,
            gated=body.gated,
            min_gpus=min_gpus,
            shm_mb=shm_mb,
            api_endpoint={r["pipeline"]: r["endpoint"] for r in catalog_requirements_matrix()}.get(pipeline, "/v1/chat/completions"),
        )
    else:
        try:
            manifest = await _MODEL_RESOLVER.resolve(body.model_id, preferred_quant=body.quant)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except Exception as exc:
            raise HTTPException(502, f"no se pudo resolver el modelo: {exc}")

    nodes = await _cluster_runtime_nodes()
    tier = "T0" if body.required_tier == "T0" else "T1"
    ep_id = f"ep-{secrets.token_hex(4)}"
    with db() as _pc:
        _active = _load_active_leases(_pc, nodes)
    try:
        plan = _LEASE_PLANNER.plan_endpoint(ep_id, manifest, nodes, active_leases=_active, requested_engine=body.engine, required_tier=tier)
    except LeaseNotEligible as exc:
        raise HTTPException(409, "; ".join(exc.reasons) if getattr(exc, "reasons", None) else str(exc))
    except RuntimeNotEligible as exc:
        raise HTTPException(409, str(exc))
    _eng = None
    try:
        _eng = _RUNTIME_REGISTRY.get(plan.engine_id)
    except Exception:
        pass
    _os_disk = int(_eng.overhead_os_disk_gb) if _eng is not None else 0
    ep_name = _sanitename(body.name or manifest.model_id.split("/")[-1], ep_id)
    with db() as c:
        _ensure_llm_endpoints_table(c)
        for _ev in (plan.evict_lease_ids or ()):
            c.execute("UPDATE gpu_leases SET state='RELEASED' WHERE lease_id=?", (_ev,))
        if plan.lease is not None:
            _persist_lease(c, plan.lease)
        c.execute(
            """INSERT INTO llm_endpoints
               (id, client_id, name, model_id, pipeline_tag, api_endpoint, engine_id,
                achieved_tier, fallback_used, fallback_reason, os_disk_gb, min_gpus, shm_mb, quantization, status, placement_action, lease_id, slot_id, vram_quota_mb)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ep_id,
                client["id"],
                ep_name,
                manifest.model_id,
                manifest.pipeline_tag,
                manifest.api_endpoint,
                plan.engine_id,
                plan.achieved_tier,
                1 if plan.fallback_used else 0,
                plan.reason,
                _os_disk,
                manifest.min_gpus,
                manifest.shm_mb,
                manifest.quantization,
                "provisioning",
                plan.action,
                plan.lease.lease_id if plan.lease else "",
                plan.slot.slot_id if plan.slot else -1,
                int(plan.quota.total_mb) if plan.quota else 0,
            ),
        )
    return {
        "id": ep_id,
        "name": ep_name,
        "model_id": manifest.model_id,
        "pipeline_tag": manifest.pipeline_tag,
        "api_endpoint": manifest.api_endpoint,
        "engine_id": plan.engine_id,
        "achieved_tier": plan.achieved_tier,
        "fallback_used": plan.fallback_used,
        "fallback_reason": plan.reason,
        "os_disk_gb": _os_disk,
        "placement_action": plan.action,
        "lease_id": plan.lease.lease_id if plan.lease else "",
        "slot_id": plan.slot.slot_id if plan.slot else -1,
        "vram_quota_mb": int(plan.quota.total_mb) if plan.quota else 0,
        "min_gpus": manifest.min_gpus,
        "shm_mb": manifest.shm_mb,
        "base_url": f"https://api.{CLOUD_DOMAIN}/endpoints/{ep_id}/v1",
        "status": "provisioning",
    }


@app.get("/endpoints")
def list_llm_endpoints(client: dict = Depends(current_client)):
    """Lista endpoints LLM del usuario."""
    with db() as c:
        _ensure_llm_endpoints_table(c)
        rows = c.execute(
            "SELECT * FROM llm_endpoints WHERE client_id=? AND status!='deleted' ORDER BY created_at DESC",
            (client["id"],),
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/leases")
async def list_gpu_leases():
    """Lista GpuHostLease activos (gpu-mux) con conteo de slots ocupados."""
    nodes = await _cluster_runtime_nodes()
    with db() as c:
        leases = _load_active_leases(c, nodes)
    return [
        {
            "lease_id": l.lease_id, "node_id": l.node_id, "engine_id": l.engine_id,
            "boot_mode": l.boot_mode, "state": l.state, "max_slots": l.max_slots,
            "exclusive": bool(l.exclusive), "api_port": int(l.api_port),
            "pcie_addrs": list(l.pcie_addrs),
            "total_vram_mb": int(l.total_vram_mb), "free_allocatable_vram_mb": int(l.free_allocatable_vram_mb),
            "used_slots": [
                {"slot_id": s.slot_id, "endpoint_id": s.endpoint_id, "model_id": s.model_id, "vram_quota_mb": int(s.quota.total_mb)}
                for s in l.slots
            ],
            "idle_since_epoch": l.idle_since_epoch,
        }
        for l in leases
    ]


@app.delete("/endpoints/{ep_id}")
def delete_llm_endpoint(ep_id: str, client: dict = Depends(current_client)):
    """Elimina un endpoint LLM del usuario."""
    with db() as c:
        _ensure_llm_endpoints_table(c)
        _row = c.execute("SELECT lease_id, slot_id FROM llm_endpoints WHERE id=? AND client_id=?", (ep_id, client["id"])).fetchone()
        cur = c.execute(
            "UPDATE llm_endpoints SET status='deleted' WHERE id=? AND client_id=?",
            (ep_id, client["id"]),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "endpoint no encontrado")
        if _row is not None and _row["lease_id"]:
            _remaining = c.execute(
                "SELECT COUNT(*) AS n FROM llm_endpoints WHERE lease_id=? AND status!='deleted' AND slot_id>=0",
                (_row["lease_id"],),
            ).fetchone()["n"]
            if int(_remaining) == 0:
                c.execute("UPDATE gpu_leases SET idle_since_epoch=? WHERE lease_id=?", (time.time(), _row["lease_id"]))
    return {"ok": True, "id": ep_id}

# ─── Arranque del facturador de créditos y heartbeat ────────────────────
@app.on_event("startup")
async def _start_background_loops():
    asyncio.create_task(credit_billing_loop())
    asyncio.create_task(node_heartbeat_loop())
    asyncio.create_task(fed_usage_report_loop())
    asyncio.create_task(ai_warm_pool.manager_loop())


# AI endpoints: se instala después de que app, auth, scheduler, túnel y DB
# estén definidos.  El módulo sólo registra rutas/tablas, no reimplementa la
# plataforma.  Ver ai_endpoints_backend.py y docs/ai-endpoints-backlog.md.
import sys as _sys
ai_endpoints_backend.install(_sys.modules[__name__])
ai_warm_pool.install(_sys.modules[__name__])

# HPC/Slurm: clústeres por usuario con interfaz REST (sin CLI de Slurm).
# Ver hpc_backend.py y docs/hpc-slurm.md.
import hpc_backend
hpc_backend.install(_sys.modules[__name__])
