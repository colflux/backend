import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from .base import TimestampedModel


class RolUsuario(TimestampedModel):
    """Catálogo de roles que puede tener un usuario (coordinador, investigador, técnico, …)."""

    codigo = models.CharField("código", max_length=80, unique=True)
    nombre = models.CharField("nombre", max_length=120)

    class Meta:
        verbose_name = "rol de usuario"
        verbose_name_plural = "roles de usuario"
        ordering = ["nombre"]

    def __str__(self):
        return self.nombre


class Usuario(TimestampedModel):
    """Persona vinculada a la red: datos de contacto, institución y nivel de acceso a la plataforma."""

    # Jerarquía en cascada: cada nivel incluye todo lo que puede hacer el
    # anterior. ciudadano = igual que un visitante sin cuenta (solo lectura
    # pública); investigador = además puede descargar datos; reportador =
    # además puede subir datos; admin = gestiona datos y usuarios de su
    # propia institución (ver `puede_gestionar_fuente`); super_admin =
    # acceso total, sin límite de institución.
    NIVELES_ACCESO = ("ciudadano", "investigador", "reportador", "admin", "super_admin")
    NIVEL_CHOICES = [
        ("ciudadano", "Ciudadano"),
        ("investigador", "Investigador"),
        ("reportador", "Reportador"),
        ("admin", "Administrador"),
        ("super_admin", "Super administrador"),
    ]

    nombre = models.CharField("nombre", max_length=255)
    cargo = models.CharField("cargo", max_length=255, blank=True)
    correo_institucional = models.EmailField("correo institucional", blank=True)
    correo = models.EmailField("correo personal", blank=True)
    institucion = models.ForeignKey(
        "app.Institucion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="usuarios",
        verbose_name="institución",
    )
    nivel = models.CharField(
        "nivel de acceso", max_length=20, choices=NIVEL_CHOICES, default="ciudadano",
    )
    auth_user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="usuario",
        verbose_name="cuenta de acceso",
    )

    class Meta:
        verbose_name = "usuario"
        verbose_name_plural = "usuarios"
        ordering = ["nombre"]

    def __str__(self):
        return self.nombre

    def tiene_nivel(self, minimo):
        """True si este usuario tiene al menos el nivel `minimo` en la cascada."""
        return self.NIVELES_ACCESO.index(self.nivel) >= self.NIVELES_ACCESO.index(minimo)

    def puede_gestionar_fuente(self, fuente):
        """True si este usuario puede editar/eliminar esta `FuenteDatos` puntual.

        super_admin: siempre. admin: si la fuente es de su propia
        institución, o si tiene un `PermisoFuenteDatos` otorgado sobre ella.
        Por debajo de `admin` no aplica scope por institución (se maneja con
        `tiene_nivel`, igual que hoy).
        """
        if self.tiene_nivel("super_admin"):
            return True
        if not self.tiene_nivel("admin"):
            return True
        if fuente.institucion_id and fuente.institucion_id == self.institucion_id:
            return True
        return self.permisos_fuentes_datos.filter(fuente_datos=fuente).exists()


class PasswordResetToken(TimestampedModel):
    """Token de un solo uso para el flujo self-service de "olvidé mi contraseña".

    Reemplaza el reseteo manual por SSH (`manage.py changepassword`) que se
    usaba antes en producción.
    """

    auth_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="password_reset_tokens",
        verbose_name="cuenta de acceso",
    )
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    expira_en = models.DateTimeField("expira en")
    usado = models.BooleanField("usado", default=False)

    class Meta:
        verbose_name = "token de recuperación de contraseña"
        verbose_name_plural = "tokens de recuperación de contraseña"
        ordering = ["-created_at"]

    def esta_vigente(self):
        return not self.usado and timezone.now() < self.expira_en


class SolicitudNivel(TimestampedModel):
    """Pedido de un usuario para subir su nivel de acceso, que un admin aprueba o rechaza.

    Aprobarla actualiza `Usuario.nivel` al nivel solicitado; rechazarla solo
    cambia el estado. Un usuario solo puede tener una solicitud `pendiente`
    a la vez (se valida en la vista, no acá).
    """

    NIVELES_SOLICITABLES = [n for n in Usuario.NIVELES_ACCESO if n != "ciudadano"]
    NIVEL_CHOICES = [c for c in Usuario.NIVEL_CHOICES if c[0] != "ciudadano"]
    ESTADO_CHOICES = [
        ("pendiente", "Pendiente"),
        ("aprobada", "Aprobada"),
        ("rechazada", "Rechazada"),
    ]

    usuario = models.ForeignKey(
        Usuario, on_delete=models.CASCADE, related_name="solicitudes_nivel", verbose_name="usuario",
    )
    nivel_solicitado = models.CharField("nivel solicitado", max_length=20, choices=NIVEL_CHOICES)
    motivo = models.TextField("motivo", blank=True)
    estado = models.CharField("estado", max_length=20, choices=ESTADO_CHOICES, default="pendiente")
    resuelta_por = models.ForeignKey(
        Usuario,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="solicitudes_resueltas",
        verbose_name="resuelta por",
    )

    class Meta:
        verbose_name = "solicitud de nivel"
        verbose_name_plural = "solicitudes de nivel"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.usuario.nombre} → {self.nivel_solicitado} ({self.estado})"


class FuenteDatos(TimestampedModel):
    """Fuente de datos reportada a un proyecto (archivo Excel/CSV, shapefile, API, …) y su estado de procesamiento."""

    TIPO_CHOICES = [
        ("excel", "Excel (.xlsx / .xls)"),
        ("csv", "CSV"),
        ("shapefile", "Shapefile (.shp)"),
        ("geojson", "GeoJSON"),
        ("api", "API externa"),
        ("base_de_datos", "Base de datos"),
        ("otro", "Otro"),
    ]
    ESTADO_CHOICES = [
        ("pendiente", "Pendiente — sin procesar"),
        ("en_proceso", "En proceso"),
        ("completo", "Completo"),
        ("con_errores", "Con errores"),
    ]
    # Mismas 4 metodologías de primer nivel que las cards de la vista
    # Reportar (frontend/src/pages/Participacion.tsx) — decisión de equipo,
    # 2026-11-02.
    METODOLOGIA_CHOICES = [
        ("flujos", "Flujos (CO2/CH4)"),
        ("cos", "Carbono Orgánico del Suelo (COS)"),
        ("biomasa", "Biomasa"),
        ("mom", "Materia Orgánica Muerta (MOM)"),
    ]

    proyecto = models.ForeignKey(
        "app.Proyecto", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="fuentes_datos", verbose_name="proyecto",
    )
    reportador = models.ForeignKey(
        Usuario, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="fuentes_datos", verbose_name="reportador",
    )
    institucion = models.ForeignKey(
        "app.Institucion", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="fuentes_datos", verbose_name="entidad",
    )
    revisor = models.ForeignKey(
        Usuario, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="fuentes_revisadas", verbose_name="revisor asignado",
        help_text="Usuario a cargo de revisar/validar los datos subidos a esta fuente.",
    )

    nombre = models.CharField("nombre", max_length=255)
    descripcion = models.TextField("descripción", blank=True)
    metodologia = models.CharField(
        "metodología", max_length=20, choices=METODOLOGIA_CHOICES, blank=True,
    )
    tipo = models.CharField("tipo", max_length=20, choices=TIPO_CHOICES, default="excel")
    url = models.CharField("enlace o ruta al archivo", max_length=2048, blank=True)
    estado = models.CharField("estado", max_length=20, choices=ESTADO_CHOICES, default="pendiente")
    fecha_recepcion = models.DateField("fecha de recepción", null=True, blank=True)
    notas = models.TextField("notas", blank=True)

    class Meta:
        verbose_name = "fuente de datos"
        verbose_name_plural = "fuentes de datos"
        ordering = ["proyecto", "nombre"]

    def __str__(self):
        return f"{self.nombre} ({self.get_tipo_display()})"


class HistorialFuenteDatos(TimestampedModel):
    """Bitácora de cambios administrativos sobre una `FuenteDatos` (pestaña "Administración").

    No reemplaza el detalle fila-por-fila de `FilaBronce`/`CeldaBronce` (eso
    ya es consultable en la vista tipo Excel); registra eventos de más alto
    nivel: cambio de revisor, de estado de la fuente, importación de una
    carga, etc.
    """

    fuente_datos = models.ForeignKey(
        FuenteDatos, on_delete=models.CASCADE, related_name="historial", verbose_name="fuente de datos",
    )
    usuario = models.ForeignKey(
        Usuario, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="acciones_sobre_fuentes", verbose_name="usuario que hizo el cambio",
    )
    accion = models.CharField("acción", max_length=255)
    detalle = models.TextField("detalle", blank=True)

    class Meta:
        verbose_name = "historial de fuente de datos"
        verbose_name_plural = "historial de fuentes de datos"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.fuente_datos.nombre} — {self.accion} ({self.created_at:%Y-%m-%d %H:%M})"


class PermisoFuenteDatos(TimestampedModel):
    """Permiso otorgado a un admin para gestionar una `FuenteDatos` que no es de su institución.

    Se crea al aprobar una `SolicitudAccesoFuenteDatos`. Persistente (no es
    de un solo uso) hasta que se borre explícitamente.
    """

    ROL_CHOICES = [("editor", "Editor")]

    usuario = models.ForeignKey(
        Usuario, on_delete=models.CASCADE, related_name="permisos_fuentes_datos", verbose_name="usuario",
    )
    fuente_datos = models.ForeignKey(
        FuenteDatos, on_delete=models.CASCADE, related_name="permisos_otorgados", verbose_name="fuente de datos",
    )
    rol = models.CharField("rol", max_length=20, choices=ROL_CHOICES, default="editor")

    class Meta:
        verbose_name = "permiso sobre fuente de datos"
        verbose_name_plural = "permisos sobre fuentes de datos"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["usuario", "fuente_datos"], name="unico_permiso_usuario_fuente"),
        ]

    def __str__(self):
        return f"{self.usuario.nombre} → {self.fuente_datos.nombre} ({self.rol})"


class SolicitudAccesoFuenteDatos(TimestampedModel):
    """Pedido de un admin para ser editor de una `FuenteDatos` que pertenece a otra institución.

    La resuelve el admin de la institución dueña de la fuente, o un
    super_admin. Aprobarla crea el `PermisoFuenteDatos` correspondiente;
    rechazarla solo cambia el estado.
    """

    ESTADO_CHOICES = [
        ("pendiente", "Pendiente"),
        ("aprobada", "Aprobada"),
        ("rechazada", "Rechazada"),
    ]

    solicitante = models.ForeignKey(
        Usuario, on_delete=models.CASCADE, related_name="solicitudes_acceso_fuente", verbose_name="solicitante",
    )
    fuente_datos = models.ForeignKey(
        FuenteDatos, on_delete=models.CASCADE, related_name="solicitudes_acceso", verbose_name="fuente de datos",
    )
    motivo = models.TextField("motivo", blank=True)
    estado = models.CharField("estado", max_length=20, choices=ESTADO_CHOICES, default="pendiente")
    resuelta_por = models.ForeignKey(
        Usuario,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="solicitudes_acceso_resueltas",
        verbose_name="resuelta por",
    )

    class Meta:
        verbose_name = "solicitud de acceso a fuente de datos"
        verbose_name_plural = "solicitudes de acceso a fuentes de datos"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.solicitante.nombre} → {self.fuente_datos.nombre} ({self.estado})"


class CargaArchivo(TimestampedModel):
    """Proceso ETL de carga de un archivo de una fuente de datos: inspección de columnas, mapeo, validación e importación."""

    ESTADO_CHOICES = [
        ("subido", "Archivo subido"),
        ("mapeado", "Mapeo definido"),
        ("validado", "Validación completada"),
        ("importado", "Importado a BD"),
    ]
    ORIGEN_MAPEO_CHOICES = [
        ("manual", "Mapeo manual (Gestión de Datos)"),
        ("ia_chat", "Mapeo propuesto por IA (formulario web)"),
    ]

    fuente = models.ForeignKey(
        FuenteDatos, on_delete=models.CASCADE,
        related_name="cargas", verbose_name="fuente de datos",
    )
    hoja_activa = models.CharField(
        "hoja activa", max_length=255, blank=True,
        help_text="Última hoja abierta en el asistente de mapeo. No es la única hoja de la carga — ver `hojas`.",
    )
    estado = models.CharField("estado", max_length=20, choices=ESTADO_CHOICES, default="subido")
    columnas_raw = models.JSONField(
        "columnas inspeccionadas", default=list,
        help_text="Snapshot de columnas de `hoja_activa`. Para todas las hojas ver `hojas`.",
    )
    total_filas = models.IntegerField("total de filas", default=0)
    hojas = models.JSONField(
        "hojas analizadas", default=dict, blank=True,
        help_text='Snapshot por hoja del archivo (excluye hojas de "diccionario de datos"): '
                   '{"CO2 (detalle)": {"columnas_raw": [...], "total_filas": 346}, ...}. '
                   'Permite mapear varias hojas del mismo archivo en un solo flujo, sin crear una carga por hoja.',
    )
    origen_mapeo = models.CharField(
        "origen del mapeo", max_length=20, choices=ORIGEN_MAPEO_CHOICES, default="manual",
        help_text="Quién propuso el mapeo de columnas: una persona (Gestión de Datos) o la IA (formulario web).",
    )
    validado_por = models.ForeignKey(
        Usuario, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="cargas_validadas", verbose_name="validado por",
        help_text="Persona del equipo que revisó y confirmó una carga con origen_mapeo=ia_chat.",
    )
    fecha_validacion = models.DateTimeField("fecha de validación", null=True, blank=True)
    pks_importados = models.JSONField(
        "pks creados/vinculados por esta carga", default=dict, blank=True,
        help_text='Acumula, por modelo, los pk que esta carga creó o reutilizó al importar. '
                   'Ej: {"SubmuestraGEI": [10, 11, 12]}. Permite mostrar solo los datos de esta carga en el panel de visualización.',
    )
    PROGRESO_CHOICES = [
        ("idle", "Sin iniciar"),
        ("en_progreso", "En progreso"),
        ("completado", "Completado"),
        ("error", "Error"),
    ]
    progreso_estado = models.CharField(
        "estado del progreso de importación", max_length=20, choices=PROGRESO_CHOICES, default="idle",
        help_text="Importar corre en un hilo en background (no hay worker separado); este campo permite "
                   "que el frontend haga polling del avance en vez de bloquear la petición HTTP.",
    )
    progreso_actual = models.IntegerField("progreso actual", default=0)
    progreso_total = models.IntegerField("progreso total", default=0)
    progreso_mensaje = models.CharField("mensaje de progreso", max_length=255, blank=True)
    progreso_resultado = models.JSONField(
        "resultado final de la importación", null=True, blank=True,
        help_text="Mismo shape que hoy devuelve el endpoint de importación de forma síncrona, "
                   "guardado aquí cuando progreso_estado pasa a completado/error.",
    )

    class Meta:
        verbose_name = "carga de archivo"
        verbose_name_plural = "cargas de archivos"
        ordering = ["-created_at"]

    def __str__(self):
        return f"Carga #{self.pk} — {self.fuente.nombre}"


class MapeoColumna(TimestampedModel):
    """Mapeo de una columna del archivo cargado hacia un campo del modelo destino, con su transformación."""

    # Duplica TipoMuestra.GAS_CHOICES (app/models/co2.py): co2.py importa
    # FuenteDatos desde este módulo, así que importar en sentido contrario
    # crearía un ciclo. Son 3 valores fijos del catálogo, no se espera que
    # cambien sin tocar ambos lugares.
    GAS_CHOICES_MAPEO = [
        ("CO2", "CO₂"),
        ("CH4", "CH₄"),
        ("N2O", "N₂O"),
    ]

    TRANSFORMACION_CHOICES = [
        ("directo", "Directo"),
        ("lookup", "Lookup / FK"),
        ("split", "Split"),
        ("fecha", "Parsear fecha"),
        ("regex", "Expresión regular"),
        ("escala", "Conversión de unidades (factor de escala)"),
        ("constante", "Valor constante"),
        ("ignorar", "Ignorar"),
    ]

    carga           = models.ForeignKey(
        CargaArchivo, on_delete=models.CASCADE,
        related_name="mapeos", verbose_name="carga",
    )
    hoja            = models.CharField(
        "hoja", max_length=255, blank=True,
        help_text="Hoja del archivo de la que viene columna_origen. Permite que una misma carga mapee varias "
                   "hojas del Excel (p. ej. Unidad Muestreo-Experimental, CO2 (detalle), Clima) a la vez.",
    )
    columna_origen  = models.CharField("columna origen", max_length=255)
    hoja_origen     = models.CharField(
        "hoja origen de la columna", max_length=255, blank=True,
        help_text="Si columna_origen viene de una hoja distinta a `hoja` (la hoja de contexto de este "
                   "mapeo, la que se está escribiendo), el nombre de esa otra hoja. Vacío = misma hoja. "
                   "Permite mapear un atributo de una sección usando una columna de otra hoja del mismo "
                   "archivo, cruzando filas por una clave común (ver _CLAVES_JOIN_HOJAS en etl/views.py).",
    )
    modelo_destino  = models.CharField("modelo destino", max_length=100, blank=True)
    campo_destino   = models.CharField("campo destino", max_length=100, blank=True)
    transformacion  = models.CharField(
        "transformación", max_length=20,
        choices=TRANSFORMACION_CHOICES, default="directo",
    )
    mapeo_valores   = models.JSONField(
        "mapeo de valores", default=dict, blank=True,
        help_text='Traduce valores de origen a choices del campo destino. Ej: {"Journal Article": "articulo_revista"}',
    )
    valor_constante = models.CharField(
        "valor constante", max_length=500, blank=True, default="",
        help_text="Valor fijo para todas las filas cuando la transformación es 'constante' (atributo sin columna en la fuente).",
    )
    regex_patron = models.CharField(
        "patrón regex", max_length=255, blank=True, default="",
        help_text="Expresión regular aplicada al valor de origen cuando la transformación es 'regex'. Si tiene un "
                   "grupo de captura se usa ese grupo; si no, se usa la coincidencia completa. Sin coincidencia, "
                   "el valor queda vacío. Ej: '^SWAMP_CO2_(.+?)_\\d+$' sobre 'SWAMP_CO2_S1_old_3' da 'S1_old'.",
    )
    regex_patrones_alternativos = models.JSONField(
        "patrones regex alternativos", default=list, blank=True,
        help_text="Lista de patrones regex adicionales, probados en orden cuando `regex_patron` no matchea un "
                   "valor. Cubre convenciones de nombres inconsistentes dentro de la misma columna origen (ej. "
                   "un subconjunto de códigos con menos segmentos que el resto). Mismo criterio de grupo de "
                   "captura que `regex_patron`.",
    )
    factor_escala = models.DecimalField(
        "factor de escala", max_digits=20, decimal_places=10, null=True, blank=True,
        help_text="Multiplica el valor de origen por este factor cuando la transformación es 'escala', para "
                   "convertir unidades sin depender de que el archivo fuente ya venga en la unidad del campo "
                   "destino (p. ej. 0.01 para pasar centímetros a metros). Solo aplica a campos numéricos.",
    )

    ESTRATEGIA_NULOS_CHOICES = [
        ("dejar_null", "Dejar vacío"),
        ("rellenar", "Rellenar hacia abajo"),
        ("manual", "Ingresar valor manual"),
        ("ignorar_fila", "Ignorar registros sin este valor"),
    ]
    estrategia_nulos = models.CharField(
        "estrategia para datos faltantes", max_length=20,
        choices=ESTRATEGIA_NULOS_CHOICES, default="dejar_null",
        help_text="Qué hacer con las filas donde esta columna viene vacía: dejarlas vacías, repetir hacia abajo el "
                   "último valor visto, usar un valor fijo, o no crear el registro para esas filas.",
    )

    ESTRATEGIA_INVALIDO_CHOICES = [
        ("bloquear", "Bloquear fila"),
        ("aceptar", "Aceptar y continuar"),
    ]
    estrategia_invalido = models.CharField(
        "estrategia para valores fuera de catálogo", max_length=20,
        choices=ESTRATEGIA_INVALIDO_CHOICES, default="bloquear",
        help_text="Qué hacer cuando esta columna tiene choices/FK y el valor de origen no matchea ninguna opción "
                   "permitida (error 'fuera_de_vocabulario'): bloquear la fila como antes, o aceptar el valor "
                   "crudo tal cual (se guarda igual en el campo destino, Django no lo valida a nivel de base de "
                   "datos) y seguir promoviendo el resto de la fila, dejando la celda marcada como advertencia "
                   "-no error- para corregir después sin perder el dato (ver CeldaBronce.advertencia).",
    )
    valor_relleno_manual = models.CharField(
        "valor manual para nulos", max_length=500, blank=True, default="",
        help_text="Valor usado para las filas vacías de esta columna cuando estrategia_nulos es 'manual'.",
    )
    tipo_cobertura = models.ForeignKey(
        "app.ClasificacionTipo", on_delete=models.PROTECT, null=True, blank=True,
        related_name="mapeos_columna", verbose_name="tipo de cobertura",
        help_text="Solo aplica cuando modelo_destino es 'CoberturaManual': etiqueta con qué sistema de "
                   "clasificación (CLC, IPCC, IGBP, …) se guarda el valor de esta columna, ya que una "
                   "unidad de muestreo puede tener varias filas de CoberturaManual (una por columna/sistema de origen).",
    )
    gas_fijo = models.CharField(
        "gas fijo", max_length=4, choices=GAS_CHOICES_MAPEO, blank=True,
        help_text="Solo aplica cuando modelo_destino es 'SubmuestraGEI' y campo_destino es 'valor': "
                   "fija a qué gas (CO₂, CH₄, N₂O) corresponde esta columna, para archivos que traen "
                   "el flujo de cada gas en su propia columna (formato ancho) en vez de una columna "
                   "'gas' + una columna 'valor' (formato largo). Cada columna con gas_fijo genera su "
                   "propio par MuestraGEI/SubmuestraGEI por fila.",
    )
    orden_dominancia = models.CharField(
        "orden de dominancia", max_length=12, choices=[("Primaria", "Primaria"), ("Secundaria", "Secundaria"), ("Terciaria", "Terciaria")],
        blank=True,
        help_text="Solo aplica cuando modelo_destino es 'CoberturaManual' y campo_destino es 'porcentaje': "
                   "fija a qué fila de CoberturaManual.orden_dominancia corresponde esta columna, para archivos "
                   "que traen el % de cobertura primaria/secundaria/terciaria en columnas separadas (ver "
                   "CoberturaManual.orden_dominancia).",
    )
    fuente_externa = models.ForeignKey(
        "app.FuenteExterna", on_delete=models.PROTECT, null=True, blank=True,
        related_name="mapeos_columna", verbose_name="fuente externa",
        help_text="Solo aplica cuando modelo_destino es 'ExposicionExterna' y campo_destino es 'distancia_m': "
                   "fija a qué FuenteExterna (drenaje, fuego, pastoreo, cultivo) corresponde esta columna, ya "
                   "que una unidad de muestreo puede tener varias filas de ExposicionExterna (una por fuente).",
    )

    class Meta:
        verbose_name = "mapeo de columna"
        verbose_name_plural = "mapeos de columnas"
        # Antes era único por (carga, columna_origen): una columna origen solo
        # podía alimentar un destino. Se amplía a la tupla completa para poder
        # mapear la misma columna a más de un modelo/campo (p. ej. una columna
        # "ID" que sirve como nombre de UnidadExperimental -vía regex- y,
        # completa, como nombre de UnidadMuestreo). Se agrega "hoja" porque dos
        # hojas distintas de la misma carga pueden tener una columna con el
        # mismo nombre (p. ej. "fecha" en CO2 y en Clima) mapeada a destinos
        # distintos.
        unique_together = [("carga", "hoja", "columna_origen", "modelo_destino", "campo_destino")]
        ordering = ["columna_origen"]

    def __str__(self):
        destino = f"{self.modelo_destino}.{self.campo_destino}" if self.modelo_destino else "ignorar"
        return f"{self.columna_origen} → {destino}"


class FilaBronce(TimestampedModel):
    """Una fila del archivo fuente, cargada literal (ver `CeldaBronce`) antes de validar/promover al modelo estructurado.

    Ver tasks/inprogress/rediseno-carga-flujos-co2-staging-bronce.md (context repo)
    para el diseño completo: por qué EAV en vez de JSON o columnas fijas.
    """

    ESTADO_CHOICES = [
        ("pendiente", "Pendiente de validar"),
        ("valido", "Válido — listo para promover"),
        ("invalido", "Con errores — necesita corrección"),
        ("promovido", "Promovido al modelo estructurado"),
    ]

    carga = models.ForeignKey(
        CargaArchivo, on_delete=models.CASCADE,
        related_name="filas_bronce", verbose_name="carga",
    )
    hoja = models.CharField(
        "hoja", max_length=255,
        help_text='Hoja de origen, ej. "Flujos Metadato" / "Flujos Dato".',
    )
    fila_idx = models.IntegerField(
        "posición en el archivo",
        help_text="Índice original de la fila en el archivo fuente, para orden y trazabilidad.",
    )
    estado = models.CharField("estado", max_length=20, choices=ESTADO_CHOICES, default="pendiente")
    promovido_a = models.JSONField(
        "modelos creados/reusados al promover", null=True, blank=True,
        help_text='Bookkeeping del resultado de la promoción, no dato de la fuente. '
                   'Ej: {"SubmuestraGEI": 123, "UnidadMuestreo": 45}.',
    )

    class Meta:
        verbose_name = "fila bronce"
        verbose_name_plural = "filas bronce"
        ordering = ["hoja", "fila_idx"]
        unique_together = [("carga", "hoja", "fila_idx")]

    def __str__(self):
        return f"Carga #{self.carga_id} — {self.hoja} fila {self.fila_idx} ({self.estado})"


class CeldaBronce(TimestampedModel):
    """Valor literal de una columna de una `FilaBronce`, con su error de validación si lo tiene.

    Una fila por celda (no por fila de Excel) para poder consultar/filtrar
    directo por columna (`CeldaBronce.objects.filter(columna=..., error__isnull=False)`)
    sin depender de JSON ni de un esquema fijo por plantilla.
    """

    fila = models.ForeignKey(
        FilaBronce, on_delete=models.CASCADE,
        related_name="celdas", verbose_name="fila",
    )
    columna = models.CharField(
        "columna", max_length=255, db_index=True,
        help_text="Encabezado literal del archivo, ej. 'hora_toma'.",
    )
    valor = models.TextField("valor", blank=True, null=True)
    error = models.TextField(
        "error de validación", blank=True, null=True,
        help_text="Mensaje de validación de esta celda, si lo tiene. Vacío = sin error.",
    )
    advertencia = models.TextField(
        "advertencia de validación", blank=True, null=True,
        help_text="Mensaje de validación NO bloqueante (ej. valor fuera de catálogo con "
                   "MapeoColumna.estrategia_invalido='aceptar'): a diferencia de `error`, no bloquea la fila "
                   "-se promueve igual, con este valor crudo- pero se deja visible para corregir después.",
    )
    editado = models.BooleanField(
        "editado manualmente", default=False,
        help_text="True si este valor se corrigió desde la vista tipo Excel (editar_celda_bronce), "
                   "distinto del literal que trajo el archivo original. Permite que la validación "
                   "sobreescriba puntualmente el DataFrame leído del archivo con el valor corregido, "
                   "sin tener que reconstruir toda la hoja desde bronce.",
    )

    class Meta:
        verbose_name = "celda bronce"
        verbose_name_plural = "celdas bronce"
        ordering = ["fila", "columna"]
        unique_together = [("fila", "columna")]

    def __str__(self):
        return f"{self.columna} = {self.valor!r}"
