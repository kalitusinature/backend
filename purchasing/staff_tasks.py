from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from core.authentication import StaffTokenAuthentication
from rest_framework.response import Response
from rest_framework.views import APIView

from core.page_access import user_has_page_access
from core.push_notifications import notify_users
from .models import FinanceEmployee, StaffTask
from .permissions import PurchasingRolePermission

TASK_MANAGEMENT_ROLES = {
    "Manager",
    "Admin",
    "Administrator",
    "Purchasing Manager",
    "HR Manager",
}


def _can_manage_tasks(user):
    return user.is_superuser or user.groups.filter(
        name__in=TASK_MANAGEMENT_ROLES
    ).exists()


def _task_is_payroll_review_candidate(task):
    if task.payroll_line_id or task.deduction_approved_at or task.status == StaffTask.Status.CONFIRMED:
        return False
    return (
        task.due_date < timezone.localdate()
        or task.payroll_review_required_at is not None
    )


def _task_payload(task, user, can_manage, is_superuser):
    review_candidate = _task_is_payroll_review_candidate(task)
    can_view_payroll_status = can_manage or task.employee.user_id == user.pk
    hourly_rate = Decimal("0")
    employee = task.employee
    if employee.pay_basis == FinanceEmployee.PayBasis.MONTHLY:
        hourly_rate = employee.basic_salary_ugx / Decimal("30") / Decimal("8")
    else:
        hourly_rate = employee.daily_rate_ugx / Decimal("8")
    deduction_estimate = task.allotted_hours * hourly_rate
    return {
        "id": task.pk,
        "title": task.title,
        "description": task.description,
        "employee_id": task.employee_id,
        "employee_name": task.employee.name,
        "due_date": task.due_date.isoformat(),
        "allotted_hours": str(task.allotted_hours),
        "visible_to_employees": task.visible_to_employees,
        "status": task.status,
        "completion_comment": task.completion_comment,
        "review_comment": task.review_comment,
        "created_by": task.created_by.get_full_name() or task.created_by.get_username(),
        "created_at": task.created_at.isoformat(),
        "submitted_at": task.submitted_at.isoformat() if task.submitted_at else None,
        "reviewed_at": task.reviewed_at.isoformat() if task.reviewed_at else None,
        "payroll_review_candidate": (
            review_candidate if can_view_payroll_status else False
        ),
        "deduction_approved": (
            task.deduction_approved_at is not None
            if can_view_payroll_status else False
        ),
        "deduction_amount_ugx": (
            str(deduction_estimate.quantize(
                Decimal("0.01"),
                rounding=ROUND_HALF_UP,
            ))
            if is_superuser and (review_candidate or task.deduction_approved_at)
            else None
        ),
        "payroll_applied": (
            task.payroll_line_id is not None
            if can_view_payroll_status else False
        ),
        "can_complete": task.employee.user_id == user.pk and task.status in (
            StaffTask.Status.ASSIGNED,
            StaffTask.Status.REJECTED,
        ),
        "can_review": can_manage and task.status == StaffTask.Status.SUBMITTED,
        "can_approve_deduction": (
            is_superuser and review_candidate
        ),
    }


class StaffTasks(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (PurchasingRolePermission,)

    def get(self, request):
        can_manage = _can_manage_tasks(request.user)
        is_superuser = request.user.is_superuser
        tasks = StaffTask.objects.select_related(
            "employee",
            "employee__user",
            "created_by",
            "reviewed_by",
            "deduction_approved_by",
            "payroll_line",
        )
        if can_manage:
            task_rows = list(tasks.all())
        else:
            employee = FinanceEmployee.objects.filter(
                user=request.user,
                is_active=True,
            ).first()
            task_rows = list(
                tasks.filter(employee=employee)
                if employee
                else tasks.none()
            )
            if employee:
                task_rows.extend(
                    tasks.filter(visible_to_employees=True)
                    .exclude(employee=employee)
                )
                task_rows = list({task.pk: task for task in task_rows}.values())
        task_rows.sort(key=lambda task: (task.due_date, -task.pk))
        payload = [
            _task_payload(task, request.user, can_manage, is_superuser)
            for task in task_rows
        ]
        employees = []
        if can_manage:
            for employee in FinanceEmployee.objects.filter(
                is_active=True,
                user__is_active=True,
                user__is_staff=True,
            ).select_related("user").order_by("name"):
                if user_has_page_access(employee.user, ("tasks",)):
                    employees.append({"id": employee.pk, "name": employee.name})
        return Response({
            "tasks": payload,
            "employees": employees,
            "can_manage": can_manage,
            "is_superuser": is_superuser,
            "summary": {
                "open": sum(
                    task.status != StaffTask.Status.CONFIRMED
                    for task in task_rows
                ),
                "awaiting_review": sum(
                    task.status == StaffTask.Status.SUBMITTED
                    for task in task_rows
                ),
                "payroll_review": sum(
                    row["payroll_review_candidate"] for row in payload
                ),
            },
        })

    def post(self, request):
        if not _can_manage_tasks(request.user):
            raise PermissionDenied("Only managers and administrators can assign tasks.")
        title = str(request.data.get("title", "")).strip()
        if not title:
            raise ValidationError({"title": "Enter a task title."})
        if len(title) > 160:
            raise ValidationError({"title": "Task titles must be 160 characters or fewer."})
        try:
            employee_id = int(request.data.get("employee_id"))
        except (TypeError, ValueError):
            raise ValidationError({"employee_id": "Choose an employee."})
        employee = get_object_or_404(
            FinanceEmployee.objects.select_related("user"),
            pk=employee_id,
            is_active=True,
            user__is_active=True,
            user__is_staff=True,
        )
        if not user_has_page_access(employee.user, ("tasks",)):
            raise ValidationError({
                "employee_id": "Give this employee access to the Staff Tasks page before assigning work."
            })
        try:
            due_date = date.fromisoformat(str(request.data.get("due_date", "")))
        except ValueError:
            raise ValidationError({"due_date": "Enter a valid due date."})
        try:
            allotted_hours = Decimal(str(request.data.get("allotted_hours", "")))
        except (InvalidOperation, ValueError):
            raise ValidationError({"allotted_hours": "Enter valid allotted hours."})
        if not allotted_hours.is_finite() or allotted_hours <= 0 or allotted_hours > Decimal("99999.99"):
            raise ValidationError({"allotted_hours": "Allotted hours must be greater than zero."})
        visible = request.data.get("visible_to_employees", True)
        if not isinstance(visible, bool):
            raise ValidationError({
                "visible_to_employees": "Choose whether employees can see this task."
            })
        task = StaffTask.objects.create(
            title=title,
            description=str(request.data.get("description", "")).strip(),
            employee=employee,
            due_date=due_date,
            allotted_hours=allotted_hours,
            visible_to_employees=visible,
            created_by=request.user,
        )
        if employee.user_id:
            notify_users(
                [employee.user_id],
                "New staff task",
                f"{task.title} has been assigned to you.",
                f"staff-task-{task.pk}",
                "tasks",
                task_id=task.pk,
                category="staff",
                priority="important",
                event_key=f"staff-task-assigned-{task.pk}",
                related_type="staff_task",
                related_id=task.pk,
                action_url=f"/?page=tasks&task={task.pk}",
            )
        return Response(
            _task_payload(task, request.user, True, request.user.is_superuser),
            status=201,
        )


class StaffTaskAction(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (PurchasingRolePermission,)

    @transaction.atomic
    def post(self, request, pk, action):
        task = get_object_or_404(
            StaffTask.objects.select_for_update().select_related(
                "employee",
                "employee__user",
                "created_by",
                "payroll_line",
            ),
            pk=pk,
        )
        can_manage = _can_manage_tasks(request.user)
        is_superuser = request.user.is_superuser
        comment = str(request.data.get("comment", "")).strip()
        now = timezone.now()

        if action == "complete":
            if task.employee.user_id != request.user.pk:
                raise PermissionDenied("Only the assigned employee can submit this task.")
            if task.status not in (StaffTask.Status.ASSIGNED, StaffTask.Status.REJECTED):
                raise ValidationError({"status": "This task cannot be submitted in its current state."})
            task.status = StaffTask.Status.SUBMITTED
            task.completion_comment = comment
            task.submitted_at = now
            task.save(update_fields=(
                "status", "completion_comment", "submitted_at", "updated_at"
            ))
            notify_users(
                [task.created_by_id],
                "Task ready for review",
                f"{task.employee.name} submitted “{task.title}”.",
                f"staff-task-review-{task.pk}",
                "tasks",
                task_id=task.pk,
                category="staff",
                priority="important",
                event_key=f"staff-task-submitted-{task.pk}-{task.updated_at.isoformat()}",
                related_type="staff_task",
                related_id=task.pk,
                action_url=f"/?page=tasks&task={task.pk}",
            )
        elif action in {"confirm", "reject"}:
            if not can_manage:
                raise PermissionDenied("Only managers and administrators can review tasks.")
            if task.status != StaffTask.Status.SUBMITTED:
                raise ValidationError({"status": "Only submitted tasks can be reviewed."})
            task.status = (
                StaffTask.Status.CONFIRMED
                if action == "confirm"
                else StaffTask.Status.REJECTED
            )
            task.review_comment = comment
            task.reviewed_at = now
            task.reviewed_by = request.user
            fields = [
                "status", "review_comment", "reviewed_at", "reviewed_by",
                "updated_at",
            ]
            if action == "reject" and not task.payroll_review_required_at:
                task.payroll_review_required_at = now
                fields.append("payroll_review_required_at")
            task.save(update_fields=fields)
            if task.employee.user_id:
                notify_users(
                    [task.employee.user_id],
                    "Task review update",
                    f"Your task “{task.title}” was {task.status}.",
                    f"staff-task-result-{task.pk}",
                    "tasks",
                    task_id=task.pk,
                    category="staff",
                    priority="important",
                    event_key=f"staff-task-reviewed-{task.pk}-{task.status}-{task.updated_at.isoformat()}",
                    related_type="staff_task",
                    related_id=task.pk,
                    action_url=f"/?page=tasks&task={task.pk}",
                )
        elif action == "approve-deduction":
            if not is_superuser:
                raise PermissionDenied("Only a superadmin can approve task deductions.")
            if not _task_is_payroll_review_candidate(task):
                raise ValidationError({
                    "deduction": "This task is not eligible for payroll review."
                })
            task.deduction_approved_at = now
            task.deduction_approved_by = request.user
            task.save(update_fields=(
                "deduction_approved_at",
                "deduction_approved_by",
                "updated_at",
            ))
        else:
            raise ValidationError({"action": "Choose a supported task action."})

        task.refresh_from_db()
        return Response(
            _task_payload(task, request.user, can_manage, is_superuser)
        )
