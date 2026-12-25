import json
import time
from typing import Optional

MAX_ATTEMPTS = 3


def migrate(conn) -> None:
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
        pass


def enqueue(
    conn,
    *,
    kind: str,
    resource_ref: str,
    client_id: str,
    node_id: str,
    payload: dict,
) -> int:
    # Debe llamarse en la MISMA transacción que el INSERT del recurso.
    # F-034: al reciclar el recurso, superseder la fila no terminal anterior
    # (el worker viejo perdió el lease, su escritura final queda descartada).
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
    lease_until = now + lease_s
    # CAS atómico; prioridad: queued primero, luego running con lease vencido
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
    if state not in ('done', 'failed'):
        raise ValueError(f"estado inválido: {state}")
    cur = conn.execute(
        """UPDATE jobs SET state = ?, last_error = ?, updated_at = datetime('now')
           WHERE id = ? AND lease_owner = ? AND state = 'running'""",
        (state, error, job_id, owner)
    )
    return cur.rowcount > 0


def get_active_job(conn, *, kind: str, resource_ref: str) -> Optional[dict]:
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
    # H1: guard antes de escribir el estado final del recurso
    cur = conn.execute(
        """SELECT 1 FROM jobs
           WHERE id = ? AND lease_owner = ? AND state = 'running'""",
        (job_id, owner)
    )
    return cur.fetchone() is not None