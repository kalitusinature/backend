from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.test import override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase

from .models import CustomerProfile, StaffLoginHandoff, StaffProfile


User = get_user_model()


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        }
    }
)
class CustomerAccountApiTests(APITestCase):
    def setUp(self):
        self.signup_url = "/api/v1/customer/auth/signup/"
        self.login_url = "/api/v1/customer/auth/login/"

    def test_customer_can_sign_up_sign_in_load_profile_and_sign_out(self):
        response = self.client.post(
            self.signup_url,
            {
                "name": "Guest Example",
                "email": "Guest@Example.com",
                "phone": "+256700000001",
                "password": "Guest-Account-Password-849!",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        user = User.objects.get(username="guest@example.com")
        self.assertFalse(user.is_staff)
        self.assertTrue(check_password("Guest-Account-Password-849!", user.password))
        profile = CustomerProfile.objects.get(user=user)
        self.assertEqual(profile.full_name, "Guest Example")
        self.assertEqual(response.data["profile"]["phone"], "+256700000001")

        login = self.client.post(
            self.login_url,
            {"identifier": "guest@example.com", "password": "Guest-Account-Password-849!"},
            format="json",
        )
        self.assertEqual(login.status_code, 200, login.data)
        self.assertEqual(login.data["account_type"], "customer")
        self.assertEqual(login.data["profile"]["name"], "Guest Example")

        token = login.data["token"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token}")
        account = self.client.get("/api/v1/customer/account/")
        self.assertEqual(account.status_code, 200, account.data)
        self.assertEqual(account.data["email"], "guest@example.com")
        logout = self.client.post("/api/v1/customer/auth/logout/")
        self.assertEqual(logout.status_code, 204)
        self.assertFalse(Token.objects.filter(user=user).exists())

    def test_customer_signup_rejects_duplicate_email_and_cannot_create_staff(self):
        response = self.client.post(
            self.signup_url,
            {
                "name": "Guest Example",
                "email": "guest@example.com",
                "phone": "+256700000001",
                "password": "Guest-Account-Password-849!",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)

        duplicate = self.client.post(
            self.signup_url,
            {
                "name": "Another Guest",
                "email": "GUEST@example.com",
                "phone": "+256700000002",
                "password": "Different-Password-849!",
            },
            format="json",
        )
        self.assertEqual(duplicate.status_code, 409)

        attempted_staff_signup = self.client.post(
            self.signup_url,
            {
                "name": "Staff Guest",
                "email": "staff@example.com",
                "phone": "+256700000003",
                "password": "Staff-Account-Password-849!",
                "is_staff": True,
            },
            format="json",
        )
        self.assertEqual(attempted_staff_signup.status_code, 201)
        self.assertFalse(
            User.objects.get(username="staff@example.com").is_staff
        )

    def test_staff_credentials_issue_a_single_use_portal_handoff(self):
        staff_user = User.objects.create_user(
            username="staffuser",
            email="staff@example.com",
            password="Staff-Account-Password-849!",
            is_staff=True,
        )
        StaffProfile.objects.create(user=staff_user, must_change_password=True)

        login = self.client.post(
            self.login_url,
            {"identifier": "staff@example.com", "password": "Staff-Account-Password-849!"},
            format="json",
        )

        self.assertEqual(login.status_code, 200, login.data)
        self.assertEqual(login.data["account_type"], "staff")
        self.assertNotIn("token", login.data)
        self.assertTrue(login.data["staff_handoff_code"])
        self.assertEqual(login.data["staff_portal_url"], "https://admin.kalitusi.com")
        self.assertFalse(Token.objects.filter(user=staff_user).exists())

        exchange = self.client.post(
            "/api/v1/auth/staff-handoff/exchange/",
            {"code": login.data["staff_handoff_code"]},
            format="json",
        )
        self.assertEqual(exchange.status_code, 200, exchange.data)
        self.assertEqual(exchange.data["username"], "staffuser")
        self.assertTrue(exchange.data["must_change_password"])
        self.assertTrue(Token.objects.filter(user=staff_user).exists())
        self.assertTrue(StaffLoginHandoff.objects.filter(user=staff_user).exists())

        reused = self.client.post(
            "/api/v1/auth/staff-handoff/exchange/",
            {"code": login.data["staff_handoff_code"]},
            format="json",
        )
        self.assertEqual(reused.status_code, 400)

        expired_login = self.client.post(
            self.login_url,
            {"identifier": "staff@example.com", "password": "Staff-Account-Password-849!"},
            format="json",
        )
        handoff = StaffLoginHandoff.objects.filter(user=staff_user).latest("created_at")
        handoff.expires_at = timezone.now()
        handoff.save(update_fields=["expires_at"])
        expired = self.client.post(
            "/api/v1/auth/staff-handoff/exchange/",
            {"code": expired_login.data["staff_handoff_code"]},
            format="json",
        )
        self.assertEqual(expired.status_code, 400)

    def test_login_rejects_wrong_password_and_customer_cannot_use_staff_handoff(self):
        User.objects.create_user(
            username="guest@example.com",
            email="guest@example.com",
            password="Guest-Account-Password-849!",
        )
        wrong_password = self.client.post(
            self.login_url,
            {"identifier": "guest@example.com", "password": "incorrect-password"},
            format="json",
        )
        self.assertEqual(wrong_password.status_code, 401)

        invalid_handoff = self.client.post(
            "/api/v1/auth/staff-handoff/exchange/",
            {"code": "x" * 40},
            format="json",
        )
        self.assertEqual(invalid_handoff.status_code, 400)
