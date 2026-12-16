#!/usr/bin/env python3
"""jobqueue.py — Cola durable de jobs de provisioning (W3).

Este módulo maneja la cola de jobs para provisioning de VMs. Los jobs
sobreviven a la muerte del proceso usando una tabla `jobs` en SQLite
con leases atómicos (CAS).

Contrato:
- enqueue(): se llama en la MISMA transacción que el INSERT de la fila
  en 'provisioning' en create_vm.
- claim(): toma un job 'queued', o uno 'running' con lease vencido (dueño muerto).
  Usa un solo UPDATE atómico (CAS).
- renew(): renueva el lease si el owner todavía lo tiene.
- finish(): marca el job como 'done' o 'failed' solo si el owner lo tiene.

Estados del job: queued -> running -> done | failed
"""
import json
import time
from typing import Optional, Any

MAX_ATTEMPTS = 3

# ─────────────────────────────────────────────────────────────────────────────
# Migración (idempotente)
# ─────────────────────────────────────────────────────────────────────────────

def migrate(conn) -> None:
    """Crea la tabla jobs si no existe (idempotente)."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            resource_ref TEXT NOT NULL,
            client_id TEXT NOT NULL,
            node_id TEXT NOT NULL,
            payload TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0,
            lease_owner TEXT,
            lease_until REAL,
            last_error TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """)
    # Índice único parcial: solo un job no terminal por (kind, resource_ref)
    try:
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_jobs_active
            ON jobs(kind, resource_ref)
            WHERE state NOT IN ('done', 'failed')
        """)
    except Exception:
        pass  # Ya existe o error menor


# ─────────────────────────────────────────────────────────────────────────────
# API del módulo
# ─────────────────────────────────────────────────────────────────────────────

def enqueue(
    conn,
    *,
    kind: str,
    resource_ref: str,
    client_id: str,
    node_id: str,
    payload: dict,
) -> int:
    """Encola un job. Debe llamarse en la MISMA transacción que el INSERT
    de la fila del recurso.

    Args:
        conn: Conexión SQLite (ya abierta, dentro de un with db())
        kind: Tipo de job (ej: 'provision_vm')
        resource_ref: Identificador del recurso (ej: vmid)
        client_id: Cliente dueño del recurso
        node_id: Nodo donde se ejecutará el job
        payload: Datos necesarios para el job (se serializa a JSON)

    Returns:
        ID del job creado.

    F-034 (caos 13/12): si quedaba una fila no terminal del intento anterior
    (worker muerto / reconcile) al reciclar el recurso, el índice UNIQUE
    ux_jobs_active colisionaba -> IntegrityError -> 500 al crear. Se
    supersede la fila vieja en la MISMA transacción: el worker viejo ya
    perdió el lease/fence, así que su escritura final queda descartada.
    """
    conn.execute(
        """UPDATE jobs SET state='failed', last_error='superseded: recurso re-creado',
           updated_at=datetime('now')
           WHERE kind=? AND resource_ref=? AND state NOT IN ('done','failed')""",
        (kind, resource_ref))
    cur = conn.execute(
        """INSERT INTO jobs (kind, resource_ref, client_id, node_id, payload, state)
           VALUES (?, ?, ?, ?, ?, 'queued')""",
        (kind, resource_ref, client_id, node_id, json.dumps(payload))
    )
    return cur.lastrowid


def claim(
    conn,
    *,
    owner: str,
    now: float,
    lease_s: float = 60.0,
) -> Optional[dict]:
    """Reclama un job para ejecutar (CAS atómico).

    Toma un job 'queued', o uno 'running' con lease_until < now (dueño muerto).
    Incrementa attempts. Si attempts > MAX_ATTEMPTS, el job pasa a 'failed'.

    Args:
        conn: Conexión SQLite
        owner: Identificador del worker (hostname:pid:uuid)
        now: Timestamp actual (epoch)
        lease_s: Duración del lease en segundos

    Returns:
        El job reclamado como dict, o None si no hay jobs disponibles.
    """
    lease_until = now + lease_s

    # CAS atómico: un solo UPDATE que toma el primer job disponible
    # Prioridad: queued primero, luego running con lease vencido
    cur = conn.execute(
        """UPDATE jobs SET
               state = 'running',
               lease_owner = ?,
               lease_until = ?,
               attempts = attempts + 1,
               updated_at = datetime('now')
           WHERE id = (
               SELECT id FROM jobs
               WHERE (state = 'queued' OR (state = 'running' AND lease_until < ?))
               ORDER BY
                   CASE state WHEN 'queued' THEN 0 ELSE 1 END,
                   created_at
               LIMIT 1
           )
           RETURNING *""",
        (owner, lease_until, now)
    )
    row = cur.fetchone()
    if not row:
        return None

    job = dict(row)
    job["payload"] = json.loads(job["payload"]) if job.get("payload") else {}

    # Si excede MAX_ATTEMPTS, marcar como failed
    if job["attempts"] > MAX_ATTEMPTS:
        conn.execute(
            """UPDATE jobs SET state = 'failed', last_error = ?, updated_at = datetime('now')
               WHERE id = ? AND lease_owner = ?""",
            (f"max attempts ({MAX_ATTEMPTS}) exceeded", job["id"], owner)
        )
        job["state"] = "failed"
        job["last_error"] = f"max attempts ({MAX_ATTEMPTS}) exceeded"

    return job


def renew(
    conn,
    *,
    job_id: int,
    owner: str,
    now: float,
    lease_s: float = 60.0,
) -> bool:
    """Renueva el lease de un job (CAS sobre owner).

    Args:
        conn: Conexión SQLite
        job_id: ID del job
        owner: Identificador del worker actual
        now: Timestamp actual
        lease_s: Nueva duración del lease

    Returns:
        True si se renovó, False si el owner perdió el lease.
    """
    lease_until = now + lease_s
    cur = conn.execute(
        """UPDATE jobs SET lease_until = ?, updated_at = datetime('now')
           WHERE id = ? AND lease_owner = ? AND state = 'running'""",
        (lease_until, job_id, owner)
    )
    return cur.rowcount > 0


def finish(
    conn,
    *,
    job_id: int,
    owner: str,
    state: str,
    error: Optional[str] = None,
) -> bool:
    """Marca un job como terminado (CAS sobre owner).

    Un owner que perdió el lease NO puede escribir.

    Args:
        conn: Conexión SQLite
        job_id: ID del job
        owner: Identificador del worker
        state: 'done' o 'failed'
        error: Mensaje de error (si state='failed')

    Returns:
        True si se aplicó, False si el owner perdió el lease.
    """
    if state not in ('done', 'failed'):
        raise ValueError(f"estado inválido: {state}")

    cur = conn.execute(
        """UPDATE jobs SET state = ?, last_error = ?, updated_at = datetime('now')
           WHERE id = ? AND lease_owner = ? AND state = 'running'""",
        (state, error, job_id, owner)
    )
    return cur.rowcount > 0


def get_active_job(conn, *, kind: str, resource_ref: str) -> Optional[dict]:
    """Obtiene el job activo (no terminal) para un recurso."""
    cur = conn.execute(
        """SELECT * FROM jobs
           WHERE kind = ? AND resource_ref = ? AND state NOT IN ('done', 'failed')""",
        (kind, resource_ref)
    )
    row = cur.fetchone()
    if row:
        job = dict(row)
        job["payload"] = json.loads(job["payload"]) if job.get("payload") else {}
        return job
    return None


def count_active(conn, *, kind: str = None) -> int:
    """Cuenta jobs activos (para diagnóstico)."""
    if kind:
        cur = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE kind = ? AND state NOT IN ('done', 'failed')",
            (kind,)
        )
    else:
        cur = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE state NOT IN ('done', 'failed')"
        )
    return cur.fetchone()[0]


def fence(conn, *, job_id: int, owner: str) -> bool:
    """H1: Verifica que el owner aún tiene el lease del job.

    Usado como guard antes de escribir el estado final del recurso.
    Si el owner perdió el lease, NO se debe escribir.

    Args:
        conn: Conexión SQLite
        job_id: ID del job
        owner: Identificador del worker

    Returns:
        True si el owner aún tiene el lease (puede escribir),
        False si perdió el lease (otro owner lo tomó o expiró).
    """
    cur = conn.execute(
        """SELECT 1 FROM jobs
           WHERE id = ? AND lease_owner = ? AND state = 'running'""",
        (job_id, owner)
    )
    return cur.fetchone() is not None
