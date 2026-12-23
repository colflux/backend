from django.db.models import Q

from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from app.models import FuenteDatos, Usuario


class PanelSeguimientoView(APIView):
    """Panel para `admin`/`super_admin`: por cada usuario de su jurisdicción, qué
    `FuenteDatos` subió y en qué estado está cada una.

    Jurisdicción de un `admin`: usuarios de su propia institución, más los
    reportadores de fuentes donde tiene un `PermisoFuenteDatos` otorgado.
    Un `super_admin` ve todo, sin filtro.
    """

    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        usuario = getattr(request.user, "usuario", None)
        if usuario is None or not usuario.tiene_nivel("admin"):
            raise PermissionDenied("Solo un administrador puede ver este panel.")

        fuentes_qs = FuenteDatos.objects.select_related("reportador", "institucion")
        if not usuario.tiene_nivel("super_admin"):
            fuentes_qs = fuentes_qs.filter(
                Q(institucion=usuario.institucion) | Q(permisos_otorgados__usuario=usuario)
            ).distinct()

        por_usuario = {}
        for fuente in fuentes_qs.order_by("reportador__nombre", "nombre"):
            if fuente.reportador is None:
                continue
            entrada = por_usuario.setdefault(
                fuente.reportador_id,
                {
                    "usuario_id": fuente.reportador_id,
                    "usuario_nombre": fuente.reportador.nombre,
                    "institucion_nombre": fuente.reportador.institucion.nombre if fuente.reportador.institucion_id else None,
                    "fuentes": [],
                },
            )
            entrada["fuentes"].append({
                "id": fuente.id,
                "nombre": fuente.nombre,
                "estado": fuente.estado,
                "estado_label": fuente.get_estado_display(),
                "institucion_nombre": fuente.institucion.nombre if fuente.institucion_id else None,
            })

        return Response({"usuarios": list(por_usuario.values())})
