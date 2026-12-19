import hashlib
import os
import warnings
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password, make_password
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from .developer_diagnostics import sanitize_diagnostic_text
from .models import (
    DeveloperAccessControl,
    DeveloperSecurityAuditEvent,
    DeveloperSession,
)
from kalitusi_backend.settings import _developer_configuration


TEST_DEVELOPER_PASSWORD = "test-only-password-that-is-not-production"
TEST_DEVELOPER_HASH = make_password(TEST_DEVELOPER_PASSWORD)
DEVELOPER_SETTINGS = {
    "DEVELOPER_ACCESS_ENABLED": True,
    "DEVELOPER_USERNAME": "test-developer",
    "DEVELOPER_EMAIL": "test-developer@example.invalid",
    "DEVELOPER_PASSWORD_HASH": TEST_DEVELOPER_HASH,
    "DEVELOPER_ROLE": "developer",
    "DEVELOPER_CREDENTIAL_VERSION": "test-credential-version",
    "DEVELOPER_SESSION_TTL_SECONDS": 3600,
}


@override_settings(**DEVELOPER_SETTINGS)
@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "developer-diagnostics-tests",
        }
    }
)
class DeveloperDiagnosticsAuthenticationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.access_control = DeveloperAccessControl.objects.get(pk=1)
        self.access_control.access_disabled = False
        self.access_control.save(update_fields=["access_disabled", "updated_at"])

    def login_developer(self):
        response = self.client.post(
            "/api/v1/developer/auth/login/",
            {
                "username": "test-developer",
                "password": TEST_DEVELOPER_PASSWORD,
            },
            format="json",
        )
        return response, response.data.get("token", "")

    def test_environment_credentials_create_isolated_expiring_session(self):
        response, raw_token = self.login_developer()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["role"], "developer")
        self.assertNotIn("email", response.data)
        session = DeveloperSession.objects.get()
        self.assertNotEqual(session.token_digest, raw_token)
        self.assertEqual(
            session.token_digest,
            hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
        )

        self.client.credentials(HTTP_AUTHORIZATION=f"Developer {raw_token}")
        diagnostics = self.client.get("/api/v1/developer/auth/session/")
        self.assertEqual(diagnostics.status_code, 200)

        business_api = self.client.get("/api/v1/staff/dashboard/")
        self.assertEqual(business_api.status_code, 401)

    def test_staff_token_cannot_access_developer_routes(self):
        user = get_user_model().objects.create_user(
            username="ordinary-staff",
            password="test-staff-password",
            is_staff=True,
        )
        staff_token = Token.objects.create(user=user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {staff_token.key}")

        response = self.client.get("/api/v1/developer/diagnostics/health/")

        self.assertEqual(response.status_code, 401)

    def test_expired_or_rotated_session_is_rejected(self):
        response, raw_token = self.login_developer()
        self.assertEqual(response.status_code, 200)
        session = DeveloperSession.objects.get()
        session.expires_at = timezone.now() - timedelta(seconds=1)
        session.save(update_fields=["expires_at"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Developer {raw_token}")

        expired_response = self.client.get("/api/v1/developer/auth/session/")
        self.assertEqual(expired_response.status_code, 401)

        session.expires_at = timezone.now() + timedelta(minutes=5)
        session.save(update_fields=["expires_at"])
        with override_settings(DEVELOPER_CREDENTIAL_VERSION="rotated-version"):
            rotated_response = self.client.get("/api/v1/developer/auth/session/")
        self.assertEqual(rotated_response.status_code, 401)

    def test_access_kill_switch_revokes_all_active_sessions(self):
        login_response, raw_token = self.login_developer()
        self.assertEqual(login_response.status_code, 200)
        admin = get_user_model().objects.create_superuser(
            username="security-admin",
            email="security-admin@example.invalid",
            password="test-admin-password",
        )
        admin_token = Token.objects.create(user=admin)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {admin_token.key}")

        disable_response = self.client.post(
            "/api/v1/staff/security/developer/access/",
            {"enabled": False},
            format="json",
        )

        self.assertEqual(disable_response.status_code, 200)
        self.assertFalse(disable_response.data["access_enabled"])
        session = DeveloperSession.objects.get()
        self.assertIsNotNone(session.revoked_at)
        self.client.credentials(HTTP_AUTHORIZATION=f"Developer {raw_token}")
        self.assertEqual(
            self.client.get("/api/v1/developer/auth/session/").status_code,
            401,
        )
        self.assertTrue(
            DeveloperSecurityAuditEvent.objects.filter(
                action="developer_access_disabled"
            ).exists()
        )

    def test_security_oversight_is_superuser_only_and_audited(self):
        staff = get_user_model().objects.create_user(
            username="ordinary-staff",
            password="test-staff-password",
            is_staff=True,
        )
        staff_token = Token.objects.create(user=staff)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {staff_token.key}")
        self.assertEqual(
            self.client.get("/api/v1/staff/security/developer/").status_code,
            403,
        )

        admin = get_user_model().objects.create_superuser(
            username="security-admin",
            email="security-admin@example.invalid",
            password="test-admin-password",
        )
        admin_token = Token.objects.create(user=admin)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {admin_token.key}")
        response = self.client.get("/api/v1/staff/security/developer/")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["integrity"]["verified"])
        self.assertTrue(
            DeveloperSecurityAuditEvent.objects.filter(
                action="developer_security_oversight_viewed"
            ).exists()
        )

    @override_settings(DEVELOPER_ACCESS_ENABLED=False)
    def test_environment_flag_disables_login(self):
        response = self.client.post(
            "/api/v1/developer/auth/login/",
            {
                "username": "test-developer",
                "password": TEST_DEVELOPER_PASSWORD,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 404)

    def test_logout_revokes_session_and_records_event(self):
        response, raw_token = self.login_developer()
        self.assertEqual(response.status_code, 200)
        session = DeveloperSession.objects.get()
        self.client.credentials(HTTP_AUTHORIZATION=f"Developer {raw_token}")

        logout_response = self.client.post("/api/v1/developer/auth/logout/")

        self.assertEqual(logout_response.status_code, 204)
        session.refresh_from_db()
        self.assertIsNotNone(session.revoked_at)
        self.assertTrue(
            DeveloperSecurityAuditEvent.objects.filter(
                action="developer_logout"
            ).exists()
        )

    def test_developer_cannot_access_security_oversight_controls(self):
        response, raw_token = self.login_developer()
        self.assertEqual(response.status_code, 200)
        self.client.credentials(HTTP_AUTHORIZATION=f"Developer {raw_token}")

        control_response = self.client.post(
            "/api/v1/staff/security/developer/access/",
            {"enabled": False},
            format="json",
        )

        self.assertEqual(control_response.status_code, 401)

    def test_developer_diagnostics_are_read_only_for_business_data(self):
        response, raw_token = self.login_developer()
        self.assertEqual(response.status_code, 200)
        self.client.credentials(HTTP_AUTHORIZATION=f"Developer {raw_token}")

        forbidden_write = self.client.post(
            "/api/v1/developer/diagnostics/database/",
            {"query": "DELETE"},
            format="json",
        )

        self.assertEqual(forbidden_write.status_code, 405)

    def test_audit_records_are_append_only_and_redaction_removes_credentials(self):
        self.login_developer()
        audit_event = DeveloperSecurityAuditEvent.objects.first()
        with self.assertRaises(ValidationError):
            audit_event.delete()

        diagnostic = sanitize_diagnostic_text(
            "request failed password=temporary-secret "
            "Authorization: Bearer bearer-secret-token-value "
            "token 0123456789abcdef0123456789abcdef01234567",
        )
        self.assertNotIn("temporary-secret", diagnostic)
        self.assertNotIn("bearer-secret-token-value", diagnostic)
        self.assertNotIn("0123456789abcdef0123456789abcdef01234567", diagnostic)
        self.assertIn("[REDACTED]", diagnostic)

    def test_invalid_environment_configuration_disables_developer_access(self):
        environment = {
            "DEVELOPER_ACCESS_ENABLED": "true",
            "DEVELOPER_USERNAME": "test-dev-user",
            "DEVELOPER_EMAIL": "test-dev@kalitusi.invalid",
            "DEVELOPER_PASSWORD": TEST_DEVELOPER_PASSWORD,
            "DEVELOPER_ROLE": "staff",
        }
        with patch.dict(os.environ, environment), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            enabled, username, email, password_hash, role, version = (
                _developer_configuration()
            )

        self.assertFalse(enabled)
        self.assertEqual((username, email, password_hash, role, version), ("", "", "", "", ""))

        environment["DEVELOPER_ROLE"] = "developer"
        with patch.dict(os.environ, environment):
            enabled, username, email, password_hash, role, version = (
                _developer_configuration()
            )
        self.assertTrue(enabled)
        self.assertTrue(check_password(TEST_DEVELOPER_PASSWORD, password_hash))
        self.assertEqual((username, email, role), (
            "test-dev-user",
            "test-dev@kalitusi.invalid",
            "developer",
        ))
        self.assertNotEqual(version, "")
