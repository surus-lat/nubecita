"""
Loader de configuración de federación.
Lee /etc/nubecita/federation.json (o FEDERATION_CONFIG env var).
Cachea en memoria, recarga si el archivo cambia (mtime check cada 60s).
"""
import os
import json
import time
from typing import Optional

_config_cache = None
_config_mtime = 0
_last_check = 0

def get_federation_backend(email_domain: str) -> Optional[str]:
    """
    Dado un dominio de email (ej: "unrn.edu.ar"), devuelve la URL del backend
    federado (ej: "http://localhost:9001") o None si es local.
    """
    global _config_cache, _config_mtime, _last_check
    
    config_path = os.environ.get("FEDERATION_CONFIG", "/etc/nubecita/federation.json")
    
    # Check mtime cada 60s para hot reload
    now = time.time()
    if now - _last_check > 60:
        _last_check = now
        try:
            current_mtime = os.path.getmtime(config_path)
            if current_mtime != _config_mtime:
                _config_mtime = current_mtime
                _config_cache = None
        except OSError:
            pass
    
    if _config_cache is None:
        try:
            with open(config_path) as f:
                _config_cache = json.load(f)
        except (OSError, json.JSONDecodeError):
            _config_cache = {}
    
    return _config_cache.get(email_domain)


def is_federated_domain(email_domain: str) -> bool:
    """Returns True if this domain routes to a federated backend."""
    return get_federation_backend(email_domain) is not None
