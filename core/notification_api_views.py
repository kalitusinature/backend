from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from .authentication import StaffTokenAuthentication
from .models import StaffNotification, StaffNotificationPreference, StaffProfile
from .page_access import user_has_page_access


class StaffNotificationPermission(BasePermission):
    def has_permission(self, request, view):
        return (
            request.user.is_authenticated
            and request.user.is_staff
            and not StaffProfile.objects.filter(
                user=request.user,
                must_change_password=True,
            ).exists()
        )


def _notification_payload(row):
    return {
        "id": row.pk,
        "category": row.category,
        "priority": row.priority,
        "title": row.title,
        "message": row.message,
        "related_type": row.related_type,
        "related_id": row.related_id,
        "action_url": row.action_url,
        "page": row.page,
        "target_reference": row.target_reference,
        "read_at": row.read_at.isoformat() if row.read_at else None,
        "created_at": row.created_at.isoformat(),
    }


def _pagination(query_params):
    try:
        page = max(1, int(query_params.get("page", "1")))
        page_size = min(100, max(1, int(query_params.get("page_size", "20"))))
    except (TypeError, ValueError):
        raise ValidationError({"page": "Page and page size must be whole numbers."})
    return page, page_size


class StaffNotificationList(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffNotificationPermission,)

    def get(self, request):
        if not request.user.is_staff:
            raise PermissionDenied("Staff access is required.")
        from purchasing.notification_events import queue_due_notification_dispatch

        queue_due_notification_dispatch()
        preferences, _ = StaffNotificationPreference.objects.get_or_create(
            user=request.user
        )
        rows = StaffNotification.objects.filter(recipient=request.user)
        if not preferences.in_app_enabled:
            rows = rows.none()
        elif preferences.enabled_categories is not None:
            rows = rows.filter(category__in=preferences.enabled_categories)
        status_filter = request.query_params.get("status", "all")
        if status_filter == "unread":
            rows = rows.filter(read_at__isnull=True)
        elif status_filter == "read":
            rows = rows.filter(read_at__isnull=False)
        elif status_filter != "all":
            raise ValidationError({"status": "Choose all, unread or read."})
        category = request.query_params.get("category", "")
        valid_categories = {value for value, _ in StaffNotification.Category.choices}
        if category and category not in valid_categories:
            raise ValidationError({"category": "Choose a supported category."})
        if category:
            rows = rows.filter(category=category)
        query = str(request.query_params.get("q", "")).strip()
        if query:
            rows = rows.filter(title__icontains=query) | rows.filter(message__icontains=query)
        count = rows.count()
        page, page_size = _pagination(request.query_params)
        results = rows[(page - 1) * page_size : page * page_size]
        unread_count = StaffNotification.objects.filter(
            recipient=request.user,
            read_at__isnull=True,
        )
        if not preferences.in_app_enabled:
            unread_count = unread_count.none()
        elif preferences.enabled_categories is not None:
            unread_count = unread_count.filter(
                category__in=preferences.enabled_categories
            )
        return Response(
            {
                "count": count,
                "page": page,
                "page_size": page_size,
                "unread_count": unread_count.count(),
                "results": [_notification_payload(row) for row in results],
            }
        )


class StaffNotificationMarkRead(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffNotificationPermission,)

    def post(self, request, pk):
        updated = StaffNotification.objects.filter(
            pk=pk,
            recipient=request.user,
            read_at__isnull=True,
        ).update(read_at=timezone.now())
        if not updated and not StaffNotification.objects.filter(
            pk=pk,
            recipient=request.user,
        ).exists():
            return Response({"detail": "Notification not found."}, status=404)
        return Response({"id": pk, "read": True})


class StaffNotificationMarkAllRead(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffNotificationPermission,)

    def post(self, request):
        updated = StaffNotification.objects.filter(
            recipient=request.user,
            read_at__isnull=True,
        ).update(read_at=timezone.now())
        return Response({"updated": updated})


class StaffNotificationPreferences(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffNotificationPermission,)

    def get(self, request):
        if not request.user.is_staff:
            raise PermissionDenied("Staff access is required.")
        preferences, _ = StaffNotificationPreference.objects.get_or_create(
            user=request.user
        )
        return Response(self._payload(preferences))

    def patch(self, request):
        if not request.user.is_staff:
            raise PermissionDenied("Staff access is required.")
        preferences, _ = StaffNotificationPreference.objects.get_or_create(
            user=request.user
        )
        boolean_fields = ("in_app_enabled", "push_enabled", "sound_enabled")
        for field in boolean_fields:
            if field in request.data:
                value = request.data[field]
                if not isinstance(value, bool):
                    raise ValidationError({field: "Choose true or false."})
                setattr(preferences, field, value)
        if "enabled_categories" in request.data:
            categories = request.data["enabled_categories"]
            valid_categories = {
                value for value, _ in StaffNotification.Category.choices
            }
            if not isinstance(categories, list) or any(
                not isinstance(category, str) or category not in valid_categories
                for category in categories
            ):
                raise ValidationError(
                    {"enabled_categories": "Choose supported notification categories."}
                )
            preferences.enabled_categories = sorted(set(categories))
        if "reminder_interval_hours" in request.data:
            value = request.data["reminder_interval_hours"]
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 168:
                raise ValidationError(
                    {"reminder_interval_hours": "Choose a whole number from 1 to 168."}
                )
            preferences.reminder_interval_hours = value
        preferences.save()
        return Response(self._payload(preferences))

    @staticmethod
    def _payload(preferences):
        return {
            "categories": [
                {"id": value, "label": label}
                for value, label in StaffNotification.Category.choices
            ],
            "enabled_categories": preferences.enabled_categories,
            "in_app_enabled": preferences.in_app_enabled,
            "push_enabled": preferences.push_enabled,
            "sound_enabled": preferences.sound_enabled,
            "reminder_interval_hours": preferences.reminder_interval_hours,
            "can_manage_announcements": (
                request_user_can_review(preferences.user)
            ),
        }


def request_user_can_review(user):
    return user.is_superuser or user_has_page_access(user, ("settings",))


class StaffNotificationActivity(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffNotificationPermission,)

    def get(self, request):
        if not request_user_can_review(request.user):
            raise PermissionDenied("Settings access is required.")
        rows = StaffNotification.objects.select_related("recipient").order_by(
            "-created_at",
            "-id",
        )
        category = request.query_params.get("category", "")
        if category:
            rows = rows.filter(category=category)
        query = str(request.query_params.get("q", "")).strip()
        if query:
            rows = rows.filter(
                recipient__username__icontains=query
            ) | rows.filter(title__icontains=query)
        count = rows.count()
        page, page_size = _pagination(request.query_params)
        results = rows[(page - 1) * page_size : page * page_size]
        payloads = []
        for row in results:
            item = _notification_payload(row)
            item["recipient"] = (
                row.recipient.get_full_name() or row.recipient.get_username()
            )
            item["recipient_id"] = row.recipient_id
            item["push_status"] = row.push_status
            payloads.append(item)
        return Response(
            {
                "count": count,
                "page": page,
                "page_size": page_size,
                "results": payloads,
            }
        )
