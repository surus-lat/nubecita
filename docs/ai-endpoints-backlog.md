# Backlog — AI endpoints sin elección de infraestructura

> Estado: MVP de demostración sobre la rama `feat/ai-endpoints-openai`.
> Objetivo de producto: el usuario elige **una imagen del catálogo** y obtiene
> una API OpenAI-compatible; nubecita resuelve motor, GPU, nodo y ciclo de vida.
> No es todavía una promesa de servicio productivo.

## Qué está incluido en el MVP

- Manifiesto JSON validado sobre un registro local configurable
  (`NUBECITA_AI_IMAGE_REGISTRY`, por defecto `/var/lib/nubecita/ai-registry`).
- Imagen autocontenida: motor + modelo + comando + puerto + recursos + health
  check. El manifiesto puede apuntar a una imagen descargable o a un artefacto
  local (`.tar`/`.tar.gz`).
- Operaciones `crear`, `listar`, `consultar`, `detener`, `borrar` y autostop por
  inactividad.
- Placement con el scheduler existente sobre nodos con agente o Proxmox;
  CPU/RAM/disco y GPU declarados por imagen. El Engine corre dentro de una VM,
  nunca como contenedor directo en el host.
- Health check HTTP antes de declarar el endpoint `running`; si falla, se borra
  la VM y se liberan los recursos.
- API key opaca por endpoint, guardada como hash; el valor se muestra sólo al
  crear.
- Compatibilidad inicial:
  - `POST /ai/v1/responses` contra un motor Responses nativo;
  - fallback a Chat Completions para motores `llama.cpp` OpenAI-compatible;
  - proxy transparente para el resto de `/ai/v1/*`.
- Reuso de cuota/facturación por CPU, RAM, disco y GPU; stop físico cuando el
  saldo se agota.
- Registro local de artefactos y descarga autenticada, one-shot, atada al nodo.
- Sección de gestión en `web/index.html` con catálogo, estados, URL/API key,
  consumo cuando el backend lo informa y acciones de crear/detener/borrar.

## Fuera de alcance deliberado

- Bare metal, `gpu-mux` y cualquier camino que no sea VM administrada por
  nubecita.
- Auto-wake de endpoints detenidos.
- Multi-tenant por organización real separada del usuario. Hoy el subdominio
  público deriva del username.
- Streaming SSE de Responses cuando el motor sólo tiene Chat Completions.
  Se rechaza explícitamente con
  `responses_streaming_unsupported`; no se simula un stream falso.

## P0 — antes de habilitarlo a clientes externos

### P0.1 Verificación con runtime real

- Construir al menos dos imágenes reales: una `llama.cpp` con
  `api=chat_completions` y, cuando el motor lo soporte, una
  `api=responses`.
- Probar en un nodo GPU real: carga de imagen/artefacto, reserva por UUID,
  health check, conexión al túnel, requests concurrentes, stop/start y
  borrado.
- Validar compatibilidad con clientes OpenAI reales (Python/JS), incluyendo
  errores del SDK, usage, tool calls y respuestas vacías.
- Prueba de estrés con requests concurrentes sobre un mismo endpoint.

**Criterio de salida:** se ejecuta el recorrido completo
`create → /v1/models → /v1/responses → stop → create mismo nombre → delete`
contra un agente real, sin mocks.

### P0.2 Organización y autorización

- Introducir `organization_id` (clientes/usuarios/miembros) en vez de
  `client_id = username`.
- Revisar que un admin de organización pueda operar endpoints de otro miembro
  sin elevar permisos globales.
- Audit log de create/stop/delete, cambios de API key, descargas de artefacto
  y accesses denegados.
- Revocación/rotación de la API key por endpoint sin recrearlo.

### P0.3 Ciclo de vida transaccional

- Idempotencia de create/stop/delete y bloqueo por endpoint para evitar dos
  operaciones concurrentes.
- Persistir estados intermedios (`provisioning`, `stopping`, `deleting`) y
  reconciliar estado físico vs. DB al reiniciar el servidor y al reconectar el
  agente.
- Si el agente creó la VM pero falla el ack, limpiar VM, GPU y puerto en vez
  de dejarlos huérfanos.
- Cerrar la ventana de carrera entre `_check_vm_quota`, el INSERT y
  despliegues simultáneos.
- Reintentos con backoff y timeout distinguible del fallo definitivo. Hoy el
  timeout de ack puede dejar un estado incierto.
- No liberar el puerto/nombre/GPU hasta confirmar el estado del agente.

### P0.4 Seguridad del plano de datos

- TLS extremo a extremo en el subdominio público (hoy depende del proxy
  externo) y validar configuración de wildcard DNS/certificados.
- Límites por API key: requests, tokens/s, concurrencia y tamaño de body.
- Timeouts de lectura y cancelación real hacia el upstream cuando el cliente
  corta la conexión.
- No propagar headers sensibles/irrestritos hacia el motor; revisar allowlist.
- Sanitizar logs: prompts, outputs, API keys y datos del cliente.
- Restringir descarga de artefactos a HTTPS, una sola vez, con expiración corta
  y limpieza de tokens vencidos.

### P0.5 Streaming real

- Implementado: proxy SSE progresivo para Responses nativo y demás paths
  (`/v1/chat/completions` streaming incluido).
- Pendiente: traducción SSE Chat Completions → Responses si se decide
  soportarla, con eventos `response.*` correctos.
- Pendiente: probar desconexión del cliente y evitar mantener
  buffers/conexiones bajo carga; la propagación de cancelación depende del
  servidor ASGI y del motor.
- Pendiente: timeouts de lectura específicos para streams largos.

### P0.6 Fiabilidad de autostop y billing

- Probar autostop extremo a extremo con agentes reales y relojes controlados.
- Congelar la tarifa/versión del pricing al crear y registrar el cálculo para
  auditoría.
- Revisar redondeo, períodos mínimos, créditos negativos y reanudación tras
  agregar saldo.
- Alertas de presupuesto y métrica de tiempo facturable por endpoint.
- El mismo costo de GPU que una VM tiene que estar verificado contra el
  scheduler y la tarifa vigente.

## P1 — robustez y operación

### Registro y distribución de imágenes

- Registro OCI real o almacenamiento de artefactos content-addressed.
- Firma y verificación de imágenes/manifiestos; política de imágenes
  permitidas por organización.
- Cache local por nodo, verificación de espacio y garbage collection.
- Pull concurrente seguro; no descargar el mismo artefacto N veces.
- Rollback de catálogo y versionado de modelos.
- Health check del modelo con prompt de calibración, no sólo HTTP.

### Scheduling y capacidad

- Reserva transaccional de GPU para evitar doble asignación entre dos
  despliegues simultáneos.
- Distinguir memoria GPU requerida (VRAM) de GPU entera; soportar MIG/partición
  cuando exista soporte.
- Afinidad/anti-afinidad, draining de nodos y migración de endpoints.
- Reconciliar recursos reales de VMs con `resources`.
- Autoscale/manual `start` posterior a un stop si se decide ofrecerlo.

### Compatibilidad OpenAI

- Completar la traducción de Responses: tools/function calls,
  `tool_choice`, structured output, reasoning, imágenes y documentos,
  `previous_response_id`, `store`, `metadata`, `service_tier`.
- Preservar `stop_reason` y mapear finish reasons con más fidelidad.
- Soporte de `/v1/embeddings`, `/v1/audio/*` y otros paths sólo si la imagen
  declara esas capacidades.
- Errores OpenAI-style completos (`param`, headers de request-id, códigos).
- Tests de contrato contra SDKs oficiales y golden files por versión de motor.

### Observabilidad

- Métricas: latencia p50/p95/p99, TTFT, tokens/s, queue, requests,
  errores, uso de GPU/VRAM, restarts y costo por endpoint.
- Trazabilidad request-id cliente → proxy → túnel/IP privada → VM → Engine.
- Logs estructurados y política de retención.
- Endpoint de salud del backend y readiness de cada endpoint.
- Dashboard por endpoint y por imagen.

### Operación y UX

- `start` explícito tras `stop` (si se quiere conservar datos/estado; hoy sólo
  hay create/delete).
- Nombres/DNS estables independientes de la vida del endpoint.
- Eventos webhook de cambio de estado.
- Export de usage/facturación por endpoint.

## P2 — eficiencia y producto

- Hibernación con liberación de GPU sin destruir el endpoint; cold start
  medible y configurable.
- Batching continuo/cola de inferencia cuando el motor lo soporte.
- Cache de prompts y respuestas con aislamiento por tenant.
- Recomendación de imagen por workload y precios estimados antes de crear.
- Pre-pull de imágenes populares en nodos seleccionados.
- Límites de costo y alertas de uso anómalo.
- Catálogo multi-nube/federado.

## Decisiones que no están cubiertas por la API actual

1. **URL pública.** Se usa `/ai/v1/...` sobre
   `<org>.nubecita.lat`; la API key identifica el endpoint dentro de la
   organización. Los alias históricos `/ai/proxy/v1/...` y
   `/ai/stream/v1/...` se conservan sólo por compatibilidad.
2. **Qué significa “organización”.** Hoy se asume `username`.
3. **Qué se factura cuando la imagen falla antes de estar `running`.** Hoy no
   corre billing; la política comercial puede requerir un cargo mínimo.
4. **Quién publica imágenes.** El registro local es operacional; falta un flujo
   de publicación, aprobación y retiro.
5. **Persistencia entre `stop` y nuevo `create`.** El `delete` libera nombre y
   borra el registro; no se promete conservación de sesiones/KV cache.

## Pruebas automatizadas actuales

- `test_ai_endpoints_manifest.py`: validación de manifiesto, paths, claves,
  nombres, URLs, resolución por subdominio y alias `chat_completions`.
- `test_ai_endpoints_backend.py`: CRUD, cuotas/recursos, autostop, proxy,
  fallback Responses → Chat Completions, streaming nativo SSE, túnel ausente
  y compatibilidad síncrona/asíncrona de drivers.
- `test_ai_endpoints_agent.py`: contrato de VM/QEMU/túnel del agente, sin
  creación de contenedores en el host.
- Última corrida conjunta de las tres suites: **19 tests OK**. Las regresiones
  `test_w51.py` (2 tests) y `test_w71.py` (10 tests) también pasaron en
  ejecuciones aisladas; no se considera esto una corrida completa de todo el
  repositorio.
- La suite preexistente de billing/containers/scheduler debe seguir
  ejecutándose para detectar regresiones; `test_w51.py` y `test_w71.py`
  cubren especialmente el despacho de comandos del agente.