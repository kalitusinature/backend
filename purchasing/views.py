import csv
import re
import zipfile
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import timedelta
from io import BytesIO
from xml.sax.saxutils import escape as xml_escape

from django.db import transaction
from django.db.models import Count, DecimalField, F, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce, TruncMonth
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle
from rest_framework import status
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from core.models import Category, Order, OrderItem, Product
from .models import (
    FinanceAccount,
    GoodsReceipt,
    JournalEntry,
    JournalLine,
    PaymentAllocation,
    PurchaseApproval,
    PurchaseAuditLog,
    PurchaseOrder,
    PurchaseReturn,
    PurchasingItem,
    PurchasingSettings,
    StockMovement,
    Supplier,
    SupplierCategory,
    SupplierCreditNote,
    SupplierInvoice,
    SupplierInvoiceLine,
    SupplierPayment,
    InventoryLocation,
    InventoryStockBalance,
    InventoryStockBatch,
    InventoryStockTransfer,
    InventoryCustomerReturn,
    InventoryStockMovement,
    InventoryAuditLog,
    Recipe,
    RecipeIngredient,
    StockAdjustmentRecord,
    StockLossRecord,
)
from .permissions import (
    ACCOUNTANT,
    MANAGER,
    PROCUREMENT,
    PURCHASING_ROLES,
    READ_ROLES,
    STOREKEEPER,
    PurchasingRolePermission,
)
from .serializers import (
    FinanceAccountSerializer,
    GoodsReceiptSerializer,
    PurchaseOrderSerializer,
    PurchaseReturnSerializer,
    PurchasingItemSerializer,
    PurchasingSettingsSerializer,
    SupplierCategorySerializer,
    SupplierInvoiceSerializer,
    SupplierPaymentSerializer,
    SupplierSerializer,
    invoice_outstanding,
)
from .services import (
    audit,
    confirm_goods_receipt,
    decide_purchase_order,
    mark_purchase_order_ordered,
    post_purchase_return,
    post_supplier_invoice,
    post_supplier_payment,
    purchasing_settings,
    reverse_supplier_payment,
    submit_purchase_order,
    post_inventory_movement,
)


class PurchasingPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class PurchasingAPIView(APIView):
    authentication_classes = (TokenAuthentication,)
    permission_classes = (PurchasingRolePermission,)
    required_roles = READ_ROLES
    roles_by_method = {}


def list_response(request, queryset, serializer_class):
    paginator = PurchasingPagination()
    page = paginator.paginate_queryset(queryset, request)
    return paginator.get_paginated_response(serializer_class(page, many=True).data)


def parse_report_dates(request):
    today = timezone.localdate()
    range_name = request.query_params.get("range", "month")
    if range_name == "today":
        return today, today
    if range_name == "yesterday":
        yesterday = today - timedelta(days=1)
        return yesterday, yesterday
    if range_name == "yesterday":
        yesterday = today - timedelta(days=1)
        return yesterday, yesterday
    if range_name == "week":
        return today - timedelta(days=today.weekday()), today
    if range_name == "year":
        return today.replace(month=1, day=1), today
    if range_name == "custom":
        start = parse_date(request.query_params.get("start", ""))
        end = parse_date(request.query_params.get("end", ""))
        if not start or not end or start > end:
            raise ValidationError(
                {"date_range": "Choose a valid custom start and end date."}
            )
        return start, end
    if range_name != "month":
        raise ValidationError(
            {"range": "Use today, yesterday, week, month, year, or custom."}
        )
    return today.replace(day=1), today


def report_column_name(index):
    name = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(65 + remainder) + name
    return name


def report_xlsx(rows):
    def cell_xml(value, row_index, column_index):
        reference = f"{report_column_name(column_index)}{row_index}"
        if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
            return f'<c r="{reference}"><v>{value}</v></c>'
        text = xml_escape("" if value is None else str(value))
        if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
            return f'<c r="{reference}"><v>{text}</v></c>'
        return (
            f'<c r="{reference}" t="inlineStr"><is><t xml:space="preserve">'
            f"{text}</t></is></c>"
        )

    worksheet_rows = "".join(
        f'<row r="{row_index}">'
        + "".join(
            cell_xml(value, row_index, column_index)
            for column_index, value in enumerate(row, start=1)
        )
        + "</row>"
        for row_index, row in enumerate(rows, start=1)
    )
    worksheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{worksheet_rows}</sheetData></worksheet>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Report" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as workbook_file:
        workbook_file.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>",
        )
        workbook_file.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        workbook_file.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        workbook_file.writestr("xl/workbook.xml", workbook)
        workbook_file.writestr("xl/worksheets/sheet1.xml", worksheet)
    return buffer.getvalue()


def csv_safe_value(value):
    text = "" if value is None else str(value)
    if text.startswith(("=", "+", "-", "@", "\t", "\r")) and not re.fullmatch(
        r"-?\d+(?:\.\d+)?", text
    ):
        return f"'{text}"
    return text


def report_pdf(rows, report_type, start, end):
    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ReportTitle",
        parent=styles["Title"],
        alignment=TA_LEFT,
        fontSize=15,
        textColor=colors.HexColor("#244936"),
    )
    cell_style = ParagraphStyle(
        "ReportCell",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=7,
        leading=9,
        spaceAfter=0,
    )
    data = [
        [Paragraph(xml_escape(str(value)), cell_style) for value in row]
        for row in rows
    ]
    available_width = document.width
    column_widths = [available_width / max(1, len(rows[0]))] * len(rows[0])
    table = Table(data, repeatRows=1, colWidths=column_widths, hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eaf1eb")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#244936")),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#dce5de")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8faf8")]),
            ]
        )
    )
    document.build(
        [
            Paragraph(report_type.replace("_", " ").title(), title_style),
            Paragraph(f"Date range: {start} to {end}", styles["Normal"]),
            table,
        ]
    )
    return buffer.getvalue()


def filter_queryset(
    queryset,
    request,
    *,
    date_field=None,
    item_field=None,
    search_fields=(),
    status_field="status",
):
    params = request.query_params
    status_value = params.get("status")
    supplier_id = params.get("supplier")
    item_id = params.get("item")
    search = params.get("q", "").strip()
    if status_value and status_field:
        queryset = queryset.filter(**{status_field: status_value})
    if supplier_id:
        queryset = queryset.filter(supplier_id=supplier_id)
    if item_id and item_field:
        queryset = queryset.filter(**{item_field: item_id}).distinct()
    if date_field:
        start = params.get("start")
        end = params.get("end")
        if start:
            parsed = parse_date(start)
            if not parsed:
                raise ValidationError({"start": "Enter a valid date."})
            queryset = queryset.filter(**{f"{date_field}__gte": parsed})
        if end:
            parsed = parse_date(end)
            if not parsed:
                raise ValidationError({"end": "Enter a valid date."})
            queryset = queryset.filter(**{f"{date_field}__lte": parsed})
    if search and search_fields:
        search_query = Q()
        for field in search_fields:
            search_query |= Q(**{f"{field}__icontains": search})
        queryset = queryset.filter(search_query).distinct()
    return queryset


def filter_invoice_effective_status(queryset, status_value):
    base = SupplierInvoice.objects.exclude(
        status__in=(SupplierInvoice.Status.DRAFT, SupplierInvoice.Status.CANCELLED)
    )
    if status_value == SupplierInvoice.Status.DRAFT:
        return queryset.filter(status=SupplierInvoice.Status.DRAFT)
    if status_value == SupplierInvoice.Status.CANCELLED:
        return queryset.filter(status=SupplierInvoice.Status.CANCELLED)
    if status_value not in {
        SupplierInvoice.Status.UNPAID,
        SupplierInvoice.Status.PARTIALLY_PAID,
        SupplierInvoice.Status.PAID,
        SupplierInvoice.Status.OVERDUE,
    }:
        raise ValidationError({"status": "Choose a valid supplier invoice status."})

    money_field = DecimalField(max_digits=14, decimal_places=2)
    payments = (
        PaymentAllocation.objects.filter(
            invoice_id=OuterRef("pk"),
            payment__reversed_at__isnull=True,
        )
        .values("invoice_id")
        .annotate(total=Sum("amount_ugx"))
        .values("total")
    )
    credits = (
        SupplierCreditNote.objects.filter(invoice_id=OuterRef("pk"))
        .values("invoice_id")
        .annotate(total=Sum("amount_ugx"))
        .values("total")
    )
    queryset = base.filter(pk__in=queryset.values("pk")).annotate(
        _paid=Coalesce(
            Subquery(payments, output_field=money_field),
            Value(Decimal("0.00"), output_field=money_field),
        ),
        _credits=Coalesce(
            Subquery(credits, output_field=money_field),
            Value(Decimal("0.00"), output_field=money_field),
        ),
    ).annotate(_balance=F("total_ugx") - F("_paid") - F("_credits"))

    if status_value == SupplierInvoice.Status.PAID:
        return queryset.filter(_balance__lte=0)
    if status_value == SupplierInvoice.Status.PARTIALLY_PAID:
        return queryset.filter(_balance__gt=0, _balance__lt=F("total_ugx"))
    if status_value == SupplierInvoice.Status.OVERDUE:
        return queryset.filter(
            _balance__gte=F("total_ugx"),
            due_date__lt=timezone.localdate(),
        )
    return queryset.filter(
        _balance__gte=F("total_ugx"),
    ).filter(Q(due_date__isnull=True) | Q(due_date__gte=timezone.localdate()))


class SupplierCategoryList(PurchasingAPIView):
    roles_by_method = {"GET": READ_ROLES, "POST": (MANAGER, PROCUREMENT)}

    def get(self, request):
        return Response(
            SupplierCategorySerializer(
                SupplierCategory.objects.order_by("name"), many=True
            ).data
        )

    def post(self, request):
        serializer = SupplierCategorySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class SupplierList(PurchasingAPIView):
    roles_by_method = {"GET": READ_ROLES, "POST": (MANAGER, PROCUREMENT)}
    parser_classes = (JSONParser, MultiPartParser, FormParser)

    def get(self, request):
        queryset = Supplier.objects.select_related("category").prefetch_related(
            "invoices__payment_allocations", "invoices__credit_notes", "products"
        )
        if request.query_params.get("status") == "active":
            queryset = queryset.filter(is_active=True)
        elif request.query_params.get("status") == "inactive":
            queryset = queryset.filter(is_active=False)
        search = request.query_params.get("q", "").strip()
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search)
                | Q(contact_person__icontains=search)
                | Q(phone__icontains=search)
                | Q(email__icontains=search)
                | Q(tin__icontains=search)
            )
        return list_response(request, queryset, SupplierSerializer)

    def post(self, request):
        serializer = SupplierSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        supplier = serializer.save()
        audit(request.user, "supplier", supplier.pk, "created")
        return Response(
            SupplierSerializer(supplier).data, status=status.HTTP_201_CREATED
        )


class SupplierDetail(PurchasingAPIView):
    roles_by_method = {
        "GET": READ_ROLES,
        "PATCH": (MANAGER, PROCUREMENT, ACCOUNTANT),
    }

    def get_object(self, pk):
        return get_object_or_404(Supplier.objects.select_related("category"), pk=pk)

    def get(self, request, pk):
        supplier = self.get_object(pk)
        return Response(
            SupplierSerializer(
                supplier,
                context={"request": request},
            ).data
        )

    def patch(self, request, pk):
        supplier = self.get_object(pk)
        serializer = SupplierSerializer(
            supplier, data=request.data, partial=True, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        supplier = serializer.save()
        audit(request.user, "supplier", supplier.pk, "updated")
        return Response(SupplierSerializer(supplier).data)


class PurchasingItemList(PurchasingAPIView):
    roles_by_method = {"GET": READ_ROLES, "POST": (MANAGER, PROCUREMENT)}

    def get(self, request):
        queryset = PurchasingItem.objects.select_related(
            "linked_menu_product", "expense_account"
        )
        search = request.query_params.get("q", "").strip()
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search)
                | Q(sku__icontains=search)
                | Q(category__icontains=search)
            )
        if request.query_params.get("status") == "active":
            queryset = queryset.filter(is_active=True)
        elif request.query_params.get("status") == "inactive":
            queryset = queryset.filter(is_active=False)
        return list_response(request, queryset, PurchasingItemSerializer)

    def post(self, request):
        serializer = PurchasingItemSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        item = serializer.save()
        audit(request.user, "purchasing_item", item.pk, "created")
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class PurchasingItemDetail(PurchasingAPIView):
    roles_by_method = {
        "GET": READ_ROLES,
        "PATCH": (MANAGER, PROCUREMENT),
    }

    def patch(self, request, pk):
        item = get_object_or_404(PurchasingItem, pk=pk)
        serializer = PurchasingItemSerializer(item, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        item = serializer.save()
        audit(request.user, "purchasing_item", item.pk, "updated")
        return Response(serializer.data)


class PurchaseOrderList(PurchasingAPIView):
    roles_by_method = {"GET": READ_ROLES, "POST": (MANAGER, PROCUREMENT)}

    def get(self, request):
        queryset = PurchaseOrder.objects.select_related("supplier", "created_by").prefetch_related(
            "items__item", "approvals__decided_by"
        )
        queryset = filter_queryset(
            queryset,
            request,
            date_field="order_date",
            item_field="items__item_id",
            search_fields=("number", "supplier__name"),
        )
        return list_response(request, queryset, PurchaseOrderSerializer)

    def post(self, request):
        serializer = PurchaseOrderSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        order = serializer.save()
        audit(request.user, "purchase_order", order.pk, "created")
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class PurchaseOrderDetail(PurchasingAPIView):
    roles_by_method = {"GET": READ_ROLES, "PATCH": (MANAGER, PROCUREMENT)}

    def get_object(self, pk):
        return get_object_or_404(
            PurchaseOrder.objects.select_related("supplier", "created_by").prefetch_related(
                "items__item", "approvals__decided_by"
            ),
            pk=pk,
        )

    def get(self, request, pk):
        return Response(PurchaseOrderSerializer(self.get_object(pk)).data)

    def patch(self, request, pk):
        order = self.get_object(pk)
        serializer = PurchaseOrderSerializer(
            order, data=request.data, partial=True, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        order = serializer.save()
        audit(request.user, "purchase_order", order.pk, "updated")
        return Response(PurchaseOrderSerializer(order).data)


class PurchaseOrderAction(PurchasingAPIView):
    roles_by_method = {
        "POST": (MANAGER, PROCUREMENT),
    }

    def post(self, request, pk, action):
        if action == "submit":
            order = submit_purchase_order(pk, request.user)
        elif action == "approve":
            if not request.user.is_superuser and not request.user.groups.filter(
                name=MANAGER
            ).exists():
                return Response(
                    {"detail": "Only purchase managers can approve or reject orders."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            order = decide_purchase_order(
                pk,
                request.user,
                request.data.get("decision"),
                request.data.get("notes", ""),
            )
        elif action == "mark-ordered":
            order = mark_purchase_order_ordered(pk, request.user)
        elif action == "cancel":
            with transaction.atomic():
                order = get_object_or_404(
                    PurchaseOrder.objects.select_for_update(), pk=pk
                )
                if order.status in (
                    PurchaseOrder.Status.FULLY_RECEIVED,
                    PurchaseOrder.Status.CANCELLED,
                ):
                    raise ValidationError(
                        {"detail": "This order cannot be cancelled in its current state."}
                    )
                order.status = PurchaseOrder.Status.CANCELLED
                order.save(update_fields=("status", "updated_at"))
                audit(request.user, "purchase_order", order.pk, "cancelled")
        else:
            return Response({"detail": "Unknown purchase order action."}, status=404)
        return Response(PurchaseOrderSerializer(order).data)


class GoodsReceiptList(PurchasingAPIView):
    roles_by_method = {"GET": READ_ROLES, "POST": (MANAGER, STOREKEEPER)}

    def get(self, request):
        queryset = GoodsReceipt.objects.select_related(
            "purchase_order__supplier", "received_by"
        ).prefetch_related("items__purchase_order_line__item")
        queryset = filter_queryset(
            queryset,
            request,
            date_field="received_date",
            item_field="items__purchase_order_line__item_id",
            search_fields=(
                "number",
                "purchase_order__number",
                "purchase_order__supplier__name",
            ),
        )
        return list_response(request, queryset, GoodsReceiptSerializer)

    def post(self, request):
        serializer = GoodsReceiptSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        receipt = serializer.save()
        audit(request.user, "goods_receipt", receipt.pk, "created")
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class GoodsReceiptConfirm(PurchasingAPIView):
    roles_by_method = {"POST": (MANAGER, STOREKEEPER)}

    def post(self, request, pk):
        receipt = confirm_goods_receipt(pk, request.user)
        return Response(GoodsReceiptSerializer(receipt).data)


class SupplierInvoiceList(PurchasingAPIView):
    roles_by_method = {
        "GET": READ_ROLES,
        "POST": (MANAGER, ACCOUNTANT),
    }
    parser_classes = (JSONParser, MultiPartParser, FormParser)

    def get(self, request):
        queryset = SupplierInvoice.objects.select_related(
            "supplier", "purchase_order", "created_by"
        ).prefetch_related("items__item", "payment_allocations__payment", "credit_notes")
        queryset = filter_queryset(
            queryset,
            request,
            date_field="invoice_date",
            item_field="items__item_id",
            search_fields=(
                "supplier_invoice_number",
                "supplier__name",
                "purchase_order__number",
            ),
            status_field=None,
        )
        invoice_status = request.query_params.get("status")
        if invoice_status:
            queryset = filter_invoice_effective_status(queryset, invoice_status)
        return list_response(request, queryset, SupplierInvoiceSerializer)

    def post(self, request):
        serializer = SupplierInvoiceSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        invoice = serializer.save()
        audit(request.user, "supplier_invoice", invoice.pk, "created")
        return Response(
            SupplierInvoiceSerializer(invoice).data,
            status=status.HTTP_201_CREATED,
        )


class SupplierInvoiceDetail(PurchasingAPIView):
    roles_by_method = {
        "GET": READ_ROLES,
        "PATCH": (MANAGER, ACCOUNTANT),
    }

    def get_object(self, pk):
        return get_object_or_404(
            SupplierInvoice.objects.select_related("supplier", "purchase_order").prefetch_related(
                "items__item", "payment_allocations__payment", "credit_notes"
            ),
            pk=pk,
        )

    def get(self, request, pk):
        return Response(SupplierInvoiceSerializer(self.get_object(pk)).data)

    def patch(self, request, pk):
        invoice = self.get_object(pk)
        serializer = SupplierInvoiceSerializer(
            invoice, data=request.data, partial=True, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        invoice = serializer.save()
        audit(request.user, "supplier_invoice", invoice.pk, "updated")
        return Response(SupplierInvoiceSerializer(invoice).data)


class SupplierInvoiceAction(PurchasingAPIView):
    required_roles = (MANAGER, ACCOUNTANT)

    def post(self, request, pk, action):
        if action == "post":
            invoice = post_supplier_invoice(pk, request.user)
        elif action == "cancel":
            with transaction.atomic():
                invoice = get_object_or_404(
                    SupplierInvoice.objects.select_for_update(), pk=pk
                )
                if invoice.status != SupplierInvoice.Status.DRAFT:
                    raise ValidationError(
                        {"detail": "Only draft supplier invoices can be cancelled."}
                    )
                invoice.status = SupplierInvoice.Status.CANCELLED
                invoice.save(update_fields=("status",))
                audit(request.user, "supplier_invoice", invoice.pk, "cancelled")
        else:
            return Response({"detail": "Unknown supplier invoice action."}, status=404)
        return Response(SupplierInvoiceSerializer(invoice).data)


class SupplierInvoiceAttachment(PurchasingAPIView):
    parser_classes = (MultiPartParser, FormParser)
    roles_by_method = {
        "GET": READ_ROLES,
        "POST": (MANAGER, ACCOUNTANT),
    }

    def get(self, request, pk):
        invoice = get_object_or_404(SupplierInvoice, pk=pk)
        if not invoice.attachment:
            return Response({"detail": "This invoice has no attachment."}, status=404)
        return FileResponse(
            invoice.attachment.open("rb"),
            as_attachment=True,
            filename=invoice.attachment.name.rsplit("/", 1)[-1],
        )

    def post(self, request, pk):
        invoice = get_object_or_404(SupplierInvoice, pk=pk)
        if invoice.status == SupplierInvoice.Status.CANCELLED:
            raise ValidationError({"detail": "Cancelled invoices cannot be changed."})
        attachment = request.FILES.get("attachment")
        if not attachment:
            raise ValidationError({"attachment": "Select an invoice PDF or image."})
        if attachment.size > 10 * 1024 * 1024:
            raise ValidationError({"attachment": "The attachment must be 10 MB or smaller."})
        if attachment.content_type not in {
            "application/pdf",
            "image/jpeg",
            "image/png",
            "image/webp",
        }:
            raise ValidationError(
                {"attachment": "Upload a PDF, JPEG, PNG, or WebP invoice file."}
            )
        if invoice.attachment:
            invoice.attachment.delete(save=False)
        invoice.attachment = attachment
        invoice.save(update_fields=("attachment",))
        audit(request.user, "supplier_invoice", invoice.pk, "attachment_uploaded")
        return Response(SupplierInvoiceSerializer(invoice).data)


class SupplierPaymentList(PurchasingAPIView):
    roles_by_method = {
        "GET": READ_ROLES,
        "POST": (MANAGER, ACCOUNTANT),
    }

    def get(self, request):
        queryset = SupplierPayment.objects.select_related(
            "supplier", "payment_account", "recorded_by"
        ).prefetch_related("allocations__invoice")
        queryset = filter_queryset(
            queryset,
            request,
            date_field="payment_date",
            item_field="allocations__invoice__items__item_id",
            search_fields=("number", "supplier__name", "transaction_reference"),
            status_field=None,
        )
        payment_status = request.query_params.get("status")
        if payment_status == "reversed":
            queryset = queryset.filter(reversed_at__isnull=False)
        elif payment_status == "posted":
            queryset = queryset.filter(reversed_at__isnull=True)
        elif payment_status:
            raise ValidationError({"status": "Choose posted or reversed."})
        return list_response(request, queryset, SupplierPaymentSerializer)

    def post(self, request):
        serializer = SupplierPaymentSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            payment = serializer.save()
            post_supplier_payment(payment.pk, request.user)
        payment = SupplierPayment.objects.select_related(
            "supplier", "payment_account"
        ).prefetch_related("allocations__invoice").get(pk=payment.pk)
        return Response(
            SupplierPaymentSerializer(payment).data,
            status=status.HTTP_201_CREATED,
        )


class SupplierPaymentReverse(PurchasingAPIView):
    required_roles = (MANAGER, ACCOUNTANT)

    def post(self, request, pk):
        reason = request.data.get("reason", "").strip()
        if not reason:
            raise ValidationError({"reason": "Enter a reason for reversing this payment."})
        payment = reverse_supplier_payment(pk, request.user, reason)
        return Response(
            SupplierPaymentSerializer(
                payment,
                context={"request": request},
            ).data
        )


class PurchaseReturnList(PurchasingAPIView):
    roles_by_method = {
        "GET": READ_ROLES,
        "POST": (MANAGER, STOREKEEPER, ACCOUNTANT),
    }

    def get(self, request):
        queryset = PurchaseReturn.objects.select_related(
            "supplier", "purchase_order", "invoice", "authorized_by"
        ).prefetch_related("items__goods_receipt_line__purchase_order_line__item")
        queryset = filter_queryset(
            queryset,
            request,
            date_field="return_date",
            item_field=(
                "items__goods_receipt_line__purchase_order_line__item_id"
            ),
            search_fields=("number", "supplier__name", "purchase_order__number"),
        )
        return list_response(request, queryset, PurchaseReturnSerializer)

    def post(self, request):
        serializer = PurchaseReturnSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        purchase_return = serializer.save()
        audit(request.user, "purchase_return", purchase_return.pk, "created")
        return Response(
            PurchaseReturnSerializer(purchase_return).data,
            status=status.HTTP_201_CREATED,
        )


class PurchaseReturnPost(PurchasingAPIView):
    required_roles = (MANAGER, ACCOUNTANT, STOREKEEPER)

    def post(self, request, pk):
        purchase_return = post_purchase_return(pk, request.user)
        return Response(PurchaseReturnSerializer(purchase_return).data)


class FinanceAccountList(PurchasingAPIView):
    def get(self, request):
        accounts = FinanceAccount.objects.filter(is_active=True).order_by("code")
        return Response(FinanceAccountSerializer(accounts, many=True).data)


class PurchasingSettingsView(PurchasingAPIView):
    roles_by_method = {"GET": READ_ROLES, "PATCH": (MANAGER, ACCOUNTANT)}

    def get(self, request):
        return Response(
            PurchasingSettingsSerializer(purchasing_settings()).data
        )

    def patch(self, request):
        settings_obj = purchasing_settings()
        serializer = PurchasingSettingsSerializer(
            settings_obj, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        settings_obj = serializer.save(updated_by=request.user)
        audit(request.user, "purchasing_settings", settings_obj.pk, "updated")
        return Response(serializer.data)


class SupplierStatement(PurchasingAPIView):
    def get(self, request, pk):
        supplier = get_object_or_404(Supplier, pk=pk)
        invoices = SupplierInvoice.objects.filter(supplier=supplier).exclude(
            status__in=(SupplierInvoice.Status.DRAFT, SupplierInvoice.Status.CANCELLED)
        )
        entries = []
        for invoice in invoices:
            entries.append(
                {
                    "date": invoice.invoice_date,
                    "type": "invoice",
                    "reference": invoice.supplier_invoice_number,
                    "description": "Supplier invoice",
                    "debit_ugx": str(invoice.total_ugx),
                    "credit_ugx": "0.00",
                }
            )
            for allocation in invoice.payment_allocations.filter(
                payment__reversed_at__isnull=True
            ).select_related("payment"):
                entries.append(
                    {
                        "date": allocation.payment.payment_date,
                        "type": "payment",
                        "reference": allocation.payment.number,
                        "description": "Supplier payment",
                        "debit_ugx": "0.00",
                        "credit_ugx": str(allocation.amount_ugx),
                    }
                )
            for credit in invoice.credit_notes.all():
                entries.append(
                    {
                        "date": credit.created_at.date(),
                        "type": "credit_note",
                        "reference": credit.number,
                        "description": "Supplier credit note",
                        "debit_ugx": "0.00",
                        "credit_ugx": str(credit.amount_ugx),
                    }
                )
        entries.sort(key=lambda row: (row["date"], row["reference"]))
        return Response(
            {
                "supplier": SupplierSerializer(supplier).data,
                "entries": entries,
                "outstanding_balance_ugx": str(
                    SupplierSerializer(supplier).data["outstanding_balance_ugx"]
                ),
            }
        )


class SupplierDashboard(PurchasingAPIView):
    def get(self, request):
        start, end = parse_report_dates(request)
        posted_invoices = SupplierInvoice.objects.exclude(
            status__in=(SupplierInvoice.Status.DRAFT, SupplierInvoice.Status.CANCELLED)
        )
        period_invoices = posted_invoices.filter(invoice_date__range=(start, end))
        period_payments = SupplierPayment.objects.filter(
            payment_date__range=(start, end), reversed_at__isnull=True
        )
        current_outstanding = Decimal("0.00")
        for invoice in posted_invoices.prefetch_related(
            "payment_allocations", "credit_notes"
        ):
            current_outstanding += invoice_outstanding(invoice)

        pending_orders = PurchaseOrder.objects.filter(
            status__in=(PurchaseOrder.Status.PENDING_APPROVAL, PurchaseOrder.Status.APPROVED)
        )
        awaiting_delivery = PurchaseOrder.objects.filter(
            status__in=(
                PurchaseOrder.Status.ORDERED,
                PurchaseOrder.Status.PARTIALLY_RECEIVED,
            )
        )
        monthly = (
            posted_invoices.filter(invoice_date__gte=end - timedelta(days=365))
            .annotate(month=TruncMonth("invoice_date"))
            .values("month")
            .annotate(total=Sum("total_ugx"), count=Count("id"))
            .order_by("month")
        )
        recent_invoices = posted_invoices.select_related("supplier").order_by(
            "-invoice_date", "-pk"
        )[:6]
        unpaid = [
            row
            for row in posted_invoices.select_related("supplier").prefetch_related(
                "payment_allocations", "credit_notes"
            )
            if invoice_outstanding(row) > 0
        ][:6]
        return Response(
            {
                "range": {"start": start, "end": end},
                "metrics": {
                    "total_purchases_ugx": period_invoices.aggregate(
                        total=Sum("total_ugx")
                    )["total"]
                    or Decimal("0.00"),
                    "total_spent_ugx": period_payments.aggregate(
                        total=Sum("amount_ugx")
                    )["total"]
                    or Decimal("0.00"),
                    "outstanding_supplier_balances_ugx": current_outstanding,
                    "active_suppliers": Supplier.objects.filter(is_active=True).count(),
                    "pending_purchase_orders": pending_orders.count(),
                    "orders_awaiting_delivery": awaiting_delivery.count(),
                    "unpaid_supplier_invoices": len(unpaid),
                    "payments_this_month_ugx": SupplierPayment.objects.filter(
                        payment_date__year=end.year,
                        payment_date__month=end.month,
                        reversed_at__isnull=True,
                    ).aggregate(total=Sum("amount_ugx"))["total"]
                    or Decimal("0.00"),
                },
                "monthly_trend": list(monthly),
                "recent_purchases": SupplierInvoiceSerializer(
                    recent_invoices, many=True
                ).data,
                "recent_payments": SupplierPaymentSerializer(
                    period_payments.select_related("supplier", "payment_account")
                    .prefetch_related("allocations__invoice")
                    .order_by("-payment_date", "-pk")[:6],
                    many=True,
                ).data,
                "pending_deliveries": PurchaseOrderSerializer(
                    awaiting_delivery.select_related("supplier").prefetch_related(
                        "items__item"
                    )[:6],
                    many=True,
                ).data,
                "outstanding_invoices": SupplierInvoiceSerializer(
                    unpaid, many=True
                ).data,
            }
        )


def invoice_report_status(invoice):
    if invoice.status in (
        SupplierInvoice.Status.DRAFT,
        SupplierInvoice.Status.CANCELLED,
    ):
        return invoice.status
    balance = invoice_outstanding(invoice)
    if balance <= 0:
        return SupplierInvoice.Status.PAID
    if balance < invoice.total_ugx:
        return SupplierInvoice.Status.PARTIALLY_PAID
    if invoice.due_date and invoice.due_date < timezone.localdate():
        return SupplierInvoice.Status.OVERDUE
    return SupplierInvoice.Status.UNPAID


class PurchasingReport(PurchasingAPIView):
    def get(self, request):
        report_type = request.query_params.get("type", "purchase_summary")
        start, end = parse_report_dates(request)
        supplier_id = request.query_params.get("supplier")
        posted_invoices = SupplierInvoice.objects.exclude(
            status__in=(SupplierInvoice.Status.DRAFT, SupplierInvoice.Status.CANCELLED)
        )
        rows = []
        if report_type == "purchase_summary":
            invoices = posted_invoices.filter(invoice_date__range=(start, end))
            if supplier_id:
                invoices = invoices.filter(supplier_id=supplier_id)
            rows = [
                ["Date", "Supplier", "Invoice", "Status", "Total UGX"],
                *[
                    [
                        str(row.invoice_date),
                        row.supplier.name,
                        row.supplier_invoice_number,
                        invoice_report_status(row),
                        str(row.total_ugx),
                    ]
                    for row in invoices.select_related("supplier")
                ],
            ]
        elif report_type == "supplier_balances":
            rows = [["Supplier", "Phone", "Outstanding UGX"]]
            suppliers = Supplier.objects.filter(is_active=True).prefetch_related(
                "invoices__payment_allocations", "invoices__credit_notes"
            )
            for supplier in suppliers:
                balance = sum(
                    (
                        invoice_outstanding(invoice)
                        for invoice in supplier.invoices.exclude(
                            status__in=(
                                SupplierInvoice.Status.DRAFT,
                                SupplierInvoice.Status.CANCELLED,
                            )
                        )
                    ),
                    Decimal("0.00"),
                )
                rows.append([supplier.name, supplier.phone, str(balance)])
        elif report_type == "payments":
            payments = SupplierPayment.objects.filter(
                payment_date__range=(start, end), reversed_at__isnull=True
            )
            if supplier_id:
                payments = payments.filter(supplier_id=supplier_id)
            rows = [
                ["Date", "Supplier", "Payment", "Method", "Amount UGX"],
                *[
                    [
                        str(row.payment_date),
                        row.supplier.name,
                        row.number,
                        row.method,
                        str(row.amount_ugx),
                    ]
                    for row in payments.select_related("supplier")
                ],
            ]
        elif report_type == "goods_received":
            receipts = GoodsReceipt.objects.filter(
                status=GoodsReceipt.Status.CONFIRMED,
                received_date__range=(start, end),
            )
            if supplier_id:
                receipts = receipts.filter(purchase_order__supplier_id=supplier_id)
            rows = [
                ["Date", "Receipt", "Purchase order", "Supplier"],
                *[
                    [
                        str(row.received_date),
                        row.number,
                        row.purchase_order.number,
                        row.purchase_order.supplier.name,
                    ]
                    for row in receipts.select_related(
                        "purchase_order__supplier"
                    )
                ],
            ]
        elif report_type == "returns":
            returns = PurchaseReturn.objects.filter(
                status=PurchaseReturn.Status.POSTED,
                return_date__range=(start, end),
            )
            if supplier_id:
                returns = returns.filter(supplier_id=supplier_id)
            rows = [
                ["Date", "Return", "Supplier", "Purchase order"],
                *[
                    [
                        str(row.return_date),
                        row.number,
                        row.supplier.name,
                        row.purchase_order.number,
                    ]
                    for row in returns.select_related("supplier", "purchase_order")
                ],
            ]
        elif report_type == "price_comparison":
            items = PurchasingItem.objects.filter(is_active=True).prefetch_related(
                "purchase_order_lines__purchase_order__supplier"
            )
            rows = [["Item", "Supplier", "Last unit price UGX", "Date"]]
            for item in items:
                for line in item.purchase_order_lines.filter(
                    purchase_order__order_date__range=(start, end)
                ).select_related("purchase_order__supplier").order_by(
                    "-purchase_order__order_date"
                )[:1]:
                    rows.append(
                        [
                            item.name,
                            line.purchase_order.supplier.name,
                            str(line.unit_price_ugx),
                            str(line.purchase_order.order_date),
                        ]
                    )
        elif report_type == "product_spend":
            lines = (
                SupplierInvoiceLine.objects.filter(
                    invoice__in=posted_invoices,
                    invoice__invoice_date__range=(start, end),
                    item__isnull=False,
                )
                .values("item__name", "item__sku", "unit_of_measure")
                .annotate(
                    quantity=Sum("quantity"),
                    amount=Sum("line_total_ugx"),
                )
                .order_by("item__name")
            )
            rows = [
                ["Item", "SKU", "Unit", "Quantity purchased", "Total UGX"],
                *[
                    [
                        row["item__name"],
                        row["item__sku"] or "",
                        row["unit_of_measure"],
                        str(row["quantity"]),
                        str(row["amount"]),
                    ]
                    for row in lines
                ],
            ]
        elif report_type == "monthly_spend":
            monthly = (
                posted_invoices.filter(invoice_date__range=(start, end))
                .annotate(month=TruncMonth("invoice_date"))
                .values("month")
                .annotate(total=Sum("total_ugx"), count=Count("id"))
                .order_by("month")
            )
            rows = [
                ["Month", "Invoices", "Total UGX"],
                *[
                    [row["month"].strftime("%Y-%m"), row["count"], str(row["total"])]
                    for row in monthly
                ],
            ]
        elif report_type in ("unpaid_invoices", "overdue_invoices"):
            invoices = posted_invoices.filter(invoice_date__range=(start, end))
            if supplier_id:
                invoices = invoices.filter(supplier_id=supplier_id)
            rows = [[
                "Supplier",
                "Invoice",
                "Invoice date",
                "Due date",
                "Total UGX",
                "Paid / credited UGX",
                "Outstanding UGX",
            ]]
            for invoice in invoices.select_related("supplier").prefetch_related(
                "payment_allocations__payment", "credit_notes"
            ):
                outstanding = invoice_outstanding(invoice)
                if outstanding <= 0:
                    continue
                if report_type == "overdue_invoices" and (
                    not invoice.due_date or invoice.due_date >= timezone.localdate()
                ):
                    continue
                rows.append(
                    [
                        invoice.supplier.name,
                        invoice.supplier_invoice_number,
                        str(invoice.invoice_date),
                        str(invoice.due_date or ""),
                        str(invoice.total_ugx),
                        str(invoice.total_ugx - outstanding),
                        str(outstanding),
                    ]
                )
        elif report_type == "supplier_performance":
            suppliers = Supplier.objects.filter(is_active=True).order_by("name")
            if supplier_id:
                suppliers = suppliers.filter(pk=supplier_id)
            rows = [[
                "Supplier",
                "Orders",
                "Fully received",
                "On-time deliveries",
                "Billed UGX",
                "Paid UGX",
                "Outstanding UGX",
            ]]
            for supplier in suppliers:
                orders = list(
                    PurchaseOrder.objects.filter(
                        supplier=supplier,
                        order_date__range=(start, end),
                    ).prefetch_related("receipts")
                )
                fully_received = [order for order in orders if order.status == PurchaseOrder.Status.FULLY_RECEIVED]
                on_time = sum(
                    1
                    for order in fully_received
                    if order.expected_delivery_date
                    and order.receipts.filter(
                        status=GoodsReceipt.Status.CONFIRMED,
                        received_date__gt=order.expected_delivery_date,
                    ).count() == 0
                )
                supplier_invoices = posted_invoices.filter(
                    supplier=supplier,
                    invoice_date__range=(start, end),
                ).prefetch_related("payment_allocations__payment", "credit_notes")
                billed = sum(
                    (invoice.total_ugx for invoice in supplier_invoices),
                    Decimal("0.00"),
                )
                outstanding = sum(
                    (invoice_outstanding(invoice) for invoice in supplier_invoices),
                    Decimal("0.00"),
                )
                paid = sum(
                    (
                        allocation.amount_ugx
                        for invoice in supplier_invoices
                        for allocation in invoice.payment_allocations.all()
                        if allocation.payment.reversed_at is None
                    ),
                    Decimal("0.00"),
                )
                rows.append(
                    [
                        supplier.name,
                        len(orders),
                        len(fully_received),
                        on_time,
                        str(billed),
                        str(paid),
                        str(outstanding),
                    ]
                )
        else:
            raise ValidationError({"type": "Unknown report type."})

        report_format = request.query_params.get("export", "csv")
        if report_format == "csv":
            response = HttpResponse(content_type="text/csv; charset=utf-8")
            writer = csv.writer(response)
            writer.writerows([[csv_safe_value(value) for value in row] for row in rows])
        elif report_format == "xlsx":
            response = HttpResponse(
                report_xlsx(rows),
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        elif report_format == "pdf":
            response = HttpResponse(report_pdf(rows, report_type, start, end), content_type="application/pdf")
        else:
            raise ValidationError({"format": "Choose csv, xlsx, or pdf."})
        response["Content-Disposition"] = (
            f'attachment; filename="purchasing-{report_type}-{start}-{end}.{report_format}"'
        )
        return response


class PurchasingAuditLogList(PurchasingAPIView):
    def get(self, request):
        object_type = request.query_params.get("object_type")
        object_id = request.query_params.get("object_id")
        logs = PurchaseAuditLog.objects.select_related("actor")
        if object_type:
            logs = logs.filter(object_type=object_type)
        if object_id:
            logs = logs.filter(object_id=object_id)
        return Response(
            [
                {
                    "id": entry.id,
                    "object_type": entry.object_type,
                    "object_id": entry.object_id,
                    "action": entry.action,
                    "details": entry.details,
                    "actor": entry.actor.get_full_name() or entry.actor.get_username(),
                    "created_at": entry.created_at,
                }
                for entry in logs[:100]
            ]
        )


class InventoryOverview(PurchasingAPIView):
    def get(self, request):
        items = PurchasingItem.objects.filter(is_active=True)
        inventory_value = sum(
            (
                row.quantity_on_hand * row.average_unit_cost_ugx
                for row in items
            ),
            Decimal("0.00"),
        )
        low_stock = [
            {
                "id": row.id,
                "name": row.name,
                "sku": row.sku,
                "quantity": str(row.quantity_on_hand),
                "reorder_level": str(row.reorder_level),
                "unit": row.unit_of_measure,
            }
            for row in items
            if row.reorder_level > 0 and row.quantity_on_hand <= row.reorder_level
        ]
        recent = InventoryStockMovement.objects.select_related(
            "item", "location", "created_by"
        ).order_by("-created_at")[:10]
        return Response(
            {
                "metrics": {
                    "total_products": items.count(),
                    "inventory_value": inventory_value,
                    "low_stock": len(low_stock),
                    "out_of_stock": items.filter(quantity_on_hand=0).count(),
                    "stock_received": InventoryStockMovement.objects.filter(
                        movement_type__in=("receipt", "opening")
                    ).aggregate(
                        total=Sum("quantity_in")
                    )["total"]
                    or Decimal("0"),
                    "stock_issued": InventoryStockMovement.objects.filter(
                        quantity_out__gt=0
                    ).aggregate(
                        total=Sum("quantity_out")
                    )["total"]
                    or Decimal("0"),
                },
                "low_stock_items": low_stock,
                "recent_movements": [
                    {
                        "reference": row.reference,
                        "item": row.item.name,
                        "location": row.location.name,
                        "movement_type": row.movement_type,
                        "quantity_in": str(row.quantity_in),
                        "quantity_out": str(row.quantity_out),
                        "new_balance": str(row.new_balance),
                        "unit_cost": str(row.unit_cost_ugx),
                        "created_at": row.created_at,
                    }
                    for row in recent
                ],
                "stock_losses": StockLossRecord.objects.aggregate(
                    total=Sum("total_value_ugx")
                )["total"]
                or Decimal("0.00"),
            }
        )


class InventoryStockList(PurchasingAPIView):
    def get(self, request):
        queryset = PurchasingItem.objects.filter(is_active=True).select_related(
            "linked_menu_product"
        ).prefetch_related("inventory_batches__location")
        query = request.query_params.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(name__icontains=query) | Q(sku__icontains=query)
            )
        category = request.query_params.get("category")
        if category:
            queryset = queryset.filter(category=category)
        rows = []
        for item in queryset.order_by("name"):
            status_name = "out" if item.quantity_on_hand <= 0 else (
                "low" if item.reorder_level > 0 and item.quantity_on_hand <= item.reorder_level else "in"
            )
            rows.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "sku": item.sku,
                    "category": item.category,
                    "item_type": item.item_type,
                    "unit": item.unit_of_measure,
                    "quantity": str(item.quantity_on_hand),
                    "minimum": str(item.reorder_level),
                    "average_cost": str(item.average_unit_cost_ugx),
                    "stock_value": str(
                        item.quantity_on_hand * item.average_unit_cost_ugx
                    ),
                    "status": status_name,
                    "updated_at": item.updated_at,
                    "batches": [
                        {
                            "id": batch.id,
                            "number": batch.batch_number,
                            "location_id": batch.location_id,
                            "location": batch.location.name,
                            "expiry_date": batch.expiry_date,
                            "quantity_remaining": str(batch.quantity_remaining),
                        }
                        for batch in item.inventory_batches.all()
                        if batch.quantity_remaining > 0
                    ],
                }
            )
        return Response(rows)


class InventoryLocations(PurchasingAPIView):
    def get(self, request):
        return Response(
            [
                {
                    "id": row.id,
                    "name": row.name,
                    "code": row.code,
                    "location_type": row.location_type,
                    "is_active": row.is_active,
                }
                for row in InventoryLocation.objects.filter(is_active=True)
            ]
        )

    def post(self, request):
        name = str(request.data.get("name", "")).strip()
        code = str(request.data.get("code", "")).strip()
        if not name or not code:
            raise ValidationError({"detail": "Name and code are required."})
        location = InventoryLocation.objects.create(
            name=name,
            code=code,
            location_type=str(request.data.get("location_type", "store")),
        )
        return Response(
            {"id": location.id, "name": location.name, "code": location.code},
            status=status.HTTP_201_CREATED,
        )


def inventory_decimal(value, field, default="0"):
    try:
        normalized = Decimal(str(default if value in (None, "") else value))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ValidationError({field: "Enter a valid decimal number."}) from error
    if not normalized.is_finite():
        raise ValidationError({field: "Enter a finite decimal number."})
    return normalized


class InventoryMovementCreate(PurchasingAPIView):
    required_roles = PURCHASING_ROLES

    @transaction.atomic
    def post(self, request):
        idempotency_key = str(request.data.get("idempotency_key", "")).strip()
        if not idempotency_key:
            raise ValidationError(
                {"idempotency_key": "A unique request key is required."}
            )
        if len(idempotency_key) > 64:
            raise ValidationError({"idempotency_key": "The request key is too long."})
        item = get_object_or_404(
            PurchasingItem.objects.select_for_update(),
            pk=request.data.get("item"),
            is_active=True,
        )
        location = get_object_or_404(
            InventoryLocation,
            pk=request.data.get("location"),
            is_active=True,
        )
        batch_id = request.data.get("batch")
        batch = (
            get_object_or_404(
                InventoryStockBatch,
                pk=batch_id,
                item=item,
                location=location,
            )
            if batch_id
            else None
        )
        operation = str(request.data.get("operation", "")).lower()
        if batch and operation != "out":
            raise ValidationError({"batch": "A batch can only be selected for stock-out movements."})
        quantity = inventory_decimal(request.data.get("quantity"), "quantity")
        actual = (
            inventory_decimal(
                request.data.get("actual_quantity"), "actual_quantity", "-1"
            )
            if operation == "adjustment"
            else None
        )
        existing = InventoryStockMovement.objects.filter(
            idempotency_key=idempotency_key
        ).first()
        if existing:
            expected_types = {
                "in": InventoryStockMovement.MovementType.STOCK_INCREASE,
                "out": InventoryStockMovement.MovementType.ISSUE,
                "adjustment": InventoryStockMovement.MovementType.ADJUSTMENT,
            }
            adjustment_types = {
                InventoryStockMovement.MovementType.ADJUSTMENT,
                InventoryStockMovement.MovementType.POSITIVE_ADJUSTMENT,
                InventoryStockMovement.MovementType.NEGATIVE_ADJUSTMENT,
                InventoryStockMovement.MovementType.PHYSICAL_CORRECTION,
            }
            movement_type_matches = (
                existing.movement_type in adjustment_types
                if operation == "adjustment"
                else existing.movement_type == expected_types.get(operation)
            )
            if (
                existing.item_id != item.pk
                or existing.location_id != location.pk
                or not movement_type_matches
                or existing.reason != str(request.data.get("reason", "")).strip()
                or existing.batch_id != (batch.pk if batch else None)
            ):
                raise ValidationError(
                    {"idempotency_key": "This request key was already used for a different movement."}
                )
            if operation == "adjustment":
                if existing.new_balance != actual:
                    raise ValidationError(
                        {"idempotency_key": "This request key was already used for a different adjustment."}
                    )
            elif existing.quantity_in + existing.quantity_out != quantity:
                raise ValidationError(
                    {"idempotency_key": "This request key was already used for a different quantity."}
                )
            return Response(
                {
                    "reference": existing.reference,
                    "new_balance": str(existing.new_balance),
                }
            )
        raw_unit_cost = request.data.get("unit_cost")
        location_balance = InventoryStockBalance.objects.filter(
            item=item, location=location
        ).first()
        if raw_unit_cost not in (None, ""):
            unit_cost = inventory_decimal(raw_unit_cost, "unit_cost")
        elif batch:
            unit_cost = batch.unit_cost_ugx
        elif location_balance:
            unit_cost = location_balance.average_unit_cost_ugx
        else:
            unit_cost = item.average_unit_cost_ugx
        reason = str(request.data.get("reason", "")).strip()
        if operation != "adjustment" and quantity <= 0:
            raise ValidationError({"quantity": "Quantity must be greater than zero."})
        if not reason:
            raise ValidationError({"reason": "A reason is required for stock movements."})
        if unit_cost < 0:
            raise ValidationError({"unit_cost": "Unit cost cannot be negative."})
        adjustment_data = None
        if operation == "in":
            movement_type = InventoryStockMovement.MovementType.STOCK_INCREASE
            quantity_in, quantity_out = quantity, Decimal("0")
        elif operation == "out":
            movement_type = InventoryStockMovement.MovementType.ISSUE
            quantity_in, quantity_out = Decimal("0"), quantity
        elif operation == "adjustment":
            if actual < 0:
                raise ValidationError({"actual_quantity": "Enter a valid actual quantity."})
            balance = InventoryStockBalance.objects.select_for_update().filter(
                item=item,
                location=location,
            ).first()
            has_location_balances = InventoryStockBalance.objects.filter(
                item=item
            ).exists()
            system_quantity = (
                balance.quantity_on_hand
                if balance
                else (
                    item.quantity_on_hand
                    if not has_location_balances
                    else Decimal("0")
                )
            )
            difference = actual - system_quantity
            quantity_in = difference if difference > 0 else Decimal("0")
            quantity_out = -difference if difference < 0 else Decimal("0")
            if difference == 0:
                raise ValidationError(
                    {"actual_quantity": "The counted quantity matches the current balance."}
                )
            if "physical" in reason.lower() or "count" in reason.lower():
                movement_type = InventoryStockMovement.MovementType.PHYSICAL_CORRECTION
            elif difference > 0:
                movement_type = InventoryStockMovement.MovementType.POSITIVE_ADJUSTMENT
            else:
                movement_type = InventoryStockMovement.MovementType.NEGATIVE_ADJUSTMENT
            adjustment_data = (system_quantity, actual, difference)
        else:
            raise ValidationError({"operation": "Use in, out, or adjustment."})

        movement = post_inventory_movement(
            item=item,
            location=location,
            movement_type=movement_type,
            quantity_in=quantity_in,
            quantity_out=quantity_out,
            unit_cost_ugx=unit_cost,
            reason=reason,
            actor=request.user,
            approved_by=request.user,
            source_type="manual",
            source_id=idempotency_key,
            idempotency_key=idempotency_key,
            department=str(request.data.get("department", "")),
            batch=batch,
        )
        if adjustment_data and movement.source_id == idempotency_key:
            system_quantity, actual_quantity, difference = adjustment_data
            adjustment = StockAdjustmentRecord.objects.create(
                item=item,
                location=location,
                system_quantity=system_quantity,
                actual_quantity=actual_quantity,
                difference=difference,
                reason=reason[:32],
                notes=str(request.data.get("notes", "")),
                adjusted_by=request.user,
                approved_by=request.user,
            )
            InventoryStockMovement.objects.filter(pk=movement.pk).update(
                source_type="stock_adjustment",
                source_id=str(adjustment.pk),
            )
        InventoryAuditLog.objects.create(
            actor=request.user,
            action=f"inventory_{operation}",
            object_type="InventoryStockMovement",
            object_id=movement.reference,
            details={
                "item": item.id,
                "location": location.id,
                "quantity": str(quantity),
            },
        )
        return Response(
            {
                "reference": movement.reference,
                "new_balance": str(movement.new_balance),
            },
            status=status.HTTP_201_CREATED,
        )


class InventoryMovements(PurchasingAPIView):
    def get(self, request):
        filters = request.query_params
        queryset = InventoryStockMovement.objects.select_related(
            "item",
            "item__linked_menu_product",
            "location",
            "created_by",
            "approved_by",
            "supplier",
            "batch",
        )
        item_id = filters.get("product") or filters.get("item")
        if item_id:
            if not str(item_id).isdigit():
                raise ValidationError({"product": "Choose a valid inventory product."})
            queryset = queryset.filter(item_id=item_id)
        sku = filters.get("sku", "").strip()
        if sku:
            queryset = queryset.filter(item__sku__icontains=sku)
        category = filters.get("category", "").strip()
        if category:
            queryset = queryset.filter(item__category__icontains=category)
        movement_type = filters.get("movement_type", "").strip()
        if movement_type:
            valid_movement_types = {
                value for value, _ in InventoryStockMovement.MovementType.choices
            }
            if movement_type not in valid_movement_types:
                raise ValidationError({"movement_type": "Choose a supported movement type."})
            queryset = queryset.filter(movement_type=movement_type)
        location_id = filters.get("location", "").strip()
        if location_id:
            if not location_id.isdigit():
                raise ValidationError({"location": "Choose a valid inventory location."})
            queryset = queryset.filter(location_id=location_id)
        department = filters.get("department", "").strip()
        if department:
            queryset = queryset.filter(department__icontains=department)
        supplier = filters.get("supplier", "").strip()
        if supplier:
            queryset = queryset.filter(supplier__name__icontains=supplier)
        staff = filters.get("staff", "").strip()
        if staff:
            queryset = queryset.filter(
                Q(created_by__username__icontains=staff)
                | Q(created_by__first_name__icontains=staff)
                | Q(created_by__last_name__icontains=staff)
            )
        reference = filters.get("transaction", "").strip()
        if reference:
            queryset = queryset.filter(
                Q(reference__icontains=reference)
                | Q(source_id__icontains=reference)
            )
        search = filters.get("q", "").strip()
        if search:
            queryset = queryset.filter(
                Q(reference__icontains=search)
                | Q(item__name__icontains=search)
                | Q(item__sku__icontains=search)
                | Q(item__category__icontains=search)
                | Q(location__name__icontains=search)
                | Q(movement_type__icontains=search)
                | Q(reason__icontains=search)
                | Q(source_type__icontains=search)
                | Q(source_id__icontains=search)
                | Q(supplier__name__icontains=search)
                | Q(department__icontains=search)
                | Q(created_by__username__icontains=search)
                | Q(created_by__first_name__icontains=search)
                | Q(created_by__last_name__icontains=search)
            )
        start, end = parse_report_dates(request)
        queryset = queryset.filter(created_at__date__range=(start, end))
        queryset = queryset.order_by("-created_at", "-id")
        totals = queryset.aggregate(
            count=Count("id"),
            quantity_in=Coalesce(
                Sum("quantity_in"),
                Value(Decimal("0")),
                output_field=DecimalField(max_digits=18, decimal_places=3),
            ),
            quantity_out=Coalesce(
                Sum("quantity_out"),
                Value(Decimal("0")),
                output_field=DecimalField(max_digits=18, decimal_places=3),
            ),
            value=Coalesce(
                Sum("total_value_ugx"),
                Value(Decimal("0")),
                output_field=DecimalField(max_digits=18, decimal_places=2),
            ),
        )
        adjustment_count = queryset.filter(
            movement_type__in=(
                InventoryStockMovement.MovementType.ADJUSTMENT,
                InventoryStockMovement.MovementType.POSITIVE_ADJUSTMENT,
                InventoryStockMovement.MovementType.NEGATIVE_ADJUSTMENT,
                InventoryStockMovement.MovementType.PHYSICAL_CORRECTION,
                InventoryStockMovement.MovementType.CORRECTION,
            )
        ).count()
        loss_types = inventory_loss_movement_types()
        loss_count = queryset.filter(movement_type__in=loss_types).count()
        export_format = filters.get("export", "").lower()
        if export_format:
            export_rows = list(queryset)
            rows = [
                inventory_movement_table_row(row)
                for row in export_rows
            ]
            headers = [
                "Movement Reference",
                "Date and Time",
                "Product Name",
                "SKU",
                "Category",
                "Movement Type",
                "Quantity In",
                "Quantity Out",
                "Previous Balance",
                "New Balance",
                "Unit Cost",
                "Total Value",
                "Related Transaction",
                "Performed By",
                "Status",
                "Location",
                "Department",
                "Supplier",
                "Reason",
            ]
            table_rows = [headers, *rows]
            table_rows.append(
                [
                    "TOTAL",
                    "",
                    "",
                    "",
                    "",
                    "",
                    str(totals["quantity_in"]),
                    str(totals["quantity_out"]),
                    "",
                    "",
                    "",
                    str(totals["value"]),
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                ]
            )
            if export_format == "csv":
                response = HttpResponse(content_type="text/csv; charset=utf-8")
                response["Content-Disposition"] = (
                    f'attachment; filename="inventory-movements-{start}-{end}.csv"'
                )
                writer = csv.writer(response)
                writer.writerows(table_rows)
                return response
            if export_format == "xlsx":
                response = HttpResponse(
                    report_xlsx(table_rows),
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            elif export_format == "pdf":
                response = HttpResponse(
                    report_pdf(table_rows, "stock_movements", start, end),
                    content_type="application/pdf",
                )
            else:
                raise ValidationError({"export": "Choose csv, xlsx, or pdf."})
            response["Content-Disposition"] = (
                f'attachment; filename="inventory-movements-{start}-{end}.{export_format}"'
            )
            return response
        paginator = PurchasingPagination()
        page = paginator.paginate_queryset(queryset, request)
        return Response(
            {
                **paginator.get_paginated_response(
                    [inventory_movement_api_row(row) for row in page]
                ).data,
                "summary": {
                    "stock_in": str(totals["quantity_in"]),
                    "stock_out": str(totals["quantity_out"]),
                    "adjustments": adjustment_count,
                    "losses": loss_count,
                    "transactions": totals["count"],
                    "value": str(totals["value"]),
                },
                "period": {"start": start.isoformat(), "end": end.isoformat()},
            }
        )


class InventoryMovementDetail(PurchasingAPIView):
    def get(self, request, reference):
        movement = get_object_or_404(
            InventoryStockMovement.objects.select_related(
                "item",
                "item__linked_menu_product",
                "location",
                "created_by",
                "approved_by",
                "supplier",
                "batch",
            ),
            reference=reference,
        )
        data = inventory_movement_api_row(movement)
        data.update(
            {
                "product_image": (
                    movement.item.linked_menu_product.image_url
                    if movement.item.linked_menu_product_id
                    else ""
                ),
                "batch_number": movement.batch.batch_number if movement.batch else "",
                "expiry_date": movement.batch.expiry_date if movement.batch else None,
                "supplier": movement.supplier.name if movement.supplier else "",
                "approved_by": (
                    movement.approved_by.get_full_name()
                    or movement.approved_by.username
                    if movement.approved_by
                    else ""
                ),
                "supporting_document": "",
                "related_transaction": {
                    "type": movement.source_type,
                    "reference": movement.source_id,
                    "url": "",
                },
            }
        )
        if movement.source_type == "stock_loss" and movement.source_id.isdigit():
            loss = StockLossRecord.objects.filter(pk=int(movement.source_id)).first()
            if loss:
                data["supporting_document"] = loss.support_document_url
                data["reason"] = loss.notes or data["reason"]
                data["approved_by"] = (
                    loss.approved_by.get_full_name() or loss.approved_by.username
                    if loss.approved_by
                    else data["approved_by"]
                )
                data["related_transaction"]["reference"] = f"Loss #{loss.pk}"
        elif movement.source_type == "goods_receipt" and movement.source_id.isdigit():
            receipt = GoodsReceipt.objects.select_related(
                "purchase_order", "purchase_order__supplier"
            ).filter(pk=int(movement.source_id)).first()
            if receipt:
                data["supplier"] = receipt.purchase_order.supplier.name
                data["related_transaction"].update(
                    {
                        "reference": receipt.number,
                        "purchase_order": receipt.purchase_order.number,
                        "purchase_order_id": receipt.purchase_order_id,
                        "goods_receipt_id": receipt.pk,
                    }
                )
        elif movement.source_type == "purchase_return" and movement.source_id.isdigit():
            purchase_return = PurchaseReturn.objects.select_related("supplier").filter(
                pk=int(movement.source_id)
            ).first()
            if purchase_return:
                data["supplier"] = purchase_return.supplier.name
                data["related_transaction"].update(
                    {
                        "reference": purchase_return.number,
                        "purchase_order": purchase_return.purchase_order.number,
                        "purchase_order_id": purchase_return.purchase_order_id,
                    }
                )
        elif movement.source_type == "order" and movement.source_id.isdigit():
            order = Order.objects.filter(pk=int(movement.source_id)).first()
            if order:
                data["related_transaction"]["reference"] = order.number
        elif movement.source_type == "stock_adjustment" and movement.source_id.isdigit():
            adjustment = StockAdjustmentRecord.objects.filter(
                pk=int(movement.source_id)
            ).first()
            if adjustment:
                data["reason"] = adjustment.notes or adjustment.reason
                data["related_transaction"]["reference"] = f"Adjustment #{adjustment.pk}"
        elif movement.source_type == "transfer":
            transfer = InventoryStockTransfer.objects.select_related(
                "source_location", "destination_location"
            ).filter(reference=movement.source_id).first()
            if transfer:
                data["related_transaction"].update(
                    {
                        "reference": transfer.reference,
                        "source_location": transfer.source_location.name,
                        "destination_location": transfer.destination_location.name,
                    }
                )
        elif movement.source_type == "customer_return":
            customer_return = InventoryCustomerReturn.objects.filter(
                reference=movement.source_id
            ).first()
            if customer_return:
                data["related_transaction"]["reference"] = customer_return.reference
                data["reason"] = customer_return.reason
        return Response(data)


def inventory_loss_movement_types():
    return (
        InventoryStockMovement.MovementType.LOSS,
        InventoryStockMovement.MovementType.DAMAGED,
        InventoryStockMovement.MovementType.EXPIRED,
        InventoryStockMovement.MovementType.SPOILAGE,
        InventoryStockMovement.MovementType.THEFT,
        InventoryStockMovement.MovementType.MISSING,
        InventoryStockMovement.MovementType.WASTAGE,
    )


def inventory_movement_api_row(movement):
    return {
        "reference": movement.reference,
        "created_at": movement.created_at,
        "item_id": movement.item_id,
        "item": movement.item.name,
        "sku": movement.item.sku or "",
        "category": (
            movement.item.category
            or (
                movement.item.linked_menu_product.category.name
                if movement.item.linked_menu_product_id
                else ""
            )
        ),
        "movement_type": movement.movement_type,
        "movement_label": movement.get_movement_type_display(),
        "quantity_in": str(movement.quantity_in),
        "quantity_out": str(movement.quantity_out),
        "previous_balance": str(movement.previous_balance),
        "new_balance": str(movement.new_balance),
        "unit_cost": str(movement.unit_cost_ugx),
        "total_value": str(movement.total_value_ugx),
        "location_id": movement.location_id,
        "location": movement.location.name,
        "reason": movement.reason,
        "source_type": movement.source_type,
        "source_id": movement.source_id,
        "related_transaction": (
            f"{movement.source_type} {movement.source_id}".strip()
        ),
        "created_by": (
            movement.created_by.get_full_name() or movement.created_by.username
        ),
        "approved_by": (
            movement.approved_by.get_full_name() or movement.approved_by.username
            if movement.approved_by
            else ""
        ),
        "status": "Posted",
        "department": movement.department,
        "supplier": movement.supplier.name if movement.supplier else "",
        "batch_number": movement.batch.batch_number if movement.batch else "",
        "expiry_date": movement.batch.expiry_date if movement.batch else None,
    }


def inventory_movement_table_row(movement):
    row = inventory_movement_api_row(movement)
    return [
        row["reference"],
        row["created_at"].isoformat(sep=" ", timespec="seconds"),
        row["item"],
        row["sku"],
        row["category"],
        row["movement_label"],
        row["quantity_in"],
        row["quantity_out"],
        row["previous_balance"],
        row["new_balance"],
        row["unit_cost"],
        row["total_value"],
        row["related_transaction"],
        row["created_by"],
        row["status"],
        row["location"],
        row["department"],
        row["supplier"],
        row["reason"],
    ]


class InventoryRecipeView(PurchasingAPIView):
    def get(self, request):
        recipes = Recipe.objects.select_related("product").prefetch_related(
            "ingredients__item"
        )
        product_id = request.query_params.get("product")
        if product_id:
            recipes = recipes.filter(product_id=product_id)
        rows = []
        for recipe in recipes:
            ingredients = [
                {
                    "item_id": ingredient.item_id,
                    "item": ingredient.item.name,
                    "quantity": str(ingredient.quantity),
                    "unit": ingredient.unit_of_measure,
                    "wastage_percent": str(ingredient.wastage_percent),
                    "unit_cost": str(ingredient.item.average_unit_cost_ugx),
                }
                for ingredient in recipe.ingredients.all()
            ]
            rows.append(
                {
                    "id": recipe.id,
                    "product_id": recipe.product_id,
                    "product": recipe.product.name,
                    "selling_price": recipe.product.price_ugx,
                    "instructions": recipe.preparation_instructions,
                    "serving_size": str(recipe.serving_size),
                    "wastage_percent": str(recipe.wastage_percent),
                    "ingredients": ingredients,
                }
            )
        return Response(rows)

    @transaction.atomic
    def post(self, request):
        from django.apps import apps

        Product = apps.get_model("core", "Product")
        product = get_object_or_404(Product, pk=request.data.get("product"))
        recipe, _ = Recipe.objects.select_for_update().get_or_create(product=product)
        recipe.preparation_instructions = str(
            request.data.get("preparation_instructions", "")
        )
        recipe.serving_size = Decimal(str(request.data.get("serving_size", "1")))
        recipe.wastage_percent = Decimal(
            str(request.data.get("wastage_percent", "0"))
        )
        recipe.save()
        recipe.ingredients.all().delete()
        for row in request.data.get("ingredients", []):
            item = get_object_or_404(PurchasingItem, pk=row.get("item"), is_active=True)
            RecipeIngredient.objects.create(
                recipe=recipe,
                item=item,
                quantity=Decimal(str(row.get("quantity", "0"))),
                unit_of_measure=str(row.get("unit", item.unit_of_measure)),
                wastage_percent=Decimal(str(row.get("wastage_percent", "0"))),
            )
        InventoryAuditLog.objects.create(
            actor=request.user,
            action="recipe_updated",
            object_type="Recipe",
            object_id=str(recipe.id),
            details={"product": product.id},
        )
        return Response({"id": recipe.id, "product": product.id})


class InventoryLossCreate(PurchasingAPIView):
    required_roles = PURCHASING_ROLES

    @transaction.atomic
    def post(self, request):
        item = get_object_or_404(
            PurchasingItem, pk=request.data.get("item"), is_active=True
        )
        location = get_object_or_404(
            InventoryLocation, pk=request.data.get("location"), is_active=True
        )
        batch_id = request.data.get("batch")
        batch = (
            get_object_or_404(
                InventoryStockBatch,
                pk=batch_id,
                item=item,
                location=location,
            )
            if batch_id
            else None
        )
        quantity = inventory_decimal(request.data.get("quantity"), "quantity")
        if quantity <= 0:
            raise ValidationError({"quantity": "Quantity must be greater than zero."})
        reason = str(request.data.get("reason", "damaged")).strip().lower()
        loss_movement_types = {
            "damaged": InventoryStockMovement.MovementType.DAMAGED,
            "expired": InventoryStockMovement.MovementType.EXPIRED,
            "spoilage": InventoryStockMovement.MovementType.SPOILAGE,
            "theft": InventoryStockMovement.MovementType.THEFT,
            "missing": InventoryStockMovement.MovementType.MISSING,
            "wastage": InventoryStockMovement.MovementType.WASTAGE,
        }
        if reason not in loss_movement_types:
            raise ValidationError({"reason": "Choose a supported stock loss reason."})
        idempotency_key = str(request.data.get("idempotency_key", "")).strip()
        if not idempotency_key:
            raise ValidationError(
                {"idempotency_key": "A unique request key is required."}
            )
        existing_movement = InventoryStockMovement.objects.filter(
            idempotency_key=idempotency_key
        ).first()
        if existing_movement:
            if (
                existing_movement.item_id != item.pk
                or existing_movement.location_id != location.pk
                or existing_movement.quantity_out != quantity
                or existing_movement.movement_type != loss_movement_types[reason]
            ):
                raise ValidationError(
                    {"idempotency_key": "This request key was already used for a different loss."}
                )
            if existing_movement.batch_id != (batch.pk if batch else None):
                raise ValidationError(
                    {"idempotency_key": "This request key was already used for a different batch."}
                )
            loss = StockLossRecord.objects.filter(
                pk=existing_movement.source_id
            ).first()
            if not loss:
                raise ValidationError(
                    {"idempotency_key": "This request key belongs to another operation."}
                )
            return Response(
                {
                    "id": loss.id,
                    "movement": existing_movement.reference,
                    "total_value": str(loss.total_value_ugx),
                }
            )
        location_balance = InventoryStockBalance.objects.filter(
            item=item, location=location
        ).first()
        unit_cost = (
            batch.unit_cost_ugx
            if batch
            else (
                location_balance.average_unit_cost_ugx
                if location_balance
                else item.average_unit_cost_ugx
            )
        )
        movement = post_inventory_movement(
            item=item,
            location=location,
            movement_type=loss_movement_types[reason],
            quantity_out=quantity,
            unit_cost_ugx=unit_cost,
            reason=reason,
            actor=request.user,
            approved_by=request.user,
            source_type="stock_loss",
            source_id=idempotency_key,
            idempotency_key=idempotency_key,
            department=str(request.data.get("department", ""))[:120],
            batch=batch,
        )
        if movement.source_id != idempotency_key:
            loss = StockLossRecord.objects.filter(pk=movement.source_id).first()
            if loss:
                return Response(
                    {
                        "id": loss.id,
                        "movement": movement.reference,
                        "total_value": str(loss.total_value_ugx),
                    }
                )
            raise ValidationError(
                {"idempotency_key": "This request key belongs to another operation."}
            )
        loss = StockLossRecord.objects.create(
            item=item,
            location=location,
            quantity=quantity,
            reason=reason,
            department=str(request.data.get("department", ""))[:120],
            unit_cost_ugx=unit_cost,
            total_value_ugx=(quantity * unit_cost).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            ),
            notes=str(request.data.get("notes", "")),
            support_document_url=str(request.data.get("support_document_url", "")),
            recorded_by=request.user,
            approved_by=request.user,
        )
        InventoryStockMovement.objects.filter(pk=movement.pk).update(
            source_id=str(loss.pk)
        )
        return Response(
            {
                "id": loss.id,
                "movement": movement.reference,
                "total_value": str(loss.total_value_ugx),
            },
            status=status.HTTP_201_CREATED,
        )


class InventoryStockTransferCreate(PurchasingAPIView):
    required_roles = PURCHASING_ROLES

    @transaction.atomic
    def post(self, request):
        idempotency_key = str(request.data.get("idempotency_key", "")).strip()
        if not idempotency_key:
            raise ValidationError(
                {"idempotency_key": "A unique request key is required."}
            )
        if len(idempotency_key) > 56:
            raise ValidationError(
                {"idempotency_key": "The request key must be 56 characters or fewer."}
            )
        existing_movement = InventoryStockMovement.objects.filter(
            idempotency_key=f"{idempotency_key}:out"
        ).first()
        if existing_movement:
            transfer = InventoryStockTransfer.objects.filter(
                source_movement=existing_movement
            ).first()
            if transfer:
                try:
                    same_request = (
                        transfer.item_id == int(request.data.get("item"))
                        and transfer.source_location_id
                        == int(request.data.get("source_location"))
                        and transfer.destination_location_id
                        == int(request.data.get("destination_location"))
                        and transfer.quantity
                        == inventory_decimal(
                            request.data.get("quantity"), "quantity"
                        )
                        and transfer.notes == str(request.data.get("notes", ""))
                    )
                except (InvalidOperation, TypeError, ValueError):
                    same_request = False
                if not same_request:
                    raise ValidationError(
                        {"idempotency_key": "This request key was already used for a different transfer."}
                    )
                return Response(
                    {
                        "reference": transfer.reference,
                        "source_movement": transfer.source_movement.reference,
                        "destination_movement": transfer.destination_movement.reference,
                    }
                )
            raise ValidationError(
                {"idempotency_key": "This request key belongs to another operation."}
            )
        item = get_object_or_404(
            PurchasingItem.objects.filter(is_active=True),
            pk=request.data.get("item"),
        )
        source = get_object_or_404(
            InventoryLocation.objects.filter(is_active=True),
            pk=request.data.get("source_location"),
        )
        destination = get_object_or_404(
            InventoryLocation.objects.filter(is_active=True),
            pk=request.data.get("destination_location"),
        )
        if source.pk == destination.pk:
            raise ValidationError(
                {"destination_location": "Choose a different destination location."}
            )
        quantity = inventory_decimal(request.data.get("quantity"), "quantity")
        if quantity <= 0:
            raise ValidationError({"quantity": "Quantity must be greater than zero."})
        source_balance = InventoryStockBalance.objects.filter(
            item=item, location=source
        ).first()
        unit_cost = (
            source_balance.average_unit_cost_ugx
            if source_balance
            else item.average_unit_cost_ugx
        )
        source_movement = post_inventory_movement(
            item=item,
            location=source,
            movement_type=InventoryStockMovement.MovementType.TRANSFER_OUT,
            quantity_out=quantity,
            unit_cost_ugx=unit_cost,
            reason=str(request.data.get("notes", "")) or "Internal stock transfer",
            actor=request.user,
            approved_by=request.user,
            source_type="transfer",
            source_id=idempotency_key,
            idempotency_key=f"{idempotency_key}:out",
        )
        destination_movement = post_inventory_movement(
            item=item,
            location=destination,
            movement_type=InventoryStockMovement.MovementType.TRANSFER_IN,
            quantity_in=quantity,
            unit_cost_ugx=unit_cost,
            reason=str(request.data.get("notes", "")) or "Internal stock transfer",
            actor=request.user,
            approved_by=request.user,
            source_type="transfer",
            source_id=idempotency_key,
            idempotency_key=f"{idempotency_key}:in",
        )
        existing_transfer = InventoryStockTransfer.objects.filter(
            source_movement=source_movement
        ).first()
        if existing_transfer:
            return Response(
                {
                    "reference": existing_transfer.reference,
                    "source_movement": existing_transfer.source_movement.reference,
                    "destination_movement": existing_transfer.destination_movement.reference,
                }
            )
        transfer = InventoryStockTransfer.objects.create(
            item=item,
            source_location=source,
            destination_location=destination,
            quantity=quantity,
            unit_cost_ugx=unit_cost,
            source_movement=source_movement,
            destination_movement=destination_movement,
            notes=str(request.data.get("notes", "")),
            created_by=request.user,
        )
        InventoryStockMovement.objects.filter(
            pk__in=(source_movement.pk, destination_movement.pk)
        ).update(source_id=transfer.reference)
        return Response(
            {
                "reference": transfer.reference,
                "source_movement": source_movement.reference,
                "destination_movement": destination_movement.reference,
            },
            status=status.HTTP_201_CREATED,
        )


class InventoryCustomerReturnCreate(PurchasingAPIView):
    required_roles = (MANAGER,)

    @transaction.atomic
    def post(self, request):
        idempotency_key = str(request.data.get("idempotency_key", "")).strip()
        if not idempotency_key:
            raise ValidationError(
                {"idempotency_key": "A unique request key is required."}
            )
        existing = InventoryCustomerReturn.objects.filter(
            idempotency_key=idempotency_key
        ).first()
        if existing:
            try:
                same_request = (
                    existing.item_id == int(request.data.get("item"))
                    and existing.location_id == int(request.data.get("location"))
                    and existing.quantity
                    == inventory_decimal(
                        request.data.get("quantity"), "quantity"
                    )
                    and existing.source_reference
                    == str(request.data.get("source_reference", ""))[:100]
                    and existing.reason == str(request.data.get("reason", "")).strip()
                    and request.data.get("approved_for_resale") is True
                )
            except (InvalidOperation, TypeError, ValueError):
                same_request = False
            if not same_request:
                raise ValidationError(
                    {"idempotency_key": "This request key was already used for a different return."}
                )
            return Response(
                {
                    "reference": existing.reference,
                    "movement": existing.movement.reference,
                }
            )
        if request.data.get("approved_for_resale") is not True:
            raise ValidationError(
                {
                    "approved_for_resale": (
                        "Customer returns enter inventory only after approval for resale."
                    )
                }
            )
        item = get_object_or_404(
            PurchasingItem.objects.filter(is_active=True),
            pk=request.data.get("item"),
        )
        location = get_object_or_404(
            InventoryLocation.objects.filter(is_active=True),
            pk=request.data.get("location"),
        )
        quantity = inventory_decimal(request.data.get("quantity"), "quantity")
        if quantity <= 0:
            raise ValidationError({"quantity": "Quantity must be greater than zero."})
        reason = str(request.data.get("reason", "")).strip()
        if not reason:
            raise ValidationError({"reason": "A return reason is required."})
        location_balance = InventoryStockBalance.objects.filter(
            item=item, location=location
        ).first()
        unit_cost = (
            location_balance.average_unit_cost_ugx
            if location_balance
            else item.average_unit_cost_ugx
        )
        movement = post_inventory_movement(
            item=item,
            location=location,
            movement_type=InventoryStockMovement.MovementType.CUSTOMER_RETURN,
            quantity_in=quantity,
            unit_cost_ugx=unit_cost,
            reason=reason,
            actor=request.user,
            approved_by=request.user,
            source_type="customer_return",
            source_id=idempotency_key,
            idempotency_key=idempotency_key,
        )
        if movement.source_id != idempotency_key:
            existing = InventoryCustomerReturn.objects.filter(
                reference=movement.source_id
            ).first()
            if existing:
                return Response(
                    {
                        "reference": existing.reference,
                        "movement": movement.reference,
                    }
                )
            raise ValidationError(
                {"idempotency_key": "This request key belongs to another operation."}
            )
        customer_return = InventoryCustomerReturn.objects.create(
            idempotency_key=idempotency_key,
            item=item,
            location=location,
            quantity=quantity,
            unit_cost_ugx=unit_cost,
            source_reference=str(request.data.get("source_reference", ""))[:100],
            reason=reason,
            approved_for_resale=True,
            movement=movement,
            created_by=request.user,
            approved_by=request.user,
        )
        InventoryStockMovement.objects.filter(pk=movement.pk).update(
            source_id=customer_return.reference
        )
        return Response(
            {
                "reference": customer_return.reference,
                "movement": movement.reference,
            },
            status=status.HTTP_201_CREATED,
        )


INVENTORY_REPORTS = {
    "stock_valuation": "Stock Valuation Report",
    "stock_in": "Stock In Report",
    "stock_out": "Stock Out Report",
    "stock_loss": "Stock Loss Report",
    "low_stock": "Low Stock Report",
    "expiry": "Expiry Report",
    "stock_movements": "Stock Movement Report",
    "stocktaking_variance": "Stock-Taking Variance Report",
    "cogs": "Cost of Goods Sold Report",
    "ingredient_consumption": "Ingredient Consumption Report",
    "product_profitability": "Product Profitability Report",
}


def inventory_report_filters(request, report_type):
    start, end = parse_report_dates(request)
    item_queryset = PurchasingItem.objects.all()
    category = request.query_params.get("category", "").strip()
    if category:
        category_object = Category.objects.filter(pk=category).first()
        if category_object:
            item_queryset = item_queryset.filter(
                Q(category__iexact=category_object.name)
                | Q(linked_menu_product__category=category_object)
            )
        else:
            item_queryset = item_queryset.filter(category__iexact=category)
    search = request.query_params.get("q", "").strip()
    movement_search_reports = {
        "stock_in",
        "stock_out",
        "stock_loss",
        "stock_movements",
        "cogs",
        "ingredient_consumption",
    }
    if search and report_type not in movement_search_reports:
        item_queryset = item_queryset.filter(
            Q(name__icontains=search)
            | Q(sku__icontains=search)
            | Q(linked_menu_product__name__icontains=search)
        )
    product = request.query_params.get("product", "").strip()
    if product:
        try:
            product_id = int(product)
        except ValueError as error:
            raise ValidationError({"product": "Choose a valid product."}) from error
        if report_type == "product_profitability":
            product_queryset = Product.objects.filter(pk=product_id)
        else:
            item_queryset = item_queryset.filter(pk=product_id)
            product_queryset = Product.objects.none()
    else:
        product_queryset = Product.objects.all()
    if category and report_type == "product_profitability":
        category_object = Category.objects.filter(pk=category).first()
        if category_object:
            product_queryset = product_queryset.filter(category=category_object)
        else:
            product_queryset = product_queryset.none()
    if search and report_type == "product_profitability":
        product_queryset = product_queryset.filter(name__icontains=search)

    location_id = request.query_params.get("location", "").strip()
    if location_id and not location_id.isdigit():
        raise ValidationError({"location": "Choose a valid inventory location."})
    return {
        "start": start,
        "end": end,
        "items": item_queryset,
        "products": product_queryset,
        "location_id": location_id or None,
        "search": search,
        "category": category,
        "product_id": product or None,
    }


def inventory_movement_query(filters, start=True):
    queryset = InventoryStockMovement.objects.select_related(
        "item",
        "item__linked_menu_product",
        "location",
        "created_by",
        "consumed_product",
    )
    if start:
        queryset = queryset.filter(
            created_at__date__range=(filters["start"], filters["end"])
        )
    else:
        queryset = queryset.filter(created_at__date__lte=filters["end"])
    queryset = queryset.filter(item_id__in=filters["items"].values("id"))
    if filters["location_id"]:
        queryset = queryset.filter(location_id=filters["location_id"])
    if filters["search"]:
        queryset = queryset.filter(
            Q(reference__icontains=filters["search"])
            | Q(source_id__icontains=filters["search"])
            | Q(reason__icontains=filters["search"])
        )
    return queryset.order_by("created_at", "id")


def inventory_movement_report_row(movement):
    return {
        "transaction_id": movement.reference,
        "date": movement.created_at,
        "item_id": movement.item_id,
        "item": movement.item.name,
        "sku": movement.item.sku or "",
        "category": movement.item.category or "",
        "location_id": movement.location_id,
        "location": movement.location.name,
        "type": movement.get_movement_type_display(),
        "movement_type": movement.movement_type,
        "quantity_in": movement.quantity_in,
        "quantity_out": movement.quantity_out,
        "unit": movement.item.unit_of_measure,
        "unit_cost": movement.unit_cost_ugx,
        "value": movement.total_value_ugx,
        "reference": movement.reference,
        "source_type": movement.source_type,
        "source_id": movement.source_id,
        "reason": movement.reason,
    }


class InventoryReportCentre(PurchasingAPIView):
    def get(self, request):
        report_type = request.query_params.get("report", "stock_valuation")
        if report_type not in INVENTORY_REPORTS:
            raise ValidationError({"report": "Choose a supported inventory report."})
        filters = inventory_report_filters(request, report_type)
        movement_filters = inventory_movement_query(
            filters,
            start=report_type not in ("stock_valuation", "low_stock"),
        )
        movements = list(movement_filters)
        rows = []
        columns = []
        metric_key = "value"

        if report_type == "stock_valuation":
            grouped = {}
            for movement in movements:
                key = (movement.item_id, movement.location_id)
                entry = grouped.setdefault(
                    key,
                    {
                        "item": movement.item,
                        "location": movement.location,
                        "quantity": Decimal("0"),
                        "value": Decimal("0"),
                    },
                )
                entry["quantity"] += movement.quantity_in - movement.quantity_out
                entry["value"] += (
                    movement.total_value_ugx
                    if movement.quantity_in
                    else -movement.total_value_ugx
                )
            for entry in grouped.values():
                if entry["quantity"] <= 0:
                    continue
                item = entry["item"]
                rows.append(
                    {
                        "item_id": item.id,
                        "item": item.name,
                        "sku": item.sku or "",
                        "category": item.category or "",
                        "location_id": entry["location"].id,
                        "location": entry["location"].name,
                        "quantity": entry["quantity"],
                        "unit": item.unit_of_measure,
                        "unit_cost": (
                            entry["value"] / entry["quantity"]
                        ).quantize(Decimal("0.01")),
                        "value": entry["value"],
                    }
                )
            columns = [
                ("item", "Inventory item"),
                ("sku", "SKU"),
                ("category", "Category"),
                ("location", "Location"),
                ("quantity", "Quantity"),
                ("unit", "Unit"),
                ("unit_cost", "Average cost"),
                ("value", "Inventory value (UGX)"),
            ]
        elif report_type in ("stock_in", "stock_out", "stock_loss", "stock_movements"):
            if report_type == "stock_in":
                movements = [row for row in movements if row.quantity_in > 0]
            elif report_type == "stock_out":
                movements = [
                    row
                    for row in movements
                    if row.quantity_out > 0
                    and row.movement_type not in inventory_loss_movement_types()
                ]
            elif report_type == "stock_loss":
                movements = [
                    row
                    for row in movements
                    if row.movement_type in inventory_loss_movement_types()
                ]
            rows = [inventory_movement_report_row(row) for row in movements]
            columns = [
                ("date", "Date"),
                ("item", "Inventory item"),
                ("sku", "SKU"),
                ("location", "Location"),
                ("type", "Movement"),
                ("quantity_in", "Quantity in"),
                ("quantity_out", "Quantity out"),
                ("unit", "Unit"),
                ("unit_cost", "Unit cost"),
                ("value", "Value (UGX)"),
                ("reference", "Reference"),
                ("reason", "Reason"),
            ]
        elif report_type == "low_stock":
            totals = {}
            for movement in movements:
                key = movement.item_id
                entry = totals.setdefault(
                    key,
                    {"quantity": Decimal("0"), "value": Decimal("0")},
                )
                entry["quantity"] += movement.quantity_in - movement.quantity_out
                entry["value"] += (
                    movement.total_value_ugx
                    if movement.quantity_in
                    else -movement.total_value_ugx
                )
            for item in filters["items"].select_related(
                "linked_menu_product__preferred_supplier"
            ).order_by("name"):
                item_total = totals.get(
                    item.id,
                    {"quantity": Decimal("0"), "value": Decimal("0")},
                )
                quantity = item_total["quantity"]
                if item.reorder_level > 0 and quantity <= item.reorder_level:
                    rows.append(
                        {
                            "item_id": item.id,
                            "item": item.name,
                            "sku": item.sku or "",
                            "category": item.category or "",
                            "quantity": quantity,
                            "minimum": item.reorder_level,
                            "reorder_quantity": max(item.reorder_level * 2 - quantity, Decimal("0")),
                            "unit": item.unit_of_measure,
                            "value": item_total["value"],
                            "preferred_supplier": (
                                item.linked_menu_product.preferred_supplier.name
                                if item.linked_menu_product_id
                                and item.linked_menu_product.preferred_supplier_id
                                else ""
                            ),
                        }
                    )
            columns = [
                ("item", "Inventory item"),
                ("sku", "SKU"),
                ("category", "Category"),
                ("quantity", "Available"),
                ("minimum", "Minimum"),
                ("reorder_quantity", "Suggested reorder"),
                ("unit", "Unit"),
                ("value", "Ledger stock value (UGX)"),
                ("preferred_supplier", "Preferred supplier / linked product"),
            ]
            metric_key = "quantity"
        elif report_type == "expiry":
            batches = InventoryStockBatch.objects.filter(
                item_id__in=filters["items"].values("id"),
                expiry_date__range=(filters["start"], filters["end"]),
                quantity_remaining__gt=0,
            ).select_related("item", "location", "supplier")
            if filters["location_id"]:
                batches = batches.filter(location_id=filters["location_id"])
            for batch in batches.order_by("expiry_date", "item__name"):
                rows.append(
                    {
                        "item_id": batch.item_id,
                        "item": batch.item.name,
                        "sku": batch.item.sku or "",
                        "category": batch.item.category or "",
                        "location_id": batch.location_id,
                        "location": batch.location.name,
                        "batch": batch.batch_number,
                        "expiry_date": batch.expiry_date,
                        "quantity": batch.quantity_remaining,
                        "unit": batch.item.unit_of_measure,
                        "supplier": batch.supplier.name if batch.supplier else "",
                        "value": batch.quantity_remaining * batch.unit_cost_ugx,
                        "status": "Expired" if batch.expiry_date < filters["end"] else "Expiring",
                    }
                )
            columns = [
                ("item", "Inventory item"),
                ("sku", "SKU"),
                ("location", "Location"),
                ("batch", "Batch"),
                ("expiry_date", "Expiry date"),
                ("quantity", "Remaining"),
                ("unit", "Unit"),
                ("supplier", "Supplier"),
                ("value", "Batch value (UGX)"),
                ("status", "Status"),
            ]
        elif report_type == "stocktaking_variance":
            adjustments = StockAdjustmentRecord.objects.filter(
                item_id__in=filters["items"].values("id"),
                created_at__date__range=(filters["start"], filters["end"]),
            ).select_related("item", "location", "adjusted_by", "approved_by")
            if filters["location_id"]:
                adjustments = adjustments.filter(location_id=filters["location_id"])
            for adjustment in adjustments.order_by("-created_at"):
                rows.append(
                    {
                        "item_id": adjustment.item_id,
                        "item": adjustment.item.name,
                        "sku": adjustment.item.sku or "",
                        "category": adjustment.item.category or "",
                        "location_id": adjustment.location_id,
                        "location": adjustment.location.name,
                        "date": adjustment.created_at,
                        "system_quantity": adjustment.system_quantity,
                        "actual_quantity": adjustment.actual_quantity,
                        "difference": adjustment.difference,
                        "value": abs(adjustment.difference)
                        * adjustment.item.average_unit_cost_ugx,
                        "reason": adjustment.reason,
                        "recorded_by": adjustment.adjusted_by.get_full_name() or adjustment.adjusted_by.username,
                        "approved_by": (
                            adjustment.approved_by.get_full_name()
                            or adjustment.approved_by.username
                            if adjustment.approved_by
                            else ""
                        ),
                    }
                )
            columns = [
                ("date", "Date"),
                ("item", "Inventory item"),
                ("location", "Location"),
                ("system_quantity", "System quantity"),
                ("actual_quantity", "Counted quantity"),
                ("difference", "Variance"),
                ("value", "Variance value (UGX)"),
                ("reason", "Reason"),
                ("recorded_by", "Recorded by"),
                ("approved_by", "Approved by"),
            ]
            metric_key = "difference"
        elif report_type in ("cogs", "ingredient_consumption"):
            sales_movements = [
                row
                for row in movements
                if row.movement_type
                in (
                    InventoryStockMovement.MovementType.SALES,
                    InventoryStockMovement.MovementType.ACCOMMODATION,
                )
            ]
            if report_type == "ingredient_consumption":
                sales_movements = [
                    row
                    for row in sales_movements
                    if row.consumed_product_id
                    and row.item.linked_menu_product_id != row.consumed_product_id
                ]
            grouped = {}
            for movement in sales_movements:
                entry = grouped.setdefault(
                    movement.item_id,
                    {
                        "item": movement.item,
                        "quantity": Decimal("0"),
                        "value": Decimal("0"),
                        "movement_count": 0,
                    },
                )
                entry["quantity"] += movement.quantity_out
                entry["value"] += movement.total_value_ugx
                entry["movement_count"] += 1
            for entry in grouped.values():
                item = entry["item"]
                rows.append(
                    {
                        "item_id": item.id,
                        "item": item.name,
                        "sku": item.sku or "",
                        "category": item.category or "",
                        "quantity": entry["quantity"],
                        "unit": item.unit_of_measure,
                        "value": entry["value"],
                        "movement_count": entry["movement_count"],
                    }
                )
            columns = [
                ("item", "Inventory item"),
                ("sku", "SKU"),
                ("category", "Category"),
                ("quantity", "Consumed quantity"),
                ("unit", "Unit"),
                ("movement_count", "Sales movements"),
                ("value", "Cost of goods sold (UGX)"),
            ]
            metric_key = "value" if report_type == "cogs" else "quantity"
        elif report_type == "product_profitability":
            orders = Order.objects.filter(
                created_at__date__range=(filters["start"], filters["end"])
            ).exclude(status=Order.Status.CANCELLED)
            if filters["search"]:
                orders = orders.filter(
                    Q(items__product__name__icontains=filters["search"])
                    | Q(items__product_name__icontains=filters["search"])
                ).distinct()
            order_ids = list(orders.values_list("id", flat=True))
            cogs_movements = InventoryStockMovement.objects.filter(
                movement_type__in=(
                    InventoryStockMovement.MovementType.SALES,
                    InventoryStockMovement.MovementType.ACCOMMODATION,
                ),
                consumed_product_id__in=filters["products"].values("id"),
                source_type="order",
                source_id__in=[str(order_id) for order_id in order_ids],
            )
            if filters["location_id"]:
                cogs_movements = cogs_movements.filter(
                    location_id=filters["location_id"]
                )
            if filters["category"]:
                cogs_movements = cogs_movements.filter(
                    item_id__in=filters["items"].values("id")
                )
            if filters["location_id"] or filters["category"]:
                order_ids = list(
                    cogs_movements.values_list("source_id", flat=True).distinct()
                )
                orders = Order.objects.filter(pk__in=order_ids)
            order_lines = OrderItem.objects.filter(
                order__in=orders,
                product__isnull=False,
                product_id__in=filters["products"].values("id"),
            ).select_related("product")
            revenue_by_product = {}
            for line in order_lines:
                entry = revenue_by_product.setdefault(
                    line.product_id,
                    {"product": line.product, "units": 0, "revenue": Decimal("0")},
                )
                entry["units"] += line.quantity
                entry["revenue"] += Decimal(line.line_total_ugx)
            cogs_by_product = {}
            for movement in cogs_movements:
                product_entry = cogs_by_product.setdefault(
                    movement.consumed_product_id, Decimal("0")
                )
                cogs_by_product[movement.consumed_product_id] = (
                    product_entry + movement.total_value_ugx
                )
            for product_id, entry in revenue_by_product.items():
                revenue = entry["revenue"]
                cogs = cogs_by_product.get(product_id, Decimal("0"))
                gross_profit = revenue - cogs
                rows.append(
                    {
                        "product_id": product_id,
                        "product": entry["product"].name,
                        "units_sold": entry["units"],
                        "revenue": revenue,
                        "cogs": cogs,
                        "gross_profit": gross_profit,
                        "margin_percent": (
                            (gross_profit * Decimal("100") / revenue).quantize(
                                Decimal("0.01")
                            )
                            if revenue
                            else Decimal("0")
                        ),
                        "cogs_status": (
                            "Ledger cost recorded"
                            if cogs > 0
                            else "No ledger COGS recorded"
                        ),
                    }
                )
            columns = [
                ("product", "Menu product"),
                ("units_sold", "Units sold"),
                ("revenue", "Sales revenue (UGX)"),
                ("cogs", "Ledger COGS (UGX)"),
                ("gross_profit", "Gross profit (UGX)"),
                ("margin_percent", "Gross margin (%)"),
                ("cogs_status", "Cost status"),
            ]
            metric_key = "gross_profit"

        rows.sort(key=lambda row: str(row.get("item", row.get("product", ""))).lower())
        totals = {
            "rows": len(rows),
            "quantity_in": sum((row.get("quantity_in", Decimal("0")) for row in rows), Decimal("0")),
            "quantity_out": sum((row.get("quantity_out", Decimal("0")) for row in rows), Decimal("0")),
            "quantity": sum((row.get("quantity", Decimal("0")) for row in rows), Decimal("0")),
            "difference": sum((row.get("difference", Decimal("0")) for row in rows), Decimal("0")),
            "value": sum((row.get("value", Decimal("0")) for row in rows), Decimal("0")),
            "revenue": sum((row.get("revenue", Decimal("0")) for row in rows), Decimal("0")),
            "cogs": sum((row.get("cogs", Decimal("0")) for row in rows), Decimal("0")),
            "gross_profit": sum((row.get("gross_profit", Decimal("0")) for row in rows), Decimal("0")),
        }
        chart_rows = rows[:10]
        chart = [
            {
                "label": row.get("item", row.get("product", row.get("category", "Item"))),
                "value": row.get(metric_key, Decimal("0")),
            }
            for row in chart_rows
        ]
        export_format = request.query_params.get("export")
        if export_format:
            header = [label for _, label in columns]
            table_rows = [header]
            for row in rows:
                table_rows.append([row.get(key, "") for key, _ in columns])
            if export_format == "csv":
                response = HttpResponse(content_type="text/csv; charset=utf-8")
                writer = csv.writer(response)
                writer.writerows(
                    [[csv_safe_value(value) for value in line] for line in table_rows]
                )
            elif export_format == "xlsx":
                response = HttpResponse(
                    report_xlsx(table_rows),
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            elif export_format == "pdf":
                response = HttpResponse(
                    report_pdf(table_rows, report_type, filters["start"], filters["end"]),
                    content_type="application/pdf",
                )
            else:
                raise ValidationError({"export": "Choose csv, xlsx, or pdf."})
            response["Content-Disposition"] = (
                f'attachment; filename="inventory-{report_type}-{filters["start"]}-{filters["end"]}.{export_format}"'
            )
            return response
        return Response(
            {
                "report": report_type,
                "title": INVENTORY_REPORTS[report_type],
                "period": {"start": filters["start"], "end": filters["end"]},
                "columns": [
                    {"key": key, "label": label} for key, label in columns
                ],
                "summary": totals,
                "chart": chart,
                "rows": rows,
                "notes": (
                    "Gross profit uses cost recorded in the stock movement ledger; products without a linked ledger COGS movement are marked."
                    if report_type == "product_profitability"
                    else ""
                ),
            }
        )


class InventoryReportTransactions(PurchasingAPIView):
    def get(self, request):
        report_type = request.query_params.get("report", "stock_movements")
        if report_type not in INVENTORY_REPORTS:
            raise ValidationError({"report": "Choose a supported inventory report."})
        filters = inventory_report_filters(request, report_type)
        transaction_id = request.query_params.get("transaction_id", "").strip()
        queryset = inventory_movement_query(
            filters,
            start=report_type not in ("stock_valuation", "low_stock"),
        )
        item_id = request.query_params.get("item_id")
        product_id = request.query_params.get("product_id")
        if report_type == "product_profitability" or product_id:
            if not product_id:
                product_id = filters["product_id"]
            if product_id:
                report_orders = Order.objects.filter(
                    created_at__date__range=(filters["start"], filters["end"])
                ).exclude(status=Order.Status.CANCELLED)
                queryset = InventoryStockMovement.objects.select_related(
                    "item", "location", "created_by", "consumed_product"
                ).filter(
                    movement_type__in=(
                        InventoryStockMovement.MovementType.SALES,
                        InventoryStockMovement.MovementType.ACCOMMODATION,
                    ),
                    consumed_product_id=product_id,
                    source_type="order",
                    source_id__in=[
                        str(order_id)
                        for order_id in report_orders.values_list("id", flat=True)
                    ],
                )
                if filters["location_id"]:
                    queryset = queryset.filter(location_id=filters["location_id"])
                if filters["category"]:
                    queryset = queryset.filter(
                        item_id__in=filters["items"].values("id")
                    )
        elif item_id:
            queryset = queryset.filter(item_id=item_id)
        if transaction_id and not transaction_id.startswith(("BATCH-", "VAR-")):
            queryset = queryset.filter(reference=transaction_id)
        if report_type == "stock_valuation":
            queryset = inventory_movement_query(filters, start=False)
            if item_id:
                queryset = queryset.filter(item_id=item_id)
        elif report_type == "low_stock":
            queryset = inventory_movement_query(filters, start=False)
            if item_id:
                queryset = queryset.filter(item_id=item_id)
        elif report_type == "stocktaking_variance":
            adjustments = StockAdjustmentRecord.objects.filter(
                item_id__in=filters["items"].values("id"),
                created_at__date__range=(filters["start"], filters["end"]),
            ).select_related("item", "location", "adjusted_by", "approved_by")
            if item_id:
                adjustments = adjustments.filter(item_id=item_id)
            if transaction_id.startswith("VAR-"):
                try:
                    adjustments = adjustments.filter(pk=int(transaction_id[4:]))
                except ValueError:
                    adjustments = adjustments.none()
            if filters["location_id"]:
                adjustments = adjustments.filter(location_id=filters["location_id"])
            return Response(
                [
                    {
                        "transaction_id": f"VAR-{row.id}",
                        "date": row.created_at,
                        "item": row.item.name,
                        "location": row.location.name,
                        "system_quantity": row.system_quantity,
                        "actual_quantity": row.actual_quantity,
                        "difference": row.difference,
                        "reason": row.reason,
                        "recorded_by": row.adjusted_by.get_full_name() or row.adjusted_by.username,
                        "approved_by": row.approved_by.get_full_name() or row.approved_by.username if row.approved_by else "",
                    }
                    for row in adjustments.order_by("-created_at")[:100]
                ]
            )
        elif report_type == "expiry":
            batches = InventoryStockBatch.objects.filter(
                item_id__in=filters["items"].values("id"),
                expiry_date__range=(filters["start"], filters["end"]),
                quantity_remaining__gt=0,
            ).select_related("item", "location", "supplier")
            if item_id:
                batches = batches.filter(item_id=item_id)
            if transaction_id.startswith("BATCH-"):
                try:
                    batches = batches.filter(pk=int(transaction_id[6:]))
                except ValueError:
                    batches = batches.none()
            if filters["location_id"]:
                batches = batches.filter(location_id=filters["location_id"])
            return Response(
                [
                    {
                        "transaction_id": f"BATCH-{row.id}",
                        "date": row.expiry_date,
                        "item": row.item.name,
                        "location": row.location.name,
                        "batch": row.batch_number,
                        "quantity": row.quantity_remaining,
                        "unit_cost": row.unit_cost_ugx,
                        "value": row.quantity_remaining * row.unit_cost_ugx,
                        "supplier": row.supplier.name if row.supplier else "",
                    }
                    for row in batches.order_by("expiry_date")[:100]
                ]
            )
        elif report_type == "stock_in":
            queryset = queryset.filter(quantity_in__gt=0)
        elif report_type == "stock_out":
            queryset = queryset.filter(quantity_out__gt=0).exclude(
                movement_type__in=inventory_loss_movement_types()
            )
        elif report_type == "stock_loss":
            queryset = queryset.filter(movement_type__in=inventory_loss_movement_types())
        elif report_type in ("cogs", "ingredient_consumption"):
            queryset = queryset.filter(
                movement_type__in=(
                    InventoryStockMovement.MovementType.SALES,
                    InventoryStockMovement.MovementType.ACCOMMODATION,
                )
            )
            if report_type == "ingredient_consumption":
                queryset = queryset.filter(
                    consumed_product__isnull=False
                ).exclude(
                    item__linked_menu_product_id=F("consumed_product_id")
                )
        paginator = PurchasingPagination()
        paginator.page_size = 100
        page = paginator.paginate_queryset(queryset.order_by("-created_at"), request)
        return paginator.get_paginated_response(
            [inventory_movement_report_row(row) for row in page]
        )
