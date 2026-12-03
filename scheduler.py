"""Scheduler de placement de nubecita.

Principio de UX: el usuario pide recursos (cpu, ram, disco, gpu opcional) y
nunca elige nodo. Este modulo decide DONDE nace el recurso.

Modulo puro: no toca DB, red ni FastAPI. app.py arma los candidatos (filas de
`nodes` + asignado del ledger) y llama a `schedule()`. Asi se testea sin
levantar la app (test_scheduler.py).

Dos etapas:
  1. Filtros duros: el nodo PUEDE alojar el pedido.
  2. Score: entre los que pueden, el MEJOR (menor tupla gana).

Labels por nodo (nodes.labels_json, todas opcionales):
  class  = dedicated (default) | shared   -> shared = PC con duenio (aula,
           workstation); solo recibe pedidos interrumpibles.
  origin = local (default) | federated    -> federated = capacidad de otra
           nubecita; se usa solo si no hay lugar local.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Optional

# Ratio de ocupacion asumido para nodos sin capacidad declarada (legacy pve-1
# con capacity_* NULL). Neutro: ni gana siempre ni pierde siempre.
UNKNOWN_CAPACITY_RATIO = 0.5


@dataclass(frozen=True)
class Request:
    cpu: int
    ram_mb: int
    disk_gb: int
    gpu: bool = False
    gpu_model: str = ""
    interruptible: bool = False
    min_compute_cap: str = ""


def _parse_cc(val: str) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in str(val).strip().split(".") if x.isdigit())
    except Exception:
        return ()


@dataclass
class Candidate:
    node: dict                       # fila de `nodes` (dict)
    assigned: dict                   # {"cpu","ram_mb","disk_gb"} del ledger
    implemented: bool = True         # el provider del kind esta operativo
    free_gpus: Optional[int] = None  # None = desconocido (lo resuelve el claim)
    labels: dict = field(default_factory=dict)


@dataclass
class Decision:
    node: Optional[dict]
    rejected: list                   # [(node_id, motivo)] para debug/admin
    score: Optional[tuple] = None


class NoNodeAvailable(Exception):
    """status_code: 503 si no hay nodos operativos, 409 si los hay pero
    ninguno tiene lugar para el pedido."""

    def __init__(self, status_code: int, detail: str, rejected: list):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.rejected = rejected


_CAP_FIELDS = (("cpu", "capacity_cpu", "CPU"),
               ("ram_mb", "capacity_ram_mb", "RAM"),
               ("disk_gb", "capacity_disk_gb", "disco"))


def _want(req: Request, key: str) -> int:
    return {"cpu": req.cpu, "ram_mb": req.ram_mb, "disk_gb": req.disk_gb}[key]


def hard_filter(c: Candidate, req: Request) -> Optional[str]:
    """None si el nodo puede alojar el pedido; si no, el motivo."""
    n = c.node
    if n.get("status") != "online":
        return f"status {n.get('status')}"
    if not c.implemented:
        return f"provider {n.get('kind')} no operativo"
    # W7: nodos federados (origin=federated) solo reciben pedidos interrumpibles
    if c.labels.get("origin") == "federated" and not req.interruptible:
        return "nodo federado: solo pedidos interrumpibles"
    if c.labels.get("class", "dedicated") == "shared" and not req.interruptible:
        return "nodo compartido: solo pedidos interrumpibles"
    for key, cap_col, label in _CAP_FIELDS:
        cap = n.get(cap_col)
        if cap is not None and (c.assigned.get(key) or 0) + _want(req, key) > cap:
            return f"sin capacidad {label} en el nodo {n.get('id')}"
    if req.gpu and c.free_gpus is not None and c.free_gpus < 1:
        return f"sin GPU libre en el nodo {n.get('id')}"
    if req.gpu and req.min_compute_cap:
        node_cc = _parse_cc(str(c.labels.get("gpu_compute_cap") or ""))
        need_cc = _parse_cc(req.min_compute_cap)
        if need_cc and (not node_cc or node_cc < need_cc):
            return f"compute capability GPU insuficiente en {n.get('id')} (req >= {req.min_compute_cap})"
    return None


def _ratio(c: Candidate, req: Request) -> float:
    """Ocupacion maxima (cpu/ram/disco) que tendria el nodo tras el pedido."""
    ratios = []
    for key, cap_col, _ in _CAP_FIELDS:
        cap = c.node.get(cap_col)
        if cap:
            ratios.append(((c.assigned.get(key) or 0) + _want(req, key)) / cap)
    return max(ratios) if ratios else UNKNOWN_CAPACITY_RATIO


def score(c: Candidate, req: Request) -> tuple:
    """Menor es mejor. Orden de prioridad:
      1. capacidad propia antes que federada
      2. nodo dedicado antes que compartido (no interrumpir al pedido)
      3. si NO pide GPU, preferir nodos sin GPU (no gastar GPUs en CPU-only)
      4. menor ocupacion tras el placement (balanceo)
      5. id (desempate estable)
    """
    federated = c.labels.get("origin", "local") == "federated"
    shared = c.labels.get("class", "dedicated") == "shared"
    has_gpu = bool(c.node.get("gpus")) or bool(c.free_gpus)
    wastes_gpu = (not req.gpu) and has_gpu
    return (int(federated), int(shared), int(wastes_gpu),
            round(_ratio(c, req), 4), str(c.node.get("id")))


def schedule(cands: Iterable[Candidate], req: Request) -> Decision:
    cands = list(cands)
    rejected, ok = [], []
    for c in cands:
        why = hard_filter(c, req)
        if why:
            rejected.append((c.node.get("id"), why))
        else:
            ok.append(c)
    if not ok:
        operational = [c for c in cands
                       if c.node.get("status") == "online" and c.implemented]
        if not operational:
            raise NoNodeAvailable(503, "no hay nodos operativos en el cloud", rejected)
        # Mismo mensaje que el _capacity_check historico cuando hay un solo
        # nodo: el front ya muestra ese texto.
        detail = rejected[0][1] if len(rejected) == 1 else (
            "ningun nodo tiene lugar para este pedido: "
            + "; ".join(f"{nid}: {why}" for nid, why in rejected))
        raise NoNodeAvailable(409, detail, rejected)
    best = min(ok, key=lambda c: score(c, req))
    return Decision(node=best.node, rejected=rejected, score=score(best, req))
