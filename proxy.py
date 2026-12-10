#!/usr/bin/env python3
"""
Proxy Caddy para servicios nubecita (Etapa 1).
Este módulo se integra con el autoscaler para proveer métricas de tráfico.
"""

import asyncio
import httpx
from typing import Optional

CADDY_ADMIN_API = "http://localhost:2019"


async def get_upstream_metrics(job_id: str) -> dict:
    """
    Obtiene métricas de tráfico del upstream Caddy para un servicio.

    Args:
        job_id: ID del job/servicio

    Returns:
        dict con {rps: float, latency_p99_ms: float}

    Nota: Esta es una implementación stub que debe ser completada en la Etapa 1.
    Por ahora devuelve valores simulados para que el autoscaler pueda funcionar.
    """
    # TODO (Etapa 1): implementar lectura real de Caddy metrics API
    # Por ahora devolvemos valores stub
    return {
        "rps": 0.0,
        "latency_p99_ms": 0.0
    }


async def configure_upstream(job_id: str, replicas: int, ports: list[int]) -> dict:
    """
    Configura el upstream en Caddy para un servicio.

    Args:
        job_id: ID del job/servicio
        replicas: Cantidad de réplicas
        ports: Lista de puertos de las réplicas

    Returns:
        dict con resultado de la configuración
    """
    # TODO (Etapa 1): implementar configuración real de Caddy upstream
    return {"configured": True, "job_id": job_id, "replicas": replicas}


async def set_activator_upstream(job_id: str):
    """
    Configura el upstream para apuntar al activator cuando replicas=0.

    Args:
        job_id: ID del job/servicio
    """
    # TODO (Etapa 2 - scale-to-zero): implementar placeholder upstream
    pass


async def set_normal_upstream(job_id: str, ports: list[int]):
    """
    Configura el upstream para apuntar a los contenedores reales.

    Args:
        job_id: ID del job/servicio
        ports: Lista de puertos de las réplicas
    """
    # TODO (Etapa 2 - scale-to-zero): implementar upstream normal
    pass
