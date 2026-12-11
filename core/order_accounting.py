from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import Order, Payment


def post_farm_sale_on_fulfillment(order, actor):
    if order.order_type != Order.OrderType.FARM_SALE:
        return None

    from purchasing.models import JournalEntry
    from purchasing.services import create_journal_entry, purchasing_settings

    settings = purchasing_settings()
    if not settings.accounts_receivable_account_id:
        raise ValidationError(
            {"accounting": "Configure an accounts receivable account before fulfilling farm sales."}
        )
    if not settings.sales_revenue_account_id:
        raise ValidationError(
            {"accounting": "Configure a sales revenue account before fulfilling farm sales."}
        )
    if order.total_ugx <= 0:
        raise ValidationError(
            {"accounting": "A farm sale must have a positive total before fulfillment."}
        )

    return create_journal_entry(
        source_type=JournalEntry.SourceType.FARM_SALE,
        source_id=order.pk,
        entry_date=order.order_date,
        memo=f"Farm sale {order.number}",
        actor=actor,
        entries=[
            (
                settings.accounts_receivable_account,
                order.total_ugx,
                0,
                "Farm sale receivable",
            ),
            (
                settings.sales_revenue_account,
                0,
                order.total_ugx,
                "Farm sale revenue",
            ),
        ],
    )


def post_farm_sale_payment(payment, actor):
    order = payment.order
    if not order or order.order_type != Order.OrderType.FARM_SALE:
        return None

    from purchasing.models import JournalEntry
    from purchasing.services import (
        cash_finance_account_for_payment_method,
        create_journal_entry,
        purchasing_settings,
    )

    settings = purchasing_settings()
    if not settings.accounts_receivable_account_id:
        raise ValidationError(
            {"accounting": "Configure an accounts receivable account before recording farm payments."}
        )
    cash_account = cash_finance_account_for_payment_method(
        payment.method
    ).finance_account
    return create_journal_entry(
        source_type=JournalEntry.SourceType.FARM_SALE_PAYMENT,
        source_id=payment.pk,
        entry_date=timezone.localdate(),
        memo=f"Payment received for farm sale {order.number}",
        actor=actor,
        entries=[
            (
                cash_account,
                payment.amount_ugx,
                0,
                "Farm sale payment received",
            ),
            (
                settings.accounts_receivable_account,
                0,
                payment.amount_ugx,
                "Farm sale receivable settled",
            ),
        ],
    )
