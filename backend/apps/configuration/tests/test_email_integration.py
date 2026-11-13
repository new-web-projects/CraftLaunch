import smtplib
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.mail.backends.locmem import EmailBackend as LocmemEmailBackend
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.emails import send_password_reset_email, send_verification_email
from apps.configuration.models import EmailConfiguration, SiteConfiguration

User = get_user_model()


class DynamicSiteNameInEmailTests(TestCase):
    """Proves apps/accounts/emails.py actually reads the admin-configured
    website name (not just that it doesn't crash) — the concrete,
    testable version of Part 4's "no hardcoded branding" requirement."""

    def setUp(self):
        self.user = User.objects.create_user(
            username="emailtest", email="emailtest@example.com", password="Str0ng!Passw0rd",
            role="CUSTOMER", is_active=True,
        )

    def tearDown(self):
        # Django's TestCase rolls back the DB transaction between
        # tests but doesn't touch the cache — without this, a save()
        # here can leak its cached SiteConfiguration into whichever
        # test happens to run next. See ConfigurationCacheTests in
        # test_models.py for the same pattern.
        cache.clear()

    def test_email_uses_default_site_name_when_unconfigured(self):
        send_verification_email(self.user)
        self.assertIn("CraftLaunch", mail.outbox[0].subject)

    def test_email_uses_admin_configured_site_name(self):
        config = SiteConfiguration.load()
        config.website_name = "Acme Web Studio"
        config.save()

        send_verification_email(self.user)

        self.assertIn("Acme Web Studio", mail.outbox[0].subject)
        self.assertNotIn("CraftLaunch", mail.outbox[0].subject)


class AdminEmailSettingsAreUsedForRealEmailTests(TestCase):
    """Email Settings used to be decorative: the page saved an SMTP
    host/sender/reply-to that nothing read — only its own "test"
    button did — so changing the server there changed no real email."""

    def setUp(self):
        self.user = User.objects.create_user(
            username="smtpuser", email="smtpuser@example.com", password="Str0ng!Passw0rd",
            role="CUSTOMER", is_active=True,
        )

    def tearDown(self):
        cache.clear()

    def _configure_smtp(self, **overrides):
        config = EmailConfiguration.load()
        config.smtp_host = "smtp.admin-configured.test"
        config.smtp_port = 2525
        config.smtp_username = "mailer"
        config.smtp_password = "s3cret"
        config.sender_name = "Acme Studio"
        config.sender_email = "hello@acme.test"
        config.reply_email = "support@acme.test"
        config.use_tls = True
        config.use_ssl = False
        for key, value in overrides.items():
            setattr(config, key, value)
        config.save()

    def test_without_a_saved_host_mail_uses_the_environment_backend_and_default_sender(self):
        send_verification_email(self.user)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].from_email, settings.DEFAULT_FROM_EMAIL)
        self.assertEqual(mail.outbox[0].reply_to, [])

    def test_a_saved_host_is_used_with_the_configured_sender_and_reply_to(self):
        self._configure_smtp()
        fake_connection = LocmemEmailBackend()  # stands in for the SMTP connection; records into mail.outbox

        with patch("django.core.mail.get_connection", return_value=fake_connection) as get_connection:
            sent = send_verification_email(self.user)

        self.assertTrue(sent)
        kwargs = get_connection.call_args.kwargs
        self.assertEqual(kwargs["backend"], "django.core.mail.backends.smtp.EmailBackend")
        self.assertEqual(kwargs["host"], "smtp.admin-configured.test")
        self.assertEqual(kwargs["port"], 2525)
        self.assertEqual(kwargs["username"], "mailer")
        self.assertEqual(kwargs["password"], "s3cret")
        self.assertTrue(kwargs["use_tls"])
        self.assertFalse(kwargs["use_ssl"])
        self.assertEqual(kwargs["timeout"], 10)  # an unreachable server must not hang the request

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].from_email, "Acme Studio <hello@acme.test>")
        self.assertEqual(mail.outbox[0].reply_to, ["support@acme.test"])
        self.assertEqual(mail.outbox[0].to, ["smtpuser@example.com"])

    def test_password_reset_mail_also_uses_the_saved_host(self):
        self._configure_smtp()
        with patch("django.core.mail.get_connection", return_value=LocmemEmailBackend()) as get_connection:
            send_password_reset_email(self.user)
        self.assertEqual(get_connection.call_args.kwargs["host"], "smtp.admin-configured.test")
        self.assertEqual(mail.outbox[0].from_email, "Acme Studio <hello@acme.test>")

    def test_sender_without_a_display_name_is_just_the_address(self):
        self._configure_smtp(sender_name="")
        with patch("django.core.mail.get_connection", return_value=LocmemEmailBackend()):
            send_verification_email(self.user)
        self.assertEqual(mail.outbox[0].from_email, "hello@acme.test")

    def test_a_saved_host_with_no_sender_falls_back_to_the_default_sender(self):
        self._configure_smtp(sender_name="", sender_email="", reply_email="")
        with patch("django.core.mail.get_connection", return_value=LocmemEmailBackend()):
            send_verification_email(self.user)
        self.assertEqual(mail.outbox[0].from_email, settings.DEFAULT_FROM_EMAIL)

    def test_a_mail_server_failure_is_logged_not_raised(self):
        self._configure_smtp()
        with patch("django.core.mail.EmailMessage.send", side_effect=smtplib.SMTPException("server down")):
            with self.assertLogs("apps.accounts.emails", level="ERROR"):
                self.assertFalse(send_verification_email(self.user))
                self.assertFalse(send_password_reset_email(self.user))


class MailFailureDoesNotBreakOrLeakAccountFlowsTests(APITestCase):
    """forgot-password and resend-verification answer identically for
    every address so they can't be used to enumerate accounts — which
    only holds if a mail-server failure can't turn into an error that
    appears for registered addresses only."""

    def setUp(self):
        self.user = User.objects.create_user(
            username="leakcheck", email="leakcheck@example.com", password="Str0ng!Passw0rd",
            role="CUSTOMER", is_active=True, is_email_verified=False,
        )

    def _post_both(self, url_name):
        registered = self.client.post(reverse(url_name), {"email": "leakcheck@example.com"}, format="json")
        unregistered = self.client.post(reverse(url_name), {"email": "nobody@example.com"}, format="json")
        return registered, unregistered

    def test_forgot_password_answers_the_same_when_the_mail_server_is_down(self):
        with patch("django.core.mail.EmailMessage.send", side_effect=smtplib.SMTPException("down")):
            with self.assertLogs("apps.accounts.emails", level="ERROR"):  # logged for operators, once
                registered, unregistered = self._post_both("accounts:forgot-password")
        self.assertEqual(registered.status_code, status.HTTP_200_OK)
        self.assertEqual(unregistered.status_code, status.HTTP_200_OK)
        self.assertEqual(registered.data, unregistered.data)

    def test_resend_verification_answers_the_same_when_the_mail_server_is_down(self):
        with patch("django.core.mail.EmailMessage.send", side_effect=smtplib.SMTPException("down")):
            with self.assertLogs("apps.accounts.emails", level="ERROR"):
                registered, unregistered = self._post_both("accounts:resend-verification")
        self.assertEqual(registered.status_code, status.HTTP_200_OK)
        self.assertEqual(unregistered.status_code, status.HTTP_200_OK)
        self.assertEqual(registered.data, unregistered.data)

    def test_registration_still_succeeds_when_the_verification_email_cannot_be_sent(self):
        with patch("django.core.mail.EmailMessage.send", side_effect=smtplib.SMTPException("down")):
            with self.assertLogs("apps.accounts.emails", level="ERROR"):
                response = self.client.post(
                    reverse("accounts:register"),
                    {
                        "username": "newcomer", "email": "newcomer@example.com", "password": "Str0ng!Passw0rd",
                        "password_confirm": "Str0ng!Passw0rd", "role": "CUSTOMER",
                        "first_name": "New", "last_name": "Comer",
                    },
                    format="json",
                )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, getattr(response, "data", None))
        self.assertTrue(User.objects.filter(username="newcomer").exists())


class EmailSettingsValidationTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="emailadmin", email="emailadmin@example.com", password="Str0ng!Passw0rd",
            role="ADMIN", is_staff=True, is_active=True, is_email_verified=True,
        )
        self.client.force_authenticate(self.admin)

    def tearDown(self):
        cache.clear()

    def test_tls_and_ssl_together_are_rejected(self):
        response = self.client.patch(reverse("configuration:email"), {"use_tls": True, "use_ssl": True}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("use_ssl", response.data)

    def test_switching_from_tls_to_ssl_in_one_request_is_fine(self):
        response = self.client.patch(reverse("configuration:email"), {"use_tls": False, "use_ssl": True}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_ssl_alone_against_a_saved_tls_is_rejected(self):
        """Merged with the stored value: saving use_ssl=True while
        use_tls is still saved as True is the same invalid combination."""
        EmailConfiguration.objects.update_or_create(pk=1, defaults={"use_tls": True, "use_ssl": False})
        response = self.client.patch(reverse("configuration:email"), {"use_ssl": True}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_test_email_subject_uses_the_configured_site_name(self):
        config = SiteConfiguration.load()
        config.website_name = "Acme Web Studio"
        config.save()
        EmailConfiguration.objects.update_or_create(pk=1, defaults={"smtp_host": "smtp.example.com", "use_tls": True})

        with patch("django.core.mail.get_connection", return_value=LocmemEmailBackend()):
            response = self.client.post(reverse("configuration:email-test"), {"send_test_email": True}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIn("Acme Web Studio", mail.outbox[-1].subject)