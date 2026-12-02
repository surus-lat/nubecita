#!/usr/bin/env python3
"""Tests del scheduler (modulo puro, sin DB ni red).

Uso: cd <repo> && python3 test_scheduler.py
"""
import sys

from scheduler import Candidate, NoNodeAvailable, Request, schedule

FAILS = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)


def node(id_, cpu=None, ram=None, disk=None, gpus=0, status="online", kind="pve"):
    return {"id": id_, "kind": kind, "status": status, "capacity_cpu": cpu,
            "capacity_ram_mb": ram, "capacity_disk_gb": disk, "gpus": gpus}


def cand(n, assigned=None, implemented=True, free_gpus=None, **labels):
    return Candidate(node=n, assigned=assigned or {"cpu": 0, "ram_mb": 0, "disk_gb": 0},
                     implemented=implemented, free_gpus=free_gpus, labels=labels)


R = Request(cpu=2, ram_mb=2048, disk_gb=10)
RG = Request(cpu=2, ram_mb=2048, disk_gb=10, gpu=True)

# 1. compat: un solo nodo legacy sin capacidad declarada -> se elige
d = schedule([cand(node("pve-1"))], R)
check("legacy pve-1 sin capacidad declarada se elige", d.node["id"] == "pve-1")

# 2. kind no implementado (harvester IMPLEMENTED=False) nunca se elige
d = schedule([cand(node("hv-1", 64, 262144, 2000), implemented=False), cand(node("pve-1"))], R)
check("provider no implementado se descarta", d.node["id"] == "pve-1")

# 3. drain / offline se descartan
d = schedule([cand(node("a", status="drain")), cand(node("b", status="offline")), cand(node("c"))], R)
check("drain y offline se descartan", d.node["id"] == "c")

# 4. sin nodos operativos -> 503
try:
    schedule([cand(node("a", status="offline"))], R); check("503 sin nodos", False)
except NoNodeAvailable as e:
    check("503 sin nodos operativos", e.status_code == 503)

# 5. capacidad: mismo mensaje que el _capacity_check historico con un nodo
try:
    schedule([cand(node("pve-1", cpu=4), assigned={"cpu": 3, "ram_mb": 0, "disk_gb": 0})], R)
    check("409 sin capacidad", False)
except NoNodeAvailable as e:
    check("409 sin capacidad, mensaje compatible",
          e.status_code == 409 and e.detail == "sin capacidad CPU en el nodo pve-1")

# 6. balanceo: elige el menos ocupado
a = cand(node("a", 16, 65536, 500), assigned={"cpu": 12, "ram_mb": 8000, "disk_gb": 10})
b = cand(node("b", 16, 65536, 500), assigned={"cpu": 2, "ram_mb": 8000, "disk_gb": 10})
check("balanceo: elige el menos ocupado", schedule([a, b], R).node["id"] == "b")

# 7. lleno uno -> va al otro aunque sea "peor"
a = cand(node("a", 4, 65536, 500), assigned={"cpu": 4, "ram_mb": 0, "disk_gb": 0})
b = cand(node("b", 64, 65536, 500), assigned={"cpu": 60, "ram_mb": 60000, "disk_gb": 0})
check("si uno esta lleno va al que tiene lugar", schedule([a, b], R).node["id"] == "b")

# 8. GPU: nodo sin GPU libre se descarta
g0 = cand(node("g0", gpus=2), free_gpus=0)
g1 = cand(node("g1", gpus=2), free_gpus=1)
check("GPU: descarta nodo sin GPU libre", schedule([g0, g1], RG).node["id"] == "g1")

# 9. pedido sin GPU prefiere nodo sin GPU (no gastar GPUs en CPU-only)
cpu_only = cand(node("cpu", 16, 65536, 500), assigned={"cpu": 10, "ram_mb": 0, "disk_gb": 0})
gpu_box = cand(node("gpu", 16, 65536, 500, gpus=4))
check("CPU-only prefiere nodo sin GPU", schedule([gpu_box, cpu_only], R).node["id"] == "cpu")

# 10. nodo compartido: solo interrumpibles
sh = cand(node("aula-1", 8, 16384, 200), **{"class": "shared"})
try:
    schedule([sh], R); check("compartido rechaza no-interrumpible", False)
except NoNodeAvailable as e:
    check("compartido rechaza no-interrumpible", e.status_code == 409)
check("compartido acepta interrumpible",
      schedule([sh], Request(2, 2048, 10, interruptible=True)).node["id"] == "aula-1")

# 11. dedicado antes que compartido aunque el compartido este mas libre
ded = cand(node("ded", 16, 65536, 500), assigned={"cpu": 14, "ram_mb": 0, "disk_gb": 0})
sh2 = cand(node("aula-2", 16, 65536, 500), **{"class": "shared"})
check("interrumpible prefiere dedicado con lugar",
      schedule([sh2, ded], Request(2, 2048, 10, interruptible=True)).node["id"] == "ded")

# 12. local antes que federado; federado si local lleno (solo interrumpible va a federado - W7)
R_INT = Request(cpu=2, ram_mb=2048, disk_gb=10, interruptible=True)
loc = cand(node("loc", 16, 65536, 500), assigned={"cpu": 12, "ram_mb": 0, "disk_gb": 0})
fed = cand(node("par-unrn", 128, 524288, 5000), origin="federated")
check("local antes que federado", schedule([fed, loc], R_INT).node["id"] == "loc")
loc_full = cand(node("loc", 4, 65536, 500), assigned={"cpu": 4, "ram_mb": 0, "disk_gb": 0})
check("federado si el local esta lleno (interruptible)", schedule([fed, loc_full], R_INT).node["id"] == "par-unrn")

# W7: no-interrumpible NUNCA va a federado
try:
    schedule([fed], R); check("no-interrumpible rechazado por federado", False)
except NoNodeAvailable as e:
    check("no-interrumpible rechazado por federado", e.status_code == 409 and "federado" in e.detail)

# 13. desempate estable por id
x = cand(node("x", 16, 65536, 500)); y = cand(node("y", 16, 65536, 500))
check("desempate estable por id", schedule([y, x], R).node["id"] == "x")

print(f"\n{len(FAILS)} fallas")
sys.exit(1 if FAILS else 0)
