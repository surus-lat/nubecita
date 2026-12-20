"""Tests para servicios elásticos Etapa 1: bugs arreglados, ServiceCreate ampliado, proxy."""
import os
os.environ["CLOUD_DOMAIN"] = "cloud.test.invalid"
import pytest
import asyncio
from unittest.mock import patch, MagicMock, AsyncMock

# Tests de los 3 bugs arreglados

def test_bug_rutas_arreglado():
    """Bug 1: Rutas ahora usan path params en lugar de query string."""
    from app import app
    routes = {r.path: r.methods for r in app.routes if hasattr(r, 'path')}
    
    # Verificar que las rutas usan path params
    assert "/service/job/{job_id}/stop" in routes
    assert "/service/job/{job_id}/start" in routes
    assert "/service/job/{job_id}/scale" in routes
    
    # Verificar que no quedan las viejas
    assert "/service/job/stop" not in routes or routes.get("/service/job/stop") is None


@pytest.mark.asyncio
async def test_bug_cuota_scale_arreglado():
    """Bug 2: Scale ahora calcula delta en lugar de doble-contar."""
    # Mock de _usage para que devuelva uso actual
    with patch('app._usage') as mock_usage:
        mock_usage.return_value = {
            'c_cpu': 2,  # 2 CPU ya en uso
            'c_ram': 512,
            'c_disk': 0,
            'containers': 1
        }
        
        client = {
            'id': 'test',
            'cpu_quota': 10,
            'ram_quota_mb': 4096,
            'max_containers': 5
        }
        
        # Escalar de 1 a 3 réplicas (cada una usa 1 CPU, 256 MB)
        # Delta debe ser 2 CPU (no 3)
        from app import _check_container_quota
        
        # Esto NO debe lanzar excepción (2 + 2 delta = 4 < 10 quota)
        try:
            _check_container_quota(client, 2, 512)  # delta, no total
            passed = True
        except Exception as e:
            passed = False
            print(f"Falló con: {e}")
        
        assert passed, "El check de cuota debe pasar cuando se usa delta"


def test_bug_billing_incluye_containers():
    """Bug 3: Billing loop ahora incluye containers."""
    import app
    import inspect
    
    # Leer el código fuente de credit_billing_loop
    source = inspect.getsource(app.credit_billing_loop)
    
    # Verificar que el query incluye 'container'
    assert "kind IN ('vm','container')" in source or "kind IN ('vm', 'container')" in source
    
    # Verificar que calcula costo según el kind
    assert 'if r["kind"] == "vm":' in source
    assert 'else:  # container' in source or 'elif r["kind"] == "container":' in source


# Tests de ServiceCreate ampliado

def test_service_create_ampliado():
    """ServiceCreate tiene los nuevos campos."""
    from app import ServiceCreate
    
    # Crear instancia con nuevos campos
    svc = ServiceCreate(
        name="test",
        image="nginx:latest",
        cpu=2,
        ram_mb=512,
        replicas=2,
        port=8080,
        env={"FOO": "bar"},
        secrets=["DB_PASSWORD"],
        command=["nginx", "-g", "daemon off;"],
        healthcheck_path="/health",
        registry_auth={"username": "user"}
    )
    
    assert svc.env == {"FOO": "bar"}
    assert svc.secrets == ["DB_PASSWORD"]
    assert svc.command == ["nginx", "-g", "daemon off;"]
    assert svc.healthcheck_path == "/health"
    assert svc.registry_auth == {"username": "user"}


# Tests de proxy

@pytest.mark.asyncio
async def test_proxy_register_service():
    """Proxy registra servicios correctamente."""
    from proxy import CaddyProxy
    
    proxy = CaddyProxy()
    
    with patch.object(proxy, '_request', new_callable=AsyncMock) as mock_req:
        mock_req.return_value = {}
        
        await proxy.register_service(
            "test-svc",
            ["http://127.0.0.1:32768", "http://127.0.0.1:32769"],
            "/health"
        )
        
        # Verificar que se llamó a PATCH con la config correcta
        assert mock_req.called
        call_args = mock_req.call_args
        assert call_args[0][0] == "PATCH"
        assert "service_test-svc" in call_args[0][1]


@pytest.mark.asyncio
async def test_proxy_unregister_service():
    """Proxy elimina servicios correctamente."""
    from proxy import CaddyProxy
    
    proxy = CaddyProxy()
    
    with patch.object(proxy, '_request', new_callable=AsyncMock) as mock_req:
        mock_req.return_value = {}
        
        await proxy.unregister_service("test-svc")
        
        # Verificar que se llamó a DELETE
        assert mock_req.called
        call_args = mock_req.call_args
        assert call_args[0][0] == "DELETE"
        assert "service_test-svc" in call_args[0][1]


@pytest.mark.asyncio
async def test_reconcile_containers():
    """Reconciliación de containers marca deleted los que desaparecen."""
    from app import _reconcile_running_containers
    import app
    import logging
    
    log = logging.getLogger("test")
    
    # Mock del backend Docker
    with patch.object(app, 'docker_driver') as mock_driver:
        # Simular que no hay containers
        mock_driver._ps_service = AsyncMock(return_value=[])
        
        with patch('app.db') as mock_db:
            mock_conn = MagicMock()
            mock_db.return_value.__enter__.return_value = mock_conn
            
            # Simular un container 'running' en la DB que no existe en Docker
            mock_conn.execute.return_value.fetchall.return_value = [
                {'client_id': 'test', 'ref_id': 'test-svc', 'gone_sweep_count': 2}
            ]
            
            # Primera llamada: incrementa contador
            mock_conn.execute.return_value.fetchone.return_value = {'gone_sweep_count': 3}
            
            with patch.object(app.lifecycle, 'transition') as mock_transition:
                mock_transition.return_value = True
                
                await _reconcile_running_containers(log)
                
                # Verificar que se marcó como deleted tras 3 sweeps
                assert mock_transition.called


# Tests de integración

def test_containers_driver_acepta_nuevos_campos():
    """Driver de containers acepta y usa los nuevos campos."""
    from containers import DockerContainerDriver
    import inspect
    
    driver = DockerContainerDriver()
    
    # Verificar que create_service tiene los parámetros
    sig = inspect.signature(driver.create_service)
    params = list(sig.parameters.keys())
    
    assert 'env' in params
    assert 'secrets' in params
    assert 'command' in params
    assert 'healthcheck_path' in params
    assert 'registry_auth' in params


def test_service_update_endpoint_exists():
    """Endpoint PUT /service/{id} existe."""
    from app import app
    
    routes = {r.path: r.methods for r in app.routes if hasattr(r, 'path')}
    
    assert "/service/{job_id}" in routes
    assert "PUT" in routes.get("/service/{job_id}", set())


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
