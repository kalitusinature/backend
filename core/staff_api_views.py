from datetime import datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model, password_validation
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.db.models import Count, Exists, OuterRef, Q
from django.db.models.functions import TruncDate
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from django.utils.crypto import get_random_string
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode
from django.utils import timezone
from rest_framework import generics, status
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAdminUser
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from .authentication import StaffTokenAuthentication, issue_staff_token
from .models import (
    Category,
    CustomerReview,
    GuestCartItem,
    LabelBatch,
    LabelIdentifier,
    Lodge,
    LodgeBlockout,
    LodgeImage,
    LodgeReservation,
    Order,
    OrderItem,
    Payment,
    PaymentReceipt,
    Product,
    ResortConfiguration,
    ReviewRequest,
    SalesDocument,
    SalesDocumentLine,
    StaffNotification,
    StaffProfile,
    StaffPushSubscription,
    StaffReservationRead,
    StaffRolePageGrant,
    SystemSettingsAuditLog,
)
from .category_utils import category_descendant_ids
from .catalog_cache import (
    invalidate_product_catalog_cache,
    product_catalog_cache_key,
    read_product_catalog_cache,
    store_product_catalog_cache,
)
from .order_inventory import deduct_order_inventory_once
from .page_access import (
    PAGE_ACCESS_IDS,
    PAGE_ACCESS_OPTIONS,
    LEGACY_ROLE_PAGE_IDS,
    SUPERUSER_ONLY_PAGE_IDS,
    effective_page_access,
    page_access_for_request,
)
from .reservation_notifications import (
    notify_new_reservation,
    notify_reservation_status,
)
from .email_notifications import (
    notify_order_updated,
    notify_staff_account_created,
    notify_staff_password_reset_complete,
    send_staff_password_reset_email,
)
from .sales_document_emails import (
    cottage_invoice_email_attempt_is_active,
    send_cottage_invoice_email,
)
from .push_notifications import (
    notify_new_reservation as notify_staff_new_reservation,
    notify_order_status as notify_staff_order_status,
    notify_reservation_staff_status,
)
from .reservation_rules import BOOKED_RESERVATION_STATUSES, validate_lodge_stay
from .staff_api_serializers import (
    _delete_cloudinary_image,
    _new_image_public_id,
    _upload_cloudinary_image,
    StaffAccountPasswordSerializer,
    StaffAccountSerializer,
    StaffCategorySerializer,
    StaffCreateSerializer,
    StaffCurrentPasswordSerializer,
    StaffLoginSerializer,
    StaffLodgeBlockoutSerializer,
    StaffLodgeSerializer,
    StaffOrderSerializer,
    StaffOrderUpdateSerializer,
    StaffPushSubscriptionDeleteSerializer,
    StaffPushSubscriptionSerializer,
    StaffProductSerializer,
    StaffRoleCreateSerializer,
    ResortConfigurationSerializer,
    StaffPasswordResetConfirmSerializer,
    StaffPasswordResetRequestSerializer,
    StaffReservationCreateSerializer,
    StaffReservationSerializer,
    StaffReservationUpdateSerializer,
    StaffSalesDocumentCreateSerializer,
    StaffSalesDocumentSerializer,
    StaffStatusSerializer,
    StaffUserSerializer,
)
from .settings_audit import record_settings_change


User = get_user_model()


class StaffApiPermission(IsAdminUser):
    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        needs_password_change = StaffProfile.objects.filter(
            user=request.user,
            must_change_password=True,
        ).exists()
        password_check_satisfied = not needs_password_change or getattr(
            view, "allow_password_change", False
        )
        pages = page_access_for_request(request)
        return password_check_satisfied and (
            pages is None
            or request.user.is_superuser
            or bool(effective_page_access(request.user).intersection(pages))
        )


class StaffSuperuserPermission(StaffApiPermission):
    def has_permission(self, request, view):
        return super().has_permission(request, view) and request.user.is_superuser


class StaffApiMixin:
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffApiPermission,)


class StaffReservationPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


def validate_blockout_conflicts(lodge, start_date, end_date):
    if LodgeReservation.objects.filter(
        lodge=lodge,
        status__in=BOOKED_RESERVATION_STATUSES,
        check_in__lt=end_date,
        check_out__gt=start_date,
    ).exists():
        raise ValidationError(
            {"start_date": "This period overlaps an active reservation. Resolve it first."}
        )


class StaffLogin(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "staff_login"

    def post(self, request):
        serializer = StaffLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = authenticate(
            request,
            username=serializer.validated_data["username"],
            password=serializer.validated_data["password"],
        )
        if user is None or not user.is_staff:
            return Response(
                {"detail": "Invalid staff credentials."},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        profile, _ = StaffProfile.objects.get_or_create(user=user)
        token = issue_staff_token(user)
        return Response(
            {
                "token": token.key,
                "username": user.get_username(),
                "must_change_password": profile.must_change_password,
            }
        )


class StaffPasswordResetRequest(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "staff_password_reset_request"

    def post(self, request):
        serializer = StaffPasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]
        users = User._default_manager.filter(
            email__iexact=email,
            is_staff=True,
            is_active=True,
        ).exclude(email="")
        for user in users:
            send_staff_password_reset_email(user)
        return Response(
            {
                "detail": (
                    "If an active staff account uses that email, "
                    "password reset instructions have been sent."
                )
            }
        )


class StaffPasswordResetConfirm(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "staff_password_reset_confirm"

    @transaction.atomic
    def post(self, request):
        serializer = StaffPasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            user_id = force_str(
                urlsafe_base64_decode(serializer.validated_data["uid"])
            )
            user = User._default_manager.get(
                pk=user_id,
                is_staff=True,
                is_active=True,
            )
        except (
            User.DoesNotExist,
            TypeError,
            ValueError,
            OverflowError,
            UnicodeDecodeError,
        ):
            return Response(
                {"detail": "This password-reset link is invalid or expired."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not default_token_generator.check_token(
            user, serializer.validated_data["token"]
        ):
            return Response(
                {"detail": "This password-reset link is invalid or expired."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        new_password = serializer.validated_data["new_password"]
        try:
            password_validation.validate_password(new_password, user)
        except DjangoValidationError as error:
            raise ValidationError({"new_password": error.messages}) from error

        user.set_password(new_password)
        user.save(update_fields=("password",))
        profile, _ = StaffProfile.objects.get_or_create(user=user)
        profile.must_change_password = False
        profile.save(update_fields=("must_change_password", "updated_at"))
        Token.objects.filter(user=user).delete()
        transaction.on_commit(
            lambda: notify_staff_password_reset_complete(user),
            robust=True,
        )
        return Response({"detail": "Your password has been reset. You can sign in."})


class StaffLogout(StaffApiMixin, APIView):
    allow_password_change = True

    def post(self, request):
        request.auth.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class StaffAccount(StaffApiMixin, APIView):
    allow_password_change = True

    def get(self, request):
        StaffProfile.objects.get_or_create(user=request.user)
        return Response(StaffAccountSerializer(request.user).data)

    def patch(self, request):
        StaffProfile.objects.get_or_create(user=request.user)
        serializer = StaffAccountSerializer(
            request.user,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class StaffAccountPasswordChange(StaffApiMixin, APIView):
    allow_password_change = True

    @transaction.atomic
    def post(self, request):
        serializer = StaffAccountPasswordSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        request.user.set_password(serializer.validated_data["new_password"])
        request.user.save(update_fields=("password",))

        profile, _ = StaffProfile.objects.get_or_create(user=request.user)
        profile.must_change_password = False
        profile.save(update_fields=("must_change_password", "updated_at"))

        Token.objects.filter(user=request.user).delete()
        token = Token.objects.create(user=request.user)
        return Response({"token": token.key})


class StaffAccountPasswordVerify(StaffApiMixin, APIView):
    allow_password_change = True

    def post(self, request):
        serializer = StaffCurrentPasswordSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


class StaffPushVapidPublicKey(StaffApiMixin, APIView):
    def get(self, request):
        if not all(
            (
                settings.VAPID_PUBLIC_KEY,
                settings.VAPID_PRIVATE_KEY,
                settings.VAPID_SUBJECT,
            )
        ):
            return Response(
                {"detail": "Background push notifications are not configured."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response({"public_key": settings.VAPID_PUBLIC_KEY})


class StaffPushSubscriptionView(StaffApiMixin, APIView):
    def post(self, request):
        if not all(
            (
                settings.VAPID_PUBLIC_KEY,
                settings.VAPID_PRIVATE_KEY,
                settings.VAPID_SUBJECT,
            )
        ):
            return Response(
                {"detail": "Background push notifications are not configured."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        serializer = StaffPushSubscriptionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        subscription_data = serializer.validated_data
        subscription, created = StaffPushSubscription.objects.update_or_create(
            endpoint=subscription_data["endpoint"],
            defaults={
                "user": request.user,
                "p256dh": subscription_data["keys"]["p256dh"],
                "auth": subscription_data["keys"]["auth"],
            },
        )
        return Response(
            {"enabled": True},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def delete(self, request):
        serializer = StaffPushSubscriptionDeleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        StaffPushSubscription.objects.filter(
            user=request.user,
            endpoint=serializer.validated_data["endpoint"],
        ).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class StaffAccountListCreate(StaffApiMixin, APIView):
    permission_classes = (StaffSuperuserPermission,)

    def get(self, request):
        users = User._default_manager.filter(is_staff=True).select_related(
            "staff_profile"
        ).prefetch_related("groups")
        return Response(StaffUserSerializer(users.order_by("username"), many=True).data)

    @transaction.atomic
    def post(self, request):
        serializer = StaffCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated_data = dict(serializer.validated_data)
        role_names = validated_data.pop("roles", [])
        temporary_password = get_random_string(8)
        user = User._default_manager.create_user(
            password=temporary_password,
            is_staff=True,
            **validated_data,
        )
        user.groups.set(Group.objects.filter(name__in=role_names))
        StaffProfile.objects.create(user=user, must_change_password=True)
        record_settings_change(
            request.user,
            "users",
            "user",
            user.pk,
            {
                "created": {
                    "old": None,
                    "new": {
                        "username": user.get_username(),
                        "email": user.email,
                        "roles": role_names,
                    },
                }
            },
            source="account_create",
        )
        created_by = request.user.get_username()
        transaction.on_commit(
            lambda: notify_staff_account_created(user.get_username(), created_by),
            robust=True,
        )
        return Response(
            {
                "staff": StaffUserSerializer(user).data,
                "temporary_password": temporary_password,
            },
            status=status.HTTP_201_CREATED,
        )


class StaffAccountDetail(StaffApiMixin, APIView):
    permission_classes = (StaffSuperuserPermission,)

    def delete(self, request, pk):
        user = get_object_or_404(User._default_manager, pk=pk, is_staff=True)
        if user.is_superuser:
            raise PermissionDenied("Superuser accounts cannot be deleted here.")
        if user.pk == request.user.pk:
            raise PermissionDenied("You cannot delete your own account.")

        try:
            with transaction.atomic():
                record_settings_change(
                    request.user,
                    "users",
                    "user",
                    user.pk,
                    {
                        "deleted": {
                            "old": {
                                "username": user.get_username(),
                                "email": user.email,
                            },
                            "new": None,
                        }
                    },
                    source="account_delete",
                )
                user.delete()
        except ProtectedError:
            return Response(
                {
                    "detail": (
                        "This account is linked to protected historical records and "
                        "cannot be deleted. Deactivate it instead to preserve those records."
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @transaction.atomic
    def patch(self, request, pk):
        user = get_object_or_404(User, pk=pk, is_staff=True)
        if user.is_superuser:
            raise PermissionDenied("Superuser accounts cannot be deactivated here.")
        if user.pk == request.user.pk:
            raise PermissionDenied("You cannot deactivate your own account.")

        serializer = StaffStatusSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        changes = {}
        if "is_active" in serializer.validated_data:
            is_active = serializer.validated_data["is_active"]
            if user.is_active != is_active:
                changes["is_active"] = {
                    "old": user.is_active,
                    "new": is_active,
                }
                user.is_active = is_active
                user.save(update_fields=("is_active",))
        if not user.is_active:
            Token.objects.filter(user=user).delete()
        if "roles" in serializer.validated_data:
            old_roles = list(user.groups.order_by("name").values_list("name", flat=True))
            new_roles = serializer.validated_data["roles"]
            if old_roles != sorted(new_roles):
                user.groups.set(Group.objects.filter(name__in=new_roles))
                changes["roles"] = {"old": old_roles, "new": sorted(new_roles)}
        record_settings_change(
            request.user,
            "users",
            "user",
            user.pk,
            changes,
            source="account_update",
        )
        StaffProfile.objects.get_or_create(user=user)
        return Response(StaffUserSerializer(user).data)


class StaffAccountPasswordReset(StaffApiMixin, APIView):
    permission_classes = (StaffSuperuserPermission,)

    @transaction.atomic
    def post(self, request, pk):
        user = get_object_or_404(User, pk=pk, is_staff=True)
        if user.is_superuser:
            raise PermissionDenied("Superuser passwords must be changed by their owner.")
        if user.pk == request.user.pk:
            raise PermissionDenied("Use Change password for your own account.")

        temporary_password = get_random_string(8)
        user.set_password(temporary_password)
        user.save(update_fields=("password",))

        profile, _ = StaffProfile.objects.get_or_create(user=user)
        profile.must_change_password = True
        profile.save(update_fields=("must_change_password", "updated_at"))
        Token.objects.filter(user=user).delete()
        record_settings_change(
            request.user,
            "users",
            "user",
            user.pk,
            {"password_reset": {"old": None, "new": True}},
            source="password_reset",
        )
        return Response(
            {
                "staff": StaffUserSerializer(user).data,
                "temporary_password": temporary_password,
            }
        )


class StaffAccountRoles(StaffApiMixin, APIView):
    permission_classes = (StaffSuperuserPermission,)

    def get(self, request):
        roles = Group.objects.annotate(
            user_count=Count("user", distinct=True),
            permission_count=Count("permissions", distinct=True),
        ).order_by("name")
        return Response(
            [
                {
                    "id": role.id,
                    "name": role.name,
                    "user_count": role.user_count,
                    "permission_count": role.permission_count,
                }
                for role in roles
            ]
        )

    @transaction.atomic
    def post(self, request):
        serializer = StaffRoleCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        role = Group.objects.create(name=serializer.validated_data["name"])
        record_settings_change(
            request.user,
            "role_page_access",
            "auth.Group",
            role.pk,
            {"created": {"old": None, "new": {"name": role.name}}},
            source="role_create",
        )
        return Response(
            {
                "id": role.pk,
                "name": role.name,
                "user_count": 0,
                "permission_count": 0,
                "pages": [],
            },
            status=status.HTTP_201_CREATED,
        )


class StaffPageAccessView(StaffApiMixin, APIView):
    allow_password_change = True

    def get(self, request):
        return Response(
            {
                "pages": sorted(effective_page_access(request.user)),
                "roles": list(
                    request.user.groups.order_by("name").values_list("name", flat=True)
                ),
                "is_superuser": request.user.is_superuser,
            }
        )


class StaffRolePageAccess(StaffApiMixin, APIView):
    permission_classes = (StaffSuperuserPermission,)

    def get(self, request, pk=None):
        roles = Group.objects.annotate(
            user_count=Count("user", distinct=True),
            permission_count=Count("permissions", distinct=True),
        ).order_by("name")
        grants = StaffRolePageGrant.objects.filter(
            page_id__in=PAGE_ACCESS_IDS - SUPERUSER_ONLY_PAGE_IDS
        ).values_list("group_id", "page_id")
        pages_by_group = {}
        for group_id, page_id in grants:
            pages_by_group.setdefault(group_id, []).append(page_id)
        return Response(
            {
                "pages": PAGE_ACCESS_OPTIONS,
                "roles": [
                    {
                        "id": role.pk,
                        "name": role.name,
                        "user_count": role.user_count,
                        "permission_count": role.permission_count,
                        "pages": sorted(pages_by_group.get(role.pk, [])),
                    }
                    for role in roles
                ],
            }
        )

    def put(self, request, pk):
        role = get_object_or_404(Group, pk=pk)
        page_ids = request.data.get("pages")
        if not isinstance(page_ids, list) or any(
            not isinstance(page_id, str) for page_id in page_ids
        ):
            raise ValidationError({"pages": "Provide a list of page identifiers."})
        if len(page_ids) != len(set(page_ids)):
            raise ValidationError({"pages": "Page identifiers must be unique."})
        allowed_pages = PAGE_ACCESS_IDS - SUPERUSER_ONLY_PAGE_IDS
        invalid_pages = sorted(set(page_ids) - allowed_pages - LEGACY_ROLE_PAGE_IDS)
        if invalid_pages:
            raise ValidationError({"pages": "One or more pages are not supported."})

        pages = sorted(set(page_ids) & allowed_pages)
        with transaction.atomic():
            old_pages = sorted(
                StaffRolePageGrant.objects.filter(group=role).values_list(
                    "page_id", flat=True
                )
            )
            StaffRolePageGrant.objects.filter(group=role).delete()
            StaffRolePageGrant.objects.bulk_create(
                [
                    StaffRolePageGrant(group=role, page_id=page_id)
                    for page_id in pages
                ]
            )
            record_settings_change(
                request.user,
                "role_page_access",
                "auth.Group",
                role.pk,
                {"pages": {"old": old_pages, "new": pages}},
                source="role_page_access",
            )
        return Response(
            {
                "id": role.pk,
                "name": role.name,
                "user_count": role.user_set.count(),
                "permission_count": role.permissions.count(),
                "pages": pages,
            }
        )


class SystemConfigurationView(StaffApiMixin, APIView):
    def get_permissions(self):
        permission = (
            StaffApiPermission
            if self.request.method in ("GET", "HEAD", "OPTIONS")
            else StaffSuperuserPermission
        )
        return [permission()]

    def get(self, request):
        configuration = ResortConfiguration.current()
        return Response(
            {
                "configuration": ResortConfigurationSerializer(configuration).data,
                "capabilities": {
                    "can_manage_business": request.user.is_superuser,
                    "can_manage_users": request.user.is_superuser,
                    "can_manage_accounting": request.user.is_superuser
                    or request.user.groups.filter(
                        name__in=("Purchasing Manager", "Purchasing Accountant")
                    ).exists(),
                },
            }
        )

    @transaction.atomic
    def patch(self, request):
        configuration = ResortConfiguration.current()
        serializer = ResortConfigurationSerializer(
            configuration, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        image_file = values.pop("image_file", None)
        remove_logo = values.pop("remove_logo", False)
        old_logo_public_id = configuration.business_logo_public_id
        old_logo_url = configuration.business_logo_url
        old_values = {
            field: getattr(configuration, field)
            for field in values
        }

        if image_file:
            image = _upload_cloudinary_image(
                image_file, _new_image_public_id("business")
            )
            values["business_logo_url"] = image["secure_url"]
            configuration.business_logo_public_id = image["public_id"]
        elif remove_logo:
            values["business_logo_url"] = ""
            configuration.business_logo_public_id = ""

        for field, value in values.items():
            setattr(configuration, field, value)
        configuration.updated_by = request.user
        configuration.save()

        changes = {
            field: {
                "old": old_value,
                "new": getattr(configuration, field),
            }
            for field, old_value in old_values.items()
            if old_value != getattr(configuration, field)
        }
        if configuration.business_logo_url != old_logo_url:
            changes["business_logo_url"] = {
                "old": old_logo_url,
                "new": configuration.business_logo_url,
            }
        business_fields = {
            "business_name",
            "trading_name",
            "business_logo_url",
            "business_address",
            "district",
            "city",
            "country",
            "business_phone",
            "business_email",
            "website",
            "registration_number",
            "tax_identification_number",
            "business_description",
            "authorized_representative",
        }
        record_settings_change(
            request.user,
            "business"
            if any(field in business_fields for field in changes)
            else "general",
            "configuration",
            configuration.pk,
            changes,
        )
        if old_logo_public_id and old_logo_public_id != configuration.business_logo_public_id:
            transaction.on_commit(
                lambda: _delete_cloudinary_image(old_logo_public_id)
            )
        cache.delete("system_settings.time_zone")
        return Response(
            {
                "configuration": ResortConfigurationSerializer(configuration).data,
                "capabilities": {
                    "can_manage_business": True,
                    "can_manage_users": True,
                    "can_manage_accounting": True,
                },
            }
        )


class SystemSettingsAuditLogView(StaffApiMixin, APIView):
    permission_classes = (StaffSuperuserPermission,)

    def get(self, request):
        logs = SystemSettingsAuditLog.objects.select_related("actor")
        category = request.query_params.get("category")
        if category:
            logs = logs.filter(category=category)
        entries = logs[:100]
        return Response(
            [
                {
                    "id": entry.id,
                    "category": entry.category,
                    "target_type": entry.target_type,
                    "target_id": entry.target_id,
                    "changes": entry.changes,
                    "source": entry.source,
                    "actor": entry.actor.get_username(),
                    "created_at": entry.created_at,
                }
                for entry in entries
            ]
        )


class StaffDashboard(StaffApiMixin, APIView):
    def get(self, request):
        active_orders = Order.objects.filter(archived_at__isnull=True)
        today = timezone.localdate()
        trend_start = today - timedelta(days=13)
        order_status_counts = {
            entry["status"]: entry["count"]
            for entry in active_orders.values("status").annotate(count=Count("id"))
        }
        reservation_status_counts = {
            entry["status"]: entry["count"]
            for entry in LodgeReservation.objects.values("status").annotate(
                count=Count("id")
            )
        }
        order_activity = {
            entry["date"]: entry["count"]
            for entry in active_orders.filter(
                created_at__date__gte=trend_start,
                created_at__date__lte=today,
            )
            .annotate(
                date=TruncDate(
                    "created_at",
                    tzinfo=timezone.get_current_timezone(),
                )
            )
            .values("date")
            .annotate(count=Count("id"))
        }
        reservation_activity = {
            entry["date"]: entry["count"]
            for entry in LodgeReservation.objects.filter(
                created_at__date__gte=trend_start,
                created_at__date__lte=today,
            )
            .annotate(
                date=TruncDate(
                    "created_at",
                    tzinfo=timezone.get_current_timezone(),
                )
            )
            .values("date")
            .annotate(count=Count("id"))
        }
        activity_trend = []
        for day_offset in range(14):
            date = trend_start + timedelta(days=day_offset)
            activity_trend.append(
                {
                    "date": date.isoformat(),
                    "orders": order_activity.get(date, 0),
                    "reservations": reservation_activity.get(date, 0),
                }
            )
        return Response(
            {
                "orders_total": active_orders.count(),
                "orders_by_status": order_status_counts,
                "new_orders": active_orders.filter(status=Order.Status.NEW).count(),
                "reservations_total": sum(reservation_status_counts.values()),
                "reservations_by_status": reservation_status_counts,
                "pending_reservations": reservation_status_counts.get(
                    LodgeReservation.Status.PENDING, 0
                ),
                "activity_trend": activity_trend,
                "products_total": Product.objects.count(),
                "categories_total": Category.objects.count(),
                "lodges_total": Lodge.objects.count(),
                "recent_orders": StaffOrderSerializer(
                    active_orders.prefetch_related("items", "payments")[:5], many=True
                ).data,
                "recent_reservations": StaffReservationSerializer(
                    LodgeReservation.objects.select_related("lodge").prefetch_related(
                        "payments"
                    )[:5],
                    many=True,
                ).data,
            }
        )


class StaffOrderList(StaffApiMixin, generics.ListAPIView):
    serializer_class = StaffOrderSerializer

    def get_queryset(self):
        queryset = Order.objects.filter(archived_at__isnull=True).prefetch_related(
            "items", "payments"
        )
        queryset = queryset.exclude(
            order_type=Order.OrderType.EXTERNAL_BUSINESS
        )
        status_filter = self.request.query_params.get("status")
        if status_filter and status_filter != "all":
            if status_filter not in Order.Status.values:
                raise ValidationError({"status": "Unknown order status."})
            queryset = queryset.filter(status=status_filter)
        query = self.request.query_params.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(number__icontains=query)
                | Q(guest_name__icontains=query)
                | Q(phone__icontains=query)
                | Q(email__icontains=query)
            )
        date_filter = self.request.query_params.get("date")
        month_filter = self.request.query_params.get("month")
        if date_filter and month_filter:
            raise ValidationError(
                {"date": "Choose either a single date or a month, not both."}
            )
        if date_filter:
            parsed_date = parse_date(date_filter)
            if not parsed_date:
                raise ValidationError({"date": "Use YYYY-MM-DD format."})
            queryset = queryset.filter(created_at__date=parsed_date)
        if month_filter:
            try:
                parsed_month = datetime.strptime(month_filter, "%Y-%m")
            except ValueError as error:
                raise ValidationError({"month": "Use YYYY-MM format."}) from error
            if parsed_month.strftime("%Y-%m") != month_filter:
                raise ValidationError({"month": "Use YYYY-MM format."})
            queryset = queryset.filter(
                created_at__year=parsed_month.year,
                created_at__month=parsed_month.month,
            )
        return queryset

    @transaction.atomic
    def delete(self, request, *args, **kwargs):
        order_ids = request.data.get("ids")
        if (
            not isinstance(order_ids, list)
            or not order_ids
            or any(
                isinstance(order_id, bool) or not isinstance(order_id, int)
                for order_id in order_ids
            )
        ):
            raise ValidationError({"ids": "Provide a non-empty list of order IDs."})

        order_ids = list(dict.fromkeys(order_ids))
        orders = list(
            Order.objects.select_for_update().filter(
                pk__in=order_ids,
                archived_at__isnull=True,
            )
        )
        if len(orders) != len(order_ids):
            raise ValidationError(
                {"ids": "One or more orders no longer exist. Reload the order list."}
            )
        archived_at = timezone.now()
        Order.objects.filter(
            pk__in=order_ids,
            archived_at__isnull=True,
        ).update(archived_at=archived_at, updated_at=archived_at)
        return Response(
            {"archived_count": len(orders)},
            status=status.HTTP_200_OK,
        )


class StaffOrderUpdate(StaffApiMixin, generics.UpdateAPIView):
    queryset = Order.objects.select_for_update().filter(archived_at__isnull=True)
    serializer_class = StaffOrderUpdateSerializer
    http_method_names = ("patch", "options", "head")

    def _deduct_inventory_once(self, order):
        deduct_order_inventory_once(order, self.request.user)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        order = serializer.instance
        previous_status = order.status
        previous_payment_status = order.payment_status
        updated = serializer.save()
        if updated.status != previous_status:
            self._deduct_inventory_once(updated)
        if (
            updated.order_type == Order.OrderType.FARM_SALE
            and previous_status != Order.Status.COMPLETED
            and updated.status == Order.Status.COMPLETED
        ):
            from .order_accounting import post_farm_sale_on_fulfillment

            post_farm_sale_on_fulfillment(updated, self.request.user)
        if (
            updated.status != previous_status
            or updated.payment_status != previous_payment_status
        ):
            transaction.on_commit(
                lambda: notify_order_updated(
                    updated,
                    previous_status,
                    previous_payment_status,
                ),
                robust=True,
            )
        if updated.status != previous_status:
            transaction.on_commit(
                lambda: notify_staff_order_status(updated, previous_status),
                robust=True,
            )
        if (
            updated.status == Order.Status.CANCELLED
            and previous_status != Order.Status.CANCELLED
        ):
            self._reverse_inventory_for_cancelled_order(updated, previous_status)

    def _reverse_inventory_for_cancelled_order(self, order, previous_status):
        from purchasing.models import InventoryStockMovement
        from purchasing.services import post_inventory_movement

        movements = InventoryStockMovement.objects.filter(
            source_type="order",
            source_id=str(order.pk),
            quantity_out__gt=0,
            reversal_of__isnull=True,
        ).select_related("item", "location", "consumed_product", "batch")
        was_prepared = previous_status in (
            Order.Status.PREPARING,
            Order.Status.READY,
            Order.Status.COMPLETED,
        )
        for movement in movements:
            if movement.reversal_movements.exists():
                continue
            reason = (
                f"Cancellation reversal for order {order.number}"
                if not was_prepared
                else f"Cancellation after preparation for order {order.number}"
            )
            post_inventory_movement(
                item=movement.item,
                location=movement.location,
                movement_type=InventoryStockMovement.MovementType.REVERSAL,
                quantity_in=movement.quantity_out,
                unit_cost_ugx=movement.unit_cost_ugx,
                reason=reason,
                actor=self.request.user,
                source_type="order_cancellation",
                source_id=str(order.pk),
                idempotency_key=f"order-cancel:{order.pk}:{movement.pk}:reversal",
                batch=movement.batch,
                consumed_product=movement.consumed_product,
                department=movement.department,
                reversal_of=movement,
            )
            if was_prepared:
                post_inventory_movement(
                    item=movement.item,
                    location=movement.location,
                    movement_type=InventoryStockMovement.MovementType.WASTAGE,
                    quantity_out=movement.quantity_out,
                    unit_cost_ugx=movement.unit_cost_ugx,
                    reason=f"Prepared stock wasted after cancellation of order {order.number}",
                    actor=self.request.user,
                    source_type="order_cancellation",
                    source_id=str(order.pk),
                    idempotency_key=f"order-cancel:{order.pk}:{movement.pk}:wastage",
                    consumed_product=movement.consumed_product,
                    department=movement.department,
                )


class StaffProductListCreate(StaffApiMixin, generics.ListCreateAPIView):
    queryset = Product.objects.select_related("category").prefetch_related(
        "categories__parent"
    )
    serializer_class = StaffProductSerializer

    def list(self, request, *args, **kwargs):
        cache_key = product_catalog_cache_key(request, "staff-products")
        cached_data = read_product_catalog_cache(cache_key)
        if cached_data is not None:
            return Response(cached_data)

        response = super().list(request, *args, **kwargs)
        if response.status_code == status.HTTP_200_OK:
            store_product_catalog_cache(cache_key, response.data)
        return response

    def perform_create(self, serializer):
        serializer.save()
        transaction.on_commit(invalidate_product_catalog_cache)

    def get_queryset(self):
        queryset = super().get_queryset()
        category_id = self.request.query_params.get("category")
        if not category_id:
            return queryset
        try:
            category_id = int(category_id)
        except ValueError as error:
            raise ValidationError({"category": "Enter a valid category ID."}) from error
        if category_id < 1:
            raise ValidationError({"category": "Enter a valid category ID."})

        category_ids = category_descendant_ids(category_id)
        return queryset.filter(
            Q(category_id__in=category_ids) | Q(categories__in=category_ids)
        ).distinct()


class StaffSalesDocumentListCreate(StaffApiMixin, APIView):
    category = None

    def get(self, request):
        queryset = SalesDocument.objects.filter(category=self.category).select_related(
            "lodge", "reservation"
        ).prefetch_related("items")
        query = request.query_params.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(number__icontains=query)
                | Q(customer_name__icontains=query)
                | Q(customer_phone__icontains=query)
                | Q(service__icontains=query)
                | Q(lodge__name__icontains=query)
                | Q(reservation__reference__icontains=query)
            )
        document_type = request.query_params.get("document_type", "")
        if document_type:
            if document_type not in SalesDocument.DocumentType.values:
                raise ValidationError({"document_type": "Unknown document type."})
            queryset = queryset.filter(document_type=document_type)
        paginator = PageNumberPagination()
        paginator.page_size = 20
        paginator.page_size_query_param = "page_size"
        paginator.max_page_size = 100
        page = paginator.paginate_queryset(queryset, request, view=self)
        data = StaffSalesDocumentSerializer(page, many=True).data
        return paginator.get_paginated_response(data)

    def post(self, request):
        if self.category not in SalesDocument.Category.values:
            raise ValidationError({"category": "Unknown document category."})
        with transaction.atomic():
            serializer = StaffSalesDocumentCreateSerializer(
                data=request.data,
                context={"request": request, "category": self.category},
            )
            serializer.is_valid(raise_exception=True)
            document = serializer.save()
            send_invoice_email = (
                document.category in (
                    SalesDocument.Category.COTTAGE,
                    SalesDocument.Category.OTHERS,
                )
                and document.document_type == SalesDocument.DocumentType.INVOICE
            )
            if send_invoice_email:
                document.invoice_email_status = SalesDocument.InvoiceEmailStatus.PENDING
                document.invoice_email_recipient = document.customer_email
                document.save(
                    update_fields=(
                        "invoice_email_status",
                        "invoice_email_recipient",
                    )
                )
        if send_invoice_email:
            send_cottage_invoice_email(document.pk)
            document.refresh_from_db()
        return Response(
            StaffSalesDocumentSerializer(document).data,
            status=status.HTTP_201_CREATED,
        )


class StaffInvoiceResponsiblePeople(StaffApiMixin, APIView):
    def get(self, request):
        users = User._default_manager.filter(
            is_staff=True,
            is_active=True,
        ).order_by("first_name", "last_name", "username")
        return Response(
            [
                {
                    "id": user.pk,
                    "name": user.get_full_name().strip() or user.get_username(),
                }
                for user in users
            ]
        )


def _reverse_sales_document_journal_entries(order, payment_ids, actor):
    from purchasing.models import JournalEntry
    from purchasing.services import create_journal_entry

    sources = []
    if order.order_type == Order.OrderType.EXTERNAL_BUSINESS:
        sources.append(("external_order_sale", order.pk))
        if not _external_order_has_consumed_stock(order):
            sources.append(("external_order_cogs", order.pk))
        sources.extend(
            ("external_order_payment", payment_id) for payment_id in payment_ids
        )
    elif order.order_type == Order.OrderType.FARM_SALE:
        sources.append((JournalEntry.SourceType.FARM_SALE, order.pk))
        sources.extend(
            (JournalEntry.SourceType.FARM_SALE_PAYMENT, payment_id)
            for payment_id in payment_ids
        )

    for source_type, source_id in sources:
        original = JournalEntry.objects.filter(
            source_type=source_type,
            source_id=source_id,
        ).first()
        if not original or JournalEntry.objects.filter(reversal_of=original).exists():
            continue

        lines = list(original.lines.select_related("account").all())
        if not lines:
            raise ValidationError(
                {
                    "accounting": (
                        f"Journal entry {original.reference} has no lines to reverse."
                    )
                }
            )
        create_journal_entry(
            source_type="sales_document_deletion",
            source_id=original.pk,
            entry_date=timezone.localdate(),
            memo=f"Deletion reversal of {original.reference}",
            actor=actor,
            reversal_of=original,
            entries=[
                (
                    line.account,
                    line.credit_ugx,
                    line.debit_ugx,
                    f"Deletion reversal: {line.description}",
                )
                for line in lines
            ],
        )


def _external_order_has_consumed_stock(order):
    from purchasing.models import InventoryStockMovement

    return (
        InventoryStockMovement.objects.filter(
            source_type__in=("external_order", "order"),
            source_id=str(order.pk),
            movement_type__in=(
                InventoryStockMovement.MovementType.SALES,
                InventoryStockMovement.MovementType.WASTAGE,
            ),
            quantity_out__gt=0,
        ).exists()
        or order.external_ingredients.filter(consumed_quantity__gt=0).exists()
    )


def _reverse_external_order_inventory(order, actor):
    from purchasing.models import InventoryStockMovement
    from purchasing.services import post_inventory_movement

    movements = list(
        InventoryStockMovement.objects.filter(
            source_type__in=("external_order", "order"),
            source_id=str(order.pk),
            quantity_out__gt=0,
            reversal_of__isnull=True,
        ).select_related("item", "location", "consumed_product", "batch")
    )
    was_prepared = any(
        movement.movement_type
        in (
            InventoryStockMovement.MovementType.SALES,
            InventoryStockMovement.MovementType.WASTAGE,
        )
        for movement in movements
    )
    for movement in movements:
        if movement.reversal_movements.exists():
            continue
        post_inventory_movement(
            item=movement.item,
            location=movement.location,
            movement_type=InventoryStockMovement.MovementType.REVERSAL,
            quantity_in=movement.quantity_out,
            unit_cost_ugx=movement.unit_cost_ugx,
            reason=f"Deletion reversal for external order {order.number}",
            actor=actor,
            source_type="external_order_deletion",
            source_id=str(order.pk),
            idempotency_key=f"invoice-delete:{order.pk}:{movement.pk}:reversal",
            batch=movement.batch,
            consumed_product=movement.consumed_product,
            department="external_business",
            reversal_of=movement,
        )
        if was_prepared:
            post_inventory_movement(
                item=movement.item,
                location=movement.location,
                movement_type=InventoryStockMovement.MovementType.WASTAGE,
                quantity_out=movement.quantity_out,
                unit_cost_ugx=movement.unit_cost_ugx,
                reason=f"Prepared stock retained after deletion of {order.number}",
                actor=actor,
                source_type="external_order_deletion",
                source_id=str(order.pk),
                idempotency_key=f"invoice-delete:{order.pk}:{movement.pk}:wastage",
                consumed_product=movement.consumed_product,
                department="external_business",
            )


def _delete_sales_document_records(documents, actor):
    from .models import Payment, PaymentReceipt, StaffNotification
    from purchasing.models import (
        ExternalOrderActivity,
        ExternalOrderDelivery,
        ExternalOrderDeliveryLine,
        ExternalOrderIngredient,
        StockDeduction,
    )

    document_ids = [document.pk for document in documents]
    order_ids = {
        document.external_order_id
        for document in documents
        if document.external_order_id
    }
    reservation_ids = {
        document.reservation_id
        for document in documents
        if document.reservation_id
    }
    orders = list(Order.objects.select_for_update().filter(pk__in=order_ids))
    reservations = list(
        LodgeReservation.objects.select_for_update().filter(pk__in=reservation_ids)
    )
    for order in orders:
        payments = list(Payment.objects.select_for_update().filter(order=order))
        payment_ids = [payment.pk for payment in payments]
        _reverse_sales_document_journal_entries(order, payment_ids, actor)
        if (
            order.order_type == Order.OrderType.EXTERNAL_BUSINESS
            and order.status != Order.Status.COMPLETED
        ):
            _reverse_external_order_inventory(order, actor)

        PaymentReceipt.objects.filter(payment_id__in=payment_ids).delete()
        Payment.objects.filter(pk__in=payment_ids).delete()
        ExternalOrderDeliveryLine.objects.filter(delivery__order=order).delete()
        ExternalOrderDelivery.objects.filter(order=order).delete()
        ExternalOrderIngredient.objects.filter(order=order).delete()
        ExternalOrderActivity.objects.filter(order=order).delete()
        StockDeduction.objects.filter(order=order).delete()
        StaffNotification.objects.filter(
            related_type="order",
            related_id=str(order.pk),
        ).delete()

    for reservation in reservations:
        payments = list(
            Payment.objects.select_for_update().filter(reservation=reservation)
        )
        payment_ids = [payment.pk for payment in payments]
        PaymentReceipt.objects.filter(payment_id__in=payment_ids).delete()
        Payment.objects.filter(pk__in=payment_ids).delete()
        StaffNotification.objects.filter(
            related_type="reservation",
            related_id=str(reservation.pk),
        ).delete()

    SalesDocument.objects.filter(pk__in=document_ids).delete()
    for order in orders:
        order.delete()
    for reservation in reservations:
        reservation.delete()


class StaffSalesDocumentDetail(StaffApiMixin, APIView):
    category = None

    @transaction.atomic
    def delete(self, request, pk):
        if self.category not in SalesDocument.Category.values:
            raise ValidationError({"category": "Unknown document category."})
        document = get_object_or_404(
            SalesDocument.objects.select_for_update(),
            pk=pk,
            category=self.category,
        )
        related_filter = Q(pk=document.pk)
        if document.external_order_id is not None:
            related_filter |= Q(external_order_id=document.external_order_id)
        if document.reservation_id is not None:
            related_filter |= Q(reservation_id=document.reservation_id)
        related_documents = SalesDocument.objects.select_for_update().filter(
            related_filter
        )
        if any(
            cottage_invoice_email_attempt_is_active(related_document)
            for related_document in related_documents
        ):
            return Response(
                {
                    "detail": (
                        "The cottage invoice email is being sent. "
                        "Try deleting it again later."
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )
        _delete_sales_document_records(list(related_documents), request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class StaffCottageInvoiceEmailResend(StaffApiMixin, APIView):
    def post(self, request, pk):
        with transaction.atomic():
            document = get_object_or_404(
                SalesDocument.objects.select_for_update(),
                pk=pk,
                document_type=SalesDocument.DocumentType.INVOICE,
            )
            if document.category not in (
                SalesDocument.Category.COTTAGE,
                SalesDocument.Category.OTHERS,
            ):
                raise ValidationError({"category": "This document cannot use the booking confirmation email."})
            if cottage_invoice_email_attempt_is_active(document):
                return Response(
                    {"detail": "The invoice email is already being sent."},
                    status=status.HTTP_409_CONFLICT,
                )
            document.invoice_email_status = SalesDocument.InvoiceEmailStatus.PENDING
            document.invoice_email_recipient = document.customer_email
            document.invoice_email_error = ""
            document.save(
                update_fields=(
                    "invoice_email_status",
                    "invoice_email_recipient",
                    "invoice_email_error",
                )
            )
        send_cottage_invoice_email(document.pk, force=True)
        document.refresh_from_db()
        return Response(StaffSalesDocumentSerializer(document).data)


class StaffProductDetail(StaffApiMixin, generics.RetrieveUpdateDestroyAPIView):
    queryset = Product.objects.select_related("category")
    serializer_class = StaffProductSerializer
    http_method_names = ("get", "patch", "put", "delete", "options", "head")

    def perform_update(self, serializer):
        serializer.save()
        transaction.on_commit(invalidate_product_catalog_cache)

    @transaction.atomic
    def perform_destroy(self, instance):
        if self.request.user.is_superuser:
            from purchasing.models import RecipeCostHistory, RecipeVersion

            RecipeVersion.objects.filter(recipe__product=instance).delete()
            RecipeCostHistory.objects.filter(recipe__product=instance).delete()
            LabelIdentifier.objects.filter(product=instance).delete()
            LabelBatch.objects.filter(product=instance).delete()
            ReviewRequest.objects.filter(product=instance).delete()
        else:
            active_orders = OrderItem.objects.filter(
                product=instance,
                order__status__in=(
                    Order.Status.NEW,
                    Order.Status.ACCEPTED,
                    Order.Status.PREPARING,
                    Order.Status.READY,
                    Order.Status.PARTIALLY_DELIVERED,
                ),
            )
            linked_records = [
                (GuestCartItem.objects.filter(product=instance), "active guest carts"),
                (active_orders, "active orders"),
                (CustomerReview.objects.filter(product=instance), "customer reviews"),
            ]
            linked = [label for queryset, label in linked_records if queryset.exists()]
            if linked:
                raise ValidationError(
                    {
                        "detail": (
                            f"Cannot delete this menu item while it is linked to "
                            f"{', '.join(linked)}. Remove those references first."
                        )
                    }
                )

        public_id = instance.image_public_id
        instance.delete()
        transaction.on_commit(invalidate_product_catalog_cache)
        if public_id:
            transaction.on_commit(
                lambda public_id=public_id: _delete_cloudinary_image(public_id)
            )


class StaffCategoryListCreate(StaffApiMixin, generics.ListCreateAPIView):
    queryset = Category.objects.select_related("parent").annotate(
        item_count=Count("menu_items", distinct=True)
    )
    serializer_class = StaffCategorySerializer

    def list(self, request, *args, **kwargs):
        cache_key = product_catalog_cache_key(request, "staff-categories")
        cached_data = read_product_catalog_cache(cache_key)
        if cached_data is not None:
            return Response(cached_data)

        response = super().list(request, *args, **kwargs)
        if response.status_code == status.HTTP_200_OK:
            store_product_catalog_cache(cache_key, response.data)
        return response

    def perform_create(self, serializer):
        serializer.save()
        transaction.on_commit(invalidate_product_catalog_cache)


class StaffCategoryDetail(StaffApiMixin, generics.RetrieveUpdateDestroyAPIView):
    queryset = Category.objects.select_related("parent")
    serializer_class = StaffCategorySerializer
    http_method_names = ("get", "patch", "put", "delete", "options", "head")

    def perform_update(self, serializer):
        serializer.save()
        transaction.on_commit(invalidate_product_catalog_cache)

    @transaction.atomic
    def perform_destroy(self, instance):
        related_category_ids = category_descendant_ids(instance.pk)
        if Product.objects.filter(category__in=related_category_ids).exists():
            raise ValidationError(
                {
                    "detail": (
                        "Move menu items with a primary category in this category "
                        "tree before deleting it."
                    )
                }
            )
        category_parents = dict(
            Category.objects.filter(pk__in=related_category_ids).values_list(
                "pk", "parent_id"
            )
        )

        def category_depth(category_id):
            depth = 0
            parent_id = category_parents.get(category_id)
            visited = set()
            while parent_id in category_parents and parent_id not in visited:
                visited.add(parent_id)
                depth += 1
                parent_id = category_parents[parent_id]
            return depth

        descendant_ids = related_category_ids - {instance.pk}
        for category_id in sorted(
            descendant_ids,
            key=category_depth,
            reverse=True,
        ):
            Category.objects.filter(pk=category_id).delete()
        instance.delete()
        transaction.on_commit(invalidate_product_catalog_cache)


class StaffLodgeListCreate(StaffApiMixin, generics.ListCreateAPIView):
    queryset = Lodge.objects.prefetch_related("images").all()
    serializer_class = StaffLodgeSerializer


class StaffLodgeDetail(StaffApiMixin, generics.RetrieveUpdateDestroyAPIView):
    queryset = Lodge.objects.prefetch_related("images").all()
    serializer_class = StaffLodgeSerializer
    http_method_names = ("get", "patch", "put", "delete", "options", "head")

    @transaction.atomic
    def perform_destroy(self, instance):
        linked_records = (
            (LodgeReservation.objects.filter(lodge=instance), "reservations"),
            (SalesDocument.objects.filter(lodge=instance), "saved invoices or receipts"),
            (CustomerReview.objects.filter(lodge=instance), "customer reviews"),
        )
        linked = [label for queryset, label in linked_records if queryset.exists()]
        if linked:
            raise ValidationError(
                {
                    "detail": (
                        f"Cannot delete this cottage while it has {', '.join(linked)}. "
                        "Hide it instead or remove those references first."
                    )
                }
            )

        public_ids = {
            image.image_public_id
            for image in LodgeImage.objects.filter(lodge=instance)
            if image.image_public_id
        }
        if instance.image_public_id:
            public_ids.add(instance.image_public_id)
        instance.delete()
        for public_id in public_ids:
            transaction.on_commit(
                lambda public_id=public_id: _delete_cloudinary_image(public_id)
            )


class StaffReservationList(StaffApiMixin, generics.ListCreateAPIView):
    pagination_class = StaffReservationPagination

    def get_serializer_class(self):
        if self.request.method == "POST":
            return StaffReservationCreateSerializer
        return StaffReservationSerializer

    def get_queryset(self):
        queryset = LodgeReservation.objects.select_related("lodge").prefetch_related(
            "payments"
        )
        status_filter = self.request.query_params.get("status")
        if status_filter and status_filter != "all":
            if status_filter not in LodgeReservation.Status.values:
                raise ValidationError({"status": "Unknown reservation status."})
            queryset = queryset.filter(status=status_filter)
        source_filter = self.request.query_params.get("source")
        if source_filter:
            if source_filter not in LodgeReservation.Source.values:
                raise ValidationError({"source": "Unknown reservation source."})
            queryset = queryset.filter(source=source_filter)
        lodge_filter = self.request.query_params.get("lodge")
        if lodge_filter:
            try:
                lodge_id = int(lodge_filter)
            except ValueError as error:
                raise ValidationError({"lodge": "Provide a valid lodge ID."}) from error
            queryset = queryset.filter(lodge_id=lodge_id)
        query = self.request.query_params.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(guest_name__icontains=query)
                | Q(phone__icontains=query)
                | Q(reference__icontains=query)
            )
        start_value = self.request.query_params.get("start_date")
        end_value = self.request.query_params.get("end_date")
        start = parse_date(start_value) if start_value else None
        end = parse_date(end_value) if end_value else None
        if start_value and not start:
            raise ValidationError({"start_date": "Use YYYY-MM-DD format."})
        if end_value and not end:
            raise ValidationError({"end_date": "Use YYYY-MM-DD format."})
        if start and end and end < start:
            raise ValidationError({"end_date": "End date must not be before start date."})
        if start:
            queryset = queryset.filter(check_out__gt=start)
        if end:
            queryset = queryset.filter(check_in__lte=end)
        ordering = self.request.query_params.get("ordering", "-created_at")
        allowed_ordering = {
            "check_in",
            "-check_in",
            "created_at",
            "-created_at",
        }
        if ordering not in allowed_ordering:
            raise ValidationError(
                {"ordering": "Use check_in, -check_in, created_at, or -created_at."}
            )
        queryset = queryset.order_by(ordering, "id")
        return queryset

    @transaction.atomic
    def perform_create(self, serializer):
        data = serializer.validated_data
        lodge = Lodge.objects.select_for_update().get(pk=data["lodge"].pk)
        status_value = data.get("status", LodgeReservation.Status.PENDING)
        validate_lodge_stay(
            lodge=lodge,
            check_in=data["check_in"],
            check_out=data["check_out"],
            adults=data.get("adults", 1),
            children=data.get("children", 0),
            status=status_value,
        )
        reservation = serializer.save()
        transaction.on_commit(
            lambda: notify_new_reservation(reservation),
            robust=True,
        )
        if reservation.status == LodgeReservation.Status.PENDING:
            transaction.on_commit(
                lambda: notify_staff_new_reservation(reservation),
                robust=True,
            )


class StaffReservationUnreadCount(StaffApiMixin, APIView):
    def get(self, request):
        reads = StaffReservationRead.objects.filter(
            user=request.user,
            reservation_id=OuterRef("pk"),
        )
        count = (
            LodgeReservation.objects.filter(
                status=LodgeReservation.Status.PENDING,
            )
            .annotate(is_read=Exists(reads))
            .filter(is_read=False)
            .count()
        )
        return Response({"count": count})


class StaffReservationMarkRead(StaffApiMixin, APIView):
    def post(self, request):
        unread_ids = list(
            LodgeReservation.objects.filter(
                status=LodgeReservation.Status.PENDING,
            )
            .exclude(
                pk__in=StaffReservationRead.objects.filter(
                    user=request.user,
                ).values("reservation_id")
            )
            .values_list("pk", flat=True)
        )
        StaffReservationRead.objects.bulk_create(
            [
                StaffReservationRead(
                    user=request.user,
                    reservation_id=reservation_id,
                )
                for reservation_id in unread_ids
            ],
            ignore_conflicts=True,
        )
        return Response({"marked_read": len(unread_ids)})


class StaffReservationCalendar(StaffApiMixin, APIView):
    def get(self, request):
        start_value = request.query_params.get("start")
        end_value = request.query_params.get("end")
        start = parse_date(start_value) if start_value else None
        end = parse_date(end_value) if end_value else None
        if not start or not end or end <= start:
            raise ValidationError(
                {"dates": "Provide a valid start and exclusive end date."}
            )
        if (end - start).days > 93:
            raise ValidationError({"end": "Calendar range cannot exceed 93 days."})
        reservations = LodgeReservation.objects.filter(
            check_in__lt=end,
            check_out__gt=start,
        ).select_related("lodge").prefetch_related("payments").order_by(
            "check_in", "created_at"
        )
        return Response(StaffReservationSerializer(reservations, many=True).data)


class StaffLodgeBlockoutListCreate(StaffApiMixin, generics.ListCreateAPIView):
    queryset = LodgeBlockout.objects.select_related("lodge")
    serializer_class = StaffLodgeBlockoutSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        lodge_id = self.request.query_params.get("lodge")
        if lodge_id:
            try:
                lodge_id = int(lodge_id)
            except ValueError as error:
                raise ValidationError({"lodge": "Provide a valid lodge ID."}) from error
            queryset = queryset.filter(lodge_id=lodge_id)
        return queryset

    @transaction.atomic
    def perform_create(self, serializer):
        data = serializer.validated_data
        lodge = Lodge.objects.select_for_update().get(pk=data["lodge"].pk)
        validate_blockout_conflicts(lodge, data["start_date"], data["end_date"])
        serializer.save(lodge=lodge)


class StaffLodgeBlockoutDetail(StaffApiMixin, generics.RetrieveUpdateDestroyAPIView):
    queryset = LodgeBlockout.objects.select_related("lodge")
    serializer_class = StaffLodgeBlockoutSerializer
    http_method_names = ("get", "patch", "put", "delete", "options", "head")

    @transaction.atomic
    def perform_update(self, serializer):
        blockout = LodgeBlockout.objects.select_for_update().get(pk=self.get_object().pk)
        lodge = serializer.validated_data.get("lodge", blockout.lodge)
        lodge = Lodge.objects.select_for_update().get(pk=lodge.pk)
        start_date = serializer.validated_data.get("start_date", blockout.start_date)
        end_date = serializer.validated_data.get("end_date", blockout.end_date)
        validate_blockout_conflicts(lodge, start_date, end_date)
        serializer.instance = blockout
        serializer.save(lodge=lodge)


class StaffReservationUpdate(StaffApiMixin, generics.RetrieveUpdateDestroyAPIView):
    queryset = LodgeReservation.objects.select_related("lodge")
    serializer_class = StaffReservationUpdateSerializer
    http_method_names = ("get", "patch", "put", "delete", "options", "head")

    def destroy(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                instance = self.get_object()
                reservation = LodgeReservation.objects.select_for_update().get(
                    pk=instance.pk
                )
                if reservation.status in (
                    LodgeReservation.Status.PENDING,
                    LodgeReservation.Status.CONFIRMED,
                    LodgeReservation.Status.CHECKED_IN,
                ):
                    raise ValidationError(
                        {
                            "status": (
                                "Complete or cancel an active reservation before "
                                "deleting it."
                            )
                        }
                    )

                payments = list(
                    Payment.objects.select_for_update().filter(
                        reservation=reservation
                    )
                )
                if payments:
                    if not request.user.is_superuser:
                        raise PermissionDenied(
                            "Only a superuser can delete a reservation with payment history."
                        )

                    documents = list(
                        SalesDocument.objects.select_for_update().filter(
                            reservation=reservation
                        )
                    )
                    if any(
                        cottage_invoice_email_attempt_is_active(document)
                        for document in documents
                    ):
                        return Response(
                            {
                                "detail": (
                                    "A cottage invoice email is being sent. "
                                    "Try deleting the reservation again later."
                                )
                            },
                            status=status.HTTP_409_CONFLICT,
                        )

                    payment_ids = [payment.pk for payment in payments]
                    PaymentReceipt.objects.filter(
                        payment_id__in=payment_ids
                    ).delete()
                    Payment.objects.filter(pk__in=payment_ids).delete()
                    SalesDocument.objects.filter(
                        pk__in=[document.pk for document in documents]
                    ).delete()
                    StaffNotification.objects.filter(
                        related_type="reservation",
                        related_id=str(reservation.pk),
                    ).delete()

                reservation.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        except ProtectedError:
            return Response(
                {
                    "detail": (
                        "This reservation has protected linked records and cannot "
                        "be deleted."
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def perform_update(self, serializer):
        reservation = LodgeReservation.objects.select_for_update().get(
            pk=self.get_object().pk
        )
        lodge = serializer.validated_data.get("lodge", reservation.lodge)
        lodge = Lodge.objects.select_for_update().get(pk=lodge.pk)
        status_value = serializer.validated_data.get("status", reservation.status)
        check_in = serializer.validated_data.get("check_in", reservation.check_in)
        check_out = serializer.validated_data.get("check_out", reservation.check_out)
        adults = serializer.validated_data.get("adults", reservation.adults)
        children = serializer.validated_data.get("children", reservation.children)
        validate_lodge_stay(
            lodge=lodge,
            check_in=check_in,
            check_out=check_out,
            adults=adults,
            children=children,
            status=status_value,
            exclude_reservation_id=reservation.pk,
        )
        previous_status = reservation.status
        serializer.instance = reservation
        updated = serializer.save()
        if updated.status != previous_status:
            transaction.on_commit(
                lambda: notify_reservation_status(updated, previous_status),
                robust=True,
            )
            transaction.on_commit(
                lambda: notify_reservation_staff_status(updated, previous_status),
                robust=True,
            )
