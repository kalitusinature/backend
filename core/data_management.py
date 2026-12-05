from django.db import transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from purchasing.models import (
    CashFinanceTransaction,
    InventoryStockMovement,
    JournalEntry,
    StockDeduction,
)

from .models import (
    CustomerReview,
    LodgeReservation,
    Order,
    OrderItem,
    Payment,
    PaymentReceipt,
    SalesDocument,
)
from .settings_audit import record_settings_change
from .staff_api_views import StaffApiMixin


PURGE_CONFIRMATION = "DELETE ALL TRANSACTION DATA"


class TransactionDataPurgeSerializer(serializers.Serializer):
    confirmation = serializers.CharField(
        allow_blank=False,
        trim_whitespace=False,
    )

    def validate_confirmation(self, value):
        if value != PURGE_CONFIRMATION:
            raise ValidationError(
                f"Type {PURGE_CONFIRMATION} exactly to confirm this action."
            )
        return value


def transactional_data_summary():
    return {
        "orders": Order.objects.count(),
        "reservations": LodgeReservation.objects.count(),
        "payments": Payment.objects.count(),
        "payment_receipts": PaymentReceipt.objects.count(),
        "order_items": OrderItem.objects.count(),
        "customer_reviews": CustomerReview.objects.filter(
            Q(order__isnull=False) | Q(reservation__isnull=False)
        ).count(),
        "stock_deduction_records": StockDeduction.objects.count(),
        "linked_sales_documents": SalesDocument.objects.filter(
            Q(external_order__isnull=False) | Q(reservation__isnull=False)
        ).count(),
        "inventory_movements_preserved": InventoryStockMovement.objects.count(),
        "journal_entries_preserved": JournalEntry.objects.count(),
        "cash_transactions_preserved": CashFinanceTransaction.objects.count(),
    }


class StaffTransactionDataManagement(StaffApiMixin, APIView):
    def get(self, request):
        return Response(transactional_data_summary())

    def post(self, request):
        serializer = TransactionDataPurgeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            with transaction.atomic():
                counts = transactional_data_summary()
                SalesDocument.objects.filter(
                    external_order__isnull=False
                ).update(external_order=None)
                PaymentReceipt.objects.all().delete()
                Payment.objects.all().delete()
                StockDeduction.objects.all().delete()
                Order.objects.all().delete()
                LodgeReservation.objects.all().delete()
                record_settings_change(
                    request.user,
                    "data",
                    "transactional_data",
                    "orders_and_reservations",
                    {"purged_records": {"old": None, "new": counts}},
                    source="data_management_purge",
                )
        except ProtectedError:
            return Response(
                {
                    "detail": (
                        "Some records are protected by linked business data. "
                        "No records were deleted."
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )

        return Response(
            {
                "deleted": {
                    "orders": counts["orders"],
                    "reservations": counts["reservations"],
                    "payments": counts["payments"],
                    "payment_receipts": counts["payment_receipts"],
                    "order_items": counts["order_items"],
                    "customer_reviews": counts["customer_reviews"],
                    "stock_deduction_records": counts["stock_deduction_records"],
                },
                "preserved": {
                    "sales_documents": counts["linked_sales_documents"],
                    "inventory_movements": counts["inventory_movements_preserved"],
                    "journal_entries": counts["journal_entries_preserved"],
                    "cash_transactions": counts["cash_transactions_preserved"],
                },
            }
        )
