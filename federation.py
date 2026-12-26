#!/usr/bin/env python3
"""Federación invisible entre nubecitas (W7): identidad Ed25519, peering,
firma de requests (X-Fed-*) y endpoints /fed/v1/*."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from typing import Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

FED_INSTANCE_KEY_FILE = os.environ.get("FED_INSTANCE_KEY_FILE", "/opt/cloudapi/instance.key")
FED_ALLOW_HTTP_FOR_TESTS = os.environ.get("FED_ALLOW_HTTP_FOR_TESTS", "0") == "1"
FED_MAX_SKEW_SECONDS = int(os.environ.get("FED_MAX_SKEW_SECONDS", "300"))
FED_REQUEST_TIMEOUT = int(os.environ.get("FED_REQUEST_TIMEOUT", "30"))
FED_ADVERTISEMENT_REFRESH = int(os.environ.get("FED_ADVERTISEMENT_REFRESH", "900"))
FED_PROVIDER_TIMEOUT = int(os.environ.get("FED_PROVIDER_TIMEOUT", "300"))
OWNER_INACTIVE_THRESHOLD = int(os.environ.get("OWNER_INACTIVE_THRESHOLD", "3"))

_instance_key: Optional[Ed25519PrivateKey] = None


def _load_or_create_instance_key() -> Ed25519PrivateKey:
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
        os.makedirs(os.path.dirname(key_file) or ".", exist_ok=True)
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, pem)
        finally:
            os.close(fd)

    return _instance_key


def _pub_raw() -> bytes:
    return _load_or_create_instance_key().public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw
    )


def get_instance_id() -> str:
    return hashlib.sha256(_pub_raw()).hexdigest()[:32]


def get_instance_public_key() -> str:
    return base64.b64encode(_pub_raw()).decode()


def sign_message(message: bytes) -> str:
    return base64.b64encode(_load_or_create_instance_key().sign(message)).decode()


def verify_signature(public_key_b64: str, message: bytes, signature_b64: str) -> bool:
    try:
        pub_key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64))
        pub_key.verify(base64.b64decode(signature_b64), message)
        return True
    except Exception:
        return False


def _sign_data_for_request(method: str, path: str, date: str, nonce: str, body_hash: str) -> bytes:
    return f"{method}\n{path}\n{date}\n{nonce}\n{body_hash}".encode()


def _fed_headers(date: str, nonce: str, sig: str) -> dict:
    return {
        "X-Fed-Instance": get_instance_id(),
        "X-Fed-Date": date,
        "X-Fed-Nonce": nonce,
        "X-Fed-Signature": sig,
    }


def sign_request(method: str, path: str, body: bytes = b"") -> dict:
    date = str(int(time.time()))
    nonce = secrets.token_hex(16)
    body_hash = hashlib.sha256(body).hexdigest()
    msg = _sign_data_for_request(method, path, date, nonce, body_hash)
    return _fed_headers(date, nonce, sign_message(msg))


def sign_response(body: bytes, method: str = "", path: str = "", request_nonce: str = "") -> dict:
    # W7.2: la firma ata la respuesta a su request (anti-replay cruzado)
    date = str(int(time.time()))
    nonce = secrets.token_hex(16)
    body_hash = hashlib.sha256(body).hexdigest()
    msg = f"response\n{method}\n{path}\n{request_nonce}\n{date}\n{nonce}\n{body_hash}".encode()
    return _fed_headers(date, nonce, sign_message(msg))


# user_ref opaco: el provider solo ve un HMAC trazable, nunca la identidad
_USER_REF_KEY: Optional[bytes] = None


def _get_user_ref_key() -> bytes:
    global _USER_REF_KEY
    if _USER_REF_KEY is None:
        key = _load_or_create_instance_key()
        priv_bytes = key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption()
        )
        _USER_REF_KEY = hashlib.sha256(priv_bytes + b"user_ref").digest()
    return _USER_REF_KEY


def user_ref_for(username: str) -> str:
    mac = hmac.new(_get_user_ref_key(), username.encode(), hashlib.sha256).hexdigest()[:24]
    return f"u:{mac}"


def migrate(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS fed_peers (
        peer_id TEXT PRIMARY KEY,
        endpoint TEXT NOT NULL,
        public_key TEXT NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('provider', 'consumer', 'both')),
        enabled INTEGER NOT NULL DEFAULT 1,
        share_enabled INTEGER NOT NULL DEFAULT 0,
        max_cpu INTEGER,
        max_ram_mb INTEGER,
        window TEXT NOT NULL DEFAULT '',
        credit_rate REAL NOT NULL DEFAULT 1.0,
        max_debt_credits REAL NOT NULL DEFAULT 100.0,
        created_at TEXT DEFAULT (datetime('now')),
        updated_at TEXT DEFAULT (datetime('now'))
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS fed_nonces (
        nonce TEXT PRIMARY KEY,
        peer_id TEXT NOT NULL,
        used_at TEXT DEFAULT (datetime('now'))
    )""")
    conn.execute("""DELETE FROM fed_nonces WHERE used_at < datetime('now', '-10 minutes')""")
    conn.execute("""CREATE TABLE IF NOT EXISTS fed_delegations (
        delegation_id TEXT PRIMARY KEY,
        peer_id TEXT NOT NULL,
        user_ref TEXT NOT NULL,
        cpu INTEGER NOT NULL,
        ram_mb INTEGER NOT NULL,
        disk_gb INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        local_vmid TEXT,
        ssh_reach_json TEXT,
        created_at TEXT DEFAULT (datetime('now')),
        updated_at TEXT DEFAULT (datetime('now')),
        last_seen_at TEXT,
        FOREIGN KEY (peer_id) REFERENCES fed_peers(peer_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS fed_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        peer_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        prev_hash TEXT NOT NULL,
        delegation_id TEXT NOT NULL,
        period_from TEXT NOT NULL,
        period_to TEXT NOT NULL,
        cpu INTEGER NOT NULL,
        ram_mb INTEGER NOT NULL,
        credits REAL NOT NULL,
        provider_signature TEXT NOT NULL,
        consumer_signature TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT DEFAULT (datetime('now')),
        UNIQUE(peer_id, seq),
        FOREIGN KEY (peer_id) REFERENCES fed_peers(peer_id)
    )""")
    try:
        conn.execute("""CREATE INDEX IF NOT EXISTS ix_fed_ledger_peer_seq
                       ON fed_ledger(peer_id, seq DESC)""")
    except Exception:
        pass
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


def validate_endpoint(endpoint: str) -> None:
    if not endpoint:
        raise ValueError("endpoint vacío")
    if endpoint.startswith("https://"):
        return
    if endpoint.startswith("http://") and FED_ALLOW_HTTP_FOR_TESTS:
        return
    raise ValueError("endpoint debe ser https:// (o http:// con FED_ALLOW_HTTP_FOR_TESTS=1)")


def compute_entry_hash(peer_id: str, seq: int, delegation_id: str,
                       period_from: str, period_to: str,
                       cpu: int, ram_mb: int, credits: float,
                       prev_hash: str) -> str:
    data = f"{peer_id}|{seq}|{delegation_id}|{period_from}|{period_to}|{cpu}|{ram_mb}|{credits}|{prev_hash}"
    return hashlib.sha256(data.encode()).hexdigest()


def get_last_ledger_entry(conn, peer_id: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT * FROM fed_ledger WHERE peer_id=? ORDER BY seq DESC LIMIT 1",
        (peer_id,)
    ).fetchone()
    return dict(row) if row else None


def get_peer_balance(conn, peer_id: str) -> dict:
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
        "total_credits": float(row["confirmed"] + row["pending"]) if row else 0.0,
        "entries": row["entries"] if row else 0,
    }


def validate_ssh_reach(ssh_reach: dict, our_vm_net_prefix: str = "") -> bool:
    import ipaddress

    host = ssh_reach.get("host", "")
    port = ssh_reach.get("port", 22)

    try:
        port = int(port)
        if not (1 <= port <= 65535):
            return False
    except (ValueError, TypeError):
        return False

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False

    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return False

    if our_vm_net_prefix:
        try:
            our_net = ipaddress.ip_network(f"{our_vm_net_prefix}.0/24", strict=False)
            if ip in our_net:
                return False
        except ValueError:
            pass

    return True