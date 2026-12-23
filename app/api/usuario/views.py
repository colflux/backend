from django.db.models import Q

from rest_framework import mixins, status, viewsets
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response

from app.api.base import DataPortalModelViewSet
from app.api.permisos import EscrituraRequiereAdmin
from app.api.usuario.serializers import (
    RolUsuarioSerializer, SolicitudAccesoFuenteDatosSerializer, SolicitudNivelSerializer, UsuarioSerializer,
)
from app.models import PermisoFuenteDatos, RolUsuario, SolicitudAccesoFuenteDatos, SolicitudNivel, Usuario


class BloquearPasswordAnonima(BasePermission):
    """Exige sesión autenticada para crear o cambiar la contraseña de acceso de un Usuario.

    El resto de operaciones de UsuarioViewSet sigue abierto (AllowAny,
    heredado de DataPortalModelViewSet) — solo se restringe el campo
    `password`, que es lo único que habilita loguearse como ese usuario.
    """

    def has_permission(self, request, view):
        if request.data.get("password"):
            return bool(request.user and request.user.is_authenticated)
        return True


class UsuarioViewSet(DataPortalModelViewSet):
    authentication_classes = [*DataPortalModelViewSet.authentication_classes, TokenAuthentication]
    permission_classes = [*DataPortalModelViewSet.permission_classes, BloquearPasswordAnonima, EscrituraRequiereAdmin]
    queryset = Usuario.objects.select_related("institucion")
    serializer_class = UsuarioSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        usuario = getattr(self.request.user, "usuario", None)
        if usuario is not None and usuario.nivel == "admin":
            return queryset.filter(institucion=usuario.institucion).exclude(nivel="super_admin")
        return queryset

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()
        output = self.get_serializer(instance)
        response_status = status.HTTP_201_CREATED if getattr(serializer, "created", True) else status.HTTP_200_OK
        data = {**output.data, "created": getattr(serializer, "created", True)}
        return Response(data, status=response_status)


class ReportadorViewSet(UsuarioViewSet):
    def get_queryset(self):
        return super().get_queryset().filter(nivel__in=["reportador", "admin"])


class RolUsuarioViewSet(DataPortalModelViewSet):
    authentication_classes = [*DataPortalModelViewSet.authentication_classes, TokenAuthentication]
    permission_classes = [*DataPortalModelViewSet.permission_classes, EscrituraRequiereAdmin]
    queryset = RolUsuario.objects.all()
    serializer_class = RolUsuarioSerializer


class SolicitudNivelViewSet(
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """Solicitudes de un usuario para subir su nivel de acceso, revisadas por un admin.

    Cualquier usuario autenticado crea y ve sus propias solicitudes; solo un
    admin ve todas y puede resolverlas (cambiar `estado`), lo que además
    actualiza `Usuario.nivel` si queda `aprobada`. No hay `destroy`: una
    solicitud resuelta queda como historial.
    """

    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]
    serializer_class = SolicitudNivelSerializer

    def _usuario_actual(self):
        usuario = getattr(self.request.user, "usuario", None)
        if usuario is None:
            raise PermissionDenied("Esta cuenta no tiene un usuario asociado.")
        return usuario

    def get_queryset(self):
        usuario = self._usuario_actual()
        queryset = SolicitudNivel.objects.select_related("usuario", "resuelta_por")
        if usuario.tiene_nivel("admin"):
            return queryset
        return queryset.filter(usuario=usuario)

    def perform_create(self, serializer):
        usuario = self._usuario_actual()
        if SolicitudNivel.objects.filter(usuario=usuario, estado="pendiente").exists():
            raise ValidationError("Ya tienes una solicitud pendiente de resolver.")
        nivel_solicitado = serializer.validated_data.get("nivel_solicitado")
        if usuario.tiene_nivel(nivel_solicitado):
            raise ValidationError({"nivel_solicitado": "Ese nivel no es superior al que ya tienes."})
        serializer.save(usuario=usuario, estado="pendiente")

    def perform_update(self, serializer):
        usuario = self._usuario_actual()
        if not usuario.tiene_nivel("admin"):
            raise PermissionDenied("Solo un administrador puede resolver solicitudes.")
        instancia = serializer.instance
        if instancia.nivel_solicitado == "super_admin" and not usuario.tiene_nivel("super_admin"):
            raise PermissionDenied("Solo un super administrador puede resolver una solicitud de ese nivel.")
        instancia = serializer.save(resuelta_por=usuario)
        if instancia.estado == "aprobada":
            instancia.usuario.nivel = instancia.nivel_solicitado
            instancia.usuario.save(update_fields=["nivel", "updated_at"])


class SolicitudAccesoFuenteDatosViewSet(
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """Solicitudes de un admin para ser editor de una `FuenteDatos` de otra institución.

    Solo un `admin`/`super_admin` puede crear solicitudes. Las resuelve el
    admin de la institución dueña de la fuente, o un super_admin —
    aprobarla crea el `PermisoFuenteDatos` correspondiente.
    """

    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]
    serializer_class = SolicitudAccesoFuenteDatosSerializer

    def _usuario_actual(self):
        usuario = getattr(self.request.user, "usuario", None)
        if usuario is None:
            raise PermissionDenied("Esta cuenta no tiene un usuario asociado.")
        return usuario

    def get_queryset(self):
        usuario = self._usuario_actual()
        queryset = SolicitudAccesoFuenteDatos.objects.select_related(
            "solicitante", "resuelta_por", "fuente_datos__institucion",
        )
        if usuario.tiene_nivel("super_admin"):
            return queryset
        return queryset.filter(
            Q(solicitante=usuario) | Q(fuente_datos__institucion=usuario.institucion)
        )

    def perform_create(self, serializer):
        usuario = self._usuario_actual()
        if not usuario.tiene_nivel("admin"):
            raise PermissionDenied("Solo un administrador puede pedir acceso a una fuente de otra institución.")
        fuente = serializer.validated_data["fuente_datos"]
        if fuente.institucion_id and fuente.institucion_id == usuario.institucion_id:
            raise ValidationError({"fuente_datos": "Esta fuente ya es de tu propia institución."})
        if usuario.puede_gestionar_fuente(fuente):
            raise ValidationError({"fuente_datos": "Ya tienes acceso de editor sobre esta fuente."})
        if SolicitudAccesoFuenteDatos.objects.filter(
            solicitante=usuario, fuente_datos=fuente, estado="pendiente",
        ).exists():
            raise ValidationError("Ya tienes una solicitud pendiente sobre esta fuente.")
        serializer.save(solicitante=usuario, estado="pendiente")

    def perform_update(self, serializer):
        usuario = self._usuario_actual()
        instancia = serializer.instance
        es_admin_dueno = (
            usuario.tiene_nivel("admin")
            and instancia.fuente_datos.institucion_id == usuario.institucion_id
        )
        if not (usuario.tiene_nivel("super_admin") or es_admin_dueno):
            raise PermissionDenied("Solo el admin de la institución dueña de la fuente puede resolver esta solicitud.")
        instancia = serializer.save(resuelta_por=usuario)
        if instancia.estado == "aprobada":
            PermisoFuenteDatos.objects.get_or_create(
                usuario=instancia.solicitante, fuente_datos=instancia.fuente_datos,
            )
