from decimal import Decimal, InvalidOperation

from django.core.validators import validate_email
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from core.models import StaffProfile
from .models import (
    FinanceDepartment,
    FinanceEmployee,
    FinanceJobPosition,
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
        return user.groups.filter(name__in=STAFF_MANAGEMENT_ROLES).exists()


class StaffManagementAPIView(APIView):
    authentication_classes = (TokenAuthentication,)
    permission_classes = (StaffManagementPermission,)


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
        "phone": employee.phone,
        "email": employee.email,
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


def _employee_values(data, current=None):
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
            "position_id" not in data
            and current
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
            "reporting_manager_id" not in data
            and current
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
        "payment_method": payment_method,
        "bank_name": _text(data, "bank_name", current.bank_name if current else "", 120),
        "bank_account_name": _text(data, "bank_account_name", current.bank_account_name if current else "", 160),
        "bank_account_number": _text(data, "bank_account_number", current.bank_account_number if current else "", 80),
        "mobile_money_provider": _text(data, "mobile_money_provider", current.mobile_money_provider if current else "", 80),
        "mobile_money_number": _text(data, "mobile_money_number", current.mobile_money_number if current else "", 40),
        "is_active": data.get("is_active", current.is_active if current else True),
    }
    if not isinstance(values["is_active"], bool):
        raise ValidationError({"is_active": "Choose an active or inactive status."})
    if values["contract_start_date"] and values["contract_end_date"]:
        if values["contract_end_date"] < values["contract_start_date"]:
            raise ValidationError({"contract_end_date": "Contract end date cannot be before its start date."})
    return values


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


def _department_payload(department):
    return {
        "id": department.pk,
        "name": department.name,
        "code": department.code,
        "manager_id": department.manager_id,
        "manager": department.manager.name if department.manager_id else "",
        "is_active": department.is_active,
        "employee_count": department.employees.filter(is_active=True).count(),
        "position_count": department.positions.filter(is_active=True).count(),
    }


def _position_payload(position):
    return {
        "id": position.pk,
        "name": position.name,
        "department_id": position.department_id,
        "department": position.department.name,
        "responsibilities": position.responsibilities,
        "is_active": position.is_active,
        "employee_count": position.employees.filter(is_active=True).count(),
    }


class StaffManagementOverview(StaffManagementAPIView):
    def get(self, request):
        employees = FinanceEmployee.objects.all()
        department_id = _related_id(request.query_params, "department_id")
        if department_id:
            employees = employees.filter(department_id=department_id)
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
        values = _employee_values(request.data)
        if FinanceEmployee.objects.filter(employee_number=values["employee_number"]).exists():
            raise ValidationError({"employee_number": "This employee number is already in use."})
        try:
            employee = FinanceEmployee.objects.create(**values)
        except IntegrityError:
            raise ValidationError({"detail": "Could not save this employee because of a conflicting record."})
        _save_employee_audit(request.user, "created", employee, values.keys())
        return Response(_employee_payload(employee), status=201)


class StaffEmployeeDetail(StaffManagementAPIView):
    def get(self, request, pk):
        employee = get_object_or_404(
            FinanceEmployee.objects.select_related("department", "position", "reporting_manager"),
            pk=pk,
        )
        return Response(_employee_payload(employee, include_sensitive=True))

    @transaction.atomic
    def patch(self, request, pk):
        employee = get_object_or_404(FinanceEmployee.objects.select_for_update(), pk=pk)
        values = _employee_values(request.data, employee)
        if FinanceEmployee.objects.filter(
            employee_number=values["employee_number"],
        ).exclude(pk=employee.pk).exists():
            raise ValidationError({"employee_number": "This employee number is already in use."})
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
        if changed_fields:
            _save_employee_audit(request.user, "updated", employee, changed_fields)
        return Response(_employee_payload(employee))


class StaffDepartments(StaffManagementAPIView):
    def get(self, request):
        departments = FinanceDepartment.objects.select_related("manager")
        return Response([_department_payload(row) for row in departments])

    @transaction.atomic
    def post(self, request):
        name = _text(request.data, "name", maximum=120)
        code = _text(request.data, "code", maximum=32).upper()
        if not name or not code:
            raise ValidationError({"detail": "Department name and code are required."})
        manager_id = _related_id(request.data, "manager_id")
        manager = None
        if manager_id is not None:
            manager = FinanceEmployee.objects.filter(pk=manager_id, is_active=True).first()
            if not manager:
                raise ValidationError({"manager_id": "Choose an active employee."})
        if FinanceDepartment.objects.filter(Q(name__iexact=name) | Q(code__iexact=code)).exists():
            raise ValidationError({"detail": "A department with this name or code already exists."})
        try:
            department = FinanceDepartment.objects.create(name=name, code=code, manager=manager)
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


class StaffDepartmentDetail(StaffManagementAPIView):
    @transaction.atomic
    def patch(self, request, pk):
        department = get_object_or_404(FinanceDepartment.objects.select_for_update(), pk=pk)
        name = _text(request.data, "name", department.name, 120)
        code = _text(request.data, "code", department.code, 32).upper()
        if not name or not code:
            raise ValidationError({"detail": "Department name and code are required."})
        manager_id = _related_id(request.data, "manager_id", department.manager_id)
        manager = None
        if manager_id is not None:
            if "manager_id" not in request.data and department.manager_id:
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
        changed = []
        for field, value in (("name", name), ("code", code), ("manager", manager), ("is_active", is_active)):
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
            StaffManagementAuditLog.objects.create(
                actor=request.user,
                action="updated",
                object_type="department",
                object_id=str(department.pk),
                details={"changed_fields": changed},
            )
        return Response(_department_payload(department))


class StaffPositions(StaffManagementAPIView):
    def get(self, request):
        positions = FinanceJobPosition.objects.select_related("department")
        department_id = _related_id(request.query_params, "department_id")
        if department_id:
            positions = positions.filter(department_id=department_id)
        return Response([_position_payload(row) for row in positions])

    @transaction.atomic
    def post(self, request):
        name = _text(request.data, "name", maximum=120)
        if not name:
            raise ValidationError({"name": "Position name is required."})
        department = _active_department(request.data)
        if not department:
            raise ValidationError({"department_id": "Choose a department."})
        responsibilities = _text(request.data, "responsibilities")
        if FinanceJobPosition.objects.filter(
            department=department,
            name__iexact=name,
        ).exists():
            raise ValidationError({"name": "This position already exists in the department."})
        try:
            position = FinanceJobPosition.objects.create(
                name=name,
                department=department,
                responsibilities=responsibilities,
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
        if FinanceJobPosition.objects.filter(
            department=department,
            name__iexact=name,
        ).exclude(pk=position.pk).exists():
            raise ValidationError({"name": "This position already exists in the department."})
        is_active = request.data.get("is_active", position.is_active)
        if not isinstance(is_active, bool):
            raise ValidationError({"is_active": "Choose an active or inactive status."})
        changed = []
        for field, value in (
            ("name", name),
            ("department", department),
            ("responsibilities", responsibilities),
            ("is_active", is_active),
        ):
            current = getattr(position, f"{field}_id") if field == "department" else getattr(position, field)
            next_value = department.pk if field == "department" else value
            if current != next_value:
                changed.append(field)
            setattr(position, field, value)
        try:
            position.save()
        except IntegrityError:
            raise ValidationError({"detail": "Could not update this position because of a conflicting record."})
        if changed:
            StaffManagementAuditLog.objects.create(
                actor=request.user,
                action="updated",
                object_type="position",
                object_id=str(position.pk),
                details={"changed_fields": changed},
            )
        return Response(_position_payload(position))
