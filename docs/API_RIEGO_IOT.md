<title>API Riego IoT — Referencia</title>

# API de Riego IoT (`apps.riego_iot`) — referencia para frontend

**Última actualización:** 2026-09-16 · **Estado:** en producción, 16 gateways activos

Administración de gateways de riego (Milesight UG56) y dashboard de telemetría en tiempo real.
Los datos vienen de sensores de campo (temperatura/humedad ambiente, humedad/temperatura/
conductividad de suelo) y del estado de las electroválvulas de riego — todo 100% determinístico,
sin IA, escrito por un daemon de ingesta MQTT que corre 24/7 (ver `INSTALACION.md` en el repo
`mqtt_agrohub` para la infraestructura detrás de esta API).

## Base URL y autenticación

```
https://back.alunaia.co/api/agrohub/riego-iot/
```

Toda ruta requiere el mismo header que el resto de la app (**no** una API key propia — ver nota
más abajo):

```
Authorization: Token <token de sesión>
```

El token se obtiene con `POST /user-activity/users/login`, igual que cualquier otro módulo, y la
cuenta debe tener rol `admin`, `superadmin` o `investigador` (asignado vía `PUT /user-activity/users/<id>/role`
por un superadmin — ver `docs/roles-api.md`).

Sin el header, `401`:
```json
{"detail": "Falta header Authorization: Token <token>"}
```

Con token válido pero sin rol asignado, `403`:
```json
{"detail": "Tu cuenta aún no tiene un rol asignado. Contacta a un superadmin."}
```

Con rol `user` (ni admin, superadmin ni investigador), `403`:
```json
{"detail": "Requiere rol admin o investigador"}
```

> **Por qué no una API key fija:** hasta 2026-09-16 estos endpoints usaban un `X-API-Key`
> compartido pensado para "un puñado de operadores internos". Se cambió al token de sesión
> normal porque el panel de riego se consume desde el mismo frontend web que el resto de la
> app — una clave fija embebida en código de frontend (navegador) es visible para cualquiera que
> abra las herramientas de desarrollador, así que en la práctica no era secreta. Si necesitas
> automatizar algo servidor-a-servidor sin sesión de usuario, pide que se evalúe un mecanismo
> aparte para ese caso específico — no reutilices credenciales de un admin real en un script.

## Resumen de endpoints

| Método | Ruta | Qué hace |
|---|---|---|
| `GET` | `/dispositivos/` | Lista todos los gateways |
| `POST` | `/dispositivos/` | Da de alta un gateway nuevo (crea su credencial MQTT) |
| `GET` | `/dispositivos/{device_id}/` | Detalle de un gateway |
| `PATCH` | `/dispositivos/{device_id}/` | Cambia el `nombre` de un gateway ya registrado |
| `DELETE` | `/dispositivos/{device_id}/` | Revoca el acceso de un gateway y lo marca inactivo |
| `POST` | `/dispositivos/{device_id}/rotar-password/` | Genera una contraseña nueva para ese gateway |
| `PUT` | `/dispositivos/{device_id}/agrohub/` | **Solo superadmin.** Monta el gateway en un AgroHub |
| `DELETE` | `/dispositivos/{device_id}/agrohub/` | **Solo superadmin.** Quita el gateway de su AgroHub |
| `GET` | `/dashboard/resumen/` | Última lectura de cada tipo, de todos los gateways activos |
| `GET` | `/dashboard/conectividad/` | Mapa de conectividad: horas con datos por gateway y por día |
| `GET` | `/dashboard/{device_id}/` | Lo mismo, para un solo gateway |
| `GET` | `/dashboard/{device_id}/lecturas/ambiente/` | Histórico de temperatura/humedad ambiente |
| `GET` | `/dashboard/{device_id}/lecturas/suelo/` | Histórico de humedad/temperatura/conductividad de suelo |
| `GET` | `/dashboard/{device_id}/lecturas/valvulas/` | Histórico de estado de las electroválvulas |
| `GET` | `/dashboard/{device_id}/lecturas/health/` | Histórico de healthchecks (modo de control, override manual) |
| `GET` | `/dashboard/{device_id}/lecturas/conexion/` | Histórico de eventos online/offline — para graficar uptime |

---

## `GET /dispositivos/`

Lista todos los gateways registrados.

**Query params:** `solo_activos=true` — trae solo los que no han sido eliminados.

<details><summary>Ejemplo</summary>

```
GET /api/agrohub/riego-iot/dispositivos/?solo_activos=true
```

Response `200`:
```json
[
  {
    "device_id": "device0001",
    "base_topic": "ahub/device0001",
    "client_id": "ug56-agrohub1",
    "nombre": null,
    "activo": true,
    "primera_vez_visto": "2026-08-30T16:47:12.101Z",
    "ultima_vez_visto": "2026-08-30T16:47:12.101Z"
  },
  {
    "device_id": "device0002",
    "base_topic": "ahub/device0002",
    "client_id": "ug56-agrohub2",
    "nombre": null,
    "activo": true,
    "primera_vez_visto": "2026-08-30T16:47:13.554Z",
    "ultima_vez_visto": "2026-08-30T16:47:13.554Z"
  }
]
```
(hasta 16 elementos, uno por cada gateway dado de alta: `device0001`...`device0016`)
</details>

## `POST /dispositivos/`

Da de alta un gateway nuevo: crea su usuario/contraseña en el broker MQTT, su ACL (solo puede
tocar su propio namespace de tópicos), y su registro en la base de datos.

**Body:**
```json
{ "device_id": "device0017", "client_id": "ug56-agrohub17", "nombre": "Finca La Esperanza" }
```
- `device_id`: minúsculas, números, `-`/`_`, 3–40 caracteres. Convención del fabricante:
  `device0001`, `device0002`, ...
- `client_id`: alfanumérico + `-`/`_`, 3–60 caracteres. Debe ser único en el broker.
- `nombre`: opcional, texto libre para identificar el sitio.

<details><summary>Ejemplo</summary>

Response `201`:
```json
{
  "device_id": "device0017",
  "client_id": "ug56-agrohub17",
  "base_topic": "ahub/device0017",
  "password": "3f9a2c8e1b4d6f7a0e9c8b7a6d5e4f3c",
  "nota": "Guarda esta contraseña ahora — no se puede volver a consultar. Configurar en el gateway: host back.alunaia.co, puerto 8883, TLS, usuario y Client ID = client_id, keepalive 15s, clean session desactivado (ver manual UG56, sección 03)."
}
```

**La contraseña solo se muestra en esta respuesta — no hay forma de volver a consultarla.** Si
se pierde, usar `rotar-password` para generar una nueva.

Error — `device_id` ya existe y sigue activo, `422`:
```json
{
  "status": 422,
  "message": "Datos inválidos en la solicitud",
  "total_errores": 1,
  "errores": [{
    "campo": "",
    "mensaje": "Ya existe un dispositivo activo con device_id 'device0017'. Elimínalo primero o usa otro device_id.",
    "tipo_error": "invalid",
    "valor_recibido": {"device_id": "device0017", "client_id": "ug56-agrohub17"}
  }]
}
```

Error — `device_id`/`client_id` con formato inválido, `422`:
```json
{
  "status": 422,
  "message": "Datos inválidos en la solicitud",
  "total_errores": 1,
  "errores": [{
    "campo": "device_id",
    "mensaje": "device_id inválido — solo minúsculas, números, '-' y '_', 3 a 40 caracteres (convención del manual UG56: 'device0001', 'device0002', ...).",
    "tipo_error": "invalid",
    "valor_recibido": "Con Espacios!"
  }]
}
```

Error — problema creando la credencial en el broker (poco común), `502`:
```json
{ "detail": "mosquitto_passwd falló: ..." }
```
</details>

## `GET /dispositivos/{device_id}/`

<details><summary>Ejemplo</summary>

```
GET /api/agrohub/riego-iot/dispositivos/device0001/
```

Response `200`:
```json
{
  "device_id": "device0001",
  "base_topic": "ahub/device0001",
  "client_id": "ug56-agrohub1",
  "nombre": null,
  "activo": true,
  "primera_vez_visto": "2026-08-30T16:47:12.101Z",
  "ultima_vez_visto": "2026-08-30T16:47:12.101Z"
}
```

Error — no existe, `404`:
```json
{ "detail": "No existe el dispositivo 'device0099'." }
```
</details>

## `PATCH /dispositivos/{device_id}/`

Cambia el `nombre` de un gateway ya registrado — es el único campo editable aquí. Para
`device_id`/`client_id`/credenciales no hay "editar": se dan de baja (`DELETE`) y se crean de
nuevo (`POST`), o se usa `rotar-password/` para la contraseña.

<details><summary>Ejemplo</summary>

```
PATCH /api/agrohub/riego-iot/dispositivos/device0001/
Content-Type: application/json

{ "nombre": "Finca La Esperanza" }
```

Response `200` — el dispositivo actualizado, misma forma que `GET`:
```json
{
  "device_id": "device0001",
  "base_topic": "ahub/device0001",
  "client_id": "ug56-agrohub1",
  "nombre": "Finca La Esperanza",
  "activo": true,
  "primera_vez_visto": "2026-08-30T16:47:12.101Z",
  "ultima_vez_visto": "2026-08-30T16:47:12.101Z"
}
```

Error — no existe, `404`:
```json
{ "detail": "No existe el dispositivo 'device0099'." }
```
</details>

## `DELETE /dispositivos/{device_id}/`

Revoca el acceso del gateway al broker **de inmediato** (borra su usuario y su ACL) y lo marca
`activo: false`. **Las lecturas históricas NO se borran** — siguen disponibles en
`/dashboard/{device_id}/lecturas/...` para consulta, solo deja de recibir datos nuevos.

<details><summary>Ejemplo</summary>

```
DELETE /api/agrohub/riego-iot/dispositivos/device0017/
```

Response `204`: sin cuerpo.

Error — no existe, `404`:
```json
{ "detail": "No existe el dispositivo 'device0017'." }
```
</details>

## `POST /dispositivos/{device_id}/rotar-password/`

Genera una contraseña nueva para un gateway ya existente — la anterior deja de funcionar de
inmediato. Útil si se perdió la contraseña original o se sospecha que se filtró.

<details><summary>Ejemplo</summary>

```
POST /api/agrohub/riego-iot/dispositivos/device0001/rotar-password/
```

Response `200`:
```json
{
  "client_id": "ug56-agrohub1",
  "password": "93a8ddcbc7774c5014b669bd06dadc1e",
  "nota": "Guarda esta contraseña ahora y actualízala en el gateway — la anterior deja de funcionar de inmediato."
}
```

**Después de rotar, hay que actualizar la contraseña en el gateway físico** (Node-RED → nodo
"Servidor MQTT") — mientras no se actualice, ese gateway queda desconectado.
</details>

## `PUT` y `DELETE /dispositivos/{device_id}/agrohub/` (solo superadmin)

Un gateway no siempre queda montado en el AgroHub con su mismo número (el `device0014` puede estar en
AH-002). Esta es la forma de decir **en qué AgroHub está cada gateway**; las respuestas de
`/dispositivos/`, `/dispositivos/{id}/`, `/dashboard/resumen/` y `/dashboard/{id}/` traen ahora:

- `nombre`: el alias del gateway (se edita con `PATCH /dispositivos/{id}/`).
- `agrohub`: `{ "id", "numero", "nombre", "municipio" }` del AgroHub donde está montado, o `null`.

```
PUT /api/agrohub/riego-iot/dispositivos/device0014/agrohub/
{ "agrohub_id": 24 }
```

`200`: el gateway (como en `GET /dispositivos/{id}/`) más `reasignado_desde` (el AgroHub donde
estaba antes, si se movió) y `liberado` (el `device_id` que tenía el AgroHub destino y quedó libre).
`400` si el gateway está dado de baja o el AgroHub no existe; `403` si no es superadmin.
`DELETE` responde `204`. El AgroHub también guarda el vínculo (`dispositivo` en `/agrohubs/{id}`), así
que el geovisor lo refleja de inmediato.

---

## `GET /dashboard/resumen/`

La vista principal para un dashboard: todos los gateways activos con su último dato de cada
tipo — las variables que se están recibiendo ahora mismo, de un vistazo.

<details><summary>Ejemplo real (probado en producción)</summary>

```
GET /api/agrohub/riego-iot/dashboard/resumen/
```

Response `200`:
```json
[
  {
    "device_id": "device0001",
    "en_linea": true,
    "ultimo_visto": "2026-08-30T21:50:00Z",
    "modo_control": null,
    "ambiente": {
      "medido_en": "2026-08-30T21:50:00Z",
      "temperatura": 26.8,
      "humedad": 68.5,
      "dev_eui": "24E124126D000001"
    },
    "suelo": null,
    "valvulas": null,
    "health": null
  },
  {
    "device_id": "device0002",
    "en_linea": false,
    "ultimo_visto": null,
    "modo_control": null,
    "ambiente": null,
    "suelo": null,
    "valvulas": null,
    "health": null
  }
]
```

Un gateway recién dado de alta (aún sin conectar en campo) aparece con todos los campos de datos
en `null` y `en_linea: false` — es el estado esperado hasta que se instale y configure
físicamente.
</details>

## `GET /dashboard/conectividad/`

Mapa de conectividad para ver qué gateways son intermitentes: por cada gateway activo y cada día,
cuántas horas (0-24) tuvieron al menos una lectura de ambiente o suelo. Mismos permisos que el resto
del dashboard (admin, superadmin, investigador).

```
GET /api/agrohub/riego-iot/dashboard/conectividad/?desde=2026-11-29&hasta=2026-12-07
```

| Parámetro | Default | Notas |
|---|---|---|
| `hasta` | hoy | `AAAA-MM-DD`, incluido |
| `desde` | `hasta` - 8 días | `AAAA-MM-DD`, incluido. Máximo 93 días de rango |

```json
{
  "zona_horaria": "America/Bogota",
  "desde": "2026-11-29",
  "hasta": "2026-12-07",
  "dias": ["2026-11-29", "2026-11-30", "..."],
  "gateways": [
    {
      "device_id": "device0007",
      "nombre": "Algarrobo Cabecera",
      "primer_dato": "2026-10-27",
      "dias": [
        {"fecha": "2026-11-29", "horas": 15, "recuperado": false},
        {"fecha": "2026-12-01", "horas": 21, "recuperado": true}
      ]
    }
  ]
}
```

- Los días se cortan a la hora de Colombia; una hora cuenta según `medido_en` (cuándo midió el
  sensor), no cuándo llegó.
- `recuperado: true`: parte de los datos de ese día llegaron tarde (el gateway los guardó sin
  conexión y los reenvió).
- `primer_dato`: primer día con datos del gateway; los días anteriores son de antes de su
  instalación, no una caída.
- `dias` de cada gateway trae una entrada por cada día del rango, en el mismo orden que `dias`
  de la raíz; un día sin datos viene con `horas: 0`.
- Los healthchecks no cuentan: dicen que el gateway está vivo, no que haya datos de campo.

## `GET /dashboard/{device_id}/`

Mismo objeto que una entrada de `/dashboard/resumen/`, para un solo gateway.

<details><summary>Campos de la respuesta</summary>

| Campo | Tipo | Significado |
|---|---|---|
| `en_linea` | bool | `true` si el último `status` recibido fue `"online"` **y** hay una lectura (ambiente/suelo/health) dentro de los últimos 3 minutos. Misma ventana que usa el propio gateway para decidir si perdió la nube (ver `INSTALACION.md`). |
| `ultimo_visto` | datetime ó `null` | La más reciente entre `ambiente.medido_en`, `suelo.medido_en`, `health.medido_en`. |
| `modo_control` | `"nube"` \| `"local"` \| `null` | Quién está controlando el riego ahora mismo — `"nube"` mientras el gateway reciba el latido de la plataforma, `"local"` si perdió conexión y pasó a histéresis por humedad de suelo (ver `INSTALACION.md`, sección 7). `null` si nunca se recibió un healthcheck. |
| `ambiente` | objeto ó `null` | Última lectura de temperatura/humedad ambiente. `null` si el gateway no tiene sensor de ambiente o nunca reportó. |
| `suelo` | objeto ó `null` | Última lectura de humedad/temperatura/conductividad de suelo. |
| `valvulas` | objeto ó `null` | Último estado reportado de las electroválvulas — `origen` indica si vino de lógica automática (`"auto"`), un comando remoto (`"remoto"`), un botón físico (`"manual"`), o es el estado real confirmado por el controlador (`"reportado"`, la fuente de verdad). |
| `health` | objeto ó `null` | Último healthcheck completo del gateway (cada 60s) — incluye `mqtt_conectado`, `override_manual` (si un comando manual está bloqueando la lógica automática). |

</details>

## `GET /dashboard/{device_id}/lecturas/ambiente/` y `.../lecturas/suelo/`

Histórico de lecturas, más recientes primero.

**Query params:**
- `desde`, `hasta` — ISO 8601 (ej. `2026-08-01T00:00:00Z`). Por defecto, últimos 7 días.
- `limite` — máximo de filas a devolver (por defecto 500, tope 5000).

<details><summary>Ejemplo</summary>

```
GET /api/agrohub/riego-iot/dashboard/device0001/lecturas/ambiente/?limite=2
```

Response `200`:
```json
[
  {
    "medido_en": "2026-08-30T21:50:00Z",
    "temperatura": 26.8,
    "humedad": 68.5,
    "dev_eui": "24E124126D000001",
    "recuperado": false
  }
]
```

`recuperado: true` significa que el gateway estuvo desconectado, guardó la lectura en su microSD
local, y la reenvió al reconectar — `medido_en` sigue siendo el momento real de la medición, no
el momento en que llegó al servidor (puede ser horas antes).
</details>

## `GET /dashboard/{device_id}/lecturas/valvulas/`

Histórico de estado de las electroválvulas — mismos `desde`/`hasta`/`limite` que ambiente/suelo.

<details><summary>Ejemplo</summary>

```
GET /api/agrohub/riego-iot/dashboard/device0001/lecturas/valvulas/?limite=2
```

Response `200`:
```json
[
  {
    "medido_en": "2026-09-16T14:10:00Z",
    "ro1": "ON",
    "ro2": "OFF",
    "origen": "reportado",
    "ultimo_comando": "abrir_ro1"
  }
]
```

`origen` indica quién originó ese estado: `"auto"` (lógica automática por humedad de suelo),
`"remoto"` (comando desde la plataforma), `"manual"` (botón físico en el gateway), o
`"reportado"` (confirmación real del controlador — la fuente de verdad sobre lo que
efectivamente está pasando, a diferencia de los otros tres que son la intención de un comando).
</details>

## `GET /dashboard/{device_id}/lecturas/health/`

Histórico de healthchecks — uno por cada latido del gateway (cada ~60s), con el modo de control
vigente en ese momento y si había un override manual activo.

<details><summary>Ejemplo</summary>

```
GET /api/agrohub/riego-iot/dashboard/device0001/lecturas/health/?limite=2
```

Response `200`:
```json
[
  {
    "medido_en": "2026-09-16T14:10:00Z",
    "mqtt_conectado": true,
    "ultimo_uplink": "2026-09-16T14:09:47Z",
    "modo_control": "nube",
    "override_manual": false,
    "valvulas": {"ro1": "ON", "ro2": "OFF"}
  }
]
```
</details>

## `GET /dashboard/{device_id}/lecturas/conexion/`

Log de eventos de conexión/desconexión del gateway con el broker — para graficar uptime o
detectar caídas. A diferencia de los otros históricos, **el filtro de fecha usa `recibido_en`**,
no `medido_en` — este dato no lo mide el gateway, lo genera Mosquitto cuando la conexión cambia
(LWT al desconectar, reconexión al volver).

<details><summary>Ejemplo</summary>

```
GET /api/agrohub/riego-iot/dashboard/device0001/lecturas/conexion/?limite=3
```

Response `200`:
```json
[
  {"recibido_en": "2026-09-16T14:05:00Z", "estado": "online"},
  {"recibido_en": "2026-09-16T09:12:33Z", "estado": "offline"},
  {"recibido_en": "2026-09-16T09:10:01Z", "estado": "online"}
]
```
</details>

---

## Notas para el frontend

- **Ningún endpoint de lectura tiene efectos secundarios** — se pueden llamar con la frecuencia
  que haga falta para refrescar un dashboard (recomendado: cada 30–60s, coincide con el
  intervalo real de los healthchecks).
- **Un gateway "sin datos todavía"** (recién creado, aún no instalado en campo) es un estado
  normal, no un error — `dashboard` devuelve todos los campos en `null` y `200`, no `404`. `404`
  solo ocurre si el `device_id` no existe en absoluto.
- **La contraseña de un gateway nunca es recuperable** por API — si el frontend necesita mostrar
  "¿tiene contraseña asignada?", usar el campo `client_id` de `/dispositivos/` (no nulo = tiene
  credencial activa).
- Todos los timestamps son UTC (`Z`).


---

## Configuración remota y órdenes de válvula (2026-10)

Roles: `admin`, `superadmin` e `investigador` (los tres pueden leer, configurar y mandar órdenes).
Por ahora la plataforma **solo configura umbrales y manda órdenes manuales**: no publica el latido
`cloud/health`, así que el gateway sigue decidiendo el riego solo. Detalle del protocolo MQTT:
`CONFIGURACION_REMOTA.md` del flow v3 y la guía de pruebas de válvulas N14.

| Método | Ruta | Qué hace |
|---|---|---|
| `GET` | `/dispositivos/{device_id}/config/` | Configuración vigente (`config/state` retenido): `rev`, `origen`, umbrales por zona. `config` es `null` si nunca publicó |
| `PUT` | `/dispositivos/{device_id}/config/` | Cambio **parcial** de umbrales / `auto`. El backend calcula `rev = vigente + 1`, valida y espera hasta ~20 s la confirmación |
| `POST` | `/dispositivos/{device_id}/valvulas/` | Abrir/cerrar una válvula ahora (override manual de 30 min en el gateway) |
| `GET` | `/dispositivos/{device_id}/cambios/` | Historial: quién, cuándo, qué se envió y cómo terminó (`?limite=`, máx. 500) |

### `PUT /dispositivos/{id}/config/`

```json
{ "zonas": { "z1": { "riego": { "RO1": { "abrir": 28, "cerrar": 38 } } }, "z3": { "auto": false } } }
```

Solo se modifica lo que venga. Validación (igual a la del gateway, todo o nada): números entre 0 y
100, `cerrar − abrir ≥ 3` (usando el valor vigente si solo mandas un extremo), válvulas `RO1`/`RO2`,
`auto` booleano, zona existente. `data.resultado`:

| `resultado` | HTTP | Significado |
|---|---|---|
| `aplicada` | 200 | El gateway confirmó con la nueva `rev`; `data.config` es la configuración completa vigente |
| `rechazada` | 422 | El gateway la rechazó; `data.errores` explica por qué |
| `invalida` | 422 | No se envió: falló la validación previa (`data.errores`) |
| `sin_respuesta` | 202 | Sin confirmación en ~20 s (gateway offline o `rev` vieja). **No darla por aplicada**: verificar con `GET .../config/` |

### `POST /dispositivos/{id}/valvulas/`

```json
{ "zona": "z1", "valvula": "RO1", "accion": "abrir" }
```

`accion`: `abrir` | `cerrar`. Responde `202` con `resultado`: `enviada` (el gateway reconoció la orden,
`origen: "remoto"`) o `sin_eco` (enviada pero sin eco: posiblemente offline). **La confirmación
física tarda hasta ~10 min** y se ve en `GET dashboard/{id}/lecturas/valvulas/` (`origen: "reportado"`).
Manda una orden por controlador y espera su confirmación antes de la siguiente.

### Errores

`503` si el broker MQTT no está disponible o rechaza las credenciales de la plataforma. `403` si
el rol no es admin, superadmin ni investigador. Cada intento (también los inválidos) queda en
`/cambios/`.

### Puesta en marcha en el servidor (una vez)

1. `sudo ./scripts/crear_usuario_mqtt_plataforma.sh` crea el usuario `agrohub-plataforma` con un ACL
   mínimo (lee `config/state`, `valvulas/state`, `health`, `status`; escribe `config/set` y
   `control/valvulas`) y muestra su contraseña.
2. Agregar `RIEGO_IOT_MQTT_USER` y `RIEGO_IOT_MQTT_PASSWORD` al `.env` del backend
   (`RIEGO_IOT_MQTT_HOST`/`PORT` por defecto apuntan al listener local `127.0.0.1:1883`).
3. `pip install -r requirements.txt` (agrega `paho-mqtt`), `python manage.py migrate` y reiniciar
   `agrohub-backend`.
