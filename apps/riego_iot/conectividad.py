"""Mapa de conectividad: cuántas horas de cada día mandó datos cada gateway.

Una hora cuenta si llegó al menos una lectura de sensores (ambiente o suelo) medida dentro de
ella, según `medido_en` (la hora en que el sensor midió), no `recibido_en`. Así, un gateway que
estuvo sin conexión y luego reenvió lo que guardó recupera esas horas, y el día queda marcado como
`recuperado`. Los días se cortan a la hora de Colombia, que es como los leen los operadores.

Los healthchecks no cuentan: dicen que el gateway está vivo, no que haya datos de campo, y la
pregunta que responde esta vista es "¿cuántas horas de datos tenemos de este nodo?".
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import connections

from apps.riego_iot.models import Dispositivo

ZONA = "America/Bogota"
MAX_DIAS = 93

_HORAS_POR_DIA = f"""
WITH horas AS (
    SELECT device_id, date_trunc('hour', medido_en AT TIME ZONE '{ZONA}') AS hora, bool_or(recuperado) AS rec
      FROM lecturas_ambiente
     WHERE medido_en >= %(ini)s AND medido_en < %(fin)s
     GROUP BY 1, 2
    UNION ALL
    SELECT device_id, date_trunc('hour', medido_en AT TIME ZONE '{ZONA}'), bool_or(recuperado)
      FROM lecturas_suelo
     WHERE medido_en >= %(ini)s AND medido_en < %(fin)s
     GROUP BY 1, 2
)
SELECT device_id, hora::date AS dia, count(DISTINCT hora) AS horas, bool_or(rec) AS recuperado
  FROM horas
 GROUP BY 1, 2
"""

# Una búsqueda por gateway sobre el índice (device_id, medido_en): evita recorrer las tablas
# completas para saber desde cuándo hay datos de cada uno.
_PRIMER_DATO = f"""
SELECT d.device_id,
       (LEAST(
           (SELECT min(medido_en) FROM lecturas_ambiente a WHERE a.device_id = d.device_id),
           (SELECT min(medido_en) FROM lecturas_suelo s WHERE s.device_id = d.device_id)
       ) AT TIME ZONE '{ZONA}')::date
  FROM dispositivos d
 WHERE d.device_id = ANY(%(ids)s)
"""


def hoy_local() -> date:
    return datetime.now(ZoneInfo(ZONA)).date()


def mapa_conectividad(desde: date, hasta: date) -> dict:
    """`desde` y `hasta` son días locales, ambos incluidos."""
    zona = ZoneInfo(ZONA)
    ini = datetime.combine(desde, time.min, tzinfo=zona)
    fin = datetime.combine(hasta + timedelta(days=1), time.min, tzinfo=zona)
    dias = [desde + timedelta(days=i) for i in range((hasta - desde).days + 1)]

    gateways = list(
        Dispositivo.objects.filter(activo=True).order_by("device_id").values_list("device_id", "nombre")
    )
    ids = [device_id for device_id, _ in gateways]

    with connections["mqtt"].cursor() as cursor:
        cursor.execute(_HORAS_POR_DIA, {"ini": ini, "fin": fin})
        celdas = {(device_id, dia): (horas, rec) for device_id, dia, horas, rec in cursor.fetchall()}
        primer_dato = {}
        if ids:
            cursor.execute(_PRIMER_DATO, {"ids": ids})
            primer_dato = dict(cursor.fetchall())

    return {
        "zona_horaria": ZONA,
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "dias": [dia.isoformat() for dia in dias],
        "gateways": [
            {
                "device_id": device_id,
                "nombre": nombre or None,
                "primer_dato": primer_dato[device_id].isoformat() if primer_dato.get(device_id) else None,
                "dias": [
                    {
                        "fecha": dia.isoformat(),
                        "horas": celdas.get((device_id, dia), (0, False))[0],
                        "recuperado": celdas.get((device_id, dia), (0, False))[1],
                    }
                    for dia in dias
                ],
            }
            for device_id, nombre in gateways
        ],
    }
