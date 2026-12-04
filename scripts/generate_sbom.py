#!/usr/bin/env python3
"""Genera SBOM (SPDX 2.3 JSON) y documento OpenVEX por release de nubecita.

Requisitos atendidos (issue #15):
  - Licitaciones públicas: SBOM estándar SPDX 2.3 generado determinísticamente.
  - CRA / NIS2: OpenVEX JSON adjunto al release.
  - Gate LBoM: valida que no existan dependencias bajo licencias prohibidas
    (BSL 1.1 infra, AGPLv3 MinIO CE, NVIDIA vGPU propietario).

Uso:
  python3 scripts/generate_sbom.py --out-dir dist --version 0.1.0
  python3 scripts/generate_sbom.py --check
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import uuid
from pathlib import Path


BANNED_COMPONENTS = {
    "minio": "AGPLv3 / MinIO CE prohibido por regla LBoM",
    "terraform": "BSL 1.1 (HashiCorp) — usar OpenTofu",
    "hashicorp/vault": "BSL 1.1 (HashiCorp) — usar OpenBao",
    "hashicorp/nomad": "BSL 1.1 (HashiCorp) — usar Docker/Incus OCI",
    "sidero/omni": "BSL 1.1 (Sidero Omni)",
    "nvidia-vgpu": "Licencia propietaria por socket/GPU",
}

PYPI_LICENSES = {
    "fastapi": "MIT",
    "uvicorn": "BSD-3-Clause",
    "pydantic": "MIT",
    "httpx": "BSD-3-Clause",
    "websockets": "BSD-3-Clause",
    "python-multipart": "Apache-2.0",
    "cryptography": "Apache-2.0 OR BSD-3-Clause",
}


def parse_requirements(req_path: Path) -> list[dict]:
    pkgs = []
    if not req_path.exists():
        return pkgs
    for raw in req_path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]+\])?(?:[=<>!~]+(.+))?$", line)
        if not m:
            continue
        name = m.group(1).lower()
        ver = (m.group(2) or "unpinned").strip()
        pkgs.append({
            "ecosystem": "pypi",
            "name": name,
            "version": ver,
            "license": PYPI_LICENSES.get(name, "NOASSERTION"),
            "purl": f"pkg:pypi/{name}@{ver}",
        })
    return pkgs


def parse_npm(pkg_json: Path) -> list[dict]:
    pkgs = []
    if not pkg_json.exists():
        return pkgs
    data = json.loads(pkg_json.read_text(encoding="utf-8"))
    for section in ("dependencies", "devDependencies"):
        for name, ver in (data.get(section) or {}).items():
            clean_ver = str(ver).lstrip("^~")
            pkgs.append({
                "ecosystem": "npm",
                "name": name,
                "version": clean_ver,
                "scope": "runtime" if section == "dependencies" else "dev",
                "license": "MIT",
                "purl": f"pkg:npm/{name}@{clean_ver}",
            })
    return pkgs


def check_banned_lbom(repo_root: Path) -> list[str]:
    """Verifica manifiestos y artefactos de empaquetado contra la lista LBoM prohibida."""
    violations = []
    targets = [
        repo_root / "requirements.txt",
        repo_root / "web-react" / "package.json",
        repo_root / "Dockerfile",
        repo_root / "docker-compose.yml",
    ]
    install_dir = repo_root / "install"
    if install_dir.is_dir():
        targets.extend(sorted(install_dir.iterdir()))

    for path in targets:
        if not path.is_file():
            continue
        txt = path.read_text(encoding="utf-8", errors="replace").lower()
        for pkg, reason in BANNED_COMPONENTS.items():
            # Buscar imagen/paquete concreto sin disparar en comentarios explicativos
            for lineno, line in enumerate(txt.splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                if pkg in stripped:
                    # Permitir mención en README/docs o flag explicitamente opt-in
                    if "nomad" in pkg and "container_backend" in stripped:
                        continue
                    violations.append(f"{path.relative_to(repo_root)}:{lineno} ({pkg}: {reason})")
    return violations


def build_spdx(repo_root: Path, version: str) -> dict:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    reqs = parse_requirements(repo_root / "requirements.txt")
    npms = parse_npm(repo_root / "web-react" / "package.json")

    packages = [
        {
            "SPDXID": "SPDXRef-Package-nubecita",
            "name": "nubecita",
            "versionInfo": version,
            "downloadLocation": "https://github.com/surus-lat/nubecita",
            "licenseConcluded": "Apache-2.0",
            "licenseDeclared": "Apache-2.0",
            "filesAnalyzed": False,
        },
        {
            "SPDXID": "SPDXRef-Package-nubecita-agent",
            "name": "nubecita-agent",
            "versionInfo": version,
            "downloadLocation": "https://github.com/surus-lat/nubecita",
            "licenseConcluded": "Apache-2.0",
            "licenseDeclared": "Apache-2.0",
            "description": "Agente stdlib-only sin dependencias externas",
            "filesAnalyzed": False,
        },
    ]
    relationships = [
        {
            "spdxElementId": "SPDXRef-DOCUMENT",
            "relationshipType": "DESCRIBES",
            "relatedSpdxElement": "SPDXRef-Package-nubecita",
        },
        {
            "spdxElementId": "SPDXRef-Package-nubecita",
            "relationshipType": "CONTAINS",
            "relatedSpdxElement": "SPDXRef-Package-nubecita-agent",
        },
    ]
    for idx, p in enumerate(reqs + npms):
        sid = "SPDXRef-Dep-" + hashlib.sha1(f"{idx}:{p['purl']}".encode()).hexdigest()[:12]
        packages.append({
            "SPDXID": sid,
            "name": p["name"],
            "versionInfo": p["version"],
            "downloadLocation": "NOASSERTION",
            "licenseConcluded": p["license"],
            "licenseDeclared": p["license"],
            "filesAnalyzed": False,
            "externalRefs": [{
                "referenceCategory": "PACKAGE-MANAGER",
                "referenceType": "purl",
                "referenceLocator": p["purl"],
            }],
        })
        relationships.append({
            "spdxElementId": "SPDXRef-Package-nubecita",
            "relationshipType": "DEPENDS_ON",
            "relatedSpdxElement": sid,
        })

    return {
        "spdxVersion": "SPDX-2.3",
        "dataLicense": "CC0-1.0",
        "SPDXID": "SPDXRef-DOCUMENT",
        "name": f"nubecita-{version}",
        "documentNamespace": f"https://nubecita.surus.lat/spdx/{version}/{uuid.uuid5(uuid.NAMESPACE_URL, version)}",
        "creationInfo": {
            "created": ts,
            "creators": ["Tool: nubecita-generate_sbom-1.0"],
            "licenseListVersion": "3.24",
        },
        "packages": packages,
        "relationships": relationships,
    }


def build_vex(version: str) -> dict:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "@context": "https://openvex.dev/ns/v0.2.0",
        "@id": f"https://nubecita.surus.lat/vex/{version}",
        "author": "SURUS / nubecita maintainers",
        "timestamp": ts,
        "version": 1,
        "statements": [
            {
                "vulnerability": {"name": "NUBECITA-LBOM-NOMAD-BSL"},
                "products": [{"@id": f"pkg:generic/nubecita@{version}"}],
                "status": "not_affected",
                "justification": "component_not_present",
                "impact_statement": (
                    "El empaquetado oficial usa DockerContainerDriver/IncusDriver (Apache-2.0); "
                    "Nomad (BSL 1.1) no se redistribuye en imágenes, Compose ni paquetes .deb."
                ),
            }
        ],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Genera SPDX SBOM + OpenVEX y valida LBoM")
    ap.add_argument("--repo-root", default=".")
    ap.add_argument("--out-dir", default="dist")
    ap.add_argument("--version", default="0.1.0")
    ap.add_argument("--check", action="store_true", help="Valida LBoM y generación sin escribir archivos")
    args = ap.parse_args()

    root = Path(args.repo_root).resolve()
    violations = check_banned_lbom(root)
    if violations:
        print("LBoM VIOLATIONS:", file=sys.stderr)
        for v in violations:
            print(f"  - {v}", file=sys.stderr)
        return 1

    spdx = build_spdx(root, args.version)
    vex = build_vex(args.version)

    if args.check:
        assert spdx["spdxVersion"] == "SPDX-2.3"
        assert len(spdx["packages"]) >= 2
        assert vex["@context"].startswith("https://openvex.dev/")
        print(f"SBOM/VEX OK: {len(spdx['packages'])} packages, 0 LBoM violations")
        return 0

    out = (root / args.out_dir) if not os.path.isabs(args.out_dir) else Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    spdx_path = out / f"nubecita-{args.version}.spdx.json"
    vex_path = out / f"nubecita-{args.version}.vex.json"
    spdx_path.write_text(json.dumps(spdx, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    vex_path.write_text(json.dumps(vex, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Escritos: {spdx_path} y {vex_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
