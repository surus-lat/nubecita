#!/usr/bin/env python3
"""
Autoscaler para servicios nubecita (Etapa 2).

Loop de autoscaling que:
- Lee métricas de cada servicio (CPU/RAM de contenedores, RPS/latencia del proxy)
- Decide scale up/down con histéresis (ventana de estabilización)
- Implementa scale-to-zero con activator
"""

import os
import sys
import json
import time
import asyncio
import sqlite3
import subprocess
from typing import Optional, Dict, List
from datetime import datetime, timedelta
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Importar módulos de nubecita
import containers
import proxy

DB = os.environ.get("CLOUDAPI_DB", "/opt/cloudapi/cloud.db")
CONTAINER_BACKEND = os.environ.get("CONTAINER_BACKEND", "docker").lower()

# Estado del autoscaler: ventanas de observación por servicio
# {job_id: {"high_cpu_since": timestamp, "low_cpu_since": timestamp, "last_scale": timestamp}}
_state: Dict[str, Dict] = defaultdict(lambda: {
    "high_cpu_since": None,
    "low_cpu_since": None,
    "last_scale": None,
    "no_requests_since": None
})


def db():
    """Conexión a la base de datos."""
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


async def get_container_stats(job_id: str) -> Optional[Dict]:
    """
    Obtiene estadísticas de CPU y RAM de los contenedores de un servicio.

    Args:
        job_id: ID del job/servicio

    Returns:
        dict con {cpu_percent: float, ram_mb: float, replicas: int}
        o None si no hay contenedores
    """
    if CONTAINER_BACKEND != "docker":
        # TODO: implementar para Nomad
        return None

    try:
        # docker stats --no-stream --format json para obtener métricas
        # Filtrar por label o nombre que coincida con job_id
        result = subprocess.run(
            ["docker", "ps", "--filter", f"name=nb-{job_id}-", "--format", "{{.ID}}"],
            capture_output=True,
            text=True,
            timeout=5
        )

        container_ids = [cid.strip() for cid in result.stdout.splitlines() if cid.strip()]
        if not container_ids:
            return None

        # Obtener stats de cada contenedor
        stats_cmd = ["docker", "stats", "--no-stream", "--format", "json"] + container_ids
        stats_result = subprocess.run(
            stats_cmd,
            capture_output=True,
            text=True,
            timeout=10
        )

        if stats_result.returncode != 0:
            return None

        total_cpu = 0.0
        total_ram_mb = 0.0
        count = 0

        for line in stats_result.stdout.splitlines():
            if not line.strip():
                continue
            try:
                stat = json.loads(line)
                # CPU: "0.50%" -> 0.5
                cpu_str = stat.get("CPUPerc", "0%").rstrip("%")
                cpu = float(cpu_str) if cpu_str else 0.0

                # RAM: "123.4MiB" o "1.5GiB" -> MB
                mem_str = stat.get("MemUsage", "0B / 0B").split("/")[0].strip()
                ram_mb = _parse_memory(mem_str)

                total_cpu += cpu
                total_ram_mb += ram_mb
                count += 1
            except (json.JSONDecodeError, ValueError, KeyError):
                continue

        if count == 0:
            return None

        # Promedio de CPU y RAM por contenedor
        return {
            "cpu_percent": total_cpu / count,
            "ram_mb": total_ram_mb / count,
            "replicas": count
        }

    except (subprocess.TimeoutExpired, FileNotFoundError, Exception):
        return None


def _parse_memory(mem_str: str) -> float:
    """Parsea string de memoria (ej: "123.4MiB", "1.5GiB") a MB."""
    mem_str = mem_str.strip()
    if not mem_str or mem_str == "0B":
        return 0.0

    multipliers = [
        ("TiB", 1024 * 1024),
        ("GiB", 1024),
        ("MiB", 1),
        ("KiB", 1 / 1024),
        # Variantes sin 'i'
        ("TB", 1024 * 1024),
        ("GB", 1024),
        ("MB", 1),
        ("KB", 1 / 1024),
        ("B", 1 / (1024 * 1024)),
    ]

    for suffix, mult in multipliers:
        if mem_str.endswith(suffix):
            try:
                val = float(mem_str[:-len(suffix)])
                return val * mult
            except ValueError:
                return 0.0

    # Fallback: intentar parsear como float (asume MB)
    try:
        return float(mem_str)
    except ValueError:
        return 0.0


async def record_metrics(job_id: str, stats: Dict, proxy_metrics: Dict):
    """
    Registra métricas en la tabla service_metrics.

    Args:
        job_id: ID del job/servicio
        stats: stats de contenedores {cpu_percent, ram_mb, replicas}
        proxy_metrics: métricas del proxy {rps, latency_p99_ms}
    """
    with db() as conn:
        conn.execute(
            "INSERT INTO service_metrics (job_id, cpu_percent, ram_mb, rps, latency_p99_ms, replicas) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                job_id,
                stats.get("cpu_percent"),
                stats.get("ram_mb"),
                proxy_metrics.get("rps"),
                proxy_metrics.get("latency_p99_ms"),
                stats.get("replicas")
            )
        )
        conn.commit()


async def scale_service(client_id: str, job_id: str, new_replicas: int) -> bool:
    """
    Escala un servicio a un número específico de réplicas.

    Args:
        client_id: ID del cliente
        job_id: ID del job/servicio
        new_replicas: Número de réplicas objetivo

    Returns:
        True si el scale fue exitoso, False en caso contrario
    """
    if CONTAINER_BACKEND != "docker":
        # TODO: implementar para Nomad
        return False

    try:
        driver = containers.DockerContainerDriver()
        await driver.scale_service(job_id, new_replicas)

        # Actualizar el ledger
        with db() as conn:
            # Obtener config actual del servicio
            row = conn.execute(
                "SELECT cpu, ram_mb FROM resources WHERE client_id=? AND ref_id=? AND kind='container'",
                (client_id, job_id)
            ).fetchone()

            if row:
                # Calcular recursos por réplica
                current_replicas = await _get_current_replicas(job_id)
                if current_replicas and current_replicas > 0:
                    per_cpu = int(row["cpu"] or 0) // current_replicas or 1
                    per_ram = int(row["ram_mb"] or 0) // current_replicas or 0
                else:
                    # Fallback: asumir 1 core y 256MB por réplica
                    per_cpu = 1
                    per_ram = 256

                total_cpu = per_cpu * new_replicas
                total_ram = per_ram * new_replicas

                conn.execute(
                    "UPDATE resources SET cpu=?, ram_mb=? WHERE client_id=? AND ref_id=? AND kind='container'",
                    (total_cpu, total_ram, client_id, job_id)
                )
                conn.commit()

        print(f"[autoscaler] Scaled {job_id} to {new_replicas} replicas")
        return True

    except Exception as e:
        print(f"[autoscaler] Error scaling {job_id}: {e}")
        return False


async def _get_current_replicas(job_id: str) -> int:
    """Obtiene el número actual de réplicas de un servicio."""
    stats = await get_container_stats(job_id)
    return stats["replicas"] if stats else 0


async def should_scale_up(job_id: str, stats: Dict, config: Dict) -> bool:
    """
    Determina si se debe escalar hacia arriba.

    Args:
        job_id: ID del job
        stats: estadísticas actuales {cpu_percent, ram_mb, replicas}
        config: configuración del servicio {scale_cpu_threshold, scale_cooldown_seconds, max_replicas}

    Returns:
        True si se debe escalar up
    """
    cpu_threshold = config["scale_cpu_threshold"]
    cooldown = config["scale_cooldown_seconds"]
    max_replicas = config["max_replicas"]
    current_replicas = stats["replicas"]

    if current_replicas >= max_replicas:
        return False

    cpu_percent = stats["cpu_percent"]

    # Verificar cooldown desde el último scale
    state = _state[job_id]
    if state["last_scale"]:
        elapsed = time.time() - state["last_scale"]
        if elapsed < cooldown:
            return False

    # Histéresis: CPU debe estar alta por al menos cooldown segundos
    if cpu_percent > cpu_threshold:
        if state["high_cpu_since"] is None:
            state["high_cpu_since"] = time.time()
            state["low_cpu_since"] = None
        else:
            elapsed = time.time() - state["high_cpu_since"]
            if elapsed >= cooldown:
                return True
    else:
        state["high_cpu_since"] = None

    return False


async def should_scale_down(job_id: str, stats: Dict, config: Dict) -> bool:
    """
    Determina si se debe escalar hacia abajo.

    Args:
        job_id: ID del job
        stats: estadísticas actuales {cpu_percent, ram_mb, replicas}
        config: configuración del servicio {scale_cpu_threshold, scale_cooldown_seconds, min_replicas}

    Returns:
        True si se debe escalar down
    """
    cpu_threshold = config["scale_cpu_threshold"]
    cooldown = config["scale_cooldown_seconds"]
    min_replicas = config["min_replicas"]
    current_replicas = stats["replicas"]

    if current_replicas <= min_replicas:
        return False

    cpu_percent = stats["cpu_percent"]

    # Verificar cooldown desde el último scale
    state = _state[job_id]
    if state["last_scale"]:
        elapsed = time.time() - state["last_scale"]
        if elapsed < cooldown:
            return False

    # Histéresis: CPU debe estar baja por al menos cooldown*2 segundos
    threshold_low = cpu_threshold / 2
    if cpu_percent < threshold_low:
        if state["low_cpu_since"] is None:
            state["low_cpu_since"] = time.time()
            state["high_cpu_since"] = None
        else:
            elapsed = time.time() - state["low_cpu_since"]
            if elapsed >= (cooldown * 2):
                return True
    else:
        state["low_cpu_since"] = None

    return False


async def handle_scale_to_zero(job_id: str, client_id: str, config: Dict, proxy_metrics: Dict) -> bool:
    """
    Maneja scale-to-zero para servicios con min_replicas=0.

    Args:
        job_id: ID del job
        client_id: ID del cliente
        config: configuración del servicio
        proxy_metrics: métricas del proxy {rps}

    Returns:
        True si se escaló a cero
    """
    if config["min_replicas"] != 0:
        return False

    state = _state[job_id]
    rps = proxy_metrics.get("rps", 0)

    # Si hay tráfico, resetear el contador
    if rps > 0:
        state["no_requests_since"] = None
        return False

    # Si no hay tráfico, iniciar o continuar el contador
    idle_minutes_threshold = 5  # bajar a 0 después de 5 minutos sin requests

    if state["no_requests_since"] is None:
        state["no_requests_since"] = time.time()
        return False

    elapsed_minutes = (time.time() - state["no_requests_since"]) / 60
    if elapsed_minutes >= idle_minutes_threshold:
        # Escalar a cero
        current_replicas = await _get_current_replicas(job_id)
        if current_replicas > 0:
            success = await scale_service(client_id, job_id, 0)
            if success:
                state["last_scale"] = time.time()
                state["no_requests_since"] = None
                # Configurar el activator en el proxy
                await proxy.set_activator_upstream(job_id)
                print(f"[autoscaler] Scaled {job_id} to zero (idle for {elapsed_minutes:.1f} min)")
                return True

    return False


async def autoscale_loop():
    """Loop principal del autoscaler."""
    print("[autoscaler] Starting autoscaler loop")

    while True:
        try:
            # Obtener todos los servicios activos
            with db() as conn:
                services = conn.execute(
                    "SELECT client_id, ref_id, min_replicas, max_replicas, scale_cpu_threshold, scale_cooldown_seconds "
                    "FROM resources WHERE kind='container' AND status!='deleted'"
                ).fetchall()

            for svc in services:
                job_id = svc["ref_id"]
                client_id = svc["client_id"]

                config = {
                    "min_replicas": svc["min_replicas"] or 1,
                    "max_replicas": svc["max_replicas"] or 10,
                    "scale_cpu_threshold": svc["scale_cpu_threshold"] or 70,
                    "scale_cooldown_seconds": svc["scale_cooldown_seconds"] or 60,
                }

                # Obtener métricas del contenedor
                stats = await get_container_stats(job_id)
                if not stats:
                    # Si no hay stats, el servicio puede estar detenido o escalado a cero
                    continue

                # Obtener métricas del proxy
                proxy_metrics = await proxy.get_upstream_metrics(job_id)

                # Registrar métricas
                await record_metrics(job_id, stats, proxy_metrics)

                # Decisiones de scaling
                current_replicas = stats["replicas"]

                # 1. Scale-to-zero (si min_replicas=0)
                if await handle_scale_to_zero(job_id, client_id, config, proxy_metrics):
                    continue

                # 2. Scale up
                if await should_scale_up(job_id, stats, config):
                    new_replicas = min(current_replicas + 1, config["max_replicas"])
                    success = await scale_service(client_id, job_id, new_replicas)
                    if success:
                        _state[job_id]["last_scale"] = time.time()
                        _state[job_id]["high_cpu_since"] = None
                        print(f"[autoscaler] {job_id}: CPU {stats['cpu_percent']:.1f}% > {config['scale_cpu_threshold']}% → scale up to {new_replicas}")

                # 3. Scale down
                elif await should_scale_down(job_id, stats, config):
                    new_replicas = max(current_replicas - 1, config["min_replicas"])
                    success = await scale_service(client_id, job_id, new_replicas)
                    if success:
                        _state[job_id]["last_scale"] = time.time()
                        _state[job_id]["low_cpu_since"] = None
                        print(f"[autoscaler] {job_id}: CPU {stats['cpu_percent']:.1f}% < {config['scale_cpu_threshold']/2}% → scale down to {new_replicas}")

        except Exception as e:
            print(f"[autoscaler] Error in autoscale loop: {e}")

        # Esperar 15 segundos antes del próximo ciclo
        await asyncio.sleep(15)


if __name__ == "__main__":
    asyncio.run(autoscale_loop())
