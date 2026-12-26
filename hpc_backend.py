#!/usr/bin/env python3
"""HPC / Slurm: clústeres por usuario con interfaz 100% REST (sin CLI).

Modelo de producto (decisiones 24/12, ver docs/hpc-slurm.md):
  * El usuario crea SU clúster (1 VM controladora + N VMs compute).  El
    clúster es cálido desde el alta ("cluster creation warms the resources"):
    las VMs nacen con Slurm + el nubecita-slurm-shim instalados.
  * Los jobs (batch e interactivos) se envían por REST:
        POST /hpc/clusters/{id}/jobs
    La API/consola hablan Slurm a través del shim; la CLI de Slurm nunca es
    necesaria para el usuario ni para agentes.
  * Facturación: al enviar un job se CALCULA y RETIENE el estimado
    (walltime × tasa interrumpible de los recursos pedidos); al terminar se
    cobra el walltime real y se REEMBOLSA la diferencia (ledger credit_events:
    hold / settle / refund).
  * Todos los nodos son INTERRUPTABLES (descuento W6): los jobs pueden ser
    preempted y el estado lo dice (`preempted` + reason).
  * GPUs: asignación física por el inventario existente (reserva por VM);
    el placement de jobs GPU usa best-fit de VRAM con el contrato de
    gpu-mux (lease = GPU del nodo compute, slot = job).  Integración plena
    con el planner de gpu-mux: backlog (docs/hpc-slurm.md §9).
  * Los logs viven en las VMs del clúster: desaparecen al borrar el clúster
    (la API lo dice con 410 `logs_gone`).

Vocabulario de estados (idéntico para clústeres y jobs):
  clúster: provisioning -> running <-> stopped, failed, deleting -> deleted
  job:     queued -> provisioning -> running ->
           succeeded | failed | canceled | preempted
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import shlex
import time
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import slurm_bridge
from slurm_bridge import HttpSlurmBridge, MemorySlurmBridge, SlurmBridgeError

log = logging.getLogger(__name__)

# Se setea en install() con el módulo app (mismo patrón que ai_endpoints).
_m = None

HPC_INTERVAL = float(os.environ.get("NUBECITA_HPC_INTERVAL", "10"))
HPC_VM_IMAGE = os.environ.get("NUBECITA_HPC_VM_IMAGE", "ubuntu-24.04")
HPC_VM_TEMPLATE = os.environ.get("NUBECITA_HPC_VM_TEMPLATE", "ubuntu-24.04")
HPC_IDLE_STOP_MIN = float(os.environ.get("NUBECITA_HPC_IDLE_STOP_MIN", "120"))
HPC_MAX_WALLTIME_S = int(os.environ.get("NUBECITA_HPC_MAX_WALLTIME_S", str(72 * 3600)))
HPC_MAX_CLUSTERS_PER_USER = int(os.environ.get("NUBECITA_HPC_MAX_CLUSTERS", "3"))
HPC_MAX_COMPUTE = int(os.environ.get("NUBECITA_HPC_MAX_COMPUTE", "16"))
SHIM_PORT = slurm_bridge.SHIM_PORT

# Override de bridge para tests: {cluster_id: bridge} ocallable(row)->bridge.
_BRIDGE_OVERRIDE: Any = None

CLUSTER_TERMINAL = {"deleted"}
JOB_ACTIVE = {"queued", "provisioning", "running"}
JOB_TERMINAL = {"succeeded", "failed", "canceled", "preempted"}

_SLURM_STATE_MAP = {
    "PENDING": "queued", "RUNNING": "running", "COMPLETING": "running",
    "COMPLETED": "succeeded", "FAILED": "failed", "CANCELLED": "canceled",
    "CANCELLED+": "canceled", "NODE_FAIL": "preempted", "PREEMPTED": "preempted",
    "TIMEOUT": "failed", "BOOT_FAIL": "failed", "OUT_OF_MEMORY": "failed",
    "REVOKED": "preempted", "GONE": "failed",
}

router = APIRouter(tags=["hpc"])


class ClusterCreate(BaseModel):
    name: str = Field(min_length=1, max_length=42)
    compute_count: int = Field(default=2, ge=1, le=HPC_MAX_COMPUTE)
    cpu: int = Field(default=4, ge=1, le=64)          # por nodo compute
    ram_gb: int = Field(default=8, ge=1, le=512)      # por nodo compute
    disk_gb: int = Field(default=20, ge=8, le=2048)   # por nodo compute
    gpu: int = Field(default=0, ge=0, le=8)           # GPUs por nodo compute
    gpu_model: str = Field(default="", max_length=63)
    gpu_vram_mb: int = Field(default=0, ge=0)         # VRAM demandada por job GPU


class JobCreate(BaseModel):
    command: str = Field(min_length=1, max_length=65536)
    name: Optional[str] = Field(default=None, max_length=42)
    cpus: int = Field(default=1, ge=1, le=64)
    mem_mb: int = Field(default=512, ge=64, le=1048576)
    gpus: int = Field(default=0, ge=0, le=8)
    walltime_s: int = Field(default=3600, ge=60, le=HPC_MAX_WALLTIME_S)
    interactive: bool = False


# ─────────────────────────────────────────────────────────────────────────────
# Helpers básicos
# ─────────────────────────────────────────────────────────────────────────────

def _app():
    if _m is None:
        raise RuntimeError("hpc_backend no inicializado")
    return _m


def _now() -> float:
    return time.time()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(6)}"


def _safe_name(name: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:32] or "hpc"


def _owner_or_admin(client: dict) -> bool:
    return client.get("role") == "admin"


def _get_cluster(cluster_id: str, client: dict) -> dict:
    with _app().db() as c:
        row = c.execute("SELECT * FROM hpc_clusters WHERE id=?",
                        (cluster_id,)).fetchone()
    if not row or row["status"] in CLUSTER_TERMINAL:
        raise HTTPException(404, "clúster HPC no encontrado")
    if row["client_id"] != client["id"] and not _owner_or_admin(client):
        raise HTTPException(404, "clúster HPC no encontrado")
    return dict(row)


def _get_job(job_id: str, client: dict) -> dict:
    with _app().db() as c:
        row = c.execute("SELECT * FROM hpc_jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        raise HTTPException(404, "job HPC no encontrado")
    if row["client_id"] != client["id"] and not _owner_or_admin(client):
        raise HTTPException(404, "job HPC no encontrado")
    return dict(row)


def _update_cluster(cluster_id: str, **fields) -> None:
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    with _app().db() as c:
        c.execute(f"UPDATE hpc_clusters SET {sets}, updated_at=? WHERE id=?",
                  (*fields.values(), _now(), cluster_id))


def _update_job(job_id: str, **fields) -> None:
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    with _app().db() as c:
        c.execute(f"UPDATE hpc_jobs SET {sets}, updated_at=? WHERE id=?",
                  (*fields.values(), _now(), job_id))


def _cluster_vms(cluster_id: str) -> list[dict]:
    with _app().db() as c:
        rows = c.execute("SELECT * FROM hpc_vms WHERE cluster_id=? ORDER BY role, vmid",
                         (cluster_id,)).fetchall()
    return [dict(r) for r in rows]


def _serialize_cluster(row: dict, *, vms: Optional[list] = None) -> dict:
    d = {k: row[k] for k in ("id", "client_id", "name", "status", "error",
                             "compute_count", "cpu", "ram_gb", "disk_gb",
                             "gpu", "gpu_model", "gpu_vram_mb",
                             "created_at", "updated_at")}
    d["vm_count"] = len(vms) if vms is not None else row.get("vm_count", 0)
    if vms is not None:
        d["vms"] = vms
    d["links"] = {"self": f"/hpc/clusters/{row['id']}",
                  "jobs": f"/hpc/clusters/{row['id']}/jobs",
                  "nodes": f"/hpc/clusters/{row['id']}/nodes"}
    if row.get("controller_ip"):
        d["controller_ip"] = row["controller_ip"]
    if vms:
        ctl = next((v for v in vms if v.get("role") == "controller"), None)
        if ctl:
            domain = getattr(_app(), "SSH_DOMAIN", "") or ""
            host = ctl.get("host_id") or ""
            d["controller"] = {
                "vmid": ctl.get("vmid", 0),
                "host_id": host,
                "ip": row.get("controller_ip", ""),
                "ssh": f"ssh {host}@{domain}" if host and domain else "",
            }
    if row["status"] == "provisioning":
        d["next"] = {"action": "wait_until_running", "method": "GET",
                     "path": f"/hpc/clusters/{row['id']}"}
    elif row["status"] == "stopped":
        d["next"] = {"action": "start_cluster", "method": "POST",
                     "path": f"/hpc/clusters/{row['id']}/start"}
    return d


def _serialize_job(row: dict) -> dict:
    d = {k: row[k] for k in ("id", "cluster_id", "client_id", "name", "kind",
                             "cpus", "mem_mb", "gpus", "bound_node",
                             "walltime_s", "state",
                             "reason", "slurm_job_id", "credits_held",
                             "credits_charged", "credits_refunded",
                             "started_at", "finished_at", "created_at",
                             "updated_at")}
    d["links"] = {"self": f"/hpc/jobs/{row['id']}",
                  "logs": f"/hpc/jobs/{row['id']}/logs",
                  "cancel": f"/hpc/jobs/{row['id']}/cancel"}
    if row["kind"] == "interactive":
        session = row.get("tmux_session") or ""
        access = {
            "mode": "interactive",
            "tmux_session": session,
            "attach": f"tmux attach -t {session}" if session else "",
            "close": f"POST /hpc/jobs/{d['id']}/cancel",
        }
        if session:
            # La UI ya no exige adivinar la controladora: el comando SSH
            # completo (gateway de Nubecita) queda junto al attach de tmux.
            try:
                with _app().db() as c:
                    ctl = c.execute(
                        "SELECT host_id FROM hpc_vms WHERE cluster_id=? "
                        "AND role='controller' ORDER BY vmid LIMIT 1",
                        (row["cluster_id"],)).fetchone()
                    clu = c.execute(
                        "SELECT controller_ip FROM hpc_clusters WHERE id=?",
                        (row["cluster_id"],)).fetchone()
                host = (ctl["host_id"] if ctl else "") or ""
                domain = getattr(_app(), "SSH_DOMAIN", "") or ""
                access["controller_host"] = host
                access["controller_ip"] = (clu["controller_ip"] if clu else "") or ""
                if host and domain:
                    access["ssh"] = f"ssh -t {host}@{domain} tmux attach -t {session}"
                    access["note"] = ("Conectate con `ssh` y ejecutá "
                                      "`tmux attach -t <tmux_session>`.")
                else:
                    access["note"] = ("La controladora todavía no tiene acceso SSH "
                                      "publicado; esperá a que el clúster esté running.")
            except Exception:
                log.exception("hpc job %s: no se pudo armar acceso SSH", row["id"])
                access["note"] = ("SSH a la controladora del clúster y ejecutá "
                                  "`tmux attach -t <tmux_session>`.")
        else:
            access["note"] = "La sesión tmux aparece cuando Slurm acepta el job."
        d["access"] = access
    if row["state"] in JOB_ACTIVE:
        d["next"] = {"action": "poll_state", "method": "GET",
                     "path": f"/hpc/jobs/{row['id']}"}
    return d


# ─────────────────────────────────────────────────────────────────────────────
# Créditos: hold al submit, settle+refund al terminar
# ─────────────────────────────────────────────────────────────────────────────

def job_hourly(cpus: int, mem_mb: int, gpus: int, gpu_model: str) -> float:
    """Tasa/hora de un job = tasa de VM equivalente, SIEMPRE interrumpible."""
    return _app().vm_hourly_cost(cpus, mem_mb, 0, gpus, gpu_model or "",
                                 interruptible=True)


def estimate_job_credits(job: dict) -> float:
    hourly = job_hourly(job["cpus"], job["mem_mb"], job["gpus"],
                        job.get("gpu_model", ""))
    return round(hourly * job["walltime_s"] / 3600.0, 6)


def _hold_credits(client: dict, job_id: str, amount: float) -> None:
    """Retención atómica: BEGIN IMMEDIATE + check + débito + ledger."""
    m = _app()
    with m.db() as c:
        c.execute("BEGIN IMMEDIATE")
        bal = c.execute("SELECT COALESCE(credits,0) FROM users WHERE username=?",
                        (client["id"],)).fetchone()[0]
        if float(bal) < amount:
            c.execute("ROLLBACK")
            raise HTTPException(402, {
                "code": "insufficient_credits",
                "detail": (f"el job cuesta ~{amount:.3f} créditos y el saldo "
                           f"es {float(bal):.3f}"),
                "next": {"action": "top_up_or_reduce", "method": "GET",
                         "path": "/me/credits"}})
        c.execute("UPDATE users SET credits = credits - ? WHERE username=?",
                  (amount, client["id"]))
        c.execute("INSERT INTO credit_events (username, delta, reason) "
                  "VALUES (?,?,?)",
                  (client["id"], -amount, f"hpc hold {job_id}"))


def settle_job(job_id: str, *, final_state: str, reason: str = "",
               runtime_s: Optional[float] = None) -> None:
    """Cierra un job: cobra walltime real, reembolsa el resto del hold."""
    m = _app()
    with m.db() as c:
        row = c.execute("SELECT * FROM hpc_jobs WHERE id=?", (job_id,)).fetchone()
        if not row or row["state"] in JOB_TERMINAL:
            return
        job = dict(row)
        hold = float(job["credits_held"] or 0)
        if runtime_s is None and job.get("started_at") and job.get("finished_at"):
            runtime_s = max(0.0, job["finished_at"] - job["started_at"])
        runtime_s = min(float(runtime_s or 0.0), job["walltime_s"] * 1.05)
        hourly = job_hourly(job["cpus"], job["mem_mb"], job["gpus"],
                            job.get("gpu_model", ""))
        charge = min(hold, round(hourly * runtime_s / 3600.0, 6))
        refund = max(0.0, round(hold - charge, 6))
        now = _now()
        finished_at = float(job.get("finished_at") or 0) or now
        c.execute("UPDATE hpc_jobs SET state=?, reason=?, finished_at=?, "
                  "credits_charged=?, credits_refunded=?, updated_at=? WHERE id=?",
                  (final_state, reason[:300], finished_at, charge, refund,
                   now, job_id))
        if refund > 0:
            c.execute("UPDATE users SET credits = credits + ? WHERE username=?",
                      (refund, job["client_id"]))
            c.execute("INSERT INTO credit_events (username, delta, reason) "
                      "VALUES (?,?,?)",
                      (job["client_id"], refund, f"hpc refund {job_id}"))
        log.info("hpc job %s -> %s (charge=%.4f refund=%.4f)", job_id,
                 final_state, charge, refund)


# ─────────────────────────────────────────────────────────────────────────────
# Placement de jobs GPU (contrato gpu-mux: lease=GPU del nodo, slot=job)
# ─────────────────────────────────────────────────────────────────────────────

def plan_gpu_node(job: dict, vms: list[dict], active_jobs: list[dict]) -> Optional[str]:
    """Best-fit de VRAM entre nodos compute con GPU libres (contrato gpu-mux).

    Devuelve el NodeName a constrainear (sbatch --nodelist) o None si el job
    no pide GPU / no hay nodo que satisfaga la VRAM (entonces Slurm decide).
    Best-fit = el nodo con MENOS VRAM libre suficiente, para dejar las GPUs
    grandes libres (misma política que gpu-mux BestFitLeasePlanner).
    """
    if int(job.get("gpus") or 0) <= 0:
        return None
    need_mb = int(job.get("gpu_vram_mb") or 0)
    busy = {j.get("bound_node") for j in active_jobs
            if int(j.get("gpus") or 0) > 0 and j["id"] != job["id"]}
    candidates = []
    for vm in vms:
        if vm["role"] != "compute" or int(vm.get("gpus") or 0) <= 0:
            continue
        if vm["name"] in busy:
            continue
        cap_mb = int(vm.get("gpu_vram_mb") or 0) or (need_mb or 0)
        if need_mb and cap_mb and cap_mb < need_mb:
            continue
        candidates.append((cap_mb, vm["name"]))
    if not candidates:
        return None
    candidates.sort()  # best-fit: capacidad suficiente más chica primero
    return candidates[0][1]


# ─────────────────────────────────────────────────────────────────────────────
# Generación de configs Slurm + cloud-init (puras: testeables)
# ─────────────────────────────────────────────────────────────────────────────

def _shim_source_b64() -> str:
    src = Path(__file__).resolve().parent / "deploy" / "hpc" / "slurm_shim.py"
    return base64.b64encode(src.read_bytes()).decode()


def slurm_conf(cluster_id: str, vms: list[dict], controller_ip: str) -> str:
    """slurm.conf con las IPs reales (se aplica cuando todas las VMs tienen IP).

    SlurmctldHost es obligatorio desde Slurm 23.x (SlurmctldAddr solo no
    alcanza), GresTypes se declara una sola vez y RealMemory/CPUs se imponen
    con config_overrides para que la VM no quede DOWN por diferencias de
    redondeo de RAM/CPU.
    """
    cid = _safe_name(cluster_id)[-8:]
    compute = [v for v in vms if v["role"] == "compute"]
    controller = next((v for v in vms if v["role"] == "controller"), None)
    ctl_name = (controller or {}).get("name") or f"ctl-{cid}"
    ctl_addr = controller_ip or (controller or {}).get("ip") or ""
    host = f"{ctl_name}({ctl_addr})" if ctl_addr else ctl_name
    has_gpu = any(int(v.get("gpus") or 0) > 0 for v in compute)
    lines = [
        f"ClusterName=nubecita-{cid}",
        "SlurmUser=slurm",
        "AuthType=auth/munge",
        f"SlurmctldHost={host}",
        "StateSaveLocation=/var/spool/slurm/state",
        "SlurmdSpoolDir=/var/spool/slurmd",
        "SlurmctldPidFile=/var/run/slurmctld.pid",
        "SlurmdPidFile=/var/run/slurmd.pid",
        "SlurmctldLogFile=/var/log/slurm/slurmctld.log",
        "SlurmdLogFile=/var/log/slurm/slurmd.log",
        "SlurmctldDebug=info",
        # Nubecita no manda mail desde Slurm; /bin/mail no existe en Ubuntu
        # base y slurmctld registra "Configured MailProg is invalid".
        "MailProg=/bin/true",
        "SlurmdDebug=info",
        "SlurmdUser=root",
        "SlurmdParameters=config_overrides",
        "ProctrackType=proctrack/linuxproc",
        "TaskPlugin=task/cgroup",
        "SelectType=select/cons_tres",
        "SelectTypeParameters=CR_Core_Memory",
        "SchedulerType=sched/backfill",
        "ReturnToService=1",
        "JobCompType=jobcomp/none",
        "AccountingStorageType=accounting_storage/none",
    ]
    if ctl_addr:
        lines.append(f"SlurmctldAddr={ctl_addr}")
    if has_gpu:
        lines.append("GresTypes=gpu")
    names = []
    for vm in compute:
        name = vm["name"]
        names.append(name)
        entry = (f"NodeName={name} NodeAddr={vm.get('ip') or 'UNRESOLVED'} "
                 f"CPUs={vm['cpu']} RealMemory={vm['ram_mb']} "
                 f"Sockets=1 CoresPerSocket={vm['cpu']} ThreadsPerCore=1 "
                 f"State=UNKNOWN")
        if int(vm.get("gpus") or 0) > 0:
            gres = re.sub(r"[^A-Za-z0-9_]+", "_", vm.get("gpu_model") or "gpu")
            entry += f" Gres=gpu:{gres}:{vm['gpus']}"
        lines.append(entry)
    part = ",".join(names) if names else "NULL"
    lines.append(f"PartitionName=hpc Nodes={part} Default=YES "
                 f"MaxTime=INFINITE State=UP OverSubscribe=EXCLUSIVE")
    return "\n".join(lines) + "\n"


def gres_conf(vm: dict) -> str:
    """gres.conf para un nodo compute; vacío si no tiene GPU."""
    gpus = int(vm.get("gpus") or 0)
    if gpus <= 0:
        return ""
    gres = re.sub(r"[^A-Za-z0-9_]+", "_", vm.get("gpu_model") or "gpu")
    return "\n".join(
        f"Name=gpu Type={gres} File=/dev/nvidia{i}" for i in range(gpus)
    ) + "\n"


def _shim_unit_and_start(role: str, token: str) -> list[str]:
    return [
        "mkdir -p /opt/nubecita",
        f"echo {_shim_source_b64()} | base64 -d > /opt/nubecita/slurm_shim.py",
        "cat > /etc/systemd/system/nubecita-slurm-shim.service <<'EOF'\n"
        "[Unit]\n"
        "Description=nubecita slurm shim\n"
        "After=network-online.target\n"
        "[Service]\n"
        f"Environment=NUBECITA_SLURM_ROLE={role}\n"
        f"Environment=NUBECITA_SLURM_TOKEN={token}\n"
        "ExecStart=/usr/bin/python3 /opt/nubecita/slurm_shim.py\n"
        "Restart=always\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
        "EOF",
        "systemctl daemon-reload",
        "systemctl enable --now nubecita-slurm-shim",
    ]


def _apt_slurm() -> list[str]:
    return [
        "export DEBIAN_FRONTEND=noninteractive",
        "apt-get update -qq",
        "(apt-get install -y -qq munge slurmctld slurmd slurm-client python3 tmux "
        "|| apt-get install -y -qq munge slurm-wlm python3 tmux)",
    ]


def _vm_hostname(vms: list[dict], role: str, fallback: str = "") -> str:
    for vm in vms:
        if vm.get("role") == role:
            return str(vm.get("name") or fallback)
    return fallback


def _hostname_setup(name: str) -> list[str]:
    """El cloud-init del agente pone hostname=vm-<vmid>; Slurm exige que
    slurm.conf nombre al controller/nodo por su hostname real."""
    if not name:
        return []
    quoted = shlex.quote(name)
    return [
        f"hostnamectl set-hostname {quoted}",
        f"grep -qE '^[0-9.]+\\s+{re.escape(name)}\\s*$' /etc/hosts "
        f"|| echo '127.0.1.1 {name}' >> /etc/hosts",
    ]


def controller_user_data(cluster: dict, vms: list[dict], shim_token: str,
                         vm_name: str = "") -> str:
    name = vm_name or _vm_hostname(vms, "controller")
    lines = [
        "#!/usr/bin/env bash",
        "set -euxo pipefail",
        "exec > >(tee -a /var/log/nubecita-hpc-bootstrap.log) 2>&1",
    ]
    lines += _hostname_setup(name)
    lines += _apt_slurm()
    lines += [
        "install -d -m 755 /etc/slurm /var/spool/slurm/state /var/log/slurm "
        "/var/spool/nubecita-slurm /var/log/nubecita-slurm",
        # Config placeholder: el worker de nubecita aplica la real con IPs.
        'printf "ClusterName=nubecita\\nSlurmUser=slurm\\n" > /etc/slurm/slurm.conf',
        "systemctl enable munge || true",
    ]
    lines += _shim_unit_and_start("controller", shim_token)
    return "\n".join(lines) + "\n"


def compute_user_data(cluster: dict, vms: list[dict], shim_token: str,
                      vm_name: str = "") -> str:
    name = vm_name or _vm_hostname(vms, "compute")
    lines = [
        "#!/usr/bin/env bash",
        "set -euxo pipefail",
        "exec > >(tee -a /var/log/nubecita-hpc-bootstrap.log) 2>&1",
    ]
    lines += _hostname_setup(name)
    lines += _apt_slurm()
    lines += [
        "install -d -m 755 /etc/slurm /var/spool/slurmd "
        "/var/spool/nubecita-slurm /var/log/nubecita-slurm",
        'printf "ClusterName=nubecita\\nSlurmUser=slurm\\n" > /etc/slurm/slurm.conf',
        "systemctl enable munge || true",
    ]
    lines += _shim_unit_and_start("compute", shim_token)
    return "\n".join(lines) + "\n"


# ─────────────────────────────────────────────────────────────────────────────
# Bridge por clúster
# ─────────────────────────────────────────────────────────────────────────────

def _bridge_for(cluster: dict):
    if _BRIDGE_OVERRIDE is not None:
        ov = _BRIDGE_OVERRIDE
        return ov(cluster) if callable(ov) else ov
    ctrl_ip = cluster.get("controller_ip") or ""
    if not ctrl_ip:
        raise SlurmBridgeError(503, "clúster sin IP de controladora aún")
    return HttpSlurmBridge(ctrl_ip, cluster.get("shim_token") or "",
                           port=SHIM_PORT)


def _bridge_for_vm(vm: dict, cluster: dict):
    """Bridge hacia la shim de UNA VM (compute también recibe config)."""
    if _BRIDGE_OVERRIDE is not None:
        ov = _BRIDGE_OVERRIDE
        return ov(cluster) if callable(ov) else ov
    if not vm.get("ip"):
        raise SlurmBridgeError(503, f"VM {vm.get('vmid')} sin IP aún")
    return HttpSlurmBridge(vm["ip"], cluster.get("shim_token") or "",
                           port=SHIM_PORT)


def note_vm_ip(vmid, ip: str) -> None:
    """Hook llamado por app._provision_vm_bg cuando una VM HPC obtiene IP."""
    if not ip:
        return
    with _app().db() as c:
        c.execute("INSERT INTO hpc_vm_ips (vmid, ip) VALUES (?,?) "
                  "ON CONFLICT(vmid) DO UPDATE SET ip=excluded.ip",
                  (str(vmid), ip.split("/")[0]))


# ─────────────────────────────────────────────────────────────────────────────
# API: clústeres
# ─────────────────────────────────────────────────────────────────────────────

async def _create_cluster_impl(body: ClusterCreate, client: dict) -> dict:
    m = _app()
    with m.db() as c:
        n = c.execute("SELECT COUNT(*) FROM hpc_clusters WHERE client_id=? "
                      "AND status NOT IN ('deleted')", (client["id"],)).fetchone()[0]
        if n >= HPC_MAX_CLUSTERS_PER_USER:
            raise HTTPException(409, f"máximo {HPC_MAX_CLUSTERS_PER_USER} clústeres "
                                     f"HPC por usuario")
        cid = _new_id("hc")
        now = _now()
        c.execute(
            """INSERT INTO hpc_clusters
               (id, client_id, name, status, compute_count, cpu, ram_gb,
                disk_gb, gpu, gpu_model, gpu_vram_mb, munge_key, shim_token,
                config_applied_at, running_at, last_activity_at,
                created_at, updated_at)
               VALUES (?,?,?,'provisioning',?,?,?,?,?,?,?,?,?,0,0,?,?,?)""",
            (cid, client["id"], body.name, body.compute_count, body.cpu,
             body.ram_gb, body.disk_gb, body.gpu, body.gpu_model,
             body.gpu_vram_mb, secrets.token_hex(32), secrets.token_hex(16),
             now, now, now))
    cluster = _get_cluster(cid, client)
    shim_token = cluster["shim_token"]
    vms_plan = [{"role": "controller", "name": f"ctl-{_safe_name(body.name)}-{cid[-6:]}",
                 "cpu": 2, "ram_mb": 2048, "disk_gb": 10, "gpus": 0,
                 "gpu_model": "", "gpu_vram_mb": 0, "ip": ""}]
    for i in range(body.compute_count):
        vms_plan.append({
            "role": "compute",
            "name": f"cmp-{_safe_name(body.name)}-{cid[-6:]}-{i:03d}",
            "cpu": body.cpu, "ram_mb": body.ram_gb * 1024,
            "disk_gb": body.disk_gb, "gpus": body.gpu,
            "gpu_model": body.gpu_model, "gpu_vram_mb": body.gpu_vram_mb,
            "ip": ""})
    created_vms: list[dict] = []
    try:
        for plan in vms_plan:
            ud = (controller_user_data(cluster, vms_plan, shim_token,
                                       vm_name=plan["name"])
                  if plan["role"] == "controller"
                  else compute_user_data(cluster, vms_plan, shim_token,
                                          vm_name=plan["name"]))
            vm_body = m.VMCreate(
                cpu=plan["cpu"],
                ram_gb=max(1, plan["ram_mb"] // 1024),
                disk_gb=plan["disk_gb"],
                name=plan["name"],
                image=HPC_VM_IMAGE,
                gpu=bool(plan["gpus"]),
                gpu_model=plan["gpu_model"],
                interruptible=True,   # decisión 24/12: todo interrumpible
                template=HPC_VM_TEMPLATE,
                ssh_keys=[],
            )
            ctx = m.AI_VM_CONTEXT.set({
                "managed_by": f"hpc:{cid}",
                "hpc_cluster_id": cid,
                "hpc_role": plan["role"],
                "hpc_user_data": ud,
            })
            try:
                created = await m.create_vm(client=client, body=vm_body)
            finally:
                m.AI_VM_CONTEXT.reset(ctx)
            vmid = int(created.get("vmid") or 0)
            if not vmid:
                raise RuntimeError(f"create_vm sin vmid: {created}")
            # create_vm devuelve el host_id que realmente se reservó para esta
            # VM. No lo releamos de `resources`: al reciclar un vmid existe una
            # fila vieja en estado `deleted` con otro host_id y un SELECT sin
            # filtro devolvía esa fila. Resultado: el access SSH anunciaba un
            # gateway que no era el de la VM viva.
            live_host_id = (created.get("host_id") or "").strip()
            with m.db() as c:
                res = c.execute(
                    "SELECT node_id, host_id FROM resources "
                    "WHERE kind='vm' AND ref_id=? "
                    "AND status NOT IN ('deleted','deleting') "
                    "ORDER BY rowid DESC LIMIT 1", (str(vmid),)).fetchone()
                c.execute(
                    """INSERT INTO hpc_vms (cluster_id, vmid, role, name, node_id,
                                            host_id, cpu, ram_mb, disk_gb, gpus,
                                            gpu_model, gpu_vram_mb)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (cid, vmid, plan["role"], plan["name"],
                     ((res["node_id"] if res else "") or ""),
                     (live_host_id or ((res["host_id"] if res else "") or "")),
                     plan["cpu"], plan["ram_mb"], plan["disk_gb"],
                     plan["gpus"], plan["gpu_model"], plan["gpu_vram_mb"]))
            created_vms.append({"vmid": vmid, "role": plan["role"]})
    except Exception as e:
        detail = getattr(e, "detail", None) or str(e)
        status = getattr(e, "status_code", 500)
        log.exception("hpc cluster %s: fallo el alta de VMs", cid)
        await _destroy_cluster_vms_best_effort(cid, client)
        _update_cluster(cid, status="failed", error=str(detail)[:300])
        raise HTTPException(status if isinstance(status, int) else 500,
                            "no se pudo crear el clúster HPC: " + str(detail)[:300])
    with m.db() as c:
        fresh = c.execute("SELECT * FROM hpc_clusters WHERE id=?", (cid,)).fetchone()
    return _serialize_cluster(dict(fresh), vms=_cluster_vms(cid))


async def _destroy_cluster_vms_best_effort(cid: str, client: dict) -> None:
    m = _app()
    internal = dict(client, _hpc_internal=True)
    for vm in _cluster_vms(cid):
        try:
            await m.delete_vm(vm["vmid"], internal)
        except Exception:
            log.exception("hpc %s: no se pudo borrar VM %s", cid, vm["vmid"])


async def _delete_cluster_impl(cluster_id: str, client: dict) -> dict:
    m = _app()
    cluster = _get_cluster(cluster_id, client)
    if cluster["status"] in ("deleting", "deleted"):
        return {"id": cluster_id, "status": "deleted", "already_deleted": True}
    _update_cluster(cluster_id, status="deleting")
    # Jobs activos: cancelar + liquidar (reembolso parcial).
    with m.db() as c:
        active = c.execute("SELECT * FROM hpc_jobs WHERE cluster_id=? "
                           "AND state IN ('queued','provisioning','running')",
                           (cluster_id,)).fetchall()
    for j in active:
        j = dict(j)
        try:
            if j["slurm_job_id"] or j.get("tmux_session"):
                _bridge_for(cluster).cancel(
                    int(j["slurm_job_id"] or 0),
                    tmux_session=j.get("tmux_session") or "")
        except Exception:
            pass
        settle_job(j["id"], final_state="canceled",
                   reason="clúster borrado")
    await _destroy_cluster_vms_best_effort(cluster_id, client)
    with m.db() as c:
        c.execute("UPDATE hpc_clusters SET status='deleted', updated_at=? WHERE id=?",
                  (_now(), cluster_id))
    return {"id": cluster_id, "status": "deleted",
            "note": "los jobs y logs del clúster se descartaron"}


async def _vm_action_impl(cluster_id: str, client: dict, action: str) -> dict:
    m = _app()
    cluster = _get_cluster(cluster_id, client)
    if action == "stop":
        if cluster["status"] != "running":
            raise HTTPException(409, f"el clúster está {cluster['status']}, "
                                     f"no se puede detener")
        with m.db() as c:
            active = c.execute("SELECT COUNT(*) FROM hpc_jobs WHERE cluster_id=? "
                               "AND state IN ('queued','provisioning','running')",
                               (cluster_id,)).fetchone()[0]
        if active:
            raise HTTPException(409, f"hay {active} job(s) activos; cancelalos "
                                     "o esperá antes de detener el clúster")
    if cluster["status"] not in ("running", "stopped"):
        raise HTTPException(409, f"el clúster está {cluster['status']}")
    for vm in _cluster_vms(cluster_id):
        await m._admin_vm_action(vm["vmid"], action, client_id=client["id"])
    _update_cluster(cluster_id, status="running" if action == "start" else "stopped",
                    error="")
    return {"id": cluster_id, "status": "running" if action == "start" else "stopped"}


async def _nodes_impl(cluster_id: str, client: dict) -> dict:
    cluster = _get_cluster(cluster_id, client)
    out = []
    if cluster["status"] == "running":
        try:
            out = _bridge_for(cluster).nodes()
        except SlurmBridgeError as e:
            if e.status_code != 502:
                raise HTTPException(e.status_code, e.detail)
    return {"cluster_id": cluster_id, "cluster_status": cluster["status"],
            "nodes": out}


# ─────────────────────────────────────────────────────────────────────────────
# API: jobs
# ─────────────────────────────────────────────────────────────────────────────

async def _submit_job_impl(cluster_id: str, body: JobCreate, client: dict) -> dict:
    m = _app()
    cluster = _get_cluster(cluster_id, client)
    status = cluster["status"]
    if status not in ("running", "stopped", "provisioning"):
        raise HTTPException(409, f"el clúster está {status}; los jobs sólo se "
                                 f"aceptan en clústeres activos")
    if status == "stopped":
        # Clúster tibio: el job despierta el clúster y queda en cola. El
        # dispatcher lo envía a Slurm apenas el clúster vuelva a 'running'.
        await _vm_action_impl(cluster_id, client, "start")
        waking = True
    else:
        waking = False
    if body.cpus > cluster["cpu"] or body.mem_mb > cluster["ram_gb"] * 1024 \
            or body.gpus > cluster["gpu"]:
        raise HTTPException(422, "el job pide más recursos que la capacidad "
                                 "por nodo del clúster")
    jid = _new_id("hj")
    now = _now()
    name = body.name or jid
    kind = "interactive" if body.interactive else "batch"
    estimate = estimate_job_credits({
        "cpus": body.cpus, "mem_mb": body.mem_mb, "gpus": body.gpus,
        "walltime_s": body.walltime_s, "gpu_model": cluster["gpu_model"]})
    _hold_credits(client, jid, estimate)
    try:
        with m.db() as c:
            c.execute(
                """INSERT INTO hpc_jobs
                   (id, cluster_id, client_id, name, kind, command, cpus, mem_mb,
                    gpus, gpu_model, walltime_s, state, reason, slurm_job_id,
                    credits_held, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,'queued','',0,?,?,?)""",
                (jid, cluster_id, client["id"], name, kind, body.command,
                 body.cpus, body.mem_mb, body.gpus, cluster["gpu_model"],
                 body.walltime_s, estimate, now, now))
    except Exception:
        # Rollback del hold si el INSERT falla.
        with m.db() as c:
            c.execute("UPDATE users SET credits = credits + ? WHERE username=?",
                      (estimate, client["id"]))
            c.execute("INSERT INTO credit_events (username, delta, reason) "
                      "VALUES (?,?,?)",
                      (client["id"], estimate, f"hpc refund {jid} (rollback)"))
        raise
    with m.db() as c:
        job = c.execute("SELECT * FROM hpc_jobs WHERE id=?", (jid,)).fetchone()
    d = _serialize_job(dict(job))
    d["estimate_credits"] = estimate
    d["gpu_model"] = cluster["gpu_model"]
    if waking:
        d["waking"] = True
        d["next"] = {"action": "wait_cluster", "note":
                     "el clúster estaba tibio (apagado): prendió solo y el "
                     "job arranca cuando sus nodos respondan"}
    if body.interactive:
        # La sesión tmux se asigna cuando el worker envía el job al shim;
        # hasta entonces `d["access"]` lo indica desde el serializer.
        d["access"]["close"] = f"POST /hpc/jobs/{jid}/cancel"
    return d


async def _cancel_job_impl(job_id: str, client: dict) -> dict:
    m = _app()
    job = _get_job(job_id, client)
    cluster = _get_cluster(job["cluster_id"], client)
    if job["state"] in JOB_TERMINAL:
        return _serialize_job(job)
    if job["slurm_job_id"] or job.get("tmux_session"):
        try:
            _bridge_for(cluster).cancel(
                int(job["slurm_job_id"] or 0),
                tmux_session=job.get("tmux_session") or "")
        except SlurmBridgeError as e:
            if e.status_code != 502:
                raise
    _update_job(job_id, finished_at=_now())
    settle_job(job_id, final_state="canceled", reason="cancelado por el usuario")
    with m.db() as c:
        row = c.execute("SELECT * FROM hpc_jobs WHERE id=?", (job_id,)).fetchone()
    return _serialize_job(dict(row))


async def _logs_impl(job_id: str, client: dict, tail: int = 200) -> dict:
    job = _get_job(job_id, client)
    # OJO: para logs, un clúster borrado NO es 404 sino 410 logs_gone
    # (promesa de la consola y de docs/hpc-slurm.md). _get_cluster filtraría
    # los estados terminales, así que leemos la fila directamente.
    with _app().db() as c:
        crow = c.execute("SELECT * FROM hpc_clusters WHERE id=?",
                         (job["cluster_id"],)).fetchone()
    if crow is None or crow["status"] in ("deleted", "deleting"):
        raise HTTPException(410, {
            "code": "logs_gone",
            "detail": "los logs viven en las VMs del clúster y desaparecen "
                      "al borrarlo",
            "next": {"action": "recreate_cluster", "method": "POST",
                     "path": "/hpc/clusters"}})
    if not job["slurm_job_id"] and not job.get("tmux_session"):
        raise HTTPException(404, "el job todavía no se envió a Slurm")
    try:
        r = _bridge_for(dict(crow)).logs(
            job["slurm_job_id"], tail=tail,
            tmux_session=job.get("tmux_session") or "")
    except SlurmBridgeError as e:
        if e.status_code == 404:
            raise HTTPException(404, "log aún no disponible")
        raise HTTPException(502, e.detail)
    return {"job_id": job_id, "state": job["state"], **r}


# ─────────────────────────────────────────────────────────────────────────────
# Worker loop
# ─────────────────────────────────────────────────────────────────────────────

def _vm_row_status(vmid: int) -> str:
    with _app().db() as c:
        r = c.execute("SELECT status FROM resources WHERE kind='vm' "
                      "AND ref_id=? ORDER BY rowid DESC LIMIT 1",
                      (str(vmid),)).fetchone()
    return r["status"] if r else "missing"


async def _advance_cluster(cid: str) -> None:
    """provisioning -> running cuando las VMs están arriba y Slurm responde."""
    m = _app()
    with m.db() as c:
        row = c.execute("SELECT * FROM hpc_clusters WHERE id=?", (cid,)).fetchone()
    if not row:
        return
    cluster = dict(row)
    vms = _cluster_vms(cid)
    if not vms:
        return
    states = {v["vmid"]: _vm_row_status(v["vmid"]) for v in vms}
    if any(s == "failed" for s in states.values()):
        bad = [v["vmid"] for v in vms if states[v["vmid"]] == "failed"]
        _update_cluster(cid, status="failed",
                        error=f"VM(s) {bad} fallaron al aprovisionar")
        return
    if not all(s == "running" for s in states.values()):
        return
    # 1) Aplicar configs reales (IPs + munge key) una sola vez. Esto también
    # fija controller_ip: construir el bridge de la controladora antes de
    # aplicar la config siempre fallaba en un clúster recién creado.
    if not cluster["config_applied_at"]:
        ips = {v["vmid"]: _vm_ip(v["vmid"]) for v in vms}
        for v in vms:
            v["ip"] = ips.get(v["vmid"], "")
        ctrl = next((v for v in vms if v["role"] == "controller"), None)
        # No se puede marcar el clúster configurado si alguna VM quedó sin
        # IP: su slurm.conf tendría NodeAddr=UNRESOLVED y el nodo nunca
        # registraría. Reintentar es seguro (apply_config es idempotente).
        if not ctrl or any(not v["ip"] for v in vms):
            return
        conf = slurm_conf(cid, vms, ctrl["ip"])
        for v in vms:
            _bridge_for_vm(v, cluster).apply_config(
                conf, munge_key=cluster["munge_key"],
                controller_ip=ctrl["ip"], gres_conf=gres_conf(v))
        with m.db() as c:
            c.execute("UPDATE hpc_clusters SET controller_ip=?, config_applied_at=?,"
                      " updated_at=? WHERE id=?",
                      (ctrl["ip"] if ctrl else "", _now(), _now(), cid))
        cluster = _get_cluster(cid, {"id": cluster["client_id"]})
        return
    bridge = _bridge_for(cluster)
    # 2) Salud + nodos registrados => running.
    try:
        health = bridge.health()
        nodes = bridge.nodes()
    except SlurmBridgeError:
        return  # reintenta en el próximo tick
    compute_names = {v["name"] for v in vms if v["role"] == "compute"}
    seen = {n.get("name") for n in nodes}
    if health.get("ok") and compute_names and compute_names.issubset(seen):
        if cluster["status"] == "provisioning":
            _update_cluster(cid, status="running", running_at=_now(),
                            last_activity_at=_now(), error="")


def _vm_ip(vmid: int) -> str:
    """IP de la VM desde el ledger (host_id/ssh) o '' si aún no se conoce."""
    m = _app()
    with m.db() as c:
        r = c.execute("SELECT * FROM resources WHERE kind='vm' AND ref_id=?",
                      (str(vmid),)).fetchone()
    if not r:
        return ""
    # El IP queda en el job payload de provisioning; fallback: dhcp por host_id
    # no disponible => usamos vms_hpc_ip cacheado por el hook on_vm_ip().
    with m.db() as c:
        c2 = c.execute("SELECT ip FROM hpc_vm_ips WHERE vmid=?", (str(vmid),)).fetchone()
    return c2["ip"] if c2 else ""


async def _dispatch_jobs(cid: str) -> None:
    """Envía jobs 'queued' del clúster a Slurm (FIFO) y advance de 'running'.

    Un job interactivo queda registrado por la sesión tmux que lanza `srun`
    en la controladora (no por sbatch): si ya tiene sesión, nunca se
    reenvía, aunque todavía no conozcamos su Slurm job id.
    """
    m = _app()
    with m.db() as c:
        cluster = c.execute("SELECT * FROM hpc_clusters WHERE id=? AND "
                            "status='running'", (cid,)).fetchone()
        if not cluster:
            return
        cluster = dict(cluster)
        queued = c.execute("SELECT * FROM hpc_jobs WHERE cluster_id=? "
                           "AND state='queued' AND slurm_job_id=0 "
                           "AND tmux_session='' "
                           "ORDER BY created_at, id LIMIT 5",
                           (cid,)).fetchall()
        running = c.execute("SELECT * FROM hpc_jobs WHERE cluster_id=? AND "
                            "((state='running') OR (state='queued' AND "
                            "(slurm_job_id>0 OR tmux_session!='')))",
                            (cid,)).fetchall()
    vms = _cluster_vms(cid)
    bridge = _bridge_for(cluster)
    running_dicts = [dict(r) for r in running]
    for j in queued:
        j = dict(j)
        node = plan_gpu_node(j, vms, running_dicts)
        spec = {"job_id": j["id"], "command": j["command"],
                "cpus": j["cpus"], "mem_mb": j["mem_mb"], "gpus": j["gpus"],
                "walltime_s": j["walltime_s"], "interactive": j["kind"] == "interactive"}
        if node:
            spec["nodelist"] = node
        try:
            r = bridge.submit(spec)
        except SlurmBridgeError as e:
            log.warning("hpc %s: submit de %s falló: %s", cid, j["id"], e.detail)
            _update_job(j["id"], reason=f"envío a slurm falló: {e.detail}"[:300])
            continue
        slurm_id = int(r.get("slurm_job_id") or 0)
        tmux_session = r.get("tmux_session") or ""
        _update_job(j["id"], slurm_job_id=slurm_id, tmux_session=tmux_session,
                    bound_node=node or "", state="queued",
                    reason=r.get("reason") or "en cola de slurm")
        j.update(slurm_job_id=slurm_id, tmux_session=tmux_session)
        running_dicts.append(j)
    for j in running_dicts:
        slurm_id = int(j.get("slurm_job_id") or 0)
        tmux_session = j.get("tmux_session") or ""
        if not slurm_id and not tmux_session:
            continue
        try:
            st = bridge.job_state(slurm_id, job_name=j["id"],
                                  tmux_session=tmux_session)
        except SlurmBridgeError:
            continue
        # El shim puede descubrir el JobId real (empezó en 0) y los tiempos
        # de inicio/fin. Persistirlos antes de cerrar/liquidar evita que un
        # job corto, nunca observado en RUNNING, se cobre con runtime 0.
        patch = {}
        discovered_id = int(st.get("slurm_job_id") or 0)
        if discovered_id and not slurm_id:
            patch["slurm_job_id"] = discovered_id
        mapped = _SLURM_STATE_MAP.get(st.get("state", ""), "queued")
        started_at = float(st.get("started_at") or 0)
        # Si antes sólo teníamos el fallback de reloj local (job visto
        # RUNNING), el StartTime real de Slurm debe reemplazarlo: así
        # started_at nunca queda después de finished_at en jobs cortos.
        # En PENDING ese StartTime es una estimación futura: no es inicio.
        if (started_at and mapped != "queued"
                and abs(started_at - float(j.get("started_at") or 0)) > 0.001):
            patch["started_at"] = started_at
        if patch:
            _update_job(j["id"], **patch)
            j.update(patch)
        if mapped == "running":
            running_patch = {
                "state": "running",
                "bound_node": j.get("bound_node") or st.get("nodes", ""),
                "reason": "",
            }
            if not j.get("started_at"):
                running_patch["started_at"] = _now()
            _update_job(j["id"], **running_patch)
        elif mapped in JOB_TERMINAL:
            _update_job(j["id"],
                        finished_at=float(st.get("finished_at") or 0) or _now())
            settle_job(j["id"], final_state=mapped,
                       reason=(st.get("reason") or "").strip()[:300])
            _update_cluster(cid, last_activity_at=_now())
        elif mapped != j["state"]:
            _update_job(j["id"], state=mapped)


async def hpc_loop() -> None:
    """Loop único: avanza clústeres y jobs. Errores aislados por entidad."""
    m = _app()
    log.info("hpc_loop iniciado (interval=%ss)", HPC_INTERVAL)
    while True:
        await asyncio.sleep(HPC_INTERVAL)
        try:
            with m.db() as c:
                ids = [r["id"] for r in c.execute(
                    "SELECT id FROM hpc_clusters WHERE status IN "
                    "('provisioning','running')")]
            for cid in ids:
                try:
                    await _advance_cluster(cid)
                except Exception:
                    log.exception("hpc: error advances cluster %s", cid)
                try:
                    await _dispatch_jobs(cid)
                except Exception:
                    log.exception("hpc: error dispatch jobs %s", cid)
            # Auto-stop de clústeres idle (sin jobs activos).
            idle_s = HPC_IDLE_STOP_MIN * 60
            if idle_s > 0:
                with m.db() as c:
                    rows = c.execute(
                        "SELECT c.* FROM hpc_clusters c WHERE c.status='running' "
                        "AND NOT EXISTS (SELECT 1 FROM hpc_jobs j WHERE "
                        "j.cluster_id=c.id AND j.state IN "
                        "('queued','provisioning','running'))").fetchall()
                for row in rows:
                    row = dict(row)
                    last = row.get("last_activity_at") or row.get("created_at") or 0
                    if _now() - float(last) >= idle_s:
                        try:
                            await _vm_action_impl(row["id"],
                                                  {"id": row["client_id"]}, "stop")
                        except Exception:
                            log.exception("hpc: auto-stop falló %s", row["id"])
        except Exception:
            log.exception("hpc: tick del loop falló")


# ─────────────────────────────────────────────────────────────────────────────
# Wiring
# ─────────────────────────────────────────────────────────────────────────────

def install(app_module) -> None:
    global _m
    _m = app_module
    m = app_module

    with m.db() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS hpc_clusters (
                id TEXT PRIMARY KEY,
                client_id TEXT NOT NULL,
                name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'provisioning',
                error TEXT NOT NULL DEFAULT '',
                compute_count INTEGER NOT NULL DEFAULT 2,
                cpu INTEGER NOT NULL DEFAULT 4,
                ram_gb INTEGER NOT NULL DEFAULT 8,
                disk_gb INTEGER NOT NULL DEFAULT 20,
                gpu INTEGER NOT NULL DEFAULT 0,
                gpu_model TEXT NOT NULL DEFAULT '',
                gpu_vram_mb INTEGER NOT NULL DEFAULT 0,
                munge_key TEXT NOT NULL DEFAULT '',
                shim_token TEXT NOT NULL DEFAULT '',
                controller_ip TEXT NOT NULL DEFAULT '',
                config_applied_at REAL NOT NULL DEFAULT 0,
                running_at REAL NOT NULL DEFAULT 0,
                last_activity_at REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE (client_id, name)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS hpc_vms (
                cluster_id TEXT NOT NULL,
                vmid INTEGER NOT NULL,
                role TEXT NOT NULL,
                name TEXT NOT NULL,
                node_id TEXT NOT NULL DEFAULT '',
                host_id TEXT NOT NULL DEFAULT '',
                cpu INTEGER NOT NULL DEFAULT 1,
                ram_mb INTEGER NOT NULL DEFAULT 1024,
                disk_gb INTEGER NOT NULL DEFAULT 10,
                gpus INTEGER NOT NULL DEFAULT 0,
                gpu_model TEXT NOT NULL DEFAULT '',
                gpu_vram_mb INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (cluster_id, vmid)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS hpc_vm_ips (
                vmid TEXT PRIMARY KEY,
                ip TEXT NOT NULL DEFAULT ''
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS hpc_jobs (
                id TEXT PRIMARY KEY,
                cluster_id TEXT NOT NULL,
                client_id TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'batch',
                command TEXT NOT NULL,
                cpus INTEGER NOT NULL DEFAULT 1,
                mem_mb INTEGER NOT NULL DEFAULT 512,
                gpus INTEGER NOT NULL DEFAULT 0,
                walltime_s INTEGER NOT NULL DEFAULT 3600,
                state TEXT NOT NULL DEFAULT 'queued',
                reason TEXT NOT NULL DEFAULT '',
                slurm_job_id INTEGER NOT NULL DEFAULT 0,
                bound_node TEXT NOT NULL DEFAULT '',
                credits_held REAL NOT NULL DEFAULT 0,
                credits_charged REAL NOT NULL DEFAULT 0,
                credits_refunded REAL NOT NULL DEFAULT 0,
                started_at REAL,
                finished_at REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        cols = {r[1] for r in c.execute("PRAGMA table_info(hpc_jobs)").fetchall()}
        if "gpu_model" not in cols:
            # gpu_model vive en el clúster; se copia al job para rate-setting.
            c.execute("ALTER TABLE hpc_jobs ADD COLUMN gpu_model TEXT NOT NULL DEFAULT ''")
        if "bound_node" not in cols:
            c.execute("ALTER TABLE hpc_jobs ADD COLUMN bound_node TEXT NOT NULL DEFAULT ''")
        if "tmux_session" not in cols:
            c.execute("ALTER TABLE hpc_jobs ADD COLUMN tmux_session TEXT NOT NULL DEFAULT ''")
        c.execute("CREATE INDEX IF NOT EXISTS idx_hpc_jobs_cluster "
                  "ON hpc_jobs (cluster_id, state)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_hpc_jobs_client "
                  "ON hpc_jobs (client_id, state)")

    auth_dep = Depends(m.current_client)

    def _scope(client: dict) -> dict:
        m._check_token_scope(client, "hpc")
        return client

    async def cluster_create_route(body: ClusterCreate, client=auth_dep):
        return await _create_cluster_impl(body, _scope(client))

    async def cluster_list_route(client=auth_dep):
        _scope(client)
        with m.db() as c:
            rows = c.execute("SELECT * FROM hpc_clusters WHERE client_id=? "
                             "AND status!='deleted' ORDER BY created_at DESC",
                             (client["id"],)).fetchall()
        out = []
        for r in rows:
            out.append(_serialize_cluster(dict(r), vms=_cluster_vms(r["id"])))
        return {"clusters": out}

    async def cluster_get_route(cluster_id: str, client=auth_dep):
        _scope(client)
        cluster = _get_cluster(cluster_id, client)
        d = _serialize_cluster(cluster, vms=_cluster_vms(cluster_id))
        d["vms"] = [{k: v[k] for k in ("vmid", "role", "name", "node_id",
                                       "host_id", "cpu", "ram_mb", "disk_gb",
                                       "gpus", "gpu_model")}
                    for v in _cluster_vms(cluster_id)]
        if cluster.get("error"):
            d["error"] = cluster["error"]
        return d

    async def cluster_delete_route(cluster_id: str, client=auth_dep):
        return await _delete_cluster_impl(cluster_id, _scope(client))

    async def cluster_start_route(cluster_id: str, client=auth_dep):
        return await _vm_action_impl(cluster_id, _scope(client), "start")

    async def cluster_stop_route(cluster_id: str, client=auth_dep):
        return await _vm_action_impl(cluster_id, _scope(client), "stop")

    async def cluster_nodes_route(cluster_id: str, client=auth_dep):
        _scope(client)
        return await _nodes_impl(cluster_id, client)

    async def job_submit_route(cluster_id: str, body: JobCreate, client=auth_dep):
        return await _submit_job_impl(cluster_id, body, _scope(client))

    async def job_list_route(cluster_id: str, state: str = "", client=auth_dep):
        _scope(client)
        _get_cluster(cluster_id, client)
        q = "SELECT * FROM hpc_jobs WHERE cluster_id=?"
        args: list = [cluster_id]
        if state:
            q += " AND state=?"
            args.append(state)
        q += " ORDER BY created_at DESC LIMIT 200"
        with m.db() as c:
            rows = c.execute(q, args).fetchall()
        return {"jobs": [_serialize_job(dict(r)) for r in rows]}

    async def job_get_route(job_id: str, client=auth_dep):
        _scope(client)
        return _serialize_job(_get_job(job_id, client))

    async def job_cancel_route(job_id: str, client=auth_dep):
        return await _cancel_job_impl(job_id, _scope(client))

    async def job_logs_route(job_id: str, tail: int = 200, client=auth_dep):
        _scope(client)
        return await _logs_impl(job_id, client, tail=max(1, min(tail, 5000)))

    async def limits_route(client=auth_dep):
        _scope(client)
        return {
            "scope_required": "hpc",
            "cluster_states": ["provisioning", "running", "stopped",
                               "failed", "deleting", "deleted"],
            "job_states": ["queued", "provisioning", "running", "succeeded",
                           "failed", "canceled", "preempted"],
            "max_clusters_per_user": HPC_MAX_CLUSTERS_PER_USER,
            "max_compute_per_cluster": HPC_MAX_COMPUTE,
            "max_walltime_s": HPC_MAX_WALLTIME_S,
            "idle_stop_minutes": int(HPC_IDLE_STOP_MIN),
            "billing": {"model": "hold-and-refund",
                        "detail": "al enviar el job se retiene walltime×tasa "
                                  "interrumpible; al terminar se cobra lo real "
                                  "y se reembolsa el resto"},
            "notes": "los logs viven en el clúster y se pierden al borrarlo",
        }

    router.add_api_route("/hpc/clusters", cluster_create_route,
                         methods=["POST"], status_code=201)
    router.add_api_route("/hpc/clusters", cluster_list_route, methods=["GET"])
    router.add_api_route("/hpc/limits", limits_route, methods=["GET"])
    router.add_api_route("/hpc/clusters/{cluster_id}", cluster_get_route,
                         methods=["GET"])
    router.add_api_route("/hpc/clusters/{cluster_id}", cluster_delete_route,
                         methods=["DELETE"])
    router.add_api_route("/hpc/clusters/{cluster_id}/start", cluster_start_route,
                         methods=["POST"])
    router.add_api_route("/hpc/clusters/{cluster_id}/stop", cluster_stop_route,
                         methods=["POST"])
    router.add_api_route("/hpc/clusters/{cluster_id}/nodes", cluster_nodes_route,
                         methods=["GET"])
    router.add_api_route("/hpc/clusters/{cluster_id}/jobs", job_submit_route,
                         methods=["POST"], status_code=201)
    router.add_api_route("/hpc/clusters/{cluster_id}/jobs", job_list_route,
                         methods=["GET"])
    router.add_api_route("/hpc/jobs/{job_id}", job_get_route, methods=["GET"])
    router.add_api_route("/hpc/jobs/{job_id}/cancel", job_cancel_route,
                         methods=["POST"])
    router.add_api_route("/hpc/jobs/{job_id}/logs", job_logs_route,
                         methods=["GET"])
    m.app.include_router(router)

    @m.app.on_event("startup")
    async def _start_hpc_loop():
        m.app.state.hpc_task = asyncio.create_task(hpc_loop())

    log.info("HPC/Slurm habilitado")