#!/usr/bin/env python3
"""federation.py — Federación invisible entre nubecitas (W7).

Este módulo implementa la federación P2P entre instancias de nubecita:
- Identidad de instancia (clave Ed25519)
- Peering bilateral (tabla fed_peers)
- Firma de requests entre instancias (X-Fed-* headers)
- Endpoints /fed/v1/* para delegaciones y ledger

Principio de producto: el usuario NO elige institución ni marca "federado".
Una VM interrumpible puede caer en una nubecita par cuando no hay lugar propio.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

# ─── Configuración ────────────────────────────────────────────────────────
# Archivo de la clave privada de instancia (creado con 0600 si no existe)
FED_INSTANCE_KEY_FILE = os.environ.get("FED_INSTANCE_KEY_FILE", "/opt/cloudapi/instance.key")
# Permitir HTTP en tests (producción: solo HTTPS)
FED_ALLOW_HTTP_FOR_TESTS = os.environ.get("FED_ALLOW_HTTP_FOR_TESTS", "0") == "1"
# Skew máximo permitido para firmas (segundos)
FED_MAX_SKEW_SECONDS = int(os.environ.get("FED_MAX_SKEW_SECONDS", "300"))
# Timeout para requests entre instancias
FED_REQUEST_TIMEOUT = int(os.environ.get("FED_REQUEST_TIMEOUT", "30"))
# Intervalo de refresco de advertisements (segundos)
FED_ADVERTISEMENT_REFRESH = int(os.environ.get("FED_ADVERTISEMENT_REFRESH", "900"))
# Umbral de inactividad del provider antes de marcar VMs como failed (segundos)
FED_PROVIDER_TIMEOUT = int(os.environ.get("FED_PROVIDER_TIMEOUT", "300"))
# Umbral de heartbeats consecutivos inactivos para antiflapping
OWNER_INACTIVE_THRESHOLD = int(os.environ.get("OWNER_INACTIVE_THRESHOLD", "3"))

# ─── Identidad de instancia ───────────────────────────────────────────────
_instance_key: Optional[Ed25519PrivateKey] = None


def _load_or_create_instance_key() -> Ed25519PrivateKey:
    """Carga o crea la clave Ed25519 de la instancia (0600)."""
    global _instance_key
    if _instance_key is not None:
        return _instance_key

    key_file = FED_INSTANCE_KEY_FILE
    if os.path.exists(key_file):
        with open(key_file, "rb") as f:
            _instance_key = serialization.load_pem_private_key(f.read(), password=None)
    else:
        _instance_key = Ed25519PrivateKey.generate()
        pem = _instance_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption()
        )
        # Crear directorio si no existe
        os.makedirs(os.path.dirname(key_file) or ".", exist_ok=True)
        # Escribir con permisos 0600
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, pem)
        finally:
            os.close(fd)

    return _instance_key


def get_instance_id() -> str:
    """Devuelve el instance_id (hash de la clave pública)."""
    key = _load_or_create_instance_key()
    pub_bytes = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw
    )
    return hashlib.sha256(pub_bytes).hexdigest()[:32]


def get_instance_public_key() -> str:
    """Devuelve la clave pública en base64."""
    key = _load_or_create_instance_key()
    pub_bytes = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw
    )
    return base64.b64encode(pub_bytes).decode()


def sign_message(message: bytes) -> str:
    """Firma un mensaje con la clave de instancia (base64)."""
    key = _load_or_create_instance_key()
    sig = key.sign(message)
    return base64.b64encode(sig).decode()


def verify_signature(public_key_b64: str, message: bytes, signature_b64: str) -> bool:
    """Verifica una firma con la clave pública dada."""
    try:
        pub_bytes = base64.b64decode(public_key_b64)
        pub_key = Ed25519PublicKey.from_public_bytes(pub_bytes)
        sig = base64.b64decode(signature_b64)
        pub_key.verify(sig, message)
        return True
    except Exception:
        return False


# ─── Firma de requests HTTP ───────────────────────────────────────────────
def _sign_data_for_request(method: str, path: str, date: str, nonce: str, body_hash: str) -> bytes:
    """Construye el mensaje a firmar para un request."""
    return f"{method}\n{path}\n{date}\n{nonce}\n{body_hash}".encode()


def sign_request(method: str, path: str, body: bytes = b"") -> dict:
    """Genera los headers de firma para un request saliente.
    
    Returns: dict con X-Fed-Instance, X-Fed-Date, X-Fed-Nonce, X-Fed-Signature
    """
    date = str(int(time.time()))
    nonce = secrets.token_hex(16)
    body_hash = hashlib.sha256(body).hexdigest()
    
    msg = _sign_data_for_request(method, path, date, nonce, body_hash)
    sig = sign_message(msg)
    
    return {
        "X-Fed-Instance": get_instance_id(),
        "X-Fed-Date": date,
        "X-Fed-Nonce": nonce,
        "X-Fed-Signature": sig,
    }


def sign_response(body: bytes, method: str = "", path: str = "", request_nonce: str = "") -> dict:
    """Genera los headers de firma para una respuesta.

    W7.2: La firma cubre:
      "response\\n{method}\\n{path}\\n{request_nonce}\\n{date}\\n{nonce}\\n{bodyhash}"

    Esto evita que una respuesta sea reutilizable para otro request.
    """
    date = str(int(time.time()))
    nonce = secrets.token_hex(16)
    body_hash = hashlib.sha256(body).hexdigest()

    msg = f"response\n{method}\n{path}\n{request_nonce}\n{date}\n{nonce}\n{body_hash}".encode()
    sig = sign_message(msg)

    return {
        "X-Fed-Instance": get_instance_id(),
        "X-Fed-Date": date,
        "X-Fed-Nonce": nonce,
        "X-Fed-Signature": sig,
    }


# ─── user_ref opaco ───────────────────────────────────────────────────────
# El provider nunca ve el email/username del usuario del consumer.
# Solo ve un HMAC opaco que permite trazabilidad sin exponer identidad.
_USER_REF_KEY: Optional[bytes] = None


def _get_user_ref_key() -> bytes:
    """Clave para generar user_ref opacos (derivada de la clave de instancia)."""
    global _USER_REF_KEY
    if _USER_REF_KEY is None:
        # Derivar de la clave de instancia
        key = _load_or_create_instance_key()
        priv_bytes = key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption()
        )
        _USER_REF_KEY = hashlib.sha256(priv_bytes + b"user_ref").digest()
    return _USER_REF_KEY


def user_ref_for(username: str) -> str:
    """Genera un user_ref opaco para un usuario local."""
    key = _get_user_ref_key()
    mac = hmac.new(key, username.encode(), hashlib.sha256).hexdigest()[:24]
    return f"u:{mac}"


# ─── Migraciones ──────────────────────────────────────────────────────────
def migrate(conn) -> None:
    """Crea las tablas de federación (idempotente)."""
    
    # Tabla de peers (pares conocidos)
    conn.execute("""CREATE TABLE IF NOT EXISTS fed_peers (
        peer_id TEXT PRIMARY KEY,
        endpoint TEXT NOT NULL,
        public_key TEXT NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('provider', 'consumer', 'both')),
        enabled INTEGER NOT NULL DEFAULT 1,
        
        -- Acuerdo de sharing
        share_enabled INTEGER NOT NULL DEFAULT 0,
        max_cpu INTEGER,
        max_ram_mb INTEGER,
        window TEXT NOT NULL DEFAULT '',
        credit_rate REAL NOT NULL DEFAULT 1.0,
        max_debt_credits REAL NOT NULL DEFAULT 100.0,
        
        created_at TEXT DEFAULT (datetime('now')),
        updated_at TEXT DEFAULT (datetime('now'))
    )""")
    
    # Tabla de nonces usados (para evitar replay)
    conn.execute("""CREATE TABLE IF NOT EXISTS fed_nonces (
        nonce TEXT PRIMARY KEY,
        peer_id TEXT NOT NULL,
        used_at TEXT DEFAULT (datetime('now'))
    )""")
    # Limpiar nonces viejos (más de 10 minutos)
    conn.execute("""DELETE FROM fed_nonces WHERE used_at < datetime('now', '-10 minutes')""")
    
    # Tabla de delegaciones (VMs delegadas)
    conn.execute("""CREATE TABLE IF NOT EXISTS fed_delegations (
        delegation_id TEXT PRIMARY KEY,
        peer_id TEXT NOT NULL,
        user_ref TEXT NOT NULL,
        
        -- Recursos
        cpu INTEGER NOT NULL,
        ram_mb INTEGER NOT NULL,
        disk_gb INTEGER NOT NULL,
        
        -- Estado
        status TEXT NOT NULL DEFAULT 'pending',
        local_vmid TEXT,
        ssh_reach_json TEXT,
        
        -- Timestamps
        created_at TEXT DEFAULT (datetime('now')),
        updated_at TEXT DEFAULT (datetime('now')),
        last_seen_at TEXT,
        
        FOREIGN KEY (peer_id) REFERENCES fed_peers(peer_id)
    )""")
    
    # Tabla de ledger bilateral (asientos de uso)
    conn.execute("""CREATE TABLE IF NOT EXISTS fed_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        peer_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        prev_hash TEXT NOT NULL,
        
        -- Contenido del asiento
        delegation_id TEXT NOT NULL,
        period_from TEXT NOT NULL,
        period_to TEXT NOT NULL,
        cpu INTEGER NOT NULL,
        ram_mb INTEGER NOT NULL,
        credits REAL NOT NULL,
        
        -- Firmas
        provider_signature TEXT NOT NULL,
        consumer_signature TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        
        created_at TEXT DEFAULT (datetime('now')),
        
        UNIQUE(peer_id, seq),
        FOREIGN KEY (peer_id) REFERENCES fed_peers(peer_id)
    )""")
    
    # Índice para buscar el último seq por peer
    try:
        conn.execute("""CREATE INDEX IF NOT EXISTS ix_fed_ledger_peer_seq 
                       ON fed_ledger(peer_id, seq DESC)""")
    except Exception:
        pass
    
    # Cache de advertisements
    conn.execute("""CREATE TABLE IF NOT EXISTS fed_advertisements (
        peer_id TEXT PRIMARY KEY,
        advertisement_json TEXT NOT NULL,
        fetched_at TEXT DEFAULT (datetime('now'))
    )""")

    # W7.1: columna entry_hash en fed_ledger (idempotente)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(fed_ledger)").fetchall()]
        if "entry_hash" not in cols:
            conn.execute("ALTER TABLE fed_ledger ADD COLUMN entry_hash TEXT")
    except Exception:
        pass

    conn.commit()


# ─── Validación de peers ──────────────────────────────────────────────────
def validate_endpoint(endpoint: str) -> None:
    """Valida que el endpoint sea HTTPS (o HTTP si está habilitado para tests)."""
    if not endpoint:
        raise ValueError("endpoint vacío")
    if endpoint.startswith("https://"):
        return
    if endpoint.startswith("http://") and FED_ALLOW_HTTP_FOR_TESTS:
        return
    raise ValueError("endpoint debe ser https:// (o http:// con FED_ALLOW_HTTP_FOR_TESTS=1)")


# ─── Helpers para el ledger bilateral ─────────────────────────────────────
def compute_entry_hash(peer_id: str, seq: int, delegation_id: str, 
                       period_from: str, period_to: str, 
                       cpu: int, ram_mb: int, credits: float,
                       prev_hash: str) -> str:
    """Computa el hash de un asiento del ledger."""
    data = f"{peer_id}|{seq}|{delegation_id}|{period_from}|{period_to}|{cpu}|{ram_mb}|{credits}|{prev_hash}"
    return hashlib.sha256(data.encode()).hexdigest()


def get_last_ledger_entry(conn, peer_id: str) -> Optional[dict]:
    """Obtiene el último asiento del ledger para un peer."""
    row = conn.execute(
        "SELECT * FROM fed_ledger WHERE peer_id=? ORDER BY seq DESC LIMIT 1",
        (peer_id,)
    ).fetchone()
    return dict(row) if row else None


def get_peer_balance(conn, peer_id: str) -> dict:
    """Calcula el balance neto con un peer.

    W7.2: Incluye disputed_credits separado (no suma a confirmed ni pending).
    """
    # Sumar créditos por status
    row = conn.execute(
        """SELECT
            COALESCE(SUM(CASE WHEN status='confirmed' AND consumer_signature IS NOT NULL THEN credits ELSE 0 END), 0) as confirmed,
            COALESCE(SUM(CASE WHEN status='pending' OR (status NOT IN ('confirmed','disputed') AND consumer_signature IS NULL) THEN credits ELSE 0 END), 0) as pending,
            COALESCE(SUM(CASE WHEN status='disputed' THEN credits ELSE 0 END), 0) as disputed,
            COUNT(*) as entries
           FROM fed_ledger WHERE peer_id=?""",
        (peer_id,)
    ).fetchone()

    return {
        "peer_id": peer_id,
        "confirmed_credits": float(row["confirmed"]) if row else 0.0,
        "pending_credits": float(row["pending"]) if row else 0.0,
        "disputed_credits": float(row["disputed"]) if row else 0.0,
        "total_credits": float(row["confirmed"] + row["pending"]) if row else 0.0,  # disputed NO suma
        "entries": row["entries"] if row else 0,
    }


# ─── Helpers para validación de ssh_reach ─────────────────────────────────
def validate_ssh_reach(ssh_reach: dict, our_vm_net_prefix: str = "") -> bool:
    """Valida un ssh_reach devuelto por un provider.
    
    Reutiliza la lógica de _valid_ssh_reach_entry de W5.3:
    - IP literal (no hostname)
    - No loopback, link-local, multicast, unspecified
    - No en nuestra red de VMs
    - Puerto 1-65535
    """
    import ipaddress
    
    host = ssh_reach.get("host", "")
    port = ssh_reach.get("port", 22)
    
    # Validar puerto
    try:
        port = int(port)
        if not (1 <= port <= 65535):
            return False
    except (ValueError, TypeError):
        return False
    
    # Validar IP
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    
    # Rechazar direcciones especiales
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return False
    
    # Rechazar nuestra red de VMs
    if our_vm_net_prefix:
        try:
            our_net = ipaddress.ip_network(f"{our_vm_net_prefix}.0/24", strict=False)
            if ip in our_net:
                return False
        except ValueError:
            pass
    
    return True


