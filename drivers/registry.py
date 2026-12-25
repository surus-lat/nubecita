from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .base import NodeDriver

_driver_cache: dict[str, "NodeDriver"] = {}
_driver_classes: dict[str, type] = {}


def register_driver_class(kind: str, cls: type) -> None:
    _driver_classes[kind] = cls


def driver_for(node_row: dict, default_kind: str = "pve") -> "NodeDriver":
    node_id = node_row.get("id", "pve-1")

    cached = _driver_cache.get(node_id)
    kind = node_row.get("kind") or node_row.get("backend") or default_kind
    if cached is not None:
        if getattr(cached, "kind", None) == kind:
            return cached

    cls = _driver_classes.get(kind)
    if cls is None:
        raise ValueError(f"kind de nodo desconocido: {kind} (registrados: {list(_driver_classes)})")

    driver = cls(node_row)
    _driver_cache[node_id] = driver
    return driver


def clear_cache() -> None:
    _driver_cache.clear()


def get_cached_driver(node_id: str) -> "NodeDriver | None":
    return _driver_cache.get(node_id)


def _init_drivers():
    # Imports locales para evitar ciclos
    from .proxmox import ProxmoxDriver
    register_driver_class("pve", ProxmoxDriver)

    from .fake import FakeDriver
    register_driver_class("fake", FakeDriver)

    from .agent import AgentDriver
    register_driver_class("agent", AgentDriver)

    # HarvesterProvider se registra desde app.py (tiene IMPLEMENTED=False)

    from .federated import FederatedDriver
    register_driver_class("federated", FederatedDriver)

    from .incus import IncusDriver
    register_driver_class("incus", IncusDriver)


_init_drivers()