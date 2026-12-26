"""
Registro de organizaciones federadas.
Almacena solicitudes y aprobaciones en SQLite.
"""
import os
import sqlite3
from datetime import datetime
from typing import Optional, List
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum

FEDERATION_DB = os.environ.get("FEDERATION_DB", "/var/lib/nubecita/federation.db")


class FederationStatus(str, Enum):
    PENDING = "pending"      # Esperando aprobación
    APPROVED = "approved"    # Aprobado, túnel creado
    REJECTED = "rejected"    # Rechazado
    ACTIVE = "active"        # Túnel conectado y funcionando
    SUSPENDED = "suspended"  # Suspendido temporalmente


@dataclass
class FederationRequest:
    id: int
    email_domain: str
    contact_email: str
    org_name: str
    description: str
    status: FederationStatus
    tunnel_id: Optional[str]
    tunnel_token: Optional[str]
    backend_url: Optional[str]  # URL interna del túnel (ej: http://localhost:9001)
    created_at: str
    approved_at: Optional[str]
    approved_by: Optional[str]


@contextmanager
def _db():
    os.makedirs(os.path.dirname(FEDERATION_DB), exist_ok=True)
    conn = sqlite3.connect(FEDERATION_DB)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _migrate():
    with _db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS federation_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email_domain TEXT UNIQUE NOT NULL,
                contact_email TEXT NOT NULL,
                org_name TEXT NOT NULL,
                description TEXT,
                status TEXT DEFAULT pending,
                tunnel_id TEXT,
                tunnel_token TEXT,
                backend_url TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                approved_at TEXT,
                approved_by TEXT,
                rejected_reason TEXT
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_federation_status ON federation_requests(status)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_federation_domain ON federation_requests(email_domain)
        """)


# Auto-migrate on import
_migrate()


def create_request(email_domain: str, contact_email: str, org_name: str, description: str = "") -> int:
    """Crea una solicitud de federación. Retorna el ID."""
    with _db() as conn:
        cur = conn.execute("""
            INSERT INTO federation_requests (email_domain, contact_email, org_name, description)
            VALUES (?, ?, ?, ?)
        """, (email_domain.lower(), contact_email, org_name, description))
        return cur.lastrowid


def get_request(request_id: int) -> Optional[FederationRequest]:
    with _db() as conn:
        row = conn.execute("SELECT * FROM federation_requests WHERE id = ?", (request_id,)).fetchone()
        if row:
            return FederationRequest(**dict(row))
    return None


def get_by_domain(email_domain: str) -> Optional[FederationRequest]:
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM federation_requests WHERE email_domain = ?", 
            (email_domain.lower(),)
        ).fetchone()
        if row:
            return FederationRequest(**dict(row))
    return None


def list_requests(status: Optional[FederationStatus] = None) -> List[FederationRequest]:
    with _db() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM federation_requests WHERE status = ? ORDER BY created_at DESC",
                (status.value,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM federation_requests ORDER BY created_at DESC"
            ).fetchall()
        return [FederationRequest(**dict(r)) for r in rows]


def approve_request(request_id: int, tunnel_id: str, tunnel_token: str, backend_url: str, approved_by: str):
    """Aprueba una solicitud y guarda los datos del túnel."""
    with _db() as conn:
        conn.execute("""
            UPDATE federation_requests 
            SET status = approved,
                tunnel_id = ?,
                tunnel_token = ?,
                backend_url = ?,
                approved_at = ?,
                approved_by = ?
            WHERE id = ?
        """, (tunnel_id, tunnel_token, backend_url, datetime.utcnow().isoformat(), approved_by, request_id))


def reject_request(request_id: int, reason: str, rejected_by: str):
    """Rechaza una solicitud."""
    with _db() as conn:
        conn.execute("""
            UPDATE federation_requests 
            SET status = rejected,
                rejected_reason = ?,
                approved_by = ?
            WHERE id = ?
        """, (reason, rejected_by, request_id))


def set_active(request_id: int):
    """Marca una federación como activa (túnel conectado)."""
    with _db() as conn:
        conn.execute("UPDATE federation_requests SET status = active WHERE id = ?", (request_id,))


def suspend(request_id: int):
    """Suspende temporalmente una federación."""
    with _db() as conn:
        conn.execute("UPDATE federation_requests SET status = suspended WHERE id = ?", (request_id,))


def get_active_backends() -> dict:
    """Retorna dict de dominio -> backend_url para dominios activos/aprobados."""
    with _db() as conn:
        rows = conn.execute("""
            SELECT email_domain, backend_url 
            FROM federation_requests 
            WHERE status IN (approved, active) AND backend_url IS NOT NULL
        """).fetchall()
        return {r["email_domain"]: r["backend_url"] for r in rows}
