"""
Loader de configuración de federación.
Lee de /etc/nubecita/federation.json Y de la DB de registry.
Cachea en memoria, recarga periódicamente.
"""
import os
import json
import time
from typing import Optional

_config_cache = None
_config_mtime = 0
_last_check = 0
_db_cache = None
_db_last_check = 0

def _load_file_config() -> dict:
    """Carga config desde archivo JSON."""
    global _config_cache, _config_mtime, _last_check
    
    config_path = os.environ.get("FEDERATION_CONFIG", "/etc/nubecita/federation.json")
    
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
    
    return _config_cache


def _load_db_config() -> dict:
    """Carga config desde la DB de federation_registry."""
    global _db_cache, _db_last_check
    
    now = time.time()
    if now - _db_last_check > 30:  # Refresh cada 30s
        _db_last_check = now
        try:
            import federation_registry
            _db_cache = federation_registry.get_active_backends()
        except Exception:
            _db_cache = {}
    
    return _db_cache or {}


def get_federation_backend(email_domain: str) -> Optional[str]:
    """
    Dado un dominio de email, devuelve la URL del backend federado o None si es local.
    Busca primero en archivo, luego en DB.
    """
    domain = email_domain.lower()
    
    # 1. Archivo de config (override manual)
    file_config = _load_file_config()
    if domain in file_config:
        return file_config[domain]
    
    # 2. DB de registry (self-service)
    db_config = _load_db_config()
    if domain in db_config:
        return db_config[domain]
    
    return None


def is_federated_domain(email_domain: str) -> bool:
    """Returns True if this domain routes to a federated backend."""
    return get_federation_backend(email_domain) is not None


def get_all_federated_domains() -> dict:
    """Returns all federated domains and their backends."""
    result = {}
    result.update(_load_db_config())
    result.update(_load_file_config())  # File overrides DB
    return result
