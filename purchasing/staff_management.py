import json
from decimal import Decimal, InvalidOperation

from django.core.validators import URLValidator, validate_email
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.contrib.auth import get_user_model
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.text import slugify
from core.authentication import StaffTokenAuthentication
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from core.models import StaffProfile
from core.page_access import page_access_for_request, user_has_page_access
from core.staff_api_serializers import (
    ImageFileField,
    _new_image_public_id,
    _upload_cloudinary_image,
)
from .finance import delete_purchasing_record_graph
from .models import (
    FinanceDepartment,
    FinanceEmployee,
    FinanceJobPosition,
    StaffEmployeeAssignmentHistory,
    StaffManagementAuditLog,
)


STAFF_MANAGEMENT_ROLES = ("HR Manager",)


class StaffManagementPermission(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated or not user.is_staff:
            return False
        if StaffProfile.objects.filter(user=user, must_change_password=True).exists():
            return False
        if user.is_superuser:
            return True
        pages = page_access_for_request(request)
        if pages is not None:
            return user_has_page_access(user, pages)
        return user.groups.filter(name__in=STAFF_MANAGEMENT_ROLES).exists()


class StaffManagementAPIView(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffManagementPermission,)
    parser_classes = (JSONParser, FormParser, MultiPartParser)


def _text(data, field, current="", maximum=None):
    value = data.get(field, current)
    if value is None:
        value = ""
    value = str(value).strip()
    if maximum and len(value) > maximum:
        raise ValidationError({field: f"Must be {maximum} characters or fewer."})
    return value


def _date(data, field, current=None):
    value = data.get(field, current)
    if value in (None, ""):
        return None
    result = parse_date(str(value))
    if not result:
        raise ValidationError({field: "Use YYYY-MM-DD format."})
    return result


def _related_id(data, field, current_id=None):
    value = data.get(field, current_id)
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValidationError({field: "Choose a valid record."})


def _active_department(data, field="department_id", current=None):
    if field not in data and current:
        return current
    department_id = _related_id(data, field, current.pk if current else None)
    if department_id is None:
        return None
    if current and current.pk == department_id:
        return current
    department = FinanceDepartment.objects.filter(
        pk=department_id,
        is_active=True,
    ).first()
    if not department:
        raise ValidationError({field: "Choose an active department."})
    return department


def _employee_payload(employee, include_sensitive=False):
    payload = {
        "id": employee.pk,
        "name": employee.name,
        "first_name": employee.first_name,
        "middle_name": employee.middle_name,
        "last_name": employee.last_name,
        "employee_number": employee.employee_number,
        "user_id": employee.user_id,
        "linked_account": (
            employee.user.get_full_name() or employee.user.username
            if employee.user_id
            else ""
        ),
        "phone": employee.phone,
        "email": employee.email,
        "profile_photo_url": employee.profile_photo_url,
        "department_id": employee.department_id,
        "department": employee.department.name if employee.department_id else "",
        "position_id": employee.position_id,
        "position": employee.position.name if employee.position_id else "",
        "employment_type": employee.employment_type,
        "reporting_manager_id": employee.reporting_manager_id,
        "reporting_manager": employee.reporting_manager.name if employee.reporting_manager_id else "",
        "date_hired": employee.date_hired.isoformat() if employee.date_hired else "",
        "contract_start_date": employee.contract_start_date.isoformat() if employee.contract_start_date else "",
        "contract_end_date": employee.contract_end_date.isoformat() if employee.contract_end_date else "",
        "probation_months": employee.probation_months,
        "work_location": employee.work_location,
        "employee_category": employee.employee_category,
        "basic_salary_ugx": str(employee.basic_salary_ugx),
        "pay_basis": employee.pay_basis,
        "daily_rate_ugx": str(employee.daily_rate_ugx),
        "scheduled_weekdays": employee.scheduled_weekdays,
        "is_active": employee.is_active,
    }
    if include_sensitive:
        payload.update(
            {
                "date_of_birth": employee.date_of_birth.isoformat() if employee.date_of_birth else "",
                "gender": employee.gender,
                "nationality": employee.nationality,
                "national_id": employee.national_id,
                "address": employee.address,
                "emergency_contact_name": employee.emergency_contact_name,
                "emergency_contact_relationship": employee.emergency_contact_relationship,
                "emergency_contact_phone": employee.emergency_contact_phone,
                "payment_method": employee.payment_method,
                "bank_name": employee.bank_name,
                "bank_account_name": employee.bank_account_name,
                "bank_account_number": employee.bank_account_number,
                "mobile_money_provider": employee.mobile_money_provider,
                "mobile_money_number": employee.mobile_money_number,
            }
        )
    return payload


def _employee_values(data, current=None, allow_user_link=False):
    first_name = _text(data, "first_name", current.first_name if current else "", 80)
    middle_name = _text(data, "middle_name", current.middle_name if current else "", 80)
    last_name = _text(data, "last_name", current.last_name if current else "", 80)
    supplied_name = _text(data, "name", current.name if current else "", 160)
    name = " ".join(part for part in (first_name, middle_name, last_name) if part)
    if not name:
        name = supplied_name
    if not name:
        raise ValidationError({"name": "Employee name is required."})

    employee_number = _text(
        data,
        "employee_number",
        current.employee_number if current else "",
        32,
    )
    if not employee_number:
        raise ValidationError({"employee_number": "Employee number is required."})

    department = _active_department(
        data,
        current=current.department if current else None,
    )
    position_id = _related_id(
        data,
        "position_id",
        current.position_id if current else None,
    )
    position = None
    if position_id is not None:
        if (
            current
            and current.position_id == position_id
        ):
            position = current.position
        else:
            position = FinanceJobPosition.objects.filter(
                pk=position_id,
                is_active=True,
            ).select_related("department").first()
        if not position:
            raise ValidationError({"position_id": "Choose an active job position."})
        if not department or position.department_id != department.pk:
            raise ValidationError({"position_id": "Position must belong to the selected department."})

    manager_id = _related_id(
        data,
        "reporting_manager_id",
        current.reporting_manager_id if current else None,
    )
    manager = None
    if manager_id is not None:
        if (
            current
            and current.reporting_manager_id == manager_id
        ):
            manager = current.reporting_manager
        else:
            manager = FinanceEmployee.objects.filter(pk=manager_id, is_active=True).first()
        if not manager:
            raise ValidationError({"reporting_manager_id": "Choose an active employee."})
        if current and manager.pk == current.pk:
            raise ValidationError({"reporting_manager_id": "An employee cannot report to themselves."})

    employment_type = _text(
        data,
        "employment_type",
        current.employment_type if current else FinanceEmployee.EmploymentType.PERMANENT,
        16,
    )
    if employment_type not in FinanceEmployee.EmploymentType.values:
        raise ValidationError({"employment_type": "Choose a supported employment type."})

    pay_basis = _text(
        data,
        "pay_basis",
        current.pay_basis if current else (
            FinanceEmployee.PayBasis.DAILY
            if employment_type == FinanceEmployee.EmploymentType.CASUAL
            else FinanceEmployee.PayBasis.MONTHLY
        ),
        12,
    )
    if pay_basis not in FinanceEmployee.PayBasis.values:
        raise ValidationError({"pay_basis": "Choose monthly or daily pay."})

    daily_rate_raw = data.get(
        "daily_rate_ugx",
        current.daily_rate_ugx if current else "0",
    )
    try:
        daily_rate = Decimal(str(daily_rate_raw))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError({"daily_rate_ugx": "Enter a valid daily rate."})
    if not daily_rate.is_finite() or daily_rate < 0:
        raise ValidationError({"daily_rate_ugx": "Daily rate must be zero or greater."})
    if daily_rate > Decimal("999999999999.99"):
        raise ValidationError({"daily_rate_ugx": "Daily rate exceeds the supported maximum."})

    weekdays_raw = data.get(
        "scheduled_weekdays",
        current.scheduled_weekdays if current else [],
    )
    if isinstance(weekdays_raw, str):
        try:
            weekdays_raw = json.loads(weekdays_raw)
        except json.JSONDecodeError:
            raise ValidationError(
                {"scheduled_weekdays": "Choose the employee's scheduled weekdays."}
            )
    if not isinstance(weekdays_raw, list):
        raise ValidationError({"scheduled_weekdays": "Choose the employee's scheduled weekdays."})
    weekdays = []
    for weekday in weekdays_raw:
        if isinstance(weekday, bool):
            raise ValidationError({"scheduled_weekdays": "Weekdays must be numbered 0 through 6."})
        try:
            weekday_value = int(weekday)
        except (TypeError, ValueError):
            raise ValidationError({"scheduled_weekdays": "Weekdays must be numbered 0 through 6."})
        if weekday_value < 0 or weekday_value > 6 or weekday_value in weekdays:
            raise ValidationError({"scheduled_weekdays": "Choose unique weekdays from Monday through Sunday."})
        weekdays.append(weekday_value)
    weekdays.sort()

    payment_method = _text(
        data,
        "payment_method",
        current.payment_method if current else "",
        16,
    )
    if payment_method and payment_method not in FinanceEmployee.PaymentMethod.values:
        raise ValidationError({"payment_method": "Choose a supported payment method."})

    email = _text(data, "email", current.email if current else "", 254)
    if email:
        try:
            validate_email(email)
        except DjangoValidationError:
            raise ValidationError({"email": "Enter a valid email address."})

    profile_photo_url = _text(
        data,
        "profile_photo_url",
        current.profile_photo_url if current else "",
        1000,
    )
    if profile_photo_url:
        try:
            URLValidator(schemes=["https"])(profile_photo_url)
        except DjangoValidationError:
            raise ValidationError({"profile_photo_url": "Use a secure HTTPS image URL."})

    salary_value = data.get(
        "basic_salary_ugx",
        current.basic_salary_ugx if current else "0",
    )
    try:
        salary = Decimal(str(salary_value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError({"basic_salary_ugx": "Enter a valid salary amount."})
    if not salary.is_finite() or salary < 0:
        raise ValidationError({"basic_salary_ugx": "Salary must be zero or greater."})
    if salary > Decimal("999999999999.99"):
        raise ValidationError({"basic_salary_ugx": "Salary exceeds the supported maximum."})

    probation_raw = data.get(
        "probation_months",
        current.probation_months if current else None,
    )
    if probation_raw in (None, ""):
        probation_months = None
    else:
        try:
            probation_months = int(probation_raw)
        except (TypeError, ValueError):
            raise ValidationError({"probation_months": "Enter a valid number of months."})
        if probation_months < 0 or probation_months > 120:
            raise ValidationError({"probation_months": "Enter a value between 0 and 120."})

    is_active = data.get("is_active", current.is_active if current else True)
    if isinstance(is_active, str):
        if is_active.lower() == "true":
            is_active = True
        elif is_active.lower() == "false":
            is_active = False

    values = {
        "name": name,
        "first_name": first_name,
        "middle_name": middle_name,
        "last_name": last_name,
        "employee_number": employee_number,
        "date_of_birth": _date(data, "date_of_birth", current.date_of_birth if current else None),
        "gender": _text(data, "gender", current.gender if current else "", 32),
        "nationality": _text(data, "nationality", current.nationality if current else "", 80),
        "national_id": _text(data, "national_id", current.national_id if current else "", 80),
        "phone": _text(data, "phone", current.phone if current else "", 40),
        "email": email,
        "profile_photo_url": profile_photo_url,
        "address": _text(data, "address", current.address if current else ""),
        "emergency_contact_name": _text(data, "emergency_contact_name", current.emergency_contact_name if current else "", 160),
        "emergency_contact_relationship": _text(data, "emergency_contact_relationship", current.emergency_contact_relationship if current else "", 80),
        "emergency_contact_phone": _text(data, "emergency_contact_phone", current.emergency_contact_phone if current else "", 40),
        "department": department,
        "position": position,
        "employment_type": employment_type,
        "reporting_manager": manager,
        "date_hired": _date(data, "date_hired", current.date_hired if current else None),
        "contract_start_date": _date(data, "contract_start_date", current.contract_start_date if current else None),
        "contract_end_date": _date(data, "contract_end_date", current.contract_end_date if current else None),
        "probation_months": probation_months,
        "work_location": _text(data, "work_location", current.work_location if current else "", 160),
        "employee_category": _text(data, "employee_category", current.employee_category if current else "", 80),
        "basic_salary_ugx": salary,
        "pay_basis": pay_basis,
        "daily_rate_ugx": daily_rate,
        "scheduled_weekdays": weekdays,
        "payment_method": payment_method,
        "bank_name": _text(data, "bank_name", current.bank_name if current else "", 120),
        "bank_account_name": _text(data, "bank_account_name", current.bank_account_name if current else "", 160),
        "bank_account_number": _text(data, "bank_account_number", current.bank_account_number if current else "", 80),
        "mobile_money_provider": _text(data, "mobile_money_provider", current.mobile_money_provider if current else "", 80),
        "mobile_money_number": _text(data, "mobile_money_number", current.mobile_money_number if current else "", 40),
        "is_active": is_active,
    }
    if not isinstance(values["is_active"], bool):
        raise ValidationError({"is_active": "Choose an active or inactive status."})
    if values["contract_start_date"] and values["contract_end_date"]:
        if values["contract_end_date"] < values["contract_start_date"]:
            raise ValidationError({"contract_end_date": "Contract end date cannot be before its start date."})
    if not allow_user_link and "user_id" in data:
        requested_user_id = str(data.get("user_id") or "")
        existing_user_id = str(current.user_id or "") if current else ""
        if requested_user_id != existing_user_id:
            raise PermissionDenied("Only administrators can link login accounts to employee records.")
    linked_user_id = data.get("user_id", current.user_id if current else None)
    if linked_user_id in (None, ""):
        linked_user = None
    elif current and str(current.user_id) == str(linked_user_id):
        linked_user = current.user
    else:
        if not allow_user_link:
            raise PermissionDenied("Only administrators can link login accounts to employee records.")
        try:
            linked_user_id = int(linked_user_id)
        except (TypeError, ValueError):
            raise ValidationError({"user_id": "Choose a valid login account."})
        linked_user = get_user_model()._default_manager.filter(
            pk=linked_user_id,
            is_staff=True,
            is_active=True,
        ).first()
        if not linked_user:
            raise ValidationError({"user_id": "Choose an active staff login account."})
    values["user"] = linked_user
    return values


def _uploaded_employee_profile_photo(request):
    image = request.FILES.get("image_file")
    if not image:
        return None
    image = ImageFileField().run_validation(image)
    upload = _upload_cloudinary_image(
        image,
        _new_image_public_id("employee_profiles"),
    )
    return upload["secure_url"]


def _save_employee_audit(actor, action, employee, changed_fields):
    StaffManagementAuditLog.objects.create(
        actor=actor,
        action=action,
        object_type="employee",
        object_id=str(employee.pk),
        details={
            "employee_number": employee.employee_number,
            "changed_fields": sorted(changed_fields),
        },
    )


def _unique_department_code(name):
    base = slugify(name).replace("-", "_").upper()[:32].rstrip("_") or "DEPARTMENT"
    code = base
    suffix_number = 2
    while FinanceDepartment.objects.filter(code__iexact=code).exists():
        suffix = f"_{suffix_number}"
        code = f"{base[:32 - len(suffix)].rstrip('_')}{suffix}"
        suffix_number += 1
    return code


def _audit_payload(rows):
    return [
        {
            "id": row.pk,
            "action": row.action,
            "actor": row.actor.get_full_name() or row.actor.username,
            "created_at": row.created_at.isoformat(),
            "details": row.details,
        }
        for row in rows
    ]


def _department_payload(department):
    employee_count = getattr(department, "employee_count", None)
    if employee_count is None:
        employee_count = department.employees.count()
    active_employee_count = getattr(department, "active_employee_count", None)
    if active_employee_count is None:
        active_employee_count = department.employees.filter(is_active=True).count()
    position_count = getattr(department, "position_count", None)
    if position_count is None:
        position_count = department.positions.count()
    active_position_count = getattr(department, "active_position_count", None)
    if active_position_count is None:
        active_position_count = department.positions.filter(is_active=True).count()
    return {
        "id": department.pk,
        "name": department.name,
        "code": department.code,
        "description": department.description,
        "manager_id": department.manager_id,
        "manager": department.manager.name if department.manager_id else "",
        "is_active": department.is_active,
        "employee_count": employee_count,
        "active_employee_count": active_employee_count,
        "position_count": position_count,
        "active_position_count": active_position_count,
        "created_at": department.created_at.isoformat(),
        "updated_at": department.updated_at.isoformat(),
    }


def _position_payload(position):
    employee_count = getattr(position, "employee_count", None)
    if employee_count is None:
        employee_count = position.employees.count()
    active_employee_count = getattr(position, "active_employee_count", None)
    if active_employee_count is None:
        active_employee_count = position.employees.filter(is_active=True).count()
    active_reporting_position_count = getattr(position, "active_reporting_position_count", None)
    if active_reporting_position_count is None:
        active_reporting_position_count = position.direct_reports.filter(is_active=True).count()
    return {
        "id": position.pk,
        "name": position.name,
        "code": position.code,
        "department_id": position.department_id,
        "department": position.department.name,
        "job_description": position.job_description,
        "responsibilities": position.responsibilities,
        "reports_to_id": position.reports_to_id,
        "reports_to": position.reports_to.name if position.reports_to_id else "",
        "is_active": position.is_active,
        "employee_count": employee_count,
        "active_employee_count": active_employee_count,
        "active_reporting_position_count": active_reporting_position_count,
        "created_at": position.created_at.isoformat(),
        "updated_at": position.updated_at.isoformat(),
    }


def _employee_assignment_payload(history):
    return {
        "id": history.pk,
        "previous_department": history.previous_department_name,
        "new_department": history.new_department_name,
        "previous_position": history.previous_position_name,
        "new_position": history.new_position_name,
        "reason": history.reason,
        "actor": history.actor.get_full_name() or history.actor.username,
        "changed_at": history.changed_at.isoformat(),
    }


def _creates_reporting_cycle(position, supervisor):
    seen = set()
    current = supervisor
    while current is not None:
        if current.pk in seen or (position is not None and current.pk == position.pk):
            return True
        seen.add(current.pk)
        current = current.reports_to
    return False


def _record_assignment(actor, employee, previous_department, previous_position, reason=""):
    StaffEmployeeAssignmentHistory.objects.create(
        actor=actor,
        employee=employee,
        previous_department=previous_department,
        new_department=employee.department,
        previous_position=previous_position,
        new_position=employee.position,
        previous_department_name=previous_department.name if previous_department else "",
        new_department_name=employee.department.name if employee.department_id else "",
        previous_position_name=previous_position.name if previous_position else "",
        new_position_name=employee.position.name if employee.position_id else "",
        reason=reason,
    )


def _department_detail_payload(department):
    payload = _department_payload(department)
    payload.update(
        {
            "employees": [
                {
                    "id": employee.pk,
                    "name": employee.name,
                    "employee_number": employee.employee_number,
                    "position": employee.position.name if employee.position_id else "",
                    "is_active": employee.is_active,
                }
                for employee in department.employees.select_related("position").order_by("name")
            ],
            "positions": [
                _position_payload(position)
                for position in department.positions.select_related(
                    "department",
                    "reports_to",
                ).annotate(
                    employee_count=Count("employees", distinct=True),
                    active_employee_count=Count(
                        "employees",
                        filter=Q(employees__is_active=True),
                        distinct=True,
                    ),
                    active_reporting_position_count=Count(
                        "direct_reports",
                        filter=Q(direct_reports__is_active=True),
                        distinct=True,
                    ),
                )
            ],
            "history": _audit_payload(
                StaffManagementAuditLog.objects.filter(
                    object_type="department",
                    object_id=str(department.pk),
                ).select_related("actor")[:25]
            ),
        }
    )
    return payload


def _position_detail_payload(position):
    payload = _position_payload(position)
    payload.update(
        {
            "employees": [
                {
                    "id": employee.pk,
                    "name": employee.name,
                    "employee_number": employee.employee_number,
                    "is_active": employee.is_active,
                }
                for employee in position.employees.order_by("name")
            ],
            "history": _audit_payload(
                StaffManagementAuditLog.objects.filter(
                    object_type="position",
                    object_id=str(position.pk),
                ).select_related("actor")[:25]
            ),
        }
    )
    return payload


class StaffManagementOverview(StaffManagementAPIView):
    def get(self, request):
        employees = FinanceEmployee.objects.all()
        department_id = _related_id(request.query_params, "department_id")
        if department_id:
            employees = employees.filter(department_id=department_id)
        departments = FinanceDepartment.objects.all()
        positions = FinanceJobPosition.objects.all()
        by_department = list(
            employees.filter(is_active=True)
            .values("department__id", "department__name")
            .annotate(count=Count("id"))
            .order_by("department__name")
        )
        return Response(
            {
                "total_employees": employees.count(),
                "active_employees": employees.filter(is_active=True).count(),
                "inactive_employees": employees.filter(is_active=False).count(),
                "total_departments": departments.count(),
                "active_departments": departments.filter(is_active=True).count(),
                "total_positions": positions.count(),
                "active_positions": positions.filter(is_active=True).count(),
                "employees_assigned": FinanceEmployee.objects.filter(
                    is_active=True,
                    department__isnull=False,
                ).count(),
                "departments_without_managers": departments.filter(manager__isnull=True).count(),
                "departments_without_employees": departments.filter(employees__isnull=True).count(),
                "by_department": [
                    {
                        "department_id": row["department__id"],
                        "department": row["department__name"] or "Unassigned",
                        "count": row["count"],
                    }
                    for row in by_department
                ],
            }
        )


class StaffEmployees(StaffManagementAPIView):
    def get(self, request):
        employees = FinanceEmployee.objects.select_related(
            "department",
            "position",
            "reporting_manager",
            "user",
        )
        query = request.query_params.get("q", "").strip()
        if query:
            employees = employees.filter(
                Q(name__icontains=query)
                | Q(employee_number__icontains=query)
                | Q(phone__icontains=query)
                | Q(email__icontains=query)
            )
        department_id = _related_id(request.query_params, "department_id")
        if department_id:
            employees = employees.filter(department_id=department_id)
        active_filter = request.query_params.get("active")
        if active_filter in ("true", "false"):
            employees = employees.filter(is_active=active_filter == "true")
        return Response([_employee_payload(row) for row in employees])

    @transaction.atomic
    def post(self, request):
        values = _employee_values(request.data, allow_user_link=request.user.is_superuser)
        if FinanceEmployee.objects.filter(employee_number=values["employee_number"]).exists():
            raise ValidationError({"employee_number": "This employee number is already in use."})
        profile_photo_url = _uploaded_employee_profile_photo(request)
        if profile_photo_url:
            values["profile_photo_url"] = profile_photo_url
        try:
            employee = FinanceEmployee.objects.create(**values)
        except IntegrityError:
            raise ValidationError({"detail": "Could not save this employee because of a conflicting record."})
        if employee.department_id or employee.position_id:
            _record_assignment(request.user, employee, None, None, "Initial assignment")
        _save_employee_audit(request.user, "created", employee, values.keys())
        return Response(_employee_payload(employee), status=201)


class StaffEmployeeDetail(StaffManagementAPIView):
    def get(self, request, pk):
        employee = get_object_or_404(
            FinanceEmployee.objects.select_related("department", "position", "reporting_manager", "user")
            .prefetch_related(
                "assignment_history__actor",
                "assignment_history__previous_department",
                "assignment_history__new_department",
                "assignment_history__previous_position",
                "assignment_history__new_position",
            ),
            pk=pk,
        )
        payload = _employee_payload(employee, include_sensitive=True)
        payload["assignment_history"] = [
            _employee_assignment_payload(row)
            for row in employee.assignment_history.all()
        ]
        return Response(payload)

    def delete(self, request, pk):
        if not request.user.is_superuser:
            raise PermissionDenied("Only superusers can delete employee records.")
        try:
            with transaction.atomic():
                employee = get_object_or_404(
                    FinanceEmployee.objects.select_for_update(),
                    pk=pk,
                )
                _save_employee_audit(request.user, "deleted", employee, ("record",))
                delete_purchasing_record_graph(
                    employee,
                    preserve_shared_payroll_for_employee_id=employee.pk,
                )
        except IntegrityError:
            return Response(
                {
                    "detail": (
                        "The employee and linked records could not be safely deleted. "
                        "No records were removed."
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @transaction.atomic
    def patch(self, request, pk):
        employee = get_object_or_404(
            FinanceEmployee.objects.select_for_update().select_related(
                "department",
                "position",
                "user",
            ),
            pk=pk,
        )
        previous_department = employee.department
        previous_position = employee.position
        values = _employee_values(
            request.data,
            employee,
            allow_user_link=request.user.is_superuser,
        )
        if FinanceEmployee.objects.filter(
            employee_number=values["employee_number"],
        ).exclude(pk=employee.pk).exists():
            raise ValidationError({"employee_number": "This employee number is already in use."})
        profile_photo_url = _uploaded_employee_profile_photo(request)
        if profile_photo_url:
            values["profile_photo_url"] = profile_photo_url
        changed_fields = [
            field
            for field, value in values.items()
            if getattr(employee, f"{field}_id" if field in ("department", "position", "reporting_manager") else field)
            != (value.pk if field in ("department", "position", "reporting_manager") and value else value)
        ]
        for field, value in values.items():
            setattr(employee, field, value)
        try:
            employee.save()
        except IntegrityError:
            raise ValidationError({"detail": "Could not update this employee because of a conflicting record."})
        if (
            previous_department != employee.department
            or previous_position != employee.position
        ):
            _record_assignment(
                request.user,
                employee,
                previous_department,
                previous_position,
                _text(request.data, "assignment_reason", maximum=255),
            )
        if changed_fields:
            _save_employee_audit(request.user, "updated", employee, changed_fields)
        return Response(_employee_payload(employee))


class StaffAccountLinkOptions(StaffManagementAPIView):
    def get(self, request):
        if not request.user.is_superuser:
            return Response({"can_link_accounts": False, "accounts": []})
        users = get_user_model()._default_manager.filter(
            is_staff=True,
            is_active=True,
        ).order_by("username")
        linked_employees = {
            row["user_id"]: {"employee_id": row["id"], "employee_name": row["name"]}
            for row in FinanceEmployee.objects.filter(user__isnull=False).values(
                "user_id", "id", "name"
            )
        }
        return Response(
            {
                "can_link_accounts": True,
                "accounts": [
                    {
                        "id": user.pk,
                        "username": user.username,
                        "name": user.get_full_name() or user.username,
                        "email": user.email,
                        "linked_employee": linked_employees.get(user.pk),
                    }
                    for user in users
                ],
            }
        )


class StaffDepartments(StaffManagementAPIView):
    def get(self, request):
        departments = FinanceDepartment.objects.select_related("manager").annotate(
            employee_count=Count("employees", distinct=True),
            active_employee_count=Count(
                "employees",
                filter=Q(employees__is_active=True),
                distinct=True,
            ),
            position_count=Count("positions", distinct=True),
            active_position_count=Count(
                "positions",
                filter=Q(positions__is_active=True),
                distinct=True,
            ),
        )
        query = request.query_params.get("q", "").strip()
        if query:
            departments = departments.filter(
                Q(name__icontains=query)
                | Q(code__icontains=query)
                | Q(description__icontains=query)
            )
        status_filter = request.query_params.get("status")
        if status_filter and status_filter not in ("active", "inactive", "all"):
            raise ValidationError({"status": "Choose active, inactive, or all."})
        if status_filter == "active":
            departments = departments.filter(is_active=True)
        elif status_filter == "inactive":
            departments = departments.filter(is_active=False)
        manager_id = request.query_params.get("manager_id")
        if manager_id == "none":
            departments = departments.filter(manager__isnull=True)
        elif manager_id:
            departments = departments.filter(manager_id=_related_id(request.query_params, "manager_id"))
        sort = request.query_params.get("sort", "name")
        department_ordering = {
            "name": "name",
            "-name": "-name",
            "employee_count": "employee_count",
            "-employee_count": "-employee_count",
        }
        if sort not in department_ordering:
            raise ValidationError({"sort": "Choose a supported department sort order."})
        departments = departments.order_by(department_ordering.get(sort, "name"), "pk")
        return Response([_department_payload(row) for row in departments])

    @transaction.atomic
    def post(self, request):
        name = _text(request.data, "name", maximum=120)
        code = _text(request.data, "code", maximum=32).upper() or _unique_department_code(name)
        if not name:
            raise ValidationError({"name": "Department name is required."})
        if "is_active" in request.data and not isinstance(request.data["is_active"], bool):
            raise ValidationError({"is_active": "Choose an active or inactive status."})
        manager_id = _related_id(request.data, "manager_id")
        manager = None
        if manager_id is not None:
            manager = FinanceEmployee.objects.filter(pk=manager_id, is_active=True).first()
            if not manager:
                raise ValidationError({"manager_id": "Choose an active employee."})
        if FinanceDepartment.objects.filter(Q(name__iexact=name) | Q(code__iexact=code)).exists():
            raise ValidationError({"detail": "A department with this name or code already exists."})
        try:
            department = FinanceDepartment.objects.create(
                name=name,
                code=code,
                description=_text(request.data, "description"),
                manager=manager,
                is_active=request.data.get("is_active", True),
            )
        except IntegrityError:
            raise ValidationError({"detail": "A department with this name or code already exists."})
        StaffManagementAuditLog.objects.create(
            actor=request.user,
            action="created",
            object_type="department",
            object_id=str(department.pk),
            details={"name": department.name, "code": department.code},
        )
        return Response(_department_payload(department), status=201)

    @transaction.atomic
    def put(self, request):
        suggested_names = (
            "Administration",
            "Reception",
            "Accommodation",
            "Restaurant",
            "Kitchen",
            "Farm & Livestock",
            "Housekeeping",
            "Maintenance",
            "Security",
            "Transport",
            "Finance & Accounting",
            "Marketing",
        )
        created = []
        for name in suggested_names:
            if FinanceDepartment.objects.filter(name__iexact=name).exists():
                continue
            department = FinanceDepartment.objects.create(
                name=name,
                code=_unique_department_code(name),
            )
            StaffManagementAuditLog.objects.create(
                actor=request.user,
                action="created",
                object_type="department",
                object_id=str(department.pk),
                details={"name": name, "code": department.code, "source": "suggested_departments"},
            )
            created.append(
                {"id": department.pk, "name": department.name, "code": department.code}
            )
        return Response({"created": created, "created_count": len(created)})


class StaffDepartmentDetail(StaffManagementAPIView):
    def get(self, request, pk):
        department = get_object_or_404(
            FinanceDepartment.objects.select_related("manager").annotate(
                employee_count=Count("employees", distinct=True),
                active_employee_count=Count(
                    "employees",
                    filter=Q(employees__is_active=True),
                    distinct=True,
                ),
                position_count=Count("positions", distinct=True),
                active_position_count=Count(
                    "positions",
                    filter=Q(positions__is_active=True),
                    distinct=True,
                ),
            ),
            pk=pk,
        )
        return Response(_department_detail_payload(department))

    @transaction.atomic
    def patch(self, request, pk):
        department = get_object_or_404(FinanceDepartment.objects.select_for_update(), pk=pk)
        name = _text(request.data, "name", department.name, 120)
        code = _text(request.data, "code", department.code, 32).upper()
        if not name:
            raise ValidationError({"name": "Department name is required."})
        code = code or _unique_department_code(name)
        manager_id = _related_id(request.data, "manager_id", department.manager_id)
        manager = None
        if manager_id is not None:
            if department.manager_id == manager_id:
                manager = department.manager
            else:
                manager = FinanceEmployee.objects.filter(pk=manager_id, is_active=True).first()
            if not manager:
                raise ValidationError({"manager_id": "Choose an active employee."})
        if FinanceDepartment.objects.filter(
            Q(name__iexact=name) | Q(code__iexact=code)
        ).exclude(pk=department.pk).exists():
            raise ValidationError({"detail": "A department with this name or code already exists."})
        is_active = request.data.get("is_active", department.is_active)
        if not isinstance(is_active, bool):
            raise ValidationError({"is_active": "Choose an active or inactive status."})
        if department.is_active and not is_active:
            active_employee_count = department.employees.filter(is_active=True).count()
            if active_employee_count:
                raise ValidationError(
                    {
                        "is_active": (
                            f"Reassign {active_employee_count} active employee(s) before "
                            "deactivating this department."
                        ),
                        "active_employee_count": active_employee_count,
                        "position_count": department.positions.filter(is_active=True).count(),
                    }
                )
        changed = []
        description = _text(request.data, "description", department.description)
        for field, value in (
            ("name", name),
            ("code", code),
            ("description", description),
            ("manager", manager),
            ("is_active", is_active),
        ):
            current = getattr(department, f"{field}_id") if field == "manager" else getattr(department, field)
            next_value = manager.pk if field == "manager" and manager else value
            if current != next_value:
                changed.append(field)
            setattr(department, field, value)
        try:
            department.save()
        except IntegrityError:
            raise ValidationError({"detail": "Could not update this department because of a conflicting record."})
        if changed:
            action = (
                "deactivated"
                if "is_active" in changed and not department.is_active
                else "activated"
                if "is_active" in changed
                else "updated"
            )
            StaffManagementAuditLog.objects.create(
                actor=request.user,
                action=action,
                object_type="department",
                object_id=str(department.pk),
                details={
                    "changed_fields": changed,
                    "employee_count": department.employees.count(),
                    "position_count": department.positions.count(),
                },
            )
        return Response(_department_payload(department))


class StaffPositions(StaffManagementAPIView):
    def get(self, request):
        positions = FinanceJobPosition.objects.select_related("department", "reports_to").annotate(
            employee_count=Count("employees", distinct=True),
            active_employee_count=Count(
                "employees",
                filter=Q(employees__is_active=True),
                distinct=True,
            ),
            active_reporting_position_count=Count(
                "direct_reports",
                filter=Q(direct_reports__is_active=True),
                distinct=True,
            ),
        )
        department_id = _related_id(request.query_params, "department_id")
        if department_id:
            positions = positions.filter(department_id=department_id)
        query = request.query_params.get("q", "").strip()
        if query:
            positions = positions.filter(
                Q(name__icontains=query)
                | Q(code__icontains=query)
                | Q(job_description__icontains=query)
                | Q(responsibilities__icontains=query)
            )
        status_filter = request.query_params.get("status")
        if status_filter and status_filter not in ("active", "inactive", "all"):
            raise ValidationError({"status": "Choose active, inactive, or all."})
        if status_filter == "active":
            positions = positions.filter(is_active=True)
        elif status_filter == "inactive":
            positions = positions.filter(is_active=False)
        sort = request.query_params.get("sort", "name")
        position_ordering = {
            "name": "name",
            "-name": "-name",
            "employee_count": "employee_count",
            "-employee_count": "-employee_count",
        }
        if sort not in position_ordering:
            raise ValidationError({"sort": "Choose a supported position sort order."})
        positions = positions.order_by(position_ordering.get(sort, "name"), "pk")
        return Response([_position_payload(row) for row in positions])

    @transaction.atomic
    def post(self, request):
        name = _text(request.data, "name", maximum=120)
        if not name:
            raise ValidationError({"name": "Position name is required."})
        department = _active_department(request.data)
        if not department:
            raise ValidationError({"department_id": "Choose a department."})
        code = _text(request.data, "code", maximum=32).upper()
        responsibilities = _text(request.data, "responsibilities")
        job_description = _text(request.data, "job_description")
        reports_to_id = _related_id(request.data, "reports_to_id")
        reports_to = None
        if reports_to_id is not None:
            reports_to = FinanceJobPosition.objects.filter(
                pk=reports_to_id,
                department=department,
                is_active=True,
            ).first()
            if not reports_to:
                raise ValidationError({"reports_to_id": "Choose an active reporting position in this department."})
            if _creates_reporting_cycle(None, reports_to):
                raise ValidationError({"reports_to_id": "This reporting position would create a reporting cycle."})
        is_active = request.data.get("is_active", True)
        if not isinstance(is_active, bool):
            raise ValidationError({"is_active": "Choose an active or inactive status."})
        if FinanceJobPosition.objects.filter(
            department=department,
            name__iexact=name,
        ).exists():
            raise ValidationError({"name": "This position already exists in the department."})
        if code and FinanceJobPosition.objects.filter(code__iexact=code).exists():
            raise ValidationError({"code": "This position code is already in use."})
        try:
            position = FinanceJobPosition.objects.create(
                name=name,
                code=code,
                department=department,
                job_description=job_description,
                responsibilities=responsibilities,
                reports_to=reports_to,
                is_active=is_active,
            )
        except IntegrityError:
            raise ValidationError({"name": "This position already exists in the department."})
        StaffManagementAuditLog.objects.create(
            actor=request.user,
            action="created",
            object_type="position",
            object_id=str(position.pk),
            details={"name": position.name, "department": department.name},
        )
        return Response(_position_payload(position), status=201)


class StaffPositionDetail(StaffManagementAPIView):
    def get(self, request, pk):
        position = get_object_or_404(
            FinanceJobPosition.objects.select_related("department", "reports_to").annotate(
                employee_count=Count("employees", distinct=True),
                active_employee_count=Count(
                    "employees",
                    filter=Q(employees__is_active=True),
                    distinct=True,
                ),
                active_reporting_position_count=Count(
                    "direct_reports",
                    filter=Q(direct_reports__is_active=True),
                    distinct=True,
                ),
            ),
            pk=pk,
        )
        return Response(_position_detail_payload(position))

    @transaction.atomic
    def patch(self, request, pk):
        position = get_object_or_404(
            FinanceJobPosition.objects.select_related("department").select_for_update(),
            pk=pk,
        )
        name = _text(request.data, "name", position.name, 120)
        if not name:
            raise ValidationError({"name": "Position name is required."})
        department = _active_department(
            request.data,
            current=position.department,
        )
        if department.pk != position.department_id and position.employees.exists():
            raise ValidationError(
                {"department_id": "Create a new position before moving one with assigned employees."}
            )
        responsibilities = _text(
            request.data,
            "responsibilities",
            position.responsibilities,
        )
        job_description = _text(
            request.data,
            "job_description",
            position.job_description,
        )
        code = _text(request.data, "code", position.code, 32).upper()
        if not code:
            code = position.code
        reports_to_id = _related_id(
            request.data,
            "reports_to_id",
            position.reports_to_id,
        )
        reports_to = None
        if reports_to_id is not None:
            if reports_to_id == position.pk:
                raise ValidationError({"reports_to_id": "A position cannot report to itself."})
            reports_to = FinanceJobPosition.objects.filter(
                pk=reports_to_id,
                department=department,
                is_active=True,
            ).first()
            if not reports_to:
                raise ValidationError({"reports_to_id": "Choose an active reporting position in this department."})
            if _creates_reporting_cycle(position, reports_to):
                raise ValidationError({"reports_to_id": "This reporting position would create a reporting cycle."})
        if FinanceJobPosition.objects.filter(
            department=department,
            name__iexact=name,
        ).exclude(pk=position.pk).exists():
            raise ValidationError({"name": "This position already exists in the department."})
        if FinanceJobPosition.objects.filter(code__iexact=code).exclude(pk=position.pk).exists():
            raise ValidationError({"code": "This position code is already in use."})
        is_active = request.data.get("is_active", position.is_active)
        if not isinstance(is_active, bool):
            raise ValidationError({"is_active": "Choose an active or inactive status."})
        if position.is_active and not is_active:
            active_employee_count = position.employees.filter(is_active=True).count()
            if active_employee_count:
                raise ValidationError(
                    {
                        "is_active": (
                            f"Reassign {active_employee_count} active employee(s) before "
                            "deactivating this position."
                        ),
                        "active_employee_count": active_employee_count,
                    }
                )
            direct_report_count = position.direct_reports.filter(is_active=True).count()
            if direct_report_count:
                raise ValidationError(
                    {
                        "is_active": (
                            f"Update {direct_report_count} active reporting position(s) "
                            "before deactivating this position."
                        ),
                        "active_reporting_position_count": direct_report_count,
                    }
                )
        changed = []
        for field, value in (
            ("name", name),
            ("code", code),
            ("department", department),
            ("job_description", job_description),
            ("responsibilities", responsibilities),
            ("reports_to", reports_to),
            ("is_active", is_active),
        ):
            is_relation = field in ("department", "reports_to")
            current = getattr(position, f"{field}_id") if is_relation else getattr(position, field)
            next_value = value.pk if is_relation and value else value
            if current != next_value:
                changed.append(field)
            setattr(position, field, value)
        try:
            position.save()
        except IntegrityError:
            raise ValidationError({"detail": "Could not update this position because of a conflicting record."})
        if changed:
            action = (
                "deactivated"
                if "is_active" in changed and not position.is_active
                else "activated"
                if "is_active" in changed
                else "updated"
            )
            StaffManagementAuditLog.objects.create(
                actor=request.user,
                action=action,
                object_type="position",
                object_id=str(position.pk),
                details={
                    "changed_fields": changed,
                    "employee_count": position.employees.count(),
                },
            )
        return Response(_position_payload(position))
