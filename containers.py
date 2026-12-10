"""Apache-2.0/MIT container runtime drivers for nubecita `/service` (replaces BSL Nomad by default).

Supports:
  - DockerContainerDriver (default when Docker is available or CONTAINER_BACKEND=docker)
  - Legacy Nomad HTTP adapter remains optional via CONTAINER_BACKEND=nomad or NOMAD_HOST env.
"""
from __future__ import annotations

import asyncio
import json
import shutil
from typing import Optional


class ContainerError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


async def _run_cmd(argv: list[str], timeout: float = 60.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        raise ContainerError(504, f"timeout executing {' '.join(argv[:3])}")
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


class DockerContainerDriver:
    """Ejecuta servicios/contenedores de clientes sobre Docker Engine local."""

    kind = "docker"

    def __init__(self, docker_bin: Optional[str] = None):
        self._bin = docker_bin or shutil.which("docker") or "docker"

    async def _ps_service(self, job_id: str) -> list[dict]:
        rc, out, err = await _run_cmd([
            self._bin, "ps", "-a",
            "--filter", f"label=nubecita.service={job_id}",
            "--format", "{{json .}}",
        ])
        if rc != 0:
            raise ContainerError(502, f"docker ps failed: {err.strip()[:200]}")
        rows = []
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
        return rows

    async def _container_ports(self, cname: str) -> list[int]:
        rc, out, _ = await _run_cmd([self._bin, "port", cname])
        if rc != 0:
            return []
        ports = []
        for line in out.splitlines():
            # Format: "80/tcp -> 0.0.0.0:32768"
            if ":" in line:
                try:
                    ports.append(int(line.rsplit(":", 1)[1].strip()))
                except ValueError:
                    pass
        return sorted(set(ports))

    async def create_service(
        self,
        job_id: str,
        image: str,
        cpu: int,
        ram_mb: int,
        replicas: int,
        port: int,
        client_id: str,
        env: dict = None,
        secrets: list = None,
        command: list = None,
        healthcheck_path: str = None,
        registry_auth: dict = None,
    ) -> dict:
        created: list[str] = []
        ports: list[int] = []
        try:
            for idx in range(replicas):
                cname = f"nb-{job_id}-{idx}"
                argv = [
                    self._bin, "run", "-d",
                    "--name", cname,
                    "--restart", "unless-stopped",
                    "--cpus", str(max(1, int(cpu))),
                    "--memory", f"{max(64, int(ram_mb))}m",
                    "--label", f"nubecita.service={job_id}",
                    "--label", f"nubecita.client={client_id}",
                    "--label", f"nubecita.image={image}",
                    "--label", f"nubecita.port={int(port)}",
                ]
                
                # Env vars
                if env:
                    for k, v in env.items():
                        argv.extend(["-e", f"{k}={v}"])
                
                # Secrets (TODO: integrar con vault/secrets manager)
                if secrets:
                    for s in secrets:
                        argv.extend(["-e", f"{s}_SECRET=PLACEHOLDER"])
                
                # Healthcheck
                if healthcheck_path:
                    argv.extend(["--health-cmd", f"curl -f http://localhost:{int(port)}{healthcheck_path} || exit 1"])
                    argv.extend(["--health-interval", "30s"])
                    argv.extend(["--health-timeout", "3s"])
                    argv.extend(["--health-retries", "3"])
                
                # Port mapping
                argv.extend(["-p", f"127.0.0.1::{int(port)}"])
                
                # Registry auth (TODO: implementar docker login)
                # if registry_auth:
                #     pass
                
                # Image
                argv.append(image)
                
                # Command override
                if command:
                    argv.extend(command)
                rc, out, err = await _run_cmd(argv, timeout=120.0)
                if rc != 0:
                    raise ContainerError(502, f"docker_submit_failed: {err.strip()[:200]}")
                created.append(cname)
                ports.extend(await self._container_ports(cname))
        except Exception as e:
            for cname in created:
                try:
                    await _run_cmd([self._bin, "rm", "-f", cname], timeout=20.0)
                except Exception:
                    pass
            if isinstance(e, ContainerError):
                raise
            raise ContainerError(502, f"docker_submit_failed: {e}")
        return {"job_id": job_id, "ports": ports}

    async def delete_service(self, job_id: str) -> None:
        rows = await self._ps_service(job_id)
        for r in rows:
            cid = r.get("ID") or r.get("Names")
            if cid:
                rc, _, err = await _run_cmd([self._bin, "rm", "-f", cid], timeout=30.0)
                if rc != 0:
                    raise ContainerError(502, f"docker rm failed: {err.strip()[:200]}")

    async def stop_service(self, job_id: str) -> None:
        rows = await self._ps_service(job_id)
        if not rows:
            raise ContainerError(404, "servicio no encontrado en docker")
        for r in rows:
            cid = r.get("ID") or r.get("Names")
            if cid:
                await _run_cmd([self._bin, "stop", cid], timeout=30.0)

    async def start_service(self, job_id: str) -> None:
        rows = await self._ps_service(job_id)
        if not rows:
            raise ContainerError(404, "servicio no encontrado en docker")
        for r in rows:
            cid = r.get("ID") or r.get("Names")
            if cid:
                rc, _, err = await _run_cmd([self._bin, "start", cid], timeout=30.0)
                if rc != 0:
                    raise ContainerError(502, f"docker start failed: {err.strip()[:200]}")

    async def scale_service(self, job_id: str, count: int) -> None:
        rows = await self._ps_service(job_id)
        if not rows:
            raise ContainerError(404, "servicio no encontrado en docker")
        cur = len(rows)
        if count < cur:
            for r in rows[count:]:
                cid = r.get("ID") or r.get("Names")
                if cid:
                    await _run_cmd([self._bin, "rm", "-f", cid], timeout=30.0)
        elif count > cur:
            # Inspect first container for image/cpu/mem/port/client
            first = rows[0].get("ID") or rows[0].get("Names")
            rc, out, err = await _run_cmd([self._bin, "inspect", first], timeout=15.0)
            if rc != 0:
                raise ContainerError(502, f"docker inspect failed: {err.strip()[:200]}")
            info = json.loads(out)[0]
            labels = (info.get("Config") or {}).get("Labels") or {}
            image = labels.get("nubecita.image") or (info.get("Config") or {}).get("Image", "nginx:alpine")
            port = int(labels.get("nubecita.port") or 80)
            client_id = labels.get("nubecita.client", "client")
            hc = info.get("HostConfig") or {}
            nano = int(hc.get("NanoCpus") or 1_000_000_000)
            cpu = max(1, nano // 1_000_000_000)
            ram_mb = max(64, int(hc.get("Memory") or 256 * 1024 * 1024) // (1024 * 1024))
            existing_names = {r.get("Names", "") for r in rows}
            idx = 0
            for _ in range(count - cur):
                while f"nb-{job_id}-{idx}" in existing_names:
                    idx += 1
                cname = f"nb-{job_id}-{idx}"
                existing_names.add(cname)
                rc, _, err = await _run_cmd([
                    self._bin, "run", "-d", "--name", cname,
                    "--restart", "unless-stopped",
                    "--cpus", str(cpu), "--memory", f"{ram_mb}m",
                    "--label", f"nubecita.service={job_id}",
                    "--label", f"nubecita.client={client_id}",
                    "--label", f"nubecita.image={image}",
                    "--label", f"nubecita.port={port}",
                    "-p", f"127.0.0.1::{port}",
                    image,
                ], timeout=120.0)
                if rc != 0:
                    raise ContainerError(502, f"docker scale up failed: {err.strip()[:200]}")

    async def logs(self, job_id: str, tail: int = 200) -> str:
        rows = await self._ps_service(job_id)
        parts = []
        for r in rows:
            cid = r.get("ID") or r.get("Names")
            name = r.get("Names") or cid
            if not cid:
                continue
            rc, out, err = await _run_cmd([self._bin, "logs", "--tail", str(tail), cid], timeout=15.0)
            txt = (out + err).strip()
            parts.append(f"=== {name} ===\n{txt}")
        return "\n".join(parts)

    async def service_ports(self, job_id: str) -> list[int]:
        rows = await self._ps_service(job_id)
        ports: list[int] = []
        for r in rows:
            cid = r.get("ID") or r.get("Names")
            if cid:
                ports.extend(await self._container_ports(cid))
        return sorted(set(ports))

    async def health(self) -> dict:
        if not shutil.which(self._bin):
            return {"status": "down", "error": "docker CLI not installed"}
        rc, out, err = await _run_cmd([self._bin, "version", "--format", "{{.Server.Version}}"], timeout=5.0)
        if rc != 0:
            return {"status": "down", "error": err.strip()[:200]}
        return {"status": "up", "backend": "docker", "version": out.strip()}


class IncusContainerDriver:
    """Ejecuta contenedores OCI sobre Incus 7.0 LTS (Apache-2.0, sin CLA)."""

    kind = "incus"

    def __init__(self, incus_bin: Optional[str] = None, project: str = "default"):
        self._bin = incus_bin or shutil.which("incus") or "incus"
        self._project = project

    def _base_cmd(self) -> list[str]:
        return [self._bin, "--project", self._project]

    async def deploy(self, job_id: str, client_id: str, image: str,
                     cpu: int = 1, ram_mb: int = 256, replicas: int = 1,
                     port: int = 8080, env: Optional[dict] = None) -> dict:
        containers = []
        img_ref = image if ":" in image else f"{image}:latest"
        oci_img = img_ref if img_ref.startswith("docker:") else f"docker:{img_ref}"
        for idx in range(max(1, int(replicas))):
            cname = f"nb-{job_id}-{idx}"
            cmd = self._base_cmd() + [
                "launch", oci_img, cname,
                "-c", f"limits.cpu={int(cpu)}",
                "-c", f"limits.memory={int(ram_mb)}MiB",
                "-c", f"user.nubecita.service={job_id}",
                "-c", f"user.nubecita.client={client_id}",
                "-c", f"user.nubecita.port={int(port)}",
            ]
            rc, _, err = await _run_cmd(cmd, timeout=120.0)
            if rc != 0:
                raise ContainerError(502, f"incus launch failed: {err.strip()[:200]}")
            containers.append(cname)
        return {"job_id": job_id, "backend": "incus", "containers": containers, "ports": []}

    async def status(self, job_id: str) -> dict:
        rc, out, err = await _run_cmd(self._base_cmd() + ["list", "--format", "json"], timeout=15.0)
        if rc != 0:
            raise ContainerError(502, f"incus list failed: {err.strip()[:200]}")
        try:
            items = json.loads(out or "[]")
        except ValueError:
            items = []
        matched = [i for i in items if (i.get("config") or {}).get("user.nubecita.service") == job_id]
        if not matched:
            return {"status": "absent", "running": 0, "total": 0, "ports": []}
        running = sum(1 for i in matched if str(i.get("status", "")).lower() == "running")
        return {
            "status": "running" if running > 0 else "stopped",
            "running": running,
            "total": len(matched),
            "ports": [],
        }

    async def stop(self, job_id: str) -> None:
        st = await self.status(job_id)
        if st["total"] == 0:
            return
        rc, out, _ = await _run_cmd(self._base_cmd() + ["list", "--format", "json"], timeout=15.0)
        for item in json.loads(out or "[]"):
            if (item.get("config") or {}).get("user.nubecita.service") == job_id:
                await _run_cmd(self._base_cmd() + ["delete", "--force", item["name"]], timeout=30.0)

    async def logs(self, job_id: str, tail: int = 200) -> str:
        rc, out, _ = await _run_cmd(self._base_cmd() + ["list", "--format", "json"], timeout=15.0)
        parts = []
        for item in json.loads(out or "[]"):
            if (item.get("config") or {}).get("user.nubecita.service") == job_id:
                _, lout, lerr = await _run_cmd(
                    self._base_cmd() + ["console", "--show-log", item["name"]], timeout=15.0
                )
                parts.append(f"=== {item['name']} ===\n{(lout + lerr)[-4000:]}")
        return "\n".join(parts)

    async def health(self) -> dict:
        if not shutil.which(self._bin):
            return {"status": "down", "error": "incus CLI not installed"}
        rc, out, err = await _run_cmd([self._bin, "version"], timeout=5.0)
        if rc != 0:
            return {"status": "down", "error": err.strip()[:200]}
        return {"status": "up", "backend": "incus", "version": out.strip()}
