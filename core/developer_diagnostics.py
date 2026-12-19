import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import time
import traceback
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import check_password
from django.db import DatabaseError, connection, transaction
from django.db.models import Q
from django.db.migrations.executor import MigrationExecutor
from django.http import JsonResponse
from django.urls import URLPattern, URLResolver, get_resolver, resolve
from django.urls.exceptions import Resolver404
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework import status
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed, NotAuthenticated
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView, exception_handler

from .authentication import StaffTokenAuthentication
from .models import (
    DeveloperAccessControl,
    DeveloperAuditChainHead,
    DeveloperDiagnosticEvent,
    DeveloperSecurityAuditEvent,
    DeveloperSession,
)


logger = logging.getLogger(__name__)
PROCESS_STARTED_AT = time.monotonic()
SLOW_REQUEST_THRESHOLD_MS = 1500
SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(password|passwd|token|secret|authorization|api[_-]?key|"
    r"client[_-]?secret)\b(\s*[:=]\s*|\s+bearer\s+)([^\s,;]+)"
)
SECRET_QUERY_RE = re.compile(
    r"(?i)([?&](?:access_token|refresh_token|token|password|secret|key|code)=)"
    r"[^&\s]+"
)
BEARER_TOKEN_RE = re.compile(r"(?i)\bbearer\s+[^\s,;]+")
OPAQUE_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_-]{40,}\b")
URL_CREDENTIAL_RE = re.compile(r"(://[^:/\s]+:)[^@/\s]+(@)")
LONG_PATH_SEGMENT_RE = re.compile(r"(?<=/)[A-Za-z0-9._~-]{24,}(?=/|$)")


def developer_access_is_enabled():
    if not settings.DEVELOPER_ACCESS_ENABLED:
        return False
    try:
        control = DeveloperAccessControl.objects.get(pk=1)
    except DeveloperAccessControl.DoesNotExist:
        return False
    except DatabaseError:
        logger.error("Developer access is disabled because its control state is unavailable.")
        return False
    return not control.access_disabled


def sanitize_diagnostic_text(value, max_length=None):
    text = str(value or "")
    for key, secret in os.environ.items():
        normalized_key = key.upper()
        if (
            secret
            and len(secret) >= 4
            and any(
                marker in normalized_key
                for marker in (
                    "PASSWORD",
                    "SECRET",
                    "TOKEN",
                    "API_KEY",
                    "PRIVATE_KEY",
                    "DATABASE_URL",
                    "REDIS_URL",
                    "DSN",
                )
            )
        ):
            text = text.replace(secret, "[REDACTED]")
    text = BEARER_TOKEN_RE.sub("Bearer [REDACTED]", text)
    text = SECRET_ASSIGNMENT_RE.sub(r"\1\2[REDACTED]", text)
    text = SECRET_QUERY_RE.sub(r"\1[REDACTED]", text)
    text = OPAQUE_TOKEN_RE.sub("[REDACTED]", text)
    text = URL_CREDENTIAL_RE.sub(r"\1[REDACTED]\2", text)
    text = LONG_PATH_SEGMENT_RE.sub("[REDACTED]", text)
    return text[:max_length] if max_length is not None else text


def _client_ip(request):
    value = request.META.get("REMOTE_ADDR", "")
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def _user_agent(request):
    return sanitize_diagnostic_text(
        request.META.get("HTTP_USER_AGENT", ""),
        max_length=512,
    )


def _safe_route(request):
    try:
        match = resolve(request.path_info)
        route = getattr(match, "route", "")
        if route:
            return sanitize_diagnostic_text(route, max_length=255)
    except Resolver404:
        pass
    return sanitize_diagnostic_text(request.path_info, max_length=255)


def _module_for_path(path):
    parts = [part for part in path.split("/") if part]
    if parts[:2] == ["api", "v1"] and len(parts) > 2:
        return sanitize_diagnostic_text(parts[2], max_length=120)
    return sanitize_diagnostic_text(parts[0] if parts else "application", max_length=120)


def _safe_json_value(value):
    if isinstance(value, dict):
        return {
            sanitize_diagnostic_text(key, max_length=100): _safe_json_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_safe_json_value(item) for item in value[:50]]
    if isinstance(value, str):
        return sanitize_diagnostic_text(value, max_length=2000)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return sanitize_diagnostic_text(value, max_length=2000)


def _audit_payload(event):
    return {
        "occurred_at": event.occurred_at.isoformat(),
        "actor_type": event.actor_type,
        "actor": event.actor,
        "action": event.action,
        "result": event.result,
        "session_reference": (
            str(event.session_reference) if event.session_reference else None
        ),
        "request_id": event.request_id,
        "ip_address": event.ip_address,
        "user_agent": event.user_agent,
        "details": event.details,
        "previous_hash": event.previous_hash,
    }


def _event_hash(payload):
    serialized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def write_security_event(
    *,
    actor_type,
    actor="",
    action,
    result="success",
    request=None,
    session_reference=None,
    details=None,
):
    with transaction.atomic():
        chain_head = DeveloperAuditChainHead.objects.select_for_update().get(pk=1)
        event = DeveloperSecurityAuditEvent(
            actor_type=actor_type,
            actor=sanitize_diagnostic_text(actor, max_length=150),
            action=sanitize_diagnostic_text(action, max_length=80),
            result=sanitize_diagnostic_text(result, max_length=24),
            session_reference=session_reference,
            request_id=getattr(request, "developer_request_id", "") if request else "",
            ip_address=_client_ip(request) if request else None,
            user_agent=_user_agent(request) if request else "",
            details=_safe_json_value(details or {}),
            previous_hash=chain_head.last_hash,
        )
        event.event_hash = _event_hash(_audit_payload(event))
        event.save(force_insert=True)
        chain_head.last_hash = event.event_hash
        chain_head.save(update_fields=["last_hash"])
        return event


def _audit_event_data(event):
    return {
        "id": event.pk,
        "occurred_at": event.occurred_at.isoformat(),
        "actor_type": event.actor_type,
        "actor": event.actor,
        "action": event.action,
        "result": event.result,
        "session_reference": (
            str(event.session_reference) if event.session_reference else None
        ),
        "request_id": event.request_id,
        "ip_address": event.ip_address,
        "user_agent": event.user_agent,
        "details": event.details,
        "event_hash": event.event_hash,
    }


def audit_integrity_status():
    previous_hash = ""
    checked = 0
    for event in DeveloperSecurityAuditEvent.objects.order_by("pk").iterator():
        if event.previous_hash != previous_hash:
            return {"verified": False, "events_checked": checked}
        if event.event_hash != _event_hash(_audit_payload(event)):
            return {"verified": False, "events_checked": checked}
        previous_hash = event.event_hash
        checked += 1
    chain_head = DeveloperAuditChainHead.objects.get(pk=1)
    return {
        "verified": chain_head.last_hash == previous_hash,
        "events_checked": checked,
    }


def record_diagnostic_event(
    *,
    source,
    severity,
    message,
    request=None,
    endpoint="",
    method="",
    status_code=None,
    duration_ms=None,
    stack_trace="",
    metadata=None,
    module="",
):
    try:
        event = DeveloperDiagnosticEvent.objects.create(
            source=source,
            severity=severity,
            module=sanitize_diagnostic_text(module, max_length=120),
            endpoint=sanitize_diagnostic_text(endpoint, max_length=255),
            method=sanitize_diagnostic_text(method, max_length=12),
            status_code=status_code,
            request_id=(
                getattr(request, "developer_request_id", "") if request else ""
            ),
            duration_ms=duration_ms,
            message=sanitize_diagnostic_text(message, max_length=2000),
            stack_trace=sanitize_diagnostic_text(stack_trace, max_length=20000),
            metadata=_safe_json_value(metadata or {}),
            ip_address=_client_ip(request) if request else None,
            user_agent=_user_agent(request) if request else "",
        )
        if event.pk % 100 == 0:
            try:
                DeveloperDiagnosticEvent.objects.filter(
                    Q(occurred_at__lt=timezone.now() - timedelta(days=30))
                    | Q(pk__lt=event.pk - 10000)
                ).delete()
            except DatabaseError:
                logger.error("Diagnostic event retention cleanup failed.")
        return event
    except DatabaseError:
        logger.error("A diagnostic event could not be persisted.")
        return None


def _request_metadata(request, response=None):
    metadata = {
        "request_content_type": sanitize_diagnostic_text(
            request.META.get("CONTENT_TYPE", ""),
            max_length=120,
        ),
        "request_content_length": request.META.get("CONTENT_LENGTH", "")[:20],
        "database_query_count": getattr(request, "developer_database_query_count", 0),
        "database_query_duration_ms": getattr(
            request, "developer_database_query_duration_ms", 0
        ),
        "slow_database_query_count": getattr(
            request, "developer_slow_database_query_count", 0
        ),
        "maximum_database_query_duration_ms": getattr(
            request, "developer_database_max_query_duration_ms", 0
        ),
    }
    if response is not None:
        metadata["response_content_type"] = sanitize_diagnostic_text(
            response.get("Content-Type", ""),
            max_length=120,
        )
        metadata["response_content_length"] = response.get("Content-Length", "")[:20]
    return metadata


class _DatabaseQueryMetrics:
    def __init__(self, request):
        self.request = request

    def __call__(self, execute, sql, params, many, context):
        started = time.monotonic()
        try:
            return execute(sql, params, many, context)
        finally:
            duration_ms = int((time.monotonic() - started) * 1000)
            self.request.developer_database_query_count = (
                getattr(self.request, "developer_database_query_count", 0) + 1
            )
            self.request.developer_database_query_duration_ms = (
                getattr(self.request, "developer_database_query_duration_ms", 0)
                + duration_ms
            )
            if duration_ms >= 250:
                self.request.developer_slow_database_query_count = (
                    getattr(self.request, "developer_slow_database_query_count", 0)
                    + 1
                )
            self.request.developer_database_max_query_duration_ms = max(
                duration_ms,
                getattr(self.request, "developer_database_max_query_duration_ms", 0),
            )


class DeveloperDiagnosticMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.developer_request_id = secrets.token_hex(16)
        request.developer_started_at = time.monotonic()
        try:
            with connection.execute_wrapper(_DatabaseQueryMetrics(request)):
                response = self.get_response(request)
        except Exception as error:
            elapsed_ms = int((time.monotonic() - request.developer_started_at) * 1000)
            if not getattr(request, "developer_diagnostic_exception_logged", False):
                source = (
                    DeveloperDiagnosticEvent.Source.DATABASE
                    if isinstance(error, DatabaseError)
                    else DeveloperDiagnosticEvent.Source.BACKEND
                )
                record_diagnostic_event(
                    source=source,
                    severity=DeveloperDiagnosticEvent.Severity.ERROR,
                    message=f"Unhandled {type(error).__name__}",
                    request=request,
                    endpoint=_safe_route(request),
                    method=request.method,
                    status_code=500,
                    duration_ms=elapsed_ms,
                    stack_trace="".join(
                        traceback.format_exception(
                            type(error),
                            error,
                            error.__traceback__,
                        )
                    ),
                    metadata=_request_metadata(request),
                    module=_module_for_path(request.path_info),
                )
            raise

        elapsed_ms = int((time.monotonic() - request.developer_started_at) * 1000)
        response["X-Request-ID"] = request.developer_request_id
        slow_query_count = getattr(request, "developer_slow_database_query_count", 0)
        if slow_query_count and not getattr(
            request,
            "developer_diagnostic_exception_logged",
            False,
        ):
            record_diagnostic_event(
                source=DeveloperDiagnosticEvent.Source.DATABASE,
                severity=DeveloperDiagnosticEvent.Severity.WARNING,
                message="Slow database queries observed during request",
                request=request,
                endpoint=_safe_route(request),
                method=request.method,
                status_code=response.status_code,
                duration_ms=elapsed_ms,
                metadata=_request_metadata(request, response),
                module=_module_for_path(request.path_info),
            )
        if (
            response.status_code >= 400
            or elapsed_ms >= SLOW_REQUEST_THRESHOLD_MS
        ) and not getattr(request, "developer_diagnostic_exception_logged", False):
            is_api = request.path_info.startswith("/api/")
            source = (
                DeveloperDiagnosticEvent.Source.API
                if is_api
                else DeveloperDiagnosticEvent.Source.BACKEND
            )
            severity = (
                DeveloperDiagnosticEvent.Severity.ERROR
                if response.status_code >= 500
                else DeveloperDiagnosticEvent.Severity.WARNING
            )
            record_diagnostic_event(
                source=source,
                severity=severity,
                message=(
                    f"HTTP {response.status_code} response"
                    if response.status_code >= 400
                    else "Slow request"
                ),
                request=request,
                endpoint=_safe_route(request),
                method=request.method,
                status_code=response.status_code,
                duration_ms=elapsed_ms,
                metadata=_request_metadata(request, response),
                module=_module_for_path(request.path_info),
            )
        if (
            request.path_info.startswith("/api/v1/developer/")
            or request.path_info.startswith("/api/v1/staff/security/developer/")
        ):
            response["Cache-Control"] = "no-store"
        return response

    def process_exception(self, request, exception):
        if getattr(request, "developer_diagnostic_exception_logged", False):
            return None
        source = (
            DeveloperDiagnosticEvent.Source.DATABASE
            if isinstance(exception, DatabaseError)
            else DeveloperDiagnosticEvent.Source.BACKEND
        )
        record_diagnostic_event(
            source=source,
            severity=DeveloperDiagnosticEvent.Severity.ERROR,
            message=f"Unhandled {type(exception).__name__}",
            request=request,
            endpoint=_safe_route(request),
            method=request.method,
            status_code=500,
            duration_ms=int(
                (time.monotonic() - getattr(request, "developer_started_at", time.monotonic()))
                * 1000
            ),
            stack_trace="".join(
                traceback.format_exception(
                    type(exception),
                    exception,
                    exception.__traceback__,
                )
            ),
            metadata=_request_metadata(request),
            module=_module_for_path(request.path_info),
        )
        request.developer_diagnostic_exception_logged = True
        return None


def diagnostic_exception_handler(exc, context):
    response = exception_handler(exc, context)
    request = context.get("request")
    if request is not None and (response is None or response.status_code >= 500):
        status_code = response.status_code if response is not None else 500
        source = (
            DeveloperDiagnosticEvent.Source.DATABASE
            if isinstance(exc, DatabaseError)
            else DeveloperDiagnosticEvent.Source.BACKEND
        )
        record_diagnostic_event(
            source=source,
            severity=DeveloperDiagnosticEvent.Severity.ERROR,
            message=f"API raised {type(exc).__name__}",
            request=request,
            endpoint=_safe_route(request),
            method=request.method,
            status_code=status_code,
            duration_ms=int(
                (time.monotonic() - getattr(request, "developer_started_at", time.monotonic()))
                * 1000
            ),
            stack_trace="".join(
                traceback.format_exception(type(exc), exc, exc.__traceback__)
            ),
            metadata=_request_metadata(request),
            module=_module_for_path(request.path_info),
        )
        request.developer_diagnostic_exception_logged = True
    return response


class DeveloperPrincipal:
    is_authenticated = True
    is_anonymous = False
    is_staff = False
    is_superuser = False

    def __init__(self):
        self.username = settings.DEVELOPER_USERNAME

    def get_username(self):
        return self.username


class DeveloperTokenAuthentication(BaseAuthentication):
    keyword = b"Developer"

    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        if not parts or parts[0].lower() != self.keyword.lower():
            return None
        if len(parts) != 2:
            raise AuthenticationFailed("Invalid developer session.")
        if not developer_access_is_enabled():
            raise AuthenticationFailed("Developer diagnostics are unavailable.")
        try:
            raw_token = parts[1].decode("utf-8")
        except UnicodeDecodeError as error:
            raise AuthenticationFailed("Invalid developer session.") from error

        token_digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        try:
            session = DeveloperSession.objects.get(token_digest=token_digest)
        except DeveloperSession.DoesNotExist as error:
            raise AuthenticationFailed("Invalid developer session.") from error

        now = timezone.now()
        if session.revoked_at is not None:
            raise AuthenticationFailed("Developer session has expired or was revoked.")
        if session.expires_at <= now:
            self._invalidate_session(
                request,
                session,
                action="developer_session_expired",
                result="expired",
            )
            raise AuthenticationFailed("Developer session has expired or was revoked.")
        if not hmac.compare_digest(
            session.credential_version,
            settings.DEVELOPER_CREDENTIAL_VERSION,
        ):
            self._invalidate_session(
                request,
                session,
                action="developer_session_invalidated",
                result="credential_rotation",
            )
            raise AuthenticationFailed("Developer session has expired or was revoked.")
        session.last_seen_at = now
        session.save(update_fields=["last_seen_at"])
        write_security_event(
            actor_type=DeveloperSecurityAuditEvent.ActorType.DEVELOPER,
            actor="developer",
            action="technical_endpoint_accessed",
            request=request,
            session_reference=session.session_reference,
            details={
                "method": request.method,
                "endpoint": _safe_route(request),
            },
        )
        request.developer_session = session
        return DeveloperPrincipal(), session

    @staticmethod
    def _invalidate_session(request, session, *, action, result):
        with transaction.atomic():
            session.revoked_at = timezone.now()
            session.save(update_fields=["revoked_at"])
            write_security_event(
                actor_type=DeveloperSecurityAuditEvent.ActorType.SYSTEM,
                action=action,
                result=result,
                request=request,
                session_reference=session.session_reference,
            )

    def authenticate_header(self, request):
        return "Developer"


class IsDeveloper(BasePermission):
    def has_permission(self, request, view):
        return (
            bool(getattr(request.user, "is_authenticated", False))
            and not bool(getattr(request.user, "is_staff", False))
            and bool(getattr(request.user, "username", None))
            and isinstance(request.auth, DeveloperSession)
        )


class IsSecurityAdministrator(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(
            getattr(user, "is_authenticated", False)
            and getattr(user, "is_staff", False)
            and getattr(user, "is_superuser", False)
        )


class DeveloperLogin(APIView):
    authentication_classes = []
    permission_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "developer_login"

    def post(self, request):
        if not developer_access_is_enabled():
            write_security_event(
                actor_type=DeveloperSecurityAuditEvent.ActorType.SYSTEM,
                action="developer_login_rejected",
                result="disabled_or_invalid_configuration",
                request=request,
            )
            return Response(
                {"detail": "Developer diagnostics are unavailable."},
                status=status.HTTP_404_NOT_FOUND,
            )

        data = request.data if isinstance(request.data, dict) else {}
        username = data.get("username", "")
        password = data.get("password", "")
        username_is_valid = isinstance(username, str) and len(username) <= 150
        password_is_valid = isinstance(password, str) and len(password) <= 1024
        username_match = hmac.compare_digest(
            (username if username_is_valid else "").encode("utf-8"),
            settings.DEVELOPER_USERNAME.encode("utf-8"),
        )
        password_match = (
            check_password(password, settings.DEVELOPER_PASSWORD_HASH)
            if password_is_valid
            else False
        )
        if not (username_match and password_match):
            write_security_event(
                actor_type=DeveloperSecurityAuditEvent.ActorType.SYSTEM,
                action="developer_login_failed",
                result="invalid_credentials",
                request=request,
            )
            return Response(
                {"detail": "Invalid username or password."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        now = timezone.now()
        raw_token = secrets.token_urlsafe(48)
        expires_at = now + timedelta(seconds=settings.DEVELOPER_SESSION_TTL_SECONDS)
        with transaction.atomic():
            session = DeveloperSession.objects.create(
                token_digest=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
                credential_version=settings.DEVELOPER_CREDENTIAL_VERSION,
                expires_at=expires_at,
                ip_address=_client_ip(request),
                user_agent=_user_agent(request),
            )
            write_security_event(
                actor_type=DeveloperSecurityAuditEvent.ActorType.DEVELOPER,
                actor="developer",
                action="developer_login_succeeded",
                request=request,
                session_reference=session.session_reference,
            )

        response = Response(
            {
                "token": raw_token,
                "role": settings.DEVELOPER_ROLE,
                "expires_at": expires_at.isoformat(),
            },
            status=status.HTTP_200_OK,
        )
        response["Cache-Control"] = "no-store"
        return response

    def throttled(self, request, wait):
        write_security_event(
            actor_type=DeveloperSecurityAuditEvent.ActorType.SYSTEM,
            action="developer_login_rate_limited",
            result="blocked",
            request=request,
        )
        return super().throttled(request, wait)


class DeveloperLogout(APIView):
    authentication_classes = [DeveloperTokenAuthentication]
    permission_classes = [IsDeveloper]

    def post(self, request):
        session = request.auth
        session.revoked_at = timezone.now()
        session.save(update_fields=["revoked_at"])
        write_security_event(
            actor_type=DeveloperSecurityAuditEvent.ActorType.DEVELOPER,
            actor="developer",
            action="developer_logout",
            request=request,
            session_reference=session.session_reference,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class DeveloperSessionInfo(APIView):
    authentication_classes = [DeveloperTokenAuthentication]
    permission_classes = [IsDeveloper]

    def get(self, request):
        session = request.auth
        return Response(
            {
                "role": settings.DEVELOPER_ROLE,
                "expires_at": session.expires_at.isoformat(),
                "session_reference": str(session.session_reference),
            }
        )


def _event_summary(event):
    return {
        "id": event.pk,
        "occurred_at": event.occurred_at.isoformat(),
        "source": event.source,
        "severity": event.severity,
        "status": event.status,
        "module": event.module,
        "endpoint": event.endpoint,
        "method": event.method,
        "status_code": event.status_code,
        "request_id": event.request_id,
        "duration_ms": event.duration_ms,
        "message": event.message,
    }


class DeveloperHealth(APIView):
    authentication_classes = [DeveloperTokenAuthentication]
    permission_classes = [IsDeveloper]

    def get(self, request):
        database_status = "healthy"
        database_latency_ms = None
        migration_status = "unknown"
        pending_migrations = []
        started = time.monotonic()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
            database_latency_ms = int((time.monotonic() - started) * 1000)
            executor = MigrationExecutor(connection)
            targets = executor.loader.graph.leaf_nodes()
            pending_migrations = [
                f"{migration.app_label}.{migration.name}"
                for migration, backwards in executor.migration_plan(targets)
                if not backwards
            ]
            migration_status = "pending" if pending_migrations else "up_to_date"
        except DatabaseError:
            database_status = "unavailable"
            migration_status = "unavailable"

        try:
            recent_failures = [
                _event_summary(event)
                for event in DeveloperDiagnosticEvent.objects.filter(
                    severity__in=[
                        DeveloperDiagnosticEvent.Severity.ERROR,
                        DeveloperDiagnosticEvent.Severity.CRITICAL,
                    ]
                )[:5]
            ] if database_status == "healthy" else []
        except DatabaseError:
            recent_failures = []

        redis_ready = bool(getattr(settings, "REDIS_READY", False))
        email_configured = bool(
            getattr(settings, "RESEND_API_KEY", "")
            or (
                getattr(settings, "EMAIL_HOST", "")
                and getattr(settings, "EMAIL_HOST_USER", "")
            )
        )
        cloudinary_configured = bool(
            getattr(settings, "CLOUDINARY_NAME", "")
            and getattr(settings, "CLOUDINARY_KEY", "")
            and getattr(settings, "CLOUDINARY_SECRET", "")
        )
        return Response(
            {
                "backend": {
                    "status": "healthy",
                    "uptime_seconds": int(time.monotonic() - PROCESS_STARTED_AT),
                },
                "api": {"status": "healthy", "version": "v1"},
                "database": {
                    "status": database_status,
                    "response_time_ms": database_latency_ms,
                    "migration_status": migration_status,
                    "pending_migrations": pending_migrations,
                },
                "authentication": {
                    "staff_authentication": (
                        "available" if database_status == "healthy" else "degraded"
                    ),
                    "developer_access": (
                        "enabled" if developer_access_is_enabled() else "disabled"
                    ),
                    "developer_session_ttl_seconds": (
                        settings.DEVELOPER_SESSION_TTL_SECONDS
                    ),
                },
                "background_tasks": {
                    "status": "not_configured",
                    "detail": "No separate background worker is configured.",
                },
                "integrations": {
                    "redis": "healthy" if redis_ready else "unavailable_or_unconfigured",
                    "email": "configured" if email_configured else "unconfigured",
                    "cloudinary": (
                        "configured" if cloudinary_configured else "unconfigured"
                    ),
                    "google_oauth": (
                        "configured"
                        if getattr(settings, "GOOGLE_OAUTH_CLIENT_ID", "")
                        else "unconfigured"
                    ),
                },
                "recent_failures": recent_failures,
            }
        )


def _iter_url_patterns(patterns, prefix=""):
    for pattern in patterns:
        route = f"{prefix}{pattern.pattern}"
        if isinstance(pattern, URLResolver):
            yield from _iter_url_patterns(pattern.url_patterns, route)
        elif isinstance(pattern, URLPattern):
            if not route.startswith("api/v1/"):
                continue
            callback = pattern.callback
            view_class = getattr(callback, "cls", None)
            if view_class is not None:
                methods = sorted(
                    method.upper()
                    for method in view_class.http_method_names
                    if hasattr(view_class, method)
                )
                view_name = view_class.__name__
            else:
                methods = []
                view_name = getattr(callback, "__name__", "view")
            yield {
                "path": sanitize_diagnostic_text(f"/{route}", max_length=255),
                "name": sanitize_diagnostic_text(pattern.name or view_name, max_length=120),
                "view": sanitize_diagnostic_text(view_name, max_length=120),
                "methods": methods,
            }


class DeveloperApiEndpoints(APIView):
    authentication_classes = [DeveloperTokenAuthentication]
    permission_classes = [IsDeveloper]

    def get(self, request):
        endpoints = sorted(
            _iter_url_patterns(get_resolver().url_patterns),
            key=lambda endpoint: endpoint["path"],
        )
        return Response({"endpoints": endpoints})


class DeveloperDiagnosticErrors(APIView):
    authentication_classes = [DeveloperTokenAuthentication]
    permission_classes = [IsDeveloper]

    def get(self, request):
        events = DeveloperDiagnosticEvent.objects.all()
        source = request.query_params.get("source", "")
        severity = request.query_params.get("severity", "")
        module = request.query_params.get("module", "")
        event_status = request.query_params.get("status", "open")
        query = request.query_params.get("q", "").strip()[:100]
        start = request.query_params.get("start", "")
        end = request.query_params.get("end", "")
        if source and source not in DeveloperDiagnosticEvent.Source.values:
            return Response(
                {"detail": "source is invalid."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if severity and severity not in DeveloperDiagnosticEvent.Severity.values:
            return Response(
                {"detail": "severity is invalid."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if source:
            events = events.filter(source=source)
        if severity:
            events = events.filter(severity=severity)
        if module:
            events = events.filter(module__icontains=module[:120])
        if event_status in DeveloperDiagnosticEvent.Status.values:
            events = events.filter(status=event_status)
        elif event_status != "all":
            return Response(
                {"detail": "status must be open, resolved, or all."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if start:
            start_date = parse_date(start)
            if start_date is None:
                return Response(
                    {"detail": "start must be an ISO date."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            events = events.filter(occurred_at__date__gte=start_date)
        if end:
            end_date = parse_date(end)
            if end_date is None:
                return Response(
                    {"detail": "end must be an ISO date."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            events = events.filter(occurred_at__date__lte=end_date)
        if start and end and start_date > end_date:
            return Response(
                {"detail": "start must be on or before end."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if query:
            events = events.filter(
                Q(message__icontains=query)
                | Q(endpoint__icontains=query)
                | Q(request_id__icontains=query)
            )
        try:
            limit = min(max(int(request.query_params.get("limit", "100")), 1), 200)
        except ValueError:
            return Response(
                {"detail": "limit must be an integer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {
                "events": [_event_summary(event) for event in events[:limit]],
                "count": events.count(),
            }
        )


class DeveloperDiagnosticErrorDetail(APIView):
    authentication_classes = [DeveloperTokenAuthentication]
    permission_classes = [IsDeveloper]

    def get(self, request, event_id):
        try:
            event = DeveloperDiagnosticEvent.objects.get(pk=event_id)
        except DeveloperDiagnosticEvent.DoesNotExist:
            return Response(
                {"detail": "Diagnostic event not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(
            {
                **_event_summary(event),
                "stack_trace": event.stack_trace,
                "metadata": event.metadata,
                "ip_address": event.ip_address,
                "user_agent": event.user_agent,
            }
        )

    def patch(self, request, event_id):
        if (
            not isinstance(request.data, dict)
            or request.data.get("status") != DeveloperDiagnosticEvent.Status.RESOLVED
        ):
            return Response(
                {"detail": "Only resolving a diagnostic event is supported."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            event = DeveloperDiagnosticEvent.objects.get(pk=event_id)
        except DeveloperDiagnosticEvent.DoesNotExist:
            return Response(
                {"detail": "Diagnostic event not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        if event.status != DeveloperDiagnosticEvent.Status.RESOLVED:
            with transaction.atomic():
                event.status = DeveloperDiagnosticEvent.Status.RESOLVED
                event.save(update_fields=["status"])
                write_security_event(
                    actor_type=DeveloperSecurityAuditEvent.ActorType.DEVELOPER,
                    actor="developer",
                    action="diagnostic_event_resolved",
                    request=request,
                    session_reference=request.auth.session_reference,
                    details={"event_id": event.pk},
                )
        return Response(_event_summary(event))


class DeveloperApiMonitor(APIView):
    authentication_classes = [DeveloperTokenAuthentication]
    permission_classes = [IsDeveloper]

    def get(self, request):
        events = DeveloperDiagnosticEvent.objects.filter(
            source=DeveloperDiagnosticEvent.Source.API
        )
        return Response(
            {
                "requests": [_event_summary(event) for event in events[:100]],
                "total": events.count(),
            }
        )


class DeveloperDatabaseDiagnostics(APIView):
    authentication_classes = [DeveloperTokenAuthentication]
    permission_classes = [IsDeveloper]

    def get(self, request):
        started = time.monotonic()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
            latency_ms = int((time.monotonic() - started) * 1000)
            executor = MigrationExecutor(connection)
            pending = [
                f"{migration.app_label}.{migration.name}"
                for migration, backwards in executor.migration_plan(
                    executor.loader.graph.leaf_nodes()
                )
                if not backwards
            ]
            connection_status = "healthy"
            migration_status = "pending" if pending else "up_to_date"
        except DatabaseError:
            latency_ms = None
            pending = []
            connection_status = "unavailable"
            migration_status = "unavailable"
        failed_operations = []
        query_performance = {
            "window_minutes": 60,
            "slow_query_requests": 0,
            "queries_observed": 0,
            "slow_queries_observed": 0,
            "maximum_query_duration_ms": 0,
        }
        if connection_status == "healthy":
            recent_database_events = list(
                DeveloperDiagnosticEvent.objects.filter(
                    source=DeveloperDiagnosticEvent.Source.DATABASE,
                    occurred_at__gte=timezone.now() - timedelta(hours=1),
                )[:100]
            )
            failed_operations = [
                _event_summary(event)
                for event in recent_database_events[:50]
            ]
            query_performance["slow_query_requests"] = sum(
                event.message == "Slow database queries observed during request"
                for event in recent_database_events
            )
            query_performance["queries_observed"] = sum(
                event.metadata.get("database_query_count", 0)
                for event in recent_database_events
                if isinstance(event.metadata.get("database_query_count", 0), int)
            )
            query_performance["slow_queries_observed"] = sum(
                event.metadata.get("slow_database_query_count", 0)
                for event in recent_database_events
                if isinstance(event.metadata.get("slow_database_query_count", 0), int)
            )
            query_performance["maximum_query_duration_ms"] = max(
                (
                    event.metadata.get("maximum_database_query_duration_ms", 0)
                    for event in recent_database_events
                    if isinstance(
                        event.metadata.get("maximum_database_query_duration_ms", 0),
                        int,
                    )
                ),
                default=0,
            )
        return Response(
            {
                "connection": connection_status,
                "response_time_ms": latency_ms,
                "migration_status": migration_status,
                "pending_migrations": pending,
                "failed_operations": failed_operations,
                "query_performance": query_performance,
                "query_details": (
                    "SQL text and query parameters are deliberately not collected."
                ),
            }
        )


class DeveloperConfigurationStatus(APIView):
    authentication_classes = [DeveloperTokenAuthentication]
    permission_classes = [IsDeveloper]

    def get(self, request):
        return Response(
            {
                "debug_mode": bool(settings.DEBUG),
                "developer_access": (
                    "enabled" if developer_access_is_enabled() else "disabled"
                ),
                "session_ttl_seconds": settings.DEVELOPER_SESSION_TTL_SECONDS,
                "configured_integrations": {
                    "redis": bool(getattr(settings, "REDIS_READY", False)),
                    "email": bool(
                        getattr(settings, "RESEND_API_KEY", "")
                        or (
                            getattr(settings, "EMAIL_HOST", "")
                            and getattr(settings, "EMAIL_HOST_USER", "")
                        )
                    ),
                    "cloudinary": bool(
                        getattr(settings, "CLOUDINARY_NAME", "")
                        and getattr(settings, "CLOUDINARY_KEY", "")
                        and getattr(settings, "CLOUDINARY_SECRET", "")
                    ),
                    "google_oauth": bool(
                        getattr(settings, "GOOGLE_OAUTH_CLIENT_ID", "")
                    ),
                },
                "secret_values": "not exposed",
            }
        )


class StaffFrontendErrorReport(APIView):
    authentication_classes = [StaffTokenAuthentication]
    permission_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "staff_frontend_error"

    def post(self, request):
        if not getattr(request.user, "is_staff", False):
            raise NotAuthenticated()
        data = request.data if isinstance(request.data, dict) else {}
        message = data.get("message", "")
        stack = data.get("stack_trace", "")
        if not isinstance(message, str) or not message.strip():
            return Response(
                {"detail": "message is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not isinstance(stack, str):
            stack = ""
        event = record_diagnostic_event(
            source=DeveloperDiagnosticEvent.Source.FRONTEND,
            severity=DeveloperDiagnosticEvent.Severity.ERROR,
            message=message[:2000],
            endpoint=data.get("source", "")[:255]
            if isinstance(data.get("source", ""), str)
            else "",
            method="BROWSER",
            stack_trace=stack[:20000],
            metadata={"reported_by": "staff_portal"},
            request=request,
            module="frontend",
        )
        if event is None:
            return Response(
                {"detail": "The diagnostic event could not be recorded."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response({"recorded": True}, status=status.HTTP_201_CREATED)


class DeveloperSecurityOversight(APIView):
    authentication_classes = [StaffTokenAuthentication]
    permission_classes = [IsSecurityAdministrator]

    def get(self, request):
        write_security_event(
            actor_type=DeveloperSecurityAuditEvent.ActorType.SECURITY_ADMIN,
            actor=request.user.get_username(),
            action="developer_security_oversight_viewed",
            request=request,
        )
        now = timezone.now()
        sessions = DeveloperSession.objects.filter(
            revoked_at__isnull=True,
            expires_at__gt=now,
        ).order_by("-created_at")[:100]
        events = DeveloperSecurityAuditEvent.objects.order_by(
            "-occurred_at", "-pk"
        )[:200]
        return Response(
            {
                "access_enabled": developer_access_is_enabled(),
                "environment_enabled": bool(settings.DEVELOPER_ACCESS_ENABLED),
                "identity": (
                    {
                        "username": settings.DEVELOPER_USERNAME,
                        "email": settings.DEVELOPER_EMAIL,
                    }
                    if settings.DEVELOPER_ACCESS_ENABLED
                    else None
                ),
                "session_ttl_seconds": settings.DEVELOPER_SESSION_TTL_SECONDS,
                "sessions": [
                    {
                        "session_reference": str(session.session_reference),
                        "created_at": session.created_at.isoformat(),
                        "last_seen_at": session.last_seen_at.isoformat(),
                        "expires_at": session.expires_at.isoformat(),
                        "ip_address": session.ip_address,
                        "user_agent": session.user_agent,
                    }
                    for session in sessions
                ],
                "events": [_audit_event_data(event) for event in events],
                "integrity": audit_integrity_status(),
            }
        )


class DeveloperSessionRevoke(APIView):
    authentication_classes = [StaffTokenAuthentication]
    permission_classes = [IsSecurityAdministrator]

    def post(self, request, session_reference):
        try:
            session = DeveloperSession.objects.get(
                session_reference=session_reference,
                revoked_at__isnull=True,
            )
        except DeveloperSession.DoesNotExist:
            return Response(
                {"detail": "Active developer session not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        with transaction.atomic():
            session.revoked_at = timezone.now()
            session.save(update_fields=["revoked_at"])
            write_security_event(
                actor_type=DeveloperSecurityAuditEvent.ActorType.SECURITY_ADMIN,
                actor=request.user.get_username(),
                action="developer_session_revoked",
                request=request,
                session_reference=session.session_reference,
            )
        return Response({"revoked": True})


class DeveloperAccessControlUpdate(APIView):
    authentication_classes = [StaffTokenAuthentication]
    permission_classes = [IsSecurityAdministrator]

    def post(self, request):
        if not isinstance(request.data, dict) or not isinstance(
            request.data.get("enabled"),
            bool,
        ):
            return Response(
                {"detail": "enabled must be a boolean."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        requested_enabled = request.data["enabled"]
        if requested_enabled and not settings.DEVELOPER_ACCESS_ENABLED:
            write_security_event(
                actor_type=DeveloperSecurityAuditEvent.ActorType.SECURITY_ADMIN,
                actor=request.user.get_username(),
                action="developer_access_enable_rejected",
                result="environment_configuration_invalid",
                request=request,
            )
            return Response(
                {
                    "detail": (
                        "Developer access must first be enabled with valid "
                        "backend environment configuration."
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )

        with transaction.atomic():
            control = DeveloperAccessControl.objects.select_for_update().get(pk=1)
            control.access_disabled = not requested_enabled
            control.updated_by = request.user
            control.save(update_fields=["access_disabled", "updated_by", "updated_at"])
            revoked_count = 0
            if not requested_enabled:
                revoked_count = DeveloperSession.objects.filter(
                    revoked_at__isnull=True,
                    expires_at__gt=timezone.now(),
                ).update(revoked_at=timezone.now())
            write_security_event(
                actor_type=DeveloperSecurityAuditEvent.ActorType.SECURITY_ADMIN,
                actor=request.user.get_username(),
                action=(
                    "developer_access_enabled"
                    if requested_enabled
                    else "developer_access_disabled"
                ),
                request=request,
                details={"revoked_session_count": revoked_count},
            )
        return Response(
            {
                "access_enabled": developer_access_is_enabled(),
                "environment_enabled": bool(settings.DEVELOPER_ACCESS_ENABLED),
            }
        )
