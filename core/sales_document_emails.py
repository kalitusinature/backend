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
from reportlab.lib.enums import TA_CENTER, TA_LEFT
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

RESORT_PHONE_NUMBERS = "0200907407 / 0393101675"


def _format_date(value: date | None) -> str:
    return value.strftime("%d %B %Y") if value else "Not specified"


def _money(amount: int) -> str:
    return f"UGX {amount:,}"


def _paragraph(value, style):
    return Paragraph(escape(str(value)), style)


def _invoice_date_label(value: date) -> str:
    suffix = "th"
    if value.day % 100 not in (11, 12, 13):
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(value.day % 10, "th")
    return f"{value.day}{suffix} {value:%b %Y}"


def _invoice_pdf(document: SalesDocument) -> bytes:
    logo_source = (
        Path(settings.BASE_DIR)
        / "core"
        / "static"
        / "core"
        / "Kalitusi_Invoice_Logo.png"
    )
    ink = colors.HexColor("#111111")
    muted = colors.HexColor("#a3a3a3")
    styles = getSampleStyleSheet()
    styles.add(
        ParagraphStyle(
            name="KalitusiInvoiceBrand",
            parent=styles["Normal"],
            alignment=TA_CENTER,
            fontName="Times-Bold",
            fontSize=20,
            leading=23,
            textColor=ink,
        )
    )
    styles.add(
        ParagraphStyle(
            name="KalitusiInvoiceSubtitle",
            parent=styles["Normal"],
            alignment=TA_CENTER,
            fontName="Times-Roman",
            fontSize=13,
            leading=16,
            textColor=ink,
        )
    )
    styles.add(
        ParagraphStyle(
            name="KalitusiInvoiceWebsite",
            parent=styles["Normal"],
            alignment=TA_CENTER,
            fontName="Helvetica",
            fontSize=8,
            leading=10,
            textColor=ink,
        )
    )
    styles.add(
        ParagraphStyle(
            name="KalitusiInvoiceType",
            parent=styles["Normal"],
            alignment=TA_CENTER,
            fontName="Helvetica",
            fontSize=16,
            leading=19,
            textColor=muted,
        )
    )
    styles.add(
        ParagraphStyle(
            name="KalitusiInvoiceNumber",
            parent=styles["Normal"],
            alignment=TA_CENTER,
            fontName="Helvetica",
            fontSize=5.5,
            leading=7,
            textColor=ink,
        )
    )
    styles.add(
        ParagraphStyle(
            name="KalitusiInvoiceMeta",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=8.5,
            leading=11,
            textColor=ink,
        )
    )
    styles.add(
        ParagraphStyle(
            name="KalitusiInvoiceMetaRight",
            parent=styles["KalitusiInvoiceMeta"],
            alignment=TA_CENTER,
        )
    )
    styles.add(
        ParagraphStyle(
            name="KalitusiInvoiceTableHeader",
            parent=styles["Normal"],
            alignment=TA_CENTER,
            fontName="Helvetica-Bold",
            fontSize=7,
            leading=9,
            textColor=muted,
        )
    )
    styles.add(
        ParagraphStyle(
            name="KalitusiInvoiceItem",
            parent=styles["Normal"],
            alignment=TA_CENTER,
            fontName="Helvetica-Bold",
            fontSize=8.5,
            leading=10,
            textColor=ink,
        )
    )
    styles.add(
        ParagraphStyle(
            name="KalitusiInvoiceDescription",
            parent=styles["KalitusiInvoiceItem"],
            alignment=TA_LEFT,
        )
    )
    styles.add(
        ParagraphStyle(
            name="KalitusiInvoiceTotal",
            parent=styles["Normal"],
            alignment=TA_CENTER,
            fontName="Helvetica-Bold",
            fontSize=9.5,
            leading=12,
            textColor=ink,
        )
    )
    styles.add(
        ParagraphStyle(
            name="KalitusiInvoicePaymentLabel",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=7.5,
            leading=9,
            textColor=ink,
        )
    )
    styles.add(
        ParagraphStyle(
            name="KalitusiInvoicePayment",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=7.5,
            leading=9,
            textColor=ink,
        )
    )
    styles.add(
        ParagraphStyle(
            name="KalitusiInvoiceThankYou",
            parent=styles["Normal"],
            alignment=TA_CENTER,
            fontName="Helvetica-Bold",
            fontSize=17,
            leading=21,
            textColor=ink,
        )
    )

    def paragraph(value, style="KalitusiInvoicePayment"):
        return _paragraph(value, styles[style])

    content_width = 174 * mm
    stream = BytesIO()
    logo = Image(logo_source, width=42 * mm, height=31 * mm, kind="proportional")
    brand = [
        paragraph("KALITUSI", "KalitusiInvoiceBrand"),
        paragraph("NATURE RESORT", "KalitusiInvoiceSubtitle"),
        paragraph("www.kalitusi.com", "KalitusiInvoiceWebsite"),
    ]
    invoice_heading = [
        paragraph("INVOICE", "KalitusiInvoiceType"),
        paragraph(document.number, "KalitusiInvoiceNumber"),
    ]
    story = [
        Table(
            [[logo, brand, invoice_heading]],
            colWidths=[49 * mm, 75 * mm, 50 * mm],
            style=TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ]
            ),
        ),
        Spacer(1, 8 * mm),
    ]

    date_label = (
        f"{_invoice_date_label(document.start_date)} - "
        f"{_invoice_date_label(document.end_date)}"
        if document.start_date and document.end_date
        else _invoice_date_label(document.document_date)
    )
    left_details = [
        ("NAME", document.customer_name or "Guest"),
        *(
            [("COMPANY", document.company_name)]
            if document.company_name
            else []
        ),
        ("LOCATION", document.location or "Fort Portal"),
        ("PHONE NUMBER", document.customer_phone or "-"),
        *(
            [("EMAIL", document.customer_email)]
            if document.customer_email
            else []
        ),
    ]
    right_details = [
        ("SERVICE", document.service or (document.lodge.name if document.lodge_id else "-")),
        ("DATE", date_label),
        *(
            [("DUE DATE", _invoice_date_label(document.due_date))]
            if document.due_date
            else []
        ),
    ]
    metadata_rows = []
    metadata_styles = [
        ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 1.5 * mm),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5 * mm),
    ]
    for row_index in range(max(len(left_details), len(right_details))):
        left = (
            paragraph(
                f"{left_details[row_index][0]}: {left_details[row_index][1]}",
                "KalitusiInvoiceMeta",
            )
            if row_index < len(left_details)
            else ""
        )
        right = (
            paragraph(
                f"{right_details[row_index][0]}: {right_details[row_index][1]}",
                "KalitusiInvoiceMetaRight",
            )
            if row_index < len(right_details)
            else ""
        )
        metadata_rows.append([left, "", right])
        if left:
            metadata_styles.append(
                ("LINEBELOW", (0, row_index), (0, row_index), 0.5, ink, None, [1, 1])
            )
        if right:
            metadata_styles.append(
                ("LINEBELOW", (2, row_index), (2, row_index), 0.5, ink, None, [1, 1])
            )
    story.extend(
        [
            Table(
                metadata_rows,
                colWidths=[86 * mm, 8 * mm, 80 * mm],
                style=TableStyle(metadata_styles),
            ),
            Spacer(1, 4 * mm),
        ]
    )

    items = list(document.items.all())
    item_rows = [
        [
            paragraph("DESCRIPTION", "KalitusiInvoiceTableHeader"),
            paragraph("QTY", "KalitusiInvoiceTableHeader"),
            paragraph("UNIT COST", "KalitusiInvoiceTableHeader"),
            paragraph("TOTAL", "KalitusiInvoiceTableHeader"),
        ]
    ]
    for item in items:
        item_rows.append(
            [
                paragraph(item.description, "KalitusiInvoiceDescription"),
                paragraph(item.quantity, "KalitusiInvoiceItem"),
                paragraph(f"{item.unit_cost_ugx:,}", "KalitusiInvoiceItem"),
                paragraph(f"{item.line_total_ugx:,}", "KalitusiInvoiceItem"),
            ]
        )
    empty_rows = max(0, 7 - len(items))
    item_rows.extend([["", "", "", ""] for _ in range(empty_rows)])
    balance = max(document.total_ugx - document.amount_paid_ugx, 0)
    paid_details = (
        f"   PAID: {document.amount_paid_ugx:,} UGX"
        if document.amount_paid_ugx
        else ""
    )
    item_rows.append(
        [
            paragraph(f"TOTAL BAL:{paid_details}", "KalitusiInvoiceTotal"),
            "",
            "",
            paragraph(f"UGX {balance:,}", "KalitusiInvoiceTotal"),
        ]
    )
    row_heights = [8 * mm] + [None] * len(items) + [11 * mm] * empty_rows + [10 * mm]
    story.extend(
        [
            Table(
                item_rows,
                colWidths=[
                    content_width * 0.33,
                    content_width * 0.10,
                    content_width * 0.23,
                    content_width * 0.34,
                ],
                rowHeights=row_heights,
                repeatRows=1,
                style=TableStyle(
                    [
                        ("GRID", (0, 0), (-1, -1), 1.2, ink),
                        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                        ("ALIGN", (0, 1), (0, -2), "LEFT"),
                        ("LEFTPADDING", (0, 0), (-1, -1), 2 * mm),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 2 * mm),
                        ("TOPPADDING", (0, 0), (-1, -1), 1.5 * mm),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5 * mm),
                        ("SPAN", (0, -1), (2, -1)),
                        ("LINEABOVE", (0, -1), (-1, -1), 1.5, ink),
                    ]
                ),
            ),
            Spacer(1, 2 * mm),
        ]
    )

    payment_details = [
        ("MOBILE MONEY", "Airtel Pay: 4396292 | Mobile Money: 571554"),
        ("BANK TRANSFER", "Bank: Absa Bank"),
        ("", "Account Name: Kalitusi Nature Resort LTD"),
        ("", "Account Number: 6010343540"),
        ("CONTACT", f"Telephone: {RESORT_PHONE_NUMBERS}"),
        ("", "Email: info@kalitusi.com"),
        ("", "Website: https://www.kalitusi.com"),
    ]
    if document.note:
        payment_details.append(("NOTE", document.note))
    story.extend(
        [
            Table(
                [
                    [
                        paragraph(label, "KalitusiInvoicePaymentLabel")
                        if label
                        else "",
                        paragraph(value),
                    ]
                    for label, value in payment_details
                ],
                colWidths=[34 * mm, content_width - 34 * mm],
                style=TableStyle(
                    [
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("LEFTPADDING", (0, 0), (-1, -1), 1 * mm),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 1 * mm),
                        ("TOPPADDING", (0, 0), (-1, -1), 0.6 * mm),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 0.6 * mm),
                    ]
                ),
            ),
            Spacer(1, 8 * mm),
            paragraph("THANK YOU", "KalitusiInvoiceThankYou"),
        ]
    )
    document_pdf = SimpleDocTemplate(
        stream,
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title=f"Kalitusi Invoice {document.number}",
        author="Kalitusi Nature Resort",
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
                (f"Kalitusi-Invoice-{document.number}.pdf", pdf, "application/pdf")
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
