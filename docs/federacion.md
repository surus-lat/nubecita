# Federación entre nubecitas (W7)

Este documento explica cómo asociar dos instancias de nubecita para compartir
capacidad de cómputo de forma invisible para el usuario.

## Principio de producto

> "Simplificar al máximo la UX. Poder sin pensarlo crear una máquina con ciertos
> recursos y que automáticamente se elija el mejor nodo."

**El usuario NO elige institución ni marca "federado".**

Una VM **interrumpible** puede caer en una nubecita par cuando no hay lugar
propio. Una VM no interrumpible **nunca** sale de la instancia local.

Lo único que el usuario ve:
- El costo en créditos (puede ser diferente para capacidad federada)
- En el detalle de la VM, una línea discreta: "corre en una nubecita asociada"

## Cómo funciona

### 1. Peering bilateral

Dos instituciones (ej: UNRN y CITECCA) firman un acuerdo de peering:
- Quién ofrece capacidad a quién (provider/consumer/ambos)
- Límites: CPU máximo, RAM máxima, ventana horaria
- Precio: multiplicador del costo local
- Deuda máxima antes de rechazar nuevas VMs

Los admins cargan el acuerdo en sus paneles respectivos.

### 2. Alta de un peer (admin)

```bash
# En la instancia A (consumer), dar de alta a B (provider)
POST /admin/federation/peers
{
  "peer_id": "<instance_id de B>",
  "endpoint": "https://nube.unrn.edu.ar",
  "public_key": "<clave pública Ed25519 de B>",
  "role": "provider",
  "share_enabled": true,
  "max_cpu": 100,
  "max_ram_mb": 100000,
  "credit_rate": 1.0,
  "max_debt_credits": 1000.0
}

# En la instancia B (provider), dar de alta a A (consumer)
POST /admin/federation/peers
{
  "peer_id": "<instance_id de A>",
  "endpoint": "https://nube.citecca.conicet.gov.ar",
  "public_key": "<clave pública Ed25519 de A>",
  "role": "consumer",
  "share_enabled": true,
  "max_cpu": 100,
  "max_ram_mb": 100000
}
```

### 3. Qué se comparte

- **Solo VMs interrumpibles**: el scheduler nunca envía una VM no interrumpible
  a un nodo federado.
- **Solo CPU y RAM**: GPU no está soportada en federación MVP.
- **Claves SSH**: el provider inyecta las claves del usuario del consumer.

### 4. Qué NO se comparte

- **Credenciales de usuario**: el provider solo ve un `user_ref` opaco (HMAC).
- **Datos del usuario**: la clasificación de datos es responsabilidad del
  consumer; datos sensibles nunca deben ir a nodos federados.
- **Discos persistentes**: solo el disco efímero de la VM.

## Qué ve el usuario

1. Crea una VM interrumpible
2. Si hay capacidad local, va a un nodo local
3. Si NO hay capacidad local, va a un nodo federado (invisible)
4. En el detalle de la VM: "corre en una nubecita asociada"
5. El costo en créditos puede ser diferente (según `credit_rate`)

## Qué ve el admin del provider

- VMs federadas que corren en su hardware (bajo el usuario técnico `fed:<peer_id>`)
- Balance del ledger bilateral
- Toggle para habilitar/deshabilitar sharing
- Control de límites (CPU, RAM, ventana horaria)

## Límites de confianza

**El provider ve las VMs que corren en su hardware.** Esto incluye:
- El estado de la VM (running, stopped, paused)
- Los recursos asignados (CPU, RAM, disco)
- El `user_ref` opaco (no el username real)

**El provider NO ve:**
- El email o username del usuario del consumer
- Los datos dentro de la VM (salvo que tenga acceso físico al host)
- Las claves SSH privadas del usuario

**El consumer debe confiar en el provider** para:
- No inspeccionar la memoria de las VMs
- Respetar los límites del acuerdo
- Reportar el uso honestamente

## Ledger bilateral

Cada par de instancias lleva un ledger de asientos firmados:
- El provider emite un `UsageReport` cada hora
- El consumer contra-firma si coincide con su registro
- Los asientos se encadenan con `prev_hash` y `seq`

El balance se consulta en `/admin/federation/peers/{id}/balance`.

El acta de settlement se genera con `/admin/federation/peers/{id}/settlement`.
Firmar el acta o transferir dinero queda FUERA del sistema.

## Troubleshooting

### "sin capacidad" pero el peer tiene lugar

1. Verificar que el peer está `enabled` en ambos lados
2. Verificar que `share_enabled = true`
3. Verificar que no se excedió `max_debt_credits`
4. Verificar que el pedido es interrumpible

### VM federada desaparece

Si el provider desaparece por más de 5 minutos, la VM del consumer pasa a
`failed`. No se cobra más. El usuario recibe una notificación por WebSocket.

### Discrepancia en el ledger

Si el consumer detecta una discrepancia, el asiento queda como `disputed`.
Se resuelve entre admins mirando los logs de ambas partes.
