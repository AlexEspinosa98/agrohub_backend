from django.urls import path

from apps.riego_iot import views

urlpatterns = [
    path("dispositivos/", views.dispositivos, name="riego_dispositivos"),
    path("dispositivos/<str:device_id>/", views.dispositivo_detalle, name="riego_dispositivo_detalle"),
    path(
        "dispositivos/<str:device_id>/rotar-password/",
        views.rotar_password_dispositivo,
        name="riego_rotar_password",
    ),
    path("dispositivos/<str:device_id>/agrohub/", views.dispositivo_agrohub, name="riego_dispositivo_agrohub"),
    path("dispositivos/<str:device_id>/energesis/", views.dispositivo_energesis, name="riego_dispositivo_energesis"),
    path("dispositivos/<str:device_id>/energesis/probar/", views.dispositivo_energesis_probar, name="riego_dispositivo_energesis_probar"),
    path("energesis/", views.energesis_mapa, name="riego_energesis_mapa"),
    path("dispositivos/<str:device_id>/config/", views.dispositivo_config, name="riego_dispositivo_config"),
    path("dispositivos/<str:device_id>/valvulas/", views.dispositivo_valvulas, name="riego_dispositivo_valvulas"),
    path("dispositivos/<str:device_id>/cambios/", views.dispositivo_cambios, name="riego_dispositivo_cambios"),
    path("dashboard/resumen/", views.dashboard_resumen, name="riego_dashboard_resumen"),
    path("dashboard/conectividad/", views.dashboard_conectividad, name="riego_dashboard_conectividad"),
    path("dashboard/<str:device_id>/", views.dashboard_detalle, name="riego_dashboard_detalle"),
    path(
        "dashboard/<str:device_id>/lecturas/ambiente/",
        views.lecturas_ambiente_dispositivo,
        name="riego_lecturas_ambiente",
    ),
    path(
        "dashboard/<str:device_id>/lecturas/suelo/",
        views.lecturas_suelo_dispositivo,
        name="riego_lecturas_suelo",
    ),
    path(
        "dashboard/<str:device_id>/lecturas/valvulas/",
        views.lecturas_valvulas_dispositivo,
        name="riego_lecturas_valvulas",
    ),
    path(
        "dashboard/<str:device_id>/lecturas/health/",
        views.lecturas_health_dispositivo,
        name="riego_lecturas_health",
    ),
    path(
        "dashboard/<str:device_id>/lecturas/conexion/",
        views.lecturas_conexion_dispositivo,
        name="riego_lecturas_conexion",
    ),
]
