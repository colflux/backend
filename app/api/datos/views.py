from django.db.models import Count
from django.http import JsonResponse
from rest_framework.authentication import TokenAuthentication
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from app.api.base import DataPortalModelViewSet
from app.api.datos.serializers import FuenteDatosSerializer, HistorialFuenteDatosSerializer
from app.api.permisos import EscrituraFuenteDatosRequiereJurisdiccion
from app.api.proyecto.serializers import ProyectoResumenSerializer
from app.models import CargaArchivo, FilaBronce, FuenteDatos, HistorialFuenteDatos, Proyecto, Usuario


class FuenteDatosViewSet(DataPortalModelViewSet):
    authentication_classes = [*DataPortalModelViewSet.authentication_classes, TokenAuthentication]
    permission_classes = [*DataPortalModelViewSet.permission_classes, EscrituraFuenteDatosRequiereJurisdiccion]
    queryset = FuenteDatos.objects.select_related("proyecto", "reportador", "institucion", "revisor")
    serializer_class = FuenteDatosSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        proyecto_id = self.request.query_params.get("proyecto")
        if proyecto_id:
            qs = qs.filter(proyecto_id=proyecto_id)
        return qs

    def perform_create(self, serializer):
        # El responsable ya no se elige a mano en el formulario: es quien
        # está autenticado (decisión de equipo, 2026-11-02). La entidad sí
        # se puede elegir, pero si no se manda queda la del usuario.
        usuario = getattr(self.request.user, "usuario", None)
        institucion = serializer.validated_data.get("institucion") or getattr(usuario, "institucion", None)
        serializer.save(reportador=usuario, institucion=institucion)

    def perform_update(self, serializer):
        if serializer.instance.estado == "completo":
            raise ValidationError("Esta fuente ya tiene datos cargados: no se puede editar.")
        super().perform_update(serializer)

    def _usuario_actual(self):
        usuario = getattr(self.request.user, "usuario", None)
        if usuario is None:
            raise PermissionDenied("Esta cuenta no tiene un usuario asociado.")
        return usuario

    @action(detail=True, methods=["get"])
    def reporte(self, request, pk=None):
        """Agregados para la pestaña "Reporte General": totales de la fuente, por hoja y por estado."""
        fuente = self.get_object()
        cargas = fuente.cargas.all()
        filas = FilaBronce.objects.filter(carga__fuente=fuente)

        por_hoja = filas.values("hoja").annotate(total=Count("id")).order_by("-total")
        por_estado = filas.values("estado").annotate(total=Count("id")).order_by("-total")
        ultima_carga = cargas.order_by("-created_at").first()

        return Response({
            "total_cargas": cargas.count(),
            "total_filas": filas.count(),
            "filas_por_hoja": [{"hoja": f["hoja"], "total": f["total"]} for f in por_hoja],
            "filas_por_estado": [{"estado": f["estado"], "total": f["total"]} for f in por_estado],
            "fecha_primera_carga": cargas.order_by("created_at").values_list("created_at", flat=True).first(),
            "fecha_ultima_carga": ultima_carga.created_at if ultima_carga else None,
        })

    @action(detail=True, methods=["get"])
    def historial(self, request, pk=None):
        fuente = self.get_object()
        entradas = fuente.historial.select_related("usuario")[:200]
        return Response(HistorialFuenteDatosSerializer(entradas, many=True).data)

    @action(detail=True, methods=["post"])
    def asignar_revisor(self, request, pk=None):
        """Asigna/quita el revisor de la fuente, sin pasar por el bloqueo de `perform_update`
        (una fuente ya "completo" igual puede necesitar revisor)."""
        fuente = self.get_object()
        usuario_actual = self._usuario_actual()
        if not usuario_actual.puede_gestionar_fuente(fuente):
            raise PermissionDenied("No puedes administrar esta fuente de datos.")

        revisor_id = request.data.get("revisor_id")
        revisor_anterior = fuente.revisor
        if revisor_id in (None, "", "null"):
            fuente.revisor = None
        else:
            try:
                fuente.revisor = Usuario.objects.get(pk=revisor_id)
            except Usuario.DoesNotExist:
                raise ValidationError({"revisor_id": "Usuario no encontrado."})
        fuente.save(update_fields=["revisor", "updated_at"])

        if fuente.revisor_id != (revisor_anterior.id if revisor_anterior else None):
            detalle = f"{revisor_anterior.nombre if revisor_anterior else 'sin revisor'} → " \
                      f"{fuente.revisor.nombre if fuente.revisor else 'sin revisor'}"
            HistorialFuenteDatos.objects.create(
                fuente_datos=fuente, usuario=usuario_actual, accion="Cambio de revisor", detalle=detalle,
            )

        return Response(FuenteDatosSerializer(fuente).data)


def fuentes_datos_api(request):
    """Listado de fuentes de datos. "ultima_carga_importada_id" y
    "carga_bronce_pendiente_id" se resuelven acá en bloque (2 queries para
    todas las fuentes) en vez de dejar que el serializer las resuelva una
    por una (N+1): con la base remota en RDS, cada query paga ~100-150ms de
    round-trip, así que 2*N queries secuenciales (ej. ~30 con 14 fuentes)
    se sentían como varios segundos de carga."""
    proyecto_id = request.GET.get("proyecto")
    qs = FuenteDatos.objects.select_related("proyecto", "reportador", "institucion")
    if proyecto_id:
        qs = qs.filter(proyecto_id=proyecto_id)

    fuente_ids = list(qs.values_list("id", flat=True))

    ultima_importada_por_fuente = {
        fila["fuente_id"]: fila["id"]
        for fila in (
            CargaArchivo.objects.filter(fuente_id__in=fuente_ids, estado="importado")
            .order_by("fuente_id", "-created_at")
            .distinct("fuente_id")
            .values("fuente_id", "id")
        )
    }
    bronce_pendiente_por_fuente = {
        fila["fuente_id"]: fila["id"]
        for fila in (
            CargaArchivo.objects.filter(
                fuente_id__in=fuente_ids, filas_bronce__estado__in=["pendiente", "valido", "invalido"],
            )
            .order_by("fuente_id", "-created_at")
            .distinct("fuente_id")
            .values("fuente_id", "id")
        )
    }
    bronce_completa_por_fuente = {
        fila["fuente_id"]: fila["id"]
        for fila in (
            CargaArchivo.objects.filter(fuente_id__in=fuente_ids, filas_bronce__isnull=False)
            .exclude(filas_bronce__estado__in=["pendiente", "valido", "invalido"])
            .order_by("fuente_id", "-created_at")
            .distinct("fuente_id")
            .values("fuente_id", "id")
        )
    }

    fuentes = FuenteDatosSerializer(
        qs,
        many=True,
        context={
            "ultima_carga_importada_por_fuente": ultima_importada_por_fuente,
            "carga_bronce_pendiente_por_fuente": bronce_pendiente_por_fuente,
            "carga_bronce_completa_por_fuente": bronce_completa_por_fuente,
        },
    ).data
    proyectos = ProyectoResumenSerializer(Proyecto.objects.all(), many=True).data

    return JsonResponse({"fuentes": fuentes, "proyectos": proyectos}, json_dumps_params={"ensure_ascii": False})
