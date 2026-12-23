from django.urls import include, path
from rest_framework.routers import DefaultRouter

from app.api.auth.views import ForgotPasswordView, LoginView, LogoutView, MeView, RegistroView, ResetPasswordView
from app.api.dashboard.views import DashboardView, DataModelView, VisualizerView, chart_data
from app.api.datos.views import FuenteDatosViewSet, fuentes_datos_api
from app.api.etl.views import (
    archivo_fuente, cambiar_estrategia_invalido_columna_bronce, campos_destino, corregir_columna_bronce_masivo,
    datos_carga, datos_proyecto, editar_celda_bronce, estado_importacion, exportar_bronce, exportar_carga,
    exportar_proyecto, fk_choices_view, importar_carga, importar_torre, listar_bronce, mapeo_automatico, mapeo_carga,
    plantilla_detalle, plantilla_vacia, previsualizar_carga, procesar_bronce, regex_sugerido,
    remapear_columna_regex_bronce, puntos_geograficos_bronce, upload_archivo, validar_carga, valores_columna_bronce,
    valores_invalidos_columna_bronce, verificar_existencia,
)
from app.api.geo.views import (
    resumen_categorico, resumen_geografico, series_co2, series_torre, sitios_geojson, tendencia_instalacion,
)
from app.api.ia_carga.views import columnas_carga_ia, confirmar_mapeo_ia, iniciar_carga_ia
from app.api.institucion.views import InstitucionViewSet
from app.api.panel.views import PanelSeguimientoView
from app.api.proyecto.views import ProyectoViewSet
from app.api.reglas.views import (
    aplicar_regla_autollenado, deshacer_lote_autollenado, detalle_regla_autollenado,
    parametros_regla_autollenado, previsualizar_regla_autollenado, reglas_autollenado,
)
from app.api.reportador.views import ReportadorViewSet
from app.api.reportes.views import (
    biomasa_por_taxon, biomasa_produccion, cos_por_profundidad, mom_tendencia,
)
from app.api.usuario.views import (
    RolUsuarioViewSet, SolicitudAccesoFuenteDatosViewSet, SolicitudNivelViewSet, UsuarioViewSet,
)

router = DefaultRouter()
router.register("api/fuentes-datos-crud", FuenteDatosViewSet, basename="fuentes-datos-crud")
router.register("api/proyectos", ProyectoViewSet, basename="proyectos")
router.register("api/usuarios", UsuarioViewSet, basename="usuarios")
router.register("api/roles-usuario", RolUsuarioViewSet, basename="roles-usuario")
router.register("api/solicitudes-nivel", SolicitudNivelViewSet, basename="solicitudes-nivel")
router.register(
    "api/solicitudes-acceso-fuente", SolicitudAccesoFuenteDatosViewSet, basename="solicitudes-acceso-fuente",
)
router.register("api/responsables", ReportadorViewSet, basename="responsables")
router.register("api/instituciones", InstitucionViewSet, basename="instituciones")

urlpatterns = [
    path("", DashboardView.as_view(), name="dashboard"),
    path("visualizador/", VisualizerView.as_view(), name="visualizer"),
    path("modelo-datos/", DataModelView.as_view(), name="data-model"),
    path("api/chart-data/", chart_data, name="chart-data"),
    path("api/auth/login/", LoginView.as_view(), name="auth-login"),
    path("api/auth/registro/", RegistroView.as_view(), name="auth-registro"),
    path("api/auth/logout/", LogoutView.as_view(), name="auth-logout"),
    path("api/auth/me/", MeView.as_view(), name="auth-me"),
    path("api/auth/forgot-password/", ForgotPasswordView.as_view(), name="auth-forgot-password"),
    path("api/auth/reset-password/", ResetPasswordView.as_view(), name="auth-reset-password"),
    path("api/panel-seguimiento/", PanelSeguimientoView.as_view(), name="panel-seguimiento"),
    path("api/fuentes-datos/", fuentes_datos_api, name="fuentes-datos-api"),
    path("api/fuentes-datos/crear/", FuenteDatosViewSet.as_view({"post": "create"}), name="fuentes-datos-crear"),
    path("api/fuentes-datos/<int:fuente_id>/upload/", upload_archivo, name="fuentes-datos-upload"),
    path("api/fuentes-datos/<int:fuente_id>/importar-torre/", importar_torre, name="fuentes-datos-importar-torre"),
    path("api/fuentes-datos/<int:fuente_id>/archivo/", archivo_fuente, name="fuentes-datos-archivo"),
    path("api/proyectos/crear/", ProyectoViewSet.as_view({"post": "create"}), name="proyectos-crear"),
    path("api/responsables/crear/", ReportadorViewSet.as_view({"post": "create"}), name="responsables-crear"),
    path("api/etl/campos-destino/", campos_destino, name="etl-campos-destino"),
    path("api/etl/fk-choices/", fk_choices_view, name="etl-fk-choices"),
    path("api/etl/regex-sugerido/", regex_sugerido, name="etl-regex-sugerido"),
    path("api/etl/verificar-existencia/", verificar_existencia, name="etl-verificar-existencia"),
    path("api/etl/plantilla/", plantilla_vacia, name="etl-plantilla-vacia"),
    path("api/etl/plantilla/detalle/", plantilla_detalle, name="etl-plantilla-detalle"),
    path("api/ia-carga/subir/", iniciar_carga_ia, name="ia-carga-subir"),
    path("api/ia-carga/<int:carga_id>/", columnas_carga_ia, name="ia-carga-columnas"),
    path("api/ia-carga/<int:carga_id>/confirmar/", confirmar_mapeo_ia, name="ia-carga-confirmar"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/mapeo/", mapeo_carga, name="mapeo-carga"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/mapeo-automatico/", mapeo_automatico, name="mapeo-automatico"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/validar/", validar_carga, name="validar-carga"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/previsualizar/", previsualizar_carga, name="previsualizar-carga"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/importar/", importar_carga, name="importar-carga"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/importar/estado/", estado_importacion, name="estado-importacion"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/bronce/procesar/", procesar_bronce, name="procesar-bronce"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/bronce/celda/", editar_celda_bronce, name="editar-celda-bronce"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/bronce/valores-columna/", valores_columna_bronce, name="valores-columna-bronce"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/bronce/puntos-geograficos/", puntos_geograficos_bronce, name="puntos-geograficos-bronce"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/bronce/columna/valores-invalidos/", valores_invalidos_columna_bronce, name="valores-invalidos-columna-bronce"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/bronce/columna/corregir-masivo/", corregir_columna_bronce_masivo, name="corregir-columna-bronce-masivo"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/bronce/columna/remapear-regex/", remapear_columna_regex_bronce, name="remapear-columna-regex-bronce"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/bronce/columna/estrategia-invalido/", cambiar_estrategia_invalido_columna_bronce, name="estrategia-invalido-columna-bronce"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/bronce/exportar/", exportar_bronce, name="exportar-bronce"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/bronce/", listar_bronce, name="listar-bronce"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/datos/", datos_carga, name="datos-carga"),
    path("api/fuentes-datos/<int:fuente_id>/carga/<int:carga_id>/exportar/", exportar_carga, name="exportar-carga"),
    path("api/proyectos/<int:proyecto_id>/datos/", datos_proyecto, name="datos-proyecto"),
    path("api/proyectos/<int:proyecto_id>/exportar/", exportar_proyecto, name="exportar-proyecto"),
    path("api/reglas-autollenado/", reglas_autollenado, name="reglas-autollenado"),
    path("api/reglas-autollenado/<str:codigo>/", detalle_regla_autollenado, name="reglas-autollenado-detalle"),
    path("api/reglas-autollenado/<str:codigo>/parametros/", parametros_regla_autollenado, name="reglas-autollenado-parametros"),
    path("api/reglas-autollenado/<str:codigo>/previsualizar/", previsualizar_regla_autollenado, name="reglas-autollenado-previsualizar"),
    path("api/reglas-autollenado/<str:codigo>/aplicar/", aplicar_regla_autollenado, name="reglas-autollenado-aplicar"),
    path("api/reglas-autollenado/lotes/<uuid:lote_id>/deshacer/", deshacer_lote_autollenado, name="reglas-autollenado-deshacer"),
    path("api/geo/sitios/", sitios_geojson, name="geo-sitios"),
    path("api/geo/series/", series_co2, name="geo-series"),
    path("api/geo/series-torre/", series_torre, name="geo-series-torre"),
    path("api/geo/resumen/", resumen_geografico, name="geo-resumen"),
    path("api/geo/resumen-categorico/", resumen_categorico, name="geo-resumen-categorico"),
    path("api/geo/tendencia-instalacion/", tendencia_instalacion, name="geo-tendencia-instalacion"),
    path("api/reportes/biomasa/", biomasa_por_taxon, name="reportes-biomasa"),
    path("api/reportes/biomasa/produccion/", biomasa_produccion, name="reportes-biomasa-produccion"),
    path("api/reportes/cos/", cos_por_profundidad, name="reportes-cos"),
    path("api/reportes/mom/", mom_tendencia, name="reportes-mom"),
    path("", include(router.urls)),
]
