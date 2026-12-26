#!/usr/bin/env python3
"""AI endpoints: API de gestión, proxy OpenAI-compatible y ciclo de vida.

Un endpoint = una imagen OCI autocontenida (motor + modelo) que se arranca
dentro de una VM GPU de nubecita.  El usuario elige una imagen del manifiesto;
nunca elige imagen Docker, motor, GPU ni parámetros de arranque.

La implementación se apoya en nubecita existente:
  * POST /vm para cuota, reserva GPU, placement y recursos/facturación;
  * QEMU/VFIO vía el agente del host (o Proxmox) para la VM;
  * cloud-init para cargar la imagen y arrancar el Engine dentro de la VM;
  * tunnel.py para exponer el puerto HTTP del Engine;
  * subdominio de organización + API key por endpoint.

URL pública de inferencia:
  https://<org>.nubecita.lat/ai/v1/<recurso OpenAI>
La API key identifica el endpoint; el path sólo contiene versión y operación.

Los huecos deliberados de esta demo están en docs/ai-endpoints-backlog.md.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import re
import secrets
import shlex
import textwrap
import time
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

import ai_endpoints as ai_spec
import lifecycle
import scheduler as scheduler_mod

log = logging.getLogger(__name__)

DEFAULT_REGISTRY = "/var/lib/nubecita/ai-registry"
ARTIFACT_TTL_SECONDS = int(os.environ.get("NUBECITA_AI_ARTIFACT_TTL", "14400"))
DEFAULT_AUTOSTOP_MINUTES = int(os.environ.get("NUBECITA_AI_AUTOSTOP_MINUTES", "15"))
AI_PUBLIC_DOMAIN = os.environ.get("AI_PUBLIC_DOMAIN", "nubecita.lat")

# Se setea en install() con el módulo app para no introducir un import circular.
_m = None

router = APIRouter(tags=["ai-endpoints"])
agent_router = APIRouter(tags=["agent"])


class EndpointCreate(BaseModel):
    image_id: str = Field(min_length=1, max_length=63)
    name: Optional[str] = Field(default=None, max_length=42)
    autostop_minutes: Optional[int] = Field(default=None, ge=0, le=10080)
    # Ajustes de engine opcionales, validados contra spec.limits del manifiesto
    # (p.ej. {"max_context": 65536, "max_running": 2}). Fuera de rango => 422.
    engine_params: Optional[dict] = None


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=8000)


def _app():
    if _m is None:
        raise RuntimeError("ai_endpoints_backend no inicializado")
    return _m


def _registry_root() -> Path:
    return Path(os.environ.get("NUBECITA_AI_IMAGE_REGISTRY", DEFAULT_REGISTRY))


def _min_disk_gib_for_artifact(artifact_bytes: int) -> int:
    """Mínimo de disco para el flujo docker-save de un artefacto dado.

    El pico ocurre durante `docker load`: el tar completo sigue en /tmp
    mientras se extrae la imagen (que pesa ~= el tar o más). Se estima
    3x el tamaño del artefacto + 15G de base del OS y margen. El
    dimensionamiento sale del dato del artefacto, no de un valor por
    imagen (caso real 2026-12-18: spec de 100G + artefacto de 33 GiB =>
    docker load murió con ENOSPC a mitad de la extracción)."""
    gib = artifact_bytes / (1024 ** 3)
    return int(math.ceil(gib * 3 + 15))


def _ai_min_disk_gib(spec) -> int:
    """Disco mínimo que exige el artefacto del spec (0 si no hay o no está
    en el registry local)."""
    if not getattr(spec, "artifact", None):
        return 0
    try:
        path = spec.artifact_path(_registry_root())
    except Exception:
        return 0
    if not path or not path.is_file():
        return 0
    try:
        return _min_disk_gib_for_artifact(path.stat().st_size)
    except OSError:
        return 0


def _load_registry() -> ai_spec.ImageRegistry:
    return ai_spec.ImageRegistry.load(_registry_root())


def _image_public(spec: ai_spec.ImageSpec) -> dict:
    out = spec.public()
    # "available" significa que el catálogo puede desplegarla ahora: existe el
    # artefacto local o se declara una imagen ya presente en los nodos.
    if spec.artifact:
        out["available"] = bool(spec.artifact_path(_registry_root()) and spec.artifact_path(_registry_root()).is_file())
    else:
        out["available"] = True
    return out


def _now() -> float:
    return time.time()


def _new_id() -> str:
    return "ep-" + secrets.token_hex(8)


def _openai_error(status: int, message: str, error_type: str = "invalid_request_error",
                  code: str = "") -> JSONResponse:
    body = {"error": {"message": message, "type": error_type}}
    if code:
        body["error"]["code"] = code
    return JSONResponse(body, status_code=status)


def _row_for_user(endpoint_id: str, client: dict) -> dict:
    m = _app()
    with m.db() as c:
        row = c.execute("SELECT * FROM ai_endpoints WHERE id=?", (endpoint_id,)).fetchone()
    if not row:
        raise HTTPException(404, "AI endpoint no encontrado")
    row = dict(row)
    if client.get("role") != "admin" and row["client_id"] != client["id"]:
        raise HTTPException(404, "AI endpoint no encontrado")
    return row


def _serialize(row: dict, *, include_key: str = "") -> dict:
    m = _app()
    data = {
        "id": row["id"],
        "name": row["name"],
        "image_id": row["image_id"],
        "image": row["image"],
        "engine": row["engine"],
        "model": row["model"],
        "api": row["api"],
        "status": row["status"],
        "url": f"https://{getattr(m, 'CLOUD_DOMAIN', '') or AI_PUBLIC_DOMAIN}/ai/v1",
        "node_id": row["node_id"] or None,
        "vmid": row["vmid"] if "vmid" in row.keys() else 0,
        "resources": {
            "cpu": row["cpu"],
            "ram_mb": row["ram_mb"],
            "disk_gb": row["disk_gb"],
            "gpu": row["gpu"],
            "gpu_model": row["gpu_model"],
        },
        "autostop_minutes": row["autostop_minutes"],
        "last_request_at": row["last_request_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "error": row["error"] or "",
        "engine_params": _row_engine_params(row),
    }
    if include_key:
        data["api_key"] = include_key
        data["api_key_note"] = "Guardala ahora: no se vuelve a mostrar."
    return data


def _row_engine_params(row: dict) -> dict:
    """ engine_params persistido de una fila (vacio si la columna no existe
    o la fila viene de una version anterior)."""
    raw = row["engine_params"] if "engine_params" in row.keys() else ""
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}


def _set_resource_state(endpoint_id: str, status: str, node_id: Optional[str] = None,
                        reason: str = "", gpu_mapping: Optional[str] = None) -> None:
    """Compatibilidad con el recurso legado ``kind='ai_endpoint'``.

    En el modelo actual el soporte físico es una VM y su estado lo escribe
    exclusivamente el worker de provisioning (vía lifecycle CAS); no se pisa
    desde el backend del endpoint para evitar carreras.
    """
    m = _app()
    with m.db() as c:
        sets = ["status=?", "status_reason=?"]
        vals: list[Any] = [status, reason]
        if node_id is not None:
            sets.append("node_id=?")
            vals.append(node_id)
        if gpu_mapping is not None:
            sets.append("gpu_mapping=?")
            vals.append(gpu_mapping)
        vals.append(endpoint_id)
        c.execute(
            f"UPDATE resources SET {', '.join(sets)} "
            "WHERE kind='ai_endpoint' AND ref_id=?",
            tuple(vals),
        )


def _update_endpoint(endpoint_id: str, **fields) -> None:
    if not fields:
        return
    m = _app()
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k}=?" for k in fields)
    with m.db() as c:
        c.execute(f"UPDATE ai_endpoints SET {cols} WHERE id=?", (*fields.values(), endpoint_id))


def _register_artifact(node_id: str, path: Path) -> str:
    m = _app()
    token = secrets.token_urlsafe(32)
    with m.db() as c:
        c.execute(
            "INSERT INTO ai_endpoint_artifacts (token_hash, node_id, path, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (ai_spec.hash_api_key(token), node_id, str(path), _now() + ARTIFACT_TTL_SECONDS),
        )
    return token


def _ai_vm_user_data(spec: ai_spec.ImageSpec, artifact_url: str = "",
                     ip: str = "", gw: str = "", dns: str = "",
                     bake: bool = False) -> str:
    """Cloud-init para cargar una imagen autocontenida y arrancar el Engine.

    El Engine corre como contenedor DENTRO de la VM, nunca en el host agente.

    bake=True genera la variante de horneado (POST /ai/images/{id}/bake):
    sin GPU ni Engine — sólo red + docker + carga de la imagen. El fetch es
    CONDICIONAL en ambos modos: si la plantilla ya trae la imagen precargada
    el bloque entero se saltea. Eso es lo que baja un deploy con GPU de
    ~40 min a < 5 min (caso real 2026-12-18, threshold de Moni): descargar
    35G + sha256 + docker load POR VM no entra en 5 minutos con ninguna
    red; la plantilla horneada paga ese costo una sola vez.
    """
    env_args = " ".join(shlex.quote(f"{k}={v}") for k, v in sorted(spec.env.items()))
    cmd = " ".join(shlex.quote(x) for x in (spec.command or []))
    gpu = "1" if spec.gpu else "0"
    image = shlex.quote(spec.image)
    lines = [
        "#!/usr/bin/env bash",
        "set -euxo pipefail",
        "exec > >(tee -a /var/log/nubecita-ai-bootstrap.log) 2>&1",
        "export DEBIAN_FRONTEND=noninteractive",
        "mkdir -p /var/lib/nubecita-ai",
    ]
    if ip:
        # 0) Red estática autocontenida. La template trae el network-config de
        #    cloud-init desactivado (99-disable-network-config.cfg) y no tiene
        #    /etc/machine-id; sin esto el NIC nunca se configura, cloud-init no
        #    aplica netplan y el bootstrap muere en "Temporary failure resolving
        #    archive.ubuntu.com". Se escribe un .network de systemd-networkd con
        #    la IP estática. Ojo: Gateway va en [Route], NO en [Network] — esa
        #    clave inválida en [Network] hace que networkd rechace el archivo
        #    entero y caiga al DHCP por defecto (que tampoco responde).
        _net_dns = (dns or "1.1.1.1").strip()
        lines += [
            "rm -f /etc/cloud/cloud.cfg.d/99-disable-network-config.cfg",
            "[ -s /etc/machine-id ] || head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \\n' > /etc/machine-id",
            "NIC=$(ls /sys/class/net/ 2>/dev/null | grep -vE '^(lo|docker0|veth.*|br-.*|lxc.*|tun.*|zt.*|virbr.*|docker_gwbridge.*)$' | head -1 || true)",
            '[ -n "$NIC" ] || NIC=eth0',
            "NETFILE=/etc/systemd/network/10-nubecita.network",
            "rm -f $NETFILE /etc/systemd/network/10-eth0.network",
            'echo "[Match]" > $NETFILE',
            'echo "Name=$NIC" >> $NETFILE',
            'echo "" >> $NETFILE',
            'echo "[Network]" >> $NETFILE',
            f'echo "Address={ip}" >> $NETFILE',
            f'echo "DNS={_net_dns}" >> $NETFILE',
            'echo "" >> $NETFILE',
            'echo "[Route]" >> $NETFILE',
            f'echo "Gateway={gw}" >> $NETFILE',
            "systemctl restart systemd-networkd 2>/dev/null || networkctl reload 2>/dev/null || true",
            "for _ in $(seq 1 30); do ip route show default 2>/dev/null | grep -q . && break; sleep 2; done || true",
        ]
    _vm_dns = os.environ.get("NUBECITA_VM_NAMESERVER", "").strip()
    if _vm_dns:
        lines.append(f"rm -f /etc/resolv.conf && printf 'nameserver {_vm_dns}\\noptions timeout:2 attempts:3\\n' > /etc/resolv.conf")
    lines += [
        "if ! command -v docker >/dev/null 2>&1; then",
        "  apt-get update",
        "  apt-get install -y ca-certificates curl gnupg",
        "  install -m 0755 -d /etc/apt/keyrings",
        "  curl -fsSL https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg",
        "  chmod a+r /etc/apt/keyrings/docker.gpg",
        "  . /etc/os-release",
        '  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" > /etc/apt/sources.list.d/docker.list',
        "  apt-get update",
        # Pin: el artifact se generó con docker 20.10.24 (host PVE); cargarlo
        # con 26.x trunca archivos de forma determinista (diag96). Forzamos la
        # serie 20.10 (la del generador) para que save/load sean simétricos.
        "  echo 'Package: docker-ce docker-ce-cli containerd.io' > /etc/apt/preferences.d/99nubecita-docker",
        "  echo 'Pin: version 5:20.10.*' >> /etc/apt/preferences.d/99nubecita-docker",
        "  echo 'Pin-Priority: 1000' >> /etc/apt/preferences.d/99nubecita-docker",
        "  apt-get install -y docker-ce docker-ce-cli containerd.io",
        "  systemctl enable --now docker || true",
        "fi",
    ]
    # nvidia-container-toolkit NO necesita GPU para instalarse: se hornea en la
    # plantilla (bake) para que un deploy con GPU salte el apt de ~3 min. El guard
    # `command -v nvidia-ctk` lo hace idempotente (no-op en plantilla horneada).
    if gpu == "1":
        lines += [
        "  if ! command -v nvidia-ctk >/dev/null 2>&1; then",
        "    apt-get update",
        "    apt-get install -y curl gnupg ca-certificates",
        "    install -m 0755 -d /usr/share/keyrings",
        "    curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg",
        "    . /etc/os-release",
        "    curl -fsSL \"https://nvidia.github.io/libnvidia-container/${ID}${VERSION_ID}/libnvidia-container.list\" | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' > /etc/apt/sources.list.d/nvidia-container-toolkit.list",
        "    apt-get update",
        "    apt-get install -y nvidia-container-toolkit",
        "  fi",
        ]
    if not bake:
        lines += [
        f"GPU_REQUIRED={gpu}",
        "GPU_ARGS=''",
        "if [ \"$GPU_REQUIRED\" = 1 ]; then",
        "  if ! command -v nvidia-smi >/dev/null 2>&1; then",
        "    echo 'GPU requerida pero nvidia-smi no está disponible' >&2",
        "    exit 1",
        "  fi",
        "  nvidia-ctk runtime configure --runtime=docker",
        "  systemctl restart docker || true",
        "  GPU_ARGS='--gpus all'",
        "fi",
    ]
    if artifact_url:
        # Guard genérico: imagen precargada (plantilla horneada) -> skip del
        # fetch completo; plantilla cold -> descarga+sha256+load+verify.
        #
        # Los artefactos pesan ~35G y un corte a mitad debe REANUDAR
        # (-C -), no reiniciar. Bucle propio en vez de --retry*:
        # --retry-all-errors requiere curl >= 7.71 y la template 20.04
        # trae 7.68 -> 'option unknown' mataba el bootstrap completo y
        # el engine nunca arrancaba (caso real 2026-12-18, e2e GPU).
        # Los flags de abajo (-f -L -C - -o) existen en cualquier curl.
        #
        # FIX integridad 19/12: reanudar con -C - hereda basura si un corte
        # anterior dejó el tar corrupto, y el sha256 posterior al download
        # mataba el bootstrap sin self-healing. Ahora el sha256 se valida
        # tras CADA descarga completa; si no matchea, el tar se invalida
        # (rm) y se re-descarga de cero (cap del bucle). Tras el load,
        # spec.verify (content check — mismo mecanismo que el path de bake)
        # detecta imágenes corruptas que `docker image inspect` da por
        # válidas (falso positivo diag96: docker 26.x sobre tar generado
        # con 20.10.24 deja libs en 0B). El skip guard incorpora verify.
        tar = "/tmp/nubecita-ai-image.tar"
        iq = shlex.quote(image)
        fetch = ["_ok=0"]
        if spec.sha256:
            q_url = shlex.quote(artifact_url)
            q_sha = shlex.quote(f"{spec.sha256}  {tar}")
            fetch += [
                "for _i in $(seq 1 12); do",
                f"  curl -fL -C - {q_url} -o {tar} "
                f"&& echo {q_sha} | sha256sum -c - >/dev/null 2>&1 && _ok=1 && break",
                f'  echo "intento $_i: descarga o sha256 invalidos; re-descarga de cero" >&2',
                f"  rm -f {tar}",
                "  sleep 5",
                "done",
            ]
        else:
            fetch += [
                "for _i in $(seq 1 12); do",
                f"  curl -fL -C - {shlex.quote(artifact_url)} -o {tar} && _ok=1 && break",
                "  sleep 5",
                "done",
            ]
        fetch.append('[ "$_ok" = 1 ] || { echo "descarga del artefacto fallo (integridad)" >&2; exit 1; }')
        if spec.verify:
            vq = shlex.quote(spec.verify)
            fetch += [
                f"docker load -i {tar}",
                f"rm -f {tar}",
                f"if ! docker run --rm --entrypoint /bin/sh {iq} -c {vq}; then",
                "  echo 'verify de contenido fallo: imagen corrupta; se borra para re-fetch' >&2",
                f"  docker rmi -f {iq} >/dev/null 2>&1 || true",
                "  exit 1",
                "fi",
            ]
        else:
            fetch += [
                f"docker load -i {tar}",
                f"rm -f {tar}",
            ]
        guard = f"docker image inspect {iq} >/dev/null 2>&1"
        if spec.verify:
            guard += (f" && docker run --rm --entrypoint /bin/sh {iq} "
                      f"-c {shlex.quote(spec.verify)} >/dev/null 2>&1")
        lines += [f"if ! ({guard}); then"] + fetch + ["fi"]
    else:
        lines += [
            f"if ! docker image inspect {image} >/dev/null 2>&1; then docker pull {image}; fi",
        ]
    if not bake:
        lines += [
        "docker rm -f nubecita-ai-engine >/dev/null 2>&1 || true",
        "docker run -d --restart=always --name nubecita-ai-engine --network host $GPU_ARGS "
        + (f"-e {env_args} " if env_args else "")
        + f"{image}" + (f" {cmd}" if cmd else ""),
        "echo 'nubecita-ai-engine started'",
    ]
    script = "\n".join(lines) + "\n"
    indented = textwrap.indent(script, "      ")
    return (
        "#cloud-config\n"
        "package_update: false\n"
        # wait-online (2m05s) y gdm (~10s) son el cuello del boot userspace en
        # las VMs AI (medido 19/12: systemd-analyze 2m20s userspace, y el
        # engine paga ~2min esperando network-online.target). bootcmd corre
        # temprano en CADA boot: enmascararlos antes de que docker/bootstrap
        # los esperen. mask es persistente y no-op si la unidad no existe.
        "bootcmd:\n"
        "  - [ bash, -c, 'systemctl mask --now systemd-networkd-wait-online.service gdm3.service gdm.service 2>/dev/null || true' ]\n"
        "write_files:\n"
        "  - path: /opt/nubecita-ai/bootstrap.sh\n"
        "    permissions: '0755'\n"
        "    content: |\n"
        f"{indented}"
        "runcmd:\n"
        "  - [ bash, /opt/nubecita-ai/bootstrap.sh ]\n"
    )


def _vm_engine_host_port(vmid: int) -> int:
    """Puerto local del host agente para el Engine de una VM.

    Cada VM tiene un Engine aislado; QEMU publica su puerto guest en un
    puerto distinto del host para que N endpoints convivan en el mismo nodo.
    """
    base = int(os.environ.get("NUBECITA_AI_ENGINE_HOST_PORT_BASE", "30000"))
    vm_base = int(os.environ.get("NUBECITA_AI_VM_ID_BASE", "6100"))
    return base + max(0, int(vmid) - vm_base)


def _artifact_download_url(spec: ai_spec.ImageSpec) -> str:
    """URL para bajar el artefacto de un spec ('' si no tiene).

    Las VMs corren en la misma red que cloudapi: bajar el artefacto por la
    URL pública lo saca al borde de Cloudflare y lo trae de vuelta por el
    túnel (~12 GB/h en la práctica). NUBECITA_ARTIFACT_BASE_URL fija la base
    interna (ej. http://10.20.0.20:8088); sin ella, fallback al dominio
    público.
    """
    if not spec.artifact:
        return ""
    path = spec.artifact_path(_registry_root())
    if not path or not path.is_file():
        raise RuntimeError(f"artefacto no encontrado para {spec.id}")
    token = _register_artifact("*", path)
    m = _app()
    _abase = os.environ.get("NUBECITA_ARTIFACT_BASE_URL", "").strip().rstrip("/")
    if _abase:
        return f"{_abase}/ai/artifacts/{token}"
    return f"https://{getattr(m, 'CLOUD_DOMAIN', '') or AI_PUBLIC_DOMAIN}/ai/artifacts/{token}"


def _baked_template_vmid(image_id: str) -> int:
    """template_vmid de un horneado 'done' para image_id, o 0 si no lo hay.

    Fast path de provisioning (threshold 5 min, 2026-12-18): si existe una
    plantilla horneada con la imagen docker ya cargada, el endpoint arranca
    desde ella y el bootstrap se saltea descarga+load por el guard
    condicional de _ai_vm_user_data.
    """
    try:
        with _app().db() as c:
            row = c.execute(
                "SELECT template_vmid FROM ai_baked_templates "
                "WHERE image_id=? AND status='done'", (image_id,)
            ).fetchone()
        return int(row["template_vmid"] or 0) if row else 0
    except Exception:
        # Tabla ausente (DB anterior a esta versión) o DB ilesible: cold path.
        return 0


# ---------------------------------------------------------------------------
# Horneado de plantillas (fast path < 5 min, 2026-12-18)
# ---------------------------------------------------------------------------
# Un deploy con GPU tardaba ~40 min porque CADA VM descargaba el artefacto
# (35G), verificaba sha256 y hacía `docker load`. Ninguna red achica eso
# dentro del threshold de 5 min de Moni. La solución generalista: hornear una
# plantilla PVE con la imagen docker YA cargada (una sola vez, vía
# POST /ai/images/{id}/bake, admin), y que el provisioning clone desde esa
# plantilla — el guard condicional de _ai_vm_user_data saltea descarga+load
# en cada deploy posterior. Sin cambios de comportamiento en el cold path.

AI_BAKE_TIMEOUT_MIN = int(os.environ.get("NUBECITA_AI_BAKE_TIMEOUT_MIN", "90"))
AI_BAKE_POLL_EVERY = 30
_bake_tasks: set = set()  # refs fuertes para que el GC no mate las tasks


def _bake_row(image_id: str):
    with _app().db() as c:
        row = c.execute("SELECT * FROM ai_baked_templates WHERE image_id=?",
                        (image_id,)).fetchone()
    return dict(row) if row else None


def _set_bake(image_id: str, **kw) -> None:
    if not kw:
        return
    sets = ", ".join(f"{k}=?" for k in kw)
    with _app().db() as c:
        c.execute(
            f"UPDATE ai_baked_templates SET {sets}, updated_at=? WHERE image_id=?",
            (*kw.values(), _now(), image_id),
        )


async def _reserve_builder_vmid(drv, image_id: str, node_id: str,
                                disk_gb: int) -> int:
    """Reserva atómicamente el vmid del builder del horneado; 0 si no hay.

    El vmid debe estar (a) libre en el ledger —la fila 'resources' es el
    candado de unicidad, mismo patrón atómico que create_vm, y
    managed_by='ai:bake:<id>' lo distingue de las VMs de clientes— y (b)
    AUSENTE de PVE. El punto (b) es la lección del bake #5 (18/12): el
    builder se CLONA sobre el vmid elegido, así que un vmid que todavía
    tiene config en PVE —p. ej. la plantilla horneada anterior, que además
    puede ser la base de linked clones (endpoints vivos) y por tanto NO
    poder destruírse— hacía que el clone revirtiera con el 500 críptico
    "unable to create VM N: config file already exists". Saltando los vmids
    presentes, el horneado siempre obtiene uno clonable; las plantillas
    viejas bloqueadas quedan para que las liberen sus endpoints (o el admin).
    """
    m = _app()
    present = await drv.exists_map()
    with m.db() as c:
        for cand in range(m.VM_ID_BASE, m.VM_ID_BASE + 300):
            if str(cand) in present:
                continue  # hay config en PVE: el clone chocaría
            cur = c.execute(
                "INSERT INTO resources (client_id, kind, ref_id, name, cpu, ram_mb, "
                "disk_gb, status, host_id, gpu_mapping, gpu_model, node_id, "
                "interruptible, managed_by) "
                "SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,? WHERE NOT EXISTS ("
                "  SELECT 1 FROM resources WHERE kind='vm' AND ref_id=? "
                "  AND status NOT IN ('deleted','failed'))",
                ("admin", "vm", str(cand), f"ai-bake-{image_id}"[:64], 4, 8192,
                 disk_gb, "provisioning", "", "", "", node_id, 0,
                 f"ai:bake:{image_id}", str(cand)),
            )
            if cur.rowcount:
                return cand
    return 0


async def _ai_bake_bg(image_id: str, node_id: str = "pve-1") -> None:
    """Hornea una plantilla con la imagen docker del spec ya cargada.

    VM builder (clone linked del template base, SIN GPU) -> arranque ->
    cloud-init baja y carga la imagen -> se sondea qga
    (`docker image inspect`) -> al aparecer: stop + make_template -> fila
    'done' con template_vmid. Timeout o fallo -> 'failed' + destroy builder.

    NO pasa por la cola de provision jobs: un bake ocupa ~20 min y
    bloquearía todo el provisioning de clientes. El estado vive en
    ai_baked_templates y install() reconcilia 'baking' huérfanos al
    reiniciar (el worker de bake no sobrevive reinicios).
    """
    log = logging.getLogger("cloudapi.ai_bake")
    m = _app()
    drv = m._driver_for_node(node_id)
    spec = _load_registry().images.get(image_id)
    if spec is None:
        _set_bake(image_id, status="failed", error=f"imagen {image_id} no existe")
        return
    try:
        artifact_url = _artifact_download_url(spec)
    except RuntimeError as e:
        _set_bake(image_id, status="failed", error=str(e))
        return
    # vmid del builder: libre en el ledger Y ausente de PVE (ver helper —
    # el builder se CLONA sobre el vmid, así que un vmid con config en PVE
    # haría chocar el clone; lección del bake #5).
    disk_gb = _ai_min_disk_gib(spec) or 40
    vmid = await _reserve_builder_vmid(drv, image_id, node_id, disk_gb)
    if not vmid:
        _set_bake(image_id, status="failed",
                  error="sin vmid libre para el builder")
        return
    _set_bake(image_id, builder_vmid=vmid, node_id=node_id,
              status="baking", error="")
    # Red de seguridad: el vmid se eligió ausente de PVE, pero entre el
    # snapshot y el create puede aparecer algo (race). Si aparece y no se
    # puede destruír (p.ej. base de linked clones), el error se propaga con
    # mensaje claro en vez de tragarse y clonar encima (500 críptico del
    # bake #5). Idempotente (no-op) si el vmid sigue libre.
    await drv.ensure_gone(vmid)
    ip = f"{m.VM_NET_PREFIX}.{vmid - m.VM_ID_BASE + 2}/24"
    user_data = _ai_vm_user_data(
        spec, artifact_url, ip=ip, gw=m.CLOUD_GW,
        dns=os.environ.get("NUBECITA_VM_NAMESERVER", ""), bake=True)
    body = m.VMCreate(cpu=4, ram_gb=8, disk_gb=disk_gb,
                      # rstrip evita colas "-."/"." al truncar (un id con punto
                      # dejaba un nombre DNS inválido para PVE, error 400).
                      name=f"ai-bake-{image_id}"[:15].rstrip("-."), gpu=False)
    ok = False
    err = ""
    try:
        await m._create_qemu_gpu_vm(vmid, {"id": "admin", "ssh_key": ""}, body,
                                    body.name, ip, "", node_id=node_id,
                                    user_data=user_data)
        await m._start_qemu_vm_fail_fast(drv, vmid)
        # Sondeo: ¿la imagen ya está dentro del guest? (qga puede tardar un
        # par de minutos en levantar; los errores acá son transitorios).
        if spec.verify:
            # verify de contenido: `docker image inspect` solo mira metadata y
            # da falso positivo si el `docker load` truncó archivos (docker 26.x
            # sobre un tar generado con 20.10.24 deja libs en 0 B — ver diag96).
            inspect_cmd = (f"docker image inspect {shlex.quote(spec.image)} "
                           f">/dev/null 2>&1 && docker run --rm "
                           f"--entrypoint /bin/sh {shlex.quote(spec.image)} "
                           f"-c {shlex.quote(spec.verify)} && echo BAKED")
        else:
            inspect_cmd = (f"docker image inspect {shlex.quote(spec.image)} "
                           ">/dev/null 2>&1 && echo BAKED")
        deadline = time.time() + AI_BAKE_TIMEOUT_MIN * 60
        while time.time() < deadline:
            await asyncio.sleep(AI_BAKE_POLL_EVERY)
            try:
                st = await drv.status(vmid, "qemu")
                if st.get("status") != "running":
                    # Dos lecturas consecutivas no-running antes de
                    # rendirse: el builder NO se apaga solo (el user-data
                    # de horneado no tiene poweroff), así que un stop real
                    # es anómalo — pero una race puntual no debe matar 14
                    # minutos de horneado (caso real 18/12).
                    await asyncio.sleep(5)
                    st = await drv.status(vmid, "qemu")
                    if st.get("status") != "running":
                        err = f"builder detenido antes de cargar la imagen ({st.get('status')})"
                        break
                res = await drv.guest_exec(vmid, ["bash", "-c", inspect_cmd])
                pid = int(res.get("pid") or 0)
                if not pid:
                    continue
                await asyncio.sleep(5)
                out = await drv.guest_exec_status(vmid, pid)
                if "BAKED" in str(out.get("out-data") or ""):
                    ok = True
                    break
            except Exception as e:  # qga no levantó todavía / API transitoria
                log.warning("bake %s poll: %s", image_id, e)
        if ok:
            try:
                await drv.stop(vmid, "qemu")
            except Exception:
                pass
            # stop() es fire-and-forget: sin esperar a que qemu salga,
            # PVE rechaza la conversión (bug real 18/12: 500 "you can't
            # convert a VM to template if VM is running").
            await drv.wait_stopped(vmid, "qemu")
            await drv.make_template(vmid)
            _set_bake(image_id, status="done", template_vmid=vmid, error="")
            log.info("bake %s listo: plantilla %d", image_id, vmid)
        else:
            _set_bake(image_id, status="failed",
                      error=err or f"timeout tras {AI_BAKE_TIMEOUT_MIN} min")
    except Exception as e:
        err = str(e)[:300]
        _set_bake(image_id, status="failed", error=err)
        log.error("bake %s fallo: %s", image_id, e)
    finally:
        if not ok:
            try:
                await drv.destroy(vmid, "qemu")
            except Exception:
                pass
        # Ratchet F-4: escrituras de status van por lifecycle (CAS), nunca
        # SQL crudo. ok => force_delete (provisioning->deleted); si no,
        # provision_fail (provisioning->failed).
        with m.db() as c:
            lifecycle.transition(
                c, client_id="admin", kind="vm", ref_id=str(vmid),
                event="force_delete" if ok else "provision_fail")


def _prepare_vm_bootstrap(endpoint_id: str, ip: str = "", gw: str = "",
                          dns: str = "") -> dict:
    """Prepara user-data + datos de publicación para la VM de un endpoint."""
    m = _app()
    with m.db() as c:
        row = c.execute("SELECT * FROM ai_endpoints WHERE id=?", (endpoint_id,)).fetchone()
    if not row:
        raise RuntimeError("AI endpoint no encontrado")
    row = dict(row)
    spec = _load_registry().get(row["image_id"])
    # Parámetros elegidos al crear el endpoint (si los hay): se inyectan en
    # el command del spec antes de generar el user-data del contenedor.
    ep_params = _row_engine_params(row)
    if ep_params and spec.command:
        try:
            spec = ai_spec.apply_engine_params(spec, ep_params)
        except Exception:
            log.exception("AI endpoint %s: engine_params %r no aplicables; se usan los del manifiesto",
                          endpoint_id, ep_params)
    artifact_url = _artifact_download_url(spec)
    return {
        "user_data": _ai_vm_user_data(spec, artifact_url, ip=ip, gw=gw, dns=dns),
        "port": int(spec.port),
        "health_path": spec.health_path or "/health",
        "api": spec.api,
        "model": spec.model,
        "gpu": bool(spec.gpu),
        "gpu_model": spec.gpu_model,
        # Fast path < 5 min: plantilla horneada si existe (0 = cold path).
        "template_vmid": _baked_template_vmid(spec.id),
    }


def _register_ai_vm_runtime(endpoint_id: str, node_id: str, host_port: int,
                           upstream_host: str = "") -> None:
    """Persiste el destino de datos de la VM antes del health check."""
    _update_endpoint(endpoint_id, node_id=node_id, host_port=int(host_port),
                     upstream_host=upstream_host or "", error="")
    # El estado de la VM (provisioning/running/stopped) lo administra el
    # worker de nubecita; acá sólo registramos el destino del endpoint.


def _touch_ai_endpoint(endpoint_id: str) -> None:
    """Renueva last_request_at SOLO cuando el engine RESPONDIÓ (aunque sea
    con un 4xx/5xx del motor). Antes el proxy lo renovaba antes de enviar:
    un engine muerto bajo tráfico renovaba el timer en cada request,
    evadía el autostop y seguía facturando (deuda 19/12)."""
    try:
        with m.db() as c:
            c.execute("UPDATE ai_endpoints SET last_request_at=? WHERE id=?",
                      (_now(), endpoint_id))
    except Exception:
        pass


class _AIEndpointStopped(Exception):
    """Señal interna: stop solicitado durante el provisioning."""


def _endpoint_status(endpoint_id: str) -> str:
    with _app().db() as c:
        row = c.execute("SELECT status FROM ai_endpoints WHERE id=?", (endpoint_id,)).fetchone()
    return row["status"] if row else "deleted"


_VM_LIVENESS_CHECK_EVERY = 15  # cada ~30s (el loop de health sondea cada 2s)


async def _vm_still_running(node_id: str, vmid: int) -> bool:
    """True si la VM sigue corriendo en su nodo.

    Beneficio de la duda ante errores transitorios de API (True): solo
    'stopped' o una VM que ya no existe cuentan como muertas.
    """
    if not vmid:
        return True
    try:
        drv = _app()._driver_for_node(node_id)
        st = await drv.status(vmid, "qemu")
        return st.get("status") == "running"
    except Exception as e:
        det = f"{getattr(e, 'detail', '')} {e}"
        if "does not exist" in det or "404" in det:
            return False
        return True


async def _wait_for_ai_vm_endpoint(endpoint_id: str, node_id: str,
                                  host_port: int, upstream_host: str = "",
                                  health_path: str = "/health",
                                  vmid: int = 0) -> None:
    """Espera activamente a que el Engine responda su health check.

    Con vmid>0 además verifica cada ~30s que la VM siga viva: si PVE la
    dejó stopped o explotó, fail-fast con error claro en vez de sondear un
    engine imposible hasta el timeout entero (caso real 2026-12-18: start
    colgado por VFIO + 3h de polling silencioso con lease renovándose).
    """
    m = _app()
    timeout = float(os.environ.get("NUBECITA_AI_STARTUP_TIMEOUT", "240"))
    deadline = time.monotonic() + timeout
    last_error = ""
    checks = 0
    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
        while time.monotonic() < deadline:
            checks += 1
            if _endpoint_status(endpoint_id) == "stopped":
                raise _AIEndpointStopped()
            if vmid and checks % _VM_LIVENESS_CHECK_EVERY == 0:
                if not await _vm_still_running(node_id, vmid):
                    raise RuntimeError(
                        f"la VM {vmid} dejó de correr durante el provisioning "
                        f"(último error del Engine: {last_error[:200] or 'sin datos'})")
            try:
                if upstream_host:
                    base = f"http://{upstream_host}:{int(host_port)}"
                else:
                    local_port = await m.tunnel_manager.ensure_forward(node_id, int(host_port))
                    if not local_port:
                        raise RuntimeError("nodo sin túnel activo")
                    base = f"http://127.0.0.1:{local_port}"
                resp = await client.get(base + (health_path or "/health"))
                if 200 <= resp.status_code < 400:
                    # 200 no basta: el Engine puede responder health antes de
                    # terminar de cargar el modelo (basalt: 200 con loaded:false).
                    # Si el payload anuncia 'loaded', exigir loaded=true.
                    ready = True
                    try:
                        payload = resp.json()
                        if isinstance(payload, dict) and "loaded" in payload:
                            ready = bool(payload["loaded"])
                    except Exception:
                        pass
                    if ready:
                        # running_at: el autostop mide la ventana desde que el
                        # endpoint quedó sirviendo, no desde created_at; el
                        # provisioning de ~4.5min se comía la ventana y los
                        # endpoints nuevos se apagaban a los 9-15min.
                        _update_endpoint(endpoint_id, status="running",
                                         error="", running_at=_now())
                        return
                    last_error = "engine sin modelo cargado"
                else:
                    last_error = f"HTTP {resp.status_code}"
            except Exception as e:
                last_error = str(e)
            await asyncio.sleep(2)
    raise RuntimeError(f"el Engine no quedó healthy en {int(timeout)}s: {last_error}")


async def _prepare_and_wait_ai_vm(endpoint_id: str, node_id: str,
                                  host_port: int, upstream_host: str = "",
                                  bootstrap: Optional[dict] = None,
                                  vmid: int = 0) -> bool:
    """Paso post-creación: publica el puerto y espera el Engine.

    Devuelve True si el Engine queda running y False si el usuario pidió
    stop mientras la VM todavía se aprovisionaba.
    """
    bootstrap = bootstrap or _prepare_vm_bootstrap(endpoint_id)
    if _endpoint_status(endpoint_id) == "stopped":
        return False
    _register_ai_vm_runtime(endpoint_id, node_id, host_port, upstream_host)
    try:
        await _wait_for_ai_vm_endpoint(
            endpoint_id, node_id, host_port, upstream_host,
            bootstrap.get("health_path") or "/health",
            vmid=vmid,
        )
        return True
    except _AIEndpointStopped:
        return False
    except Exception as e:
        _update_endpoint(endpoint_id, status="failed",
                         error=_app()._public_ai_error(e)[:500])
        _set_resource_state(endpoint_id, "failed", node_id=node_id,
                            reason=str(e)[:200])
        raise


async def _legacy_agent_command(node_id: str, op: str, args: dict) -> dict:
    """Compatibilidad: stop/delete de endpoints legacy ejecutados en el host.

    Las altas nuevas siempre crean una VM; este camino sólo limpia recursos
    antiguos y no puede crear un Engine en el host.
    """
    if op not in {"stop", "delete"}:
        raise RuntimeError("operación legacy no permitida")
    m = _app()
    drv = m._driver_for_node(node_id)
    direct = getattr(drv, f"ai_endpoint_{op}", None)
    if callable(direct):
        result = direct(**args)
        if inspect.isawaitable(result):
            result = await result
    else:
        cmd_id = drv._enqueue_command(f"ai_endpoint_{op}", args)
        result = await drv._wait_ack(cmd_id, timeout=300)
    if not isinstance(result, dict):
        raise RuntimeError(f"respuesta inválida del agente: {result!r}")
    if result.get("ok") is False or result.get("error"):
        raise RuntimeError(str(result.get("error") or result.get("msg") or result))
    return result


@router.get("/images")
async def list_images(client: dict = Depends(lambda: None)):
    # El Depends real se instala en install(); este placeholder no se usa.
    raise HTTPException(500, "ruta no inicializada")


@router.post("/endpoints", status_code=201)
async def create_endpoint(body: EndpointCreate, client: dict = Depends(lambda: None)):
    raise HTTPException(500, "ruta no inicializada")


@router.get("/endpoints")
async def list_endpoints(client: dict = Depends(lambda: None)):
    raise HTTPException(500, "ruta no inicializada")


@router.get("/endpoints/{endpoint_id}")
async def get_endpoint(endpoint_id: str, client: dict = Depends(lambda: None)):
    raise HTTPException(500, "ruta no inicializada")


@router.post("/endpoints/{endpoint_id}/stop")
async def stop_endpoint(endpoint_id: str, client: dict = Depends(lambda: None)):
    raise HTTPException(500, "ruta no inicializada")


@router.delete("/endpoints/{endpoint_id}")
async def delete_endpoint(endpoint_id: str, client: dict = Depends(lambda: None)):
    raise HTTPException(500, "ruta no inicializada")


@router.api_route("/ai/v1", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_endpoint_root(request: Request):
    return await _proxy("", request)


@router.api_route("/ai/v1/{path:path}",
                  methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_endpoint(path: str, request: Request):
    return await _proxy(path, request)


# Alias de compatibilidad del MVP: no forman parte del contrato público nuevo.
@router.api_route("/ai/proxy/v1/{path:path}",
                  methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
@router.api_route("/ai/stream/v1/{path:path}",
                  methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_endpoint_legacy(path: str, request: Request):
    return await _proxy(path, request)


def _client_for_org(org: str) -> Optional[str]:
    """Resuelve el username del dueño de un subdominio de nubecita.

    Hoy organización == usuario cliente.  Se compara el slug para que el
    subdominio público y el id interno no queden acoplados.
    """
    m = _app()
    with m.db() as c:
        rows = c.execute("SELECT username FROM users").fetchall()
    for r in rows:
        username = r["username"]
        try:
            if ai_spec.endpoint_org_slug(username) == org:
                return username
        except ValueError:
            continue
    return None


def _responses_content_to_chat(content: Any) -> Any:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return "" if content is None else str(content)
    parts = []
    text_only = []
    for part in content:
        if not isinstance(part, dict):
            text_only.append(str(part))
            parts.append({"type": "text", "text": str(part)})
            continue
        ptype = part.get("type")
        if ptype in {"input_text", "output_text", "text"}:
            text = str(part.get("text", ""))
            text_only.append(text)
            parts.append({"type": "text", "text": text})
        elif ptype == "input_image":
            url = part.get("image_url") or part.get("url") or ""
            if url:
                parts.append({"type": "image_url", "image_url": {"url": url}})
    if parts and len(text_only) == len(parts):
        return "\n".join(text_only)
    return parts


def _responses_to_chat_payload(payload: dict, model: str) -> dict:
    messages = []
    instructions = payload.get("instructions")
    if instructions:
        messages.append({"role": "system", "content": str(instructions)})
    inp = payload.get("input", "")
    if isinstance(inp, str):
        messages.append({"role": "user", "content": inp})
    elif isinstance(inp, list):
        for item in inp:
            if not isinstance(item, dict):
                messages.append({"role": "user", "content": str(item)})
                continue
            itype = item.get("type", "message")
            if itype == "function_call_output":
                messages.append({
                    "role": "tool",
                    "tool_call_id": item.get("call_id") or item.get("id") or "",
                    "content": str(item.get("output", "")),
                })
                continue
            role = item.get("role") or "user"
            if role not in {"system", "user", "assistant", "tool"}:
                role = "user"
            messages.append({
                "role": role,
                "content": _responses_content_to_chat(item.get("content", item.get("text", ""))),
            })
    if not messages:
        messages.append({"role": "user", "content": ""})
    out = {"model": model, "messages": messages}
    for src, dst in (
        ("temperature", "temperature"),
        ("top_p", "top_p"),
        ("max_output_tokens", "max_tokens"),
        ("max_tokens", "max_tokens"),
        ("stop", "stop"),
        ("presence_penalty", "presence_penalty"),
        ("frequency_penalty", "frequency_penalty"),
        ("tool_choice", "tool_choice"),
        ("response_format", "response_format"),
    ):
        if src in payload:
            out[dst] = payload[src]
    tools = []
    for tool in payload.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function" and "function" not in tool:
            fn = {k: tool[k] for k in ("name", "description", "parameters", "strict") if k in tool}
            tools.append({"type": "function", "function": fn})
        else:
            tools.append(tool)
    if tools:
        out["tools"] = tools
    return out


def _chat_to_responses_payload(payload: dict, model: str,
                               request_payload: Optional[dict] = None) -> dict:
    request_payload = request_payload or {}
    choice = (payload.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    text = message.get("content") or ""
    output = []
    if text:
        output.append({
            "type": "message",
            "id": f"msg_{secrets.token_hex(8)}",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        })
    for call in message.get("tool_calls") or []:
        fn = call.get("function") or {}
        call_id = call.get("id") or f"call_{secrets.token_hex(8)}"
        output.append({
            "type": "function_call",
            "id": f"fc_{secrets.token_hex(8)}",
            "call_id": call_id,
            "name": fn.get("name") or "",
            "arguments": fn.get("arguments") or "",
            "status": "completed",
        })
    usage = payload.get("usage") or {}
    input_tokens = usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0
    output_tokens = usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0
    total_tokens = usage.get("total_tokens", input_tokens + output_tokens) or 0
    return {
        "id": "resp_" + secrets.token_hex(12),
        "object": "response",
        "created_at": int(payload.get("created") or _now()),
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "instructions": request_payload.get("instructions"),
        "max_output_tokens": request_payload.get("max_output_tokens"),
        "model": payload.get("model") or model,
        "output": output,
        "output_text": text,
        "parallel_tool_calls": request_payload.get("parallel_tool_calls", True),
        "tool_choice": request_payload.get("tool_choice", "auto"),
        "tools": request_payload.get("tools") or [],
        "temperature": request_payload.get("temperature", 1),
        "text": request_payload.get("text") or {"format": {"type": "text"}},
        "top_p": request_payload.get("top_p", 1),
        "truncation": request_payload.get("truncation", "disabled"),
        "usage": {
            "input_tokens": input_tokens,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": output_tokens,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": total_tokens,
        },
    }


def _response_headers(upstream) -> dict:
    headers = {}
    for k, v in upstream.headers.items():
        if k.lower() in {"content-encoding", "transfer-encoding", "connection", "content-length"}:
            continue
        headers[k] = v
    return headers


def _is_event_stream(upstream) -> bool:
    return "text/event-stream" in (upstream.headers.get("content-type") or "").lower()


def _stream_upstream_response(client, upstream) -> StreamingResponse:
    """Proxy SSE progresivo; el caller transfiere al generador la propiedad
    del AsyncClient y del response upstream."""
    async def body_iter():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        body_iter(),
        status_code=upstream.status_code,
        headers=_response_headers(upstream),
    )


async def _proxy(path: str, request: Request):
    m = _app()
    # Acepta el dominio público objetivo y el dominio histórico de la
    # plataforma para no romper instalaciones existentes.
    org = ""
    for domain in {AI_PUBLIC_DOMAIN, getattr(m, "CLOUD_DOMAIN", "")}:
        if not domain:
            continue
        org = ai_spec.endpoint_hostname(request.headers, domain)
        if org:
            break
    if not org:
        return _openai_error(404, "host inválido para AI endpoint", "not_found_error", "host_not_found")

    key = ""
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        key = auth[7:].strip()
    if not key:
        key = (request.headers.get("x-api-key") or "").strip()
    if not key:
        return _openai_error(401, "API key requerida", "authentication_error", "invalid_api_key")

    # Auth del proxy (cambio 22/12): dos caminos, en este orden.
    # 1) Token de usuario NATIVO de la plataforma (tabla user_tokens) con el
    #    scope 'ai'.  El endpoint se elige por header x-nubecita-ai-endpoint o
    #    por el campo model (id o nombre).  Los endpoints nuevos NO llevan
    #    API key propia.
    # 2) API key legacy del endpoint (hash globalmente único): endpoints
    #    creados antes de este cambio.
    sel_header = (request.headers.get("x-nubecita-ai-endpoint") or "").strip()
    sel_model = ""
    if not sel_header:
        try:
            _preview = await request.json()
            if isinstance(_preview, dict):
                sel_model = str(_preview.get("model") or "").strip()
        except Exception:
            sel_model = ""
    key_h = ai_spec.hash_api_key(key)
    user_row = None
    row = None
    with m.db() as c:
        user_row = c.execute(
            "SELECT ut.scopes FROM user_tokens ut"
            " JOIN users u ON u.username = ut.username"
            " WHERE ut.token_hash = ? AND u.role = 'client'",
            (key_h,),
        ).fetchone()
        if user_row is not None:
            sel = sel_header or sel_model
            if sel:
                row = c.execute(
                    "SELECT * FROM ai_endpoints"
                    " WHERE (id = ? OR name = ?) AND status != 'deleted'",
                    (sel, sel),
                ).fetchone()
        else:
            row = c.execute(
                "SELECT * FROM ai_endpoints WHERE api_key_hash = ? AND status != 'deleted'",
                (key_h,),
            ).fetchone()
    if user_row is not None:
        try:
            scopes = json.loads(user_row["scopes"] or "[]")
        except Exception:
            scopes = []
        if not isinstance(scopes, list) or "ai" not in scopes:
            return _openai_error(403, "El token de usuario no tiene el scope 'ai'",
                                 "permission_error", "scope_denied")
        if not row:
            return _openai_error(404, "Endpoint AI no encontrado: pasá el header"
                                      " x-nubecita-ai-endpoint o el campo model con el"
                                      " id o nombre del endpoint",
                                 "invalid_request_error", "endpoint_not_found")
    elif not row:
        return _openai_error(401, "API key inválida", "authentication_error", "invalid_api_key")
    row = dict(row)
    if row["status"] != "running":
        return _openai_error(409, f"AI endpoint {row['name']} está {row['status']}",
                             "invalid_request_error", "endpoint_not_running")
    if not row["node_id"] or not row["host_port"]:
        return _openai_error(503, "AI endpoint sin destino de datos", "api_error", "no_backend")

    try:
        upstream_host = (row.get("upstream_host") or "").strip()
        if upstream_host:
            local_port = int(row["host_port"])
            base_url = f"http://{upstream_host}:{local_port}"
        else:
            local_port = await m.tunnel_manager.ensure_forward(row["node_id"], int(row["host_port"]))
            if not local_port:
                raise RuntimeError("nodo sin túnel activo")
            base_url = f"http://127.0.0.1:{local_port}"
    except Exception as e:
        log.warning("ai endpoint %s: no se pudo abrir destino: %s", row["id"], e)
        return _openai_error(503, "nodo del AI endpoint no disponible", "api_error", "node_unavailable")

    # last_request_at se renueva SOLO cuando el engine responde (ver
    # _touch_ai_endpoint más abajo): renovar antes de enviar mantenía vivo
    # un endpoint con el motor muerto bajo tráfico (autostop/billing).

    suffix = path.lstrip("/")
    url = f"{base_url}/v1/"
    if suffix:
        url += suffix
    if request.url.query:
        url += "?" + request.url.query

    forward_headers = {}
    for k, v in request.headers.items():
        lk = k.lower()
        if lk in {"host", "authorization", "cookie", "x-api-key", "content-length"}:
            continue
        if lk.startswith("x-forwarded-"):
            continue
        forward_headers[k] = v
    forward_headers["x-nubecita-ai-endpoint"] = row["id"]
    body = await request.body()
    is_responses_post = suffix == "responses" and request.method.upper() == "POST"
    payload = None
    if is_responses_post:
        try:
            payload = json.loads(body or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("body no es objeto")
        except Exception:
            return _openai_error(400, "JSON inválido para Responses", "invalid_request_error", "invalid_json")
        if row["api"] != "responses" and payload.get("stream"):
            return _openai_error(
                400,
                "esta imagen sólo expone Chat Completions; el streaming de Responses "
                "requiere una imagen con api=responses",
                "invalid_request_error",
                "responses_streaming_unsupported",
            )

    # Si el motor declara Chat Completions, traducimos la Responses API en el
    # borde. Si declara Responses, intentamos nativo y sólo caemos a la
    # traducción cuando el motor responde que no existe el endpoint.
    if is_responses_post:
        timeout = httpx.Timeout(300.0, connect=10.0)
        native_needed = row["api"] == "responses"
        client = httpx.AsyncClient(timeout=timeout)
        if native_needed:
            try:
                upstream = await client.send(
                    client.build_request(
                        "POST", url, content=body, headers=forward_headers,
                    ),
                    stream=True,
                )
            except Exception as e:
                await client.aclose()
                log.warning("ai endpoint %s: upstream error: %s", row["id"], e)
                return _openai_error(502, "error conectando con el AI endpoint",
                                     "api_error", "upstream_error")
            _touch_ai_endpoint(row["id"])  # el engine respondió (aunque sea 404/405/501)
            if upstream.status_code not in {404, 405, 501}:
                if _is_event_stream(upstream):
                    # Native Responses streaming: no bufferizamos el SSE.
                    return _stream_upstream_response(client, upstream)
                content = await upstream.aread()
                headers = _response_headers(upstream)
                await upstream.aclose()
                await client.aclose()
                return Response(
                    content=content,
                    status_code=upstream.status_code,
                    headers=headers,
                )
            await upstream.aclose()
        if payload.get("stream"):
            await client.aclose()
            return _openai_error(
                400,
                "el motor no soporta Responses streaming; usar stream=false o "
                "una imagen con api=responses",
                "invalid_request_error",
                "responses_streaming_unsupported",
            )
        chat_payload = _responses_to_chat_payload(
            payload, row["model"] or str(payload.get("model") or "local"),
        )
        chat_url = f"http://127.0.0.1:{local_port}/v1/chat/completions"
        try:
            upstream = await client.post(chat_url, json=chat_payload, headers=forward_headers)
        except Exception as e:
            await client.aclose()
            log.warning("ai endpoint %s: chat fallback error: %s", row["id"], e)
            return _openai_error(502, "error conectando con el AI endpoint",
                                 "api_error", "upstream_error")
        _touch_ai_endpoint(row["id"])  # el engine respondió
        if upstream.status_code >= 400:
            content = upstream.content
            headers = _response_headers(upstream)
            await client.aclose()
            return Response(
                content=content,
                status_code=upstream.status_code,
                headers=headers,
            )
        try:
            converted = _chat_to_responses_payload(
                upstream.json(), row["model"] or str(payload.get("model") or "local"),
                request_payload=payload,
            )
        except Exception:
            await client.aclose()
            return _openai_error(502, "respuesta inválida del motor de chat",
                                 "api_error", "invalid_upstream_response")
        await client.aclose()
        return JSONResponse(converted)

    client = httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=10.0))
    try:
        upstream = await client.send(
            client.build_request(request.method, url, content=body, headers=forward_headers),
            stream=True,
        )
    except Exception as e:
        await client.aclose()
        log.warning("ai endpoint %s: upstream error: %s", row["id"], e)
        return _openai_error(502, "error conectando con el AI endpoint", "api_error", "upstream_error")

    _touch_ai_endpoint(row["id"])  # el engine respondió (headers recibidas)
    return _stream_upstream_response(client, upstream)


@router.get("/ai/artifacts/{token}")
async def download_vm_artifact(token: str):
    """Descarga del artefacto desde una VM durante cloud-init.

    El token es una capability aleatoria de corta duración; no expone el
    catálogo ni permite enumerar artefactos. Puede servir varias veces hasta
    expirar: la descarga de ~33G puede cortarse y el cliente reanuda.
    """
    m = _app()
    token_hash = ai_spec.hash_api_key(token)
    with m.db() as c:
        row = c.execute(
            "SELECT * FROM ai_endpoint_artifacts WHERE token_hash=?", (token_hash,)
        ).fetchone()
    if not row or row["expires_at"] < _now():
        raise HTTPException(404, "artefacto no encontrado o vencido")
    path = Path(row["path"])
    if not path.is_file():
        raise HTTPException(404, "artefacto no disponible")
    # NO se borra el token al servir: un corte a mitad de descarga hace que
    # curl reanude con el mismo token; borrarlo convertiría el reintento en
    # 404. La expiración por TTL hace la limpieza.
    return FileResponse(path, media_type="application/octet-stream", filename=path.name)


@agent_router.get("/ai-artifacts/{token}")
async def download_artifact(token: str, authorization: str = Header(default="")):
    """Descarga one-shot del artefacto por el agente seleccionado.

    La credencial del agente se valida con el helper de app; el token de
    artefacto queda atado a ese node_id y vence.
    """
    m = _app()
    agent = m._agent_auth(authorization)
    token_hash = ai_spec.hash_api_key(token)
    with m.db() as c:
        row = c.execute(
            "SELECT * FROM ai_endpoint_artifacts WHERE token_hash=?", (token_hash,)
        ).fetchone()
    if not row or row["expires_at"] < _now():
        raise HTTPException(404, "artefacto no encontrado o vencido")
    if row["node_id"] != agent["node_id"]:
        raise HTTPException(403, "artefacto de otro nodo")
    path = Path(row["path"])
    if not path.is_file():
        raise HTTPException(404, "artefacto no disponible")
    # El registro vence por TTL (no se borra al servir): los reintentos de
    # descarga reanudan con el mismo token en vez de recibir 404.
    return FileResponse(path, media_type="application/octet-stream", filename=path.name)


async def _create_impl(body: EndpointCreate, client: dict):
    m = _app()
    try:
        registry = _load_registry()
        spec = registry.get(body.image_id)
    except ai_spec.ManifestError as e:
        raise HTTPException(503, f"registro de imágenes inválido: {e}")
    except KeyError:
        raise HTTPException(404, f"imagen {body.image_id!r} no está en el manifiesto")
    if spec.visibility == "private" and client.get("role") != "admin":
        raise HTTPException(403,
                          f"la imagen {spec.id!r} es privada; sólo los admins pueden desplegarla")
    try:
        name = ai_spec.validate_endpoint_name(body.name) if body.name else \
            ai_spec.default_endpoint_name(spec.id, secrets.token_hex(3))
    except ValueError as e:
        raise HTTPException(422, str(e))

    # Parámetros de engine: se validan contra los limits del manifiesto antes
    # de persistir; fuera de rango => 422 con mensaje accionable.
    try:
        engine_params = ai_spec.validate_engine_params(spec, body.engine_params)
    except ValueError as e:
        raise HTTPException(422, str(e))
    if engine_params and not spec.command:
        raise HTTPException(422,
                            f"la imagen {spec.id!r} no define un command ajustable")

    autostop = body.autostop_minutes
    if autostop is None:
        autostop = spec.autostop_minutes or DEFAULT_AUTOSTOP_MINUTES

    endpoint_id = _new_id()
    # 22/12: los endpoints NO generan API key propia — el proxy se autentica
    # con tokens de usuario nativos (scope 'ai').  Las keys legacy de endpoints
    # existentes siguen funcionando (hash en la fila).
    now = _now()
    # El disco se dimensiona desde el tamaño REAL del artefacto (pico del
    # flujo docker-save ~3x + base); ver _min_disk_gib_for_artifact.
    effective_disk = max(int(spec.disk_gb), _ai_min_disk_gib(spec),
                         8 if spec.gpu else 1)
    try:
        with m.db() as c:
            c.execute(
                """INSERT INTO ai_endpoints
                   (id, client_id, name, image_id, image, engine, model, api, port,
                    cpu, ram_mb, disk_gb, gpu, gpu_model, api_key_hash, status,
                    autostop_minutes, created_at, updated_at, engine_params)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'provisioning',
                           ?, ?, ?, ?)""",
                (endpoint_id, client["id"], name, spec.id, spec.image, spec.engine,
                 spec.model, spec.api, spec.port, spec.cpu, spec.ram_mb,
                 effective_disk,
                 spec.gpu, spec.gpu_model, "", autostop, now, now,
                 json.dumps(engine_params) if engine_params else ""),
            )
    except Exception as e:
        if "UNIQUE" in str(e):
            raise HTTPException(409, f"ya existe un AI endpoint llamado {name!r}")
        raise

    # ── Warm pool: si hay una VM GPU warm lista para esta imagen, adoptarla
    # (< 60 s) en vez de cold-provisionar (~6 min: init VFIO/GPU + carga del
    # modelo). Si no hay ninguna (o la adopción falla), se cae al cold path de
    # abajo SIN cambios. Ver ai_warm_pool.py.
    import ai_warm_pool
    try:
        adopted = await ai_warm_pool.try_adopt(
            client, endpoint_id, spec,
            cpu=max(1, int(spec.cpu)),
            ram_gb=max(1, (int(spec.ram_mb) + 1023) // 1024),
            disk_gb=effective_disk,
        )
    except Exception:
        log.exception("AI endpoint %s: warm pool try_adopt falló; cold path", endpoint_id)
        adopted = False
    if adopted:
        with m.db() as c:
            fresh = c.execute("SELECT * FROM ai_endpoints WHERE id=?", (endpoint_id,)).fetchone()
        return _serialize(dict(fresh))

    # Reservar y crear la VM GPU existente de nubecita.  POST /vm aplica cuota,
    # saldo, placement y GPU; el engine se arranca dentro de ella por cloud-init.
    vm_name = re.sub(r"[^a-z0-9-]+", "-", f"ai-{name}-{endpoint_id[:6]}".lower()).strip("-")[:60]
    vm_body = m.VMCreate(
        cpu=max(1, int(spec.cpu)),
        ram_gb=max(1, (int(spec.ram_mb) + 1023) // 1024),
        disk_gb=effective_disk,
        name=vm_name,
        image=os.environ.get("NUBECITA_AI_VM_IMAGE", "ubuntu-24.04"),
        gpu=bool(spec.gpu),
        gpu_model=spec.gpu_model or "",
        interruptible=False,
        template="ubuntu-24.04",
        ssh_keys=[],
    )
    vmid = 0
    try:
        ctx_token = m.AI_VM_CONTEXT.set({
            "managed_by": f"ai:{endpoint_id}",
            "ai_endpoint_id": endpoint_id,
        })
        try:
            created = await m.create_vm(client=client, body=vm_body)
        finally:
            m.AI_VM_CONTEXT.reset(ctx_token)
        vmid = int(created.get("vmid") or 0)
        if not vmid:
            raise RuntimeError(f"respuesta de create_vm sin vmid: {created}")
        with m.db() as c:
            resource = c.execute(
                "SELECT node_id FROM resources WHERE kind='vm' AND ref_id=?",
                (str(vmid),),
            ).fetchone()
        node_id = resource["node_id"] if resource else ""
        _update_endpoint(endpoint_id, node_id=node_id, host_port=int(spec.port), vmid=vmid)
    except Exception as e:
        detail = getattr(e, "detail", None) or str(e)
        status_code = getattr(e, "status_code", 500)
        log.exception("AI endpoint %s: no se pudo crear la VM", endpoint_id)
        with m.db() as c:
            if not vmid:
                c.execute("DELETE FROM ai_endpoints WHERE id=?", (endpoint_id,))
        _update_endpoint(endpoint_id, status="failed",
                         error=m._public_ai_error(e)[:500])
        _set_resource_state(endpoint_id, "failed", reason=str(detail)[:200])
        raise HTTPException(status_code, "no se pudo desplegar el AI endpoint: "
                                         + m._public_ai_error(e))

    with m.db() as c:
        fresh = c.execute("SELECT * FROM ai_endpoints WHERE id=?", (endpoint_id,)).fetchone()
    return _serialize(dict(fresh))


async def _list_impl(client: dict):
    m = _app()
    with m.db() as c:
        if client.get("role") == "admin":
            rows = c.execute("SELECT * FROM ai_endpoints ORDER BY created_at DESC").fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM ai_endpoints WHERE client_id=? ORDER BY created_at DESC",
                (client["id"],),
            ).fetchall()
    return {"endpoints": [_serialize(dict(r)) for r in rows]}


async def _get_impl(endpoint_id: str, client: dict):
    return _serialize(_row_for_user(endpoint_id, client))


async def _chat_impl(endpoint_id: str, message: str, client: dict):
    """Mini-chat de la consola: reenvía el mensaje al motor del endpoint.

    La consola ya está autenticada (token de usuario), así que este proxy
    evita pedir la API key del endpoint y evita problemas de CORS: el
    navegador habla same-origin con cloudapi y cloudapi habla con el motor
    de la VM por la red interna.
    """
    row = _row_for_user(endpoint_id, client)
    if row["status"] != "running":
        raise HTTPException(409, f"el endpoint no está activo (estado {row['status']})")
    host = row.get("upstream_host") or ""
    port = int(row.get("host_port") or 0)
    if not host or not port:
        raise HTTPException(503, "el endpoint no tiene un motor registrado")
    base = f"http://{host}:{port}"
    async with httpx.AsyncClient(timeout=180) as hc:
        model = row.get("model") or ""
        try:
            mg = await hc.get(base + "/v1/models")
            if mg.status_code == 200:
                data = mg.json().get("data") or []
                if data and data[0].get("id"):
                    model = data[0]["id"]
        except Exception:
            pass
        if not model:
            raise HTTPException(502, "el motor no reportó ningún modelo")
        r = await hc.post(base + "/v1/chat/completions", json={
            "model": model,
            "messages": [{"role": "user", "content": message}],
        })
    if r.status_code != 200:
        raise HTTPException(502, f"el motor respondió {r.status_code}: {r.text[:200]}")
    data = r.json()
    reply = ""
    try:
        reply = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    except Exception:
        reply = ""
    return {"reply": reply, "model": model}


async def _stop_impl(endpoint_id: str, client: dict):
    row = _row_for_user(endpoint_id, client)
    if row["status"] == "stopped":
        return _serialize(row)
    if row["status"] not in ("running", "provisioning", "starting"):
        raise HTTPException(409, f"no se puede detener un endpoint en estado {row['status']}")

    if row["status"] == "provisioning":
        # El worker de create_vm consulta este estado y cierra la VM como
        # stopped sin destruir su disco.  No tocamos resources directamente:
        # compite con la transición CAS del provisioning.
        _update_endpoint(endpoint_id, status="stopped")
    else:
        vmid = int(row["vmid"] or 0)
        if vmid:
            try:
                # Marcador '_ai_internal': el guard de /vm no aplica a las
                # llamadas internas del backend AI (aislamiento 20/12).
                await _app().client_vm_stop(vmid, {"id": row["client_id"], "_ai_internal": True})
            except Exception as e:
                detail = getattr(e, "detail", None) or str(e)
                status_code = getattr(e, "status_code", 502)
                # Si la VM no responde no marcamos stopped: el estado físico es
                # incierto y billing debe seguir protegiendo el saldo.
                raise HTTPException(status_code, f"no se pudo detener el AI endpoint: {detail}")
        elif row["node_id"]:
            # Compatibilidad con endpoints del MVP viejo (contenedor en host).
            try:
                await _legacy_agent_command(row["node_id"], "stop", {"endpoint_id": endpoint_id})
            except Exception as e:
                raise HTTPException(502, f"no se pudo detener el AI endpoint: {e}")
        # F-063(b) 2026-12-24: liberar la GPU al detener (mapping PCI +
        # hostpci). Una VM detenida ya no retiene la única GPU del cluster —
        # antes bloqueaba bakes/deploys de otros con 409. Best-effort: el
        # stop ya ocurrió; si la liberación falla queda el comportamiento
        # previo y se loguea. El start la re-reclama (ver _start_impl). Los
        # endpoints sin GPU son no-op.
        detach = getattr(_app(), "_ai_gpu_detach_for_stop", None)
        if detach is not None and vmid:
            try:
                released = await detach(vmid, str(row["node_id"] or ""))
                if released:
                    log.info("AI endpoint %s: GPU %s liberada al detener",
                             endpoint_id, released)
            except Exception as e:
                log.warning("AI endpoint %s: no se pudo liberar la GPU al detener: %s",
                            endpoint_id, e)
        _update_endpoint(endpoint_id, status="stopped")
        _set_resource_state(endpoint_id, "stopped", gpu_mapping="")
    with _app().db() as c:
        fresh = c.execute("SELECT * FROM ai_endpoints WHERE id=?", (endpoint_id,)).fetchone()
    return _serialize(dict(fresh))


async def _start_impl(endpoint_id: str, client: dict):
    """Reanuda un endpoint detenido: arranca su VM y espera al motor.

    Aislamiento AI (20/12): arrancar un endpoint AI es responsabilidad del
    endpoint, no de la API generica /vm. El estado transitorio 'starting'
    permite Detener a mitad de arranque (_wait_for_ai_vm_endpoint ve
    'stopped' y aborta) y last_request_at se resetea al entrar en 'starting'
    para que el autostop cuente desde running_at (ventana completa sin
    requests nuevas).
    """
    row = _row_for_user(endpoint_id, client)
    if row["status"] == "running":
        return _serialize(row)
    if row["status"] != "stopped":
        raise HTTPException(409, f"no se puede arrancar un endpoint en estado {row['status']}")
    vmid = int(row["vmid"] or 0)
    node_id = str(row["node_id"] or "")
    host_port = int(row["host_port"] or 0)
    upstream_host = str(row["upstream_host"] or "") if "upstream_host" in row.keys() else ""
    if not vmid or not host_port:
        raise HTTPException(409, "el endpoint no tiene VM asignada — desplegá uno nuevo")
    _update_endpoint(endpoint_id, status="starting", error="", last_request_at=None)
    _set_resource_state(endpoint_id, "starting")
    # F-063(b) 2026-12-24: la GPU se liberó al detener — re-reclamarla y
    # re-anexarla a la VM antes de arrancar (mismo mecanismo que el create).
    # Sin GPU libre => 409 claro y el endpoint queda 'stopped' reanudable.
    # Endpoints sin GPU: no-op (devuelve '').
    gpu_mapping_id = ""
    reattach = getattr(_app(), "_ai_gpu_reattach_for_start", None)
    if reattach is not None:
        try:
            gpu_mapping_id = await reattach(vmid, node_id)
        except HTTPException as e:
            _update_endpoint(endpoint_id, status="stopped", error=str(e.detail)[:300])
            raise
        except Exception as e:
            log.warning("AI endpoint %s: no se pudo re-anexar la GPU: %s", endpoint_id, e)
            _update_endpoint(endpoint_id, status="stopped",
                             error=_app()._public_ai_error(e)[:300])
            raise HTTPException(502, _app()._public_ai_error(e))
    try:
        await _app().client_vm_start(vmid, {"id": row["client_id"], "_ai_internal": True})
    except Exception as e:
        log.warning("AI endpoint %s: no se pudo arrancar la VM: %s", endpoint_id, e)
        _update_endpoint(endpoint_id, status="stopped",
                         error=_app()._public_ai_error(e)[:300])
        raise HTTPException(502, _app()._public_ai_error(e))
    try:
        bootstrap = _prepare_vm_bootstrap(endpoint_id) or {}
        await _wait_for_ai_vm_endpoint(endpoint_id, node_id, host_port, upstream_host,
                                       bootstrap.get("health_path") or "/health",
                                       vmid=vmid)
    except _AIEndpointStopped:
        # Lo detuvieron durante el arranque: el estado ya es 'stopped'.
        pass
    except Exception as e:
        # Revierte a 'stopped' (reanudable) en vez de 'failed': una falla
        # transitoria (tunel/motor) no debe obligar a redeploy completo.
        log.warning("AI endpoint %s: el motor no quedó healthy: %s", endpoint_id, e)
        _update_endpoint(endpoint_id, status="stopped",
                         error=_app()._public_ai_error(e)[:300])
        raise HTTPException(502, _app()._public_ai_error(e))
    if _endpoint_status(endpoint_id) == "stopped":
        # Detenido durante el arranque: no resucitar; devolver el estado real.
        with _app().db() as c:
            fresh = c.execute("SELECT * FROM ai_endpoints WHERE id=?", (endpoint_id,)).fetchone()
        return _serialize(dict(fresh))
    _set_resource_state(endpoint_id, "running", gpu_mapping=gpu_mapping_id or None)
    with _app().db() as c:
        fresh = c.execute("SELECT * FROM ai_endpoints WHERE id=?", (endpoint_id,)).fetchone()
    return _serialize(dict(fresh))


async def _delete_impl(endpoint_id: str, client: dict):
    row = _row_for_user(endpoint_id, client)
    if row["status"] == "deleted":
        return {"id": endpoint_id, "status": "deleted"}
    vmid = int(row["vmid"] or 0)
    if vmid:
        try:
            # delete_vm destruye la VM, libera GPU y borra facturación.  Para
            # provisioning usa el camino CAS 'deleting' del worker.
            await _app().delete_vm(vmid, {"id": row["client_id"], "_ai_internal": True})
        except Exception as e:
            detail = getattr(e, "detail", None) or str(e)
            status_code = getattr(e, "status_code", 502)
            if status_code != 404:
                raise HTTPException(status_code, f"no se pudo borrar el AI endpoint: {detail}")
    elif row["node_id"]:
        # Compatibilidad con endpoints heredados.
        try:
            await _legacy_agent_command(row["node_id"], "delete", {"endpoint_id": endpoint_id})
        except Exception as e:
            raise HTTPException(502, f"no se pudo borrar el AI endpoint: {e}")
    _update_endpoint(endpoint_id, status="deleted", host_port=0)
    _set_resource_state(endpoint_id, "deleted", gpu_mapping="")
    with _app().db() as c:
        c.execute("DELETE FROM credit_billing WHERE ref_key=?",
                  (f"ai_endpoint:{endpoint_id}",))
        # Borrado real del registro: libera el nombre para volver a crearlo.
        # La fila histórica de resources se conserva para auditoría.
        c.execute("DELETE FROM ai_endpoints WHERE id=?", (endpoint_id,))
    return {"id": endpoint_id, "status": "deleted"}


async def stop_for_billing(endpoint_id: str) -> None:
    """Callback de credit_billing_loop cuando el saldo no alcanza."""
    m = _app()
    with m.db() as c:
        row_query = c.execute("SELECT * FROM ai_endpoints WHERE id=?", (endpoint_id,)).fetchone()
    if not row_query or row_query["status"] != "running":
        return
    await _stop_impl(endpoint_id, {"id": row_query["client_id"], "role": "admin"})


async def stop_for_vm(vmid: int) -> None:
    """Stop por billing/autostop de la VM administrada de un endpoint."""
    with _app().db() as c:
        row = c.execute("SELECT * FROM ai_endpoints WHERE vmid=?", (int(vmid),)).fetchone()
    if not row or row["status"] != "running":
        return
    await _stop_impl(row["id"], {"id": row["client_id"], "role": "admin"})


async def autostop_once() -> int:
    """Detiene endpoints sin tráfico por más que su ventana de autostop."""
    m = _app()
    now = _now()
    with m.db() as c:
        rows = [dict(r) for r in c.execute(
            """SELECT * FROM ai_endpoints
               WHERE status='running' AND autostop_minutes > 0
                 AND COALESCE(last_request_at, NULLIF(running_at, 0), created_at)
                     + autostop_minutes * 60 < ?""",
            (now,),
        ).fetchall()]
    stopped = 0
    for row in rows:
        try:
            await _stop_impl(row["id"], {"id": row["client_id"], "role": "admin"})
            stopped += 1
            log.info("AI endpoint %s detenido por inactividad", row["id"])
        except Exception as e:
            log.warning("AI endpoint %s: autostop falló: %s", row["id"], e)
    return stopped


async def autostop_loop() -> None:
    while True:
        try:
            await asyncio.sleep(30)
            await autostop_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error("ai_autostop_loop: %s", e)


def install(app_module) -> None:
    """Registra esquema, rutas y worker en la app FastAPI de nubecita."""
    global _m
    _m = app_module
    m = app_module

    with m.db() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS ai_endpoints (
                id TEXT PRIMARY KEY,
                client_id TEXT NOT NULL,
                name TEXT NOT NULL,
                image_id TEXT NOT NULL,
                image TEXT NOT NULL,
                engine TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                api TEXT NOT NULL DEFAULT 'responses',
                port INTEGER NOT NULL DEFAULT 8080,
                node_id TEXT NOT NULL DEFAULT '',
                host_port INTEGER NOT NULL DEFAULT 0,
                cpu INTEGER NOT NULL DEFAULT 1,
                ram_mb INTEGER NOT NULL DEFAULT 1024,
                disk_gb INTEGER NOT NULL DEFAULT 10,
                gpu INTEGER NOT NULL DEFAULT 0,
                gpu_model TEXT NOT NULL DEFAULT '',
                api_key_hash TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'provisioning',
                error TEXT NOT NULL DEFAULT '',
                autostop_minutes INTEGER NOT NULL DEFAULT 15,
                last_request_at REAL,
                running_at REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE (client_id, name)
            )
        """)
        c.execute("""
            CREATE INDEX IF NOT EXISTS idx_ai_endpoints_client
            ON ai_endpoints (client_id, status)
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS ai_endpoint_artifacts (
                token_hash TEXT PRIMARY KEY,
                node_id TEXT NOT NULL,
                path TEXT NOT NULL,
                expires_at REAL NOT NULL
            )
        """)
        c.execute("""
            CREATE INDEX IF NOT EXISTS idx_ai_artifacts_expiry
            ON ai_endpoint_artifacts (expires_at)
        """)
        # Migraciones aditivas para DBs creadas por el MVP anterior.
        ai_cols = {r[1] for r in c.execute("PRAGMA table_info(ai_endpoints)").fetchall()}
        if "vmid" not in ai_cols:
            c.execute("ALTER TABLE ai_endpoints ADD COLUMN vmid INTEGER NOT NULL DEFAULT 0")
        if "upstream_host" not in ai_cols:
            c.execute("ALTER TABLE ai_endpoints ADD COLUMN upstream_host TEXT NOT NULL DEFAULT ''")
        if "running_at" not in ai_cols:
            c.execute("ALTER TABLE ai_endpoints ADD COLUMN running_at REAL NOT NULL DEFAULT 0")
        if "engine_params" not in ai_cols:
            c.execute("ALTER TABLE ai_endpoints ADD COLUMN engine_params TEXT NOT NULL DEFAULT ''")
        c.execute("""
            CREATE INDEX IF NOT EXISTS idx_ai_endpoints_key
            ON ai_endpoints (client_id, api_key_hash, status)
        """)

    # Estado de horneado de plantillas (fast path < 5 min de provisioning).
    # Una fila por image_id: status baking/done/failed + vmid de la plantilla
    # terminada. 'baking' huérfanos (proceso reiniciado a mitad) se marcan
    # failed acá mismo: el task de bake no sobrevive reinicios y el upsert de
    # la ruta permite re-hornear sin cirugía.
    with m.db() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS ai_baked_templates (
                image_id TEXT PRIMARY KEY,
                template_vmid INTEGER NOT NULL DEFAULT 0,
                builder_vmid INTEGER NOT NULL DEFAULT 0,
                node_id TEXT NOT NULL DEFAULT 'pve-1',
                status TEXT NOT NULL DEFAULT 'baking',
                error TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        c.execute("UPDATE ai_baked_templates SET status='failed', "
                  "error='worker reiniciado durante el horneado', updated_at=? "
                  "WHERE status='baking'", (_now(),))

    # Rutas con la dependencia de autenticación real de nubecita.  Se definen
    # wrappers en vez de Depends(lambda) para que OpenAPI/TestClient funcionen
    # exactamente igual que el resto de los endpoints.
    auth_dep = Depends(m.current_client)
    admin_dep = m.admin_auth

    async def images_route(client=auth_dep):
        try:
            registry = _load_registry()
            return {"images": [_image_public(registry.images[k]) for k in sorted(registry.images)]}
        except ai_spec.ManifestError as e:
            raise HTTPException(503, f"registro de imágenes inválido: {e}")

    async def create_route(body: EndpointCreate, client=auth_dep):
        return await _create_impl(body, client)

    async def list_route(client=auth_dep):
        return await _list_impl(client)

    async def get_route(endpoint_id: str, client=auth_dep):
        return await _get_impl(endpoint_id, client)

    async def chat_route(endpoint_id: str, body: ChatRequest, client=auth_dep):
        return await _chat_impl(endpoint_id, body.message, client)

    async def stop_route(endpoint_id: str, client=auth_dep):
        return await _stop_impl(endpoint_id, client)

    async def start_route(endpoint_id: str, client=auth_dep):
        return await _start_impl(endpoint_id, client)

    async def delete_route(endpoint_id: str, client=auth_dep):
        return await _delete_impl(endpoint_id, client)

    # Quita los placeholders declarados arriba y monta las implementaciones.
    # FIX F-043 (16/12): los placeholders se declaran SIN prefijo /ai
    # (@router.get("/images"), @router.post("/endpoints"), ...), pero este set
    # filtraba con "/ai/..." -> nunca matcheaba, los handlers muertos (500
    # 'ruta no inicializada') quedaban registrados y se publicaban en OpenAPI.
    for route in list(router.routes):
        if getattr(route, "path", "") in {
            "/images", "/endpoints", "/endpoints/{endpoint_id}",
            "/endpoints/{endpoint_id}/stop",
        }:
            router.routes.remove(route)
    router.add_api_route("/ai/images", images_route, methods=["GET"])
    router.add_api_route("/ai/endpoints", create_route, methods=["POST"], status_code=201)
    router.add_api_route("/ai/endpoints", list_route, methods=["GET"])
    router.add_api_route("/ai/endpoints/{endpoint_id}", get_route, methods=["GET"])
    router.add_api_route("/ai/endpoints/{endpoint_id}/stop", stop_route, methods=["POST"])
    router.add_api_route("/ai/endpoints/{endpoint_id}/start", start_route, methods=["POST"])
    router.add_api_route("/ai/endpoints/{endpoint_id}", delete_route, methods=["DELETE"])
    router.add_api_route("/ai/endpoints/{endpoint_id}/chat", chat_route, methods=["POST"])

    # --- Horneado de plantillas (admin): POST/GET/DELETE ---
    async def bake_post_route(image_id: str, node_id: str = "pve-1",
                              _admin=Depends(admin_dep)):
        registry = _load_registry()
        if image_id not in registry.images:
            raise HTTPException(404, f"imagen {image_id} no existe")
        if not registry.images[image_id].artifact:
            raise HTTPException(400, "la imagen no tiene artefacto que horneear")
        row = _bake_row(image_id)
        if row and row["status"] == "baking":
            raise HTTPException(409, "horneado ya en curso")
        if row and row["status"] == "done":
            return {"status": "done", "image_id": image_id,
                    "template_vmid": row["template_vmid"], "duplicate": True}
        now = _now()
        with m.db() as c:
            c.execute(
                "INSERT INTO ai_baked_templates (image_id, template_vmid, "
                "builder_vmid, node_id, status, error, created_at, updated_at) "
                "VALUES (?, 0, 0, ?, 'baking', '', ?, ?) "
                "ON CONFLICT(image_id) DO UPDATE SET status='baking', error='', "
                "node_id=excluded.node_id, updated_at=excluded.updated_at",
                (image_id, node_id, now, now),
            )
        task = asyncio.create_task(_ai_bake_bg(image_id, node_id))
        _bake_tasks.add(task)
        task.add_done_callback(_bake_tasks.discard)
        return {"status": "baking", "image_id": image_id}

    async def bake_status_route(image_id: str, _admin=Depends(admin_dep)):
        row = _bake_row(image_id)
        if not row:
            raise HTTPException(404, "sin horneado para esa imagen")
        return row

    async def bake_delete_route(image_id: str, _admin=Depends(admin_dep)):
        row = _bake_row(image_id)
        if not row:
            raise HTTPException(404, "sin horneado para esa imagen")
        if row["status"] == "baking":
            raise HTTPException(409, "horneado en curso; esperar a que termine")
        # Destruye plantilla y builder viejos (best-effort) y borra la fila.
        for vid in (row["template_vmid"], row["builder_vmid"]):
            vid = int(vid or 0)
            if not vid:
                continue
            try:
                drv = m._driver_for_node(row["node_id"] or "pve-1")
                st = await drv.status(vid, "qemu")
                if st.get("status") == "running":
                    await drv.stop(vid, "qemu")
                await drv.destroy(vid, "qemu")
            except Exception:
                pass
        with m.db() as c:
            c.execute("DELETE FROM ai_baked_templates WHERE image_id=?",
                      (image_id,))
        return {"status": "deleted", "image_id": image_id}

    router.add_api_route("/ai/images/{image_id}/bake", bake_post_route,
                         methods=["POST"])
    router.add_api_route("/ai/images/{image_id}/bake", bake_status_route,
                         methods=["GET"])
    router.add_api_route("/ai/images/{image_id}/bake", bake_delete_route,
                         methods=["DELETE"])
    m.app.include_router(router)
    m.app.include_router(agent_router, prefix="/agent")

    @m.app.on_event("startup")
    async def _start_ai_autostop():
        m.app.state.ai_autostop_task = asyncio.create_task(autostop_loop())

    log.info("AI endpoints habilitados (registry=%s)", _registry_root())