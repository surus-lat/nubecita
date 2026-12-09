"""Cliente HTTP stdlib para appliances `gpu-mux` (`/admin/*` + `/v1/*` routing).

Compatible byte-a-byte con el stack TCP/HTTP Ring-0 de `BOOTX64_GPUMUX.EFI`
(`00-engine/baremetal/net/http_admin.inc`) y con `schemas/appliance-admin-openapi.yaml`:
  - Autenticación constant-time `Authorization: Bearer <token>` en `/admin/*`.
  - Validación de `Host: <guest_ip>:<port>` cuando se enruta por hostfwd/proxy.
  - Paths exactos Ring-0: `/admin/slots/<0..7>/weights` (22 chars) y
    `/admin/endpoints/<0..7>` (18 chars sin query string salvo `force=True`).
  - Cuotas `vram_quota_bytes` múltiplos exactos de 2 MiB (`2097152` bytes).
"""
from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Optional

import sys as _sys
from pathlib import Path as _Path

_GPU_MUX_SRC = _Path(__file__).resolve().parent.parent / "gpu-mux" / "src"
if str(_GPU_MUX_SRC) not in _sys.path:
    if not (_GPU_MUX_SRC / "gpu_mux").is_dir():
        raise ImportError(
            "submódulo gpu-mux no inicializado: ejecutá `git submodule update --init` en la raíz de nubecita"
        )
    _sys.path.insert(0, str(_GPU_MUX_SRC))

from gpu_mux.contracts import PAGE_SIZE_BYTES


class MuxAdminError(RuntimeError):
    """Error HTTP devuelto por el plano de control `/admin/*` de `gpu-mux`."""

    def __init__(self, status_code: int, message: str, body: str = ""):
        self.status_code = status_code
        self.body = body
        super().__init__(f"gpu-mux HTTP {status_code}: {message}")


@dataclass(frozen=True)
class MuxSlotStatus:
    """Estado de un slot reportado por `/admin/status`, `POST /admin/endpoints` o `PUT weights`."""

    slot_id: int
    state: str
    endpoint_id: str
    model: str
    family: str = ""
    vram_quota_bytes: int = 0
    vram_used_bytes: int = 0
    ctx_pos: int = 0
    ctx_max: int = 8192
    active_requests: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MuxSlotStatus":
        return cls(
            slot_id=int(data.get("slot_id", 0)),
            state=str(data.get("state", "FREE")),
            endpoint_id=str(data.get("endpoint_id", "")),
            model=str(data.get("model", "")),
            family=str(data.get("family", "")),
            vram_quota_bytes=int(data.get("vram_quota_bytes", 0)),
            vram_used_bytes=int(data.get("vram_used_bytes", 0)),
            ctx_pos=int(data.get("ctx_pos", 0)),
            ctx_max=int(data.get("ctx_max", 0)),
            active_requests=int(data.get("active_requests", 0)),
        )


@dataclass(frozen=True)
class MuxApplianceStatus:
    """Telemetría de páginas GDDR6X de 2 MiB y tabla de slots de un `GpuHostLease`."""

    lease_id: str
    engine_id: str
    gpu_model: str
    page_size_bytes: int
    total_pages_2mb: int
    system_pages_2mb: int
    free_pages_2mb: int
    max_slots: int
    slots: tuple[MuxSlotStatus, ...]
    temp_c: int = 0
    pstate: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MuxApplianceStatus":
        raw_slots = data.get("slots") or []
        return cls(
            lease_id=str(data.get("lease_id", "")),
            engine_id=str(data.get("engine_id", "gpumux-uefi")),
            gpu_model=str(data.get("gpu_model", "")),
            page_size_bytes=int(data.get("page_size_bytes", PAGE_SIZE_BYTES)),
            total_pages_2mb=int(data.get("total_pages_2mb", 0)),
            system_pages_2mb=int(data.get("system_pages_2mb", 0)),
            free_pages_2mb=int(data.get("free_pages_2mb", 0)),
            max_slots=int(data.get("max_slots", 8)),
            slots=tuple(MuxSlotStatus.from_dict(s) for s in raw_slots),
            temp_c=int(data.get("temp_c", 0)),
            pstate=str(data.get("pstate", "")),
        )


def build_endpoint_headers(
    endpoint_id: str, extra: Optional[dict[str, str]] = None
) -> dict[str, str]:
    """Construye headers de data-plane `/v1/*` con `X-Endpoint-Id` explícito."""
    headers: dict[str, str] = {}
    if extra:
        headers.update(extra)
    if endpoint_id:
        headers["X-Endpoint-Id"] = endpoint_id
    return headers


class GpuMuxAdminClient:
    """Cliente síncrono stdlib para gestionar slots dentro de un `GpuHostLease`."""

    def __init__(
        self,
        base_url: str,
        bearer_token: str,
        *,
        host_header: str = "",
        timeout_sec: float = 15.0,
        urlopen_fn: Optional[Callable[..., Any]] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.bearer_token = bearer_token.strip()
        self.host_header = host_header.strip()
        self.timeout_sec = timeout_sec
        self._urlopen = urlopen_fn or urllib.request.urlopen

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Optional[bytes] = None,
        headers: Optional[dict[str, str]] = None,
        auth: bool = True,
    ) -> tuple[int, bytes]:
        hdrs: dict[str, str] = {}
        if self.host_header:
            hdrs["Host"] = self.host_header
        if auth:
            if not self.bearer_token:
                raise ValueError("bearer_token requerido para operaciones /admin/*")
            hdrs["Authorization"] = f"Bearer {self.bearer_token}"
        if body is not None:
            hdrs["Content-Length"] = str(len(body))
        if headers:
            hdrs.update(headers)

        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=body,
            headers=hdrs,
            method=method,
        )
        try:
            with self._urlopen(req, timeout=self.timeout_sec) as resp:
                status = int(getattr(resp, "status", 200))
                raw = resp.read()
                return status, raw
        except urllib.error.HTTPError as exc:
            err_raw = exc.read() if hasattr(exc, "read") else b""
            err_txt = err_raw.decode("utf-8", errors="replace")
            msg = err_txt.strip() or str(exc.reason)
            try:
                parsed = json.loads(err_txt)
                if isinstance(parsed, dict) and parsed.get("error"):
                    err_val = parsed["error"]
                    msg = err_val.get("message", str(err_val)) if isinstance(err_val, dict) else str(err_val)
            except Exception:
                pass
            raise MuxAdminError(int(exc.code), msg, body=err_txt) from exc

    def health(self) -> dict[str, Any]:
        _, raw = self._request("GET", "/health", auth=False)
        return json.loads(raw.decode("utf-8"))

    def get_status(self) -> MuxApplianceStatus:
        _, raw = self._request("GET", "/admin/status", auth=True)
        return MuxApplianceStatus.from_dict(json.loads(raw.decode("utf-8")))

    def create_endpoint(
        self,
        *,
        endpoint_id: str,
        model: str,
        family: str,
        vram_quota_bytes: int,
        ctx_max: int = 8192,
        slot_id: Optional[int] = None,
        artifact_format: str = "asmbin",
        expected_sha256: str = "",
    ) -> MuxSlotStatus:
        if vram_quota_bytes <= 0 or vram_quota_bytes % PAGE_SIZE_BYTES != 0:
            raise ValueError(
                f"vram_quota_bytes ({vram_quota_bytes}) debe ser múltiplo positivo de 2 MiB ({PAGE_SIZE_BYTES})"
            )
        payload_dict: dict[str, Any] = {
            "endpoint_id": endpoint_id,
            "model": model,
            "family": family,
            "vram_quota_bytes": vram_quota_bytes,
            "ctx_max": ctx_max,
        }
        if slot_id is not None:
            if not (0 <= slot_id <= 7):
                raise ValueError(f"slot_id fuera de rango Ring-0 (0..7): {slot_id}")
            payload_dict["slot_id"] = slot_id
        if artifact_format and artifact_format != "asmbin":
            payload_dict["artifact_format"] = artifact_format
        if expected_sha256:
            payload_dict["expected_sha256"] = expected_sha256.lower()

        raw_body = json.dumps(payload_dict, separators=(",", ":")).encode("utf-8")
        _, raw = self._request(
            "POST",
            "/admin/endpoints",
            body=raw_body,
            headers={"Content-Type": "application/json"},
            auth=True,
        )
        return MuxSlotStatus.from_dict(json.loads(raw.decode("utf-8")))

    def upload_weights(
        self,
        slot_id: int,
        payload: bytes,
        *,
        expected_sha256: str = "",
        compute_sha256_if_missing: bool = True,
    ) -> MuxSlotStatus:
        if not (0 <= slot_id <= 7):
            raise ValueError(f"slot_id fuera de rango Ring-0 (0..7): {slot_id}")
        sha = expected_sha256.strip().lower()
        if not sha and compute_sha256_if_missing:
            sha = hashlib.sha256(payload).hexdigest()
        hdrs = {"Content-Type": "application/octet-stream"}
        if sha:
            hdrs["X-Expected-Sha256"] = sha
        _, raw = self._request(
            "PUT",
            f"/admin/slots/{slot_id}/weights",
            body=payload,
            headers=hdrs,
            auth=True,
        )
        return MuxSlotStatus.from_dict(json.loads(raw.decode("utf-8")))

    def delete_endpoint(self, slot_id: int, *, force: bool = False) -> dict[str, Any]:
        if not (0 <= slot_id <= 7):
            raise ValueError(f"slot_id fuera de rango Ring-0 (0..7): {slot_id}")
        # Ring-0 http_path_slot_endpoint verifica longitud exacta 18 ("/admin/endpoints/N")
        path = f"/admin/endpoints/{slot_id}" + ("?force=true" if force else "")
        _, raw = self._request("DELETE", path, auth=True)
        return json.loads(raw.decode("utf-8")) if raw else {"ok": True, "slot_id": slot_id}
