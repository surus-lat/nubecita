<p align="center">
  <img src="assets/logo-nubecita.svg" alt="Logo nubecita" width="150" height="150">
</p>

<h1 align="center">nubecita</h1>

<p align="center">
  <img src="assets/logo-unrn.png" alt="Universidad Nacional de Río Negro (UNRN)" height="34">
  &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;
  <strong>×</strong>
  &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;
  <img src="assets/logo-surus.png" alt="Logo SURUS" height="34">
</p>

<p align="center">
  <strong>Capacidad propia de IA para instituciones</strong><br>
  Un proyecto colaborativo de la <a href="https://www.unrn.edu.ar/">Universidad Nacional de Río Negro (UNRN)</a>
  y <a href="https://surus.lat/">SURUS</a>.
</p>

**nubecita** ([nubecita.lat](https://nubecita.lat)) es la plataforma con la que una institución
convierte el cómputo que ya tiene en capacidad de IA gobernada: máquinas virtuales con GPU,
contenedores de inferencia, endpoints privados y una API REST documentada, operados desde una
consola web con cuotas, permisos y créditos por persona — sin depender de un proveedor comercial.
La landing pública se sirve en `/` y la consola en `/consola`, desde la misma app.

El primer caso es la **inferencia local soberana**: GPUs para tareas de IA (inferencia con
llama.cpp, embeddings, entrenamiento liviano) sin depender de la nube de pago, y un entorno
reproducible y económico para estudiantes e investigadores. La capacidad propia empieza con un
caso concreto.

## El relato y la pieza técnica

La landing cuenta la historia institucional — Autonomía, Territorialidad y Gobernanza digital,
con la institución como protagonista. Este repo es la pieza que la hace posible, y el recorrido
de la landing mapea directo sobre el producto:

- **Habilitar**: sumás una máquina con el agente de nubecita y un token de un solo uso
  (`agent/nubecita_agent.py enroll --server <url> --token <token>`). El agente se comunica solo
  hacia afuera (pull + túnel saliente) y no expone ningún puerto; detalle en
  `docs/agente-otros-os.md`.
- **Desplegar**: la consola y la API asignan CPU, RAM, disco y GPU según la necesidad y la
  capacidad disponible: VMs QEMU con GPU, contenedores LXC, endpoints de IA OpenAI-compatible,
  acceso técnico por SSH, rsync y git, tokens por persona.
- **Gobernar**: responsables, permisos, prioridades y límites de uso; cuotas y créditos por
  persona con saldo, consumo y horas restantes visibles; ticketera de soporte y panel de
  administración.

## Qué hace

- **Self-service total**: creás tu VM desde un wizard en la web; queda lista en segundos y
  aparece en tu lista con su estado (`provisioning` → `running`).
- **VMs con GPU**: passthrough PCI real de GPUs NVIDIA sobre VMs QEMU con driver preinstalado
  (template con dkms). El backend mantiene un inventario de GPUs, excluye las que están caídas
  y reserva el modelo pedido al crear.
- **Contenedores LXC** para cargas sin GPU, muy baratos en créditos.
- **SSH seguro sin exponer puertos**: un único gateway SSH detrás de un túnel de Cloudflare;
  el dispatch por `host_id` salta con clave hasta tu VM. Sobre el mismo túnel andan
  `rsync`, `scp -O` y `git`.
- **Billing por créditos**: cada recurso (vCPU, RAM, disco, GPU) tiene una tasa por hora y solo
  se factura mientras tu VM está `running`. Saldo, costo por hora y horas restantes visibles en
  la UI y en `GET /me/credits`.
- **Servicios Nomad**: además de VMs, podés desplegar jobs docker (APIs, sitios web).
- **AI endpoints autocontenidos**: elegís una imagen del catálogo y obtenés una
  API OpenAI-compatible; nubecita resuelve motor, GPU, nodo y ciclo de vida.
  Ver `docs/ai-endpoints.md`; para construir y publicar tus propias imágenes
  del catálogo, `docs/ai-image-authoring.md`.
- **Tokens de API por usuario**: varios tokens con etiqueta, revocables uno por uno.
- **Ticketera de soporte** integrada (cliente ↔ admin) y documentación de la API dentro de la
  propia app, más Swagger en `/docs`.
- **Panel de administración**: usuarios y cuotas, estado del cluster en vivo, detección de
  *drift* entre el ledger y la realidad del hypervisor, y borrado con **garantía de destrucción
  real** (nunca se marca `deleted` si el recurso sigue vivo).

## Arquitectura

```
navegador ──HTTPS── Cloudflare Tunnel ──┐
                                        ├──► cloudapi (FastAPI + SQLite)
cliente ──SSH──── Cloudflare Tunnel ──► │       ├──► API REST de Proxmox VE (LXC/QEMU, PCI mappings)
        gateway sshd ── clave ──► tu VM ┘       ├──► Nomad (jobs docker)
                                                └──► Cloudflare API (DNS + reglas de ingress)

worker cloud-inject (en el host) ◄── HTTP local ──┘
   inyección de claves SSH y límites de tmpfs
```

- **Backend**: un solo módulo FastAPI (`app.py`) con SQLite como estado (usuarios, créditos,
  ledger de recursos, tickets). Las migraciones de esquema son idempotentes y corren al arrancar.
- **Frontend**: SPA vanilla-JS sin framework y sin build step (`web/`), con componentes
  Web Components ligeros y una isla React opcional (el wizard de creación) en `web-react/`.
- **Aprovisionamiento asíncrono**: la API responde en ~2 s y una tarea de fondo crea la VM,
  inyecta claves, configura el túnel y cierra el estado. Cualquier fallo hace rollback completo
  (stop + delete + liberación de la GPU).
- **Seguridad**: tokens almacenados como hash, secretos solo por variables de entorno del unit
  systemd, aislamiento por usuario en todos los endpoints y validación de cuota/saldo antes de
  provisionar.

## Qué hay en este repo

```
app.py                    backend FastAPI (API, billing, aprovisionamiento, Cloudflare)
web/index.html            SPA de la consola (vistas cliente y admin), servida en /consola
website/public/           landing pública, servida en / (ver website/README.md)
web/app-admin.js          bundle admin (carga diferida)
web-react/                isla React del wizard (build con Vite)
agent/nubecita_agent.py   agente para sumar máquinas a la nube (preflight, enroll, run)
cli/nubecita.py           CLI de la plataforma
worker/inject_worker.py   worker HTTP en el host (claves SSH, límites de tmpfs)
gateway/                  scripts del gateway SSH (dispatch + salto a la VM)
ci/check.py               gate de CI (py_compile + node --check + bash -n)
tests/                     suite de tests (sitio, ticketera, agentes, AI endpoints, ratchets)
assets/                   logos institucionales (UNRN, SURUS) y símbolo de la marca
```

No se versionan (ver `.gitignore`): la base de datos de runtime, `venv/`, `__pycache__/`,
secretos y backups del servidor.

## Configuración

El backend se configura por completo con variables de entorno (todas tienen un default razonable
salvo los tokens):

| Variable | Qué hace |
|---|---|
| `CLOUDAPI_DB` | ruta de la base SQLite |
| `PVE_TOKEN_VAL` | token de la API de Proxmox VE (`PVE_USER` / `PVE_TOKEN_NAME` en el código) |
| `ADMIN_TOKEN` | token del panel de administración |
| `INJECT_HOST`, `INJECT_TOKEN` | worker del host PVE (inyección SSH / tmpfs / snippets cloud-init / salud de GPUs); los consume `drivers/proxmox.py` |
| `NOMAD_HOST`, `NOMAD_TOKEN` | cluster Nomad (opcional) |
| `CLOUD_DOMAIN` / `SSH_DOMAIN` | dominios públicos de la app y del gateway SSH — **`CLOUD_DOMAIN` es obligatoria** (sin default: el server falla al arrancar si falta; docker-compose.yml y los instaladores ya la setean) |
| `GPU_TEMPLATE_VID`, `GPU_DISK_STORAGE` | template QEMU con driver NVIDIA y storage de discos GPU |
| `CREDIT_BILL_INTERVAL` | cada cuántos segundos se factura (default 60) |
| `SERVICE_KEY_PUB_FILE` | clave pública del servicio para la inyección SSH |

## Uso rápido (API)

```bash
# login -> token
TOK=$(curl -s https://nubecita.lat/api/login \
      -H 'Content-Type: application/json' \
      -d '{"username":"USUARIO","password":"***"}' | jq -r .token)

# crear una VM (responde al instante con status=provisioning)
curl -s https://nubecita.lat/vm -H "Authorization: Bearer $TOK" \
     -H 'Content-Type: application/json' \
     -d '{"name":"mi-vm","cpu":2,"ram_mb":2048,"disk_gb":8}'

# créditos y documentación interactiva
curl -s https://nubecita.lat/me/credits -H "Authorization: Bearer $TOK"
# Swagger / OpenAPI:  https://nubecita.lat/docs  ·  /openapi.json
```

> Necesitás enviar un `User-Agent` de navegador (por ejemplo `curl -A 'Mozilla/5.0'`): el borde
> de Cloudflare rechaza los clientes sin él.

SSH hacia tu VM (requiere [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/)):

```sshconfig
# ~/.ssh/config
Host ssh.nubecita.lat
    HostName ssh.nubecita.lat
    User <host_id que muestra la UI>
    IdentityFile ~/.ssh/id_ed25519
    ProxyCommand cloudflared access ssh --hostname %h
```

Después: `ssh <host_id>@ssh.nubecita.lat` (también funciona `rsync -e ssh` y `git clone`). El `host_id` nuevo formato es `{org}-{6}` (ej. `acme-x7k2m9`); los host_id legacy de 6 chars siguen funcionando sin cambios. Durante la migración, `ssh.surus.lat` también resuelve (regla legacy conservada en el tunnel).

## Contribuir

El flujo es **repo primero**: nunca se edita el servidor de producción a mano.

1. Sacá una rama, cambiá, commiteá y `git push`; el merge a `main` dispara el CI/CD.
2. `app-deploy.yml` — job `gate`: corre `ci/check.py` (`py_compile` de todos los `.py`,
   `node --check` del JS inline y de los bundles, `bash -n` de los scripts del gateway) y
   `tests/test_tickets.py`. Un commit roto deja el workflow en rojo **antes** de desplegar.
3. `app-deploy.yml` — job `deploy`: corre en el runner self-hosted del org y despliega al
   servidor de producción con `deploy/app-deploy.sh`: backup del árbol vivo y de las SQLite →
   checkout del commit → restart → health check → **rollback automático** si la app no levanta.
4. La landing (`website/public/**`) se publica aparte: `website-deploy.yml` → Cloudflare Pages.

Antes de pushear, corré el gate local:

```bash
python3 ci/check.py
python3 tests/test_tickets.py  # tests de la ticketera, con DB aislada
```

Los cambios de la documentación de la API dentro de la app viven en `renderApi()` de
`web/index.html`.

## Licencia

MIT (ver `LICENSE`). © 2026 Universidad Nacional de Río Negro & SURUS.
Los logos de `assets/` identifican la colaboración del proyecto: usalos solo con ese fin.

---

<details>
<summary>English summary</summary>

nubecita turns an institution's existing compute into governed AI capacity: NVIDIA GPU VMs,
inference containers and private OpenAI-compatible endpoints behind a web console and a
documented REST API, with per-person quotas, an hourly credit system and an SSH gateway behind
a Cloudflare Tunnel. One FastAPI + SQLite backend, a dependency-free vanilla-JS SPA, async
provisioning with full rollback, and a CI/CD pipeline that gates every push and auto-rolls-back
on a failed health check. Contributions welcome: run `python3 ci/check.py` before pushing.
MIT licensed.

</details>