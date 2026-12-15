import re
from datetime import timedelta

from django.db import transaction
from django.db.models import Count
from django.db.models.functions import TruncDate
from django.utils import timezone
from rest_framework.authentication import TokenAuthentication
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, ScopedRateThrottle
from rest_framework.views import APIView

from .models import (
    CustomerProfile,
    WebsiteAnalyticsEvent,
    WebsiteAnalyticsSession,
)
from .staff_api_views import StaffApiMixin


_HOST_PATTERN = re.compile(r"^[A-Za-z0-9.-]{0,253}$")


class WebsiteAnalyticsEventSerializer(serializers.Serializer):
    visitor_id = serializers.UUIDField()
    session_id = serializers.UUIDField()
    event_name = serializers.ChoiceField(
        choices=WebsiteAnalyticsEvent.EventName.choices
    )
    page_path = serializers.CharField(max_length=255)
    target_path = serializers.CharField(max_length=255, required=False, allow_blank=True)
    target_host = serializers.CharField(max_length=253, required=False, allow_blank=True)
    referrer_host = serializers.CharField(
        max_length=253,
        required=False,
        allow_blank=True,
    )
    device_type = serializers.ChoiceField(
        choices=WebsiteAnalyticsSession.DeviceType.choices,
        default=WebsiteAnalyticsSession.DeviceType.UNKNOWN,
    )

    def validate_page_path(self, value):
        if (
            not value.startswith("/")
            or value.startswith("//")
            or "?" in value
            or "#" in value
        ):
            raise serializers.ValidationError(
                "Use a local path without query strings or fragments."
            )
        return value

    def validate_target_path(self, value):
        if value and (
            not value.startswith("/")
            or value.startswith("//")
            or "?" in value
            or "#" in value
        ):
            raise serializers.ValidationError("Use a local path without query strings.")
        return value

    def validate_referrer_host(self, value):
        if not _HOST_PATTERN.fullmatch(value):
            raise serializers.ValidationError("Use a referrer hostname only.")
        return value.lower()

    def validate_target_host(self, value):
        if not _HOST_PATTERN.fullmatch(value):
            raise serializers.ValidationError("Use a target hostname only.")
        return value.lower()


class WebsiteAnalyticsCollect(APIView):
    authentication_classes = (TokenAuthentication,)
    permission_classes = (AllowAny,)
    throttle_classes = (AnonRateThrottle, ScopedRateThrottle)
    throttle_scope = "website_analytics"

    def post(self, request):
        serializer = WebsiteAnalyticsEventSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        customer = None
        if request.user.is_authenticated:
            customer = CustomerProfile.objects.filter(user=request.user).first()

        now = timezone.now()
        with transaction.atomic():
            session, created = WebsiteAnalyticsSession.objects.get_or_create(
                session_id=data["session_id"],
                defaults={
                    "visitor_id": data["visitor_id"],
                    "customer": customer,
                    "current_path": data["page_path"],
                    "referrer_host": data.get("referrer_host", ""),
                    "device_type": data["device_type"],
                    "last_seen_at": now,
                },
            )
            if not created:
                session.visitor_id = data["visitor_id"]
                session.current_path = data["page_path"]
                session.device_type = data["device_type"]
                session.last_seen_at = now
                if customer:
                    session.customer = customer
                referrer_host = data.get("referrer_host", "")
                if referrer_host and not session.referrer_host:
                    session.referrer_host = referrer_host
                session.save(
                    update_fields=(
                        "visitor_id",
                        "customer",
                        "current_path",
                        "referrer_host",
                        "device_type",
                        "last_seen_at",
                    )
                )

            if data["event_name"] != WebsiteAnalyticsEvent.EventName.HEARTBEAT:
                WebsiteAnalyticsEvent.objects.create(
                    session=session,
                    event_name=data["event_name"],
                    page_path=data["page_path"],
                    target_path=data.get("target_path", ""),
                    target_host=data.get("target_host", ""),
                    referrer_host=data.get("referrer_host", ""),
                )

        return Response({"accepted": True}, status=status.HTTP_202_ACCEPTED)


class WebsiteTrafficDashboard(StaffApiMixin, APIView):
    def get(self, request):
        requested_days = request.query_params.get("days", "30")
        if requested_days not in {"7", "30", "90"}:
            raise serializers.ValidationError(
                {"days": "Choose a 7, 30, or 90 day reporting period."}
            )

        days = int(requested_days)
        now = timezone.now()
        first_day = timezone.localdate(now) - timedelta(days=days - 1)
        local_now = timezone.localtime(now)
        start = local_now.replace(
            year=first_day.year,
            month=first_day.month,
            day=first_day.day,
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
        sessions = WebsiteAnalyticsSession.objects.filter(last_seen_at__gte=start)
        events = WebsiteAnalyticsEvent.objects.filter(created_at__gte=start)
        active_sessions = sessions.filter(last_seen_at__gte=now - timedelta(minutes=5))

        daily_rows = (
            events.filter(event_name=WebsiteAnalyticsEvent.EventName.PAGE_VIEW)
            .annotate(day=TruncDate("created_at"))
            .values("day")
            .annotate(
                page_views=Count("id"),
                visitors=Count("session__visitor_id", distinct=True),
            )
            .order_by("day")
        )
        daily_lookup = {
            row["day"]: {
                "page_views": row["page_views"],
                "visitors": row["visitors"],
            }
            for row in daily_rows
        }
        traffic_by_day = [
            {
                "date": (first_day + timedelta(days=offset)).isoformat(),
                **daily_lookup.get(
                    first_day + timedelta(days=offset),
                    {"page_views": 0, "visitors": 0},
                ),
            }
            for offset in range(days)
        ]

        top_pages = list(
            events.filter(event_name=WebsiteAnalyticsEvent.EventName.PAGE_VIEW)
            .values("page_path")
            .annotate(
                page_views=Count("id"),
                visitors=Count("session__visitor_id", distinct=True),
            )
            .order_by("-page_views", "page_path")[:10]
        )
        referrers = [
            {
                "name": row["referrer_host"] or "Direct / none",
                "sessions": row["sessions"],
            }
            for row in sessions.values("referrer_host")
            .annotate(sessions=Count("id"))
            .order_by("-sessions", "referrer_host")[:10]
        ]
        devices = list(
            sessions.values("device_type")
            .annotate(sessions=Count("id"))
            .order_by("-sessions", "device_type")
        )
        events_by_type = list(
            events.values("event_name")
            .annotate(count=Count("id"))
            .order_by("-count", "event_name")
        )
        recent_events = list(
            events.select_related("session")
            .values(
                "event_name",
                "page_path",
                "target_path",
                "target_host",
                "session__device_type",
                "created_at",
            )[:100]
        )
        customer_sessions = sessions.filter(customer__isnull=False)
        active_customer_sessions = active_sessions.filter(customer__isnull=False)

        return Response(
            {
                "days": days,
                "generated_at": now,
                "active_window_minutes": 5,
                "metrics": {
                    "visitors": sessions.values("visitor_id").distinct().count(),
                    "sessions": sessions.count(),
                    "page_views": events.filter(
                        event_name=WebsiteAnalyticsEvent.EventName.PAGE_VIEW
                    ).count(),
                    "active_visitors": (
                        active_sessions.values("visitor_id").distinct().count()
                    ),
                    "registered_customers": CustomerProfile.objects.count(),
                    "customers_in_period": (
                        customer_sessions.values("customer_id").distinct().count()
                    ),
                    "active_customers": (
                        active_customer_sessions.values("customer_id")
                        .distinct()
                        .count()
                    ),
                    "new_customers": CustomerProfile.objects.filter(
                        created_at__gte=start
                    ).count(),
                },
                "traffic_by_day": traffic_by_day,
                "top_pages": top_pages,
                "referrers": referrers,
                "devices": devices,
                "events_by_type": events_by_type,
                "recent_events": recent_events,
            }
        )
