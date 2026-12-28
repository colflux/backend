"""Pruebas del CAPTCHA (Cloudflare Turnstile) en login, registro y recuperación.

Son SimpleTestCase: no tocan la base de datos. La llamada a Cloudflare se
reemplaza por un mock, así que tampoco necesitan red.

Correr:  python manage.py test app.tests.test_captcha
"""

from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory

from app.api.auth import captcha
from app.api.auth.views import ForgotPasswordView, LoginView, RegistroView

SECRETO = "1x0000000000000000000000000000000AA"
CONSULTA = "app.api.auth.captcha._consultar_cloudflare"


class PeticionFalsa:
    def __init__(self, data, meta=None):
        self.data = data
        self.META = meta or {}


class VerificarCaptchaTests(SimpleTestCase):
    @override_settings(TURNSTILE_SECRET_KEY="")
    def test_apagado_sin_clave_no_consulta(self):
        with mock.patch(CONSULTA) as consulta:
            self.assertIsNone(captcha.verificar_captcha(PeticionFalsa({}), "login"))
        consulta.assert_not_called()

    @override_settings(TURNSTILE_SECRET_KEY=SECRETO)
    def test_falta_token(self):
        with mock.patch(CONSULTA) as consulta:
            self.assertEqual(captcha.verificar_captcha(PeticionFalsa({}), "login"), captcha.MSG_FALTA)
            self.assertEqual(captcha.verificar_captcha(PeticionFalsa({"captcha": 123}), "login"), captcha.MSG_FALTA)
            self.assertEqual(
                captcha.verificar_captcha(PeticionFalsa({"captcha": "x" * 2049}), "login"), captcha.MSG_FALTA
            )
        consulta.assert_not_called()

    @override_settings(TURNSTILE_SECRET_KEY=SECRETO)
    def test_token_valido_envia_secreto_token_e_ip(self):
        with mock.patch(CONSULTA, return_value={"success": True, "hostname": "colflux.com"}) as consulta:
            r = captcha.verificar_captcha(PeticionFalsa({"captcha": " tok "}, {"HTTP_X_REAL_IP": "1.2.3.4"}), "login")
        self.assertIsNone(r)
        consulta.assert_called_once_with({"secret": SECRETO, "response": "tok", "remoteip": "1.2.3.4"})

    @override_settings(TURNSTILE_SECRET_KEY=SECRETO)
    def test_token_rechazado(self):
        with mock.patch(CONSULTA, return_value={"success": False, "error-codes": ["timeout-or-duplicate"]}):
            r = captcha.verificar_captcha(PeticionFalsa({"captcha": "tok"}), "login")
        self.assertEqual(r, captcha.MSG_INVALIDO)

    @override_settings(TURNSTILE_SECRET_KEY=SECRETO)
    def test_cloudflare_no_responde_rechaza(self):
        with mock.patch(CONSULTA, side_effect=TimeoutError("lento")):
            r = captcha.verificar_captcha(PeticionFalsa({"captcha": "tok"}), "login")
        self.assertEqual(r, captcha.MSG_SIN_SERVICIO)

    @override_settings(TURNSTILE_SECRET_KEY=SECRETO, TURNSTILE_HOSTNAMES=["colflux.com"])
    def test_hostname_no_permitido(self):
        with mock.patch(CONSULTA, return_value={"success": True, "hostname": "otro.com"}):
            self.assertEqual(captcha.verificar_captcha(PeticionFalsa({"captcha": "t"}), "login"), captcha.MSG_INVALIDO)
        with mock.patch(CONSULTA, return_value={"success": True, "hostname": "colflux.com"}):
            self.assertIsNone(captcha.verificar_captcha(PeticionFalsa({"captcha": "t"}), "login"))


@override_settings(TURNSTILE_SECRET_KEY=SECRETO)
class VistasExigenCaptchaTests(SimpleTestCase):
    """Sin token válido, las tres vistas responden 400 antes de tocar la base."""

    def setUp(self):
        cache.clear()  # los límites de 5/min usan la caché
        self.factory = APIRequestFactory()

    def _post(self, vista, ruta, datos):
        return vista.as_view()(self.factory.post(ruta, datos, format="json"))

    def test_login_sin_captcha(self):
        r = self._post(LoginView, "/api/auth/login/", {"correo": "a@b.co", "password": "x"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data["error"], captcha.MSG_FALTA)

    def test_registro_sin_captcha(self):
        r = self._post(RegistroView, "/api/auth/registro/", {"nombre": "A", "correo": "a@b.co", "password": "x"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data["error"], captcha.MSG_FALTA)

    def test_olvide_sin_captcha(self):
        r = self._post(ForgotPasswordView, "/api/auth/forgot-password/", {"correo": "a@b.co"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data["error"], captcha.MSG_FALTA)

    def test_login_captcha_rechazado(self):
        with mock.patch(CONSULTA, return_value={"success": False, "error-codes": ["invalid-input-response"]}):
            r = self._post(LoginView, "/api/auth/login/", {"correo": "a@b.co", "password": "x", "captcha": "malo"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data["error"], captcha.MSG_INVALIDO)
