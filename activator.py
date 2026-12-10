#!/usr/bin/env python3
"""
Activator para scale-to-zero (Etapa 2).

Handler liviano que:
- Retiene el primer HTTP request cuando un servicio está en 0 réplicas
- Levanta nb-{job_id}-0 (contenedor de arranque ~1-2s si imagen caliente)
- Espera healthcheck
- Redirige el request retenido al contenedor levantado
"""

import os
import sys
import asyncio
import sqlite3
from typing import Optional
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
import httpx

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import containers
import proxy

DB = os.environ.get("CLOUDAPI_DB", "/opt/cloudapi/cloud.db")
CONTAINER_BACKEND = os.environ.get("CONTAINER_BACKEND", "docker").lower()

app = FastAPI()

# Estado de activaciones en progreso
_activating = set()


def db():
    """Conexión a la base de datos."""
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


async def activate_service(job_id: str, client_id: str) -> Optional[str]:
    """
    Activa un servicio escalado a cero, levantando el primer contenedor.

    Args:
        job_id: ID del job/servicio
        client_id: ID del cliente

    Returns:
        URL del contenedor levantado, o None si falla
    """
    if job_id in _activating:
        # Ya hay una activación en progreso
        while job_id in _activating:
            await asyncio.sleep(0.5)
        # Verificar si se levantó
        return await _get_service_url(job_id)

    _activating.add(job_id)
    try:
        print(f"[activator] Activating {job_id}...")

        # Verificar que el servicio existe
        with db() as conn:
            svc = conn.execute(
                "SELECT * FROM resources WHERE client_id=? AND ref_id=? AND kind='container' AND status!='deleted'",
                (client_id, job_id)
            ).fetchone()

            if not svc:
                print(f"[activator] Service {job_id} not found")
                return None

        if CONTAINER_BACKEND != "docker":
            # TODO: implementar para Nomad
            return None

        # Escalar a 1 réplica
        driver = containers.DockerContainerDriver()
        await driver.scale_service(job_id, 1)

        # Esperar hasta 30 segundos a que el contenedor esté listo
        for _ in range(60):
            await asyncio.sleep(0.5)
            url = await _get_service_url(job_id)
            if url:
                # Verificar healthcheck
                try:
                    async with httpx.AsyncClient(timeout=2) as client:
                        resp = await client.get(f"{url}/")
                        if resp.status_code < 500:
                            print(f"[activator] Service {job_id} activated: {url}")
                            # Actualizar proxy a upstream normal
                            ports = await _get_service_ports(job_id)
                            await proxy.set_normal_upstream(job_id, ports)
                            return url
                except Exception:
                    pass

        print(f"[activator] Service {job_id} activation timeout")
        return None

    finally:
        _activating.discard(job_id)


async def _get_service_url(job_id: str) -> Optional[str]:
    """Obtiene la URL de un servicio activo."""
    if CONTAINER_BACKEND != "docker":
        return None

    try:
        driver = containers.DockerContainerDriver()
        ports = await driver.service_ports(job_id)
        if ports:
            # Asumir que el primer puerto es el HTTP
            return f"http://localhost:{ports[0]}"
    except Exception:
        pass

    return None


async def _get_service_ports(job_id: str) -> list[int]:
    """Obtiene los puertos de un servicio."""
    if CONTAINER_BACKEND != "docker":
        return []

    try:
        driver = containers.DockerContainerDriver()
        return await driver.service_ports(job_id)
    except Exception:
        return []


@app.api_route("/{job_id}/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
async def activate_and_proxy(job_id: str, path: str, request: Request):
    """
    Endpoint que activa un servicio y hace proxy del request.

    Args:
        job_id: ID del job/servicio
        path: Path del request original
        request: Request original
    """
    # Extraer client_id del job_id (formato: {client_id}-{name})
    parts = job_id.split("-", 1)
    if len(parts) < 2:
        raise HTTPException(400, "Invalid job_id format")

    client_id = parts[0]

    # Activar el servicio
    url = await activate_service(job_id, client_id)
    if not url:
        raise HTTPException(503, "Failed to activate service")

    # Hacer proxy del request al servicio activado
    target_url = f"{url}/{path}"
    if request.url.query:
        target_url += f"?{request.url.query}"

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            # Reenviar headers
            headers = dict(request.headers)
            # Remover headers que httpx maneja automáticamente
            headers.pop("host", None)
            headers.pop("content-length", None)

            # Hacer el request
            body = await request.body()
            resp = await client.request(
                method=request.method,
                url=target_url,
                headers=headers,
                content=body
            )

            # Devolver la respuesta
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                headers=dict(resp.headers)
            )

    except httpx.RequestError as e:
        raise HTTPException(502, f"Service request failed: {e}")


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("ACTIVATOR_PORT", "8081"))
    uvicorn.run(app, host="0.0.0.0", port=port)
