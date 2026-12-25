from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

import httpx

log = logging.getLogger("proxy")

CADDY_ADMIN_URL = "http://localhost:2019"

class ProxyError(Exception):
    pass

class CaddyProxy:
    def __init__(self, admin_url: str = CADDY_ADMIN_URL):
        self.admin_url = admin_url.rstrip("/")

    async def _request(self, method: str, path: str, json_body: Optional[dict] = None) -> dict:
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
        hostname = f"{service_id}.svc.nubecita.surus.lat"
        route_id = f"service_{service_id}"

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

        path = f"/config/apps/http/servers/srv0/routes/{route_id}"
        try:
            await self._request("PATCH", path, route_config)
            log.info(f"Servicio {service_id} registrado: {len(upstreams)} upstreams")
        except ProxyError as e:
            log.error(f"No se pudo registrar servicio {service_id}: {e}")
            raise

    async def unregister_service(self, service_id: str) -> None:
        route_id = f"service_{service_id}"
        path = f"/config/apps/http/servers/srv0/routes/{route_id}"

        try:
            await self._request("DELETE", path)
            log.info(f"Servicio {service_id} eliminado del proxy")
        except ProxyError as e:
            msg = str(e)
            if "404" in msg:
                return
            if msg.startswith("no se pudo conectar"):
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
        await self.register_service(service_id, upstreams, healthcheck_path)

    async def list_services(self) -> list[str]:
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

caddy_proxy = CaddyProxy()

async def sync_service_to_proxy(
    service_id: str,
    upstreams: list[str],
    healthcheck_path: str = "/",
) -> None:
    if not upstreams:
        await caddy_proxy.unregister_service(service_id)
    else:
        await caddy_proxy.register_service(service_id, upstreams, healthcheck_path)

async def remove_service_from_proxy(service_id: str) -> None:
    await caddy_proxy.unregister_service(service_id)

async def get_upstream_metrics(job_id: str) -> dict:
    return {
        "rps": 0.0,
        "latency_p99_ms": 0.0
    }

async def set_activator_upstream(job_id: str) -> None:
    pass

async def set_normal_upstream(job_id: str, ports: list[int]) -> None:
    upstreams = [f"http://127.0.0.1:{p}" for p in ports]
    await sync_service_to_proxy(job_id, upstreams)
