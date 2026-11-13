"""
Cached read path for every configuration singleton. A settings row is
read on nearly every request (site branding on every page, feature
flags gating registration, SEO tags on every response) but written
rarely (an admin saving a form) — caching the read and invalidating on
write is the right trade-off, not caching at all would mean a database
round trip per request for values that almost never change.

Cache invalidation is signal-driven (signals.py posts a `cache.delete`
on every save of these models) rather than this module owning both
directions itself, so any future write path — Django admin, a
management command, the eventual admin-panel API — gets correct
invalidation for free without having to remember to call these
functions' invalidate step. CONFIG_CACHE_TTL below is a safety net on
top of that, not the primary invalidation mechanism: signal delivery
is in-process, but every environment that matters (production, and
development whenever REDIS_URL is set — see config/settings/*.py's
CACHES blocks) shares one Redis cache across all workers/processes, so
a save in one worker correctly invalidates the read in every other
worker. The TTL only matters if a row is ever changed through a path
that bypasses .save() (bulk .update(), a direct SQL write) — for a
SingletonModel with exactly one row, that shouldn't come up, but
letting a stale cache entry self-heal within the hour costs nothing.
"""

from email.utils import formataddr

from django.conf import settings
from django.core import mail
from django.core.cache import cache

from .models import (
    EmailConfiguration,
    FeatureFlags,
    PaymentConfiguration,
    SEOConfiguration,
    SiteConfiguration,
    StorageConfiguration,
)

CONFIG_CACHE_TTL = 3600  # seconds; see module docstring

CACHE_KEYS = {
    SiteConfiguration: "configuration:site",
    SEOConfiguration: "configuration:seo",
    StorageConfiguration: "configuration:storage",
    EmailConfiguration: "configuration:email",
    PaymentConfiguration: "configuration:payment",
    FeatureFlags: "configuration:feature_flags",
}


def _get_cached(model):
    key = CACHE_KEYS[model]
    instance = cache.get(key)
    if instance is None:
        instance = model.load()
        cache.set(key, instance, CONFIG_CACHE_TTL)
    return instance


def invalidate(model):
    """Called by signals.py on every save — also exported so tests
    (and any future management command that writes these rows
    directly) can force a fresh read without waiting on TTL."""
    cache.delete(CACHE_KEYS[model])


def get_site_configuration() -> SiteConfiguration:
    return _get_cached(SiteConfiguration)


def get_seo_configuration() -> SEOConfiguration:
    return _get_cached(SEOConfiguration)


def get_storage_configuration() -> StorageConfiguration:
    return _get_cached(StorageConfiguration)


def get_email_configuration() -> EmailConfiguration:
    return _get_cached(EmailConfiguration)


SMTP_EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
SMTP_TIMEOUT_SECONDS = 10


def build_smtp_connection(config: EmailConfiguration, *, timeout: int = SMTP_TIMEOUT_SECONDS):
    """An SMTP connection built from the admin-saved EmailConfiguration.
    The one place that mapping exists — the admin "test connection" /
    "send test email" buttons and real outgoing mail both go through
    it, so what the test proves is exactly what real mail will use. The
    timeout matters for the second use: without one, an unreachable
    mail server would hang the request that triggered the email."""
    return mail.get_connection(
        backend=SMTP_EMAIL_BACKEND,
        host=config.smtp_host,
        port=config.smtp_port,
        username=config.smtp_username or None,
        password=config.smtp_password or None,
        use_tls=config.use_tls,
        use_ssl=config.use_ssl,
        timeout=timeout,
    )


def format_sender(config: EmailConfiguration) -> str:
    """'Display Name <address>' from the saved sender fields; empty when
    no sender address has been saved."""
    if not config.sender_email:
        return ""
    return formataddr((config.sender_name, config.sender_email)) if config.sender_name else config.sender_email


def get_email_delivery():
    """(connection, from_email, reply_to) for sending a real outgoing
    email.

    If an admin has saved an SMTP host in Email Settings, mail goes out
    through it, from the configured sender. Until then it returns
    (None, DEFAULT_FROM_EMAIL, None): no explicit connection, so Django
    uses the environment-configured EMAIL_BACKEND (console in
    development, SMTP from env vars in production) exactly as before.
    Before this existed the Email Settings page saved values that
    nothing ever read — only its own "test" button did — so changing
    the SMTP server there had no effect on a single real email."""
    config = get_email_configuration()
    if not config.smtp_host:
        return None, settings.DEFAULT_FROM_EMAIL, None
    return (
        build_smtp_connection(config),
        format_sender(config) or settings.DEFAULT_FROM_EMAIL,
        [config.reply_email] if config.reply_email else None,
    )


def get_payment_configuration() -> PaymentConfiguration:
    return _get_cached(PaymentConfiguration)


def get_feature_flags() -> FeatureFlags:
    return _get_cached(FeatureFlags)


def get_pricing_currency() -> str:
    """The one currency prices are quoted and charged in — what the
    catalog shows next to a package price, what the public config
    publishes, and what a project's price snapshot is created with. A
    single read of PaymentConfiguration.default_currency, so none of
    those can disagree with each other or with what Razorpay is asked
    to charge."""
    return get_payment_configuration().default_currency or "INR"