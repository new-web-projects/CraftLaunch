"""
Production settings.

Every value that matters for security is required from the environment
with no fallback — a missing variable should crash the app at startup,
not silently run insecurely.

Run with: DJANGO_SETTINGS_MODULE=config.settings.production
"""

from .base import *  # noqa: F401,F403
from .base import BASE_DIR, MIDDLEWARE, env

SECRET_KEY = env("DJANGO_SECRET_KEY")

# See development.py's comment on this same setting. Left optional
# here too rather than hard-requiring it (which would break existing
# deployments the moment this app is added) — but a production
# environment that never sets this is relying on a key derived from
# SECRET_KEY, and losing that guarantee if SECRET_KEY is ever rotated
# is a real risk worth setting this explicitly to avoid. Generate one
# with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
CONFIGURATION_ENCRYPTION_KEY = env("CONFIGURATION_ENCRYPTION_KEY", default=None)

DEBUG = False

ALLOWED_HOSTS = env.list("DJANGO_ALLOWED_HOSTS")

DATABASES = {
    "default": env.db("DATABASE_URL"),
}
# Neon's pooled (PgBouncer) connection string is recommended here for
# serverless/many-worker deployments. PgBouncer's transaction pooling
# mode does not support Django's persistent connections, so keep this
# at 0 unless connecting directly to Neon (non-pooled).
DATABASES["default"]["CONN_MAX_AGE"] = env.int("DB_CONN_MAX_AGE", default=0)
DATABASES["default"]["DISABLE_SERVER_SIDE_CURSORS"] = env.bool(
    "DB_DISABLE_SERVER_SIDE_CURSORS", default=True
)

CORS_ALLOWED_ORIGINS = env.list("DJANGO_CORS_ALLOWED_ORIGINS")

SIMPLE_JWT["SIGNING_KEY"] = SIMPLE_JWT["SIGNING_KEY"] or SECRET_KEY

AUTH_COOKIE_SECURE = True

EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = env("EMAIL_HOST")
EMAIL_PORT = env.int("EMAIL_PORT", default=587)
EMAIL_HOST_USER = env("EMAIL_HOST_USER")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD")
EMAIL_USE_TLS = env.bool("EMAIL_USE_TLS", default=True)

# Required, not optional: with gunicorn running multiple worker
# processes (see deployment/docker/backend.Dockerfile, --workers 3),
# LocMemCache would give each worker its own throttle counter — a "5
# requests/min" limit would actually allow 15/min. Redis is one shared
# counter across all workers.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": env("REDIS_URL"),
    }
}

# ---------------------------------------------------------------------------
# Static files — WhiteNoise serves compressed, hashed assets directly from
# the app process so production doesn't need a separate static file host.
# ---------------------------------------------------------------------------

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

MIDDLEWARE = MIDDLEWARE  # inherited as-is from base (WhiteNoise already included)

# ---------------------------------------------------------------------------
# Security hardening
# ---------------------------------------------------------------------------

SECURE_SSL_REDIRECT = env.bool("DJANGO_SECURE_SSL_REDIRECT", default=True)
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"

SECURE_HSTS_SECONDS = env.int("DJANGO_HSTS_SECONDS", default=31536000)
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = env.bool("DJANGO_HSTS_PRELOAD", default=False)

# Set when running behind a reverse proxy (nginx, the deployment/ config
# in this repo) that terminates TLS and forwards this header.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# How many reverse proxies sit between the internet and this app. DRF's
# per-address throttles (the anonymous limit and the payment webhook's)
# identify a caller by X-Forwarded-For; the deployment's nginx *appends*
# the real client address to whatever the client sent, so with this
# unset a caller can dodge a throttle just by sending a different
# X-Forwarded-For on every request. With it set, DRF reads the address
# the nearest proxies added — the one a client can't forge. 1 matches
# deployment/nginx; raise it if another proxy or CDN sits in front.
REST_FRAMEWORK = {**REST_FRAMEWORK, "NUM_PROXIES": env.int("NUM_PROXIES", default=1)}