"""Drivers de backends de nubecita (W2).

Este paquete abstrae los backends de hipervisores detrás de una interfaz
común (Protocol NodeDriver). app.py usa drivers.driver_for(node_id) para
obtener el driver de cada nodo y ejecutar operaciones sobre él.

Implementaciones:
- ProxmoxDriver: Proxmox VE (actual producción, nodo pve-1)
- HarvesterProvider: KubeVirt vía Harvester (IMPLEMENTED=False)
- FakeDriver: para tests (W3+)

Extensibilidad (W5+):
- El agente multi-OS implementará NodeDriver y se registrará en el registry
- La federación (W7) también usará NodeDriver
"""
from .base import NodeDriver, Capabilities, DriverError
from .registry import driver_for, register_driver_class

__all__ = ["NodeDriver", "Capabilities", "DriverError", "driver_for", "register_driver_class"]
