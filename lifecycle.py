#!/usr/bin/env python3
"""lifecycle.py — Máquina de estados única para recursos de nubecita.

Este módulo es el OWNER del ciclo de vida de VMs y containers: todas las
transiciones de estado pasan por `transition()`. La tabla TRANSITIONS define
qué eventos son válidos desde qué estados, y qué estado resultante producen.

El ledger usa la columna `resources.status` con estos valores:
  - provisioning: VM/container en creación (bg task corriendo)
  - running: recurso activo y facturandose
  - stopped: recurso detenido (no factura, pero ocupa capacidad del nodo)
  - deleting: borrado en curso (bg task o sweep lo cerrará a deleted)
  - deleted: recurso borrado (pool rotativo de vmids)
  - failed: provisioning falló (terminal, antes se escribía 'deleted')

La columna `status_reason` guarda detalles del estado (ej: 'gone_from_backend').
"""
import calendar
import time
from typing import Literal, get_args

# ─────────────────────────────────────────────────────────────────────────────
# Tipos y constantes
# ─────────────────────────────────────────────────────────────────────────────

Status = Literal['provisioning', 'running', 'stopped', 'paused', 'deleting', 'deleted', 'failed']
STATUSES: tuple[str, ...] = get_args(Status)

Event = Literal[
    'provision_ok',      # provisioning -> running
    'provision_fail',    # provisioning -> failed
    'start',             # stopped -> running
    'stop',              # running -> stopped
    'billing_stop',      # running -> stopped (saldo agotado)
    'suspend',           # running -> paused (W6: dueño-primero)
    'resume',            # paused -> running (W6: dueño-primero)
    'delete_request',    # running/stopped/provisioning/paused -> deleting
    'delete_complete',   # deleting -> deleted
    'force_delete',      # any (not deleted) -> deleted
    'gone_from_backend', # running -> deleted (VM desapareció de PVE)
    'cleanup_failed',    # deleted -> deleting (re-abrir para reintento de cleanup)
    'peer_lost',         # W7.1: running/paused/stopped -> failed (par federado no responde)
]
EVENTS: tuple[str, ...] = get_args(Event)

# Tabla de transiciones: (event, from_status) -> to_status
# La semántica REAL del código actual (§1.2 del mapa A), con 'failed' como terminal.
TRANSITIONS: dict[tuple[str, str], str] = {
    # provisioning
    ('provision_ok', 'provisioning'): 'running',
    ('provision_fail', 'provisioning'): 'failed',
    ('delete_request', 'provisioning'): 'deleting',

    # running
    ('stop', 'running'): 'stopped',
    ('billing_stop', 'running'): 'stopped',
    ('suspend', 'running'): 'paused',      # W6: dueño-primero
    ('delete_request', 'running'): 'deleting',
    ('gone_from_backend', 'running'): 'deleted',

    # stopped
    ('start', 'stopped'): 'running',
    ('delete_request', 'stopped'): 'deleting',

    # paused (W6: VM interrumpible pausada por el dueño)
    ('resume', 'paused'): 'running',
    ('delete_request', 'paused'): 'deleting',

    # deleting
    ('delete_complete', 'deleting'): 'deleted',

    # failed (terminal, pero se puede forzar borrado)
    ('force_delete', 'failed'): 'deleted',

    # deleted: re-apertura para cleanup fallido (caso real: bg task muere post-borrado)
    ('cleanup_failed', 'deleted'): 'deleting',

    # force_delete: desde cualquier estado no-borrado
    ('force_delete', 'provisioning'): 'deleted',
    ('force_delete', 'running'): 'deleted',
    ('force_delete', 'stopped'): 'deleted',
    ('force_delete', 'paused'): 'deleted',  # W6
    ('force_delete', 'deleting'): 'deleted',

    # W7.1: peer_lost - el par federado no responde
    ('peer_lost', 'provisioning'): 'failed',
    ('peer_lost', 'running'): 'failed',
    ('peer_lost', 'stopped'): 'failed',
    ('peer_lost', 'paused'): 'failed',
}

# ─────────────────────────────────────────────────────────────────────────────
# Conjuntos con nombre — reemplazan las definiciones ad hoc del mapa A-11
# ─────────────────────────────────────────────────────────────────────────────

# Estados que cuentan para la cuota del cliente (semántica actual: running + provisioning + paused)
# W6: paused cuenta para cuota (la VM sigue reservada, solo está pausada)
LIVE_FOR_QUOTA: frozenset[str] = frozenset({'running', 'provisioning', 'paused'})

# Estados que ocupan capacidad del nodo: todo menos los terminales (failed ya fue destruida por el rollback)
# W6: paused ocupa capacidad (la VM sigue en memoria del nodo)
OCCUPIES_NODE: frozenset[str] = frozenset({'provisioning', 'running', 'stopped', 'paused', 'deleting'})

# Estados facturables (semántica actual: solo running)
# W6: paused NO es facturable (el dueño está usando la máquina)
BILLABLE: frozenset[str] = frozenset({'running'})

# Estados que permiten SSH al gateway (A-20: excluir deleting)
SSH_REACHABLE: frozenset[str] = frozenset({'provisioning', 'running', 'stopped'})

# Estados terminales (no hay transiciones de salida excepto cleanup_failed de deleted)
TERMINAL: frozenset[str] = frozenset({'deleted', 'failed'})

# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def valid_froms_for_event(event: str) -> frozenset[str]:
    """Estados desde los que un evento es válido."""
    return frozenset(frm for (ev, frm), _ in TRANSITIONS.items() if ev == event)


def to_state_for(event: str, from_status: str) -> str | None:
    """Estado resultante de un evento desde un estado, o None si no es válido."""
    return TRANSITIONS.get((event, from_status))


def utc_now() -> float:
    """Timestamp UTC como epoch (evita mktime que usa TZ local)."""
    return calendar.timegm(time.gmtime())


def parse_utc_datetime(s: str) -> float:
    """Parsea un string 'YYYY-MM-DD HH:MM:SS' como epoch UTC (no local)."""
    try:
        t = time.strptime(s, "%Y-%m-%d %H:%M:%S")
        return calendar.timegm(t)
    except Exception:
        return utc_now()


# ─────────────────────────────────────────────────────────────────────────────
# Transición CAS (compare-and-swap)
# ─────────────────────────────────────────────────────────────────────────────

# Columnas que una transicion puede setear ademas de status (F-1: whitelist;
# status jamas: lo decide la tabla).
EXTRA_COLUMNS = frozenset({"gpu_mapping", "status_reason", "gone_sweep_count"})


def _check_extra(extra_set):
    if not extra_set:
        return
    bad = set(extra_set) - EXTRA_COLUMNS
    if bad:
        raise ValueError(f"extra_set con columnas no permitidas: {sorted(bad)}")


def transition(
    conn,
    *,
    client_id: str,
    kind: str,
    ref_id: str,
    event: str,
    expected: str | list[str] | None = None,
    extra_set: dict | None = None,
    rowid: int | None = None,
) -> bool:
    """Transición atómica de estado con CAS.

    Args:
        conn: Conexión SQLite (ya abierta, con row_factory=Row si se quiere)
        client_id: ID del cliente dueño del recurso
        kind: 'vm' o 'container'
        ref_id: vmid o job_id
        event: Evento a aplicar (debe estar en EVENTS)
        expected: Estado(s) esperado(s) (opcional, para validación extra)
        extra_set: Columnas extra a setear (ej: {'gpu_mapping': None})

    Returns:
        True si la transición se aplicó (1 fila modificada), False si no.

    Raises:
        ValueError: Si el evento no existe o no tiene transiciones válidas.

    La transición es CAS: el UPDATE incluye `AND status IN (...)` con los
    estados válidos para el evento. Si la fila no estaba en ese estado, el
    UPDATE no modifica nada y se devuelve False.
    """
    if event not in EVENTS:
        raise ValueError(f"evento desconocido: {event!r}")
    
    valid_from = valid_froms_for_event(event)
    if not valid_from:
        raise ValueError(f"evento {event!r} no tiene transiciones definidas")
    
    # Validar expected si se especificó
    if expected is not None:
        exp_set = {expected} if isinstance(expected, str) else set(expected)
        if not exp_set.issubset(valid_from):
            invalid = exp_set - valid_from
            raise ValueError(f"expected {invalid} no son from-states válidos para {event!r}")
        valid_from = frozenset(exp_set)
    
    # Construir el UPDATE dinámico: cada from_status puede ir a un to_status diferente
    # Pero en la práctica, para un evento dado, todos los from -> mismo to
    to_states = {TRANSITIONS[(event, frm)] for frm in valid_from}
    if len(to_states) != 1:
        # Caso raro: el mismo evento lleva a diferentes estados según el from.
        # No está en nuestro modelo, pero lo manejamos por robustez.
        raise ValueError(f"evento {event!r} tiene múltiples to-states: {to_states}")
    to_status = to_states.pop()
    
    # Construir SET clause
    set_parts = ["status=?"]
    params = [to_status]
    _check_extra(extra_set)
    if extra_set:
        for col, val in extra_set.items():
            set_parts.append(f"{col}=?")
            params.append(val)
    
    # Construir WHERE clause con CAS
    placeholders = ','.join('?' for _ in valid_from)
    params.extend(valid_from)
    params.extend([client_id, kind, ref_id])
    
    sql = f"""UPDATE resources SET {', '.join(set_parts)}
              WHERE status IN ({placeholders})
              AND client_id=? AND kind=? AND ref_id=?"""
    if rowid is not None:  # sync 02/12: vmids reciclados -> tocar SOLO la fila de este ciclo
        sql += " AND rowid=?"
        params.append(rowid)
    
    cur = conn.execute(sql, params)
    return cur.rowcount > 0


def transition_any_client(
    conn,
    *,
    kind: str,
    ref_id: str,
    event: str,
    expected: str | list[str] | None = None,
    extra_set: dict | None = None,
    rowid: int | None = None,
) -> bool:
    """Igual que transition(), pero sin filtrar por client_id (para admin/reconcile)."""
    if event not in EVENTS:
        raise ValueError(f"evento desconocido: {event!r}")
    
    valid_from = valid_froms_for_event(event)
    if not valid_from:
        raise ValueError(f"evento {event!r} no tiene transiciones definidas")
    
    if expected is not None:
        exp_set = {expected} if isinstance(expected, str) else set(expected)
        if not exp_set.issubset(valid_from):
            invalid = exp_set - valid_from
            raise ValueError(f"expected {invalid} no son from-states válidos para {event!r}")
        valid_from = frozenset(exp_set)
    
    to_states = {TRANSITIONS[(event, frm)] for frm in valid_from}
    if len(to_states) != 1:
        raise ValueError(f"evento {event!r} tiene múltiples to-states: {to_states}")
    to_status = to_states.pop()
    
    set_parts = ["status=?"]
    params = [to_status]
    _check_extra(extra_set)
    if extra_set:
        for col, val in extra_set.items():
            set_parts.append(f"{col}=?")
            params.append(val)
    
    placeholders = ','.join('?' for _ in valid_from)
    params.extend(valid_from)
    params.extend([kind, ref_id])
    
    sql = f"""UPDATE resources SET {', '.join(set_parts)}
              WHERE status IN ({placeholders})
              AND kind=? AND ref_id=?"""
    if rowid is not None:
        sql += " AND rowid=?"
        params.append(rowid)
    
    cur = conn.execute(sql, params)
    return cur.rowcount > 0


# ─────────────────────────────────────────────────────────────────────────────
# SQL helpers para consultas con conjuntos nombrados
# ─────────────────────────────────────────────────────────────────────────────

def sql_in_set(statuses: frozenset[str]) -> str:
    """Genera un fragmento SQL 'status IN (...)' para el conjunto dado."""
    quoted = ','.join(f"'{s}'" for s in sorted(statuses))
    return f"status IN ({quoted})"


def sql_not_in_set(statuses: frozenset[str]) -> str:
    """Genera un fragmento SQL 'status NOT IN (...)' para el conjunto dado."""
    quoted = ','.join(f"'{s}'" for s in sorted(statuses))
    return f"status NOT IN ({quoted})"


# ─── Containers (Nomad) ────────────────────────────────────────────────
# Ciclo chico: running <-> stopped, * -> deleted (terminal). El ledger de
# containers sigue al job de Nomad; la unica regla dura es que 'deleted' no
# se resucita (A-7: un stop concurrente con un delete dejaba un job fantasma).
CONTAINER_STATUSES = ("running", "stopped", "deleted")


def container_set(conn, *, client_id: str, ref_id: str, status: str,
                  cpu: int | None = None, ram_mb: int | None = None) -> bool:
    """CAS: setea status (y opcionalmente cpu/ram) de un container no borrado."""
    if status not in CONTAINER_STATUSES:
        raise ValueError(f"status de container invalido: {status!r}")
    sets, params = ["status=?"], [status]
    if cpu is not None:
        sets.append("cpu=?"); params.append(int(cpu))
    if ram_mb is not None:
        sets.append("ram_mb=?"); params.append(int(ram_mb))
    params += [client_id, ref_id]
    cur = conn.execute(
        f"UPDATE resources SET {', '.join(sets)} "
        "WHERE client_id=? AND ref_id=? AND kind='container' AND status!='deleted'",
        params)
    return cur.rowcount == 1
