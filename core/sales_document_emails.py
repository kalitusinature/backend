import logging
from datetime import date, timedelta
from html import escape as escape_html
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from reportlab.platypus.doctemplate import LayoutError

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

FOREST = colors.HexColor("#174b3a")
TEAL = colors.HexColor("#008b92")
MUTED = colors.HexColor("#63746c")
PALE = colors.HexColor("#edf4ef")
GRID = colors.HexColor("#dce6e0")
RESORT_PHONE_NUMBERS = "0200907407 / 0393101675"


def _format_date(value: date | None) -> str:
    return value.strftime("%d %B %Y") if value else "Not specified"


def _money(amount: int) -> str:
    return f"UGX {amount:,}"


def _paragraph(value, style):
    return Paragraph(escape(str(value)), style)


def _invoice_pdf(document: SalesDocument) -> bytes:
    reservation = document.reservation
    configuration = ResortConfiguration.objects.filter(pk=1).first()
    business_name = (
        configuration.business_name if configuration else "Kalitusi Nature Resort"
    )
    business_phones = RESORT_PHONE_NUMBERS
    business_email = (
        configuration.business_email
        if configuration and configuration.business_email
        else settings.DEFAULT_FROM_EMAIL
    )
    business_website = (
        configuration.website
        if configuration and configuration.website
        else "https://www.kalitusi.com"
    )
    logo_source = (
        configuration.business_logo_url
        if configuration and configuration.business_logo_url
        else str(
            Path(settings.BASE_DIR)
            / "core"
            / "static"
            / "core"
            / "Kalitusi_Nature_Resort_Sunset_Logo.png"
        )
    )
    styles = getSampleStyleSheet()
    styles.add(
        ParagraphStyle(
            name="CottageInvoiceTitle",
            parent=styles["Title"],
            alignment=TA_RIGHT,
            textColor=FOREST,
            fontName="Helvetica-Bold",
            fontSize=15,
            leading=19,
        )
    )
    styles.add(
        ParagraphStyle(
            name="CottageInvoiceBrand",
            parent=styles["Heading2"],
            textColor=FOREST,
            fontName="Helvetica-Bold",
            fontSize=16,
            leading=20,
            spaceAfter=2,
        )
    )
    styles.add(
        ParagraphStyle(
            name="CottageInvoiceMuted",
            parent=styles["Normal"],
            textColor=MUTED,
            fontSize=8,
            leading=11,
        )
    )
    styles.add(
        ParagraphStyle(
            name="CottageInvoiceSection",
            parent=styles["Heading2"],
            textColor=FOREST,
            fontName="Helvetica-Bold",
            fontSize=11,
            leading=14,
            spaceBefore=8,
            spaceAfter=5,
        )
    )
    styles.add(
        ParagraphStyle(
            name="CottageInvoiceCell",
            parent=styles["BodyText"],
            fontSize=8,
            leading=11,
        )
    )
    styles.add(
        ParagraphStyle(
            name="CottageInvoiceRight",
            parent=styles["CottageInvoiceCell"],
            alignment=TA_RIGHT,
        )
    )
    styles.add(
        ParagraphStyle(
            name="CottageInvoiceCenter",
            parent=styles["CottageInvoiceMuted"],
            alignment=TA_CENTER,
        )
    )

    def paragraph(value, style="CottageInvoiceCell"):
        return _paragraph(value, styles[style])

    stream = BytesIO()
    logo = Image(logo_source, width=42 * mm, height=26 * mm, kind="proportional")
    business_details = [
        paragraph(business_name, "CottageInvoiceBrand"),
        paragraph(business_phones, "CottageInvoiceMuted"),
        paragraph(business_email, "CottageInvoiceMuted"),
        paragraph(business_website, "CottageInvoiceMuted"),
    ]
    story = [
        Table(
            [[logo, business_details, [
                paragraph("COTTAGE INVOICE", "CottageInvoiceTitle"),
                paragraph(document.number, "CottageInvoiceRight"),
                paragraph(_format_date(document.document_date), "CottageInvoiceRight"),
            ]]],
            colWidths=[48 * mm, 78 * mm, 46 * mm],
            style=TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("ALIGN", (2, 0), (2, 0), "RIGHT"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                    ("LINEBELOW", (0, 0), (-1, -1), 1, GRID),
                ]
            ),
        ),
        Spacer(1, 5 * mm),
        paragraph("BILL TO", "CottageInvoiceSection"),
        paragraph(document.customer_name or "Guest"),
        *(
            [paragraph(document.company_name)]
            if document.company_name
            else []
        ),
        paragraph(document.customer_email),
        paragraph(document.customer_phone),
        Spacer(1, 3 * mm),
        paragraph("RESERVATION DETAILS", "CottageInvoiceSection"),
    ]
    details = [
        ("Cottage", document.lodge.name if document.lodge_id else document.service),
        ("Check-in", _format_date(document.start_date)),
        ("Check-out", _format_date(document.end_date)),
        (
            "Number of nights",
            str((document.end_date - document.start_date).days)
            if document.start_date and document.end_date
            else "Not specified",
        ),
        (
            "Number of guests",
            str(reservation.adults + reservation.children) if reservation else "Not specified",
        ),
        ("Reservation reference", reservation.reference if reservation else ""),
    ]
    story.append(
        Table(
            [[paragraph(label), paragraph(value)] for label, value in details if value],
            colWidths=[48 * mm, 124 * mm],
            style=TableStyle(
                [
                    ("BACKGROUND", (0, 0), (0, -1), PALE),
                    ("GRID", (0, 0), (-1, -1), 0.5, GRID),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 7),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 7),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ]
            ),
        )
    )
    story.extend(
        [
            paragraph("ITEMIZED CHARGES", "CottageInvoiceSection"),
        ]
    )
    item_rows = [[
        paragraph("Description"),
        paragraph("Qty", "CottageInvoiceRight"),
        paragraph("Unit cost", "CottageInvoiceRight"),
        paragraph("Amount", "CottageInvoiceRight"),
    ]]
    for item in document.items.all():
        item_rows.append(
            [
                paragraph(item.description),
                paragraph(item.quantity, "CottageInvoiceRight"),
                paragraph(_money(item.unit_cost_ugx), "CottageInvoiceRight"),
                paragraph(_money(item.line_total_ugx), "CottageInvoiceRight"),
            ]
        )
    item_rows.append(
        [
            paragraph("Total", "CottageInvoiceSection"),
            "",
            "",
            paragraph(_money(document.total_ugx), "CottageInvoiceRight"),
        ]
    )
    story.append(
        Table(
            item_rows,
            colWidths=[83 * mm, 18 * mm, 35 * mm, 36 * mm],
            repeatRows=1,
            style=TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), FOREST),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("GRID", (0, 0), (-1, -1), 0.5, GRID),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 7),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 7),
                    ("TOPPADDING", (0, 0), (-1, -1), 7),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                    ("BACKGROUND", (0, -1), (-1, -1), PALE),
                ]
            ),
        )
    )
    balance = max(document.total_ugx - document.amount_paid_ugx, 0)
    payment_rows = [
        ("Amount paid", _money(document.amount_paid_ugx)),
        ("Outstanding balance", _money(balance)),
        ("Payment due date", _format_date(document.due_date)),
        ("Payment method", document.get_payment_method_display()),
    ]
    story.extend(
        [
            Spacer(1, 3 * mm),
            Table(
                [[paragraph(label), paragraph(value, "CottageInvoiceRight")] for label, value in payment_rows],
                colWidths=[86 * mm, 86 * mm],
                style=TableStyle(
                    [
                        ("LINEBELOW", (0, 0), (-1, -1), 0.5, GRID),
                        ("LEFTPADDING", (0, 0), (-1, -1), 6),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                        ("TOPPADDING", (0, 0), (-1, -1), 6),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                    ]
                ),
            ),
            paragraph("PAYMENT INSTRUCTIONS", "CottageInvoiceSection"),
            paragraph(
                "Airtel Pay: 4396292 · Mobile Money: 571554",
                "CottageInvoiceMuted",
            ),
            paragraph(
                f"Contact: {RESORT_PHONE_NUMBERS}",
                "CottageInvoiceMuted",
            ),
            paragraph(
                "Other available methods: cash, card at counter, bank transfer, "
                "or another method arranged with the resort.",
                "CottageInvoiceMuted",
            ),
            paragraph("BANK TRANSFER DETAILS", "CottageInvoiceSection"),
            Table(
                [
                    [paragraph("Account name"), paragraph("Kalitusi Nature Resort LTD")],
                    [paragraph("Bank"), paragraph("Absa Bank")],
                    [paragraph("Account number"), paragraph("6010343540")],
                ],
                colWidths=[48 * mm, 124 * mm],
                style=TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (0, -1), PALE),
                        ("GRID", (0, 0), (-1, -1), 0.5, GRID),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("LEFTPADDING", (0, 0), (-1, -1), 7),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
                        ("TOPPADDING", (0, 0), (-1, -1), 6),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                    ]
                ),
            ),
            Spacer(1, 8 * mm),
            paragraph(
                "Thank you for choosing Kalitusi Resort. We look forward to "
                "welcoming you.",
                "CottageInvoiceCenter",
            ),
        ]
    )
    document_pdf = SimpleDocTemplate(
        stream,
        pagesize=A4,
        rightMargin=19 * mm,
        leftMargin=19 * mm,
        topMargin=16 * mm,
        bottomMargin=18 * mm,
        title=f"Cottage Invoice {document.number}",
        author=business_name,
        pageCompression=0,
    )
    document_pdf.build(story)
    return stream.getvalue()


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
    balance = max(document.total_ugx - document.amount_paid_ugx, 0)
    due_date = _format_date(document.due_date)
    subject = "Your Reservation Invoice | Kalitusi Nature Resort"
    details = [
        ("Invoice Number", document.number),
        ("Cottage", lodge_name),
        ("Check-in", _format_date(document.start_date)),
        ("Check-out", _format_date(document.end_date)),
        ("Duration", f"{nights} {'Night' if nights == 1 else 'Nights'}"),
        ("Number of Guests", guests),
    ]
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
        f'<td align="right" style="padding:8px;border-bottom:1px solid #e6ece8;">{item.quantity}</td>'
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
        f"{item.description} | {item.quantity} | "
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
    html = _email_layout(
        subject,
        f"Dear {escape(name)},",
        content_html,
        closing_html=(
            '<tr><td style="padding-top:24px;color:#64736c;font-size:13px;'
            'line-height:1.7;">Warm regards,<br><br><strong>Management Team'
            "</strong><br><strong>KALITUSI NATURE RESORT</strong><br><br>"
            f"<a href=\"{escape_html(website, quote=True)}\">"
            f"{escape(website)}</a><br>"
            '<a href="mailto:info@kalitusi.com">info@kalitusi.com</a><br>'
            f"{escape(resort_phone)}<br><br>"
            "<em>Experience nature. Enjoy comfort. Create memories.</em>"
            "</td></tr>"
        ),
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
                quantity=1,
                unit_cost_ugx=total,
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
                (f"Invoice-{document.number}.pdf", pdf, "application/pdf")
            ],
            from_name="Kalitusi Management",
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
