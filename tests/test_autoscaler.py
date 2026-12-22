#!/usr/bin/env python3
"""
Tests para autoscaler.py (Etapa 2).
Mock de docker stats y lógica de decisión de scaling.
"""

import os
import sys
import pytest
import asyncio
import sqlite3
from unittest.mock import patch, MagicMock, AsyncMock

# Configurar DB de test
os.environ["CLOUDAPI_DB"] = ":memory:"
os.environ["CONTAINER_BACKEND"] = "docker"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import autoscaler


@pytest.fixture
def test_db():
    """Fixture que crea una DB de test en memoria."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row

    # Crear tablas
    conn.executescript("""
    CREATE TABLE resources (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      client_id TEXT NOT NULL,
      kind TEXT NOT NULL,
      ref_id TEXT NOT NULL,
      name TEXT,
      cpu INTEGER,
      ram_mb INTEGER,
      status TEXT NOT NULL DEFAULT 'running',
      min_replicas INTEGER DEFAULT 1,
      max_replicas INTEGER DEFAULT 10,
      scale_cpu_threshold INTEGER DEFAULT 70,
      scale_cooldown_seconds INTEGER DEFAULT 60
    );

    CREATE TABLE service_metrics (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      job_id TEXT NOT NULL,
      timestamp TEXT NOT NULL DEFAULT (datetime('now')),
      cpu_percent REAL,
      ram_mb REAL,
      rps REAL,
      latency_p99_ms REAL,
      replicas INTEGER
    );
    """)

    # Insertar un servicio de test
    conn.execute(
        "INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb, status, min_replicas, max_replicas, scale_cpu_threshold, scale_cooldown_seconds) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("test", "container", "test-svc", "test-svc", 2, 512, "running", 1, 5, 70, 60)
    )
    conn.commit()

    # Monkey-patch la función db() de autoscaler
    original_db = autoscaler.db
    autoscaler.db = lambda: conn

    yield conn

    autoscaler.db = original_db
    conn.close()


@pytest.mark.asyncio
async def test_get_container_stats_mock(test_db):
    """Test de get_container_stats con mock de docker stats."""
    mock_stats_output = """
{"Container":"abc123","CPUPerc":"50.5%","MemUsage":"128MiB / 512MiB"}
{"Container":"def456","CPUPerc":"45.2%","MemUsage":"150MiB / 512MiB"}
"""

    with patch('subprocess.run') as mock_run:
        # Mock de docker ps
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout="abc123\ndef456\n"),
            MagicMock(returncode=0, stdout=mock_stats_output)
        ]

        stats = await autoscaler.get_container_stats("test-svc")

        assert stats is not None
        assert stats["replicas"] == 2
        # Promedio de CPU: (50.5 + 45.2) / 2 = 47.85
        assert 47 < stats["cpu_percent"] < 49
        # Promedio de RAM: (128 + 150) / 2 = 139 MB
        assert 138 < stats["ram_mb"] < 140


@pytest.mark.asyncio
async def test_should_scale_up(test_db):
    """Test de lógica de scale up."""
    autoscaler._state.clear()

    stats = {"cpu_percent": 80.0, "ram_mb": 256, "replicas": 2}
    config = {"scale_cpu_threshold": 70, "scale_cooldown_seconds": 5, "max_replicas": 5}

    # Primera llamada: inicia el contador high_cpu_since
    result = await autoscaler.should_scale_up("test-svc", stats, config)
    assert result is False
    assert autoscaler._state["test-svc"]["high_cpu_since"] is not None

    # Esperar cooldown
    await asyncio.sleep(5.1)

    # Segunda llamada: debe escalar
    result = await autoscaler.should_scale_up("test-svc", stats, config)
    assert result is True


@pytest.mark.asyncio
async def test_should_scale_down(test_db):
    """Test de lógica de scale down."""
    autoscaler._state.clear()

    stats = {"cpu_percent": 20.0, "ram_mb": 128, "replicas": 3}
    config = {"scale_cpu_threshold": 70, "scale_cooldown_seconds": 5, "min_replicas": 1}

    # Primera llamada: inicia el contador low_cpu_since
    result = await autoscaler.should_scale_down("test-svc", stats, config)
    assert result is False
    assert autoscaler._state["test-svc"]["low_cpu_since"] is not None

    # Esperar cooldown * 2
    await asyncio.sleep(10.1)

    # Segunda llamada: debe escalar down
    result = await autoscaler.should_scale_down("test-svc", stats, config)
    assert result is True


@pytest.mark.asyncio
async def test_should_scale_respects_max_replicas(test_db):
    """Test que verifica que no se escala por encima de max_replicas."""
    autoscaler._state.clear()

    stats = {"cpu_percent": 90.0, "ram_mb": 256, "replicas": 5}
    config = {"scale_cpu_threshold": 70, "scale_cooldown_seconds": 1, "max_replicas": 5}

    await asyncio.sleep(1.1)
    result = await autoscaler.should_scale_up("test-svc", stats, config)
    assert result is False  # Ya estamos en max_replicas


@pytest.mark.asyncio
async def test_should_scale_respects_min_replicas(test_db):
    """Test que verifica que no se escala por debajo de min_replicas."""
    autoscaler._state.clear()

    stats = {"cpu_percent": 10.0, "ram_mb": 64, "replicas": 1}
    config = {"scale_cpu_threshold": 70, "scale_cooldown_seconds": 1, "min_replicas": 1}

    await asyncio.sleep(2.1)
    result = await autoscaler.should_scale_down("test-svc", stats, config)
    assert result is False  # Ya estamos en min_replicas


@pytest.mark.asyncio
async def test_record_metrics(test_db):
    """Test de registro de métricas."""
    stats = {"cpu_percent": 50.0, "ram_mb": 256, "replicas": 2}
    proxy_metrics = {"rps": 10.5, "latency_p99_ms": 120.0}

    await autoscaler.record_metrics("test-svc", stats, proxy_metrics)

    # Verificar que se registró
    row = test_db.execute(
        "SELECT * FROM service_metrics WHERE job_id=?", ("test-svc",)
    ).fetchone()

    assert row is not None
    assert row["cpu_percent"] == 50.0
    assert row["ram_mb"] == 256
    assert row["rps"] == 10.5
    assert row["latency_p99_ms"] == 120.0
    assert row["replicas"] == 2


@pytest.mark.asyncio
async def test_parse_memory():
    """Test de parseo de memoria."""
    assert autoscaler._parse_memory("128MiB") == 128.0
    assert autoscaler._parse_memory("1.5GiB") == 1536.0
    assert autoscaler._parse_memory("512MB") == 512.0
    assert autoscaler._parse_memory("0.5GB") == 512.0
    assert autoscaler._parse_memory("1024KiB") == 1.0
    assert autoscaler._parse_memory("0B") == 0.0
    assert autoscaler._parse_memory("invalid") == 0.0


@pytest.mark.asyncio
async def test_handle_scale_to_zero(test_db):
    """Test de lógica de scale-to-zero."""
    autoscaler._state.clear()

    # Configurar servicio con min_replicas=0
    test_db.execute(
        "UPDATE resources SET min_replicas=0 WHERE ref_id=?", ("test-svc",)
    )
    test_db.commit()

    config = {"min_replicas": 0, "max_replicas": 5, "scale_cpu_threshold": 70, "scale_cooldown_seconds": 60}
    proxy_metrics = {"rps": 0.0, "latency_p99_ms": 0.0}

    # Primera llamada con RPS=0: inicia contador
    result = await autoscaler.handle_scale_to_zero("test-svc", "test", config, proxy_metrics)
    assert result is False
    assert autoscaler._state["test-svc"]["no_requests_since"] is not None

    # Con tráfico: resetea contador
    proxy_metrics = {"rps": 5.0, "latency_p99_ms": 100.0}
    result = await autoscaler.handle_scale_to_zero("test-svc", "test", config, proxy_metrics)
    assert result is False
    assert autoscaler._state["test-svc"]["no_requests_since"] is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
