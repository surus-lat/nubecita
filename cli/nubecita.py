#!/usr/bin/env python3
"""CLI oficial de nubecita (stdlib-only).

Incluye Device Authorization Flow (RFC 8628 / OIDC Keycloak compatible) para
`nubecita login` sin copiar API keys a mano, más gestión de VMs, plantillas,
reservas anticipadas y export de VMs (SCS tested exit capability).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional


DEFAULT_SERVER = os.environ.get("NUBECITA_URL", "http://127.0.0.1:8000")
DEFAULT_CREDS = Path(
    os.environ.get("NUBECITA_CREDENTIALS", str(Path.home() / ".config" / "nubecita" / "credentials.json"))
)


def _http_json(method: str, url: str, body: Optional[dict] = None,
               token: Optional[str] = None, timeout: float = 30.0) -> tuple[int, Any]:
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {"detail": e.reason}
        except ValueError:
            parsed = {"detail": raw or str(e.reason)}
        return e.code, parsed


def _load_creds(creds_path: Path) -> dict:
    if creds_path.exists():
        try:
            return json.loads(creds_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_creds(creds_path: Path, data: dict) -> None:
    creds_path.parent.mkdir(parents=True, exist_ok=True)
    creds_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(creds_path, 0o600)
    except OSError:
        pass


def cmd_login(args: argparse.Namespace) -> int:
    server = args.server.rstrip("/")
    creds_path = Path(args.credentials)
    if args.token:
        _save_creds(creds_path, {"server": server, "token": args.token, "username": args.username or "cli"})
        print(f"Credenciales guardadas en {creds_path}")
        return 0

    code, data = _http_json("POST", f"{server}/auth/device/code", {"client_name": args.client_name})
    if code != 200:
        print(f"Error iniciando login device flow ({code}): {data}", file=sys.stderr)
        return 1

    print(f"Abrí {data['verification_uri']} e ingresá el código: {data['user_code']}")
    device_code = data["device_code"]
    interval = max(1, int(data.get("interval", 2)))
    deadline = time.time() + int(data.get("expires_in", 600))

    while time.time() < deadline:
        tcode, tdata = _http_json("POST", f"{server}/auth/device/token", {"device_code": device_code})
        if tcode == 200 and tdata.get("access_token"):
            _save_creds(creds_path, {
                "server": server,
                "token": tdata["access_token"],
                "username": tdata.get("username", ""),
                "issuer": tdata.get("issuer", "local"),
            })
            print(f"Sesión iniciada como {tdata.get('username')}. Credenciales en {creds_path}")
            return 0
        err = (tdata or {}).get("error") or (tdata or {}).get("detail")
        if err == "authorization_pending":
            time.sleep(args.poll_interval if args.poll_interval is not None else interval)
            continue
        if err == "slow_down":
            interval += 2
            time.sleep(interval)
            continue
        print(f"Login cancelado o expirado ({tcode}): {tdata}", file=sys.stderr)
        return 1

    print("Login expirado por timeout.", file=sys.stderr)
    return 1


def _auth_ctx(args: argparse.Namespace) -> tuple[str, str]:
    creds = _load_creds(Path(args.credentials))
    server = (args.server or creds.get("server") or DEFAULT_SERVER).rstrip("/")
    token = args.token or os.environ.get("NUBECITA_TOKEN") or creds.get("token") or ""
    if not token:
        raise RuntimeError("No hay sesión activa. Ejecutá `nubecita login` o pasá --token.")
    return server, token


def cmd_templates(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    code, data = _http_json("GET", f"{server}/templates", token=token)
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0 if code == 200 else 1


def cmd_vm_list(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    code, data = _http_json("GET", f"{server}/vm", token=token)
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0 if code == 200 else 1


def cmd_vm_create(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    body = {
        "cpu": args.cpu,
        "ram_gb": args.ram_gb,
        "disk_gb": args.disk_gb,
        "name": args.name,
        "gpu": args.gpu,
        "gpu_model": args.gpu_model,
        "interruptible": args.interruptible,
        "template": args.template,
    }
    code, data = _http_json("POST", f"{server}/vm", body=body, token=token)
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0 if code in (200, 201) else 1


def cmd_vm_export(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    req = urllib.request.Request(
        f"{server}/vm/{args.vmid}/export",
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=300.0) as resp:
            out = Path(args.output or f"vm-{args.vmid}.qcow2")
            out.write_bytes(resp.read())
            print(f"Exportado VM {args.vmid} -> {out} ({out.stat().st_size} bytes)")
            return 0
    except urllib.error.HTTPError as e:
        print(f"Error exportando VM {args.vmid} ({e.code}): {e.read().decode(errors='replace')}", file=sys.stderr)
        return 1


def cmd_res_list(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    code, data = _http_json("GET", f"{server}/reservations", token=token)
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0 if code == 200 else 1


def cmd_res_create(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    body = {
        "cpu": args.cpu,
        "ram_gb": args.ram_gb,
        "disk_gb": args.disk_gb,
        "gpu_count": args.gpu_count,
        "gpu_model": args.gpu_model,
        "start_at": args.start_at,
        "end_at": args.end_at,
        "reason": args.reason,
    }
    code, data = _http_json("POST", f"{server}/reservations", body=body, token=token)
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0 if code in (200, 201) else 1


# ── HPC: clústeres Slurm por usuario (la API REST reemplaza la CLI de Slurm) ──

def _hpc(server: str, token: str, method: str, path: str,
         body: Optional[dict] = None) -> int:
    code, data = _http_json(method, f"{server}{path}", body=body, token=token)
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0 if code in (200, 201) else 1


def cmd_hpc_clusters(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    return _hpc(server, token, "GET", "/hpc/clusters")


def cmd_hpc_create(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    body = {"name": args.name, "compute_count": args.compute,
            "cpu": args.cpu, "ram_gb": args.ram_gb, "disk_gb": args.disk_gb,
            "gpu": args.gpu, "gpu_model": args.gpu_model,
            "gpu_vram_mb": args.gpu_vram_mb}
    return _hpc(server, token, "POST", "/hpc/clusters", body)


def cmd_hpc_status(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    return _hpc(server, token, "GET", f"/hpc/clusters/{args.cluster_id}")


def cmd_hpc_submit(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    command = args.command
    if not command and args.script:
        command = Path(args.script).read_text(encoding="utf-8")
    if not command:
        print("necesitás --command o --script", file=sys.stderr)
        return 2
    body = {"command": command, "cpus": args.cpus, "mem_mb": args.mem_mb,
            "gpus": args.gpus, "walltime_s": args.walltime,
            "interactive": bool(args.interactive)}
    if args.name:
        body["name"] = args.name
    return _hpc(server, token, "POST", f"/hpc/clusters/{args.cluster_id}/jobs", body)


def cmd_hpc_jobs(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    q = f"?state={args.state}" if args.state else ""
    return _hpc(server, token, "GET", f"/hpc/clusters/{args.cluster_id}/jobs{q}")


def cmd_hpc_job_show(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    return _hpc(server, token, "GET", f"/hpc/jobs/{args.job_id}")


def cmd_hpc_logs(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    code, data = _http_json("GET",
                            f"{server}/hpc/jobs/{args.job_id}/logs?tail={args.tail}",
                            token=token)
    if code != 200:
        print(json.dumps(data, indent=2, ensure_ascii=False), file=sys.stderr)
        return 1
    print(data.get("text", ""))
    return 0


def cmd_hpc_cancel(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    return _hpc(server, token, "POST", f"/hpc/jobs/{args.job_id}/cancel", {})


def cmd_hpc_delete(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    return _hpc(server, token, "DELETE", f"/hpc/clusters/{args.cluster_id}")


def cmd_hpc_limits(args: argparse.Namespace) -> int:
    server, token = _auth_ctx(args)
    return _hpc(server, token, "GET", "/hpc/limits")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="nubecita", description="CLI oficial de nubecita")
    p.add_argument("--server", default=DEFAULT_SERVER, help="URL del control plane")
    p.add_argument("--token", default="", help="Bearer token explícito")
    p.add_argument("--credentials", default=str(DEFAULT_CREDS), help="Ruta credentials.json")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login", help="Inicia sesión vía OIDC Device Authorization Flow")
    p_login.add_argument("--client-name", default="nubecita-cli")
    p_login.add_argument("--username", default="")
    p_login.add_argument("--poll-interval", type=float, default=None)
    p_login.set_defaults(func=cmd_login)

    p_tpl = sub.add_parser("templates", help="Lista plantillas de VM disponibles")
    p_tpl.set_defaults(func=cmd_templates)

    p_vm = sub.add_parser("vm", help="Operaciones sobre VMs")
    vm_sub = p_vm.add_subparsers(dest="vm_cmd", required=True)
    p_vml = vm_sub.add_parser("list", help="Lista VMs del usuario")
    p_vml.set_defaults(func=cmd_vm_list)

    p_vmc = vm_sub.add_parser("create", help="Crea una VM")
    p_vmc.add_argument("--cpu", type=int, default=2)
    p_vmc.add_argument("--ram-gb", type=int, default=4)
    p_vmc.add_argument("--disk-gb", type=int, default=20)
    p_vmc.add_argument("--name", default="")
    p_vmc.add_argument("--gpu", action="store_true")
    p_vmc.add_argument("--gpu-model", default="")
    p_vmc.add_argument("--interruptible", action="store_true")
    p_vmc.add_argument("--template", default="ubuntu-24.04")
    p_vmc.set_defaults(func=cmd_vm_create)

    p_vme = vm_sub.add_parser("export", help="Exporta disco/backup de la VM (tested exit)")
    p_vme.add_argument("vmid", type=int)
    p_vme.add_argument("-o", "--output", default="")
    p_vme.set_defaults(func=cmd_vm_export)

    p_res = sub.add_parser("reservations", help="Reservas anticipadas de GPU/cómputo")
    res_sub = p_res.add_subparsers(dest="res_cmd", required=True)
    p_rl = res_sub.add_parser("list")
    p_rl.set_defaults(func=cmd_res_list)

    p_rc = res_sub.add_parser("create")
    p_rc.add_argument("--cpu", type=int, default=2)
    p_rc.add_argument("--ram-gb", type=int, default=8)
    p_rc.add_argument("--disk-gb", type=int, default=20)
    p_rc.add_argument("--gpu-count", type=int, default=1)
    p_rc.add_argument("--gpu-model", default="")
    p_rc.add_argument("--start-at", type=float, required=True)
    p_rc.add_argument("--end-at", type=float, required=True)
    p_rc.add_argument("--reason", default="")
    p_rc.set_defaults(func=cmd_res_create)

    # ── HPC (Slurm gestionado; el token necesita scope "hpc") ──
    p_hpc = sub.add_parser("hpc", help="Clústeres HPC (Slurm) por usuario")
    hpc_sub = p_hpc.add_subparsers(dest="hpc_cmd", required=True)

    p_h1 = hpc_sub.add_parser("clusters", help="Lista tus clústeres")
    p_h1.set_defaults(func=cmd_hpc_clusters)

    p_h2 = hpc_sub.add_parser("create", help="Crea un clúster (1 ctl + N compute)")
    p_h2.add_argument("--name", required=True)
    p_h2.add_argument("--compute", type=int, default=2)
    p_h2.add_argument("--cpu", type=int, default=4)
    p_h2.add_argument("--ram-gb", type=int, default=8)
    p_h2.add_argument("--disk-gb", type=int, default=20)
    p_h2.add_argument("--gpu", type=int, default=0)
    p_h2.add_argument("--gpu-model", default="")
    p_h2.add_argument("--gpu-vram-mb", type=int, default=0)
    p_h2.set_defaults(func=cmd_hpc_create)

    p_h3 = hpc_sub.add_parser("status", help="Estado de un clúster")
    p_h3.add_argument("cluster_id")
    p_h3.set_defaults(func=cmd_hpc_status)

    p_h4 = hpc_sub.add_parser("submit", help="Envía un job (batch o interactivo)")
    p_h4.add_argument("cluster_id")
    p_h4.add_argument("--command", default="")
    p_h4.add_argument("--script", default="", help="Archivo con el comando a ejecutar")
    p_h4.add_argument("--name", default="")
    p_h4.add_argument("--cpus", type=int, default=1)
    p_h4.add_argument("--mem-mb", type=int, default=512)
    p_h4.add_argument("--gpus", type=int, default=0)
    p_h4.add_argument("--walltime", type=int, default=3600)
    p_h4.add_argument("--interactive", action="store_true")
    p_h4.set_defaults(func=cmd_hpc_submit)

    p_h5 = hpc_sub.add_parser("jobs", help="Lista jobs de un clúster")
    p_h5.add_argument("cluster_id")
    p_h5.add_argument("--state", default="",
                      help="queued|provisioning|running|succeeded|failed|canceled|preempted")
    p_h5.set_defaults(func=cmd_hpc_jobs)

    p_h6 = hpc_sub.add_parser("job", help="Detalle de un job")
    p_h6.add_argument("job_id")
    p_h6.set_defaults(func=cmd_hpc_job_show)

    p_h7 = hpc_sub.add_parser("logs", help="Logs de un job (viven en el clúster)")
    p_h7.add_argument("job_id")
    p_h7.add_argument("--tail", type=int, default=200)
    p_h7.set_defaults(func=cmd_hpc_logs)

    p_h8 = hpc_sub.add_parser("cancel", help="Cancela un job (reembolsa el hold)")
    p_h8.add_argument("job_id")
    p_h8.set_defaults(func=cmd_hpc_cancel)

    p_h9 = hpc_sub.add_parser("delete", help="Borra un clúster (descarta jobs y logs)")
    p_h9.add_argument("cluster_id")
    p_h9.set_defaults(func=cmd_hpc_delete)

    p_h10 = hpc_sub.add_parser("limits", help="Límites y estados de la API HPC")
    p_h10.set_defaults(func=cmd_hpc_limits)
    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
