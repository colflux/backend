import os
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-only-secret-key")
DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"
ALLOWED_HOSTS = os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,0.0.0.0").split(",")

# URL pública del frontend React (colflux/frontend) — a donde apunta este
# backend cuando redirige/enlaza hacia la app, ya que el backend dejó de
# servir UI propia (ver retiro de docs/pages).
FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://localhost:3000")

# Versión del backend, mostrada en la página raíz ("/") junto al enlace al
# frontend. Se bumpea a mano en cada release, igual que el VERSION del
# prototipo en docs/assets/js/layout.js.
BACKEND_VERSION = "1.3.0"

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.gis",
    "app",
    "corsheaders",
    "rest_framework",
    "rest_framework.authtoken",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "colflux.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "colflux.wsgi.application"

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL no está seteada. Este proyecto usa Postgres vía Docker "
        "(ver docker-compose.yml) — no hay fallback a sqlite."
    )

from urllib.parse import unquote, urlparse

db = urlparse(DATABASE_URL)
DATABASES = {
    "default": {
        "ENGINE": "django.contrib.gis.db.backends.postgis",
        "NAME": db.path.lstrip("/"),
        "USER": unquote(db.username) if db.username else db.username,
        "PASSWORD": unquote(db.password) if db.password else db.password,
        "HOST": db.hostname,
        "PORT": db.port or 5432,
        "OPTIONS": {"sslmode": "require"},
        # La base es RDS remota: sin esto, Django abre y cierra una conexión
        # nueva (con handshake TLS) en CADA request -~1.5s solo de conexión,
        # medido, muy por encima del ~0.1s que tarda la query en sí- en vez de
        # reusar la conexión del worker. CONN_HEALTH_CHECKS valida que la
        # conexión reusada siga viva antes de usarla.
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "es-co"
TIME_ZONE = "America/Bogota"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ── CORS ──────────────────────────────────────────────────────────────────────
CORS_ALLOW_ALL_ORIGINS = True  # el prototipo en docs consume esta API desde otro origen

# ── Email (recuperación de contraseña, etc.) ─────────────────────────────────
# En local, sin EMAIL_HOST_USER configurado, cae al backend de consola (imprime
# el correo en el log en vez de enviarlo) para no requerir credenciales SMTP
# para desarrollar. En producción, .env trae las credenciales SMTP reales
# (por ahora, Gmail con contraseña de aplicación — ver .env.example).
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_BACKEND = os.environ.get(
    "EMAIL_BACKEND",
    "django.core.mail.backends.smtp.EmailBackend" if EMAIL_HOST_USER else "django.core.mail.backends.console.EmailBackend",
)
EMAIL_HOST = os.environ.get("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "1") == "1"
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "COLFLUX <colflux.plataforma@gmail.com>")

# ── CAPTCHA (Cloudflare Turnstile) ─────────────────────────────────────────────
# Protege login, registro y recuperación de contraseña contra bots (ver
# app/api/auth/captcha.py). Vacío = verificación apagada (desarrollo local).
# TURNSTILE_HOSTNAMES (opcional, separados por coma): si se define, solo se
# aceptan tokens emitidos en esos dominios.
TURNSTILE_SECRET_KEY = os.environ.get("TURNSTILE_SECRET_KEY", "")
TURNSTILE_HOSTNAMES = [h.strip() for h in os.environ.get("TURNSTILE_HOSTNAMES", "").split(",") if h.strip()]

# ── DRF ───────────────────────────────────────────────────────────────────────
REST_FRAMEWORK = {
    # Limita fuerza bruta / abuso en los endpoints públicos de auth; el resto de
    # la API sigue sin throttling global, consistente con AllowAny en DataPortalModelViewSet.
    "DEFAULT_THROTTLE_RATES": {
        "login": "5/min",
        "registro": "5/min",
        "forgot-password": "5/min",
        "reset-password": "10/min",
    },
}
