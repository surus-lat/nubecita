"""
Wrapper para Cloudflare Tunnel API.
Crea y gestiona túneles para federación.
"""
import os
import json
import httpx
from typing import Optional, Tuple
import logging

log = logging.getLogger(__name__)

# Credenciales de Cloudflare (se leen de archivo o env)
_cf_config = None

def _load_config() -> dict:
    global _cf_config
    if _cf_config is None:
        config_path = os.environ.get("CLOUDFLARE_CONFIG", "/etc/nubecita/cloudflare.json")
        try:
            with open(config_path) as f:
                _cf_config = json.load(f)
        except (OSError, json.JSONDecodeError):
            # Fallback to env vars
            _cf_config = {
                "account_id": os.environ.get("CF_ACCOUNT_ID", ""),
                "api_token": os.environ.get("CF_API_TOKEN", "")
            }
    return _cf_config


def _api(method: str, endpoint: str, data: dict = None) -> dict:
    """Hace una llamada a la API de Cloudflare."""
    config = _load_config()
    if not config.get("api_token"):
        raise RuntimeError("Cloudflare API token not configured")
    
    base_url = "https://api.cloudflare.com/client/v4"
    url = f"{base_url}/accounts/{config[account_id]}{endpoint}"
    
    headers = {
        "Authorization": f"Bearer {config[api_token]}",
        "Content-Type": "application/json"
    }
    
    with httpx.Client(timeout=30) as client:
        if method == "GET":
            resp = client.get(url, headers=headers)
        elif method == "POST":
            resp = client.post(url, headers=headers, json=data)
        elif method == "DELETE":
            resp = client.delete(url, headers=headers)
        else:
            raise ValueError(f"Unsupported method: {method}")
    
    result = resp.json()
    if not result.get("success"):
        errors = result.get("errors", [])
        raise RuntimeError(f"Cloudflare API error: {errors}")
    
    return result


def create_tunnel(name: str) -> Tuple[str, str]:
    """
    Crea un túnel en Cloudflare.
    
    Args:
        name: Nombre del túnel (ej: "nubecita-unrn")
    
    Returns:
        Tuple de (tunnel_id, tunnel_token)
    """
    # Generar secret para el túnel
    import secrets
    tunnel_secret = secrets.token_bytes(32).hex()
    
    result = _api("POST", "/tunnels", {
        "name": name,
        "tunnel_secret": tunnel_secret,
        "config_src": "cloudflare"
    })
    
    tunnel = result["result"]
    tunnel_id = tunnel["id"]
    
    # Obtener el token del túnel
    token_result = _api("GET", f"/tunnels/{tunnel_id}/token")
    tunnel_token = token_result["result"]
    
    log.info(f"Created Cloudflare tunnel: {name} ({tunnel_id})")
    return tunnel_id, tunnel_token


def configure_tunnel_ingress(tunnel_id: str, local_port: int = 8000):
    """
    Configura el ingress del túnel para rutear a localhost:port.
    """
    _api("POST", f"/tunnels/{tunnel_id}/configurations", {
        "config": {
            "ingress": [
                {
                    "service": f"http://localhost:{local_port}"
                }
            ]
        }
    })
    log.info(f"Configured tunnel {tunnel_id} ingress to localhost:{local_port}")


def delete_tunnel(tunnel_id: str):
    """Elimina un túnel."""
    _api("DELETE", f"/tunnels/{tunnel_id}")
    log.info(f"Deleted Cloudflare tunnel: {tunnel_id}")


def get_tunnel_status(tunnel_id: str) -> dict:
    """Obtiene el estado de un túnel."""
    result = _api("GET", f"/tunnels/{tunnel_id}")
    return result["result"]


def list_tunnels() -> list:
    """Lista todos los túneles."""
    result = _api("GET", "/tunnels")
    return result["result"]


def create_federation_tunnel(org_name: str, local_port: int = 8000) -> Tuple[str, str]:
    """
    Crea un túnel completo para una organización federada.
    
    Args:
        org_name: Nombre de la organización (se usa para nombrar el túnel)
        local_port: Puerto local donde corre nubecita en la instancia remota
    
    Returns:
        Tuple de (tunnel_id, tunnel_token)
    """
    # Sanitizar nombre
    safe_name = "nubecita-" + "".join(c if c.isalnum() else "-" for c in org_name.lower())
    
    tunnel_id, tunnel_token = create_tunnel(safe_name)
    configure_tunnel_ingress(tunnel_id, local_port)
    
    return tunnel_id, tunnel_token
