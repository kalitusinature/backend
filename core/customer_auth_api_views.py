import hashlib
import secrets
from datetime import timedelta

from google.auth.exceptions import GoogleAuthError, TransportError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import id_token
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.authentication import TokenAuthentication
from rest_framework.authtoken.models import Token
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from .authentication import issue_staff_token
from .customer_auth_serializers import (
    CustomerGoogleLoginSerializer,
    CustomerLoginSerializer,
    CustomerSignupSerializer,
    StaffLoginHandoffSerializer,
)
from .models import CustomerProfile, StaffLoginHandoff, StaffProfile


User = get_user_model()
HANDOFF_LIFETIME = timedelta(minutes=2)


class CustomerGoogleConfig(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)

    def get(self, request):
        return Response({"client_id": settings.GOOGLE_OAUTH_CLIENT_ID})


def customer_profile_data(user):
    profile, _ = CustomerProfile.objects.get_or_create(
        user=user,
        defaults={
            "full_name": user.get_full_name() or user.get_username(),
            "phone": "",
        },
    )
    return {
        "name": profile.full_name,
        "email": user.email,
        "phone": profile.phone,
    }


def create_staff_handoff(user):
    now = timezone.now()
    StaffLoginHandoff.objects.filter(
        expires_at__lt=now - timedelta(days=1)
    ).delete()
    code = secrets.token_urlsafe(32)
    StaffLoginHandoff.objects.create(
        user=user,
        code_digest=hashlib.sha256(code.encode("utf-8")).hexdigest(),
        expires_at=now + HANDOFF_LIFETIME,
    )
    return code


class CustomerSignup(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "customer_signup"

    def post(self, request):
        serializer = CustomerSignupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        email = data["email"]
        if User._default_manager.filter(
            Q(username__iexact=email) | Q(email__iexact=email)
        ).exists():
            return Response(
                {"detail": "An account already uses this email. Sign in to continue."},
                status=status.HTTP_409_CONFLICT,
            )

        try:
            with transaction.atomic():
                user = User._default_manager.create_user(
                    username=email,
                    email=email,
                    password=data["password"],
                    is_staff=False,
                    is_superuser=False,
                    is_active=True,
                )
                profile = CustomerProfile.objects.create(
                    user=user,
                    full_name=data["name"].strip(),
                    phone=data["phone"].strip(),
                )
                token = Token.objects.create(user=user)
        except IntegrityError:
            return Response(
                {"detail": "An account already uses this email. Sign in to continue."},
                status=status.HTTP_409_CONFLICT,
            )

        return Response(
            {
                "account_type": "customer",
                "token": token.key,
                "profile": {
                    "name": profile.full_name,
                    "email": user.email,
                    "phone": profile.phone,
                },
            },
            status=status.HTTP_201_CREATED,
        )


class CustomerLogin(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "customer_login"

    def post(self, request):
        serializer = CustomerLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        identifier = serializer.validated_data["identifier"].strip()
        user = User._default_manager.filter(username__iexact=identifier).first()
        if user is None:
            email_users = list(
                User._default_manager.filter(email__iexact=identifier).order_by("pk")[:2]
            )
            user = email_users[0] if len(email_users) == 1 else None
        authenticated_user = (
            authenticate(
                request,
                username=user.get_username(),
                password=serializer.validated_data["password"],
            )
            if user is not None
            else None
        )
        if authenticated_user is None:
            return Response(
                {"detail": "The email/username or password was not accepted."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        if authenticated_user.is_staff:
            code = create_staff_handoff(authenticated_user)
            return Response(
                {
                    "account_type": "staff",
                    "staff_handoff_code": code,
                    "staff_portal_url": settings.ADMIN_PORTAL_URL,
                }
            )

        profile = customer_profile_data(authenticated_user)
        token, _ = Token.objects.get_or_create(user=authenticated_user)
        return Response(
            {
                "account_type": "customer",
                "token": token.key,
                "profile": profile,
            }
        )


class CustomerGoogleLogin(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "customer_google_login"

    def post(self, request):
        client_id = settings.GOOGLE_OAUTH_CLIENT_ID
        if not client_id:
            return Response(
                {"detail": "Google sign-in is not configured."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        serializer = CustomerGoogleLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            claims = id_token.verify_oauth2_token(
                serializer.validated_data["credential"],
                GoogleAuthRequest(),
                audience=client_id,
            )
        except TransportError:
            return Response(
                {"detail": "Google sign-in is temporarily unavailable. Try again."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except (GoogleAuthError, ValueError):
            return Response(
                {"detail": "The Google sign-in credential is invalid or expired."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        email = claims.get("email")
        if (
            not isinstance(email, str)
            or not email.strip()
            or claims.get("email_verified") is not True
        ):
            return Response(
                {"detail": "Google sign-in requires a verified email address."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        email = email.strip().casefold()
        google_name = claims.get("name")
        full_name = (
            google_name.strip()[:120]
            if isinstance(google_name, str) and google_name.strip()
            else email
        )

        try:
            with transaction.atomic():
                email_users = list(
                    User._default_manager.filter(email__iexact=email)
                    .order_by("pk")[:2]
                )
                if len(email_users) > 1:
                    return Response(
                        {"detail": "This email is linked to multiple accounts. Contact support."},
                        status=status.HTTP_409_CONFLICT,
                    )

                user = email_users[0] if email_users else None
                if user is not None:
                    if user.is_staff or not user.is_active:
                        return Response(
                            {"detail": "This account cannot sign in as a customer."},
                            status=status.HTTP_403_FORBIDDEN,
                        )
                    profile, _ = CustomerProfile.objects.get_or_create(
                        user=user,
                        defaults={"full_name": full_name, "phone": ""},
                    )
                else:
                    if User._default_manager.filter(username__iexact=email).exists():
                        return Response(
                            {"detail": "This email is already used by another account."},
                            status=status.HTTP_409_CONFLICT,
                        )
                    user = User._default_manager.create_user(
                        username=email,
                        email=email,
                        password=None,
                        is_staff=False,
                        is_superuser=False,
                        is_active=True,
                    )
                    profile = CustomerProfile.objects.create(
                        user=user,
                        full_name=full_name,
                        phone="",
                    )
                token, _ = Token.objects.get_or_create(user=user)
        except IntegrityError:
            return Response(
                {"detail": "An account already uses this email. Please try signing in again."},
                status=status.HTTP_409_CONFLICT,
            )

        return Response(
            {
                "account_type": "customer",
                "token": token.key,
                "profile": {
                    "name": profile.full_name,
                    "email": user.email,
                    "phone": profile.phone,
                },
            }
        )


class CustomerAccount(APIView):
    authentication_classes = (TokenAuthentication,)
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        if request.user.is_staff:
            return Response(
                {"detail": "This endpoint is for customer accounts."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return Response(customer_profile_data(request.user))


class CustomerLogout(APIView):
    authentication_classes = (TokenAuthentication,)
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        request.auth.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class StaffLoginHandoffExchange(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "staff_handoff_exchange"

    @transaction.atomic
    def post(self, request):
        serializer = StaffLoginHandoffSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        code_digest = hashlib.sha256(
            serializer.validated_data["code"].encode("utf-8")
        ).hexdigest()
        handoff = (
            StaffLoginHandoff.objects.select_for_update()
            .select_related("user")
            .filter(
                code_digest=code_digest,
                consumed_at__isnull=True,
                expires_at__gt=timezone.now(),
                user__is_staff=True,
                user__is_active=True,
            )
            .first()
        )
        if handoff is None:
            return Response(
                {"detail": "This staff sign-in link is invalid or expired."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        handoff.consumed_at = timezone.now()
        handoff.save(update_fields=["consumed_at"])
        profile, _ = StaffProfile.objects.get_or_create(user=handoff.user)
        token = issue_staff_token(handoff.user)
        return Response(
            {
                "token": token.key,
                "username": handoff.user.get_username(),
                "must_change_password": profile.must_change_password,
            }
        )
