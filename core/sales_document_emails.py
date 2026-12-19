import logging
from datetime import date, timedelta
from html import escape as escape_html
from xml.sax.saxutils import escape

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from reportlab.platypus.doctemplate import LayoutError

from .document_pdf import DocumentPDFLine, build_document_pdf, format_document_date
from .email_notifications import _email_layout, _send_email
from .models import (
    LodgeReservation,
    Payment,
    ResortConfiguration,
    SalesDocument,
    SalesDocumentLine,
)

logger = logging.getLogger(__name__)

COTTAGE_INVOICE_EMAIL_STALE_AFTER = timedelta(minutes=5)

RESORT_PHONE_NUMBERS = "0200907407 / 0393101675"


def _format_date(value: date | None) -> str:
    return value.strftime("%d %B %Y") if value else "Not specified"


def _money(amount: int) -> str:
    return f"UGX {amount:,}"


def _sales_line_quantity(item: SalesDocumentLine) -> str:
    if item.charge_mode == SalesDocumentLine.ChargeMode.ONE_TIME:
        return "One-time"
    if item.charge_mode == SalesDocumentLine.ChargeMode.DAYS_NIGHTS:
        unit = "night" if item.quantity == 1 else "nights"
        return f"{item.quantity} {unit}"
    return str(item.quantity)


def _invoice_pdf(document: SalesDocument) -> bytes:
    booking = document.booking_details or {}
    vehicles = booking.get("vehicles", [])
    booking_details = []
    if document.category == SalesDocument.Category.OTHERS:
        if booking.get("service_category"):
            booking_details.append(
                ("BOOKING TYPE", str(booking["service_category"]))
            )
        if booking.get("number_of_people") not in (None, ""):
            booking_details.append(("PEOPLE", str(booking["number_of_people"])))
        if booking.get("responsible_person_name"):
            booking_details.append(
                ("RESPONSIBLE PERSON", str(booking["responsible_person_name"]))
            )
        if isinstance(vehicles, list):
            for index, vehicle in enumerate(vehicles, 1):
                if not isinstance(vehicle, dict):
                    continue
                vehicle_label = vehicle.get("registration_number") or f"Vehicle {index}"
                tent_count = vehicle.get("rooftop_tents", 0)
                tent_label = (
                    f"{tent_count} rooftop tent(s)"
                    if vehicle.get("has_rooftop_tent")
                    else "No rooftop tent"
                )
                booking_details.append(
                    (f"VEHICLE {index}", f"{vehicle_label} · {tent_label}")
                )
        elif booking.get("vehicles") not in (None, ""):
            booking_details.append(
                ("4X4 VEHICLES", str(booking["vehicles"]))
            )
        if booking.get("rooftop_tents") not in (None, ""):
            booking_details.append(
                ("ROOFTOP TENTS", str(booking["rooftop_tents"]))
            )
        if booking.get("equipment"):
            booking_details.append(("EQUIPMENT / SERVICES", str(booking["equipment"])))
        if booking.get("special_instructions"):
            booking_details.append(
                ("SPECIAL INSTRUCTIONS", str(booking["special_instructions"]))
            )
        if booking.get("payment_received_date"):
            booking_details.append(
                ("PAYMENT RECEIVED DATE", str(booking["payment_received_date"]))
            )
        if booking.get("payment_reference"):
            booking_details.append(
                ("PAYMENT REFERENCE", str(booking["payment_reference"]))
            )
    date_label = (
        f"{format_document_date(document.start_date)} – "
        f"{format_document_date(document.end_date)}"
        if document.start_date and document.end_date
        else format_document_date(document.document_date)
    )
    return build_document_pdf(
        number=document.number,
        document_type=document.document_type,
        customer_name=document.customer_name or "Walk-in customer",
        company_name=document.company_name,
        location=document.location or "—",
        phone=document.customer_phone or "—",
        email=document.customer_email,
        service=document.service or "—",
        date_label=date_label,
        due_date=document.due_date,
        items=[
            DocumentPDFLine(
                description=item.description,
                quantity=_sales_line_quantity(item),
                unit_cost_ugx=item.unit_cost_ugx,
                line_total_ugx=item.line_total_ugx,
            )
            for item in document.items.all()
        ],
        total_ugx=document.total_ugx,
        amount_paid_ugx=document.amount_paid_ugx,
        note=document.note,
        receipt_details=booking_details,
        show_booking_dates=document.category == SalesDocument.Category.OTHERS,
        arrival_date=document.start_date,
        departure_date=document.end_date,
    )


def _invoice_email_content(document: SalesDocument) -> tuple[str, str, str]:
    reservation = document.reservation
    name = document.customer_name or "Guest"
    lodge_name = document.lodge.name if document.lodge_id else document.service
    nights = (
        (document.end_date - document.start_date).days
        if document.start_date and document.end_date
        else 0
    )
    guests = (
        str(reservation.adults + reservation.children)
        if reservation
        else "Not specified"
    )
    booking = document.booking_details or {}
    if document.category == SalesDocument.Category.OTHERS and booking.get("number_of_people"):
        guests = str(booking["number_of_people"])
    balance = max(document.total_ugx - document.amount_paid_ugx, 0)
    due_date = _format_date(document.due_date)
    if document.category == SalesDocument.Category.OTHERS:
        if booking.get("service_category"):
            details.append(("Booking type", str(booking["service_category"])))
        subject = f"Booking Confirmation – Kalitusi Nature Resort | {document.number}"
    else:
        subject = "Your Reservation Invoice | Kalitusi Nature Resort"
    details = [
        ("Invoice Number", document.number),
        (
            "Service",
            document.service or lodge_name or "Camping / Other Activity",
        ),
        ("Start / Check-in", _format_date(document.start_date)),
        ("End / Check-out", _format_date(document.end_date)),
        ("Duration", f"{nights} {'Night/Day' if nights == 1 else 'Nights/Days'}" if nights else "Not specified"),
        ("Number of Guests", guests),
    ]
    if document.category == SalesDocument.Category.OTHERS:
        if booking.get("responsible_person_name"):
            details.append(("Responsible Person", str(booking["responsible_person_name"])))
        vehicles = booking.get("vehicles", [])
        if isinstance(vehicles, list):
            for index, vehicle in enumerate(vehicles, 1):
                if not isinstance(vehicle, dict):
                    continue
                identifier = vehicle.get("registration_number") or f"Vehicle {index}"
                tent_count = vehicle.get("rooftop_tents", 0)
                tents = (
                    f"{tent_count} rooftop tent(s)"
                    if vehicle.get("has_rooftop_tent")
                    else "No rooftop tent"
                )
                details.append((f"Vehicle {index}", f"{identifier} · {tents}"))
        elif vehicles not in (None, ""):
            details.append(("Number of 4x4 Vehicles", str(vehicles)))
        if booking.get("rooftop_tents") not in (None, ""):
            details.append(("Rooftop Tents", str(booking["rooftop_tents"])))
        if booking.get("equipment"):
            details.append(("Camping Equipment / Services", str(booking["equipment"])))
        if booking.get("special_instructions"):
            details.append(("Special instructions", str(booking["special_instructions"])))
        if booking.get("payment_received_date"):
            details.append(("Payment received date", str(booking["payment_received_date"])))
        if booking.get("payment_reference"):
            details.append(("Payment reference", str(booking["payment_reference"])))
    detail_rows = "".join(
        '<tr><td style="padding:8px;border-bottom:1px solid #e6ece8;">'
        f"<strong>{escape(label)}</strong></td>"
        '<td style="padding:8px;border-bottom:1px solid #e6ece8;">'
        f"{escape(value)}</td></tr>"
        for label, value in details
    )
    items = list(document.items.all())
    item_rows = "".join(
        "<tr>"
        '<td style="padding:8px;border-bottom:1px solid #e6ece8;">'
        f"{escape(item.description)}</td>"
        f'<td align="right" style="padding:8px;border-bottom:1px solid #e6ece8;">{escape(_sales_line_quantity(item))}</td>'
        f'<td align="right" style="padding:8px;border-bottom:1px solid #e6ece8;">{escape(_money(item.unit_cost_ugx))}</td>'
        f'<td align="right" style="padding:8px;border-bottom:1px solid #e6ece8;">{escape(_money(item.line_total_ugx))}</td>'
        "</tr>"
        for item in items
    )
    if not item_rows:
        item_rows = (
            '<tr><td colspan="4" style="padding:8px;">'
            "No itemized charges provided.</td></tr>"
        )
    configuration = ResortConfiguration.objects.filter(pk=1).first()
    resort_phone = RESORT_PHONE_NUMBERS
    website = (
        configuration.website
        if configuration and configuration.website
        else "https://www.kalitusi.com"
    )
    item_lines = "\n".join(
        f"{item.description} | {_sales_line_quantity(item)} | "
        f"{_money(item.unit_cost_ugx)} | {_money(item.line_total_ugx)}"
        for item in items
    ) or "No itemized charges provided."
    message = (
        f"Dear {name},\n\n"
        "Warm greetings from Kalitusi Nature Resort!\n\n"
        "Thank you for choosing us for your stay. We are delighted to have "
        "you as our guest.\n\n"
        "Your cottage reservation invoice has been successfully generated. "
        "Please find the attached PDF invoice for your records and payment.\n\n"
        "RESERVATION DETAILS\n"
        "Description | Details\n"
        + "\n".join(f"{label} | {value}" for label, value in details)
        + "\n\nITEMIZED CHARGES\n"
        "Description | Quantity | Unit Price | Amount\n"
        + item_lines
        + "\n\nPAYMENT SUMMARY\n"
        + f"Total Invoice Amount: {_money(document.total_ugx)}\n"
        + f"Amount Paid: {_money(document.amount_paid_ugx)}\n"
        + f"Outstanding Balance: {_money(balance)}\n"
        + f"Payment Due Date: {due_date}\n\n"
        + "PAYMENT OPTIONS\n"
        "You can make your payment using any of the following methods:\n\n"
        "1. Mobile Money\n"
        "- Airtel Pay: 4396292\n"
        "- Mobile Money: 571554\n\n"
        "2. Bank Transfer\n"
        "Bank Details | Information\n"
        "Account Name | Kalitusi Nature Resort LTD\n"
        "Bank | Absa Bank\n"
        "Account Number | 6010343540\n\n"
        "3. Other Payment Methods\n"
        "- Cash at the resort.\n"
        "- Card payment at the counter.\n"
        f"For payment assistance, please contact us on {resort_phone}.\n\n"
        "IMPORTANT INFORMATION\n"
        "Kindly review your attached invoice and ensure payment is completed "
        "by the indicated due date.\n\n"
        "If you have already made your payment, thank you! Please allow time "
        "for the payment to be verified and reflected in our records.\n\n"
        "If you notice any discrepancies in your reservation or invoice, "
        "kindly contact our team for assistance.\n\n"
        "We sincerely appreciate your choice of Kalitusi Nature Resort and "
        "look forward to welcoming you for a wonderful and memorable stay.\n\n"
        "Warm regards,\n\n"
        "Management Team\n"
        "KALITUSI NATURE RESORT\n\n"
        f"Website: {website}\n"
        "Email: info@kalitusi.com\n"
        f"Telephone: {resort_phone}\n\n"
        "Experience nature. Enjoy comfort. Create memories."
    )
    content_html = (
        '<p style="line-height:1.6;">Warm greetings from '
        "<strong>Kalitusi Nature Resort!</strong></p>"
        '<p style="line-height:1.6;">Thank you for choosing us for your stay. '
        "We are delighted to have you as our guest.</p>"
        '<p style="line-height:1.6;">Your cottage reservation invoice has been '
        "successfully generated. Please find the attached PDF invoice for your "
        "records and payment.</p>"
        '<h2 style="font-size:17px;color:#234b3b;">RESERVATION DETAILS</h2>'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
        'style="border-collapse:collapse;margin-bottom:18px;">'
        "<thead><tr>"
        '<th align="left" style="padding:8px;">Description</th>'
        '<th align="left" style="padding:8px;">Details</th>'
        f"</tr></thead><tbody>{detail_rows}</tbody></table>"
        '<h2 style="font-size:17px;color:#234b3b;">ITEMIZED CHARGES</h2>'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
        'style="border-collapse:collapse;margin-bottom:18px;">'
        "<thead><tr>"
        '<th align="left" style="padding:8px;">Description</th>'
        '<th align="right" style="padding:8px;">Quantity</th>'
        '<th align="right" style="padding:8px;">Unit Price</th>'
        '<th align="right" style="padding:8px;">Amount</th>'
        f"</tr></thead><tbody>{item_rows}</tbody></table>"
        '<h2 style="font-size:17px;color:#234b3b;">PAYMENT SUMMARY</h2>'
        '<p style="line-height:1.7;">'
        f"<strong>Total Invoice Amount:</strong> {escape(_money(document.total_ugx))}<br>"
        f"<strong>Amount Paid:</strong> {escape(_money(document.amount_paid_ugx))}<br>"
        f"<strong>Outstanding Balance:</strong> {escape(_money(balance))}<br>"
        f"<strong>Payment Due Date:</strong> {escape(due_date)}</p>"
        '<h2 style="font-size:17px;color:#234b3b;">PAYMENT OPTIONS</h2>'
        '<p style="line-height:1.6;">You can make your payment using any of '
        "the following methods:</p>"
        '<p style="line-height:1.7;"><strong>1. Mobile Money</strong><br>'
        "Airtel Pay: 4396292<br>Mobile Money: 571554</p>"
        '<p style="line-height:1.7;"><strong>2. Bank Transfer</strong></p>'
        '<table role="presentation" cellspacing="0" cellpadding="0" '
        'style="border-collapse:collapse;margin-bottom:18px;">'
        "<thead><tr>"
        '<th align="left" style="padding:8px;">Bank Details</th>'
        '<th align="left" style="padding:8px;">Information</th>'
        "</tr></thead><tbody>"
        '<tr><td style="padding:8px;">Account Name</td>'
        '<td style="padding:8px;">Kalitusi Nature Resort LTD</td></tr>'
        '<tr><td style="padding:8px;">Bank</td>'
        '<td style="padding:8px;">Absa Bank</td></tr>'
        '<tr><td style="padding:8px;">Account Number</td>'
        '<td style="padding:8px;">6010343540</td></tr>'
        "</tbody></table>"
        '<p style="line-height:1.7;"><strong>3. Other Payment Methods</strong><br>'
        "Cash at the resort.<br>Card payment at the counter.</p>"
        '<p style="line-height:1.6;">For payment assistance, please contact us '
        f"on {escape(resort_phone)}.</p>"
        '<h2 style="font-size:17px;color:#234b3b;">IMPORTANT INFORMATION</h2>'
        '<p style="line-height:1.6;">Kindly review your attached invoice and '
        "ensure payment is completed by the indicated due date.</p>"
        '<p style="line-height:1.6;">If you have already made your payment, '
        "thank you! Please allow time for the payment to be verified and "
        "reflected in our records.</p>"
        '<p style="line-height:1.6;">If you notice any discrepancies in your '
        "reservation or invoice, kindly contact our team for assistance.</p>"
        '<p style="line-height:1.6;">We sincerely appreciate your choice of '
        "Kalitusi Nature Resort and look forward to welcoming you for a "
        "wonderful and memorable stay.</p>"
    )
    closing_html = (
        '<tr><td style="padding-top:24px;color:#64736c;font-size:13px;'
        'line-height:1.7;">Warm regards,<br><br><strong>Management Team'
        "</strong><br><strong>KALITUSI NATURE RESORT</strong><br><br>"
        f"<a href=\"{escape_html(website, quote=True)}\">"
        f"{escape(website)}</a><br>"
        '<a href="mailto:info@kalitusi.com">info@kalitusi.com</a><br>'
        f"{escape(resort_phone)}<br><br>"
        "<em>Experience nature. Enjoy comfort. Create memories.</em>"
        "</td></tr>"
    )
    if document.category == SalesDocument.Category.OTHERS:
        service = document.service or "Camping / Other Activity"
        arrival = _format_date(document.start_date)
        departure = _format_date(document.end_date)
        message = (
            f"Dear {name},\n\n"
            "Warm greetings from Kalitusi Nature Resort!\n\n"
            "Thank you for choosing us. We are pleased to confirm your booking "
            "and look forward to welcoming you.\n\n"
            "Your booking details and payment summary are provided below. "
            "Please find your invoice attached for your records and payment arrangements.\n\n"
            f"Booking Reference: {document.number}\n"
            f"Service: {service}\n"
            f"Arrival: {arrival}\n"
            f"Departure: {departure}\n"
            f"Guests: {guests}\n\n"
            "Payment Summary\n\n"
            f"- Total Amount: {_money(document.total_ugx)}\n"
            f"- Amount Paid: {_money(document.amount_paid_ugx)}\n"
            f"- Outstanding Balance: {_money(balance)}\n"
            "Payment Options: Mobile Money, Absa Bank Transfer, Cash or Card at the resort.\n\n"
            f"For assistance, contact us on {resort_phone}.\n\n"
            "Thank you for choosing Kalitusi Nature Resort. We look forward to making "
            "your experience memorable!\n\n"
            "Warm regards,\n\n"
            "Management Team\n"
            "KALITUSI NATURE RESORT\n\n"
            "www.kalitusi.com\n"
            "info@kalitusi.com\n\n"
            "Experience Nature. Enjoy Comfort. Create Memories."
        )
        content_html = (
            '<p style="line-height:1.6;">Warm greetings from '
            "<strong>Kalitusi Nature Resort!</strong></p>"
            '<p style="line-height:1.6;">Thank you for choosing us. We are pleased '
            "to confirm your booking and look forward to welcoming you.</p>"
            '<p style="line-height:1.6;">Your booking details and payment summary '
            "are provided below. Please find your invoice attached for your records "
            "and payment arrangements.</p>"
            '<div style="line-height:1.9;margin:18px 0;">'
            f"<strong>Booking Reference:</strong> {escape(document.number)}<br>"
            f"<strong>Service:</strong> {escape(service)}<br>"
            f"<strong>Arrival:</strong> {escape(arrival)}<br>"
            f"<strong>Departure:</strong> {escape(departure)}<br>"
            f"<strong>Guests:</strong> {escape(guests)}</div>"
            '<h2 style="font-size:17px;color:#234b3b;">Payment Summary</h2>'
            '<ul style="line-height:1.8;">'
            f"<li>Total Amount: {escape(_money(document.total_ugx))}</li>"
            f"<li>Amount Paid: {escape(_money(document.amount_paid_ugx))}</li>"
            f"<li>Outstanding Balance: {escape(_money(balance))}</li>"
            "</ul>"
            "<p><strong>Payment Options:</strong> Mobile Money, Absa Bank Transfer, "
            "Cash or Card at the resort.</p>"
            '<p style="line-height:1.6;">For assistance, contact us on '
            f"{escape(resort_phone)}.</p>"
            '<p style="line-height:1.6;">Thank you for choosing Kalitusi Nature Resort. '
            "We look forward to making your experience memorable!</p>"
        )
        closing_html = (
            '<tr><td style="padding-top:24px;color:#64736c;font-size:13px;'
            'line-height:1.7;">Warm regards,<br><br><strong>Management Team'
            "</strong><br><strong>KALITUSI NATURE RESORT</strong><br><br>"
            '<a href="http://www.kalitusi.com">www.kalitusi.com</a><br>'
            '<a href="mailto:info@kalitusi.com">info@kalitusi.com</a><br><br>'
            "<em>Experience Nature. Enjoy Comfort. Create Memories.</em>"
            "</td></tr>"
        )
    html = _email_layout(
        subject,
        f"Dear {escape(name)},",
        content_html,
        closing_html=closing_html,
    )
    return subject, message, html


def cottage_invoice_email_attempt_is_active(document: SalesDocument) -> bool:
    if document.invoice_email_status != SalesDocument.InvoiceEmailStatus.SENDING:
        return False
    last_attempt = document.invoice_email_last_attempt_at
    return (
        last_attempt is not None
        and timezone.now() - last_attempt < COTTAGE_INVOICE_EMAIL_STALE_AFTER
    )


def send_reservation_confirmation_invoice(
    reservation: LodgeReservation,
) -> bool:
    with transaction.atomic():
        reservation = (
            LodgeReservation.objects.select_for_update()
            .select_related("lodge")
            .get(pk=reservation.pk)
        )
        document = SalesDocument.objects.filter(
            reservation=reservation,
            category=SalesDocument.Category.COTTAGE,
            document_type=SalesDocument.DocumentType.INVOICE,
        ).first()
        if document is None:
            total = reservation.total_due_ugx
            amount_paid = (
                reservation.payments.filter(status=Payment.Status.VERIFIED).aggregate(
                    total=Sum("amount_ugx")
                )["total"]
                or 0
            )
            nights = (reservation.check_out - reservation.check_in).days
            quantity = nights if reservation.nightly_rate_ugx is not None else 1
            unit_cost = (
                reservation.nightly_rate_ugx
                if reservation.nightly_rate_ugx is not None
                else total
            )
            document = SalesDocument.objects.create(
                category=SalesDocument.Category.COTTAGE,
                document_type=SalesDocument.DocumentType.INVOICE,
                customer_name=reservation.guest_name,
                customer_email=reservation.email,
                customer_phone=reservation.phone,
                service=reservation.lodge.name,
                document_date=timezone.localdate(),
                start_date=reservation.check_in,
                end_date=reservation.check_out,
                payment_method=Payment.Method.OTHER,
                amount_paid_ugx=min(amount_paid, total),
                total_ugx=total,
                subtotal_ugx=total,
                lodge=reservation.lodge,
                reservation=reservation,
            )
            SalesDocumentLine.objects.create(
                document=document,
                description=f"{reservation.lodge.name} accommodation ({nights} nights)",
                quantity=quantity,
                unit_cost_ugx=unit_cost,
                line_total_ugx=total,
            )

        if document.invoice_email_status not in (
            SalesDocument.InvoiceEmailStatus.SENT,
            SalesDocument.InvoiceEmailStatus.SENDING,
        ):
            document.invoice_email_status = SalesDocument.InvoiceEmailStatus.PENDING
            document.invoice_email_recipient = document.customer_email
            document.invoice_email_error = ""
            document.save(
                update_fields=(
                    "invoice_email_status",
                    "invoice_email_recipient",
                    "invoice_email_error",
                )
            )

    return send_cottage_invoice_email(document.pk, force=True)


def send_cottage_invoice_email(document_id: int, *, force: bool = False) -> bool:
    with transaction.atomic():
        document = (
            SalesDocument.objects.select_for_update(of=("self",))
            .select_related("reservation", "reservation__lodge", "lodge")
            .get(pk=document_id)
        )
        if (
            document.invoice_email_status == SalesDocument.InvoiceEmailStatus.SENT
            and not force
        ):
            return True
        if (
            document.invoice_email_status == SalesDocument.InvoiceEmailStatus.FAILED
            and not force
        ):
            return False
        if cottage_invoice_email_attempt_is_active(document):
            return False
        if not document.customer_email:
            document.invoice_email_status = SalesDocument.InvoiceEmailStatus.FAILED
            document.invoice_email_recipient = ""
            document.invoice_email_error = "The invoice has no customer email address."
            document.invoice_email_last_attempt_at = timezone.now()
            document.save(
                update_fields=(
                    "invoice_email_status",
                    "invoice_email_recipient",
                    "invoice_email_error",
                    "invoice_email_last_attempt_at",
                )
            )
            return False
        document.invoice_email_status = SalesDocument.InvoiceEmailStatus.SENDING
        document.invoice_email_recipient = document.customer_email
        document.invoice_email_error = ""
        document.invoice_email_last_attempt_at = timezone.now()
        document.save(
            update_fields=(
                "invoice_email_status",
                "invoice_email_recipient",
                "invoice_email_error",
                "invoice_email_last_attempt_at",
            )
        )

    try:
        pdf = _invoice_pdf(document)
        subject, message, html = _invoice_email_content(document)
        sent = _send_email(
            subject,
            message,
            [document.invoice_email_recipient],
            f"cottage-invoice-{document.number}",
            html_message=html,
            attachments=[
                (f"Kalitusi-Invoice-{document.number}.pdf", pdf, "application/pdf")
            ],
            from_name="Kalitusi Management",
            from_address="info@kalitusi.com",
        )
        error = "" if sent else (
            "The email provider did not accept the invoice. Check the email "
            "provider configuration and logs, then retry."
        )
    except (OSError, ValueError, TypeError, LayoutError) as exception:
        sent = False
        error = str(exception)[:500] or "The invoice email could not be prepared."
        logger.exception("Could not send cottage invoice %s.", document.number)
    except Exception as exception:
        sent = False
        error = (
            "The invoice email failed unexpectedly "
            f"({type(exception).__name__}). Check server logs and retry."
        )
        logger.exception("Unexpected error sending cottage invoice %s.", document.number)

    document.invoice_email_status = (
        SalesDocument.InvoiceEmailStatus.SENT
        if sent
        else SalesDocument.InvoiceEmailStatus.FAILED
    )
    document.invoice_email_error = error
    if sent:
        document.invoice_email_sent_at = timezone.now()
    document.save(
        update_fields=(
            "invoice_email_status",
            "invoice_email_error",
            "invoice_email_sent_at",
        )
    )
    return sent
