from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient


User = get_user_model()


class StaffTokenAuthenticationTests(TestCase):
    def test_staff_tokens_expire_after_90_days_and_login_issues_a_new_token(self):
        user = User.objects.create_user(
            username="staff-user",
            password="Staff-Password-948!",
            is_staff=True,
        )
        expired_token = Token.objects.create(user=user)
        expired_token.created = timezone.now() - timedelta(days=90, seconds=1)
        expired_token.save(update_fields=["created"])

        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {expired_token.key}")
        expired_response = client.get("/api/v1/staff/page-access/")
        self.assertEqual(expired_response.status_code, 401)
        expired_purchasing_response = client.get(
            "/api/v1/staff/purchasing/staff-tasks/"
        )
        self.assertEqual(expired_purchasing_response.status_code, 401)

        login = client.post(
            "/api/v1/auth/token/",
            {"username": "staff-user", "password": "Staff-Password-948!"},
            format="json",
        )
        self.assertEqual(login.status_code, 200, login.data)
        self.assertNotEqual(login.data["token"], expired_token.key)

        client.credentials(HTTP_AUTHORIZATION=f"Token {login.data['token']}")
        active_response = client.get("/api/v1/staff/page-access/")
        self.assertEqual(active_response.status_code, 200, active_response.data)
