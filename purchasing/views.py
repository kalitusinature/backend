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
from rest_framework import serializers, status
from core.authentication import StaffTokenAuthentication
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from core.catalog_cache import invalidate_product_catalog_cache
from core.models import Category, Order, OrderItem, Product
from core.settings_audit import record_settings_change
from core.staff_api_serializers import (
    ImageFileField,
    _delete_cloudinary_image,
    _new_image_public_id,
    _upload_cloudinary_image,
)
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
    RecipeCostHistory,
    RecipeIngredient,
    RecipeVersion,
    StockAdjustmentRecord,
    StockLossRecord,
    StockTakingSession,
    StockTakingLine,
    UnitOfMeasure,
    UnitConversion,
)
from .permissions import (
    ACCOUNTANT,
    MANAGER,
    PROCUREMENT,
    PURCHASING_ROLES,
    READ_ROLES,
    STOREKEEPER,
    PurchasingRolePermission,
    PurchasingSuperuserPermission,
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
    generate_purchasing_item_sku,
    get_main_inventory_location,
    mark_purchase_order_ordered,
    post_purchase_return,
    post_supplier_invoice,
    post_supplier_payment,
    purchasing_settings,
    reverse_supplier_payment,
    submit_purchase_order,
    post_inventory_movement,
    recipe_cost_components,
    recipe_quantity_in_item_units,
    record_recipe_cost_changes,
    sync_recipe_availability_for_item,
)


class PurchasingPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class PurchasingAPIView(APIView):
    authentication_classes = (StaffTokenAuthentication,)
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

    def get_permissions(self):
        if self.request.method == "DELETE":
            return [PurchasingSuperuserPermission()]
        return super().get_permissions()

    @transaction.atomic
    def delete(self, request, pk):
        item = get_object_or_404(
            PurchasingItem.objects.select_for_update(),
            pk=pk,
        )
        item.is_active = False
        item.save(update_fields=("is_active", "updated_at"))
        audit(request.user, "purchasing_item", item.pk, "deactivated")
        return Response(status=status.HTTP_204_NO_CONTENT)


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
        previous = PurchasingSettingsSerializer(settings_obj).data
        settings_obj = serializer.save(updated_by=request.user)
        current = PurchasingSettingsSerializer(settings_obj).data
        changes = {
            field: {"old": previous[field], "new": current[field]}
            for field in serializer.validated_data
            if previous[field] != current[field]
        }
        record_settings_change(
            request.user,
            "accounting",
            "purchasing_settings",
            settings_obj.pk,
            changes,
            source="purchasing_settings",
        )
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
            period_invoices
            .annotate(month=TruncMonth("invoice_date"))
            .values("month")
            .annotate(total=Sum("total_ugx"), count=Count("id"))
            .order_by("month")
        )
        recent_invoices = period_invoices.select_related("supplier").order_by(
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
                    "expiring_items": InventoryStockBatch.objects.filter(
                        quantity_remaining__gt=0,
                        expiry_date__lte=timezone.localdate() + timedelta(days=30),
                        expiry_date__gte=timezone.localdate(),
                    ).values("item").distinct().count(),
                    "expired_items": InventoryStockBatch.objects.filter(
                        quantity_remaining__gt=0,
                        expiry_date__lt=timezone.localdate(),
                    ).values("item").distinct().count(),
                    "requiring_reorder": sum(
                        1 for row in items if row.reorder_level > 0
                        and row.quantity_on_hand <= row.reorder_level
                    ),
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
    roles_by_method = {"GET": READ_ROLES, "POST": (MANAGER, PROCUREMENT)}
    parser_classes = (JSONParser, FormParser, MultiPartParser)

    def get(self, request):
        queryset = PurchasingItem.objects.filter(is_active=True).select_related(
            "linked_menu_product",
            "preferred_supplier",
            "storage_location",
        ).prefetch_related("inventory_batches__location", "inventory_balances__location")
        query = request.query_params.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(name__icontains=query) | Q(sku__icontains=query)
            )
        category = request.query_params.get("category")
        if category:
            queryset = queryset.filter(
                Q(category__iexact=category)
                | Q(linked_menu_product__category__name__iexact=category)
            )
        location = request.query_params.get("location")
        if location:
            queryset = queryset.filter(inventory_balances__location_id=location).distinct()
        status_filter = request.query_params.get("status")
        if status_filter == "low":
            queryset = queryset.filter(reorder_level__gt=0, quantity_on_hand__lte=F("reorder_level"))
        elif status_filter == "out":
            queryset = queryset.filter(quantity_on_hand=0)
        elif status_filter == "expiring":
            expiring_ids = InventoryStockBatch.objects.filter(
                quantity_remaining__gt=0,
                expiry_date__lte=timezone.localdate() + timedelta(days=30),
                expiry_date__gte=timezone.localdate(),
            ).values("item_id")
            queryset = queryset.filter(pk__in=expiring_ids)
        elif status_filter == "in":
            queryset = queryset.filter(quantity_on_hand__gt=0)
        item_type = request.query_params.get("item_type")
        if item_type:
            queryset = queryset.filter(item_type=item_type)
        rows = []
        for item in queryset.order_by("name"):
            status_name = "out" if item.quantity_on_hand <= 0 else (
                "low" if item.reorder_level > 0 and item.quantity_on_hand <= item.reorder_level else "in"
            )
            location_rows = [
                {
                    "location_id": balance.location_id,
                    "location": balance.location.name,
                    "quantity": str(balance.quantity_on_hand),
                    "average_cost": str(balance.average_unit_cost_ugx),
                }
                for balance in item.inventory_balances.select_related("location").all()
            ]
            expiring_batches = [
                batch for batch in item.inventory_batches.all()
                if batch.quantity_remaining > 0 and batch.expiry_date
            ]
            rows.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "sku": item.sku,
                    "category": item.category,
                    "description": item.description,
                    "item_type": item.item_type,
                    "unit": item.unit_of_measure,
                    "image_url": item.image_url,
                    "linked_menu_product": item.linked_menu_product_id,
                    "linked_menu_product_name": (
                        item.linked_menu_product.name
                        if item.linked_menu_product_id else ""
                    ),
                    "quantity": str(item.quantity_on_hand),
                    "minimum": str(item.reorder_level),
                    "maximum": str(item.maximum_stock),
                    "reorder_quantity": str(item.reorder_quantity),
                    "average_cost": str(item.average_unit_cost_ugx),
                    "stock_value": str(
                        item.quantity_on_hand * item.average_unit_cost_ugx
                    ),
                    "preferred_supplier": (
                        item.preferred_supplier.name
                        if item.preferred_supplier_id else ""
                    ),
                    "preferred_supplier_id": item.preferred_supplier_id,
                    "storage_location": (
                        item.storage_location.name
                        if item.storage_location_id else ""
                    ),
                    "storage_location_id": item.storage_location_id,
                    "tracking_method": item.tracking_method,
                    "status": status_name,
                    "locations": location_rows,
                    "expiring_soon": any(
                        timezone.localdate() <= batch.expiry_date
                        <= timezone.localdate() + timedelta(days=30)
                        for batch in expiring_batches
                    ),
                    "expired": any(
                        batch.expiry_date < timezone.localdate()
                        for batch in expiring_batches
                    ),
                    "updated_at": item.updated_at,
                    "batches": [
                        {
                            "id": batch.id,
                            "number": batch.batch_number,
                            "location_id": batch.location_id,
                            "location": batch.location.name,
                            "expiry_date": batch.expiry_date,
                            "quantity_remaining": str(batch.quantity_remaining),
                            "unit_cost": str(batch.unit_cost_ugx),
                            "supplier": batch.supplier.name if batch.supplier_id else "",
                        }
                        for batch in item.inventory_batches.all()
                        if batch.quantity_remaining > 0
                    ],
                }
            )
        export_format = request.query_params.get("export", "").lower()
        if export_format:
            table_rows = [
                [
                    "Item", "SKU", "Category", "Item Type", "Unit",
                    "Quantity", "Minimum", "Maximum", "Reorder Quantity",
                    "Average Cost", "Stock Value", "Status",
                ],
                *[
                    [
                        row["name"], row["sku"] or "", row["category"] or "",
                        row["item_type"], row["unit"], row["quantity"],
                        row["minimum"], row["maximum"], row["reorder_quantity"],
                        row["average_cost"], row["stock_value"], row["status"],
                    ]
                    for row in rows
                ],
            ]
            if export_format == "xlsx":
                response = HttpResponse(report_xlsx(table_rows), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            elif export_format == "pdf":
                response = HttpResponse(report_pdf(table_rows, "stock_management", timezone.localdate(), timezone.localdate()), content_type="application/pdf")
            else:
                response = HttpResponse(content_type="text/csv; charset=utf-8")
                writer = csv.writer(response)
                writer.writerows(table_rows)
            response["Content-Disposition"] = f'attachment; filename="stock-management-{timezone.localdate()}.{export_format or "csv"}'
            return response
        return Response(rows)

    @transaction.atomic
    def post(self, request):
        payload = request.data
        name = str(payload.get("name", "")).strip()
        if not name:
            raise ValidationError({"name": "Item name is required."})
        sku = str(payload.get("sku", "")).strip() or None
        if sku and PurchasingItem.objects.filter(sku__iexact=sku).exists():
            raise ValidationError({"sku": "This SKU is already in use."})
        if PurchasingItem.objects.filter(name__iexact=name, is_active=True).exists():
            raise ValidationError({"name": "An active stock item with this name already exists."})
        item_type = str(payload.get("item_type", "stock"))
        if item_type not in ("stock", "service"):
            raise ValidationError({"item_type": "Choose stock or service."})
        if not sku:
            sku = generate_purchasing_item_sku(name, item_type)
        tracking_method = str(payload.get("tracking_method", "standard"))
        valid_tracking = {choice for choice, _ in PurchasingItem.TrackingMethod.choices}
        if tracking_method not in valid_tracking:
            raise ValidationError({"tracking_method": "Choose a valid tracking method."})
        preferred_supplier = (
            get_object_or_404(Supplier, pk=payload["preferred_supplier"], is_active=True)
            if payload.get("preferred_supplier") else None
        )
        storage_location = (
            get_object_or_404(InventoryLocation, pk=payload["storage_location"], is_active=True)
            if payload.get("storage_location") else None
        )
        linked_menu_product = (
            get_object_or_404(Product, pk=payload["linked_menu_product"])
            if payload.get("linked_menu_product") else None
        )
        if linked_menu_product:
            duplicate = PurchasingItem.objects.filter(
                linked_menu_product=linked_menu_product, is_active=True
            ).exclude(pk=request.data.get("id")).first()
            if duplicate:
                raise ValidationError({
                    "linked_menu_product": f"This product is already linked to {duplicate.name}."
                })
        item = PurchasingItem.objects.create(
            name=name,
            sku=sku,
            category=str(payload.get("category", "")).strip(),
            description=str(payload.get("description", "")).strip(),
            item_type=item_type,
            unit_of_measure=str(payload.get("unit", payload.get("unit_of_measure", "each"))).strip(),
            image_url=str(payload.get("image_url", "")).strip(),
            linked_menu_product=linked_menu_product,
            preferred_supplier=preferred_supplier,
            storage_location=storage_location,
            tracking_method=tracking_method,
            reorder_level=inventory_decimal(payload.get("minimum", payload.get("reorder_level")), "minimum"),
            maximum_stock=inventory_decimal(payload.get("maximum", payload.get("maximum_stock")), "maximum"),
            reorder_quantity=inventory_decimal(payload.get("reorder_quantity"), "reorder_quantity"),
            is_active=True,
        )
        image_file = request.data.get("image_file")
        if image_file:
            image_file = ImageFileField(required=False).run_validation(image_file)
            upload = _upload_cloudinary_image(
                image_file, _new_image_public_id("inventory_items")
            )
            item.image_url = upload["secure_url"]
            item.image_public_id = upload["public_id"]
            item.save(update_fields=("image_url", "image_public_id", "updated_at"))
        InventoryAuditLog.objects.create(
            actor=request.user,
            action="inventory_item_created",
            object_type="PurchasingItem",
            object_id=str(item.pk),
            details={"name": item.name, "sku": item.sku or ""},
        )
        return Response({"id": item.pk, "name": item.name, "sku": item.sku or ""}, status=status.HTTP_201_CREATED)


class InventoryStockDetail(PurchasingAPIView):
    roles_by_method = {"GET": READ_ROLES, "PATCH": (MANAGER, PROCUREMENT)}
    parser_classes = (JSONParser, FormParser, MultiPartParser)

    def get(self, request, pk):
        item = get_object_or_404(
            PurchasingItem.objects.select_related(
                "linked_menu_product",
                "preferred_supplier",
                "storage_location",
            ).prefetch_related(
                "inventory_balances__location",
                "inventory_batches__location",
                "inventory_batches__supplier",
                "inventory_movements__location",
                "inventory_movements__created_by",
                "recipe_ingredients__recipe__product",
            ),
            pk=pk,
        )
        balances = [
            {
                "location_id": balance.location_id,
                "location": balance.location.name,
                "quantity": str(balance.quantity_on_hand),
                "average_cost": str(balance.average_unit_cost_ugx),
                "value": str(
                    balance.quantity_on_hand * balance.average_unit_cost_ugx
                ),
            }
            for balance in item.inventory_balances.all()
        ]
        batches = [
            {
                "id": batch.id,
                "batch_number": batch.batch_number,
                "location": batch.location.name,
                "expiry_date": batch.expiry_date,
                "quantity_remaining": str(batch.quantity_remaining),
                "unit_cost": str(batch.unit_cost_ugx),
                "supplier": batch.supplier.name if batch.supplier_id else "",
            }
            for batch in item.inventory_batches.filter(quantity_remaining__gt=0)
            .order_by("expiry_date", "received_at")
        ]
        movements = [
            {
                "reference": movement.reference,
                "created_at": movement.created_at,
                "movement_type": movement.get_movement_type_display(),
                "quantity_in": str(movement.quantity_in),
                "quantity_out": str(movement.quantity_out),
                "new_balance": str(movement.new_balance),
                "unit_cost": str(movement.unit_cost_ugx),
                "total_value": str(movement.total_value_ugx),
                "related_transaction": movement.source_id,
                "created_by": movement.created_by.get_full_name()
                or movement.created_by.username,
                "location": movement.location.name,
            }
            for movement in item.inventory_movements.select_related(
                "location", "created_by"
            ).order_by("-created_at")[:100]
        ]
        return Response(
            {
                "id": item.pk,
                "name": item.name,
                "sku": item.sku or "",
                "category": item.category,
                "description": item.description,
                "item_type": item.item_type,
                "unit": item.unit_of_measure,
                "image_url": item.image_url,
                "linked_menu_product": item.linked_menu_product_id,
                "linked_menu_product_name": item.linked_menu_product.name if item.linked_menu_product_id else "",
                "quantity": str(item.quantity_on_hand),
                "reserved_quantity": "0.000",
                "available_quantity": str(item.quantity_on_hand),
                "minimum": str(item.reorder_level),
                "maximum": str(item.maximum_stock),
                "reorder_quantity": str(item.reorder_quantity),
                "average_cost": str(item.average_unit_cost_ugx),
                "stock_value": str(
                    item.quantity_on_hand * item.average_unit_cost_ugx
                ),
                "preferred_supplier": item.preferred_supplier.name if item.preferred_supplier_id else "",
                "preferred_supplier_id": item.preferred_supplier_id,
                "storage_location": item.storage_location.name if item.storage_location_id else "",
                "storage_location_id": item.storage_location_id,
                "tracking_method": item.tracking_method,
                "status": (
                    "out" if item.quantity_on_hand <= 0
                    else "low"
                    if item.reorder_level > 0
                    and item.quantity_on_hand <= item.reorder_level
                    else "in"
                ),
                "is_active": item.is_active,
                "balances": balances,
                "batches": batches,
                "recent_movements": movements,
                "purchase_history": [
                    {
                        "reference": movement.source_id,
                        "date": movement.created_at,
                        "quantity": str(movement.quantity_in),
                        "unit_cost": str(movement.unit_cost_ugx),
                        "total_cost": str(movement.total_value_ugx),
                        "supplier": movement.supplier.name if movement.supplier_id else "",
                    }
                    for movement in item.inventory_movements.filter(
                        movement_type="receipt"
                    ).select_related("supplier").order_by("-created_at")[:100]
                ],
                "related_recipes": [
                    {
                        "id": ingredient.recipe_id,
                        "name": ingredient.recipe.name or ingredient.recipe.product.name,
                        "product": ingredient.recipe.product.name,
                        "quantity": str(ingredient.quantity),
                        "unit": ingredient.unit_of_measure,
                    }
                    for ingredient in item.recipe_ingredients.select_related(
                        "recipe", "recipe__product"
                    ).filter(recipe__is_active=True)
                ],
                "stock_taking_history": [
                    {
                        "reference": record.reference,
                        "system_quantity": str(record.system_quantity),
                        "actual_quantity": str(record.actual_quantity),
                        "difference": str(record.difference),
                        "unit_cost": str(
                            item.average_unit_cost_ugx
                        ),
                        "reason": record.reason,
                        "approved_by": record.approved_by.get_full_name()
                        or record.approved_by.username
                        if record.approved_by else "",
                        "created_at": record.created_at,
                    }
                    for record in item.adjustment_records.select_related(
                        "approved_by"
                    ).order_by("-created_at")[:100]
                ],
            }
        )

    @transaction.atomic
    def patch(self, request, pk):
        item = get_object_or_404(
            PurchasingItem.objects.select_for_update(), pk=pk
        )
        payload = request.data
        old_image_public_id = item.image_public_id
        image_file = payload.get("image_file")
        if image_file:
            image_file = ImageFileField(required=False).run_validation(image_file)
            upload = _upload_cloudinary_image(
                image_file, _new_image_public_id("inventory_items")
            )
            item.image_url = upload["secure_url"]
            item.image_public_id = upload["public_id"]
        elif str(payload.get("remove_image", "")).lower() in ("1", "true", "yes"):
            item.image_url = ""
            item.image_public_id = ""
        elif "image_url" in payload:
            new_image_url = str(payload.get("image_url", "")).strip()
            if new_image_url != item.image_url:
                item.image_url = new_image_url
                item.image_public_id = ""
        if "name" in payload:
            name = str(payload["name"]).strip()
            if not name:
                raise ValidationError({"name": "Item name is required."})
            if PurchasingItem.objects.filter(name__iexact=name, is_active=True).exclude(pk=item.pk).exists():
                raise ValidationError({"name": "An active stock item with this name already exists."})
            item.name = name
        if "sku" in payload:
            sku = str(payload["sku"]).strip() or None
            if sku and PurchasingItem.objects.filter(sku__iexact=sku).exclude(pk=item.pk).exists():
                raise ValidationError({"sku": "This SKU is already in use."})
            item.sku = sku
        for field, payload_key in (
            ("category", "category"),
            ("description", "description"),
            ("unit_of_measure", "unit"),
        ):
            if payload_key in payload:
                setattr(item, field, str(payload[payload_key]).strip())
        if "minimum" in payload:
            item.reorder_level = inventory_decimal(payload["minimum"], "minimum")
        if "maximum" in payload:
            item.maximum_stock = inventory_decimal(payload["maximum"], "maximum")
        if "reorder_quantity" in payload:
            item.reorder_quantity = inventory_decimal(payload["reorder_quantity"], "reorder_quantity")
        if "tracking_method" in payload:
            tracking = str(payload["tracking_method"])
            if tracking not in {choice for choice, _ in PurchasingItem.TrackingMethod.choices}:
                raise ValidationError({"tracking_method": "Choose a valid tracking method."})
            item.tracking_method = tracking
        if "preferred_supplier" in payload:
            item.preferred_supplier = (
                get_object_or_404(Supplier, pk=payload["preferred_supplier"], is_active=True)
                if payload["preferred_supplier"] else None
            )
        if "storage_location" in payload:
            item.storage_location = (
                get_object_or_404(InventoryLocation, pk=payload["storage_location"], is_active=True)
                if payload["storage_location"] else None
            )
        if "linked_menu_product" in payload:
            linked = (
                get_object_or_404(Product, pk=payload["linked_menu_product"])
                if payload["linked_menu_product"] else None
            )
            if linked:
                duplicate = PurchasingItem.objects.filter(
                    linked_menu_product=linked, is_active=True
                ).exclude(pk=item.pk).exists()
                if duplicate:
                    raise ValidationError({
                        "linked_menu_product": "This product is already linked to another inventory item."
                    })
            item.linked_menu_product = linked
        if "is_active" in payload:
            item.is_active = bool(payload["is_active"])
        if not item.sku:
            item.sku = generate_purchasing_item_sku(item.name, item.item_type)
        item.save()
        if old_image_public_id and old_image_public_id != item.image_public_id:
            transaction.on_commit(
                lambda public_id=old_image_public_id: _delete_cloudinary_image(public_id)
            )
        InventoryAuditLog.objects.create(
            actor=request.user,
            action="inventory_item_updated",
            object_type="PurchasingItem",
            object_id=str(item.pk),
            details={"name": item.name, "is_active": item.is_active},
        )
        return Response({"id": item.pk, "name": item.name, "is_active": item.is_active})


class InventoryStockTaking(PurchasingAPIView):
    roles_by_method = {
        "GET": READ_ROLES,
        "POST": (MANAGER, STOREKEEPER),
    }

    def get(self, request):
        sessions = StockTakingSession.objects.select_related(
            "location", "created_by", "approved_by"
        ).prefetch_related("lines__item")
        rows = []
        for session in sessions[:100]:
            rows.append(
                {
                    "id": session.pk,
                    "reference": session.reference,
                    "location": session.location.name,
                    "location_id": session.location_id,
                    "status": session.status,
                    "notes": session.notes,
                    "created_at": session.created_at,
                    "approved_at": session.approved_at,
                    "lines": [
                        {
                            "item_id": line.item_id,
                            "item": line.item.name,
                            "sku": line.item.sku or "",
                            "system_quantity": str(line.system_quantity),
                            "physical_quantity": str(line.physical_quantity),
                            "difference": str(
                                line.physical_quantity - line.system_quantity
                            ),
                            "unit_cost": str(line.unit_cost_ugx),
                            "value": str(
                                (line.physical_quantity - line.system_quantity)
                                * line.unit_cost_ugx
                            ),
                            "reason": line.reason,
                        }
                        for line in session.lines.all()
                    ],
                }
            )
        return Response(rows)

    @transaction.atomic
    def post(self, request):
        location = get_object_or_404(
            InventoryLocation,
            pk=request.data.get("location"),
            is_active=True,
        )
        session = StockTakingSession.objects.create(
            location=location,
            notes=str(request.data.get("notes", "")).strip(),
            created_by=request.user,
        )
        payload_lines = request.data.get("lines", [])
        if not isinstance(payload_lines, list) or not payload_lines:
            raise ValidationError({"lines": "Add at least one stock count line."})
        for row in payload_lines:
            item = get_object_or_404(
                PurchasingItem.objects.select_for_update(),
                pk=row.get("item"),
                is_active=True,
            )
            balance = InventoryStockBalance.objects.select_for_update().filter(
                item=item, location=location
            ).first()
            system_quantity = (
                balance.quantity_on_hand
                if balance
                else (
                    item.quantity_on_hand
                    if not InventoryStockBalance.objects.filter(item=item).exists()
                    else Decimal("0")
                )
            )
            physical_quantity = inventory_decimal(
                row.get("physical_quantity"), "physical_quantity"
            )
            if physical_quantity < 0:
                raise ValidationError(
                    {"physical_quantity": "Physical quantity cannot be negative."}
                )
            unit_cost = (
                balance.average_unit_cost_ugx
                if balance
                else item.average_unit_cost_ugx
            )
            StockTakingLine.objects.create(
                session=session,
                item=item,
                system_quantity=system_quantity,
                physical_quantity=physical_quantity,
                unit_cost_ugx=unit_cost,
                reason=str(row.get("reason", "")).strip()[:240],
            )
        return Response(
            {
                "id": session.pk,
                "reference": session.reference,
                "status": session.status,
            },
            status=status.HTTP_201_CREATED,
        )


class InventoryStockTakingAction(PurchasingAPIView):
    roles_by_method = {"POST": (MANAGER, STOREKEEPER)}

    @transaction.atomic
    def post(self, request, pk, action):
        session = get_object_or_404(
            StockTakingSession.objects.select_for_update().select_related(
                "location"
            ).prefetch_related("lines__item"),
            pk=pk,
        )
        if action == "submit":
            if session.status != StockTakingSession.Status.DRAFT:
                raise ValidationError({"detail": "Only draft counts can be submitted."})
            session.status = StockTakingSession.Status.SUBMITTED
            session.submitted_by = request.user
            session.submitted_at = timezone.now()
            session.save(update_fields=("status", "submitted_by", "submitted_at"))
        elif action == "approve":
            if not request.user.is_superuser and not request.user.groups.filter(
                name=MANAGER
            ).exists():
                raise ValidationError(
                    {"detail": "Only inventory managers may approve stock counts."}
                )
            if session.status != StockTakingSession.Status.SUBMITTED:
                raise ValidationError(
                    {"detail": "A submitted stock count is required before approval."}
                )
            for line in session.lines.select_related("item").select_for_update():
                difference = line.physical_quantity - line.system_quantity
                if difference == 0:
                    continue
                idempotency_key = f"stock-count-{session.pk}-{line.item_id}"
                existing = InventoryStockMovement.objects.filter(
                    idempotency_key=idempotency_key
                ).first()
                if existing:
                    line.movement = existing
                    line.save(update_fields=("movement",))
                    continue
                movement = post_inventory_movement(
                    item=line.item,
                    location=session.location,
                    movement_type=(
                        InventoryStockMovement.MovementType.POSITIVE_ADJUSTMENT
                        if difference > 0
                        else InventoryStockMovement.MovementType.NEGATIVE_ADJUSTMENT
                    ),
                    quantity_in=difference if difference > 0 else Decimal("0"),
                    quantity_out=-difference if difference < 0 else Decimal("0"),
                    unit_cost_ugx=line.unit_cost_ugx,
                    reason=line.reason or f"Approved stock count {session.reference}",
                    actor=request.user,
                    approved_by=request.user,
                    source_type="stock_taking",
                    source_id=str(session.pk),
                    idempotency_key=idempotency_key,
                )
                StockAdjustmentRecord.objects.create(
                    item=line.item,
                    location=session.location,
                    system_quantity=line.system_quantity,
                    actual_quantity=line.physical_quantity,
                    difference=difference,
                    reason="physical_count",
                    notes=line.reason,
                    adjusted_by=session.created_by,
                    approved_by=request.user,
                )
                line.movement = movement
                line.save(update_fields=("movement",))
            session.status = StockTakingSession.Status.APPROVED
            session.approved_by = request.user
            session.approved_at = timezone.now()
            session.save(update_fields=("status", "approved_by", "approved_at"))
        elif action == "cancel":
            if session.status == StockTakingSession.Status.APPROVED:
                raise ValidationError(
                    {"detail": "Approved stock counts cannot be cancelled."}
                )
            session.status = StockTakingSession.Status.CANCELLED
            session.save(update_fields=("status",))
        else:
            raise ValidationError({"action": "Use submit, approve, or cancel."})
        return Response(
            {"id": session.pk, "reference": session.reference, "status": session.status}
        )


class InventoryUnitConversions(PurchasingAPIView):
    roles_by_method = {"GET": READ_ROLES, "POST": (MANAGER, PROCUREMENT)}

    def get(self, request):
        units = [
            {"id": row.pk, "code": row.code, "name": row.name, "unit_type": row.unit_type}
            for row in UnitOfMeasure.objects.all()
        ]
        conversions = [
            {
                "id": row.pk,
                "from_unit": row.from_unit.code,
                "from_unit_id": row.from_unit_id,
                "to_unit": row.to_unit.code,
                "to_unit_id": row.to_unit_id,
                "factor": str(row.factor),
            }
            for row in UnitConversion.objects.select_related("from_unit", "to_unit")
        ]
        return Response({"units": units, "conversions": conversions})

    @transaction.atomic
    def post(self, request):
        from_unit = get_object_or_404(UnitOfMeasure, pk=request.data.get("from_unit"))
        to_unit = get_object_or_404(UnitOfMeasure, pk=request.data.get("to_unit"))
        if from_unit.pk == to_unit.pk:
            raise ValidationError({"to_unit": "Choose a different unit."})
        try:
            factor = Decimal(str(request.data.get("factor", "")))
        except (InvalidOperation, TypeError, ValueError) as error:
            raise ValidationError({"factor": "Enter a valid conversion factor."}) from error
        if not factor.is_finite() or factor <= 0:
            raise ValidationError({"factor": "Conversion factor must be greater than zero."})
        conversion, _ = UnitConversion.objects.update_or_create(
            from_unit=from_unit,
            to_unit=to_unit,
            defaults={"factor": factor},
        )
        return Response(
            {
                "id": conversion.pk,
                "from_unit": from_unit.code,
                "to_unit": to_unit.code,
                "factor": str(conversion.factor),
            },
            status=status.HTTP_201_CREATED,
        )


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
        if len(name) > 120 or len(code) > 32:
            raise ValidationError({"detail": "Location name or code is too long."})
        location_type = str(request.data.get("location_type", "store")).strip() or "store"
        valid_location_types = {
            value for value, _label in InventoryLocation._meta.get_field("location_type").choices
        }
        if location_type not in valid_location_types:
            raise ValidationError({"location_type": "Select a valid inventory location type."})
        if InventoryLocation.objects.filter(name__iexact=name).exists():
            raise ValidationError({"name": "An inventory location with this name already exists."})
        if InventoryLocation.objects.filter(code__iexact=code).exists():
            raise ValidationError({"code": "An inventory location with this code already exists."})
        location = InventoryLocation.objects.create(
            name=name,
            code=code,
            location_type=location_type,
        )
        return Response(
            {
                "id": location.id,
                "name": location.name,
                "code": location.code,
                "location_type": location.location_type,
                "is_active": location.is_active,
            },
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


def recipe_availability(recipe):
    states = []
    for ingredient in recipe.ingredients.select_related("item"):
        required = recipe_quantity_in_item_units(
            ingredient.quantity / recipe.serving_size,
            ingredient.unit_of_measure,
            ingredient.item.unit_of_measure,
        )
        required *= (
            Decimal("1") + recipe.wastage_percent / Decimal("100")
        ) * (
            Decimal("1") + ingredient.wastage_percent / Decimal("100")
        )
        balance = InventoryStockBalance.objects.filter(
            item=ingredient.item, location__code="MAIN"
        ).first()
        available = (
            balance.quantity_on_hand
            if balance
            else ingredient.item.quantity_on_hand
        )
        if available < required:
            status_name = "insufficient"
        elif (
            ingredient.item.reorder_level > 0
            and available <= ingredient.item.reorder_level
        ):
            status_name = "limited"
        else:
            status_name = "available"
        states.append(
            {
                "item_id": ingredient.item_id,
                "status": status_name,
                "required_per_serving": str(required),
                "available": str(available),
            }
        )
    status_name = (
        "insufficient"
        if not states or any(row["status"] == "insufficient" for row in states)
        else "limited"
        if any(row["status"] == "limited" for row in states)
        else "available"
    )
    return status_name, states


def recipe_version_snapshot(recipe):
    cost_rows, ingredient_cost, other_cost, total_cost = recipe_cost_components(
        recipe
    )
    ingredients = []
    for row in cost_rows:
        ingredient = recipe.ingredients.select_related("item").get(
            item_id=row["item_id"]
        )
        ingredients.append(
            {
                **row,
                "wastage_percent": str(ingredient.wastage_percent),
                "notes": ingredient.notes,
            }
        )
    return {
        "recipe": recipe.name,
        "code": recipe.code or "",
        "product_id": recipe.product_id,
        "product": recipe.product.name,
        "description": recipe.description,
        "serving_size": str(recipe.serving_size),
        "preparation_time_minutes": recipe.preparation_time_minutes,
        "preparation_instructions": recipe.preparation_instructions,
        "other_cost_ugx": str(other_cost),
        "wastage_percent": str(recipe.wastage_percent),
        "ingredients": ingredients,
        "ingredient_cost_ugx": str(ingredient_cost),
        "total_cost_ugx": str(total_cost),
        "selling_price": str(recipe.product.price_ugx),
    }


def serialize_inventory_recipe(recipe):
    cost_rows, ingredient_cost, other_cost, total_cost = recipe_cost_components(
        recipe
    )
    line_costs = {
        row["item_id"]: (
            Decimal(row["total_cost_ugx"]) / recipe.serving_size
        ).quantize(Decimal("0.01"))
        for row in cost_rows
    }
    ingredients = []
    for ingredient in recipe.ingredients.select_related("item"):
        item = ingredient.item
        required = recipe_quantity_in_item_units(
            ingredient.quantity / recipe.serving_size,
            ingredient.unit_of_measure,
            item.unit_of_measure,
        )
        balance = InventoryStockBalance.objects.filter(
            item=item, location__code="MAIN"
        ).first()
        available = (
            balance.quantity_on_hand if balance else item.quantity_on_hand
        )
        status_name = (
            "out"
            if available <= 0
            else "low"
            if item.reorder_level > 0 and available <= item.reorder_level
            else "in"
        )
        ingredients.append(
            {
                "id": ingredient.pk,
                "item_id": item.pk,
                "item": item.name,
                "image_url": item.image_url,
                "sku": item.sku or "",
                "category": item.category,
                "quantity": str(ingredient.quantity),
                "unit": ingredient.unit_of_measure,
                "item_unit": item.unit_of_measure,
                "quantity_per_serving": str(required),
                "wastage_percent": str(ingredient.wastage_percent),
                "notes": ingredient.notes,
                "unit_cost": str(item.average_unit_cost_ugx),
                "total_cost_ugx": str(line_costs.get(item.pk, Decimal("0"))),
                "available_stock": str(available),
                "minimum_stock": str(item.reorder_level),
                "stock_status": status_name,
            }
        )
    availability, ingredient_states = recipe_availability(recipe)
    selling_price = Decimal(recipe.product.price_ugx)
    gross_profit = selling_price - total_cost
    gross_margin = (
        (gross_profit / selling_price * Decimal("100")).quantize(Decimal("0.01"))
        if selling_price
        else Decimal("0")
    )
    return {
        "id": recipe.pk,
        "product_id": recipe.product_id,
        "product": recipe.product.name,
        "product_image": recipe.product.image_url,
        "category_id": recipe.product.category_id,
        "category": recipe.product.category.name,
        "name": recipe.name or recipe.product.name,
        "code": recipe.code or "",
        "description": recipe.description,
        "selling_price": str(selling_price),
        "instructions": recipe.preparation_instructions,
        "serving_size": str(recipe.serving_size),
        "preparation_time_minutes": recipe.preparation_time_minutes,
        "other_cost_ugx": str(other_cost),
        "wastage_percent": str(recipe.wastage_percent),
        "ingredient_cost_ugx": str(ingredient_cost),
        "total_cost_ugx": str(total_cost),
        "gross_profit_ugx": str(gross_profit),
        "gross_margin_percent": str(gross_margin),
        "availability": availability,
        "availability_ingredients": ingredient_states,
        "auto_unavailable_when_insufficient": recipe.auto_unavailable_when_insufficient,
        "is_active": recipe.is_active,
        "updated_at": recipe.updated_at,
        "created_at": recipe.created_at,
        "ingredients": ingredients,
    }


def save_inventory_recipe(request, recipe=None):
    from django.apps import apps

    ProductModel = apps.get_model("core", "Product")
    payload = dict(request.data)
    source = None
    if payload.get("duplicate_from"):
        source = get_object_or_404(
            Recipe.objects.select_related("product").prefetch_related(
                "ingredients__item"
            ),
            pk=payload["duplicate_from"],
        )
        if not payload.get("ingredients"):
            payload["ingredients"] = [
                {
                    "item": row.item_id,
                    "quantity": str(row.quantity),
                    "unit": row.unit_of_measure,
                    "wastage_percent": str(row.wastage_percent),
                    "notes": row.notes,
                }
                for row in source.ingredients.all()
            ]
        for key in (
            "name",
            "description",
            "preparation_instructions",
            "serving_size",
            "preparation_time_minutes",
            "other_cost_ugx",
            "wastage_percent",
        ):
            payload.setdefault(key, getattr(source, key))
    if recipe is None and payload.get("id"):
        recipe = get_object_or_404(
            Recipe.objects.select_for_update().select_related("product"),
            pk=payload["id"],
        )
    if recipe is not None:
        recipe = Recipe.objects.select_for_update().select_related("product").get(
            pk=recipe.pk
        )
    product_id = payload.get("product", recipe.product_id if recipe else None)
    product = get_object_or_404(ProductModel, pk=product_id)
    stock_deduction_stage = str(
        payload.get("stock_deduction_stage", product.stock_deduction_stage)
    )
    valid_stock_deduction_stages = {
        value
        for value, _ in ProductModel._meta.get_field(
            "stock_deduction_stage"
        ).choices
    }
    if stock_deduction_stage not in valid_stock_deduction_stages:
        raise ValidationError(
            {"stock_deduction_stage": "Choose a valid stock deduction stage."}
        )
    if (
        product.product_type
        not in (ProductModel.ProductType.SELLABLE, ProductModel.ProductType.COMPOSITE)
        or not product.allow_sales
    ):
        raise ValidationError(
            {"product": "Choose an existing sellable menu product."}
        )
    if source and source.product_id == product.pk:
        raise ValidationError({"product": "Choose a different product for the duplicate recipe."})
    if recipe is None:
        recipe = Recipe.objects.select_for_update().filter(product=product).first()
    if Recipe.objects.filter(product=product).exclude(
        pk=recipe.pk if recipe else None
    ).exists():
        raise ValidationError(
            {"product": "This menu product already has a recipe."}
        )
    is_new = recipe is None
    if is_new and not payload.get("ingredients"):
        raise ValidationError({"ingredients": "Add at least one ingredient."})
    before_snapshot = recipe_version_snapshot(recipe) if recipe else None
    if recipe is None:
        recipe = Recipe(product=product, created_by=request.user)
    elif recipe.product_id != product.pk:
        recipe.product = product
    fields = {
        "name": str(payload.get("name", product.name)).strip() or product.name,
        "description": str(payload.get("description", recipe.description)),
        "preparation_instructions": str(
            payload.get("preparation_instructions", recipe.preparation_instructions)
        ),
        "serving_size": payload.get("serving_size", recipe.serving_size),
        "preparation_time_minutes": payload.get(
            "preparation_time_minutes", recipe.preparation_time_minutes
        ),
        "other_cost_ugx": payload.get("other_cost_ugx", recipe.other_cost_ugx),
        "wastage_percent": payload.get(
            "wastage_percent", recipe.wastage_percent
        ),
    }
    for field in ("serving_size", "other_cost_ugx", "wastage_percent"):
        try:
            fields[field] = Decimal(str(fields[field]))
        except (InvalidOperation, TypeError, ValueError) as error:
            raise ValidationError({field: "Enter a valid decimal value."}) from error
    if fields["serving_size"] <= 0:
        raise ValidationError({"serving_size": "Serving size must be greater than zero."})
    if fields["other_cost_ugx"] < 0:
        raise ValidationError({"other_cost_ugx": "Preparation cost cannot be negative."})
    if not Decimal("0") <= fields["wastage_percent"] <= Decimal("100"):
        raise ValidationError({"wastage_percent": "Wastage must be from 0 to 100."})
    try:
        fields["preparation_time_minutes"] = int(fields["preparation_time_minutes"])
    except (TypeError, ValueError) as error:
        raise ValidationError(
            {"preparation_time_minutes": "Enter a valid preparation time."}
        ) from error
    if fields["preparation_time_minutes"] < 0:
        raise ValidationError(
            {"preparation_time_minutes": "Preparation time cannot be negative."}
        )
    recipe.product = product
    for field, value in fields.items():
        setattr(recipe, field, value)
    if "code" in payload:
        recipe.code = str(payload.get("code") or "").strip() or None
    if "auto_unavailable_when_insufficient" in payload:
        recipe.auto_unavailable_when_insufficient = bool(
            payload["auto_unavailable_when_insufficient"]
        )
    if "is_active" in payload:
        recipe.is_active = bool(payload["is_active"])
    elif not recipe.is_active:
        recipe.is_active = True
    if recipe.code and Recipe.objects.filter(code=recipe.code).exclude(
        pk=recipe.pk
    ).exists():
        raise ValidationError({"code": "Recipe code is already in use."})
    recipe.updated_by = request.user
    recipe.save()

    ingredient_payload = payload.get("ingredients")
    if ingredient_payload is not None:
        if not isinstance(ingredient_payload, list) or not ingredient_payload:
            raise ValidationError({"ingredients": "Add at least one ingredient."})
        ingredient_ids = set()
        new_ingredients = []
        for index, row in enumerate(ingredient_payload):
            try:
                item_id = int(row.get("item"))
            except (TypeError, ValueError, AttributeError) as error:
                raise ValidationError(
                    {"ingredients": f"Ingredient {index + 1} needs an inventory item."}
                ) from error
            if item_id in ingredient_ids:
                raise ValidationError(
                    {"ingredients": "An ingredient can only appear once per recipe."}
                )
            ingredient_ids.add(item_id)
            item = get_object_or_404(
                PurchasingItem,
                pk=item_id,
                is_active=True,
                item_type=PurchasingItem.ItemType.STOCK,
            )
            try:
                quantity = Decimal(str(row.get("quantity", "")))
                wastage_percent = Decimal(str(row.get("wastage_percent", "0")))
            except (InvalidOperation, TypeError, ValueError) as error:
                raise ValidationError(
                    {"ingredients": f"Ingredient {index + 1} has an invalid quantity or wastage."}
                ) from error
            if quantity <= 0:
                raise ValidationError(
                    {"ingredients": f"Ingredient {index + 1} quantity must be greater than zero."}
                )
            if not Decimal("0") <= wastage_percent <= Decimal("100"):
                raise ValidationError(
                    {"ingredients": f"Ingredient {index + 1} wastage must be from 0 to 100."}
                )
            unit = str(row.get("unit") or item.unit_of_measure).strip()
            if not unit:
                raise ValidationError(
                    {"ingredients": f"Ingredient {index + 1} needs a measurement unit."}
                )
            recipe_quantity_in_item_units(quantity, unit, item.unit_of_measure)
            new_ingredients.append(
                RecipeIngredient(
                    recipe=recipe,
                    item=item,
                    quantity=quantity,
                    unit_of_measure=unit,
                    wastage_percent=wastage_percent,
                    notes=str(row.get("notes", "")).strip()[:240],
                )
            )
        recipe.ingredients.all().delete()
        RecipeIngredient.objects.bulk_create(new_ingredients)
    if not recipe.ingredients.exists():
        raise ValidationError({"ingredients": "Add at least one recipe ingredient."})

    product.recipe_enabled = True
    product.stock_deduction_stage = stock_deduction_stage
    product.save(
        update_fields=("recipe_enabled", "stock_deduction_stage", "updated_at")
    )
    transaction.on_commit(invalidate_product_catalog_cache)

    if is_new:
        version = 1
        summary = "Recipe created"
    else:
        latest_version = recipe.versions.order_by("-version").first()
        if latest_version is None:
            version = 2
            RecipeVersion.objects.create(
                recipe=recipe,
                version=1,
                snapshot=before_snapshot,
                change_summary="Existing recipe before version history",
                created_by=request.user,
            )
        else:
            version = latest_version.version + 1
        summary = str(payload.get("change_summary", "Recipe updated"))[:240]
    RecipeVersion.objects.create(
        recipe=recipe,
        version=version,
        snapshot=recipe_version_snapshot(recipe),
        change_summary=summary,
        created_by=request.user,
    )
    first_ingredient = recipe.ingredients.select_related("item").first()
    if first_ingredient:
        record_recipe_cost_changes(
            first_ingredient.item,
            actor=request.user,
            reason="recipe_created" if is_new else "recipe_updated",
            recipe_id=recipe.pk,
        )
    for ingredient in recipe.ingredients.select_related("item"):
        sync_recipe_availability_for_item(ingredient.item)
    InventoryAuditLog.objects.create(
        actor=request.user,
        action="recipe_created" if is_new else "recipe_updated",
        object_type="Recipe",
        object_id=str(recipe.id),
        details={"product": product.id, "version": version},
    )
    return recipe, is_new


class InventoryRecipeView(PurchasingAPIView):
    roles_by_method = {
        "GET": READ_ROLES,
        "POST": (MANAGER, STOREKEEPER),
    }

    def get(self, request):
        recipes = Recipe.objects.select_related(
            "product", "product__category"
        ).prefetch_related("ingredients__item")
        if request.query_params.get("include_inactive") != "true":
            recipes = recipes.filter(is_active=True)
        product_id = request.query_params.get("product")
        if product_id:
            recipes = recipes.filter(product_id=product_id)
        return Response([serialize_inventory_recipe(recipe) for recipe in recipes])

    @transaction.atomic
    def post(self, request):
        recipe, is_new = save_inventory_recipe(request)
        return Response(
            serialize_inventory_recipe(recipe),
            status=status.HTTP_201_CREATED if is_new else status.HTTP_200_OK,
        )


class InventoryRecipeDetail(PurchasingAPIView):
    roles_by_method = {
        "GET": READ_ROLES,
        "PATCH": (MANAGER, STOREKEEPER),
        "DELETE": (MANAGER, STOREKEEPER),
    }

    def get(self, request, pk):
        recipe = get_object_or_404(
            Recipe.objects.select_related("product", "product__category").prefetch_related(
                "ingredients__item"
            ),
            pk=pk,
        )
        data = serialize_inventory_recipe(recipe)
        data["versions"] = [
            {
                "version": version.version,
                "change_summary": version.change_summary,
                "created_at": version.created_at,
                "created_by": (
                    version.created_by.get_full_name()
                    or version.created_by.username
                    if version.created_by
                    else ""
                ),
                "snapshot": version.snapshot,
            }
            for version in recipe.versions.select_related("created_by").all()
        ]
        return Response(data)

    @transaction.atomic
    def patch(self, request, pk):
        recipe = get_object_or_404(Recipe, pk=pk)
        recipe, _ = save_inventory_recipe(request, recipe)
        return Response(serialize_inventory_recipe(recipe))

    @transaction.atomic
    def delete(self, request, pk):
        recipe = get_object_or_404(Recipe.objects.select_for_update(), pk=pk)
        recipe.is_active = False
        recipe.updated_by = request.user
        recipe.save(update_fields=("is_active", "updated_by", "updated_at"))
        InventoryAuditLog.objects.create(
            actor=request.user,
            action="recipe_deactivated",
            object_type="Recipe",
            object_id=str(recipe.pk),
            details={"product": recipe.product_id},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class InventoryRecipeDashboard(PurchasingAPIView):
    def get(self, request):
        from django.apps import apps

        ProductModel = apps.get_model("core", "Product")
        products = ProductModel.objects.filter(
            allow_sales=True,
            product_type__in=(
                ProductModel.ProductType.SELLABLE,
                ProductModel.ProductType.COMPOSITE,
            ),
        )
        recipes = Recipe.objects.filter(is_active=True).select_related(
            "product", "product__category"
        ).prefetch_related("ingredients__item")
        serialized = [serialize_inventory_recipe(recipe) for recipe in recipes]
        configured_ids = recipes.values_list("product_id", flat=True)
        replenishment = []
        items = PurchasingItem.objects.filter(
            is_active=True,
            item_type=PurchasingItem.ItemType.STOCK,
            reorder_level__gt=0,
            quantity_on_hand__lte=F("reorder_level"),
        ).order_by("quantity_on_hand", "name")
        for item in items[:10]:
            replenishment.append(
                {
                    "id": item.pk,
                    "name": item.name,
                    "sku": item.sku or "",
                    "category": item.category,
                    "image_url": item.image_url,
                    "quantity": str(item.quantity_on_hand),
                    "unit": item.unit_of_measure,
                    "minimum": str(item.reorder_level),
                    "unit_cost": str(item.average_unit_cost_ugx),
                }
            )
        updated_costs = RecipeCostHistory.objects.filter(
            created_at__gte=timezone.now() - timedelta(days=30)
        ).exclude(reason="recipe_created").values("recipe_id").distinct().count()
        recently_updated = sorted(
            serialized,
            key=lambda row: row["updated_at"],
            reverse=True,
        )[:5]
        return Response(
            {
                "total_recipes": Recipe.objects.count(),
                "configured_recipes": len(serialized),
                "unconfigured_products": products.exclude(
                    pk__in=configured_ids
                ).count(),
                "total_ingredients": PurchasingItem.objects.filter(
                    is_active=True,
                    item_type=PurchasingItem.ItemType.STOCK,
                ).count(),
                "low_stock_recipes": sum(
                    row["availability"] in ("limited", "insufficient")
                    for row in serialized
                ),
                "updated_costs": updated_costs,
                "recently_updated": recently_updated,
                "replenishment_items": replenishment,
            }
        )


class IngredientOpeningStockSerializer(serializers.Serializer):
    opening_quantity = serializers.DecimalField(
        max_digits=14,
        decimal_places=3,
        min_value=Decimal("0.001"),
        required=False,
    )
    opening_unit_cost_ugx = serializers.DecimalField(
        max_digits=14,
        decimal_places=2,
        min_value=Decimal("0"),
        required=False,
    )

    def validate(self, attrs):
        if ("opening_quantity" in attrs) != ("opening_unit_cost_ugx" in attrs):
            raise serializers.ValidationError(
                "Opening quantity and unit cost must be provided together."
            )
        return attrs


class InventoryRecipeIngredients(PurchasingAPIView):
    roles_by_method = {"POST": (MANAGER, PROCUREMENT, STOREKEEPER)}

    def get(self, request):
        items = PurchasingItem.objects.filter(
            is_active=True, item_type=PurchasingItem.ItemType.STOCK
        ).order_by("name")
        search = request.query_params.get("q", "").strip()
        if search:
            items = items.filter(
                Q(name__icontains=search)
                | Q(sku__icontains=search)
                | Q(category__icontains=search)
            )
        category = request.query_params.get("category")
        if category:
            items = items.filter(category__iexact=category)
        if request.query_params.get("picker") == "true":
            raw_ids = request.query_params.get("ids", "").strip()
            if raw_ids:
                try:
                    item_ids = [int(value) for value in raw_ids.split(",")]
                except ValueError as error:
                    raise ValidationError(
                        {"ids": "Provide comma-separated inventory item IDs."}
                    ) from error
                if any(item_id < 1 for item_id in item_ids):
                    raise ValidationError({"ids": "Inventory item IDs must be positive."})
                items = items.filter(pk__in=item_ids)
            picker_rows = items.order_by("name", "pk").values(
                "id",
                "name",
                "sku",
                "category",
                "quantity_on_hand",
                "unit_of_measure",
                "reorder_level",
            )
            if not raw_ids:
                picker_rows = picker_rows[:100]
            return Response(
                [
                    {
                        "id": row["id"],
                        "name": row["name"],
                        "sku": row["sku"] or "",
                        "category": row["category"],
                        "quantity": str(row["quantity_on_hand"]),
                        "unit": row["unit_of_measure"],
                        "status": (
                            "out"
                            if row["quantity_on_hand"] <= 0
                            else "low"
                            if row["reorder_level"] > 0
                            and row["quantity_on_hand"] <= row["reorder_level"]
                            else "in"
                        ),
                    }
                    for row in picker_rows
                ]
            )
        rows = []
        for item in items:
            latest_supplier_movement = item.inventory_movements.filter(
                supplier__isnull=False
            ).select_related("supplier").first()
            uses = list(
                RecipeIngredient.objects.filter(
                    item=item, recipe__is_active=True
                )
                .select_related("recipe__product")
                .values(
                    "recipe_id",
                    "recipe__name",
                    "recipe__product__name",
                    "quantity",
                    "unit_of_measure",
                    "wastage_percent",
                )
            )
            movements = InventoryStockMovement.objects.filter(
                item=item,
                source_type__in=("order", "order_cancellation"),
                consumed_product__isnull=False,
            )
            totals = movements.aggregate(
                quantity_out_total=Sum("quantity_out"),
                quantity_in_total=Sum("quantity_in"),
                value_out=Sum("total_value_ugx", filter=Q(quantity_out__gt=0)),
                value_in=Sum("total_value_ugx", filter=Q(quantity_in__gt=0)),
            )
            status_name = (
                "out"
                if item.quantity_on_hand <= 0
                else "low"
                if item.reorder_level > 0
                and item.quantity_on_hand <= item.reorder_level
                else "in"
            )
            rows.append(
                {
                    "id": item.pk,
                    "name": item.name,
                    "sku": item.sku or "",
                    "category": item.category,
                    "image_url": item.image_url,
                    "quantity": str(item.quantity_on_hand),
                    "unit": item.unit_of_measure,
                    "unit_cost": str(item.average_unit_cost_ugx),
                    "stock_value": str(
                        item.quantity_on_hand * item.average_unit_cost_ugx
                    ),
                    "minimum": str(item.reorder_level),
                    "supplier": (
                        latest_supplier_movement.supplier.name
                        if latest_supplier_movement
                        else ""
                    ),
                    "status": status_name,
                    "total_consumed": str(
                        (totals["quantity_out_total"] or Decimal("0"))
                        - (totals["quantity_in_total"] or Decimal("0"))
                    ),
                    "total_consumption_cost": str(
                        (totals["value_out"] or Decimal("0"))
                        - (totals["value_in"] or Decimal("0"))
                    ),
                    "used_in": [
                        {
                            "recipe_id": row["recipe_id"],
                            "recipe": row["recipe__name"]
                            or row["recipe__product__name"],
                            "product": row["recipe__product__name"],
                            "quantity": str(row["quantity"]),
                            "unit": row["unit_of_measure"],
                            "wastage_percent": str(row["wastage_percent"]),
                        }
                        for row in uses
                    ],
                }
            )
        return Response(rows)

    @transaction.atomic
    def post(self, request):
        opening_stock = IngredientOpeningStockSerializer(data=request.data)
        opening_stock.is_valid(raise_exception=True)
        name = str(request.data.get("name", "")).strip()
        if not name:
            raise ValidationError({"name": "Ingredient name is required."})
        duplicate = PurchasingItem.objects.filter(
            name__iexact=name,
            item_type=PurchasingItem.ItemType.STOCK,
            is_active=True,
        ).first()
        if duplicate:
            raise ValidationError(
                {
                    "name": (
                        f"{duplicate.name} already exists in inventory. "
                        f"Select the existing item instead of creating a duplicate."
                    ),
                    "existing_item_id": duplicate.pk,
                }
            )
        serializer = PurchasingItemSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        item = serializer.save()
        if opening_stock.validated_data:
            location = get_main_inventory_location()
            post_inventory_movement(
                item=item,
                location=location,
                movement_type=InventoryStockMovement.MovementType.OPENING,
                quantity_in=opening_stock.validated_data["opening_quantity"],
                unit_cost_ugx=opening_stock.validated_data[
                    "opening_unit_cost_ugx"
                ],
                reason="Opening stock on ingredient creation",
                actor=request.user,
                approved_by=request.user,
                source_type="ingredient_creation",
                source_id=str(item.pk),
            )
            item.refresh_from_db()
        audit(
            request.user,
            "purchasing_item",
            item.pk,
            "created_from_recipe_workspace",
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class InventoryRecipeIngredientUsage(PurchasingAPIView):
    def get(self, request, pk):
        item = get_object_or_404(PurchasingItem, pk=pk)
        movements = InventoryStockMovement.objects.filter(
            item=item,
            source_type__in=("order", "order_cancellation"),
            consumed_product__isnull=False,
        ).select_related("consumed_product").order_by("-created_at")
        if request.query_params.get("range") or request.query_params.get("start"):
            start, end = parse_report_dates(request)
            movements = movements.filter(created_at__date__range=(start, end))
        order_ids = [
            int(value)
            for value in movements.values_list("source_id", flat=True)[:500]
            if str(value).isdigit()
        ]
        order_numbers = dict(
            Order.objects.filter(pk__in=order_ids).values_list("pk", "number")
        )
        rows = [
            {
                "movement": movement.reference,
                "date": movement.created_at,
                "product": movement.consumed_product.name,
                "order_id": order_numbers.get(
                    int(movement.source_id)
                    if str(movement.source_id).isdigit()
                    else None,
                    movement.source_id,
                ),
                "movement_type": movement.movement_type,
                "quantity": str(movement.quantity_out - movement.quantity_in),
                "unit": item.unit_of_measure,
                "unit_cost": str(movement.unit_cost_ugx),
                "total_cost": str(
                    movement.total_value_ugx
                    if movement.quantity_out
                    else -movement.total_value_ugx
                ),
            }
            for movement in movements[:500]
        ]
        usage_by_product = {}
        usage_by_date = {}
        for movement in movements:
            sign = Decimal("1") if movement.quantity_out else Decimal("-1")
            product_row = usage_by_product.setdefault(
                movement.consumed_product_id,
                {
                    "product_id": movement.consumed_product_id,
                    "product": movement.consumed_product.name,
                    "quantity": Decimal("0"),
                    "cost": Decimal("0"),
                    "transactions": 0,
                },
            )
            product_row["quantity"] += movement.quantity_out - movement.quantity_in
            product_row["cost"] += movement.total_value_ugx * sign
            product_row["transactions"] += 1
            date_key = movement.created_at.date().isoformat()
            date_row = usage_by_date.setdefault(
                date_key,
                {"date": date_key, "quantity": Decimal("0"), "cost": Decimal("0")},
            )
            date_row["quantity"] += movement.quantity_out - movement.quantity_in
            date_row["cost"] += movement.total_value_ugx * sign
        purchase_history = [
            {
                "movement": movement.reference,
                "date": movement.created_at,
                "supplier": movement.supplier.name if movement.supplier else "",
                "transaction": movement.source_id,
                "quantity": str(movement.quantity_in),
                "unit_cost": str(movement.unit_cost_ugx),
                "total_cost": str(movement.total_value_ugx),
            }
            for movement in item.inventory_movements.filter(
                source_type="goods_receipt"
            ).select_related("supplier").order_by("-created_at")[:100]
        ]
        movement_history = [
            {
                "movement": movement.reference,
                "date": movement.created_at,
                "movement_type": movement.movement_type,
                "quantity_in": str(movement.quantity_in),
                "quantity_out": str(movement.quantity_out),
                "unit_cost": str(movement.unit_cost_ugx),
                "total_cost": str(movement.total_value_ugx),
                "reason": movement.reason,
                "transaction": movement.source_id,
            }
            for movement in item.inventory_movements.order_by("-created_at")[:200]
        ]
        movement_totals = movements.aggregate(
            quantity_out_total=Sum("quantity_out"),
            quantity_in_total=Sum("quantity_in"),
            value_out=Sum("total_value_ugx", filter=Q(quantity_out__gt=0)),
            value_in=Sum("total_value_ugx", filter=Q(quantity_in__gt=0)),
        )
        return Response(
            {
                "ingredient": {
                    "id": item.pk,
                    "name": item.name,
                    "sku": item.sku or "",
                    "quantity": str(item.quantity_on_hand),
                    "unit": item.unit_of_measure,
                },
                "total_quantity": str(
                    (movement_totals["quantity_out_total"] or Decimal("0"))
                    - (movement_totals["quantity_in_total"] or Decimal("0"))
                ),
                "total_cost": str(
                    (movement_totals["value_out"] or Decimal("0"))
                    - (movement_totals["value_in"] or Decimal("0"))
                ),
                "recipes": [
                    {
                        "id": ingredient.recipe_id,
                        "name": ingredient.recipe.name or ingredient.recipe.product.name,
                        "product": ingredient.recipe.product.name,
                        "quantity": str(ingredient.quantity),
                        "unit": ingredient.unit_of_measure,
                    }
                    for ingredient in RecipeIngredient.objects.filter(
                        item=item, recipe__is_active=True
                    ).select_related("recipe__product")
                ],
                "consumption_by_product": [
                    {
                        **row,
                        "quantity": str(row["quantity"]),
                        "cost": str(row["cost"]),
                    }
                    for row in sorted(
                        usage_by_product.values(),
                        key=lambda entry: entry["quantity"],
                        reverse=True,
                    )
                ],
                "consumption_by_date": [
                    {
                        **row,
                        "quantity": str(row["quantity"]),
                        "cost": str(row["cost"]),
                    }
                    for row in sorted(
                        usage_by_date.values(), key=lambda entry: entry["date"]
                    )
                ],
                "movements": rows,
                "purchase_history": purchase_history,
                "movement_history": movement_history,
            }
        )


class InventoryRecipeReports(PurchasingAPIView):
    def get(self, request):
        report_type = request.query_params.get("report", "costing")
        allowed = {
            "costing",
            "profitability",
            "ingredient_consumption",
            "most_used",
            "cost_changes",
            "wastage",
            "low_stock",
            "unconfigured",
        }
        if report_type not in allowed:
            raise ValidationError({"report": "Choose a supported recipe report."})
        start, end = parse_report_dates(request)
        product_id = request.query_params.get("product")
        category_id = request.query_params.get("category")
        recipes = Recipe.objects.filter(is_active=True).select_related(
            "product", "product__category"
        ).prefetch_related("ingredients__item")
        if product_id:
            recipes = recipes.filter(product_id=product_id)
        if category_id:
            recipes = recipes.filter(product__category_id=category_id)
        recipe_rows = [serialize_inventory_recipe(recipe) for recipe in recipes]
        columns = []
        rows = []
        if report_type in ("costing", "profitability"):
            columns = [
                "Recipe",
                "Product",
                "Category",
                "Ingredient Cost",
                "Preparation Cost",
                "Total Cost",
                "Selling Price",
                "Gross Profit",
                "Gross Margin %",
            ]
            rows = [
                {
                    "recipe": row["name"],
                    "product": row["product"],
                    "category": row["category"],
                    "ingredient_cost_ugx": row["ingredient_cost_ugx"],
                    "preparation_cost_ugx": row["other_cost_ugx"],
                    "total_cost_ugx": row["total_cost_ugx"],
                    "selling_price": row["selling_price"],
                    "gross_profit_ugx": row["gross_profit_ugx"],
                    "gross_margin_percent": row["gross_margin_percent"],
                }
                for row in recipe_rows
            ]
        elif report_type in ("ingredient_consumption", "most_used", "wastage"):
            movements = InventoryStockMovement.objects.filter(
                created_at__date__range=(start, end),
                consumed_product__isnull=False,
            ).select_related("item", "consumed_product", "location")
            if report_type == "wastage":
                movements = movements.filter(
                    movement_type=InventoryStockMovement.MovementType.WASTAGE
                )
            else:
                movements = movements.filter(
                    source_type__in=("order", "order_cancellation")
                )
            if product_id:
                movements = movements.filter(consumed_product_id=product_id)
            if category_id:
                movements = movements.filter(
                    consumed_product__category_id=category_id
                )
            if report_type == "most_used":
                grouped = {}
                for movement in movements:
                    row = grouped.setdefault(
                        movement.item_id,
                        {
                            "ingredient": movement.item.name,
                            "quantity": Decimal("0"),
                            "unit": movement.item.unit_of_measure,
                            "cost": Decimal("0"),
                            "transactions": 0,
                        },
                    )
                    direction = Decimal("1") if movement.quantity_out else Decimal("-1")
                    row["quantity"] += (
                        movement.quantity_out - movement.quantity_in
                    )
                    row["cost"] += movement.total_value_ugx * direction
                    row["transactions"] += 1
                columns = ["Ingredient", "Quantity Used", "Unit", "Cost", "Transactions"]
                rows = [
                    {
                        "ingredient": row["ingredient"],
                        "quantity": str(row["quantity"]),
                        "unit": row["unit"],
                        "cost_ugx": str(row["cost"]),
                        "transactions": row["transactions"],
                    }
                    for row in sorted(
                        grouped.values(),
                        key=lambda item: item["quantity"],
                        reverse=True,
                    )
                ]
            else:
                columns = [
                    "Date",
                    "Ingredient",
                    "Menu Product",
                    "Order",
                    "Movement",
                    "Quantity",
                    "Unit",
                    "Cost",
                ]
                order_ids = [
                    int(value)
                    for value in movements.values_list("source_id", flat=True)
                    if str(value).isdigit()
                ]
                order_numbers = dict(
                    Order.objects.filter(pk__in=order_ids).values_list("pk", "number")
                )
                rows = [
                    {
                        "date": movement.created_at.date().isoformat(),
                        "ingredient": movement.item.name,
                        "product": movement.consumed_product.name,
                        "order": order_numbers.get(
                            int(movement.source_id)
                            if str(movement.source_id).isdigit()
                            else None,
                            movement.source_id,
                        ),
                        "movement": movement.movement_type,
                        "quantity": str(movement.quantity_out - movement.quantity_in),
                        "unit": movement.item.unit_of_measure,
                        "cost_ugx": str(
                            movement.total_value_ugx
                            if movement.quantity_out
                            else -movement.total_value_ugx
                        ),
                    }
                    for movement in movements
                ]
        elif report_type == "cost_changes":
            history = RecipeCostHistory.objects.filter(
                created_at__date__range=(start, end),
                recipe__is_active=True,
            ).select_related("recipe__product", "recorded_by")
            if product_id:
                history = history.filter(recipe__product_id=product_id)
            if category_id:
                history = history.filter(recipe__product__category_id=category_id)
            columns = ["Date", "Recipe", "Reason", "Ingredient Cost", "Total Cost", "Changed By"]
            rows = [
                {
                    "date": entry.created_at.date().isoformat(),
                    "recipe": entry.recipe.name or entry.recipe.product.name,
                    "reason": entry.reason,
                    "ingredient_cost_ugx": str(entry.ingredient_cost_ugx),
                    "total_cost_ugx": str(entry.total_cost_ugx),
                    "changed_by": (
                        entry.recorded_by.get_full_name()
                        or entry.recorded_by.username
                        if entry.recorded_by
                        else ""
                    ),
                }
                for entry in history
            ]
        elif report_type == "low_stock":
            columns = ["Recipe", "Product", "Availability", "Ingredient", "Stock", "Required", "Unit"]
            rows = []
            for recipe in recipe_rows:
                for ingredient in recipe["ingredients"]:
                    if ingredient["stock_status"] in ("low", "out"):
                        rows.append(
                            {
                                "recipe": recipe["name"],
                                "product": recipe["product"],
                                "availability": recipe["availability"],
                                "ingredient": ingredient["item"],
                                "stock": ingredient["available_stock"],
                                "required": ingredient["quantity_per_serving"],
                                "unit": ingredient["item_unit"],
                            }
                        )
        else:
            from django.apps import apps

            ProductModel = apps.get_model("core", "Product")
            configured = Recipe.objects.filter(is_active=True).values("product_id")
            products = ProductModel.objects.filter(
                allow_sales=True,
                product_type__in=(
                    ProductModel.ProductType.SELLABLE,
                    ProductModel.ProductType.COMPOSITE,
                ),
            ).exclude(pk__in=configured).select_related("category")
            if product_id:
                products = products.filter(pk=product_id)
            if category_id:
                products = products.filter(category_id=category_id)
            columns = ["Product", "Category", "Selling Price", "SKU"]
            rows = [
                {
                    "product": product.name,
                    "category": product.category.name,
                    "selling_price": str(product.price_ugx),
                    "sku": product.sku,
                }
                for product in products
            ]

        export_format = request.query_params.get("export")
        if export_format:
            data_rows = [[csv_safe_value(value) for value in columns]]
            data_rows.extend(
                [
                    [
                        csv_safe_value(value)
                        for value in row.values()
                    ]
                    for row in rows
                ]
            )
            if export_format == "csv":
                output = HttpResponse(content_type="text/csv; charset=utf-8")
                output["Content-Disposition"] = (
                    f'attachment; filename="recipe-{report_type}-{start}-{end}.csv"'
                )
                writer = csv.writer(output)
                writer.writerows(data_rows)
                return output
            if export_format == "xlsx":
                return HttpResponse(
                    report_xlsx(data_rows),
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={
                        "Content-Disposition": (
                            f'attachment; filename="recipe-{report_type}-{start}-{end}.xlsx"'
                        )
                    },
                )
            if export_format == "pdf":
                return FileResponse(
                    BytesIO(report_pdf(data_rows, report_type, start, end)),
                    as_attachment=True,
                    filename=f"recipe-{report_type}-{start}-{end}.pdf",
                    content_type="application/pdf",
                )
            raise ValidationError({"export": "Choose csv, xlsx, or pdf."})
        return Response(
            {
                "report": report_type,
                "start": start,
                "end": end,
                "columns": columns,
                "rows": rows,
                "summary": {"rows": len(rows)},
            }
        )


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
