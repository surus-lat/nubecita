# Autoscaler — Etapa 2

Sistema de autoscaling elástico para servicios nubecita con scale-to-zero.

## Componentes

### 1. `autoscaler.py`
Loop de autoscaling que corre cada 15 segundos:

- **Métricas**: Lee CPU/RAM de contenedores vía `docker stats` y RPS/latencia del proxy Caddy
- **Decisiones con histéresis**:
  - Scale up: CPU > threshold por >60s y replicas < max_replicas
  - Scale down: CPU < threshold/2 por >120s y replicas > min_replicas
- **Scale-to-zero**: Si `min_replicas=0` y no hay requests por >5 min → escala a 0
- **Logging detallado** de todas las decisiones

### 2. `activator.py`
Handler liviano para scale-to-zero:

- Retiene el primer HTTP request cuando un servicio está en 0 réplicas
- Levanta el primer contenedor (~1-2s con imagen caliente)
- Espera healthcheck
- Redirige el request al contenedor levantado
- Actualiza el proxy a upstream normal

### 3. `proxy.py` (stub de Etapa 1)
Interfaz con Caddy para:

- Obtener métricas de tráfico: `get_upstream_metrics(job_id)`
- Configurar upstreams: `set_activator_upstream()` / `set_normal_upstream()`

### 4. Modelo de datos extendido

#### Tabla `resources` - nuevas columnas:
- `min_replicas` (default 1, puede ser 0)
- `max_replicas` (default 10)
- `scale_cpu_threshold` (porcentaje, default 70)
- `scale_cooldown_seconds` (default 60)

#### Tabla `service_metrics` (nueva):
```sql
CREATE TABLE service_metrics (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  timestamp TEXT NOT NULL DEFAULT (datetime('now')),
  cpu_percent REAL,
  ram_mb REAL,
  rps REAL,
  latency_p99_ms REAL,
  replicas INTEGER
);
```

### 5. API extendida

#### `POST /service`
Ahora acepta campos de autoscaling:
```json
{
  "name": "mi-svc",
  "image": "nginx:alpine",
  "cpu": 2,
  "ram_mb": 512,
  "replicas": 2,
  "min_replicas": 1,
  "max_replicas": 10,
  "scale_cpu_threshold": 70,
  "scale_cooldown_seconds": 60
}
```

#### `PUT /service/{job_id}`
Actualiza config de autoscaling:
```json
{
  "min_replicas": 0,
  "max_replicas": 5,
  "scale_cpu_threshold": 80,
  "scale_cooldown_seconds": 90
}
```

#### `GET /service/{job_id}/metrics`
Devuelve métricas recientes (últimas 100 por default):
```json
{
  "job_id": "test-mi-svc",
  "metrics": [
    {
      "id": 123,
      "job_id": "test-mi-svc",
      "timestamp": "2026-12-10 22:30:00",
      "cpu_percent": 45.5,
      "ram_mb": 256.0,
      "rps": 10.5,
      "latency_p99_ms": 120.0,
      "replicas": 2
    }
  ]
}
```

### 6. UI actualizada

Formulario de creación de servicio ahora incluye:
- Min Replicas (0 = scale-to-zero)
- Max Replicas
- CPU Threshold (%)
- Cooldown (segundos)

## Uso

### Correr el autoscaler
```bash
python3 autoscaler.py
```

El autoscaler corre en un loop infinito y loggea todas las decisiones a stdout.

### Correr el activator (para scale-to-zero)
```bash
ACTIVATOR_PORT=8081 python3 activator.py
```

El activator escucha en el puerto 8081 y maneja activaciones de servicios escalados a cero.

### Crear un servicio con autoscaling
```bash
curl -H "Authorization: Bearer test" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "mi-svc",
    "image": "nginx:alpine",
    "cpu": 1,
    "ram_mb": 256,
    "replicas": 1,
    "min_replicas": 0,
    "max_replicas": 5,
    "scale_cpu_threshold": 70,
    "scale_cooldown_seconds": 60
  }' \
  http://localhost:8000/service
```

### Ver métricas de un servicio
```bash
curl -H "Authorization: Bearer test" \
  http://localhost:8000/service/test-mi-svc/metrics
```

## Tests

```bash
pytest test_autoscaler.py -v
```

8 tests cubriendo:
- Parseo de métricas de docker stats
- Lógica de scale up con histéresis
- Lógica de scale down con histéresis
- Respeto de límites min/max replicas
- Registro de métricas
- Scale-to-zero

## Arquitectura

```
┌─────────────┐
│  Contenedor │ ◄─── docker stats ◄─── autoscaler.py (loop 15s)
│   nb-job-0  │                              │
└─────────────┘                              │
                                             ▼
┌─────────────┐                      ┌──────────────┐
│  Contenedor │                      │   Decisión   │
│   nb-job-1  │                      │  scale up/   │
└─────────────┘                      │  down / zero │
                                     └──────────────┘
                                             │
┌─────────────┐                              ▼
│    Caddy    │ ◄─── get_upstream_metrics() │
│    Proxy    │ ───► set_activator/normal ──┘
└─────────────┘
       │
       ▼
┌─────────────┐
│  Activator  │ ◄─── HTTP request (cuando replicas=0)
│   :8081     │ ───► Levanta contenedor + proxy request
└─────────────┘
```

## Próximos pasos (integración con Etapa 1)

1. Implementar `proxy.py` real con Caddy metrics API
2. Configurar upstreams dinámicos en Caddy
3. Integrar activator con el flujo de proxy
4. Agregar gráfico de métricas en la UI
5. Alertas cuando un servicio está escalando constantemente (flapping)

## Notas

- El autoscaler usa **histéresis** para evitar flapping: scale up requiere 60s de CPU alta, scale down requiere 120s de CPU baja
- Scale-to-zero espera 5 minutos sin requests antes de bajar a 0 réplicas
- El activator espera hasta 30s para que el contenedor esté listo
- Todas las métricas se persisten en `service_metrics` para análisis histórico
