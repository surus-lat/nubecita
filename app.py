#!/usr/bin/env python3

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
from pydantic import BaseModel, StrictInt, field_validator

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scheduler
import lifecycle
import drivers
import jobqueue
import federation
import tunnel
import ai_endpoints
import containers
import vpc_backend
import drivers.incus
import ai_endpoints_backend
import ai_warm_pool
import proxy
import federation_config
import federation_proxy
import federation_registry
import federation_cloudflare

import logging

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger(__name__)
DB = os.environ.get("CLOUDAPI_DB", "/opt/cloudapi/cloud.db")
PVE_HOST = os.environ.get("PVE_HOST", "https://pve.example:8006")
PVE_NODE = "proxmox"
PVE_TOKEN_VAL = os.environ.get("PVE_TOKEN_VAL", "")
NOMAD_HOST = os.environ.get("NOMAD_HOST", "http://nomad.example:4646")
CONTAINER_BACKEND = os.environ.get(
    "CONTAINER_BACKEND",
    "nomad" if os.environ.get("NOMAD_HOST") else "docker",
).lower()
tunnel_manager = tunnel.TunnelManager()
docker_driver = containers.DockerContainerDriver()

def _driver_for_vmid(vmid: int):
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

def _add_service_key(keys: list):
    sp = service_key_pub()
    if sp and sp not in keys:
        keys.append(sp)

async def inject_ssh(vmid: int, ssh_key: str):
    keys = [l for l in (ssh_key or "").splitlines() if l.strip()]
    _add_service_key(keys)
    if not keys:
        return
    drv = _driver_for_vmid(vmid)
    try:
        return await drv.inject_ssh(vmid, "\n".join(keys))
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)

async def inject_tmpfs_service(vmid: int):
    drv = _driver_for_vmid(vmid)
    fn = getattr(drv, "inject_tmpfs_service", None)
    if fn is None:
        return {"ok": True, "skipped": True}
    try:
        return await fn(vmid)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)

async def write_cloudinit_snippet(vmid: int, content: str) -> str:
    drv = _driver_for_vmid(vmid)
    fn = getattr(drv, "write_cloudinit_snippet", None)
    if fn is None:
        raise HTTPException(501, f"el driver del nodo no soporta snippets cloud-init ({type(drv).__name__})")
    try:
        return await fn(vmid, content)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)

NOMAD_TOKEN = os.environ.get("NOMAD_TOKEN", "")
VM_ID_BASE = 6100
SERVICE_KEY_PUB_FILE = os.environ.get("SERVICE_KEY_PUB_FILE", "/opt/sshgw/service.pub")
GPU_VENDOR = "0x10de"
GPU_TEMPLATE_VID = int(os.environ.get("GPU_TEMPLATE_VID", "9100"))
GPU_MAP_PREFIX = "cloud-gpu"

AI_VM_CONTEXT: ContextVar[Optional[dict]] = ContextVar("nubecita_ai_vm", default=None)

def _managed_by_from_context() -> str:
    ctx = AI_VM_CONTEXT.get() or {}
    return str(ctx.get("managed_by") or "")

def service_key_pub() -> str:
    try:
        with open(SERVICE_KEY_PUB_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""
TEMPLATE = "local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst"
BRIDGE = "vmbr-cloud"
CLOUD_DOMAIN = os.environ.get("CLOUD_DOMAIN")
if not CLOUD_DOMAIN:
    raise RuntimeError(
        "CLOUD_DOMAIN es obligatoria: dominio público de este deployment "
        "(ej. CLOUD_DOMAIN=app.example.com; ver README.md y docker-compose.yml)"
    )

SSH_DOMAIN = os.environ.get("SSH_DOMAIN", "ssh.nubecita.lat")
SSH_LEGACY_DOMAIN = os.environ.get("SSH_LEGACY_DOMAIN", "ssh.surus.lat")
GATEWAY_IP = os.environ.get("GATEWAY_IP", "10.20.0.20")
VM_NET_PREFIX = os.environ.get("VM_NET_PREFIX", "10.20.1")
CLOUD_GW = os.environ.get("CLOUD_GW", f"{VM_NET_PREFIX}.1")

app = FastAPI(title="Cloud API", version="1.0")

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
    incoming = (request.headers.get("x-request-id") or "").strip()
    return incoming[:80] if incoming else uuid.uuid4().hex

def _error_code(status_code: int, detail) -> str:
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

BILL_INTERVAL = int(os.environ.get("CREDIT_BILL_INTERVAL", "60"))
BILL_MAX_CATCHUP = 3600 * 2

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
    users_exists = conn.execute("SELECT name FROM sqlite_master WHERE name='users'").fetchone()
    if users_exists:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "credits" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN credits REAL NOT NULL DEFAULT 0")
    else:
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
    if gpu_model:
        v = CREDIT_RATES.get(f"gpu:{gpu_model}")
        if v is not None:
            return v
    return CREDIT_RATES["gpu"]

def vm_hourly_cost(cpu: int, ram_mb: int, disk_gb: int, gpu: int = 0,
                   gpu_model: str = "", interruptible: bool = False) -> float:
    base = ((cpu or 0) * CREDIT_RATES["cpu"]
            + (ram_mb or 0) / 1024 * CREDIT_RATES["ram_gb"]
            + (disk_gb or 0) * CREDIT_RATES["disk_gb"]
            + (gpu or 0) * _gpu_rate(gpu_model))
    if interruptible:
        discount = CREDIT_RATES.get("interruptible_discount", 0.5)
        return base * discount
    return base

def _gpu_units(r) -> int:
    try:
        return len(_parse_gpu_mappings(r["gpu_mapping"] if "gpu_mapping" in r.keys() else None))
    except Exception:
        return 0

def _user_credits(username: str) -> float:
    with db() as c:
        r = c.execute("SELECT COALESCE(credits,0) FROM users WHERE username=?", (username,)).fetchone()
    return float(r[0]) if r else 0.0

def _sanitename(name: str, fallback: str) -> str:
    import unicodedata
    s = unicodedata.normalize("NFD", (name or "").strip().lower())
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    n = re.sub(r"[^a-z0-9-]", "-", s)
    n = re.sub(r"-{2,}", "-", n).strip("-")[:20]
    if not n:
        n = re.sub(r"-{2,}", "-", fallback).strip("-")[:20]
    return n

def _lxc_hostname(name: str) -> str:
    h = name[:15].strip("-")
    return h or _sanitename("vm", "vm")[:15]

def credit_drift(username: str = None) -> dict:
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
        if abs(drift) > 0.0001:
            out[r["username"]] = {
                "credits": credits,
                "events_sum": event_sum,
                "drift": drift
            }
    return out

_provision_worker_event: asyncio.Event | None = None
_provision_worker_owner: str | None = None

def _get_worker_owner() -> str:
    global _provision_worker_owner
    if _provision_worker_owner is None:
        import socket
        _provision_worker_owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    return _provision_worker_owner

def _wake_provision_worker() -> None:
    global _provision_worker_event
    if _provision_worker_event is not None:
        _provision_worker_event.set()

async def credit_billing_loop():
    import logging
    log = logging.getLogger("credits")
    tick = 0
    while True:
        await asyncio.sleep(BILL_INTERVAL)
        try:
            now = time.time()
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
            if tick % 10 == 0:
                try:
                    await _reconcile_running_vs_pve(log)
                except Exception as e:
                    log.error(f"reconcile running-vs-PVE falló: {e}")
            if tick % 10 == 0:
                try:
                    await _reconcile_running_containers(log)
                except Exception as e:
                    log.error(f"reconcile running containers falló: {e}")
            if tick % 10 == 0:
                try:
                    await _reconcile_orphan_provisioning(log)
                except Exception as e:
                    log.error(f"reconcile orphan provisioning falló: {e}")
            if tick % 10 == 0:
                try:
                    await _reconcile_failed_orphans(log)
                except Exception as e:
                    log.error(f"reconcile failed-orphans falló: {e}")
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
                    continue
                ref_key = f"{r['kind']}:{r['ref_id']}"
                with db() as c:
                    last = c.execute("SELECT last_billed_at FROM credit_billing WHERE ref_key=?", (ref_key,)).fetchone()
                last_ts = last[0] if last else None
                if last_ts is None:
                    try:
                        created = lifecycle.parse_utc_datetime(r["created_at"])
                    except Exception:
                        created = now - 1
                    last_ts = max(created, now - BILL_MAX_CATCHUP)
                dt = min(max(now - last_ts, 0.0), BILL_MAX_CATCHUP)
                is_interruptible = bool(r["interruptible"]) if "interruptible" in r.keys() else False
                if r["kind"] == "vm":
                    cost = vm_hourly_cost(r["cpu"], r["ram_mb"], r["disk_gb"],
                                          _gpu_units(r),
                                          r["gpu_model"] if "gpu_model" in r.keys() else "",
                                          interruptible=is_interruptible) * dt / 3600
                elif r["kind"] == "ai_endpoint":
                    cost = vm_hourly_cost(r["cpu"] or 0, r["ram_mb"] or 0,
                                          r["disk_gb"] or 0, _gpu_units(r),
                                          r["gpu_model"] if "gpu_model" in r.keys() else "",
                                          is_interruptible) * dt / 3600
                else:  # container
                    cost = vm_hourly_cost(r["cpu"], r["ram_mb"], 0, 0, "", False) * dt / 3600
                if cost <= 0:
                    continue
                username = r["client_id"]
                with db() as c:
                    cur = c.execute(
                        "UPDATE users SET credits = MAX(credits - ?, 0) WHERE username=? RETURNING credits",
                        (cost, username))
                    row = cur.fetchone()
                    bal = row[0] if row else 0.0
                    c.execute("INSERT INTO credit_billing (ref_key, last_billed_at) VALUES (?,?) "
                              "ON CONFLICT(ref_key) DO UPDATE SET last_billed_at=excluded.last_billed_at",
                              (ref_key, now))
                    c.execute("INSERT INTO credit_events (username, delta, reason) VALUES (?,?,?)",
                              (username, -cost, f"billing {r['kind']}:{r['ref_id']} {int(dt)}s"))
                if bal <= 0:
                    managed_by = r["managed_by"] if "managed_by" in r.keys() else ""
                    if r["kind"] == "vm" and str(managed_by).startswith("ai:"):
                        try:
                            await ai_endpoints_backend.stop_for_vm(int(r["ref_id"]))
                        except Exception as e:
                            log.error(f"no se pudo detener AI endpoint de VM {r['ref_id']}: {e}")
                        continue
                    if r["kind"] == "ai_endpoint":
                        try:
                            await ai_endpoints_backend.stop_for_billing(r["ref_id"])
                        except Exception as e:
                            log.error(f"no se pudo detener AI endpoint {r['ref_id']}: {e}")
                        continue
                    vmid = int(r['ref_id'])
                    drv = _driver_for_resource(r)
                    gmap = r["gpu_mapping"] if "gpu_mapping" in r.keys() else None
                    api = "qemu" if gmap else await drv.detect_kind(vmid, "lxc")
                    if api == "ninguno":
                        api = "lxc"
                    log.warning(f"saldo agotado para {username}: deteniendo VM {vmid} ({api})")
                    try:
                        await drv.stop(vmid, api)
                        with db() as c:
                            ok = lifecycle.transition(
                                c, client_id=username, kind="vm", ref_id=str(vmid),
                                event="billing_stop", expected="running")
                        if ok:
                            asyncio.create_task(_resource_event_broadcast("vm", str(vmid), "stopped", username))
                    except (HTTPException, drivers.DriverError) as e:
                        log.error(f"no se pudo detener VM {vmid}: {e}")
        except Exception as e:
            import traceback
            log.error(f"credit_billing_loop: {e}\n{traceback.format_exc()}")

async def _reconcile_running_vs_pve(log):
    with db() as c:
        rows = c.execute("""SELECT client_id, ref_id, gone_sweep_count, node_id
                           FROM resources WHERE kind='vm' AND status='running'""").fetchall()
    if not rows:
        return

    by_node: dict = {}
    for r in rows:
        nid = _row_node_id(r)
        by_node.setdefault(nid, []).append(r)

    for node_id, node_rows in by_node.items():
        try:
            drv = _driver_for_node(node_id)
            existing = await drv.exists_map(strict=True)
        except (HTTPException, drivers.DriverError) as e:
            log.warning(f"reconcile running-vs-{node_id}: backend caído ({e}), saltando sweep para este nodo")
            continue

        if not existing and node_rows:
            log.warning(f"reconcile running-vs-{node_id}: devolvió 0 recursos con VMs running; saltando sweep")
            continue

        for r in node_rows:
            vmid = r["ref_id"]
            if str(vmid) in existing:
                if r["gone_sweep_count"] > 0:
                    with db() as c:
                        c.execute("UPDATE resources SET gone_sweep_count=0 WHERE kind='vm' AND ref_id=?", (vmid,))
            else:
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
    if CONTAINER_BACKEND != "docker":
        return
    
    with db() as c:
        rows = c.execute("""SELECT client_id, ref_id, gone_sweep_count
                           FROM resources WHERE kind='container' AND status='running'""").fetchall()
    if not rows:
        return
    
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
            if r["gone_sweep_count"] > 0:
                with db() as c:
                    c.execute("UPDATE resources SET gone_sweep_count=0 WHERE kind='container' AND ref_id=?", (job_id,))
        else:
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

HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "60"))
HEARTBEAT_FAIL_THRESHOLD = int(os.environ.get("HEARTBEAT_FAIL_THRESHOLD", "3"))

async def _heartbeat_tick():
    import logging
    log = logging.getLogger("heartbeat")

    with db() as c:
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
            with db() as c:
                if is_offline_by_heartbeat:
                    result = c.execute("""UPDATE nodes SET last_seen=datetime('now'),
                                 probe_fail_count=0, health='probe_ok', status='online'
                                 WHERE id=? AND status='offline' AND health LIKE 'probe_failed%'""", (node_id,))
                    if result.rowcount > 0:
                        log.info(f"nodo {node_id} volvió a online tras recuperarse")
                else:
                    c.execute("""UPDATE nodes SET last_seen=datetime('now'),
                                 probe_fail_count=0, health='probe_ok' WHERE id=?""", (node_id,))
        except Exception as e:
            with db() as c:
                c.execute("UPDATE nodes SET probe_fail_count=probe_fail_count+1 WHERE id=?", (node_id,))
                r = c.execute("SELECT probe_fail_count, status FROM nodes WHERE id=?", (node_id,)).fetchone()
                fail_count = r["probe_fail_count"] if r else 0
                new_status = r["status"] if r else "online"
                if fail_count >= HEARTBEAT_FAIL_THRESHOLD and new_status != "offline":
                    result = c.execute("""UPDATE nodes SET status='offline', health=?
                                 WHERE id=? AND status IN ('online', 'drain')""",
                              (f"probe_failed_{fail_count}x: {str(e)[:80]}", node_id))
                    if result.rowcount > 0:
                        log.warning(f"nodo {node_id} pasó a offline tras {fail_count} probes fallidos")

async def node_heartbeat_loop():
    import logging
    log = logging.getLogger("heartbeat")
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL)
        try:
            await _heartbeat_tick()
            await _fed_heartbeat_tick()
        except Exception as e:
            import traceback
            log.error(f"node_heartbeat_loop: {e}\n{traceback.format_exc()}")

FED_PEER_DEAD_SECONDS = int(os.environ.get("FED_PEER_DEAD_SECONDS", "300"))

async def _fed_heartbeat_tick():
    import logging
    log = logging.getLogger("fed_heartbeat")

    with db() as c:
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
            drv = FederatedDriver({"id": f"federated-{peer_id}", "endpoint": deleg["endpoint"]})
            status_resp = await drv._request("GET", f"/fed/v1/delegations/{delegation_id}", None)
            remote_status = status_resp.get("status", "unknown")
            ssh_reach = status_resp.get("ssh_reach", {})

            with db() as c:
                c.execute(
                    "UPDATE fed_delegations SET last_seen_at=datetime('now') WHERE delegation_id=?",
                    (delegation_id,)
                )

            with db() as c:
                res = c.execute(
                    "SELECT status, client_id FROM resources WHERE kind='vm' AND ref_id=?",
                    (local_vmid,)
                ).fetchone()
                if not res:
                    continue

                local_status = res["status"]
                client_id = res["client_id"]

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

                if ssh_reach:
                    validated = _valid_ssh_reach_entry(ssh_reach)
                    if validated:
                        c.execute(
                            "UPDATE fed_delegations SET ssh_reach_json=? WHERE delegation_id=?",
                            (json.dumps(validated), delegation_id)
                        )

        except Exception as e:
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
                        log.error(f"fed_heartbeat: par {peer_id} muerto ({age:.0f}s), fallando VM {local_vmid}")
                        res = c.execute(
                            "SELECT client_id, status FROM resources WHERE kind='vm' AND ref_id=?",
                            (local_vmid,)
                        ).fetchone()
                        if res and res["status"] not in ("failed", "deleted"):
                            lifecycle.transition_any_client(
                                c, kind="vm", ref_id=local_vmid,
                                event="peer_lost"
                            )
                            c.execute(
                                "UPDATE fed_delegations SET status='orphaned_pending_delete' WHERE delegation_id=?",
                                (delegation_id,)
                            )
                            c.execute(
                                "UPDATE nodes SET status='offline', health='peer_dead' WHERE id=?",
                                (f"federated-{peer_id}",)
                            )

    await _cleanup_orphaned_delegations(log)

async def _cleanup_orphaned_delegations(log):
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
            drv = FederatedDriver({"id": f"federated-{peer_id}", "endpoint": orphan["endpoint"]})
            await drv._request("POST", f"/fed/v1/delegations/{delegation_id}/delete", {})

            with db() as c:
                _fed_mark_deleted(c, delegation_id)
                c.execute(
                    "UPDATE nodes SET status='online', health='peer_online' WHERE id=? AND health='peer_dead'",
                    (f"federated-{peer_id}",)
                )
            log.info(f"fed_heartbeat: orphaned delegation {delegation_id} deleted successfully")
        except Exception as e:
            log.debug(f"fed_heartbeat: cannot cleanup orphan {delegation_id}: {e}")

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
    if "managed_by" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN managed_by TEXT NOT NULL DEFAULT ''")
    if "interruptible" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN interruptible INTEGER NOT NULL DEFAULT 0")
    if "min_replicas" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN min_replicas INTEGER DEFAULT 1")
    if "max_replicas" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN max_replicas INTEGER DEFAULT 10")
    if "scale_cpu_threshold" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN scale_cpu_threshold INTEGER DEFAULT 70")
    if "scale_cooldown_seconds" not in cols:
        conn.execute("ALTER TABLE resources ADD COLUMN scale_cooldown_seconds INTEGER DEFAULT 60")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_resources_host_id_new
        ON resources(host_id) WHERE host_id IS NOT NULL AND host_id LIKE '%-%'""")
    conn.commit()
    conn.close()

_init_db()
import sqlite3 as _s
_c = _s.connect(DB)
_cols = [r[1] for r in _c.execute("PRAGMA table_info(clients)")]
if "ssh_private_key" not in _cols:
    _c.execute("ALTER TABLE clients ADD COLUMN ssh_private_key TEXT DEFAULT ''")
    _c.commit()
_c.close()

# NUBECITA-VPC: tablas vpcs/vpc_ips/vpc_peerings + columna resources.vpc_ip
def _init_vpc_db():
    _vc = sqlite3.connect(DB)
    try:
        vpc_backend.init_schema(_vc)
        _cols = [r[1] for r in _vc.execute("PRAGMA table_info(resources)").fetchall()]
        if "vpc_ip" not in _cols:
            _vc.execute("ALTER TABLE resources ADD COLUMN vpc_ip TEXT")
        _vc.commit()
    finally:
        _vc.close()

_init_vpc_db()


def _backfill_default_vpcs():
    """NUBECITA-VPC: cada usuario existente recibe su VPC 'default' (idempotente).
    Best-effort por usuario: un fallo de IPAM no bloquea el startup."""
    try:
        conn = sqlite3.connect(DB)
    except Exception:
        return
    try:
        try:
            usernames = [r[0] for r in conn.execute("SELECT username FROM users").fetchall()]
        except sqlite3.OperationalError:
            usernames = []
        for u in usernames:
            try:
                vpc_backend.ensure_default_vpc(conn, u)
            except Exception:
                pass
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


def _init_users():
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
    conn.execute(
        "INSERT OR IGNORE INTO clients (id, token_hash, cpu_quota, ram_quota_mb, disk_quota_gb, max_vms, max_containers) "
        "VALUES (?,?,?,?,?,?,?)",
        ("test", hashlib.sha256(b"test").hexdigest(), 4, 8192, 40, 2, 3))
    conn.commit()
    conn.close()

_init_users()
_backfill_default_vpcs()

def _migrate_user_tokens():
    conn = sqlite3.connect(DB)
    _ut_existed = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='user_tokens'").fetchone() is not None
    conn.execute("""CREATE TABLE IF NOT EXISTS user_tokens (
        username TEXT NOT NULL,
        token_hash TEXT NOT NULL,
        created_at TEXT DEFAULT (datetime('now')),
        PRIMARY KEY (username, token_hash))""")
    tcols = [r[1] for r in conn.execute("PRAGMA table_info(user_tokens)").fetchall()]
    if "label" not in tcols:
        conn.execute("ALTER TABLE user_tokens ADD COLUMN label TEXT NOT NULL DEFAULT ''")
    if "last_used_at" not in tcols:
        conn.execute("ALTER TABLE user_tokens ADD COLUMN last_used_at TEXT")
    if "scopes" not in tcols:
        conn.execute("ALTER TABLE user_tokens ADD COLUMN scopes TEXT")
    if "spend_limit" not in tcols:
        conn.execute("ALTER TABLE user_tokens ADD COLUMN spend_limit REAL")
    if "spent" not in tcols:
        conn.execute("ALTER TABLE user_tokens ADD COLUMN spent REAL DEFAULT 0")
    if "max_replicas" not in tcols:
        conn.execute("ALTER TABLE user_tokens ADD COLUMN max_replicas INTEGER")
    if not _ut_existed:
        for uname, th in conn.execute("SELECT username, token_hash FROM users WHERE token_hash IS NOT NULL AND token_hash != ''"):
            conn.execute("INSERT OR IGNORE INTO user_tokens (username, token_hash) VALUES (?,?)", (uname, th))
        conn.execute("UPDATE users SET token_hash=NULL WHERE token_hash IS NOT NULL")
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
            pass
    for u in conn.execute("SELECT * FROM web_users"):
        row = conn.execute("SELECT username FROM users WHERE username=?", (u["username"],)).fetchone()
        if u["role"] == "client":
            if row:
                conn.execute("UPDATE users SET password_hash=? WHERE username=?", (u["password_hash"], u["username"]))
            else:
                conn.execute(
                    "INSERT INTO users (username, role, password_hash) VALUES (?,?,?)",
                    (u["username"], "client", u["password_hash"]))
        elif row:
            conn.execute("UPDATE users SET password_hash=?, role=? WHERE username=?",
                         (u["password_hash"], "admin", u["username"]))
        else:
            conn.execute("INSERT INTO users (username, role, password_hash) VALUES (?,?,?)",
                         (u["username"], "admin", u["password_hash"]))
    for row in conn.execute("SELECT username FROM users WHERE role='client' AND password_hash IS NULL"):
        pw = secrets.token_urlsafe(12)
        conn.execute("UPDATE users SET password_hash=? WHERE username=?", (h(pw), row["username"]))
        generated.append((row["username"], pw))
    conn.commit()
    conn.close()
    for uname, pw in generated:
        print(f"[migrate_users] password inicial generado para '{uname}': {pw}  (se muestra UNA sola vez, en este log)")

_migrate_users()

def _migrate_nodes():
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
        conn.execute("ALTER TABLE nodes ADD COLUMN labels_json TEXT NOT NULL DEFAULT '{}'")
    if "net_bridge" not in ncols:
        conn.execute(f"ALTER TABLE nodes ADD COLUMN net_bridge TEXT NOT NULL DEFAULT '{BRIDGE}'")
    if "net_gw" not in ncols:
        conn.execute(f"ALTER TABLE nodes ADD COLUMN net_gw TEXT NOT NULL DEFAULT '{CLOUD_GW}'")
    if "net_prefix" not in ncols:
        conn.execute(f"ALTER TABLE nodes ADD COLUMN net_prefix TEXT NOT NULL DEFAULT '{VM_NET_PREFIX}'")
    if "health" not in ncols:
        conn.execute("ALTER TABLE nodes ADD COLUMN health TEXT NOT NULL DEFAULT ''")
    if "probe_fail_count" not in ncols:
        conn.execute("ALTER TABLE nodes ADD COLUMN probe_fail_count INTEGER NOT NULL DEFAULT 0")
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
    import jobqueue
    conn = sqlite3.connect(DB)
    jobqueue.migrate(conn)
    conn.commit()
    conn.close()

_migrate_jobs()

def _migrate_agent_tables():
    conn = sqlite3.connect(DB)

    conn.execute("""CREATE TABLE IF NOT EXISTS agent_enroll_tokens (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token_hash TEXT NOT NULL UNIQUE,
        created_at TEXT DEFAULT (datetime('now')),
        expires_at TEXT NOT NULL,
        used_at TEXT,
        used_by_node TEXT
    )""")

    conn.execute("""CREATE TABLE IF NOT EXISTS agent_credentials (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        node_id TEXT NOT NULL UNIQUE,
        credential_hash TEXT NOT NULL,
        created_at TEXT DEFAULT (datetime('now'))
    )""")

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

    conn.execute("""CREATE TABLE IF NOT EXISTS agent_inventory (
        node_id TEXT PRIMARY KEY,
        last_seen TEXT,
        inventory_json TEXT NOT NULL DEFAULT '{}',
        free_capacity_json TEXT NOT NULL DEFAULT '{}',
        ssh_reach_json TEXT NOT NULL DEFAULT '{}'
    )""")

    inv_cols = [r[1] for r in conn.execute("PRAGMA table_info(agent_inventory)").fetchall()]
    if "owner_active" not in inv_cols:
        conn.execute("ALTER TABLE agent_inventory ADD COLUMN owner_active INTEGER NOT NULL DEFAULT 0")
    if "owner_reason" not in inv_cols:
        conn.execute("ALTER TABLE agent_inventory ADD COLUMN owner_reason TEXT NOT NULL DEFAULT ''")
    if "owner_active_since" not in inv_cols:
        conn.execute("ALTER TABLE agent_inventory ADD COLUMN owner_active_since TEXT")
    if "inactive_heartbeat_count" not in inv_cols:
        conn.execute("ALTER TABLE agent_inventory ADD COLUMN inactive_heartbeat_count INTEGER NOT NULL DEFAULT 0")
    if "gpu_metrics_json" not in inv_cols:
        conn.execute("ALTER TABLE agent_inventory ADD COLUMN gpu_metrics_json TEXT NOT NULL DEFAULT '[]'")

    conn.commit()
    conn.close()
    _migrate_ecosystem()

def _migrate_ecosystem():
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
    conn = sqlite3.connect(DB)
    federation.migrate(conn)
    conn.close()

_migrate_federation()

def _migrate_wal():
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
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()

def _clean_token_label(s) -> str:
    bad = set("'\"<>;&\\")
    s = "".join(ch for ch in str(s or "") if ch.isprintable() and ch not in bad)
    return re.sub(r"\s+", " ", s).strip()[:80]

def _hash(tok: str) -> str:
    import hashlib
    return hashlib.sha256(tok.encode()).hexdigest()

def _resolve_client_row(c, tok: str):
    th = _hash(tok)
    row = c.execute("SELECT * FROM users WHERE token_hash=? AND role='client' LIMIT 1", (th,)).fetchone()
    if row:
        return row, "web", None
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

def _synthetic_admin_client(tok: str) -> dict:
    """NUBECITA-SPA: cliente sintético para la sesión web de admin (token ==
    ADMIN_TOKEN) SIN header X-Nubecita-As-Client. No hay fila en users: las
    cuotas van en 0 y los empty states del frontend cubren la vista.
    El header solo se honra para ADMIN_TOKEN; para tokens de client se
    ignora (sin escalada de privilegios)."""
    return {"username": "admin", "id": "admin", "role": "admin",
            "password_hash": None, "cpu_quota": 0, "ram_quota_mb": 0,
            "disk_quota_gb": 0, "max_vms": 0, "max_containers": 0,
            "ssh_key": "", "ssh_private_key": "", "subnet": None,
            "credits": 0.0, "created_at": None,
            "token_hash": _hash(tok), "token_kind": "web"}

def current_client(authorization: str = Header(default=""),
                   x_nubecita_as_client: str = Header(default="")) -> dict:
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing Bearer token")
    tok = authorization[7:]
    with db() as c:
        row, kind, token_meta = _resolve_client_row(c, tok)
        if row and kind == "api":
            c.execute("""UPDATE user_tokens SET last_used_at=datetime('now')
                        WHERE username=? AND token_hash=?
                        AND (last_used_at IS NULL OR last_used_at < datetime('now', '-60 seconds'))""",
                      (row["username"], _hash(tok)))
        if not row and tok == ADMIN_TOKEN:
            # NUBECITA-SPA: la sesión web de admin también usa scope cliente.
            uname = (x_nubecita_as_client or "").strip()
            if uname:
                row = c.execute("SELECT * FROM users WHERE username=?", (uname,)).fetchone()
                if not row:
                    raise HTTPException(404, f"X-Nubecita-As-Client: el usuario «{uname}» no existe")
                kind, token_meta = "web", None
            else:
                return _synthetic_admin_client(tok)
    if not row:
        raise HTTPException(401, "invalid client token")
    d = dict(row)
    d["id"] = d["username"]
    d["token_hash"] = _hash(tok)
    d["token_kind"] = kind
    if token_meta:
        d["token_scopes"] = token_meta["scopes"]
        d["token_spend_limit"] = token_meta["spend_limit"]
        d["token_spent"] = token_meta["spent"]
        d["token_max_replicas"] = token_meta["max_replicas"]
    return d

def _check_token_scope(client: dict, required_scope: str):
    scopes = client.get("token_scopes")
    if scopes is None:
        return
    if required_scope not in scopes and "all" not in scopes:
        raise HTTPException(403, {
            "code": "scope_denied",
            "detail": f"token no tiene permiso para '{required_scope}'",
            "next": {"action": "create_new_token", "required_scope": required_scope}
        })

_ws_clients: set = set()
_ws_subs: dict = {}

async def _ws_auth(token: str) -> dict | None:
    if token and token == ADMIN_TOKEN:
        return {"role": "admin", "username": "admin"}
    with db() as c:
        row, _kind, _meta = _resolve_client_row(c, token)
    if row:
        return {"role": "client", "username": row["username"]}
    return None

async def _resource_event_broadcast(kind: str, ref_id: str, status: str, client_id: str | None = None):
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
            if sub.get("role") == "admin" or sub.get("username") == client_id:
                await ws.send_text(msg)
        except Exception:
            _ws_clients.discard(ws)

@app.websocket("/ws/events")
async def ws_events(websocket: WebSocket):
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

def _row_node_id(row) -> str:
    try:
        return (row["node_id"] if "node_id" in row.keys() else None) or "pve-1"
    except Exception:
        return "pve-1"

def _vm_api_kind(row) -> str:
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
    nid = _row_node_id(row)
    if nid == "pve-1":
        return

    with db() as c:
        node_row = c.execute("SELECT kind FROM nodes WHERE id=?", (nid,)).fetchone()
    if not node_row:
        raise HTTPException(501, f"la VM {vmid} vive en el backend {nid} (no existe en nodes)")

    node_kind = node_row["kind"]
    if node_kind == "agent":
        return
    if node_kind == "federated":
        return

    raise HTTPException(501, f"la VM {vmid} vive en el backend {nid}; su gestión "
                             "por API se habilita tras la integración e2e de ese nodo")

def _require_pve_row(row, vmid) -> None:
    return _require_supported_node(row, vmid)

class PVEProvider:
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
    kind = "harvester"
    IMPLEMENTED = False
    IMG_NAMESPACE = "harvester-system"
    STORAGE_CLASS = "harvester-longhorn"

    def __init__(self, node: dict):
        self.node = node
        self.base = (node.get("endpoint") or "").rstrip("/") + "/k8s/clusters/local"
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
        d = await self._req("GET", f"/apis/harvesterhci.io/v1beta1/namespaces/{self.IMG_NAMESPACE}/virtualmachineimages")
        cands = [i for i in d.get("items", [])
                 if name_part in i.get("metadata", {}).get("name", "")
                 and i.get("status", {}).get("progress") == 100]
        if not cands:
            raise HTTPException(409, "imagen base no encontrada/lista en el nodo Harvester")
        return cands[-1]["metadata"]["name"]

    def _vm_body(self, vmid, name, cpu, ram_mb, disk_gb, image, ssh_keys, ip_cidr, gw) -> dict:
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
        for kind_, nm in (("persistentvolumeclaims", f"rootdisk-{vmid}"),
                          ("secrets", f"cloudinit-{vmid}")):
            try:
                await self._req("DELETE", f"/api/v1/namespaces/{ns}/{kind_}/{nm}")
            except HTTPException as e:
                if "404" not in str(e.detail):
                    raise

    async def vm_status(self, ref_id: str, vkind: str = "", client_id: str = ""):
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

drivers.register_driver_class("harvester", HarvesterProvider)

_PROVIDER_KINDS = {"pve": PVEProvider, "harvester": HarvesterProvider}

def _node_row(node_id: str):
    with db() as c:
        r = c.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
    return dict(r) if r else None

def _driver_for_node(node_id: str):
    row = _node_row(node_id) or _node_row("pve-1")
    if row is None:
        raise HTTPException(500, f"nodo {node_id} no registrado")
    try:
        return drivers.driver_for(row)
    except ValueError as e:
        raise HTTPException(500, str(e))

def _driver_for_resource(res_row) -> "drivers.NodeDriver":
    node_id = _row_node_id(res_row)
    return _driver_for_node(node_id)

def provider_of(node_id: str):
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

_FREE_GPUS_CACHE: dict = {}
_FREE_GPUS_TTL = 30

async def _get_free_gpus_count(node_id: str, node_kind: str) -> int | None:
    now = time.time()
    cached = _FREE_GPUS_CACHE.get(node_id)
    if cached and (now - cached["ts"]) < _FREE_GPUS_TTL:
        return cached["count"]

    try:
        drv = _driver_for_node(node_id)
        if hasattr(drv, "free_gpus"):
            free = await drv.free_gpus()
            count = len(free) if free else 0
        else:
            count = 0
    except Exception:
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

async def _pick_node(cpu: int, ram_mb: int, disk_gb: int, need_gpu: bool = False,
                     gpu_model: str = "", interruptible: bool = False,
                     min_compute_cap: str = "", client_id: Optional[str] = None) -> dict:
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
    used = _node_assigned(node["id"])
    if node["capacity_cpu"] is not None and used["cpu"] + cpu > node["capacity_cpu"]:
        raise HTTPException(409, f"sin capacidad CPU en el nodo {node['id']}")
    if node["capacity_ram_mb"] is not None and used["ram_mb"] + ram_mb > node["capacity_ram_mb"]:
        raise HTTPException(409, f"sin capacidad RAM en el nodo {node['id']}")
    if node["capacity_disk_gb"] is not None and used["disk_gb"] + disk_gb > node["capacity_disk_gb"]:
        raise HTTPException(409, f"sin capacidad de disco en el nodo {node['id']}")

def nomad_headers():
    h = {}
    if NOMAD_TOKEN:
        h["Authorization"] = f"Bearer {NOMAD_TOKEN}"
    return h

def _nomad_resp(r):
    if r.status_code >= 400:
        raise HTTPException(502, f"Nomad error {r.status_code}: {r.text[:200]}")
    return r.json()

async def nomad_get(path: str) -> dict:
    async with httpx.AsyncClient(verify=False, timeout=30) as c:
        r = await c.get(f"{NOMAD_HOST}/v1{path}", headers=nomad_headers())
    return _nomad_resp(r)

async def nomad_post(path: str, body) -> dict:
    async with httpx.AsyncClient(verify=False, timeout=60) as c:
        r = await c.post(f"{NOMAD_HOST}/v1{path}", headers=nomad_headers(), json=body)
    return _nomad_resp(r)

async def nomad_delete(path: str) -> dict:
    async with httpx.AsyncClient(verify=False, timeout=60) as c:
        r = await c.delete(f"{NOMAD_HOST}/v1{path}", headers=nomad_headers())
    return _nomad_resp(r)

async def _nomad_job_exists(job_id: str) -> bool:
    try:
        await nomad_get(f"/job/{job_id}")
        return True
    except HTTPException as e:
        if "404" in str(e.detail):
            return False
        raise

async def _nomad_ensure_gone(job_id: str) -> None:
    try:
        await nomad_delete(f"/job/{job_id}?purge=true")
    except HTTPException as e:
        if "404" not in str(e.detail):
            raise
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
    ingress = _cf_tunnel_ingress()
    keep: list = []
    managed: list = []
    legacy_present = False
    for r in ingress:
        svc = str(r.get("service", ""))
        hostname = r.get("hostname")
        if svc.startswith("http_status"):
            continue
        if svc.startswith("ssh://"):
            if SSH_LEGACY_DOMAIN and hostname == SSH_LEGACY_DOMAIN and SSH_LEGACY_DOMAIN != SSH_DOMAIN:
                legacy_present = True
                managed.append(r)
            elif hostname == SSH_DOMAIN:
                managed.append(r)
            continue
        if hostname == SSH_DOMAIN:
            continue
        keep.append(r)
    if not any(r.get("hostname") == CLOUD_DOMAIN and str(r.get("service", "")).startswith("http://") for r in keep):
        keep.insert(0, {"hostname": CLOUD_DOMAIN, "service": "http://localhost:8088"})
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
    if not any(r.get("hostname") == SSH_DOMAIN for r in managed):
        managed.insert(0, {"hostname": SSH_DOMAIN, "service": f"ssh://{GATEWAY_IP}:2222"})
    front = sorted(managed, key=lambda r: 0 if r.get("hostname") == SSH_DOMAIN else 1)
    ingress_out = front + keep + [{"service": "http_status:404"}]
    res = _cf_request("PUT", f"accounts/{CF_ACCOUNT_ID}/cfd_tunnel/{CF_TUNNEL_ID}/configurations",
                      {"config": {"ingress": ingress_out}})
    if not res.get("success"):
        raise HTTPException(502, f"CF configurations: {res.get('errors')}")

def cf_del_ssh_host(host_id: str) -> None:
    ingress = _cf_tunnel_ingress()
    keep = [r for r in ingress if r.get("hostname") != f"{host_id}.{CLOUD_DOMAIN}"]
    if len(keep) == len(ingress):
        return
    if not any(str(r.get("service", "")).startswith("http_status") for r in keep):
        keep.append({"service": "http_status:404"})
    res = _cf_request("PUT", f"accounts/{CF_ACCOUNT_ID}/cfd_tunnel/{CF_TUNNEL_ID}/configurations",
                      {"config": {"ingress": keep}})
    if not res.get("success"):
        raise HTTPException(502, f"CF del: {res.get('errors')}")

@app.get("/internal/gw-user/{host_id}", include_in_schema=False)
async def gw_user(host_id: str, request: Request):
    peer = (request.client.host if request.client else "") or ""
    if request.headers.get("cf-connecting-ip") or peer not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(403, "endpoint interno")
    ssh_states = ','.join(f"'{s}'" for s in sorted(lifecycle.SSH_REACHABLE))
    with db() as c:
        r = c.execute(f"SELECT ref_id, client_id FROM resources WHERE kind='vm' AND host_id=? AND status IN ({ssh_states}) LIMIT 1", (host_id,)).fetchone()
        if not r:
            raise HTTPException(404, "no vm")
        k = c.execute("SELECT ssh_key FROM users WHERE username=?", (r["client_id"],)).fetchone()
    vmid_i = int(r["ref_id"])
    tgt = await _ssh_target_for_vm_async(vmid_i) or {"host": vmIp_of(vmid_i), "port": 22}
    return {"vmid": vmid_i, "ip": tgt["host"], "host": tgt["host"], "port": int(tgt["port"]),
            "keys": (k["ssh_key"] if k else "")}

def sshgw_port(vmid: int) -> int:
    return 2200 + (vmid - VM_ID_BASE)

async def sshgw_up(vmid: int, host_id: str, extra_keys: str = "", extra_ssh: str = "") -> None:
    if not _ssh_user_safe(host_id):
        raise ValueError(f"host_id inseguro para el gateway: {host_id!r}")
    key_path = f"/opt/sshgw/vm{vmid}.key"
    pub_path = f"/opt/sshgw/vm{vmid}.key.pub"
    if not os.path.exists(key_path):
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", key_path, "-C", f"jump-{vmid}"],
                       check=True, capture_output=True, text=True, timeout=30)
    pub = open(pub_path).read().strip()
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
    all_keys = pub + "\n" + (extra_keys or "") + ("\n" + extra_ssh if extra_ssh else "")
    await inject_ssh(vmid, all_keys)
    os.makedirs("/var/sshgw", exist_ok=True)
    subprocess.run(["cp", key_path, f"/var/sshgw/vm{vmid}.key"], check=True, capture_output=True, timeout=15)
    subprocess.run(["chmod", "600", f"/var/sshgw/vm{vmid}.key"], check=True, capture_output=True, timeout=15)
    subprocess.run(["systemctl", "restart", "ssh-gateway"], capture_output=True, timeout=30)

def sshgw_down(vmid: int, host_id: str = None) -> None:
    subprocess.run(["bash", "-c",
                    f"rm -f /var/sshgw/vm{vmid}.key /opt/sshgw/vm{vmid}.key /opt/sshgw/vm{vmid}.key.pub"],
                   capture_output=True, timeout=30)
    if host_id:
        subprocess.run(["userdel", host_id], capture_output=True, timeout=30)

SSH_ORG_MAX_LEN = 25
SSH_SUFFIX_LEN = 6
SSH_HOST_ID_MAX_LEN = 32

def _ssh_user_safe(host_id: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", host_id or ""))

def _ssh_org_prefix(username: str) -> str:
    try:
        slug = ai_endpoints.endpoint_org_slug(username or "")
    except ValueError:
        slug = ""
    slug = re.sub(r"[^a-z0-9-]+", "", str(slug)).strip("-")[:SSH_ORG_MAX_LEN].strip("-")
    return slug or "vm"

def _ssh_host_id(username: str) -> str:
    org = _ssh_org_prefix(username)
    suffix = "".join(secrets.choice(string.ascii_lowercase + string.digits)
                     for _ in range(SSH_SUFFIX_LEN))
    hid = f"{org}-{suffix}"
    if len(hid) > SSH_HOST_ID_MAX_LEN:
        hid = hid[:SSH_HOST_ID_MAX_LEN]
    return hid

def _gen_host_id(username: str = "") -> str:
    for _ in range(20):
        h = _ssh_host_id(username)
        with db() as c:
            r = c.execute("SELECT 1 FROM resources WHERE host_id=?", (h,)).fetchone()
        if not r:
            return h
    return _ssh_host_id(username)

def ensure_ssh_user(vmid: int) -> None:
    import subprocess
    u = f"vm{vmid}"
    try:
        r = subprocess.run(["id", u], capture_output=True, text=True)
        if r.returncode == 0:
            return
        subprocess.run(["useradd", "-M", "-s", "/usr/sbin/nologin", u],
                       capture_output=True, text=True, timeout=30)
        subprocess.run(["usermod", "-p", "*", u],
                       capture_output=True, text=True, timeout=30)
    except Exception:
        pass

async def _all_qemu_configs(drv=None) -> dict:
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
    name = (device_name or "").strip()
    m = re.search(r"\[([^\]]+)\]", name)
    if m:
        return m.group(1).strip()
    if name:
        return name
    return f"GPU {device}"

async def _pci_mappings(drv=None) -> dict:
    if drv is None:
        drv = _driver_for_node("pve-1")
    try:
        if hasattr(drv, "_pci_mappings"):
            return await drv._pci_mappings()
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
    if not prefer_model:
        return free
    want = [g for g in free if g.get("model") == prefer_model]
    rest = [g for g in free if g.get("model") != prefer_model]
    return want + rest

def _parse_gpu_mappings(gmap) -> list:
    """gpu_mapping persistido: string simple (1 GPU) o lista JSON (N GPUs)."""
    import json as _json
    s = str(gmap or "").strip()
    if not s:
        return []
    if s.startswith("["):
        try:
            val = _json.loads(s)
            if isinstance(val, list):
                return [str(x) for x in val if str(x or "").strip()]
        except ValueError:
            pass
    return [s]

def _store_gpu_mappings(mappings: list) -> str:
    """Serializa un claim de GPUs: simple si es 1 (compat), JSON si son N."""
    import json as _json
    if not mappings:
        return ""
    if len(mappings) == 1:
        return str(mappings[0])
    return _json.dumps([str(x) for x in mappings])

async def _claim_free_gpu(prefer_model: str = "", node_id: str = "") -> dict:
    got = await _claim_free_gpus(1, prefer_model, node_id)
    return got[0]

async def _claim_free_gpus(count: int, prefer_model: str = "", node_id: str = "") -> list:
    """Claim all-or-nothing de N GPUs: si la k-ésima falla, libera las k-1 y 409."""
    count = max(1, int(count))
    if not node_id:
        raise HTTPException(500, "_claim_free_gpu requiere node_id")
    drv = _driver_for_node(node_id)
    claimed: list = []
    try:
        health = await _gpu_health(node_id)
        avoid: set = set()
        for _ in range(count):
            result = await drv.claim_gpu(prefer_model, avoid_addrs=avoid or None)
            g = result.get("gpu", {})
            g["dead"] = health.get(g.get("addr", ""), {}).get("alive", True) is False
            if g.get("dead"):
                await drv.release_gpu(result["mapping_id"])
                raise HTTPException(409, "la GPU seleccionada está eléctricamente muerta")
            claimed.append(result)
            if g.get("addr"):
                avoid.add(g["addr"])
        return claimed
    except drivers.DriverError as e:
        for res in claimed:
            try:
                await drv.release_gpu(res["mapping_id"])
            except drivers.DriverError:
                pass
        raise HTTPException(e.status_code, e.detail)

async def _release_gpu(mapping_id, node_id: str = ""):
    if not node_id:
        raise HTTPException(500, "_release_gpu requiere node_id")
    drv = _driver_for_node(node_id)
    for mid in _parse_gpu_mappings(mapping_id):
        try:
            await drv.release_gpu(mid)
        except drivers.DriverError:
            pass

async def _ai_gpu_detach_for_stop(vmid: int, node_id: str) -> str:
    if not node_id:
        return ""
    drv = _driver_for_node(node_id)
    cfgs = await drv._all_qemu_configs()
    cfg = cfgs.get(str(vmid)) or cfgs.get(vmid) or {}
    map_ids: list = []
    for k, v in cfg.items():
        if str(k).startswith("hostpci") and "mapping=" in str(v):
            map_ids.append(str(v).split("mapping=")[1].split(",")[0])
    if not map_ids:
        return ""
    for map_id in map_ids:
        deleted = await drv.delete_pci_mapping(map_id)
        if not deleted:
            raise RuntimeError(f"mapping {map_id} sigue retenido tras el stop")
    return ",".join(map_ids)

async def _ai_gpu_reattach_for_start(vmid: int, node_id: str, prefer_model: str = "",
                                     want: int = 1) -> str:
    """Re-anexa las GPUs de un endpoint AI detenido.

    want: cuántas GPUs debe terminar teniendo la VM (multi-GPU: N). Reaprovecha
    los mappings previos que sigan libres (en su mismo slot hostpci<i>) y pide
    nuevos para el faltante; sin esto un stop/start de una VM multi-GPU pierde
    la segunda GPU."""
    drv = _driver_for_node(node_id)
    cfgs = await drv._all_qemu_configs()
    cfg = cfgs.get(str(vmid)) or cfgs.get(vmid) or {}
    slots = sorted((int(str(k)[7:]), str(v)) for k, v in cfg.items()
                   if str(k).startswith("hostpci") and str(k)[7:].isdigit())
    if not slots and int(want) <= 0:
        return ""
    mappings = await drv._pci_mappings()
    owned_refs = set()
    for other_id, other_cfg in cfgs.items():
        if str(other_id) == str(vmid):
            continue
        for k2, v2 in other_cfg.items():
            if str(k2).startswith("hostpci") and "mapping=" in str(v2):
                owned_refs.add(str(v2).split("mapping=")[1].split(",")[0])
    result_slots: dict = {}
    kept: list = []
    for slot, v in slots:
        if "mapping=" not in str(v):
            continue
        ref = str(v).split("mapping=")[1].split(",")[0]
        if ref in mappings and ref not in owned_refs and ref not in kept:
            kept.append(ref)
            result_slots[slot] = ref
    want = max(0, int(want))
    needed = max(0, want - len(kept))
    if needed:
        claimed = await _claim_free_gpus(needed, prefer_model, node_id)
        # Slots "roto" (mapping viejo ya no válido) primero: se sobreescriben
        # y no queda una ref stale en la config de la VM.
        broken_slots = [s for s, _ in slots if s not in result_slots]
        for res in claimed:
            slot = next((s for s in broken_slots if s not in result_slots), None)
            if slot is None:
                slot = next(s for s in range(64) if s not in result_slots)
            result_slots[slot] = res["mapping_id"]
            kept.append(res["mapping_id"])
    for slot, ref in result_slots.items():
        await drv.set_qemu_config(vmid, {f"hostpci{slot}": f"mapping={ref},rombar=0"})
    return _store_gpu_mappings(kept)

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

# Máximo de GPUs por VM manual (POST /vm con gpu=N). Las AI-endpoints usan su
# propio tope (ai_endpoints.MAX_IMAGE_GPUS).
MAX_MANUAL_VM_GPUS = 4

class VMCreate(BaseModel):
    cpu: StrictInt = 1
    ram_gb: StrictInt = 2
    disk_gb: StrictInt = 10
    name: str = ""
    image: str = TEMPLATE
    gpu: int = 0
    gpu_model: str = ""
    interruptible: bool = False
    template: str = "ubuntu-24.04"
    min_compute_cap: str | float | int = ""
    ssh_keys: Optional[list[str] | str] = None

    @field_validator("gpu", mode="before")
    @classmethod
    def _coerce_gpu(cls, v):
        # Retrocompatible: gpu=True/False siguen siendo válidos (1/0 GPUs).
        if isinstance(v, bool):
            return 1 if v else 0
        return v

class ServiceCreate(BaseModel):
    name: str
    image: str = "nginx:alpine"
    cpu: int = 1
    ram_mb: int = 256
    replicas: int = 1
    port: int = 8080
    env: Optional[dict[str, str]] = None
    secrets: Optional[list[str]] = None
    command: Optional[list[str]] = None
    healthcheck_path: Optional[str] = None
    registry_auth: Optional[dict[str, str]] = None
    min_replicas: int = 1
    max_replicas: int = 10
    scale_cpu_threshold: int = 70
    scale_cooldown_seconds: int = 60
    ssh_keys: Optional[list[str] | str] = None
    # NUBECITA-VPC: campos opcionales, backwards-compatible (defaults None)
    vpc: Optional[str] = None                      # nombre de VPC del cliente
    volumes: Optional[dict[str, str]] = None       # host-path -> container-path
    stateful: Optional[bool] = None                # True => 1 réplica, sin autoscaling

class AdminCreateClient(BaseModel):
    id: str
    cpu_quota: int = 4
    ram_quota_mb: int = 8192
    disk_quota_gb: int = 40
    max_vms: int = 2
    max_containers: int = 3
    ssh_key: str = ""

ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "change-me")

_admin_bearer = HTTPBearer(auto_error=False)

def admin_auth(credentials: HTTPAuthorizationCredentials = Depends(_admin_bearer)):
    if credentials is None or credentials.credentials != ADMIN_TOKEN:
        raise HTTPException(403, "invalid admin token")

def admin_auth_user(authorization: str = Header(default="")) -> dict:
    if not authorization.startswith("Bearer "):
        return {"username": "admin"}
    tok = authorization[7:]
    if tok == ADMIN_TOKEN:
        return {"username": "admin"}
    return {"username": "admin"}

_SSH_KEY_ALGS = frozenset((
    "ssh-ed25519", "ssh-rsa", "ssh-dss",
    "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com",
))

def _normalize_ssh_keys(keys: list[str] | str | None) -> str:
    if not keys:
        return ""
    if isinstance(keys, list):
        return "\n".join(k.strip() for k in keys if k.strip())
    return keys.strip()

def _valid_ssh_keys(s: str) -> bool:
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
    cip = (request.headers.get("cf-connecting-ip") or "").strip()
    if cip:
        return cip
    return request.client.host if request.client else ""

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
LANDING_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "website", "public")
LANDING_FILES = {
    "support.js": "application/javascript",
    "background-integration.js": "application/javascript",
    "device-graph.js": "application/javascript",
    "nubecita-story.js": "application/javascript",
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

@app.get("/background-integration.js", include_in_schema=False)
def landing_background_integration_js():
    return _landing_file("background-integration.js")

@app.get("/device-graph.js", include_in_schema=False)
def landing_device_graph_js():
    return _landing_file("device-graph.js")

@app.get("/nubecita-story.js", include_in_schema=False)
def landing_nubecita_story_js():
    return _landing_file("nubecita-story.js")

@app.get("/assets/{name}", include_in_schema=False)
def landing_asset(name: str):
    return _landing_file("assets/" + name)

@app.get("/app-admin.js", include_in_schema=False)
def app_admin_js():
    from fastapi.responses import Response, FileResponse
    return FileResponse(os.path.join(WEB_DIR, "app-admin.js"),
                        media_type="application/javascript")

@app.get("/react/island.js", include_in_schema=False)
def react_island():
    from fastapi.responses import Response, FileResponse
    p = os.path.join(WEB_DIR, "react-island.js")
    if not os.path.exists(p):
        raise HTTPException(404, "wizard React no disponible en este deploy")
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

class LoginReq(BaseModel):
    username: str
    password: str

LOGIN_RATE_MAX = 5
LOGIN_RATE_WINDOW = 60
_LOGIN_ATTEMPTS: dict[str, list] = {}
_LOGIN_ATTEMPTS_LOCK = threading.Lock()

def _login_rate_check(host: str) -> None:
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

    email_domain = body.username.split("@")[1] if "@" in body.username else None
    if email_domain:
        backend_url = federation_config.get_federation_backend(email_domain)
        if backend_url:
            result = await federation_proxy.proxy_login(backend_url, body.username, body.password)
            if result["status_code"] == 200:
                data = result["data"]
                data["_federated"] = backend_url
                _login_rate_reset(host)
                return data
            elif result["status_code"] == 401:
                raise HTTPException(401, "usuario o contraseña inválidos")
            else:
                raise HTTPException(result["status_code"], result["data"].get("error", "federation error"))

    with db() as c:
        row = c.execute("SELECT * FROM users WHERE username=?", (body.username,)).fetchone()
    if not row or not row["password_hash"] or row["password_hash"] != hashlib.sha256(body.password.encode()).hexdigest():
        raise HTTPException(401, "usuario o contraseña inválidos")
    _login_rate_reset(host)
    if row["role"] == "admin":
        return {"role": "admin", "token": ADMIN_TOKEN, "username": row["username"]}
    import secrets as _sec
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

def _user_row_or_404(c, username: str):
    r = c.execute("SELECT role FROM users WHERE username=?", (username,)).fetchone()
    if not r:
        raise HTTPException(404, "usuario no existe")
    return r

@app.delete("/admin/users/{username}", dependencies=[Depends(admin_auth)])
def admin_delete_user(username: str):
    with db() as c:
        r = _user_row_or_404(c, username)
        if r["role"] == "admin":
            raise HTTPException(400, "no se puede borrar un admin desde acá")
        c.execute("DELETE FROM users WHERE username=?", (username,))
        c.execute("DELETE FROM user_tokens WHERE username=?", (username,))
    return {"username": username, "deleted": True}

@app.get("/admin/users/{username}/tokens", dependencies=[Depends(admin_auth)])
def admin_list_tokens(username: str):
    """Lista los tokens API de un usuario (admin). El id es el token_hash (nunca el token)."""
    with db() as c:
        r = _user_row_or_404(c, username)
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
    role: str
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
            c.execute("INSERT INTO user_tokens (username, token_hash, label) VALUES (?,?,?)",
                      (body.username, _hash(token), "creado por admin"))
    # NUBECITA-VPC: el usuario nace con su VPC 'default' (best-effort: nunca bloquea el alta)
    try:
        with db() as c:
            vpc_backend.ensure_default_vpc(c, body.username)
    except Exception:
        pass
    return {"username": body.username, "role": body.role,
            **({} if not token else {"token": token, "note": "guardá este token: no se puede volver a leer"})}

@app.post("/admin/clients", dependencies=[Depends(admin_auth)], include_in_schema=False)
def legacy_create_client(body: AdminCreateClient):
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
    # NUBECITA-VPC: el client nace con su VPC 'default' (best-effort)
    try:
        with db() as c:
            vpc_backend.ensure_default_vpc(c, body.id)
    except Exception:
        pass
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
        c.execute("INSERT INTO user_tokens (username, token_hash, label) VALUES (?,?,?)",
                  (client_id, _hash(token), "regen admin"))
        c.execute("UPDATE users SET token_hash=NULL WHERE username=?", (client_id,))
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
    drv = _driver_for_node(node_id)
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
            cl["id"] = cl["username"]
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

RATE_KEYS = ("cpu", "ram_gb", "disk_gb", "gpu")
RATE_LABELS = {"cpu": "vCPU (cr/core/h)", "ram_gb": "RAM (cr/GB/h)",
               "disk_gb": "Disco (cr/GB/h)", "gpu": "GPU (cr/unidad/h)"}

class RateUpdate(BaseModel):
    cpu: Optional[float] = None
    ram_gb: Optional[float] = None
    disk_gb: Optional[float] = None
    gpu: Optional[float] = None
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
    with db() as c:
        if client_id is not None:
            row = c.execute("SELECT gpu_mapping, node_id, status, managed_by FROM resources WHERE client_id=? AND kind='vm' AND ref_id=? AND status NOT IN ('deleted','failed') LIMIT 1",
                            (client_id, str(vmid))).fetchone()
            if not row:
                raise HTTPException(404, "VM no existe o no te pertenece")
        else:
            row = c.execute("SELECT gpu_mapping, node_id, status, managed_by FROM resources WHERE kind='vm' AND ref_id=? AND status NOT IN ('deleted','failed') LIMIT 1",
                            (str(vmid),)).fetchone()
    if row and row["status"] == "deleting":
        raise HTTPException(409, f"la VM {vmid} se está eliminando")
    if row:
        _require_pve_row(row, vmid)

    drv = _driver_for_resource(row) if row else _driver_for_node("pve-1")
    api = _vm_api_kind(row) if row else "lxc"
    try:
        st = await drv.status(vmid, api)
        cur = st.get("status")
    except drivers.DriverError:
        raise HTTPException(404, f"VM {vmid} no existe en PVE")
    if cur == "absent":
        raise HTTPException(404, f"VM {vmid} no existe en PVE")
    if action == "stop" and cur == "stopped":
        with db() as c:
            lifecycle.transition_any_client(
                c, kind="vm", ref_id=str(vmid), event="stop", expected="running")
        return {"vmid": vmid, "status": "stopped"}
    if action == "start" and cur == "running":
        with db() as c:
            lifecycle.transition_any_client(
                c, kind="vm", ref_id=str(vmid), event="start", expected="stopped")
        return {"vmid": vmid, "status": "running"}
    with db() as c:
        res = c.execute("SELECT * FROM resources WHERE kind='vm' AND ref_id=? AND status NOT IN ('deleted','failed') LIMIT 1",
                        (str(vmid),)).fetchone()
    if action == "start" and res and _user_credits(res["client_id"]) <= 0:
        raise HTTPException(402, "el cliente no tiene créditos; hacé un top-up antes de arrancar la VM")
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
    if timeout_reached:
        return {"vmid": vmid, "status": cur, "timeout": True, "note": "operación no confirmada en 120s"}
    with db() as c:
        ok = False
        if cur == "running":
            ok = lifecycle.transition_any_client(
                c, kind="vm", ref_id=str(vmid), event="start", expected="stopped")
        elif cur == "stopped":
            ok = lifecycle.transition_any_client(
                c, kind="vm", ref_id=str(vmid), event="stop", expected="running")
        if not ok:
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
            await _pve_ensure_gone(api, int(ref_id), node_id=_row_node_id(r))
            if gmap:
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
    kind: str = "fake"
    endpoint: str = ""
    token_ref: str = ""
    pve_node: str = ""
    capacity_cpu: Optional[int] = None
    capacity_ram_mb: Optional[int] = None
    capacity_disk_gb: Optional[int] = None
    gpus: int = 0
    net_bridge: Optional[str] = None
    net_gw: Optional[str] = None
    net_prefix: Optional[str] = None
    probe: bool = True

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

    if body.token_ref:
        if body.token_ref != _TOKEN_REF_LEGACY and not _TOKEN_REF_PATTERN.match(body.token_ref):
            raise HTTPException(400, f"token_ref '{body.token_ref}' no permitido; "
                                     f"debe ser PVE_TOKEN__<suffix> o HARVESTER_TOKEN__<suffix>")

    net_bridge = body.net_bridge or BRIDGE
    net_gw = body.net_gw or CLOUD_GW
    net_prefix = body.net_prefix or VM_NET_PREFIX

    vm_id_base = VM_ID_BASE
    vm_id_limit = 200
    max_ip_offset = vm_id_base + vm_id_limit - 1 - vm_id_base + 2
    if max_ip_offset > 254:
        raise HTTPException(400, f"rango de vmid ({vm_id_limit}) excede la /24 (máx 253 hosts)")

    initial_status = "online"
    health_reason = ""
    pve_node = body.pve_node.strip() if body.pve_node else ""
    discovered_pve_node = ""

    if body.probe and body.kind != "harvester":
        try:
            temp_row = {
                "id": body.id, "kind": body.kind, "endpoint": body.endpoint,
                "token_ref": body.token_ref, "pve_node": pve_node or "proxmox"
            }
            drv = drivers.driver_for(temp_row)

            if body.kind == "pve" and not pve_node:
                try:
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
                    pass

            if hasattr(drv, "probe"):
                await drv.probe()
            initial_status = "online"
            health_reason = "probe_ok"
        except HTTPException:
            raise
        except Exception as e:
            initial_status = "offline"
            health_reason = f"probe_failed: {str(e)[:100]}"
    elif body.kind == "harvester":
        initial_status = "offline"
        health_reason = "pending_manual_validation"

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
    status: Optional[str] = None
    capacity_cpu: Optional[int] = None
    capacity_ram_mb: Optional[int] = None
    capacity_disk_gb: Optional[int] = None
    gpus: Optional[int] = None
    net_bridge: Optional[str] = None
    net_gw: Optional[str] = None
    net_prefix: Optional[str] = None
    labels: Optional[dict] = None

def _set_field_if_present(body, field: str, sets: list, vals: list):
    v = getattr(body, field, None)
    if v is not None:
        sets.append(f"{field}=?"); vals.append(v)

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
        _set_field_if_present(body, f, sets, vals)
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

_SYSTEM_CACHE: dict = {"ts": 0.0, "data": None}
_SYSTEM_CACHE_LOCK = threading.Lock()
_SYSTEM_CACHE_TTL = 60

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

AGENT_ENROLL_TOKEN_TTL = int(os.environ.get("AGENT_ENROLL_TOKEN_TTL", "3600"))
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
    runtime: str = "fake"
    node_class: str = "dedicated"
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
        result = c.execute(
            """UPDATE agent_enroll_tokens
               SET used_at=datetime('now'), used_by_node=?
               WHERE token_hash=? AND used_at IS NULL AND expires_at > datetime('now')""",
            (body.hostname, token_hash)
        )
        if result.rowcount == 0:
            raise HTTPException(401, "token inválido, ya usado o expirado")

    node_id = f"agent-{body.hostname.lower().replace('.', '-')[:20]}-{secrets.token_hex(4)}"

    credential = secrets.token_urlsafe(48)
    credential_hash = _hash(credential)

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
        c.execute(
            """INSERT INTO nodes (id, kind, endpoint, capacity_cpu, capacity_ram_mb,
                                  capacity_disk_gb, gpus, status, labels_json, capabilities_json, health)
               VALUES (?, 'agent', '', ?, ?, ?, ?, 'online', ?, ?, 'enrolled')""",
            (node_id, body.cpu, body.ram_mb, body.disk_gb, len(body.gpus),
             json.dumps(labels), json.dumps(caps))
        )

        c.execute(
            """INSERT INTO agent_credentials (node_id, credential_hash)
               VALUES (?, ?)""",
            (node_id, credential_hash)
        )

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
    out = {}
    if not isinstance(raw, dict):
        return out
    if "host" in raw:
        v = _valid_ssh_reach_entry(raw)
        if v:
            out["default"] = v
    for k, e in raw.items():
        if k == "default" or (isinstance(k, str) and k in my_vmids):
            v = _valid_ssh_reach_entry(e)
            if v:
                out[k] = v
    return out

OWNER_INACTIVE_THRESHOLD = int(os.environ.get("OWNER_INACTIVE_THRESHOLD", "3"))

async def _process_owner_active(node_id: str, log) -> None:
    with db() as c:
        node = c.execute("SELECT labels_json FROM nodes WHERE id=?", (node_id,)).fetchone()
    if not node:
        return
    labels = json.loads(node["labels_json"] or "{}")
    if labels.get("class") != "shared":
        return

    with db() as c:
        vms = c.execute(
            """SELECT ref_id, client_id FROM resources
               WHERE node_id=? AND kind='vm' AND status='running' AND interruptible=1""",
            (node_id,)
        ).fetchall()

    if not vms:
        return

    log.info(f"nodo {node_id} owner_active: suspendiendo {len(vms)} VMs interrumpibles")

    for vm in vms:
        vmid = int(vm["ref_id"])
        client_id = vm["client_id"]
        try:
            with db() as c:
                existing = c.execute(
                    """SELECT 1 FROM agent_commands
                       WHERE node_id=? AND op='suspend' AND state IN ('pending', 'leased')
                       AND CAST(json_extract(args_json, '$.vmid') AS INTEGER)=?""",
                    (node_id, vmid)
                ).fetchone()
                if existing:
                    continue
                c.execute(
                    """INSERT INTO agent_commands (node_id, op, args_json, state, created_at)
                       VALUES (?, 'suspend', ?, 'pending', datetime('now'))""",
                    (node_id, json.dumps({"vmid": vmid}))
                )
            log.info(f"encolado suspend para VM {vmid} (nodo {node_id})")
        except Exception as e:
            log.error(f"error encolando suspend para VM {vmid}: {e}")

async def _process_owner_inactive(node_id: str, log) -> None:
    with db() as c:
        node = c.execute("SELECT labels_json FROM nodes WHERE id=?", (node_id,)).fetchone()
    if not node:
        return
    labels = json.loads(node["labels_json"] or "{}")
    if labels.get("class") != "shared":
        return

    with db() as c:
        vms = c.execute(
            """SELECT ref_id, client_id FROM resources
               WHERE node_id=? AND kind='vm' AND status='paused' AND interruptible=1""",
            (node_id,)
        ).fetchall()

    if not vms:
        return

    log.info(f"nodo {node_id} owner_inactive: resumiendo {len(vms)} VMs pausadas")

    for vm in vms:
        vmid = int(vm["ref_id"])
        client_id = vm["client_id"]
        try:
            with db() as c:
                existing = c.execute(
                    """SELECT 1 FROM agent_commands
                       WHERE node_id=? AND op='resume' AND state IN ('pending', 'leased')
                       AND CAST(json_extract(args_json, '$.vmid') AS INTEGER)=?""",
                    (node_id, vmid)
                ).fetchone()
                if existing:
                    continue
                c.execute(
                    """INSERT INTO agent_commands (node_id, op, args_json, state, created_at)
                       VALUES (?, 'resume', ?, 'pending', datetime('now'))""",
                    (node_id, json.dumps({"vmid": vmid}))
                )
            log.info(f"encolado resume para VM {vmid} (nodo {node_id})")
        except Exception as e:
            log.error(f"error encolando resume para VM {vmid}: {e}")

class AgentHeartbeatBody(BaseModel):
    cpu_free: int = 0
    ram_free_mb: int = 0
    disk_free_gb: int = 0
    gpus: list = []
    vm_states: dict = {}
    ssh_reach: dict = {}
    owner_active: bool = False
    owner_reason: str = ""
    gpu_metrics: list = []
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

    with db() as c:
        my_vmids = {str(r[0]) for r in c.execute(
            "SELECT ref_id FROM resources WHERE kind='vm' AND node_id=? AND status NOT IN ('deleted','failed')",
            (node_id,)
        )}

    valid_states = {}
    for vmid_str, state in body.vm_states.items():
        if vmid_str in my_vmids:
            valid_states[vmid_str] = state
        else:
            log.warning(f"agente {node_id} reportó vmid {vmid_str} que no le pertenece; ignorado")

    with db() as c:
        prev_row = c.execute(
            "SELECT owner_active, owner_active_since, inactive_heartbeat_count FROM agent_inventory WHERE node_id=?",
            (node_id,)
        ).fetchone()
        prev_owner_active = bool(prev_row["owner_active"]) if prev_row else False
        prev_owner_since = prev_row["owner_active_since"] if prev_row else None
        prev_inactive_count = int(prev_row["inactive_heartbeat_count"]) if prev_row else 0

    owner_active_since = None
    inactive_count = 0
    if body.owner_active:
        if prev_owner_active and prev_owner_since:
            owner_active_since = prev_owner_since
        else:
            owner_active_since = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        inactive_count = 0
    else:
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

    if body.owner_active:
        await _process_owner_active(node_id, log)
    elif not body.owner_active and inactive_count >= OWNER_INACTIVE_THRESHOLD:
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
            now = time.time()
            lease_until = now + 60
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

    return {"command_id": None}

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
        row = c.execute(
            "SELECT node_id, state, lease_until, op, args_json FROM agent_commands WHERE id=?",
            (body.command_id,)
        ).fetchone()

        if not row:
            raise HTTPException(404, "comando no existe")

        if row["node_id"] != node_id:
            raise HTTPException(403, "comando pertenece a otro nodo")

        if row["state"] in ("done", "failed", "cancelled"):
            return {"ok": True, "note": "already processed"}

        if row["state"] != "leased":
            raise HTTPException(409, f"comando en estado inesperado: {row['state']}")

        if row["lease_until"] and row["lease_until"] < time.time():
            raise HTTPException(409, "lease expirado; comando pudo ser reasignado")

        new_state = "done" if body.ok else "failed"
        c.execute(
            """UPDATE agent_commands SET
               state=?,
               result_json=?,
               updated_at=datetime('now')
               WHERE id=? AND state='leased'""",
            (new_state, json.dumps(body.result), body.command_id)
        )

    if body.ok:
        op = row["op"]
        args = json.loads(row["args_json"] or "{}")
        vmid = args.get("vmid")
        if vmid and op in ("suspend", "resume"):
            await _handle_suspend_resume_ack(node_id, op, vmid, log)

    return {"ok": True}

async def _handle_suspend_resume_ack(node_id: str, op: str, vmid: int, log) -> None:
    with db() as c:
        vm = c.execute(
            """SELECT client_id, status, interruptible FROM resources
               WHERE kind='vm' AND ref_id=? AND node_id=?""",
            (str(vmid), node_id)
        ).fetchone()

        if not vm:
            log.warning(f"ack {op} vmid={vmid}: VM no encontrada en ledger")
            return

        if not vm["interruptible"]:
            log.error(f"ack {op} vmid={vmid}: VM NO es interrumpible, ignorando")
            return

        client_id = vm["client_id"]

        if op == "suspend":
            ok = lifecycle.transition(
                c, client_id=client_id, kind="vm", ref_id=str(vmid),
                event="suspend", expected="running"
            )
            if ok:
                log.info(f"VM {vmid} -> paused (owner_active)")
                asyncio.create_task(_resource_event_broadcast("vm", str(vmid), "paused", client_id))
                asyncio.create_task(_send_ws_event(client_id, "vm_paused", vmid))
            else:
                log.warning(f"ack suspend vmid={vmid}: transición no aplicó (estado actual: {vm['status']})")

        elif op == "resume":
            ok = lifecycle.transition(
                c, client_id=client_id, kind="vm", ref_id=str(vmid),
                event="resume", expected="paused"
            )
            if ok:
                log.info(f"VM {vmid} -> running (owner_inactive)")
                asyncio.create_task(_resource_event_broadcast("vm", str(vmid), "running", client_id))
                asyncio.create_task(_send_ws_event(client_id, "vm_resumed", vmid))
            else:
                log.warning(f"ack resume vmid={vmid}: transición no aplicó (estado actual: {vm['status']})")

async def _send_ws_event(client_id: str, event_type: str, vmid: int) -> None:
    if not _ws_clients:
        return
    ev = {"type": event_type, "vmid": vmid, "at": time.time()}
    msg = json.dumps(ev)
    for ws in list(_ws_clients):
        try:
            sub = _ws_subs.get(ws)
            if sub is None:
                continue
            if sub.get("username") == client_id:
                await ws.send_text(msg)
        except Exception:
            _ws_clients.discard(ws)

from drivers.agent import AgentDriver
_PROVIDER_KINDS["agent"] = AgentDriver

from drivers.federated import FederatedDriver
_PROVIDER_KINDS["federated"] = FederatedDriver
_PROVIDER_KINDS["incus"] = drivers.incus.IncusDriver

async def _pve_existing_in_range(strict: bool = False, node_id: str = "pve-1") -> dict:
    drv = _driver_for_node(node_id)
    try:
        return await drv.exists_map(strict=strict)
    except drivers.DriverError as e:
        if strict:
            raise HTTPException(e.status_code, e.detail)
        return {}

async def reconcile_deleted_vms() -> dict:
    with db() as c:
        deleted = {str(r[0]) for r in c.execute(
            "SELECT ref_id FROM resources WHERE kind='vm' AND status IN ('deleted','failed')")}
        active = {str(r[0]) for r in c.execute(
            "SELECT ref_id FROM resources WHERE kind='vm' AND status NOT IN ('deleted','failed')")}
    flagged = {v for v in deleted if v not in active}
    done = []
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
            with db() as c:
                row = c.execute(
                    "SELECT gpu_mapping, node_id FROM resources WHERE kind='vm' AND status IN ('deleted','failed') AND ref_id=? LIMIT 1",
                    (vmid,)).fetchone()
                has_active = c.execute(
                    "SELECT 1 FROM resources WHERE kind='vm' AND status NOT IN ('deleted','failed') AND ref_id=? LIMIT 1",
                    (vmid,)).fetchone()
            gmap = row["gpu_mapping"] if row and row["gpu_mapping"] else None
            if gmap and not has_active:
                await _release_gpu(gmap, node_id=_row_node_id(row))
            done.append(f"{kind}:{vmid}")
        except HTTPException:
            done.append(f"{kind}:{vmid} (FALLO)")
    return {"borradas": done}

async def _provision_worker_loop():
    import logging
    global _provision_worker_event

    log = logging.getLogger("cloudapi.provision_worker")
    owner = _get_worker_owner()
    lease_s = 120.0
    renew_interval = lease_s / 3

    _provision_worker_event = asyncio.Event()

    log.info(f"provision_worker iniciado (owner={owner})")

    while True:
        try:
            now = time.time()
            with db() as c:
                job = jobqueue.claim(c, owner=owner, now=now, lease_s=lease_s)

            if not job:
                try:
                    await asyncio.wait_for(_provision_worker_event.wait(), timeout=30)
                    _provision_worker_event.clear()
                except asyncio.TimeoutError:
                    pass
                continue

            if job["state"] == "failed":
                await _handle_failed_job(job, log)
                continue

            log.info(f"procesando job {job['id']} (vmid={job['resource_ref']}, attempt={job['attempts']})")

            payload = job["payload"]
            provision_task = asyncio.create_task(
                _provision_vm_from_job(job, payload, owner=owner)
            )

            renew_task = asyncio.create_task(
                _renew_lease_loop(job["id"], owner, lease_s, renew_interval, provision_task)
            )

            try:
                await provision_task

                with db() as c:
                    ok = jobqueue.finish(c, job_id=job["id"], owner=owner, state="done")
                if not ok:
                    log.warning(f"job {job['id']} finish failed (perdimos el lease)")
                else:
                    log.info(f"job {job['id']} completado")

            except asyncio.CancelledError:
                log.warning(f"job {job['id']} provisioning cancelado (lease perdido)")

            except Exception as e:
                log.error(f"job {job['id']} falló: {e}")
                with db() as c:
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
    import logging
    log = logging.getLogger("cloudapi.provision_worker")
    while True:
        await asyncio.sleep(interval)
        now = time.time()
        with db() as c:
            ok = jobqueue.renew(c, job_id=job_id, owner=owner, now=now, lease_s=lease_s)
        if not ok:
            log.warning(f"job {job_id} perdió el lease, cancelando provisioning")
            if provision_task is not None and not provision_task.done():
                provision_task.cancel()
            raise asyncio.CancelledError()

async def _handle_failed_job(job: dict, log):
    vmid = int(job["resource_ref"])
    client_id = job["client_id"]
    node_id = job["node_id"]
    payload = job["payload"]
    mapping_id = payload.get("mapping_id")
    is_gpu = payload.get("is_gpu", False)
    host_id = payload.get("host_id", "")

    log.warning(f"job {job['id']} (vmid={vmid}) excedió MAX_ATTEMPTS, haciendo rollback")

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
                await _release_gpu(mapping_id, node_id=node_id)
            except Exception as e:
                log.error(f"release_gpu {mapping_id} falló: {e}")
        else:
            log.error(f"vm {vmid} sigue viva en PVE: mapping {mapping_id} NO liberado "
                      f"(evita doble asignación de GPU)")

    if host_id and gone:
        try:
            sshgw_down(vmid, host_id)
        except Exception as e:
            log.error(f"sshgw_down {vmid} falló: {e}")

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
    ep_id = payload.get("ai_endpoint_id") or ""
    if ep_id:
        try:
            import ai_endpoints_backend as _aib
            _aib._update_endpoint(ep_id, status="failed",
                                  error=f"provisioning falló (max attempts, job {job['id']})")
        except Exception as e:
            log.error(f"F-050: no se pudo marcar endpoint {ep_id} failed: {e}")

async def _reconcile_stuck_ai_endpoints(log):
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
        if not vmid or (now - upd) < 360:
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

    existing = await drv.exists_map(strict=True)
    if str(vmid) in existing:
        import logging
        log = logging.getLogger("cloudapi.provision")
        log.warning(f"reintento: vmid {vmid} ya existe en backend, destruyendo")
        await drv.ensure_gone(vmid, existing[str(vmid)])

    class BodyProxy:
        cpu = payload["cpu"]
        ram_gb = payload["ram_gb"]
        disk_gb = payload["disk_gb"]
        image = payload.get("image", "local:vztmpl/debian.tar.xz")
        gpu_model = payload.get("gpu_model", "")
        ssh_keys = payload.get("ssh_keys") or ""

    def can_commit(conn=None) -> bool:
        if owner is None:
            return True
        if conn is not None:
            return jobqueue.fence(conn, job_id=job_id, owner=owner)
        with db() as c:
            return jobqueue.fence(c, job_id=job_id, owner=owner)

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

        try:
            drv = _driver_for_node(node_id)
            await drv.ensure_gone(vmid)
        except (drivers.DriverError, Exception) as e:
            log.error(f"ensure_gone vmid={vmid} falló (backend caído?), saltando: {e}")
            continue

        if gpu_mapping:
            try:
                await _release_gpu(gpu_mapping, node_id=node_id)
            except Exception as e:
                log.error(f"release_gpu {gpu_mapping} falló: {e}")

        if host_id:
            try:
                sshgw_down(vmid, host_id)
            except Exception as e:
                log.error(f"sshgw_down vmid={vmid} falló: {e}")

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
                continue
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
    async def _bg():
        import logging
        log = logging.getLogger("cloudapi.startup")
        try:
            r = await reconcile_deleted_vms()
            if r["borradas"]:
                print(f"[startup] reconciliación: destruidas {r['borradas']}")
        except Exception as e:
            print(f"[startup] reconciliación falló: {e}")
        try:
            await _reconcile_orphan_provisioning(log)
        except Exception as e:
            log.error(f"reconcile orphan provisioning falló: {e}")
    asyncio.get_event_loop().create_task(_bg())
    asyncio.get_event_loop().create_task(_provision_worker_loop())

@app.post("/admin/vms/reconcile", dependencies=[Depends(admin_auth)])
async def admin_reconcile_vms():
    """Destruye en PVE las VMs del servicio que están 'deleted' en el ledger
    pero siguen existiendo en PVE. Devuelve qué se borró."""
    return await reconcile_deleted_vms()

async def _pve_vm_exists(vmid: int, node_id: str = "pve-1") -> bool:
    drv = _driver_for_node(node_id)
    return str(vmid) in await drv.exists_map()

async def _pve_detect_kind(vmid: int, fallback: str, node_id: str = "pve-1") -> str:
    drv = _driver_for_node(node_id)
    return await drv.detect_kind(vmid, fallback)

async def _pve_ensure_gone(kind: str, vmid: int, node_id: str = "pve-1") -> None:
    drv = _driver_for_node(node_id)
    try:
        await drv.ensure_gone(vmid, kind)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)

async def _next_vmid(kind: str = "lxc", node_id: str = "pve-1") -> int:
    terminal_states = ','.join(f"'{s}'" for s in sorted(lifecycle.TERMINAL))
    with db() as c:
        used_set = {r["ref_id"] for r in c.execute(
            f"SELECT ref_id FROM resources WHERE kind='vm' AND status NOT IN ({terminal_states})")}

    drv = _driver_for_node(node_id)

    if getattr(drv, "kind", "") == "federated":
        for i in range(6100, 6300):
            if str(i) not in used_set:
                return i
        raise HTTPException(429, "no hay vmid libre en el rango (backlog de provisioning)",
                            headers={"Retry-After": "30"})

    try:
        backend_exists = await drv.exists_map(strict=True)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, f"no se puede consultar el backend {node_id}: {e.detail}")

    all_used = used_set | set(backend_exists.keys())

    try:
        return await drv.next_free_id(kind=kind, base=6100, limit=200, used=all_used)
    except drivers.DriverError as e:
        hdrs = {"Retry-After": "30"} if e.status_code == 429 else None
        raise HTTPException(e.status_code, e.detail, headers=hdrs)


def _inject_ssh_keys_into_shell_user_data(user_data: str, keys: list[str]) -> str:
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
                    await asyncio.sleep(14)
                    st2 = await drv.status(vmid, "qemu")
                    if st2.get("status") == "running":
                        return
                    log.warning("start vm %s: 'running' fantasma tras el fallo "
                                "(re-check stopped) — se trata como real", vmid)
            except drivers.DriverError:
                pass
            if attempt == 1:
                await asyncio.sleep(15)
    log.error("start vm %s falló tras 2 intentos: %s", vmid, last_err[:300])
    raise HTTPException(502, _public_ai_error(
        RuntimeError(last_err), subject="la VM"))

async def _create_qemu_gpu_vm(vmid: int, client: dict, body: VMCreate,
                              name: str, ip: str, mapping_id: str, node_id: str = "pve-1",
                              user_data: str = "", template_vid: int = 0) -> str:
    drv = _driver_for_node(node_id)

    src_vmid = int(template_vid or 0) or GPU_TEMPLATE_VID
    try:
        clone = await drv.clone_qemu(src_vmid, vmid, name,
                                     linked=bool(int(template_vid or 0)))
        if isinstance(clone, dict) and clone.get("data"):
            await drv.wait_task(clone["data"])
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)

    try:
        st = await drv.status(vmid, "qemu")
        if st.get("status") == "running":
            await drv.stop(vmid, "qemu")
    except drivers.DriverError:
        pass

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

    try:
        _cfg0 = await drv.get_config(vmid, "qemu")
        _sc = _cfg0.get("scsi0") or ""
        if _sc and "cache=" not in _sc:
            await drv.configure_qemu(vmid, {"scsi0": _sc + ",cache=writeback"})
    except drivers.DriverError:
        pass

    ipcfg = f"ip={ip.split('/')[0]}/24,gw={CLOUD_GW}"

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
    _add_service_key(keys)
    if keys:
        net_data["sshkeys"] = urllib.parse.quote("\n".join(keys), safe="")
    try:
        await drv.configure_qemu(vmid, net_data)
        await drv.wait_config(vmid, {"net0": f"bridge={BRIDGE}", "ipconfig0": ipcfg})
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)

    gpu_data = {
        "cores": str(body.cpu), "memory": str(body.ram_gb * 1024), "cpu": "host",
    }
    wait_cfg = {"cores": str(body.cpu), "memory": str(body.ram_gb * 1024)}
    _gpu_maps = _parse_gpu_mappings(mapping_id)
    for _i, _mid in enumerate(_gpu_maps):
        gpu_data[f"hostpci{_i}"] = f"mapping={_mid},rombar=0"
        wait_cfg[f"hostpci{_i}"] = f"mapping={_mid}"
    try:
        await drv.configure_qemu(vmid, gpu_data)
        await drv.wait_config(vmid, wait_cfg)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)

    ud = user_data or _gpu_cloudinit_user_data()
    ud = _inject_ssh_keys_into_shell_user_data(ud, keys)
    try:
        volid = await write_cloudinit_snippet(vmid, ud)
        await drv.configure_qemu(vmid, {"cicustom": f"user={volid}"})
        await drv.wait_config(vmid, {"cicustom": f"user={volid}"})
    except (drivers.DriverError, HTTPException) as e:
        if user_data:
            raise HTTPException(502, f"user-data cloud-init no aplicado en VM {vmid}: {e}")
        log.warning(f"user-data GPU default no aplicado en VM {vmid} (best-effort): {e}")

    await _start_qemu_vm_fail_fast(drv, vmid)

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
    _check_token_scope(client, "vm")
    if body.cpu < 1 or body.ram_gb < 1 or body.disk_gb < 1:
        raise HTTPException(400, "cpu, ram_gb y disk_gb deben ser enteros positivos")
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
    extra_ssh = _normalize_ssh_keys(getattr(body, "ssh_keys", None))
    if extra_ssh and not _valid_ssh_keys(extra_ssh):
        raise HTTPException(422, _SSH_KEY_ERR)
    is_gpu = bool(body.gpu)
    is_managed_ai = _managed_by_from_context().startswith("ai:")
    is_managed_hpc = _managed_by_from_context().startswith("hpc:")
    is_qemu_vm = is_gpu or is_managed_ai or is_managed_hpc
    if is_qemu_vm and body.disk_gb < 8:
        raise HTTPException(400, "las VMs QEMU (GPU, AI o HPC) arrancan desde un template de 8GB "
                                 "y no se puede achicar el disco: elegí 8GB o más")
    if is_gpu:
        if body.gpu_model:
            models, known = set(), False
            try:
                inv = await gpu_inventory()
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
        ukey = (client.get("ssh_key") or "").strip()
        if ukey and not _valid_ssh_keys(ukey):
            raise HTTPException(422, "tu clave SSH configurada es inválida y las VMs con "
                                     "GPU la rechazan: corrígela en Configuración → Mis "
                                     "claves SSH antes de crear")
    est = vm_hourly_cost(body.cpu, body.ram_gb * 1024, body.disk_gb,
                         gpu=body.gpu, gpu_model=body.gpu_model or "")
    if not _dup_recent and _user_credits(client["id"]) < est:
        raise HTTPException(402, f"créditos insuficientes para crear una VM que cuesta "
                                  f"~{est:.2f} cr/h (saldo {_user_credits(client['id']):.2f}). Pedí un top-up al admin.")
    node = await _pick_node(body.cpu, body.ram_gb * 1024, body.disk_gb,
                            need_gpu=is_gpu, gpu_model=body.gpu_model or "",
                            interruptible=body.interruptible,
                            min_compute_cap=str(getattr(body, "min_compute_cap", "") or ""),
                            client_id=client["id"])
    vmid = host_id = name = ip = None
    dup_row = None

    mapping_id = None
    gpu_model = None
    if is_gpu:
        if body.gpu > MAX_MANUAL_VM_GPUS:
            raise HTTPException(400, f"gpu={body.gpu} excede el máximo por VM "
                                     f"({MAX_MANUAL_VM_GPUS})")
        try:
            claimed = await _claim_free_gpus(body.gpu, body.gpu_model or "", node_id=node["id"])
            mapping_id = _store_gpu_mappings([r["mapping_id"] for r in claimed])
            gpu_model = claimed[0]["gpu"].get("model") or body.gpu_model or None
        except HTTPException:
            raise

    for _attempt in range(6):
        vmid = await _next_vmid(kind="qemu" if is_qemu_vm else "lxc", node_id=node["id"])
        name = _sanitename(body.name, f"vm-{client['id']}-{vmid}")
        ip = f"{VM_NET_PREFIX}.{vmid - VM_ID_BASE + 2}/24"
        host_id = _gen_host_id(client["id"])
        inserted = False
        quota_error = None
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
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
            usage_row = c.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(cpu),0) cpu, COALESCE(SUM(ram_mb),0) ram, COALESCE(SUM(disk_gb),0) disk "
                "FROM resources WHERE client_id=? AND kind='vm' AND status IN ('running','provisioning')",
                (client["id"],)).fetchone()
            vm_count = usage_row["n"]
            vm_cpu = usage_row["cpu"]
            vm_ram = usage_row["ram"]
            vm_disk = usage_row["disk"]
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
                live_states = ','.join(f"'{s}'" for s in sorted(lifecycle.LIVE_FOR_QUOTA | lifecycle.BILLABLE))
                credit_row = c.execute("SELECT credits FROM users WHERE username=?", (client["id"],)).fetchone()
                user_credits = credit_row["credits"] if credit_row else 0.0
                live_vms = c.execute(f"""SELECT cpu, ram_mb, disk_gb, gpu_mapping, gpu_model
                    FROM resources WHERE client_id=? AND kind='vm' AND status IN ({live_states})""",
                    (client["id"],)).fetchall()
                existing_cost = sum(
                    vm_hourly_cost(v["cpu"], v["ram_mb"], v["disk_gb"],
                                   len(_parse_gpu_mappings(v["gpu_mapping"])),
                                   v["gpu_model"] if v["gpu_model"] else "")
                    for v in live_vms
                )
                new_vm_cost = vm_hourly_cost(body.cpu, body.ram_gb*1024, body.disk_gb,
                                             body.gpu, body.gpu_model or "")
                total_cost = existing_cost + new_vm_cost
                if user_credits < total_cost:
                    quota_error = f"créditos insuficientes ({user_credits:.2f} < {total_cost:.2f} cr/h necesarios para todas tus VMs)"
                    c.execute("ROLLBACK")
                else:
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
                        c.execute("DELETE FROM credit_billing WHERE ref_key=?", (f"vm:{vmid}",))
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
            if mapping_id:
                await _release_gpu(mapping_id, node_id=node["id"])
            is_credit_error = "créditos" in quota_error
            raise HTTPException(402 if is_credit_error else 403, quota_error)
        if inserted:
            break
        if mapping_id:
            await _release_gpu(mapping_id, node_id=node["id"])
            mapping_id = None
            gpu_model = None
        await asyncio.sleep(0.5)
    else:
        raise HTTPException(409, "no se pudo reservar un vmid libre (concurrencia alta)",
                            headers={"Retry-After": "15"})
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
    import logging
    log = logging.getLogger("cloudapi.provision")
    with db() as c:
        row = c.execute("SELECT ssh_key FROM users WHERE username=?", (client_id,)).fetchone()
    client = {"id": client_id, "ssh_key": row[0] if row else None}
    if str(managed_by or "").startswith("hpc:"):
        try:
            import hpc_backend as _hpcb
            _hpcb.note_vm_ip(vmid, ip)
        except Exception:
            log.exception("hpc: no se pudo registrar IP de VM %s", vmid)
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
            # GPU/AI/HPC van por la ruta QEMU (cloud-init+discos), no LXC.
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

            if getattr(drv, "kind", "") == "federated":
                keys = [k for k in (client.get("ssh_key") or "").splitlines() if k.strip()]
                delegation_id = f"del_{secrets.token_hex(12)}"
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
                    remote_status = result.get("status", "provisioning")
                    ssh_reach = result.get("ssh_reach", {})

                    if remote_status == "running":
                        observed = "running"
                        with db() as c:
                            c.execute(
                                """UPDATE fed_delegations SET status='running', ssh_reach_json=?,
                                   updated_at=datetime('now') WHERE delegation_id=?""",
                                (json.dumps(ssh_reach), delegation_id)
                            )
                    else:
                        observed = "provisioning"
                        for _ in range(60):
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
                                        _fed_mark_failed(c, delegation_id)
                                    break
                            except drivers.DriverError:
                                pass
                        else:
                            observed = "failed"
                            with db() as c:
                                _fed_mark_failed(c, delegation_id)

                except drivers.DriverError as e:
                    with db() as c:
                        _fed_mark_failed(c, delegation_id)
                    raise HTTPException(e.status_code, e.detail)

            elif getattr(drv, "kind", "") == "agent" or getattr(drv, "kind", "") == "incus":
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
                try:
                    await inject_tmpfs_service(vmid)
                except HTTPException:
                    pass
                try:
                    await sshgw_up(vmid, host_id, extra_keys=client["ssh_key"] or "",
                                   extra_ssh=_normalize_ssh_keys(getattr(body, "ssh_keys", None)))
                    cf_set_ssh_host(host_id, sshgw_port(vmid))
                    ssh_url = f"ssh {host_id}@{SSH_DOMAIN}"
                except HTTPException:
                    pass
        if ai_stop_requested:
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
                raise HTTPException(500, f"VM {vmid} no llegó a running (observado: {observed!r})")
            final_status = "running"
    except (HTTPException, httpx.HTTPError, drivers.DriverError, Exception) as e:
        detail = getattr(e, "detail", None) or f"{type(e).__name__}: {e}"
        log.error(f"provision vm {vmid} falló: {detail}")
        try:
            drv = _driver_for_node(node["id"])
            await drv.ensure_gone(vmid, "qemu" if (is_gpu or ai_endpoint_id) else "lxc")
        except (drivers.DriverError, Exception) as e:
            log.warning(f"rollback ensure_gone vm {vmid} incompleto: {e}")
        if is_gpu and mapping_id:
            await _release_gpu(mapping_id, node_id=node["id"])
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

    if can_commit is not None and not can_commit():
        log.warning(f"H1 fence: no se escribe estado final de VM {vmid} (perdimos el lease)")
        return {"vmid": vmid, "status": "aborted", "ssh_url": None}

    with db() as c:
        cur = c.execute("SELECT rowid AS rid, status FROM resources WHERE client_id=? AND kind='vm' AND ref_id=?"
                        " ORDER BY rowid DESC LIMIT 1",
                        (client_id, str(vmid))).fetchone()
    rid = cur["rid"] if cur else -1
    cur_status = cur["status"] if cur else None

    gone_ok = True
    if cur_status in ("deleting", "deleted"):
        try:
            await _pve_ensure_gone("qemu" if (is_gpu or ai_endpoint_id) else "lxc", vmid, node_id=node["id"])
        except Exception as e:
            gone_ok = False
            log.error(f"cleanup {cur_status} vm {vmid} en backend falló: {getattr(e, 'detail', e)}")
        if is_gpu and mapping_id:
            try:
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
            c.execute("BEGIN IMMEDIATE") if not c.in_transaction else None
            if not can_commit(c):
                log.warning(f"H1 fence (en transaccion): VM {vmid} no se escribe, lease perdido")
                return {"vmid": vmid, "status": "aborted", "ssh_url": None}
        if cur_status == "deleting":
            if gone_ok:
                lifecycle.transition(c, client_id=client_id, kind="vm", ref_id=str(vmid),
                                     event="delete_complete", expected="deleting", rowid=rid,
                                     extra_set={"gpu_mapping": None})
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
            if client_id.startswith("fed:"):
                tgt = _ssh_target_for_vm(vmid)
                ssh_reach = {"host": tgt["host"], "port": tgt["port"]} if tgt else {}
                c.execute(
                    """UPDATE fed_delegations SET status='running', ssh_reach_json=?,
                       updated_at=datetime('now') WHERE local_vmid=?""",
                    (json.dumps(ssh_reach), str(vmid))
                )
        else:
            lifecycle.transition(c, client_id=client_id, kind="vm", ref_id=str(vmid),
                                 event="provision_fail", expected="provisioning", rowid=rid,
                                 extra_set={"gpu_mapping": None})
            if client_id.startswith("fed:"):
                c.execute(
                    "UPDATE fed_delegations SET status='failed', updated_at=datetime('now') WHERE local_vmid=?",
                    (str(vmid),)
                )
    asyncio.create_task(_resource_event_broadcast("vm", str(vmid), final_status, client_id))
    return {"vmid": vmid, "status": final_status, "ssh_url": ssh_url if ok else None}

def _ai_managed_vm_row(vmid: int, client_id):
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
    _check_token_scope(client, "read")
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
        r = c.execute("SELECT rowid AS rid, * FROM resources WHERE client_id=? AND kind='vm' AND ref_id=? AND status IN ('provisioning','running','stopped','paused','deleting','failed') ORDER BY (status='failed') ASC, rowid DESC LIMIT 1",
                      (client["id"], str(vmid))).fetchone()
    if not r:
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
    if r["status"] == "provisioning":
        with db() as c:
            lifecycle.transition(c, client_id=client["id"], kind="vm", ref_id=str(vmid),
                                 event="delete_request", expected="provisioning")
        return {"vmid": vmid, "status": "deleting"}

    if r["status"] == "deleting":
        return {"vmid": vmid, "status": "deleting", "already_deleting": True}

    node_id = _row_node_id(r)
    drv = _driver_for_node(node_id)
    try:
        await drv.ensure_gone(vmid, api)
    except drivers.DriverError as e:
        raise HTTPException(e.status_code, e.detail)

    if is_qemu:
        await _release_gpu(gmap, node_id=node_id)
    try:
        sshgw_down(vmid, host_id)
        if host_id:
            cf_del_ssh_host(host_id)
    except Exception:
        pass
    with db() as c:
        drid = r["rid"]
        if r["status"] == "deleting":
            lifecycle.transition(c, client_id=client["id"], kind="vm", ref_id=str(vmid),
                                 event="delete_complete", expected="deleting", rowid=drid)
        else:
            lifecycle.transition(c, client_id=client["id"], kind="vm", ref_id=str(vmid),
                                 event="force_delete", rowid=drid)
        stale = [x["rid"] for x in c.execute(
            "SELECT rowid AS rid FROM resources WHERE client_id=? AND kind='vm' AND ref_id=? AND status='failed' AND rowid!=?",
            (client["id"], str(vmid), drid)).fetchall()]
        for srid in stale:
            lifecycle.transition(c, client_id=client["id"], kind="vm", ref_id=str(vmid),
                                 event="force_delete", rowid=srid)
        c.execute("DELETE FROM credit_billing WHERE ref_key=?", (f"vm:{vmid}",))
    return {"vmid": vmid, "status": "deleted"}

@app.post("/service")
async def create_service(body: ServiceCreate, client: dict = Depends(current_client)):
    """A-21: INSERT en ledger ANTES del submit a Nomad.

    Si el INSERT falla (duplicado), da 409. Si el submit a Nomad falla,
    marcamos el servicio como 'deleted' con status_reason.
    """
    _check_token_scope(client, "service")
    max_rep = client.get("token_max_replicas")
    if max_rep is not None and body.replicas > max_rep:
        raise HTTPException(403, {
            "code": "replicas_limit",
            "detail": f"token permite máximo {max_rep} réplicas, pediste {body.replicas}",
            "next": {"action": "create_new_token", "max_replicas": max_rep}
        })
    # NUBECITA-VPC: stateful => 1 réplica y fuera del autoscaling
    if body.stateful:
        body.replicas = 1
        body.min_replicas = 1
        body.max_replicas = 1
    if body.volumes:
        for _h, _d in body.volumes.items():
            if not str(_h).startswith("/") or not str(_d).startswith("/"):
                raise HTTPException(422, "volumes: host-path y container-path deben ser rutas absolutas")
    total_cpu = body.cpu * body.replicas
    total_ram = body.ram_mb * body.replicas
    _check_container_quota(client, total_cpu, total_ram)
    name = _sanitename(f"{client['id']}-{body.name}", f"{client['id']}-svc")
    # NUBECITA-VPC: si pide VPC, asigna IP estable del tenant (404 si no existe).
    # Sin pedir: auto-join best-effort a su VPC 'default' (como una VM que nace en una red).
    vpc_ip = _vpc_bind_service(client, body.vpc, name) if body.vpc else _vpc_bind_default_vpc(client, name)

    try:
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb, status, "
                      "min_replicas, max_replicas, scale_cpu_threshold, scale_cooldown_seconds, vpc_ip) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (client["id"], "container", name, name, total_cpu, total_ram, "running",
                       body.min_replicas, body.max_replicas, body.scale_cpu_threshold,
                       body.scale_cooldown_seconds, vpc_ip))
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
                volumes=body.volumes,
            )
            ports = res.get("ports", [])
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
        job_spec = {
            "Job": {
                "Datacenters": ["dc1"],
                "ID": name,
                "Type": "service",
                # NUBECITA-VPC: volúmenes host->container a nivel de job +
                # volume_mount por task. OJO: el spike NUBECITA-VPC midió el
                # soporte real del driver docker en Nomad 2.0.7; ver informe.
                **({"Volumes": [
                    {"Type": "host", "ReadOnly": False,
                     "Name": f"vol{i}", "Source": _h, "Destination": _d}
                    for i, (_h, _d) in enumerate(body.volumes.items())]
                   } if body.volumes else {}),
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
                        **({"VolumeMounts": [
                            {"Volume": f"vol{i}", "Destination": _d, "ReadOnly": False}
                            for i, (_h, _d) in enumerate(body.volumes.items())]
                           } if body.volumes else {}),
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
    _check_token_scope(client, "read")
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
            await _nomad_ensure_gone(job_id)
        except HTTPException as e:
            if e.status_code == 502:
                raise HTTPException(502, f"no se pudo purgar el job {job_id} de Nomad")
    with db() as c:
        lifecycle.container_set(c, client_id=client["id"], ref_id=job_id, status="deleted")
    # liberar el lease VPC para que la IP vuelva al pool del tenant (best-effort).
    # Va en su propia transacción: release_ip maneja BEGIN IMMEDIATE propio y
    # compartir la transacción con container_set provoca "cannot start a
    # transaction within a transaction" (y el rollback descartaba el UPDATE).
    if r["vpc_ip"]:
        try:
            with db() as c2:
                vpc_backend.release_ip(c2, r["vpc_ip"])
        except Exception as e:
            log.warning(f"No se pudo liberar la VPC IP {r['vpc_ip']} al borrar {job_id}: {e}")
    try:
        await proxy.remove_service_from_proxy(job_id)
    except Exception as e:
        log.warning(f"No se pudo eliminar {job_id} del proxy: {e}")
    
    return {"job_id": job_id, "status": "deleted"}

async def _svc_row(client_id: str, job_id: str):
    with db() as c:
        r = c.execute("SELECT * FROM resources WHERE client_id=? AND kind='container' AND ref_id=? AND status!='deleted' LIMIT 1",
                      (client_id, job_id)).fetchone()
    if not r:
        raise HTTPException(404, "service no pertenece a este cliente")
    return r

async def _nomad_job_status(job_id: str) -> int | None:
    try:
        data = await nomad_get(f"/job/{job_id}")
    except HTTPException as e:
        if "404" in str(e.detail):
            return None
        raise
    st = data.get("Status") if isinstance(data, dict) else None
    if isinstance(st, str):
        return {"pending": 1, "running": 2, "dead": 3, "queued": 1, "failed": 3}.get(st.lower(), 0)
    return st

def _nomad_spec_of(data) -> dict:
    if isinstance(data, dict) and isinstance(data.get("Job"), dict):
        return data["Job"]
    return data if isinstance(data, dict) else {}

async def _nomad_set_stop(job_id: str, stop: bool):
    j = dict(_nomad_spec_of(await nomad_get(f"/job/{job_id}")))
    j.pop("Status", None)
    j["Stop"] = stop
    async with httpx.AsyncClient(verify=False, timeout=60) as c:
        r = await c.put(f"{NOMAD_HOST}/v1/job/{job_id}", headers=nomad_headers(), json={"Job": j})
    if r.status_code >= 400:
        raise HTTPException(502, f"Nomad error {r.status_code}: {r.text[:200]}")

async def _nomad_set_count(job_id: str, count: int) -> dict:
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
    return _nomad_resp(r)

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
        tail = txt[-50000:]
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
        with db() as c:
            lifecycle.container_set(c, client_id=client["id"], ref_id=job_id, status="stopped")
        return {"job_id": job_id, "status": "stopped"}
    if cur == 1:
        if row["status"] != "stopped":
            with db() as c:
                lifecycle.container_set(c, client_id=client["id"], ref_id=job_id, status="stopped")
        return {"job_id": job_id, "status": "stopped"}
    await _nomad_set_stop(job_id, True)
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

async def _resync_service_proxy(job_id: str):
    if CONTAINER_BACKEND == "docker":
        try:
            new_ports = await docker_driver.service_ports(job_id)
            upstreams = [f"http://127.0.0.1:{p}" for p in new_ports]
            await proxy.sync_service_to_proxy(job_id, upstreams, "/")
        except Exception as e:
            log.warning(f"No se pudo actualizar {job_id} en proxy: {e}")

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
        await _resync_service_proxy(job_id)
        return {"job_id": job_id, "replicas": body.replicas, "status": row["status"]}
    cur = await _nomad_job_status(job_id)
    if cur is None:
        raise HTTPException(400, "el job ya no existe en Nomad: recreá el servicio desde la UI")
    spec = await nomad_get(f"/job/{job_id}")
    cur_count = (_nomad_spec_of(spec).get("TaskGroups") or [{}])[0].get("Count", 1)
    if cur_count == body.replicas:
        await _resync_service_proxy(job_id)
        return {"job_id": job_id, "replicas": body.replicas, "status": row["status"]}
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
    await _resync_service_proxy(job_id)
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
    
    try:
        existing = await docker_driver._ps_service(job_id)
    except containers.ContainerError as e:
        raise HTTPException(e.status_code, e.detail)
    
    if not existing:
        raise HTTPException(400, "no hay réplicas running para hacer rolling replace")
    
    if not body.image:
        raise HTTPException(400, "image es requerido para rolling replace")
    
    cur_count = len(existing)
    per_cpu = int(row["cpu"] or 0) // cur_count or 1
    per_ram = int(row["ram_mb"] or 0) // cur_count or 0
    port = int(row.get("port", 8080))
    
    for idx, old_container in enumerate(existing):
        old_name = old_container["Names"]
        log.info(f"Rolling replace {job_id}: reemplazando {old_name}")
        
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
            await asyncio.sleep(10)
        
        try:
            subprocess.run(["docker", "rm", "-f", old_name], check=True, timeout=30)
        except subprocess.CalledProcessError as e:
            log.warning(f"No se pudo borrar contenedor viejo {old_name}: {e}")
        
        final_name = f"nb-{job_id}-{idx}"
        try:
            subprocess.run(["docker", "rename", new_name, final_name], check=True, timeout=10)
        except subprocess.CalledProcessError:
            pass
    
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
        r = _user_row_or_404(c, username)
        if r["role"] != "client":
            raise HTTPException(400, "solo clientes tienen créditos")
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

_BILLING_RE = re.compile(r"^billing\s+(\w+):(\d+)")

def _credit_usage(username: Optional[str], days: int):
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

class TokenCreate(BaseModel):
    label: str = ""
    scopes: Optional[list[str]] = None
    spend_limit: Optional[float] = None
    max_replicas: Optional[int] = None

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
    return [{
        "id": r["token_hash"],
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

class SSHKeysUpdate(BaseModel):
    ssh_key: str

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
        try:
            st = await drv.status(vmid, "qemu")
        except drivers.DriverError:
            st = {}
        if st.get("status") == "running":
            raise HTTPException(409, "pará la VM para actualizar las claves SSH (QEMU)")
        keys = [l for l in (r2["ssh_key"] or "").splitlines() if l.strip()]
        _add_service_key(keys)
        data = {}
        if keys:
            data["sshkeys"] = urllib.parse.quote("\n".join(keys), safe="")
        if data:
            try:
                await drv.configure_qemu(vmid, data)
            except drivers.DriverError as e:
                raise HTTPException(e.status_code, e.detail)
    else:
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

class PrivateKeyUpdate(BaseModel):
    private_key: str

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
    return f"{VM_NET_PREFIX}.{vmid - VM_ID_BASE + 2}"

def _ssh_target_for_vm(vmid: int) -> dict | None:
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
        with db() as c:
            deleg = c.execute(
                "SELECT ssh_reach_json FROM fed_delegations WHERE local_vmid=?",
                (str(vmid),)
            ).fetchone()
        if not deleg or not deleg["ssh_reach_json"]:
            return None
        ssh_reach = json.loads(deleg["ssh_reach_json"] or "{}")
        return _valid_ssh_reach_entry(ssh_reach)
    elif node_kind == "agent":
        if tunnel_manager.has_node(node_id):
            remote_port = sshgw_port(vmid)
            local_port = tunnel_manager.ensure_forward_sync(node_id, remote_port)
            if local_port:
                return {"host": "127.0.0.1", "port": local_port}
        with db() as c:
            inv = c.execute("SELECT ssh_reach_json FROM agent_inventory WHERE node_id=?",
                           (node_id,)).fetchone()
        if not inv or not inv["ssh_reach_json"]:
            return None
        ssh_reach = json.loads(inv["ssh_reach_json"] or "{}")
        vm_reach = ssh_reach.get(str(vmid)) or ssh_reach.get("default") or ssh_reach
        return _valid_ssh_reach_entry(vm_reach)
    else:
        ip = vmIp_of(vmid)
        return {"host": ip, "port": 22}

async def _ssh_target_for_vm_async(vmid: int) -> dict | None:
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

TICKET_STATUSES = ("open", "in_progress", "resolved", "closed")
MAX_USER_TOKENS = 20
TICKET_CATEGORIES = ("bug", "cuenta", "recursos", "facturacion", "otro")

def _migrate_tickets():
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

def _load_ticket(c, ticket_id: int, owner: str | None = None) -> dict:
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

def _ticket_or_404(c, tid: int):
    t = _load_ticket(c, tid)
    if not t:
        raise HTTPException(404, "ticket no encontrado")
    return t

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
        t = _ticket_or_404(c, tid)
    return t

@app.put("/admin/tickets/{tid}", dependencies=[Depends(admin_auth)])
@app.patch("/admin/tickets/{tid}", dependencies=[Depends(admin_auth)])
def admin_update_ticket(tid: int, body: TicketUpdate):
    if body.status is not None and body.status not in TICKET_STATUSES:
        raise HTTPException(400, f"status inválido (esperado: {', '.join(TICKET_STATUSES)})")
    with db() as c:
        t = _ticket_or_404(c, tid)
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
        t = _ticket_or_404(c, tid)
        c.execute("INSERT INTO ticket_replies (ticket_id, username, body) VALUES (?,?,?)",
                  (tid, "admin", text))
        c.execute("UPDATE tickets SET updated_at=datetime('now') WHERE id=?", (tid,))
        t = _load_ticket(c, tid)
    return t

@app.delete("/admin/tickets/{tid}", dependencies=[Depends(admin_auth)])
def admin_delete_ticket(tid: int):
    with db() as c:
        t = _ticket_or_404(c, tid)
        c.execute("DELETE FROM ticket_replies WHERE ticket_id=?", (tid,))
        c.execute("DELETE FROM tickets WHERE id=?", (tid,))
    return {"ok": True, "deleted": tid}

def _fed_has_peers() -> bool:
    with db() as c:
        row = c.execute("SELECT 1 FROM fed_peers LIMIT 1").fetchone()
    return row is not None

async def _fed_gate(request: Request) -> dict:
    if not _fed_has_peers():
        raise HTTPException(404, "federación no habilitada")
    auth = _fed_auth(request)
    await _fed_verify_signature(request, auth["peer_row"])
    return auth

def _fed_delegation_row(delegation_id: str, peer_id: str):
    with db() as c:
        row = c.execute(
            "SELECT * FROM fed_delegations WHERE delegation_id=? AND peer_id=?",
            (delegation_id, peer_id)
        ).fetchone()
    if not row:
        raise HTTPException(404, "delegación no encontrada")
    return row

def _fed_mark_deleted(c, delegation_id: str):
    c.execute(
        "UPDATE fed_delegations SET status='deleted', updated_at=datetime('now') WHERE delegation_id=?",
        (delegation_id,)
    )

def _fed_mark_failed(c, delegation_id: str):
    c.execute(
        "UPDATE fed_delegations SET status='failed' WHERE delegation_id=?",
        (delegation_id,)
    )

def _fed_peer_row(c, peer_id: str):
    row = c.execute("SELECT * FROM fed_peers WHERE peer_id=?", (peer_id,)).fetchone()
    if not row:
        raise HTTPException(404, "peer no existe")
    return row

def _fed_auth(request: Request) -> dict:
    instance = request.headers.get("X-Fed-Instance", "")
    date_str = request.headers.get("X-Fed-Date", "")
    nonce = request.headers.get("X-Fed-Nonce", "")
    signature = request.headers.get("X-Fed-Signature", "")

    if not all([instance, date_str, nonce, signature]):
        raise HTTPException(401, "faltan headers de federación")

    try:
        req_time = int(date_str)
        skew = abs(time.time() - req_time)
        if skew > federation.FED_MAX_SKEW_SECONDS:
            raise HTTPException(401, f"skew de fecha excedido ({int(skew)}s > {federation.FED_MAX_SKEW_SECONDS}s)")
    except ValueError:
        raise HTTPException(401, "X-Fed-Date inválido")

    with db() as c:
        peer = c.execute(
            "SELECT * FROM fed_peers WHERE peer_id=?",
            (instance,)
        ).fetchone()

    if not peer:
        raise HTTPException(401, f"peer desconocido: {instance}")
    if not peer["enabled"]:
        raise HTTPException(403, f"peer {instance} está deshabilitado")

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
        c.execute("DELETE FROM fed_nonces WHERE used_at < datetime('now', '-10 minutes')")

    return {"peer_id": instance, "peer_row": dict(peer)}

async def _fed_verify_signature(request: Request, peer_row: dict) -> None:
    instance = request.headers.get("X-Fed-Instance", "")
    date_str = request.headers.get("X-Fed-Date", "")
    nonce = request.headers.get("X-Fed-Nonce", "")
    signature = request.headers.get("X-Fed-Signature", "")

    body = await request.body()
    body_hash = hashlib.sha256(body).hexdigest()

    msg = f"{request.method}\n{request.url.path}\n{date_str}\n{nonce}\n{body_hash}".encode()

    public_key = peer_row.get("public_key", "")
    if not public_key:
        raise HTTPException(401, f"peer {instance} no tiene clave pública")

    if not federation.verify_signature(public_key, msg, signature):
        raise HTTPException(401, "firma inválida")

def _fed_signed_response(data: dict, request: Request = None):
    from fastapi.responses import Response, Response
    body = json.dumps(data).encode()
    method = request.method if request else ""
    path = str(request.url.path) if request else ""
    request_nonce = request.headers.get("X-Fed-Nonce", "") if request else ""
    headers = federation.sign_response(body, method, path, request_nonce)
    return Response(content=body, media_type="application/json", headers=headers)

@app.get("/fed/v1/identity")
def fed_identity():
    """Devuelve la identidad de esta instancia (público, sin auth)."""
    return {
        "instance_id": federation.get_instance_id(),
        "public_key": federation.get_instance_public_key(),
    }

class FedPeerCreate(BaseModel):
    peer_id: str
    endpoint: str
    public_key: str
    role: str = "both"
    share_enabled: bool = False
    max_cpu: Optional[int] = None
    max_ram_mb: Optional[int] = None
    window: str = ""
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
    try:
        federation.validate_endpoint(body.endpoint)
    except ValueError as e:
        raise HTTPException(400, str(e))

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

            if body.role in ("provider", "both"):
                node_id = f"federated-{body.peer_id}"
                labels = {"class": "shared", "origin": "federated"}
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
        row = _fed_peer_row(c, peer_id)
    return dict(row)

@app.patch("/admin/federation/peers/{peer_id}", dependencies=[Depends(admin_auth)])
def admin_update_fed_peer(peer_id: str, body: FedPeerUpdate):
    """Actualiza un peer de federación."""
    with db() as c:
        row = _fed_peer_row(c, peer_id)

    if body.endpoint is not None:
        try:
            federation.validate_endpoint(body.endpoint)
        except ValueError as e:
            raise HTTPException(400, str(e))

    if body.role is not None and body.role not in ("provider", "consumer", "both"):
        raise HTTPException(400, "role debe ser provider, consumer o both")

    sets, vals = [], []
    for f in ("endpoint", "public_key", "role", "window"):
        _set_field_if_present(body, f, sets, vals)
    if body.enabled is not None:
        sets.append("enabled=?"); vals.append(int(body.enabled))
    if body.share_enabled is not None:
        sets.append("share_enabled=?"); vals.append(int(body.share_enabled))
    for f in ("max_cpu", "max_ram_mb", "credit_rate", "max_debt_credits"):
        _set_field_if_present(body, f, sets, vals)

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
        row = _fed_peer_row(c, peer_id)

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
        entries = c.execute(
            """SELECT * FROM fed_ledger WHERE peer_id=? AND consumer_signature IS NOT NULL
               ORDER BY seq""",
            (peer_id,)
        ).fetchall()

    total_credits = sum(e["credits"] for e in entries)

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

_SSH_KEY_PATTERN = re.compile(
    r'^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp256|ecdsa-sha2-nistp384|ecdsa-sha2-nistp521)'
    r'\s+([A-Za-z0-9+/=]+)'
    r'(\s+[^\s]+)?$'
)

def _sanitize_ssh_keys(keys: list) -> list:
    import logging
    log = logging.getLogger("fed_ssh")

    sanitized = []
    for key in keys:
        if not isinstance(key, str):
            log.warning(f"ssh_key inválida (no es string): {type(key)}")
            continue

        if '\n' in key or '\r' in key:
            log.warning(f"ssh_key con salto de línea rechazada: {key[:50]}...")
            continue

        key = key.strip()
        if not key:
            continue

        if not (key.startswith('ssh-ed25519') or key.startswith('ssh-rsa') or key.startswith('ecdsa-sha2-')):
            log.warning(f"ssh_key con opciones/formato inválido rechazada: {key[:50]}...")
            continue

        if not _SSH_KEY_PATTERN.match(key):
            log.warning(f"ssh_key con formato inválido rechazada: {key[:50]}...")
            continue

        sanitized.append(key)

    return sanitized

@app.get("/fed/v1/advertisement")
async def fed_get_advertisement(request: Request):
    """Devuelve el advertisement de esta instancia."""
    auth = await _fed_gate(request)

    with db() as c:
        nodes = c.execute(
            """SELECT SUM(COALESCE(capacity_cpu, 0)) as cpu,
                      SUM(COALESCE(capacity_ram_mb, 0)) as ram_mb
               FROM nodes WHERE status='online' AND kind != 'federated'"""
        ).fetchone()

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
    auth = await _fed_gate(request)
    peer_row = auth["peer_row"]
    peer_id = auth["peer_id"]

    if peer_row["role"] not in ("consumer", "both"):
        raise HTTPException(403, f"peer {peer_id} no es consumer")

    if not peer_row["share_enabled"]:
        raise HTTPException(409, f"sharing no habilitado para peer {peer_id}")

    if peer_row["max_cpu"] and body.cpu > peer_row["max_cpu"]:
        raise HTTPException(409, f"cpu excede límite ({body.cpu} > {peer_row['max_cpu']})")

    if peer_row["max_ram_mb"] and body.ram_mb > peer_row["max_ram_mb"]:
        raise HTTPException(409, f"ram excede límite ({body.ram_mb} > {peer_row['max_ram_mb']})")

    with db() as c:
        existing = c.execute(
            "SELECT * FROM fed_delegations WHERE delegation_id=?",
            (body.delegation_id,)
        ).fetchone()

    if existing:
        return _fed_signed_response({
            "delegation_id": existing["delegation_id"],
            "status": existing["status"],
            "ssh_reach": json.loads(existing["ssh_reach_json"] or "{}"),
        }, request)

    tech_user = f"fed:{peer_id}"

    with db() as c:
        c.execute(
            """INSERT OR IGNORE INTO users
               (username, role, cpu_quota, ram_quota_mb, disk_quota_gb, max_vms, credits)
               VALUES (?, 'client', 1000, 1000000, 100000, 1000, 1e9)""",
            (tech_user,)
        )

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

    name = f"fed-{body.delegation_id[:8]}"
    ip = None

    for _attempt in range(6):
        host_id = _gen_host_id(tech_user)
        vmid = await _next_vmid(kind="lxc", node_id=node["id"])
        ip = f"{VM_NET_PREFIX}.{vmid - VM_ID_BASE + 2}/24"
        try:
            with db() as c:
                c.execute("BEGIN IMMEDIATE")

                balance = federation.get_peer_balance(c, peer_id)
                ledger_debt = balance["total_credits"]

                live_delegs = c.execute(
                    """SELECT SUM(
                         (d.cpu * 0.1 + d.ram_mb / 1024.0 * 0.01 + d.disk_gb * 0.001) * 0.5
                       ) as live_cost
                       FROM fed_delegations d
                       WHERE d.peer_id=? AND d.status IN ('running', 'provisioning', 'paused')""",
                    (peer_id,)
                ).fetchone()
                live_cost = live_delegs["live_cost"] or 0.0

                estimated_cost = vm_hourly_cost(body.cpu, body.ram_mb, body.disk_gb, interruptible=True)
                total_debt = ledger_debt + live_cost + estimated_cost

                if total_debt > peer_row["max_debt_credits"]:
                    c.execute("ROLLBACK")
                    raise HTTPException(402, f"deuda total excede límite ({ledger_debt:.2f} + {live_cost:.2f} + {estimated_cost:.2f} > {peer_row['max_debt_credits']:.2f})")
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

                c.execute(
                    """INSERT INTO fed_delegations
                       (delegation_id, peer_id, user_ref, cpu, ram_mb, disk_gb,
                        status, local_vmid)
                       VALUES (?, ?, ?, ?, ?, ?, 'provisioning', ?)""",
                    (body.delegation_id, peer_id, body.user_ref,
                     body.cpu, body.ram_mb, body.disk_gb, str(vmid))
                )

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
                        "delegation_id": body.delegation_id,
                    }
                )
            break
        except sqlite3.IntegrityError:
            continue
    else:
        raise HTTPException(409, "host_id en colisión (concurrencia alta)")

    _wake_provision_worker()

    return _fed_signed_response({
        "delegation_id": body.delegation_id,
        "status": "provisioning",
        "ssh_reach": {},
    }, request)

@app.get("/fed/v1/delegations/{delegation_id}")
async def fed_get_delegation(delegation_id: str, request: Request):
    """Estado de una delegación (W7.1: respuesta firmada)."""
    auth = await _fed_gate(request)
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

    with db() as c:
        c.execute(
            "UPDATE fed_delegations SET last_seen_at=datetime('now') WHERE delegation_id=?",
            (delegation_id,)
        )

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
    auth = await _fed_gate(request)
    peer_id = auth["peer_id"]

    row = _fed_delegation_row(delegation_id, peer_id)

    vmid = int(row["local_vmid"])
    tech_user = f"fed:{peer_id}"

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
    auth = await _fed_gate(request)
    peer_id = auth["peer_id"]

    row = _fed_delegation_row(delegation_id, peer_id)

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
    auth = await _fed_gate(request)
    peer_id = auth["peer_id"]

    row = _fed_delegation_row(delegation_id, peer_id)

    vmid = int(row["local_vmid"])
    tech_user = f"fed:{peer_id}"

    try:
        await admin_force_delete_resource("vm", str(vmid))
    except Exception:
        pass

    with db() as c:
        _fed_mark_deleted(c, delegation_id)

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
    auth = await _fed_gate(request)
    peer_id = auth["peer_id"]
    peer_row = auth["peer_row"]

    if peer_row["role"] not in ("provider", "both"):
        raise HTTPException(403, f"peer {peer_id} no es provider")

    with db() as c:
        deleg = c.execute(
            "SELECT * FROM fed_delegations WHERE delegation_id=? AND peer_id=?",
            (body.delegation_id, peer_id)
        ).fetchone()

    if not deleg:
        raise HTTPException(404, f"delegación {body.delegation_id} no encontrada")

    if body.cpu != deleg["cpu"] or body.ram_mb != deleg["ram_mb"]:
        raise HTTPException(400, f"cpu/ram no coinciden (delegación: {deleg['cpu']}/{deleg['ram_mb']}, reporte: {body.cpu}/{body.ram_mb})")

    try:
        period_from_ts = lifecycle.parse_utc_datetime(body.period_from.replace("T", " ").split(".")[0])
        period_to_ts = lifecycle.parse_utc_datetime(body.period_to.replace("T", " ").split(".")[0])
    except Exception:
        raise HTTPException(400, "período inválido")

    now = time.time()
    if period_to_ts > now + 60:
        raise HTTPException(400, f"período futuro rechazado (period_to > now + 60s)")

    with db() as c:
        last = federation.get_last_ledger_entry(c, peer_id)

    expected_seq = (last["seq"] + 1) if last else 1
    if body.seq != expected_seq:
        raise HTTPException(409, f"seq incorrecto (esperado {expected_seq}, recibido {body.seq})")

    if last:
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

    with db() as c:
        overlap = c.execute(
            """SELECT seq FROM fed_ledger
               WHERE peer_id=? AND delegation_id=? AND status IN ('confirmed', 'disputed')
               AND NOT (period_to <= ? OR period_from >= ?)""",
            (peer_id, body.delegation_id, body.period_from, body.period_to)
        ).fetchone()
    if overlap:
        raise HTTPException(409, f"período se solapa con asiento seq={overlap['seq']}")

    entry_hash = federation.compute_entry_hash(
        peer_id, body.seq, body.delegation_id,
        body.period_from, body.period_to,
        body.cpu, body.ram_mb, body.credits, body.prev_hash
    )

    if not federation.verify_signature(peer_row["public_key"], entry_hash.encode(), body.signature):
        raise HTTPException(401, "firma del UsageReport inválida")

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

    period_seconds = max(0, period_to_ts - period_from_ts)
    period_hours = period_seconds / 3600
    hourly_cost = vm_hourly_cost(deleg["cpu"], deleg["ram_mb"], deleg["disk_gb"], interruptible=True)
    credit_rate = peer_row.get("credit_rate", 1.0)
    expected_credits = period_hours * hourly_cost * credit_rate

    max_allowed = expected_credits * (1 + FED_USAGE_TOLERANCE)
    if body.credits > max_allowed:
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

FED_USAGE_INTERVAL = int(os.environ.get("FED_USAGE_INTERVAL", "3600"))

FED_DELEGATION_LEASE_SECONDS = int(os.environ.get("FED_DELEGATION_LEASE_SECONDS", "3600"))

async def fed_usage_report_loop():
    import logging
    log = logging.getLogger("fed_usage")

    await asyncio.sleep(5)

    while True:
        try:
            await _fed_usage_report_tick()
        except Exception as e:
            import traceback
            log.error(f"fed_usage_report_loop: {e}\n{traceback.format_exc()}")
        await asyncio.sleep(FED_USAGE_INTERVAL)

async def _fed_usage_report_tick():
    import logging
    log = logging.getLogger("fed_usage")

    await _cleanup_abandoned_delegations(log)

    with db() as c:
        delegs = c.execute("""
            SELECT d.*, p.endpoint, p.public_key
            FROM fed_delegations d
            JOIN fed_peers p ON p.peer_id = d.peer_id
            WHERE d.status IN ('running', 'stopped', 'paused')
              AND p.role IN ('consumer', 'both')
              AND p.enabled = 1
        """).fetchall()

    our_instance_id = federation.get_instance_id()

    for deleg in delegs:
        consumer_peer_id = deleg["peer_id"]
        delegation_id = deleg["delegation_id"]
        local_vmid = deleg["local_vmid"]

        with db() as c:
            res = c.execute(
                "SELECT * FROM resources WHERE kind='vm' AND ref_id=?",
                (local_vmid,)
            ).fetchone()
            if not res or res["status"] in ("deleted", "failed"):
                continue

            last = c.execute(
                """SELECT * FROM fed_ledger WHERE peer_id=? AND delegation_id=?
                   ORDER BY seq DESC LIMIT 1""",
                (our_instance_id, delegation_id)
            ).fetchone()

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

        to_ts = int(time.time())
        period_to = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(to_ts))

        if res["status"] == "paused":
            continue

        try:
            from_ts = lifecycle.parse_utc_datetime(period_from.replace("T", " ").split(".")[0])
        except Exception:
            from_ts = to_ts - FED_USAGE_INTERVAL
        hours = max(0, (to_ts - from_ts) / 3600)

        with db() as c:
            peer = c.execute("SELECT credit_rate FROM fed_peers WHERE peer_id=?", (consumer_peer_id,)).fetchone()
        credit_rate = peer["credit_rate"] if peer else 1.0

        hourly_cost = vm_hourly_cost(deleg["cpu"], deleg["ram_mb"], deleg["disk_gb"], interruptible=True)
        credits = hours * hourly_cost * credit_rate

        if credits < 0.0001:
            continue

        new_seq = last_seq + 1
        entry_hash = federation.compute_entry_hash(
            our_instance_id, new_seq, delegation_id,
            period_from, period_to,
            deleg["cpu"], deleg["ram_mb"], credits, prev_hash
        )

        provider_sig = federation.sign_message(entry_hash.encode())

        try:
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

            resp_sig = r.headers.get("X-Fed-Signature")
            if not resp_sig:
                log.warning(f"fed_usage: respuesta de {consumer_peer_id} sin firma")
                continue

            resp_data = r.json()
            consumer_sig = resp_data.get("consumer_signature")

            if not consumer_sig:
                log.warning(f"fed_usage: respuesta de {consumer_peer_id} sin contra-firma")
                continue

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
    with db() as c:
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
            await admin_force_delete_resource("vm", str(local_vmid))
        except HTTPException:
            pass

        with db() as c:
            _fed_mark_deleted(c, delegation_id)

class FederationRequestCreate(BaseModel):
    email_domain: str
    contact_email: str
    org_name: str
    description: str = ""

class FederationApproval(BaseModel):
    local_port: int = 8000

@app.post("/federate/request")
def create_federation_request(body: FederationRequestCreate):
    """Solicita federación de un dominio. Requiere aprobación manual."""
    domain = body.email_domain.lower().strip()
    if not domain or "." not in domain:
        raise HTTPException(400, "Dominio inválido")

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

    try:
        tunnel_id, tunnel_token = federation_cloudflare.create_federation_tunnel(
            req.org_name,
            body.local_port
        )
    except Exception as e:
        raise HTTPException(500, f"Error creando túnel: {e}")

    backend_url = f"https://{tunnel_id}.cfargotunnel.com"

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

# ============================================================ NUBECITA-VPC
# VPC por tenant: IPAM propio (vpc_backend), peerings explícitos y preview
# del ruleset nftables. Auth = current_client (token de usuario/admin).
def _vpc_db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn

def _is_vpc_admin(client: dict) -> bool:
    return client.get("id") == "admin"

def _resolve_vpc(conn, client: dict, vpc_name: str):
    """Busca la VPC por nombre. Clientes: solo suyas. Admin: cualquier una."""
    row = conn.execute("SELECT * FROM vpcs WHERE name=?", (vpc_name,)).fetchone()
    if not row:
        raise HTTPException(404, f"la VPC '{vpc_name}' no existe")
    if not _is_vpc_admin(client) and row["client_id"] != client["id"]:
        raise HTTPException(403, f"la VPC '{vpc_name}' es de otro cliente")
    return dict(row)

def _vpc_bind_service(client: dict, vpc_name: str, service_name: str) -> str:
    """Asigna una IP estable de la VPC del cliente a un service que se crea.
    Lanza HTTPException si la VPC no existe / no es del cliente / sin IPs."""
    conn = _vpc_db()
    try:
        v = _resolve_vpc(conn, client, vpc_name)
        try:
            lease = vpc_backend.allocate_ip(conn, v["id"], name=service_name,
                                            resource_kind="service",
                                            resource_id=service_name)
        except vpc_backend.VpcError as e:
            raise HTTPException(409, str(e))
        return lease["ip"]
    finally:
        conn.close()


def _vpc_bind_default_vpc(client: dict, service_name: str):
    """NUBECITA-VPC: auto-join best-effort a la VPC 'default' del cliente.
    Devuelve la IP asignada o None (sin VPC default / IPAM lleno): el alta de
    services nunca depende de la VPC (preserva el comportamiento histórico)."""
    try:
        conn = _vpc_db()
    except Exception:
        return None
    try:
        row = conn.execute("SELECT id FROM vpcs WHERE client_id=? AND name='default'",
                           (client.get("id"),)).fetchone()
        if not row:
            return None
        lease = vpc_backend.allocate_ip(conn, row["id"], name=service_name,
                                        resource_kind="service", resource_id=service_name)
        return lease["ip"]
    except Exception:
        return None
    finally:
        conn.close()


class VpcCreate(BaseModel):
    name: str
    cidr: Optional[str] = None      # None => primera libre del pool 10.21.0.0/16

class VpcIpCreate(BaseModel):
    vpc: str
    ip: Optional[str] = None        # None => próxima libre (asignación automática)
    name: Optional[str] = None
    resource_kind: str = "manual"   # vm|service|endpoint|manual
    resource_id: Optional[str] = None

class VpcPeeringCreate(BaseModel):
    vpc: str
    peer_vpc: str
    proto: str = "tcp"              # tcp|udp|icmp|any
    port_from: int = 0
    port_to: int = 65535
    direction: str = "src_to_dst"   # src_to_dst|bidirectional
    ttl_hours: Optional[int] = None

@app.get("/vpc")
def vpc_list(client: dict = Depends(current_client)):
    conn = _vpc_db()
    try:
        rows = vpc_backend.list_vpcs(
            conn, None if _is_vpc_admin(client) else client["id"])
        return {"pool": vpc_backend.VPC_POOL, "vpcs": rows}
    finally:
        conn.close()

@app.post("/vpc")
def vpc_create(body: VpcCreate, client: dict = Depends(current_client)):
    conn = _vpc_db()
    try:
        v = vpc_backend.create_vpc(conn, client["id"], body.name, body.cidr)
        return {"links": {"self": f"/vpc"}, **v}
    except vpc_backend.VpcError as e:
        raise HTTPException(400, str(e))
    finally:
        conn.close()

@app.delete("/vpc/{vpc_name}")
def vpc_delete(vpc_name: str, client: dict = Depends(current_client)):
    conn = _vpc_db()
    try:
        v = _resolve_vpc(conn, client, vpc_name)
        leased = conn.execute(
            "SELECT COUNT(*) FROM vpc_ips WHERE vpc_id=? AND state!='reserved'",
            (v["id"],)).fetchone()[0]
        if leased:
            raise HTTPException(409, f"la VPC todavía tiene {leased} IP(s) asignadas — liberá primero")
        vpc_backend.delete_vpc(conn, v["id"])
        return {"deleted": vpc_name}
    finally:
        conn.close()

@app.get("/vpc/ips")
def vpc_ips_list(vpc: Optional[str] = None, client: dict = Depends(current_client)):
    conn = _vpc_db()
    try:
        if vpc:
            v = _resolve_vpc(conn, client, vpc)
            rows = vpc_backend.list_ips(conn, v["id"])
        elif _is_vpc_admin(client):
            rows = vpc_backend.list_ips(conn)
        else:
            ids = [x["id"] for x in vpc_backend.list_vpcs(conn, client["id"])]
            rows = [r for i in ids for r in vpc_backend.list_ips(conn, i)]
        return {"ips": rows}
    finally:
        conn.close()

@app.post("/vpc/ips")
def vpc_ip_reserve(body: VpcIpCreate, client: dict = Depends(current_client)):
    conn = _vpc_db()
    try:
        v = _resolve_vpc(conn, client, body.vpc)
        if body.resource_kind not in ("vm", "service", "endpoint", "manual"):
            raise HTTPException(422, "resource_kind inválido (vm|service|endpoint|manual)")
        try:
            if body.ip:
                lease = vpc_backend.reserve_ip(conn, v["id"], body.ip, name=body.name,
                                               resource_kind=body.resource_kind,
                                               resource_id=body.resource_id)
            else:
                lease = vpc_backend.allocate_ip(conn, v["id"], name=body.name,
                                                resource_kind=body.resource_kind,
                                                resource_id=body.resource_id)
        except vpc_backend.VpcError as e:
            raise HTTPException(409, str(e))
        return lease
    finally:
        conn.close()

@app.delete("/vpc/ips/{ip_address:path}")
def vpc_ip_release(ip_address: str, client: dict = Depends(current_client)):
    conn = _vpc_db()
    try:
        row = conn.execute(
            "SELECT v.client_id FROM vpc_ips i JOIN vpcs v ON v.id=i.vpc_id WHERE i.ip=?",
            (ip_address,)).fetchone()
        if not row:
            raise HTTPException(404, f"la IP {ip_address} no está en ninguna VPC")
        if not _is_vpc_admin(client) and row["client_id"] != client["id"]:
            raise HTTPException(403, "esa IP es de otro cliente")
        try:
            ok = vpc_backend.release_ip(conn, ip_address)
        except vpc_backend.VpcError as e:
            raise HTTPException(409, str(e))
        return {"released": ip_address, "ok": ok}
    finally:
        conn.close()

@app.get("/vpc/peerings")
def vpc_peerings_list(client: dict = Depends(current_client)):
    conn = _vpc_db()
    try:
        mine = {v["id"] for v in vpc_backend.list_vpcs(conn,
                None if _is_vpc_admin(client) else client["id"])}
        rows = conn.execute(
            "SELECT p.*, a.cidr AS src_cidr, b.cidr AS dst_cidr, "
            "a.name AS src_name, b.name AS dst_name FROM vpc_peerings p "
            "JOIN vpcs a ON a.id=p.vpc_src JOIN vpcs b ON b.id=p.vpc_dst "
            "ORDER BY p.id").fetchall()
        out = [dict(r) for r in rows]
        if not _is_vpc_admin(client):
            out = [r for r in out if r["vpc_src"] in mine or r["vpc_dst"] in mine]
        return {"peerings": out}
    finally:
        conn.close()

@app.post("/vpc/peerings")
def vpc_peering_create(body: VpcPeeringCreate, client: dict = Depends(current_client)):
    conn = _vpc_db()
    try:
        v_src = _resolve_vpc(conn, client, body.vpc)
        v_dst = _resolve_vpc(conn, client, body.peer_vpc)
        p = vpc_backend.add_peering(conn, v_src["id"], v_dst["id"],
                                    proto=body.proto, port_from=body.port_from,
                                    port_to=body.port_to, direction=body.direction,
                                    ttl_hours=body.ttl_hours, creado_por=client["id"])
        # el renderer es puro: el apply real va detrás de VPC_NFT_APPLY (default 0)
        ruleset = vpc_backend.render_from_conn(conn)
        apply_res = vpc_backend.apply_ruleset(ruleset)
        return {"peering": p, "nft_apply": apply_res}
    except vpc_backend.VpcError as e:
        raise HTTPException(400, str(e))
    finally:
        conn.close()

@app.delete("/vpc/peerings/{peering_id}")
def vpc_peering_revoke(peering_id: int, client: dict = Depends(current_client)):
    conn = _vpc_db()
    try:
        row = conn.execute("SELECT * FROM vpc_peerings WHERE id=?", (peering_id,)).fetchone()
        if not row:
            raise HTTPException(404, f"peering {peering_id} no existe")
        if not _is_vpc_admin(client):
            mine = {v["id"] for v in vpc_backend.list_vpcs(conn, client["id"])}
            if row["vpc_src"] not in mine and row["vpc_dst"] not in mine:
                raise HTTPException(403, "ese peering no es tuyo")
        vpc_backend.revoke_peering(conn, peering_id)
        ruleset = vpc_backend.render_from_conn(conn)
        apply_res = vpc_backend.apply_ruleset(ruleset)
        return {"revoked": peering_id, "nft_apply": apply_res}
    finally:
        conn.close()

@app.get("/vpc/ruleset")
def vpc_ruleset_preview(client: dict = Depends(current_client)):
    """Preview del ruleset nftables que se generaría con el estado actual."""
    conn = _vpc_db()
    try:
        return {"ruleset": vpc_backend.render_from_conn(conn),
                "nft_apply_enabled": vpc_backend.nft_apply_enabled()}
    finally:
        conn.close()

@app.on_event("startup")
async def _start_background_loops():
    asyncio.create_task(credit_billing_loop())
    asyncio.create_task(node_heartbeat_loop())
    asyncio.create_task(fed_usage_report_loop())
    asyncio.create_task(ai_warm_pool.manager_loop())

import sys as _sys
ai_endpoints_backend.install(_sys.modules[__name__])
ai_warm_pool.install(_sys.modules[__name__])

import hpc_backend
hpc_backend.install(_sys.modules[__name__])
