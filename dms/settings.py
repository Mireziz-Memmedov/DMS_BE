from pathlib import Path
import os
from dotenv import load_dotenv
import cloudinary
from datetime import timedelta
from django.core.exceptions import ImproperlyConfigured

load_dotenv()

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/6.1/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY or not SECRET_KEY.strip():
    raise ImproperlyConfigured("SECRET_KEY environment variable is required.")
# OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = False

ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv(
        "DJANGO_ALLOWED_HOSTS",
        "dms-be-fr6n.onrender.com,localhost,127.0.0.1",
    ).split(",")
    if host.strip()
]

CSRF_TRUSTED_ORIGINS = [
    "http://127.0.0.1:8000",
    "http://localhost:8000",
    "https://localhost:8000",
]


# Application definition

INSTALLED_APPS = [
    "daphne",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",
    "cloudinary",
    "cloudinary_storage",
    "channels",
    "users",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

CORS_ALLOWED_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.getenv(
        "CORS_ALLOWED_ORIGINS",
        "https://mireziz-memmedov.github.io,"
        "https://localhost,capacitor://localhost",
    ).split(",")
    if origin.strip()
]

ROOT_URLCONF = "dms.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "dms.wsgi.application"
ASGI_APPLICATION = "dms.asgi.application"


# Database
# https://docs.djangoproject.com/en/6.1/ref/settings/#databases


DB_POOL = {"min_size": 0, "max_size": 4, "timeout": 10, "max_idle": 60, "max_waiting": 32}
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("PGDATABASE"),
        "USER": os.getenv("PGUSER"),
        "HOST": os.getenv("PGHOST"),
        "PASSWORD": os.getenv("PGPASSWORD"),
        "PORT": os.getenv("PGPORT"),
        "CONN_HEALTH_CHECKS": True,
        "DISABLE_SERVER_SIDE_CURSORS": True,
        "OPTIONS": {
            "pool": DB_POOL,
            "sslmode": os.getenv("PGSSLMODE") if os.getenv("PGSSLMODE") in ("verify-full","verify-ca") else "require",
            "channel_binding": os.getenv("PGCHANNELBINDING") or "prefer",
            "connect_timeout": 8,
            "application_name": "dms_asgi",
        },
    }
}

REST_FRAMEWORK = {
    "DEFAULT_THROTTLE_CLASSES": [
        "users.throttling.ResilientUserRateThrottle",
        "users.throttling.ResilientScopedRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {"user":"450/min","login":"10/min","refresh":"30/min"},
    "DEFAULT_RENDERER_CLASSES": ("rest_framework.renderers.JSONRenderer",),
    "DEFAULT_PARSER_CLASSES": (
        "users.session_auth.ObjectParser",
        "rest_framework.parsers.FormParser",
    ),
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "users.session_auth.SessionAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
}


# Password validation
# https://docs.djangoproject.com/en/6.1/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]


# Internationalization
# https://docs.djangoproject.com/en/6.1/topics/i18n/

LANGUAGE_CODE = "az"
TIME_ZONE = "Asia/Baku"

USE_I18N = True
USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/6.0/howto/static-files/

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"


# Email
# https://docs.djangoproject.com/en/6.1/topics/email/#topic-email-configuration

MAILERS = {
    "default": {
        "BACKEND": "django.core.mail.backends.console.EmailBackend",
    },
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

DEFAULT_FILE_STORAGE = "cloudinary_storage.storage.MediaCloudinaryStorage"

cloudinary.config(
    cloud_name=os.getenv("CLOUD_NAME"),
    api_key=os.getenv("CLOUDINARY_API_KEY"),
    api_secret=os.getenv("CLOUDINARY_API_SECRET"),
    secure=True,
)

AUTH_USER_MODEL = "users.User"

def _bounded_int(name, default, minimum=1, maximum=128):
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(value, maximum))


REDIS_URL = os.getenv("REDIS_URL")
# Optional split URLs preserve the REDIS_URL contract while allowing cache and
# Channels to be isolated later. Without them, both use independent bounded
# pools on the existing Redis service.
REDIS_CACHE_URL = os.getenv("REDIS_CACHE_URL") or REDIS_URL
REDIS_CHANNELS_URL = os.getenv("REDIS_CHANNELS_URL") or REDIS_URL
# Keep the default aggregate budget conservative for the existing Redis plan.
# Operators can raise these explicitly after checking maxclients and process
# count; the old defaults could allow 12 clients from one Daphne process.
REDIS_CACHE_MAX_CONNECTIONS = _bounded_int("REDIS_CACHE_MAX_CONNECTIONS", 2, maximum=32)
REDIS_CHANNELS_MAX_CONNECTIONS = _bounded_int("REDIS_CHANNELS_MAX_CONNECTIONS", 4, maximum=32)
REDIS_CACHE_BLOCKING_TIMEOUT = _bounded_int("REDIS_CACHE_BLOCKING_TIMEOUT", 1, maximum=30)
REDIS_CHANNELS_SOCKET_TIMEOUT = _bounded_int("REDIS_CHANNELS_SOCKET_TIMEOUT", 15, maximum=60)

if REDIS_CHANNELS_URL:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "dms.pools.QueuedChannelLayer",
            "CONFIG": {"hosts": [{"address": REDIS_CHANNELS_URL,
                                  "max_connections": REDIS_CHANNELS_MAX_CONNECTIONS,
                                  "socket_connect_timeout": 4,
                                  # Channels uses a 5-second blocking receive;
                                  # keep the client read timeout above it.
                                  "socket_timeout": REDIS_CHANNELS_SOCKET_TIMEOUT,
                                  "health_check_interval": 30}],
                       "prefix": "dms:channels", "group_expiry": 86400},
        },
    }
else:
    # Local/testing fallback. Production multi-worker delivery needs REDIS_URL.
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels.layers.InMemoryChannelLayer",
        },
    }

DATA_UPLOAD_MAX_MEMORY_SIZE = 256 * 1024
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
SIMPLE_JWT = {"ACCESS_TOKEN_LIFETIME": timedelta(minutes=10), "REFRESH_TOKEN_LIFETIME": timedelta(days=7)}
ALLOW_LEGACY_WS_QUERY = os.environ.get("DMS_LEGACY_WS_QUERY") == "1"

# The fallback is process-local and opens no Redis connection. It preserves a
# login rate limit during a Redis outage; it is not used for normal cache data.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "dms-default-fallback",
    },
    "throttle_fallback": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "dms-throttle-fallback",
        "OPTIONS": {"MAX_ENTRIES": 10000},
    },
}
if REDIS_CACHE_URL:
    CACHES["default"] = {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_CACHE_URL,
        "KEY_PREFIX": "dms",
        "OPTIONS": {
            "pool_class": "dms.pools.SharedCachePool",
            "max_connections": REDIS_CACHE_MAX_CONNECTIONS,
            "timeout": REDIS_CACHE_BLOCKING_TIMEOUT,
            "socket_connect_timeout": 4,
            "socket_timeout": 4,
            "health_check_interval": 30,
        },
    }
