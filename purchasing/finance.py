import calendar
import hashlib
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import date, timedelta
from io import BytesIO, StringIO
import csv

from django.db import IntegrityError, connection, models, transaction
from django.db.models import (
    DecimalField,
    ExpressionWrapper,
    F,
    OuterRef,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_time
from core.authentication import StaffTokenAuthentication
from rest_framework.exceptions import MethodNotAllowed, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from xml.sax.saxutils import escape

from core.models import (
    LodgeReservation,
    Order,
    Payment,
    ResortConfiguration,
    SalesDocument,
)
from core.page_access import user_has_page_access
from .models import (
    AccountingPeriod,
    BusinessLiability,
    CashFinanceAccount,
    CashFinanceTransaction,
    EmployeeAdvanceRepayment,
    EmployeeRequestDisbursement,
    EmployeeSelfServiceRequest,
    FixedAssetDepreciation,
    FixedBusinessAsset,
    FinanceDepartment,
    FinanceEmployee,
    FinanceExpenseCategory,
    FinanceAccount,
    FarmProductionRecord,
    GoodsReceipt,
    InventoryStockMovement,
    JournalEntry,
    JournalLine,
    LiabilityPayment,
    LivestockFinanceAsset,
    ManualFinanceTransaction,
    PayrollAttendance,
    PayrollAttendanceAudit,
    PayrollLine,
    PayrollPeriod,
    PurchaseReturn,
    StaffTask,
    PaymentAllocation,
    PurchasingItem,
    PurchasingSettings,
    SupplierInvoice,
    SupplierCreditNote,
    SupplierPayment,
)
from .permissions import (
    ACCOUNTANT,
    MANAGER,
    PURCHASING_ROLES,
    PurchasingRolePermission,
    PurchasingSuperuserPermission,
)
from .services import (
    create_journal_entry,
    record_cash_finance_transaction,
)


CENT = Decimal("0.01")
ZERO = Decimal("0.00")
STANDARD_HOURS_PER_DAY = Decimal("8.00")
PAYROLL_MANAGER_ROLES = (MANAGER, "Manager", "Admin", "Administrator")


def _payroll_period_dates(data):
    start = parse_date_or_today(data.get("start_date"), "start_date")
    end = parse_date_or_today(data.get("end_date"), "end_date")
    if start.year != end.year or start.month != end.month:
        raise ValidationError({"end_date": "Payroll must cover one full calendar month."})
    last_day = calendar.monthrange(start.year, start.month)[1]
    if start.day != 1 or end.day != last_day:
        raise ValidationError({"end_date": "Use the first and last day of the payroll month."})
    period_for_date(start)
    period_for_date(end)
    return start, end


def _payroll_employee_ids(data, lock=False):
    raw_ids = data.get("employee_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ValidationError({"employee_ids": "Select at least one employee."})
    ids = []
    for raw_id in raw_ids:
        employee_id = integer_value(raw_id, "employee_ids")
        if employee_id in ids:
            raise ValidationError({"employee_ids": "Each employee can only be selected once."})
        ids.append(employee_id)
    employees_query = FinanceEmployee.objects.filter(pk__in=ids, is_active=True)
    if lock:
        employees_query = employees_query.select_for_update()
    employees = list(employees_query.order_by("name"))
    if len(employees) != len(ids):
        raise ValidationError({"employee_ids": "Choose active employees only."})
    return employees


def _money(value):
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _payroll_preview_hash(start, end, calculations):
    preview = {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "lines": calculations,
    }
    return hashlib.sha256(
        json.dumps(preview, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _payroll_calculations(start, end, employees, lock=False):
    calculations = []
    for employee in employees:
        weekdays = employee.scheduled_weekdays
        if not weekdays:
            raise ValidationError({
                "employees": f"Set scheduled weekdays for {employee.name} before processing payroll."
            })
        if employee.pay_basis == FinanceEmployee.PayBasis.DAILY and employee.daily_rate_ugx <= ZERO:
            raise ValidationError({
                "employees": f"Set a daily rate for {employee.name} before processing payroll."
            })
        if employee.pay_basis == FinanceEmployee.PayBasis.MONTHLY and employee.basic_salary_ugx <= ZERO:
            raise ValidationError({
                "employees": f"Set a monthly salary for {employee.name} before processing payroll."
            })

        attendance_query = PayrollAttendance.objects.filter(
            employee=employee,
            work_date__range=(start, end),
        )
        if lock:
            attendance_query = attendance_query.select_for_update()
        attendance_rows = list(attendance_query.order_by("work_date"))
        attendance_by_date = {row.work_date: row for row in attendance_rows}
        scheduled_dates = []
        current_date = start
        while current_date <= end:
            if current_date.weekday() in weekdays:
                scheduled_dates.append(current_date)
            current_date += timedelta(days=1)
        missing_dates = [
            work_date for work_date in scheduled_dates
            if work_date not in attendance_by_date
        ]
        if missing_dates:
            raise ValidationError({
                "attendance": (
                    f"{employee.name} is missing attendance for "
                    f"{len(missing_dates)} scheduled day(s)."
                )
            })

        hourly_rate = (
            employee.basic_salary_ugx / Decimal("30") / STANDARD_HOURS_PER_DAY
            if employee.pay_basis == FinanceEmployee.PayBasis.MONTHLY
            else employee.daily_rate_ugx / STANDARD_HOURS_PER_DAY
        )
        daily_rate = (
            employee.basic_salary_ugx / Decimal("30")
            if employee.pay_basis == FinanceEmployee.PayBasis.MONTHLY
            else employee.daily_rate_ugx
        )
        basic = employee.basic_salary_ugx if employee.pay_basis == FinanceEmployee.PayBasis.MONTHLY else ZERO
        overtime_hours = ZERO
        short_hours = ZERO
        missed_days = 0
        days_worked = 0
        overtime_pay = ZERO
        missed_day_deduction = ZERO
        short_hours_deduction = ZERO
        leave_days = 0
        attendance_snapshot = []

        for attendance in attendance_rows:
            is_scheduled = attendance.work_date.weekday() in weekdays
            hours = (
                STANDARD_HOURS_PER_DAY
                if attendance.status == PayrollAttendance.Status.ON_LEAVE
                else attendance.worked_hours
            )
            if attendance.status == PayrollAttendance.Status.ABSENT:
                missed_days += 1
                if employee.pay_basis == FinanceEmployee.PayBasis.MONTHLY:
                    missed_day_deduction += daily_rate
            else:
                if attendance.status == PayrollAttendance.Status.ON_LEAVE:
                    leave_days += 1
                else:
                    days_worked += 1
                regular_hours = min(hours, STANDARD_HOURS_PER_DAY)
                if employee.pay_basis == FinanceEmployee.PayBasis.DAILY:
                    basic += daily_rate * regular_hours / STANDARD_HOURS_PER_DAY
                if is_scheduled and hours < STANDARD_HOURS_PER_DAY:
                    shortfall = STANDARD_HOURS_PER_DAY - hours
                    short_hours += shortfall
                    if employee.pay_basis == FinanceEmployee.PayBasis.MONTHLY:
                        short_hours_deduction += shortfall * hourly_rate
                if employee.pay_basis == FinanceEmployee.PayBasis.DAILY:
                    extra_hours = max(hours - STANDARD_HOURS_PER_DAY, ZERO)
                else:
                    extra_hours = (
                        max(hours - STANDARD_HOURS_PER_DAY, ZERO)
                        if is_scheduled
                        else hours
                    )
                overtime_hours += extra_hours
                overtime_pay += extra_hours * hourly_rate
            attendance_snapshot.append({
                "date": attendance.work_date.isoformat(),
                "status": attendance.status,
                "worked_hours": str(attendance.worked_hours),
                "check_in_time": (
                    attendance.check_in_time.isoformat()
                    if attendance.check_in_time else ""
                ),
                "check_out_time": (
                    attendance.check_out_time.isoformat()
                    if attendance.check_out_time else ""
                ),
                "note": attendance.note,
            })

        advance_repayments = []
        advances = EmployeeSelfServiceRequest.objects.filter(
            employee=employee,
            request_type=EmployeeSelfServiceRequest.RequestType.SALARY_ADVANCE,
            status__in=(
                EmployeeSelfServiceRequest.Status.APPROVED,
                EmployeeSelfServiceRequest.Status.PARTIALLY_APPROVED,
                EmployeeSelfServiceRequest.Status.PAID,
            ),
            repayment_per_period_ugx__gt=ZERO,
            repayment_start_period__lte=start,
            advance_account__isnull=False,
        )
        if lock:
            advances = advances.select_for_update()
        for advance in advances:
            disbursed = advance.disbursements.aggregate(
                total=Sum("amount_ugx")
            )["total"] or ZERO
            repaid = advance.repayments.aggregate(
                total=Sum("amount_ugx")
            )["total"] or ZERO
            balance = max(disbursed - repaid, ZERO)
            repayment = min(advance.repayment_per_period_ugx, balance)
            if repayment > ZERO:
                advance_repayments.append({
                    "request_id": advance.pk,
                    "reference": advance.reference,
                    "amount_ugx": str(_money(repayment)),
                    "account_id": advance.advance_account_id,
                })

        task_query = StaffTask.objects.filter(
            employee=employee,
            deduction_approved_at__isnull=False,
            payroll_line__isnull=True,
            due_date__lte=end,
        ).exclude(status=StaffTask.Status.CONFIRMED)
        if lock:
            task_query = task_query.select_for_update()
        task_deductions = [
            {
                "task_id": task.pk,
                "title": task.title,
                "hours": str(task.allotted_hours),
                "amount_ugx": str(_money(task.allotted_hours * hourly_rate)),
                "approved_by_id": task.deduction_approved_by_id,
            }
            for task in task_query.order_by("pk")
        ]
        task_deduction = sum(
            (Decimal(row["amount_ugx"]) for row in task_deductions),
            ZERO,
        )
        deductions = _money(
            missed_day_deduction + short_hours_deduction + task_deduction
        )
        basic = _money(basic)
        overtime_pay = _money(overtime_pay)
        advance_repayment = _money(sum(
            (Decimal(row["amount_ugx"]) for row in advance_repayments),
            ZERO,
        ))
        net = basic + overtime_pay - deductions - advance_repayment
        if net < ZERO:
            raise ValidationError({
                "employees": f"Attendance deductions exceed pay for {employee.name}."
            })
        calculations.append({
            "employee_id": employee.pk,
            "employee_name": employee.name,
            "employee_number": employee.employee_number,
            "pay_basis": employee.pay_basis,
            "basic_salary_ugx": str(basic),
            "daily_rate_ugx": str(_money(daily_rate)),
            "hourly_rate_ugx": str(_money(hourly_rate)),
            "scheduled_days": len(scheduled_dates),
            "days_worked": days_worked,
            "missed_days": missed_days,
            "leave_days": leave_days,
            "short_hours": str(short_hours),
            "overtime_hours": str(overtime_hours),
            "overtime_ugx": str(overtime_pay),
            "missed_day_deduction_ugx": str(_money(missed_day_deduction)),
            "short_hours_deduction_ugx": str(_money(short_hours_deduction)),
            "task_deduction_ugx": str(_money(task_deduction)),
            "task_deductions": task_deductions,
            "deductions_ugx": str(deductions),
            "advance_repayment_ugx": str(advance_repayment),
            "paye_ugx": str(ZERO),
            "nssf_ugx": str(ZERO),
            "net_salary_ugx": str(net),
            "attendance": attendance_snapshot,
            "advance_repayments": advance_repayments,
        })
    return calculations


def _attendance_payload(row):
    return {
        "id": row.pk,
        "employee_id": row.employee_id,
        "employee_name": row.employee.name,
        "employee_number": row.employee.employee_number,
        "date": row.work_date.isoformat(),
        "status": row.status,
        "worked_hours": str(row.worked_hours),
        "check_in_time": row.check_in_time.isoformat() if row.check_in_time else "",
        "check_out_time": row.check_out_time.isoformat() if row.check_out_time else "",
        "note": row.note,
        "updated_at": row.updated_at.isoformat(),
    }


def parse_date_or_today(value, field):
    if not value:
        return timezone.localdate()
    parsed = parse_date(str(value))
    if not parsed:
        raise ValidationError({field: "Use YYYY-MM-DD format."})
    return parsed


def decimal_value(value, field, minimum=ZERO, maximum=None):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError({field: "Enter a valid amount."})
    if not result.is_finite() or result < minimum:
        raise ValidationError({field: f"Enter a value of at least {minimum}."})
    if maximum is not None and result > maximum:
        raise ValidationError({field: f"Enter a value no greater than {maximum}."})
    return result.quantize(CENT)


def integer_value(value, field, minimum=1):
    if isinstance(value, bool):
        raise ValidationError({field: "Enter a whole number."})
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise ValidationError({field: "Enter a whole number."})
    if result < minimum:
        raise ValidationError({field: f"Enter a value of at least {minimum}."})
    return result


def lines_payload(entry):
    return [
        {
            "id": line.pk,
            "account_id": line.account_id,
            "account_code": line.account.code,
            "account_name": line.account.name,
            "account_type": line.account.account_type,
            "description": line.description,
            "debit_ugx": str(line.debit_ugx),
            "credit_ugx": str(line.credit_ugx),
        }
        for line in entry.lines.select_related("account").all()
    ]


def journal_payload(entry):
    debit = sum(
        (line.debit_ugx for line in entry.lines.all()),
        ZERO,
    )
    credit = sum(
        (line.credit_ugx for line in entry.lines.all()),
        ZERO,
    )
    return {
        "id": entry.pk,
        "reference": entry.reference,
        "source_type": entry.source_type,
        "source_id": entry.source_id,
        "entry_date": entry.entry_date.isoformat(),
        "memo": entry.memo,
        "created_by": entry.created_by.get_full_name() or entry.created_by.username,
        "created_at": entry.created_at.isoformat(),
        "debit_ugx": str(debit.quantize(CENT)),
        "credit_ugx": str(credit.quantize(CENT)),
        "balanced": debit == credit,
        "lines": lines_payload(entry),
    }


def period_for_date(date_value):
    period = AccountingPeriod.objects.filter(
        start_date__lte=date_value,
        end_date__gte=date_value,
    ).first()
    if period and period.status == AccountingPeriod.Status.CLOSED:
        raise ValidationError(
            {"entry_date": "This accounting period is closed."}
        )


class FinanceAPIView(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (PurchasingRolePermission,)
    required_roles = PURCHASING_ROLES


FINANCE_DELETE_MODELS = {
    "account": FinanceAccount,
    "cash-account": CashFinanceAccount,
    "transaction": ManualFinanceTransaction,
    "cash-transaction": CashFinanceTransaction,
    "asset": FixedBusinessAsset,
    "liability": BusinessLiability,
    "employee": FinanceEmployee,
    "payroll": PayrollPeriod,
    "livestock": LivestockFinanceAsset,
    "production": FarmProductionRecord,
    "journal": JournalEntry,
    "period": AccountingPeriod,
}

JOURNAL_SOURCE_MODELS = {
    JournalEntry.SourceType.GOODS_RECEIPT: (GoodsReceipt,),
    JournalEntry.SourceType.SUPPLIER_INVOICE: (SupplierInvoice,),
    JournalEntry.SourceType.SUPPLIER_PAYMENT: (SupplierPayment,),
    JournalEntry.SourceType.PAYMENT_REVERSAL: (SupplierPayment,),
    JournalEntry.SourceType.PURCHASE_RETURN: (PurchaseReturn,),
    JournalEntry.SourceType.INVENTORY_MOVEMENT: (InventoryStockMovement,),
    JournalEntry.SourceType.MANUAL_TRANSACTION: (ManualFinanceTransaction,),
    JournalEntry.SourceType.CASH_TRANSACTION: (CashFinanceTransaction,),
    JournalEntry.SourceType.FIXED_ASSET_PURCHASE: (FixedBusinessAsset,),
    JournalEntry.SourceType.FIXED_ASSET_DEPRECIATION: (FixedAssetDepreciation,),
    JournalEntry.SourceType.LIABILITY_PAYMENT: (LiabilityPayment,),
    JournalEntry.SourceType.PAYROLL: (PayrollPeriod,),
    JournalEntry.SourceType.LIVESTOCK_PURCHASE: (LivestockFinanceAsset,),
    JournalEntry.SourceType.FARM_PRODUCTION: (FarmProductionRecord,),
}

MODEL_JOURNAL_SOURCES = {}
for _source_type, _models in JOURNAL_SOURCE_MODELS.items():
    for _model in _models:
        MODEL_JOURNAL_SOURCES.setdefault(_model, []).append(_source_type)


def _fallback_finance_account(account_type, excluded_id):
    account = (
        FinanceAccount.objects.filter(account_type=account_type, is_active=True)
        .exclude(pk=excluded_id)
        .order_by("is_system", "code")
        .first()
    )
    if account:
        return account

    code_base = f"SYS-{account_type[:5].upper()}"
    name_base = f"System {account_type.title()} fallback"
    suffix = 1
    while True:
        suffix_text = "" if suffix == 1 else str(suffix)
        code = f"{code_base[:12 - len(suffix_text)]}{suffix_text}"
        name = f"{name_base} {suffix_text}".strip()
        if not FinanceAccount.objects.filter(code=code).exists() and not FinanceAccount.objects.filter(name=name).exists():
            return FinanceAccount.objects.create(
                code=code,
                name=name,
                account_type=account_type,
                is_active=True,
                is_system=True,
            )
        suffix += 1


def _preserve_finance_account_configuration(account):
    references = (
        (PurchasingSettings, "inventory_account"),
        (PurchasingSettings, "grni_account"),
        (PurchasingSettings, "payable_account"),
        (PurchasingSettings, "cash_account"),
        (PurchasingSettings, "bank_account"),
        (PurchasingSettings, "expense_account"),
        (PurchasingSettings, "tax_asset_account"),
        (PurchasingSettings, "cogs_account"),
        (PurchasingSettings, "sales_revenue_account"),
        (PurchasingSettings, "accounts_receivable_account"),
        (PurchasingSettings, "sales_tax_liability_account"),
        (PurchasingItem, "expense_account"),
        (FinanceExpenseCategory, "account"),
    )
    matching = [
        (model, field_name)
        for model, field_name in references
        if model.objects.filter(**{f"{field_name}_id": account.pk}).exists()
    ]
    if not matching:
        return

    replacement = _fallback_finance_account(account.account_type, account.pk)
    for model, field_name in matching:
        model.objects.filter(**{f"{field_name}_id": account.pk}).update(
            **{f"{field_name}_id": replacement.pk}
        )


def _finance_deletion_graph(record, preserve_shared_payroll_for_employee_id=None):
    pending = [record]
    collected = {}
    seen = set()

    while pending:
        instance = pending.pop()
        identity = (instance._meta.label_lower, instance.pk)
        if identity in seen:
            continue
        seen.add(identity)
        model = type(instance)
        collected.setdefault(model, set()).add(instance.pk)

        if isinstance(instance, FinanceAccount):
            _preserve_finance_account_configuration(instance)

        if isinstance(instance, JournalEntry):
            for source_model in JOURNAL_SOURCE_MODELS.get(instance.source_type, ()):
                source = source_model._base_manager.filter(pk=instance.source_id).first()
                if source:
                    pending.append(source)
        else:
            for source_type in MODEL_JOURNAL_SOURCES.get(model, ()):
                pending.extend(
                    JournalEntry.objects.filter(
                        source_type=source_type,
                        source_id=instance.pk,
                    )
                )

        journal_entry_id = getattr(instance, "journal_entry_id", None)
        if journal_entry_id:
            entry = JournalEntry.objects.filter(pk=journal_entry_id).first()
            if entry:
                pending.append(entry)

        if isinstance(instance, JournalLine):
            pending.append(instance.entry)
        if isinstance(instance, PayrollLine):
            has_other_payroll_lines = (
                preserve_shared_payroll_for_employee_id is not None
                and instance.payroll.lines.exclude(
                    employee_id=preserve_shared_payroll_for_employee_id
                ).exists()
            )
            if not has_other_payroll_lines:
                pending.append(instance.payroll)
        if isinstance(instance, EmployeeRequestDisbursement):
            pending.append(instance.request)
        if isinstance(instance, EmployeeAdvanceRepayment):
            pending.extend((instance.request, instance.payroll_line))
        if isinstance(instance, FarmProductionRecord) and instance.movement_id:
            movement = InventoryStockMovement.objects.filter(
                pk=instance.movement_id
            ).first()
            if movement:
                pending.append(movement)
        if isinstance(instance, SupplierPayment):
            pending.extend(
                CashFinanceTransaction.objects.filter(
                    idempotency_key__in=(
                        f"supplier-payment:{instance.pk}",
                        f"supplier-payment-reversal:{instance.pk}",
                    )
                )
            )

        for field in instance._meta.many_to_many:
            through_model = field.remote_field.through
            pending.extend(
                through_model._base_manager.filter(
                    **{f"{field.m2m_field_name()}_id": instance.pk}
                ).iterator()
            )

        for relation in instance._meta.related_objects:
            if relation.many_to_many:
                field = relation.field
                through_model = field.remote_field.through
                pending.extend(
                    through_model._base_manager.filter(
                        **{f"{field.m2m_reverse_field_name()}_id": instance.pk}
                    ).iterator()
                )
                continue
            if not (relation.one_to_many or relation.one_to_one):
                continue
            related_model = relation.related_model
            if related_model._meta.app_label != "purchasing":
                continue
            if related_model is PurchasingSettings:
                continue
            field = relation.field
            related = related_model._base_manager.filter(
                **{
                    field.name: field.target_field.value_from_object(instance),
                }
            )
            if field.remote_field.on_delete is models.SET_NULL:
                related.update(**{field.name: None})
                continue
            pending.extend(related.iterator())

    return collected


def _defer_finance_delete_constraints():
    if not connection.features.can_defer_constraint_checks:
        raise ValidationError(
            {"detail": "This database cannot safely cascade linked finance records."}
        )
    with connection.cursor() as cursor:
        if connection.vendor == "postgresql":
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")
        elif connection.vendor == "sqlite":
            cursor.execute("PRAGMA defer_foreign_keys = ON")
        else:
            raise ValidationError(
                {"detail": "This database cannot safely cascade linked finance records."}
            )


def delete_purchasing_record_graph(
    record, preserve_shared_payroll_for_employee_id=None
):
    with transaction.atomic():
        _defer_finance_delete_constraints()
        graph = _finance_deletion_graph(
            record,
            preserve_shared_payroll_for_employee_id=(
                preserve_shared_payroll_for_employee_id
            ),
        )
        return sum(
            model._base_manager.filter(pk__in=ids)._raw_delete(
                using=connection.alias
            )
            for model, ids in graph.items()
        )


class FinanceRecordDelete(FinanceAPIView):
    permission_classes = (PurchasingSuperuserPermission,)

    def delete(self, request, record_type, pk):
        if request.data.get("confirmation") != "DELETE":
            raise ValidationError(
                {"confirmation": "Type DELETE to confirm permanent record removal."}
            )
        model = FINANCE_DELETE_MODELS.get(record_type)
        if model is None:
            raise ValidationError({"record_type": "Unknown finance record type."})

        try:
            with transaction.atomic():
                record = model._base_manager.select_for_update().filter(pk=pk).first()
                if not record:
                    raise ValidationError({"detail": "Finance record not found."})
                deleted_count = delete_purchasing_record_graph(record)
        except IntegrityError as error:
            raise ValidationError(
                {
                    "detail": (
                        "The record could not be safely removed with its linked "
                        "records. No records were deleted."
                    )
                }
            ) from error

        return Response(
            {
                "deleted": deleted_count,
                "linked_records_deleted": max(0, deleted_count - 1),
            }
        )


class FinanceOverview(FinanceAPIView):
    def get(self, request):
        start_value = request.query_params.get("start")
        end_value = request.query_params.get("end")
        if not start_value and not end_value:
            today = timezone.localdate()
            configuration = ResortConfiguration.objects.filter(pk=1).first()
            start_month = (
                configuration.financial_year_start_month if configuration else 1
            )
            start_year = today.year if today.month >= start_month else today.year - 1
            start = date(start_year, start_month, 1)
            end = today
        else:
            start = parse_date_or_today(start_value, "start")
            end = parse_date_or_today(end_value, "end")
        if start > end:
            raise ValidationError({"start": "Start date must be before end date."})

        lines = JournalLine.objects.filter(entry__entry_date__range=(start, end))
        totals = {
            row["account__account_type"]: (
                row["debit"] - row["credit"]
                if row["account__account_type"] in ("asset", "expense")
                else row["credit"] - row["debit"]
            )
            for row in lines.values("account__account_type").annotate(
                debit=Sum("debit_ugx"),
                credit=Sum("credit_ugx"),
            )
        }
        revenue = Decimal(totals.get("income", ZERO) or ZERO)
        expenses = Decimal(totals.get("expense", ZERO) or ZERO)
        gross_profit = revenue - expenses

        receivable = (
            SalesDocument.objects.exclude(category=SalesDocument.Category.COTTAGE)
            .aggregate(
                total=Sum("total_ugx"),
                paid=Sum("amount_paid_ugx"),
            )
        )
        accounts_receivable = Decimal(
            receivable["total"] or 0
        ) - Decimal(receivable["paid"] or 0)

        allocated_payments = (
            PaymentAllocation.objects.filter(
                invoice_id=OuterRef("pk"),
                payment__reversed_at__isnull=True,
            )
            .order_by()
            .values("invoice_id")
            .annotate(total=Sum("amount_ugx"))
            .values("total")
        )
        credit_notes = (
            SupplierCreditNote.objects.filter(invoice_id=OuterRef("pk"))
            .order_by()
            .values("invoice_id")
            .annotate(total=Sum("amount_ugx"))
            .values("total")
        )
        money_field = DecimalField(max_digits=14, decimal_places=2)
        payable = (
            SupplierInvoice.objects.exclude(
                status__in=(
                    SupplierInvoice.Status.DRAFT,
                    SupplierInvoice.Status.CANCELLED,
                )
            )
            .annotate(
                paid_ugx=Coalesce(
                    Subquery(allocated_payments, output_field=money_field),
                    Value(ZERO, output_field=money_field),
                    output_field=money_field,
                ),
                credited_ugx=Coalesce(
                    Subquery(credit_notes, output_field=money_field),
                    Value(ZERO, output_field=money_field),
                    output_field=money_field,
                ),
            )
            .aggregate(
                total=Sum(
                    ExpressionWrapper(
                        F("total_ugx") - F("paid_ugx") - F("credited_ugx"),
                        output_field=money_field,
                    )
                )
            )
        )
        accounts_payable = Decimal(payable["total"] or 0)

        cash = sum(
            (account.balance_ugx() for account in CashFinanceAccount.objects.filter(is_active=True)),
            ZERO,
        )
        inventory_value = sum(
            (
                item.quantity_on_hand * item.average_unit_cost_ugx
                for item in PurchasingItem.objects.filter(is_active=True)
            ),
            ZERO,
        )
        asset_value = sum(
            (
                asset.book_value_ugx(end)
                for asset in FixedBusinessAsset.objects.filter(is_active=True)
            ),
            ZERO,
        )
        liability_value = sum(
            (
                liability.outstanding_ugx()
                for liability in BusinessLiability.objects.filter(is_active=True)
            ),
            ZERO,
        )
        payroll_obligations = sum(
            (
                line.net_salary_ugx
                for line in PayrollLine.objects.filter(
                    payroll__status__in=("draft", "approved")
                )
            ),
            ZERO,
        )
        monthly = {}
        for line in lines.select_related("entry", "account"):
            month = line.entry.entry_date.strftime("%Y-%m")
            row = monthly.setdefault(
                month,
                {
                    "month": month,
                    "income": ZERO,
                    "expenses": ZERO,
                },
            )
            if line.account.account_type == "income":
                row["income"] += line.credit_ugx - line.debit_ugx
            if line.account.account_type == "expense":
                row["expenses"] += line.debit_ugx - line.credit_ugx
        chart = [
            {
                "month": month,
                "income": str(row["income"]),
                "expenses": str(row["expenses"]),
                "profit": str(row["income"] - row["expenses"]),
            }
            for month, row in sorted(monthly.items())
        ]
        return Response(
            {
                "period": {"start": start.isoformat(), "end": end.isoformat()},
                "cards": {
                    "total_revenue": str(revenue),
                    "total_operating_expenses": str(expenses),
                    "net_profit": str(revenue - expenses),
                    "gross_profit": str(gross_profit),
                    "cash_on_hand": str(cash),
                    "bank_and_mobile_money": str(
                        sum(
                            (
                                account.balance_ugx()
                                for account in CashFinanceAccount.objects.filter(
                                    is_active=True,
                                    kind__in=("bank", "mobile_money"),
                                )
                            ),
                            ZERO,
                        )
                    ),
                    "accounts_receivable": str(accounts_receivable),
                    "accounts_payable": str(accounts_payable),
                    "total_assets": str(asset_value + inventory_value + cash),
                    "total_liabilities": str(liability_value + accounts_payable),
                    "employee_salary_obligations": str(payroll_obligations),
                    "inventory_value": str(inventory_value),
                    "outstanding_loans": str(
                        sum(
                            (
                                liability.outstanding_ugx()
                                for liability in BusinessLiability.objects.filter(
                                    is_active=True,
                                    kind__in=("bank_loan", "owner_loan"),
                                )
                            ),
                            ZERO,
                        )
                    ),
                },
                "chart": chart,
            }
        )


class FinanceAccountView(FinanceAPIView):
    def get(self, request):
        rows = FinanceAccount.objects.all()
        if not request.user.is_superuser:
            rows = rows.filter(is_active=True)
        rows = rows.order_by("code")
        return Response(
            [
                {
                    "id": row.pk,
                    "code": row.code,
                    "name": row.name,
                    "account_type": row.account_type,
                    "is_active": row.is_active,
                    "is_system": row.is_system,
                }
                for row in rows
            ]
        )

    def post(self, request):
        code = str(request.data.get("code", "")).strip().upper()
        name = str(request.data.get("name", "")).strip()
        account_type = str(request.data.get("account_type", "")).strip()
        if not code or not name:
            raise ValidationError({"detail": "Account code and name are required."})
        if account_type not in FinanceAccount.AccountType.values:
            raise ValidationError({"account_type": "Unknown account type."})
        account = FinanceAccount.objects.create(
            code=code,
            name=name,
            account_type=account_type,
            is_active=True,
        )
        return Response(
            {
                "id": account.pk,
                "code": account.code,
                "name": account.name,
                "account_type": account.account_type,
                "is_active": account.is_active,
                "is_system": account.is_system,
            },
            status=201,
        )


class FinanceAccountDetail(FinanceAPIView):
    def patch(self, request, pk):
        account = FinanceAccount.objects.filter(pk=pk).first()
        if not account:
            raise ValidationError({"detail": "Account not found."})
        if account.is_system:
            raise ValidationError({"detail": "System accounts cannot be renamed or retyped."})
        name = str(request.data.get("name", account.name)).strip()
        is_active = request.data.get("is_active", account.is_active)
        if not name:
            raise ValidationError({"name": "Account name is required."})
        account.name = name
        account.is_active = bool(is_active)
        account.save(update_fields=("name", "is_active"))
        return Response(
            {
                "id": account.pk,
                "code": account.code,
                "name": account.name,
                "account_type": account.account_type,
                "is_active": account.is_active,
                "is_system": account.is_system,
            }
        )


class FinanceDepartmentsAndCategories(FinanceAPIView):
    def get(self, request):
        departments = [
            {"id": row.pk, "name": row.name, "code": row.code, "is_active": row.is_active}
            for row in FinanceDepartment.objects.all()
        ]
        categories = [
            {
                "id": row.pk,
                "name": row.name,
                "code": row.code,
                "parent_id": row.parent_id,
                "department_id": row.department_id,
                "account_id": row.account_id,
                "is_active": row.is_active,
            }
            for row in FinanceExpenseCategory.objects.select_related("account").all()
        ]
        return Response({"departments": departments, "categories": categories})

    def post(self, request):
        kind = str(request.data.get("kind", "")).strip()
        if kind == "department":
            name = str(request.data.get("name", "")).strip()
            code = str(request.data.get("code", "")).strip().upper()
            if not name or not code:
                raise ValidationError({"detail": "Department name and code are required."})
            row = FinanceDepartment.objects.create(name=name, code=code)
            return Response({"id": row.pk, "name": row.name, "code": row.code, "is_active": row.is_active}, status=201)
        if kind == "category":
            name = str(request.data.get("name", "")).strip()
            code = str(request.data.get("code", "")).strip().upper()
            account_id = integer_value(request.data.get("account_id"), "account_id")
            if not name or not code:
                raise ValidationError({"detail": "Category name and code are required."})
            account = FinanceAccount.objects.filter(pk=account_id, is_active=True).first()
            if not account:
                raise ValidationError({"account_id": "Choose an active finance account."})
            department_id = request.data.get("department_id")
            department = (
                FinanceDepartment.objects.filter(pk=department_id).first()
                if department_id
                else None
            )
            parent_id = request.data.get("parent_id")
            parent = (
                FinanceExpenseCategory.objects.filter(pk=parent_id).first()
                if parent_id
                else None
            )
            row = FinanceExpenseCategory.objects.create(
                name=name,
                code=code,
                account=account,
                department=department,
                parent=parent,
            )
            return Response(
                {
                    "id": row.pk,
                    "name": row.name,
                    "code": row.code,
                    "parent_id": row.parent_id,
                    "department_id": row.department_id,
                    "account_id": row.account_id,
                    "is_active": row.is_active,
                },
                status=201,
            )
        raise ValidationError({"kind": "Choose department or category."})


class FinanceJournal(FinanceAPIView):
    def get(self, request):
        entries = JournalEntry.objects.select_related("created_by").prefetch_related(
            "lines__account"
        ).all()
        start = request.query_params.get("start")
        end = request.query_params.get("end")
        if start:
            entries = entries.filter(entry_date__gte=parse_date_or_today(start, "start"))
        if end:
            entries = entries.filter(entry_date__lte=parse_date_or_today(end, "end"))
        query = request.query_params.get("q", "").strip()
        if query:
            entries = entries.filter(
                memo__icontains=query
            ) | entries.filter(reference__icontains=query)
        return Response([journal_payload(entry) for entry in entries[:500]])


class FinanceManualTransactions(FinanceAPIView):
    def get(self, request):
        transactions = ManualFinanceTransaction.objects.select_related(
            "debit_account",
            "credit_account",
            "department",
            "cash_account",
            "created_by",
        ).all()
        status_filter = request.query_params.get("status")
        if status_filter:
            transactions = transactions.filter(status=status_filter)
        return Response(
            [
                {
                    "id": row.pk,
                    "reference": row.reference,
                    "transaction_date": row.transaction_date.isoformat(),
                    "description": row.description,
                    "category": row.category,
                    "amount_ugx": str(row.amount_ugx),
                    "payment_method": row.payment_method,
                    "department": row.department.name if row.department_id else "",
                    "cash_account": row.cash_account.name if row.cash_account_id else "",
                    "related_party": row.related_party,
                    "attachment_url": row.attachment_url,
                    "status": row.status,
                    "debit_account": row.debit_account.name,
                    "credit_account": row.credit_account.name,
                    "created_by": row.created_by.get_full_name() or row.created_by.username,
                    "journal_reference": row.journal_entry.reference if row.journal_entry_id else "",
                }
                for row in transactions[:500]
            ]
        )

    @transaction.atomic
    def post(self, request):
        idempotency_key = str(request.data.get("idempotency_key", "")).strip()
        if not idempotency_key:
            raise ValidationError({"idempotency_key": "An idempotency key is required."})
        existing = ManualFinanceTransaction.objects.filter(
            idempotency_key=idempotency_key
        ).first()
        if existing:
            return Response(
                {
                    "id": existing.pk,
                    "reference": existing.reference,
                    "status": existing.status,
                }
            )
        description = str(request.data.get("description", "")).strip()
        category = str(request.data.get("category", "")).strip()
        if not description or not category:
            raise ValidationError(
                {"detail": "Description and category are required."}
            )
        amount = decimal_value(
            request.data.get("amount_ugx"),
            "amount_ugx",
            Decimal("0.01"),
        )
        entry_date = parse_date_or_today(
            request.data.get("transaction_date"),
            "transaction_date",
        )
        period_for_date(entry_date)
        debit_id = integer_value(request.data.get("debit_account_id"), "debit_account_id")
        credit_id = integer_value(request.data.get("credit_account_id"), "credit_account_id")
        debit_account = FinanceAccount.objects.filter(
            pk=debit_id,
            is_active=True,
        ).first()
        credit_account = FinanceAccount.objects.filter(
            pk=credit_id,
            is_active=True,
        ).first()
        if not debit_account or not credit_account:
            raise ValidationError({"detail": "Choose two active finance accounts."})
        department_id = request.data.get("department_id")
        department = (
            FinanceDepartment.objects.filter(pk=department_id).first()
            if department_id
            else None
        )
        cash_account_id = request.data.get("cash_account_id")
        cash_account = (
            CashFinanceAccount.objects.select_related("finance_account").filter(
                pk=cash_account_id,
                is_active=True,
                finance_account__is_active=True,
            ).first()
            if cash_account_id
            else None
        )
        if cash_account_id and not cash_account:
            raise ValidationError(
                {"cash_account_id": "Choose an active financial account."}
            )
        if not cash_account:
            linked_cash_accounts = list(
                CashFinanceAccount.objects.filter(
                    finance_account_id__in=(debit_account.pk, credit_account.pk),
                    is_active=True,
                    finance_account__is_active=True,
                )
            )
            if len(linked_cash_accounts) > 1:
                raise ValidationError(
                    {
                        "cash_account_id": (
                            "Choose which cash, bank or mobile-money account this "
                            "transaction affects."
                        )
                    }
                )
            cash_account = (
                linked_cash_accounts[0] if linked_cash_accounts else None
            )
        if cash_account and cash_account.finance_account_id not in (
            debit_account.pk,
            credit_account.pk,
        ):
            raise ValidationError(
                {
                    "cash_account_id": (
                        "The selected cash, bank or mobile-money account must match "
                        "either the debit or credit account."
                    )
                }
            )
        if cash_account and debit_account.pk == credit_account.pk:
            raise ValidationError(
                {"cash_account_id": "Choose different debit and credit accounts."}
            )
        row = ManualFinanceTransaction.objects.create(
            idempotency_key=idempotency_key,
            transaction_date=entry_date,
            description=description,
            category=category,
            amount_ugx=amount,
            payment_method=str(request.data.get("payment_method", "cash")),
            cash_account=cash_account,
            department=department,
            debit_account=debit_account,
            credit_account=credit_account,
            related_party=str(request.data.get("related_party", "")).strip(),
            attachment_url=str(request.data.get("attachment_url", "")).strip(),
            created_by=request.user,
        )
        entry = create_journal_entry(
            source_type="manual_transaction",
            source_id=row.pk,
            entry_date=entry_date,
            memo=description,
            actor=request.user,
            entries=[
                (debit_account, amount, ZERO, description),
                (credit_account, ZERO, amount, description),
            ],
        )
        row.status = ManualFinanceTransaction.Status.POSTED
        row.journal_entry = entry
        row.approved_by = request.user
        row.posted_at = timezone.now()
        row.save(
            update_fields=(
                "status",
                "journal_entry",
                "approved_by",
                "posted_at",
            )
        )
        if cash_account:
            cash_increased = debit_account.pk == cash_account.finance_account_id
            record_cash_finance_transaction(
                account=cash_account,
                transaction_type=(
                    CashFinanceTransaction.TransactionType.RECEIPT
                    if cash_increased
                    else CashFinanceTransaction.TransactionType.PAYMENT
                ),
                idempotency_key=f"manual-finance:{row.pk}",
                transaction_date=entry_date,
                description=description,
                amount=amount,
                actor=request.user,
                related_party=row.related_party,
                department=department,
                journal_entry=entry,
            )
        return Response(
            {
                "id": row.pk,
                "reference": row.reference,
                "status": row.status,
                "journal_reference": entry.reference,
            },
            status=201,
        )


class FinanceCashAccounts(FinanceAPIView):
    def get(self, request):
        return Response(
            [
                {
                    "id": row.pk,
                    "name": row.name,
                    "account_number": row.account_number,
                    "kind": row.kind,
                    "finance_account_id": row.finance_account_id,
                    "opening_balance_ugx": str(row.opening_balance_ugx),
                    "opening_balance_date": row.opening_balance_date.isoformat(),
                    "current_balance_ugx": str(row.balance_ugx()),
                    "is_active": row.is_active,
                }
                for row in CashFinanceAccount.objects.select_related("finance_account").all()
            ]
        )

    def post(self, request):
        name = str(request.data.get("name", "")).strip()
        kind = str(request.data.get("kind", "")).strip()
        finance_account_id = integer_value(
            request.data.get("finance_account_id"),
            "finance_account_id",
        )
        if not name or kind not in CashFinanceAccount.AccountKind.values:
            raise ValidationError({"detail": "Name and valid account kind are required."})
        finance_account = FinanceAccount.objects.filter(
            pk=finance_account_id,
            is_active=True,
        ).first()
        if not finance_account:
            raise ValidationError({"finance_account_id": "Choose an active finance account."})
        row = CashFinanceAccount.objects.create(
            name=name,
            account_number=str(request.data.get("account_number", "")).strip(),
            kind=kind,
            finance_account=finance_account,
            opening_balance_ugx=decimal_value(
                request.data.get("opening_balance_ugx", "0"),
                "opening_balance_ugx",
            ),
            opening_balance_date=parse_date_or_today(
                request.data.get("opening_balance_date"),
                "opening_balance_date",
            ),
        )
        return Response(
            {
                "id": row.pk,
                "name": row.name,
                "kind": row.kind,
                "current_balance_ugx": str(row.balance_ugx()),
            },
            status=201,
        )


class FinanceCashTransactions(FinanceAPIView):
    def get(self, request):
        rows = CashFinanceTransaction.objects.select_related(
            "account",
            "department",
            "category",
            "created_by",
        ).all()
        account_id = request.query_params.get("account")
        if account_id:
            rows = rows.filter(account_id=account_id)
        return Response(
            [
                {
                    "id": row.pk,
                    "reference": row.reference,
                    "account": row.account.name,
                    "account_id": row.account_id,
                    "transaction_type": row.transaction_type,
                    "transaction_date": row.transaction_date.isoformat(),
                    "description": row.description,
                    "amount_ugx": str(row.amount_ugx),
                    "net_ugx": str(row.net_ugx),
                    "department": row.department.name if row.department_id else "",
                    "category": row.category.name if row.category_id else "",
                    "related_party": row.related_party,
                    "attachment_url": row.attachment_url,
                    "created_by": row.created_by.get_full_name() or row.created_by.username,
                    "journal_reference": row.journal_entry.reference if row.journal_entry_id else "",
                }
                for row in rows[:500]
            ]
        )

    @transaction.atomic
    def post(self, request):
        idempotency_key = str(request.data.get("idempotency_key", "")).strip()
        if not idempotency_key:
            raise ValidationError({"idempotency_key": "An idempotency key is required."})
        existing = CashFinanceTransaction.objects.filter(
            idempotency_key=idempotency_key
        ).first()
        if existing:
            return Response(
                {
                    "id": existing.pk,
                    "reference": existing.reference,
                }
            )
        account_id = integer_value(request.data.get("account_id"), "account_id")
        account = CashFinanceAccount.objects.select_for_update().filter(
            pk=account_id,
            is_active=True,
        ).first()
        if not account:
            raise ValidationError({"account_id": "Choose an active cash, bank or mobile money account."})
        transaction_type = str(request.data.get("transaction_type", "")).strip()
        if transaction_type not in CashFinanceTransaction.TransactionType.values:
            raise ValidationError({"transaction_type": "Unknown transaction type."})
        amount = decimal_value(
            request.data.get("amount_ugx"),
            "amount_ugx",
            Decimal("0.01"),
        )
        description = str(request.data.get("description", "")).strip()
        if not description:
            raise ValidationError({"description": "Description is required."})
        entry_date = parse_date_or_today(
            request.data.get("transaction_date"),
            "transaction_date",
        )
        period_for_date(entry_date)
        incoming_types = (
            CashFinanceTransaction.TransactionType.RECEIPT,
            CashFinanceTransaction.TransactionType.DEPOSIT,
            CashFinanceTransaction.TransactionType.TRANSFER_IN,
        )
        net = amount if transaction_type in incoming_types else -amount
        department_id = request.data.get("department_id")
        department = (
            FinanceDepartment.objects.filter(pk=department_id).first()
            if department_id
            else None
        )
        category_id = request.data.get("category_id")
        category = (
            FinanceExpenseCategory.objects.filter(pk=category_id).first()
            if category_id
            else None
        )
        row = CashFinanceTransaction.objects.create(
            account=account,
            transaction_type=transaction_type,
            idempotency_key=idempotency_key,
            transaction_date=entry_date,
            description=description,
            amount_ugx=amount,
            net_ugx=net,
            department=department,
            category=category,
            related_party=str(request.data.get("related_party", "")).strip(),
            attachment_url=str(request.data.get("attachment_url", "")).strip(),
            created_by=request.user,
        )
        settings_obj = PurchasingSettings.objects.filter(pk=1).first()
        if not settings_obj:
            raise ValidationError({"detail": "Purchasing finance accounts are not configured."})
        if net >= ZERO:
            debit_account = account.finance_account
            credit_account = (
                category.account
                if category
                else (
                    settings_obj.sales_revenue_account
                    or settings_obj.expense_account
                )
            )
        else:
            debit_account = category.account if category else settings_obj.expense_account
            credit_account = account.finance_account
        entry = create_journal_entry(
            source_type="cash_transaction",
            source_id=row.pk,
            entry_date=entry_date,
            memo=description,
            actor=request.user,
            entries=[
                (debit_account, amount if net >= ZERO else ZERO, ZERO if net >= ZERO else amount, description),
                (credit_account, ZERO if net >= ZERO else amount, amount if net >= ZERO else ZERO, description),
            ],
        )
        row.journal_entry = entry
        row.save(update_fields=("journal_entry",))
        return Response(
            {
                "id": row.pk,
                "reference": row.reference,
                "journal_reference": entry.reference,
            },
            status=201,
        )


class FinanceAssets(FinanceAPIView):
    def get(self, request):
        as_of = parse_date_or_today(request.query_params.get("as_of"), "as_of")
        return Response(
            [
                {
                    "id": row.pk,
                    "name": row.name,
                    "asset_number": row.asset_number,
                    "department": row.department.name if row.department_id else "",
                    "location": row.location,
                    "purchase_date": row.purchase_date.isoformat(),
                    "purchase_cost_ugx": str(row.purchase_cost_ugx),
                    "acquisition_cost_ugx": str(row.acquisition_cost_ugx),
                    "acquisition_value_ugx": str(row.acquisition_value_ugx),
                    "useful_life_months": row.useful_life_months,
                    "salvage_value_ugx": str(row.salvage_value_ugx),
                    "depreciation_method": row.depreciation_method,
                    "accumulated_depreciation_ugx": str(row.accumulated_depreciation_ugx(as_of)),
                    "book_value_ugx": str(row.book_value_ugx(as_of)),
                    "is_active": row.is_active,
                }
                for row in FixedBusinessAsset.objects.select_related("department").all()
            ]
        )

    @transaction.atomic
    def post(self, request):
        name = str(request.data.get("name", "")).strip()
        asset_number = str(request.data.get("asset_number", "")).strip()
        if not name or not asset_number:
            raise ValidationError({"detail": "Asset name and identification number are required."})
        purchase_date = parse_date_or_today(
            request.data.get("purchase_date"),
            "purchase_date",
        )
        period_for_date(purchase_date)
        accounts = {
            "asset": FinanceAccount.objects.filter(
                pk=integer_value(request.data.get("asset_account_id"), "asset_account_id")
            ).first(),
            "depreciation": FinanceAccount.objects.filter(
                pk=integer_value(
                    request.data.get("accumulated_depreciation_account_id"),
                    "accumulated_depreciation_account_id",
                )
            ).first(),
            "expense": FinanceAccount.objects.filter(
                pk=integer_value(
                    request.data.get("depreciation_expense_account_id"),
                    "depreciation_expense_account_id",
                )
            ).first(),
        }
        if not all(accounts.values()):
            raise ValidationError({"detail": "Choose valid asset, depreciation and expense accounts."})
        department_id = request.data.get("department_id")
        department = (
            FinanceDepartment.objects.filter(pk=department_id).first()
            if department_id
            else None
        )
        row = FixedBusinessAsset.objects.create(
            name=name,
            asset_number=asset_number,
            department=department,
            location=str(request.data.get("location", "")).strip(),
            purchase_date=purchase_date,
            purchase_cost_ugx=decimal_value(
                request.data.get("purchase_cost_ugx"),
                "purchase_cost_ugx",
            ),
            acquisition_cost_ugx=decimal_value(
                request.data.get("acquisition_cost_ugx", "0"),
                "acquisition_cost_ugx",
            ),
            useful_life_months=integer_value(
                request.data.get("useful_life_months", "60"),
                "useful_life_months",
            ),
            salvage_value_ugx=decimal_value(
                request.data.get("salvage_value_ugx", "0"),
                "salvage_value_ugx",
            ),
            depreciation_method=str(
                request.data.get("depreciation_method", "straight_line")
            ),
            asset_account=accounts["asset"],
            accumulated_depreciation_account=accounts["depreciation"],
            depreciation_expense_account=accounts["expense"],
            created_by=request.user,
        )
        settings_obj = PurchasingSettings.objects.filter(pk=1).first()
        acquisition_credit = (
            settings_obj.cash_account if settings_obj else accounts["asset"]
        )
        create_journal_entry(
            source_type="fixed_asset_purchase",
            source_id=row.pk,
            entry_date=purchase_date,
            memo=f"Fixed asset purchase: {row.name}",
            actor=request.user,
            entries=[
                (accounts["asset"], row.acquisition_value_ugx, ZERO, row.name),
                (acquisition_credit, ZERO, row.acquisition_value_ugx, "Asset acquisition payment"),
            ],
        )
        return Response(
            {"id": row.pk, "asset_number": row.asset_number, "book_value_ugx": str(row.book_value_ugx(purchase_date))},
            status=201,
        )


class FinanceLiabilities(FinanceAPIView):
    def get(self, request):
        return Response(
            [
                {
                    "id": row.pk,
                    "reference": row.reference,
                    "kind": row.kind,
                    "name": row.name,
                    "lender_or_payee": row.lender_or_payee,
                    "principal_ugx": str(row.principal_ugx),
                    "interest_rate_percent": str(row.interest_rate_percent),
                    "opening_date": row.opening_date.isoformat(),
                    "due_date": row.due_date.isoformat() if row.due_date else "",
                    "outstanding_ugx": str(row.outstanding_ugx()),
                    "is_active": row.is_active,
                }
                for row in BusinessLiability.objects.select_related("liability_account").all()
            ]
        )

    @transaction.atomic
    def post(self, request):
        name = str(request.data.get("name", "")).strip()
        kind = str(request.data.get("kind", "")).strip()
        if not name or kind not in BusinessLiability.LiabilityKind.values:
            raise ValidationError({"detail": "Name and valid liability kind are required."})
        account_id = integer_value(
            request.data.get("liability_account_id"),
            "liability_account_id",
        )
        account = FinanceAccount.objects.filter(pk=account_id, is_active=True).first()
        if not account:
            raise ValidationError({"liability_account_id": "Choose an active liability account."})
        row = BusinessLiability.objects.create(
            kind=kind,
            name=name,
            lender_or_payee=str(request.data.get("lender_or_payee", "")).strip(),
            principal_ugx=decimal_value(
                request.data.get("principal_ugx", "0"),
                "principal_ugx",
            ),
            interest_rate_percent=decimal_value(
                request.data.get("interest_rate_percent", "0"),
                "interest_rate_percent",
            ),
            liability_account=account,
            opening_date=parse_date_or_today(
                request.data.get("opening_date"),
                "opening_date",
            ),
            due_date=parse_date_or_today(
                request.data.get("due_date"),
                "due_date",
            )
            if request.data.get("due_date")
            else None,
            created_by=request.user,
        )
        return Response(
            {"id": row.pk, "reference": row.reference, "outstanding_ugx": str(row.outstanding_ugx())},
            status=201,
        )


class FinancePayrollAttendance(FinanceAPIView):
    required_roles = PAYROLL_MANAGER_ROLES

    def get(self, request):
        work_date = parse_date_or_today(
            request.query_params.get("date"),
            "date",
        )
        rows = PayrollAttendance.objects.filter(
            work_date=work_date,
        ).select_related("employee")
        return Response({
            "date": work_date.isoformat(),
            "records": [_attendance_payload(row) for row in rows],
        })

    @transaction.atomic
    def post(self, request):
        work_date = parse_date_or_today(request.data.get("date"), "date")
        entries = request.data.get("entries")
        if not isinstance(entries, list) or not entries:
            raise ValidationError({"entries": "Add at least one attendance record."})
        employee_ids = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValidationError({"entries": "Each attendance record must be an object."})
            employee_id = integer_value(entry.get("employee_id"), "employee_id")
            if employee_id in employee_ids:
                raise ValidationError({"entries": "Each employee can only appear once per date."})
            employee_ids.append(employee_id)
        employees = {
            employee.pk: employee
            for employee in FinanceEmployee.objects.filter(
                pk__in=employee_ids,
                is_active=True,
            )
        }
        if len(employees) != len(employee_ids):
            raise ValidationError({"entries": "Choose active employees only."})

        updated_records = []
        for entry in entries:
            employee = employees[integer_value(entry.get("employee_id"), "employee_id")]
            status = str(entry.get("status", "")).strip()
            if status not in PayrollAttendance.Status.values:
                raise ValidationError({"status": "Choose a supported attendance status."})
            hours = decimal_value(
                entry.get("worked_hours", "0"),
                "worked_hours",
                maximum=Decimal("24.00"),
            )
            check_in_raw = str(entry.get("check_in_time", "") or "").strip()
            check_out_raw = str(entry.get("check_out_time", "") or "").strip()
            check_in = parse_time(check_in_raw) if check_in_raw else None
            check_out = parse_time(check_out_raw) if check_out_raw else None
            if (check_in_raw and not check_in) or (check_out_raw and not check_out):
                raise ValidationError({"check_in_time": "Enter valid local check-in and check-out times."})
            if bool(check_in) != bool(check_out):
                raise ValidationError({"check_out_time": "Enter both check-in and check-out times, or leave both blank."})
            if check_in and check_out and check_out <= check_in:
                raise ValidationError({"check_out_time": "Check-out must be later than check-in."})
            if status in (
                PayrollAttendance.Status.PRESENT,
                PayrollAttendance.Status.LATE,
                PayrollAttendance.Status.HALF_DAY,
            ) and hours <= ZERO:
                raise ValidationError({"worked_hours": "Employees marked present must have worked hours greater than zero."})
            if status == PayrollAttendance.Status.ON_LEAVE:
                if work_date.weekday() not in employee.scheduled_weekdays:
                    raise ValidationError({"status": "Only scheduled workdays can be marked on leave."})
                if hours != STANDARD_HOURS_PER_DAY:
                    raise ValidationError({"worked_hours": "Paid leave is recorded as a standard 8-hour day."})
            if status == PayrollAttendance.Status.ABSENT:
                if hours != ZERO:
                    raise ValidationError({"worked_hours": "Absent employees must have zero worked hours."})
                if work_date.weekday() not in employee.scheduled_weekdays:
                    raise ValidationError({"status": "Only scheduled workdays can be marked absent."})
            note = str(entry.get("note", "") or "").strip()
            if len(note) > 240:
                raise ValidationError({"note": "Notes must be 240 characters or fewer."})

            attendance = PayrollAttendance.objects.select_for_update().filter(
                employee=employee,
                work_date=work_date,
            ).first()
            previous_values = None
            correction_reason = str(entry.get("reason", "") or "").strip()
            if len(correction_reason) > 240:
                raise ValidationError({"reason": "Correction reasons must be 240 characters or fewer."})
            if attendance:
                previous_values = {
                    "status": attendance.status,
                    "worked_hours": str(attendance.worked_hours),
                    "check_in_time": (
                        attendance.check_in_time.isoformat()
                        if attendance.check_in_time else ""
                    ),
                    "check_out_time": (
                        attendance.check_out_time.isoformat()
                        if attendance.check_out_time else ""
                    ),
                    "note": attendance.note,
                }
                changed = (
                    attendance.status != status
                    or attendance.worked_hours != hours
                    or attendance.check_in_time != check_in
                    or attendance.check_out_time != check_out
                    or attendance.note != note
                )
                if changed and not correction_reason:
                    raise ValidationError({"reason": f"Provide a reason for correcting {employee.name}'s saved attendance."})
                if changed:
                    attendance.status = status
                    attendance.worked_hours = hours
                    attendance.check_in_time = check_in
                    attendance.check_out_time = check_out
                    attendance.note = note
                    attendance.updated_by = request.user
                    attendance.save(
                        update_fields=(
                            "status",
                            "worked_hours",
                            "check_in_time",
                            "check_out_time",
                            "note",
                            "updated_by",
                            "updated_at",
                        )
                    )
            else:
                attendance = PayrollAttendance.objects.create(
                    employee=employee,
                    work_date=work_date,
                    status=status,
                    worked_hours=hours,
                    check_in_time=check_in,
                    check_out_time=check_out,
                    note=note,
                    created_by=request.user,
                    updated_by=request.user,
                )
            if previous_values is None or (
                previous_values["status"] != status
                or previous_values["worked_hours"] != str(hours)
                or previous_values["check_in_time"] != (check_in.isoformat() if check_in else "")
                or previous_values["check_out_time"] != (check_out.isoformat() if check_out else "")
                or previous_values["note"] != note
            ):
                PayrollAttendanceAudit.objects.create(
                    attendance=attendance,
                    actor=request.user,
                    previous_values=previous_values,
                    new_values={
                        "status": status,
                        "worked_hours": str(hours),
                        "check_in_time": check_in.isoformat() if check_in else "",
                        "check_out_time": check_out.isoformat() if check_out else "",
                        "note": note,
                    },
                    reason=correction_reason,
                )
            updated_records.append(attendance)
        return Response({
            "date": work_date.isoformat(),
            "records": [
                _attendance_payload(row)
                for row in PayrollAttendance.objects.filter(
                    pk__in=[record.pk for record in updated_records]
                ).select_related("employee")
            ],
        })


class FinancePayrollPreview(FinanceAPIView):
    required_roles = PAYROLL_MANAGER_ROLES

    def post(self, request):
        start, end = _payroll_period_dates(request.data)
        employees = _payroll_employee_ids(request.data)
        rows = _payroll_calculations(start, end, employees)
        gross = sum(
            (
                Decimal(row["basic_salary_ugx"])
                + Decimal(row["overtime_ugx"])
                - Decimal(row["deductions_ugx"])
                for row in rows
            ),
            ZERO,
        )
        net = sum((Decimal(row["net_salary_ugx"]) for row in rows), ZERO)
        return Response({
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "gross_ugx": str(_money(gross)),
            "net_ugx": str(_money(net)),
            "preview_hash": _payroll_preview_hash(start, end, rows),
            "lines": rows,
        })


class FinancePayroll(FinanceAPIView):
    required_roles = PAYROLL_MANAGER_ROLES

    def get(self, request):
        return Response(
            [
                {
                    "id": row.pk,
                    "name": row.name,
                    "start_date": row.start_date.isoformat(),
                    "end_date": row.end_date.isoformat(),
                    "status": row.status,
                    "gross_ugx": str(
                        sum(
                            (
                                line.basic_salary_ugx
                                + line.allowances_ugx
                                + line.overtime_ugx
                                - line.deductions_ugx
                                for line in row.lines.all()
                            ),
                            ZERO,
                        )
                    ),
                    "net_ugx": str(
                        sum(
                            (line.net_salary_ugx for line in row.lines.all()),
                            ZERO,
                        )
                    ),
                    "employees": row.lines.count(),
                    "journal_reference": row.journal_entry.reference if row.journal_entry_id else "",
                    "lines": [
                        {
                            "employee_id": line.employee_id,
                            "employee_name": line.employee.name,
                            "net_salary_ugx": str(line.net_salary_ugx),
                            "advance_repayment_ugx": str(line.advance_repayment_ugx),
                            "calculation": line.calculation_snapshot,
                        }
                        for line in row.lines.select_related("employee").all()
                    ],
                }
                for row in PayrollPeriod.objects.prefetch_related("lines").all()
            ]
        )

    @transaction.atomic
    def post(self, request):
        start, end = _payroll_period_dates(request.data)
        if PayrollPeriod.objects.filter(start_date=start, end_date=end).exists():
            raise ValidationError({"period": "Payroll has already been created for this month."})
        employees = _payroll_employee_ids(request.data, lock=True)
        calculations = _payroll_calculations(start, end, employees, lock=True)
        if request.data.get("preview_hash") != _payroll_preview_hash(
            start,
            end,
            calculations,
        ):
            raise ValidationError({
                "preview_hash": "Attendance or pay settings changed. Preview payroll again before approval."
            })
        name = str(request.data.get("name", "")).strip()
        payroll = PayrollPeriod.objects.create(
            name=name or f"Payroll {start:%Y-%m}",
            start_date=start,
            end_date=end,
            created_by=request.user,
        )
        salary_expense_account_id = request.data.get("salary_expense_account_id")
        salary_liability_account_id = request.data.get("salary_liability_account_id")
        salary_expense = FinanceAccount.objects.filter(
            pk=salary_expense_account_id,
            is_active=True,
        ).first()
        salary_liability = FinanceAccount.objects.filter(
            pk=salary_liability_account_id,
            is_active=True,
        ).first()
        if (
            not salary_expense
            or salary_expense.account_type != FinanceAccount.AccountType.EXPENSE
            or not salary_liability
            or salary_liability.account_type != FinanceAccount.AccountType.LIABILITY
        ):
            raise ValidationError({"detail": "Choose salary expense and salary liability accounts."})
        gross_total = ZERO
        net_total = ZERO
        for calculation in calculations:
            employee = next(
                row for row in employees
                if row.pk == calculation["employee_id"]
            )
            basic = Decimal(calculation["basic_salary_ugx"])
            overtime = Decimal(calculation["overtime_ugx"])
            deductions = Decimal(calculation["deductions_ugx"])
            advance_repayment = Decimal(calculation["advance_repayment_ugx"])
            paye = Decimal(calculation["paye_ugx"])
            nssf = Decimal(calculation["nssf_ugx"])
            net = Decimal(calculation["net_salary_ugx"])
            gross = basic + overtime - deductions
            payroll_line = PayrollLine.objects.create(
                payroll=payroll,
                employee=employee,
                basic_salary_ugx=basic,
                allowances_ugx=ZERO,
                overtime_ugx=overtime,
                deductions_ugx=deductions,
                advance_repayment_ugx=advance_repayment,
                paye_ugx=paye,
                nssf_ugx=nssf,
                net_salary_ugx=net,
                calculation_snapshot=calculation,
            )
            task_ids = [
                row["task_id"] for row in calculation["task_deductions"]
            ]
            if task_ids:
                updated_tasks = StaffTask.objects.filter(
                    pk__in=task_ids,
                    employee=employee,
                    deduction_approved_at__isnull=False,
                    payroll_line__isnull=True,
                ).update(payroll_line=payroll_line)
                if updated_tasks != len(task_ids):
                    raise ValidationError({
                        "task_deductions": (
                            "An approved task deduction changed after payroll preview."
                        )
                    })
            for repayment in calculation["advance_repayments"]:
                advance = EmployeeSelfServiceRequest.objects.select_for_update().filter(
                    pk=repayment["request_id"],
                    employee=employee,
                    request_type=EmployeeSelfServiceRequest.RequestType.SALARY_ADVANCE,
                    advance_account__is_active=True,
                ).first()
                if not advance:
                    raise ValidationError({"advance_repayment": "An approved employee advance changed after payroll preview."})
                repayment_amount = Decimal(repayment["amount_ugx"])
                EmployeeAdvanceRepayment.objects.create(
                    request=advance,
                    payroll_line=payroll_line,
                    amount_ugx=repayment_amount,
                )
                if advance.advance_account.account_type != FinanceAccount.AccountType.ASSET:
                    raise ValidationError({"advance_repayment": "The employee advance account must be an asset account."})
            gross_total += gross
            net_total += net
        journal_lines = [
            (salary_expense, gross_total, ZERO, "Employee payroll expense"),
            (salary_liability, ZERO, gross_total, "Salary and statutory obligations payable"),
        ]
        repayment_totals = {}
        for calculation in calculations:
            for repayment in calculation["advance_repayments"]:
                account_id = repayment["account_id"]
                repayment_totals[account_id] = (
                    repayment_totals.get(account_id, ZERO)
                    + Decimal(repayment["amount_ugx"])
                )
        for account_id, amount in repayment_totals.items():
            advance_account = FinanceAccount.objects.filter(
                pk=account_id,
                is_active=True,
                account_type=FinanceAccount.AccountType.ASSET,
            ).first()
            if not advance_account:
                raise ValidationError({"advance_repayment": "An employee advance asset account is no longer available."})
            journal_lines.extend([
                (salary_liability, amount, ZERO, "Salary advance repayment"),
                (advance_account, ZERO, amount, "Employee advance recovered through payroll"),
            ])
        entry = create_journal_entry(
            source_type="payroll",
            source_id=payroll.pk,
            entry_date=end,
            memo=f"Approved payroll: {payroll.name}",
            actor=request.user,
            entries=journal_lines,
        )
        payroll.status = PayrollPeriod.Status.APPROVED
        payroll.approved_by = request.user
        payroll.journal_entry = entry
        payroll.save(
            update_fields=("status", "approved_by", "journal_entry")
        )
        return Response(
            {
                "id": payroll.pk,
                "name": payroll.name,
                "status": payroll.status,
                "gross_ugx": str(gross_total),
                "net_ugx": str(net_total),
                "journal_reference": entry.reference,
            },
            status=201,
        )


class FinancePayrollPayslips(FinanceAPIView):
    required_roles = PAYROLL_MANAGER_ROLES

    def get(self, request, pk, employee_id):
        payroll = PayrollPeriod.objects.filter(pk=pk).prefetch_related(
            "lines__employee"
        ).first()
        if not payroll:
            raise ValidationError({"detail": "Payroll period not found."})
        line = payroll.lines.filter(employee_id=employee_id).select_related(
            "employee"
        ).first()
        if not line:
            raise ValidationError({"detail": "Employee payslip not found for this payroll period."})
        response_buffer = BytesIO()
        document = SimpleDocTemplate(
            response_buffer,
            pagesize=A4,
            rightMargin=18 * mm,
            leftMargin=18 * mm,
            topMargin=18 * mm,
            bottomMargin=18 * mm,
        )
        styles = getSampleStyleSheet()
        snapshot = line.calculation_snapshot
        story = [
            Paragraph("Kalitusi Nature Resort - Payslip", styles["Title"]),
            Spacer(1, 8 * mm),
            Paragraph(f"Payroll period: {escape(payroll.name)} ({payroll.start_date} to {payroll.end_date})", styles["Normal"]),
            Paragraph(f"Employee: {escape(line.employee.name)} - {escape(line.employee.employee_number)}", styles["Normal"]),
            Paragraph(f"Pay basis: {snapshot.get('pay_basis', 'monthly')}", styles["Normal"]),
            Spacer(1, 5 * mm),
            Table(
                [
                    ["Pay item", "Details", "Amount (UGX)"],
                    ["Base pay", "Monthly salary or days/hours worked", str(line.basic_salary_ugx)],
                    ["Overtime", f"{snapshot.get('overtime_hours', '0')} hours at 1x hourly rate", str(line.overtime_ugx)],
                    ["Missed-day deduction", f"{snapshot.get('missed_days', 0)} scheduled day(s)", str(snapshot.get("missed_day_deduction_ugx", "0"))],
                    ["Short-hours deduction", f"{snapshot.get('short_hours', '0')} hours", str(snapshot.get("short_hours_deduction_ugx", "0"))],
                    ["Other deductions", "PAYE and NSSF are entered separately when applicable", str(line.paye_ugx + line.nssf_ugx)],
                    ["Net pay", "", str(line.net_salary_ugx)],
                ],
                colWidths=[48 * mm, 88 * mm, 38 * mm],
            ),
            Spacer(1, 5 * mm),
            Paragraph("Attendance detail", styles["Heading2"]),
            Table(
                [["Date", "Status", "Hours", "Note"]]
                + [
                    [
                        item.get("date", ""),
                        item.get("status", ""),
                        item.get("worked_hours", "0"),
                        item.get("note", ""),
                    ]
                    for item in snapshot.get("attendance", [])
                ],
                colWidths=[30 * mm, 35 * mm, 25 * mm, 84 * mm],
                repeatRows=1,
            ),
        ]
        document.build(story)
        response = HttpResponse(
            response_buffer.getvalue(),
            content_type="application/pdf",
        )
        response["Content-Disposition"] = (
            f'attachment; filename="payroll-{payroll.start_date:%Y-%m}-employee-{employee_id}.pdf"'
        )
        return response


class FinanceFarm(FinanceAPIView):
    def get(self, request):
        livestock = [
            {
                "id": row.pk,
                "animal_or_group_name": row.animal_or_group_name,
                "tag_number": row.tag_number,
                "animal_type": row.animal_type,
                "breed": row.breed,
                "purchase_date": row.purchase_date.isoformat(),
                "purchase_price_ugx": str(row.purchase_price_ugx),
                "acquisition_cost_ugx": str(row.acquisition_cost_ugx),
                "carrying_value_ugx": str(row.carrying_value_ugx),
                "status": row.status,
            }
            for row in LivestockFinanceAsset.objects.all()
        ]
        production = [
            {
                "id": row.pk,
                "production_date": row.production_date.isoformat(),
                "product_name": row.product_name,
                "quantity": str(row.quantity),
                "unit": row.unit,
                "livestock_asset": row.livestock_asset.animal_or_group_name if row.livestock_asset_id else "",
                "inventory_item": row.inventory_item.name if row.inventory_item_id else "",
                "production_cost_ugx": str(row.production_cost_ugx),
                "notes": row.notes,
                "movement_reference": row.movement.reference if row.movement_id else "",
                "journal_reference": row.journal_entry.reference if row.journal_entry_id else "",
            }
            for row in FarmProductionRecord.objects.select_related(
                "livestock_asset",
                "inventory_item",
                "movement",
                "journal_entry",
            ).all()
        ]
        return Response({"livestock": livestock, "production": production})

    @transaction.atomic
    def post(self, request):
        kind = str(request.data.get("kind", "")).strip()
        if kind == "livestock":
            name = str(request.data.get("animal_or_group_name", "")).strip()
            tag = str(request.data.get("tag_number", "")).strip()
            animal_type = str(request.data.get("animal_type", "")).strip()
            if not name or not tag or not animal_type:
                raise ValidationError({"detail": "Name, tag number and animal type are required."})
            asset_account_id = integer_value(
                request.data.get("asset_account_id"),
                "asset_account_id",
            )
            asset_account = FinanceAccount.objects.filter(pk=asset_account_id).first()
            if not asset_account:
                raise ValidationError({"asset_account_id": "Choose a livestock asset account."})
            purchase_price = decimal_value(
                request.data.get("purchase_price_ugx", "0"),
                "purchase_price_ugx",
            )
            acquisition = decimal_value(
                request.data.get("acquisition_cost_ugx", "0"),
                "acquisition_cost_ugx",
            )
            purchase_date = parse_date_or_today(
                request.data.get("purchase_date"),
                "purchase_date",
            )
            row = LivestockFinanceAsset.objects.create(
                animal_or_group_name=name,
                tag_number=tag,
                animal_type=animal_type,
                breed=str(request.data.get("breed", "")).strip(),
                purchase_date=purchase_date,
                purchase_price_ugx=purchase_price,
                acquisition_cost_ugx=acquisition,
                carrying_value_ugx=purchase_price + acquisition,
                asset_account=asset_account,
                created_by=request.user,
            )
            settings_obj = PurchasingSettings.objects.filter(pk=1).first()
            acquisition_credit = (
                settings_obj.cash_account if settings_obj else asset_account
            )
            create_journal_entry(
                source_type="livestock_purchase",
                source_id=row.pk,
                entry_date=purchase_date,
                memo=f"Livestock purchase: {row.animal_or_group_name}",
                actor=request.user,
                entries=[
                    (asset_account, row.carrying_value_ugx, ZERO, "Livestock asset"),
                    (
                        acquisition_credit,
                        ZERO,
                        row.carrying_value_ugx,
                        "Livestock acquisition payment",
                    ),
                ],
            )
            return Response(
                {"id": row.pk, "tag_number": row.tag_number, "status": row.status},
                status=201,
            )
        if kind == "production":
            product_name = str(request.data.get("product_name", "")).strip()
            quantity = decimal_value(
                request.data.get("quantity"),
                "quantity",
                Decimal("0.001"),
            )
            unit = str(request.data.get("unit", "")).strip()
            if not product_name or not unit:
                raise ValidationError({"detail": "Product name and unit are required."})
            cost = decimal_value(
                request.data.get("production_cost_ugx", "0"),
                "production_cost_ugx",
            )
            livestock_id = request.data.get("livestock_asset_id")
            livestock = (
                LivestockFinanceAsset.objects.filter(pk=livestock_id).first()
                if livestock_id
                else None
            )
            inventory_item_id = request.data.get("inventory_item_id")
            inventory_item = (
                PurchasingItem.objects.filter(pk=inventory_item_id).first()
                if inventory_item_id
                else None
            )
            row = FarmProductionRecord.objects.create(
                production_date=parse_date_or_today(
                    request.data.get("production_date"),
                    "production_date",
                ),
                product_name=product_name,
                quantity=quantity,
                unit=unit,
                livestock_asset=livestock,
                inventory_item=inventory_item,
                production_cost_ugx=cost,
                notes=str(request.data.get("notes", "")).strip(),
                created_by=request.user,
            )
            settings_obj = PurchasingSettings.objects.filter(pk=1).first()
            if cost and inventory_item and settings_obj:
                entry = create_journal_entry(
                    source_type="farm_production",
                    source_id=row.pk,
                    entry_date=row.production_date,
                    memo=f"Farm production: {row.product_name}",
                    actor=request.user,
                    entries=[
                        (settings_obj.inventory_account, cost, ZERO, "Farm product inventory"),
                        (settings_obj.expense_account, ZERO, cost, "Farm production cost"),
                    ],
                )
                row.journal_entry = entry
                row.save(update_fields=("journal_entry",))
            return Response(
                {"id": row.pk, "product_name": row.product_name, "quantity": str(row.quantity)},
                status=201,
            )
        raise ValidationError({"kind": "Choose livestock or production."})


class FinancePeriods(FinanceAPIView):
    def get(self, request):
        return Response(
            [
                {
                    "id": row.pk,
                    "name": row.name,
                    "start_date": row.start_date.isoformat(),
                    "end_date": row.end_date.isoformat(),
                    "status": row.status,
                    "closed_by": (
                        row.closed_by.get_full_name() or row.closed_by.username
                        if row.closed_by_id
                        else ""
                    ),
                    "closed_at": row.closed_at.isoformat() if row.closed_at else "",
                }
                for row in AccountingPeriod.objects.all()
            ]
        )

    @transaction.atomic
    def post(self, request):
        action = str(request.data.get("action", "")).strip()
        if action in ("close", "reopen"):
            period_id = integer_value(request.data.get("period_id"), "period_id")
            period = AccountingPeriod.objects.select_for_update().filter(
                pk=period_id
            ).first()
            if not period:
                raise ValidationError({"period_id": "Accounting period not found."})
            if action == "close":
                period.status = AccountingPeriod.Status.CLOSED
                period.closed_by = request.user
                period.closed_at = timezone.now()
            else:
                period.status = AccountingPeriod.Status.OPEN
                period.closed_by = None
                period.closed_at = None
            period.save(
                update_fields=("status", "closed_by", "closed_at")
            )
            return Response(
                {
                    "id": period.pk,
                    "status": period.status,
                }
            )
        name = str(request.data.get("name", "")).strip()
        start = parse_date_or_today(
            request.data.get("start_date"),
            "start_date",
        )
        end = parse_date_or_today(
            request.data.get("end_date"),
            "end_date",
        )
        if start >= end:
            raise ValidationError({"end_date": "End date must be after start date."})
        period = AccountingPeriod.objects.create(
            name=name or f"{start:%Y-%m}",
            start_date=start,
            end_date=end,
        )
        return Response(
            {
                "id": period.pk,
                "name": period.name,
                "start_date": period.start_date.isoformat(),
                "end_date": period.end_date.isoformat(),
                "status": period.status,
            },
            status=201,
        )


class FinanceEmployees(FinanceAPIView):
    required_roles = PAYROLL_MANAGER_ROLES

    def get(self, request):
        can_view_pay = user_has_page_access(request.user, ("payroll",))
        employees = []
        for row in FinanceEmployee.objects.select_related("department").all():
            employee = {
                "id": row.pk,
                "name": row.name,
                "employee_number": row.employee_number,
                "phone": row.phone,
                "email": row.email,
                "department": row.department.name if row.department_id else "",
                "scheduled_weekdays": row.scheduled_weekdays,
                "is_active": row.is_active,
            }
            if can_view_pay:
                employee.update(
                    {
                        "basic_salary_ugx": str(row.basic_salary_ugx),
                        "pay_basis": row.pay_basis,
                        "daily_rate_ugx": str(row.daily_rate_ugx),
                    }
                )
            employees.append(employee)
        return Response(employees)

    def post(self, request):
        raise MethodNotAllowed(
            "POST",
            detail="Create and update employees in Staff Management.",
        )


class FinanceDepreciation(FinanceAPIView):
    @transaction.atomic
    def post(self, request, pk):
        asset = FixedBusinessAsset.objects.select_for_update().filter(
            pk=pk,
            is_active=True,
        ).first()
        if not asset:
            raise ValidationError({"detail": "Fixed asset not found."})
        if asset.depreciation_method == FixedBusinessAsset.DepreciationMethod.NONE:
            raise ValidationError({"detail": "This asset is configured with no depreciation."})
        depreciation_date = parse_date_or_today(
            request.data.get("depreciation_date"),
            "depreciation_date",
        )
        period_for_date(depreciation_date)
        monthly = (
            asset.acquisition_value_ugx
            - asset.salvage_value_ugx
        ) / Decimal(asset.useful_life_months)
        remaining = asset.book_value_ugx(depreciation_date) - asset.salvage_value_ugx
        amount = min(monthly, remaining)
        amount = amount.quantize(CENT)
        if amount <= ZERO:
            raise ValidationError({"detail": "The asset has reached its salvage value."})
        existing = FixedAssetDepreciation.objects.filter(
            asset=asset,
            depreciation_date=depreciation_date,
        ).first()
        if existing:
            return Response(
                {"id": existing.pk, "amount_ugx": str(existing.amount_ugx)}
            )
        entry = create_journal_entry(
            source_type="fixed_asset_depreciation",
            source_id=asset.pk * 10000
            + depreciation_date.year * 100
            + depreciation_date.month,
            entry_date=depreciation_date,
            memo=f"Depreciation: {asset.name}",
            actor=request.user,
            entries=[
                (
                    asset.depreciation_expense_account,
                    amount,
                    ZERO,
                    "Depreciation expense",
                ),
                (
                    asset.accumulated_depreciation_account,
                    ZERO,
                    amount,
                    "Accumulated depreciation",
                ),
            ],
        )
        row = FixedAssetDepreciation.objects.create(
            asset=asset,
            depreciation_date=depreciation_date,
            amount_ugx=amount,
            journal_entry=entry,
            created_by=request.user,
        )
        return Response(
            {
                "id": row.pk,
                "amount_ugx": str(row.amount_ugx),
                "book_value_ugx": str(asset.book_value_ugx(depreciation_date)),
                "journal_reference": entry.reference,
            },
            status=201,
        )


class FinanceLiabilityPayment(FinanceAPIView):
    @transaction.atomic
    def post(self, request, pk):
        liability = BusinessLiability.objects.select_for_update().filter(
            pk=pk,
            is_active=True,
        ).first()
        if not liability:
            raise ValidationError({"detail": "Liability not found."})
        amount = decimal_value(
            request.data.get("amount_ugx"),
            "amount_ugx",
            Decimal("0.01"),
        )
        if amount > liability.outstanding_ugx():
            raise ValidationError(
                {"amount_ugx": "Payment exceeds the outstanding liability."}
            )
        cash_account_id = integer_value(
            request.data.get("cash_account_id"),
            "cash_account_id",
        )
        cash_account = CashFinanceAccount.objects.filter(
            pk=cash_account_id,
            is_active=True,
        ).first()
        if not cash_account:
            raise ValidationError({"cash_account_id": "Choose an active financial account."})
        principal = decimal_value(
            request.data.get("principal_ugx", amount),
            "principal_ugx",
        )
        interest = decimal_value(
            request.data.get("interest_ugx", "0"),
            "interest_ugx",
        )
        if principal + interest != amount:
            raise ValidationError(
                {"amount_ugx": "Principal plus interest must equal the payment amount."}
            )
        payment_date = parse_date_or_today(
            request.data.get("payment_date"),
            "payment_date",
        )
        period_for_date(payment_date)
        settings_obj = PurchasingSettings.objects.filter(pk=1).first()
        expense_account = settings_obj.expense_account if settings_obj else cash_account.finance_account
        entry = create_journal_entry(
            source_type="liability_payment",
            source_id=liability.pk * 1000000
            + payment_date.toordinal() * 100
            + LiabilityPayment.objects.filter(liability=liability).count()
            + 1,
            entry_date=payment_date,
            memo=f"Payment for liability {liability.reference}",
            actor=request.user,
            entries=[
                (liability.liability_account, principal, ZERO, "Liability principal"),
                (
                    expense_account,
                    interest,
                    ZERO,
                    "Loan interest",
                ),
                (
                    cash_account.finance_account,
                    ZERO,
                    amount,
                    "Liability payment",
                ),
            ],
        )
        row = LiabilityPayment.objects.create(
            liability=liability,
            payment_date=payment_date,
            amount_ugx=amount,
            principal_ugx=principal,
            interest_ugx=interest,
            cash_account=cash_account,
            journal_entry=entry,
            created_by=request.user,
        )
        record_cash_finance_transaction(
            account=cash_account,
            transaction_type=CashFinanceTransaction.TransactionType.PAYMENT,
            idempotency_key=f"liability-payment:{row.pk}",
            transaction_date=payment_date,
            description=f"Payment for liability {liability.reference}",
            amount=amount,
            actor=request.user,
            related_party=liability.lender_or_payee,
            journal_entry=entry,
        )
        return Response(
            {
                "id": row.pk,
                "amount_ugx": str(row.amount_ugx),
                "outstanding_ugx": str(liability.outstanding_ugx()),
                "journal_reference": entry.reference,
            },
            status=201,
        )


class FinanceReports(FinanceAPIView):
    def get(self, request):
        report = str(request.query_params.get("report", "overview")).strip()
        start = parse_date_or_today(request.query_params.get("start"), "start")
        end = parse_date_or_today(request.query_params.get("end"), "end")
        if start > end:
            raise ValidationError({"start": "Start date must be before end date."})

        if report == "trial_balance":
            rows = []
            for account in FinanceAccount.objects.filter(is_active=True).order_by("code"):
                lines = JournalLine.objects.filter(
                    account=account,
                    entry__entry_date__range=(start, end),
                ).aggregate(
                    debit=Sum("debit_ugx"),
                    credit=Sum("credit_ugx"),
                )
                debit = Decimal(lines["debit"] or 0)
                credit = Decimal(lines["credit"] or 0)
                if debit or credit:
                    rows.append(
                        {
                            "code": account.code,
                            "account": account.name,
                            "type": account.account_type,
                            "debit": str(debit),
                            "credit": str(credit),
                            "balance": str(
                                debit - credit
                                if account.account_type in ("asset", "expense")
                                else credit - debit
                            ),
                        }
                    )
            return Response(
                {
                    "report": report,
                    "period": {"start": start.isoformat(), "end": end.isoformat()},
                    "rows": rows,
                    "total_debit": str(sum((Decimal(row["debit"]) for row in rows), ZERO)),
                    "total_credit": str(sum((Decimal(row["credit"]) for row in rows), ZERO)),
                }
            )

        if report in ("profit_loss", "income_expense"):
            rows = []
            for account in FinanceAccount.objects.filter(
                account_type__in=("income", "expense"),
                is_active=True,
            ).order_by("account_type", "code"):
                lines = JournalLine.objects.filter(
                    account=account,
                    entry__entry_date__range=(start, end),
                ).aggregate(
                    debit=Sum("debit_ugx"),
                    credit=Sum("credit_ugx"),
                )
                debit = Decimal(lines["debit"] or 0)
                credit = Decimal(lines["credit"] or 0)
                amount = credit - debit if account.account_type == "income" else debit - credit
                if amount:
                    rows.append(
                        {
                            "code": account.code,
                            "account": account.name,
                            "type": account.account_type,
                            "amount": str(amount),
                        }
                    )
            revenue = sum(
                (
                    Decimal(row["amount"])
                    for row in rows
                    if row["type"] == "income"
                ),
                ZERO,
            )
            expenses = sum(
                (
                    Decimal(row["amount"])
                    for row in rows
                    if row["type"] == "expense"
                ),
                ZERO,
            )
            return Response(
                {
                    "report": report,
                    "period": {"start": start.isoformat(), "end": end.isoformat()},
                    "rows": rows,
                    "revenue": str(revenue),
                    "expenses": str(expenses),
                    "net_profit": str(revenue - expenses),
                }
            )

        if report == "general_ledger":
            rows = []
            for line in JournalLine.objects.filter(
                entry__entry_date__range=(start, end)
            ).select_related("entry", "account").order_by("entry__entry_date", "entry_id", "id"):
                rows.append(
                    {
                        "date": line.entry.entry_date.isoformat(),
                        "reference": line.entry.reference,
                        "source_type": line.entry.source_type,
                        "source_id": line.entry.source_id,
                        "account_code": line.account.code,
                        "account": line.account.name,
                        "description": line.description,
                        "debit": str(line.debit_ugx),
                        "credit": str(line.credit_ugx),
                    }
                )
            return Response(
                {
                    "report": report,
                    "period": {"start": start.isoformat(), "end": end.isoformat()},
                    "rows": rows,
                }
            )

        if report in ("balance_sheet", "cash_flow", "accounts_receivable", "accounts_payable"):
            overview_response = FinanceOverview().get(request)
            overview = overview_response.data
            return Response(
                {
                    "report": report,
                    "period": {"start": start.isoformat(), "end": end.isoformat()},
                    "cards": overview["cards"],
                    "rows": [],
                }
            )

        return Response(
            {
                "report": report,
                "period": {"start": start.isoformat(), "end": end.isoformat()},
                "rows": [],
            }
        )
