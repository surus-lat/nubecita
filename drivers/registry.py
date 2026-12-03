"""Registry de drivers por node_id (W2).

driver_for(node_row) devuelve el NodeDriver adecuado según el backend
del nodo (nodes.kind o columna equivalente).

El registry cachea drivers por node_id para evitar crear instancias
repetidas (los drivers son stateless excepto por la config del nodo).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .base import NodeDriver

# Cache de drivers por node_id
_driver_cache: dict[str, "NodeDriver"] = {}

# Registry de clases de driver por kind
_driver_classes: dict[str, type] = {}


def register_driver_class(kind: str, cls: type) -> None:
    """Registra una clase de driver para un kind de backend.
    
    Uso:
        from drivers.registry import register_driver_class
        register_driver_class("pve", ProxmoxDriver)
    """
    _driver_classes[kind] = cls


def driver_for(node_row: dict, default_kind: str = "pve") -> "NodeDriver":
    """Devuelve el driver para un nodo (cachea por node_id).
    
    node_row: fila de la tabla nodes (dict con id, kind, endpoint, ...)
    default_kind: kind a usar si la fila no tiene uno (migración)
    
    Returns: instancia de NodeDriver adecuada al kind del nodo
    Raises: ValueError si el kind no tiene driver registrado
    """
    node_id = node_row.get("id", "pve-1")
    
    # Cachear por node_id (invalidar si cambia el kind)
    cached = _driver_cache.get(node_id)
    kind = node_row.get("kind") or node_row.get("backend") or default_kind
    if cached is not None:
        # Verificar que el kind no cambió
        if getattr(cached, "kind", None) == kind:
            return cached
    
    # Crear nuevo driver
    cls = _driver_classes.get(kind)
    if cls is None:
        raise ValueError(f"kind de nodo desconocido: {kind} (registrados: {list(_driver_classes)})")
    
    driver = cls(node_row)
    _driver_cache[node_id] = driver
    return driver


def clear_cache() -> None:
    """Limpia la cache de drivers (para tests)."""
    _driver_cache.clear()


def get_cached_driver(node_id: str) -> "NodeDriver | None":
    """Obtiene un driver cacheado (para tests/debug)."""
    return _driver_cache.get(node_id)


# ─── Inicialización: registrar drivers conocidos ──────────────────────────

def _init_drivers():
    """Registra los drivers conocidos."""
    # Import local para evitar ciclos
    from .proxmox import ProxmoxDriver
    register_driver_class("pve", ProxmoxDriver)

    # FakeDriver para tests
    from .fake import FakeDriver
    register_driver_class("fake", FakeDriver)

    # W5: AgentDriver para nodos tipo 'agent'
    from .agent import AgentDriver
    register_driver_class("agent", AgentDriver)

    # HarvesterProvider se registra desde app.py (tiene IMPLEMENTED=False)

    # W7: FederatedDriver para nodos tipo 'federated' (peers de otras nubecitas)
    from .federated import FederatedDriver
    register_driver_class("federated", FederatedDriver)

    # Issue #15: IncusDriver (Incus 7.0 LTS, Apache-2.0)
    from .incus import IncusDriver
    register_driver_class("incus", IncusDriver)

_init_drivers()
