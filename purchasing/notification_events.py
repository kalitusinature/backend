from datetime import timedelta

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from core.models import (
    StaffNotification,
    StaffNotificationPreference,
    StaffNotificationSchedule,
)
from core.notification_services import notify_users, users_with_page_access

from .models import (
    EmployeeRequestDisbursement,
    EmployeeSelfServiceRequest,
    FinanceEmployee,
    PayrollLine,
    PayrollPeriod,
    StaffLeaveRequest,
    SystemAnnouncement,
)


@transaction.atomic
def publish_announcement(announcement_id):
    announcement = SystemAnnouncement.objects.select_for_update().filter(
        pk=announcement_id,
        dispatched_at__isnull=True,
        publish_at__lte=timezone.now(),
    ).first()
    if not announcement:
        return False
    employees = FinanceEmployee.objects.filter(
        is_active=True,
        user__isnull=False,
        user__is_active=True,
    )
    if announcement.audience == SystemAnnouncement.Audience.DEPARTMENTS:
        employees = employees.filter(department__in=announcement.departments.all())
    elif announcement.audience == SystemAnnouncement.Audience.EMPLOYEES:
        employees = employees.filter(pk__in=announcement.employees.values("pk"))
    notify_users(
        employees.values_list("user_id", flat=True),
        announcement.title,
        announcement.message,
        f"announcement-{announcement.pk}",
        "account",
        category=StaffNotification.Category.SYSTEM,
        priority=announcement.priority,
        event_key=f"announcement-{announcement.pk}",
        related_type="announcement",
        related_id=announcement.pk,
        action_url="/?page=account",
    )
    announcement.dispatched_at = timezone.now()
    announcement.save(update_fields=("dispatched_at",))
    return True


def publish_due_announcements():
    announcement_ids = list(
        SystemAnnouncement.objects.filter(
            dispatched_at__isnull=True,
            publish_at__lte=timezone.now(),
        ).values_list("pk", flat=True)
    )
    return sum(bool(publish_announcement(pk)) for pk in announcement_ids)


def _reminder_recipients():
    return users_with_page_access(("staff-requests", "payroll", "finance"))


def _recent_reminder(recipient_id, category, related_type, related_id, interval_hours):
    latest = StaffNotification.objects.filter(
        recipient_id=recipient_id,
        category=category,
        related_type=related_type,
        related_id=str(related_id),
    ).order_by("-created_at").values_list("created_at", flat=True).first()
    if not latest:
        return False
    return latest >= timezone.now() - timedelta(hours=interval_hours)


def _send_reminder(
    recipients,
    *,
    title,
    message,
    category,
    priority,
    related_type,
    related_id,
    action_url,
):
    now = timezone.now()
    for recipient in recipients.iterator():
        preference = StaffNotificationPreference.objects.filter(
            user=recipient
        ).first()
        interval = preference.reminder_interval_hours if preference else 24
        if _recent_reminder(
            recipient.pk,
            category,
            related_type,
            related_id,
            interval,
        ):
            continue
        hour_bucket = int(now.timestamp() // 3600)
        notify_users(
            [recipient.pk],
            title,
            message,
            f"reminder-{related_type}-{related_id}",
            "staff" if related_type in {"employee_request", "leave_request"} else "finance",
            category=category,
            priority=priority,
            event_key=f"reminder-{related_type}-{related_id}-{hour_bucket}",
            related_type=related_type,
            related_id=related_id,
            action_url=action_url,
        )


def dispatch_due_reminders():
    recipients = _reminder_recipients()
    pending_requests = EmployeeSelfServiceRequest.objects.filter(
        status__in=(
            EmployeeSelfServiceRequest.Status.PENDING,
            EmployeeSelfServiceRequest.Status.UNDER_REVIEW,
        )
    ).select_related("employee")
    for row in pending_requests.iterator():
        category = (
            StaffNotification.Category.PAYMENTS
            if row.request_type
            in (
                EmployeeSelfServiceRequest.RequestType.SALARY_PAYMENT,
                EmployeeSelfServiceRequest.RequestType.SALARY_ADVANCE,
            )
            else StaffNotification.Category.APPROVALS
        )
        _send_reminder(
            recipients,
            title="Pending employee request",
            message=f"{row.reference} from {row.employee.name} is awaiting review.",
            category=category,
            priority=StaffNotification.Priority.IMPORTANT,
            related_type="employee_request",
            related_id=row.pk,
            action_url=f"/?page=staff&request={row.pk}",
        )

    pending_leave = StaffLeaveRequest.objects.filter(
        status=StaffLeaveRequest.Status.PENDING
    ).select_related("employee")
    for row in pending_leave.iterator():
        _send_reminder(
            recipients,
            title="Pending leave approval",
            message=(
                f"{row.employee.name}'s leave request from {row.start_date} "
                f"to {row.end_date} is awaiting review."
            ),
            category=StaffNotification.Category.APPROVALS,
            priority=StaffNotification.Priority.IMPORTANT,
            related_type="leave_request",
            related_id=row.pk,
            action_url=f"/?page=staff&leave_request={row.pk}",
        )

    finance_recipients = users_with_page_access(("payroll", "finance"))
    today = timezone.localdate()
    payroll_lines = PayrollLine.objects.filter(
        payroll__status__in=(PayrollPeriod.Status.APPROVED, PayrollPeriod.Status.PAID),
        payroll__end_date__lte=today + timedelta(days=7),
        net_salary_ugx__gt=0,
    ).select_related("employee", "payroll")
    for line in payroll_lines.iterator():
        paid = EmployeeRequestDisbursement.objects.filter(
            request__request_type=EmployeeSelfServiceRequest.RequestType.SALARY_PAYMENT,
            request__employee_id=line.employee_id,
            request__payroll_id=line.payroll_id,
        ).aggregate(total=Sum("amount_ugx"))["total"] or 0
        outstanding = line.net_salary_ugx - paid
        if outstanding <= 0:
            continue
        overdue = line.payroll.end_date < today
        _send_reminder(
            finance_recipients,
            title="Overdue salary payment" if overdue else "Upcoming salary payment",
            message=(
                f"{line.employee.name} has {outstanding} UGX unpaid for "
                f"{line.payroll.name}."
            ),
            category=StaffNotification.Category.PAYMENTS,
            priority=(
                StaffNotification.Priority.URGENT
                if overdue
                else StaffNotification.Priority.IMPORTANT
            ),
            related_type="payroll_line",
            related_id=line.pk,
            action_url=f"/?page=finance&employee={line.employee_id}",
        )


def dispatch_notification_reminders():
    published = publish_due_announcements()
    dispatch_due_reminders()
    return {"announcements_published": published}


@transaction.atomic
def queue_due_notification_dispatch():
    schedule, _ = StaffNotificationSchedule.objects.get_or_create(
        key="notification-dispatch"
    )
    schedule = StaffNotificationSchedule.objects.select_for_update().get(
        key=schedule.key
    )
    now = timezone.now()
    if schedule.last_run_at and schedule.last_run_at > now - timedelta(minutes=15):
        return False
    schedule.last_run_at = now
    schedule.save(update_fields=("last_run_at",))
    transaction.on_commit(
        dispatch_notification_reminders,
        robust=True,
    )
    return True
