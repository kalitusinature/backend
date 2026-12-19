from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import Sequence

from django.conf import settings
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


@dataclass(frozen=True)
class DocumentPDFLine:
    description: str
    quantity: str
    unit_cost_ugx: int
    line_total_ugx: int


def format_document_date(value: date | None) -> str:
    if not value:
        return "Not specified"
    suffix = "th"
    if value.day % 100 not in (11, 12, 13):
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(value.day % 10, "th")
    return f"{value.day}{suffix} {value:%b %Y}"


def _paragraph(value: object, style: ParagraphStyle) -> Paragraph:
    from xml.sax.saxutils import escape

    return Paragraph(escape(str(value)), style)


def _qr_drawing(verification_url: str, size: float = 22 * mm) -> Drawing:
    qr_code = QrCodeWidget(verification_url)
    bounds = qr_code.getBounds()
    width = bounds[2] - bounds[0]
    height = bounds[3] - bounds[1]
    drawing = Drawing(
        size,
        size,
        transform=[size / width, 0, 0, size / height, 0, 0],
    )
    drawing.add(qr_code)
    return drawing


def build_document_pdf(
    *,
    number: str,
    document_type: str,
    customer_name: str,
    company_name: str,
    location: str,
    phone: str,
    email: str,
    service: str,
    date_label: str,
    due_date: date | None,
    items: Sequence[DocumentPDFLine],
    total_ugx: int,
    amount_paid_ugx: int,
    note: str = "",
    receipt_details: Sequence[tuple[str, str]] = (),
    verification_url: str = "",
    show_booking_dates: bool = False,
    arrival_date: date | None = None,
    departure_date: date | None = None,
) -> bytes:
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

    def paragraph(value: object, style: str = "KalitusiInvoicePayment") -> Paragraph:
        return _paragraph(value, styles[style])

    content_width = 174 * mm
    stream = BytesIO()
    logo = Image(logo_source, width=42 * mm, height=31 * mm, kind="proportional")
    brand = [
        paragraph("KALITUSI", "KalitusiInvoiceBrand"),
        paragraph("NATURE RESORT", "KalitusiInvoiceSubtitle"),
        paragraph("www.kalitusi.com", "KalitusiInvoiceWebsite"),
    ]
    heading = [
        paragraph(document_type.upper(), "KalitusiInvoiceType"),
        paragraph(number, "KalitusiInvoiceNumber"),
    ]
    story = [
        Table(
            [[logo, brand, heading]],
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
        Spacer(1, 14 * mm),
    ]

    left_details = [
        ("NAME", customer_name or "Walk-in customer"),
        *([("COMPANY", company_name)] if company_name else []),
        ("LOCATION", location or "—"),
        ("PHONE NUMBER", phone or "—"),
        *([("Email", email)] if email else []),
    ]
    right_details = [("SERVICE", service or "—")]
    if show_booking_dates:
        right_details.extend(
            [
                ("ARRIVAL", format_document_date(arrival_date)),
                ("DEPARTURE", format_document_date(departure_date)),
            ]
        )
    else:
        right_details.append(("DATE", date_label))
    if due_date:
        right_details.append(("DUE DATE", format_document_date(due_date)))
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
    balance = max(total_ugx - amount_paid_ugx, 0)
    paid_details = (
        f"   PAID: {amount_paid_ugx:,} UGX" if amount_paid_ugx else ""
    )
    item_rows.append(
        [
            paragraph(f"TOTAL BAL:{paid_details}", "KalitusiInvoiceTotal"),
            "",
            "",
            paragraph(f"UGX {balance:,}", "KalitusiInvoiceTotal"),
        ]
    )
    row_heights = [8 * mm] + [None] * len(items) + [8.5 * mm] * empty_rows + [10 * mm]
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

    payment_rows = [
        ("", "AIRTEL PAY 4396292 | MOMO 571554 | TEL. 0200907407 / 0393101675"),
        ("", "BANK: Absa Bank | ACCOUNT NAME: Kalitusi Nature Resort LTD | ACCOUNT NUMBER: 6010343540"),
    ]
    if note:
        payment_rows.append(("NOTE", note))
    story.append(
        Table(
            [
                [paragraph(f"{label}: {value}" if label else value)]
                for label, value in payment_rows
            ],
            colWidths=[content_width],
            style=TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 1 * mm),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 1 * mm),
                    ("TOPPADDING", (0, 0), (-1, -1), 0.6 * mm),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0.6 * mm),
                ]
            ),
        )
    )
    if receipt_details:
        receipt_rows = [
            [paragraph(label, "KalitusiInvoiceMeta"), paragraph(value)]
            for label, value in receipt_details
        ]
        story.extend(
            [
                Spacer(1, 3 * mm),
                Table(
                    receipt_rows,
                    colWidths=[48 * mm, content_width - 48 * mm],
                    style=TableStyle(
                        [
                            ("VALIGN", (0, 0), (-1, -1), "TOP"),
                            ("LINEBELOW", (0, 0), (-1, -1), 0.35, muted),
                            ("LEFTPADDING", (0, 0), (-1, -1), 1 * mm),
                            ("RIGHTPADDING", (0, 0), (-1, -1), 1 * mm),
                            ("TOPPADDING", (0, 0), (-1, -1), 1 * mm),
                            ("BOTTOMPADDING", (0, 0), (-1, -1), 1 * mm),
                        ]
                    ),
                ),
            ]
        )
    if verification_url:
        verification_qr = Table(
            [
                [
                    _qr_drawing(verification_url, size=17 * mm),
                    paragraph(
                        "VERIFY THIS RECEIPT — scan to confirm it was issued by "
                        "Kalitusi Nature Resort.",
                        "KalitusiInvoicePayment",
                    ),
                ]
            ],
            colWidths=[21 * mm, content_width - 21 * mm],
            style=TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 2 * mm),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ]
            ),
        )
        story.extend([Spacer(1, 3 * mm), verification_qr])
    story.extend(
        [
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
        title=f"Kalitusi {document_type.title()} {number}",
        author="Kalitusi Nature Resort",
        pageCompression=0,
    )
    document_pdf.build(story)
    return stream.getvalue()
