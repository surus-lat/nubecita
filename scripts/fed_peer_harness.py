#!/usr/bin/env python3
"""fed_peer_harness.py — Harness para tests e2e de federación con 2 instancias reales.

Levanta DOS instancias de app.py en procesos separados:
- Instancia A (consumer): puerto PROVIDER_PORT
- Instancia B (provider): puerto CONSUMER_PORT

Cada una tiene su propia DB, clave de instancia y nodos FakeDriver.
"""
import multiprocessing
import os
import signal
import socket
import sys
import tempfile
import time


def get_free_port():
    """Obtiene un puerto libre."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        s.listen(1)
        return s.getsockname()[1]


def run_instance(port: int, db_path: str, key_path: str, admin_token: str):
    """Corre una instancia de nubecita en este proceso."""
    # Configurar environment
    os.environ["CLOUDAPI_DB"] = db_path
    os.environ["ADMIN_TOKEN"] = os.environ["CLOUDAPI_ADMIN_TOKEN"] = admin_token
    os.environ["FED_INSTANCE_KEY_FILE"] = key_path
    os.environ["FED_ALLOW_HTTP_FOR_TESTS"] = "1"
    os.environ.setdefault("CLOUD_DOMAIN", "cloud.test.invalid")
    os.environ["HEARTBEAT_INTERVAL"] = "3600"  # No heartbeat durante el test

    # Import after setting env
    import uvicorn
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import app

    # Correr uvicorn
    uvicorn.run(app.app, host="127.0.0.1", port=port, log_level="warning")


class FedPeerHarness:
    """Context manager para tests con 2 instancias federadas."""

    def __init__(self):
        self.provider_port = None
        self.consumer_port = None
        self.provider_proc = None
        self.consumer_proc = None
        self.provider_db = None
        self.consumer_db = None
        self.provider_key = None
        self.consumer_key = None
        self.provider_token = "adm-provider"
        self.consumer_token = "adm-consumer"

    def __enter__(self):
        self.provider_port = get_free_port()
        self.consumer_port = get_free_port()

        self.provider_db = tempfile.mktemp(suffix="-provider.db")
        self.consumer_db = tempfile.mktemp(suffix="-consumer.db")

        self.provider_key = tempfile.mktemp(suffix="-provider.key")
        self.consumer_key = tempfile.mktemp(suffix="-consumer.key")

        # Iniciar provider
        self.provider_proc = multiprocessing.Process(
            target=run_instance,
            args=(self.provider_port, self.provider_db, self.provider_key, self.provider_token)
        )
        self.provider_proc.start()

        # Iniciar consumer
        self.consumer_proc = multiprocessing.Process(
            target=run_instance,
            args=(self.consumer_port, self.consumer_db, self.consumer_key, self.consumer_token)
        )
        self.consumer_proc.start()

        # Esperar a que ambas instancias estén listas
        import httpx
        for port in [self.provider_port, self.consumer_port]:
            for _ in range(50):
                try:
                    r = httpx.get(f"http://127.0.0.1:{port}/api/health", timeout=1)
                    if r.status_code == 200:
                        break
                except Exception:
                    pass
                time.sleep(0.1)

        return self

    def __exit__(self, *args):
        # Terminar procesos
        if self.provider_proc:
            os.kill(self.provider_proc.pid, signal.SIGTERM)
            self.provider_proc.join(timeout=5)
            if self.provider_proc.is_alive():
                os.kill(self.provider_proc.pid, signal.SIGKILL)

        if self.consumer_proc:
            os.kill(self.consumer_proc.pid, signal.SIGTERM)
            self.consumer_proc.join(timeout=5)
            if self.consumer_proc.is_alive():
                os.kill(self.consumer_proc.pid, signal.SIGKILL)

        # Limpiar archivos
        for f in [self.provider_db, self.consumer_db, self.provider_key, self.consumer_key]:
            if f and os.path.exists(f):
                try:
                    os.remove(f)
                except Exception:
                    pass

    @property
    def provider_url(self):
        return f"http://127.0.0.1:{self.provider_port}"

    @property
    def consumer_url(self):
        return f"http://127.0.0.1:{self.consumer_port}"

    def provider_headers(self):
        return {"Authorization": f"Bearer {self.provider_token}"}

    def consumer_headers(self):
        return {"Authorization": f"Bearer {self.consumer_token}"}


if __name__ == "__main__":
    # Test simple del harness
    import httpx

    print("Starting fed peer harness test...")
    with FedPeerHarness() as h:
        print(f"Provider: {h.provider_url}")
        print(f"Consumer: {h.consumer_url}")

        # Verificar que ambas instancias responden
        r1 = httpx.get(f"{h.provider_url}/api/health")
        r2 = httpx.get(f"{h.consumer_url}/api/health")
        print(f"Provider health: {r1.status_code}")
        print(f"Consumer health: {r2.status_code}")

        # Verificar identidad
        r1 = httpx.get(f"{h.provider_url}/fed/v1/identity")
        r2 = httpx.get(f"{h.consumer_url}/fed/v1/identity")
        print(f"Provider identity: {r1.json()}")
        print(f"Consumer identity: {r2.json()}")

    print("Harness test OK")
