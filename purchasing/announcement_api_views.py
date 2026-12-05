from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .employee_self_service import EmployeeSelfServicePermission
from .models import FinanceDepartment, FinanceEmployee, SystemAnnouncement
from .notification_events import publish_announcement


def _announcement_payload(row):
    return {
        "id": row.pk,
        "title": row.title,
        "message": row.message,
        "priority": row.priority,
        "audience": row.audience,
        "department_ids": list(row.departments.values_list("pk", flat=True)),
        "employee_ids": list(row.employees.values_list("pk", flat=True)),
        "publish_at": row.publish_at.isoformat(),
        "dispatched_at": row.dispatched_at.isoformat() if row.dispatched_at else None,
    }


class StaffAnnouncements(APIView):
    authentication_classes = (TokenAuthentication,)
    permission_classes = (EmployeeSelfServicePermission,)

    def get(self, request):
        announcements = SystemAnnouncement.objects.prefetch_related(
            "departments",
            "employees",
        )[:50]
        return Response(
            {
                "announcements": [_announcement_payload(row) for row in announcements],
                "departments": list(
                    FinanceDepartment.objects.filter(is_active=True)
                    .order_by("name")
                    .values("id", "name")
                ),
                "employees": list(
                    FinanceEmployee.objects.filter(is_active=True)
                    .order_by("name")
                    .values("id", "name", "department_id")
                ),
            }
        )

    @transaction.atomic
    def post(self, request):
        title = str(request.data.get("title", "")).strip()
        message = str(request.data.get("message", "")).strip()
        if not title or len(title) > 180:
            raise ValidationError({"title": "Enter a title of up to 180 characters."})
        if not message or len(message) > 4000:
            raise ValidationError({"message": "Enter a message of up to 4,000 characters."})
        priority = str(request.data.get("priority", "normal"))
        if priority not in {"normal", "important", "urgent"}:
            raise ValidationError({"priority": "Choose normal, important or urgent."})
        audience = str(request.data.get("audience", "all"))
        if audience not in SystemAnnouncement.Audience.values:
            raise ValidationError({"audience": "Choose all, departments or employees."})
        department_ids = _id_list(request.data.get("department_ids", []), "department_ids")
        employee_ids = _id_list(request.data.get("employee_ids", []), "employee_ids")
        if audience == SystemAnnouncement.Audience.DEPARTMENTS:
            if not department_ids or FinanceDepartment.objects.filter(
                pk__in=department_ids,
                is_active=True,
            ).count() != len(department_ids):
                raise ValidationError(
                    {"department_ids": "Choose one or more active departments."}
                )
        if audience == SystemAnnouncement.Audience.EMPLOYEES:
            if not employee_ids or FinanceEmployee.objects.filter(
                pk__in=employee_ids,
                is_active=True,
            ).count() != len(employee_ids):
                raise ValidationError(
                    {"employee_ids": "Choose one or more active employees."}
                )
        publish_at_value = request.data.get("publish_at")
        publish_at = (
            parse_datetime(str(publish_at_value))
            if publish_at_value
            else timezone.now()
        )
        if not publish_at:
            raise ValidationError({"publish_at": "Use a valid ISO-8601 date and time."})
        if timezone.is_naive(publish_at):
            publish_at = timezone.make_aware(publish_at, timezone.get_current_timezone())

        announcement = SystemAnnouncement.objects.create(
            title=title,
            message=message,
            priority=priority,
            audience=audience,
            publish_at=publish_at,
            published_by=request.user,
        )
        if department_ids:
            announcement.departments.set(department_ids)
        if employee_ids:
            announcement.employees.set(employee_ids)
        if publish_at <= timezone.now():
            transaction.on_commit(
                lambda: publish_announcement(announcement.pk),
                robust=True,
            )
        announcement = SystemAnnouncement.objects.prefetch_related(
            "departments",
            "employees",
        ).get(pk=announcement.pk)
        return Response(_announcement_payload(announcement), status=201)


def _id_list(value, field):
    if not isinstance(value, list):
        raise ValidationError({field: "Provide a list of IDs."})
    result = []
    for item in value:
        if isinstance(item, bool):
            raise ValidationError({field: "Choose valid IDs."})
        try:
            value_id = int(item)
        except (TypeError, ValueError):
            raise ValidationError({field: "Choose valid IDs."})
        if value_id < 1:
            raise ValidationError({field: "Choose valid IDs."})
        result.append(value_id)
    if len(set(result)) != len(result):
        raise ValidationError({field: "Duplicate IDs are not allowed."})
    return result
