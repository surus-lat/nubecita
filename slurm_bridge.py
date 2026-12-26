#!/usr/bin/env python3
"""slurm_bridge.py — cliente del nubecita-slurm-shim + fake para tests.

La API REST de nubecita NO expone la CLI de Slurm: habla JSON contra el shim
que vive en la VM controladora del clúster (deploy/hpc/slurm_shim.py).  Este
módulo aisla el transporte (httpx) para que hpc_backend sea testeable sin VMs
reales (MemorySlurmBridge).
"""
from __future__ import annotations

import threading
import time
from typing import Any, Optional

import httpx

SHIM_PORT = 7625
SHIM_TIMEOUT = 20.0


class SlurmBridgeError(RuntimeError):
    """Error del shim. status_code sugiere cómo traduce hpc_backend el fallo."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class HttpSlurmBridge:
    """Implementación real: HTTP contra el shim de la VM controladora."""

    def __init__(self, host: str, token: str, port: int = SHIM_PORT,
                 timeout: float = SHIM_TIMEOUT):
        self.base = f"http://{host}:{port}"
        self.token = token
        self.timeout = timeout

    def _call(self, method: str, path: str, body: Optional[dict] = None,
              params: Optional[dict] = None) -> dict:
        url = self.base + path
        headers = {"X-Nubecita-Token": self.token}
        try:
            r = httpx.request(method, url, json=body, params=params,
                              headers=headers, timeout=self.timeout)
        except httpx.HTTPError as e:
            raise SlurmBridgeError(502, f"shim unreachable ({url}): {e}")
        if r.status_code >= 400:
            try:
                detail = str(r.json().get("error") or r.text)[:300]
            except Exception:
                detail = r.text[:300]
            raise SlurmBridgeError(r.status_code, detail)
        try:
            return r.json()
        except ValueError:
            raise SlurmBridgeError(502, "respuesta no-JSON del shim")

    def health(self) -> dict:
        return self._call("GET", "/health")

    def apply_config(self, slurm_conf: str, munge_key: str = "",
                     controller_ip: str = "", gres_conf: str = "") -> dict:
        return self._call("POST", "/config/apply",
                          {"slurm_conf": slurm_conf, "munge_key": munge_key,
                           "controller_ip": controller_ip,
                           "gres_conf": gres_conf})

    def submit(self, spec: dict) -> dict:
        return self._call("POST", "/jobs/submit", spec)

    def job_state(self, slurm_job_id: int, *, job_name: str = "",
                  tmux_session: str = "") -> dict:
        return self._call("GET", f"/jobs/{int(slurm_job_id)}",
                          params={"job_name": job_name,
                                  "tmux_session": tmux_session})

    def cancel(self, slurm_job_id: int, *, tmux_session: str = "") -> dict:
        return self._call("POST", f"/jobs/{int(slurm_job_id)}/cancel",
                          {"tmux_session": tmux_session})

    def logs(self, slurm_job_id: int, tail: int = 200, *,
             tmux_session: str = "") -> dict:
        return self._call("GET", f"/jobs/{int(slurm_job_id)}/logs",
                          params={"tail": tail,
                                  "tmux_session": tmux_session})

    def nodes(self) -> list[dict]:
        return self._call("GET", "/nodes").get("nodes", [])


class MemorySlurmBridge:
    """Fake determinista para tests y desarrollo sin nodos reales.

    simulate(slurm_job_id, state) mueve el job; el resto de hpc_backend no
    distingue entre bridge real y fake.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_id = 1000
        self.jobs: dict[int, dict] = {}
        self.logs_text: dict[int, str] = {}   # no "logs": sombreaba al método logs()
        self.nodes_list: list[dict] = []
        self.configs_applied: list[dict] = []
        self.submits: list[dict] = []
        self.healthy = True

    def health(self) -> dict:
        return {"ok": self.healthy, "role": "controller",
                "slurm_state": "active" if self.healthy else "inactive",
                "munge": "active"}

    def apply_config(self, slurm_conf: str, munge_key: str = "",
                     controller_ip: str = "", gres_conf: str = "") -> dict:
        self.configs_applied.append({"slurm_conf": slurm_conf,
                                     "controller_ip": controller_ip,
                                     "gres_conf": gres_conf})
        return {"ok": True}

    def submit(self, spec: dict) -> dict:
        with self._lock:
            self._next_id += 1
            jid = self._next_id
            self.jobs[jid] = {"state": "PENDING", "exit_code": "",
                              "nodes": "", "reason": ""}
            self.logs_text[jid] = f"[demo] job {spec.get('job_id')} aceptado"
            self.submits.append(dict(spec))
            # El shim real devuelve la sesión tmux que creó para el job
            # (batch e interactivo). El fake debe conservarla igual que el
            # backend espera en _dispatch_jobs.
            return {"slurm_job_id": jid, "state": "queued",
                    "tmux_session": f"nubjob-{spec.get('job_id')}"}

    def job_state(self, slurm_job_id: int, *, job_name: str = "",
                  tmux_session: str = "") -> dict:
        with self._lock:
            j = self.jobs.get(int(slurm_job_id))
            if not j:
                return {"state": "GONE"}
            return dict(j)

    def cancel(self, slurm_job_id: int, *, tmux_session: str = "") -> dict:
        with self._lock:
            j = self.jobs.setdefault(int(slurm_job_id), {})
            j["state"] = "CANCELLED"
            return {"ok": True}

    def logs(self, slurm_job_id: int, tail: int = 200, *,
             tmux_session: str = "") -> dict:
        text = self.logs_text.get(int(slurm_job_id), "")
        return {"text": "\n".join(text.splitlines()[-tail:]), "path": "memory"}

    def nodes(self) -> list[dict]:
        return list(self.nodes_list)

    # ── helpers de test ──
    def simulate(self, slurm_job_id: int, state: str, **extra) -> None:
        with self._lock:
            self.jobs.setdefault(int(slurm_job_id), {}).update(
                {"state": state}, **extra)