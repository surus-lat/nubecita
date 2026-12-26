import calendar
import time
from typing import Literal, get_args

Status = Literal['provisioning', 'running', 'stopped', 'paused', 'deleting', 'deleted', 'failed']
STATUSES: tuple[str, ...] = get_args(Status)

Event = Literal[
    'provision_ok', 'provision_fail', 'start', 'stop', 'billing_stop',
    'suspend', 'resume', 'delete_request', 'delete_complete', 'force_delete',
    'gone_from_backend', 'cleanup_failed', 'peer_lost',
]
EVENTS: tuple[str, ...] = get_args(Event)

# (event, from_status) -> to_status; 'failed' es terminal
TRANSITIONS: dict[tuple[str, str], str] = {
    ('provision_ok', 'provisioning'): 'running',
    ('provision_fail', 'provisioning'): 'failed',
    ('delete_request', 'provisioning'): 'deleting',
    ('stop', 'running'): 'stopped',
    ('billing_stop', 'running'): 'stopped',
    ('suspend', 'running'): 'paused',
    ('delete_request', 'running'): 'deleting',
    ('gone_from_backend', 'running'): 'deleted',
    ('start', 'stopped'): 'running',
    ('delete_request', 'stopped'): 'deleting',
    ('resume', 'paused'): 'running',
    ('delete_request', 'paused'): 'deleting',
    ('delete_complete', 'deleting'): 'deleted',
    ('force_delete', 'failed'): 'deleted',
    ('cleanup_failed', 'deleted'): 'deleting',
    ('force_delete', 'provisioning'): 'deleted',
    ('force_delete', 'running'): 'deleted',
    ('force_delete', 'stopped'): 'deleted',
    ('force_delete', 'paused'): 'deleted',
    ('force_delete', 'deleting'): 'deleted',
    ('peer_lost', 'provisioning'): 'failed',
    ('peer_lost', 'running'): 'failed',
    ('peer_lost', 'stopped'): 'failed',
    ('peer_lost', 'paused'): 'failed',
}

LIVE_FOR_QUOTA: frozenset[str] = frozenset({'running', 'provisioning', 'paused'})
OCCUPIES_NODE: frozenset[str] = frozenset({'provisioning', 'running', 'stopped', 'paused', 'deleting'})
BILLABLE: frozenset[str] = frozenset({'running'})
SSH_REACHABLE: frozenset[str] = frozenset({'provisioning', 'running', 'stopped'})
TERMINAL: frozenset[str] = frozenset({'deleted', 'failed'})


def valid_froms_for_event(event: str) -> frozenset[str]:
    return frozenset(frm for (ev, frm), _ in TRANSITIONS.items() if ev == event)


def to_state_for(event: str, from_status: str) -> str | None:
    return TRANSITIONS.get((event, from_status))


def utc_now() -> float:
    return calendar.timegm(time.gmtime())


def parse_utc_datetime(s: str) -> float:
    try:
        t = time.strptime(s, "%Y-%m-%d %H:%M:%S")
        return calendar.timegm(t)
    except Exception:
        return utc_now()


EXTRA_COLUMNS = frozenset({"gpu_mapping", "status_reason", "gone_sweep_count"})


def _check_extra(extra_set):
    if not extra_set:
        return
    bad = set(extra_set) - EXTRA_COLUMNS
    if bad:
        raise ValueError(f"extra_set con columnas no permitidas: {sorted(bad)}")


def _resolve(event, expected):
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
    return valid_from, to_states.pop()


def _cas_update(conn, to_status, valid_from, extra_set, rowid, where, tail):
    _check_extra(extra_set)
    set_parts, params = ["status=?"], [to_status]
    for col, val in (extra_set or {}).items():
        set_parts.append(f"{col}=?")
        params.append(val)
    placeholders = ','.join('?' for _ in valid_from)
    params.extend(valid_from)
    params.extend(tail)
    sql = f"UPDATE resources SET {', '.join(set_parts)} WHERE status IN ({placeholders}) AND {where}"
    if rowid is not None:  # vmids reciclados: tocar SOLO la fila de este ciclo
        sql += " AND rowid=?"
        params.append(rowid)
    return conn.execute(sql, params).rowcount > 0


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
    valid_from, to_status = _resolve(event, expected)
    return _cas_update(conn, to_status, valid_from, extra_set, rowid,
                       "client_id=? AND kind=? AND ref_id=?", [client_id, kind, ref_id])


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
    valid_from, to_status = _resolve(event, expected)
    return _cas_update(conn, to_status, valid_from, extra_set, rowid,
                       "kind=? AND ref_id=?", [kind, ref_id])


def sql_in_set(statuses: frozenset[str]) -> str:
    quoted = ','.join(f"'{s}'" for s in sorted(statuses))
    return f"status IN ({quoted})"


def sql_not_in_set(statuses: frozenset[str]) -> str:
    quoted = ','.join(f"'{s}'" for s in sorted(statuses))
    return f"status NOT IN ({quoted})"


# Ciclo de container: running <-> stopped, * -> deleted; 'deleted' no se resucita
CONTAINER_STATUSES = ("running", "stopped", "deleted")


def container_set(conn, *, client_id: str, ref_id: str, status: str,
                  cpu: int | None = None, ram_mb: int | None = None) -> bool:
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