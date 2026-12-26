#!/usr/bin/env python3
"""nubecita-slurm-shim — envoltura HTTP fina sobre la CLI de Slurm.

Vive DENTRO de las VMs del clúster HPC de nubecita (lo instala el
cloud-init generado por hpc_backend).  La API REST de nubecita y la consola
hablan Slurm a través de este shim: los usuarios/agentes nunca necesitan la
CLI de Slurm ni SSH al clúster para operar (docs/hpc-slurm.md).

Sólo stdlib (la VM destino es Ubuntu base).  Dos modos:

  NUBECITA_SLURM_ROLE=controller   -> expone además jobs/logs/nodes
  NUBECITA_SLURM_ROLE=compute      -> sólo /health y /config/apply

Auth: header `X-Nubecita-Token` == NUBECITA_SLURM_TOKEN (si no está la env,
se deshabilita el auth — sólo para desarrollo local).

Endpoints (JSON):
  GET  /health                 -> {ok, role, slurm_state, munge}
  POST /config/apply           -> {slurm_conf, munge_key?, controller_ip?, gres_conf?}
                                  escribe configs, (re)arranca servicios
  POST /jobs/submit            -> {job_id, command, cpus, mem_mb, gpus,
                                   walltime_s, nodelist?, interactive}
                               -> {slurm_job_id, state, tmux_session?}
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
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROLE = os.environ.get("NUBECITA_SLURM_ROLE", "compute")
TOKEN = os.environ.get("NUBECITA_SLURM_TOKEN", "")
PORT = int(os.environ.get("NUBECITA_SLURM_SHIM_PORT", "7625"))
JOBS_DIR = Path("/var/spool/nubecita-slurm")
LOG_DIR = Path("/var/log/nubecita-slurm")
SLURM_ETC_DIR = Path("/etc/slurm")
SLURM_CONF = str(SLURM_ETC_DIR / "slurm.conf")
GRES_CONF = str(SLURM_ETC_DIR / "gres.conf")
CGROUP_CONF = str(SLURM_ETC_DIR / "cgroup.conf")
MUNGE_KEY = "/etc/munge/munge.key"
SLURM_STATE_DIR = Path("/var/spool/slurm/state")
SLURMD_SPOOL_DIR = Path("/var/spool/slurmd")
SLURM_LOG_DIR = Path("/var/log/slurm")

# cgroup.conf mínimo para TaskPlugin=task/cgroup + GRES de GPU.
CGROUP_CONF_CONTENT = """CgroupAutomount=yes
ConstrainCores=yes
ConstrainRAMSpace=yes
ConstrainDevices=yes
"""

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


def _wait_active(unit: str, timeout: float = 10.0) -> str:
    deadline = time.time() + timeout
    state = "unknown"
    while time.time() < deadline:
        state = _service_state(unit)
        if state == "active":
            return state
        time.sleep(0.5)
    return state


def _scontrol_job(slurm_job_id: str) -> dict:
    """scontrol show job -o => claves JobState=..., ExitCode=..., NodeList=..."""
    r = _run(["scontrol", "show", "job", str(slurm_job_id), "-o"])
    if r.returncode != 0:
        detail = (r.stderr or "").strip()[:300]
        # Un job inexistente/purgado es GONE; un controller caído/timeout es
        # UNKNOWN para no dar por terminado un job que quizá sigue vivo.
        if "invalid job id" in detail.lower() or "no jobs" in detail.lower():
            return {"state": "GONE", "detail": detail}
        return {"state": "UNKNOWN", "detail": detail}
    fields = {}
    for tok in re.findall(r"(\w+)=(\"[^\"]*\"|\S+)", r.stdout):
        k, v = tok
        fields[k] = v.strip('"')
    return fields


def _slurm_epoch(value: str) -> int:
    """StartTime/EndTime de scontrol a epoch (Slurm los emite en localtime)."""
    value = (value or "").strip()
    if not value or value in ("Unknown", "None", "N/A", "0"):
        return 0
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        try:
            return int(float(value))
        except ValueError:
            return 0


def _scontrol_state(fields: dict) -> dict:
    """Normaliza una línea de `scontrol show job[s] -o`."""
    raw_state = (fields.get("JobState") or fields.get("State") or "").split()
    state = raw_state[0] if raw_state else ""
    return {
        "slurm_job_id": _as_int(fields.get("JobId")),
        "state": state,
        "reason": _clean_reason(fields.get("Reason")
                               or fields.get("StateReason") or ""),
        "nodes": fields.get("NodeList") or "",
        "exit_code": fields.get("ExitCode", ""),
        "started_at": _slurm_epoch(fields.get("StartTime")
                                   or fields.get("Start") or ""),
        "finished_at": _slurm_epoch(fields.get("EndTime")
                                    or fields.get("End") or ""),
    }


def _scontrol_job_by_name(job_name: str) -> dict:
    """Recupera un job por JobName, incluso si ya no está en squeue.

    Slurm conserva los jobs completados durante MinJobAge, así que esto nos
    da el JobId y StartTime/EndTime aun para jobs que terminaron entre dos
    polls. Sin esto, un job corto nunca observado en RUNNING se liquidaría
    con runtime 0.
    """
    name = job_name if job_name.startswith("nub-") else f"nub-{job_name}"
    r = _run(["scontrol", "show", "jobs", "--oneliner"])
    if r.returncode != 0:
        return {}
    for line in r.stdout.splitlines():
        fields = {}
        for k, v in re.findall(r"(\w+)=(\"[^\"]*\"|\S+)", line):
            fields[k] = v.strip('"')
        if fields.get("JobName", "").strip('"') == name:
            return _scontrol_state(fields)
    return {}


def _meta_path(job_id: str) -> Path:
    return JOBS_DIR / f"{job_id}.json"


def _write_meta(job_id: str, **extra) -> None:
    data = {"job_id": job_id, "created_at": time.time(), **extra}
    _meta_path(job_id).write_text(json.dumps(data, ensure_ascii=False))


def _read_meta(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _load_meta(job_id: str = "", tmux_session: str = "") -> dict:
    """Meta local por job_id; si no, por sesión tmux o escaneando el dir."""
    candidates = []
    if job_id:
        candidates.append(job_id)
    if tmux_session.startswith("nubjob-"):
        candidates.append(tmux_session[len("nubjob-"):])
    for cid in candidates:
        meta = _read_meta(_meta_path(cid))
        if meta:
            return meta
    wanted_tmux = tmux_session or ""
    for path in sorted(JOBS_DIR.glob("*.json"), reverse=True):
        meta = _read_meta(path)
        if not meta:
            continue
        if wanted_tmux and meta.get("tmux_session") == wanted_tmux:
            return meta
    return {}


def _find_meta_by_slurm_id(slurm_job_id: int) -> dict:
    if not slurm_job_id:
        return {}
    for path in sorted(JOBS_DIR.glob("*.json"), reverse=True):
        meta = _read_meta(path)
        if int(meta.get("slurm_job_id") or 0) == int(slurm_job_id):
            return meta
    return {}


def _exit_state(meta: dict) -> dict | None:
    """Exit code escrito por el wrapper del job (tmux)."""
    exit_path = meta.get("exit_path") or ""
    if not exit_path:
        return None
    p = Path(exit_path)
    if not p.exists():
        return None
    try:
        code = int(p.read_text().strip() or "0")
    except (OSError, ValueError):
        code = 1
    return {"state": "COMPLETED" if code == 0 else "FAILED",
            "exit_code": code}


def _clean_reason(value: str) -> str:
    """squeue/scontrol usan "None" para "sin motivo"."""
    reason = (value or "").strip()
    return "" if reason in ("None", "None known", "(null)") else reason


def _squeue_job(job_name: str) -> dict:
    """Busca un job vivo por nombre; usado mientras no tengamos el id."""
    if not job_name:
        return {}
    name = job_name if job_name.startswith("nub-") else f"nub-{job_name}"
    r = _run(["squeue", "-h", "-n", name, "-o", "%i|%T|%R|%N"],
             timeout=15)
    if r.returncode != 0:
        return {}
    for line in r.stdout.splitlines():
        parts = line.split("|")
        if len(parts) < 2:
            continue
        return {"slurm_job_id": _as_int(parts[0]),
                "state": parts[1].strip(),
                "reason": _clean_reason(parts[2] if len(parts) > 2 else ""),
                "nodes": parts[3].strip() if len(parts) > 3 else ""}
    return {}


def _job_state(slurm_job_id: str, *, job_name: str = "",
               tmux_session: str = "") -> dict:
    meta = _find_meta_by_slurm_id(_as_int(slurm_job_id))
    if not meta:
        meta = _load_meta(job_name, tmux_session)
    if int(slurm_job_id or 0) > 0:
        f = _scontrol_job(slurm_job_id)
        if f.get("state") not in ("GONE", "UNKNOWN"):
            return _scontrol_state(f)
        # Sin información de scontrol: el marker/tmux manda antes que GONE.
        exited = _exit_state(meta)
        if exited:
            return exited
        if f.get("state") == "UNKNOWN":
            return f
    exited = _exit_state(meta)
    if exited:
        # El exit file manda para el resultado; scontrol aporta JobId y
        # StartTime/EndTime para liquidar con walltime real.
        final = _scontrol_job_by_name(job_name) if job_name else {}
        if final:
            final.setdefault("exit_code", exited["exit_code"])
            return final
        return exited
    if tmux_session:
        alive = _run(["tmux", "has-session", "-t", tmux_session])
        queued = _squeue_job(job_name)
        if queued:
            return queued
        # Sin allocation visible: puede estar arrancando o haber terminado.
        # scontrol conserva MinJobAge segundos los jobs completados.
        final = _scontrol_job_by_name(job_name) if job_name else {}
        if final:
            return final
        if alive.returncode == 0:
            return {"state": "PENDING", "nodes": "", "reason": "iniciando"}
        return {"state": "GONE", "exit_code": None}
    queued = _squeue_job(job_name)
    if queued:
        return queued
    final = _scontrol_job_by_name(job_name) if job_name else {}
    if final:
        return final
    return {"state": "GONE", "exit_code": None}


def _as_int(value) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _gpu_count(gres: str) -> str:
    m = re.search(r"gpu(?::[^:()]+)?:(\d+)", gres or "")
    return m.group(1) if m else "0"


def _sinfo_nodes() -> list[dict]:
    """Nodos con -o (formatos estables), no -O (sólo nombres de campos).

    %C es a/i/o/t (allocated/idle/other/total); las CPUs libres son las
    idle. %e ya viene en MB. %G trae gres, p.ej. gpu:nvidia_a10:2.
    """
    # -N: un nodo por línea. Sin él sinfo agrupa nodos con el mismo estado
    # y %N puede ser un rango tipo "cmp-[001-003]".
    r = _run(["sinfo", "-N", "-h", "-o", "%N|%T|%c|%C|%m|%e|%G"])
    out = []
    if r.returncode == 0 and r.stdout.strip():
        for line in r.stdout.splitlines():
            parts = (line.split("|") + [""] * 7)[:7]
            name = parts[0].strip().split("*")[0]
            if not name:
                continue
            cpu_parts = parts[3].split("/")
            free_cpus = _as_int(cpu_parts[1]) if len(cpu_parts) > 1 else 0
            out.append({
                "name": name,
                "state": parts[1],
                "cpus": _as_int(parts[2]),
                "free_cpus": free_cpus,
                "mem_mb": _as_int(parts[4]),
                "free_mem_mb": _as_int(parts[5]),
                "gpus": _gpu_count(parts[6]),
            })
        return out
    # Fallback para versiones/permisos donde sinfo no está disponible.
    r = _run(["scontrol", "show", "nodes", "--oneliner"])
    if r.returncode != 0:
        return []
    for line in r.stdout.splitlines():
        fields = {}
        for k, v in re.findall(r"(\w+)=(\"[^\"]*\"|\S+)", line):
            fields[k] = v.strip('"')
        name = fields.get("NodeName", "")
        if not name:
            continue
        cpus = _as_int(fields.get("CPUTot"))
        alloc = _as_int(fields.get("CPUAlloc"))
        real_mem = _as_int(fields.get("RealMemory"))
        free_mem = _as_int(fields.get("FreeMem"))
        if not free_mem:
            free_mem = max(0, real_mem - _as_int(fields.get("AllocMem")))
        out.append({
            "name": name,
            "state": fields.get("State", ""),
            "cpus": cpus,
            "free_cpus": max(0, cpus - alloc),
            "mem_mb": real_mem,
            "free_mem_mb": free_mem,
            "gpus": _gpu_count(fields.get("Gres", "")),
        })
    return out


def _slurm_time(seconds: int) -> str:
    """walltime_s exacto en formato hours:minutes:seconds.

    Slurm acepta segundos pero los redondea hacia arriba a minuto; pasar
    ``walltime_s`` como minutos (como hacía el shim) multiplicaba por 60 el
    límite real del job.
    """
    seconds = max(60, int(seconds))
    return f"{seconds // 3600}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


def _start_in_tmux(session: str, argv: list[str], logfile: Path,
                   exitfile: Path) -> None:
    """Ejecuta el job desde la controladora y captura log/exit localmente.

    Los paths de un sbatch corren en el nodo compute: allí no existen ni el
    log ni el exit code que consulta la controladora. Con srun dentro de tmux
    la salida viaja al srun local, y el wrapper registra el exit code en la
    controladora. Sirve igual para batch e interactivo y no necesita NFS.
    """
    quoted = " ".join(shlex.quote(a) for a in argv)
    full = (f"{quoted}; code=$?; echo $code > "
            f"{shlex.quote(str(exitfile))}; exit $code")
    r = _run(["tmux", "new-session", "-d", "-s", session,
              "bash", "-lc", full])
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:300]
                           or "tmux new-session falló")
    r = _run(["tmux", "pipe-pane", "-t", session, "-o",
              f"cat >> {shlex.quote(str(logfile))}"])
    if r.returncode != 0:
        _run(["tmux", "kill-session", "-t", session])
        raise RuntimeError((r.stderr or r.stdout).strip()[:300]
                           or "tmux pipe-pane falló")


def _submit(body: dict) -> dict:
    job_id = re.sub(r"[^A-Za-z0-9_.-]", "-", str(body.get("job_id") or "job"))[:64]
    command = str(body.get("command") or "")
    if not command.strip():
        raise ValueError("command vacío")
    walltime_s = max(60, int(body.get("walltime_s") or 3600))
    cpus = max(1, int(body.get("cpus") or 1))
    mem_mb = max(64, int(body.get("mem_mb") or 512))
    gpus = max(0, int(body.get("gpus") or 0))
    interactive = bool(body.get("interactive"))
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logfile = LOG_DIR / f"{job_id}.out"
    exitfile = LOG_DIR / f"{job_id}.exit"
    for p in (exitfile, logfile):
        try:
            p.unlink()
        except FileNotFoundError:
            pass

    nodelist = body.get("nodelist")
    argv = ["srun", f"--job-name=nub-{job_id}",
            f"--cpus-per-task={cpus}", f"--mem={mem_mb}M",
            f"--time={_slurm_time(walltime_s)}"]
    if gpus > 0:
        argv.append(f"--gres=gpu:{gpus}")
    if nodelist:
        argv.append(f"--nodelist={nodelist}")
    if interactive:
        # PTY para que el usuario pueda entrar a la consola al hacer attach.
        argv += ["--pty", "bash", "-lc", command]
    else:
        argv += ["bash", "-lc", command]

    session = f"nubjob-{job_id}"
    _start_in_tmux(session, argv, logfile, exitfile)
    _write_meta(job_id, slurm_job_id=0, tmux_session=session,
                kind="interactive" if interactive else "batch",
                log_path=str(logfile), exit_path=str(exitfile))
    return {"slurm_job_id": 0,
            "state": "queued",
            "tmux_session": session, "interactive": interactive,
            "log_path": str(logfile)}


def _cancel_job(slurm_job_id: str, tmux_session: str = "",
                job_name: str = "") -> dict:
    meta = _load_meta(job_name, tmux_session)
    if not tmux_session:
        tmux_session = meta.get("tmux_session") or ""
    if int(slurm_job_id or 0) > 0:
        _run(["scancel", str(slurm_job_id)])
    cancel_name = meta.get("job_id") or job_name
    if cancel_name:
        # Sin metadata (p.ej. spool limpiado) igual cancelamos por nombre:
        # el job_name estable que genera el backend es suficiente para scancel.
        _run(["scancel", f"--jobname=nub-{cancel_name}"])
    if tmux_session:
        _run(["tmux", "kill-session", "-t", tmux_session])
    return {"ok": True, "tmux_session": tmux_session}


def _apply_config(body: dict) -> tuple[int, dict]:
    conf = body.get("slurm_conf") or ""
    if not conf.strip():
        return 422, {"error": "slurm_conf vacío"}
    SLURM_ETC_DIR.mkdir(parents=True, exist_ok=True)
    Path(SLURM_CONF).write_text(conf)
    # gres.conf sólo se escribe si el caller lo manda: en compute llega
    # vacío y en controladora también (no corre slurmd).
    if "gres_conf" in body:
        Path(GRES_CONF).write_text(body.get("gres_conf") or "")
    Path(CGROUP_CONF).write_text(CGROUP_CONF_CONTENT)
    key = body.get("munge_key")
    if key:
        Path(MUNGE_KEY).parent.mkdir(parents=True, exist_ok=True)
        Path(MUNGE_KEY).write_bytes(bytes.fromhex(key))
        try:
            shutil.chown(MUNGE_KEY, "munge", "munge")
        except (LookupError, PermissionError):
            pass
        os.chmod(MUNGE_KEY, 0o400)
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    SLURM_STATE_DIR.mkdir(parents=True, exist_ok=True)
    SLURMD_SPOOL_DIR.mkdir(parents=True, exist_ok=True)
    SLURM_LOG_DIR.mkdir(parents=True, exist_ok=True)
    # slurmctld corre como SlurmUser=slurm; estos directorios son creados
    # por root desde el shim y, sin chown, slurmctld aborta con
    # "Incorrect permissions on state save loc".
    for d in (SLURM_STATE_DIR, SLURM_LOG_DIR):
        try:
            shutil.chown(d, "slurm", "slurm")
        except (LookupError, PermissionError, OSError):
            pass
    _systemctl("enable", "munge")
    munge = _wait_active("munge", 5) if _systemctl("restart", "munge") is not None else "unknown"
    unit = "slurmctld" if ROLE == "controller" else "slurmd"
    _systemctl("enable", unit)
    _systemctl("restart", unit)
    state = _wait_active(unit, 10)
    if munge != "active" or state != "active":
        return 500, {"error": "servicios slurm no activos",
                     "munge": munge, unit: state}
    return 200, {"ok": True, "role": ROLE, "slurm_state": state,
                 "munge": munge}


class _Handler(BaseHTTPRequestHandler):
    server_version = "nubecita-slurm-shim/1.1"

    def log_message(self, fmt, *args):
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
        q = parse_qs(u.query)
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
                code, obj = _apply_config(self._body())
                return self._send(code, obj)
            if ROLE != "controller":
                return self._send(404, {"error": f"{path}: sólo en el controlador"})
            if method == "POST" and path == "/jobs/submit":
                try:
                    return self._send(200, _submit(self._body()))
                except (ValueError, RuntimeError) as e:
                    return self._send(422, {"error": str(e)})
            m = re.fullmatch(r"/jobs/(\d+)", path)
            if m and method == "GET":
                return self._send(200, _job_state(
                    m.group(1),
                    job_name=(q.get("job_name") or [""])[0],
                    tmux_session=(q.get("tmux_session") or [""])[0]))
            m = re.fullmatch(r"/jobs/(\d+)/cancel", path)
            if m and method == "POST":
                body = self._body()
                return self._send(200, _cancel_job(
                    m.group(1), body.get("tmux_session") or "",
                    (q.get("job_name") or [""])[0]))
            m = re.fullmatch(r"/jobs/(\d+)/logs", path)
            if m and method == "GET":
                tail = max(1, min(_as_int((q.get("tail") or ["200"])[0]) or 200,
                                  5000))
                tmux_session = (q.get("tmux_session") or [""])[0]
                meta = _find_meta_by_slurm_id(_as_int(m.group(1)))
                if not meta:
                    meta = _load_meta("", tmux_session)
                logfile = Path(meta.get("log_path") or "")
                if not logfile.exists() and int(m.group(1)) > 0:
                    candidate = LOG_DIR / f"{m.group(1)}.out"
                    if candidate.exists():
                        logfile = candidate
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
