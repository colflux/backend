from rest_framework import serializers

from app.api.institucion.serializers import InstitucionSerializer
from app.api.proyecto.serializers import ProyectoResumenSerializer
from app.models import FuenteDatos, HistorialFuenteDatos, Institucion, Proyecto, Usuario


class HistorialFuenteDatosSerializer(serializers.ModelSerializer):
    usuario_nombre = serializers.CharField(source="usuario.nombre", default="", read_only=True)

    class Meta:
        model = HistorialFuenteDatos
        fields = ["id", "accion", "detalle", "usuario_nombre", "created_at"]


class FuenteDatosSerializer(serializers.ModelSerializer):
    proyecto = ProyectoResumenSerializer(read_only=True)
    proyecto_id = serializers.PrimaryKeyRelatedField(
        queryset=Proyecto.objects.all(),
        source="proyecto",
        write_only=True,
        required=False,
        allow_null=True,
    )
    institucion = InstitucionSerializer(read_only=True)
    institucion_id = serializers.PrimaryKeyRelatedField(
        queryset=Institucion.objects.all(),
        source="institucion",
        write_only=True,
        required=False,
        allow_null=True,
    )
    responsable = serializers.CharField(read_only=True)
    responsable_id = serializers.PrimaryKeyRelatedField(read_only=True, source="reportador")
    responsable_id_write = serializers.PrimaryKeyRelatedField(
        queryset=Usuario.objects.filter(nivel__in=["reportador", "admin"]),
        source="reportador",
        write_only=True,
        required=False,
        allow_null=True,
    )
    revisor_nombre = serializers.CharField(source="revisor.nombre", default="", read_only=True)
    revisor_id = serializers.PrimaryKeyRelatedField(
        queryset=Usuario.objects.all(), source="revisor", required=False, allow_null=True,
    )
    metodologia_label = serializers.CharField(source="get_metodologia_display", read_only=True)
    tipo_label = serializers.CharField(source="get_tipo_display", read_only=True)
    estado_label = serializers.CharField(source="get_estado_display", read_only=True)
    fecha_datos = serializers.DateField(source="fecha_recepcion", read_only=True)
    sitio = serializers.SerializerMethodField()
    ultima_carga_importada_id = serializers.SerializerMethodField()
    carga_bronce_pendiente_id = serializers.SerializerMethodField()
    carga_bronce_completa_id = serializers.SerializerMethodField()

    class Meta:
        model = FuenteDatos
        fields = [
            "id",
            "nombre",
            "descripcion",
            "metodologia",
            "metodologia_label",
            "tipo",
            "tipo_label",
            "url",
            "estado",
            "estado_label",
            "responsable",
            "responsable_id",
            "responsable_id_write",
            "proyecto",
            "proyecto_id",
            "institucion",
            "institucion_id",
            "revisor_nombre",
            "revisor_id",
            "sitio",
            "fecha_datos",
            "notas",
            "created_at",
            "ultima_carga_importada_id",
            "carga_bronce_pendiente_id",
            "carga_bronce_completa_id",
        ]
        read_only_fields = ["created_at"]

    def get_sitio(self, obj):
        return None

    def get_ultima_carga_importada_id(self, obj):
        # Si la vista (fuentes_datos_api) ya resolvió esto en bloque para
        # todas las fuentes del listado, usar ese mapa -evita una query por
        # fuente (N+1), costosa con la base remota en RDS-. Si no vino en el
        # context (ej. serialización de un solo objeto en el CRUD), cae al
        # query original de a uno.
        mapa = self.context.get("ultima_carga_importada_por_fuente")
        if mapa is not None:
            return mapa.get(obj.id)
        carga = obj.cargas.filter(estado="importado").order_by("-created_at").first()
        return carga.pk if carga else None

    def get_carga_bronce_pendiente_id(self, obj):
        # Carga ya cargada completa a la capa bronce (ver
        # tasks/inprogress/rediseno-carga-flujos-co2-staging-bronce.md en el
        # repo `context`) con filas que todavía no se promovieron al modelo
        # estructurado: para esto no hace falta re-analizar el archivo, solo
        # ir directo a la vista de validación. Mismo criterio de "mapa
        # precalculado en el context" que get_ultima_carga_importada_id.
        mapa = self.context.get("carga_bronce_pendiente_por_fuente")
        if mapa is not None:
            return mapa.get(obj.id)
        carga = (
            obj.cargas.filter(filas_bronce__estado__in=["pendiente", "valido", "invalido"])
            .order_by("-created_at")
            .distinct()
            .first()
        )
        return carga.pk if carga else None

    def get_carga_bronce_completa_id(self, obj):
        # Carga de bronce donde el 100% de las filas ya se promovieron (sin
        # ninguna pendiente/valida/invalida), pero que todavía NO pasó por el
        # paso -futuro, no construido todavía- de promoción a la capa
        # "silver": deliberadamente NO se trata como `ultima_carga_importada_id`
        # (eso implicaría usar el mismo ícono/vista que el flujo clásico
        # terminado). Solo sirve para que el frontend muestre un badge propio
        # "Bronce completo", distinto de "pendiente" y de "completo".
        mapa = self.context.get("carga_bronce_completa_por_fuente")
        if mapa is not None:
            return mapa.get(obj.id)
        carga = (
            obj.cargas.filter(filas_bronce__isnull=False)
            .exclude(filas_bronce__estado__in=["pendiente", "valido", "invalido"])
            .order_by("-created_at")
            .distinct()
            .first()
        )
        return carga.pk if carga else None

    def create(self, validated_data):
        return super().create(validated_data)

    def update(self, instance, validated_data):
        return super().update(instance, validated_data)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["responsable"] = instance.reportador.nombre if instance.reportador else ""
        return data
