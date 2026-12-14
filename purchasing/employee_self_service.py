from datetime import date
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Max, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from core.authentication import StaffTokenAuthentication
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from core.models import StaffProfile
from core.page_access import page_access_for_request, user_has_page_access
from core.notification_services import users_with_page_access
from core.push_notifications import notify_users
from .finance import PAYROLL_MANAGER_ROLES, period_for_date
from .models import (
    CashFinanceAccount,
    CashFinanceTransaction,
    EmployeeAdvanceRepayment,
    EmployeeRequestDisbursement,
    EmployeeSelfServiceRequest,
    EmployeeSelfServiceRequestHistory,
    FinanceAccount,
    FinanceDepartment,
    FinanceEmployee,
    JournalEntry,
    PayrollAttendance,
    PayrollLine,
    PayrollPeriod,
    StaffLeaveRequest,
)
from .services import create_journal_entry


MANAGEMENT_ROLES = (*PAYROLL_MANAGER_ROLES, "HR Manager")
ZERO = Decimal("0.00")
CENT = Decimal("0.01")
ACTIVE_REQUEST_STATUSES = (
    EmployeeSelfServiceRequest.Status.PENDING,
    EmployeeSelfServiceRequest.Status.UNDER_REVIEW,
    EmployeeSelfServiceRequest.Status.APPROVED,
    EmployeeSelfServiceRequest.Status.PARTIALLY_APPROVED,
)


class EmployeeSelfServicePermission(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if (
            not user
            or not user.is_authenticated
            or not user.is_staff
            or StaffProfile.objects.filter(
                user=user,
                must_change_password=True,
            ).exists()
        ):
            return False
        pages = page_access_for_request(request)
        return pages is None or user_has_page_access(user, pages)


class StaffRequestManagementPermission(EmployeeSelfServicePermission):
    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        pages = page_access_for_request(request)
        if pages is not None:
            return user_has_page_access(request.user, pages)
        return request.user.is_superuser or request.user.groups.filter(
            name__in=MANAGEMENT_ROLES
        ).exists()


def _employee_for_user(user):
    employee = (
        FinanceEmployee.objects.select_related("department", "position", "user")
        .filter(user=user, is_active=True)
        .first()
    )
    if not employee:
        raise PermissionDenied(
            "This login is not linked to an active employee record. Contact management."
        )
    return employee


def _money(value, field, minimum=Decimal("0.01")):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError({field: "Enter a valid amount."})
    if not amount.is_finite() or amount < minimum:
        raise ValidationError({field: f"Enter an amount of at least {minimum}."})
    if amount > Decimal("999999999999.99"):
        raise ValidationError({field: "Amount is above the supported maximum."})
    return amount.quantize(CENT)


def _positive_id(value, field):
    if isinstance(value, bool):
        raise ValidationError({field: "Choose a valid record."})
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise ValidationError({field: "Choose a valid record."})
    if result < 1:
        raise ValidationError({field: "Choose a valid record."})
    return result


def _date(value, field, default=None):
    if value in (None, ""):
        if default is not None:
            return default
        raise ValidationError({field: "This date is required."})
    result = parse_date(str(value))
    if not result:
        raise ValidationError({field: "Use YYYY-MM-DD format."})
    return result


def _page(query_params):
    try:
        page = max(1, int(query_params.get("page", "1")))
        page_size = min(100, max(1, int(query_params.get("page_size", "20"))))
    except (TypeError, ValueError):
        raise ValidationError({"page": "Page and page size must be whole numbers."})
    return page, page_size


def _paginated(rows, query_params, serializer):
    page, page_size = _page(query_params)
    total = rows.count()
    start = (page - 1) * page_size
    results = [serializer(row) for row in rows[start : start + page_size]]
    return {
        "count": total,
        "page": page,
        "page_size": page_size,
        "results": results,
    }


def _paid_for_line(line):
    return (
        EmployeeRequestDisbursement.objects.filter(
            request__request_type=EmployeeSelfServiceRequest.RequestType.SALARY_PAYMENT,
            request__employee_id=line.employee_id,
            request__payroll_id=line.payroll_id,
        ).aggregate(total=Sum("amount_ugx"))["total"]
        or ZERO
    )


def _salary_payload(employee):
    payment_rows = {
        row["request__payroll_id"]: row
        for row in EmployeeRequestDisbursement.objects.filter(
            request__request_type=EmployeeSelfServiceRequest.RequestType.SALARY_PAYMENT,
            request__employee=employee,
        )
        .values("request__payroll_id")
        .annotate(total=Sum("amount_ugx"), latest_payment_date=Max("payment_date"))
    }
    lines = PayrollLine.objects.filter(
        employee=employee,
        payroll__status__in=(
            PayrollPeriod.Status.APPROVED,
            PayrollPeriod.Status.PAID,
        ),
    ).select_related("payroll").order_by("-payroll__start_date")
    payrolls = []
    for line in lines:
        payment = payment_rows.get(line.payroll_id, {})
        paid = payment.get("total") or ZERO
        outstanding = max(line.net_salary_ugx - paid, ZERO)
        payment_date = payment.get("latest_payment_date")
        payrolls.append({
            "payroll_id": line.payroll_id,
            "period": line.payroll.name,
            "start_date": line.payroll.start_date.isoformat(),
            "end_date": line.payroll.end_date.isoformat(),
            "status": (
                "paid" if outstanding == ZERO
                else "partially_paid" if paid > ZERO
                else "outstanding"
            ),
            "basic_salary_ugx": str(line.basic_salary_ugx),
            "allowances_ugx": str(line.allowances_ugx),
            "overtime_ugx": str(line.overtime_ugx),
            "deductions_ugx": str(line.deductions_ugx),
            "advance_repayment_ugx": str(line.advance_repayment_ugx),
            "paye_ugx": str(line.paye_ugx),
            "nssf_ugx": str(line.nssf_ugx),
            "net_salary_ugx": str(line.net_salary_ugx),
            "paid_ugx": str(paid),
            "outstanding_ugx": str(outstanding),
            "payment_date": payment_date.isoformat() if payment_date else "",
        })
    current_pay = {
        "pay_basis": employee.pay_basis,
        "basic_salary_ugx": str(employee.basic_salary_ugx),
        "daily_rate_ugx": str(employee.daily_rate_ugx),
    }
    return {"current_pay": current_pay, "payrolls": payrolls}


def _history_payload(row):
    return {
        "id": row.pk,
        "action": row.action,
        "previous_status": row.previous_status,
        "new_status": row.new_status,
        "amount_ugx": str(row.amount_ugx) if row.amount_ugx is not None else "",
        "comments": row.comments,
        "details": row.details,
        "actor": row.actor.get_full_name() or row.actor.get_username(),
        "created_at": row.created_at.isoformat(),
    }


def _request_payload(row, include_history=True):
    disbursements = [
        {
            "amount_ugx": str(payment.amount_ugx),
            "payment_date": payment.payment_date.isoformat(),
            "cash_account": payment.cash_account.name,
            "cash_reference": payment.cash_transaction.reference,
            "journal_reference": (
                payment.cash_transaction.journal_entry.reference
                if payment.cash_transaction.journal_entry_id else ""
            ),
        }
        for payment in row.disbursements.select_related(
            "cash_account",
            "cash_transaction",
            "cash_transaction__journal_entry",
        ).all()
    ]
    payload = {
        "id": row.pk,
        "reference": row.reference,
        "request_type": row.request_type,
        "employee_id": row.employee_id,
        "employee_name": row.employee.name,
        "employee_number": row.employee.employee_number,
        "department": row.employee.department.name if row.employee.department_id else "",
        "position": row.employee.position.name if row.employee.position_id else "",
        "payroll_id": row.payroll_id,
        "payroll_period": row.payroll.name if row.payroll_id else "",
        "payroll_start_date": row.payroll.start_date.isoformat() if row.payroll_id else "",
        "payroll_end_date": row.payroll.end_date.isoformat() if row.payroll_id else "",
        "submitted_at": row.created_at.isoformat(),
        "amount_requested_ugx": str(row.amount_requested_ugx),
        "amount_approved_ugx": str(row.amount_approved_ugx),
        "amount_disbursed_ugx": str(sum(
            (payment.amount_ugx for payment in row.disbursements.all()),
            ZERO,
        )),
        "reason": row.reason,
        "message": row.message,
        "status": row.status,
        "management_comments": row.management_comments,
        "repayment_per_period_ugx": str(row.repayment_per_period_ugx),
        "repayment_start_period": (
            row.repayment_start_period.isoformat()
            if row.repayment_start_period else ""
        ),
        "advance_account": row.advance_account.name if row.advance_account_id else "",
        "disbursements": disbursements,
    }
    if include_history:
        payload["history"] = [
            _history_payload(history)
            for history in row.history.select_related("actor").all()
        ]
    return payload


def _record_history(
    request_row,
    actor,
    action,
    previous_status="",
    new_status=None,
    amount=None,
    comments="",
    details=None,
):
    EmployeeSelfServiceRequestHistory.objects.create(
        request=request_row,
        actor=actor,
        action=action,
        previous_status=previous_status,
        new_status=new_status or request_row.status,
        amount_ugx=amount,
        comments=comments,
        details=details or {},
    )


def _notify_managers(request_row):
    user_ids = users_with_page_access(("staff-requests", "payroll", "finance"))
    if request_row.employee.user_id:
        user_ids = user_ids.exclude(pk=request_row.employee.user_id)
    notify_users(
        user_ids.values_list("pk", flat=True),
        "Employee request received",
        f"{request_row.reference} is ready for management review.",
        f"employee-request-{request_row.pk}",
        "staff",
        category=(
            "payments"
            if request_row.request_type
            in (
                EmployeeSelfServiceRequest.RequestType.SALARY_PAYMENT,
                EmployeeSelfServiceRequest.RequestType.SALARY_ADVANCE,
            )
            else "approvals"
        ),
        priority="important",
        event_key=f"employee-request-submitted-{request_row.pk}",
        related_type="employee_request",
        related_id=request_row.pk,
        action_url=f"/?page=staff&request={request_row.pk}",
    )


def _notify_employee(request_row, title, message):
    if request_row.employee.user_id:
        notify_users(
            [request_row.employee.user_id],
            title,
            message,
            f"employee-request-{request_row.pk}",
            "employee-self-service",
            category="staff",
            priority="important",
            event_key=(
                f"employee-request-update-{request_row.pk}-"
                f"{request_row.status}-{request_row.updated_at.isoformat()}-{title}"
            ),
            related_type="employee_request",
            related_id=request_row.pk,
            action_url=f"/?page=employee-self-service&request={request_row.pk}",
        )


def _notify_payment_managers(request_row, disbursement):
    user_ids = users_with_page_access(("payroll", "finance", "staff-requests"))
    notify_users(
        user_ids.values_list("pk", flat=True),
        "Employee payment recorded",
        f"A payment of {disbursement.amount_ugx} UGX was recorded for {request_row.employee.name}.",
        f"employee-payment-{disbursement.pk}",
        "staff",
        category="payments",
        priority="important",
        event_key=f"employee-payment-recorded-{disbursement.pk}",
        related_type="employee_payment",
        related_id=disbursement.pk,
        action_url=f"/?page=staff&request={request_row.pk}",
    )


def _leave_payload(row):
    return {
        "id": row.pk,
        "employee_id": row.employee_id,
        "employee": row.employee.name,
        "department": row.employee.department.name if row.employee.department else "",
        "leave_type": row.leave_type,
        "start_date": row.start_date.isoformat(),
        "end_date": row.end_date.isoformat(),
        "reason": row.reason,
        "status": row.status,
        "manager_comments": row.manager_comments,
        "submitted_at": row.submitted_at.isoformat(),
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
    }


def _notify_leave_managers(row):
    user_ids = users_with_page_access(("staff-requests",))
    if row.employee.user_id:
        user_ids = user_ids.exclude(pk=row.employee.user_id)
    notify_users(
        user_ids.values_list("pk", flat=True),
        "Leave request received",
        f"{row.employee.name} requested {row.leave_type} leave from {row.start_date} to {row.end_date}.",
        f"leave-request-{row.pk}",
        "staff",
        category="approvals",
        priority="important",
        event_key=f"leave-request-submitted-{row.pk}",
        related_type="leave_request",
        related_id=row.pk,
        action_url=f"/?page=staff&leave_request={row.pk}",
    )


def _notify_leave_employee(row):
    if not row.employee.user_id:
        return
    title = (
        "Leave request approved"
        if row.status == StaffLeaveRequest.Status.APPROVED
        else "Leave request update"
    )
    message = (
        f"Your leave request from {row.start_date} to {row.end_date} was "
        f"{row.status.replace('_', ' ')}."
    )
    if row.manager_comments:
        message = f"{message} {row.manager_comments}"
    notify_users(
        [row.employee.user_id],
        title,
        message,
        f"leave-request-{row.pk}",
        "employee-self-service",
        category="staff",
        priority="important",
        event_key=(
            f"leave-request-decision-{row.pk}-{row.status}-"
            f"{row.updated_at.isoformat()}"
        ),
        related_type="leave_request",
        related_id=row.pk,
        action_url=f"/?page=employee-self-service&leave_request={row.pk}",
    )


class EmployeeSelfServiceOverview(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (EmployeeSelfServicePermission,)

    def get(self, request):
        employee = _employee_for_user(request.user)
        today = timezone.localdate()
        month_start = today.replace(day=1)
        attendance = PayrollAttendance.objects.filter(
            employee=employee,
            work_date__range=(month_start, today),
        )
        counts = {
            "days_worked": attendance.filter(
                status__in=(
                    PayrollAttendance.Status.PRESENT,
                    PayrollAttendance.Status.LATE,
                    PayrollAttendance.Status.HALF_DAY,
                )
            ).count(),
            "days_absent": attendance.filter(status=PayrollAttendance.Status.ABSENT).count(),
            "days_late": attendance.filter(status=PayrollAttendance.Status.LATE).count(),
            "approved_leave_days": attendance.filter(
                status=PayrollAttendance.Status.ON_LEAVE
            ).count(),
        }
        salary = _salary_payload(employee)
        outstanding = sum(
            (Decimal(line["outstanding_ugx"]) for line in salary["payrolls"]),
            ZERO,
        )
        latest_salary = salary["payrolls"][0] if salary["payrolls"] else None
        requests = EmployeeSelfServiceRequest.objects.filter(
            employee=employee
        ).select_related("employee", "employee__department", "employee__position", "payroll")
        pending_payments = requests.filter(
            request_type=EmployeeSelfServiceRequest.RequestType.SALARY_PAYMENT,
            status__in=ACTIVE_REQUEST_STATUSES,
        ).count()
        pending_advances = requests.filter(
            request_type=EmployeeSelfServiceRequest.RequestType.SALARY_ADVANCE,
            status__in=ACTIVE_REQUEST_STATUSES,
        ).count()
        recent_requests = list(requests.order_by("-created_at")[:5])
        activity = [
            {
                "type": "request",
                "date": row.created_at.isoformat(),
                "reference": row.reference,
                "description": row.get_request_type_display(),
                "amount_ugx": str(row.amount_requested_ugx),
                "status": row.status,
            }
            for row in recent_requests
        ]
        payments = EmployeeRequestDisbursement.objects.filter(
            request__employee=employee
        ).select_related("request").order_by("-payment_date", "-pk")[:5]
        activity.extend(
            {
                "type": "payment",
                "date": payment.payment_date.isoformat(),
                "reference": payment.request.reference,
                "description": payment.request.get_request_type_display(),
                "amount_ugx": str(payment.amount_ugx),
                "status": "paid",
            }
            for payment in payments
        )
        activity.sort(key=lambda item: item["date"], reverse=True)
        today_attendance = list(attendance.order_by("work_date"))
        return Response({
            "employee": {
                "id": employee.pk,
                "name": employee.name,
                "employee_number": employee.employee_number,
                "profile_photo_url": employee.profile_photo_url,
                "department": employee.department.name if employee.department_id else "",
                "position": employee.position.name if employee.position_id else "",
                "employment_type": employee.get_employment_type_display(),
            },
            "current_pay": salary["current_pay"],
            "attendance_summary": {
                **counts,
                "month": month_start.strftime("%Y-%m"),
                "daily": [
                    {
                        "date": row.work_date.isoformat(),
                        "status": row.status,
                        "worked_hours": str(row.worked_hours),
                    }
                    for row in today_attendance
                ],
            },
            "salary_status": latest_salary["status"] if latest_salary else "unprocessed",
            "outstanding_salary_ugx": str(outstanding),
            "pending_payment_requests": pending_payments,
            "pending_advance_requests": pending_advances,
            "recent_activity": activity[:8],
        })


class EmployeeSelfServiceAttendance(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (EmployeeSelfServicePermission,)

    def get(self, request):
        employee = _employee_for_user(request.user)
        month_value = str(request.query_params.get("month", ""))
        if month_value:
            try:
                month_start = date.fromisoformat(f"{month_value}-01")
            except ValueError:
                raise ValidationError({"month": "Use YYYY-MM format."})
        else:
            today = timezone.localdate()
            month_start = today.replace(day=1)
        if month_start.day != 1 or len(month_value) not in (0, 7):
            raise ValidationError({"month": "Use YYYY-MM format."})
        next_month = (
            month_start.replace(year=month_start.year + 1, month=1)
            if month_start.month == 12
            else month_start.replace(month=month_start.month + 1)
        )
        rows = PayrollAttendance.objects.filter(
            employee=employee,
            work_date__gte=month_start,
            work_date__lt=next_month,
        ).order_by("-work_date", "-pk")
        result = _paginated(rows, request.query_params, lambda row: {
            "id": row.pk,
            "date": row.work_date.isoformat(),
            "check_in_time": row.check_in_time.isoformat() if row.check_in_time else "",
            "check_out_time": row.check_out_time.isoformat() if row.check_out_time else "",
            "status": row.status,
            "worked_hours": str(row.worked_hours),
            "note": row.note,
        })
        result["month"] = month_start.strftime("%Y-%m")
        result["monthly_totals"] = {
            "days_worked": rows.filter(
                status__in=(
                    PayrollAttendance.Status.PRESENT,
                    PayrollAttendance.Status.LATE,
                    PayrollAttendance.Status.HALF_DAY,
                )
            ).count(),
            "days_absent": rows.filter(status=PayrollAttendance.Status.ABSENT).count(),
            "days_late": rows.filter(status=PayrollAttendance.Status.LATE).count(),
            "leave_days": rows.filter(status=PayrollAttendance.Status.ON_LEAVE).count(),
            "hours_worked": str(
                rows.filter(
                    status__in=(
                        PayrollAttendance.Status.PRESENT,
                        PayrollAttendance.Status.LATE,
                        PayrollAttendance.Status.HALF_DAY,
                    )
                ).aggregate(total=Sum("worked_hours"))["total"] or ZERO
            ),
        }
        return Response(result)


class EmployeeSelfServiceSalary(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (EmployeeSelfServicePermission,)

    def get(self, request):
        employee = _employee_for_user(request.user)
        return Response(_salary_payload(employee))


class EmployeeSelfServiceRequests(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (EmployeeSelfServicePermission,)

    def get(self, request):
        employee = _employee_for_user(request.user)
        rows = EmployeeSelfServiceRequest.objects.filter(
            employee=employee,
        ).select_related(
            "employee",
            "employee__department",
            "employee__position",
            "payroll",
            "advance_account",
        ).prefetch_related(
            "history__actor",
            "disbursements__cash_account",
            "disbursements__cash_transaction__journal_entry",
        )
        return Response(_paginated(
            rows,
            request.query_params,
            _request_payload,
        ))

    @transaction.atomic
    def post(self, request):
        employee = _employee_for_user(request.user)
        request_type = str(request.data.get("request_type", "")).strip()
        reason = str(request.data.get("reason", "")).strip()
        message = str(request.data.get("message", "")).strip()
        if len(message) > 4000:
            raise ValidationError({"message": "Keep the explanation under 4,000 characters."})
        amount = _money(request.data.get("amount_requested_ugx"), "amount_requested_ugx")
        if request_type == EmployeeSelfServiceRequest.RequestType.SALARY_PAYMENT:
            payroll_id = _positive_id(request.data.get("payroll_id"), "payroll_id")
            if not reason:
                raise ValidationError({"reason": "Add a short reason for the salary payment request."})
            line = PayrollLine.objects.select_for_update().filter(
                employee=employee,
                payroll_id=payroll_id,
                payroll__status__in=(
                    PayrollPeriod.Status.APPROVED,
                    PayrollPeriod.Status.PAID,
                ),
            ).select_related("payroll").first()
            if not line:
                raise ValidationError({"payroll_id": "Choose an approved payroll period for your employee account."})
            outstanding = max(line.net_salary_ugx - _paid_for_line(line), ZERO)
            if amount > outstanding:
                raise ValidationError({
                    "amount_requested_ugx": f"Request cannot exceed the unpaid salary balance of {outstanding} UGX."
                })
            if outstanding <= ZERO:
                raise ValidationError({"payroll_id": "There is no unpaid salary for this payroll period."})
            if EmployeeSelfServiceRequest.objects.filter(
                employee=employee,
                payroll=line.payroll,
                request_type=request_type,
                status__in=ACTIVE_REQUEST_STATUSES,
            ).exists():
                raise ValidationError({"payroll_id": "An active salary payment request already exists for this period."})
            request_row = EmployeeSelfServiceRequest.objects.create(
                employee=employee,
                payroll=line.payroll,
                request_type=request_type,
                amount_requested_ugx=amount,
                reason=reason[:120],
                message=message,
            )
        elif request_type == EmployeeSelfServiceRequest.RequestType.SALARY_ADVANCE:
            allowed_reasons = {
                "medical_expenses",
                "school_fees",
                "family_emergency",
                "personal_financial_difficulties",
                "other",
            }
            if reason not in allowed_reasons:
                raise ValidationError({"reason": "Choose a supported advance reason."})
            request_row = EmployeeSelfServiceRequest.objects.create(
                employee=employee,
                request_type=request_type,
                amount_requested_ugx=amount,
                reason=reason,
                message=message,
            )
        else:
            raise ValidationError({"request_type": "Choose salary payment or salary advance."})

        _record_history(
            request_row,
            request.user,
            "submitted",
            new_status=EmployeeSelfServiceRequest.Status.PENDING,
            amount=amount,
            comments=message or reason,
        )
        transaction.on_commit(
            lambda: _notify_managers(request_row),
            robust=True,
        )
        request_row = EmployeeSelfServiceRequest.objects.select_related(
            "employee", "employee__department", "employee__position", "payroll"
        ).prefetch_related("history__actor", "disbursements__cash_account").get(
            pk=request_row.pk
        )
        return Response(_request_payload(request_row), status=201)


class EmployeeSelfServiceLeaveRequests(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (EmployeeSelfServicePermission,)

    def get(self, request):
        employee = _employee_for_user(request.user)
        rows = StaffLeaveRequest.objects.filter(employee=employee).select_related(
            "employee",
            "employee__department",
        )
        return Response(_paginated(rows, request.query_params, _leave_payload))

    @transaction.atomic
    def post(self, request):
        employee = _employee_for_user(request.user)
        leave_type = str(request.data.get("leave_type", "")).strip()
        if leave_type not in StaffLeaveRequest.LeaveType.values:
            raise ValidationError({"leave_type": "Choose a supported leave type."})
        start_date = _date(request.data.get("start_date"), "start_date")
        end_date = _date(request.data.get("end_date"), "end_date")
        if end_date < start_date:
            raise ValidationError({"end_date": "The end date must be on or after the start date."})
        if start_date < timezone.localdate():
            raise ValidationError({"start_date": "Leave cannot start in the past."})
        reason = str(request.data.get("reason", "")).strip()
        if not reason or len(reason) > 4000:
            raise ValidationError({"reason": "Add a reason of up to 4,000 characters."})
        if StaffLeaveRequest.objects.filter(
            employee=employee,
            status__in=(
                StaffLeaveRequest.Status.PENDING,
                StaffLeaveRequest.Status.APPROVED,
                StaffLeaveRequest.Status.MORE_INFO,
            ),
            start_date__lte=end_date,
            end_date__gte=start_date,
        ).exists():
            raise ValidationError(
                {"start_date": "This date range overlaps an active leave request."}
            )
        row = StaffLeaveRequest.objects.create(
            employee=employee,
            leave_type=leave_type,
            start_date=start_date,
            end_date=end_date,
            reason=reason,
        )
        transaction.on_commit(
            lambda: _notify_leave_managers(row),
            robust=True,
        )
        row = StaffLeaveRequest.objects.select_related(
            "employee",
            "employee__department",
        ).get(pk=row.pk)
        return Response(_leave_payload(row), status=201)


class StaffLeaveRequests(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffRequestManagementPermission,)

    def get(self, request):
        rows = StaffLeaveRequest.objects.select_related(
            "employee",
            "employee__department",
        )
        request_id = request.query_params.get("id")
        if request_id:
            rows = rows.filter(pk=_positive_id(request_id, "id"))
        status_filter = request.query_params.get("status", "")
        if status_filter and status_filter not in StaffLeaveRequest.Status.values:
            raise ValidationError({"status": "Choose a supported leave status."})
        if status_filter:
            rows = rows.filter(status=status_filter)
        department_id = request.query_params.get("department_id")
        if department_id:
            rows = rows.filter(
                employee__department_id=_positive_id(department_id, "department_id")
            )
        query = str(request.query_params.get("q", "")).strip()
        if query:
            rows = rows.filter(
                Q(employee__name__icontains=query)
                | Q(employee__employee_number__icontains=query)
            )
        return Response(_paginated(rows, request.query_params, _leave_payload))

    @transaction.atomic
    def post(self, request, pk):
        row = get_object_or_404(
            StaffLeaveRequest.objects.select_for_update().select_related(
                "employee",
                "employee__department",
            ),
            pk=pk,
        )
        if row.status not in (
            StaffLeaveRequest.Status.PENDING,
            StaffLeaveRequest.Status.MORE_INFO,
        ):
            raise ValidationError({"status": "This leave request has already been decided."})
        decision = str(request.data.get("status", "")).strip()
        if decision not in (
            StaffLeaveRequest.Status.APPROVED,
            StaffLeaveRequest.Status.REJECTED,
            StaffLeaveRequest.Status.MORE_INFO,
        ):
            raise ValidationError(
                {"status": "Choose approved, rejected or more_info."}
            )
        comments = str(request.data.get("comments", "")).strip()
        if len(comments) > 4000:
            raise ValidationError({"comments": "Keep feedback under 4,000 characters."})
        row.status = decision
        row.manager_comments = comments
        row.decided_by = request.user
        row.reviewed_at = timezone.now()
        row.save(
            update_fields=(
                "status",
                "manager_comments",
                "decided_by",
                "reviewed_at",
                "updated_at",
            )
        )
        transaction.on_commit(
            lambda: _notify_leave_employee(row),
            robust=True,
        )
        return Response(_leave_payload(row))


class EmployeeSelfServiceRequestDetail(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (EmployeeSelfServicePermission,)

    def get(self, request, pk):
        employee = _employee_for_user(request.user)
        row = get_object_or_404(
            EmployeeSelfServiceRequest.objects.select_related(
                "employee", "employee__department", "employee__position", "payroll",
                "advance_account",
            ).prefetch_related(
                "history__actor",
                "disbursements__cash_account",
                "disbursements__cash_transaction__journal_entry",
            ),
            pk=pk,
            employee=employee,
        )
        return Response(_request_payload(row))

    @transaction.atomic
    def post(self, request, pk):
        employee = _employee_for_user(request.user)
        row = get_object_or_404(
            EmployeeSelfServiceRequest.objects.select_for_update(),
            pk=pk,
            employee=employee,
        )
        if row.status not in (
            EmployeeSelfServiceRequest.Status.PENDING,
            EmployeeSelfServiceRequest.Status.UNDER_REVIEW,
        ):
            raise ValidationError({"status": "Only pending or under-review requests can be cancelled."})
        previous = row.status
        row.status = EmployeeSelfServiceRequest.Status.CANCELLED
        row.save(update_fields=("status", "updated_at"))
        _record_history(row, request.user, "cancelled", previous_status=previous)
        return Response({"id": row.pk, "status": row.status})


class StaffEmployeeRequests(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffRequestManagementPermission,)

    def get(self, request):
        rows = EmployeeSelfServiceRequest.objects.select_related(
            "employee",
            "employee__department",
            "employee__position",
            "payroll",
            "advance_account",
        ).prefetch_related(
            "history__actor",
            "disbursements__cash_account",
            "disbursements__cash_transaction__journal_entry",
        )
        request_id = request.query_params.get("id")
        if request_id:
            rows = rows.filter(pk=_positive_id(request_id, "id"))
        query = str(request.query_params.get("q", "")).strip()
        if query:
            rows = rows.filter(
                Q(reference__icontains=query)
                | Q(employee__name__icontains=query)
                | Q(employee__employee_number__icontains=query)
            )
        request_type = request.query_params.get("type")
        if request_type and request_type not in EmployeeSelfServiceRequest.RequestType.values:
            raise ValidationError({"type": "Choose a supported request type."})
        if request_type:
            rows = rows.filter(request_type=request_type)
        status_filter = request.query_params.get("status")
        if status_filter and status_filter not in EmployeeSelfServiceRequest.Status.values:
            raise ValidationError({"status": "Choose a supported request status."})
        if status_filter:
            rows = rows.filter(status=status_filter)
        department_id = request.query_params.get("department_id")
        if department_id:
            rows = rows.filter(employee__department_id=_positive_id(department_id, "department_id"))
        start = request.query_params.get("from")
        end = request.query_params.get("to")
        if start:
            start = _date(start, "from")
            rows = rows.filter(created_at__date__gte=start)
        if end:
            end = _date(end, "to")
            rows = rows.filter(created_at__date__lte=end)
        if start and end and end < start:
            raise ValidationError({"to": "The end date must be on or after the start date."})
        result = _paginated(rows, request.query_params, _request_payload)
        result["cash_accounts"] = [
            {
                "id": account.pk,
                "name": account.name,
                "kind": account.kind,
                "balance_ugx": str(account.balance_ugx()),
            }
            for account in CashFinanceAccount.objects.filter(is_active=True)
        ]
        result["advance_accounts"] = [
            {
                "id": account.pk,
                "code": account.code,
                "name": account.name,
            }
            for account in FinanceAccount.objects.filter(
                is_active=True,
                account_type=FinanceAccount.AccountType.ASSET,
            )
        ]
        result["department_options"] = list(
            FinanceDepartment.objects.filter(is_active=True)
            .order_by("name")
            .values("id", "name")
        )
        return Response(result)


class StaffEmployeeRequestDetail(StaffRequestManagementPermission, APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffRequestManagementPermission,)

    def get(self, request, pk):
        row = get_object_or_404(
            EmployeeSelfServiceRequest.objects.select_related(
                "employee",
                "employee__department",
                "employee__position",
                "employee__user",
                "payroll",
                "advance_account",
            ).prefetch_related(
                "history__actor",
                "disbursements__cash_account",
                "disbursements__cash_transaction__journal_entry",
            ),
            pk=pk,
        )
        if row.employee.user_id == request.user.pk:
            raise PermissionDenied("You cannot review your own request.")
        payload = _request_payload(row)
        if row.payroll_id:
            payroll = row.payroll
            payroll_line = PayrollLine.objects.filter(
                payroll=payroll,
                employee=row.employee,
            ).first()
        else:
            payroll_line = PayrollLine.objects.filter(
                employee=row.employee,
                payroll__status__in=(
                    PayrollPeriod.Status.APPROVED,
                    PayrollPeriod.Status.PAID,
                ),
            ).select_related("payroll").order_by("-payroll__start_date").first()
            payroll = payroll_line.payroll if payroll_line else None
        if payroll:
            start_date = payroll.start_date
            end_date = payroll.end_date
        else:
            end_date = timezone.localdate()
            start_date = end_date.replace(day=1)
        payload["employee_context"] = {
            "attendance": [
                {
                    "date": record.work_date.isoformat(),
                    "status": record.status,
                    "worked_hours": str(record.worked_hours),
                    "note": record.note,
                }
                for record in PayrollAttendance.objects.filter(
                    employee=row.employee,
                    work_date__range=(start_date, end_date),
                ).order_by("work_date")
            ],
            "payroll": (
                {
                    "period": payroll.name,
                    "status": payroll.status,
                    "basic_salary_ugx": str(payroll_line.basic_salary_ugx),
                    "allowances_ugx": str(payroll_line.allowances_ugx),
                    "deductions_ugx": str(payroll_line.deductions_ugx),
                    "net_salary_ugx": str(payroll_line.net_salary_ugx),
                    "paid_ugx": str(_paid_for_line(payroll_line)),
                    "outstanding_ugx": str(max(
                        payroll_line.net_salary_ugx - _paid_for_line(payroll_line),
                        ZERO,
                    )),
                }
                if payroll_line and payroll else None
            ),
        }
        return Response(payload)


class StaffEmployeeRequestReview(StaffRequestManagementPermission, APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffRequestManagementPermission,)

    @transaction.atomic
    def post(self, request, pk):
        row = get_object_or_404(
            EmployeeSelfServiceRequest.objects.select_for_update().select_related(
                "employee", "payroll"
            ),
            pk=pk,
        )
        if row.employee.user_id == request.user.pk:
            raise PermissionDenied("You cannot review your own request.")
        if row.status != EmployeeSelfServiceRequest.Status.PENDING:
            raise ValidationError({"status": "Only pending requests can move under review."})
        comments = str(request.data.get("comments", "")).strip()
        if len(comments) > 4000:
            raise ValidationError({"comments": "Keep management comments under 4,000 characters."})
        row.status = EmployeeSelfServiceRequest.Status.UNDER_REVIEW
        row.save(update_fields=("status", "updated_at"))
        _record_history(
            row,
            request.user,
            "under_review",
            previous_status=EmployeeSelfServiceRequest.Status.PENDING,
            comments=comments,
        )
        return Response({"id": row.pk, "status": row.status})


class StaffEmployeeRequestDecision(StaffRequestManagementPermission, APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffRequestManagementPermission,)

    @transaction.atomic
    def post(self, request, pk):
        row = get_object_or_404(
            EmployeeSelfServiceRequest.objects.select_for_update().select_related(
                "employee", "payroll"
            ),
            pk=pk,
        )
        if row.employee.user_id == request.user.pk:
            raise PermissionDenied("You cannot approve or reject your own request.")
        if row.status not in (
            EmployeeSelfServiceRequest.Status.PENDING,
            EmployeeSelfServiceRequest.Status.UNDER_REVIEW,
        ):
            raise ValidationError({"status": "This request has already been decided."})
        action = str(request.data.get("action", "")).strip()
        comments = str(request.data.get("comments", "")).strip()
        if len(comments) > 4000:
            raise ValidationError({"comments": "Keep management comments under 4,000 characters."})
        previous = row.status
        if action == "reject":
            if not comments:
                raise ValidationError({"comments": "Add a reason when rejecting a request."})
            row.status = EmployeeSelfServiceRequest.Status.REJECTED
            row.amount_approved_ugx = ZERO
            row.management_comments = comments
            row.approved_by = request.user
            row.reviewed_at = timezone.now()
            row.save(update_fields=(
                "status", "amount_approved_ugx", "management_comments",
                "approved_by", "reviewed_at", "updated_at",
            ))
            _record_history(
                row, request.user, "rejected", previous_status=previous,
                comments=comments,
            )
            transaction.on_commit(
                lambda: _notify_employee(
                    row, "Request update", f"Request {row.reference} was rejected."
                ),
                robust=True,
            )
            return Response({"id": row.pk, "status": row.status})

        if action != "approve":
            raise ValidationError({"action": "Choose approve or reject."})
        approved = _money(
            request.data.get("approved_amount_ugx", row.amount_requested_ugx),
            "approved_amount_ugx",
        )
        if approved > row.amount_requested_ugx:
            raise ValidationError({"approved_amount_ugx": "Approved amount cannot exceed the amount requested."})
        if row.request_type == EmployeeSelfServiceRequest.RequestType.SALARY_PAYMENT:
            line = PayrollLine.objects.select_for_update().filter(
                payroll=row.payroll,
                employee=row.employee,
            ).first()
            if not line:
                raise ValidationError({"payroll_id": "The linked payroll line no longer exists."})
            outstanding = max(line.net_salary_ugx - _paid_for_line(line), ZERO)
            if approved > outstanding:
                raise ValidationError({
                    "approved_amount_ugx": f"Approval cannot exceed outstanding payroll of {outstanding} UGX."
                })
        else:
            repayment = _money(
                request.data.get("repayment_per_period_ugx"),
                "repayment_per_period_ugx",
            )
            if repayment > approved:
                raise ValidationError({"repayment_per_period_ugx": "Repayment per period cannot exceed the approved advance."})
            start_period = _date(request.data.get("repayment_start_period"), "repayment_start_period")
            if start_period.day != 1:
                raise ValidationError({"repayment_start_period": "Choose the first day of a payroll month."})
            account_id = _positive_id(request.data.get("advance_account_id"), "advance_account_id")
            advance_account = FinanceAccount.objects.filter(
                pk=account_id,
                is_active=True,
                account_type=FinanceAccount.AccountType.ASSET,
            ).first()
            if not advance_account:
                raise ValidationError({"advance_account_id": "Choose an active asset account for employee advances."})
            row.repayment_per_period_ugx = repayment
            row.repayment_start_period = start_period
            row.advance_account = advance_account

        row.status = (
            EmployeeSelfServiceRequest.Status.APPROVED
            if approved == row.amount_requested_ugx
            else EmployeeSelfServiceRequest.Status.PARTIALLY_APPROVED
        )
        row.amount_approved_ugx = approved
        row.management_comments = comments
        row.approved_by = request.user
        row.reviewed_at = timezone.now()
        row.save(update_fields=(
            "status", "amount_approved_ugx", "management_comments",
            "approved_by", "reviewed_at", "repayment_per_period_ugx",
            "repayment_start_period", "advance_account", "updated_at",
        ))
        _record_history(
            row, request.user, "approved", previous_status=previous,
            amount=approved, comments=comments,
            details={
                "repayment_per_period_ugx": str(row.repayment_per_period_ugx),
                "repayment_start_period": (
                    row.repayment_start_period.isoformat()
                    if row.repayment_start_period else ""
                ),
                "advance_account": row.advance_account_id,
            },
        )
        transaction.on_commit(
            lambda: _notify_employee(
                row, "Request update", f"Request {row.reference} was {row.status.replace('_', ' ')}."
            ),
            robust=True,
        )
        return Response({"id": row.pk, "status": row.status})


class StaffEmployeeRequestDisbursement(StaffRequestManagementPermission, APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffRequestManagementPermission,)

    @transaction.atomic
    def post(self, request, pk):
        row = get_object_or_404(
            EmployeeSelfServiceRequest.objects.select_for_update().select_related(
                "employee", "payroll", "advance_account"
            ),
            pk=pk,
        )
        if row.employee.user_id == request.user.pk:
            raise PermissionDenied("You cannot pay your own request.")
        if row.status not in (
            EmployeeSelfServiceRequest.Status.APPROVED,
            EmployeeSelfServiceRequest.Status.PARTIALLY_APPROVED,
        ):
            raise ValidationError({"status": "Only approved requests can be paid."})

        idempotency_key = str(request.data.get("idempotency_key", "")).strip()
        if not idempotency_key or len(idempotency_key) > 64:
            raise ValidationError({"idempotency_key": "A unique payment idempotency key is required."})
        duplicate = EmployeeRequestDisbursement.objects.filter(
            request=row,
            cash_transaction__idempotency_key=idempotency_key,
        ).first()
        if duplicate:
            return Response({
                "id": duplicate.pk,
                "reference": duplicate.cash_transaction.reference,
                "status": row.status,
            })

        amount = _money(request.data.get("amount_ugx"), "amount_ugx")
        already_disbursed = row.disbursements.aggregate(
            total=Sum("amount_ugx")
        )["total"] or ZERO
        available = row.amount_approved_ugx - already_disbursed
        if amount > available:
            raise ValidationError({"amount_ugx": f"Payment cannot exceed the approved unpaid amount of {available} UGX."})

        payment_date = _date(
            request.data.get("payment_date"),
            "payment_date",
            default=timezone.localdate(),
        )
        period_for_date(payment_date)
        account_id = _positive_id(request.data.get("cash_account_id"), "cash_account_id")
        cash_account = CashFinanceAccount.objects.select_for_update().select_related(
            "finance_account"
        ).filter(
            pk=account_id,
            is_active=True,
        ).first()
        if (
            not cash_account
            or not cash_account.finance_account.is_active
            or cash_account.finance_account.account_type != FinanceAccount.AccountType.ASSET
        ):
            raise ValidationError({"cash_account_id": "Choose an active cash, bank or mobile money account linked to an asset account."})
        if cash_account.balance_ugx() < amount:
            raise ValidationError({"cash_account_id": "The selected account does not have enough available funds."})

        if row.request_type == EmployeeSelfServiceRequest.RequestType.SALARY_PAYMENT:
            line = PayrollLine.objects.select_for_update().filter(
                payroll=row.payroll,
                employee=row.employee,
            ).select_related("payroll").first()
            if not line:
                raise ValidationError({"payroll_id": "The linked payroll line no longer exists."})
            if amount > max(line.net_salary_ugx - _paid_for_line(line), ZERO):
                raise ValidationError({"amount_ugx": "Payment exceeds this employee's remaining payroll balance."})
            liability_line = JournalEntry.objects.filter(
                pk=row.payroll.journal_entry_id,
                lines__account__account_type=FinanceAccount.AccountType.LIABILITY,
                lines__credit_ugx__gt=0,
            ).values_list("lines__account_id", flat=True).first()
            if not liability_line:
                raise ValidationError({"payroll_id": "The payroll journal has no salary liability account to settle."})
            counter_account = FinanceAccount.objects.get(pk=liability_line)
            description = f"Salary payment {row.reference} for {row.payroll.name}"
        else:
            counter_account = row.advance_account
            if not counter_account or counter_account.account_type != FinanceAccount.AccountType.ASSET:
                raise ValidationError({"advance_account": "An approved employee advance asset account is required."})
            description = f"Salary advance {row.reference}"

        cash_transaction = CashFinanceTransaction.objects.create(
            account=cash_account,
            transaction_type=CashFinanceTransaction.TransactionType.PAYMENT,
            idempotency_key=idempotency_key,
            transaction_date=payment_date,
            description=description[:240],
            amount_ugx=amount,
            net_ugx=-amount,
            department=row.employee.department,
            related_party=row.employee.name,
            created_by=request.user,
        )
        entry = create_journal_entry(
            source_type=JournalEntry.SourceType.CASH_TRANSACTION,
            source_id=cash_transaction.pk,
            entry_date=payment_date,
            memo=description,
            actor=request.user,
            entries=[
                (counter_account, amount, ZERO, description),
                (cash_account.finance_account, ZERO, amount, description),
            ],
        )
        cash_transaction.journal_entry = entry
        cash_transaction.save(update_fields=("journal_entry",))
        disbursement = EmployeeRequestDisbursement.objects.create(
            request=row,
            amount_ugx=amount,
            payment_date=payment_date,
            cash_account=cash_account,
            cash_transaction=cash_transaction,
            created_by=request.user,
        )
        total_disbursed = already_disbursed + amount
        previous = row.status
        if total_disbursed >= row.amount_approved_ugx:
            row.status = EmployeeSelfServiceRequest.Status.PAID
            row.save(update_fields=("status", "updated_at"))
        _record_history(
            row,
            request.user,
            "payment_recorded",
            previous_status=previous,
            amount=amount,
            comments=str(request.data.get("comments", "")).strip(),
            details={
                "disbursement_id": disbursement.pk,
                "cash_reference": cash_transaction.reference,
                "journal_reference": entry.reference,
                "cash_account": cash_account.name,
                "payment_date": payment_date.isoformat(),
            },
        )
        if row.request_type == EmployeeSelfServiceRequest.RequestType.SALARY_PAYMENT:
            _refresh_payroll_paid_status(row.payroll)
        transaction.on_commit(
            lambda: _notify_employee(
                row,
                "Payment recorded",
                f"Payment for request {row.reference} has been recorded.",
            ),
            robust=True,
        )
        transaction.on_commit(
            lambda: _notify_payment_managers(row, disbursement),
            robust=True,
        )
        return Response({
            "id": disbursement.pk,
            "reference": cash_transaction.reference,
            "journal_reference": entry.reference,
            "status": row.status,
        }, status=201)


def _refresh_payroll_paid_status(payroll):
    lines = PayrollLine.objects.filter(payroll=payroll).only(
        "id", "employee_id", "payroll_id", "net_salary_ugx"
    )
    for line in lines:
        if _paid_for_line(line) < line.net_salary_ugx:
            return
    payroll.status = PayrollPeriod.Status.PAID
    payroll.save(update_fields=("status",))
