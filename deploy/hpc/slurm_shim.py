#!/usr/bin/env python3
"""nubecita-slurm-shim — envoltura HTTP fina sobre la CLI de Slurm.

Vive DENTRO de las VMs del clúster HPC de nubecita (lo instala el
cloud-init generado por hpc_backend).  La API REST de nubecita y la consola
hablan Slurm a través de este shim: los usuarios/agentes nunca necesitan la
CLI de Slurm ni SSH al clúster para operar (docs/hpc-slurm.md).

Solo stdlib (la VM destino es Ubuntu base).  Dos modos:

  NUBECITA_SLURM_ROLE=controller   -> expone además jobs/logs/nodes
  NUBECITA_SLURM_ROLE=compute      -> sólo /health y /config/apply

Auth: header `X-Nubecita-Token` == NUBECITA_SLURM_TOKEN (si no está la env,
se deshabilita el auth — sólo para desarrollo local).

Endpoints (JSON):
  GET  /health                 -> {ok, role, slurm_state, detail}
  POST /config/apply           -> {slurm_conf, munge_key?, controller_ip?}
                                  escribe configs, (re)arranca servicios
  POST /jobs/submit            -> {job_id, command, cpus, mem_mb, gpus,
                                   walltime_s, nodelist?, interactive}
                               -> {slurm_job_id, state}
  GET  /jobs/<slurm_job_id>    -> {state, exit_code, nodes, reason}
  POST /jobs/<slurm_job_id>/cancel -> {ok}
  GET  /jobs/<slurm_job_id>/logs?tail=N -> {text, path}
  GET  /nodes                  -> [{name, state, cpus, free_cpus, mem_mb,
                                   free_mem_mb, gpus}]   (sinfo)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROLE = os.environ.get("NUBECITA_SLURM_ROLE", "compute")
TOKEN = os.environ.get("NUBECITA_SLURM_TOKEN", "")
PORT = int(os.environ.get("NUBECITA_SLURM_SHIM_PORT", "7625"))
JOBS_DIR = Path("/var/spool/nubecita-slurm")
LOG_DIR = Path("/var/log/nubecita-slurm")
SLURM_CONF = "/etc/slurm/slurm.conf"
MUNGE_KEY = "/etc/munge/munge.key"

# Mapeo de estados de Slurm -> vocabulario de nubecita (docs/hpc-slurm.md §5).
STATE_MAP = {
    "PENDING": "queued",
    "RUNNING": "running",
    "COMPLETING": "running",
    "COMPLETED": "succeeded",
    "FAILED": "failed",
    "CANCELLED": "canceled",
    "CANCELLED+": "canceled",
    "NODE_FAIL": "preempted",
    "PREEMPTED": "preempted",
    "TIMEOUT": "failed",
    "BOOT_FAIL": "failed",
    "OUT_OF_MEMORY": "failed",
    "REVOKED": "preempted",
    "UNKNOWN": "queued",
}


def _run(args, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def _systemctl(action: str, unit: str) -> str:
    r = _run(["systemctl", action, unit])
    return (r.stdout + r.stderr).strip()


def _service_state(unit: str) -> str:
    r = _run(["systemctl", "is-active", unit])
    return r.stdout.strip() or "unknown"


def _scontrol_job(slurm_job_id: str) -> dict:
    """scontrol show job -o => claves JobState=..., ExitCode=..., NodeList=..."""
    r = _run(["scontrol", "show", "job", str(slurm_job_id), "-o"])
    if r.returncode != 0:
        # job terminado y purgado de la cola: mirar el log de salida.
        return {"state": "GONE", "detail": (r.stderr or "").strip()[:300]}
    fields = {}
    for tok in re.findall(r"(\w+)=(\"[^\"]*\"|\S+)", r.stdout):
        k, v = tok
        fields[k] = v.strip('"')
    return fields


def _exit_state_from_log(slurm_job_id: str) -> dict:
    """Heurística post-purga: el wrapper del script toca un marker al terminar."""
    marker = LOG_DIR / f"{slurm_job_id}.exit"
    if marker.exists():
        try:
            code = int(marker.read_text().strip() or "0")
        except ValueError:
            code = 1
        return {"state": "COMPLETED" if code == 0 else "FAILED", "exit_code": code}
    return {"state": "GONE", "exit_code": None}


def _job_state(slurm_job_id: str) -> dict:
    f = _scontrol_job(slurm_job_id)
    if f.get("state") == "GONE":
        f = _exit_state_from_log(slurm_job_id)
    else:
        f["exit_code"] = f.get("ExitCode", "")
        f["nodes"] = f.get("NodeList", "")
        f["start"] = f.get("Start", "")
        f["end"] = f.get("End", "")
        f["reason"] = f.get("Reason", "") or f.get("StateReason", "")
    return f


def _sinfo_nodes() -> list[dict]:
    r = _run(["sinfo", "-h", "-O",
              "cluster:nodelist:state:cpus:freecpu:mem:freemem:gres:available"])
    out = []
    for line in r.stdout.splitlines():
        parts = line.split("|")
        if len(parts) < 8:
            continue
        out.append({
            "name": parts[1].split("*")[0],
            "state": parts[2],
            "cpus": parts[3],
            "free_cpus": parts[4],
            "mem_mb": parts[5],
            "free_mem_mb": parts[6],
            "gpus": parts[7] if len(parts) > 7 else "",
        })
    return out


def _submit(body: dict) -> dict:
    job_id = re.sub(r"[^A-Za-z0-9_.-]", "-", str(body.get("job_id") or "job"))[:64]
    command = str(body.get("command") or "")
    if not command.strip():
        raise ValueError("command vacío")
    walltime_s = max(60, int(body.get("walltime_s") or 3600))
    cpus = max(1, int(body.get("cpus") or 1))
    mem_mb = max(64, int(body.get("mem_mb") or 512))
    gpus = max(0, int(body.get("gpus") or 0))
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    script = JOBS_DIR / f"{job_id}.sh"
    logfile = LOG_DIR / f"{job_id}.out"
    exitfile = LOG_DIR / f"{job_id}.exit"
    for p in (exitfile,):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    # El wrapper registra el exit code real aunque el job ya no esté en cola.
    inner = (
        "#!/usr/bin/env bash\n"
        "set -uo pipefail\n"
        f"{command}\n"
        "code=$?\n"
        f"echo \"$code\" > {exitfile}\n"
        "exit $code\n"
    )
    script.write_text(inner)
    script.chmod(0o755)
    args = ["sbatch",
            f"--job-name=nub-{job_id}",
            f"--output={logfile}",
            f"--error={logfile}",
            f"--cpus-per-task={cpus}",
            f"--mem={mem_mb}M",
            f"--time={max(1, walltime_s // 60)}",
            "--parsable"]
    if gpus > 0:
        args.append(f"--gres=gpu:{gpus}")
    nodelist = body.get("nodelist")
    if nodelist:
        args.append(f"--nodelist={nodelist}")
    if body.get("interactive"):
        # Sesión interactiva: srun bajo tmux para que el usuario pueda
        # adjuntarse por SSH (gateway) y seguir viviendo hasta `cancel`.
        args += ["--time=", f"--job-name=nub-{job_id}"]
        args = [a for a in args if a != "--time="]
        cmd = ["srun", f"--job-name=nub-{job_id}",
               f"--cpus-per-task={cpus}", f"--mem={mem_mb}M",
               f"--time={max(1, walltime_s // 60)}"]
        if gpus > 0:
            cmd.append(f"--gres=gpu:{gpus}")
        if nodelist:
            cmd.append(f"--nodelist={nodelist}")
        session = f"nubjob-{job_id}"
        full = (" ".join(cmd + [str(script)])
                + f"; echo $? > {exitfile}")
        _run(["tmux", "new-session", "-d", "-s", session, "bash", "-c", full])
        return {"slurm_job_id": 0, "state": "running",
                "tmux_session": session, "interactive": True}
    r = _run(args + [str(script)])
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:300] or "sbatch falló")
    slurm_job_id = int((r.stdout.strip().split(";")[0] or "0"))
    return {"slurm_job_id": slurm_job_id, "state": STATE_MAP.get("PENDING", "queued")}


class _Handler(BaseHTTPRequestHandler):
    server_version = "nubecita-slurm-shim/1.0"

    def log_message(self, fmt, *args):  # silencio en journal
        pass

    def _send(self, code: int, obj) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict:
        n = int(self.headers.get("content-length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def _authed(self) -> bool:
        if not TOKEN:
            return True
        return self.headers.get("X-Nubecita-Token", "") == TOKEN

    def _route(self, method: str) -> None:
        if not self._authed():
            return self._send(401, {"error": "unauthorized"})
        u = urlparse(self.path)
        path = u.path.rstrip("/") or "/"
        try:
            if method == "GET" and path == "/health":
                slurm_state = (_service_state("slurmctld") if ROLE == "controller"
                               else _service_state("slurmd"))
                return self._send(200, {"ok": slurm_state == "active",
                                        "role": ROLE,
                                        "slurm_state": slurm_state,
                                        "munge": _service_state("munge")})
            if method == "POST" and path == "/config/apply":
                body = self._body()
                conf = body.get("slurm_conf") or ""
                if not conf.strip():
                    return self._send(422, {"error": "slurm_conf vacío"})
                Path("/etc/slurm").mkdir(parents=True, exist_ok=True)
                Path(SLURM_CONF).write_text(conf)
                key = body.get("munge_key")
                if key:
                    Path(MUNGE_KEY).write_bytes(bytes.fromhex(key))
                    os.system(f"chown munge:munge {MUNGE_KEY}; "
                              f"chmod 400 {MUNGE_KEY}")
                _systemctl("enable", "munge")
                _systemctl("restart", "munge")
                if ROLE == "controller":
                    _systemctl("restart", "slurmctld")
                else:
                    _systemctl("restart", "slurmd")
                return self._send(200, {"ok": True})
            if ROLE != "controller":
                return self._send(404, {"error": f"{path}: sólo en el controlador"})
            if method == "POST" and path == "/jobs/submit":
                try:
                    return self._send(200, _submit(self._body()))
                except (ValueError, RuntimeError) as e:
                    return self._send(422, {"error": str(e)})
            m = re.fullmatch(r"/jobs/(\d+)", path)
            if m and method == "GET":
                return self._send(200, _job_state(m.group(1)))
            m = re.fullmatch(r"/jobs/(\d+)/cancel", path)
            if m and method == "POST":
                _run(["scancel", m.group(1)])
                return self._send(200, {"ok": True})
            m = re.fullmatch(r"/jobs/(\d+)/logs", path)
            if m and method == "GET":
                q = parse_qs(u.query)
                tail = max(1, min(int((q.get("tail") or ["200"])[0]), 5000))
                logfile = LOG_DIR / f"{m.group(1)}.out"
                # El job_id de Slurm no es el nuestro: buscar por patrón.
                if not logfile.exists():
                    cands = sorted(LOG_DIR.glob("*.out"))
                    logfile = cands[-1] if cands else logfile
                if not logfile.exists():
                    return self._send(404, {"error": "log no encontrado"})
                lines = logfile.read_text(errors="replace").splitlines()[-tail:]
                return self._send(200, {"text": "\n".join(lines),
                                        "path": str(logfile)})
            if method == "GET" and path == "/nodes":
                return self._send(200, {"nodes": _sinfo_nodes()})
            return self._send(404, {"error": f"ruta {method} {path}"})
        except Exception as e:  # noqa: BLE001 — el shim nunca muere por un job
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")


def main() -> int:
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), _Handler)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())