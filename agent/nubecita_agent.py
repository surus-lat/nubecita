#!/usr/bin/env python3
"""nubecita-agent: agente para sumar máquinas dedicadas a nubecita (W5).

Uso:
    nubecita-agent enroll --server URL --token TOKEN
    nubecita-agent run [--server URL]
    nubecita-agent pause-now     # W6.1: flag manual para indicar dueño activo
    nubecita-agent resume-now    # W6.1: borrar el flag manual

El agente se comunica SOLO hacia afuera (pull): hace heartbeat periódico,
poll de comandos, y ack de resultados. No expone ningún puerto.
"""
import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional, Protocol, Dict, Any, Tuple

# Config dir para credenciales
CONFIG_DIR = Path(os.environ.get("NUBECITA_CONFIG_DIR", "~/.config/nubecita-agent")).expanduser()
CONFIG_FILE = CONFIG_DIR / "config.json"

# Intervalo de heartbeat (segundos)
HEARTBEAT_INTERVAL = int(os.environ.get("NUBECITA_HEARTBEAT_INTERVAL", "30"))
# Timeout de poll (segundos)
POLL_TIMEOUT = int(os.environ.get("NUBECITA_POLL_TIMEOUT", "25"))


# ═══════════════════════════════════════════════════════════════════════════
# Runtime interface
# ═══════════════════════════════════════════════════════════════════════════

class Runtime(Protocol):
    """Interfaz para runtimes de VMs (KVM, Hyper-V, Lima, Fake)."""

    def create(self, vmid: int, spec: dict) -> dict:
        """Crea una VM según spec. Devuelve {vmid, status}."""
        ...

    def start(self, vmid: int) -> dict:
        """Arranca una VM."""
        ...

    def stop(self, vmid: int) -> dict:
        """Detiene una VM."""
        ...

    def delete(self, vmid: int) -> dict:
        """Elimina una VM."""
        ...

    def status(self, vmid: int) -> str:
        """Estado de una VM: running|stopped|absent."""
        ...

    def inventory(self) -> Dict[str, str]:
        """Inventario de VMs: {vmid: status}."""
        ...

    def free_capacity(self) -> dict:
        """Capacidad libre: {cpu_free, ram_free_mb, disk_free_gb, gpus}."""
        ...


class FakeRuntime:
    """Runtime fake en memoria para tests."""

    def __init__(self):
        self._vms: Dict[int, str] = {}  # vmid -> status
        self._capacity = {
            "cpu_total": 8,
            "ram_total_mb": 16384,
            "disk_total_gb": 500,
            "gpus": []
        }
        self._allocated = {
            "cpu": 0,
            "ram_mb": 0,
            "disk_gb": 0
        }

    def create(self, vmid: int, spec: dict) -> dict:
        cpu = spec.get("cpu", 1)
        ram_mb = spec.get("ram_mb", 1024)
        disk_gb = spec.get("disk_gb", 10)

        self._vms[vmid] = "running"
        self._allocated["cpu"] += cpu
        self._allocated["ram_mb"] += ram_mb
        self._allocated["disk_gb"] += disk_gb

        return {"vmid": vmid, "status": "running"}

    def start(self, vmid: int) -> dict:
        if vmid not in self._vms:
            return {"vmid": vmid, "error": "not found"}
        self._vms[vmid] = "running"
        return {"vmid": vmid, "status": "running"}

    def stop(self, vmid: int) -> dict:
        if vmid not in self._vms:
            return {"vmid": vmid, "error": "not found"}
        self._vms[vmid] = "stopped"
        return {"vmid": vmid, "status": "stopped"}

    def suspend(self, vmid: int) -> dict:
        """W6: Suspende (pausa) una VM running."""
        if vmid not in self._vms:
            return {"vmid": vmid, "error": "not found"}
        if self._vms[vmid] != "running":
            return {"vmid": vmid, "error": f"cannot suspend from {self._vms[vmid]}"}
        self._vms[vmid] = "paused"
        return {"vmid": vmid, "status": "paused"}

    def resume(self, vmid: int) -> dict:
        """W6: Reanuda una VM pausada."""
        if vmid not in self._vms:
            return {"vmid": vmid, "error": "not found"}
        if self._vms[vmid] != "paused":
            return {"vmid": vmid, "error": f"cannot resume from {self._vms[vmid]}"}
        self._vms[vmid] = "running"
        return {"vmid": vmid, "status": "running"}

    def delete(self, vmid: int) -> dict:
        if vmid in self._vms:
            del self._vms[vmid]
        return {"vmid": vmid, "status": "deleted"}

    def status(self, vmid: int) -> str:
        return self._vms.get(vmid, "absent")

    def inventory(self) -> Dict[str, str]:
        return {str(vmid): status for vmid, status in self._vms.items()}

    def free_capacity(self) -> dict:
        return {
            "cpu_free": self._capacity["cpu_total"] - self._allocated["cpu"],
            "ram_free_mb": self._capacity["ram_total_mb"] - self._allocated["ram_mb"],
            "disk_free_gb": self._capacity["disk_total_gb"] - self._allocated["disk_gb"],
            "gpus": self._capacity["gpus"]
        }


class QemuRuntime:
    """Runtime para Linux con KVM/QEMU.

    Crea VMs con qemu-system-x86_64 usando discos qcow2 overlay sobre
    una imagen base cloud-init.
    """

    def __init__(self, base_image: str = None, vm_dir: str = None):
        self._base_image = base_image or os.environ.get(
            "NUBECITA_BASE_IMAGE", "/var/lib/nubecita/images/ubuntu-24.04.qcow2"
        )
        self._vm_dir = Path(vm_dir or os.environ.get(
            "NUBECITA_VM_DIR", "/var/lib/nubecita/vms"
        ))
        self._vm_dir.mkdir(parents=True, exist_ok=True)
        self._pids: Dict[int, int] = {}  # vmid -> pid
        self._paused: Dict[int, bool] = {}  # vmid -> paused state

    def _vm_path(self, vmid: int) -> Path:
        return self._vm_dir / f"vm-{vmid}"

    def _disk_path(self, vmid: int) -> Path:
        return self._vm_path(vmid) / "disk.qcow2"

    def _cloudinit_path(self, vmid: int) -> Path:
        return self._vm_path(vmid) / "cloud-init.iso"

    def _pid_file(self, vmid: int) -> Path:
        return self._vm_path(vmid) / "qemu.pid"

    def _qmp_socket(self, vmid: int) -> Path:
        """Path del socket QMP de una VM."""
        return self._vm_path(vmid) / "qmp.sock"

    def _qemu_argv(self, vmid: int, spec: dict) -> list:
        """Genera el argv de qemu-system-x86_64."""
        cpu = spec.get("cpu", 1)
        ram_mb = spec.get("ram_mb", 1024)
        disk_path = str(self._disk_path(vmid))
        cloudinit_path = str(self._cloudinit_path(vmid))
        pid_file = str(self._pid_file(vmid))
        qmp_sock = str(self._qmp_socket(vmid))

        # SSH port forwarding: 2200 + vmid - 6100
        ssh_port = 2200 + (vmid - 6100)

        return [
            "qemu-system-x86_64",
            "-enable-kvm",
            "-cpu", "host",
            "-smp", str(cpu),
            "-m", str(ram_mb),
            "-drive", f"file={disk_path},format=qcow2,if=virtio",
            "-cdrom", cloudinit_path,
            "-netdev", f"user,id=net0,hostfwd=tcp::{ssh_port}-:22",
            "-device", "virtio-net-pci,netdev=net0",
            "-nographic",
            "-pidfile", pid_file,
            "-daemonize",
            "-qmp", f"unix:{qmp_sock},server,nowait",
        ]

    def _create_overlay_disk(self, vmid: int, size_gb: int):
        """Crea un disco qcow2 overlay sobre la imagen base."""
        import subprocess
        disk_path = self._disk_path(vmid)
        subprocess.run([
            "qemu-img", "create", "-f", "qcow2",
            "-b", self._base_image, "-F", "qcow2",
            str(disk_path), f"{size_gb}G"
        ], check=True, capture_output=True)

    def _create_cloudinit_iso(self, vmid: int, spec: dict):
        """Crea el ISO de cloud-init con las SSH keys."""
        import subprocess
        vm_path = self._vm_path(vmid)
        meta_data = vm_path / "meta-data"
        user_data = vm_path / "user-data"

        # meta-data
        meta_data.write_text(f"instance-id: vm-{vmid}\nlocal-hostname: vm-{vmid}\n")

        # user-data con SSH keys
        ssh_keys = spec.get("ssh_keys", [])
        if isinstance(ssh_keys, str):
            ssh_keys = [ssh_keys]

        user_data_content = "#cloud-config\n"
        if ssh_keys:
            user_data_content += "ssh_authorized_keys:\n"
            for key in ssh_keys:
                user_data_content += f"  - {key}\n"
        user_data.write_text(user_data_content)

        # Crear ISO
        iso_path = self._cloudinit_path(vmid)
        subprocess.run([
            "genisoimage", "-output", str(iso_path),
            "-volid", "cidata", "-joliet", "-rock",
            str(meta_data), str(user_data)
        ], check=True, capture_output=True)

    def create(self, vmid: int, spec: dict) -> dict:
        """Crea y arranca una VM QEMU."""
        import subprocess

        vm_path = self._vm_path(vmid)
        vm_path.mkdir(parents=True, exist_ok=True)

        # Crear disco overlay
        self._create_overlay_disk(vmid, spec.get("disk_gb", 10))

        # Crear cloud-init ISO
        self._create_cloudinit_iso(vmid, spec)

        # Arrancar QEMU
        argv = self._qemu_argv(vmid, spec)
        subprocess.run(argv, check=True, capture_output=True)

        # Leer PID
        pid_file = self._pid_file(vmid)
        if pid_file.exists():
            self._pids[vmid] = int(pid_file.read_text().strip())

        return {"vmid": vmid, "status": "running", "argv": argv}

    def start(self, vmid: int) -> dict:
        """Arranca una VM detenida."""
        # TODO: implementar start de VM detenida
        return {"vmid": vmid, "status": "running"}

    def stop(self, vmid: int) -> dict:
        """Detiene una VM (SIGTERM al proceso QEMU)."""
        import signal
        pid = self._pids.get(vmid)
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            del self._pids[vmid]
        return {"vmid": vmid, "status": "stopped"}

    def delete(self, vmid: int) -> dict:
        """Elimina una VM y sus archivos."""
        import shutil
        self.stop(vmid)
        vm_path = self._vm_path(vmid)
        if vm_path.exists():
            shutil.rmtree(vm_path)
        return {"vmid": vmid, "status": "deleted"}

    def _qmp(self, vmid: int, cmd: str) -> dict:
        """Envía un comando QMP a una VM y devuelve la respuesta.

        W6.1: Implementación del protocolo QMP sobre socket Unix.
        """
        qmp_sock = self._qmp_socket(vmid)
        if not qmp_sock.exists():
            return {"error": f"QMP socket not found: {qmp_sock}"}

        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(5)
            sock.connect(str(qmp_sock))

            # QMP greeting: leer el banner inicial
            greeting = sock.recv(4096)

            # Negociar capacidades
            sock.sendall(b'{"execute": "qmp_capabilities"}\n')
            sock.recv(4096)

            # Enviar el comando
            if cmd == "stop":
                sock.sendall(b'{"execute": "stop"}\n')
            elif cmd == "cont":
                sock.sendall(b'{"execute": "cont"}\n')
            elif cmd == "query-status":
                sock.sendall(b'{"execute": "query-status"}\n')
            else:
                return {"error": f"unknown QMP command: {cmd}"}

            # Leer respuesta
            resp = sock.recv(4096)
            sock.close()
            return json.loads(resp.decode())
        except Exception as e:
            return {"error": str(e)}

    def suspend(self, vmid: int) -> dict:
        """W6.1: Suspende (pausa) una VM running usando QMP."""
        result = self._qmp(vmid, "stop")
        if "error" not in result:
            if not hasattr(self, "_paused"):
                self._paused = {}
            self._paused[vmid] = True
        return result

    def resume(self, vmid: int) -> dict:
        """W6.1: Reanuda una VM pausada usando QMP."""
        result = self._qmp(vmid, "cont")
        if "error" not in result:
            if not hasattr(self, "_paused"):
                self._paused = {}
            self._paused[vmid] = False
        return result

    def status(self, vmid: int) -> str:
        """Estado de una VM."""
        pid = self._pids.get(vmid)
        if pid:
            try:
                os.kill(pid, 0)  # Check if process exists
                # W6.1: Check if paused via QMP or state cache
                if self._paused.get(vmid):
                    return "paused"
                return "running"
            except ProcessLookupError:
                del self._pids[vmid]
                self._paused.pop(vmid, None)
                return "stopped"
        vm_path = self._vm_path(vmid)
        if vm_path.exists():
            return "stopped"
        return "absent"

    def inventory(self) -> Dict[str, str]:
        """Inventario de VMs."""
        result = {}
        for vm_dir in self._vm_dir.iterdir():
            if vm_dir.name.startswith("vm-"):
                vmid = int(vm_dir.name[3:])
                result[str(vmid)] = self.status(vmid)
        return result

    def free_capacity(self) -> dict:
        """Capacidad libre (simplificado: lee /proc/meminfo, etc.)."""
        import shutil

        # CPU: número de cores
        try:
            with open("/proc/cpuinfo") as f:
                cpu_total = sum(1 for line in f if line.startswith("processor"))
        except Exception:
            cpu_total = 1

        # RAM: libre
        try:
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        ram_free_kb = int(line.split()[1])
                        break
                else:
                    ram_free_kb = 1024 * 1024
        except Exception:
            ram_free_kb = 1024 * 1024

        # Disco: espacio libre en vm_dir
        try:
            disk_stat = shutil.disk_usage(self._vm_dir)
            disk_free_gb = disk_stat.free // (1024 ** 3)
        except Exception:
            disk_free_gb = 10

        return {
            "cpu_free": cpu_total,  # Simplificado: reporta total
            "ram_free_mb": ram_free_kb // 1024,
            "disk_free_gb": disk_free_gb,
            "gpus": []
        }


# ═══════════════════════════════════════════════════════════════════════════
# W6.1: Owner Policy classes
# ═══════════════════════════════════════════════════════════════════════════

class OwnerPolicy(Protocol):
    """Protocolo para detectar si el dueño de la máquina está activo."""
    def state(self) -> Tuple[bool, str]:
        """Devuelve (owner_active, reason).

        owner_active: True si el dueño está usando la máquina
        reason: "idle_off" | "schedule" | "manual" | descripción
        """
        ...


class IdleOwnerPolicy:
    """Policy por defecto: siempre devuelve inactivo."""
    def state(self) -> Tuple[bool, str]:
        return (False, "idle_off")


class ManualFlag:
    """Policy basada en un archivo flag: pause-now lo crea, resume-now lo borra.

    El archivo flag vive en CONFIG_DIR/owner_active.flag.
    """
    def __init__(self, flag_path: Path = None):
        self._flag = flag_path or (CONFIG_DIR / "owner_active.flag")

    def state(self) -> Tuple[bool, str]:
        return (self._flag.exists(), "manual")

    def pause(self) -> None:
        """Crea el flag (dueño activo)."""
        self._flag.parent.mkdir(parents=True, exist_ok=True)
        self._flag.write_text("1")

    def resume(self) -> None:
        """Borra el flag (dueño inactivo)."""
        try:
            self._flag.unlink()
        except FileNotFoundError:
            pass


class Schedule:
    """Policy basada en ventanas horarias configurables.

    windows: lista de (hora_inicio, hora_fin) en formato 24h local.
    Ej: [(9, 18), (20, 22)] = activo de 9-18h y 20-22h.
    """
    def __init__(self, windows: list = None):
        self._windows = windows or []

    def state(self) -> Tuple[bool, str]:
        if not self._windows:
            return (False, "schedule_empty")
        import datetime
        now = datetime.datetime.now()
        hour = now.hour
        for start, end in self._windows:
            if start <= hour < end:
                return (True, "schedule")
        return (False, "schedule_off")


class LinuxIdle:
    """Policy que detecta actividad via loginctl o /proc.

    Best-effort: si no puede medir, devuelve inactivo y loggea.
    """
    def __init__(self, idle_seconds: int = 300):
        self._idle_seconds = idle_seconds

    def state(self) -> Tuple[bool, str]:
        try:
            # Intentar con loginctl
            result = subprocess.run(
                ["loginctl", "list-sessions", "--no-legend"],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode == 0 and result.stdout.strip():
                # Hay sesiones activas
                return (True, "linux_session")
        except Exception:
            pass

        try:
            # Fallback: check /proc/loadavg
            with open("/proc/loadavg") as f:
                load = float(f.read().split()[0])
            if load > 0.5:
                return (True, "linux_load")
        except Exception:
            pass

        return (False, "idle_off")


class Combined:
    """Combina múltiples policies: cualquiera activo => activo.

    La reason es la del primero activo encontrado.
    """
    def __init__(self, policies: list):
        self._policies = policies

    def state(self) -> Tuple[bool, str]:
        for p in self._policies:
            active, reason = p.state()
            if active:
                return (True, reason)
        return (False, "idle_off")


# ═══════════════════════════════════════════════════════════════════════════
# HTTP Client (stdlib only)
# ═══════════════════════════════════════════════════════════════════════════

def _http_request(method: str, url: str, headers: dict = None, body: dict = None,
                  timeout: int = 30) -> dict:
    """HTTP request usando urllib (stdlib). Devuelve JSON."""
    import urllib.request
    import urllib.error

    headers = headers or {}
    headers["Content-Type"] = "application/json"

    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        error_body = e.read().decode()
        raise Exception(f"HTTP {e.code}: {error_body}")


# ═══════════════════════════════════════════════════════════════════════════
# Agent core
# ═══════════════════════════════════════════════════════════════════════════

class Agent:
    """Agente nubecita que se comunica con el servidor."""

    def __init__(self, server: str, node_id: str, credential: str, runtime: Runtime,
                 advertise_host: str = None, owner_policy=None):
        self.server = server.rstrip("/")
        self.node_id = node_id
        self.credential = credential
        self.runtime = runtime
        self._running = False
        self._advertise_host = advertise_host  # W5.1: IP de salida advertida
        # W6.1: policy para detectar si el dueño está usando la máquina
        self._owner_policy = owner_policy if owner_policy is not None else IdleOwnerPolicy()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.credential}"}

    def _url(self, path: str) -> str:
        return f"{self.server}{path}"

    def _detect_outbound_ip(self) -> str:
        """W5.1: Detecta la IP de salida real usando el truco del socket UDP.

        Conecta un socket UDP al server_host (sin enviar nada); getsockname()
        devuelve la IP local que el kernel eligió para esa ruta. No requiere
        que el destino esté reachable.
        """
        import socket
        import urllib.parse
        try:
            # Parsear el host del servidor
            parsed = urllib.parse.urlparse(self.server)
            server_host = parsed.hostname or "8.8.8.8"
            server_port = parsed.port or (443 if parsed.scheme == "https" else 80)

            # Crear socket UDP (no envía nada, solo determina la ruta)
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect((server_host, server_port))
                ip = s.getsockname()[0]
            finally:
                s.close()
            return ip
        except Exception:
            return "0.0.0.0"  # Fallback si falla

    def _get_ssh_reach(self) -> dict:
        """W5.1: Genera ssh_reach con la IP de salida real.

        El host es la IP de salida (detectada o --advertise-host).
        El puerto por VM viene del runtime (ssh_port_for_vm).
        """
        # Determinar host
        if self._advertise_host:
            host = self._advertise_host
        else:
            host = self._detect_outbound_ip()

        # El default es puerto 22 del nodo; los puertos por VM los calcula el runtime
        # El runtime puede tener un método ssh_port_for_vm(vmid) -> port
        return {"default": {"host": host, "port": 22}}

    def heartbeat(self) -> dict:
        """Envía heartbeat al servidor."""
        inv = self.runtime.inventory()
        cap = self.runtime.free_capacity()

        # W6.1: consultar el owner_policy
        owner_active, owner_reason = self._owner_policy.state()

        body = {
            "cpu_free": cap.get("cpu_free", 0),
            "ram_free_mb": cap.get("ram_free_mb", 0),
            "disk_free_gb": cap.get("disk_free_gb", 0),
            "gpus": cap.get("gpus", []),
            "vm_states": inv,
            "ssh_reach": self._get_ssh_reach(),
            "owner_active": owner_active,
            "owner_reason": owner_reason,
        }

        return _http_request("POST", self._url("/agent/heartbeat"),
                            headers=self._headers(), body=body)

    def poll(self) -> Optional[dict]:
        """Poll para comandos pendientes (long-poll)."""
        try:
            resp = _http_request("POST", self._url("/agent/poll"),
                                headers=self._headers(), timeout=POLL_TIMEOUT + 5)
            if resp.get("command_id"):
                return resp
            return None
        except Exception as e:
            print(f"[poll] error: {e}", file=sys.stderr)
            return None

    def ack(self, command_id: int, ok: bool, result: dict = None) -> dict:
        """Envía ack de un comando completado."""
        body = {
            "command_id": command_id,
            "ok": ok,
            "result": result or {}
        }
        return _http_request("POST", self._url("/agent/ack"),
                            headers=self._headers(), body=body)

    def execute_command(self, cmd: dict) -> tuple[bool, dict]:
        """Ejecuta un comando y devuelve (ok, result)."""
        op = cmd.get("op")
        args = cmd.get("args", {})

        try:
            if op == "create_vm":
                result = self.runtime.create(args.get("vmid"), args)
                return True, result
            elif op == "start":
                result = self.runtime.start(args.get("vmid"))
                return True, result
            elif op == "stop":
                result = self.runtime.stop(args.get("vmid"))
                return True, result
            elif op == "suspend":
                # W6: suspend (pausa) una VM running
                result = self.runtime.suspend(args.get("vmid"))
                ok = "error" not in result
                return ok, result
            elif op == "resume":
                # W6: resume una VM pausada
                result = self.runtime.resume(args.get("vmid"))
                ok = "error" not in result
                return ok, result
            elif op == "delete":
                result = self.runtime.delete(args.get("vmid"))
                return True, result
            elif op == "status":
                status = self.runtime.status(args.get("vmid"))
                return True, {"status": status}
            else:
                return False, {"error": f"unknown op: {op}"}
        except Exception as e:
            return False, {"error": str(e)}

    def run(self):
        """Loop principal: heartbeat + poll + exec + ack."""
        self._running = True
        last_heartbeat = 0

        print(f"[agent] starting loop for node {self.node_id}")

        while self._running:
            now = time.time()

            # Heartbeat periódico
            if now - last_heartbeat >= HEARTBEAT_INTERVAL:
                try:
                    self.heartbeat()
                    last_heartbeat = now
                except Exception as e:
                    print(f"[heartbeat] error: {e}", file=sys.stderr)

            # Poll para comandos
            cmd = self.poll()
            if cmd:
                command_id = cmd["command_id"]
                print(f"[agent] received command {command_id}: {cmd.get('op')}")

                ok, result = self.execute_command(cmd)
                print(f"[agent] command {command_id} result: ok={ok}")

                try:
                    self.ack(command_id, ok, result)
                except Exception as e:
                    print(f"[ack] error: {e}", file=sys.stderr)

    def stop(self):
        """Detiene el loop."""
        self._running = False


# ═══════════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════════

def cmd_enroll(args):
    """Enrola el agente con un token de un solo uso."""
    import platform
    import socket

    server = args.server
    token = args.token

    hostname = socket.gethostname()
    system = platform.system().lower()
    arch = platform.machine()

    # Detectar runtime disponible
    runtime = "fake"
    if os.path.exists("/dev/kvm"):
        runtime = "kvm"
    elif system == "darwin":
        runtime = "lima"
    elif system == "windows":
        runtime = "hyperv"

    # Detectar capacidad
    cpu = os.cpu_count() or 1
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    ram_mb = int(line.split()[1]) // 1024
                    break
            else:
                ram_mb = 1024
    except Exception:
        ram_mb = 1024

    body = {
        "token": token,
        "hostname": hostname,
        "os": system,
        "arch": arch,
        "cpu": cpu,
        "ram_mb": ram_mb,
        "disk_gb": 100,  # TODO: detectar
        "gpus": [],
        "runtime": runtime,
        "agent_version": "1.0"
    }

    print(f"Enrolling {hostname} to {server}...")
    result = _http_request("POST", f"{server.rstrip('/')}/agent/enroll", body=body)

    # Guardar credencial
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    config = {
        "server": server,
        "node_id": result["node_id"],
        "credential": result["credential"]
    }
    CONFIG_FILE.write_text(json.dumps(config, indent=2))
    CONFIG_FILE.chmod(0o600)

    print(f"Enrolled successfully!")
    print(f"  node_id: {result['node_id']}")
    print(f"  config saved to: {CONFIG_FILE}")


def cmd_run(args):
    """Ejecuta el loop del agente."""
    if not CONFIG_FILE.exists():
        print(f"Error: no config found at {CONFIG_FILE}", file=sys.stderr)
        print("Run 'nubecita-agent enroll' first.", file=sys.stderr)
        sys.exit(1)

    config = json.loads(CONFIG_FILE.read_text())
    server = args.server or config["server"]
    node_id = config["node_id"]
    credential = config["credential"]

    # Elegir runtime
    runtime_name = args.runtime or os.environ.get("NUBECITA_RUNTIME", "fake")
    if runtime_name == "fake":
        runtime = FakeRuntime()
    elif runtime_name == "qemu":
        runtime = QemuRuntime()
    else:
        print(f"Unknown runtime: {runtime_name}", file=sys.stderr)
        sys.exit(1)

    # W5.1: --advertise-host o variable de entorno
    advertise_host = getattr(args, "advertise_host", None) or os.environ.get("NUBECITA_ADVERTISE_HOST")

    agent = Agent(server, node_id, credential, runtime, advertise_host=advertise_host)

    try:
        agent.run()
    except KeyboardInterrupt:
        print("\n[agent] stopping...")
        agent.stop()


def cmd_pause_now(args):
    """W6.1: Marca que el dueño está usando la máquina."""
    flag = ManualFlag()
    flag.pause()
    print("Owner flag activado — el agente reportará owner_active=True")


def cmd_resume_now(args):
    """W6.1: Marca que el dueño dejó de usar la máquina."""
    flag = ManualFlag()
    flag.resume()
    print("Owner flag desactivado — el agente reportará owner_active=False")


def main():
    parser = argparse.ArgumentParser(prog="nubecita-agent",
                                     description="Agente para nubecita")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # enroll
    p_enroll = subparsers.add_parser("enroll", help="Enrolar el agente")
    p_enroll.add_argument("--server", required=True, help="URL del servidor nubecita")
    p_enroll.add_argument("--token", required=True, help="Token de enrolamiento")

    # run
    p_run = subparsers.add_parser("run", help="Ejecutar el agente")
    p_run.add_argument("--server", help="URL del servidor (override de config)")
    p_run.add_argument("--runtime", choices=["fake", "qemu"], help="Runtime a usar")
    p_run.add_argument("--advertise-host", dest="advertise_host",
                       help="IP de salida a advertir para SSH (default: autodetectar)")

    # W6.1: pause-now / resume-now
    subparsers.add_parser("pause-now", help="Indicar que el dueño está usando la máquina")
    subparsers.add_parser("resume-now", help="Indicar que el dueño dejó de usar la máquina")

    args = parser.parse_args()

    if args.command == "enroll":
        cmd_enroll(args)
    elif args.command == "run":
        cmd_run(args)
    elif args.command == "pause-now":
        cmd_pause_now(args)
    elif args.command == "resume-now":
        cmd_resume_now(args)


if __name__ == "__main__":
    main()
