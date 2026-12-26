#!/usr/bin/env python3
"""AI endpoints: manifiesto de imágenes autocontenidas y helpers puros.

Un AI endpoint es una imagen OCI autocontenida (motor + modelo) que se despliega
como API OpenAI-compatible en un nodo de nubecita.  Este módulo concentra lo que
se puede probar sin FastAPI ni Docker:

* lectura/validación del manifiesto del registro local;
* paths seguros dentro del registry;
* nombres/ids y URLs públicas estables;
* generación/verificación de API keys por endpoint.

El registro inicial es un directorio local.  Se admite un catálogo raíz
``manifest.json`` con ``{"images": [...]}`` y también un ``manifest.json`` por
subdirectorio.  Los artefactos (tar de ``docker save``) se referencian relativos
al registry.  No se asume un registry OCI: eso queda en el backlog.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

MANIFEST_FILENAME = "manifest.json"
SUPPORTED_APIS = {"responses", "openai", "chat_completions"}
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}[a-z0-9]$")
_IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/:@-]{0,254}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")


class ManifestError(ValueError):
    """Error de validación del manifiesto de una imagen."""


# Param -> flag del engine. Solo se aceptan parámetros Known; el manifiesto
# no puede inventar flags que el backend no sepa validar/inyectar.
ENGINE_PARAM_FLAGS = {
    "max_context": "--max-context",
    "max_running": "--max-running",
}


def _parse_limits(image_id: str, raw: Any) -> dict[str, dict[str, int]]:
    """Valida el bloque `limits` del manifiesto.

    Forma: {"max_context": {"min": 8192, "max": 131072, "default": 131072}}.
    Solo parámetros en ENGINE_PARAM_FLAGS; min/max/default son enteros positivos
    con min <= default <= max. Un bloque inválido rompe el catálogo (fail-fast):
    mejor un manifiesto que no carga que límites silenciosamente mal.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ManifestError(f"{image_id}: limits debe ser un objeto")
    out: dict[str, dict[str, int]] = {}
    for key, bound in raw.items():
        if key not in ENGINE_PARAM_FLAGS:
            raise ManifestError(
                f"{image_id}: parámetro de engine desconocido en limits: {key!r} "
                f"(válidos: {', '.join(sorted(ENGINE_PARAM_FLAGS))})"
            )
        if not isinstance(bound, dict):
            raise ManifestError(f"{image_id}: limits.{key} debe ser un objeto")
        try:
            lo = int(bound["min"])
            hi = int(bound["max"])
            dflt = int(bound["default"])
        except (KeyError, TypeError, ValueError):
            raise ManifestError(f"{image_id}: limits.{key} necesita min/max/default enteros")
        if lo < 1 or hi < lo or not (lo <= dflt <= hi):
            raise ManifestError(
                f"{image_id}: limits.{key} incoherente (min={lo} max={hi} default={dflt})"
            )
        out[key] = {"min": lo, "max": hi, "default": dflt}
    return out


def apply_engine_params(spec: "ImageSpec", params: dict[str, int]) -> "ImageSpec":
    """Devuelve una copia de spec con sus flags de engine ajustados.

    Reemplaza el valor del flag si ya está en command; si no, lo agrega al
    final. Los keys deben venir ya validados (ver validate_engine_params).
    """
    import dataclasses
    cmd = list(spec.command or [])
    for key, value in params.items():
        flag = ENGINE_PARAM_FLAGS[key]
        for i, tok in enumerate(cmd):
            if tok == flag and i + 1 < len(cmd):
                cmd[i + 1] = str(value)
                break
        else:
            cmd.extend([flag, str(value)])
    return dataclasses.replace(spec, command=cmd)


def validate_engine_params(spec: "ImageSpec", params: Any) -> dict[str, int]:
    """Valida engine_params contra los limits del spec. Devuelve el dict
    normalizado (vacío si no se pidió nada). Lanza ValueError con mensaje
    accionable si algo está fuera de rango o no está permitido."""
    if params in (None, {}, []):
        return {}
    if not isinstance(params, dict):
        raise ValueError("engine_params debe ser un objeto con max_context/max_running")
    if not spec.limits:
        raise ValueError(f"la imagen {spec.id!r} no acepta parámetros de engine")
    out: dict[str, int] = {}
    for key, value in params.items():
        if key not in ENGINE_PARAM_FLAGS:
            raise ValueError(
                f"parámetro desconocido: {key!r} (válidos: {', '.join(sorted(ENGINE_PARAM_FLAGS))})"
            )
        bound = spec.limits.get(key)
        if not bound:
            raise ValueError(f"el parámetro {key!r} no está disponible en esta imagen")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
            raise ValueError(f"{key} debe ser un entero")
        value = int(value)
        if value < bound["min"] or value > bound["max"]:
            raise ValueError(
                f"{key}={value} fuera de rango: se permiten {bound['min']}–{bound['max']}. "
                "Valores más extremos degradan el rendimiento del modelo."
            )
        out[key] = value
    return out


def slug_endpoint_name(value: str) -> str:
    """Normaliza un nombre de endpoint para usarlo en DNS/path."""
    name = re.sub(r"[^a-z0-9-]+", "-", (value or "").lower()).strip("-")
    name = re.sub(r"-{2,}", "-", name)
    return name[:42].strip("-")


def _int(value: Any, default: int, field_name: str, minimum: int = 0) -> int:
    if value is None:
        return default
    try:
        out = int(value)
    except (TypeError, ValueError):
        raise ManifestError(f"{field_name}: se esperaba un entero")
    if out < minimum:
        raise ManifestError(f"{field_name}: debe ser >= {minimum}")
    return out


def _safe_artifact(root: Path, artifact: str) -> Path:
    """Resuelve un artefacto sin permitir escape del registry (incluye symlink)."""
    p = (root / artifact).resolve()
    try:
        p.relative_to(root.resolve())
    except ValueError:
        raise ManifestError("artifact: debe estar dentro del registry")
    return p


@dataclass(frozen=True)
class ImageSpec:
    """Imagen desplegable, ya validada."""

    id: str
    name: str
    image: str
    engine: str = "llama.cpp"
    model: str = ""
    api: str = "responses"
    port: int = 8080
    health_path: str = "/health"
    cpu: int = 1
    ram_mb: int = 1024
    disk_gb: int = 10
    gpu: int = 0
    gpu_model: str = ""
    vram_mb: int = 0
    artifact: Optional[str] = None
    sha256: Optional[str] = None
    env: dict[str, str] = field(default_factory=dict)
    command: Optional[list[str]] = None
    # Parámetros de engine ajustables por el usuario al desplegar, con sus
    # límites sanos: {"max_context": {"min": 8192, "max": 131072, "default": 131072}, ...}.
    # Vacío = la imagen no acepta parámetros. El frontend lee esto para renderizar
    # los controles; el backend valida contra los mismos límites.
    limits: dict[str, dict[str, int]] = field(default_factory=dict)
    autostop_minutes: int = 0
    visibility: str = "public"
    description: str = ""
    source: str = ""
    verify: str = ""

    @classmethod
    def from_dict(cls, data: dict, *, root: Path, source: str = "") -> "ImageSpec":
        if not isinstance(data, dict):
            raise ManifestError(f"{source or 'manifiesto'}: se esperaba un objeto")
        image_id = str(data.get("id") or data.get("name") or "").strip()
        if not _ID_RE.match(image_id):
            raise ManifestError(
                f"{source or 'manifiesto'}: id inválido {image_id!r} "
                "(usar a-z, 0-9, '.', '_' o '-'; máx. 63)"
            )
        name = str(data.get("label") or data.get("name") or image_id).strip()
        image = str(data.get("image") or data.get("ref") or "").strip()
        if not _IMAGE_RE.match(image):
            raise ManifestError(f"{image_id}: image inválida o ausente: {image!r}")
        engine = str(data.get("engine") or data.get("runtime") or "llama.cpp").strip()
        api = str(data.get("api") or data.get("protocol") or "responses").strip().lower()
        if api == "chat_completions":
            api = "openai"
        if api not in SUPPORTED_APIS:
            raise ManifestError(
                f"{image_id}: api {api!r} no soportada ({', '.join(sorted(SUPPORTED_APIS))})"
            )
        port = _int(data.get("port", data.get("container_port")), 8080, f"{image_id}.port", 1)
        if port > 65535:
            raise ManifestError(f"{image_id}: port debe ser <= 65535")
        health_path = str(data.get("health_path") or data.get("healthcheck_path") or "/health").strip()
        if not health_path.startswith("/") or "\n" in health_path or "\r" in health_path:
            raise ManifestError(f"{image_id}: health_path debe ser un path HTTP absoluto")

        resources = data.get("resources") or {}
        if not isinstance(resources, dict):
            raise ManifestError(f"{image_id}: resources debe ser un objeto")

        def req(key: str, default: int, minimum: int = 0) -> int:
            return _int(resources.get(key, data.get(key)), default, f"{image_id}.{key}", minimum)

        gpu = req("gpu", 0)
        if gpu not in (0, 1):
            raise ManifestError(f"{image_id}: esta versión soporta gpu=0 o gpu=1")
        vram_mb = req("vram_mb", 0)
        if vram_mb and not gpu:
            raise ManifestError(f"{image_id}: vram_mb requiere gpu=1")
        cpu = req("cpu", 1, 1)
        ram_mb = req("ram_mb", 1024, 256)
        disk_gb = req("disk_gb", 10, 1)

        env_raw = data.get("env") or {}
        if not isinstance(env_raw, dict):
            raise ManifestError(f"{image_id}: env debe ser un objeto")
        env: dict[str, str] = {}
        for k, v in env_raw.items():
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(k)):
                raise ManifestError(f"{image_id}: variable de entorno inválida: {k!r}")
            env[str(k)] = str(v)

        command = data.get("command")
        if command is not None:
            if not isinstance(command, list) or not all(isinstance(x, str) for x in command):
                raise ManifestError(f"{image_id}: command debe ser una lista de strings")
            if not command:
                command = None

        limits = _parse_limits(image_id, data.get("limits"))

        artifact = data.get("artifact")
        if artifact is not None:
            artifact = str(artifact).strip()
            if not artifact or os.path.isabs(artifact):
                raise ManifestError(f"{image_id}: artifact debe ser un path relativo")
            _safe_artifact(root, artifact)
        sha256 = data.get("sha256")
        if sha256:
            sha256 = str(sha256).lower().removeprefix("sha256:")
            if not _SHA256_RE.match(sha256):
                raise ManifestError(f"{image_id}: sha256 inválido")
        if artifact and not sha256:
            # Integridad obligatoria cuando hay artifact: sin sha256, un tar
            # corrupto (corte + reanudación con curl -C -) pasa desapercibido
            # hasta docker load (deuda 19/12). Las imágenes actuales la cumplen.
            raise ManifestError(
                f"{image_id}: artifact requiere sha256 (integridad del artefacto obligatoria)"
            )
        autostop = _int(data.get("autostop_minutes"), 0, f"{image_id}.autostop_minutes")
        visibility = str(data.get("visibility") or "public").strip().lower()
        if visibility not in ("public", "private"):
            raise ManifestError(
                f"{image_id}: visibility debe ser 'public' o 'private' "
                f"(recibido: {data.get('visibility')!r})"
            )
        verify = str(data.get("verify") or "").strip()
        return cls(
            id=image_id,
            name=name,
            image=image,
            engine=engine,
            model=str(data.get("model") or ""),
            api=api,
            port=port,
            health_path=health_path,
            cpu=cpu,
            ram_mb=ram_mb,
            disk_gb=disk_gb,
            gpu=gpu,
            gpu_model=str(resources.get("gpu_model", data.get("gpu_model")) or ""),
            vram_mb=vram_mb,
            artifact=artifact,
            sha256=sha256,
            env=env,
            command=command,
            limits=limits,
            autostop_minutes=autostop,
            visibility=visibility,
            description=str(data.get("description") or ""),
            source=source,
            verify=verify,
        )

    def artifact_path(self, root: Path) -> Optional[Path]:
        if not self.artifact:
            return None
        return _safe_artifact(root, self.artifact)

    def public(self) -> dict:
        """Vista de catálogo para clientes: sin paths internos ni secretos."""
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "engine": self.engine,
            "model": self.model,
            "api": self.api,
            "port": self.port,
            "health_path": self.health_path,
            "resources": {
                "cpu": self.cpu,
                "ram_mb": self.ram_mb,
                "disk_gb": self.disk_gb,
                "gpu": self.gpu,
                "gpu_model": self.gpu_model,
                "vram_mb": self.vram_mb,
            },
            "autostop_minutes": self.autostop_minutes,
            "visibility": self.visibility,
            "image": self.image,
            "available": self.artifact is not None,
            "limits": self.limits,
        }


class ImageRegistry:
    """Catálogo inmutable leído del directorio local en cada operación."""

    def __init__(self, root: str | os.PathLike[str], images: Iterable[ImageSpec] = ()):
        self.root = Path(root)
        self.images = {s.id: s for s in images}

    @classmethod
    def load(cls, root: str | os.PathLike[str]) -> "ImageRegistry":
        root_path = Path(root)
        found: dict[str, ImageSpec] = {}
        errors: list[str] = []

        def add(data: Any, source: str) -> None:
            try:
                if isinstance(data, dict) and "images" in data:
                    entries = data.get("images")
                    if not isinstance(entries, list):
                        raise ManifestError(f"{source}: images debe ser una lista")
                    for i, entry in enumerate(entries):
                        spec = ImageSpec.from_dict(entry, root=root_path, source=f"{source}[{i}]")
                        if spec.id in found:
                            raise ManifestError(f"{source}: id duplicado {spec.id!r}")
                        found[spec.id] = spec
                elif isinstance(data, list):
                    for i, entry in enumerate(data):
                        spec = ImageSpec.from_dict(entry, root=root_path, source=f"{source}[{i}]")
                        if spec.id in found:
                            raise ManifestError(f"{source}: id duplicado {spec.id!r}")
                        found[spec.id] = spec
                else:
                    spec = ImageSpec.from_dict(data, root=root_path, source=source)
                    if spec.id in found:
                        raise ManifestError(f"{source}: id duplicado {spec.id!r}")
                    found[spec.id] = spec
            except ManifestError as e:
                errors.append(str(e))

        catalog = root_path / MANIFEST_FILENAME
        if catalog.is_file():
            try:
                add(json.loads(catalog.read_text()), str(catalog))
            except (OSError, json.JSONDecodeError) as e:
                errors.append(f"{catalog}: JSON inválido: {e}")

        if root_path.is_dir():
            for child in sorted(root_path.iterdir()):
                mf = child / MANIFEST_FILENAME
                if child.is_dir() and mf.is_file():
                    try:
                        add(json.loads(mf.read_text()), str(mf))
                    except (OSError, json.JSONDecodeError) as e:
                        errors.append(f"{mf}: JSON inválido: {e}")

        if errors:
            raise ManifestError("; ".join(errors))
        return cls(root_path, found.values())

    def get(self, image_id: str) -> ImageSpec:
        try:
            return self.images[image_id]
        except KeyError:
            raise KeyError(image_id)

    def public(self) -> list[dict]:
        return [self.images[k].public() for k in sorted(self.images)]


def new_api_key() -> str:
    """API key opaca; se muestra una vez. No codifica datos del endpoint."""
    return "nbai_" + secrets.token_urlsafe(32)


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def api_key_matches(key: str, expected_hash: str) -> bool:
    return hmac.compare_digest(hash_api_key(key), expected_hash or "")


def endpoint_org_slug(client_id: str) -> str:
    """Slug DNS de la organización.

    En esta versión cliente y organización comparten identidad (users.username).
    Cuando exista un objeto organización independiente, sólo cambia este helper.
    """
    slug = slug_endpoint_name(client_id)
    if not slug:
        raise ValueError("client_id no produce un subdominio válido")
    return slug


def endpoint_public_url(cloud_domain: str, client_id: str, name: str = "") -> str:
    """URL pública estable de la API OpenAI-compatible de una organización.

    La API key identifica el endpoint; el path sólo contiene la versión y la
    operación: https://<org>.nubecita.lat/ai/v1/responses.
    """
    return f"https://{endpoint_org_slug(client_id)}.{cloud_domain}/ai/v1"


def endpoint_hostname(request_headers: Any, cloud_domain: str) -> Optional[str]:
    """Extrae la organización del Host: <org>.<cloud_domain>[:puerto]."""
    host = ""
    try:
        host = request_headers.get("host") or ""
    except AttributeError:
        return None
    host = host.split(":", 1)[0].strip().lower().rstrip(".")
    domain = (cloud_domain or "").lower().rstrip(".")
    if not host or not domain or not host.endswith("." + domain):
        return None
    prefix = host[: -(len(domain) + 1)]
    # Sólo soportamos un label de organización, no subdominios anidados.
    if not prefix or "." in prefix:
        return None
    return prefix


def validate_endpoint_name(name: str) -> str:
    name = (name or "").strip().lower()
    if not _NAME_RE.match(name):
        raise ValueError(
            "name inválido: usar minúsculas, números y guiones (2-42), "
            "empezando/terminando con alfanumérico"
        )
    return name


def default_endpoint_name(image_id: str, suffix: str) -> str:
    base = slug_endpoint_name(image_id)[:33].strip("-") or "endpoint"
    return f"{base}-{suffix}"