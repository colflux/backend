"""Verificación de Cloudflare Turnstile (CAPTCHA) en los formularios públicos de auth.

Recomendación de la DTI: protección contra accesos automatizados en el
inicio de sesión, el registro y la recuperación de contraseña.

Cómo funciona:
1. El frontend muestra el widget de Turnstile y envía el token que este
   genera en el campo ``captcha`` del cuerpo de la petición.
2. Aquí se valida ese token contra la API ``siteverify`` de Cloudflare con
   la clave secreta (``TURNSTILE_SECRET_KEY``). El widget por sí solo no
   protege nada: sin esta validación en el servidor, un bot puede mandar
   cualquier texto como token.
3. Si la validación falla, la vista responde 400 y no procesa la petición.

Sin ``TURNSTILE_SECRET_KEY`` (desarrollo local, laboratorio sin claves) la
verificación queda apagada y todo funciona como antes.

Si Cloudflare no responde, la petición se rechaza (falla cerrada): es
preferible que un inicio de sesión tenga que reintentarse a dejar pasar
bots mientras el servicio de verificación no está disponible.
"""

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings

logger = logging.getLogger(__name__)

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
TIMEOUT_SEGUNDOS = 8
LARGO_MAXIMO_TOKEN = 2048  # límite documentado por Cloudflare

MSG_FALTA = "Completa la verificación de seguridad."
MSG_INVALIDO = "La verificación de seguridad no es válida o ya expiró. Inténtalo de nuevo."
MSG_SIN_SERVICIO = "No pudimos comprobar la verificación de seguridad. Inténtalo de nuevo en un momento."


def captcha_activo() -> bool:
    return bool(getattr(settings, "TURNSTILE_SECRET_KEY", ""))


def _consultar_cloudflare(datos: dict) -> dict:
    cuerpo = urllib.parse.urlencode(datos).encode()
    peticion = urllib.request.Request(SITEVERIFY_URL, data=cuerpo, method="POST")
    with urllib.request.urlopen(peticion, timeout=TIMEOUT_SEGUNDOS) as respuesta:
        return json.load(respuesta)


def verificar_captcha(request, accion: str) -> str | None:
    """Valida el token de Turnstile de la petición.

    Devuelve ``None`` si pasa (o si el CAPTCHA está apagado) y, si no, el
    mensaje de error que la vista debe devolver al usuario.
    """
    if not captcha_activo():
        return None

    token = request.data.get("captcha")
    token = token.strip() if isinstance(token, str) else ""
    if not token or len(token) > LARGO_MAXIMO_TOKEN:
        return MSG_FALTA

    datos = {"secret": settings.TURNSTILE_SECRET_KEY, "response": token}
    ip = request.META.get("HTTP_X_REAL_IP")
    if ip:
        datos["remoteip"] = ip

    try:
        resultado = _consultar_cloudflare(datos)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        logger.warning("CAPTCHA %s: no se pudo consultar Cloudflare (%s)", accion, exc)
        return MSG_SIN_SERVICIO

    if not resultado.get("success"):
        logger.info("CAPTCHA %s rechazado: %s", accion, resultado.get("error-codes"))
        return MSG_INVALIDO

    hostnames = getattr(settings, "TURNSTILE_HOSTNAMES", [])
    if hostnames and resultado.get("hostname") not in hostnames:
        logger.info("CAPTCHA %s rechazado: hostname %s no permitido", accion, resultado.get("hostname"))
        return MSG_INVALIDO

    return None
