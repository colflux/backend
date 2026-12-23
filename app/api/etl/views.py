import concurrent.futures
import csv
import decimal
import difflib
import io
import json
import logging
import math
import re
import threading
import urllib.request
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd

from django.apps import apps
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import FieldDoesNotExist
from django.db import models, transaction
from django.db.models.functions import Coalesce
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from app.api.permisos import requiere_nivel
from app.models import (
    CargaArchivo, CeldaBronce, ClasificacionTipo, FilaBronce, FuenteDatos, FuenteExterna, MapeoColumna, MuestraTorre,
    Proyecto, SubMuestraTorre, TorreEc, ValorClasificacionEcosistema, ValorClasificacionTipo,
)

from app.catalogo.generator import COLOR_POR_MODELO, GRUPOS_CATALOGO, campo_to_catalogo, fk_choices
from app.api.etl.preprocesamiento_torre import agregar_y_aplanar_eddypro, leer_crudo_eddypro

logger = logging.getLogger(__name__)

# El wizard del ETL usa su propio agrupamiento de secciones, más fino que
# GRUPOS_CATALOGO (que sigue usándose tal cual para el catálogo de
# referencia en docs/):
# - Separa "Unidad Experimental" de "Unidad de Muestreo" porque en los
#   archivos reales primero se identifica la unidad experimental y solo
#   después se resuelve el tipo/unidad de muestreo/parcela que dependen de
#   ella (vía la FK a UnidadExperimental mapeada en la sección anterior).
# - Excluye "Geografía" (Region/Departamento/Municipio) salvo "Sitio", que
#   se saca de ese grupo y se deja como su propia sección al final: en el
#   catálogo vive junto a la geografía porque se georreferencia por
#   Municipio, pero en el wizard depende de que ya exista la Unidad de
#   Muestreo (no siempre se completa con datos del archivo).
# - Excluye "Publicaciones": es metadato bibliográfico del proyecto, no
#   datos fila por fila del archivo. Al quitarla, "Unidad Experimental"
#   queda como primera sección real del wizard.
# - Excluye temporalmente "Suelo", "Proyecto" y "Usuarios, Roles y ETL":
#   todavía no se está mapeando/importando esas entidades desde el ETL.
#   "Cobertura y Vegetación" se habilitó: Sitio ya tiene FK a
#   Cobertura/Vegetacion/Disturbio y _orden_topologico() las ordena antes
#   que Sitio por esa FK sin importar la posición de la sección en este
#   listado, así que el auto-link entre modelos de la misma fila (ver
#   _procesar_filas) funciona igual que con Unidad Muestreo→Parcela.
#   Quitar "Suelo"/"Proyecto"/"Usuarios, Roles y ETL" de esta lista cuando
#   se retome cada una.
# - Excluye "Torre EC y Flujos": a diferencia de las demás metodologías, los
#   archivos de Eddypro siempre traen las mismas columnas en el mismo orden
#   (ver `app/api/etl/preprocesamiento_torre.py`), así que no tiene sentido
#   pedirle a alguien que las mapee a mano -se importan con `importar_torre`,
#   un flujo dedicado y sin mapeo que escribe directo en
#   `MuestraTorre`/`SubMuestraTorre`-.
_GRUPOS_EXCLUIDOS_TEMPORAL = (
    "Suelo",
    "Proyecto",
    "Usuarios, Roles y ETL",
)
_GRUPOS_EXCLUIDOS_SIEMPRE = (
    "Torre EC y Flujos",
)
SECCIONES_ETL = []
for _grupo in GRUPOS_CATALOGO:
    if (
        _grupo["nombre"] in ("Geografía", "Publicaciones")
        or _grupo["nombre"] in _GRUPOS_EXCLUIDOS_TEMPORAL
        or _grupo["nombre"] in _GRUPOS_EXCLUIDOS_SIEMPRE
    ):
        continue
    if _grupo["nombre"] == "Unidad de Muestreo y Experimental":
        SECCIONES_ETL.append({
            "nombre": "Unidad Experimental",
            "icono": "🧪",
            "entidades": ["UnidadExperimental"],
        })
        SECCIONES_ETL.append({
            "nombre": "Unidad de Muestreo",
            "icono": "📏",
            # Solo el modelo base: nombre, tipo (obligatorio, ver
            # _validar_obligatorios_unidad_muestreo), fecha de instalación,
            # compartimento. Parcela/Transecto quedan en la sección siguiente
            # porque cuáles de sus atributos aplican depende del valor que
            # se le haya dado acá a "tipo" -mostrarlos juntos hacía parecer
            # que un archivo con datos de Parcela Y de Transecto era normal,
            # cuando una unidad de muestreo solo puede ser de un tipo-.
            "entidades": ["UnidadMuestreo"],
        })
        SECCIONES_ETL.append({
            "nombre": "Detalles de muestreo",
            "icono": "📐",
            # UnidadMuestreoTipo no se incluye aquí a propósito: es un catálogo
            # cerrado de tipos (parcela, transecto, etc.), no datos que el ETL
            # deba crear o modificar. El campo "tipo" de UnidadMuestreo se
            # mapea en la sección anterior, como FK de solo selección entre
            # los tipos ya existentes (ver fk_choices en catalogo/generator.py).
            "entidades": ["Parcela", "Transecto"],
        })
        SECCIONES_ETL.append({
            "nombre": "Sitio",
            "icono": "📍",
            "entidades": ["Sitio"],
        })
        # Muestra Ambiental (grupo propio en GRUPOS_CATALOGO, antes vivía
        # dentro de "Muestras GEI") se inserta acá, justo después de
        # "Sitio", para poder cargarse sola sin depender de tener también
        # datos de GEI en el mismo archivo — solo necesita que ya exista la
        # Unidad de Muestreo a la que se va a vincular. Se arma a mano en
        # vez de dejar que el loop genérico la agregue en su posición real
        # (después de "Muestras GEI"), que rompería este orden de
        # dependencia — por eso el grupo se salta más abajo.
        SECCIONES_ETL.append({
            "nombre": "Muestra Ambiental",
            "icono": "🌦️",
            "entidades": ["MuestraAmbiental"],
        })
    elif _grupo["nombre"] == "Muestra Ambiental":
        continue
    elif _grupo["nombre"] == "Muestras GEI":
        # UnidadMedida, Equipo y TipoMuestra no se muestran como sección
        # propia: son catálogos que se cargan aparte, no datos fila por fila
        # del archivo. Sus valores igual se pueden asignar a MuestraGEI
        # (campos unidad_medida, analizador) como atributo fijo/columna dentro
        # de la sección MuestraGEI misma — mismo criterio que UnidadMuestreoTipo
        # más arriba.
        _EXCLUIDAS_MUESTRAS_GEI = ("MuestraAmbiental", "UnidadMedida", "Equipo", "TipoMuestra")
        SECCIONES_ETL.append({
            **_grupo,
            "entidades": [e for e in _grupo["entidades"] if e not in _EXCLUIDAS_MUESTRAS_GEI],
        })
    elif _grupo["nombre"] == "Cobertura y Vegetación":
        # ClasificacionTipo/ValorClasificacionTipo/ClasificacionArea no se
        # muestran como sección propia: son el catálogo genérico (CLC, IPCC,
        # IGBP, …) que no se carga fila por fila — el sistema de clasificación
        # se selecciona por mapeo (ver MapeoColumna.tipo_cobertura) y el valor
        # se resuelve/crea solo a partir del texto de la columna mapeada (ver
        # _procesar_fila_cobertura), no se mapea como su propia entidad.
        # Disturbio tampoco (como entidad propia): mismo criterio, se
        # resuelve/crea a partir del texto de la columna mapeada a
        # DisturbioManual.valor (ver _procesar_fila_disturbio) -DisturbioManual
        # SÍ queda seleccionable (su campo "valor" nada más, ver el bloque de
        # abajo que lo trata como texto libre igual que CoberturaManual.valor).
        # TipoClasificacionEcosistema/ValorClasificacionEcosistema/
        # EcosistemaManual/FuenteExterna/ExposicionExterna se excluyen igual:
        # solo están en este grupo para el color/diccionario del Excel (ver
        # _COLUMNAS_PIVOTE_METADATO_GEI), el wizard todavía no tiene su
        # propio `_procesar_fila_*`.
        SECCIONES_ETL.append({
            **_grupo,
            "entidades": [e for e in _grupo["entidades"] if e not in (
                "ClasificacionTipo", "ValorClasificacionTipo", "ClasificacionArea", "Disturbio",
                "TipoClasificacionEcosistema", "ValorClasificacionEcosistema", "EcosistemaManual",
                "FuenteExterna", "ExposicionExterna",
            )],
        })
    else:
        SECCIONES_ETL.append(_grupo)


def _infer_dtype(series):
    if pd.api.types.is_bool_dtype(series):
        return "boolean"
    if pd.api.types.is_numeric_dtype(series):
        return "number"
    if pd.api.types.is_datetime64_any_dtype(series):
        return "date"
    return "string"


def _muestra(series, n=3):
    valores = series.dropna().head(n).tolist()
    return [str(v) for v in valores]


def _sugerencias_hora(valores_unicos):
    """Para columnas que puedan mapearse a un TimeField: de sus valores únicos,
    cuáles tienen forma de hora ambigua (24h + sufijo a. m./p. m. contradictorio)
    y qué interpretación se les podría sugerir al usuario para que la confirme
    o corrija en la UI (nunca se aplica sola)."""
    sugerencias = {}
    for val in valores_unicos:
        sugerencia = _sugerir_hora(val)
        if sugerencia is not None:
            sugerencias[val] = sugerencia
    return sugerencias


_RE_HORA_LAXA = re.compile(r"^\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?\s*([ap]\.?\s*m\.?)?\s*$", re.IGNORECASE)


def _interpretaciones_hora(valores_unicos):
    """Para toda columna con pinta de hora: cómo se interpretaría cada valor
    único en 24h (HH:MM:ss) tal como quedaría guardado en la base de datos.
    Se usa para mostrarle al usuario, antes de guardar, exactamente en qué se
    convierte cada valor de origen -incluidos los que ya son válidos y no
    requieren ninguna corrección- y así detectar ambigüedades a simple vista."""
    interpretaciones = {}
    for val in valores_unicos:
        if not _RE_HORA_LAXA.match(str(val).strip()):
            continue
        try:
            interpretaciones[val] = pd.to_datetime(val).strftime("%H:%M:%S")
            continue
        except Exception:
            pass
        sugerencia = _sugerir_hora(val)
        if sugerencia is not None:
            interpretaciones[val] = sugerencia
    return interpretaciones


def _columnas_desde_dataframe(df):
    columnas = []
    for col in df.columns:
        # Los valores únicos para el panel de choices se limitan a los
        # primeros max_n (rendimiento), pero la detección de horas ambiguas
        # necesita revisar TODOS los valores: un valor problemático puede
        # aparecer más adelante en la columna y quedar fuera de ese límite.
        todos_unicos = [str(v) for v in df[col].dropna().unique()]
        columnas.append({
            "nombre": col,
            "dtype": _infer_dtype(df[col]),
            "nulls": int(df[col].isna().sum()),
            "muestra": _muestra(df[col]),
            "valores_unicos": todos_unicos[:50],
            "sugerencias_hora": _sugerencias_hora(todos_unicos),
            "interpretaciones_hora": _interpretaciones_hora(todos_unicos),
        })
    return columnas


def _outliers_iqr(series_numerica):
    """Cantidad de valores fuera de [Q1 - 1.5·IQR, Q3 + 1.5·IQR] -método
    estándar de caja (boxplot) para columnas numéricas-. Con menos de 4
    valores no hay suficiente base para calcular cuartiles con sentido."""
    limpio = series_numerica.dropna()
    if len(limpio) < 4:
        return 0
    q1 = limpio.quantile(0.25)
    q3 = limpio.quantile(0.75)
    iqr = q3 - q1
    if iqr == 0:
        return 0
    limite_inf = q1 - 1.5 * iqr
    limite_sup = q3 + 1.5 * iqr
    return int(((limpio < limite_inf) | (limpio > limite_sup)).sum())


def _top_valores(series, n=5):
    """Los `n` valores más frecuentes (no nulos) de una columna, para el
    resumen tipo `.describe()` de columnas categóricas/texto."""
    conteos = series.dropna().astype(str).value_counts().head(n)
    return [{"valor": str(v), "conteo": int(c)} for v, c in conteos.items()]


def _eda_columna(df, col):
    """Estadísticas descriptivas + señales de calidad de una sola columna,
    para el paso de análisis EDA del wizard (entre "Analizar fuente" y "Qué
    encontramos"): así el usuario decide si el archivo está listo para
    mapear antes de invertir tiempo en el mapeo."""
    serie = df[col]
    total = len(serie)
    nulls = int(serie.isna().sum())
    dtype = _infer_dtype(serie)
    valores_unicos = int(serie.nunique(dropna=True))

    stats = {
        "nombre": col,
        "dtype": dtype,
        "total": total,
        "nulls": nulls,
        "nulls_pct": round(100 * nulls / total, 1) if total else 0.0,
        "valores_unicos": valores_unicos,
        "minimo": None,
        "maximo": None,
        "promedio": None,
        "desviacion": None,
        "outliers": None,
        "top_valores": None,
        "hoja": None,
    }

    if dtype == "number":
        limpio = serie.dropna()
        if len(limpio):
            stats["minimo"] = _to_python(limpio.min())
            stats["maximo"] = _to_python(limpio.max())
            stats["promedio"] = _to_python(round(float(limpio.mean()), 4))
            stats["desviacion"] = _to_python(round(float(limpio.std()), 4)) if len(limpio) > 1 else 0.0
            stats["outliers"] = _outliers_iqr(limpio)
    elif dtype == "date":
        limpio = serie.dropna()
        if len(limpio):
            stats["minimo"] = str(limpio.min())
            stats["maximo"] = str(limpio.max())
    else:
        stats["top_valores"] = _top_valores(serie)

    return stats


def _eda_desde_dataframe(df):
    """Resumen EDA completo de la carga: estadística descriptiva por columna
    (similar a `df.describe()`) y señales de calidad de datos (nulos,
    outliers, duplicados) para mostrarse en el paso EDA del wizard antes de
    que el usuario decida el mapeo. Se calcula sobre el DataFrame completo
    -no solo la muestra que ya viaja en `columnas`- porque duplicados y
    outliers requieren verlo todo."""
    columnas = [_eda_columna(df, col) for col in df.columns]

    filas_duplicadas = int(df.duplicated().sum())
    columnas_con_muchos_nulos = [c["nombre"] for c in columnas if c["nulls_pct"] >= 30]
    columnas_con_outliers = [c["nombre"] for c in columnas if (c["outliers"] or 0) > 0]

    return {
        "total_filas": len(df),
        "total_columnas": len(df.columns),
        "columnas": columnas,
        "filas_duplicadas": filas_duplicadas,
        "columnas_con_muchos_nulos": columnas_con_muchos_nulos,
        "columnas_con_outliers": columnas_con_outliers,
    }


def _agregar_eda_y_columnas_otras_hojas(eda, path_archivo, sheets, hoja_activa, hojas_data, carga_id):
    """Agrega al EDA las columnas de las demás hojas del Excel, y llena
    `hojas_data` con `columnas_raw`/`total_filas` de cada una -no solo la
    hoja activa se mapea/importa: una misma carga puede mapear varias hojas
    del mismo archivo en un solo flujo (Sitio/UM/UE, mediciones GEI, Clima,
    etc.), así que hace falta esta info de cada una desde el primer
    análisis, sin tener que volver a leer el archivo por hoja. Se excluyen
    las hojas de "diccionario de datos" (no se mapean). Cada columna del EDA
    queda marcada con `hoja` para distinguir su origen; las señales de
    calidad (duplicados, nulos altos, outliers) se dejan acotadas a la hoja
    activa, que es la del EDA calculado por el llamador."""
    for c in eda["columnas"]:
        c["hoja"] = hoja_activa

    for otra_hoja in sheets:
        if otra_hoja == hoja_activa or "diccionario" in otra_hoja.lower():
            continue
        try:
            df_otra = pd.read_excel(path_archivo, sheet_name=otra_hoja)
        except Exception:
            logger.warning("No se pudo leer la hoja '%s' para el EDA", otra_hoja, exc_info=True)
            continue
        if df_otra.empty:
            continue
        columnas_otra = [_eda_columna(df_otra, col) for col in df_otra.columns]
        for c in columnas_otra:
            c["hoja"] = otra_hoja
        eda["columnas"].extend(columnas_otra)

        hojas_data[otra_hoja] = {
            "columnas_raw": _columnas_desde_dataframe(df_otra),
            "total_filas": len(df_otra),
        }
        cache.set(f"etl_carga_df_{carga_id}_{otra_hoja}", df_otra, timeout=None)

    eda["total_columnas"] = len(eda["columnas"])
    return eda


_EXTENSIONES_VALIDAS = (".xlsx", ".xls", ".csv")

_EXT_POR_CONTENT_TYPE = {
    "text/csv": ".csv",
    "application/csv": ".csv",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
}


def _descargar_archivo_remoto(fuente, url):
    cache_dir = Path(settings.MEDIA_ROOT) / "fuentes_datos_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "colflux-etl/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            content_type = resp.headers.get_content_type()
            data = resp.read()
    except Exception as exc:
        raise ValueError(f"No se pudo descargar el archivo remoto: {exc}") from exc

    ext = Path(urlparse(url).path).suffix.lower()
    if ext not in _EXTENSIONES_VALIDAS:
        ext = _EXT_POR_CONTENT_TYPE.get(content_type, "")
    if ext not in _EXTENSIONES_VALIDAS:
        raise ValueError(
            "No se pudo determinar el formato del archivo remoto (.xlsx, .xls o .csv)."
        )

    destino = cache_dir / f"fuente_{fuente.pk}{ext}"
    destino.write_bytes(data)
    return destino


def _guardar_archivo_subido(fuente, archivo):
    nombre = archivo.name.lower()
    if not nombre.endswith(_EXTENSIONES_VALIDAS):
        raise ValueError("Formato no permitido. Solo .xlsx, .xls o .csv")

    destino_dir = Path(settings.MEDIA_ROOT) / "fuentes_datos"
    destino_dir.mkdir(parents=True, exist_ok=True)
    destino = destino_dir / f"fuente_{fuente.pk}{Path(nombre).suffix}"

    with open(destino, "wb") as f:
        for chunk in archivo.chunks():
            f.write(chunk)

    fuente.url = str(destino.relative_to(settings.BASE_DIR))
    fuente.save(update_fields=["url"])
    return destino


def _detectar_separador(muestra):
    lineas = [l for l in muestra.splitlines()[:20] if l.strip()]
    if not lineas:
        return ","

    mejor_sep, mejor_puntaje = ",", -1
    for sep in (",", ";", "\t", "|"):
        conteos = [len(next(csv.reader([l], delimiter=sep))) - 1 for l in lineas]
        if min(conteos) == 0:
            continue
        # Preferimos el separador que produce más columnas de forma consistente
        consistentes = sum(1 for c in conteos if c == conteos[0])
        puntaje = conteos[0] * consistentes
        if puntaje > mejor_puntaje:
            mejor_sep, mejor_puntaje = sep, puntaje
    return mejor_sep


def _leer_csv(path, **kwargs):
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            with open(path, encoding=encoding, newline="") as f:
                muestra = f.read(64 * 1024)
        except UnicodeDecodeError:
            continue

        sep = _detectar_separador(muestra)
        try:
            return pd.read_csv(path, encoding=encoding, sep=sep, **kwargs)
        except UnicodeDecodeError:
            continue
        except pd.errors.ParserError as exc:
            raise ValueError(
                "El archivo CSV tiene filas con distinta cantidad de columnas "
                f"(separador detectado: '{sep}'). Revisa que no tenga filas de "
                "título antes del encabezado ni celdas con el separador sin "
                f"comillas. Detalle: {exc}"
            ) from exc
    raise ValueError("No se pudo determinar la codificación del archivo CSV.")


def _leer_dataframe_carga(carga, hoja):
    """Lee el DataFrame de una hoja del archivo de una `carga`, cacheado por
    `carga.id` + `hoja` (una misma carga puede mapear varias hojas del mismo
    archivo a la vez). El archivo queda fijo desde `upload_archivo`, así que
    no hace falta releer/reparsear el Excel o CSV completo -ni redescargarlo
    si la fuente es remota- en cada validar/previsualizar/importar de
    sección: eso es lo que hacía lento cada clic de "Validar y guardar", sin
    importar cuántas columnas tuviera mapeadas esa sección.

    Si el archivo original ya no existe en el servidor (se perdió el
    `MEDIA_ROOT`, se rotó disco, etc.) pero esta hoja ya se volcó a la capa
    bronce (`FilaBronce`/`CeldaBronce`, ver `_poblar_bronce`), reconstruye el
    DataFrame desde ahí en vez de fallar: una vez que el archivo quedó
    persistido en bronce, revalidar/corregir/ver esa carga no debería
    depender de que el archivo original siga en disco.

    Devuelve una copia porque el llamador la muta in-place (ver
    `_aplicar_estrategia_nulos`)."""
    clave = f"etl_carga_df_{carga.id}_{hoja}"
    df = cache.get(clave)
    if df is None:
        try:
            path = _resolver_ruta_fuente(carga.fuente)
            nombre = str(path).lower()
            df = _leer_csv(path) if nombre.endswith(".csv") else pd.read_excel(path, sheet_name=hoja)
        except FileNotFoundError:
            df = _reconstruir_dataframe_desde_bronce(carga, hoja)
        cache.set(clave, df, timeout=None)
    return df.copy()


def _reconstruir_dataframe_desde_bronce(carga, hoja):
    """Fallback de `_leer_dataframe_carga` cuando el archivo original ya no
    está en el servidor: arma el DataFrame a partir de lo que ya quedó
    persistido en `CeldaBronce` (texto plano), coercionando a numérico
    columna por columna cuando TODOS los valores no vacíos de esa columna lo
    permiten (si alguno no coercionaría, se asume que es genuinamente texto y
    se deja tal cual). No reproduce exactamente los tipos nativos que
    resuelve `pd.read_excel`/`pd.read_csv` (ej. fechas quedan como texto),
    pero alcanza para revalidar/promover sin el archivo.

    Si la hoja tampoco tiene filas en bronce (carga nueva, nunca poblada),
    no hay nada de qué reconstruir: se relanza el mismo error que ya conoce
    el frontend.

    Arma el dict de celdas con una sola query `.values()` (en vez de
    `FilaBronce.objects...prefetch_related("celdas")` + iterar objetos) para
    traer solo `fila_idx`/`columna`/`valor` -no toda la fila/celda completa
    (timestamps, `error`, `editado`, etc.)-: con la carga corriendo contra la
    RDS remota (ver comentario de `--timeout 60` en docker-compose.yml),
    bajar el volumen de datos transferido achica bastante el tiempo de esta
    reconstrucción, que antes tardaba ~30s para una carga de ~1700 filas."""
    orden_columnas = [c["nombre"] for c in (carga.hojas.get(hoja) or {}).get("columnas_raw", [])]
    filas_idx_ordenados = list(
        FilaBronce.objects.filter(carga=carga, hoja=hoja).order_by("fila_idx").values_list("fila_idx", flat=True)
    )
    if not filas_idx_ordenados:
        raise FileNotFoundError(
            "No se encontró el archivo registrado en la fuente (la ruta guardada ya no existe "
            "en el servidor) y esta hoja tampoco tiene datos cargados a la capa bronce. Usa "
            "\"O sube el archivo directamente\" para volver a cargarlo."
        )

    posicion_por_fila_idx = {fila_idx: i for i, fila_idx in enumerate(filas_idx_ordenados)}
    datos = {columna: [None] * len(filas_idx_ordenados) for columna in orden_columnas}
    celdas = CeldaBronce.objects.filter(fila__carga=carga, fila__hoja=hoja).values_list(
        "fila__fila_idx", "columna", "valor"
    )
    for fila_idx, columna, valor in celdas:
        datos.setdefault(columna, [None] * len(filas_idx_ordenados))[posicion_por_fila_idx[fila_idx]] = valor

    df = pd.DataFrame(datos, index=filas_idx_ordenados)
    for columna in df.columns:
        convertida = pd.to_numeric(df[columna], errors="coerce")
        valores_no_numericos = df[columna].notna() & convertida.isna()
        if not valores_no_numericos.any():
            df[columna] = convertida
    return df


def _resolver_ruta_fuente(fuente):
    raw_path = (fuente.url or "").strip()
    if not raw_path:
        raise ValueError("La fuente no tiene enlace o ruta de archivo registrada.")

    parsed = urlparse(raw_path)
    if parsed.scheme in ("http", "https"):
        return _descargar_archivo_remoto(fuente, raw_path)
    if parsed.scheme == "file":
        raw_path = parsed.path
    elif parsed.scheme:
        raise ValueError("El enlace de la fuente usa un esquema no soportado.")

    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = Path(settings.BASE_DIR) / path
    path = path.resolve()

    if not path.is_file():
        raise FileNotFoundError(
            "No se encontró el archivo registrado en la fuente (la ruta guardada ya no existe "
            "en el servidor). Usa \"O sube el archivo directamente\" para volver a cargarlo."
        )

    return path


@csrf_exempt
@requiere_nivel("reportador")
def archivo_fuente(request, fuente_id):
    if request.method != "POST":
        return JsonResponse({"error": "Método no permitido"}, status=405)

    try:
        fuente = FuenteDatos.objects.get(pk=fuente_id)
    except FuenteDatos.DoesNotExist:
        return JsonResponse({"error": "Fuente de datos no encontrada"}, status=404)

    if fuente.estado == "completo":
        return JsonResponse(
            {"error": "Esta fuente ya tiene datos cargados: el archivo no se puede reemplazar."}, status=409,
        )

    archivo_subido = request.FILES.get("archivo")
    if not archivo_subido:
        return JsonResponse({"error": "No se recibió ningún archivo"}, status=400)

    try:
        _guardar_archivo_subido(fuente, archivo_subido)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    return JsonResponse({"url": fuente.url})


@csrf_exempt
@requiere_nivel("reportador")
def upload_archivo(request, fuente_id):
    if request.method != "POST":
        return JsonResponse({"error": "Método no permitido"}, status=405)

    try:
        fuente = FuenteDatos.objects.get(pk=fuente_id)
    except FuenteDatos.DoesNotExist:
        return JsonResponse({"error": "Fuente de datos no encontrada"}, status=404)

    archivo_subido = request.FILES.get("archivo")
    hoja_solicitada = (request.POST.get("hoja") or "").strip()

    # Fila (1-indexada, tal como la ve el usuario en Excel) donde en
    # realidad empieza la tabla -se usa cuando el EDA detecta demasiadas
    # columnas "Unnamed" y el usuario confirma dónde está el encabezado
    # real, para releer la hoja activa con ese header en vez del default
    # (fila 1)-. Solo aplica a `hoja_activa`: las demás hojas del archivo
    # se siguen leyendo con su propio encabezado por defecto.
    header_fila_raw = (request.POST.get("header_fila") or "").strip()
    header_fila = None
    if header_fila_raw:
        try:
            header_fila = int(header_fila_raw)
            if header_fila < 1:
                raise ValueError
        except ValueError:
            return JsonResponse({"error": "La fila de encabezado debe ser un número entero mayor o igual a 1."}, status=400)

    try:
        if archivo_subido:
            path_archivo = _guardar_archivo_subido(fuente, archivo_subido)
        else:
            path_archivo = _resolver_ruta_fuente(fuente)

        nombre_archivo = path_archivo.name.lower()
        if not nombre_archivo.endswith(_EXTENSIONES_VALIDAS):
            return JsonResponse({"error": "Formato no permitido. Solo .xlsx, .xls o .csv"}, status=400)

        carga = CargaArchivo.objects.create(fuente=fuente)

        if nombre_archivo.endswith(".csv"):
            df = _leer_csv(path_archivo, header=(header_fila - 1) if header_fila else 0)
            sheets = []
            hoja_activa = ""
            total_filas = len(df)
            columnas = _columnas_desde_dataframe(df)
        else:
            import openpyxl
            wb = openpyxl.load_workbook(path_archivo, read_only=True, data_only=True)
            sheets = wb.sheetnames

            if hoja_solicitada and hoja_solicitada in sheets:
                # El usuario eligió explícitamente qué hoja mapear en esta
                # carga (p. ej. para registrar CO2/CH4/Clima además de la
                # hoja principal) -no se aplica la detección automática de
                # abajo, que siempre cae en la primera hoja con datos-.
                hoja_activa = hoja_solicitada
            else:
                hoja_activa = sheets[0]
                for sheet_name in sheets:
                    ws = wb[sheet_name]
                    if ws.max_row and ws.max_row > 1:
                        hoja_activa = sheet_name
                        break

            df = pd.read_excel(path_archivo, sheet_name=hoja_activa, header=(header_fila - 1) if header_fila else 0)
            total_filas = len(df)
            columnas = _columnas_desde_dataframe(df)
            wb.close()

        # Precarga la caché con el DataFrame que ya se leyó acá, para que el
        # primer "Validar y guardar" de esta carga tampoco lo tenga que releer.
        cache.set(f"etl_carga_df_{carga.pk}_{hoja_activa}", df, timeout=None)

        # `hojas_data` reúne columnas_raw/total_filas por hoja -no solo la
        # activa- para que el asistente pueda mapear varias hojas del mismo
        # archivo (Sitio/UM/UE, CO2, CH4, Clima, ...) en un solo flujo, sin
        # tener que volver a analizar el archivo por cada una.
        hojas_data = {hoja_activa: {"columnas_raw": columnas, "total_filas": total_filas}}

        # EDA sobre el DataFrame completo (no la muestra de `columnas`): se
        # calcula acá, aprovechando que el archivo ya está leído en memoria,
        # para el paso "Análisis EDA" del wizard (antes de decidir el mapeo).
        eda = _eda_desde_dataframe(df)
        if sheets:
            eda = _agregar_eda_y_columnas_otras_hojas(eda, path_archivo, sheets, hoja_activa, hojas_data, carga.pk)

        carga.hoja_activa = hoja_activa
        carga.columnas_raw = columnas
        carga.total_filas = total_filas
        carga.hojas = hojas_data
        carga.save(update_fields=["hoja_activa", "columnas_raw", "total_filas", "hojas"])

        # Recuperar el avance de mapeo de la última carga de esta fuente,
        # copiándolo a la carga nueva (solo columnas que siguen existiendo),
        # por cada hoja analizada acá.
        mapeos_previos_por_hoja = {}
        carga_previa = (
            CargaArchivo.objects.filter(fuente=fuente, mapeos__isnull=False)
            .exclude(pk=carga.pk)
            .order_by("-created_at")
            .first()
        )
        if carga_previa:
            nuevos_mapeos = []
            for hoja_nombre, info in hojas_data.items():
                nombres_actuales = {c["nombre"] for c in info["columnas_raw"]}
                # Los atributos manuales (constantes) no dependen de las
                # columnas del archivo, así que siempre se conservan.
                copias = [
                    m for m in carga_previa.mapeos.filter(hoja=hoja_nombre)
                    if m.columna_origen in nombres_actuales or m.transformacion == "constante"
                ]
                if not copias and carga_previa.hoja_activa == hoja_nombre:
                    # Cargas previas a esta migración no tenían `hoja` en sus
                    # MapeoColumna (queda ""): si esa carga previa solo
                    # mapeaba justo esta hoja, se asume que son suyos.
                    copias = [
                        m for m in carga_previa.mapeos.filter(hoja="")
                        if m.columna_origen in nombres_actuales or m.transformacion == "constante"
                    ]
                nuevos_mapeos.extend(
                    MapeoColumna(
                        carga=carga,
                        hoja=hoja_nombre,
                        columna_origen=m.columna_origen,
                        modelo_destino=m.modelo_destino,
                        campo_destino=m.campo_destino,
                        transformacion=m.transformacion,
                        regex_patron=m.regex_patron,
                        mapeo_valores=m.mapeo_valores,
                        valor_constante=m.valor_constante,
                        estrategia_nulos=m.estrategia_nulos,
                        valor_relleno_manual=m.valor_relleno_manual,
                    )
                    for m in copias
                )
                mapeos_previos_por_hoja[hoja_nombre] = [
                    {
                        "columna_origen": m.columna_origen,
                        "modelo_destino": m.modelo_destino,
                        "campo_destino": m.campo_destino,
                        "transformacion": m.transformacion,
                        "regex_patron": m.regex_patron,
                        "mapeo_valores": m.mapeo_valores,
                        "valor_constante": m.valor_constante,
                        "estrategia_nulos": m.estrategia_nulos,
                        "valor_relleno_manual": m.valor_relleno_manual,
                    }
                    for m in copias
                ]
            MapeoColumna.objects.bulk_create(nuevos_mapeos)

        return JsonResponse({
            "carga_id": carga.pk,
            "sheets": sheets,
            "hoja_activa": hoja_activa,
            "header_fila": header_fila,
            "total_filas": total_filas,
            "columnas": columnas,
            "mapeos": mapeos_previos_por_hoja.get(hoja_activa, []),
            "eda": eda,
            "hojas": {
                hoja_nombre: {
                    "total_filas": info["total_filas"],
                    "columnas": info["columnas_raw"],
                    "mapeos": mapeos_previos_por_hoja.get(hoja_nombre, []),
                }
                for hoja_nombre, info in hojas_data.items()
            },
        }, json_dumps_params={"ensure_ascii": False})

    except (ValueError, FileNotFoundError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:
        logger.exception("Error inesperado al analizar la fuente %s", fuente_id)
        return JsonResponse({
            "error": (
                "No se pudo leer el archivo por un error inesperado. Verifica que no esté dañado, "
                "protegido con contraseña o abierto en otro programa, y vuelve a subirlo. "
                f"Detalle técnico: {exc}"
            )
        }, status=500)


@csrf_exempt
@requiere_nivel("reportador")
def importar_torre(request, fuente_id):
    """Importa de una sola vez el archivo crudo de Eddypro (semihorario,
    ancho) de una torre: lo agrega a diario y lo aplana a formato largo (ver
    `app/api/etl/preprocesamiento_torre.py`) y lo guarda directo en
    `MuestraTorre`/`SubMuestraTorre`, sin pasar por el wizard genérico de
    mapeo/validación/preview -la salida de Eddypro siempre trae las mismas
    columnas en el mismo orden, así que el destino de cada una ya se conoce
    de antemano (ver `agregar_y_aplanar_eddypro`); pedirle al usuario que
    mapee columna por columna, o navegar secciones de otras metodologías
    (Unidad Experimental, Sitio, ...) que no aplican a este archivo, es
    trabajo de más-.
    """
    if request.method != "POST":
        return JsonResponse({"error": "Método no permitido"}, status=405)

    try:
        fuente = FuenteDatos.objects.get(pk=fuente_id)
    except FuenteDatos.DoesNotExist:
        return JsonResponse({"error": "Fuente de datos no encontrada"}, status=404)

    torre_id_raw = (request.POST.get("torre_id") or "").strip()
    if not torre_id_raw:
        return JsonResponse({"error": "Falta indicar la torre (torre_id)."}, status=400)
    try:
        torre = TorreEc.objects.get(pk=int(torre_id_raw))
    except (ValueError, TorreEc.DoesNotExist):
        return JsonResponse({"error": "Torre no encontrada."}, status=400)

    archivo_subido = request.FILES.get("archivo")
    if not archivo_subido:
        return JsonResponse({"error": "Falta el archivo crudo de Eddypro."}, status=400)

    try:
        df_crudo = leer_crudo_eddypro(archivo_subido)
        df_largo = agregar_y_aplanar_eddypro(df_crudo, torre.pk)
    except Exception as exc:
        logger.exception("Error preprocesando archivo de torre para la fuente %s", fuente_id)
        return JsonResponse({
            "error": (
                "No se pudo preprocesar el archivo de Eddypro. Verifica que sea la salida "
                "'full_output'/'adv' sin modificar (con sus 3 filas de encabezado tal cual "
                f"las exporta el software). Detalle técnico: {exc}"
            )
        }, status=400)

    df_largo = df_largo.dropna(subset=["valor"])
    if df_largo.empty:
        return JsonResponse({
            "error": "El archivo no trajo ningún valor válido (todo quedó vacío tras descartar datos de mala calidad)."
        }, status=400)

    with transaction.atomic():
        carga = CargaArchivo.objects.create(
            fuente=fuente, estado="importado", total_filas=len(df_largo),
        )

        # Un update_or_create por fila (~3000 filas típicas) es un viaje de
        # ida y vuelta a la RDS remota por fila -con esa latencia, se come
        # el timeout de gunicorn (60s) antes de terminar-. Se arma todo en
        # memoria y se escribe en un solo bulk_create con upsert.
        pks_muestra = []
        nuevas_submuestras = []
        for tipo_variable, grupo in df_largo.groupby("tipo_variable"):
            muestra, _ = MuestraTorre.objects.get_or_create(
                torre=torre, tipo_variable=tipo_variable, fuente_datos=fuente,
            )
            pks_muestra.append(muestra.pk)
            for fila in grupo.itertuples(index=False):
                nuevas_submuestras.append(SubMuestraTorre(
                    muestra=muestra, fecha=fila.fecha, valor=fila.valor,
                    pct_calidad_buena=None if pd.isna(fila.pct_calidad_buena) else fila.pct_calidad_buena,
                    n_registros_validos=None if pd.isna(fila.n_registros_validos) else int(fila.n_registros_validos),
                ))

        SubMuestraTorre.objects.bulk_create(
            nuevas_submuestras, batch_size=1000,
            update_conflicts=True, unique_fields=["muestra", "fecha"],
            update_fields=["valor", "pct_calidad_buena", "n_registros_validos"],
        )
        pks_submuestra = list(
            SubMuestraTorre.objects.filter(muestra_id__in=pks_muestra).values_list("pk", flat=True)
        )

        carga.pks_importados = {
            "MuestraTorre": sorted(set(pks_muestra)),
            "SubMuestraTorre": sorted(set(pks_submuestra)),
        }
        carga.save(update_fields=["pks_importados"])

        if fuente.estado != "completo":
            fuente.estado = "completo"
            fuente.save(update_fields=["estado"])

    return JsonResponse({
        "carga_id": carga.pk,
        "variables_importadas": len(pks_muestra),
        "dias_importados": int(df_largo["fecha"].nunique()),
        "fecha_min": str(df_largo["fecha"].min()),
        "fecha_max": str(df_largo["fecha"].max()),
    }, json_dumps_params={"ensure_ascii": False})


def campos_destino(request):
    # Antes esta vista incluía las instancias existentes de cada campo FK
    # (incluir_instancias_fk=True), lo que dispara una consulta a la BD por
    # cada campo FK de cada modelo del catálogo — con ~13 secciones eso tardaba
    # ~54s (ver hallazgo de rendimiento). Ahora solo devuelve la estructura
    # estática (nombre, tipo, choices fijos) y las instancias de FK se piden
    # aparte, por campo, bajo demanda: ver fk_choices_view.
    modelos = {}
    grupos = {}
    orden_modelo = 0
    for orden, grupo in enumerate(SECCIONES_ETL):
        for nombre in grupo["entidades"]:
            try:
                modelo_cls = apps.get_model("app", nombre)
            except LookupError:
                continue
            campos = []
            for field in modelo_cls._meta.get_fields():
                if field.is_relation and not hasattr(field, "column"):
                    continue
                if field.name in ("id", "created_at", "updated_at"):
                    continue
                # CoberturaManual.unidad_muestreo se auto-vincula a la Unidad de
                # Muestreo de la misma fila (igual que Parcela -> UnidadMuestreo)
                # y CoberturaManual.tipo se resuelve aparte, desde el selector
                # "tipo_cobertura" del mapeo (ver _procesar_fila_cobertura): no
                # tiene sentido ofrecerlos como campo_destino normal. "valor" sí
                # queda seleccionable: es el destino al que el usuario mapea la
                # columna con el texto reportado (ver _procesar_fila_cobertura,
                # que lo resuelve/crea como ValorClasificacionTipo en vez de
                # guardarlo como texto libre).
                if nombre == "CoberturaManual" and field.name in ("unidad_muestreo", "tipo"):
                    continue
                # DisturbioManual.unidad_muestreo se auto-vincula a la
                # Unidad de Muestreo de la misma fila (mismo criterio que
                # CoberturaManual.unidad_muestreo arriba). DisturbioManual.tipo
                # se auto-vincula también, al ClasificacionTipo fijo "Disturbio"
                # (a diferencia de Cobertura, acá solo hay un sistema de
                # clasificación posible, no se le pide elegir al usuario).
                if nombre == "DisturbioManual" and field.name in ("unidad_muestreo", "tipo"):
                    continue
                # UnidadMuestreo.sitio se vincula solo (igual que
                # CoberturaManual.unidad_muestreo arriba): al guardar la sección
                # Sitio, _procesar_filas la reprocesa junto con Unidad
                # Experimental/Unidad de Muestreo y engancha por la fila del
                # archivo, sin que el usuario mapee una columna acá.
                if nombre == "UnidadMuestreo" and field.name == "sitio":
                    continue
                campo_catalogo = campo_to_catalogo(field, nombre_modelo=nombre)
                # CoberturaManual.valor es un FK a ValorClasificacionTipo, pero
                # el wizard lo debe tratar como texto libre (igual que el viejo
                # Cobertura.nombre): la columna de origen trae el valor
                # reportado, no la referencia a una fila ya existente -
                # _procesar_fila_cobertura resuelve/crea el
                # ValorClasificacionTipo solo.
                if nombre == "CoberturaManual" and field.name == "valor":
                    campo_catalogo.update({"tipo": "string", "tipo_raw": "CharField", "es_fk": False, "modelo_fk": None, "max_length": 160})
                # DisturbioManual.valor es un FK a ValorClasificacionTipo,
                # pero el wizard lo debe tratar como texto libre (mismo criterio
                # que CoberturaManual.valor arriba): la columna de origen trae
                # el nombre del disturbio reportado, no la referencia a una
                # fila ya existente - _procesar_fila_disturbio resuelve/crea
                # el ValorClasificacionTipo solo.
                if nombre == "DisturbioManual" and field.name == "valor":
                    campo_catalogo.update({"tipo": "string", "tipo_raw": "CharField", "es_fk": False, "modelo_fk": None, "max_length": 160})
                campos.append(campo_catalogo)
            if campos:
                modelos[nombre] = campos
                grupos[nombre] = {
                    "nombre": grupo["nombre"],
                    "icono": grupo["icono"],
                    "orden": orden,
                    "orden_modelo": orden_modelo,
                }
                orden_modelo += 1

    # Para el selector "sistema de clasificación" que el wizard muestra junto
    # a CoberturaManual.valor (ver _procesar_fila_cobertura): se manda acá,
    # junto con el resto de los metadatos de mapeo, para no agregar un fetch
    # aparte. "codigo" se mantiene por compatibilidad con el contrato que ya
    # consume el frontend (TipoCobertura.codigo) — ahora es ClasificacionTipo.nombre.
    tipos_cobertura = [
        {"id": ct["id"], "codigo": ct["nombre"], "nombre": ct["nombre"]}
        for ct in ClasificacionTipo.objects.filter(categoria="Cobertura Vegetal").values("id", "nombre")
    ]

    return JsonResponse(
        {"modelos": modelos, "grupos": grupos, "tipos_cobertura": tipos_cobertura},
        json_dumps_params={"ensure_ascii": False},
    )


def fk_choices_view(request):
    """Instancias existentes de un solo campo FK, pedidas bajo demanda por el
    wizard (al mostrar el selector de ese campo) en vez de precargarse todas
    de una vez en campos_destino."""
    modelo_nombre = request.GET.get("modelo")
    campo_nombre = request.GET.get("campo")
    if not modelo_nombre or not campo_nombre:
        return JsonResponse({"error": "Se requieren los parámetros 'modelo' y 'campo'."}, status=400)

    try:
        modelo_cls = apps.get_model("app", modelo_nombre)
    except LookupError:
        return JsonResponse({"error": f"El modelo '{modelo_nombre}' no existe."}, status=404)

    try:
        field = modelo_cls._meta.get_field(campo_nombre)
    except FieldDoesNotExist:
        return JsonResponse({"error": f"El campo '{campo_nombre}' no existe en '{modelo_nombre}'."}, status=404)

    if field.__class__.__name__ != "ForeignKey":
        return JsonResponse({"error": f"'{campo_nombre}' no es un campo FK."}, status=400)

    proyecto = None
    fuente_id = request.GET.get("fuente")
    if fuente_id:
        proyecto = (
            FuenteDatos.objects.filter(pk=fuente_id)
            .values_list("proyecto_id", flat=True)
            .first()
        )

    return JsonResponse(
        {"choices": fk_choices(field, proyecto=proyecto)},
        json_dumps_params={"ensure_ascii": False},
    )


# Campos donde tiene sentido "¿ya existe esto en el proyecto?": ambos se
# identifican por nombre dentro del proyecto (UnidadMuestreo vía su
# UnidadExperimental), que es justo lo que un regex de extracción intenta
# reproducir para reusar el registro en vez de duplicarlo.
_RESOLVERS_EXISTENCIA = {
    ("UnidadExperimental", "nombre"): lambda proyecto_id, valores: set(
        apps.get_model("app", "UnidadExperimental")
        .objects.filter(proyecto_id=proyecto_id, nombre__in=valores)
        .values_list("nombre", flat=True)
    ),
    ("UnidadMuestreo", "nombre"): lambda proyecto_id, valores: set(
        apps.get_model("app", "UnidadMuestreo")
        .objects.filter(unidad_experimental__proyecto_id=proyecto_id, nombre__in=valores)
        .values_list("nombre", flat=True)
    ),
}


@csrf_exempt
def verificar_existencia(request):
    """Para valores ya resueltos en el navegador (p. ej. el resultado de aplicar
    un regex), dice cuáles coinciden con un registro que ya existe en el
    proyecto de la fuente. Se usa en la vista previa del regex del paso 2 para
    avisar si el mapeo actual va a reutilizar una unidad existente o crear una
    nueva. Solo soporta los campos de `_RESOLVERS_EXISTENCIA`; el resto
    responde `soportado: false` para que el frontend no muestre nada.
    """
    if request.method != "POST":
        return JsonResponse({"error": "Método no permitido"}, status=405)
    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "JSON inválido"}, status=400)

    fuente_id = body.get("fuente_id")
    modelo = body.get("modelo", "")
    campo = body.get("campo", "")
    valores = [str(v) for v in (body.get("valores") or []) if str(v).strip()]

    resolver = _RESOLVERS_EXISTENCIA.get((modelo, campo))
    if not fuente_id or not valores or not resolver:
        return JsonResponse({"existentes": [], "soportado": bool(resolver)})

    proyecto_id = FuenteDatos.objects.filter(pk=fuente_id).values_list("proyecto_id", flat=True).first()
    if not proyecto_id:
        return JsonResponse({"existentes": [], "soportado": True})

    existentes = resolver(proyecto_id, set(valores))
    return JsonResponse({"existentes": sorted(existentes), "soportado": True})


def regex_sugerido(request):
    """Busca, dentro del mismo proyecto, el último regex que otra carga ya usó
    para llenar el mismo campo destino (p. ej. `UnidadExperimental.nombre`) y
    lo propone como punto de partida. Evita que cada carga nueva del mismo
    proyecto tenga que redescubrir a mano el patrón que separa sus columnas
    compuestas (ej. `SWAMP_<gas>_<unidad>_<n>`).
    """
    fuente_id = request.GET.get("fuente")
    modelo = request.GET.get("modelo", "")
    campo = request.GET.get("campo", "")
    if not fuente_id or not modelo or not campo:
        return JsonResponse({"regex_patron": None})

    proyecto_id = FuenteDatos.objects.filter(pk=fuente_id).values_list("proyecto_id", flat=True).first()
    if not proyecto_id:
        return JsonResponse({"regex_patron": None})

    mapeo = (
        MapeoColumna.objects
        .filter(
            carga__fuente__proyecto_id=proyecto_id,
            modelo_destino=modelo,
            campo_destino=campo,
            transformacion="regex",
        )
        .exclude(regex_patron="")
        .order_by("-created_at")
        .values("regex_patron", "columna_origen", "carga__fuente__nombre")
        .first()
    )
    if not mapeo:
        return JsonResponse({"regex_patron": None})

    return JsonResponse({
        "regex_patron": mapeo["regex_patron"],
        "columna_origen": mapeo["columna_origen"],
        "fuente_nombre": mapeo["carga__fuente__nombre"],
    }, json_dumps_params={"ensure_ascii": False})


@csrf_exempt
@requiere_nivel("reportador")
def mapeo_carga(request, fuente_id, carga_id):
    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    if request.method == "GET":
        # `hoja` es opcional: sin ella se mantiene el comportamiento previo
        # (todos los mapeos de la carga, columnas_raw/total_filas de la hoja
        # activa) para no romper la vista de solo lectura EtlMapeo.tsx; con
        # ella, se acota a esa hoja -la que usa el asistente de mapeo, que
        # ahora puede tener varias hojas mapeadas en una misma carga-.
        hoja = request.GET.get("hoja")
        mapeos_qs = carga.mapeos if hoja is None else carga.mapeos.filter(hoja=hoja)
        mapeos = list(
            mapeos_qs.values(
                "columna_origen", "hoja_origen", "modelo_destino", "campo_destino",
                "transformacion", "regex_patron", "regex_patrones_alternativos", "factor_escala", "mapeo_valores",
                "valor_constante", "estrategia_nulos", "valor_relleno_manual", "tipo_cobertura", "gas_fijo",
                "orden_dominancia", "fuente_externa", "estrategia_invalido",
                tipo_cobertura_nombre=models.F("tipo_cobertura__nombre"),
            )
        )
        info_hoja = carga.hojas.get(hoja) if hoja is not None else None
        return JsonResponse({
            "carga_id": carga.pk,
            "fuente_id": carga.fuente_id,
            "fuente_nombre": carga.fuente.nombre,
            "estado": carga.estado,
            "columnas_raw": info_hoja["columnas_raw"] if info_hoja else carga.columnas_raw,
            "total_filas": info_hoja["total_filas"] if info_hoja else carga.total_filas,
            "mapeos": mapeos,
        }, json_dumps_params={"ensure_ascii": False})

    if request.method == "POST":
        try:
            body = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({"error": "JSON inválido"}, status=400)

        items = body.get("mapeos")
        if not isinstance(items, list):
            return JsonResponse({"error": "Se esperaba un array en 'mapeos'"}, status=400)

        # Un mismo campo destino no puede recibir dos columnas de origen
        # distintas dentro de la misma hoja: en _armar_kwargs_modelo_fila la
        # última mapeo procesada pisa el valor de la anterior sin avisar
        # (pasó con "nombre unidad de muestreo" pisando a "nombre unidad
        # experimental" sobre UnidadExperimental.nombre, dejando
        # UnidadMuestreo sin mapear del todo y esas filas sin vínculo a
        # sitio). Se corta acá para que el error salga al guardar el mapeo,
        # no como filas importadas sin geolocalizar.
        destinos = {}
        for item in items:
            modelo_destino = item.get("modelo_destino", "")
            campo_destino = item.get("campo_destino", "")
            if not modelo_destino or not campo_destino or item.get("transformacion") == "ignorar":
                continue
            columna_origen = (item.get("columna_origen") or "").strip()
            clave = (modelo_destino, campo_destino)
            previa = destinos.get(clave)
            if previa is not None and previa != columna_origen:
                return JsonResponse(
                    {
                        "error": (
                            f'"{modelo_destino}.{campo_destino}" está mapeado a dos columnas distintas '
                            f'("{previa}" y "{columna_origen}"): cada campo destino solo puede recibir '
                            "una columna de origen. Revisa el mapeo de esta hoja."
                        )
                    },
                    status=400,
                )
            destinos[clave] = columna_origen

        # Registrar mapeos para una carga ya importada (ver "Registrar
        # columnas sin mapear" en EtlMapeo.tsx) es seguro incluso para
        # modelos "evento" (_MODELOS_EVENTO, p. ej. MuestraAmbiental): al
        # reprocesar (ver importar_carga → es_correccion en _procesar_filas),
        # las filas que ya existían se reutilizan por coincidencia exacta en
        # vez de duplicarse, y solo se crean las genuinamente nuevas.

        # Hoja a la que pertenece este lote de mapeos -el asistente guarda de
        # a una hoja por vez, aunque la carga en conjunto pueda tener varias-.
        hoja = body.get("hoja", "")

        # parcial=True: guardado incremental de columnas sueltas; no cambia el estado
        parcial = bool(body.get("parcial"))

        try:
            guardados = 0
            # Clave (columna_origen, modelo_destino, campo_destino): una misma
            # columna origen puede mapear a más de un destino (p. ej. "ID" como
            # nombre de UnidadExperimental vía regex, y completo como nombre de
            # UnidadMuestreo), así que ya no alcanza con columna_origen sola.
            enviados = set()
            for item in items:
                columna_origen = (item.get("columna_origen") or "").strip()
                if not columna_origen:
                    continue
                modelo_destino = item.get("modelo_destino", "")
                campo_destino = item.get("campo_destino", "")
                factor_escala_raw = item.get("factor_escala")
                if factor_escala_raw in (None, ""):
                    factor_escala = None
                else:
                    try:
                        factor_escala = decimal.Decimal(str(factor_escala_raw))
                    except decimal.InvalidOperation:
                        return JsonResponse(
                            {"error": f'factor_escala inválido para la columna "{columna_origen}": {factor_escala_raw!r}'},
                            status=400,
                        )
                tipo_cobertura_raw = item.get("tipo_cobertura")
                tipo_cobertura_id = None
                if modelo_destino == "CoberturaManual" and not _es_vacio(tipo_cobertura_raw):
                    try:
                        tipo_cobertura_id = int(tipo_cobertura_raw)
                    except (TypeError, ValueError):
                        return JsonResponse(
                            {"error": f'tipo_cobertura inválido para la columna "{columna_origen}": {tipo_cobertura_raw!r}'},
                            status=400,
                        )

                orden_dominancia_raw = item.get("orden_dominancia") or ""
                orden_dominancia = ""
                if modelo_destino == "CoberturaManual" and campo_destino == "porcentaje" and orden_dominancia_raw:
                    if orden_dominancia_raw not in dict(MapeoColumna._meta.get_field("orden_dominancia").choices):
                        return JsonResponse(
                            {"error": f'orden_dominancia inválido para la columna "{columna_origen}": {orden_dominancia_raw!r}'},
                            status=400,
                        )
                    orden_dominancia = orden_dominancia_raw

                fuente_externa_raw = item.get("fuente_externa")
                fuente_externa_id = None
                if modelo_destino == "ExposicionExterna" and not _es_vacio(fuente_externa_raw):
                    try:
                        fuente_externa_id = int(fuente_externa_raw)
                    except (TypeError, ValueError):
                        return JsonResponse(
                            {"error": f'fuente_externa inválido para la columna "{columna_origen}": {fuente_externa_raw!r}'},
                            status=400,
                        )

                gas_fijo_raw = item.get("gas_fijo") or ""
                gas_fijo = ""
                if modelo_destino == "SubmuestraGEI" and campo_destino == "valor" and gas_fijo_raw:
                    if gas_fijo_raw not in dict(MapeoColumna.GAS_CHOICES_MAPEO):
                        return JsonResponse(
                            {"error": f'gas_fijo inválido para la columna "{columna_origen}": {gas_fijo_raw!r}'},
                            status=400,
                        )
                    gas_fijo = gas_fijo_raw

                # hoja_origen: si la columna viene de otra hoja del mismo
                # archivo (mapeo cruzado), vacío/igual a `hoja` = misma hoja.
                hoja_origen_raw = (item.get("hoja_origen") or "").strip()
                hoja_origen = "" if hoja_origen_raw == hoja else hoja_origen_raw

                MapeoColumna.objects.update_or_create(
                    carga=carga,
                    hoja=hoja,
                    columna_origen=columna_origen,
                    modelo_destino=modelo_destino,
                    campo_destino=campo_destino,
                    defaults={
                        "hoja_origen": hoja_origen,
                        "transformacion": item.get("transformacion", "directo"),
                        "regex_patron": item.get("regex_patron", ""),
                        "regex_patrones_alternativos": item.get("regex_patrones_alternativos") or [],
                        "factor_escala": factor_escala,
                        "mapeo_valores": item.get("mapeo_valores") or {},
                        "valor_constante": item.get("valor_constante", ""),
                        "estrategia_nulos": item.get("estrategia_nulos")
                        if item.get("estrategia_nulos") in dict(MapeoColumna.ESTRATEGIA_NULOS_CHOICES)
                        else "dejar_null",
                        "valor_relleno_manual": item.get("valor_relleno_manual", ""),
                        "tipo_cobertura_id": tipo_cobertura_id,
                        "orden_dominancia": orden_dominancia,
                        "fuente_externa_id": fuente_externa_id,
                        "gas_fijo": gas_fijo,
                    },
                )
                enviados.add((columna_origen, modelo_destino, campo_destino))
                guardados += 1

            # Esta limpieza asume que el payload trae el estado COMPLETO de la
            # hoja (columnas + atributos manuales): lo que ya no venga se
            # elimina (p. ej. un atributo manual que se quitó o se re-apuntó a
            # otro campo, o un destino extra removido). Esa suposición solo
            # vale para el guardado completo (`parcial=False`, el asistente de
            # mapeo). El guardado incremental de UNA columna suelta
            # (`parcial=True`, ver "Mapear" columna por columna en la vista
            # tipo Excel -`handleMapearColumna` en EtlUploadBronce.tsx-) NO
            # reenvía el resto de los mapeos ya guardados de esa hoja: correr
            # esta limpieza ahí borraba TODO lo demás (incluido un regex
            # armado a mano en CorregirMasivoModal.tsx) con solo mapear una
            # columna más. Acotado a `hoja`: si no, borraría los mapeos de las
            # demás hojas de esta misma carga, que no vienen en este payload.
            if not parcial:
                claves_actuales = set(
                    carga.mapeos.filter(hoja=hoja).values_list("columna_origen", "modelo_destino", "campo_destino")
                )
                for columna, modelo, campo in claves_actuales - enviados:
                    carga.mapeos.filter(
                        hoja=hoja, columna_origen=columna, modelo_destino=modelo, campo_destino=campo,
                    ).delete()

            # No degradar una carga ya importada de vuelta a "mapeado": esta
            # rama también se usa para registrar columnas sueltas en una
            # carga que ya se terminó de importar (ver arriba).
            if not parcial and carga.estado != "importado":
                carga.estado = "mapeado"
                carga.save(update_fields=["estado"])

            return JsonResponse({"ok": True, "guardados": guardados})
        except Exception as exc:
            return JsonResponse({"error": str(exc)}, status=500)

    if request.method == "DELETE":
        if carga.estado == "importado":
            return JsonResponse(
                {"error": "Esta carga ya fue importada: el mapeo no se puede modificar."}, status=409,
            )

        hoja = (request.GET.get("hoja") or "").strip()
        if not hoja:
            return JsonResponse({"error": "Parámetro 'hoja' requerido"}, status=400)

        # Vacía TODO el mapeo de esa hoja -para cuando se mapeó por error con
        # la pestaña de hoja equivocada activa: cambiar de pestaña es un
        # cambio de estado local (ver `handleCambiarHoja` en EtlUpload.tsx),
        # así que el mapeo viejo bajo la hoja anterior nunca se borra solo
        # -el cleanup incremental de más arriba está acotado a la hoja que
        # se está guardando, a propósito, para no borrar sin querer el
        # trabajo de otras hojas que sí mapean el mismo modelo-.
        borrados, _ = carga.mapeos.filter(hoja=hoja).delete()
        return JsonResponse({"ok": True, "borrados": borrados})

    return JsonResponse({"error": "Método no permitido"}, status=405)


def _to_python(val):
    if val is None:
        return None
    if isinstance(val, float) and math.isnan(val):
        return None
    try:
        import numpy as np
        if isinstance(val, (np.integer,)):
            return int(val)
        if isinstance(val, (np.floating,)):
            return None if math.isnan(float(val)) else float(val)
        if isinstance(val, (np.bool_,)):
            return bool(val)
    except ImportError:
        pass
    return val


def _es_vacio(val):
    if val is None:
        return True
    if isinstance(val, float) and math.isnan(val):
        return True
    if isinstance(val, str) and val.strip() == "":
        return True
    # pandas representa una fecha/hora faltante como NaT (no como None ni
    # NaN), p. ej. tras un pd.to_datetime(..., errors="coerce"). Sin este
    # chequeo, un NaT se cuela como valor "real" y revienta más adelante en
    # _coercionar_valor con "NaTType does not support utcoffset".
    if pd.isna(val):
        return True
    return False


def _es_fk(field):
    """True para ForeignKey y OneToOneField (esta última no aparece con ese
    nombre de clase, pero se comporta igual como relación N:1 con columna)."""
    return type(field).__name__ in ("ForeignKey", "OneToOneField")


def _choices_de_campo(field):
    """Choices efectivas de un campo: las declaradas en Django, o -para FK sin
    choices propias- las instancias existentes del modelo relacionado."""
    choices = getattr(field, "choices", None)
    if choices:
        return [(str(valor), etiqueta) for valor, etiqueta in choices]
    if _es_fk(field):
        return [(c["valor"], c["etiqueta"]) for c in fk_choices(field)]
    return None


_RE_HORA_MERIDIANO = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}(?:\.\d+)?))?\s*([ap]\.?\s*m\.?)\s*$", re.IGNORECASE)


def _sugerir_hora(valor):
    """Si `valor` tiene forma de hora con sufijo a. m./p. m. pero el formato
    estricto (el que exige Django) lo rechaza -por contradicción entre la
    hora en 24h y el sufijo, p. ej. "14:29:00 a. m."-, devuelve una
    *sugerencia* de interpretación (ignorando el sufijo) para que el usuario
    la confirme o la corrija en la UI. No se aplica automáticamente. Si el
    valor no aplica o ya es válido tal cual, devuelve None."""
    match = _RE_HORA_MERIDIANO.match(str(valor).strip())
    if not match:
        return None
    try:
        pd.to_datetime(valor)
        return None  # ya es válido en formato estricto, no hay ambigüedad
    except Exception:
        pass
    hora, minuto, segundo = match.group(1), match.group(2), match.group(3) or "00"
    candidato = f"{hora}:{minuto}:{segundo}"
    try:
        return pd.to_datetime(candidato).strftime("%H:%M:%S")
    except Exception:
        return None


def _sugerir_valor_catalogo(valor, opciones):
    """Si `valor` no está entre `opciones` (choices/FK del campo destino)
    pero se parece a alguna -ej. "Bogota" sin tilde vs. "Bogotá" del
    catálogo-, devuelve la opción más parecida como *sugerencia* para que el
    usuario la confirme o la corrija (mismo criterio no vinculante que
    `_sugerir_hora`). `None` si no hay opciones o ninguna es lo bastante
    parecida -alimenta `valores_invalidos_columna_bronce`, para errores
    `fuera_de_vocabulario`.

    `opciones` acepta tanto una lista plana de códigos (FK sin etiqueta
    propia) como pares `(codigo, etiqueta)` de choices de Django -el archivo
    de origen a veces trae la etiqueta legible completa en vez del código
    corto que espera el campo (ej. "Localización exacta" en vez de
    "exacta"), así que también se compara contra la etiqueta y, si matchea,
    la sugerencia devuelta es igual el código, no la etiqueta."""
    if not opciones:
        return None
    pares = [(str(o[0]), str(o[1])) if isinstance(o, (tuple, list)) else (str(o), str(o)) for o in opciones]
    valor_str = str(valor)

    etiquetas = [etiqueta for _, etiqueta in pares]
    coincidencia_etiqueta = difflib.get_close_matches(valor_str, etiquetas, n=1, cutoff=0.6)
    if coincidencia_etiqueta:
        for codigo, etiqueta in pares:
            if etiqueta == coincidencia_etiqueta[0]:
                return codigo

    codigos = [codigo for codigo, _ in pares]
    coincidencias = difflib.get_close_matches(valor_str, codigos, n=1, cutoff=0.5)
    return coincidencias[0] if coincidencias else None


def _aplicar_estrategia_nulos(df, mapeos):
    """Aplica sobre el propio DataFrame -antes de validar/previsualizar/
    importar- lo que el usuario eligió para los nulos de cada columna
    mapeada: 'rellenar' repite hacia abajo el último valor visto; 'manual'
    usa un valor fijo. 'dejar_null' e 'ignorar_fila' no tocan el DataFrame
    ('ignorar_fila' se resuelve fila por fila en _procesar_filas)."""
    for mapeo in mapeos:
        if mapeo.columna_origen not in df.columns:
            continue
        if mapeo.estrategia_nulos == "rellenar":
            df[mapeo.columna_origen] = df[mapeo.columna_origen].ffill()
        elif mapeo.estrategia_nulos == "manual" and not _es_vacio(mapeo.valor_relleno_manual):
            df[mapeo.columna_origen] = df[mapeo.columna_origen].fillna(mapeo.valor_relleno_manual)


def _resolver_valor_columna(val, mapeo):
    """Aplica la transformación de la columna (regex, escala) y/o la
    traducción de mapeo_valores (origen -> destino) de una columna mapeada a
    un campo con choices, igual que hace la UI antes de guardar."""
    if _es_vacio(val):
        return None
    if mapeo.transformacion == "regex" and mapeo.regex_patron:
        # Prueba el patrón principal y, si no matchea, los alternativos en
        # orden (`regex_patrones_alternativos`) -cubre el caso de una
        # columna origen con más de una convención de nombres, donde un
        # subconjunto de valores no encaja en el patrón general (ver
        # CorregirMasivoModal.tsx, previsualización agrupada por segmentos).
        texto = str(val)
        match = None
        for patron in [mapeo.regex_patron, *mapeo.regex_patrones_alternativos]:
            try:
                match = re.search(patron, texto)
            except re.error as exc:
                # Python (a diferencia de JS, que se usa en la vista previa
                # del frontend) exige que los lookbehind sean de ancho fijo,
                # entre otras restricciones propias de su motor de regex.
                raise ValueError(
                    f'Un patrón regex de la columna "{mapeo.columna_origen}" no es válido para Python: {exc}'
                ) from exc
            if match:
                break
        if not match:
            return None
        val = match.group(1) if match.lastindex else match.group(0)
    if mapeo.transformacion == "escala" and mapeo.factor_escala is not None:
        # Convierte unidades multiplicando por el factor (p. ej. 0.01 para
        # centímetros -> metros). Acepta coma decimal (notación española)
        # además de punto, igual que muchos de los archivos fuente reales.
        texto = str(val).strip().replace(",", ".")
        try:
            val = float(texto) * float(mapeo.factor_escala)
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f'La columna "{mapeo.columna_origen}" tiene un valor no numérico ("{val}") '
                f"y no se le puede aplicar el factor de escala."
            ) from exc
    if mapeo.mapeo_valores:
        return mapeo.mapeo_valores.get(str(val), val)
    return val


# Claves que ya se usan implícitamente para relacionar las hojas de
# metodología (CO2, CH4, Clima, MOM, COS, Biomasa comparten estas dos
# columnas) — se reutilizan para cruzar filas cuando un atributo de una
# sección se mapea desde una columna que vive en otra hoja del mismo
# archivo (`MapeoColumna.hoja_origen`).
_CLAVES_JOIN_HOJAS = ["nombre unidad de muestreo", "nombre unidad experimental"]


def _resolver_columna_hoja_cruzada(df_actual, df_origen, columna_origen):
    """Alinea `columna_origen` de `df_origen` (otra hoja) contra las filas de
    `df_actual`, cruzando por la primera clave de `_CLAVES_JOIN_HOJAS`
    presente como columna literal en ambos DataFrames. Devuelve
    (serie, advertencia): `serie` queda indexada igual que `df_actual`, con
    NaN donde no hubo fila correspondiente en `df_origen`; `advertencia` es
    None si no hay problema, o un dict con forma de resultado de validación
    (mismo shape que devuelve _validar_columna) si falta la clave de cruce o
    quedaron filas sin correspondencia."""
    clave = next(
        (c for c in _CLAVES_JOIN_HOJAS if c in df_actual.columns and c in df_origen.columns),
        None,
    )
    if clave is None:
        advertencia = {
            "advertencia": "sin_clave_cruce",
            "columna": columna_origen,
            "errores": [],
            "mensaje": (
                f"No se pudo cruzar la columna '{columna_origen}' de otra hoja: falta una columna "
                f"clave común entre ambas hojas ({', '.join(_CLAVES_JOIN_HOJAS)})."
            ),
        }
        return pd.Series([None] * len(df_actual), index=df_actual.index), advertencia

    origen_sin_dup = df_origen.drop_duplicates(subset=clave, keep="first")
    if columna_origen == clave:
        # Caso borde: la columna que se quiere cruzar ES la clave de cruce
        # (p. ej. mapear "nombre" desde otra hoja usando justo la columna
        # "nombre unidad de muestreo" como origen). set_index() la saca de
        # las columnas, así que no se puede indexar por su propio nombre
        # después — el valor resuelto es, por definición, la propia clave.
        lookup = pd.Series(origen_sin_dup[clave].values, index=origen_sin_dup[clave].values)
    else:
        lookup = origen_sin_dup.set_index(clave)[columna_origen]
    serie = df_actual[clave].map(lookup)

    sin_correspondencia = int(serie.isna().sum())
    advertencia = None
    if sin_correspondencia > 0:
        advertencia = {
            "advertencia": "filas_sin_cruce",
            "columna": columna_origen,
            "errores": [],
            "mensaje": (
                f"{sin_correspondencia} fila(s) no tienen un valor correspondiente en la otra "
                f"hoja al cruzar por '{clave}'."
            ),
        }
    return serie, advertencia


def _validar_columna(df, mapeo, dfs_por_hoja=None):
    columna_origen = mapeo.columna_origen
    modelo_destino = mapeo.modelo_destino
    campo_destino = mapeo.campo_destino
    try:
        modelo_cls = apps.get_model("app", modelo_destino)
    except LookupError:
        return {"advertencia": "modelo_o_campo_no_encontrado", "columna": columna_origen, "errores": []}

    try:
        field = modelo_cls._meta.get_field(campo_destino)
    except Exception:
        return {"advertencia": "modelo_o_campo_no_encontrado", "columna": columna_origen, "errores": []}

    advertencia_cruce = None
    if mapeo.hoja_origen and mapeo.hoja_origen != mapeo.hoja:
        df_origen = (dfs_por_hoja or {}).get(mapeo.hoja_origen)
        if df_origen is None or columna_origen not in df_origen.columns:
            return {"advertencia": "modelo_o_campo_no_encontrado", "columna": columna_origen, "errores": []}
        serie, advertencia_cruce = _resolver_columna_hoja_cruzada(df, df_origen, columna_origen)
        if advertencia_cruce is not None and advertencia_cruce["advertencia"] == "sin_clave_cruce":
            return advertencia_cruce
    else:
        if columna_origen not in df.columns:
            return {"advertencia": "modelo_o_campo_no_encontrado", "columna": columna_origen, "errores": []}
        serie = df[columna_origen]

    errores = []

    # CoberturaManual.valor y DisturbioManual.valor son FK a
    # ValorClasificacionTipo, pero el texto de origen es el valor reportado
    # (ej. "4.1.2. Turberas", "Sequía"), no el pk de una fila ya existente:
    # _procesar_fila_cobertura/_procesar_fila_disturbio lo resuelven/crean a
    # partir de ese texto al momento de escribir (ver _procesar_filas),
    # igual que ya lo trata `campos_destino` de cara al frontend (es_fk:
    # False). Sin este mismo trato acá, la validación genérica de FK usa
    # los pks de ValorClasificacionTipo como "choices" y el texto de origen
    # nunca matchea -ningún valor pasaría nunca, mapeo "directo" o con
    # mapeo_valores-.
    es_cobertura_valor_texto = modelo_destino in ("CoberturaManual", "DisturbioManual") and campo_destino == "valor"

    campo_requerido = not getattr(field, "blank", True) and not getattr(field, "null", True)
    max_length = 160 if es_cobertura_valor_texto else getattr(field, "max_length", None)
    choices = None if es_cobertura_valor_texto else _choices_de_campo(field)
    choices_valores = {v for v, _ in choices} if choices else None

    tipo_campo = "CharField" if es_cobertura_valor_texto else type(field).__name__

    advertencias = []

    for idx, val_crudo in serie.items():
        fila = int(idx) + 2
        try:
            val = _resolver_valor_columna(val_crudo, mapeo)
        except ValueError as exc:
            errores.append({
                "fila": fila,
                "valor": _to_python(val_crudo),
                "tipo": "tipo_invalido",
                "mensaje": str(exc),
            })
            continue
        py_val = _to_python(val)

        if val is None:
            # "ignorar_fila": el usuario ya decidió que estas filas no crean
            # el registro, así que no es un error de validación bloqueante.
            if campo_requerido and mapeo.estrategia_nulos != "ignorar_fila":
                errores.append({
                    "fila": fila,
                    "valor": None,
                    "tipo": "nulo_obligatorio",
                    "mensaje": "Campo requerido vacío",
                })
            continue

        if tipo_campo in ("FloatField", "DecimalField"):
            try:
                float(val)
            except (ValueError, TypeError):
                errores.append({
                    "fila": fila,
                    "valor": py_val,
                    "tipo": "tipo_invalido",
                    "mensaje": "No se puede convertir a número",
                })
                continue

        elif tipo_campo in ("IntegerField", "PositiveIntegerField", "PositiveSmallIntegerField",
                            "SmallIntegerField", "BigIntegerField"):
            try:
                int(float(val))
            except (ValueError, TypeError):
                errores.append({
                    "fila": fila,
                    "valor": py_val,
                    "tipo": "tipo_invalido",
                    "mensaje": "No se puede convertir a entero",
                })
                continue

        elif tipo_campo in ("DateField", "DateTimeField"):
            try:
                pd.to_datetime(val)
            except Exception:
                errores.append({
                    "fila": fila,
                    "valor": py_val,
                    "tipo": "tipo_invalido",
                    "mensaje": "No se puede interpretar como fecha",
                })
                continue

        elif tipo_campo == "TimeField":
            try:
                pd.to_datetime(val)
            except Exception:
                errores.append({
                    "fila": fila,
                    "valor": py_val,
                    "tipo": "tipo_invalido",
                    "mensaje": "No se puede interpretar como hora",
                })
                continue

        if max_length is not None:
            if len(str(val)) > max_length:
                error_longitud = {
                    "fila": fila,
                    "valor": py_val,
                    "tipo": "longitud_excedida",
                    "mensaje": f"Longitud {len(str(val))} supera el máximo de {max_length}",
                }
                # Igual que fuera_de_vocabulario: con estrategia_invalido='aceptar'
                # no bloquea la fila, queda como advertencia. Pero a diferencia de
                # choices, max_length SÍ es una restricción real de la columna en
                # la base de datos -si el valor crudo sigue superando el límite al
                # promover, igual fallaría el insert-, así que esto solo es seguro
                # para campos cuyo max_length ya se amplió a propósito para admitir
                # valores fuera de catálogo (ver estado_conservacion).
                if mapeo.estrategia_invalido == "aceptar":
                    advertencias.append(error_longitud)
                else:
                    errores.append(error_longitud)
                continue

        if choices_valores is not None:
            if val not in choices_valores and str(val) not in choices_valores:
                error_vocabulario = {
                    "fila": fila,
                    "valor": py_val,
                    "tipo": "fuera_de_vocabulario",
                    "mensaje": f"Valor no permitido. Opciones: {sorted(str(v) for v in choices_valores)}",
                }
                # estrategia_invalido='aceptar': no bloquea la fila -el valor
                # crudo se guarda igual al promover, _armar_kwargs_modelo_fila
                # no valida choices- pero queda visible como advertencia (no
                # error) para corregir después sin perder el dato ya cargado.
                if mapeo.estrategia_invalido == "aceptar":
                    advertencias.append(error_vocabulario)
                else:
                    errores.append(error_vocabulario)

    total = len(serie)
    resultado = {
        "columna": columna_origen,
        "modelo_destino": modelo_destino,
        "campo_destino": campo_destino,
        "total": total,
        "ok": total - len(errores),
        "errores": errores,
        "advertencias": advertencias,
    }
    if advertencia_cruce is not None:
        resultado["advertencia_cruce"] = advertencia_cruce["mensaje"]
    # Aviso no bloqueante cuando esta columna tiene un default de catálogo
    # (`_DEFAULTS_CAMPOS_CATALOGO_BRONCE`, ver `_crear_mapeos_automaticos_bronce`):
    # `_aplicar_estrategia_nulos` ya relleno los vacíos ANTES de esta validación
    # (por eso acá no aparecen como "Campo requerido vacío"), así que se cuenta
    # cuántas filas quedaron en el valor default para dejarlo visible igual,
    # sin bloquear la fila.
    if mapeo.estrategia_nulos == "manual" and not _es_vacio(mapeo.valor_relleno_manual):
        rellenadas = sum(1 for v in serie if str(v) == mapeo.valor_relleno_manual)
        if rellenadas:
            resultado["advertencia_relleno"] = (
                f"{rellenadas} fila(s) sin valor completadas automáticamente con "
                f"'{mapeo.valor_relleno_manual}'"
            )
    return resultado


def _validar_constante(mapeo, total_filas):
    """Valida el valor fijo de un atributo manual contra el campo destino (una sola vez, aplica a todas las filas)."""
    try:
        modelo_cls = apps.get_model("app", mapeo.modelo_destino)
        field = modelo_cls._meta.get_field(mapeo.campo_destino)
    except Exception:
        return {"advertencia": "modelo_o_campo_no_encontrado", "columna": mapeo.columna_origen, "errores": []}

    val = mapeo.valor_constante
    errores = []
    campo_requerido = not getattr(field, "blank", True) and not getattr(field, "null", True)
    max_length = getattr(field, "max_length", None)
    choices = _choices_de_campo(field)
    tipo_campo = type(field).__name__

    if _es_vacio(val):
        if campo_requerido:
            errores.append({"fila": None, "valor": None, "tipo": "nulo_obligatorio", "mensaje": "Campo requerido vacío"})
    else:
        if tipo_campo in ("FloatField", "DecimalField"):
            try:
                float(val)
            except (ValueError, TypeError):
                errores.append({"fila": None, "valor": val, "tipo": "tipo_invalido", "mensaje": "No se puede convertir a número"})
        elif tipo_campo in ("IntegerField", "PositiveIntegerField", "PositiveSmallIntegerField",
                            "SmallIntegerField", "BigIntegerField"):
            try:
                int(float(val))
            except (ValueError, TypeError):
                errores.append({"fila": None, "valor": val, "tipo": "tipo_invalido", "mensaje": "No se puede convertir a entero"})
        elif tipo_campo in ("DateField", "DateTimeField"):
            try:
                pd.to_datetime(val)
            except Exception:
                errores.append({"fila": None, "valor": val, "tipo": "tipo_invalido", "mensaje": "No se puede interpretar como fecha"})
        elif tipo_campo == "TimeField":
            try:
                pd.to_datetime(val)
            except Exception:
                errores.append({"fila": None, "valor": val, "tipo": "tipo_invalido", "mensaje": "No se puede interpretar como hora"})
        if not errores and max_length is not None and len(str(val)) > max_length:
            errores.append({"fila": None, "valor": val, "tipo": "longitud_excedida", "mensaje": f"Longitud {len(str(val))} supera el máximo de {max_length}"})
        if not errores and choices is not None and str(val) not in {v for v, _ in choices}:
            errores.append({"fila": None, "valor": val, "tipo": "fuera_de_vocabulario", "mensaje": f"Valor no permitido. Opciones: {sorted(v for v, _ in choices)}"})

    return {
        "columna": mapeo.columna_origen,
        "modelo_destino": mapeo.modelo_destino,
        "campo_destino": mapeo.campo_destino,
        "total": total_filas,
        "ok": 0 if errores else total_filas,
        "errores": errores,
    }


def _valores_fila_modelo(df, mapeos_modelo, fila_idx):
    """Valores {campo_destino: valor} que tendría una instancia del modelo en
    una fila dada, según sus mapeos (columna directa o constante)."""
    valores = {}
    for m in mapeos_modelo:
        if m.transformacion == "constante":
            valor = None if _es_vacio(m.valor_constante) else m.valor_constante
        else:
            val_crudo = df[m.columna_origen].iloc[fila_idx]
            valor = _resolver_valor_columna(val_crudo, m)
        valores[m.campo_destino] = valor
    return valores


def _validar_obligatorios_unidad_muestreo(mapeos, modelos_incluidos, total_filas, hoja=None, mapeos_todas_hojas=None):
    """Reglas de negocio de UnidadMuestreo que no se derivan de blank/null del
    modelo (por eso _validar_columna/_validar_constante no las cubren):
    - 'nombre' es obligatorio para toda unidad de muestreo, así que debe
      quedar mapeado (columna o atributo manual) antes de guardar la sección.
    - 'tipo' también es obligatorio (parcela/transecto/...): sin este check,
      el error real -not-null constraint de la columna tipo_id- solo aparecía
      como un error crudo de Postgres al momento de guardar.
    - 'unidad_experimental' debe quedar resuelto sí o sí: mapeado explícito,
      o heredado automáticamente porque 'UnidadExperimental' se importa en la
      misma tanda (ver el vínculo automático por fila en importar_carga).
    `modelos_incluidos`/`mapeos` siguen acotados a ESTA hoja (`hoja` solo es
    para el mensaje), pero los campos en sí se buscan en `mapeos_todas_hojas`
    -todas las hojas de la misma carga/sección, no solo esta- porque un
    archivo típico trae Metadato (con nombre/tipo/unidad_experimental) y
    Dato (solo con la columna de referencia `codigo_metadato`) como hojas
    separadas de la MISMA carga: sin esto, la hoja Dato se bloqueaba siempre
    aunque Metadato ya tuviera esos campos resueltos (bug encontrado
    2026-11-24 probando la carga real de Biomasa, ver
    tasks/inprogress/plantilla-metadato-dato-biomasa.md en el repo `context`).
    Si no se pasa `mapeos_todas_hojas`, cae a `mapeos` (comportamiento previo,
    usado por `validar_carga` que sí es genuinamente una hoja a la vez)."""
    if "UnidadMuestreo" not in modelos_incluidos:
        return None

    mapeos_ref = mapeos_todas_hojas if mapeos_todas_hojas is not None else mapeos
    campos_um = {m.campo_destino for m in mapeos_ref if m.modelo_destino == "UnidadMuestreo"}
    modelos_incluidos_ref = {m.modelo_destino for m in mapeos_ref}
    errores = []
    contexto = f" en la hoja '{hoja}'" if hoja else ""

    if "nombre" not in campos_um:
        errores.append({
            "fila": None, "valor": None, "tipo": "campo_obligatorio_sin_mapear",
            "mensaje": (
                f"El campo 'nombre' de Unidad de Muestreo no está mapeado{contexto} "
                "(ni por columna ni como atributo manual). Es obligatorio: toda unidad "
                "de muestreo necesita un nombre."
            ),
        })

    # El mapeo manual (asistente sección por sección) apunta directo a
    # UnidadMuestreo.tipo (FK de solo selección, ver comentario junto a
    # SECCIONES_ETL "Detalles de muestreo"). El mapeo AUTOMÁTICO (bronce,
    # `_crear_mapeos_automaticos_bronce`) en cambio apunta a
    # UnidadMuestreoTipo.nombre -resuelto por get_or_create en
    # `_procesar_filas`/`_procesar_filas_multihoja`-: ambas formas resuelven
    # el mismo campo, así que cualquiera de las dos cuenta acá (bug
    # encontrado 2026-11-24: el auto-mapeo nunca pasaba este check porque
    # solo se reconocía la forma manual).
    if "tipo" not in campos_um and not any(m.modelo_destino == "UnidadMuestreoTipo" for m in mapeos_ref):
        errores.append({
            "fila": None, "valor": None, "tipo": "campo_obligatorio_sin_mapear",
            "mensaje": (
                f"El campo 'tipo' de Unidad de Muestreo no está mapeado{contexto} (ni "
                "por columna ni como atributo manual). Es obligatorio: toda unidad de "
                "muestreo debe ser de un tipo (parcela, transecto, etc.)."
            ),
        })

    if "unidad_experimental" not in campos_um and "UnidadExperimental" not in modelos_incluidos_ref:
        errores.append({
            "fila": None, "valor": None, "tipo": "campo_obligatorio_sin_mapear",
            "mensaje": (
                f"Unidad de Muestreo no tiene 'unidad_experimental' mapeada{contexto}, "
                "y la sección 'Unidad Experimental' no forma parte de esta importación, "
                "así que no se puede vincular automáticamente. Mapea la columna, o "
                "guarda primero la sección Unidad Experimental."
            ),
        })

    return {
        "columna": f"Unidad de Muestreo (campos obligatorios{contexto})",
        "modelo_destino": "UnidadMuestreo",
        "campo_destino": "",
        "total": total_filas,
        "ok": 0 if errores else total_filas,
        "errores": errores,
    }


def _validar_obligatorios_unidad_experimental(mapeos, modelos_incluidos, total_filas, hoja=None, mapeos_todas_hojas=None):
    """'nombre' es obligatorio para toda unidad experimental (es, junto con
    'proyecto', su clave de unicidad). Si no queda mapeado, get_or_create()
    terminaría buscando solo por 'proyecto' y podría devolver más de una
    fila cuando el proyecto ya tiene varias unidades experimentales. Se llama
    una vez por hoja, igual que `_validar_obligatorios_unidad_muestreo` (ver
    su docstring, incluyendo por qué `mapeos_todas_hojas` busca el campo en
    todas las hojas de la carga en vez de solo en esta)."""
    if "UnidadExperimental" not in modelos_incluidos:
        return None

    mapeos_ref = mapeos_todas_hojas if mapeos_todas_hojas is not None else mapeos
    campos_ue = {m.campo_destino for m in mapeos_ref if m.modelo_destino == "UnidadExperimental"}
    errores = []
    contexto = f" en la hoja '{hoja}'" if hoja else ""

    if "nombre" not in campos_ue:
        errores.append({
            "fila": None, "valor": None, "tipo": "campo_obligatorio_sin_mapear",
            "mensaje": (
                f"El campo 'nombre' de Unidad Experimental no está mapeado{contexto} "
                "(ni por columna ni como atributo manual). Es obligatorio: identifica "
                "a la unidad experimental dentro de su proyecto."
            ),
        })

    return {
        "columna": f"Unidad Experimental (campos obligatorios{contexto})",
        "modelo_destino": "UnidadExperimental",
        "campo_destino": "",
        "total": total_filas,
        "ok": 0 if errores else total_filas,
        "errores": errores,
    }


def _validar_obligatorios_muestra_ambiental(mapeos, modelos_incluidos, total_filas, hoja=None, mapeos_todas_hojas=None):
    """MuestraAmbiental.unidad_muestreo es NOT NULL en el modelo (a
    diferencia de MuestraGEI.unidad_muestreo, que es opcional) — sin este
    check, una hoja donde solo se mapeó algún campo de Muestra Ambiental
    (p. ej. por sugerencia automática de nombre de columna) pero nunca se
    completó la sección "Muestra Ambiental" explícitamente, revienta con un
    IntegrityError crudo de Postgres al momento de guardar en vez de un
    mensaje entendible. Pasa sobre todo cuando la sección "Muestra
    Ambiental" se marcó "sin datos" u opcional: eso no borra mapeos sueltos
    que ya se hayan guardado para este modelo en esta hoja. `mapeos_todas_hojas`:
    ver docstring de `_validar_obligatorios_unidad_muestreo`.

    Si 'UnidadMuestreo' también se importa en esta misma carga (típicamente
    vía 'codigo_metadato' en la hoja Dato, sin mapear 'unidad_muestreo'
    explícitamente), no hace falta un mapeo explícito: `_procesar_filas` ya
    auto-vincula cualquier FK hacia un modelo ya resuelto para la misma fila
    (ver su comentario "Vincular automáticamente los FK..."), igual que hace
    con Parcela/Sitio -esto bloqueaba siempre la hoja "Flujos Dato" de la
    plantilla real (que siempre trae columnas de clima), encontrado
    probando en vivo, 2026-11-30, ver
    tasks/inprogress/rediseno-carga-flujos-co2-staging-bronce.md en el repo
    `context`."""
    if "MuestraAmbiental" not in modelos_incluidos:
        return None

    mapeos_ref = mapeos_todas_hojas if mapeos_todas_hojas is not None else mapeos
    campos_ma = {m.campo_destino for m in mapeos_ref if m.modelo_destino == "MuestraAmbiental"}
    modelos_incluidos_ref = {m.modelo_destino for m in mapeos_ref}
    errores = []
    contexto = f" en la hoja '{hoja}'" if hoja else ""

    if "unidad_muestreo" not in campos_ma and "UnidadMuestreo" not in modelos_incluidos_ref:
        errores.append({
            "fila": None, "valor": None, "tipo": "campo_obligatorio_sin_mapear",
            "mensaje": (
                f"Clima (MuestraAmbiental) tiene columnas mapeadas{contexto} pero falta "
                "mapear 'unidad_muestreo', y la sección 'Unidad de Muestreo' no forma "
                "parte de esta importación, así que no se puede vincular automáticamente. "
                "Mapea esa columna en la sección Clima, o borra el mapeo de Clima en esta "
                "hoja si no tienes esos datos."
            ),
        })

    return {
        "columna": f"Clima (campos obligatorios{contexto})",
        "modelo_destino": "MuestraAmbiental",
        "campo_destino": "",
        "total": total_filas,
        "ok": 0 if errores else total_filas,
        "errores": errores,
    }


def _validar_unicidad_unidad_experimental(carga, df, mapeos):
    """Unidad Experimental es única por (proyecto, nombre): la fuente debe
    tener un proyecto asociado, y si ese nombre ya existe en el proyecto con
    otros datos (p. ej. otra descripción), se avisa acá en vez de fallar con
    un error de base de datos al intentar crearla.
    `mapeos` viene acotado a la hoja de `df` -no se re-consulta carga.mapeos-,
    porque una misma carga puede mapear varias hojas a la vez y cada hoja
    tiene su propio DataFrame."""
    mapeos_ue = [m for m in mapeos if m.modelo_destino == "UnidadExperimental"]
    mapeo_nombre = next((m for m in mapeos_ue if m.campo_destino == "nombre"), None)
    if mapeo_nombre is None:
        return None

    errores = []
    proyecto = carga.fuente.proyecto
    if proyecto is None:
        errores.append({
            "fila": None, "valor": None, "tipo": "sin_proyecto",
            "mensaje": "La fuente de datos no tiene un proyecto asociado. Asigna un proyecto a la fuente antes de continuar.",
        })
    else:
        UnidadExperimental = apps.get_model("app", "UnidadExperimental")
        vistos = {}
        filas = []  # (fila, nombre, valores) — se recorre dos veces: primero
        # para juntar los nombres a buscar, luego para comparar contra lo
        # existente, así se hace UNA sola consulta en vez de una por fila
        # (346 consultas contra una BD remota son ~1 minuto, suficiente para
        # que el worker de gunicorn mate la request por timeout).
        for fila_idx in range(len(df)):
            valores = _valores_fila_modelo(df, mapeos_ue, fila_idx)
            nombre = valores.get("nombre")
            if _es_vacio(nombre):
                continue
            fila = fila_idx + 2
            filas.append((fila, nombre, valores))

            previo = vistos.get(nombre)
            if previo is not None and previo != valores:
                errores.append({
                    "fila": fila, "valor": nombre, "tipo": "conflicto_unicidad",
                    "mensaje": f"'{nombre}' aparece con datos distintos en otra fila de este mismo archivo.",
                })
            vistos[nombre] = valores

        existentes = {
            obj.nombre: obj
            for obj in UnidadExperimental.objects.filter(proyecto=proyecto, nombre__in=set(vistos))
        }
        for fila, nombre, valores in filas:
            existente = existentes.get(nombre)
            if existente is not None:
                for campo, valor in valores.items():
                    # 'nombre' y 'proyecto' ya están garantizados por el filtro
                    # de arriba; compararlos de nuevo aquí siempre "coincide".
                    if campo in ("nombre", "proyecto") or valor is None:
                        continue
                    valor_existente = getattr(existente, campo)
                    if _es_fk(UnidadExperimental._meta.get_field(campo)):
                        valor_existente = getattr(valor_existente, "pk", None)
                    if str(valor_existente) != str(valor):
                        errores.append({
                            "fila": fila, "valor": nombre, "tipo": "conflicto_unicidad",
                            "mensaje": (
                                f"Ya existe una Unidad Experimental '{nombre}' en el proyecto "
                                f"'{proyecto.nombre}' con datos distintos (campo '{campo}'). "
                                "Cambia el nombre o corrige el valor para que coincida."
                            ),
                        })
                        break

    filas_con_error = {e["fila"] for e in errores if e["fila"] is not None}
    ok = 0 if any(e["tipo"] == "sin_proyecto" for e in errores) else len(df) - len(filas_con_error)
    return {
        "columna": "Unidad Experimental (nombre único por proyecto)",
        "modelo_destino": "UnidadExperimental",
        "campo_destino": "nombre",
        "total": len(df),
        "ok": ok,
        "errores": errores,
    }


@csrf_exempt
@requiere_nivel("reportador")
def validar_carga(request, fuente_id, carga_id):
    if request.method != "POST":
        return JsonResponse({"error": "Método no permitido"}, status=405)

    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    try:
        # `validar_carga` valida toda la carga de una vez (no por sección) y
        # no la usa el asistente de mapeo (que valida por sección vía
        # `_validar_seccion`, sí multi-hoja) — se deja acotada a hoja_activa.
        df = _leer_dataframe_carga(carga, carga.hoja_activa)

        mapeos = list(carga.mapeos.filter(hoja=carga.hoja_activa).exclude(modelo_destino=""))
        _aplicar_estrategia_nulos(df, mapeos)

        resultados = []
        filas_con_error = set()

        for mapeo in mapeos:
            if mapeo.transformacion == "constante":
                resultado = _validar_constante(mapeo, len(df))
            else:
                resultado = _validar_columna(df, mapeo)
            if "advertencia" not in resultado:
                for e in resultado["errores"]:
                    filas_con_error.add(e["fila"])
            resultados.append(resultado)

        resultado_ue = _validar_unicidad_unidad_experimental(carga, df, mapeos)
        if resultado_ue is not None:
            for e in resultado_ue["errores"]:
                filas_con_error.add(e["fila"])
            resultados.append(resultado_ue)

        modelos_incluidos = {m.modelo_destino for m in mapeos}
        resultado_ue_obl = _validar_obligatorios_unidad_experimental(mapeos, modelos_incluidos, len(df))
        if resultado_ue_obl is not None:
            for e in resultado_ue_obl["errores"]:
                filas_con_error.add(e["fila"])
            resultados.append(resultado_ue_obl)

        resultado_um = _validar_obligatorios_unidad_muestreo(mapeos, modelos_incluidos, len(df))
        if resultado_um is not None:
            for e in resultado_um["errores"]:
                filas_con_error.add(e["fila"])
            resultados.append(resultado_um)

        resultado_ma = _validar_obligatorios_muestra_ambiental(mapeos, modelos_incluidos, len(df))
        if resultado_ma is not None:
            for e in resultado_ma["errores"]:
                filas_con_error.add(e["fila"])
            resultados.append(resultado_ma)

        columnas_con_errores = sum(
            1 for r in resultados
            if "advertencia" not in r and len(r["errores"]) > 0
        )
        total_errores = sum(
            len(r["errores"]) for r in resultados if "advertencia" not in r
        )

        return JsonResponse({
            "resumen": {
                "total_filas": len(df),
                "columnas_mapeadas": len(mapeos),
                "columnas_con_errores": columnas_con_errores,
                "total_errores": total_errores,
                "filas_limpias": len(df) - len(filas_con_error),
                "filas_con_errores": len(filas_con_error),
            },
            "columnas": resultados,
        }, json_dumps_params={"ensure_ascii": False})

    except (ValueError, FileNotFoundError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:
        return JsonResponse({"error": str(exc)}, status=500)


_ORDEN_GRUPO_MODELO = {
    nombre: orden
    for orden, grupo in enumerate(SECCIONES_ETL)
    for nombre in grupo["entidades"]
}


def _grupo_de_modelo(modelo):
    return _ORDEN_GRUPO_MODELO.get(modelo, len(SECCIONES_ETL))


def _orden_topologico(modelos):
    """Ordena `modelos` (nombres) de forma que cada uno quede después de
    cualquier otro modelo de la misma lista al que referencia por FK, para
    poder crearlos en ese orden (p. ej. UnidadMuestreo antes que Parcela)."""
    dependencias = {}
    for modelo in modelos:
        try:
            modelo_cls = apps.get_model("app", modelo)
        except LookupError:
            dependencias[modelo] = set()
            continue
        dependencias[modelo] = {
            field.related_model.__name__
            for field in modelo_cls._meta.get_fields()
            if _es_fk(field) and field.related_model.__name__ in modelos
        }

    ordenados = []
    vistos = set()

    def visitar(modelo):
        if modelo in vistos:
            return
        vistos.add(modelo)
        for dependencia in dependencias.get(modelo, ()):
            visitar(dependencia)
        ordenados.append(modelo)

    for modelo in modelos:
        visitar(modelo)
    return ordenados


def _coercionar_valor(valor, field):
    tipo_campo = type(field).__name__
    if tipo_campo == "FloatField":
        return float(valor)
    if tipo_campo == "DecimalField":
        # Decimal(str(valor)), no float(valor): dejar esto en float (como
        # antes) rompe cualquier cuenta que el modelo haga con Decimal más
        # adelante -p. ej. Parcela._calcular_area(), que multiplica por
        # Decimal("3.14159265") y no acepta operar con float-. Pasar por str()
        # en vez de Decimal(valor) directo evita además la imprecisión
        # binaria de construir un Decimal desde un float (Decimal(45.1) ->
        # 45.09999999999999857891452847979962825775146484375).
        try:
            return decimal.Decimal(str(valor))
        except decimal.InvalidOperation:
            return decimal.Decimal(str(float(valor)))
    if tipo_campo in ("IntegerField", "PositiveIntegerField", "PositiveSmallIntegerField",
                      "SmallIntegerField", "BigIntegerField"):
        return int(float(valor))
    if tipo_campo in ("DateField", "DateTimeField"):
        ts = pd.to_datetime(valor)
        return ts.date() if tipo_campo == "DateField" else ts.to_pydatetime()
    if tipo_campo == "TimeField":
        return pd.to_datetime(valor).time()
    if tipo_campo == "BooleanField":
        if isinstance(valor, bool):
            return valor
        return str(valor).strip().lower() in ("1", "true", "verdadero", "si", "sí", "x")
    return valor


_PREVIEW_MAX_POR_MODELO = 200


def _representar_kwargs(kwargs):
    """Convierte los kwargs de creación de una instancia (que pueden incluir
    otras instancias de modelo como valores de FK) en algo serializable y
    legible para mostrar en la tabla de vista previa."""
    out = {}
    for k, v in kwargs.items():
        if hasattr(v, "pk"):
            out[k] = str(v)
        elif hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


# Campos que identifican de forma real a una fila de este modelo (más allá de
# un OneToOneField), para usar en update_or_create en vez de que
# get_or_create(**kwargs) use TODOS los campos mapeados como filtro -y
# fragmente en duplicados apenas se mapee/agregue un campo nuevo, o se
# rompa con "get() returned more than one" si varias filas ya comparten esos
# valores por coincidencia-. Solo se usa cuando la fila trae valor real en
# TODOS estos campos (ver el uso más abajo); si falta alguno, no hay forma
# confiable de identificarla y se trata como en _MODELOS_EVENTO.
_CAMPOS_IDENTIDAD = {
    "UnidadMuestreo": ("nombre", "tipo", "unidad_experimental"),
    # Mismo criterio que el UniqueConstraint de MuestraAmbiental en el
    # modelo: identifica una lectura real solo si trae fecha Y hora (hora
    # casi nunca viene cargada hoy, así que la mayoría de las filas caen en
    # _MODELOS_EVENTO en vez de acá).
    "MuestraAmbiental": ("fecha", "hora", "fuente_datos"),
    # Mismo criterio que MuestraAmbiental: una submuestra de torre se
    # identifica por su MuestraTorre (sesión torre+variable+fuente, ver
    # MuestraGEI más abajo) + fecha, igual que su UniqueConstraint en el
    # modelo (SubMuestraTorre.unique_together).
    "SubMuestraTorre": ("muestra", "fecha"),
    # Sin esto, get_or_create(**kwargs) usa TODOS los campos mapeados de
    # Sitio como filtro: apenas una carga nueva mapea un campo que las
    # cargas anteriores no mapeaban (p. ej. tipo_localizacion, o ahora
    # Cobertura/Vegetacion/Disturbio vía Cobertura y Vegetación), deja de
    # matchear el Sitio ya existente y crea uno duplicado -pasó dos veces
    # en la práctica esta sesión (COS/Biomasa con tipo_localizacion), hubo
    # que fusionarlos a mano-. Va `nombre` + coordenadas, no solo
    # coordenadas: dos filas pueden compartir lat/lon pero representar el
    # mismo punto físico usado por unidades experimentales distintas (dos
    # "sitios" lógicos separados a propósito), así que las coordenadas
    # solas no alcanzan como identidad -decisión explícita, no asumir
    # fusión automática solo por coincidencia de coordenadas-.
    "Sitio": ("nombre", "latitud", "longitud"),
}

# Modelos "evento": cada fila del archivo es una medición real distinta, no
# un lugar/entidad que se busca y reutiliza (a diferencia de UnidadMuestreo,
# UnidadExperimental o Sitio). Se usa como respaldo de _CAMPOS_IDENTIDAD: si
# el modelo no tiene una identidad completa en esta fila, _procesar_filas lo
# crea siempre, sin get_or_create -ver el comentario donde se usa este set-.
# MuestraGEI/SubmuestraGEI no lo necesitaron (siempre tienen un `valor` que
# diferencia filas), pero MuestraMOM sí: la mayoría de sus columnas vienen
# vacías en la fuente real (solo carbono en hojarasca suele traer dato), así
# que varias filas de una misma UnidadMuestreo terminan con kwargs idénticos
# y get_or_create() revienta con "get() returned more than one".
# SubmuestraGEI tampoco tiene identidad propia (sin unique_together: dos
# tomas de la misma muestra en el mismo momento/condición son igual de
# válidas y no deben fusionarse) y, sin este flag, caía en el camino
# genérico -get_or_create fila por fila, con su propio savepoint- en vez del
# bulk_create de acá: para una hoja de CO2/CH4 con miles de filas eso se
# traduce en miles de round-trips secuenciales a la base, suficiente para
# que la importación en background nunca termine dentro de lo que el
# usuario está dispuesto a esperar (aunque no llegue a chocar con el
# --timeout de gunicorn, que solo vigila el worker HTTP, no el hilo).
_MODELOS_EVENTO = {"MuestraAmbiental", "MuestraMOM", "SubmuestraGEI"}


def _clave_cache_objeto(modelo, campos):
    """Clave hasheable para `cache_objetos` a partir de los kwargs de
    lookup de un get_or_create — los valores de FK ya son instancias de
    modelo (hasheables por su pk una vez guardadas). None si algún valor no
    es hasheable (no debería pasar para los campos escalares/FK que arma
    _procesar_filas, pero mejor no cachear que reventar)."""
    try:
        return (modelo, tuple(sorted(campos.items())))
    except TypeError:
        return None


def _clave_identidad(campos_clave):
    """Clave hasheable y comparable para un dict campo->valor de identidad
    (campos_clave de update_or_create): los FK quedan representados por su
    pk, así una instancia recién traída de la BD y una instancia ya resuelta
    en memoria para la misma fila producen la MISMA clave."""
    return tuple(
        (nombre, valor.pk if hasattr(valor, "pk") else valor)
        for nombre, valor in sorted(campos_clave.items())
    )


def _clave_identidad_obj(modelo_cls, campos, obj):
    """Igual que _clave_identidad pero leyendo los valores de una instancia
    ya guardada en la BD (usa "<campo>_id" en FK para no disparar una
    consulta adicional por objeto)."""
    valores = {}
    for campo in campos:
        field = modelo_cls._meta.get_field(campo)
        valores[campo] = getattr(obj, f"{campo}_id") if _es_fk(field) else getattr(obj, campo)
    return tuple(sorted(valores.items()))


def _buscar_existentes_por_identidad(modelo_cls, campos_clave_por_fila):
    """Trae en UNA sola consulta todos los objetos que ya existan con
    alguna de las identidades en `campos_clave_por_fila` (lista de dicts
    campo->valor, todos con el mismo conjunto de claves) — reemplaza el
    round-trip por fila que hacía update_or_create() cuando se llamaba una
    vez por cada una de las 346 filas del archivo. Devuelve un dict
    clave_identidad -> objeto (mismo formato que _clave_identidad)."""
    if not campos_clave_por_fila:
        return {}
    campos = list(campos_clave_por_fila[0])

    vistos = set()
    unicos = []
    for campos_clave in campos_clave_por_fila:
        h = _clave_identidad(campos_clave)
        if h in vistos:
            continue
        vistos.add(h)
        unicos.append(campos_clave)

    if len(campos) == 1:
        campo = campos[0]
        queryset = modelo_cls.objects.filter(**{f"{campo}__in": [c[campo] for c in unicos]})
    else:
        condicion = models.Q(**unicos[0])
        for campos_clave in unicos[1:]:
            condicion |= models.Q(**campos_clave)
        queryset = modelo_cls.objects.filter(condicion)

    return {_clave_identidad_obj(modelo_cls, campos, obj): obj for obj in queryset}


def _campos_obligatorios_faltantes(modelo_cls, valores):
    """Nombres de los campos concretos de `modelo_cls` con null=False y sin
    default (ni auto_now/auto_now_add) que no tienen valor real en `valores`
    ({campo: valor}, incluye tanto `campos_clave` como `defaults`). Se usa
    antes de CREAR un objeto nuevo con identidad propia (ver grupos_identidad
    en `_procesar_filas`): una fila puede traer la identidad (p. ej.
    UnidadMuestreo.nombre) desde una hoja y dejar un campo obligatorio (p.
    ej. tipo) para otra hoja de la misma carga -si esa otra hoja no se
    procesó antes, o sus filas quedaron inválidas, el objeto nunca recibe ese
    campo-. Sin este chequeo, el INSERT llegaba a la BD sin el campo y
    Postgres tiraba un IntegrityError crudo de not-null constraint en vez de
    que la fila se descartara limpiamente como incompleta (bug real
    encontrado 2026-11-26 con un archivo de Biomasa donde la hoja Dato
    referenciaba códigos de Metadato que no matcheaban exacto).

    `field.has_default()` NO alcanza para decidir si Django puede construir
    el objeto sin este campo: un CharField/TextField con `blank=True` pero
    sin `default` explícito (ej. UnidadMuestreo.compartimento, excluido a
    propósito de la plantilla de Flujos, ver `_VISTAS_DESNORMALIZADAS`)
    tiene `has_default()==False` pero Django sí lo completa solo con ''
    (`Field.get_default()`, que cae a '' para cualquier campo de texto no
    nulo sin default). Antes de este fix, ese falso positivo bloqueaba
    SIEMPRE la creación de una UnidadMuestreo nueva para Flujos -nunca
    reventaba con un error visible porque la fila simplemente quedaba
    "incompleta" en silencio (se salta el modelo, no se marca error), lo que
    dejaba a `MuestraGEI`/`SubmuestraGEI` sin ninguna `UnidadMuestreo` real
    que vincular y, en la rama "genérico" (modelos sin identidad propia,
    como `MuestraGEI`), terminaban fusionándose por error con una fila
    EXISTENTE no relacionada que matcheaba por casualidad el resto de los
    kwargs (bug encontrado en vivo, 2026-11-30, ver
    tasks/inprogress/rediseno-carga-flujos-co2-staging-bronce.md en el repo
    `context`: una `MuestraGEI` real de otro proyecto recibió 2
    `SubmuestraGEI` de prueba). Usar `get_default() is not None` en vez de
    `has_default()` reconoce ese '' implícito como un valor válido, igual
    que lo haría el propio `modelo_cls(**valores)`."""
    faltantes = []
    for field in modelo_cls._meta.get_fields():
        if not getattr(field, "concrete", False) or field.auto_created:
            continue
        if getattr(field, "auto_now", False) or getattr(field, "auto_now_add", False):
            continue
        if getattr(field, "null", True) or field.get_default() is not None:
            continue
        if valores.get(field.name) is None:
            faltantes.append(field.name)
    return faltantes


def _campos_clave_de_fila(modelo, modelo_cls, kwargs):
    """Mismo criterio de antes para decidir si una fila tiene identidad
    propia: primero un OneToOneField (p. ej. Parcela -> unidad_muestreo), y
    si no hay, los campos de _CAMPOS_IDENTIDAD -solo si la fila trae TODOS
    esos campos con valor real-."""
    campos_clave = {
        nombre: valor
        for nombre, valor in kwargs.items()
        if type(modelo_cls._meta.get_field(nombre)).__name__ == "OneToOneField"
    }
    if not campos_clave and modelo in _CAMPOS_IDENTIDAD:
        identidad = _CAMPOS_IDENTIDAD[modelo]
        if all(kwargs.get(c) is not None for c in identidad):
            campos_clave = {c: kwargs[c] for c in identidad}
    return campos_clave


def _armar_kwargs_modelo_fila(df, fila_idx, mapeos, modelo_cls, resueltos, cache_fk, series_cruzadas=None):
    """Arma los kwargs de una fila para un modelo a partir de sus mapeos:
    resuelve transformaciones/constantes, FKs (por pk mapeado explícitamente
    o auto-vinculados a otro modelo ya resuelto en esta misma fila) y
    coerciona tipos. Devuelve None si a la fila le falta algún valor
    requerido (columna vacía en un campo obligatorio, "ignorar_fila", FK que
    no resuelve, etc.) o si no queda ningún campo. Extraído de la Fase 1 de
    `_procesar_filas` para reutilizarlo también en `_procesar_fila_gei_flujo`.

    `series_cruzadas` (opcional): dict `columna_origen -> pd.Series` ya
    resuelta (vía `_resolver_columna_hoja_cruzada`) para los mapeos cuyo
    `hoja_origen` no es la hoja de `df` — se calcula una sola vez por
    columna ANTES del loop de filas (ver `_procesar_filas`), no acá, para no
    repetir el cruce por cada fila. Si un mapeo cruzado no tiene su serie
    precalculada (p. ej. desde `_procesar_fila_gei_flujo`, que no la arma),
    se degrada a `df[mapeo.columna_origen]` con el mismo comportamiento que
    antes de existir `hoja_origen`."""
    kwargs = {}
    incompleto = False

    for mapeo in mapeos:
        field = modelo_cls._meta.get_field(mapeo.campo_destino)

        if mapeo.transformacion == "constante":
            valor = None if _es_vacio(mapeo.valor_constante) else mapeo.valor_constante
        else:
            es_cruzado = mapeo.hoja_origen and mapeo.hoja_origen != mapeo.hoja
            if es_cruzado and series_cruzadas and mapeo.columna_origen in series_cruzadas:
                val_crudo = series_cruzadas[mapeo.columna_origen].iloc[fila_idx]
            else:
                val_crudo = df[mapeo.columna_origen].iloc[fila_idx]
            try:
                valor = _resolver_valor_columna(val_crudo, mapeo)
            except ValueError:
                incompleto = True
                continue

        if valor is None:
            # "ignorar_fila": el usuario decidió explícitamente no crear el
            # registro de este modelo cuando esta columna viene vacía, sin
            # importar si el campo admite nulos.
            if mapeo.estrategia_nulos == "ignorar_fila" or not (
                getattr(field, "blank", True) or getattr(field, "null", True)
            ):
                incompleto = True
            continue

        if _es_fk(field):
            fk_modelo = field.related_model.__name__
            if fila_idx in resueltos.get(fk_modelo, {}):
                kwargs[mapeo.campo_destino] = resueltos[fk_modelo][fila_idx]
            else:
                # Resolución por pk memoizada: a diferencia del FK
                # auto-vinculado de arriba (que varía por fila), esto es un
                # .get(pk=valor) de solo lectura -mismo pk siempre da el
                # mismo objeto-, así que cachearlo es seguro incluso si
                # "valor" se repite en muchas filas (p. ej. un atributo
                # constante, o una columna con pocos valores distintos como
                # "tipo"): sin esto, se repetía la misma consulta una vez
                # por fila.
                clave_fk = (fk_modelo, valor)
                if clave_fk in cache_fk:
                    kwargs[mapeo.campo_destino] = cache_fk[clave_fk]
                else:
                    try:
                        obj_fk = field.related_model.objects.get(pk=valor)
                    except (field.related_model.DoesNotExist, ValueError, TypeError):
                        incompleto = True
                    else:
                        cache_fk[clave_fk] = obj_fk
                        kwargs[mapeo.campo_destino] = obj_fk
        else:
            try:
                kwargs[mapeo.campo_destino] = _coercionar_valor(valor, field)
            except (ValueError, TypeError):
                incompleto = True

    # Vincular automáticamente los FK hacia otros modelos ya resueltos para
    # esta misma fila, aunque el usuario no haya mapeado esa columna
    # explícitamente (p. ej. Parcela se asocia solo a la UnidadMuestreo de
    # su misma fila). `fk_modelo in resueltos` distingue "este modelo se
    # procesa en la misma corrida, pero esta fila puntual no se resolvió"
    # (p. ej. UnidadMuestreoTipo con el nombre vacío en esta fila -ver bug de
    # IntegrityError not-null en tipo_id, 2026-11-26-) de "este modelo ni
    # siquiera forma parte de esta importación" (p. ej. Proyecto/FuenteDatos,
    # que el caller completa después vía kwargs.setdefault): solo lo primero
    # debe marcar la fila incompleta si el FK es obligatorio.
    for field in modelo_cls._meta.get_fields():
        if not _es_fk(field) or field.name in kwargs:
            continue
        fk_modelo = field.related_model.__name__
        if fila_idx in resueltos.get(fk_modelo, {}):
            kwargs[field.name] = resueltos[fk_modelo][fila_idx]
        elif fk_modelo in resueltos and not getattr(field, "null", True) and not field.has_default():
            incompleto = True

    if incompleto or not kwargs:
        return None
    return kwargs


def _resolver_get_or_create(modelo_cls, nombre_modelo, campos, cache_objetos):
    """get_or_create con memoización en `cache_objetos` y el mismo fallback
    de MultipleObjectsReturned que usa la rama "genérico" de _procesar_filas
    -filtro parcial que matchea más de un objeto existente: se usa cualquiera
    de los que ya matchean en vez de romper la carga entera-. Devuelve
    (obj, creado)."""
    clave = _clave_cache_objeto(nombre_modelo, campos)
    if clave is not None and clave in cache_objetos:
        return cache_objetos[clave], False
    try:
        obj, creado = modelo_cls.objects.get_or_create(**campos)
    except modelo_cls.MultipleObjectsReturned:
        obj = modelo_cls.objects.filter(**campos).first()
        creado = False
    if clave is not None:
        cache_objetos[clave] = obj
    return obj, creado


def _procesar_fila_gei_flujo(
    df, fila_idx, mapeos_muestra_gei, mapeos_submuestra_resto, mapeos_valor_fijo,
    resueltos, cache_fk, resumen_modelos, pks_por_modelo, detalle, cache_objetos,
):
    """Resuelve MuestraGEI+SubmuestraGEI para una fila cuando el archivo trae
    el flujo de cada gas en su propia columna (formato ancho): a diferencia
    del camino normal (que fusiona todos los mapeos de un modelo en un único
    kwargs, formato largo con columna 'gas' + columna 'valor'), acá cada
    MapeoColumna en `mapeos_valor_fijo` (campo_destino='valor' con gas_fijo)
    produce su PROPIO par MuestraGEI/SubmuestraGEI, etiquetado con el gas fijo
    de ese mapeo. Si a la fila le falta el valor de un gas, ese gas se salta
    sin afectar a los demás."""
    MuestraGEI = apps.get_model("app", "MuestraGEI")
    SubmuestraGEI = apps.get_model("app", "SubmuestraGEI")

    kwargs_base_muestra = _armar_kwargs_modelo_fila(
        df, fila_idx, mapeos_muestra_gei, MuestraGEI, resueltos, cache_fk
    )
    if kwargs_base_muestra is None:
        kwargs_base_muestra = {}
    kwargs_base_submuestra = _armar_kwargs_modelo_fila(
        df, fila_idx, mapeos_submuestra_resto, SubmuestraGEI, resueltos, cache_fk
    )
    if kwargs_base_submuestra is None:
        kwargs_base_submuestra = {}

    for mapeo in mapeos_valor_fijo:
        if mapeo.transformacion == "constante":
            valor = None if _es_vacio(mapeo.valor_constante) else mapeo.valor_constante
        else:
            val_crudo = df[mapeo.columna_origen].iloc[fila_idx]
            try:
                valor = _resolver_valor_columna(val_crudo, mapeo)
            except ValueError:
                continue
        if _es_vacio(valor):
            continue
        try:
            valor = _coercionar_valor(valor, SubmuestraGEI._meta.get_field("valor"))
        except (ValueError, TypeError):
            continue

        campos_muestra = {**kwargs_base_muestra, "gas": mapeo.gas_fijo}
        obj_muestra, creado_muestra = _resolver_get_or_create(
            MuestraGEI, "MuestraGEI", campos_muestra, cache_objetos
        )
        resumen_modelos["MuestraGEI"]["creados" if creado_muestra else "reutilizados"] += 1
        pks_por_modelo.setdefault("MuestraGEI", set()).add(obj_muestra.pk)

        campos_submuestra = {**kwargs_base_submuestra, "valor": valor, "muestra": obj_muestra}
        obj_submuestra, creado_submuestra = _resolver_get_or_create(
            SubmuestraGEI, "SubmuestraGEI", campos_submuestra, cache_objetos
        )
        resumen_modelos["SubmuestraGEI"]["creados" if creado_submuestra else "reutilizados"] += 1
        pks_por_modelo.setdefault("SubmuestraGEI", set()).add(obj_submuestra.pk)

        if detalle is not None:
            for nombre_modelo, obj, creado, campos in (
                ("MuestraGEI", obj_muestra, creado_muestra, campos_muestra),
                ("SubmuestraGEI", obj_submuestra, creado_submuestra, campos_submuestra),
            ):
                bucket = detalle.setdefault(nombre_modelo, {})
                if obj.pk not in bucket and len(bucket) < _PREVIEW_MAX_POR_MODELO:
                    bucket[obj.pk] = {
                        "accion": "creado" if creado else "reutilizado",
                        "campos": _representar_kwargs(campos),
                    }


def _procesar_fila_cobertura(df, fila_idx, mapeos, unidad_muestreo, resumen_modelos, pks_por_modelo, detalle, cache_objetos):
    """Resuelve los mapeos de CoberturaManual para una fila: a diferencia de
    _procesar_filas (que fusiona todos los mapeos de un modelo en un único
    kwargs), acá cada MapeoColumna con campo_destino="valor" o "porcentaje"
    produce su propia fila de CoberturaManual, etiquetada con el
    `tipo_cobertura` fijo de ese mapeo (ver comentario en
    MapeoColumna.tipo_cobertura). `unidad_muestreo` siempre es la
    UnidadMuestreo ya resuelta para esta misma fila -no se mapea manualmente,
    mismo criterio que Parcela -> UnidadMuestreo-. El texto de la columna se
    resuelve/crea como ValorClasificacionTipo (catálogo genérico), no se
    guarda solo como texto libre. "porcentaje" (cobertura_vegetal_primaria/
    secundaria/terciaria) no trae texto de clasificación -solo un número-, así
    que en vez de `valor` se distingue por `orden_dominancia` (fijo por
    mapeo, ver MapeoColumna.orden_dominancia)."""
    CoberturaManual = apps.get_model("app", "CoberturaManual")
    ValorClasificacionTipo = apps.get_model("app", "ValorClasificacionTipo")

    if unidad_muestreo is None:
        return

    for mapeo in mapeos:
        if mapeo.campo_destino == "porcentaje":
            if mapeo.transformacion == "constante":
                valor = None if _es_vacio(mapeo.valor_constante) else mapeo.valor_constante
            else:
                val_crudo = df[mapeo.columna_origen].iloc[fila_idx]
                try:
                    valor = _resolver_valor_columna(val_crudo, mapeo)
                except ValueError:
                    continue
            if _es_vacio(valor):
                continue
            try:
                porcentaje = _coercionar_valor(valor, CoberturaManual._meta.get_field("porcentaje"))
            except (ValueError, TypeError):
                continue

            campos_cobertura = {
                "unidad_muestreo": unidad_muestreo, "tipo": mapeo.tipo_cobertura,
                "orden_dominancia": mapeo.orden_dominancia,
            }
            clave = _clave_cache_objeto("CoberturaManual", campos_cobertura)
            if clave is not None and clave in cache_objetos:
                obj, creado = cache_objetos[clave], False
            else:
                obj, creado = CoberturaManual.objects.get_or_create(
                    unidad_muestreo=unidad_muestreo, tipo=mapeo.tipo_cobertura, orden_dominancia=mapeo.orden_dominancia,
                    defaults={"porcentaje": porcentaje},
                )
                if not creado and obj.porcentaje != porcentaje:
                    obj.porcentaje = porcentaje
                    obj.save(update_fields=["porcentaje"])
                if clave is not None:
                    cache_objetos[clave] = obj
            resumen_modelos["CoberturaManual"]["creados" if creado else "reutilizados"] += 1
            pks_por_modelo.setdefault("CoberturaManual", set()).add(obj.pk)

            if detalle is not None:
                bucket = detalle.setdefault("CoberturaManual", {})
                if obj.pk not in bucket and len(bucket) < _PREVIEW_MAX_POR_MODELO:
                    bucket[obj.pk] = {
                        "accion": "creado" if creado else "reutilizado",
                        "campos": _representar_kwargs({
                            "unidad_muestreo": unidad_muestreo, "tipo": mapeo.tipo_cobertura,
                            "orden_dominancia": mapeo.orden_dominancia, "porcentaje": porcentaje,
                        }),
                    }
            continue

        if mapeo.campo_destino != "valor":
            continue

        if mapeo.transformacion == "constante":
            valor = None if _es_vacio(mapeo.valor_constante) else mapeo.valor_constante
        else:
            val_crudo = df[mapeo.columna_origen].iloc[fila_idx]
            try:
                valor = _resolver_valor_columna(val_crudo, mapeo)
            except ValueError:
                continue

        if _es_vacio(valor):
            continue

        clave_valor = _clave_cache_objeto("ValorClasificacionTipo", {"tipo": mapeo.tipo_cobertura, "valor": str(valor)})
        valor_obj = cache_objetos.get(clave_valor) if clave_valor is not None else None
        if valor_obj is None:
            valor_obj, _creado_valor = ValorClasificacionTipo.objects.get_or_create(tipo=mapeo.tipo_cobertura, valor=str(valor))
            if clave_valor is not None:
                cache_objetos[clave_valor] = valor_obj

        campos_cobertura = {
            "unidad_muestreo": unidad_muestreo, "tipo": mapeo.tipo_cobertura,
            "valor": valor_obj, "valor_texto": str(valor),
        }
        clave = _clave_cache_objeto("CoberturaManual", campos_cobertura)
        if clave is not None and clave in cache_objetos:
            obj, creado = cache_objetos[clave], False
        else:
            obj, creado = CoberturaManual.objects.get_or_create(
                unidad_muestreo=unidad_muestreo, tipo=mapeo.tipo_cobertura, valor=valor_obj,
                defaults={"valor_texto": str(valor)},
            )
            if clave is not None:
                cache_objetos[clave] = obj
        resumen_modelos["CoberturaManual"]["creados" if creado else "reutilizados"] += 1
        pks_por_modelo.setdefault("CoberturaManual", set()).add(obj.pk)

        if detalle is not None:
            bucket = detalle.setdefault("CoberturaManual", {})
            if obj.pk not in bucket and len(bucket) < _PREVIEW_MAX_POR_MODELO:
                bucket[obj.pk] = {
                    "accion": "creado" if creado else "reutilizado",
                    "campos": _representar_kwargs({
                        "unidad_muestreo": unidad_muestreo, "tipo": mapeo.tipo_cobertura, "valor": valor,
                    }),
                }


def _procesar_fila_disturbio(df, fila_idx, mapeos, unidad_muestreo, resumen_modelos, pks_por_modelo, detalle, cache_objetos):
    """Resuelve los mapeos de DisturbioManual para una fila: igual
    criterio que _procesar_fila_cobertura, cada MapeoColumna con
    campo_destino="valor" produce su propia fila de DisturbioManual
    (una unidad de muestreo puede reportar más de un disturbio).
    `unidad_muestreo` siempre es la UnidadMuestreo ya resuelta para esta
    misma fila -no se mapea manualmente, mismo criterio que
    CoberturaManual.unidad_muestreo-. A diferencia de Cobertura, acá solo hay
    un sistema de clasificación posible (`ClasificacionTipo(nombre="Disturbio",
    categoria="Disturbio")`, sembrado en la migración 0119): no se le pide
    elegir al usuario, se resuelve fijo. El texto de la columna se
    resuelve/crea como ValorClasificacionTipo (catálogo) bajo ese tipo fijo.
    El resto de los mapeos (fechas, estado, protección legal, etc.) se arman
    una vez por fila y se aplican como defaults comunes a cada fila de
    disturbio que produzca esa misma fila del archivo."""
    DisturbioManual = apps.get_model("app", "DisturbioManual")
    ClasificacionTipoModelo = apps.get_model("app", "ClasificacionTipo")
    ValorClasificacionTipo = apps.get_model("app", "ValorClasificacionTipo")

    if unidad_muestreo is None:
        return

    mapeos_disturbio = [m for m in mapeos if m.campo_destino == "valor"]
    mapeos_resto = [m for m in mapeos if m.campo_destino != "valor"]

    if not mapeos_disturbio:
        return

    clave_tipo = ("ClasificacionTipo", "Disturbio")
    tipo_disturbio = cache_objetos.get(clave_tipo)
    if tipo_disturbio is None:
        tipo_disturbio = ClasificacionTipoModelo.objects.get(nombre="Disturbio", categoria="Disturbio")
        cache_objetos[clave_tipo] = tipo_disturbio

    defaults_comunes = {}
    for mapeo in mapeos_resto:
        field = DisturbioManual._meta.get_field(mapeo.campo_destino)
        if mapeo.transformacion == "constante":
            valor = None if _es_vacio(mapeo.valor_constante) else mapeo.valor_constante
        else:
            val_crudo = df[mapeo.columna_origen].iloc[fila_idx]
            try:
                valor = _resolver_valor_columna(val_crudo, mapeo)
            except ValueError:
                continue
        if valor is None:
            continue
        try:
            defaults_comunes[mapeo.campo_destino] = _coercionar_valor(valor, field)
        except (ValueError, TypeError):
            continue

    for mapeo in mapeos_disturbio:
        if mapeo.transformacion == "constante":
            valor = None if _es_vacio(mapeo.valor_constante) else mapeo.valor_constante
        else:
            val_crudo = df[mapeo.columna_origen].iloc[fila_idx]
            try:
                valor = _resolver_valor_columna(val_crudo, mapeo)
            except ValueError:
                continue

        if _es_vacio(valor):
            continue

        clave_valor = _clave_cache_objeto("ValorClasificacionTipo", {"tipo": tipo_disturbio, "valor": str(valor)})
        valor_obj = cache_objetos.get(clave_valor) if clave_valor is not None else None
        if valor_obj is None:
            valor_obj, _creado_valor = ValorClasificacionTipo.objects.get_or_create(tipo=tipo_disturbio, valor=str(valor))
            if clave_valor is not None:
                cache_objetos[clave_valor] = valor_obj

        campos_clave = {"unidad_muestreo": unidad_muestreo, "tipo": tipo_disturbio, "valor": valor_obj}
        clave = _clave_cache_objeto("DisturbioManual", campos_clave)
        if clave is not None and clave in cache_objetos:
            obj, creado = cache_objetos[clave], False
        else:
            obj, creado = DisturbioManual.objects.get_or_create(
                **campos_clave, defaults={**defaults_comunes, "valor_texto": str(valor)},
            )
            if clave is not None:
                cache_objetos[clave] = obj
        resumen_modelos["DisturbioManual"]["creados" if creado else "reutilizados"] += 1
        pks_por_modelo.setdefault("DisturbioManual", set()).add(obj.pk)

        if detalle is not None:
            bucket = detalle.setdefault("DisturbioManual", {})
            if obj.pk not in bucket and len(bucket) < _PREVIEW_MAX_POR_MODELO:
                bucket[obj.pk] = {
                    "accion": "creado" if creado else "reutilizado",
                    "campos": _representar_kwargs({
                        "unidad_muestreo": unidad_muestreo, "tipo": tipo_disturbio, "valor": valor, **defaults_comunes,
                    }),
                }


def _procesar_fila_exposicion(df, fila_idx, mapeos, unidad_muestreo, resumen_modelos, pks_por_modelo, detalle, cache_objetos):
    """Resuelve los mapeos de ExposicionExterna para una fila: mismo criterio
    que la rama "porcentaje" de _procesar_fila_cobertura, cada MapeoColumna
    con campo_destino="distancia_m" produce su propia fila de
    ExposicionExterna, etiquetada con la `fuente_externa` fija de ese mapeo
    (distancia_drenaje/fuego/pastoreo/cultivo -> FuenteExterna.nombre
    "Drenaje"/"Fuego"/"Pastoreo"/"Cultivo"). `unidad_muestreo` siempre es la
    UnidadMuestreo ya resuelta para esta misma fila -no se mapea manualmente,
    mismo criterio que CoberturaManual.unidad_muestreo-."""
    ExposicionExternaModelo = apps.get_model("app", "ExposicionExterna")

    if unidad_muestreo is None:
        return

    for mapeo in mapeos:
        if mapeo.campo_destino != "distancia_m":
            continue

        if mapeo.transformacion == "constante":
            valor = None if _es_vacio(mapeo.valor_constante) else mapeo.valor_constante
        else:
            val_crudo = df[mapeo.columna_origen].iloc[fila_idx]
            try:
                valor = _resolver_valor_columna(val_crudo, mapeo)
            except ValueError:
                continue

        if _es_vacio(valor):
            continue
        try:
            distancia = _coercionar_valor(valor, ExposicionExternaModelo._meta.get_field("distancia_m"))
        except (ValueError, TypeError):
            continue

        campos_exposicion = {
            "unidad_muestreo": unidad_muestreo, "fuente": mapeo.fuente_externa,
        }
        clave = _clave_cache_objeto("ExposicionExterna", campos_exposicion)
        if clave is not None and clave in cache_objetos:
            obj, creado = cache_objetos[clave], False
        else:
            obj, creado = ExposicionExternaModelo.objects.get_or_create(
                unidad_muestreo=unidad_muestreo, fuente=mapeo.fuente_externa,
                defaults={"distancia_m": distancia},
            )
            if not creado and obj.distancia_m != distancia:
                obj.distancia_m = distancia
                obj.save(update_fields=["distancia_m"])
            if clave is not None:
                cache_objetos[clave] = obj
        resumen_modelos["ExposicionExterna"]["creados" if creado else "reutilizados"] += 1
        pks_por_modelo.setdefault("ExposicionExterna", set()).add(obj.pk)

        if detalle is not None:
            bucket = detalle.setdefault("ExposicionExterna", {})
            if obj.pk not in bucket and len(bucket) < _PREVIEW_MAX_POR_MODELO:
                bucket[obj.pk] = {
                    "accion": "creado" if creado else "reutilizado",
                    "campos": _representar_kwargs({
                        "unidad_muestreo": unidad_muestreo, "fuente": mapeo.fuente_externa, "distancia_m": distancia,
                    }),
                }


def _procesar_filas(df, orden, mapeos_por_modelo, carga, resumen_modelos, capturar_detalle=False, dfs_por_hoja=None, es_correccion=False):
    """Recorre cada modelo en `orden` (uno a la vez, sobre TODAS las filas) y
    crea/reutiliza sus instancias en lote, vinculando por FK las que ya se
    resolvieron para modelos anteriores en la misma fila. Se usa tanto para
    importar de verdad como, dentro de una transacción que se revierte, para
    la vista previa (capturar_detalle=True) sin escribir nada permanente.

    Antes esto procesaba fila por fila (para cada fila, para cada modelo):
    para modelos con identidad propia (UnidadMuestreo, Sitio, MuestraAmbiental,
    Parcela/Transecto vía OneToOne) eso significaba un update_or_create -varios
    round-trips- POR FILA. Con una base remota, 346 filas únicas (sin nada que
    memoizar, a diferencia de UnidadExperimental que se repite entre filas)
    superaban el timeout de gunicorn y mataban el worker a mitad de
    transacción. Ahora se recorre modelo por modelo: primero se arman los
    kwargs de TODAS las filas de ese modelo (sin tocar la BD, salvo resolver
    por pk un FK mapeado explícitamente a una columna), luego UNA consulta
    trae los que ya existen, y UN bulk_create/bulk_update escribe el resto.
    El orden topológico (`orden`) sigue garantizando que un modelo se procesa
    después de aquellos a los que referencia por FK, así que sus instancias
    ya están resueltas (con pk real) cuando se necesitan."""
    detalle = {} if capturar_detalle else None
    # A diferencia de `detalle` (limitado a _PREVIEW_MAX_POR_MODELO para la
    # UI de vista previa), esto guarda TODOS los pk tocados por esta corrida,
    # sin límite, para poder filtrar después "solo lo de esta carga".
    pks_por_modelo = {}
    # Memoiza get_or_create() de esta corrida para el branch "genérico" (ver
    # más abajo): filas repetidas con los mismos valores (p. ej. el mismo
    # ClasificacionTipo en muchas filas) no necesitan un round-trip a la BD cada
    # una. No se usa para _MODELOS_EVENTO (cada fila es una medición real
    # distinta a propósito) ni para los modelos con identidad propia (donde
    # "última fila gana" sobre los demás campos y cachear cambiaría ese
    # comportamiento) -esos dos casos ahora van en lote, ver abajo-.
    cache_objetos = {}
    # Memoiza la resolución de FK por pk (ver más abajo, en Fase 1) — de
    # solo lectura, así que es seguro compartirla entre modelos.
    cache_fk = {}
    total_filas = len(df)
    # resueltos[modelo][fila_idx] = instancia ya creada/reutilizada para esa
    # fila y ese modelo -reemplaza a instancias_fila de la versión anterior
    # (que solo vivía durante una fila): acá vive durante todo el paso por
    # ese modelo, porque ahora se procesa un modelo a la vez, no una fila a
    # la vez-.
    resueltos = {modelo: {} for modelo in orden}

    for modelo in orden:
        modelo_cls = apps.get_model("app", modelo)
        mapeos = mapeos_por_modelo.get(modelo, [])

        # Caso especial: a diferencia del resto de los modelos, una fila de
        # origen puede traer varias columnas de Cobertura (CLC, IPCC, IGBP,
        # Köppen, nombre local, Suelo IPCC), y cada una se vuelve una fila de
        # CoberturaManual DISTINTA -no se fusionan en una sola instancia como
        # el resto de este loop-, todas ligadas a la UnidadMuestreo de esa
        # misma fila. Se deja fila por fila (ya memoizado vía cache_objetos, y
        # CoberturaManual no suele ser el cuello de botella).
        if modelo == "CoberturaManual":
            for fila_idx in range(total_filas):
                _procesar_fila_cobertura(
                    df, fila_idx, mapeos, resueltos.get("UnidadMuestreo", {}).get(fila_idx),
                    resumen_modelos, pks_por_modelo, detalle, cache_objetos,
                )
            continue

        # Mismo caso especial que CoberturaManual: cada fila puede traer más
        # de un disturbio reportado (una columna por disturbio), y el FK
        # "disturbio" se resuelve/crea desde texto en vez de mapearse por pk.
        if modelo == "DisturbioManual":
            for fila_idx in range(total_filas):
                _procesar_fila_disturbio(
                    df, fila_idx, mapeos, resueltos.get("UnidadMuestreo", {}).get(fila_idx),
                    resumen_modelos, pks_por_modelo, detalle, cache_objetos,
                )
            continue

        # Mismo caso especial que CoberturaManual (rama "porcentaje"): cada
        # fila puede traer varias columnas de distancia a fuentes externas
        # (drenaje/fuego/pastoreo/cultivo), y cada una se vuelve su propia
        # fila de ExposicionExterna, distinguida por `fuente_externa` fijo
        # del mapeo (ver _procesar_fila_exposicion).
        if modelo == "ExposicionExterna":
            for fila_idx in range(total_filas):
                _procesar_fila_exposicion(
                    df, fila_idx, mapeos, resueltos.get("UnidadMuestreo", {}).get(fila_idx),
                    resumen_modelos, pks_por_modelo, detalle, cache_objetos,
                )
            continue

        # Caso especial: archivo en formato ancho (el flujo de cada gas en su
        # propia columna, ver MapeoColumna.gas_fijo) en vez de una columna
        # 'gas' + una columna 'valor'. Cada columna con gas_fijo produce su
        # propio par MuestraGEI/SubmuestraGEI por fila -no se puede fusionar
        # en el único kwargs por fila que arma el resto de este loop-.
        mapeos_valor_fijo = [
            m for m in mapeos_por_modelo.get("SubmuestraGEI", [])
            if m.campo_destino == "valor" and m.gas_fijo
        ]
        if modelo == "MuestraGEI" and mapeos_valor_fijo:
            # Se arma dentro del branch de SubmuestraGEI de abajo, uno por gas.
            continue
        if modelo == "SubmuestraGEI" and mapeos_valor_fijo:
            mapeos_resto = [m for m in mapeos if m not in mapeos_valor_fijo]
            for fila_idx in range(total_filas):
                _procesar_fila_gei_flujo(
                    df, fila_idx, mapeos_por_modelo.get("MuestraGEI", []),
                    mapeos_resto, mapeos_valor_fijo, resueltos, cache_fk,
                    resumen_modelos, pks_por_modelo, detalle, cache_objetos,
                )
            continue

        # Mapeos con `hoja_origen` (columna que viene de otra hoja): resuelve
        # el cruce UNA vez por columna acá, no dentro del loop de filas de
        # abajo (sería O(filas × cruces) en vez de O(cruces)).
        series_cruzadas = {}
        for mapeo in mapeos:
            if mapeo.hoja_origen and mapeo.hoja_origen != mapeo.hoja and mapeo.transformacion != "constante":
                df_origen = (dfs_por_hoja or {}).get(mapeo.hoja_origen)
                if df_origen is not None and mapeo.columna_origen in df_origen.columns:
                    serie, _advertencia = _resolver_columna_hoja_cruzada(df, df_origen, mapeo.columna_origen)
                    series_cruzadas[mapeo.columna_origen] = serie

        # Fase 1: arma los kwargs de cada fila sin tocar la BD -salvo
        # resolver por pk un FK mapeado explícitamente a una columna, que
        # sigue siendo por fila porque el pk viene del archivo, no de algo
        # que ya calculamos-.
        filas_kwargs = {}
        for fila_idx in range(total_filas):
            kwargs = _armar_kwargs_modelo_fila(
                df, fila_idx, mapeos, modelo_cls, resueltos, cache_fk, series_cruzadas=series_cruzadas,
            )
            if kwargs is None:
                continue

            if modelo == "UnidadExperimental":
                kwargs.setdefault("proyecto", carga.fuente.proyecto)

            if modelo == "MuestraAmbiental":
                kwargs.setdefault("fuente_datos", carga.fuente)

            if modelo == "UnidadMedida" and "codigo" not in kwargs:
                # UnidadMedida.codigo es unique=True sin default: a
                # diferencia de compartimento (blank=True, ver
                # _campos_obligatorios_faltantes), acá un '' implícito
                # rompería con IntegrityError apenas hubiera más de una
                # unidad de medida distinta en la misma carga (ej. 'g m2/h'
                # y 'μmol' del archivo real de IDEAM, bug encontrado en vivo
                # 2026-11-30 probando Flujos con datos reales, ver
                # tasks/inprogress/rediseno-carga-flujos-co2-staging-bronce.md
                # en el repo `context`). Solo "unidad_flujo" (`simbolo`) se
                # mapea desde la plantilla, nunca `codigo` -se reusa el
                # mismo valor, igual que otros catálogos de esta carga
                # (ej. UnidadExperimental.nombre vía codigo_metadato)-.
                kwargs["codigo"] = kwargs.get("simbolo", "")

            filas_kwargs[fila_idx] = kwargs

        if not filas_kwargs:
            continue

        # Fase 2: agrupa las filas por el tipo de escritura que necesitan
        # -mismo criterio que antes, solo que ahora se ejecuta en lote por
        # grupo en vez de una vez por fila-.
        grupos_identidad = {}
        filas_evento = []
        filas_generico = []
        for fila_idx, kwargs in filas_kwargs.items():
            campos_clave = _campos_clave_de_fila(modelo, modelo_cls, kwargs)
            if campos_clave:
                defaults = {k: v for k, v in kwargs.items() if k not in campos_clave}
                grupos_identidad.setdefault(frozenset(campos_clave), []).append((fila_idx, campos_clave, defaults))
            elif modelo in _MODELOS_EVENTO and not es_correccion:
                # A diferencia de UnidadMuestreo/UnidadExperimental/Sitio
                # (lugares que se reutilizan entre filas y cargas), cada fila
                # de un modelo "evento" es una medición real distinta -dos
                # lecturas pueden compartir todos sus valores mapeados sin
                # ser la misma-. Sin una identidad completa (ver arriba),
                # buscar "si ya existe" puede fusionar lecturas distintas por
                # coincidencia. Se crea siempre una fila nueva; si se re-sube
                # el mismo archivo dos veces, se duplican las lecturas que no
                # tengan la identidad completa (fecha+hora acá), igual que no
                # las protege el UniqueConstraint en BD.
                #
                # es_correccion=True (reprocesando una carga ya importada,
                # ver importar_carga) es la excepción: acá SÍ conviene buscar
                # coincidencia exacta antes de crear (rama "genérico" de
                # abajo) para no duplicar lo que ya se importó -el archivo
                # que se está reprocesando suele ser el mismo, con una
                # sección nueva agregada (p. ej. CH4 junto a CO2 ya
                # importado)-. El riesgo de fusionar dos lecturas legítimas
                # con valores idénticos se acepta acá, igual que ya se acepta
                # para el resto de los modelos "genérico".
                filas_evento.append((fila_idx, kwargs))
            else:
                filas_generico.append((fila_idx, kwargs))

        accion_por_fila = {}

        # --- Identidad propia / OneToOne: update_or_create en lote ---
        for filas in grupos_identidad.values():
            existentes = _buscar_existentes_por_identidad(modelo_cls, [c for _, c, _ in filas])
            pendientes_nuevos = {}
            a_actualizar = {}
            campos_actualizar = set()

            for fila_idx, campos_clave, defaults in filas:
                clave_hash = _clave_identidad(campos_clave)
                obj_existente = existentes.get(clave_hash)
                if obj_existente is not None:
                    for k, v in defaults.items():
                        setattr(obj_existente, k, v)
                    campos_actualizar.update(defaults.keys())
                    a_actualizar[obj_existente.pk] = obj_existente
                    resueltos[modelo][fila_idx] = obj_existente
                    accion_por_fila[fila_idx] = "reutilizados"
                    continue

                obj = pendientes_nuevos.get(clave_hash)
                if obj is None:
                    # No existe todavía con esta identidad: antes de crearlo,
                    # confirmar que esta fila trae TODOS los campos
                    # obligatorios del modelo -puede faltar alguno que solo
                    # mapea otra hoja de la misma carga (ver
                    # _campos_obligatorios_faltantes)-. Si falta algo, la
                    # fila queda incompleta (no se crea nada, no queda en
                    # `resueltos`) en vez de llegar a bulk_create sin ese
                    # campo y romper con un IntegrityError crudo.
                    if _campos_obligatorios_faltantes(modelo_cls, {**campos_clave, **defaults}):
                        continue
                    obj = modelo_cls(**campos_clave, **defaults)
                    pendientes_nuevos[clave_hash] = obj
                    accion_por_fila[fila_idx] = "creados"
                else:
                    # Dos filas de este archivo apuntan a la misma identidad
                    # que todavía no existe en la BD: mismo criterio de
                    # "última fila gana" que antes tenía update_or_create
                    # fila por fila.
                    for k, v in defaults.items():
                        setattr(obj, k, v)
                    accion_por_fila[fila_idx] = "reutilizados"
                resueltos[modelo][fila_idx] = obj

            if pendientes_nuevos:
                modelo_cls.objects.bulk_create(list(pendientes_nuevos.values()))
            if a_actualizar and campos_actualizar:
                modelo_cls.objects.bulk_update(list(a_actualizar.values()), list(campos_actualizar))

        # --- Evento: create en lote ---
        if filas_evento:
            instancias = [modelo_cls(**kwargs) for _, kwargs in filas_evento]
            modelo_cls.objects.bulk_create(instancias)
            for (fila_idx, _kwargs), obj in zip(filas_evento, instancias):
                resueltos[modelo][fila_idx] = obj
                accion_por_fila[fila_idx] = "creados"

        # --- Genérico (modelos "perfil" sin identidad propia, p. ej.
        # Disturbio/Vegetación): get_or_create con memoización, sin cambios
        # de fondo -no es el cuello de botella, y el manejo de
        # MultipleObjectsReturned (filtro parcial que matchea más de uno) es
        # más simple de mantener fila por fila-.
        for fila_idx, kwargs in filas_generico:
            clave = _clave_cache_objeto(modelo, kwargs)
            if clave is not None and clave in cache_objetos:
                obj, creado = cache_objetos[clave], False
            else:
                # Antes de get_or_create: si no existe todavía un objeto que
                # matchee este kwargs parcial Y a la fila le falta algún
                # campo obligatorio del modelo (p. ej. UnidadMuestreo.tipo,
                # que esta fila no trae porque viene de una hoja -Dato- que
                # no lo mapea, y la hoja que sí lo mapea -Metadato- no creó
                # el objeto antes, p. ej. por un codigo_metadato que no
                # matchea exacto entre hojas), no se puede crear sin romper
                # un not-null de la BD: la fila queda incompleta en vez de
                # intentarlo (ver _campos_obligatorios_faltantes).
                obj = modelo_cls.objects.filter(**kwargs).first()
                creado = False
                if obj is None:
                    if _campos_obligatorios_faltantes(modelo_cls, kwargs):
                        continue
                    try:
                        obj, creado = modelo_cls.objects.get_or_create(**kwargs)
                    except modelo_cls.MultipleObjectsReturned:
                        # kwargs es un subconjunto parcial de los campos del
                        # modelo (los que esta fila trae con valor real): si dos
                        # filas distintas ya crearon variantes que coinciden en
                        # ese subconjunto pero difieren en un campo que esta fila
                        # no trae, el filtro parcial matchea a más de uno. No hay
                        # forma de saber cuál es "el correcto" con la información
                        # de esta fila, así que se toma cualquiera de los que ya
                        # matchean en vez de romper la carga entera.
                        obj = modelo_cls.objects.filter(**kwargs).first()
                        creado = False
                if clave is not None:
                    cache_objetos[clave] = obj
            resueltos[modelo][fila_idx] = obj
            accion_por_fila[fila_idx] = "creados" if creado else "reutilizados"

        for fila_idx, accion in accion_por_fila.items():
            resumen_modelos[modelo][accion] += 1

        for obj in resueltos[modelo].values():
            pks_por_modelo.setdefault(modelo, set()).add(obj.pk)

        if detalle is not None:
            bucket = detalle.setdefault(modelo, {})
            for fila_idx in sorted(resueltos[modelo]):
                if len(bucket) >= _PREVIEW_MAX_POR_MODELO:
                    break
                obj = resueltos[modelo][fila_idx]
                if obj.pk in bucket:
                    continue
                bucket[obj.pk] = {
                    "accion": "creado" if accion_por_fila[fila_idx] == "creados" else "reutilizado",
                    "campos": _representar_kwargs(filas_kwargs[fila_idx]),
                }

    return detalle, pks_por_modelo


def _preparar_importacion(carga, hasta_grupo_solicitado):
    """Validaciones y datos comunes a importar_carga y previsualizar_carga:
    resuelve `hasta_grupo`, arma los mapeos de la sección y valida el archivo.
    Devuelve (mapeos, hasta_grupo, grupo_maximo, error_response) — si hay
    error, todo lo demás es None y `error_response` ya es el JsonResponse a
    devolver tal cual."""
    todos_mapeos = list(carga.mapeos.exclude(modelo_destino=""))
    if not todos_mapeos:
        return None, None, None, JsonResponse({"error": "La carga no tiene mapeos definidos."}, status=400)

    # No usar el máximo entre los mapeos YA guardados: si el archivo todavía
    # no tiene columnas mapeadas para las últimas secciones del wizard (el
    # usuario no ha llegado ahí, o falta marcarlas "sin datos"), eso daría un
    # grupo_maximo menor al real y la carga quedaría marcada "importado"
    # -bloqueando el mapeo- a mitad de camino, aunque el wizard siga
    # mostrando secciones pendientes (con candado) más adelante.
    grupo_maximo = len(SECCIONES_ETL) - 1
    hasta_grupo = hasta_grupo_solicitado if hasta_grupo_solicitado is not None else grupo_maximo
    try:
        hasta_grupo = int(hasta_grupo)
    except (TypeError, ValueError):
        return None, None, None, JsonResponse({"error": "hasta_grupo inválido"}, status=400)

    mapeos = [m for m in todos_mapeos if _grupo_de_modelo(m.modelo_destino) <= hasta_grupo]
    if not mapeos:
        return None, None, None, JsonResponse({"error": "No hay mapeos para esta sección."}, status=400)

    return mapeos, hasta_grupo, grupo_maximo, None


def _validar_seccion(carga, df, mapeos, hoja=None, dfs_por_hoja=None, mapeos_todas_hojas=None):
    """Corre todas las validaciones de ESTA hoja (por columna + reglas de
    negocio) sobre el subconjunto `mapeos` -ya acotado a UNA hoja por el
    llamador (`_leer_y_validar_multihoja`), así que `df` y `mapeos` siempre
    se corresponden entre sí-. Los chequeos de columna (`_validar_columna`,
    `_validar_unicidad_unidad_experimental`) siguen por hoja: cada hoja
    escribe sus propias filas (`_procesar_filas_multihoja` procesa hoja por
    hoja). Pero los chequeos de "campo obligatorio sin mapear" (nombre/tipo/
    unidad_experimental de UnidadMuestreo, etc.) reciben además
    `mapeos_todas_hojas` -todas las hojas de la carga/sección, no solo
    esta- porque esos campos SÍ pueden venir resueltos en otra hoja de la
    misma carga (típicamente: Metadato trae nombre/tipo/unidad_experimental,
    Dato solo trae la columna de referencia `codigo_metadato`) sin que eso
    sea un problema real al promover -`_procesar_filas_multihoja` ya junta
    las hojas de la carga en la misma transacción-. Si no se pasa
    `mapeos_todas_hojas`, cada función cae a `mapeos` (comportamiento previo).
    Las constantes (`transformacion == "constante"`) no se validan acá:
    `_leer_y_validar_multihoja` las valida una sola vez por sección,
    deduplicadas, porque su formato/tipo no depende de la hoja. `dfs_por_hoja`
    (todas las hojas ya leídas de esta carga) se pasa a `_validar_columna`
    para resolver los mapeos con `hoja_origen` seteado (columna que viene de
    otra hoja). Devuelve (resultados, total_errores, filas_con_error)."""
    resultados = []
    filas_con_error = set()
    for mapeo in mapeos:
        if mapeo.transformacion == "constante":
            continue
        resultado = _validar_columna(df, mapeo, dfs_por_hoja=dfs_por_hoja)
        if "advertencia" not in resultado:
            for e in resultado["errores"]:
                filas_con_error.add(e["fila"])
        resultados.append(resultado)

    resultado_ue = _validar_unicidad_unidad_experimental(carga, df, mapeos)
    if resultado_ue is not None:
        for e in resultado_ue["errores"]:
            filas_con_error.add(e["fila"])
        resultados.append(resultado_ue)

    modelos_incluidos = {m.modelo_destino for m in mapeos}
    resultado_ue_obl = _validar_obligatorios_unidad_experimental(
        mapeos, modelos_incluidos, len(df), hoja=hoja, mapeos_todas_hojas=mapeos_todas_hojas,
    )
    if resultado_ue_obl is not None:
        for e in resultado_ue_obl["errores"]:
            filas_con_error.add(e["fila"])
        resultados.append(resultado_ue_obl)

    resultado_um = _validar_obligatorios_unidad_muestreo(
        mapeos, modelos_incluidos, len(df), hoja=hoja, mapeos_todas_hojas=mapeos_todas_hojas,
    )
    if resultado_um is not None:
        for e in resultado_um["errores"]:
            filas_con_error.add(e["fila"])
        resultados.append(resultado_um)

    resultado_ma = _validar_obligatorios_muestra_ambiental(
        mapeos, modelos_incluidos, len(df), hoja=hoja, mapeos_todas_hojas=mapeos_todas_hojas,
    )
    if resultado_ma is not None:
        for e in resultado_ma["errores"]:
            filas_con_error.add(e["fila"])
        resultados.append(resultado_ma)

    total_errores = sum(len(r["errores"]) for r in resultados if "advertencia" not in r)
    return resultados, total_errores, filas_con_error


def _leer_y_validar_multihoja(carga, mapeos, on_progreso=None):
    """Agrupa `mapeos` (de una sección, potencialmente de varias hojas) por
    `hoja`, corre `_validar_seccion` por cada una con su propio DataFrame
    -incluyendo sus constantes, para los chequeos de obligatorios por hoja-,
    y fusiona los resultados. Al final valida, una sola vez por sección, las
    constantes (deduplicadas por si el mismo atributo manual quedó guardado
    en más de una hoja: su formato/tipo no depende de la hoja, así que
    validarlo por cada una sería trabajo repetido, no un chequeo distinto).

    Los mapeos con `hoja_origen` seteado (columna que viene de otra hoja,
    ver `_resolver_columna_hoja_cruzada`) necesitan el DataFrame de ESA otra
    hoja disponible además del de su propia `hoja` — por eso se leen todas
    las hojas involucradas (mapeadas + de origen) ANTES de validar ninguna,
    en vez de leer y validar hoja por hoja como antes: si se validara en el
    mismo orden en que se leen, una hoja podría necesitar el DataFrame de
    otra que "sorted()" todavía no alcanzó a leer.

    La lectura de cada hoja (I/O contra el archivo/caché) y su validación
    (de solo lectura, sin tocar la BD de escritura) corren en paralelo con
    un `ThreadPoolExecutor` — son independientes entre sí, a diferencia de
    la fase de escritura (`_procesar_filas_multihoja`), que sí se deja
    secuencial porque varias hojas pueden compartir un mismo modelo
    (ej. UnidadMuestreo) y un `get_or_create` concurrente sobre el mismo
    `nombre` arriesgaría duplicados/IntegrityError. Cada hilo cierra su
    conexión de BD al terminar para no dejarlas acumuladas.

    Devuelve (resultados, total_errores, total_filas_combinado,
    filas_con_error_combinado, dfs_por_hoja) -`dfs_por_hoja` se reutiliza
    después al importar, para no releer-."""
    from django.db import connections

    resultados = []
    total_errores = 0
    total_filas_combinado = 0
    filas_con_error_combinado = 0
    dfs_por_hoja = {}

    hojas_mapeadas = sorted({m.hoja for m in mapeos})
    mapeos_cruzados = [m for m in mapeos if m.hoja_origen and m.hoja_origen != m.hoja]
    hojas_origen_extra = sorted({m.hoja_origen for m in mapeos_cruzados} - set(hojas_mapeadas))
    todas_hojas = [*hojas_mapeadas, *hojas_origen_extra]

    def _leer_hoja(hoja):
        try:
            return hoja, _leer_dataframe_carga(carga, hoja)
        finally:
            connections.close_all()

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(todas_hojas) or 1)) as executor:
        for hoja, df in executor.map(_leer_hoja, todas_hojas):
            dfs_por_hoja[hoja] = df

    for hoja in hojas_mapeadas:
        mapeos_hoja = [m for m in mapeos if m.hoja == hoja]
        _aplicar_estrategia_nulos(dfs_por_hoja[hoja], mapeos_hoja)
    for hoja_origen in {m.hoja_origen for m in mapeos_cruzados}:
        _aplicar_estrategia_nulos(
            dfs_por_hoja[hoja_origen], [m for m in mapeos_cruzados if m.hoja_origen == hoja_origen],
        )

    def _validar_hoja(hoja):
        try:
            mapeos_hoja = [m for m in mapeos if m.hoja == hoja]
            df = dfs_por_hoja[hoja]
            resultados_hoja, errores_hoja, filas_hoja = _validar_seccion(
                carga, df, mapeos_hoja, hoja=hoja, dfs_por_hoja=dfs_por_hoja, mapeos_todas_hojas=mapeos,
            )
            return hoja, resultados_hoja, errores_hoja, len(df), len(filas_hoja)
        finally:
            connections.close_all()

    resultados_por_hoja = {}
    completados = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(hojas_mapeadas) or 1)) as executor:
        futuros = {executor.submit(_validar_hoja, hoja): hoja for hoja in hojas_mapeadas}
        for futuro in concurrent.futures.as_completed(futuros):
            hoja, resultados_hoja, errores_hoja, n_filas, n_filas_error = futuro.result()
            resultados_por_hoja[hoja] = (resultados_hoja, errores_hoja, n_filas, n_filas_error)
            completados += 1
            if on_progreso:
                on_progreso(completados, len(hojas_mapeadas), hoja)

    # Se fusiona en el orden determinístico `hojas_mapeadas` (no en el orden
    # de finalización de los hilos), para que la salida no dependa de
    # timing y sea reproducible.
    for hoja in hojas_mapeadas:
        resultados_hoja, errores_hoja, n_filas, n_filas_error = resultados_por_hoja[hoja]
        resultados.extend(resultados_hoja)
        total_errores += errores_hoja
        total_filas_combinado += n_filas
        filas_con_error_combinado += n_filas_error

    vistos_constantes = set()
    for mapeo in mapeos:
        if mapeo.transformacion != "constante":
            continue
        clave = (mapeo.modelo_destino, mapeo.campo_destino, mapeo.valor_constante)
        if clave in vistos_constantes:
            continue
        vistos_constantes.add(clave)
        resultado = _validar_constante(mapeo, total_filas_combinado)
        resultados.append(resultado)
        if "advertencia" not in resultado and resultado["errores"]:
            total_errores += len(resultado["errores"])
            filas_con_error_combinado += 1

    return resultados, total_errores, total_filas_combinado, filas_con_error_combinado, dfs_por_hoja


def _procesar_filas_multihoja(carga, mapeos, orden, resumen_modelos, dfs_por_hoja, capturar_detalle=False, on_progreso=None, es_correccion=False):
    """Como `_procesar_filas`, pero corriendo una vez por cada hoja presente
    en `mapeos` (con su propio DataFrame) y fusionando detalle/pks — una
    misma sección puede tener columnas mapeadas desde más de una hoja.

    `_procesar_filas` arranca con un `resueltos` vacío CADA VEZ que se llama
    (una vez por hoja, acá abajo): no hay memoria entre hojas más que lo que
    ya quedó escrito en la BD. Para un modelo con identidad propia que varias
    hojas comparten (típicamente UnidadMuestreo, vía `codigo_metadato`:
    Metadato trae nombre/tipo/unidad_experimental, Dato solo la columna de
    referencia), la hoja que se procese PRIMERO es la que efectivamente crea
    esa fila -la(s) siguiente(s) la encuentran por identidad y solo
    actualizan los campos que sí traen-. Si la hoja "pobre" (Dato) se
    procesa antes que la "rica" (Metadato), crea la fila sin los campos
    obligatorios que solo Metadato mapea -not-null constraint de la BD,
    bug encontrado 2026-11-24 probando la carga real de Biomasa, ver
    tasks/inprogress/plantilla-metadato-dato-biomasa.md en el repo
    `context`-. `sorted()` alfabético no garantiza esto ("Dato" < "Metadato"
    para CUALQUIER metodología de este repo) así que se ordena por cantidad
    de modelos distintos mapeados en la hoja, de mayor a menor -la hoja más
    completa primero-, alfabético solo para desempatar."""
    detalle_combinado = {} if capturar_detalle else None
    pks_combinado = {}
    modelos_por_hoja_todas = defaultdict(set)
    for m in mapeos:
        modelos_por_hoja_todas[m.hoja].add(m.modelo_destino)
    hojas = sorted({m.hoja for m in mapeos}, key=lambda h: (-len(modelos_por_hoja_todas[h]), h))
    for i, hoja in enumerate(hojas, start=1):
        if on_progreso:
            on_progreso(i - 1, len(hojas), hoja)
        mapeos_hoja = [m for m in mapeos if m.hoja == hoja]
        modelos_hoja = {m.modelo_destino for m in mapeos_hoja}
        orden_hoja = [modelo for modelo in orden if modelo in modelos_hoja]
        mapeos_por_modelo_hoja = {}
        for m in mapeos_hoja:
            mapeos_por_modelo_hoja.setdefault(m.modelo_destino, []).append(m)

        detalle_hoja, pks_hoja = _procesar_filas(
            dfs_por_hoja[hoja], orden_hoja, mapeos_por_modelo_hoja, carga, resumen_modelos, capturar_detalle,
            dfs_por_hoja=dfs_por_hoja, es_correccion=es_correccion,
        )
        if detalle_hoja:
            for modelo, bucket in detalle_hoja.items():
                detalle_combinado.setdefault(modelo, {}).update(bucket)
        for modelo, pks in pks_hoja.items():
            pks_combinado.setdefault(modelo, set()).update(pks)

    if on_progreso and hojas:
        on_progreso(len(hojas), len(hojas), hojas[-1])

    return detalle_combinado, pks_combinado


@csrf_exempt
@requiere_nivel("reportador")
def previsualizar_carga(request, fuente_id, carga_id):
    """Simula la importación de esta sección (mismo orden de creación/vínculo
    por FK que importar_carga) sin escribir nada permanente en la base, para
    mostrar en el wizard qué se va a crear/reutilizar y con qué referencias
    antes de confirmar el guardado."""
    if request.method != "POST":
        return JsonResponse({"error": "Método no permitido"}, status=405)

    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    try:
        body = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "JSON inválido"}, status=400)

    mapeos, hasta_grupo, grupo_maximo, error_response = _preparar_importacion(carga, body.get("hasta_grupo"))
    if error_response is not None:
        return error_response

    try:
        resultados, total_errores, total_filas, filas_con_error, dfs_por_hoja = _leer_y_validar_multihoja(carga, mapeos)
        if total_errores > 0:
            return JsonResponse({
                "ok": False,
                "resumen": {
                    "total_filas": total_filas,
                    "columnas_mapeadas": len(mapeos),
                    "total_errores": total_errores,
                    "filas_limpias": total_filas - filas_con_error,
                    "filas_con_errores": filas_con_error,
                },
                "columnas": resultados,
            }, status=400, json_dumps_params={"ensure_ascii": False})

        modelos_incluidos = sorted({m.modelo_destino for m in mapeos})
        orden = _orden_topologico(modelos_incluidos)

        resumen_modelos = {m: {"creados": 0, "reutilizados": 0} for m in modelos_incluidos}

        with transaction.atomic():
            sid = transaction.savepoint()
            detalle, _pks = _procesar_filas_multihoja(
                carga, mapeos, orden, resumen_modelos, dfs_por_hoja, capturar_detalle=True,
                es_correccion=carga.estado == "importado",
            )
            transaction.savepoint_rollback(sid)

        modelos_preview = {
            modelo: {
                "registros": list(bucket.values()),
                "total": resumen_modelos[modelo]["creados"] + resumen_modelos[modelo]["reutilizados"],
                # Conteo real (sobre TODAS las filas, no solo las de la
                # muestra de `bucket`, que está recortada a
                # _PREVIEW_MAX_POR_MODELO para no mandar miles de filas al
                # navegador). El frontend debe mostrar estos, no derivarlos
                # de `registros` — con archivos grandes, la muestra recortada
                # no representa la proporción real de nuevos/reutilizados.
                "creados": resumen_modelos[modelo]["creados"],
                "reutilizados": resumen_modelos[modelo]["reutilizados"],
                "truncado": (resumen_modelos[modelo]["creados"] + resumen_modelos[modelo]["reutilizados"]) > len(bucket),
            }
            for modelo, bucket in (detalle or {}).items()
        }

        return JsonResponse({
            "ok": True,
            "hasta_grupo": hasta_grupo,
            "completo": hasta_grupo >= grupo_maximo,
            "modelos": resumen_modelos,
            "detalle": modelos_preview,
        }, json_dumps_params={"ensure_ascii": False})

    except (ValueError, FileNotFoundError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:
        return JsonResponse({"error": str(exc)}, status=500)


def _guardar_progreso(carga, **campos):
    # `progreso_mensaje` es un CharField(max_length=255) -un mensaje de
    # excepción más largo (p. ej. el DETAIL completo de un IntegrityError de
    # Postgres) revienta el propio guardado del error con un
    # StringDataRightTruncation, dejando el polling del frontend esperando
    # para siempre en vez de recibir el estado "error".
    if "mensaje" in campos and campos["mensaje"] and len(campos["mensaje"]) > 255:
        campos["mensaje"] = campos["mensaje"][:252] + "..."
    for campo, valor in campos.items():
        setattr(carga, f"progreso_{campo}", valor)
    carga.save(update_fields=[f"progreso_{campo}" for campo in campos])


def _ejecutar_importacion_async(carga_id, hasta_grupo_solicitado):
    """Corre en un hilo en background (sin worker/Celery separado — un solo
    Web Service gunicorn) lo que antes hacía `importar_carga` de forma
    síncrona, reportando avance en `CargaArchivo.progreso_*` para que el
    frontend haga polling en vez de bloquear la petición HTTP. Si el proceso
    de gunicorn se reinicia a mitad de camino, el job se pierde sin
    recuperación automática — aceptable al volumen actual del proyecto."""
    from django.db import connections

    carga = CargaArchivo.objects.get(pk=carga_id)
    # Capturado ANTES de tocar `carga.estado` más abajo: distingue una
    # importación de verdad (primera vez) de una corrección sobre una carga
    # que ya se había marcado "importado" -ver es_correccion en _procesar_filas-.
    es_correccion = carga.estado == "importado"
    try:
        mapeos, hasta_grupo, grupo_maximo, error_response = _preparar_importacion(carga, hasta_grupo_solicitado)
        if error_response is not None:
            mensaje = json.loads(error_response.content.decode("utf-8")).get("error", "Error al preparar la importación.")
            _guardar_progreso(carga, estado="error", mensaje=mensaje, resultado={"error": mensaje})
            return

        total_hojas = len(sorted({m.hoja for m in mapeos})) or 1

        def _reportar(actual, mensaje):
            _guardar_progreso(carga, actual=actual, total=total_hojas * 2, mensaje=mensaje)

        resultados, total_errores, total_filas, filas_con_error, dfs_por_hoja = _leer_y_validar_multihoja(
            carga, mapeos, on_progreso=lambda i, n, hoja: _reportar(i, f"Validando hoja '{hoja}' ({i}/{n})…"),
        )
        if total_errores > 0:
            resultado = {
                "ok": False,
                "resumen": {
                    "total_filas": total_filas,
                    "columnas_mapeadas": len(mapeos),
                    "total_errores": total_errores,
                    "filas_limpias": total_filas - filas_con_error,
                    "filas_con_errores": filas_con_error,
                },
                "columnas": resultados,
            }
            _guardar_progreso(carga, estado="completado", mensaje="Se encontraron errores de validación.", resultado=resultado)
            return

        modelos_incluidos = sorted({m.modelo_destino for m in mapeos})
        orden = _orden_topologico(modelos_incluidos)
        resumen_modelos = {m: {"creados": 0, "reutilizados": 0} for m in modelos_incluidos}

        with transaction.atomic():
            _, pks_por_modelo = _procesar_filas_multihoja(
                carga, mapeos, orden, resumen_modelos, dfs_por_hoja,
                on_progreso=lambda i, n, hoja: _reportar(total_hojas + i, f"Guardando hoja '{hoja}' ({i}/{n})…"),
                es_correccion=es_correccion,
            )

            # Acumula (no reemplaza) los pk tocados por esta sección con los de
            # secciones anteriores de la misma carga, para poder mostrar luego
            # "solo lo de esta carga" en el panel de visualización.
            acumulado = carga.pks_importados or {}
            for modelo, pks in pks_por_modelo.items():
                existentes = set(acumulado.get(modelo, []))
                acumulado[modelo] = sorted(existentes | pks)
            carga.pks_importados = acumulado

            campos_actualizar = ["pks_importados"]
            if hasta_grupo >= grupo_maximo:
                carga.estado = "importado"
                campos_actualizar.append("estado")
            carga.save(update_fields=campos_actualizar)

            if hasta_grupo >= grupo_maximo and carga.fuente.estado != "completo":
                carga.fuente.estado = "completo"
                carga.fuente.save(update_fields=["estado"])

        resultado = {
            "ok": True,
            "hasta_grupo": hasta_grupo,
            "completo": hasta_grupo >= grupo_maximo,
            "modelos": resumen_modelos,
        }
        _guardar_progreso(carga, estado="completado", actual=total_hojas * 2, mensaje="Completado.", resultado=resultado)

    except (ValueError, FileNotFoundError) as exc:
        _guardar_progreso(carga, estado="error", mensaje=str(exc), resultado={"error": str(exc)})
    except Exception as exc:
        logger.exception("Error al importar la carga %s en background", carga_id)
        _guardar_progreso(carga, estado="error", mensaje=str(exc), resultado={"error": str(exc)})
    finally:
        connections.close_all()


@csrf_exempt
@requiere_nivel("reportador")
def importar_carga(request, fuente_id, carga_id):
    if request.method != "POST":
        return JsonResponse({"error": "Método no permitido"}, status=405)

    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    if carga.progreso_estado == "en_progreso":
        return JsonResponse({"error": "Ya hay una importación en curso para esta carga."}, status=409)

    try:
        body = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "JSON inválido"}, status=400)

    hasta_grupo_solicitado = body.get("hasta_grupo")
    mapeos, hasta_grupo, grupo_maximo, error_response = _preparar_importacion(carga, hasta_grupo_solicitado)
    if error_response is not None:
        return error_response

    # La carga (o la fuente, si esto es una carga nueva creada para corregir
    # una fuente ya completa -ver upload_archivo, que copia los mapeos
    # previos-) puede ya haberse importado por completo. Es seguro
    # reprocesar: los modelos con identidad propia (UnidadExperimental,
    # UnidadMuestreo, Sitio, Parcela/Transecto, etc.) se reutilizan por su
    # clave y sobreescriben los campos recién mapeados en el registro
    # existente; los modelos "evento" sin identidad completa (ver
    # _MODELOS_EVENTO) usan es_correccion en _procesar_filas para buscar
    # coincidencia exacta antes de crear -si ya existe una fila igual, se
    # reutiliza sin duplicarla; si es nueva (p. ej. CH4 agregado junto a un
    # CO2 ya importado), se crea-.
    carga.progreso_estado = "en_progreso"
    carga.progreso_actual = 0
    carga.progreso_total = 0
    carga.progreso_mensaje = "Iniciando…"
    carga.progreso_resultado = None
    carga.save(update_fields=["progreso_estado", "progreso_actual", "progreso_total", "progreso_mensaje", "progreso_resultado"])

    threading.Thread(target=_ejecutar_importacion_async, args=(carga.id, hasta_grupo_solicitado), daemon=True).start()

    return JsonResponse({"job_iniciado": True}, status=202)


@csrf_exempt
@requiere_nivel("reportador")
def estado_importacion(request, fuente_id, carga_id):
    if request.method != "GET":
        return JsonResponse({"error": "Método no permitido"}, status=405)

    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    data = {
        "estado": carga.progreso_estado,
        "actual": carga.progreso_actual,
        "total": carga.progreso_total,
        "mensaje": carga.progreso_mensaje,
    }
    if carga.progreso_estado in ("completado", "error"):
        data["resultado"] = carga.progreso_resultado
    return JsonResponse(data, json_dumps_params={"ensure_ascii": False})


# ── Panel de visualización: tabla desnormalizada de lo importado ───────────
# Cada "vista" define, para un modelo base, la cadena de FKs hacia arriba que
# se aplana en columnas prefijadas por modelo. Cada tupla de la cadena es
# (nombre_modelo, ruta_de_atributos_desde_el_modelo_base).
#
# "submuestra_gei" llega a UnidadMuestreo/UnidadExperimental/Sitio por el
# vínculo directo MuestraGEI.unidad_muestreo. "unidad_muestreo" es una vista
# aparte para cargas que todavía no tienen MuestraGEI/SubmuestraGEI
# importadas (solo unidad de muestreo/experimental).
#
# SubmuestraGEI ya no tiene un campo `unidad_medida` propio (todas sus tomas
# comparten la unidad reportada por la fuente para la muestra completa): el
# campo vive en MuestraGEI.unidad_medida (ver app/models/co2.py). TipoMuestra
# (equipo → gas → unidad habitual) es solo catálogo de referencia, no la
# fuente de este dato. `fecha` sí es propia de cada SubmuestraGEI (cada toma
# puede caer en un día distinto, p. ej. cobija nocturna cruzando medianoche).
# Compartido por las hojas de metodología (MOM, COS, Biomasa): unidad
# experimental, unidad muestral y coordenadas primero, como referencia para
# cruzar con la hoja "Unidad Muestreo-Experimental" (que ya trae el detalle
# completo del sitio y la unidad); acá solo se repiten esos datos de
# contexto, no todo Sitio/UnidadExperimental/Parcela — el resto de columnas
# de cada hoja es la medición propia de esa metodología.
_CAMPOS_METODOLOGIA = {
    "UnidadMuestreo": {"alias": {"nombre": "nombre unidad de muestreo"}},
    "UnidadExperimental": {"incluir": ["nombre"], "alias": {"nombre": "nombre unidad experimental"}},
    "Parcela": {"alias": {"descripcion": "descripción parcela"}},
    "Sitio": {"incluir": ["latitud", "longitud"]},
}
_ORDEN_COLUMNAS_METODOLOGIA = [
    "UnidadExperimental.nombre", "UnidadMuestreo.nombre", "Sitio.latitud", "Sitio.longitud",
]

# Orden de las hojas "Biomasa - Metadato"/"Biomasa - Dato" de la plantilla
# descargable (ver context/docs/arquitectura/plantilla-metadato-dato-biomasa.md,
# releva el Excel real de IDEAM) — mismas claves de pivoteo
# (cobertura/disturbio/ecosistema/exposición externa) que usa Flujos CO2
# (`_COLUMNAS_PIVOTE_METADATO_GEI`, definida más abajo en este archivo), que
# son genéricas a cualquier `UnidadMuestreo`, no específicas de GEI.
_ORDEN_COLUMNAS_METADATO_BIOMASA_PLANTILLA = [
    "UnidadMuestreo.codigo_metadato",
    "UnidadExperimental.nombre", "UnidadMuestreo.nombre",
    "Region.nombre", "Departamento.nombre", "Municipio.nombre", "Vereda.nombre",
    "Sitio.tipo_localizacion", "Sitio.latitud", "Sitio.longitud", "SistemaReferencia.nombre",
    "Sitio.altitud", "Sitio.pendiente", "Sitio.topografia", "Sitio.uso_actual",
    "UnidadMuestreo.tipo_muestreo", "UnidadMuestreoTipo.nombre",
    "Parcela.forma", "Parcela.medida_largo", "Parcela.medida_ancho", "Parcela.distancia", "Parcela.diametro", "Parcela.area",
    "ValorClasificacionTipo.valor__Disturbio", "DisturbioManual.es_dominante",
    "DisturbioManual.anios_disturbio", "DisturbioManual.anios_desde_fin",
    "ValorClasificacionTipo.valor__Suelo_IPCC",
    "ValorClasificacionEcosistema.valor",
    "EcosistemaManual.estado_conservacion",
    "EcosistemaManual.proteccion_legal",
    "ValorClasificacionTipo.valor__IPCC", "ValorClasificacionTipo.valor__CLC", "ValorClasificacionTipo.valor__IGBP",
    "ValorClasificacionTipo.valor__nombre_comun",
    "ValorClasificacionTipo.valor__veg_pri", "CoberturaManual.porcentaje__pri",
    "ValorClasificacionTipo.valor__veg_sec", "CoberturaManual.porcentaje__sec",
    "ValorClasificacionTipo.valor__veg_ter", "CoberturaManual.porcentaje__ter",
    "ExposicionExterna.distancia_m__drenaje", "ExposicionExterna.distancia_m__fuego",
    "ExposicionExterna.distancia_m__pastoreo", "ExposicionExterna.distancia_m__cultivo",
]
_ORDEN_COLUMNAS_DATO_BIOMASA_PLANTILLA = [
    "UnidadMuestreo.codigo_metadato",
    "MuestraBiomasa.fecha",
    "MuestraBiomasa.prod_biomasa_g",
    "MuestraBiomasa.contenido_carbono",
    "MuestraBiomasa.prom_tonc_ha",
    "MuestraBiomasa.sd_tonc_ha",
    "MuestraBiomasa.min_tonc_ha",
    "MuestraBiomasa.max_tonc_ha",
]

# Orden de las hojas "COS Metadato"/"COS Dato" de la plantilla descargable
# (ver context/docs/arquitectura/plantilla-metadato-dato-cos.md, releva el
# Excel real de IDEAM "Metadatos y BD COS.xlsx") — mismas claves de pivoteo
# de cobertura/disturbio/ecosistema/Suelo_IPCC que Flujos/Biomasa, más las
# propias de COS (CaracterizacionMuestreoSuelo/MonitoreoSuelo, ver
# `_COLUMNAS_PIVOTE_METADATO_COS_MONITOREO` más abajo).
_ORDEN_COLUMNAS_METADATO_COS_PLANTILLA = [
    "UnidadMuestreo.codigo_metadato", "UnidadMuestreo.nombre",
    "UnidadExperimental.nombre", "UnidadMuestreoTipo.nombre",
    # Region/Departamento/Municipio/Vereda: sin columna por ahora (decisión de
    # la usuaria, 2026-11-24) — ver nota en `cos_metadato["cadena"]` más abajo.
    "Sitio.nombre", "Sitio.tipo_localizacion",
    "Sitio.latitud", "Sitio.longitud", "SistemaReferencia.nombre",
    "Sitio.altitud", "Sitio.pendiente", "Sitio.topografia",
    "ValorClasificacionEcosistema.valor",
    "ValorClasificacionTipo.valor__IPCC", "ValorClasificacionTipo.valor__CLC",
    "ValorClasificacionTipo.valor__IGBP", "ValorClasificacionTipo.valor__nombre_comun",
    "ValorClasificacionTipo.valor__Suelo_IPCC",
    "ValorClasificacionTipo.valor__Disturbio",
    "DisturbioManual.anios_disturbio", "DisturbioManual.anios_desde_fin",
    "Sitio.uso_actual",
    "EcosistemaManual.estado_conservacion",
    "EcosistemaManual.proteccion_legal",
    "DisturbioManual.es_dominante",
    "UnidadMuestreo.compartimento",
    "CaracterizacionMuestreoSuelo.profundidad_perfil", "CaracterizacionMuestreoSuelo.intervalos_perfil",
    "MonitoreoSuelo.activo__macrofosiles", "MonitoreoSuelo.protocolo__macrofosiles",
    "MonitoreoSuelo.activo__datacion", "MonitoreoSuelo.protocolo__datacion",
    "MonitoreoSuelo.activo__densidad_aparente", "MonitoreoSuelo.protocolo__densidad_aparente",
    "MonitoreoSuelo.activo__cos", "MonitoreoSuelo.protocolo__cos",
]
_ORDEN_COLUMNAS_DATO_COS_PLANTILLA = [
    "UnidadMuestreo.codigo_metadato",
    "SubmuestraSuelo.barreno_vol",
    "SubmuestraSuelo.profundidad_desde_cm", "SubmuestraSuelo.profundidad_hasta_cm",
    "SubmuestraSuelo.densidad_aparente_g_cm3",
    "SubmuestraSuelo.carbono_pct",
    "SubmuestraSuelo.soil_chem_c_org",
    "SubmuestraSuelo.medida_error",
    "SubmuestraSuelo.metodologia_tipo_muestreo",
    "SubmuestraSuelo.metodologia_distancia_m",
    "SubmuestraSuelo.metodologia_azimut",
    "SubmuestraSuelo.metodologia_analisis",
]

# Orden de las hojas "MOM Metadato"/"MOM Dato" de la plantilla descargable
# (ver context/docs/arquitectura/plantilla-metadato-dato-mom.md, releva el
# Excel real de IDEAM "MOM.xlsx") — mismas claves de pivoteo de
# cobertura/disturbio/ecosistema/exposición externa que Flujos/Biomasa
# (`_COLUMNAS_PIVOTE_METADATO_GEI`), más las propias de MOM (MonitoreoParcela,
# ver `_COLUMNAS_PIVOTE_METADATO_MOM_MONITOREO` más abajo).
_ORDEN_COLUMNAS_METADATO_MOM_PLANTILLA = [
    "UnidadMuestreo.codigo_metadato",
    "UnidadExperimental.nombre", "UnidadMuestreo.nombre",
    # Region/Departamento/Municipio/Vereda: sin columna por ahora (decisión
    # de la usuaria, 2026-11-24) — ver nota en `mom_metadato["cadena"]` más
    # abajo.
    "Sitio.tipo_localizacion", "Sitio.latitud", "Sitio.longitud", "SistemaReferencia.nombre",
    "Sitio.altitud", "Sitio.pendiente", "Sitio.topografia",
    "ValorClasificacionEcosistema.valor",
    "ValorClasificacionTipo.valor__IPCC", "ValorClasificacionTipo.valor__CLC", "ValorClasificacionTipo.valor__IGBP",
    "ValorClasificacionTipo.valor__nombre_comun",
    "ValorClasificacionTipo.valor__Suelo_IPCC",
    "ValorClasificacionTipo.valor__Disturbio",
    "DisturbioManual.anios_disturbio", "DisturbioManual.anios_desde_fin",
    "Sitio.uso_actual",
    "EcosistemaManual.estado_conservacion",
    "EcosistemaManual.proteccion_legal",
    "DisturbioManual.es_dominante",
    "UnidadMuestreo.tipo_muestreo", "UnidadMuestreoTipo.nombre",
    "Parcela.area", "Parcela.forma",
    "MonitoreoParcela.activo__biomasa_aerea", "MonitoreoParcela.protocolo__biomasa_aerea",
    "MonitoreoParcela.activo__biomasa_subterranea", "MonitoreoParcela.protocolo__biomasa_subterranea",
    "MonitoreoParcela.activo__flora", "MonitoreoParcela.protocolo__flora",
    "MonitoreoParcela.activo__rasgos_funcionales", "MonitoreoParcela.protocolo__rasgos_funcionales",
    "ValorClasificacionTipo.valor__veg_pri", "CoberturaManual.porcentaje__pri",
    "ValorClasificacionTipo.valor__veg_sec", "CoberturaManual.porcentaje__sec",
    "ValorClasificacionTipo.valor__veg_ter", "CoberturaManual.porcentaje__ter",
    "ExposicionExterna.distancia_m__drenaje", "ExposicionExterna.distancia_m__fuego",
    "ExposicionExterna.distancia_m__pastoreo", "ExposicionExterna.distancia_m__cultivo",
]
_ORDEN_COLUMNAS_DATO_MOM_PLANTILLA = [
    "UnidadMuestreo.codigo_metadato",
    "MuestraMOM.carbono_mom_valor_reportado",
    "MuestraMOM.carbono_mom_tc_ha",
    "MuestraMOM.error_mom",
    "MuestraMOM.carbono_amp_tm_tc_ha",
    "MuestraMOM.error_amp_tm",
    "MuestraMOM.carbono_dfm_tc_ha",
    "MuestraMOM.error_dfm",
    "MuestraMOM.carbono_dgm_tc_ha",
    "MuestraMOM.error_dgm",
    "MuestraMOM.carbono_hojarasca_g_m2",
    "MuestraMOM.carbono_hojarasca_tc_ha",
    "MuestraMOM.error_hojarasca",
    "MuestraMOM.metodologia_muestreo_mom",
    "MuestraMOM.metodologia_muestreo_dfm_dgm",
    "MuestraMOM.metodologia_tamano",
    "MuestraMOM.metodologia_amp_to",
    "MuestraMOM.metodologia_hojarasca",
]


_VISTAS_DESNORMALIZADAS = {
    "submuestra_gei": {
        "modelo_base": "SubmuestraGEI",
        "orden": ["fecha", "muestra_id", "n_toma"],
        "cadena": [
            ("UnidadExperimental", ["muestra", "unidad_muestreo", "unidad_experimental"]),
            ("Proyecto", ["muestra", "unidad_muestreo", "unidad_experimental", "proyecto"]),
            ("Equipo", ["muestra", "analizador"]),
            ("UnidadMuestreo", ["muestra", "unidad_muestreo"]),
            ("UnidadMuestreoTipo", ["muestra", "unidad_muestreo", "tipo"]),
            ("Microtopografia", ["muestra", "unidad_muestreo", "microtopografia"]),
            ("SubmuestraGEI", []),
            ("MuestraGEI", ["muestra"]),
            ("UnidadMedida", ["muestra", "unidad_medida"]),
            ("Parcela", ["muestra", "unidad_muestreo", "parcela"]),
            ("Sitio", ["muestra", "unidad_muestreo", "sitio"]),
            ("SistemaReferencia", ["muestra", "unidad_muestreo", "sitio", "sistema_referencia"]),
            ("Vereda", ["muestra", "unidad_muestreo", "sitio", "vereda"]),
            ("Municipio", ["muestra", "unidad_muestreo", "sitio", "vereda", "municipio"]),
            ("Departamento", ["muestra", "unidad_muestreo", "sitio", "vereda", "municipio", "departamento"]),
            ("Region", ["muestra", "unidad_muestreo", "sitio", "vereda", "municipio", "departamento", "region"]),
        ],
        # `código`, `descripción` y `magnitud` de UnidadMedida se colapsan en
        # `simbolo` ("unidad del flujo"); `Equipo.serial`/`descripción`
        # quedan fuera porque en los datos reales de IDEAM siempre están
        # vacíos (ver revisar-datos-ideam.md). Sitio/UnidadMuestreo/
        # UnidadExperimental/Parcela sí muestran su detalle acá (desde
        # 2026-11-06): la hoja aparte "Unidad Muestreo-Experimental" que
        # tenía este detalle se eliminó el 2026-11-02 sin trasladarlo a
        # Metadato, dejando esos atributos (altitud, pendiente, topografía,
        # tipo de unidad de muestreo, forma, tratamiento, etc.) fuera de la
        # plantilla descargable — ver Historial en
        # context/tasks/backlog/subida-descarga-formato-metadato-dato-por-metodologia.md.
        # Todos los alias de esta vista usan snake_case (solo "_", sin
        # espacios/acentos/mayúsculas salvo siglas como IPCC/CLC/IGBP) —
        # decisión de equipo, 2026-11-06: la plantilla de Flujos CO2 se lee
        # en minúscula_con_guion_bajo de punta a punta, tanto si el nombre
        # sale del `verbose_name` real del campo en Django como si es alias.
        "campos": {
            # compartimento: 0 unidades de muestreo reales lo usan hoy (campo
            # opcional para cuando una misma parcela se subdivide por
            # reservorio de carbono) — se excluye de la hoja Metadato por
            # decisión de equipo (2026-11-09), el campo del modelo no se toca.
            # fecha_instalacion: se excluye de la hoja Metadato por pedido del
            # equipo (Andrea Chaparro, 2026-11-13) — el campo del modelo no se
            # toca, ver context/tasks/inprogress/ajustes-plantilla-flujos-co2-feedback-andrea.md.
            "UnidadMuestreo": {"excluir": ["compartimento", "fecha_instalacion"], "alias": {
                "nombre": "nombre_unidad_muestreo",
                "codigo_metadato": "codigo_metadato",
                "tipo_muestreo": "tipo_muestreo",
                "diametro_anillo_cm": "diametro_anillo",
                "area_cm2": "tamano_unidad_muestreo_cm2",
                "tiene_pozo_nivel_freatico": "pozo_nivel_freatico",
            }},
            "UnidadExperimental": {"alias": {
                "nombre": "nombre_unidad_experimental",
                "tratamiento": "tratamiento",
                "descripcion": "descripcion_unidad_experimental",
            }},
            "UnidadMuestreoTipo": {"incluir": ["nombre"], "alias": {"nombre": "tipo_unidad_muestreo"}},
            "Microtopografia": {"incluir": ["nombre"], "alias": {"nombre": "microtopografia"}},
            # Proyecto solo se usa para el join hacia UnidadExperimental.proyecto
            # (regla de obligatoriedad) — se excluyó nombre_proyecto de la hoja
            # Metadato por decisión de equipo (2026-11-09).
            "Proyecto": {"incluir": []},
            "UnidadMedida": {"incluir": ["simbolo"], "alias": {"simbolo": "unidad_flujo"}},
            "Equipo": {"incluir": ["modelo"]},
            # tubo: se excluye de la hoja Dato por pedido del equipo (Andrea
            # Chaparro, 2026-11-13) — el campo del modelo no se toca, ver
            # context/tasks/inprogress/ajustes-plantilla-flujos-co2-feedback-andrea.md.
            "MuestraGEI": {"excluir": ["tubo"], "alias": {"chamber_vol": "volumen_camara"}},
            # n_toma: nunca llega poblado desde IDEAM (100% NULL, confirmado
            # en CO2 y CH4) — se queda en el modelo (lo usa el orden interno
            # y la regla de autollenado de horas) pero no aporta nada visible
            # en esta hoja, así que no se muestra.
            "SubmuestraGEI": {"excluir": ["n_toma"], "alias": {
                "fecha": "fecha_toma",
                "hora": "hora_toma",
                "condicion_luz": "condicion_luz",
                "valor": "valor_flujo",
            }},
            "Parcela": {"incluir": ["forma"], "alias": {"forma": "forma_unidad_muestreo"}},
            # Sitio.nombre excluido de la hoja Metadato por decisión de equipo
            # (2026-11-09) — la identificación de la fila queda en
            # codigo_metadato/nombre_unidad_muestreo, no en el nombre del sitio.
            "Sitio": {"excluir": ["nombre"], "alias": {
                "tipo_localizacion": "tipo_localizacion",
                "altitud": "altitud_msnm",
                "topografia": "topografia",
                "uso_actual": "uso_actual",
                "propiedad_tierra": "propiedad_tierra",
            }},
            "SistemaReferencia": {"incluir": ["nombre"], "alias": {"nombre": "sistema_referencia"}},
            # Vereda/Municipio/Departamento/Region: columnas eliminadas de la hoja
            # Metadato por decisión de equipo (2026-11-09) — quedan en la cadena
            # solo por si algo más necesita resolver esa relación (join), sin
            # mostrarse como columna.
            "Vereda": {"incluir": []},
            "Municipio": {"incluir": []},
            "Departamento": {"incluir": []},
            "Region": {"incluir": []},
        },
        # Orden de la hoja Metadato (ver plantilla-metadato-dato-co2-camaras.md):
        # identificación del sitio/proyecto primero, geografía, localización,
        # topografía y atributos de la unidad de muestreo/experimental — el
        # resto de columnas de esta hoja (analizador, fecha, hora, condición
        # de luz, valor del flujo, ...) queda después, en su orden natural.
        "orden_columnas": [
            "UnidadExperimental.nombre", "UnidadMuestreo.nombre", "UnidadMuestreo.codigo_metadato",
            "Proyecto.nombre",
            "Region.nombre", "Departamento.nombre", "Municipio.nombre", "Vereda.nombre",
            "Sitio.nombre", "Sitio.tipo_localizacion",
            "Sitio.latitud", "Sitio.longitud", "SistemaReferencia.nombre",
            "Sitio.altitud", "Sitio.pendiente", "Sitio.topografia", "Sitio.uso_actual",
            "UnidadMuestreo.tipo_muestreo", "UnidadMuestreoTipo.nombre", "UnidadMuestreo.area_cm2",
            "Parcela.forma", "Microtopografia.nombre", "UnidadMuestreo.diametro_anillo_cm",
            "UnidadExperimental.tratamiento", "UnidadMuestreo.tiene_pozo_nivel_freatico",
        ],
    },
    "unidad_muestreo": {
        "modelo_base": "UnidadMuestreo",
        "orden": ["unidad_experimental__nombre", "nombre"],
        "cadena": [
            ("UnidadMuestreo", []),
            ("UnidadExperimental", ["unidad_experimental"]),
            ("UnidadMuestreoTipo", ["unidad_experimental", "tipo"]),
            ("Parcela", ["parcela"]),
            ("Sitio", ["sitio"]),
        ],
        # Cadena de 5 modelos, cada uno con su propio "nombre"/"descripción":
        # sin alias, el Excel exportado mostraba 4 columnas "nombre" y 2
        # "descripción" indistinguibles entre sí.
        "campos": {
            "UnidadMuestreo": {"alias": {"nombre": "nombre unidad de muestreo"}},
            "UnidadExperimental": {"alias": {
                "nombre": "nombre unidad experimental",
                "descripcion": "descripción unidad experimental",
            }},
            "UnidadMuestreoTipo": {"alias": {"nombre": "tipo de unidad de muestreo"}},
            "Parcela": {"alias": {"descripcion": "descripción parcela"}},
            "Sitio": {"alias": {"nombre": "nombre sitio"}},
        },
        # Orden pedido para esta pestaña/hoja (distinto del orden natural de
        # la cadena, que agrupa todo por modelo): primero identificar la
        # unidad experimental y la unidad de muestreo, luego cuándo se
        # instaló y de qué tipo es; el resto de columnas queda después, en
        # su orden natural.
        "orden_columnas": [
            "UnidadExperimental.nombre",
            "UnidadMuestreo.nombre",
            "UnidadMuestreo.fecha_instalacion",
            "UnidadMuestreoTipo.nombre",
        ],
    },
    "clima": {
        "modelo_base": "MuestraAmbiental",
        "orden": ["fecha", "hora"],
        "cadena": [
            ("MuestraAmbiental", []),
            ("UnidadMuestreo", ["unidad_muestreo"]),
            ("UnidadExperimental", ["unidad_muestreo", "unidad_experimental"]),
            ("Sitio", ["unidad_muestreo", "sitio"]),
        ],
    },
    "mom": {
        "modelo_base": "MuestraMOM",
        "orden": ["unidad_muestreo__unidad_experimental__nombre", "fecha"],
        "cadena": [
            ("MuestraMOM", []),
            ("UnidadMuestreo", ["unidad_muestreo"]),
            ("UnidadExperimental", ["unidad_muestreo", "unidad_experimental"]),
            ("Parcela", ["unidad_muestreo", "parcela"]),
            ("Sitio", ["unidad_muestreo", "sitio"]),
        ],
        "campos": _CAMPOS_METODOLOGIA,
        "orden_columnas": _ORDEN_COLUMNAS_METODOLOGIA,
    },
    "cos": {
        "modelo_base": "SubmuestraSuelo",
        "orden": ["unidad_muestreo__unidad_experimental__nombre", "fecha", "profundidad_desde_cm"],
        "cadena": [
            ("SubmuestraSuelo", []),
            ("UnidadMuestreo", ["unidad_muestreo"]),
            ("UnidadExperimental", ["unidad_muestreo", "unidad_experimental"]),
            ("Parcela", ["unidad_muestreo", "parcela"]),
            ("Sitio", ["unidad_muestreo", "sitio"]),
        ],
        "campos": _CAMPOS_METODOLOGIA,
        "orden_columnas": _ORDEN_COLUMNAS_METODOLOGIA,
    },
    # Base "MuestraBiomasa", no "IndividuoArboreo": en los datos reales de
    # IDEAM, IndividuoArboreo siempre queda vacío (la fuente no trae
    # individuos arbóreos, solo el agregado de producción/carbono por
    # parcela) — con IndividuoArboreo como base, la vista quedaba
    # permanentemente "sin registros" pese a haber 646 MuestraBiomasa reales
    # importadas. IndividuoArboreo es 1:N con MuestraBiomasa (reversa), no
    # se puede aplanar como columnas de la misma fila con este mecanismo de
    # `ruta` (solo sigue FKs hacia adelante); si algún día llega ese detalle,
    # necesita su propia vista con IndividuoArboreo como base, análoga a
    # submuestra_gei.
    "biomasa": {
        "modelo_base": "MuestraBiomasa",
        "orden": ["unidad_muestreo__unidad_experimental__nombre", "fecha"],
        "cadena": [
            ("MuestraBiomasa", []),
            ("UnidadMuestreo", ["unidad_muestreo"]),
            ("UnidadExperimental", ["unidad_muestreo", "unidad_experimental"]),
            ("Parcela", ["unidad_muestreo", "parcela"]),
            ("Sitio", ["unidad_muestreo", "sitio"]),
        ],
        "campos": _CAMPOS_METODOLOGIA,
        "orden_columnas": _ORDEN_COLUMNAS_METODOLOGIA,
    },
    # Plantilla separada Metadato/Dato para Biomasa (ver
    # context/docs/arquitectura/plantilla-metadato-dato-biomasa.md), mismo
    # ejercicio ya hecho para Flujos CO2/CH4
    # (plantilla-metadato-dato-co2-camaras.md). A diferencia de "biomasa"
    # (arriba, vista genérica compartida con MOM/COS, solo 4 columnas de
    # contexto), estas dos vistas traen el detalle completo relevado del
    # Excel real de IDEAM (`context/data/Biomasa.xlsx`).
    #
    # Decisiones tomadas sin volver a preguntar al equipo (documentadas en la
    # tarea [[plantilla-metadato-dato-biomasa]] de `context`, pendientes de
    # validar después):
    # - Se excluyen `nombre_proyecto` (Proyecto solo queda para el join),
    #   `fecha_instalacion` y "Periodicidad de muestreo" — mismo criterio ya
    #   aplicado a Flujos.
    # - `DOM_DIST_MGMT` y los 4 pares `monitoreo_*`/`protocolo_*` (biomasa
    #   subterránea, flora, rasgos funcionales) no se incluyen: no está claro
    #   qué representa el primero y los segundos no tienen campo en el
    #   modelo — agregarlos requeriría una metodología/migración nueva, fuera
    #   de alcance de esta plantilla.
    # - La hoja Dato queda a nivel de parcela (`MuestraBiomasa`), sin el
    #   detalle por individuo arbóreo (`IndividuoArboreo`): es FK inversa,
    #   mismo problema de aplanado ya documentado para Cobertura/Disturbio en
    #   Flujos, y en los datos reales de IDEAM siempre viene vacío (ver
    #   comentario en la vista "biomasa" arriba).
    "biomasa_metadato": {
        "modelo_base": "UnidadMuestreo",
        "orden": ["unidad_experimental__nombre", "nombre"],
        "cadena": [
            ("UnidadMuestreo", []),
            ("UnidadExperimental", ["unidad_experimental"]),
            ("Proyecto", ["unidad_experimental", "proyecto"]),
            ("UnidadMuestreoTipo", ["tipo"]),
            ("Parcela", ["parcela"]),
            ("Sitio", ["sitio"]),
            ("SistemaReferencia", ["sitio", "sistema_referencia"]),
            ("Vereda", ["sitio", "vereda"]),
            ("Municipio", ["sitio", "vereda", "municipio"]),
            ("Departamento", ["sitio", "vereda", "municipio", "departamento"]),
            ("Region", ["sitio", "vereda", "municipio", "departamento", "region"]),
        ],
        "campos": {
            "UnidadMuestreo": {"incluir": ["nombre", "codigo_metadato", "tipo_muestreo"], "alias": {
                "nombre": "nombre_unidad_muestreo",
                "codigo_metadato": "codigo_metadato",
                "tipo_muestreo": "tipo_muestreo",
            }},
            "UnidadExperimental": {"incluir": ["nombre"], "alias": {"nombre": "nombre_unidad_experimental"}},
            "Proyecto": {"incluir": []},
            "UnidadMuestreoTipo": {"incluir": ["nombre"], "alias": {"nombre": "tipo_unidad_muestreo"}},
            "Parcela": {"incluir": ["forma", "medida_largo", "medida_ancho", "distancia", "diametro", "area"], "alias": {
                "forma": "forma_unidad_muestreo",
                "medida_largo": "medida_largo_m",
                "medida_ancho": "medida_ancho_m",
                "distancia": "distancia_lado_m",
                "diametro": "diametro_m",
                "area": "tamano_unidad_muestreo_m2",
            }},
            # snake_case de punta a punta (sin espacios/acentos salvo siglas),
            # mismo criterio ya aplicado a Flujos CO2 el 2026-11-06.
            "Sitio": {"excluir": ["nombre"], "alias": {
                "tipo_localizacion": "tipo_localizacion",
                "altitud": "altitud_msnm",
                "topografia": "topografia",
                "uso_actual": "uso_actual",
                "propiedad_tierra": "propiedad_tierra",
            }},
            "SistemaReferencia": {"incluir": ["nombre"], "alias": {"nombre": "sistema_referencia"}},
            # Alias explícito en las 4: sin él, las 4 salen con verbose_name
            # "nombre" (el de cada modelo), indistinguibles en el Excel —
            # mismo problema ya documentado para la vista "unidad_muestreo".
            "Vereda": {"incluir": ["nombre"], "alias": {"nombre": "vereda"}},
            "Municipio": {"incluir": ["nombre"], "alias": {"nombre": "municipio"}},
            "Departamento": {"incluir": ["nombre"], "alias": {"nombre": "departamento"}},
            "Region": {"incluir": ["nombre"], "alias": {"nombre": "region_natural"}},
        },
        "orden_columnas": _ORDEN_COLUMNAS_METADATO_BIOMASA_PLANTILLA,
    },
    "biomasa_dato": {
        "modelo_base": "MuestraBiomasa",
        "orden": ["unidad_muestreo__unidad_experimental__nombre", "fecha"],
        "cadena": [
            ("MuestraBiomasa", []),
            ("UnidadMuestreo", ["unidad_muestreo"]),
        ],
        "campos": {
            "MuestraBiomasa": {"alias": {
                "fecha": "fecha_toma",
                "prod_biomasa_g": "prod_biomasa_g",
                "contenido_carbono": "contenido_carbono",
                "prom_tonc_ha": "prom_tonc_ha",
                "sd_tonc_ha": "sd_tonc_ha",
                "min_tonc_ha": "min_tonc_ha",
                "max_tonc_ha": "max_tonc_ha",
            }},
            "UnidadMuestreo": {"incluir": ["codigo_metadato"], "alias": {"codigo_metadato": "codigo_metadato"}},
        },
        "orden_columnas": _ORDEN_COLUMNAS_DATO_BIOMASA_PLANTILLA,
    },
    # Plantilla separada Metadato/Dato para COS (ver
    # context/docs/arquitectura/plantilla-metadato-dato-cos.md), mismo
    # ejercicio que Flujos/Biomasa. A diferencia de "cos" (arriba, vista
    # genérica compartida con MOM/Biomasa), estas dos vistas traen el
    # detalle completo relevado del Excel real de IDEAM (`context/data/
    # Metadatos y BD COS.xlsx`).
    #
    # Base "CaracterizacionMuestreoSuelo" (no "UnidadMuestreo" como
    # biomasa_metadato): es 1:1 con la unidad de muestreo en los datos
    # reales (una caracterización por unidad), y así la hoja también trae
    # directo `profundidad_perfil`/`intervalos_perfil` sin pivoteo. Decisión
    # tomada con la usuaria (2026-11-19): se agregó la FK directa
    # `unidad_muestreo` a este modelo (antes `sitio`+`muestreo_id`, artefacto
    # histórico del import de `colfux-db` — ver nota en el doc de arriba) y
    # se depreció `tipo_de_suelo` (mismo dato que `Suelo IPCC`, se resuelve
    # con `ValorClasificacionTipo`/`CoberturaManual`, no columna propia).
    #
    # `monitoreo_*`/`protocolo_*` (MonitoreoSuelo) cuelgan de
    # CaracterizacionMuestreoSuelo por FK inversa (hasta 4 filas, una por
    # tipo_monitoreo) — mismo problema de aplanado que cobertura/disturbio/
    # ecosistema en Flujos/Biomasa: van como columnas fijas en
    # `_COLUMNAS_PIVOTE_METADATO_COS_MONITOREO` (headers para la plantilla
    # descargable), la lógica para que `exportar_carga`/`datos_carga`
    # también las completen con datos reales queda pendiente.
    "cos_metadato": {
        "modelo_base": "CaracterizacionMuestreoSuelo",
        "orden": ["unidad_muestreo__unidad_experimental__nombre", "unidad_muestreo__nombre"],
        "cadena": [
            ("CaracterizacionMuestreoSuelo", []),
            ("UnidadMuestreo", ["unidad_muestreo"]),
            ("UnidadMuestreoTipo", ["unidad_muestreo", "tipo"]),
            ("UnidadExperimental", ["unidad_muestreo", "unidad_experimental"]),
            ("Proyecto", ["unidad_muestreo", "unidad_experimental", "proyecto"]),
            ("Sitio", ["unidad_muestreo", "sitio"]),
            ("SistemaReferencia", ["unidad_muestreo", "sitio", "sistema_referencia"]),
            # Vereda/Municipio/Departamento/Region: fuera de la cadena a propósito
            # (decisión de la usuaria, 2026-11-24) — el motor de importación
            # genérico choca con `Vereda.codigo_dane` (único, sin valor en los
            # datos reales de COS) cuando el archivo toca más de un municipio.
            # `Sitio.vereda` es nullable, así que simplemente no se resuelve esa
            # relación por ahora. Ver tasks/inprogress/plantilla-metadato-dato-cos.md.
        ],
        "campos": {
            "CaracterizacionMuestreoSuelo": {"incluir": ["profundidad_perfil", "intervalos_perfil"], "alias": {
                "profundidad_perfil": "profundidad_perfil",
                "intervalos_perfil": "intervalos_perfil",
            }},
            # nombre: obligatorio en el modelo y validado como "campo
            # obligatorio sin mapear" si no aparece en esta hoja. El Excel
            # real no distingue un nombre de unidad de muestreo propio del
            # código de metadato (mismo caso que nombre_unidad_experimental,
            # más abajo) — decisión tomada con la usuaria, 2026-11-24: se
            # reusa codigo_metadato como nombre, vía la columna
            # "nombre_unidad_muestreo" (copia del mismo valor en el archivo
            # transformado, no una columna nueva en el Excel fuente de IDEAM).
            "UnidadMuestreo": {"incluir": ["codigo_metadato", "compartimento", "nombre"], "alias": {
                "codigo_metadato": "codigo_metadato",
                "compartimento": "compartimento",
                "nombre": "nombre_unidad_muestreo",
            }},
            # UnidadMuestreoTipo/UnidadExperimental: el Excel real de IDEAM no
            # distingue "unidad experimental" de "unidad de muestreo" (solo
            # trae sitio + No. unidad de muestreo) ni trae un tipo de unidad
            # -a diferencia de Biomasa-, pero ambos son obligatorios en
            # `UnidadMuestreo` (ver modelo) y bloquean toda la carga en la
            # capa bronce si no se mapean. Decisión tomada sin volver a
            # preguntar al equipo (2026-11-24, ver tarea
            # plantilla-metadato-dato-cos.md): se expone 1 unidad experimental
            # por `codigo_metadato` (más granular que por sitio, ya que
            # codigo_metadato ya identifica sitio+transecto en el Excel real)
            # y se deja `tipo_unidad_muestreo` como columna manual/constante
            # sin valor por defecto -el equipo de datos decide qué tipo del
            # catálogo (conglomerado/parcela/plot/transecto) le corresponde a
            # las unidades de muestreo de COS, no hay un valor obvio.
            "UnidadMuestreoTipo": {"incluir": ["nombre"], "alias": {"nombre": "tipo_unidad_muestreo"}},
            "UnidadExperimental": {"incluir": ["nombre"], "alias": {"nombre": "nombre_unidad_experimental"}},
            "Proyecto": {"incluir": []},
            "Sitio": {"incluir": [
                "nombre", "tipo_localizacion", "latitud", "longitud", "altitud", "pendiente", "topografia", "uso_actual",
            ], "alias": {
                "nombre": "sitio",
                "tipo_localizacion": "tipo_localizacion",
                "altitud": "altitud_msnm",
                "topografia": "topografia",
                "uso_actual": "uso_actual",
            }},
            "SistemaReferencia": {"incluir": ["nombre"], "alias": {"nombre": "sistema_referencia"}},
        },
        "orden_columnas": _ORDEN_COLUMNAS_METADATO_COS_PLANTILLA,
    },
    "cos_dato": {
        "modelo_base": "SubmuestraSuelo",
        "orden": ["unidad_muestreo__unidad_experimental__nombre", "profundidad_desde_cm"],
        "cadena": [
            ("SubmuestraSuelo", []),
            ("UnidadMuestreo", ["unidad_muestreo"]),
        ],
        "campos": {
            # fecha/hora excluidas: en el Excel real la única columna de fecha
            # ("Fecha instalación unidad de muestreo") estaba mal rotulada y
            # se quitó de la plantilla (decisión de la usuaria, 2026-11-19,
            # ver context/docs/arquitectura/plantilla-metadato-dato-cos.md) —
            # el campo del modelo no se toca, solo no se expone columna.
            "SubmuestraSuelo": {"excluir": ["fecha", "hora"], "alias": {
                "barreno_vol": "barreno_vol",
                "profundidad_desde_cm": "profundidad_desde_cm",
                "profundidad_hasta_cm": "profundidad_hasta_cm",
                "densidad_aparente_g_cm3": "densidad_aparente_g_cm3",
                "carbono_pct": "carbono_pct",
                "medida_error": "medida_error",
                "metodologia_tipo_muestreo": "metodologia_tipo_muestreo",
                "metodologia_distancia_m": "metodologia_distancia_m",
                "metodologia_azimut": "metodologia_azimut",
                "metodologia_analisis": "metodologia_analisis",
            }},
            # Solo codigo_metadato (sin "nombre"): mismo patrón que
            # biomasa_dato. Si esta hoja mapeara también `nombre`, el
            # get_or_create de la fila filtraría por (nombre, codigo_metadato)
            # y nunca matchearía la UnidadMuestreo que ya creó "COS Metadato"
            # (que no mapea `nombre`, queda '') — intentaría crear una
            # UnidadMuestreo nueva sin `tipo`/`unidad_experimental` y
            # reventaba con IntegrityError (tipo_id NOT NULL). Decisión
            # tomada con la usuaria, 2026-11-24: se pierde la columna "No.
            # unidad de muestreo" de esta hoja (el dato no se guarda), pero
            # codigo_metadato ya identifica la fila sin ambigüedad.
            "UnidadMuestreo": {"incluir": ["codigo_metadato"], "alias": {"codigo_metadato": "codigo_metadato"}},
        },
        "orden_columnas": _ORDEN_COLUMNAS_DATO_COS_PLANTILLA,
    },
    # Plantilla separada Metadato/Dato para MOM (ver
    # context/docs/arquitectura/plantilla-metadato-dato-mom.md), mismo
    # ejercicio que Flujos/Biomasa/COS. A diferencia de "mom" (arriba, vista
    # genérica compartida con Biomasa/COS, solo 4 columnas de contexto), estas
    # dos vistas traen el detalle completo relevado del Excel real de IDEAM
    # (`context/data/MOM.xlsx`).
    #
    # Decisiones tomadas sin volver a preguntar al equipo, mismo criterio ya
    # aplicado a Flujos/Biomasa: se excluyen `nombre_proyecto` (Proyecto solo
    # queda para el join) y "Periodicidad de muestreo" (sin campo en el
    # modelo, mismo gap pendiente que en Flujos). A diferencia de Biomasa,
    # acá sí se incluyen `DOM_DIST_MGMT` (confirmado con la usuaria el
    # 2026-11-19: mismo campo que `disturbio_dominante` de Flujos,
    # `DisturbioManual.es_dominante`) y los 4 pares `monitoreo_*`/
    # `protocolo_*` (`MonitoreoParcela`, FK inversa desde `UnidadMuestreo` —
    # mismo tratamiento de "columna fija de pivoteo" que
    # `MonitoreoSuelo` en COS, ver `_COLUMNAS_PIVOTE_METADATO_MOM_MONITOREO`
    # más abajo).
    "mom_metadato": {
        "modelo_base": "UnidadMuestreo",
        "orden": ["unidad_experimental__nombre", "nombre"],
        "cadena": [
            ("UnidadMuestreo", []),
            ("UnidadExperimental", ["unidad_experimental"]),
            ("Proyecto", ["unidad_experimental", "proyecto"]),
            ("UnidadMuestreoTipo", ["tipo"]),
            ("Parcela", ["parcela"]),
            ("Sitio", ["sitio"]),
            ("SistemaReferencia", ["sitio", "sistema_referencia"]),
            # Vereda/Municipio/Departamento/Region: fuera de la cadena a
            # propósito (mismo bloqueo y misma decisión que en
            # `cos_metadato`, 2026-11-24) — el motor de importación genérico
            # choca con `Vereda.codigo_dane` (único, sin valor en los datos
            # reales de IDEAM) cuando el archivo toca más de un municipio.
            # `Sitio.vereda` es nullable, así que simplemente no se resuelve
            # esa relación por ahora. Ver tasks/inprogress/plantilla-metadato-dato-mom.md.
        ],
        "campos": {
            "UnidadMuestreo": {"incluir": ["nombre", "codigo_metadato", "tipo_muestreo"], "alias": {
                "nombre": "nombre_unidad_muestreo",
                "codigo_metadato": "codigo_metadato",
                "tipo_muestreo": "tipo_muestreo",
            }},
            "UnidadExperimental": {"incluir": ["nombre"], "alias": {"nombre": "nombre_unidad_experimental"}},
            "Proyecto": {"incluir": []},
            "UnidadMuestreoTipo": {"incluir": ["nombre"], "alias": {"nombre": "tipo_unidad_muestreo"}},
            # Solo forma/área: a diferencia de Biomasa, el Excel real de MOM
            # no trae medida_largo/medida_ancho/distancia/diametro.
            "Parcela": {"incluir": ["forma", "area"], "alias": {
                "forma": "forma_unidad_muestreo",
                # Ojo con la unidad: el Excel la rotula "área en cm2" pero
                # `Parcela.area` está en m² (ver nota en el diccionario de
                # datos) — alias refleja la unidad real del modelo, no la
                # del rótulo original de la fuente.
                "area": "tamano_unidad_muestreo_m2",
            }},
            "Sitio": {"excluir": ["nombre"], "alias": {
                "tipo_localizacion": "tipo_localizacion",
                "altitud": "altitud_msnm",
                "topografia": "topografia",
                "uso_actual": "uso_actual",
                "propiedad_tierra": "propiedad_tierra",
            }},
            "SistemaReferencia": {"incluir": ["nombre"], "alias": {"nombre": "sistema_referencia"}},
        },
        "orden_columnas": _ORDEN_COLUMNAS_METADATO_MOM_PLANTILLA,
    },
    # No se incluye "Sitio" en la cadena (a diferencia de la vista de lectura
    # genérica "mom"): el motor de importación hace get_or_create por cada
    # modelo de la cadena con los campos mapeados de esa fila, y Dato solo
    # trae `Sitio.nombre` sin coordenadas — al promover, intenta crear un
    # Sitio nuevo con latitud/longitud nulas y choca con el NOT NULL del
    # modelo (encontrado probando con datos reales de IDEAM, 2026-11-24).
    # `UnidadMuestreo.codigo_metadato` ya es la llave que cruza con Metadato
    # (que sí crea/completa el Sitio real), mismo patrón que `biomasa_dato`.
    "mom_dato": {
        "modelo_base": "MuestraMOM",
        "orden": ["unidad_muestreo__unidad_experimental__nombre", "fecha"],
        "cadena": [
            ("MuestraMOM", []),
            ("UnidadMuestreo", ["unidad_muestreo"]),
        ],
        "campos": {
            # fecha (de la medición) excluida: no tiene columna equivalente
            # en el Excel real de MOM (ver nota en el diccionario de datos) —
            # el campo del modelo no se toca, solo no se expone columna.
            "MuestraMOM": {"excluir": ["fecha"], "alias": {
                "carbono_mom_valor_reportado": "carbono_mom_valor_reportado",
                "carbono_mom_tc_ha": "carbono_mom_tc_ha",
                "error_mom": "error_mom",
                "carbono_amp_tm_tc_ha": "carbono_amp_tm_tc_ha",
                "error_amp_tm": "error_amp_tm",
                "carbono_dfm_tc_ha": "carbono_dfm_tc_ha",
                "error_dfm": "error_dfm",
                "carbono_dgm_tc_ha": "carbono_dgm_tc_ha",
                "error_dgm": "error_dgm",
                "carbono_hojarasca_g_m2": "carbono_hojarasca_g_m2",
                "carbono_hojarasca_tc_ha": "carbono_hojarasca_tc_ha",
                "error_hojarasca": "error_hojarasca",
                "metodologia_muestreo_mom": "metodologia_muestreo_mom",
                "metodologia_muestreo_dfm_dgm": "metodologia_muestreo_dfm_dgm",
                "metodologia_tamano": "metodologia_tamano",
                "metodologia_amp_to": "metodologia_amp_to",
                "metodologia_hojarasca": "metodologia_hojarasca",
            }},
            # Solo `codigo_metadato` (mismo patrón que `biomasa_dato`): es el
            # único campo que efectivamente identifica la `UnidadMuestreo` ya
            # creada por Metadato en el motor de importación genérico. Antes
            # también traía `nombre`/`fecha_instalacion` como columnas, pero
            # al promover bronce con datos reales de IDEAM (2026-11-24) esos
            # 2 campos de más entraban al filtro de `get_or_create()` (sin
            # satisfacer `_CAMPOS_IDENTIDAD["UnidadMuestreo"]`, que necesita
            # `nombre`+`tipo`+`unidad_experimental`, ausentes en esta vista) y
            # no matcheaban la fila de Metadato (que no trae
            # `fecha_instalacion`) — se creaba una `UnidadMuestreo` duplicada
            # sin `tipo` (FK obligatoria) y la carga fallaba con
            # `null value in column "tipo_id"`.
            "UnidadMuestreo": {"incluir": ["codigo_metadato"], "alias": {
                "codigo_metadato": "codigo_metadato",
            }},
        },
        "orden_columnas": _ORDEN_COLUMNAS_DATO_MOM_PLANTILLA,
    },
    # Base "SubMuestraTorre" (una fila por torre+variable+día), mismo rol que
    # "submuestra_gei" pero para torres EC — no pasa por UnidadExperimental
    # (las torres no tienen ese concepto), así que no aparece en la vista por
    # proyecto (`_preparar_vista_proyecto` corta temprano si no hay
    # UnidadExperimental en la cadena), solo en la vista por carga.
    "torre": {
        "modelo_base": "SubMuestraTorre",
        "orden": ["muestra__torre_id", "muestra__tipo_variable", "fecha"],
        "cadena": [
            ("SubMuestraTorre", []),
            ("MuestraTorre", ["muestra"]),
            ("TorreEc", ["muestra", "torre"]),
            ("UnidadMedida", ["muestra", "unidad_medida"]),
            ("Sitio", ["muestra", "torre", "sitio"]),
        ],
        "campos": {
            "TorreEc": {"incluir": []},
            "UnidadMedida": {"incluir": ["simbolo"]},
            "Sitio": {"incluir": ["latitud", "longitud"]},
        },
    },
}


def _select_related_de_cadena(cadena):
    return ["__".join(ruta) for _modelo, ruta in cadena if ruta]


def _campos_planos(modelo_cls, opciones=None):
    """Campos propios de un modelo (sin FKs/relaciones, geometría, ni id/timestamps),
    listos para aplanar como columnas de la tabla desnormalizada.

    No filtramos por `editable`: excluye campos calculados legítimos que sí
    queremos mostrar (p. ej. `Parcela.area`). En cambio excluimos geometría
    explícitamente (p. ej. `Sitio.geom`) — nunca se vuelca cruda a la tabla.

    `opciones` (de `vista["campos"][modelo_nombre]`) deja que una vista
    recorte qué campos de un modelo se ven como columna sin sacarlo de la
    cadena (sigue disponible para joins/filtros): `{"incluir": [...]}` es
    allowlist explícita (`[]` = ninguno, útil para modelos que solo están en
    la cadena por el join, p. ej. Sitio en `submuestra_gei`); `{"excluir": [...]}`
    es denylist sobre el set por defecto."""
    campos = [
        f for f in modelo_cls._meta.get_fields()
        if hasattr(f, "column") and not f.is_relation
        and f.get_internal_type() not in ("PointField", "MultiPolygonField", "PolygonField", "GeometryField")
        and f.name not in ("id", "created_at", "updated_at")
    ]
    if opciones and "incluir" in opciones:
        campos = [f for f in campos if f.name in opciones["incluir"]]
    elif opciones and "excluir" in opciones:
        campos = [f for f in campos if f.name not in opciones["excluir"]]
    return campos


def _resolver_ruta(obj, ruta):
    for attr in ruta:
        if obj is None:
            return None
        obj = getattr(obj, attr, None)
    return obj


def _valor_campo_plano(obj, field):
    if obj is None:
        return None
    valor = getattr(obj, field.name, None)
    if valor is None:
        return None
    if getattr(field, "choices", None):
        display = getattr(obj, f"get_{field.name}_display", None)
        if callable(display):
            return display()
    return valor


def _preparar_vista_carga(carga, nombre_vista, filtros_raw):
    """Resuelve vista + queryset filtrado/ordenado para una carga, compartido
    entre `datos_carga` (paginado, JSON) y `exportar_carga` (completo, CSV)."""
    vista = _VISTAS_DESNORMALIZADAS.get(nombre_vista)
    if vista is None:
        return None, None, None, f"Vista desconocida: {nombre_vista}"

    pks = (carga.pks_importados or {}).get(vista["modelo_base"], [])
    return _preparar_vista_pks(pks, nombre_vista, filtros_raw)


def _preparar_vista_proyecto(proyecto_id, nombre_vista, filtros_raw, sitio_id=None, geo_filtros=None):
    """Resuelve vista + queryset para TODOS los datos reales del proyecto,
    filtrando directo por la cadena de FKs hasta UnidadExperimental.proyecto
    -mismo criterio que ya usan el mapa (/api/geo/*) y los reportes
    (/api/reportes/*)-, no solo los que pasaron por el wizard de importación
    de ETL (`CargaArchivo.pks_importados`).

    Antes esta vista solo mostraba filas con esa trazabilidad de importación,
    lo que la desincronizaba del mapa: un sitio podía verse con muestras en
    el mapa/gráficas y aparecer "sin datos" acá si esas filas se cargaron por
    otro medio (ej. una migración/fixture inicial, como pasó con varios
    sitios de IDEAM que tenían SubmuestraGEI real sin ninguna CargaArchivo en
    estado "importado" detrás). `_preparar_vista_carga` (ver arriba) sigue
    necesitando `pks_importados` -es la única forma de saber qué filas
    vinieron de UN archivo específico-, pero acá basta con "pertenece a este
    proyecto" para mostrar todo lo real que haya."""
    vista = _VISTAS_DESNORMALIZADAS.get(nombre_vista)
    if vista is None:
        return None, None, None, f"Vista desconocida: {nombre_vista}"

    columnas, ruta_orm_por_clave, ruta_sitio, ruta_ue = _metadatos_vista(vista)
    if ruta_ue is None:
        return vista, None, None, None

    ModeloBase = apps.get_model("app", vista["modelo_base"])
    qs = (
        ModeloBase.objects
        .filter(**{"__".join(ruta_ue + ["proyecto_id"]): proyecto_id})
        .select_related(*_select_related_de_cadena(vista["cadena"]))
    )
    qs = _aplicar_filtros_vista(qs, vista, ruta_orm_por_clave, ruta_sitio, filtros_raw, sitio_id, geo_filtros)
    return vista, columnas, qs, None


def _reordenar_columnas(columnas, orden_prioridad):
    """Antepone las columnas listadas en `orden_prioridad` (una lista de
    claves "Modelo.campo", en el orden deseado) y deja el resto de columnas
    después, en su orden original."""
    por_clave = {c["clave"]: c for c in columnas}
    primero = [por_clave[clave] for clave in orden_prioridad if clave in por_clave]
    resto = [c for c in columnas if c["clave"] not in orden_prioridad]
    return primero + resto


def _columnas_de_vista(vista):
    """Columnas de una vista (clave, modelo, campo, verbose_name/alias), en
    el mismo orden en el que se ven en la página/Excel — incluye el alias y
    el `orden_columnas` de la vista. No depende de datos: solo mira la
    definición de la vista, así que también la usa el diccionario de datos
    para saber en qué orden documentar cada atributo."""
    cadena = vista["cadena"]
    campos_por_modelo = vista.get("campos", {})
    columnas = [
        {"clave": f"{modelo_nombre}.{f.name}", "modelo": modelo_nombre, "campo": f.name,
         "verbose_name": campos_por_modelo.get(modelo_nombre, {}).get("alias", {}).get(f.name, str(f.verbose_name))}
        for modelo_nombre, _ruta in cadena
        for f in _campos_planos(apps.get_model("app", modelo_nombre), campos_por_modelo.get(modelo_nombre))
    ]
    orden_columnas = vista.get("orden_columnas")
    if orden_columnas:
        columnas = _reordenar_columnas(columnas, orden_columnas)
    return columnas


def _metadatos_vista(vista):
    """columnas / mapa clave→ruta ORM / ruta a Sitio / ruta a UnidadExperimental
    de una vista -comunes a cualquier forma de armar su queryset, sea por pks
    de una carga (`_preparar_vista_pks`) o por proyecto entero
    (`_preparar_vista_proyecto`)-."""
    cadena = vista["cadena"]
    campos_por_modelo = vista.get("campos", {})
    columnas = _columnas_de_vista(vista)
    # Mapa clave ("Modelo.campo") -> ruta ORM, para poder traducir los filtros
    # del usuario a filter(**{"ruta__campo__icontains": ...}).
    ruta_orm_por_clave = {}
    ruta_sitio = None
    ruta_ue = None
    for modelo_nombre, ruta in cadena:
        for f in _campos_planos(apps.get_model("app", modelo_nombre), campos_por_modelo.get(modelo_nombre)):
            ruta_orm_por_clave[f"{modelo_nombre}.{f.name}"] = ruta + [f.name]
        if modelo_nombre == "Sitio":
            ruta_sitio = ruta
        if modelo_nombre == "UnidadExperimental":
            ruta_ue = ruta
    return columnas, ruta_orm_por_clave, ruta_sitio, ruta_ue


def _aplicar_filtros_vista(qs, vista, ruta_orm_por_clave, ruta_sitio, filtros_raw, sitio_id, geo_filtros):
    """Filtro exacto por sitio, geográficos/fecha y de texto libre por
    columna -comunes a cualquier forma de armar el queryset de una vista-.

    "geo_filtros" (dict opcional con claves vereda/municipio/departamento/
    region/desde/hasta) replica para esta tabla genérica los mismos filtros
    del panel de filtros que ya soportan /api/geo/resumen/ y /api/geo/series/
    -así el panel de "Datos detallados" queda coherente con el mapa-. Los
    geográficos se aplican vía la ruta a Sitio ya calculada para el filtro de
    "sitio_id"; desde/hasta solo si el modelo base de la vista tiene un campo
    "fecha" propio (no todas lo tienen, ej. unidad_muestreo usa
    fecha_instalacion)."""
    ModeloBase = apps.get_model("app", vista["modelo_base"])

    # Filtro exacto por sitio (usado por el geoportal al elegir un marcador
    # en el mapa): a diferencia de los filtros de texto de abajo, este es un
    # match exacto de pk, no icontains.
    if sitio_id and ruta_sitio is not None:
        qs = qs.filter(**{f"{'__'.join(ruta_sitio + ['pk'])}": sitio_id})

    geo_filtros = geo_filtros or {}
    if ruta_sitio is not None:
        for campo, sufijo in (
            ("vereda", "vereda_id"),
            ("municipio", "vereda__municipio_id"),
            ("departamento", "vereda__municipio__departamento_id"),
            ("region", "vereda__municipio__departamento__region_id"),
        ):
            valor = geo_filtros.get(campo)
            if valor:
                qs = qs.filter(**{"__".join(ruta_sitio + [sufijo]): valor})

    desde, hasta = geo_filtros.get("desde"), geo_filtros.get("hasta")
    if desde or hasta:
        try:
            ModeloBase._meta.get_field("fecha")
        except FieldDoesNotExist:
            pass
        else:
            if desde:
                qs = qs.filter(fecha__gte=desde)
            if hasta:
                qs = qs.filter(fecha__lte=hasta)

    try:
        filtros = json.loads(filtros_raw or "{}")
    except json.JSONDecodeError:
        filtros = {}
    for clave, texto in filtros.items():
        ruta_orm = ruta_orm_por_clave.get(clave)
        if not ruta_orm or not str(texto).strip():
            continue
        qs = qs.filter(**{f"{'__'.join(ruta_orm)}__icontains": texto})

    return qs.order_by(*vista["orden"])


def _preparar_vista_pks(pks, nombre_vista, filtros_raw, sitio_id=None, geo_filtros=None):
    """Resuelve vista + queryset filtrado/ordenado a partir de una lista de
    pks del modelo base ya calculada (por una carga específica -ver
    `_preparar_vista_carga`, la única consumidora hoy-)."""
    vista = _VISTAS_DESNORMALIZADAS.get(nombre_vista)
    if vista is None:
        return None, None, None, f"Vista desconocida: {nombre_vista}"

    if not pks:
        return vista, None, None, None

    columnas, ruta_orm_por_clave, ruta_sitio, _ruta_ue = _metadatos_vista(vista)
    ModeloBase = apps.get_model("app", vista["modelo_base"])
    qs = ModeloBase.objects.filter(pk__in=pks).select_related(*_select_related_de_cadena(vista["cadena"]))
    qs = _aplicar_filtros_vista(qs, vista, ruta_orm_por_clave, ruta_sitio, filtros_raw, sitio_id, geo_filtros)
    return vista, columnas, qs, None


def _fila_desde_objeto(obj, cadena, campos_por_modelo=None):
    campos_por_modelo = campos_por_modelo or {}
    fila = {}
    for modelo_nombre, ruta in cadena:
        related_obj = obj if not ruta else _resolver_ruta(obj, ruta)
        for f in _campos_planos(apps.get_model("app", modelo_nombre), campos_por_modelo.get(modelo_nombre)):
            fila[f"{modelo_nombre}.{f.name}"] = _valor_campo_plano(related_obj, f)
    return fila


def _respuesta_datos_vista(request, vista, columnas, qs, advertencia_sin_datos, facetas=None):
    if qs is None:
        return JsonResponse({
            "total": 0, "columnas": [], "filas": [], "vistas": list(_VISTAS_DESNORMALIZADAS.keys()),
            "advertencia": advertencia_sin_datos,
            **({"facetas": facetas} if facetas is not None else {}),
        }, json_dumps_params={"ensure_ascii": False})

    try:
        offset = max(int(request.GET.get("offset", 0)), 0)
    except ValueError:
        offset = 0
    try:
        limite = min(max(int(request.GET.get("limite", 500)), 1), 2000)
    except ValueError:
        limite = 500

    total = qs.count()
    cadena = vista["cadena"]
    campos_por_modelo = vista.get("campos", {})
    filas = [_fila_desde_objeto(obj, cadena, campos_por_modelo) for obj in qs[offset:offset + limite]]

    return JsonResponse({
        "total": total,
        "offset": offset,
        "limite": limite,
        "columnas": columnas,
        "filas": filas,
        "vistas": list(_VISTAS_DESNORMALIZADAS.keys()),
        **({"facetas": facetas} if facetas is not None else {}),
    }, json_dumps_params={"ensure_ascii": False})


# Vistas para las que "Datos cargados" muestra, además de las columnas, una
# fila de pestañas por valor de una columna clave (ej. variable de torre EC)
# -el front necesita saber qué valores existen DE VERDAD en la carga, no solo
# el catálogo completo de choices del modelo, porque no todas las cargas
# traen todas las variables-.
_FACETAS_VISTA = {
    "torre": "MuestraTorre.tipo_variable",
}


def _facetas_vista_carga(carga, vista, nombre_vista):
    """Valores distintos presentes en esta carga para la columna de faceta
    de la vista (ver `_FACETAS_VISTA`), ignorando cualquier filtro de texto
    ya aplicado sobre esa misma columna -así la fila de pestañas no se
    reduce a una sola opción apenas el usuario elige una-."""
    clave_faceta = _FACETAS_VISTA.get(nombre_vista)
    if clave_faceta is None:
        return None

    pks = (carga.pks_importados or {}).get(vista["modelo_base"], [])
    if not pks:
        return []

    _columnas, ruta_orm_por_clave, _ruta_sitio, _ruta_ue = _metadatos_vista(vista)
    ruta_orm = ruta_orm_por_clave.get(clave_faceta)
    if ruta_orm is None:
        return []

    # No se usa .distinct() en el queryset: el ordering por default del
    # modelo mete una columna extra al SELECT DISTINCT y lo vuelve inútil
    # (cada fila queda "distinta" por esa columna aunque el valor que nos
    # interesa se repita) -se deduplica en Python en su lugar-.
    ModeloBase = apps.get_model("app", vista["modelo_base"])
    valores = ModeloBase.objects.filter(pk__in=pks).values_list("__".join(ruta_orm), flat=True)
    return sorted({v for v in valores if v})


def datos_carga(request, fuente_id, carga_id):
    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    nombre_vista = request.GET.get("vista", "submuestra_gei")
    vista, columnas, qs, error = _preparar_vista_carga(carga, nombre_vista, request.GET.get("filtros"))
    if error:
        return JsonResponse({"error": error}, status=400)

    return _respuesta_datos_vista(
        request, vista, columnas, qs,
        f"Esta carga todavía no tiene {vista['modelo_base']} importado.",
        facetas=_facetas_vista_carga(carga, vista, nombre_vista),
    )


_GEO_FILTROS_GET = ("vereda", "municipio", "departamento", "region", "desde", "hasta")


def datos_proyecto(request, proyecto_id):
    if not Proyecto.objects.filter(pk=proyecto_id).exists():
        return JsonResponse({"error": "Proyecto no encontrado"}, status=404)

    nombre_vista = request.GET.get("vista", "submuestra_gei")
    sitio_id = request.GET.get("sitio") or None
    geo_filtros = {k: request.GET.get(k) for k in _GEO_FILTROS_GET if request.GET.get(k)}
    vista, columnas, qs, error = _preparar_vista_proyecto(
        proyecto_id, nombre_vista, request.GET.get("filtros"), sitio_id=sitio_id, geo_filtros=geo_filtros,
    )
    if error:
        return JsonResponse({"error": error}, status=400)

    return _respuesta_datos_vista(
        request, vista, columnas, qs,
        f"Este proyecto todavía no tiene {vista['modelo_base']} importado.",
    )


# Hojas del Excel exportado: misma partición y orden que las pestañas del
# front (Unidad Muestreo-Experimental / CO₂ / CH₄ / Clima / MOM / COS /
# Biomasa) en vez de una hoja combinada por vista — ver DatosTabs.tsx (TABS)
# en el frontend React. Unidad Muestreo-Experimental va primero: es la que
# define el contexto (dónde/qué unidad) del resto de hojas.
_HOJAS_EXPORT = [
    {"nombre_vista": "unidad_muestreo", "gas": None, "hoja": "Unidad Muestreo-Experimental"},
    {"nombre_vista": "submuestra_gei", "gas": "CO2", "hoja": "CO2 (detalle)"},
    {"nombre_vista": "submuestra_gei", "gas": "CH4", "hoja": "CH4 (detalle)"},
    {"nombre_vista": "clima", "gas": None, "hoja": "Clima"},
    {"nombre_vista": "mom", "gas": None, "hoja": "MOM"},
    {"nombre_vista": "cos", "gas": None, "hoja": "COS"},
    {"nombre_vista": "biomasa", "gas": None, "hoja": "Biomasa"},
    {"nombre_vista": "torre", "gas": None, "hoja": "Torre EC"},
]

_TIPOS_DATO_LEGIBLES = {
    "CharField": "Texto", "TextField": "Texto largo",
    "DecimalField": "Numérico (decimal)", "FloatField": "Numérico (decimal)",
    "IntegerField": "Numérico (entero)", "PositiveIntegerField": "Numérico (entero)",
    "PositiveSmallIntegerField": "Numérico (entero)", "SmallIntegerField": "Numérico (entero)",
    "BooleanField": "Sí/No", "DateField": "Fecha", "DateTimeField": "Fecha y hora",
    "TimeField": "Hora", "EmailField": "Texto (email)", "URLField": "Texto (URL)",
    "JSONField": "JSON",
}


def _tipo_dato_legible(field):
    return _TIPOS_DATO_LEGIBLES.get(field.get_internal_type(), field.get_internal_type())


# Suponemos la suite de clasificación de cobertura a partir del sufijo de
# `clave` (ver `_COLUMNAS_PIVOTE_METADATO_GEI`): la mayoría coincide con el
# `nombre` real del ClasificacionTipo, salvo estos tres casos.
_SUFIJO_TIPO_COBERTURA = {
    "nombre_comun": "Coloquial",
    "veg_pri": "Vegetacion_funcional",
    "veg_sec": "Vegetacion_funcional",
    "veg_ter": "Vegetacion_funcional",
}


# Sufijo de `clave` -> `CoberturaManual.orden_dominancia` (ver
# `_COLUMNAS_PIVOTE_METADATO_GEI`: cobertura_vegetal_primaria/secundaria/
# terciaria comparten tipo_cobertura "Vegetacion_funcional" y se distinguen
# por esto en vez de por `tipo_cobertura`, ver _procesar_fila_cobertura).
_SUFIJO_ORDEN_DOMINANCIA = {"pri": "Primaria", "sec": "Secundaria", "ter": "Terciaria"}


def _orden_dominancia_desde_clave(clave):
    if "__" not in clave:
        return ""
    sufijo = clave.split("__", 1)[1]
    return _SUFIJO_ORDEN_DOMINANCIA.get(sufijo, "")


def _tipo_cobertura_id_desde_clave(clave):
    """Resuelve el pk de `ClasificacionTipo` a partir del sufijo de `clave`
    (ej. "ValorClasificacionTipo.valor__IPCC" -> IPCC), mismo criterio que
    `_valores_permitidos_catalogo`. Usado para que la vista tipo Excel pueda
    auto-mapear columnas "ambiguas" (mismo modelo+campo, ej. todas las de
    cobertura apuntan a `ValorClasificacionTipo.valor`) sin pedirle al
    usuario que elija el sistema de clasificación a mano: el nombre de la
    columna en la plantilla YA lo identifica (ver `_SUFIJO_TIPO_COBERTURA`),
    así que no es una ambigüedad real para una carga por plantilla."""
    if "__" not in clave:
        return None
    sufijo = clave.split("__", 1)[1]
    nombre_tipo = _SUFIJO_TIPO_COBERTURA.get(sufijo, sufijo)
    return ClasificacionTipo.objects.filter(nombre=nombre_tipo).values_list("id", flat=True).first()


# Sufijo de `clave` -> `FuenteExterna.nombre` (ver `_COLUMNAS_PIVOTE_METADATO_GEI`:
# distancia_drenaje/fuego/pastoreo/cultivo comparten modelo+campo
# ExposicionExterna.distancia_m y se distinguen por esto, mismo criterio que
# `_tipo_cobertura_id_desde_clave`/`_orden_dominancia_desde_clave`).
_SUFIJO_FUENTE_EXTERNA = {"drenaje": "Drenaje", "fuego": "Fuego", "pastoreo": "Pastoreo", "cultivo": "Cultivo"}


def _fuente_externa_id_desde_clave(clave):
    if "__" not in clave:
        return None
    sufijo = clave.split("__", 1)[1]
    nombre_fuente = _SUFIJO_FUENTE_EXTERNA.get(sufijo)
    if nombre_fuente is None:
        return None
    return FuenteExterna.objects.filter(nombre=nombre_fuente).values_list("id", flat=True).first()


def _valores_permitidos_catalogo(clave, modelo_nombre, campo_nombre):
    """Para las columnas de cobertura/ecosistema/disturbio el campo real
    (`ValorClasificacionTipo.valor`, `ValorClasificacionEcosistema.valor`)
    es texto libre, así que no tiene `choices` de Django — pero como ya
    sabemos a qué catálogo corresponde cada columna (por su `clave`, ver
    `_COLUMNAS_PIVOTE_METADATO_GEI`), podemos listar los valores ya cargados
    en ese catálogo igual, para orientar a quien llena la plantilla. Devuelve
    (valores, sistema): `sistema` es el nombre del sistema de clasificación
    del que salen esos valores (ej. "IPCC", "IDEAM", "Disturbio"); se usa
    para completar la columna "Descripción" cuando el campo real no trae
    `help_text` propio."""
    if modelo_nombre == "ValorClasificacionEcosistema" and campo_nombre == "valor":
        return sorted(
            ValorClasificacionEcosistema.objects.filter(tipo__nombre="IDEAM").values_list("valor", flat=True)
        ), "IDEAM"
    # DisturbioManual.valor (tipo_disturbio) es, igual que CoberturaManual.valor,
    # un FK a ValorClasificacionTipo tratado como texto libre -ver
    # `es_cobertura_valor_texto` en `_validar_columna`-, así que sus valores
    # permitidos salen del mismo catálogo genérico, filtrado por el sufijo de
    # la `clave` ("Disturbio").
    if modelo_nombre in ("ValorClasificacionTipo", "DisturbioManual") and campo_nombre == "valor":
        sufijo = clave.split("__", 1)[1] if "__" in clave else None
        nombre_tipo = _SUFIJO_TIPO_COBERTURA.get(sufijo, sufijo)
        qs = ValorClasificacionTipo.objects.filter(tipo__nombre=nombre_tipo) if nombre_tipo else ValorClasificacionTipo.objects.all()
        return sorted(qs.values_list("valor", flat=True)), nombre_tipo
    return None, None


def _dataframe_diccionario_datos(hojas):
    """Una fila por cada columna real de cada hoja del Excel que se está
    generando en esta descarga — recibe `hojas` (la misma lista
    `[(nombre_hoja, df, columnas), ...]` que ya se armó en
    `exportar_carga`/`exportar_proyecto`, después de saltarse las hojas sin
    datos y de `_quitar_columnas_vacias`), no la metadata estática de todas
    las vistas posibles: si esta descarga no trae ninguna fila para "Clima"
    (por eso no se agrega esa hoja), o si una columna quedó vacía y se
    descartó, el diccionario tampoco los menciona.

    No se deduplica entre hojas: si un atributo aparece en varias (ej.
    "nombre unidad experimental" en Unidad Muestreo-Experimental, CO2 y
    CH4), sale una fila por cada una — así cada pestaña queda completa por
    sí sola en el diccionario, sin tener que ir a buscar el resto de sus
    atributos en el bloque de otra pestaña. Las filas quedan en el mismo
    orden en que aparecen las columnas en el Excel: hoja por hoja (en el
    orden en que se agregaron a `hojas`), y dentro de cada hoja en el orden
    real de sus columnas. "Campo" usa el texto literal del encabezado que
    sale en la hoja (el alias ya aplicado, ej. "nombre unidad
    experimental"), no el nombre base del campo en Django (que sería
    "nombre" para varios modelos distintos). Devuelve (dataframe,
    colores_por_fila): la primera columna del dataframe queda vacía a
    propósito, para pintarla después según la categoría del atributo (ver
    `_colorear_columna_categoria`)."""
    filas = []
    colores = []
    for nombre_hoja, _df, columnas in hojas:
        for columna in columnas:
            modelo_nombre, campo_nombre = columna["modelo"], columna["campo"]
            modelo_cls = apps.get_model("app", modelo_nombre)
            f = modelo_cls._meta.get_field(campo_nombre)
            valores_permitidos = ", ".join(str(label) for _valor, label in f.choices) if getattr(f, "choices", None) else ""
            sistema_clasificacion = None
            if not valores_permitidos:
                catalogo, sistema_clasificacion = _valores_permitidos_catalogo(columna["clave"], modelo_nombre, campo_nombre)
                if catalogo:
                    valores_permitidos = ", ".join(catalogo)
            descripcion = str(f.help_text) if f.help_text else (
                f"Sistema de clasificación: {sistema_clasificacion}." if sistema_clasificacion else ""
            )
            filas.append({
                "": "",
                "Pestaña": nombre_hoja,
                "Campo": columna["verbose_name"] or columna["campo"],
                "Tipo de dato": _tipo_dato_legible(f),
                "Descripción": descripcion,
                "Entidad.atributo (Modelo de Datos COLFLUX)": f"{modelo_nombre}.{campo_nombre}",
                "Valores permitidos (si aplica)": valores_permitidos,
            })
            colores.append(COLOR_POR_MODELO.get(modelo_nombre))

    df = pd.DataFrame(filas, columns=[
        "", "Pestaña", "Campo", "Tipo de dato", "Descripción",
        "Entidad.atributo (Modelo de Datos COLFLUX)", "Valores permitidos (si aplica)",
    ])
    return df, colores


def _colorear_columna_categoria(worksheet, colores):
    """Pinta la primera columna (vacía) de `worksheet`, fila por fila, según
    el color de categoría de esa fila — ver `_colorear_encabezados` para el
    equivalente por columna en las otras hojas."""
    from openpyxl.styles import PatternFill

    for idx, color in enumerate(colores, start=2):  # fila 1 es el encabezado
        if not color:
            continue
        celda = worksheet.cell(row=idx, column=1)
        celda.fill = PatternFill(start_color=color.lstrip("#"), end_color=color.lstrip("#"), fill_type="solid")


def _agregar_hoja_diccionario_datos(writer, hojas):
    df, colores = _dataframe_diccionario_datos(hojas)
    df.to_excel(writer, sheet_name="Diccionario de datos", index=False)
    _colorear_columna_categoria(writer.sheets["Diccionario de datos"], colores)


def _quitar_columnas_vacias(df, columnas):
    """Descarta las columnas que no tienen ningún valor en todo el archivo
    exportado (None/NaN o cadena vacía en todas las filas) — solo aplica a
    la descarga: la vista paginada de la página sí las deja, porque una
    columna puede estar vacía en la página actual y tener datos en otra."""
    vacia = df.isna() | (df.astype(str).apply(lambda s: s.str.strip()) == "")
    mantener = ~vacia.all(axis=0)
    df = df.loc[:, mantener]
    columnas = [c for c, keep in zip(columnas, mantener) if keep]
    return df, columnas


def _colorear_encabezados(worksheet, columnas):
    """Pinta la fila de encabezados de `worksheet` según la categoría
    (`COLOR_POR_MODELO`, derivada de GRUPOS_CATALOGO) del modelo de cada
    columna — mismo color que usa el diagrama ERD de /db para esa
    categoría."""
    from openpyxl.styles import Font, PatternFill

    for idx, columna in enumerate(columnas, start=1):
        color = COLOR_POR_MODELO.get(columna["modelo"])
        if not color:
            continue
        celda = worksheet.cell(row=1, column=idx)
        celda.fill = PatternFill(start_color=color.lstrip("#"), end_color=color.lstrip("#"), fill_type="solid")
        celda.font = Font(color="FFFFFF", bold=True)


@requiere_nivel("investigador")
def exportar_carga(request, fuente_id, carga_id):
    """Descarga en un único Excel todos los datos importados por esta carga:
    una pestaña por cada pestaña del front (_HOJAS_EXPORT)."""
    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    hojas = []
    for hoja_def in _HOJAS_EXPORT:
        filtros_raw = json.dumps({"MuestraGEI.gas": hoja_def["gas"]}) if hoja_def["gas"] else None
        vista, columnas, qs, error = _preparar_vista_carga(carga, hoja_def["nombre_vista"], filtros_raw)
        if error or qs is None:
            continue
        cadena = vista["cadena"]
        campos_por_modelo = vista.get("campos", {})
        claves = [c["clave"] for c in columnas]
        encabezados = [c["verbose_name"] or c["campo"] for c in columnas]
        filas = [_fila_desde_objeto(obj, cadena, campos_por_modelo) for obj in qs.iterator()]
        df = pd.DataFrame([[fila[clave] for clave in claves] for fila in filas], columns=encabezados)
        df, columnas = _quitar_columnas_vacias(df, columnas)
        hojas.append((hoja_def["hoja"][:31], df, columnas))

    # openpyxl exige al menos una hoja visible: si no hay datos, ni siquiera
    # se abre el ExcelWriter (si no, revienta con IndexError al cerrarlo sin
    # haber escrito nada).
    if not hojas:
        return JsonResponse({"error": "Esta carga todavía no tiene datos importados."}, status=404)

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        for nombre_hoja, df, columnas in hojas:
            df.to_excel(writer, sheet_name=nombre_hoja, index=False)
            _colorear_encabezados(writer.sheets[nombre_hoja], columnas)
        _agregar_hoja_diccionario_datos(writer, hojas)

    buffer.seek(0)
    response = HttpResponse(
        buffer.read(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="carga_{carga_id}.xlsx"'
    return response


@requiere_nivel("investigador")
def exportar_proyecto(request, proyecto_id):
    """Descarga en un único Excel todos los datos importados del proyecto
    (todas sus cargas ya importadas combinadas): una pestaña por cada
    pestaña del front (_HOJAS_EXPORT)."""
    if not Proyecto.objects.filter(pk=proyecto_id).exists():
        return JsonResponse({"error": "Proyecto no encontrado"}, status=404)

    hojas = []
    for hoja_def in _HOJAS_EXPORT:
        filtros_raw = json.dumps({"MuestraGEI.gas": hoja_def["gas"]}) if hoja_def["gas"] else None
        vista, columnas, qs, error = _preparar_vista_proyecto(proyecto_id, hoja_def["nombre_vista"], filtros_raw)
        if error or qs is None:
            continue
        cadena = vista["cadena"]
        campos_por_modelo = vista.get("campos", {})
        claves = [c["clave"] for c in columnas]
        encabezados = [c["verbose_name"] or c["campo"] for c in columnas]
        filas = [_fila_desde_objeto(obj, cadena, campos_por_modelo) for obj in qs.iterator()]
        df = pd.DataFrame([[fila[clave] for clave in claves] for fila in filas], columns=encabezados)
        df, columnas = _quitar_columnas_vacias(df, columnas)
        hojas.append((hoja_def["hoja"][:31], df, columnas))

    if not hojas:
        return JsonResponse({"error": "Este proyecto todavía no tiene datos importados."}, status=404)

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        for nombre_hoja, df, columnas in hojas:
            df.to_excel(writer, sheet_name=nombre_hoja, index=False)
            _colorear_encabezados(writer.sheets[nombre_hoja], columnas)
        _agregar_hoja_diccionario_datos(writer, hojas)

    buffer.seek(0)
    response = HttpResponse(
        buffer.read(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="proyecto_{proyecto_id}.xlsx"'
    return response


# Hojas de la plantilla de reporte: una hoja por metodología que hoy se
# puede cargar fila por fila vía ETL.
#
# Alcance acotado a propósito (decisión de equipo, 2026-11-02): por ahora la
# plantilla descargable cubre Flujos CO2 y, desde 2026-11-19, Biomasa (ver
# docs/arquitectura/plantilla-metadato-dato-biomasa.md en el repo `context`).
# Faltan CH4, MOM, COS y torre EC. Para agregarlas, sumar sus entradas acá.
#
# No hay hoja aparte de "Unidad Muestreo-Experimental": el contexto de dónde
# y qué unidad (identificador, sitio) es información de cómo se midió, así
# que vive dentro de la hoja Metadato, no en una hoja propia (decisión de
# equipo, 2026-11-02).
#
# Flujos CO2 además separa metadato (contexto fijo de la unidad de muestreo:
# unidad experimental/muestreo, sitio, geografía, topografía) de dato (todo lo
# propio de MuestraGEI/SubmuestraGEI: tubo, gas, volumen de cámara,
# analizador, unidad de medida, y lo medido por toma — fecha, hora, momento,
# condición de luz, valor) — decisión de equipo, criterio "dueño del modelo"
# (2026-11-09, revierte el criterio anterior "varía por toma vs. fijo por
# instalación" usado hasta esa fecha), ver
# docs/arquitectura/plantilla-metadato-dato-co2-camaras.md en el repo
# `context`. Biomasa usa el mismo criterio, pero como sus vistas
# ("biomasa_metadato"/"biomasa_dato") ya nacen separadas en
# `_VISTAS_DESNORMALIZADAS` (no es una sola vista con `seccion` como GEI), no
# necesitan la clave "seccion" acá.
# "metodologia" identifica a qué tarjeta de `/participacion` pertenece cada
# hoja (mismo `key` que `METODOLOGIAS` en Participacion.tsx) — permite que
# "Descargar plantilla"/"Ver detalle" por tarjeta traigan solo sus propias
# hojas en vez de las de todas las metodologías juntas (pedido de la usuaria,
# 2026-11-19: separar la descarga de Flujos de la de Biomasa).
_HOJAS_PLANTILLA = [
    {"nombre_vista": "submuestra_gei", "hoja": "Flujos Metadato", "seccion": "metadato", "metodologia": "flujos"},
    {"nombre_vista": "submuestra_gei", "hoja": "Flujos Dato", "seccion": "dato", "metodologia": "flujos"},
    {"nombre_vista": "biomasa_metadato", "hoja": "Biomasa Metadato", "metodologia": "biomasa"},
    {"nombre_vista": "biomasa_dato", "hoja": "Biomasa Dato", "metodologia": "biomasa"},
    {"nombre_vista": "cos_metadato", "hoja": "COS Metadato", "metodologia": "cos"},
    {"nombre_vista": "cos_dato", "hoja": "COS Dato", "metodologia": "cos"},
    {"nombre_vista": "mom_metadato", "hoja": "MOM Metadato", "metodologia": "mom"},
    {"nombre_vista": "mom_dato", "hoja": "MOM Dato", "metodologia": "mom"},
]

# Modelos cuyas columnas describen cómo se midió (van en la hoja Metadato) en
# vez de qué se midió (hoja Dato), para la vista "submuestra_gei".
# MuestraGEI/SubmuestraGEI (y lo que cuelga de MuestraGEI por FK: Equipo,
# UnidadMedida) van enteros a Dato — Metadato queda a nivel de unidad de
# muestreo, sin distinguir tubo/gas/serie. `UnidadMuestreo.nombre` se repite
# en Dato (`_LLAVE_REFERENCIA_GEI`) como referencia para cruzar cada fila de
# dato con su fila de metadato.
_MODELOS_METADATO_GEI = {
    "UnidadExperimental", "UnidadMuestreo", "Sitio",
    "Proyecto", "UnidadMuestreoTipo", "Microtopografia", "Parcela",
    "SistemaReferencia", "Vereda", "Municipio", "Departamento", "Region",
}
_LLAVE_REFERENCIA_GEI = {"UnidadMuestreo.codigo_metadato"}

# Columnas de cobertura/disturbio/ecosistema/exposición externa (modelos
# implementados el 2026-11-03, ver context/docs/arquitectura/modelo-*.md):
# cuelgan por FK inversa desde UnidadMuestreo, así que no las puede traer la
# cadena de FKs hacia adelante que usa `_VISTAS_DESNORMALIZADAS` (ver
# `_campos_planos`). Van acá como columnas fijas solo para que la plantilla
# DESCARGABLE (plantilla_vacia) ya traiga todos los encabezados reales —
# la lógica de pivoteo para que `exportar_carga`/`datos_carga` also
# completen estas columnas con datos reales sigue pendiente (una fila de
# UnidadMuestreo puede tener N filas de cada una de estas entidades, no se
# puede aplanar 1:1 como el resto de columnas).
# ClasificacionTipo(categoria="Uso Suelo", nombre="Uso_actual_colflux")
# existe en el catálogo pero NO se agrega acá como columna — tiene
# exactamente los mismos 12 valores que Sitio.USO_ACTUAL_CHOICES (columna
# "uso_actual" más abajo), es el mismo vocabulario duplicado en dos lugares
# del modelo. Decisión de equipo (2026-11-09): no agregar una columna
# "uso_actual_IPCC" redundante; el catálogo queda sin usar por ahora, candidato
# a limpieza futura.
_COLUMNAS_PIVOTE_METADATO_GEI = [
    {"clave": "ValorClasificacionEcosistema.valor", "modelo": "ValorClasificacionEcosistema", "campo": "valor", "verbose_name": "ecosistema_IDEAM"},
    {"clave": "ValorClasificacionTipo.valor__IPCC", "modelo": "ValorClasificacionTipo", "campo": "valor", "verbose_name": "cobertura_IPCC"},
    {"clave": "ValorClasificacionTipo.valor__CLC", "modelo": "ValorClasificacionTipo", "campo": "valor", "verbose_name": "cobertura_CLC"},
    {"clave": "ValorClasificacionTipo.valor__IGBP", "modelo": "ValorClasificacionTipo", "campo": "valor", "verbose_name": "cobertura_IGBP"},
    {"clave": "ValorClasificacionTipo.valor__nombre_comun", "modelo": "ValorClasificacionTipo", "campo": "valor", "verbose_name": "cobertura_Nombre_Local"},
    {"clave": "ValorClasificacionTipo.valor__Suelo_IPCC", "modelo": "ValorClasificacionTipo", "campo": "valor", "verbose_name": "uso_suelo_IPCC"},
    {"clave": "ValorClasificacionTipo.valor__Disturbio", "modelo": "DisturbioManual", "campo": "valor", "verbose_name": "tipo_disturbio"},
    {"clave": "DisturbioManual.anios_disturbio", "modelo": "DisturbioManual", "campo": "anios_disturbio", "verbose_name": "anios_disturbio"},
    {"clave": "DisturbioManual.anios_desde_fin", "modelo": "DisturbioManual", "campo": "anios_desde_fin", "verbose_name": "anios_desde_fin_disturbio"},
    {"clave": "EcosistemaManual.estado_conservacion", "modelo": "EcosistemaManual", "campo": "estado_conservacion", "verbose_name": "estado_conservacion"},
    {"clave": "EcosistemaManual.proteccion_legal", "modelo": "EcosistemaManual", "campo": "proteccion_legal", "verbose_name": "proteccion_legal"},
    {"clave": "DisturbioManual.es_dominante", "modelo": "DisturbioManual", "campo": "es_dominante", "verbose_name": "disturbio_dominante"},
    {"clave": "ValorClasificacionTipo.valor__veg_pri", "modelo": "ValorClasificacionTipo", "campo": "valor", "verbose_name": "cobertura_vegetal_primaria"},
    {"clave": "CoberturaManual.porcentaje__pri", "modelo": "CoberturaManual", "campo": "porcentaje", "verbose_name": "porc_cobertura_vegetal_primaria"},
    {"clave": "ValorClasificacionTipo.valor__veg_sec", "modelo": "ValorClasificacionTipo", "campo": "valor", "verbose_name": "cobertura_vegetal_secundaria"},
    {"clave": "CoberturaManual.porcentaje__sec", "modelo": "CoberturaManual", "campo": "porcentaje", "verbose_name": "porc_cobertura_vegetal_secundaria"},
    {"clave": "ValorClasificacionTipo.valor__veg_ter", "modelo": "ValorClasificacionTipo", "campo": "valor", "verbose_name": "cobertura_vegetal_terciaria"},
    {"clave": "CoberturaManual.porcentaje__ter", "modelo": "CoberturaManual", "campo": "porcentaje", "verbose_name": "porc_cobertura_vegetal_terciaria"},
    {"clave": "ExposicionExterna.distancia_m__drenaje", "modelo": "ExposicionExterna", "campo": "distancia_m", "verbose_name": "distancia_drenaje"},
    {"clave": "ExposicionExterna.distancia_m__fuego", "modelo": "ExposicionExterna", "campo": "distancia_m", "verbose_name": "distancia_fuego"},
    {"clave": "ExposicionExterna.distancia_m__pastoreo", "modelo": "ExposicionExterna", "campo": "distancia_m", "verbose_name": "distancia_pastoreo"},
    {"clave": "ExposicionExterna.distancia_m__cultivo", "modelo": "ExposicionExterna", "campo": "distancia_m", "verbose_name": "distancia_cultivo"},
]

# Subconjunto de `_COLUMNAS_PIVOTE_METADATO_GEI` relevante para COS (sin
# cobertura_vegetal_pri/sec/ter ni exposición externa — no están en el Excel
# real de COS, ver context/docs/arquitectura/plantilla-metadato-dato-cos.md),
# más las columnas propias de COS (MonitoreoSuelo, FK inversa desde
# CaracterizacionMuestreoSuelo, hasta 4 filas por tipo_monitoreo — mismo
# tratamiento de "columna fija para la plantilla" que cobertura/disturbio).
_CLAVES_PIVOTE_METADATO_COS = {
    "ValorClasificacionEcosistema.valor",
    "ValorClasificacionTipo.valor__IPCC", "ValorClasificacionTipo.valor__CLC",
    "ValorClasificacionTipo.valor__IGBP", "ValorClasificacionTipo.valor__nombre_comun",
    "ValorClasificacionTipo.valor__Suelo_IPCC", "ValorClasificacionTipo.valor__Disturbio",
    "DisturbioManual.anios_disturbio", "DisturbioManual.anios_desde_fin", "DisturbioManual.es_dominante",
    "EcosistemaManual.estado_conservacion", "EcosistemaManual.proteccion_legal",
}
_COLUMNAS_PIVOTE_METADATO_COS_MONITOREO = [
    {"clave": "MonitoreoSuelo.activo__macrofosiles", "modelo": "MonitoreoSuelo", "campo": "activo", "verbose_name": "monitoreo_macrofosiles"},
    {"clave": "MonitoreoSuelo.protocolo__macrofosiles", "modelo": "MonitoreoSuelo", "campo": "protocolo", "verbose_name": "protocolo_macrofosiles"},
    {"clave": "MonitoreoSuelo.activo__datacion", "modelo": "MonitoreoSuelo", "campo": "activo", "verbose_name": "monitoreo_datacion"},
    {"clave": "MonitoreoSuelo.protocolo__datacion", "modelo": "MonitoreoSuelo", "campo": "protocolo", "verbose_name": "protocolo_datacion"},
    {"clave": "MonitoreoSuelo.activo__densidad_aparente", "modelo": "MonitoreoSuelo", "campo": "activo", "verbose_name": "monitoreo_densidad_aparente"},
    {"clave": "MonitoreoSuelo.protocolo__densidad_aparente", "modelo": "MonitoreoSuelo", "campo": "protocolo", "verbose_name": "protocolo_densidad_aparente"},
    {"clave": "MonitoreoSuelo.activo__cos", "modelo": "MonitoreoSuelo", "campo": "activo", "verbose_name": "monitoreo_COS"},
    {"clave": "MonitoreoSuelo.protocolo__cos", "modelo": "MonitoreoSuelo", "campo": "protocolo", "verbose_name": "protocolo_cos"},
]
_COLUMNAS_PIVOTE_METADATO_COS = (
    [c for c in _COLUMNAS_PIVOTE_METADATO_GEI if c["clave"] in _CLAVES_PIVOTE_METADATO_COS]
    + _COLUMNAS_PIVOTE_METADATO_COS_MONITOREO
)

# Columnas propias de MOM: `MonitoreoParcela` cuelga por FK inversa desde
# `UnidadMuestreo` (hasta 4 filas, una por tipo_monitoreo), mismo tratamiento
# de "columna fija para la plantilla" que `MonitoreoSuelo` en COS — la lógica
# para que `exportar_carga`/`datos_carga` también las completen con datos
# reales queda pendiente. A diferencia de COS, MOM reutiliza
# `_COLUMNAS_PIVOTE_METADATO_GEI` completo (sí usa cobertura_vegetal
# primaria/secundaria/terciaria y exposición externa, igual que Flujos/Biomasa).
_COLUMNAS_PIVOTE_METADATO_MOM_MONITOREO = [
    {"clave": "MonitoreoParcela.activo__biomasa_aerea", "modelo": "MonitoreoParcela", "campo": "activo", "verbose_name": "monitoreo_biomasa_aerea"},
    {"clave": "MonitoreoParcela.protocolo__biomasa_aerea", "modelo": "MonitoreoParcela", "campo": "protocolo", "verbose_name": "protocolo_biomasa_aerea"},
    {"clave": "MonitoreoParcela.activo__biomasa_subterranea", "modelo": "MonitoreoParcela", "campo": "activo", "verbose_name": "monitoreo_biomasa_subterranea"},
    {"clave": "MonitoreoParcela.protocolo__biomasa_subterranea", "modelo": "MonitoreoParcela", "campo": "protocolo", "verbose_name": "protocolo_biomasa_subterranea"},
    {"clave": "MonitoreoParcela.activo__flora", "modelo": "MonitoreoParcela", "campo": "activo", "verbose_name": "monitoreo_flora"},
    {"clave": "MonitoreoParcela.protocolo__flora", "modelo": "MonitoreoParcela", "campo": "protocolo", "verbose_name": "protocolo_flora"},
    {"clave": "MonitoreoParcela.activo__rasgos_funcionales", "modelo": "MonitoreoParcela", "campo": "activo", "verbose_name": "monitoreo_rasgos_funcionales"},
    {"clave": "MonitoreoParcela.protocolo__rasgos_funcionales", "modelo": "MonitoreoParcela", "campo": "protocolo", "verbose_name": "protocolo_rasgos_funcionales"},
]
_COLUMNAS_PIVOTE_METADATO_MOM = _COLUMNAS_PIVOTE_METADATO_GEI + _COLUMNAS_PIVOTE_METADATO_MOM_MONITOREO

# Columnas de clima (MuestraAmbiental) agregadas como atributos opcionales de la
# hoja "Flujos Dato" (2026-11-09, ver
# context/tasks/backlog/plantilla-flujos-co2-clima-misma-hoja.md): solo encabezados
# por ahora — MuestraAmbiental tiene su propia FK a UnidadMuestreo (paralela a
# MuestraGEI, no cuelga de SubmuestraGEI), así que no la trae la cadena de FKs hacia
# adelante que usa `_VISTAS_DESNORMALIZADAS["submuestra_gei"]`. Van acá fijas, mismo
# patrón que `_COLUMNAS_PIVOTE_METADATO_GEI`. La lógica para que
# `importar_carga`/`exportar_carga` creen/completen el `MuestraAmbiental` enlazado
# (misma unidad_muestreo/fecha/hora de la fila) queda pendiente — por ahora la carga
# de clima sigue siendo independiente, estas columnas solo reservan el lugar en la
# plantilla para cuando una fuente las traiga junto con el flujo.
#
# `anillo` (2026-11-09): mismo caso que las columnas de clima —
# `UnidadMuestreo.diametro_anillo_cm` es un atributo fijo de la unidad de muestreo (va
# en la hoja Metadato con el alias "diametro_anillo"), pero el equipo de datos también
# lo quiere repetido en la hoja Dato con el nombre de columna del archivo fuente real
# (`anillo`), para no tener que cruzar con Metadato al leer un archivo de cámaras. Se
# lista acá en vez de en la cadena normal porque ya existe ahí con otro alias/sección —
# no es necesario traerlo de nuevo por FK, solo exponerlo con distinto verbose_name en
# esta hoja. `microtopo` se agregó también acá el 2026-11-09 pero se sacó el mismo día
# a pedido del equipo — queda solo en Metadato (`Microtopografia.nombre`).
_COLUMNAS_PIVOTE_DATO_GEI = [
    {"clave": "UnidadMuestreo.diametro_anillo_cm", "modelo": "UnidadMuestreo", "campo": "diametro_anillo_cm", "verbose_name": "anillo"},
    {"clave": "MuestraAmbiental.soil_temp", "modelo": "MuestraAmbiental", "campo": "soil_temp", "verbose_name": "soil_temp"},
    {"clave": "MuestraAmbiental.air_temp", "modelo": "MuestraAmbiental", "campo": "air_temp", "verbose_name": "air_temp"},
    {"clave": "MuestraAmbiental.atm_press", "modelo": "MuestraAmbiental", "campo": "atm_press", "verbose_name": "atm_press"},
    {"clave": "MuestraAmbiental.relat_humid", "modelo": "MuestraAmbiental", "campo": "relat_humid", "verbose_name": "relat_humid"},
    {"clave": "MuestraAmbiental.dew_point", "modelo": "MuestraAmbiental", "campo": "dew_point", "verbose_name": "dew_point"},
    {"clave": "MuestraAmbiental.water_level", "modelo": "MuestraAmbiental", "campo": "water_level", "verbose_name": "water_level_cm"},
    {"clave": "MuestraAmbiental.ph", "modelo": "MuestraAmbiental", "campo": "ph", "verbose_name": "pH"},
]

# Orden completo de la hoja "Flujos Dato" en la plantilla descargable, según
# el listado de 20 atributos acordado con el equipo de datos (2026-11-09) —
# reemplaza `nombre_unidad_muestreo` por `codigo_metadato` como columna de
# referencia hacia Metadato (ver `_LLAVE_REFERENCIA_GEI`).
_ORDEN_COLUMNAS_DATO_GEI_PLANTILLA = [
    "UnidadMuestreo.codigo_metadato",
    "Equipo.modelo",
    "MuestraGEI.gas",
    "MuestraGEI.chamber_vol",
    "UnidadMuestreo.diametro_anillo_cm",
    "SubmuestraGEI.fecha",
    "SubmuestraGEI.hora",
    "SubmuestraGEI.momento",
    "SubmuestraGEI.condicion_luz",
    "SubmuestraGEI.valor",
    "UnidadMedida.simbolo",
    "MuestraAmbiental.soil_temp",
    "MuestraAmbiental.air_temp",
    "MuestraAmbiental.atm_press",
    "MuestraAmbiental.relat_humid",
    "MuestraAmbiental.dew_point",
    "MuestraAmbiental.water_level",
    "MuestraAmbiental.ph",
]

# Orden completo de la hoja "Flujos Metadato" en la plantilla
# descargable: combina las columnas reales (ver `orden_columnas` de la vista
# "submuestra_gei") con las columnas de pivoteo de arriba, en el orden del
# listado de 44 atributos acordado con el equipo de datos (2026-11-09).
_ORDEN_COLUMNAS_METADATO_GEI_PLANTILLA = [
    "UnidadMuestreo.codigo_metadato",
    "UnidadExperimental.nombre", "UnidadExperimental.descripcion",
    "UnidadMuestreo.nombre",
    "Sitio.latitud", "Sitio.longitud", "SistemaReferencia.nombre", "Sitio.tipo_localizacion",
    "Sitio.altitud", "Sitio.pendiente", "Sitio.topografia",
    "UnidadMuestreo.tipo_muestreo", "UnidadMuestreoTipo.nombre", "Parcela.forma", "UnidadMuestreo.area_cm2",
    "Microtopografia.nombre",
    "UnidadMuestreo.diametro_anillo_cm", "UnidadMuestreo.tiene_pozo_nivel_freatico",
    "UnidadExperimental.tratamiento",
    "Sitio.intervenido", "Sitio.propiedad_tierra", "Sitio.uso_actual",
    "EcosistemaManual.proteccion_legal",
    "ValorClasificacionTipo.valor__Disturbio", "DisturbioManual.es_dominante",
    "DisturbioManual.anios_disturbio", "DisturbioManual.anios_desde_fin",
    "ValorClasificacionTipo.valor__Suelo_IPCC",
    "ValorClasificacionEcosistema.valor",
    "EcosistemaManual.estado_conservacion",
    "ValorClasificacionTipo.valor__IPCC", "ValorClasificacionTipo.valor__CLC", "ValorClasificacionTipo.valor__IGBP",
    "ValorClasificacionTipo.valor__nombre_comun",
    "ValorClasificacionTipo.valor__veg_pri", "CoberturaManual.porcentaje__pri",
    "ValorClasificacionTipo.valor__veg_sec", "CoberturaManual.porcentaje__sec",
    "ValorClasificacionTipo.valor__veg_ter", "CoberturaManual.porcentaje__ter",
    "ExposicionExterna.distancia_m__drenaje", "ExposicionExterna.distancia_m__fuego",
    "ExposicionExterna.distancia_m__pastoreo", "ExposicionExterna.distancia_m__cultivo",
]


def _columnas_seccion_gei(columnas, seccion):
    if seccion == "metadato":
        return [c for c in columnas if c["modelo"] in _MODELOS_METADATO_GEI]
    return [c for c in columnas if c["modelo"] not in _MODELOS_METADATO_GEI or c["clave"] in _LLAVE_REFERENCIA_GEI]


# Columnas de pivoteo (FK inversa, cobertura/disturbio/ecosistema/exposición
# externa) y orden final por vista, para las vistas que no son GEI pero
# también necesitan ese mismo tratamiento en la plantilla descargable
# (`_hojas_plantilla_vacia`). Las columnas de pivoteo son genéricas a
# cualquier `UnidadMuestreo` (ver `_COLUMNAS_PIVOTE_METADATO_GEI`, pese al
# nombre no es específica de GEI), así que Biomasa las reutiliza tal cual.
_PIVOTE_EXTRA_POR_VISTA = {
    "biomasa_metadato": _COLUMNAS_PIVOTE_METADATO_GEI,
    "cos_metadato": _COLUMNAS_PIVOTE_METADATO_COS,
    "mom_metadato": _COLUMNAS_PIVOTE_METADATO_MOM,
}
_ORDEN_EXTRA_POR_VISTA = {
    "biomasa_metadato": _ORDEN_COLUMNAS_METADATO_BIOMASA_PLANTILLA,
    "biomasa_dato": _ORDEN_COLUMNAS_DATO_BIOMASA_PLANTILLA,
    "cos_metadato": _ORDEN_COLUMNAS_METADATO_COS_PLANTILLA,
    "cos_dato": _ORDEN_COLUMNAS_DATO_COS_PLANTILLA,
    "mom_metadato": _ORDEN_COLUMNAS_METADATO_MOM_PLANTILLA,
    "mom_dato": _ORDEN_COLUMNAS_DATO_MOM_PLANTILLA,
}


def _hojas_plantilla_vacia(metodologia=None):
    """Arma la lista `[(nombre_hoja, df, columnas), ...]` de la plantilla
    descargable (una hoja por metodología, solo encabezados), reutilizada
    tanto por `plantilla_vacia` (descarga el .xlsx) como por
    `plantilla_detalle` (devuelve el mismo contenido como JSON para mostrarlo
    en pantalla sin descargar nada).

    `metodologia`: si se pasa (ej. "flujos", "biomasa"), filtra a solo las
    hojas de esa metodología — usado para separar la descarga/detalle por
    tarjeta en `/participacion`. `None` (default) trae todas, que es lo que
    necesitan `_sugerir_mapeos_automaticos`/`mapeo_automatico` para poder
    reconocer un archivo subido sea cual sea su metodología."""
    hojas = []
    for hoja_def in _HOJAS_PLANTILLA:
        if metodologia and hoja_def.get("metodologia") != metodologia:
            continue
        nombre_vista = hoja_def["nombre_vista"]
        vista = _VISTAS_DESNORMALIZADAS[nombre_vista]
        columnas = _columnas_de_vista(vista)
        if hoja_def.get("seccion"):
            columnas = _columnas_seccion_gei(columnas, hoja_def["seccion"])

        pivote = (
            _COLUMNAS_PIVOTE_METADATO_GEI if hoja_def.get("seccion") == "metadato"
            else _COLUMNAS_PIVOTE_DATO_GEI if hoja_def.get("seccion") == "dato"
            else _PIVOTE_EXTRA_POR_VISTA.get(nombre_vista)
        )
        orden = (
            _ORDEN_COLUMNAS_METADATO_GEI_PLANTILLA if hoja_def.get("seccion") == "metadato"
            else _ORDEN_COLUMNAS_DATO_GEI_PLANTILLA if hoja_def.get("seccion") == "dato"
            else _ORDEN_EXTRA_POR_VISTA.get(nombre_vista)
        )
        if pivote:
            columnas = columnas + pivote
        if orden:
            columnas = _reordenar_columnas(columnas, orden)

        encabezados = [c["verbose_name"] or c["campo"] for c in columnas]
        df = pd.DataFrame(columns=encabezados)
        hojas.append((hoja_def["hoja"][:31], df, columnas))
    return hojas


def _sugerir_mapeos_automaticos(carga):
    """Para cada hoja del archivo subido cuyo nombre coincide EXACTO con una
    hoja de `_HOJAS_PLANTILLA`, intenta armar el mapeo 1:1 completo
    comparando los encabezados del archivo contra los de
    `_hojas_plantilla_vacia()` (misma función que arma la plantilla
    descargable) -así un archivo que ya sale de esa descarga, sin tocar los
    encabezados, se puede mapear sin pasar por el asistente manual-.

    Una columna de destino "ambigua" (mismo modelo+campo repetido con
    distinto `verbose_name`, ej. `ValorClasificacionTipo.valor` para
    cobertura_IPCC/CLC/IGBP/...) necesita un dato extra (`tipo_cobertura`)
    que no se puede inferir solo del nombre de columna -esas hojas quedan
    con `ok: False` y el usuario sigue con el asistente manual-.

    Las hojas del archivo que no matchean ningún nombre de `_HOJAS_PLANTILLA`
    se omiten del resultado -no es un error, el usuario puede no haber
    subido todas las metodologías en este archivo-.
    """
    hojas_plantilla_def = {h["hoja"]: h for h in _HOJAS_PLANTILLA}
    columnas_por_hoja_plantilla = {nombre: columnas for nombre, _df, columnas in _hojas_plantilla_vacia()}

    resultado = {}
    for hoja_archivo, info in (carga.hojas or {}).items():
        if hoja_archivo not in hojas_plantilla_def:
            continue
        columnas_plantilla = columnas_por_hoja_plantilla.get(hoja_archivo, [])

        conteo_modelo_campo = defaultdict(int)
        por_verbose_name = {}
        for c in columnas_plantilla:
            conteo_modelo_campo[(c["modelo"], c["campo"])] += 1
            por_verbose_name.setdefault((c["verbose_name"] or c["campo"]).strip(), c)

        mapeos = []
        sin_match = []
        ambiguas = []
        for col_raw in info.get("columnas_raw", []):
            nombre = str(col_raw.get("nombre") or "").strip()
            columna = por_verbose_name.get(nombre)
            if columna is None:
                sin_match.append(nombre)
                continue
            if conteo_modelo_campo[(columna["modelo"], columna["campo"])] > 1:
                ambiguas.append(nombre)
                continue
            mapeos.append({
                "columna_origen": nombre,
                "modelo_destino": columna["modelo"],
                "campo_destino": columna["campo"],
                "transformacion": "directo",
            })

        if sin_match or ambiguas:
            resultado[hoja_archivo] = {"ok": False, "columnas_sin_match": sin_match, "columnas_ambiguas": ambiguas}
        else:
            resultado[hoja_archivo] = {"ok": True, "mapeos": mapeos}
    return resultado


def mapeo_automatico(request, fuente_id, carga_id):
    """Sugerencia de mapeo 1:1 por hoja para una carga cuyo archivo ya trae
    los encabezados exactos de la plantilla descargable -ver
    `_sugerir_mapeos_automaticos`-. Solo lectura: el frontend decide si
    aplicarla posteando cada hoja `ok` al endpoint de mapeo normal
    (`mapeo_carga`) y disparando la importación."""
    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)
    if request.method != "GET":
        return JsonResponse({"error": "Método no permitido"}, status=405)

    return JsonResponse({"hojas": _sugerir_mapeos_automaticos(carga)}, json_dumps_params={"ensure_ascii": False})


# ---------------------------------------------------------------------------
# Capa bronce/staging (Flujos CO2 por ahora — ver
# tasks/inprogress/rediseno-carga-flujos-co2-staging-bronce.md en el repo
# `context`): el archivo se vuelca completo a FilaBronce/CeldaBronce sin
# bloquear por errores de validación; un paso posterior valida columna por
# columna (reusando _validar_seccion, igual que el asistente manual) y
# promueve selectivamente al modelo estructurado las filas sin errores,
# dejando las demás marcadas (no bloqueadas) para corregir in situ.
# ---------------------------------------------------------------------------

def _poblar_bronce(carga):
    """Vuelca cada hoja de `carga.hojas` a FilaBronce/CeldaBronce, literal,
    sin tipar. Idempotente: si la carga ya tiene filas bronce no repite el
    trabajo (correcciones posteriores van por `editar_celda_bronce`, no por
    volver a poblar).

    Ignora las hojas del archivo que no coinciden con `_HOJAS_PLANTILLA`
    (ej. "Responsables", agregada por `exportar_bronce` a todo archivo
    descargado desde la vista tipo Excel): si el usuario re-sube ese mismo
    archivo, esa hoja extra no se puede mapear a ningún modelo y quedaría
    sin promover para siempre -no tiene sentido cargarla a bronce-. Esto
    también cubre el caso de que el usuario renombre o agregue una hoja
    propia: solo importan las dos hojas válidas de la plantilla, sin
    importar qué más traiga el archivo."""
    if FilaBronce.objects.filter(carga=carga).exists():
        return

    hojas_validas = {h["hoja"] for h in _HOJAS_PLANTILLA}
    for hoja in (carga.hojas or {}).keys():
        if hoja not in hojas_validas:
            continue
        df = _leer_dataframe_carga(carga, hoja)
        filas = FilaBronce.objects.bulk_create(
            [FilaBronce(carga=carga, hoja=hoja, fila_idx=idx) for idx in range(len(df))]
        )
        celdas = [
            CeldaBronce(
                fila=fila_obj,
                columna=str(columna),
                valor=None if pd.isna(valor) else str(valor),
            )
            for fila_obj, (_, fila_valores) in zip(filas, df.iterrows())
            for columna, valor in fila_valores.items()
        ]
        CeldaBronce.objects.bulk_create(celdas, batch_size=2000)


def _sugerir_mapeos_columnas_bronce(carga):
    """Como `_sugerir_mapeos_automaticos` (mismo match exacto contra
    `_hojas_plantilla_vacia()`), pero sin el todo-o-nada por hoja: devuelve
    los mapeos de las columnas que SÍ matchean 1:1 aunque la hoja tenga
    columnas sin match o ambiguas -esas quedan listadas aparte
    (`columnas_sin_match`/`columnas_ambiguas`) para resolver con un selector
    inline en la vista tipo Excel, sin bloquear la promoción de las columnas
    que sí se pudieron mapear."""
    hojas_plantilla_def = {h["hoja"]: h for h in _HOJAS_PLANTILLA}
    columnas_por_hoja_plantilla = {nombre: columnas for nombre, _df, columnas in _hojas_plantilla_vacia()}

    resultado = {}
    for hoja_archivo, info in (carga.hojas or {}).items():
        if hoja_archivo not in hojas_plantilla_def:
            continue
        columnas_plantilla = columnas_por_hoja_plantilla.get(hoja_archivo, [])

        conteo_modelo_campo = defaultdict(int)
        por_verbose_name = {}
        for c in columnas_plantilla:
            conteo_modelo_campo[(c["modelo"], c["campo"])] += 1
            por_verbose_name.setdefault((c["verbose_name"] or c["campo"]).strip(), c)

        mapeos, sin_match, ambiguas = [], [], []
        for col_raw in info.get("columnas_raw", []):
            nombre = str(col_raw.get("nombre") or "").strip()
            columna = por_verbose_name.get(nombre)
            if columna is None:
                sin_match.append(nombre)
                continue
            tipo_cobertura_id = None
            orden_dominancia = ""
            fuente_externa_id = None
            if conteo_modelo_campo[(columna["modelo"], columna["campo"])] > 1:
                # No es ambigüedad real si la plantilla ya fija, por nombre de
                # columna, a qué sistema de clasificación (`tipo_cobertura`,
                # ej. cobertura_IPCC/CLC/...), a qué orden de dominancia
                # (`orden_dominancia`, ej. porc_cobertura_vegetal_primaria/
                # secundaria/terciaria), o a qué fuente externa
                # (`fuente_externa`, ej. distancia_drenaje/fuego/pastoreo/
                # cultivo) corresponde -solo queda "ambigua" de verdad si
                # ninguno de los tres resuelve algo (ver
                # `_tipo_cobertura_id_desde_clave`/`_orden_dominancia_desde_clave`/
                # `_fuente_externa_id_desde_clave`).
                tipo_cobertura_id = _tipo_cobertura_id_desde_clave(columna.get("clave", ""))
                orden_dominancia = _orden_dominancia_desde_clave(columna.get("clave", ""))
                fuente_externa_id = _fuente_externa_id_desde_clave(columna.get("clave", ""))
                if tipo_cobertura_id is None and not orden_dominancia and fuente_externa_id is None:
                    ambiguas.append(nombre)
                    continue
            # `_COLUMNAS_PIVOTE_METADATO_GEI` usa "ValorClasificacionTipo" como
            # modelo conceptual de estas columnas (para el Excel/diccionario de
            # datos, donde el destino final del valor sí es ese catálogo), pero
            # el pipeline de promoción -y el wizard manual, ver MapeoRow.tsx-
            # solo sabe procesar estas filas con `modelo_destino="CoberturaManual"`
            # (ver _procesar_fila_cobertura, que resuelve/crea el
            # ValorClasificacionTipo por dentro). Dejarlo como
            # "ValorClasificacionTipo" dejaría el mapeo "sin errores" pero sin
            # generar ningún dato real -ese modelo no se procesa fila por fila-.
            modelo_destino = columna["modelo"]
            if modelo_destino == "ValorClasificacionTipo" and columna["campo"] == "valor":
                modelo_destino = "CoberturaManual"
            mapeos.append({
                "columna_origen": nombre,
                "modelo_destino": modelo_destino,
                "campo_destino": columna["campo"],
                "transformacion": "directo",
                "tipo_cobertura_id": tipo_cobertura_id,
                "orden_dominancia": orden_dominancia,
                "fuente_externa_id": fuente_externa_id,
            })
        resultado[hoja_archivo] = {"mapeos": mapeos, "columnas_sin_match": sin_match, "columnas_ambiguas": ambiguas}
    return resultado


# Campos obligatorios donde, si la columna viene vacía, tiene más sentido
# rellenar con un default razonable que bloquear la fila entera -decisiones
# de la usuaria, 2026-11-24, probando la carga real de MOM-:
# - `SistemaReferencia.nombre`: EPSG_4326 (WGS84) es el sistema de
#   referencia por defecto de facto en Colflux (es el srid de `Sitio.geom`),
#   así que una fila sin este dato casi seguro está en WGS84.
# - `Sitio.intervenido`: sin dato, se asume "no intervenido" (False) en vez
#   de bloquear -mismo criterio que dejar un checkbox sin marcar en un
#   formulario-.
# Se aplica vía el mecanismo ya existente de `estrategia_nulos='manual'`
# (ver `_aplicar_estrategia_nulos`) en vez de agregar lógica nueva o tocar
# el modelo (`Sitio.intervenido`/`SistemaReferencia.nombre` siguen sin
# `blank=True`): el valor se rellena ANTES de validar, así que la fila
# nunca llega a marcarse "Campo requerido vacío". El aviso de cuántas filas
# usaron el default sale en `_validar_columna` vía `advertencia_relleno`,
# visible en la vista tipo Excel sin bloquear nada.
_DEFAULTS_CAMPOS_CATALOGO_BRONCE = {
    ("SistemaReferencia", "nombre"): "EPSG_4326",
    ("Sitio", "intervenido"): "no",
}


def _crear_mapeos_automaticos_bronce(carga):
    """Crea los `MapeoColumna` de las columnas que matchean exacto contra la
    plantilla (ver `_sugerir_mapeos_columnas_bronce`). No toca las columnas
    sin match/ambiguas -quedan para el selector inline de la vista tipo
    Excel-. Idempotente: no duplica mapeos ya creados (ej. por una corrida
    anterior, o por el asistente manual si el usuario ya resolvió algo a
    mano antes de llegar acá)."""
    sugerencias = _sugerir_mapeos_columnas_bronce(carga)
    # Ojo: la clave NO incluye `columna_origen`. Esta sugerencia es un match
    # exacto de NOMBRE de columna contra la plantilla (ver
    # `_sugerir_mapeos_columnas_bronce`), así que si el campo destino ya
    # tiene un mapeo propio desde OTRA columna (ej. un regex armado a mano
    # en CorregirMasivoModal.tsx que extrae el valor de "codigo_metadato"
    # porque la columna de nombre literal viene vacía), no hay que
    # recrearle encima el mapeo "directo" de la columna homónima -quedarían
    # dos mapeos para el mismo campo y el último en procesarse pisa al otro
    # con el valor vacío original-.
    # Se incluye `tipo_cobertura_id`/`orden_dominancia`/`fuente_externa_id` en
    # la clave porque varias columnas distintas comparten a propósito el
    # mismo modelo+campo -cobertura_IPCC/CLC/… -> `ValorClasificacionTipo.valor`,
    # distintas por `tipo_cobertura`-, porc_cobertura_vegetal_primaria/
    # secundaria/terciaria -> `CoberturaManual.porcentaje`, distintas por
    # `orden_dominancia`-, o distancia_drenaje/fuego/pastoreo/cultivo ->
    # `ExposicionExterna.distancia_m`, distintas por `fuente_externa`- y SÍ
    # deben convivir -son mapeos separados, no un conflicto-.
    existentes = {
        (m.hoja, m.modelo_destino, m.campo_destino, m.tipo_cobertura_id, m.orden_dominancia, m.fuente_externa_id)
        for m in carga.mapeos.all()
    }
    nuevos = []
    for hoja, info in sugerencias.items():
        for m in info["mapeos"]:
            tipo_cobertura_id = m.get("tipo_cobertura_id")
            orden_dominancia = m.get("orden_dominancia") or ""
            fuente_externa_id = m.get("fuente_externa_id")
            if (
                hoja, m["modelo_destino"], m["campo_destino"], tipo_cobertura_id, orden_dominancia, fuente_externa_id,
            ) in existentes:
                continue
            default_catalogo = _DEFAULTS_CAMPOS_CATALOGO_BRONCE.get((m["modelo_destino"], m["campo_destino"]))
            nuevos.append(MapeoColumna(
                carga=carga, hoja=hoja,
                columna_origen=m["columna_origen"],
                modelo_destino=m["modelo_destino"],
                campo_destino=m["campo_destino"],
                transformacion=m["transformacion"],
                tipo_cobertura_id=tipo_cobertura_id,
                orden_dominancia=orden_dominancia,
                fuente_externa_id=fuente_externa_id,
                estrategia_nulos="manual" if default_catalogo else "dejar_null",
                valor_relleno_manual=default_catalogo or "",
            ))
    if nuevos:
        MapeoColumna.objects.bulk_create(nuevos)


def _escribir_errores_en_celdas(carga, resultados_por_hoja):
    """Vuelca cada error de `resultados_por_hoja` (mismo shape que devuelve
    `_validar_seccion`) a la `CeldaBronce` que lo originó (hoja + fila + 2 =
    número de fila que ya usa `_validar_columna` + columna). Un error con
    `fila=None` es de sección completa (ej. "campo obligatorio sin mapear":
    falta una columna entera, no un valor puntual) -no se puede atribuir a
    una celda, así que esa hoja queda marcada "bloqueada" (ver llamador) en
    vez de forzar la fila a inválida. Limpia errores previos antes de
    escribir los nuevos, para que una corrección (columna recién mapeada o
    celda editada) no deje errores viejos colgando.

    De paso, deja cacheado `errores_por_columna` en `carga.hojas[hoja]` -ver
    `listar_bronce`-: contar celdas con error agregando sobre `CeldaBronce`
    en cada página de la vista tipo Excel escaneaba todas las celdas de la
    hoja (sin paginar) en cada request; acá ya se recorrieron una vez al
    escribirlos, así que cachear el conteo evita esa query repetida.

    `.only(...)` en ambas queries de abajo -se necesitan los objetos (no
    `.values()`) para poder mutar `celda.error` y `bulk_update` después-, pero
    sin traer `valor`/`editado`/timestamps por cable: contra la RDS remota
    (ver docker-compose.yml de `backend/`), esta función era justo la que
    aparecía en el traceback de `WORKER TIMEOUT` -30s+ transfiriendo cada
    celda completa de toda la carga en cada corrección-.

    Igual trato para `resultado["advertencias"]` (ver `_validar_columna`,
    `MapeoColumna.estrategia_invalido='aceptar'`): se escriben en
    `celda.advertencia`, NO en `celda.error` -no deben bloquear la fila en
    `_actualizar_estados_filas_bronce`, que solo mira `error`-."""
    CeldaBronce.objects.filter(fila__carga=carga).update(error=None, advertencia=None)

    celdas_por_clave = {}
    filas_prefetch = FilaBronce.objects.filter(carga=carga).only("id", "hoja", "fila_idx").prefetch_related(
        models.Prefetch("celdas", queryset=CeldaBronce.objects.only("id", "fila_id", "columna"))
    )
    for fila in filas_prefetch:
        for celda in fila.celdas.all():
            celdas_por_clave[(fila.hoja, fila.fila_idx, celda.columna)] = celda

    hojas_bloqueadas = set()
    celdas_a_actualizar = set()
    conteo_errores_por_hoja = defaultdict(lambda: defaultdict(int))
    conteo_advertencias_por_hoja = defaultdict(lambda: defaultdict(int))
    for hoja, resultados in resultados_por_hoja.items():
        for resultado in resultados:
            if "advertencia" in resultado:
                continue
            for error in resultado["errores"]:
                if error["fila"] is None:
                    hojas_bloqueadas.add(hoja)
                    continue
                celda = celdas_por_clave.get((hoja, error["fila"] - 2, resultado["columna"]))
                if celda is None:
                    continue
                celda.error = error["mensaje"]
                celdas_a_actualizar.add(celda)
                conteo_errores_por_hoja[hoja][resultado["columna"]] += 1
            for advertencia in resultado.get("advertencias", []):
                if advertencia["fila"] is None:
                    continue
                celda = celdas_por_clave.get((hoja, advertencia["fila"] - 2, resultado["columna"]))
                if celda is None:
                    continue
                celda.advertencia = advertencia["mensaje"]
                celdas_a_actualizar.add(celda)
                conteo_advertencias_por_hoja[hoja][resultado["columna"]] += 1
    if celdas_a_actualizar:
        CeldaBronce.objects.bulk_update(celdas_a_actualizar, ["error", "advertencia"])

    # El `.update(error=None, advertencia=None)` de arriba es carga-wide, así
    # que hay que refrescar el cache de TODAS las hojas de la carga -no solo
    # las que tuvieron error/advertencia esta vez-, para que una hoja que
    # quedó limpia no se quede con un conteo viejo.
    hojas_actualizadas = dict(carga.hojas or {})
    for hoja_nombre, meta in hojas_actualizadas.items():
        hojas_actualizadas[hoja_nombre] = {
            **meta,
            "errores_por_columna": dict(conteo_errores_por_hoja.get(hoja_nombre, {})),
            "advertencias_por_columna": dict(conteo_advertencias_por_hoja.get(hoja_nombre, {})),
        }
    carga.hojas = hojas_actualizadas
    carga.save(update_fields=["hojas"])

    return hojas_bloqueadas


def _actualizar_estados_filas_bronce(carga, hojas_bloqueadas):
    """Marca cada FilaBronce (de una hoja no bloqueada) como `valido` o
    `invalido` según si alguna de sus celdas quedó con error -ver
    `_escribir_errores_en_celdas`-. Las filas de una hoja bloqueada
    (columna obligatoria sin mapear todavía) quedan tal cual, sin tocar: no
    hay suficiente mapeo para evaluarlas. Devuelve la lista de filas
    `valido`, listas para promover."""
    filas = (
        FilaBronce.objects.filter(carga=carga)
        .exclude(estado="promovido")
        .exclude(hoja__in=hojas_bloqueadas)
        .prefetch_related("celdas")
    )
    validas, invalidas = [], []
    for fila in filas:
        if any(celda.error for celda in fila.celdas.all()):
            fila.estado = "invalido"
            invalidas.append(fila)
        else:
            fila.estado = "valido"
            validas.append(fila)
    if validas or invalidas:
        FilaBronce.objects.bulk_update(validas + invalidas, ["estado"])
    return validas


def _promover_filas_bronce(carga, mapeos, dfs_por_hoja, validas):
    """Promueve al modelo estructurado solo las filas `valido` (ver
    `_actualizar_estados_filas_bronce`), reusando `_procesar_filas_multihoja`
    tal cual -sin reescribir la lógica de creación/vínculo de FK- sobre un
    DataFrame filtrado a esas filas por hoja (`.iloc` + `reset_index`: el
    resto del pipeline accede por posición, no por índice original, así que
    renumerar es seguro). Las hojas de origen de columnas cruzadas
    (`hoja_origen`) que no tienen filas propias a promover esta vez se dejan
    SIN filtrar -siguen completas en `dfs_por_hoja`-, porque el cruce es por
    valor (clave común), no por posición, y puede necesitar filas que en su
    propia hoja no estén `valido` todavía.

    `promovido_a` queda igual para todas las filas de esta corrida (los pk
    creados/reutilizados por hoja, no por fila individual) -simplificación
    aceptada: separar por fila requeriría exponer el detalle por-fila que
    hoy `_procesar_filas` no devuelve, y no es necesario para el uso que le
    da el diseño (bookkeeping, no dato de la fuente)."""
    if not validas:
        return {}

    indices_por_hoja = defaultdict(list)
    for fila in validas:
        indices_por_hoja[fila.hoja].append(fila.fila_idx)

    dfs_filtrados = dict(dfs_por_hoja)
    for hoja, indices in indices_por_hoja.items():
        dfs_filtrados[hoja] = dfs_por_hoja[hoja].iloc[sorted(indices)].reset_index(drop=True)

    mapeos_filtrados = [m for m in mapeos if m.hoja in indices_por_hoja]
    modelos_incluidos = sorted({m.modelo_destino for m in mapeos_filtrados})
    orden = _orden_topologico(modelos_incluidos)
    resumen_modelos = {m: {"creados": 0, "reutilizados": 0} for m in modelos_incluidos}

    with transaction.atomic():
        _detalle, pks_combinado = _procesar_filas_multihoja(
            carga, mapeos_filtrados, orden, resumen_modelos, dfs_filtrados,
            es_correccion=carga.estado == "importado",
        )

    pks_por_modelo = {modelo: sorted(pks) for modelo, pks in pks_combinado.items()}
    for fila in validas:
        fila.estado = "promovido"
        fila.promovido_a = pks_por_modelo
    FilaBronce.objects.bulk_update(validas, ["estado", "promovido_a"])

    acumulado = carga.pks_importados or {}
    for modelo, pks in pks_por_modelo.items():
        acumulado[modelo] = sorted(set(acumulado.get(modelo, [])) | set(pks))
    carga.pks_importados = acumulado
    carga.save(update_fields=["pks_importados"])
    return pks_por_modelo


def _aplicar_ediciones_bronce(carga, dfs_por_hoja):
    """Sobreescribe, en los DataFrames recién leídos del archivo, cada celda
    marcada `editado=True` (corregida desde `editar_celda_bronce`) con su
    valor actual de `CeldaBronce` -así una corrección manual se refleja en
    la próxima validación/promoción, sin tener que reconstruir toda la hoja
    desde bronce (que perdería los tipos nativos que ya resuelve bien
    `pd.read_excel`/`pd.read_csv` para las celdas sin tocar)."""
    editadas = CeldaBronce.objects.filter(fila__carga=carga, editado=True).select_related("fila")
    for celda in editadas:
        df = dfs_por_hoja.get(celda.fila.hoja)
        if df is None or celda.columna not in df.columns or celda.fila.fila_idx not in df.index:
            continue
        # "" (el usuario dejó la celda vacía a propósito, ver "Dejar vacío
        # (null)" en CorregirMasivoModal.tsx) no se puede asignar tal cual en
        # columnas de dtype numérico -pandas lo rechaza con
        # "Invalid value '' for dtype 'float64'"-; None sí encaja en
        # cualquier dtype y `_es_vacio` lo trata igual que una celda vacía.
        valor = None if celda.valor == "" else celda.valor
        df.at[celda.fila.fila_idx, celda.columna] = valor


def _validar_y_promover_bronce(carga):
    """Corre después de poblar bronce (o después de editar una celda, ver
    `editar_celda_bronce`): valida las columnas ya mapeadas -automático
    (`_crear_mapeos_automaticos_bronce`) o manual, vía el selector inline
    pendiente en frontend-, escribe cada error en su `CeldaBronce` en vez de
    cortar la carga completa (a diferencia de `_ejecutar_importacion_async`),
    y promueve selectivamente las filas que quedaron sin ningún error."""
    mapeos = list(carga.mapeos.exclude(modelo_destino=""))
    if not mapeos:
        return {"ok": True, "mensaje": "Sin columnas mapeadas todavía.", "filas_promovidas": 0}

    mapeos_por_hoja = defaultdict(list)
    for m in mapeos:
        mapeos_por_hoja[m.hoja].append(m)

    hojas_mapeadas = sorted(mapeos_por_hoja.keys())
    mapeos_cruzados = [m for m in mapeos if m.hoja_origen and m.hoja_origen != m.hoja]
    hojas_origen_extra = sorted({m.hoja_origen for m in mapeos_cruzados} - set(hojas_mapeadas))
    todas_hojas = [*hojas_mapeadas, *hojas_origen_extra]

    dfs_por_hoja = {hoja: _leer_dataframe_carga(carga, hoja) for hoja in todas_hojas}
    _aplicar_ediciones_bronce(carga, dfs_por_hoja)
    for hoja in hojas_mapeadas:
        _aplicar_estrategia_nulos(dfs_por_hoja[hoja], mapeos_por_hoja[hoja])
    for hoja_origen in {m.hoja_origen for m in mapeos_cruzados}:
        _aplicar_estrategia_nulos(
            dfs_por_hoja[hoja_origen], [m for m in mapeos_cruzados if m.hoja_origen == hoja_origen],
        )

    resultados_por_hoja = {
        hoja: _validar_seccion(
            carga, dfs_por_hoja[hoja], mapeos_por_hoja[hoja], hoja=hoja, dfs_por_hoja=dfs_por_hoja,
            mapeos_todas_hojas=mapeos,
        )[0]
        for hoja in hojas_mapeadas
    }

    hojas_bloqueadas = _escribir_errores_en_celdas(carga, resultados_por_hoja)
    validas = _actualizar_estados_filas_bronce(carga, hojas_bloqueadas)
    pks_por_modelo = _promover_filas_bronce(carga, mapeos, dfs_por_hoja, validas)

    # Ojo: NO reusar acá el cierre del flujo clásico (`carga.estado =
    # "importado"` / `fuente.estado = "completo"`, ver
    # `_ejecutar_importacion_async`) -eso haría que la fuente se trate igual
    # que una carga clásica terminada (ícono 📊 → /etl/datos), pero "bronce
    # 100% promovido" todavía NO es lo mismo que "completo": falta el paso
    # (futuro, sin construir) de promoción a la capa "silver". Mientras tanto
    # esto se queda solo como una señal de lectura (ver
    # `carga_bronce_completa_id` en serializers.py) para que la fuente
    # muestre un badge propio "Bronce completo" en vez de quedar en
    # "iniciar carga" ni saltar a "completo".

    return {
        "ok": True,
        "hojas_bloqueadas": sorted(hojas_bloqueadas),
        "filas_promovidas": len(validas),
        "modelos": pks_por_modelo,
    }


def _ejecutar_bronce_async(carga_id):
    """Corre en background (mismo patrón sin worker/Celery que
    `_ejecutar_importacion_async`, reusando los campos `CargaArchivo.progreso_*`
    para que el frontend haga polling con el mismo endpoint
    `estado_importacion` ya existente): poblar bronce → mapeo automático de
    columnas → validar y promover. Si el proceso se reinicia a mitad de
    camino, igual que la importación clásica, el job se pierde sin
    recuperación automática."""
    from django.db import connections

    carga = CargaArchivo.objects.get(pk=carga_id)
    try:
        _guardar_progreso(carga, estado="en_progreso", actual=0, total=3, mensaje="Cargando filas a la capa bronce…")
        _poblar_bronce(carga)
        _guardar_progreso(carga, actual=1, mensaje="Sugiriendo mapeo automático de columnas…")
        _crear_mapeos_automaticos_bronce(carga)
        _guardar_progreso(carga, actual=2, mensaje="Validando y promoviendo filas sin errores…")
        resultado = _validar_y_promover_bronce(carga)
        _guardar_progreso(carga, estado="completado", actual=3, mensaje="Completado.", resultado=resultado)
    except Exception as exc:
        logger.exception("Error al procesar bronce de la carga %s en background", carga_id)
        _guardar_progreso(carga, estado="error", mensaje=str(exc), resultado={"error": str(exc)})
    finally:
        connections.close_all()


@csrf_exempt
@requiere_nivel("reportador")
def procesar_bronce(request, fuente_id, carga_id):
    """Dispara el pipeline bronce completo (poblar → mapear automático →
    validar/promover) para esta carga, en background. Reemplaza, para el
    archivo que ya trae la plantilla, al asistente manual de mapeo
    (`EtlUpload.tsx` paso 4) con la vista tipo Excel -ver
    tasks/inprogress/rediseno-carga-flujos-co2-staging-bronce.md-. Lo llama
    el frontend cuando el usuario entra al nuevo paso 4, no `upload_archivo`
    automáticamente: así el flujo manual existente (otras metodologías, o
    Flujos sin la vista nueva todavía) sigue sin tocarse."""
    if request.method != "POST":
        return JsonResponse({"error": "Método no permitido"}, status=405)
    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    if carga.progreso_estado == "en_progreso":
        return JsonResponse({"error": "Ya hay un proceso en curso para esta carga."}, status=409)

    carga.progreso_estado = "en_progreso"
    carga.progreso_actual = 0
    carga.progreso_total = 0
    carga.progreso_mensaje = "Iniciando…"
    carga.progreso_resultado = None
    carga.save(update_fields=["progreso_estado", "progreso_actual", "progreso_total", "progreso_mensaje", "progreso_resultado"])

    threading.Thread(target=_ejecutar_bronce_async, args=(carga.id,), daemon=True).start()
    return JsonResponse({"job_iniciado": True}, status=202)


_BRONCE_PAGE_SIZE_DEFAULT = 50
_BRONCE_PAGE_SIZE_MAX = 500


@requiere_nivel("reportador")
def listar_bronce(request, fuente_id, carga_id):
    """Lista paginada de `FilaBronce` de una hoja, con sus celdas (columna →
    valor/error) y filtros por valor de columna -ej. `?hoja=Flujos+CO2+-+Dato
    &hora_toma=25:70&offset=0&limit=50`-. Gracias al esquema EAV, filtrar por
    columna es un `CeldaBronce.objects.filter(columna=..., valor__icontains=...)`
    normal, sin tocar JSON ni traer todas las celdas de la carga de una sola
    vez (alimenta la vista tipo Excel del nuevo paso 4)."""
    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    hoja = (request.GET.get("hoja") or "").strip()
    if not hoja:
        return JsonResponse({"error": "Falta el parámetro 'hoja'."}, status=400)

    reservados = {"hoja", "offset", "limit"}
    filtros = {k: v for k, v in request.GET.items() if k not in reservados and v.strip()}

    qs = FilaBronce.objects.filter(carga=carga, hoja=hoja)
    for columna, valor in filtros.items():
        fila_ids_match = CeldaBronce.objects.filter(
            fila__carga=carga, fila__hoja=hoja, columna=columna, valor__icontains=valor,
        ).values_list("fila_id", flat=True)
        qs = qs.filter(pk__in=fila_ids_match)

    try:
        offset = max(0, int(request.GET.get("offset") or 0))
        limit = int(request.GET.get("limit") or _BRONCE_PAGE_SIZE_DEFAULT)
    except ValueError:
        return JsonResponse({"error": "offset/limit inválidos."}, status=400)
    limit = max(1, min(limit, _BRONCE_PAGE_SIZE_MAX))

    total = qs.count()
    pagina = list(qs.order_by("fila_idx")[offset:offset + limit].prefetch_related("celdas"))

    # `fila.celdas.all()` no trae las celdas en el orden original de la
    # plantilla -son filas de una tabla EAV sin relación de orden con la
    # posición de la columna en el archivo-, así que el dict se arma
    # iterando el orden de columnas guardado en `CargaArchivo.hojas` (ver
    # `_columnas_desde_dataframe`), que sí preserva el orden del archivo.
    orden_columnas = [c["nombre"] for c in (carga.hojas.get(hoja) or {}).get("columnas_raw", [])]

    filas_json = []
    for fila in pagina:
        celdas_por_columna = {
            celda.columna: {"valor": celda.valor, "error": celda.error, "advertencia": celda.advertencia}
            for celda in fila.celdas.all()
        }
        celdas_ordenadas = {col: celdas_por_columna[col] for col in orden_columnas if col in celdas_por_columna}
        for col, celda in celdas_por_columna.items():
            celdas_ordenadas.setdefault(col, celda)
        filas_json.append({"fila_idx": fila.fila_idx, "estado": fila.estado, "celdas": celdas_ordenadas})

    meta_hoja = carga.hojas.get(hoja) or {}
    if "errores_por_columna" in meta_hoja:
        # Cacheado en `_escribir_errores_en_celdas` al validar -evita
        # reagregar todas las celdas de la hoja (sin paginar) en cada
        # página/filtro de la vista tipo Excel-.
        errores_por_columna = meta_hoja["errores_por_columna"]
        advertencias_por_columna = meta_hoja.get("advertencias_por_columna", {})
    else:
        # Compatibilidad con cargas procesadas antes de este cache: recalcula
        # de la forma anterior, más costosa, solo para esas cargas viejas.
        columnas_con_error = (
            CeldaBronce.objects.filter(fila__carga=carga, fila__hoja=hoja, error__isnull=False)
            .values("columna")
            .annotate(total=models.Count("id", distinct=True))
        )
        errores_por_columna = {c["columna"]: c["total"] for c in columnas_con_error}
        columnas_con_advertencia = (
            CeldaBronce.objects.filter(fila__carga=carga, fila__hoja=hoja, advertencia__isnull=False)
            .values("columna")
            .annotate(total=models.Count("id", distinct=True))
        )
        advertencias_por_columna = {c["columna"]: c["total"] for c in columnas_con_advertencia}

    mapeos_hoja = list(carga.mapeos.filter(hoja=hoja).exclude(modelo_destino=""))
    mapeadas = {
        m.columna_origen: {
            "modelo_destino": m.modelo_destino, "campo_destino": m.campo_destino,
            "estrategia_invalido": m.estrategia_invalido,
        }
        for m in mapeos_hoja
    }

    # Una columna con match 1:1 exacto contra la plantilla puede no tener su
    # propio `MapeoColumna` si ese campo destino ya está cubierto por OTRA
    # columna (ej. un regex armado a mano en CorregirMasivoModal.tsx que
    # extrae el valor de "codigo_metadato" porque la columna homónima viene
    # vacía -ver `_crear_mapeos_automaticos_bronce`-). Sin esto, la vista
    # tipo Excel la mostraría como "sin mapear" con el selector manual
    # (pensado para columnas SIN match contra la plantilla), lo cual es
    # engañoso: si es carga por plantilla, el campo ya tiene dueño, solo que
    # no es esta columna.
    campos_cubiertos = {
        (m.modelo_destino, m.campo_destino, m.tipo_cobertura_id, m.orden_dominancia, m.fuente_externa_id)
        for m in mapeos_hoja
    }
    sugerencias_hoja = _sugerir_mapeos_columnas_bronce(carga).get(hoja, {})
    for s in sugerencias_hoja.get("mapeos", []):
        if s["columna_origen"] in mapeadas:
            continue
        clave_cubierta = (
            s["modelo_destino"], s["campo_destino"], s.get("tipo_cobertura_id"), s.get("orden_dominancia") or "",
            s.get("fuente_externa_id"),
        )
        if clave_cubierta in campos_cubiertos:
            mapeadas[s["columna_origen"]] = {
                "modelo_destino": s["modelo_destino"], "campo_destino": s["campo_destino"],
                "estrategia_invalido": None,
            }

    return JsonResponse({
        "hoja": hoja,
        "total": total,
        "offset": offset,
        "limit": limit,
        "filas": filas_json,
        "errores_por_columna": errores_por_columna,
        "advertencias_por_columna": advertencias_por_columna,
        "columnas_mapeadas": mapeadas,
    }, json_dumps_params={"ensure_ascii": False})


@requiere_nivel("reportador")
def exportar_bronce(request, fuente_id, carga_id):
    """Descarga en un único Excel la capa bronce completa de esta carga, tal
    cual se ve en la vista tipo Excel: una pestaña por `hoja`, columnas en
    el orden de la plantilla (mismo criterio que `listar_bronce`) y el valor
    literal de cada celda -sin tipar, incluidas las filas con error-."""
    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    hojas_nombres = list(carga.hojas.keys()) if carga.hojas else list(
        FilaBronce.objects.filter(carga=carga).values_list("hoja", flat=True).distinct()
    )

    hojas_excel = []
    for hoja in hojas_nombres:
        orden_columnas = [c["nombre"] for c in (carga.hojas.get(hoja) or {}).get("columnas_raw", [])]
        filas = list(FilaBronce.objects.filter(carga=carga, hoja=hoja).order_by("fila_idx").prefetch_related("celdas"))
        if not filas:
            continue
        if not orden_columnas:
            # Snapshot ausente (carga antigua): se arma el orden a partir del
            # orden de aparición de las columnas en las celdas.
            for fila in filas:
                for celda in fila.celdas.all():
                    if celda.columna not in orden_columnas:
                        orden_columnas.append(celda.columna)
        valores = []
        for fila in filas:
            celdas = {c.columna: c.valor for c in fila.celdas.all()}
            valores.append([celdas.get(col, "") for col in orden_columnas])
        df = pd.DataFrame(valores, columns=orden_columnas)

        mapeos = {m.columna_origen: m.modelo_destino for m in carga.mapeos.filter(hoja=hoja).exclude(modelo_destino="")}
        columnas_color = [{"modelo": mapeos.get(col)} for col in orden_columnas]
        df, columnas_color = _quitar_columnas_vacias(df, columnas_color)
        hojas_excel.append((hoja[:31], df, columnas_color))

    if not hojas_excel:
        return JsonResponse({"error": "Esta carga todavía no tiene datos en la capa bronce."}, status=404)

    fuente = carga.fuente
    responsable = fuente.reportador
    hoja_responsables = pd.DataFrame([{
        "nombre_proyecto": fuente.proyecto.nombre if fuente.proyecto else "",
        "entidad_encargada": fuente.institucion.nombre if fuente.institucion else "",
        "persona_responsable": responsable.nombre if responsable else "",
        "correo_responsable": (responsable.correo_institucional or responsable.correo) if responsable else "",
    }])

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        for nombre_hoja, df, columnas_color in hojas_excel:
            df.to_excel(writer, sheet_name=nombre_hoja, index=False)
            _colorear_encabezados(writer.sheets[nombre_hoja], columnas_color)
        hoja_responsables.to_excel(writer, sheet_name="Responsables", index=False)

    buffer.seek(0)
    response = HttpResponse(
        buffer.read(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="bronce_carga_{carga_id}.xlsx"'
    return response


_VALORES_UNICOS_MAX = 200


@requiere_nivel("reportador")
def valores_columna_bronce(request, fuente_id, carga_id):
    """Valores únicos (con conteo) de UNA columna bronce de UNA hoja, para
    armar el selector "valor de origen → choice destino" (`mapeo_valores`)
    al mapear una columna a un campo con choices/FK -ej. `CoberturaManual.valor`
    (FK a `ValorClasificacionTipo`): el archivo trae el texto literal
    ("4.1.2. Turberas"), no el pk, así que el mapeo "directo" simple no
    alcanza; hace falta traducir cada valor único, igual que `ChoicesPanel.tsx`
    hace en el asistente manual. Se capa a `_VALORES_UNICOS_MAX` valores
    distintos para no mandar un selector gigante si la columna es casi
    continua (en ese caso no es candidata a mapeo por choices de todos
    modos)."""
    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    hoja = (request.GET.get("hoja") or "").strip()
    columna = (request.GET.get("columna") or "").strip()
    if not hoja or not columna:
        return JsonResponse({"error": "Faltan los parámetros 'hoja' y 'columna'."}, status=400)

    conteos = (
        CeldaBronce.objects.filter(fila__carga=carga, fila__hoja=hoja, columna=columna, valor__isnull=False)
        .values("valor")
        .annotate(total=models.Count("id"))
        .order_by("-total")[:_VALORES_UNICOS_MAX]
    )
    return JsonResponse(
        {"valores": [{"valor": c["valor"], "total": c["total"]} for c in conteos]},
        json_dumps_params={"ensure_ascii": False},
    )


@requiere_nivel("reportador")
def puntos_geograficos_bronce(request, fuente_id, carga_id):
    """Coordenadas (lat/lon) de las filas ya cargadas en bronce, para pintar
    en el mapa que acompaña la "vista tipo Excel" (`EtlUploadBronce.tsx`) y
    que el usuario vea DÓNDE caen geográficamente los datos que está
    revisando, antes de promoverlos. Las 4 metodologías (Flujos, Biomasa,
    MOM, COS -ver `plantilla-metadato-dato-*.md` en el repo `context`) usan
    siempre las mismas columnas "latitud"/"longitud" mapeadas a
    `Sitio.latitud`/`Sitio.longitud`, así que no hace falta saber la
    metodología de antemano: se busca el mapeo por campo_destino, sea cual
    sea su hoja."""
    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    mapeo_lat = carga.mapeos.filter(campo_destino="latitud").exclude(modelo_destino="").first()
    mapeo_lon = carga.mapeos.filter(campo_destino="longitud").exclude(modelo_destino="").first()
    if not mapeo_lat or not mapeo_lon or mapeo_lat.hoja != mapeo_lon.hoja:
        return JsonResponse({"puntos": [], "advertencia": "Todavía no están mapeadas 'latitud' y 'longitud'."})

    hoja = mapeo_lat.hoja
    mapeo_etiqueta = (
        carga.mapeos.filter(hoja=hoja, campo_destino__in=("codigo_metadato", "nombre", "nombre_unidad_experimental"))
        .exclude(modelo_destino="")
        .first()
    )

    columnas = [mapeo_lat.columna_origen, mapeo_lon.columna_origen]
    if mapeo_etiqueta:
        columnas.append(mapeo_etiqueta.columna_origen)

    por_fila = defaultdict(dict)
    for fila_idx, columna, valor in CeldaBronce.objects.filter(
        fila__carga=carga, fila__hoja=hoja, columna__in=columnas,
    ).values_list("fila__fila_idx", "columna", "valor"):
        por_fila[fila_idx][columna] = valor

    puntos = []
    for fila_idx, celdas in por_fila.items():
        lat_raw, lon_raw = celdas.get(mapeo_lat.columna_origen), celdas.get(mapeo_lon.columna_origen)
        if _es_vacio(lat_raw) or _es_vacio(lon_raw):
            continue
        try:
            lat, lon = float(str(lat_raw).replace(",", ".")), float(str(lon_raw).replace(",", "."))
        except ValueError:
            continue
        etiqueta = celdas.get(mapeo_etiqueta.columna_origen) if mapeo_etiqueta else None
        puntos.append({"fila": fila_idx + 2, "lat": lat, "lon": lon, "etiqueta": etiqueta or f"Fila {fila_idx + 2}"})

    return JsonResponse({"puntos": puntos}, json_dumps_params={"ensure_ascii": False})


@requiere_nivel("reportador")
def valores_invalidos_columna_bronce(request, fuente_id, carga_id):
    """Valores únicos con error de UNA columna bronce de UNA hoja, agrupados
    con su conteo y mensaje de error -alimenta el modal de corrección masiva
    de `BronceTable.tsx` (click en el badge "⚠ Validación N"): en vez de
    corregir celda por celda, agrupa los valores inválidos repetidos (ej. 20
    filas con el mismo "Bogota" sin tilde) para corregirlos todos de una vez
    con `corregir_columna_bronce_masivo`. Si la columna está mapeada a un
    campo con choices/FK (error típico `fuera_de_vocabulario`), cada valor
    trae además una `sugerencia` -la opción del catálogo más parecida, vía
    `_sugerir_valor_catalogo`- que el frontend ofrece como ayuda, nunca se
    aplica sola (ver tasks/inprogress/modulo-validaciones-sugerencias-correccion.md
    en el repo `context`)."""
    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    hoja = (request.GET.get("hoja") or "").strip()
    columna = (request.GET.get("columna") or "").strip()
    if not hoja or not columna:
        return JsonResponse({"error": "Faltan los parámetros 'hoja' y 'columna'."}, status=400)

    opciones_catalogo = None
    mapeo = carga.mapeos.filter(hoja=hoja, columna_origen=columna).exclude(modelo_destino="").first()
    if mapeo is not None and not (mapeo.modelo_destino == "CoberturaManual" and mapeo.campo_destino == "valor"):
        try:
            modelo_cls = apps.get_model("app", mapeo.modelo_destino)
            field = modelo_cls._meta.get_field(mapeo.campo_destino)
            choices = _choices_de_campo(field)
        except Exception:
            choices = None
        if choices:
            opciones_catalogo = choices

    # `NULL` y `''` se ven igual en pantalla ("(vacío)") pero SQL los agrupa
    # como valores distintos -se normalizan a '' antes de agrupar para que no
    # aparezcan como dos grupos separados en el modal de corrección masiva.
    # Incluye tanto `error` (bloqueante) como `advertencia` (no bloqueante,
    # ver MapeoColumna.estrategia_invalido='aceptar') para que el modal siga
    # mostrando -y permitiendo corregir- los valores fuera de catálogo que ya
    # se aceptaron, aunque no bloqueen más la fila.
    conteos = (
        CeldaBronce.objects.filter(fila__carga=carga, fila__hoja=hoja, columna=columna)
        .filter(models.Q(error__isnull=False) | models.Q(advertencia__isnull=False))
        .annotate(valor_norm=Coalesce("valor", models.Value(""), output_field=models.TextField()))
        .values("valor_norm")
        .annotate(
            total=models.Count("id"),
            mensaje=models.Max("error"),
            mensaje_advertencia=models.Max("advertencia"),
            bloqueante=models.Max(
                models.Case(models.When(error__isnull=False, then=1), default=0, output_field=models.IntegerField())
            ),
        )
        .order_by("-total")
    )
    return JsonResponse(
        {
            "valores": [
                {
                    "valor": c["valor_norm"],
                    "total": c["total"],
                    "mensaje": c["mensaje"] or c["mensaje_advertencia"],
                    "bloqueante": bool(c["bloqueante"]),
                    "sugerencia": _sugerir_valor_catalogo(c["valor_norm"], opciones_catalogo),
                }
                for c in conteos
            ],
        },
        json_dumps_params={"ensure_ascii": False},
    )


@csrf_exempt
@requiere_nivel("reportador")
def corregir_columna_bronce_masivo(request, fuente_id, carga_id):
    """Corrige de una sola vez todas las celdas con error de una columna que
    comparten el mismo valor inválido -mismo mecanismo que `editar_celda_bronce`
    (marca `editado=True`, limpia el error, re-valida/promueve toda la carga),
    pero en bloque en vez de una celda a la vez."""
    if request.method != "PATCH":
        return JsonResponse({"error": "Método no permitido"}, status=405)
    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    try:
        body = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "JSON inválido"}, status=400)

    hoja = (body.get("hoja") or "").strip()
    columna = (body.get("columna") or "").strip()
    valor_anterior = body.get("valor_anterior")
    valor_nuevo = body.get("valor_nuevo")
    if not hoja or not columna or valor_nuevo is None:
        return JsonResponse({"error": "Faltan 'hoja', 'columna' o 'valor_nuevo'."}, status=400)

    # Alcanza tanto `error` (bloqueante) como `advertencia` (no bloqueante,
    # valor fuera de catálogo ya aceptado vía `estrategia_invalido`): el
    # modal de corrección masiva deja corregir ambos por igual.
    celdas = CeldaBronce.objects.filter(fila__carga=carga, fila__hoja=hoja, columna=columna).filter(
        models.Q(error__isnull=False) | models.Q(advertencia__isnull=False)
    )
    if valor_anterior:
        celdas = celdas.filter(valor=valor_anterior)
    else:
        # El modal agrupa NULL y '' bajo el mismo "(vacío)" -ver
        # `valores_invalidos_columna_bronce`-, así que la corrección debe
        # alcanzar ambos, no solo las celdas con '' literal.
        celdas = celdas.filter(models.Q(valor__isnull=True) | models.Q(valor=""))
    # Atómico junto con `_validar_y_promover_bronce` -esta última recalcula y
    # cachea `errores_por_columna` (ver `_escribir_errores_en_celdas`), que es
    # lo que alimenta la card "⚠ Validación N" de BronceTable.tsx-: sin la
    # transacción, una excepción a mitad de camino podía dejar las celdas ya
    # corregidas pero el caché del conteo desactualizado (card con errores
    # viejos aunque la celda ya no los tenga).
    with transaction.atomic():
        total = celdas.update(valor=str(valor_nuevo), error=None, advertencia=None, editado=True)
        resultado = _validar_y_promover_bronce(carga)
    return JsonResponse(
        {"ok": True, "total_corregidas": total, "resumen": resultado}, json_dumps_params={"ensure_ascii": False},
    )


@csrf_exempt
@requiere_nivel("reportador")
def remapear_columna_regex_bronce(request, fuente_id, carga_id):
    """Cambia el origen de un campo ya mapeado a OTRA columna del archivo,
    extrayendo el valor con una expresión regular -ej. "nombre_unidad_muestreo"
    viene vacío pero el nombre está embebido en "codigo_metadato"
    ("ECOPETROL_COS_Bosque_galeria_Yurumi_01" → "Yurumi"). Borra el mapeo
    directo anterior de este campo (si existía, de cualquier columna origen)
    y crea uno nuevo con `transformacion='regex'` desde la columna elegida.
    No corre el pipeline de validación/promoción acá -el frontend ya dispara
    `procesarBronce`/polling después de llamar este endpoint, igual que hace
    tras `postMapeo` (`handleMapearColumna` en `EtlUploadBronce.tsx`)-."""
    if request.method != "POST":
        return JsonResponse({"error": "Método no permitido"}, status=405)
    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    try:
        body = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "JSON inválido"}, status=400)

    hoja = (body.get("hoja") or "").strip()
    modelo_destino = (body.get("modelo_destino") or "").strip()
    campo_destino = (body.get("campo_destino") or "").strip()
    columna_origen = (body.get("columna_origen") or "").strip()
    regex_patron = (body.get("regex_patron") or "").strip()
    regex_patrones_alternativos = [p.strip() for p in (body.get("regex_patrones_alternativos") or []) if p and p.strip()]
    if not all([hoja, modelo_destino, campo_destino, columna_origen, regex_patron]):
        return JsonResponse({"error": "Faltan 'hoja', 'modelo_destino', 'campo_destino', 'columna_origen' o 'regex_patron'."}, status=400)

    for patron in [regex_patron, *regex_patrones_alternativos]:
        try:
            re.compile(patron)
        except re.error as err:
            return JsonResponse({"error": f"Regex inválida ({patron}): {err}"}, status=400)

    carga.mapeos.filter(hoja=hoja, modelo_destino=modelo_destino, campo_destino=campo_destino).delete()
    MapeoColumna.objects.create(
        carga=carga, hoja=hoja, columna_origen=columna_origen,
        modelo_destino=modelo_destino, campo_destino=campo_destino,
        transformacion="regex", regex_patron=regex_patron,
        regex_patrones_alternativos=regex_patrones_alternativos,
    )
    return JsonResponse({"ok": True})


@csrf_exempt
@requiere_nivel("reportador")
def cambiar_estrategia_invalido_columna_bronce(request, fuente_id, carga_id):
    """Cambia `MapeoColumna.estrategia_invalido` ('bloquear'/'aceptar') de la
    columna indicada -ver el campo en `app/models/datos.py` y la rama
    `fuera_de_vocabulario` de `_validar_columna`- y revalida/promueve toda la
    carga, igual patrón que `corregir_columna_bronce_masivo`: con 'aceptar',
    las filas con un valor fuera de catálogo en esta columna dejan de
    bloquearse (pasan de `celda.error` a `celda.advertencia`) y se promueven
    con el valor crudo tal cual vino del archivo."""
    if request.method != "PATCH":
        return JsonResponse({"error": "Método no permitido"}, status=405)
    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    try:
        body = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "JSON inválido"}, status=400)

    hoja = (body.get("hoja") or "").strip()
    columna = (body.get("columna") or "").strip()
    estrategia_invalido = (body.get("estrategia_invalido") or "").strip()
    if not hoja or not columna:
        return JsonResponse({"error": "Faltan 'hoja' o 'columna'."}, status=400)
    if estrategia_invalido not in dict(MapeoColumna.ESTRATEGIA_INVALIDO_CHOICES):
        return JsonResponse({"error": f"estrategia_invalido inválido: {estrategia_invalido!r}"}, status=400)

    actualizados = carga.mapeos.filter(hoja=hoja, columna_origen=columna).update(
        estrategia_invalido=estrategia_invalido,
    )
    if not actualizados:
        return JsonResponse({"error": f'La columna "{columna}" no tiene un mapeo guardado todavía.'}, status=404)

    with transaction.atomic():
        resultado = _validar_y_promover_bronce(carga)
    return JsonResponse({"ok": True, "resumen": resultado}, json_dumps_params={"ensure_ascii": False})


@csrf_exempt
@requiere_nivel("reportador")
def editar_celda_bronce(request, fuente_id, carga_id):
    """Corrige el valor de UNA celda bronce (`{hoja, fila_idx, columna,
    valor}`), limpia su error, y re-corre validación/promoción de bronce
    para TODA la carga -a los volúmenes actuales, revalidar todo en vez de
    solo la hoja/fila tocada es aceptable y evita mantener un camino de
    validación "de una celda sola" aparte del que ya existe-. Si la fila
    queda sin errores, se promueve en el mismo paso y la respuesta ya
    refleja `estado=\"promovido\"`.

    La corrección se escribe en `CeldaBronce.valor` con `editado=True`;
    `_validar_y_promover_bronce` sobreescribe con ese valor el DataFrame
    leído del archivo original antes de validar (ver
    `_aplicar_ediciones_bronce`), así que la corrección sí se tiene en
    cuenta en la revalidación, no solo en lo que se muestra en pantalla."""
    if request.method != "PATCH":
        return JsonResponse({"error": "Método no permitido"}, status=405)
    try:
        carga = CargaArchivo.objects.get(pk=carga_id, fuente_id=fuente_id)
    except CargaArchivo.DoesNotExist:
        return JsonResponse({"error": "Carga no encontrada"}, status=404)

    try:
        body = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "JSON inválido"}, status=400)

    hoja = (body.get("hoja") or "").strip()
    columna = (body.get("columna") or "").strip()
    fila_idx = body.get("fila_idx")
    valor = body.get("valor")
    if not hoja or not columna or fila_idx is None:
        return JsonResponse({"error": "Faltan 'hoja', 'fila_idx' o 'columna'."}, status=400)

    try:
        fila = FilaBronce.objects.get(carga=carga, hoja=hoja, fila_idx=int(fila_idx))
    except (FilaBronce.DoesNotExist, ValueError, TypeError):
        return JsonResponse({"error": "Fila bronce no encontrada."}, status=404)

    # Atómico junto con `_validar_y_promover_bronce` -mismo criterio que
    # `corregir_columna_bronce_masivo`, ver comentario ahí-.
    with transaction.atomic():
        celda, _creada = CeldaBronce.objects.get_or_create(fila=fila, columna=columna)
        celda.valor = None if valor is None else str(valor)
        celda.error = None
        celda.advertencia = None
        celda.editado = True
        celda.save(update_fields=["valor", "error", "advertencia", "editado"])

        resultado = _validar_y_promover_bronce(carga)
    fila.refresh_from_db()
    return JsonResponse({
        "ok": True,
        "fila": {
            "fila_idx": fila.fila_idx,
            "estado": fila.estado,
            "celdas": {c.columna: {"valor": c.valor, "error": c.error, "advertencia": c.advertencia} for c in fila.celdas.all()},
        },
        "resumen": resultado,
    }, json_dumps_params={"ensure_ascii": False})


def plantilla_vacia(request):
    """Plantilla de Excel para reportar datos: una hoja por metodología
    (Unidad Muestreo-Experimental, Flujos CO2/CH4, MOM, COS, Biomasa) con
    solo los encabezados -sin filas-, más la hoja "Diccionario de datos" con
    la descripción de cada atributo. Las columnas salen de
    `_columnas_de_vista`/`_VISTAS_DESNORMALIZADAS`, la misma definición que
    usa el resto del ETL (`exportar_carga`, el wizard), así que la plantilla
    queda sincronizada con el modelo de datos real sin mantenimiento aparte:
    si un campo se agrega/renombra/cambia de tipo en Django, la próxima
    descarga ya sale actualizada.

    Acepta `?metodologia=<key>` (ej. "flujos", "biomasa") para descargar solo
    las hojas de esa metodología en vez de todas juntas."""
    metodologia = request.GET.get("metodologia") or None
    hojas = _hojas_plantilla_vacia(metodologia=metodologia)
    if not hojas:
        return JsonResponse({"error": "Metodología desconocida o sin plantilla propia."}, status=404)

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        for nombre_hoja, df, columnas in hojas:
            df.to_excel(writer, sheet_name=nombre_hoja, index=False)
            _colorear_encabezados(writer.sheets[nombre_hoja], columnas)
        _agregar_hoja_diccionario_datos(writer, hojas)

    buffer.seek(0)
    response = HttpResponse(
        buffer.read(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    nombre_archivo = f"plantilla_{metodologia}.xlsx" if metodologia else "plantilla_colflux.xlsx"
    response["Content-Disposition"] = f'attachment; filename="{nombre_archivo}"'
    return response


def plantilla_detalle(request):
    """Mismo contenido que la hoja "Diccionario de datos" de `plantilla_vacia`
    (una fila por columna real de cada hoja de la plantilla, con su
    descripción y el modelo/campo de donde sale), pero como JSON agrupado por
    hoja, para mostrarlo en una vista de detalle sin tener que descargar el
    Excel. Reutiliza `_hojas_plantilla_vacia`/`_dataframe_diccionario_datos`,
    así que queda sincronizado con la plantilla descargable sin mantenimiento
    aparte.

    Acepta `?metodologia=<key>` igual que `plantilla_vacia`, para mostrar
    solo las hojas de esa metodología."""
    metodologia = request.GET.get("metodologia") or None
    hojas = _hojas_plantilla_vacia(metodologia=metodologia)
    df, colores = _dataframe_diccionario_datos(hojas)

    resultado = []
    for nombre_hoja, _df, _columnas in hojas:
        filas_hoja = df[df["Pestaña"] == nombre_hoja]
        atributos = [
            {
                "campo": fila["Campo"],
                "tipoDato": fila["Tipo de dato"],
                "descripcion": fila["Descripción"],
                "entidadAtributo": fila["Entidad.atributo (Modelo de Datos COLFLUX)"],
                "valoresPermitidos": fila["Valores permitidos (si aplica)"],
                "color": colores[idx],
            }
            for idx, fila in zip(filas_hoja.index, filas_hoja.to_dict("records"))
        ]
        resultado.append({"hoja": nombre_hoja, "atributos": atributos})

    return JsonResponse({"hojas": resultado})
