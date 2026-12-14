"""
Proxy HTTP para backends federados.
Reenvía requests completos (headers, body, query params) al backend remoto.
"""
import httpx
from fastapi import Request, Response
from typing import Optional
import logging

log = logging.getLogger(__name__)

_client: Optional[httpx.AsyncClient] = None

def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=False,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20)
        )
    return _client


async def proxy_request(request: Request, backend_url: str) -> Response:
    """Proxea un request completo al backend federado."""
    client = _get_client()
    
    path = request.url.path
    query = str(request.url.query) if request.url.query else ""
    target_url = backend_url.rstrip("/") + path
    if query:
        target_url += "?" + query
    
    skip_headers = {"host", "connection", "keep-alive", "transfer-encoding", 
                    "te", "trailers", "upgrade"}
    headers = {k: v for k, v in request.headers.items() 
               if k.lower() not in skip_headers}
    
    headers["X-Forwarded-For"] = request.client.host if request.client else "unknown"
    headers["X-Forwarded-Proto"] = request.url.scheme
    headers["X-Nubecita-Proxy"] = "1"
    
    body = await request.body()
    
    try:
        log.debug("Proxying %s %s -> %s", request.method, path, target_url)
        resp = await client.request(
            method=request.method,
            url=target_url,
            headers=headers,
            content=body,
        )
        
        resp_headers = {k: v for k, v in resp.headers.items()
                       if k.lower() not in skip_headers}
        
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type")
        )
        
    except httpx.ConnectError as e:
        log.error("Federation proxy connect error to %s: %s", backend_url, e)
        return Response(
            content=b"{\"error\": \"federated backend unavailable\"}",
            status_code=502,
            media_type="application/json"
        )
    except httpx.TimeoutException as e:
        log.error("Federation proxy timeout to %s: %s", backend_url, e)
        return Response(
            content=b"{\"error\": \"federated backend timeout\"}",
            status_code=504,
            media_type="application/json"
        )


async def proxy_login(backend_url: str, username: str, password: str) -> dict:
    """Proxea específicamente el login al backend federado."""
    client = _get_client()
    target_url = backend_url.rstrip("/") + "/api/login"
    
    try:
        resp = await client.post(
            target_url,
            json={"username": username, "password": password},
            headers={"Content-Type": "application/json", "X-Nubecita-Proxy": "1"}
        )
        return {"status_code": resp.status_code, "data": resp.json()}
    except httpx.ConnectError:
        return {"status_code": 502, "data": {"error": "federated backend unavailable"}}
    except httpx.TimeoutException:
        return {"status_code": 504, "data": {"error": "federated backend timeout"}}
    except Exception as e:
        log.error("Federation login proxy error: %s", e)
        return {"status_code": 500, "data": {"error": "internal proxy error"}}
