#!/usr/bin/env python3
import os
import sys
import json
import time
import asyncio
import sqlite3
import subprocess
from typing import Optional, Dict
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import containers
import proxy

DB = os.environ.get("CLOUDAPI_DB", "/opt/cloudapi/cloud.db")
CONTAINER_BACKEND = os.environ.get("CONTAINER_BACKEND", "docker").lower()

# Ventanas de observación por servicio: {job_id: {high_cpu_since, low_cpu_since,
# last_scale, no_requests_since}} (timestamps o None)
_state: Dict[str, Dict] = defaultdict(lambda: {
    "high_cpu_since": None,
    "low_cpu_since": None,
    "last_scale": None,
    "no_requests_since": None
})


def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


async def get_container_stats(job_id: str) -> Optional[Dict]:
    """{cpu_percent, ram_mb, replicas} promediados, o None si no hay contenedores."""
    if CONTAINER_BACKEND != "docker":
        return None

    try:
        result = subprocess.run(
            ["docker", "ps", "--filter", f"name=nb-{job_id}-", "--format", "{{.ID}}"],
            capture_output=True,
            text=True,
            timeout=5
        )

        container_ids = [cid.strip() for cid in result.stdout.splitlines() if cid.strip()]
        if not container_ids:
            return None

        stats_result = subprocess.run(
            ["docker", "stats", "--no-stream", "--format", "json"] + container_ids,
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
                cpu_str = stat.get("CPUPerc", "0%").rstrip("%")
                cpu = float(cpu_str) if cpu_str else 0.0
                mem_str = stat.get("MemUsage", "0B / 0B").split("/")[0].strip()
                ram_mb = _parse_memory(mem_str)

                total_cpu += cpu
                total_ram_mb += ram_mb
                count += 1
            except (json.JSONDecodeError, ValueError, KeyError):
                continue

        if count == 0:
            return None

        return {
            "cpu_percent": total_cpu / count,
            "ram_mb": total_ram_mb / count,
            "replicas": count
        }

    except Exception:
        return None


def _parse_memory(mem_str: str) -> float:
    mem_str = mem_str.strip()
    if not mem_str or mem_str == "0B":
        return 0.0

    multipliers = [
        ("TiB", 1024 * 1024),
        ("GiB", 1024),
        ("MiB", 1),
        ("KiB", 1 / 1024),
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

    try:
        return float(mem_str)
    except ValueError:
        return 0.0


async def record_metrics(job_id: str, stats: Dict, proxy_metrics: Dict):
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
    if CONTAINER_BACKEND != "docker":
        return False

    try:
        driver = containers.DockerContainerDriver()
        await driver.scale_service(job_id, new_replicas)

        with db() as conn:
            row = conn.execute(
                "SELECT cpu, ram_mb FROM resources WHERE client_id=? AND ref_id=? AND kind='container'",
                (client_id, job_id)
            ).fetchone()

            if row:
                current_replicas = await _get_current_replicas(job_id)
                if current_replicas and current_replicas > 0:
                    per_cpu = int(row["cpu"] or 0) // current_replicas or 1
                    per_ram = int(row["ram_mb"] or 0) // current_replicas or 0
                else:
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
    stats = await get_container_stats(job_id)
    return stats["replicas"] if stats else 0


def _hysteresis(job_id: str, stats: Dict, config: Dict, high: bool) -> bool:
    state = _state[job_id]
    cpu_percent = stats["cpu_percent"]
    cooldown = config["scale_cooldown_seconds"]
    opposite = "low_cpu_since" if high else "high_cpu_since"
    if high:
        since_key = "high_cpu_since"
        limit = config["scale_cpu_threshold"]
        window = cooldown
        cond = cpu_percent > limit
    else:
        since_key = "low_cpu_since"
        limit = config["scale_cpu_threshold"] / 2
        window = cooldown * 2
        cond = cpu_percent < limit

    if state["last_scale"]:
        if time.time() - state["last_scale"] < cooldown:
            return False

    if cond:
        if state[since_key] is None:
            state[since_key] = time.time()
            state[opposite] = None
        elif time.time() - state[since_key] >= window:
            return True
    else:
        state[since_key] = None

    return False


async def should_scale_up(job_id: str, stats: Dict, config: Dict) -> bool:
    if stats["replicas"] >= config["max_replicas"]:
        return False
    return _hysteresis(job_id, stats, config, high=True)


async def should_scale_down(job_id: str, stats: Dict, config: Dict) -> bool:
    if stats["replicas"] <= config["min_replicas"]:
        return False
    return _hysteresis(job_id, stats, config, high=False)


async def handle_scale_to_zero(job_id: str, client_id: str, config: Dict, proxy_metrics: Dict) -> bool:
    if config["min_replicas"] != 0:
        return False

    state = _state[job_id]
    rps = proxy_metrics.get("rps", 0)

    if rps > 0:
        state["no_requests_since"] = None
        return False

    idle_minutes_threshold = 5

    if state["no_requests_since"] is None:
        state["no_requests_since"] = time.time()
        return False

    elapsed_minutes = (time.time() - state["no_requests_since"]) / 60
    if elapsed_minutes >= idle_minutes_threshold:
        current_replicas = await _get_current_replicas(job_id)
        if current_replicas > 0:
            success = await scale_service(client_id, job_id, 0)
            if success:
                state["last_scale"] = time.time()
                state["no_requests_since"] = None
                await proxy.set_activator_upstream(job_id)
                print(f"[autoscaler] Scaled {job_id} to zero (idle for {elapsed_minutes:.1f} min)")
                return True

    return False


async def autoscale_loop():
    print("[autoscaler] Starting autoscaler loop")

    while True:
        try:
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

                stats = await get_container_stats(job_id)
                if not stats:
                    continue

                proxy_metrics = await proxy.get_upstream_metrics(job_id)
                await record_metrics(job_id, stats, proxy_metrics)

                current_replicas = stats["replicas"]

                if await handle_scale_to_zero(job_id, client_id, config, proxy_metrics):
                    continue

                if await should_scale_up(job_id, stats, config):
                    new_replicas = min(current_replicas + 1, config["max_replicas"])
                    success = await scale_service(client_id, job_id, new_replicas)
                    if success:
                        _state[job_id]["last_scale"] = time.time()
                        _state[job_id]["high_cpu_since"] = None
                        print(f"[autoscaler] {job_id}: CPU {stats['cpu_percent']:.1f}% > {config['scale_cpu_threshold']}% → scale up to {new_replicas}")

                elif await should_scale_down(job_id, stats, config):
                    new_replicas = max(current_replicas - 1, config["min_replicas"])
                    success = await scale_service(client_id, job_id, new_replicas)
                    if success:
                        _state[job_id]["last_scale"] = time.time()
                        _state[job_id]["low_cpu_since"] = None
                        print(f"[autoscaler] {job_id}: CPU {stats['cpu_percent']:.1f}% < {config['scale_cpu_threshold']/2}% → scale down to {new_replicas}")

        except Exception as e:
            print(f"[autoscaler] Error in autoscale loop: {e}")

        await asyncio.sleep(15)


if __name__ == "__main__":
    asyncio.run(autoscale_loop())