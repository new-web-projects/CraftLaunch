from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.models import UserSession

User = get_user_model()

VALID_PASSWORD = "Str0ng!Passw0rd"


class TokenTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="janedoe",
            email="jane@example.com",
            password=VALID_PASSWORD,
            role="CUSTOMER",
            is_active=True,
            is_email_verified=True,
        )
        login = self.client.post(
            reverse("accounts:login"),
            {"identifier": "janedoe", "password": VALID_PASSWORD},
            format="json",
        )
        self.access_token = login.data["access"]

    def _auth(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.access_token}")

    def test_refresh_issues_new_access_token_and_rotates_cookie(self):
        old_cookie = self.client.cookies["craftlaunch_refresh"].value
        response = self.client.post(reverse("accounts:refresh"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("access", response.data)
        new_cookie = response.cookies["craftlaunch_refresh"].value
        self.assertNotEqual(old_cookie, new_cookie)

    def test_refresh_without_cookie_fails(self):
        self.client.cookies.clear()
        response = self.client.post(reverse("accounts:refresh"))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_logout_blacklists_refresh_and_clears_session(self):
        self._auth()
        response = self.client.post(reverse("accounts:logout"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(UserSession.objects.filter(user=self.user).count(), 0)

        # The now-blacklisted refresh token can no longer be refreshed.
        refresh_response = self.client.post(reverse("accounts:refresh"))
        self.assertEqual(refresh_response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_logout_all_blacklists_every_outstanding_token(self):
        # Log in from a "second device" too.
        self.client.post(
            reverse("accounts:login"),
            {"identifier": "janedoe", "password": VALID_PASSWORD},
            format="json",
        )
        self.assertEqual(UserSession.objects.filter(user=self.user).count(), 2)

        self._auth()
        response = self.client.post(reverse("accounts:logout-all"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(UserSession.objects.filter(user=self.user).count(), 0)
        outstanding = OutstandingToken.objects.filter(user=self.user)
        blacklisted = BlacklistedToken.objects.filter(token__user=self.user)
        self.assertEqual(outstanding.count(), blacklisted.count())

    def test_logout_requires_authentication(self):
        response = self.client.post(reverse("accounts:logout"))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_refresh_outstands_the_rotated_token(self):
        # Regression test: RefreshView rotates the refresh token but used
        # to never register the *new* one as an OutstandingToken, so only
        # the original login-issued token was ever revocable. Confirm the
        # newly-rotated token is now tracked too.
        self.client.post(reverse("accounts:refresh"))
        new_jti = str(RefreshToken(self.client.cookies["craftlaunch_refresh"].value)["jti"])
        self.assertTrue(OutstandingToken.objects.filter(user=self.user, jti=new_jti).exists())

    def test_logout_all_revokes_a_session_that_already_rotated(self):
        # Same bug, exercised end-to-end: rotate once (simulating normal
        # access-token-expired-but-refresh-still-valid usage), then log out
        # of all devices, then confirm the *post-rotation* cookie is truly
        # dead rather than silently still usable.
        self.client.post(reverse("accounts:refresh"))
        rotated_cookie = self.client.cookies["craftlaunch_refresh"].value
        current_access = self.client.post(
            reverse("accounts:login"), {"identifier": "janedoe", "password": VALID_PASSWORD}, format="json"
        ).data["access"]

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {current_access}")
        self.client.post(reverse("accounts:logout-all"))

        self.client.credentials()
        self.client.cookies["craftlaunch_refresh"] = rotated_cookie
        response = self.client.post(reverse("accounts:refresh"))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_session_revoke_kills_a_session_that_already_rotated(self):
        self.client.post(reverse("accounts:refresh"))
        rotated_cookie = self.client.cookies["craftlaunch_refresh"].value
        rotated_jti = str(RefreshToken(rotated_cookie)["jti"])

        self._auth()
        session = UserSession.objects.get(user=self.user, jti=rotated_jti)
        response = self.client.delete(reverse("accounts:session-revoke", args=[session.id]))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.client.credentials()
        self.client.cookies["craftlaunch_refresh"] = rotated_cookie
        refresh_response = self.client.post(reverse("accounts:refresh"))
        self.assertEqual(refresh_response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_change_password_revokes_other_sessions_but_not_the_current_one(self):
        own_cookie = self.client.cookies["craftlaunch_refresh"].value

        # A second "device" logs in and never rotates.
        other_login = self.client.post(
            reverse("accounts:login"), {"identifier": "janedoe", "password": VALID_PASSWORD}, format="json"
        )
        other_cookie = other_login.cookies["craftlaunch_refresh"].value

        # Make the request as the FIRST device: its own access token, and
        # — critically — its own refresh cookie explicitly restored, since
        # the shared test client's cookie jar currently holds the SECOND
        # login's cookie (the login call above overwrote it).
        self.client.cookies["craftlaunch_refresh"] = own_cookie
        self._auth()
        response = self.client.post(
            reverse("accounts:change-password"),
            {"current_password": VALID_PASSWORD, "new_password": "NewStr0ng!Passw0rd"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # The other device's session is dead...
        self.client.cookies["craftlaunch_refresh"] = other_cookie
        other_refresh = self.client.post(reverse("accounts:refresh"))
        self.assertEqual(other_refresh.status_code, status.HTTP_401_UNAUTHORIZED)

        # ...but the session that made the change-password request itself
        # is not logged out by it.
        self.client.cookies["craftlaunch_refresh"] = own_cookie
        current_refresh = self.client.post(reverse("accounts:refresh"))
        self.assertNotEqual(current_refresh.status_code, status.HTTP_401_UNAUTHORIZED)