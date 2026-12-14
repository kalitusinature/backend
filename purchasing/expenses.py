from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from core.authentication import StaffTokenAuthentication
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
from .finance import decimal_value, integer_value, parse_date_or_today, period_for_date
from .models import (
    FinanceAccount,
    FinanceExpenseCategory,
    JournalEntry,
    ManualFinanceTransaction,
    StaffExpenseRequest,
)
from .permissions import MANAGER
from .services import audit, create_journal_entry, purchasing_settings


def can_review_staff_expenses(user):
    return user.is_superuser or user.groups.filter(
        name__in=(MANAGER, "Manager")
    ).exists()


def expense_request_payload(row, viewer):
    finance_transaction = row.finance_transaction
    journal_entry = finance_transaction.journal_entry if finance_transaction else None
    return {
        "id": row.pk,
        "reference": row.reference,
        "category_id": row.category_id,
        "category": row.category.name,
        "expense_date": row.expense_date.isoformat(),
        "description": row.description,
        "amount_ugx": str(row.amount_ugx),
        "receipt_url": row.receipt_url,
        "status": row.status,
        "submitted_by": row.created_by.get_full_name() or row.created_by.get_username(),
        "is_mine": row.created_by_id == viewer.pk,
        "submitted_at": row.created_at.isoformat(),
        "reviewed_by": (
            row.reviewed_by.get_full_name() or row.reviewed_by.get_username()
            if row.reviewed_by_id
            else ""
        ),
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else "",
        "review_notes": row.review_notes,
        "journal_reference": journal_entry.reference if journal_entry else "",
        "finance_reference": finance_transaction.reference if finance_transaction else "",
    }


class StaffExpensePermission(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated or not user.is_staff:
            return False
        if StaffProfile.objects.filter(user=user, must_change_password=True).exists():
            return False
        pages = page_access_for_request(request)
        if pages is not None:
            return user_has_page_access(user, pages)
        return True


class StaffExpenseRequests(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffExpensePermission,)
    parser_classes = (JSONParser, FormParser, MultiPartParser)

    def get(self, request):
        can_review = can_review_staff_expenses(request.user)
        requests = StaffExpenseRequest.objects.select_related(
            "category",
            "created_by",
            "reviewed_by",
            "finance_transaction__journal_entry",
        )
        if not can_review:
            requests = requests.filter(created_by=request.user)

        categories = FinanceExpenseCategory.objects.filter(
            is_active=True,
            account__is_active=True,
            account__account_type=FinanceAccount.AccountType.EXPENSE,
        ).order_by("name")
        return Response(
            {
                "can_review": can_review,
                "categories": [
                    {"id": row.pk, "name": row.name}
                    for row in categories
                ],
                "requests": [
                    expense_request_payload(row, request.user)
                    for row in requests[:500]
                ],
            }
        )

    def post(self, request):
        category_id = integer_value(request.data.get("category_id"), "category_id")
        category = FinanceExpenseCategory.objects.select_related("account").filter(
            pk=category_id,
            is_active=True,
            account__is_active=True,
            account__account_type=FinanceAccount.AccountType.EXPENSE,
        ).first()
        if not category:
            raise ValidationError({"category_id": "Choose an active expense category."})

        description = str(request.data.get("description", "")).strip()
        if not description:
            raise ValidationError({"description": "Description is required."})
        if len(description) > 240:
            raise ValidationError({"description": "Description cannot exceed 240 characters."})

        amount = decimal_value(
            request.data.get("amount_ugx"),
            "amount_ugx",
            minimum=Decimal("0.01"),
            maximum=Decimal("999999999999.99"),
        )
        expense_date = parse_date_or_today(
            request.data.get("expense_date"),
            "expense_date",
        )

        receipt_url = ""
        receipt = request.FILES.get("receipt")
        if receipt:
            receipt = ImageFileField().run_validation(receipt)
            upload = _upload_cloudinary_image(
                receipt,
                _new_image_public_id("staff_expenses"),
            )
            receipt_url = upload["secure_url"]

        row = StaffExpenseRequest.objects.create(
            category=category,
            expense_date=expense_date,
            description=description,
            amount_ugx=amount,
            receipt_url=receipt_url,
            created_by=request.user,
        )
        audit(
            request.user,
            "staff_expense_request",
            row.pk,
            "submitted",
            {"reference": row.reference, "amount_ugx": str(row.amount_ugx)},
        )
        row = StaffExpenseRequest.objects.select_related(
            "category", "created_by", "reviewed_by"
        ).get(pk=row.pk)
        return Response(
            expense_request_payload(row, request.user),
            status=201,
        )


class StaffExpenseRequestDecision(APIView):
    authentication_classes = (StaffTokenAuthentication,)
    permission_classes = (StaffExpensePermission,)

    @transaction.atomic
    def post(self, request, pk):
        if not can_review_staff_expenses(request.user):
            raise PermissionDenied("Only an Admin or Manager can review expenses.")

        row = StaffExpenseRequest.objects.select_for_update().select_related(
            "category__account",
            "category__department",
            "created_by",
        ).filter(pk=pk).first()
        if not row:
            raise ValidationError({"detail": "Expense request not found."})
        if row.created_by_id == request.user.pk:
            raise PermissionDenied("You cannot approve or reject your own expense.")
        if row.status != StaffExpenseRequest.Status.PENDING:
            raise ValidationError({"detail": "This expense request has already been reviewed."})

        decision = str(request.data.get("decision", "")).strip()
        if decision not in (
            StaffExpenseRequest.Status.APPROVED,
            StaffExpenseRequest.Status.REJECTED,
        ):
            raise ValidationError({"decision": "Choose approved or rejected."})
        notes = str(request.data.get("notes", "")).strip()
        if len(notes) > 2000:
            raise ValidationError({"notes": "Review notes cannot exceed 2000 characters."})

        if decision == StaffExpenseRequest.Status.APPROVED:
            if not row.category.account.is_active or (
                row.category.account.account_type != FinanceAccount.AccountType.EXPENSE
            ):
                raise ValidationError(
                    {"detail": "The expense category account is no longer available for posting."}
                )
            period_for_date(row.expense_date)
            settings = purchasing_settings()
            payable_account = settings.payable_account
            if (
                not payable_account.is_active
                or payable_account.account_type != FinanceAccount.AccountType.LIABILITY
            ):
                raise ValidationError(
                    {"detail": "The configured Accounts Payable account is not available."}
                )

            finance_transaction = ManualFinanceTransaction.objects.create(
                idempotency_key=f"staff-expense:{row.pk}",
                transaction_date=row.expense_date,
                description=row.description,
                category=row.category.name[:64],
                amount_ugx=row.amount_ugx,
                payment_method="payable",
                department=row.category.department,
                debit_account=row.category.account,
                credit_account=payable_account,
                related_party=row.created_by.get_full_name()
                or row.created_by.get_username(),
                attachment_url=row.receipt_url,
                status=ManualFinanceTransaction.Status.POSTED,
                created_by=row.created_by,
                approved_by=request.user,
                posted_at=timezone.now(),
            )
            journal_entry = create_journal_entry(
                source_type=JournalEntry.SourceType.MANUAL_TRANSACTION,
                source_id=finance_transaction.pk,
                entry_date=row.expense_date,
                memo=f"Staff expense {row.reference}: {row.description}",
                actor=request.user,
                entries=[
                    (
                        row.category.account,
                        row.amount_ugx,
                        0,
                        row.description,
                    ),
                    (
                        payable_account,
                        0,
                        row.amount_ugx,
                        f"Expense payable to {finance_transaction.related_party}",
                    ),
                ],
            )
            finance_transaction.journal_entry = journal_entry
            finance_transaction.save(update_fields=("journal_entry",))
            row.finance_transaction = finance_transaction

        row.status = decision
        row.reviewed_by = request.user
        row.reviewed_at = timezone.now()
        row.review_notes = notes
        row.save(
            update_fields=(
                "status",
                "reviewed_by",
                "reviewed_at",
                "review_notes",
                "finance_transaction",
                "updated_at",
            )
        )
        audit(
            request.user,
            "staff_expense_request",
            row.pk,
            decision,
            {"reference": row.reference, "notes": notes},
        )
        row = StaffExpenseRequest.objects.select_related(
            "category",
            "created_by",
            "reviewed_by",
            "finance_transaction__journal_entry",
        ).get(pk=row.pk)
        return Response(expense_request_payload(row, request.user))
