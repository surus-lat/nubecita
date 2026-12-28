"""vpc_backend.py — IPAM + renderer de firewall para las VPCs de tenants.

NUBECITA-VPC: cada usuario/cliente tiene su VPC (un /24 del pool 10.21.0.0/16)
con IPs estables para sus services/endpoints. Este módulo es PURO + SQLite:
no habla con FastAPI ni con Nomad, así se puede testear sin prod.

Modelo (decisión de arquitectura 2026-12-27, Moni):
  - Pool de tenants: 10.21.0.0/16, trozado en /24 por tenant.
  - 10.21.0.0/24 reservado a infraestructura (nunca se asigna a tenants).
  - Dentro de cada /24: .1 = gateway (el host), .2-.15 reservados a infra
    (DNS/DHCP futuros), asignables desde .16 en adelante (primera libre).
  - Aislamiento: nftables en el host — intra-VPC allow, inter-VPC deny
    salvo peerings explícitos. El renderer es una función PURA
    (estado DB -> texto nftables); el apply real va detrás de
    VPC_NFT_APPLY=0|1 (default 0 = no aplicar nada).
  - Peering: el dueño de una (o ambas) VPC abre el diálogo hacia otra
    VPC: proto + rango de puertos + dirección + TTL opcional. Revocable.

Coexistencia: las subnets 10.20.x actuales NO las toca este módulo — el
renderer solo genera reglas que matchean saddr/daddr dentro del pool
10.21.0.0/16; todo lo demás sigue con el default del host.
"""
from __future__ import annotations

import ipaddress
import os
import re
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Optional

# ------------------------------------------------------------------ constantes
VPC_POOL = os.environ.get("VPC_POOL", "10.21.0.0/16")
VPC_PREFIX_LEN = int(os.environ.get("VPC_PREFIX_LEN", "24"))
VPC_RESERVED_INFRA_INDEX = 0          # 10.21.0.0/24 = infra, nunca tenant
VPC_HOST_START = 16                   # primera IP asignable dentro del /24
VPC_HOST_END = 253                    # última asignable (.254 gw-alt, .255 bcast)
VPC_GATEWAY_IP = 1
NFT_TABLE = "nubecita_vpc"
NFT_APPLY_ENV = "VPC_NFT_APPLY"       # default "0": renderer sí, apply no
_VALID_PROTOS = {"tcp", "udp", "icmp", "any"}
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{0,38}[a-z0-9]$")


class VpcError(Exception):
    """Error de dominio VPC (mapea a 4xx en la capa API)."""


# ------------------------------------------------------------------ schema
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS vpcs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  client_id TEXT NOT NULL,                 -- username del tenant (users.username)
  name TEXT NOT NULL,                      -- único por cliente
  cidr TEXT NOT NULL UNIQUE,               -- ej: 10.21.5.0/24
  gateway_ip TEXT NOT NULL,                -- ej: 10.21.5.1
  created_at TEXT DEFAULT (datetime('now')),
  UNIQUE (client_id, name)
);
CREATE TABLE IF NOT EXISTS vpc_ips (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  vpc_id INTEGER NOT NULL REFERENCES vpcs(id),
  ip TEXT NOT NULL UNIQUE,                 -- globalmente única (pool entero)
  name TEXT,                               -- nombre legible del recurso
  resource_kind TEXT NOT NULL DEFAULT 'manual',  -- vm|service|endpoint|manual
  resource_id TEXT,                        -- job_id / vmid / endpoint id
  state TEXT NOT NULL DEFAULT 'leased',    -- leased|reserved|free
  created_at TEXT DEFAULT (datetime('now')),
  UNIQUE (vpc_id, name),
  UNIQUE (vpc_id, ip)
);
CREATE TABLE IF NOT EXISTS vpc_peerings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  vpc_src INTEGER NOT NULL REFERENCES vpcs(id),
  vpc_dst INTEGER NOT NULL REFERENCES vpcs(id),
  proto TEXT NOT NULL DEFAULT 'tcp',       -- tcp|udp|icmp|any
  port_from INTEGER NOT NULL DEFAULT 0,
  port_to INTEGER NOT NULL DEFAULT 65535,
  direction TEXT NOT NULL DEFAULT 'src_to_dst',  -- src_to_dst|bidirectional
  ttl_hours INTEGER,                       -- NULL = sin vencimiento
  expires_at TEXT,                         -- datetime UTC de vencimiento
  creado_por TEXT NOT NULL,                -- username que abrió el peering
  created_at TEXT DEFAULT (datetime('now')),
  UNIQUE (vpc_src, vpc_dst, proto, port_from, port_to, direction)
);
"""


def init_schema(conn: sqlite3.Connection) -> None:
    """Idempotente: crea las tablas VPC si no existen."""
    conn.executescript(SCHEMA_SQL)
    conn.commit()


# ------------------------------------------------------------------ helpers de red
def pool_net() -> ipaddress.IPv4Network:
    return ipaddress.ip_network(VPC_POOL)


def subnet_for_index(index: int) -> str:
    net = pool_net()
    blocks = net.subnets(new_prefix=VPC_PREFIX_LEN)
    # index absoluto dentro del pool (0 = bloque reservado a infra)
    for i, sub in enumerate(blocks):
        if i == index:
            return str(sub)
    raise VpcError(f"índice {index} fuera del pool {VPC_POOL}")


def index_of_subnet(cidr: str) -> Optional[int]:
    net = ipaddress.ip_network(cidr)
    if net.prefixlen != VPC_PREFIX_LEN or not net.subnet_of(pool_net()):
        return None
    pool = pool_net()
    for i, sub in enumerate(pool.subnets(new_prefix=VPC_PREFIX_LEN)):
        if sub == net:
            return i
    return None


def validate_cidr(cidr: str) -> ipaddress.IPv4Network:
    """Valida que la CIDR pedida sea un bloque /24 dentro del pool y no
    esté reservada a infra."""
    try:
        net = ipaddress.ip_network(cidr, strict=True)
    except ValueError as e:
        raise VpcError(f"CIDR inválida: {cidr}") from e
    if net.version != 4 or net.prefixlen != VPC_PREFIX_LEN or not net.subnet_of(pool_net()):
        raise VpcError(f"la CIDR {cidr} debe ser /{VPC_PREFIX_LEN} dentro de {VPC_POOL}")
    if index_of_subnet(cidr) == VPC_RESERVED_INFRA_INDEX:
        raise VpcError("10.21.0.0/24 está reservado a infraestructura")
    return net


def cidrs_overlap(a: str, b: str) -> bool:
    na, nb = ipaddress.ip_network(a), ipaddress.ip_network(b)
    return na.overlaps(nb)


def ip_in_vpc(ip: str, cidr: str) -> bool:
    return ipaddress.ip_address(ip) in ipaddress.ip_network(cidr)


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# ------------------------------------------------------------------ IPAM (transaccional)
def allocate_next_free_index(conn: sqlite3.Connection) -> int:
    """Primera subnet /24 del pool libre (empezando en 1: el 0 es infra)."""
    taken = {r[0] for r in conn.execute("SELECT cidr FROM vpcs").fetchall()}
    pool = pool_net()
    for i, sub in enumerate(pool.subnets(new_prefix=VPC_PREFIX_LEN)):
        if i == VPC_RESERVED_INFRA_INDEX:
            continue
        if str(sub) not in taken:
            return i
    raise VpcError("pool de tenants agotado")


def create_vpc(conn: sqlite3.Connection, client_id: str, name: str,
               cidr: Optional[str] = None) -> dict:
    """Alta de VPC para un tenant. cidr=None => primera libre del pool.
    Transaccional: no solapa subnets (UNIQUE + chequeo explícito)."""
    if not _NAME_RE.match(name or ""):
        raise VpcError("nombre inválido: [a-z0-9-], 2-40 chars")
    with conn:  # BEGIN IMMEDIATE implícito por context manager de sqlite3
        conn.execute("BEGIN IMMEDIATE")
        if cidr is None:
            cidr = subnet_for_index(allocate_next_free_index(conn))
        else:
            validate_cidr(cidr)
            clash = conn.execute("SELECT client_id, name FROM vpcs WHERE cidr=?",
                                 (cidr,)).fetchone()
            if clash:
                raise VpcError(f"la subnet {cidr} ya la tiene {clash[0]}/{clash[1]}")
        for other in conn.execute("SELECT cidr FROM vpcs").fetchall():
            if cidrs_overlap(cidr, other[0]):
                raise VpcError(f"solapa con {other[0]}")
        net = ipaddress.ip_network(cidr)
        gw = str(next(net.hosts()))
        cur = conn.execute(
            "INSERT INTO vpcs (client_id, name, cidr, gateway_ip) VALUES (?,?,?,?)",
            (client_id, name, cidr, gw))
        # fila reservada del gateway (no reasignable por IPAM)
        conn.execute(
            "INSERT INTO vpc_ips (vpc_id, ip, name, resource_kind, state) VALUES (?,?,?,?,?)",
            (cur.lastrowid, gw, "gateway", "manual", "reserved"))
        row = conn.execute("SELECT id, client_id, name, cidr, gateway_ip FROM vpcs WHERE id=?",
                           (cur.lastrowid,)).fetchone()
    return dict(id=row[0], client_id=row[1], name=row[2], cidr=row[3], gateway_ip=row[4])


DEFAULT_VPC_NAME = "default"


def ensure_default_vpc(conn: sqlite3.Connection, client_id: str) -> Optional[dict]:
    """NUBECITA-VPC: VPC 'default' por tenant, idempotente (como una VM que nace en una red).
    Devuelve la VPC; None si el IPAM se agotó (best-effort: no bloquea el flujo de alta)."""
    row = conn.execute(
        "SELECT id, client_id, name, cidr, gateway_ip FROM vpcs WHERE client_id=? AND name=?",
        (client_id, DEFAULT_VPC_NAME)).fetchone()
    if row:
        return dict(id=row[0], client_id=row[1], name=row[2], cidr=row[3], gateway_ip=row[4])
    try:
        return create_vpc(conn, client_id, DEFAULT_VPC_NAME)
    except VpcError:
        return None


def delete_vpc(conn: sqlite3.Connection, vpc_id: int) -> bool:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM vpcs WHERE id=?", (vpc_id,)).fetchone():
            return False
        conn.execute("DELETE FROM vpc_peerings WHERE vpc_src=? OR vpc_dst=?", (vpc_id, vpc_id))
        conn.execute("DELETE FROM vpc_ips WHERE vpc_id=?", (vpc_id,))
        conn.execute("DELETE FROM vpcs WHERE id=?", (vpc_id,))
    return True


def next_free_ip(conn: sqlite3.Connection, vpc_id: int) -> str:
    """Primera IP libre DENTRO de la VPC (desde VPC_HOST_START)."""
    row = conn.execute("SELECT cidr FROM vpcs WHERE id=?", (vpc_id,)).fetchone()
    if not row:
        raise VpcError(f"vpc {vpc_id} no existe")
    net = ipaddress.ip_network(row[0])
    taken = {r[0] for r in conn.execute(
        "SELECT ip FROM vpc_ips WHERE vpc_id=?", (vpc_id,)).fetchall()}
    for host in net.hosts():
        ip = str(host)
        octet = int(ip.rsplit(".", 1)[1])
        if octet < VPC_HOST_START or octet > VPC_HOST_END:
            continue
        if ip not in taken:
            return ip
    raise VpcError(f"VPC {row[0]} sin IPs libres")


def reserve_ip(conn: sqlite3.Connection, vpc_id: int, ip: str,
               name: Optional[str] = None, resource_kind: str = "manual",
               resource_id: Optional[str] = None,
               state: str = "leased") -> dict:
    """Reserva/asigna una IP ESCRITA A MANO dentro de la VPC (modelo AWS:
    el tenant es dueño de su address space). Transaccional: falla si la IP
    está fuera del rango, ya tomada, o el nombre ya existe en la VPC."""
    if state not in ("leased", "reserved"):
        raise VpcError("state inválido")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT cidr FROM vpcs WHERE id=?", (vpc_id,)).fetchone()
        if not row:
            raise VpcError(f"vpc {vpc_id} no existe")
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError as e:
            raise VpcError(f"IP inválida: {ip}") from e
        net = ipaddress.ip_network(row[0])
        if addr.version != 4 or addr not in net:
            raise VpcError(f"{ip} está fuera de {row[0]}")
        octet = int(ip.rsplit(".", 1)[1])
        if octet < VPC_HOST_START or octet > VPC_HOST_END:
            raise VpcError(f"{ip} reservada a infraestructura de la VPC")
        taken = conn.execute("SELECT 1 FROM vpc_ips WHERE ip=?", (ip,)).fetchone()
        if taken:
            raise VpcError(f"{ip} ya está asignada (globalmente)")
        if name:
            dup = conn.execute("SELECT 1 FROM vpc_ips WHERE vpc_id=? AND name=?",
                               (vpc_id, name)).fetchone()
            if dup:
                raise VpcError(f"el nombre '{name}' ya existe en esta VPC")
        cur = conn.execute(
            "INSERT INTO vpc_ips (vpc_id, ip, name, resource_kind, resource_id, state) "
            "VALUES (?,?,?,?,?,?)",
            (vpc_id, ip, name, resource_kind, resource_id, state))
        return {"id": cur.lastrowid, "vpc_id": vpc_id, "ip": ip, "name": name,
                "resource_kind": resource_kind, "resource_id": resource_id, "state": state}


def allocate_ip(conn: sqlite3.Connection, vpc_id: int,
                name: Optional[str] = None, resource_kind: str = "service",
                resource_id: Optional[str] = None) -> dict:
    """Asigna la próxima IP libre de la VPC (primera disponible)."""
    return reserve_ip(conn, vpc_id, next_free_ip(conn, vpc_id), name=name,
                      resource_kind=resource_kind, resource_id=resource_id)


def release_ip(conn: sqlite3.Connection, ip: str) -> bool:
    """Libera una lease. Las filas 'reserved' (gateway/infra) NO se liberan."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT state FROM vpc_ips WHERE ip=?", (ip,)).fetchone()
        if not row:
            return False
        if row[0] == "reserved":
            raise VpcError(f"{ip} está reservada a infraestructura — no se libera")
        conn.execute("DELETE FROM vpc_ips WHERE ip=?", (ip,))
    return True


def list_ips(conn: sqlite3.Connection, vpc_id: Optional[int] = None) -> list[dict]:
    q = ("SELECT v.id, v.client_id, v.name AS vpc_name, v.cidr, i.ip, i.name, "
         "i.resource_kind, i.resource_id, i.state FROM vpc_ips i "
         "JOIN vpcs v ON v.id=i.vpc_id")
    args: tuple = ()
    if vpc_id is not None:
        q += " WHERE v.id=?"
        args = (vpc_id,)
    return [dict(zip(("id", "client_id", "vpc_name", "cidr", "ip", "name",
                      "resource_kind", "resource_id", "state"), r))
            for r in conn.execute(q + " ORDER BY i.ip", args).fetchall()]


def list_vpcs(conn: sqlite3.Connection, client_id: Optional[str] = None) -> list[dict]:
    q = "SELECT id, client_id, name, cidr, gateway_ip, created_at FROM vpcs"
    args: tuple = ()
    if client_id is not None:
        q += " WHERE client_id=?"
        args = (client_id,)
    return [dict(zip(("id", "client_id", "name", "cidr", "gateway_ip", "created_at"), r))
            for r in conn.execute(q + " ORDER BY id", args).fetchall()]


# ------------------------------------------------------------------ peerings
def add_peering(conn: sqlite3.Connection, vpc_src: int, vpc_dst: int,
                proto: str = "tcp", port_from: int = 0, port_to: int = 65535,
                direction: str = "src_to_dst", ttl_hours: Optional[int] = None,
                creado_por: str = "") -> dict:
    """Abre comunicación explícita entre dos VPCs. Validaciones: sin loop
    (src != dst), las VPCs existen, proto válido, rango de puertos coherente,
    TTL opcional => expires_at."""
    proto = (proto or "").lower()
    if proto not in _VALID_PROTOS:
        raise VpcError(f"proto inválido: {proto} (usar {'|'.join(sorted(_VALID_PROTOS))})")
    if direction not in ("src_to_dst", "bidirectional"):
        raise VpcError("direction inválida (src_to_dst|bidirectional)")
    if proto != "icmp" and not (0 <= port_from <= 65535 and 0 <= port_to <= 65535
                                and port_from <= port_to):
        raise VpcError("rango de puertos inválido")
    if ttl_hours is not None and ttl_hours <= 0:
        raise VpcError("ttl_hours debe ser > 0")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        vpcs = {r[0]: dict(zip(("id", "client_id", "name", "cidr"), r))
                for r in conn.execute(
                    "SELECT id, client_id, name, cidr FROM vpcs WHERE id IN (?,?)",
                    (vpc_src, vpc_dst)).fetchall()}
        if vpc_src not in vpcs or vpc_dst not in vpcs:
            raise VpcError("vpc origen/destino inexistente")
        if vpc_src == vpc_dst:
            raise VpcError("peering consigo misma (loop) — intra-VPC ya está permitido")
        expires_at = None
        if ttl_hours:
            expires_at = (datetime.now(timezone.utc)
                          + timedelta(hours=ttl_hours)).strftime("%Y-%m-%d %H:%M:%S")
        try:
            cur = conn.execute(
                "INSERT INTO vpc_peerings (vpc_src, vpc_dst, proto, port_from, port_to, "
                "direction, ttl_hours, expires_at, creado_por) VALUES (?,?,?,?,?,?,?,?,?)",
                (vpc_src, vpc_dst, proto, port_from, port_to, direction,
                 ttl_hours, expires_at, creado_por))
        except sqlite3.IntegrityError:
            raise VpcError("ese peering ya existe") from None
        return {"id": cur.lastrowid, "vpc_src": vpc_src, "vpc_dst": vpc_dst,
                "proto": proto, "port_from": port_from, "port_to": port_to,
                "direction": direction, "ttl_hours": ttl_hours,
                "expires_at": expires_at, "creado_por": creado_por}


def revoke_peering(conn: sqlite3.Connection, peering_id: int) -> bool:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("DELETE FROM vpc_peerings WHERE id=?", (peering_id,))
    return cur.rowcount > 0


def active_peerings(conn: sqlite3.Connection, now: Optional[str] = None) -> list[dict]:
    """Peerings vigentes (excluye vencidos por TTL)."""
    now = now or _now_utc()
    rows = conn.execute(
        "SELECT p.id, p.proto, p.port_from, p.port_to, p.direction, p.expires_at, "
        "a.cidr AS src_cidr, b.cidr AS dst_cidr FROM vpc_peerings p "
        "JOIN vpcs a ON a.id=p.vpc_src JOIN vpcs b ON b.id=p.vpc_dst "
        "WHERE p.expires_at IS NULL OR p.expires_at > ?", (now,)).fetchall()
    return [dict(zip(("id", "proto", "port_from", "port_to", "direction",
                      "expires_at", "src_cidr", "dst_cidr"), r)) for r in rows]


# ------------------------------------------------------------------ renderer nftables (FUNCIÓN PURA)
def render_nftables(vpcs: list[dict], peerings: list[dict],
                    table_name: str = NFT_TABLE) -> str:
    """Estado DB -> texto nftables. Puro: no toca DB ni subprocess.

    Reglas: (1) intra-VPC allow (saddr y daddr en el mismo /24);
    (2) inter-VPC deny por default; (3) por cada peering vigente, accept con
    proto+rango de puertos y la dirección pedida. Solo matchea dentro del
    pool 10.21.0.0/16: el resto del tráfico del host no se toca.
    """
    lines: list[str] = [f"table inet {table_name} {{", "  chain nubecita_fwd {",
                        "    type filter hook forward priority filter + 1; policy accept;"]
    cidrs = sorted({v["cidr"] for v in vpcs})
    if not cidrs:
        lines.append("    comment \"sin VPCs: ruleset vacío\"")
    # intra-VPC
    for cidr in cidrs:
        lines.append(f"    ip saddr {cidr} ip daddr {cidr} accept  # intra {cidr}")
    # inter-VPC: pair ordering estable. Por dirección: accepts del peering
    # primero y DESPUÉS drop del resto (first-match en nft => todo lo que no
    # matchee un peering queda caído: default deny).
    for i, a in enumerate(cidrs):
        for b in cidrs:
            if a >= b:
                continue
            for src, dst in ((a, b), (b, a)):
                allowed = [p for p in peerings if _peering_covers(p, src, dst)]
                for p in allowed:
                    _emit_accept(lines, p, src, dst)
                lines.append(f"    ip saddr {src} ip daddr {dst} drop  # sin peering {src}->{dst}")
    lines += ["  }", "}"]
    return "\n".join(lines) + "\n"


def _peering_covers(p: dict, src: str, dst: str) -> bool:
    """Un peering cubre el sentido src->dst si fue creado en ese sentido o
    es bidirectional (cubre ambos sentidos)."""
    if (p["src_cidr"], p["dst_cidr"]) == (src, dst):
        return True
    return (p["src_cidr"], p["dst_cidr"]) == (dst, src) and p["direction"] == "bidirectional"


def _emit_accept(lines: list[str], p: dict, src: str, dst: str) -> None:
    proto = p["proto"]
    if proto == "any":
        match = f"ip saddr {src} ip daddr {dst}"
    elif proto == "icmp":
        match = f"ip saddr {src} ip daddr {dst} icmp type echo-request"
    else:
        lo, hi = int(p["port_from"] or 0), int(p["port_to"] if p["port_to"] is not None else 65535)
        if lo == hi:
            dport = str(lo)
        else:
            dport = f"{lo}-{hi}"
        match = f"ip saddr {src} ip daddr {dst} {proto} dport {dport}"
    lines.append(f"    {match} accept  # peering {p['src_cidr']}->{p['dst_cidr']}")


def render_from_conn(conn: sqlite3.Connection, table_name: str = NFT_TABLE) -> str:
    """Helper DB->renderer: arma el estado desde SQLite y renderiza."""
    vpcs = [dict(id=r[0], cidr=r[1]) for r in
            conn.execute("SELECT id, cidr FROM vpcs").fetchall()]
    return render_nftables(vpcs, active_peerings(conn), table_name=table_name)


# ------------------------------------------------------------------ apply (gated por env)
def nft_apply_enabled() -> bool:
    return os.environ.get(NFT_APPLY_ENV, "0") == "1"


def apply_ruleset(text: str) -> dict:
    """Aplica el ruleset con `nft -f -`. Default NO aplica (VPC_NFT_APPLY=0).
    Devuelve {applied, reason|stdout}. NUNCA reemplaza el config del host:
    vive en su propia table inet y se puede borrar con `nft delete table`.
    """
    if not nft_apply_enabled():
        return {"applied": False, "reason": f"{NFT_APPLY_ENV} != 1 (dry-run)"}
    try:
        proc = subprocess.run(["nft", "-f", "-"], input=text, text=True,
                              capture_output=True, timeout=30)
    except FileNotFoundError:
        return {"applied": False, "reason": "nft no está instalado"}
    except subprocess.TimeoutExpired:
        return {"applied": False, "reason": "nft timeout"}
    if proc.returncode != 0:
        return {"applied": False, "reason": f"nft rc={proc.returncode}: {proc.stderr.strip()[:300]}"}
    return {"applied": True, "stdout": proc.stdout}