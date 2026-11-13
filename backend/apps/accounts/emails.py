import logging

from django.conf import settings
from django.core.mail import EmailMessage

from .tokens import email_verification_token, encode_uid, password_reset_token

logger = logging.getLogger(__name__)


def _site_name() -> str:
    """Part 4 made the website name admin-configurable
    (apps/configuration/models.py's SiteConfiguration) — this is the
    first of what should eventually be every user-facing string that
    used to read the static SITE_NAME env var. Falls back to
    settings.SITE_NAME on any failure (e.g. called before the
    configuration app's migration has run) since a subject line
    shouldn't be why a verification email fails to send."""
    try:
        from apps.configuration.services import get_site_configuration

        return get_site_configuration().website_name or settings.SITE_NAME
    except Exception:
        return settings.SITE_NAME


def _frontend_link(path: str, **params) -> str:
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return f"{settings.FRONTEND_URL.rstrip('/')}{path}?{query}"


def _send(user, *, subject: str, body: str) -> bool:
    """Sends one account email through the admin-configured SMTP
    settings (apps.configuration's Email Settings), falling back to the
    environment-configured backend until an admin has saved a host —
    see get_email_delivery.

    Never raises. A mail-server failure must not turn into a 500:
    registration has already created the account (the user can ask for
    a new link), and — more importantly — forgot-password and
    resend-verification deliberately answer identically whether or not
    the address is registered, to stop them being used to enumerate
    accounts. If a send failure surfaced as an error only for addresses
    that exist, it would hand that enumeration back. The failure is
    logged for operators instead; returns whether the email was sent."""
    try:
        from apps.configuration.services import get_email_delivery

        connection, from_email, reply_to = get_email_delivery()
        EmailMessage(
            subject=subject, body=body, from_email=from_email, to=[user.email],
            reply_to=reply_to, connection=connection,
        ).send()
        return True
    except Exception:  # noqa: BLE001 — smtplib/socket/ValueError all mean the same here: not sent
        logger.exception("Could not send %r email to user id %s.", subject, user.pk)
        return False


def send_verification_email(user) -> bool:
    uid = encode_uid(user.pk)
    token = email_verification_token.make_token(user)
    link = _frontend_link("/verify-email", uid=uid, token=token)

    return _send(
        user,
        subject=f"Verify your {_site_name()} email",
        body=(
            f"Hi {user.username},\n\n"
            f"Confirm your email address to activate your account:\n{link}\n\n"
            f"If you didn't create this account, you can ignore this email."
        ),
    )


def send_password_reset_email(user) -> bool:
    uid = encode_uid(user.pk)
    token = password_reset_token.make_token(user)
    link = _frontend_link("/reset-password", uid=uid, token=token)

    return _send(
        user,
        subject=f"Reset your {_site_name()} password",
        body=(
            f"Hi {user.username},\n\n"
            f"Use this link to set a new password (valid for a limited time):\n{link}\n\n"
            f"If you didn't request this, you can ignore this email — your "
            f"password won't change."
        ),
    )