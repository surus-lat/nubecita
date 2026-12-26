# Autoría de imágenes AI para nubecita

Este documento cubre el ciclo de vida completo de una imagen del catálogo de
AI endpoints: cómo construirla, publicarla en el registro, hornearla para
despliegues rápidos y verificarla de punta a punta. El consumo del catálogo
desde la API y la consola está en `ai-endpoints.md`.

> Regla de oro: una imagen de nubecita es **motor + modelo + runtime en un
> solo artefacto autocontenido**. El cliente del catálogo elige una imagen;
> nunca configura motores ni flags.

## 1. El registro de imágenes

El registro NO es un registry de contenedores: es un directorio con
artefactos `docker save` (.tar) y un `manifest.json`.

```text
$AI_REGISTRY/
├── manifest.json
└── artifacts/
    ├── mi-modelo-8b-0.1.tar
    └── mi-modelo-8b-0.1.tar.sha256
```

- La app lee `NUBECITA_AI_IMAGE_REGISTRY` y sirve los artefactos por HTTP con
  token de capacidad (`/ai/artifacts/{token}`).
- El directorio puede montarse **solo lectura** en el contenedor de la app:
  el registro en sí no lo escribe la app.
- El manifest se relee en cada operación: editarlo **no requiere reiniciar**
  la app. Hacé siempre una copia de respaldo (`.bak-<fecha>`) antes de
  escribirlo.
- Convención de nombres: `id` y `name` describen el **modelo**
  (p. ej. `mi-modelo-8b`); el motor y la versión se muestran por separado en
  la consola, no los mezcles en el nombre.

## 2. El contrato del manifest

Cada entrada declara, como mínimo:

```json
{
  "id": "mi-modelo-8b",
  "name": "Mi Modelo 8B",
  "description": "Qué hace este modelo, en lenguaje claro para el usuario final",
  "image": "nubecita/mi-modelo-8b:0.1",
  "engine": "llama.cpp",
  "model": "<id exacto que reporta GET /v1/models del motor>",
  "api": "openai",
  "port": 8080,
  "health_path": "/health",
  "artifact": "artifacts/mi-modelo-8b-0.1.tar",
  "sha256": "<sha256 del tar>",
  "verify": "test -s /models/modelo.basalt && echo OK",
  "resources": { "cpu": 2, "ram_mb": 2048, "disk_gb": 8, "gpu": 0 },
  "autostop_minutes": 15,
  "visibility": "public"
}
```

Reglas no obvias del schema:

| Campo | Regla |
|---|---|
| `visibility` | Obligatoria: `public` o `private`. |
| `model` | Es el id que el motor **reporta** en `/v1/models`, no el nombre del paquete. Verificalo con `curl` antes de fijarlo. |
| `resources.vram_mb` | Solo válido con `gpu: 1`. |
| `resources.disk_gb` | Dimensionalo para el pico `tar + capas extraídas` (≈ 2× el tar) más el sistema operativo. Un tar de 33 GB ⇒ 100 GB de disco. |
| `verify` | Chequeos ejecutables dentro de la imagen (`test -s`, `--version`). El despliegue los corre antes de dar el endpoint por sano. |
| Orden | La entrada se agrega al manifest **después** de guardar el tar en disco: `available` es true recién cuando el archivo existe. |

## 3. Construir la imagen

### 3.1 Principios

1. **Construí desde lo que ya funciona.** Si el motor ya corre en alguna
   parte, copiá su árbol compilado (binarios, librerías, runtime de Python si
   es standalone) en vez de recompilar. Menos superficie de fallo.
2. **Rutas absolutas idénticas.** Un entorno Python empaquetado (venv) solo
   funciona dentro de la imagen si el intérprete vive en la MISMA ruta que
   fuera. Verificá `<ctx>/.venv/bin/python --version` desde el contexto
   ensamblado antes de buildear.
3. **La base la elige el binario.** Chequeá `GLIBC` y las versiones de CUDA
   que exige tu binario antes de fijar la imagen base. Si el driver del nodo
   es más viejo que el runtime CUDA del motor, incluí las libs
   `cuda-compat` en la propia imagen (son userspace, portables entre
   distros) en vez de pedir un driver más nuevo.
4. **El build falla si algo falta.** Agregá chequeos de integridad como RUN:
   el binario responde `--version`, `ldd` no tiene libs faltantes, el
   archivo de modelo existe y no está vacío. Una imagen que no bootea no
   debe llegar al registro.
5. **Tag nuevo en cada iteración.** El bootstrap del guest salta la
   descarga si la imagen ya existe en la VM: reutilizar tags genera
   endpoints fantasma que nunca bajan el artefacto.
6. **`.dockerignore` antes del primer build.** Sin él, el contexto de build
   arrastra archivos del árbol fuente y se infla indefinidamente.

### 3.2 Reuso de capas entre variantes

Para variantes grandes de una imagen ya publicada (mismo motor/base, distinto
modelo):

- Mantené el **orden de instrucciones** (`FROM`/`COPY`/`RUN`) idéntico al de
  la imagen anterior: las capas base golpean caché.
- Poné las capas caras e idénticas primero (runtime, libs CUDA, dependencias).
  Todo lo posterior a la primera capa que cambia se reconstruye aunque su
  contenido no cambie.
- Contenido idéntico con la misma cadena de padres = mismo digest: el daemon
  almacena la capa una sola vez. Una **imagen base compartida** con capas
  finas de modelo encima es el patrón recomendado cuando el catálogo crece.
- Para armar contextos de build sin duplicar disco, cloná los directorios
  compartidos con hardlinks (`cp -al`) dentro del mismo filesystem.

### 3.3 Modelos que requieren conversión

Si el formato del motor no es el del checkpoint fuente (p. ej. GGUF →
paquete propio), convertí con la herramienta del motor y **verificá la
conversión contra las fuentes** (hash por sección y tensores, no solo "terminó
bien"). Si la conversión rechaza un tipo de cuantización, antes de cambiar de
modelo comprobá si el motor ya sabe consumir ese tipo (la tabla de tipos del
lector puede estar más actualizada que el convertidor). Tené siempre un
fallback: un paquete oficial ya convertido.

## 4. Publicar

```bash
docker save -o "$AI_REGISTRY/artifacts/mi-modelo-8b-0.1.tar" \
  nubecita/mi-modelo-8b:0.1
sha256sum "$AI_REGISTRY/artifacts/mi-modelo-8b-0.1.tar" \
  > "$AI_REGISTRY/artifacts/mi-modelo-8b-0.1.tar.sha256"
chmod 644 "$AI_REGISTRY"/artifacts/mi-modelo-8b-0.1.tar*
```

- El `chmod 644` **en la misma línea que crea el archivo** no es cosmético:
  si el artefacto queda con permisos de solo-root del host, el contenedor de
  la app lo sirve con cabeceras 200 y revienta a mitad del stream; el guest
  reintenta la descarga en silencio hasta el timeout, sin error visible.
- Agregá la entrada al manifest con el sha256 real (con respaldo previo).
- No hace falta reiniciar la app para que el catálogo refleje el cambio; sí
  hace falta si agregaste variables de entorno nuevas al registro.

## 5. Hornear imágenes grandes (bake)

El despliegue en frío (instalar Docker + descargar el artefacto + `docker
load` dentro de la ventana de provisioning) es frágil para imágenes grandes:
con ~15-20 GB la VM puede agotar el disco o el tiempo antes de cargar la
imagen.

Para imágenes mayores a ese umbral, usá el bake:

```bash
curl -X POST "$NUBECITA/api/ai/images/mi-modelo-8b/bake" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
curl "$NUBECITA/api/ai/images/mi-modelo-8b/bake" \
  -H "Authorization: Bearer $ADMIN_TOKEN"   # estado
```

- El bake levanta una VM builder, descarga el artefacto, valida el sha256,
  hace `docker load` y **la builder se convierte en plantilla**: los
  despliegues posteriores clonan la plantilla en segundos.
- El tiempo de referencia es el throughput de red hacia el almacenamiento del
  nodo (decenas de GB/h). Un bake que se acerca al timeout **sin progreso**
  está atascado, no es lento: revisá el log de bootstrap del guest
  (`/var/log/nubecita-ai-bootstrap.log`), los permisos del artefacto y si hay
  un `apt`/dpkg sosteniendo el lock.
- Si un bake falla, destruí la VM builder antes de reintentar: si queda
  corriendo, el reintento reserva otra VM y la vieja queda huérfana.

## 6. Desplegar y verificar de punta a punta

```bash
curl -X POST "$NUBECITA/api/ai/endpoints" \
  -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"image_id":"mi-modelo-8b","name":"mi-test"}'
```

Definición de "funciona" — en este orden:

1. El endpoint llega a `running` dentro del timeout de arranque configurado
   (`NUBECITA_AI_STARTUP_TIMEOUT`; subilo vía config del servicio si tus
   artefactos son grandes).
2. El `health_path` reporta el modelo **cargado** — un 200 con
   `loaded: false` no es healthy.
3. **Un chat completion real** contra la URL del endpoint, con el `model` del
   manifest. Este es el gate; todo lo anterior es precondición.
4. Para modelos con visión: mandá una imagen de prueba de colores simples y
   verificá que la respuesta describa la imagen (no solo que el endpoint
   responda texto).

Los ciclos de verificación conviene automatizarlos como *canarios*: script de
alta → espera → chat → borrado, con limpieza entre ciclos (endpoints, tokens
de prueba, filas huérfanas). Un check que ya pasó una vez no se repite: o
cambió algo, o diagnosticá otra cosa.

## 7. Limpieza al cerrar

Al retirar una imagen o cerrar un ciclo de pruebas:

- Borrá el endpoint y verificá que la VM asociada quedó destruida (listá las
  VMs del rango: debe quedar solo la plantilla).
- Retirá las filas de billing y de ledger asociadas al endpoint.
- Borrá tokens de prueba por etiqueta.
- Si la imagen queda obsoleta: borrá imagen local, artefacto del registro y
  entrada del manifest (con respaldo), y hacé `docker system prune` para
  recuperar capas huérfanas. Documentá qué conservaste y por qué.

## 8. Tabla de fallos conocidos

| Síntoma | Causa probable | Acción |
|---|---|---|
| Endpoint `provisioning` eterno; en el guest nunca ocurre el `docker load` | Tag ya presente en la VM (el guard saltea la descarga) o guard de shell mal parentizado | Tag nuevo; revisar el generador de cloud-init (`if ! ( … ); then`) |
| Bake/deploys mueren por timeout con journal del hypervisor limpio | Artefacto con permisos 0600: la app sirve headers 200 y falla el stream; el guest reintenta cada pocos segundos | `chmod 644` tar+sha256; buscar descargas repetidas del artefacto en el log de la app |
| Bake atascado sin error en la base de datos | `apt`/dpkg con lock sostenido por mantenimiento automático del guest | Esperar el lock (`DPkg::Lock::Timeout`); el log de bootstrap del guest lo muestra |
| El motor no ve la GPU | Runtime CUDA más nuevo que el driver del nodo | Incluir libs `cuda-compat` en la imagen y fijar `LD_LIBRARY_PATH` |
| health 200 pero el endpoint no responde | Modelo sin cargar (`loaded: false`) | Exigir `loaded: true` como gate; revisar VRAM vs tamaño del modelo |
| La VM del endpoint se detiene y no responde | Autostop (esperado) | Es comportamiento: el reinicio es a demanda, sin re-descarga si la imagen quedó local |
| El manifest editado "no surte efecto" | Editaste dentro de un mount de solo lectura, o JSON inválido | Editar en la fuente del directorio; validar con `json.load` + diff contra el respaldo |