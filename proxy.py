"""Proxy L7 dinámico con Caddy para servicios elásticos.

Mantiene un reverse proxy configurado dinámicamente vía Caddy Admin API.
Wildcard *.svc.nubecita.surus.lat → balancea sobre réplicas healthy.

Incluye funciones auxiliares para autoscaler (Etapa 2).
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

import httpx

log = logging.getLogger("proxy")

CADDY_ADMIN_URL = "http://localhost:2019"


class ProxyError(Exception):
    """Error al configurar el proxy."""
    pass


class CaddyProxy:
    """Gestiona la configuración dinámica de Caddy vía Admin API."""
    
    def __init__(self, admin_url: str = CADDY_ADMIN_URL):
        self.admin_url = admin_url.rstrip("/")
    
    async def _request(self, method: str, path: str, json_body: Optional[dict] = None) -> dict:
        """Wrapper de requests a Caddy Admin API."""
        url = f"{self.admin_url}{path}"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                if method == "GET":
                    r = await client.get(url)
                elif method == "POST":
                    r = await client.post(url, json=json_body or {})
                elif method == "PATCH":
                    r = await client.patch(url, json=json_body or {})
                elif method == "DELETE":
                    r = await client.delete(url)
                else:
                    raise ProxyError(f"método HTTP no soportado: {method}")
                
                if r.status_code >= 400:
                    raise ProxyError(f"Caddy API error {r.status_code}: {r.text[:200]}")
                
                if r.text:
                    return r.json()
                return {}
        except httpx.RequestError as e:
            raise ProxyError(f"no se pudo conectar a Caddy Admin API: {e}")
    
    async def register_service(
        self,
        service_id: str,
        upstreams: list[str],
        healthcheck_path: str = "/",
    ) -> None:
        """Registra un servicio con sus upstreams.
        
        Args:
            service_id: ID del servicio (usado como subdomain: {service_id}.svc.nubecita.surus.lat)
            upstreams: Lista de URLs de backends (ej. ["http://127.0.0.1:32768", ...])
            healthcheck_path: Path para healthchecks (default "/")
        """
        hostname = f"{service_id}.svc.nubecita.surus.lat"
        route_id = f"service_{service_id}"
        
        # Configuración de la ruta en Caddy
        route_config = {
            "@id": route_id,
            "match": [{"host": [hostname]}],
            "handle": [{
                "handler": "reverse_proxy",
                "upstreams": [{"dial": u.replace("http://", "")} for u in upstreams],
                "health_checks": {
                    "active": {
                        "path": healthcheck_path,
                        "interval": "30s",
                        "timeout": "5s",
                    }
                },
                "load_balancing": {
                    "policy": "round_robin"
                }
            }]
        }
        
        # PATCH a /config/apps/http/servers/srv0/routes/{route_id}
        path = f"/config/apps/http/servers/srv0/routes/{route_id}"
        try:
            await self._request("PATCH", path, route_config)
            log.info(f"Servicio {service_id} registrado: {len(upstreams)} upstreams")
        except ProxyError as e:
            log.error(f"No se pudo registrar servicio {service_id}: {e}")
            raise
    
    async def unregister_service(self, service_id: str) -> None:
        """Elimina un servicio del proxy."""
        route_id = f"service_{service_id}"
        path = f"/config/apps/http/servers/srv0/routes/{route_id}"
        
        try:
            await self._request("DELETE", path)
            log.info(f"Servicio {service_id} eliminado del proxy")
        except ProxyError as e:
            msg = str(e)
            # 404 es OK (ya no existe)
            if "404" in msg:
                return
            if msg.startswith("no se pudo conectar"):
                # F-057 (caos 21/12): Caddy no está deployado en el nodo —
                # el cleanup del delete de servicio no debe ensuciar el
                # journal con ERROR/WARNING por cada borrado (el purge de
                # Nomad ya ocurrió; un log.error tapaba errores reales).
                log.info(f"Caddy Admin API no disponible; se omite cleanup de {service_id}")
                return
            log.error(f"No se pudo eliminar servicio {service_id}: {e}")
            raise
    
    async def update_upstreams(
        self,
        service_id: str,
        upstreams: list[str],
        healthcheck_path: str = "/",
    ) -> None:
        """Actualiza los upstreams de un servicio existente."""
        # Por ahora, re-registrar es más simple que un PATCH granular
        await self.register_service(service_id, upstreams, healthcheck_path)
    
    async def list_services(self) -> list[str]:
        """Lista los service_ids registrados."""
        try:
            config = await self._request("GET", "/config/apps/http/servers/srv0/routes")
            routes = config if isinstance(config, list) else []
            return [
                r["@id"].replace("service_", "")
                for r in routes
                if r.get("@id", "").startswith("service_")
            ]
        except ProxyError:
            return []


# Instancia global
caddy_proxy = CaddyProxy()


async def sync_service_to_proxy(
    service_id: str,
    upstreams: list[str],
    healthcheck_path: str = "/",
) -> None:
    """Sincroniza un servicio al proxy.
    
    Llamar desde create_service, delete_service, service_job_scale.
    """
    if not upstreams:
        # Sin upstreams → eliminar del proxy
        await caddy_proxy.unregister_service(service_id)
    else:
        await caddy_proxy.register_service(service_id, upstreams, healthcheck_path)


async def remove_service_from_proxy(service_id: str) -> None:
    """Elimina un servicio del proxy."""
    await caddy_proxy.unregister_service(service_id)


# ─── Funciones auxiliares para autoscaler (Etapa 2) ────────────────────────

async def get_upstream_metrics(job_id: str) -> dict:
    """
    Obtiene métricas de tráfico del upstream Caddy para un servicio.

    Args:
        job_id: ID del job/servicio

    Returns:
        dict con {rps: float, latency_p99_ms: float}

    TODO: implementar lectura real de Caddy metrics API cuando esté disponible.
    Por ahora devuelve valores stub.
    """
    # TODO: implementar lectura real de /metrics o /api/metrics de Caddy
    return {
        "rps": 0.0,
        "latency_p99_ms": 0.0
    }


async def set_activator_upstream(job_id: str) -> None:
    """
    Configura el upstream para apuntar al activator cuando replicas=0.

    Args:
        job_id: ID del job/servicio
    
    TODO (scale-to-zero): implementar placeholder upstream que apunte al activator.
    """
    pass


async def set_normal_upstream(job_id: str, ports: list[int]) -> None:
    """
    Configura el upstream para apuntar a los contenedores reales.

    Args:
        job_id: ID del job/servicio
        ports: Lista de puertos de las réplicas
    
    TODO (scale-to-zero): usar sync_service_to_proxy cuando el activator lo llame.
    """
    upstreams = [f"http://127.0.0.1:{p}" for p in ports]
    await sync_service_to_proxy(job_id, upstreams)
