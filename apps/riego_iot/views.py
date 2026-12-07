import json
import secrets
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils.dateparse import parse_date, parse_datetime
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    inline_serializer,
)
from rest_framework import serializers
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.exceptions import NotFound, ParseError, ValidationError
from rest_framework.response import Response

from apps.riego_iot.models import (
    Dispositivo, EnlaceEnergesis, EstadoConexion, EstadoValvula, Healthcheck, LecturaAmbiente, LecturaSuelo,
)
from apps.agrohubs.models import AgroHub
from apps.riego_iot.agrohub_enlace import _resumen as _resumen_agrohub, agrohubs_por_dispositivo
from apps.riego_iot.mosquitto_admin import MosquittoAdminError, crear_credencial, eliminar_credencial, rotar_password
from apps.riego_cambios.models import CambioRiego
from apps.riego_iot import conectividad, control_mqtt
from apps.riego_iot.serializers import (
    AsignarAgroHubSerializer,
    ComandoValvulaSerializer,
    ConfigCambioSerializer,
    DispositivoCrearSerializer,
    DispositivoEditarSerializer,
    DispositivoSerializer,
    EnlaceEnergesisEscrituraSerializer,
    EnlaceEnergesisSerializer,
)
from apps.user_activity.authentication import TokenHeaderAuthentication
from apps.user_activity.permissions import IsAdminOrInvestigadorRole, IsAuthenticatedWithRole, IsSuperadminRole

# Ventana usada para decidir "conectado ahora" cuando no hay un status/LWT reciente que lo diga
# explícitamente — coincide con la ventana de 3 minutos del manual UG56 (sección 08) para el
# failover nube->local, mismo criterio con el que el propio gateway decide "perdí la nube".
VENTANA_CONEXION = timedelta(minutes=3)

# Antes esto usaba un X-API-Key fijo (un solo secreto compartido, ver git history:
# apps/riego_iot/permissions.py::TieneApiKeyRiego) pensado para "un puñado de operadores
# internos". Se cambió a la sesión normal de user_activity porque el panel de riego se consume
# desde el mismo frontend web que el resto de la app: una clave fija embebida en código de
# frontend (navegador) queda visible para cualquiera que abra las herramientas de desarrollador,
# así que no era realmente secreta — cada admin debe autenticarse con su propio token, igual que
# en asistencia_eventos/encuesta_nutricional. Al usar authentication_classes real,
# drf-spectacular documenta el esquema TokenAuth automáticamente (vía
# TokenHeaderAuthenticationScheme en user_activity/authentication.py) — ya no hace falta
# declarar un security scheme a mano como con el X-API-Key.
_AUTH = [TokenHeaderAuthentication]
# Ver y administrar los dispositivos: admin, superadmin e investigador.
_ADMIN_ONLY = [IsAuthenticatedWithRole, IsAdminOrInvestigadorRole]
# Montar un gateway en un AgroHub (asignar / quitar): solo superadmin.
_SUPERADMIN_ONLY = [IsAuthenticatedWithRole, IsSuperadminRole]

_LECTURA_QUERY_PARAMS = [
    OpenApiParameter("desde", str, OpenApiParameter.QUERY, description="ISO 8601. Default: hasta - 7 días."),
    OpenApiParameter("hasta", str, OpenApiParameter.QUERY, description="ISO 8601. Default: ahora."),
    OpenApiParameter("limite", int, OpenApiParameter.QUERY, description="Tope de filas, máx. 5000.", default=500),
]

def _resumen_fields():
    return {
        "device_id": serializers.CharField(),
        "nombre": serializers.CharField(allow_null=True),
        "agrohub": inline_serializer("AgroHubDelDispositivo", {
            "id": serializers.IntegerField(), "numero": serializers.CharField(),
            "nombre": serializers.CharField(allow_null=True), "municipio": serializers.CharField(allow_null=True),
        }, allow_null=True),
        "en_linea": serializers.BooleanField(),
        "ultimo_visto": serializers.DateTimeField(allow_null=True),
        "modo_control": serializers.ChoiceField(choices=["nube", "local"], allow_null=True),
        "ambiente": inline_serializer("AmbienteResumen", {
            "medido_en": serializers.DateTimeField(), "temperatura": serializers.FloatField(allow_null=True),
            "humedad": serializers.FloatField(allow_null=True), "dev_eui": serializers.CharField(allow_null=True),
        }, allow_null=True),
        "suelo": inline_serializer("SueloResumen", {
            "medido_en": serializers.DateTimeField(), "humedad_suelo": serializers.FloatField(allow_null=True),
            "temperatura_suelo": serializers.FloatField(allow_null=True), "conductividad": serializers.FloatField(allow_null=True),
            "dev_eui": serializers.CharField(allow_null=True),
        }, allow_null=True),
        "valvulas": inline_serializer("ValvulasResumen", {
            "medido_en": serializers.DateTimeField(), "ro1": serializers.BooleanField(allow_null=True),
            "ro2": serializers.BooleanField(allow_null=True),
            "origen": serializers.ChoiceField(choices=["auto", "remoto", "manual", "reportado"], allow_null=True),
            "ultimo_comando": serializers.CharField(allow_null=True),
        }, allow_null=True),
        "health": inline_serializer("HealthResumen", {
            "medido_en": serializers.DateTimeField(), "mqtt_conectado": serializers.BooleanField(allow_null=True),
            "modo_control": serializers.ChoiceField(choices=["nube", "local"], allow_null=True),
            "override_manual": serializers.BooleanField(allow_null=True), "valvulas": serializers.JSONField(allow_null=True),
        }, allow_null=True),
    }


ResumenDispositivoSerializer = type("ResumenDispositivoSerializer", (serializers.Serializer,), _resumen_fields())
_RESUMEN_RESPONSE = ResumenDispositivoSerializer()


def _generar_password():
    return secrets.token_hex(16)


def _obtener_dispositivo_o_404(device_id):
    dispositivo = Dispositivo.objects.filter(device_id=device_id).first()
    if not dispositivo:
        raise NotFound(f"No existe el dispositivo '{device_id}'.")
    return dispositivo


@extend_schema(
    methods=["GET"],
    tags=["riego-iot"],
    summary="Listar gateways registrados",
    parameters=[
        OpenApiParameter("solo_activos", str, OpenApiParameter.QUERY, description="'true' para excluir los dados de baja."),
    ],
    responses={200: DispositivoSerializer(many=True)},
)
@extend_schema(
    methods=["POST"],
    tags=["riego-iot"],
    summary="Registrar un gateway nuevo (crea su credencial MQTT real en Mosquitto)",
    description=(
        "Efecto colateral real: crea usuario+ACL en Mosquitto (mosquitto_admin.crear_credencial) "
        "y recarga el broker. La contraseña generada se devuelve UNA sola vez — no queda guardada "
        "en ningún lado en texto plano, ver `nota` en la respuesta."
    ),
    request=DispositivoCrearSerializer,
    examples=[OpenApiExample("Registrar gateway", value={
        "device_id": "device0017", "client_id": "ug56-agrohub17", "nombre": "Finca La Esperanza",
    }, request_only=True)],
    responses={
        201: OpenApiResponse(
            response=inline_serializer("DispositivoCreado", {
                "device_id": serializers.CharField(), "client_id": serializers.CharField(),
                "base_topic": serializers.CharField(), "password": serializers.CharField(),
                "nota": serializers.CharField(),
            }),
            examples=[OpenApiExample("Creado", value={
                "device_id": "device0017", "client_id": "ug56-agrohub17", "base_topic": "ahub/device0017",
                "password": "3f9a1c...(32 hex)", "nota": "Guarda esta contraseña ahora — no se puede volver a consultar. ...",
            })],
        ),
        400: OpenApiResponse(description="device_id/client_id con formato inválido, o ya existe un dispositivo activo con ese device_id."),
        502: OpenApiResponse(description="Falló mosquitto_admin (no se pudo escribir la credencial o recargar el broker)."),
    },
)
@api_view(["GET", "POST"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def dispositivos(request):
    if request.method == "GET":
        qs = Dispositivo.objects.all().order_by("device_id")
        if request.query_params.get("solo_activos") == "true":
            qs = qs.filter(activo=True)
        qs = list(qs)
        contexto = {"agrohubs": agrohubs_por_dispositivo([d.device_id for d in qs])}
        return Response(DispositivoSerializer(qs, many=True, context=contexto).data)

    serializer = DispositivoCrearSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    datos = serializer.validated_data

    existente = Dispositivo.objects.filter(device_id=datos["device_id"]).first()
    if existente and existente.activo:
        raise ValidationError(
            f"Ya existe un dispositivo activo con device_id '{datos['device_id']}'. "
            f"Elimínalo primero o usa otro device_id."
        )

    base_topic = f"ahub/{datos['device_id']}"
    password = _generar_password()

    try:
        crear_credencial(datos["client_id"], datos["device_id"], password)
    except MosquittoAdminError as e:
        return Response({"detail": str(e)}, status=502)

    now = datetime.now(timezone.utc)
    Dispositivo.objects.update_or_create(
        device_id=datos["device_id"],
        defaults={
            "base_topic": base_topic,
            "client_id": datos["client_id"],
            "nombre": datos.get("nombre"),
            "activo": True,
            "primera_vez_visto": now,
            "ultima_vez_visto": now,
            "creado_en": now,
        },
    )

    return Response(
        {
            "device_id": datos["device_id"],
            "client_id": datos["client_id"],
            "base_topic": base_topic,
            "password": password,
            "nota": (
                "Guarda esta contraseña ahora — no se puede volver a consultar. Configurar en "
                "el gateway: host back.alunaia.co, puerto 8883, TLS, usuario y Client ID = "
                "client_id, keepalive 15s, clean session desactivado (ver manual UG56, sección 03)."
            ),
        },
        status=201,
    )


@extend_schema(
    methods=["GET"],
    tags=["riego-iot"],
    summary="Detalle de un gateway registrado",
    responses={200: DispositivoSerializer, 404: OpenApiResponse(description="No existe ese device_id.")},
)
@extend_schema(
    methods=["PATCH"],
    tags=["riego-iot"],
    summary="Editar el nombre de un gateway ya registrado",
    description=(
        "Solo permite cambiar 'nombre' — device_id/client_id/base_topic identifican la credencial "
        "MQTT real y no se tocan aquí (para eso está POST /dispositivos/ al crear, o rotar-password/ "
        "para la contraseña)."
    ),
    request=DispositivoEditarSerializer,
    responses={200: DispositivoSerializer, 404: OpenApiResponse(description="No existe ese device_id.")},
)
@extend_schema(
    methods=["DELETE"],
    tags=["riego-iot"],
    summary="Dar de baja un gateway (revoca su credencial MQTT, no borra sus lecturas históricas)",
    responses={
        204: OpenApiResponse(description="Credencial eliminada de Mosquitto y dispositivo marcado inactivo."),
        400: OpenApiResponse(description="El dispositivo no tiene client_id registrado (fue detectado solo por telemetría) — hay que borrar su credencial a mano en Mosquitto."),
        404: OpenApiResponse(description="No existe ese device_id."),
        502: OpenApiResponse(description="Falló mosquitto_admin al eliminar la credencial."),
    },
)
@api_view(["GET", "PATCH", "DELETE"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def dispositivo_detalle(request, device_id):
    dispositivo = _obtener_dispositivo_o_404(device_id)

    if request.method == "GET":
        return Response(DispositivoSerializer(dispositivo).data)

    if request.method == "PATCH":
        serializer = DispositivoEditarSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        dispositivo.nombre = serializer.validated_data["nombre"]
        dispositivo.save(update_fields=["nombre"])
        return Response(DispositivoSerializer(dispositivo).data)

    if not dispositivo.client_id:
        raise ValidationError(
            f"'{device_id}' no tiene client_id registrado (fue creado antes de esta API, o solo "
            f"se detectó por telemetría) — elimina su credencial a mano en Mosquitto primero."
        )

    try:
        eliminar_credencial(dispositivo.client_id)
    except MosquittoAdminError as e:
        return Response({"detail": str(e)}, status=502)

    dispositivo.activo = False
    dispositivo.save(update_fields=["activo"])
    # Las lecturas históricas NO se borran — solo se corta el acceso y se marca inactivo.
    return Response(status=204)


@extend_schema(
    methods=["PUT"],
    tags=["riego-iot"],
    summary="Montar un gateway en un AgroHub (solo superadmin)",
    description=(
        "Asocia el gateway al AgroHub indicado. Si el gateway estaba en otro AgroHub se mueve "
        "(ese queda sin dispositivo) y si el AgroHub tenía otro gateway, ese queda libre; la respuesta "
        "dice qué se movió en `reasignado_desde` y `liberado`."
    ),
    request=AsignarAgroHubSerializer,
    responses={
        200: DispositivoSerializer,
        400: OpenApiResponse(description="El dispositivo está dado de baja o el AgroHub no existe."),
        403: OpenApiResponse(description="Requiere rol superadmin."),
        404: OpenApiResponse(description="No existe ese device_id."),
    },
)
@extend_schema(
    methods=["DELETE"],
    tags=["riego-iot"],
    summary="Quitar un gateway de su AgroHub (solo superadmin)",
    responses={204: OpenApiResponse(description="Gateway sin AgroHub (si ya no tenía, no pasa nada)."),
               403: OpenApiResponse(description="Requiere rol superadmin."),
               404: OpenApiResponse(description="No existe ese device_id.")},
)
@api_view(["PUT", "DELETE"])
@authentication_classes(_AUTH)
@permission_classes(_SUPERADMIN_ONLY)
def dispositivo_agrohub(request, device_id):
    dispositivo = _obtener_dispositivo_o_404(device_id)

    if request.method == "DELETE":
        AgroHub.objects.filter(dispositivo=device_id).update(dispositivo=None)
        return Response(status=204)

    serializer = AsignarAgroHubSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    if not dispositivo.activo:
        raise ValidationError({"detail": f"El dispositivo '{device_id}' está dado de baja."})
    destino = AgroHub.objects.filter(id=serializer.validated_data["agrohub_id"]).first()
    if not destino:
        raise ValidationError({"agrohub_id": "No existe un AgroHub con ese id."})

    with transaction.atomic():
        origen = AgroHub.objects.select_for_update().filter(dispositivo=device_id).exclude(id=destino.id).first()
        liberado = destino.dispositivo if destino.dispositivo and destino.dispositivo != device_id else None
        # dispositivo es único: primero se libera el lugar anterior y luego se ocupa el nuevo.
        if origen:
            AgroHub.objects.filter(id=origen.id).update(dispositivo=None)
        AgroHub.objects.filter(id=destino.id).update(dispositivo=device_id)

    return Response({
        **DispositivoSerializer(dispositivo, context={"agrohubs": {device_id: _resumen_agrohub(destino)}}).data,
        "reasignado_desde": _resumen_agrohub(origen) if origen else None,
        "liberado": liberado,
    })


@extend_schema(
    tags=["riego-iot"],
    summary="Rotar la contraseña MQTT de un gateway",
    description="La contraseña anterior deja de funcionar de inmediato al aplicarse (recarga el broker).",
    request=None,
    responses={
        200: OpenApiResponse(
            response=inline_serializer("PasswordRotado", {
                "client_id": serializers.CharField(), "password": serializers.CharField(), "nota": serializers.CharField(),
            }),
            examples=[OpenApiExample("OK", value={
                "client_id": "ug56-agrohub1", "password": "9c2e...(32 hex)",
                "nota": "Guarda esta contraseña ahora y actualízala en el gateway — la anterior deja de funcionar de inmediato.",
            })],
        ),
        400: OpenApiResponse(description="El dispositivo no tiene client_id registrado."),
        404: OpenApiResponse(description="No existe ese device_id."),
        502: OpenApiResponse(description="Falló mosquitto_admin al rotar la contraseña."),
    },
)
@api_view(["POST"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def rotar_password_dispositivo(request, device_id):
    dispositivo = _obtener_dispositivo_o_404(device_id)
    if not dispositivo.client_id:
        raise ValidationError(f"'{device_id}' no tiene client_id registrado.")

    password = _generar_password()
    try:
        rotar_password(dispositivo.client_id, password)
    except MosquittoAdminError as e:
        return Response({"detail": str(e)}, status=502)

    return Response({
        "client_id": dispositivo.client_id,
        "password": password,
        "nota": "Guarda esta contraseña ahora y actualízala en el gateway — la anterior deja de funcionar de inmediato.",
    })


def _resumen_dispositivo(device_id, alias=None, agrohub=None):
    health = Healthcheck.objects.filter(device_id=device_id).order_by("-medido_en").first()
    conexion = EstadoConexion.objects.filter(device_id=device_id).order_by("-recibido_en").first()
    # Las filas de calidad de agua (WQS) también caen en lecturas_ambiente sin temperatura/humedad:
    # `ambiente` es la última con valores y `ultima_ambiente` la última fila de cualquier tipo.
    todas_ambiente = LecturaAmbiente.objects.filter(device_id=device_id).order_by("-medido_en")
    ambiente = todas_ambiente.filter(Q(temperatura__isnull=False) | Q(humedad__isnull=False)).first()
    ultima_ambiente = todas_ambiente.values_list("medido_en", flat=True).first()
    suelo = LecturaSuelo.objects.filter(device_id=device_id).order_by("-medido_en").first()
    valvulas = EstadoValvula.objects.filter(device_id=device_id).order_by("-medido_en").first()

    ultimo_visto = None
    for medido_en in (health.medido_en if health else None, ultima_ambiente, suelo.medido_en if suelo else None):
        if medido_en:
            ultimo_visto = max(ultimo_visto, medido_en) if ultimo_visto else medido_en

    en_linea = bool(
        conexion and conexion.estado == "online"
        and ultimo_visto and (datetime.now(timezone.utc) - ultimo_visto) <= VENTANA_CONEXION
    )

    def _serializar(instancia, campos):
        if not instancia:
            return None
        return {campo: getattr(instancia, campo) for campo in campos}

    return {
        "device_id": device_id,
        "nombre": alias,
        "agrohub": agrohub,
        "en_linea": en_linea,
        "ultimo_visto": ultimo_visto,
        "modo_control": health.modo_control if health else None,
        "ambiente": _serializar(ambiente, ["medido_en", "temperatura", "humedad", "dev_eui"]),
        "suelo": _serializar(suelo, ["medido_en", "humedad_suelo", "temperatura_suelo", "conductividad", "dev_eui"]),
        "valvulas": _serializar(valvulas, ["medido_en", "ro1", "ro2", "origen", "ultimo_comando"]),
        "health": _serializar(health, ["medido_en", "mqtt_conectado", "modo_control", "override_manual", "valvulas"]),
    }


@extend_schema(
    tags=["riego-iot"],
    summary="Resumen en vivo de todos los gateways activos",
    description="Última lectura de cada tipo (ambiente/suelo/válvulas/health) por dispositivo — la forma más rápida de ver qué está reportando cada uno ahora mismo.",
    responses={200: ResumenDispositivoSerializer(many=True)},
)
@api_view(["GET"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def dashboard_resumen(request):
    """Todos los gateways activos con su último dato de cada tipo — las variables que se están
    enviando ahora mismo, de un vistazo."""
    filas = list(Dispositivo.objects.filter(activo=True).order_by("device_id").values_list("device_id", "nombre"))
    agrohubs = agrohubs_por_dispositivo([d for d, _ in filas])
    return Response([_resumen_dispositivo(d, alias, agrohubs.get(d)) for d, alias in filas])


@extend_schema(
    tags=["riego-iot"],
    summary="Mapa de conectividad: horas con datos por gateway y por día",
    description=(
        "Para cada gateway activo y cada día (hora de Colombia) entre 'desde' y 'hasta', ambos "
        "incluidos: cuántas horas (0-24) tuvieron al menos una lectura de ambiente o suelo, según "
        "'medido_en', y si parte de esos datos llegó tarde ('recuperado': el gateway los guardó sin "
        "conexión y los reenvió). 'primer_dato' es el primer día con datos del gateway: los días "
        "anteriores son de antes de su instalación, no una caída."
    ),
    parameters=[
        OpenApiParameter("desde", str, OpenApiParameter.QUERY, description="AAAA-MM-DD. Default: hasta - 8 días."),
        OpenApiParameter("hasta", str, OpenApiParameter.QUERY, description="AAAA-MM-DD. Default: hoy."),
    ],
    responses={200: inline_serializer("MapaConectividad", {
        "zona_horaria": serializers.CharField(),
        "desde": serializers.DateField(),
        "hasta": serializers.DateField(),
        "dias": serializers.ListField(child=serializers.DateField()),
        "gateways": inline_serializer("ConectividadGateway", {
            "device_id": serializers.CharField(),
            "nombre": serializers.CharField(allow_null=True),
            "primer_dato": serializers.DateField(allow_null=True),
            "dias": inline_serializer("ConectividadDia", {
                "fecha": serializers.DateField(),
                "horas": serializers.IntegerField(),
                "recuperado": serializers.BooleanField(),
            }, many=True),
        }, many=True),
    })},
)
@api_view(["GET"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def dashboard_conectividad(request):
    def _dia(nombre):
        valor = request.query_params.get(nombre)
        if not valor:
            return None
        fecha = parse_date(valor)
        if fecha is None:
            raise ParseError(f"{nombre} debe ser una fecha AAAA-MM-DD.")
        return fecha

    hasta = _dia("hasta") or conectividad.hoy_local()
    desde = _dia("desde") or hasta - timedelta(days=8)
    if desde > hasta:
        raise ParseError("desde no puede ser posterior a hasta.")
    if (hasta - desde).days + 1 > conectividad.MAX_DIAS:
        raise ParseError(f"El rango no puede pasar de {conectividad.MAX_DIAS} días.")
    return Response(conectividad.mapa_conectividad(desde, hasta))


@extend_schema(
    tags=["riego-iot"],
    summary="Resumen en vivo de un gateway puntual",
    responses={200: _RESUMEN_RESPONSE, 404: OpenApiResponse(description="No existe ese device_id.")},
)
@api_view(["GET"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def dashboard_detalle(request, device_id):
    dispositivo = _obtener_dispositivo_o_404(device_id)
    return Response(_resumen_dispositivo(
        device_id, dispositivo.nombre, agrohubs_por_dispositivo([device_id]).get(device_id),
    ))


def _rango_fechas(request):
    hasta = parse_datetime(request.query_params.get("hasta", "")) or datetime.now(timezone.utc)
    desde = parse_datetime(request.query_params.get("desde", "")) or (hasta - timedelta(days=7))
    try:
        limite = int(request.query_params.get("limite", 500))
    except ValueError:
        raise ParseError("limite debe ser un entero.")
    return desde, hasta, min(limite, 5000)


@extend_schema(
    tags=["riego-iot"],
    summary="Histórico de lecturas de ambiente (temperatura/humedad) de un gateway",
    parameters=_LECTURA_QUERY_PARAMS,
    responses={200: inline_serializer("LecturaAmbienteItem", {
        "medido_en": serializers.DateTimeField(), "temperatura": serializers.FloatField(allow_null=True),
        "humedad": serializers.FloatField(allow_null=True), "dev_eui": serializers.CharField(allow_null=True),
        "recuperado": serializers.BooleanField(),
    }, many=True)},
)
@api_view(["GET"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def lecturas_ambiente_dispositivo(request, device_id):
    desde, hasta, limite = _rango_fechas(request)
    qs = (
        LecturaAmbiente.objects.filter(device_id=device_id, medido_en__range=(desde, hasta))
        .order_by("-medido_en")[:limite]
    )
    return Response([
        {
            "medido_en": r.medido_en, "temperatura": r.temperatura, "humedad": r.humedad,
            "dev_eui": r.dev_eui, "recuperado": r.recuperado,
        }
        for r in qs
    ])


@extend_schema(
    tags=["riego-iot"],
    summary="Histórico de lecturas de suelo (humedad/temperatura/conductividad) de un gateway",
    parameters=_LECTURA_QUERY_PARAMS,
    responses={200: inline_serializer("LecturaSueloItem", {
        "medido_en": serializers.DateTimeField(), "humedad_suelo": serializers.FloatField(allow_null=True),
        "temperatura_suelo": serializers.FloatField(allow_null=True), "conductividad": serializers.FloatField(allow_null=True),
        "dev_eui": serializers.CharField(allow_null=True), "recuperado": serializers.BooleanField(),
    }, many=True)},
)
@api_view(["GET"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def lecturas_suelo_dispositivo(request, device_id):
    desde, hasta, limite = _rango_fechas(request)
    qs = (
        LecturaSuelo.objects.filter(device_id=device_id, medido_en__range=(desde, hasta))
        .order_by("-medido_en")[:limite]
    )
    return Response([
        {
            "medido_en": r.medido_en, "humedad_suelo": r.humedad_suelo,
            "temperatura_suelo": r.temperatura_suelo, "conductividad": r.conductividad,
            "dev_eui": r.dev_eui, "recuperado": r.recuperado,
        }
        for r in qs
    ])


@extend_schema(
    tags=["riego-iot"],
    summary="Histórico de estado de válvulas de un gateway",
    description="Cada fila es un cambio/reporte de estado de las válvulas — para graficar cuándo se abrieron/cerraron y quién lo originó (auto/remoto/manual/reportado).",
    parameters=_LECTURA_QUERY_PARAMS,
    responses={200: inline_serializer("LecturaValvulaItem", {
        "medido_en": serializers.DateTimeField(), "ro1": serializers.CharField(allow_null=True),
        "ro2": serializers.CharField(allow_null=True),
        "origen": serializers.ChoiceField(choices=["auto", "remoto", "manual", "reportado"], allow_null=True),
        "ultimo_comando": serializers.CharField(allow_null=True),
    }, many=True)},
)
@api_view(["GET"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def lecturas_valvulas_dispositivo(request, device_id):
    desde, hasta, limite = _rango_fechas(request)
    qs = (
        EstadoValvula.objects.filter(device_id=device_id, medido_en__range=(desde, hasta))
        .order_by("-medido_en")[:limite]
    )
    return Response([
        {
            "medido_en": r.medido_en, "ro1": r.ro1, "ro2": r.ro2,
            "origen": r.origen, "ultimo_comando": r.ultimo_comando,
        }
        for r in qs
    ])


@extend_schema(
    tags=["riego-iot"],
    summary="Histórico de health/conectividad reportado por un gateway",
    description="Uno por cada heartbeat/health recibido — modo de control (nube/local), si hay override manual activo, y el estado de válvulas que el propio gateway reportó en ese momento.",
    parameters=_LECTURA_QUERY_PARAMS,
    responses={200: inline_serializer("LecturaHealthItem", {
        "medido_en": serializers.DateTimeField(),
        "mqtt_conectado": serializers.BooleanField(allow_null=True),
        "ultimo_uplink": serializers.DateTimeField(allow_null=True),
        "modo_control": serializers.ChoiceField(choices=["nube", "local"], allow_null=True),
        "override_manual": serializers.BooleanField(allow_null=True),
        "valvulas": serializers.JSONField(allow_null=True),
    }, many=True)},
)
@api_view(["GET"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def lecturas_health_dispositivo(request, device_id):
    desde, hasta, limite = _rango_fechas(request)
    qs = (
        Healthcheck.objects.filter(device_id=device_id, medido_en__range=(desde, hasta))
        .order_by("-medido_en")[:limite]
    )
    return Response([
        {
            "medido_en": r.medido_en, "mqtt_conectado": r.mqtt_conectado,
            "ultimo_uplink": r.ultimo_uplink, "modo_control": r.modo_control,
            "override_manual": r.override_manual, "valvulas": r.valvulas,
        }
        for r in qs
    ])


@extend_schema(
    tags=["riego-iot"],
    summary="Histórico de conexión (online/offline) de un gateway — para graficar uptime",
    description=(
        "Log crudo de eventos de conexión/desconexión (LWT y reconexión de Mosquitto), no lecturas "
        "de sensores — usa 'recibido_en' como filtro de fecha, no 'medido_en' (este dato no lo mide "
        "el gateway, lo genera el broker cuando la conexión cambia)."
    ),
    parameters=_LECTURA_QUERY_PARAMS,
    responses={200: inline_serializer("LecturaConexionItem", {
        "recibido_en": serializers.DateTimeField(),
        "estado": serializers.ChoiceField(choices=["online", "offline"]),
    }, many=True)},
)
@api_view(["GET"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def lecturas_conexion_dispositivo(request, device_id):
    desde, hasta, limite = _rango_fechas(request)
    qs = (
        EstadoConexion.objects.filter(device_id=device_id, recibido_en__range=(desde, hasta))
        .order_by("-recibido_en")[:limite]
    )
    return Response([{"recibido_en": r.recibido_en, "estado": r.estado} for r in qs])


# ---------------------------------------------------------------------------
# Configuración remota y órdenes de válvula (por MQTT) — ver apps/riego_iot/control_mqtt.py.
# La plataforma solo configura umbrales y manda órdenes manuales; no publica cloud/health.
# ---------------------------------------------------------------------------

def _registrar_cambio(request, device_id, tipo, payload, resultado, rev=None, errores=None):
    CambioRiego.objects.create(
        device_id=device_id, tipo=tipo, usuario=request.user, rev=rev,
        payload=payload, resultado=resultado, errores=errores or [],
    )


@extend_schema(
    methods=["GET"], tags=["riego-iot"],
    summary="Configuración vigente del gateway (umbrales y modo automático por zona)",
    description="Lee el `config/state` retenido del gateway. `config` es null si nunca publicó uno.",
)
@extend_schema(
    methods=["PUT"], tags=["riego-iot"],
    summary="Cambiar umbrales / modo automático de un gateway (cambio parcial)",
    description=(
        "Envía `config/set` con `rev = vigente + 1` y espera hasta ~20 s la confirmación. "
        "`resultado`: `aplicada` (200), `rechazada` por el gateway (422, con `errores`), "
        "`invalida` por validación previa (422) o `sin_respuesta` (202: pendiente/offline; "
        "no darlo por aplicado, releer GET .../config/)."
    ),
    request=ConfigCambioSerializer,
    examples=[OpenApiExample("Bajar el umbral de z1.RO1", value={
        "zonas": {"z1": {"riego": {"RO1": {"abrir": 28, "cerrar": 38}}}, "z3": {"auto": False}},
    }, request_only=True)],
)
@api_view(["GET", "PUT"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def dispositivo_config(request, device_id):
    _obtener_dispositivo_o_404(device_id)
    if request.method == "GET":
        try:
            config = control_mqtt.leer_config(device_id)
        except control_mqtt.MqttNoDisponible as exc:
            return Response({"detail": str(exc)}, status=503)
        return Response({"status": 200, "message": "config", "data": {"device_id": device_id, "config": config}})

    serializer = ConfigCambioSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    zonas = serializer.validated_data["zonas"]
    try:
        r = control_mqtt.aplicar_config(device_id, zonas)
    except control_mqtt.MqttNoDisponible as exc:
        return Response({"detail": str(exc)}, status=503)
    _registrar_cambio(request, device_id, CambioRiego.TIPO_CONFIG, {"zonas": zonas}, r["resultado"], r.get("rev"), r["errores"])
    codigo = {"aplicada": 200, "sin_respuesta": 202}.get(r["resultado"], 422)
    mensajes = {
        "aplicada": "Configuración aplicada",
        "rechazada": "El gateway rechazó la configuración",
        "invalida": "La configuración no es válida",
        "sin_respuesta": "Sin respuesta del gateway (offline o rev vieja): queda pendiente, verifica con GET .../config/",
    }
    return Response({"status": codigo, "message": mensajes[r["resultado"]], "data": {"device_id": device_id, **r}}, status=codigo)


@extend_schema(
    tags=["riego-iot"],
    summary="Abrir o cerrar una válvula ahora (override manual de 30 min en el gateway)",
    description=(
        "Publica `control/valvulas` y espera ~5 s el eco `origen: remoto`. La confirmación física "
        "(`origen: reportado`) puede tardar hasta ~10 min: se ve en `GET dashboard/<id>/lecturas/valvulas/`. "
        "Manda UNA orden por controlador y espera su confirmación antes de la siguiente."
    ),
    request=ComandoValvulaSerializer,
    examples=[OpenApiExample("Abrir válvula 1 de N14", value={"zona": "z1", "valvula": "RO1", "accion": "abrir"}, request_only=True)],
)
@api_view(["POST"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def dispositivo_valvulas(request, device_id):
    _obtener_dispositivo_o_404(device_id)
    serializer = ComandoValvulaSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    d = serializer.validated_data
    try:
        r = control_mqtt.enviar_comando_valvula(device_id, d["zona"], d["valvula"], d["accion"])
    except control_mqtt.MqttNoDisponible as exc:
        return Response({"detail": str(exc)}, status=503)
    _registrar_cambio(request, device_id, CambioRiego.TIPO_VALVULA, r["comando"], r["resultado"], errores=r["errores"])
    if r["resultado"] == "invalida":
        return Response({"status": 422, "message": "Orden inválida", "data": {"device_id": device_id, **r}}, status=422)
    mensaje = "Orden enviada y reconocida por el gateway" if r["resultado"] == "enviada" else \
        "Orden enviada, sin eco del gateway todavía (puede estar offline)"
    return Response({"status": 202, "message": mensaje, "data": {"device_id": device_id, **r}}, status=202)


@extend_schema(tags=["riego-iot"], summary="Historial de cambios de configuración y órdenes de válvula")
@api_view(["GET"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def dispositivo_cambios(request, device_id):
    _obtener_dispositivo_o_404(device_id)
    try:
        limite = min(max(int(request.query_params.get("limite", 100)), 1), 500)
    except ValueError:
        raise ValidationError("limite debe ser un entero")
    cambios = CambioRiego.objects.filter(device_id=device_id).select_related("usuario")[:limite]
    data = [
        {
            "id": c.id, "tipo": c.tipo, "rev": c.rev, "resultado": c.resultado, "errores": c.errores,
            "payload": c.payload, "creado_en": c.creado_en,
            "usuario": getattr(c.usuario, "name", None), "usuario_id": c.usuario_id,
        }
        for c in cambios
    ]
    return Response({"status": 200, "message": "cambios", "data": data})


@extend_schema(
    methods=["GET"],
    tags=["Riego IoT - Energesis"],
    summary="Ver el enlace de un dispositivo con Energesis (ThingsBoard)",
    description=(
        "Devuelve a qué dispositivo de ThingsBoard (Energesis) está enlazado este dispositivo nuestro, "
        "si el reenvío está activo y cómo va (último envío / último error). El token nunca se devuelve "
        "completo: solo `token_configurado` y `token_ultimos4`."
    ),
    responses={200: EnlaceEnergesisSerializer, 404: OpenApiResponse(description="No existe el dispositivo o no tiene enlace.")},
)
@extend_schema(
    methods=["PUT", "PATCH"],
    tags=["Riego IoT - Energesis"],
    summary="Crear o editar el enlace con Energesis",
    description=(
        "Enlaza este dispositivo nuestro con uno de ThingsBoard. PUT crea el enlace (exige "
        "`thingsboard_token`) o lo reemplaza; PATCH cambia solo los campos enviados "
        "(`activo=false` pausa el reenvío sin perder el token). El demonio MQTT toma el cambio en "
        "~30 s, sin reiniciar. El token se guarda tal cual y nunca se devuelve completo."
    ),
    request=EnlaceEnergesisEscrituraSerializer,
    responses={200: EnlaceEnergesisSerializer, 201: EnlaceEnergesisSerializer},
)
@extend_schema(
    methods=["DELETE"],
    tags=["Riego IoT - Energesis"],
    summary="Quitar el enlace con Energesis",
    description="Borra el enlace (y el token guardado); el dispositivo deja de reenviarse a ThingsBoard.",
    responses={204: None, 404: OpenApiResponse(description="No existe el dispositivo o no tiene enlace.")},
)
@api_view(["GET", "PUT", "PATCH", "DELETE"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def dispositivo_energesis(request, device_id):
    dispositivo = _obtener_dispositivo_o_404(device_id)
    enlace = EnlaceEnergesis.objects.filter(device_id=dispositivo.device_id).first()

    if request.method in ("GET", "DELETE") and not enlace:
        raise NotFound(f"'{device_id}' no está enlazado con Energesis.")

    if request.method == "GET":
        return Response(EnlaceEnergesisSerializer(enlace).data)

    if request.method == "DELETE":
        enlace.delete()
        return Response(status=204)

    serializer = EnlaceEnergesisEscrituraSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    datos = serializer.validated_data
    ahora = datetime.now(timezone.utc)

    if enlace is None:
        if "thingsboard_token" not in datos:
            raise ValidationError({"thingsboard_token": "Es obligatorio para crear el enlace."})
        enlace = EnlaceEnergesis(device=dispositivo, creado_en=ahora)
        creado = True
    else:
        creado = False
        if request.method == "PUT" and "thingsboard_token" not in datos:
            raise ValidationError({"thingsboard_token": "PUT reemplaza el enlace: envía el token (usa PATCH para cambiar solo otros campos)."})

    if "thingsboard_token" in datos and datos["thingsboard_token"] != enlace.thingsboard_token:
        enlace.thingsboard_token = datos["thingsboard_token"]
        enlace.ultimo_error = None  # token nuevo: el error viejo ya no aplica
        enlace.ultimo_error_en = None
    if "thingsboard_nombre" in datos:
        enlace.thingsboard_nombre = datos["thingsboard_nombre"] or None
    if "activo" in datos:
        enlace.activo = datos["activo"]
    if creado and "activo" not in datos:
        enlace.activo = True
    enlace.actualizado_en = ahora
    enlace.save()
    return Response(EnlaceEnergesisSerializer(enlace).data, status=201 if creado else 200)


@extend_schema(
    tags=["Riego IoT - Energesis"],
    summary="Mapa de enlaces: cada dispositivo nuestro y su dispositivo en Energesis",
    description=(
        "Lista TODOS los dispositivos activos nuestros con su enlace a Energesis (o `enlazado=false` "
        "si aún no lo tienen), para ver de un vistazo qué device de ellos corresponde a cuál de los nuestros."
    ),
    responses={200: inline_serializer("MapaEnergesis", fields={
        "total": serializers.IntegerField(),
        "enlazados": serializers.IntegerField(),
        "dispositivos": serializers.ListField(child=serializers.DictField()),
    })},
)
@api_view(["GET"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def energesis_mapa(request):
    enlaces = {e.device_id: e for e in EnlaceEnergesis.objects.all()}
    filas = []
    for d in Dispositivo.objects.filter(activo=True).order_by("device_id"):
        e = enlaces.get(d.device_id)
        filas.append({
            "device_id": d.device_id,
            "nombre": d.nombre,
            "enlazado": e is not None,
            "enlace": EnlaceEnergesisSerializer(e).data if e else None,
        })
    return Response({"total": len(filas), "enlazados": sum(1 for f in filas if f["enlazado"]), "dispositivos": filas})


@extend_schema(
    tags=["Riego IoT - Energesis"],
    summary="Probar el enlace: manda un dato de prueba a Energesis con el token guardado",
    description=(
        "Envía UN dato de prueba (`prueba_agrohub: 1`) al dispositivo de ThingsBoard enlazado, por HTTPS, usando el "
        "token guardado (el token nunca se muestra). Sirve para validar el token sin esperar al gateway. "
        "Responde `ok`, o el motivo del fallo (token inválido, Energesis inaccesible). Deja el resultado en "
        "`ultimo_envio_en` / `ultimo_error`."
    ),
    request=None,
    responses={200: OpenApiResponse(description="Resultado de la prueba."), 404: OpenApiResponse(description="Sin enlace.")},
)
@api_view(["POST"])
@authentication_classes(_AUTH)
@permission_classes(_ADMIN_ONLY)
def dispositivo_energesis_probar(request, device_id):
    _obtener_dispositivo_o_404(device_id)
    enlace = EnlaceEnergesis.objects.filter(device_id=device_id).first()
    if not enlace:
        raise NotFound(f"'{device_id}' no está enlazado con Energesis.")
    url = f"{settings.ENERGESIS_BASE_URL.rstrip('/')}/api/v1/{enlace.thingsboard_token}/telemetry"
    req = urllib.request.Request(
        url, data=json.dumps({"prueba_agrohub": 1}).encode(), headers={"Content-Type": "application/json"}, method="POST",
    )
    ahora = datetime.now(timezone.utc)
    try:
        with urllib.request.urlopen(req, timeout=10):
            pass
        enlace.ultimo_envio_en, enlace.ultimo_error, enlace.ultimo_error_en = ahora, None, None
        resultado = {"ok": True, "message": "Energesis aceptó el dato de prueba (clave prueba_agrohub)."}
    except urllib.error.HTTPError as exc:
        motivo = "token inválido o dispositivo inexistente en ThingsBoard" if exc.code in (401, 404) else f"HTTP {exc.code}"
        enlace.ultimo_error, enlace.ultimo_error_en = f"Prueba: {motivo}", ahora
        resultado = {"ok": False, "message": f"Energesis rechazó la prueba: {motivo}."}
    except (urllib.error.URLError, OSError) as exc:
        enlace.ultimo_error, enlace.ultimo_error_en = f"Prueba: no se pudo contactar a Energesis ({exc})", ahora
        resultado = {"ok": False, "message": "No se pudo contactar a Energesis."}
    enlace.save(update_fields=["ultimo_envio_en", "ultimo_error", "ultimo_error_en"])
    return Response(resultado, status=200 if resultado["ok"] else 502)
