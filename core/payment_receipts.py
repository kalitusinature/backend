import hashlib
import secrets
import uuid

from django.conf import settings
from django.db.models import Sum
from django.utils import timezone

from .document_pdf import DocumentPDFLine, build_document_pdf, format_document_date
from .models import Order, Payment, PaymentReceipt


def _money(amount: int) -> str:
    return f"UGX {amount:,}"


def payment_totals(payment: Payment) -> tuple[int, int, int]:
    if payment.order_id:
        target = payment.order
        due = target.total_ugx
    else:
        target = payment.reservation
        due = target.total_due_ugx
    paid = (
        target.payments.filter(status=Payment.Status.VERIFIED).aggregate(
            total=Sum("amount_ugx")
        )["total"]
        or 0
    )
    return due, paid, max(due - paid, 0)


def _build_pdf(
    payment: Payment,
    receipt_number: str,
    verification_token: str,
    due: int,
    paid: int,
    balance: int,
) -> bytes:
    target = payment.order or payment.reservation
    verified_at = timezone.localtime(payment.verified_at)
    reference = payment.order.number if payment.order_id else payment.reservation.reference
    payment_type = "Order" if payment.order_id else "Reservation"
    is_external_order = (
        payment.order_id
        and payment.order.order_type == Order.OrderType.EXTERNAL_BUSINESS
    )

    if payment.order_id:
        order = payment.order
        customer_name = (
            order.contact_person if is_external_order and order.contact_person else order.guest_name
        )
        company_name = order.business_name if is_external_order else ""
        service = (
            "Counter sale"
            if order.location.strip().casefold() == "counter"
            else order.get_order_type_display()
        )
        location = order.location or "Fort Portal"
        items = [
            DocumentPDFLine(
                description=item.product_name,
                quantity=str(item.quantity),
                unit_cost_ugx=item.unit_price_ugx,
                line_total_ugx=item.line_total_ugx,
            )
            for item in order.items.all()
        ]
        date_label = format_document_date(verified_at.date())
    else:
        reservation = payment.reservation
        nights = (reservation.check_out - reservation.check_in).days
        customer_name = reservation.guest_name
        company_name = ""
        service = reservation.lodge.name
        location = "Fort Portal"
        date_label = (
            f"{format_document_date(reservation.check_in)} - "
            f"{format_document_date(reservation.check_out)}"
        )
        guest_details = (
            f"{nights} nights, {reservation.adults} adults, "
            f"{reservation.children} children"
        )
        items = [
            DocumentPDFLine(
                description=f"Accommodation - {reservation.lodge.name} ({guest_details})",
                quantity="1",
                unit_cost_ugx=due,
                line_total_ugx=due,
            )
        ]

    payment_status = "Paid in full" if balance == 0 else "Partially paid"
    receipt_details = [
        ("PAYMENT DATE", verified_at.strftime("%d %B %Y, %H:%M")),
        ("PAYMENT METHOD", payment.get_method_display()),
        ("THIS PAYMENT", _money(payment.amount_ugx)),
        ("TRANSACTION REFERENCE", payment.transaction_reference),
        (f"{payment_type.upper()} REFERENCE", reference),
        ("PAYMENT STATUS", payment_status),
    ]

    return build_document_pdf(
        number=receipt_number,
        document_type="receipt",
        customer_name=customer_name,
        company_name=company_name,
        location=location,
        phone=target.phone,
        email=target.email,
        service=service,
        date_label=date_label,
        due_date=None,
        items=items,
        total_ugx=due,
        amount_paid_ugx=paid,
        receipt_details=receipt_details,
        verification_url=(
            f"{settings.RECEIPT_VERIFY_BASE_URL.rstrip('/')}/{verification_token}/"
        ),
    )


def create_payment_receipt(payment: Payment) -> PaymentReceipt:
    if payment.status != Payment.Status.VERIFIED:
        raise ValueError("A receipt can only be created for a verified payment.")
    verification_token = secrets.token_urlsafe(32)
    due, paid, balance = payment_totals(payment)
    receipt = PaymentReceipt.objects.create(
        payment=payment,
        number=f"KR-RCPT-{uuid.uuid4().hex[:12].upper()}",
        verification_token_digest=hashlib.sha256(
            verification_token.encode("utf-8")
        ).hexdigest(),
        total_due_ugx=due,
        paid_to_date_ugx=paid,
        balance_ugx=balance,
        pdf_data=b"",
    )
    receipt.pdf_data = _build_pdf(
        payment,
        receipt.number,
        verification_token,
        due,
        paid,
        balance,
    )
    receipt.save(update_fields=["pdf_data"])
    return receipt


def find_verified_receipt(token: str) -> PaymentReceipt | None:
    token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return (
        PaymentReceipt.objects.select_related("payment", "payment__order", "payment__reservation")
        .filter(
            verification_token_digest=token_digest,
            payment__status=Payment.Status.VERIFIED,
        )
        .first()
    )
