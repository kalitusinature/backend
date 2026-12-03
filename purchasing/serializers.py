from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework import serializers

from core.staff_api_serializers import (
    ImageFileField,
    _delete_cloudinary_image,
    _new_image_public_id,
    _upload_cloudinary_image,
)

from .models import (
    FinanceAccount,
    GoodsReceipt,
    GoodsReceiptLine,
    PaymentAllocation,
    PurchaseApproval,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReturn,
    PurchaseReturnLine,
    PurchasingItem,
    PurchasingSettings,
    Supplier,
    SupplierCategory,
    SupplierCreditNote,
    SupplierInvoice,
    SupplierInvoiceLine,
    SupplierPayment,
)
from .services import generate_purchasing_item_sku

CENT = Decimal("0.01")


def line_amounts(quantity, unit_price, discount_percent, tax_percent):
    subtotal = (quantity * unit_price).quantize(CENT, rounding=ROUND_HALF_UP)
    discount = (subtotal * discount_percent / Decimal("100")).quantize(
        CENT, rounding=ROUND_HALF_UP
    )
    taxable = subtotal - discount
    tax = (taxable * tax_percent / Decimal("100")).quantize(
        CENT, rounding=ROUND_HALF_UP
    )
    return subtotal, discount, tax, taxable + tax


class SupplierCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = SupplierCategory
        fields = ("id", "name")


class SupplierSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.name", read_only=True)
    outstanding_balance_ugx = serializers.SerializerMethodField()

    class Meta:
        model = Supplier
        fields = (
            "id",
            "name",
            "contact_person",
            "phone",
            "email",
            "address",
            "tin",
            "category",
            "category_name",
            "products",
            "payment_terms",
            "payment_details",
            "notes",
            "is_active",
            "outstanding_balance_ugx",
            "created_at",
        )
        read_only_fields = ("id", "created_at", "outstanding_balance_ugx")

    def get_outstanding_balance_ugx(self, supplier):
        total = Decimal("0.00")
        for invoice in supplier.invoices.exclude(
            status__in=(SupplierInvoice.Status.DRAFT, SupplierInvoice.Status.CANCELLED)
        ).prefetch_related("payment_allocations", "credit_notes"):
            total += invoice_outstanding(invoice)
        return total

    def create(self, validated_data):
        validated_data["created_by"] = self.context["request"].user
        return super().create(validated_data)


class PurchasingItemSerializer(serializers.ModelSerializer):
    image_file = ImageFileField(required=False, write_only=True)
    remove_image = serializers.BooleanField(required=False, write_only=True)
    linked_menu_product_name = serializers.CharField(
        source="linked_menu_product.name", read_only=True
    )
    expense_account_name = serializers.CharField(
        source="expense_account.name", read_only=True
    )

    class Meta:
        model = PurchasingItem
        fields = (
            "id",
            "name",
            "sku",
            "category",
            "description",
            "item_type",
            "unit_of_measure",
            "image_url",
            "image_file",
            "remove_image",
            "linked_menu_product",
            "linked_menu_product_name",
            "expense_account",
            "expense_account_name",
            "quantity_on_hand",
            "average_unit_cost_ugx",
            "reorder_level",
            "maximum_stock",
            "reorder_quantity",
            "preferred_supplier",
            "storage_location",
            "tracking_method",
            "is_active",
        )
        read_only_fields = ("id", "quantity_on_hand", "average_unit_cost_ugx")

    def validate(self, attrs):
        if attrs.get("image_file") and attrs.get("remove_image"):
            raise serializers.ValidationError(
                {"remove_image": "Upload a replacement or remove the current image, not both."}
            )
        item_type = attrs.get("item_type", getattr(self.instance, "item_type", None))
        if (
            self.instance
            and item_type != self.instance.item_type
            and self.instance.stock_movements.exists()
        ):
            raise serializers.ValidationError(
                {"item_type": "An item with stock movement history cannot change type."}
            )
        if item_type == PurchasingItem.ItemType.SERVICE:
            attrs["quantity_on_hand"] = Decimal("0")
            attrs["average_unit_cost_ugx"] = Decimal("0")
            attrs["linked_menu_product"] = None
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        image_file = validated_data.pop("image_file", None)
        validated_data.pop("remove_image", None)
        if not str(validated_data.get("sku") or "").strip():
            validated_data["sku"] = generate_purchasing_item_sku(
                validated_data["name"],
                validated_data.get(
                    "item_type", PurchasingItem.ItemType.STOCK
                ),
            )
        item = super().create(validated_data)
        if image_file:
            result = _upload_cloudinary_image(
                image_file, _new_image_public_id("inventory_items")
            )
            item.image_url = result["secure_url"]
            item.image_public_id = result["public_id"]
            item.save(update_fields=("image_url", "image_public_id", "updated_at"))
        return item

    @transaction.atomic
    def update(self, instance, validated_data):
        image_file = validated_data.pop("image_file", None)
        remove_image = validated_data.pop("remove_image", False)
        old_image_public_id = instance.image_public_id

        if not instance.sku and not str(validated_data.get("sku") or "").strip():
            validated_data["sku"] = generate_purchasing_item_sku(
                validated_data.get("name", instance.name),
                validated_data.get("item_type", instance.item_type),
            )
        if image_file:
            validated_data.pop("image_url", None)
        elif remove_image:
            validated_data["image_url"] = ""
            validated_data["image_public_id"] = ""
        elif (
            "image_url" in validated_data
            and validated_data["image_url"] != instance.image_url
            and old_image_public_id
        ):
            validated_data["image_public_id"] = ""

        item = super().update(instance, validated_data)
        if image_file:
            result = _upload_cloudinary_image(
                image_file, _new_image_public_id("inventory_items")
            )
            item.image_url = result["secure_url"]
            item.image_public_id = result["public_id"]
            item.save(update_fields=("image_url", "image_public_id", "updated_at"))

        if old_image_public_id and old_image_public_id != item.image_public_id:
            transaction.on_commit(
                lambda: _delete_cloudinary_image(old_image_public_id)
            )
        return item


class PurchaseOrderLineSerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(source="item.name", read_only=True)
    item_type = serializers.CharField(source="item.item_type", read_only=True)

    class Meta:
        model = PurchaseOrderLine
        fields = (
            "id",
            "item",
            "item_name",
            "item_type",
            "description",
            "quantity",
            "unit_of_measure",
            "unit_price_ugx",
            "discount_percent",
            "tax_percent",
            "line_total_ugx",
            "received_quantity",
        )
        read_only_fields = ("id", "line_total_ugx", "received_quantity")

    def validate(self, attrs):
        item = attrs.get("item", getattr(self.instance, "item", None))
        if item and not item.is_active:
            raise serializers.ValidationError({"item": "Select an active purchasing item."})
        if attrs.get("discount_percent", Decimal("0")) > 100:
            raise serializers.ValidationError({"discount_percent": "Must not exceed 100%."})
        if attrs.get("tax_percent", Decimal("0")) > 100:
            raise serializers.ValidationError({"tax_percent": "Must not exceed 100%."})
        return attrs


class PurchaseOrderSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    created_by_name = serializers.CharField(
        source="created_by.get_full_name", read_only=True
    )
    items = PurchaseOrderLineSerializer(many=True)
    approvals = serializers.SerializerMethodField()

    class Meta:
        model = PurchaseOrder
        fields = (
            "id",
            "number",
            "supplier",
            "supplier_name",
            "order_date",
            "expected_delivery_date",
            "delivery_location",
            "notes",
            "status",
            "total_amount_ugx",
            "created_by",
            "created_by_name",
            "created_at",
            "items",
            "approvals",
        )
        read_only_fields = (
            "id",
            "number",
            "status",
            "total_amount_ugx",
            "created_by",
            "created_at",
            "approvals",
        )

    def get_approvals(self, purchase_order):
        return PurchaseApprovalSerializer(
            purchase_order.approvals.select_related("decided_by"), many=True
        ).data

    def validate_supplier(self, supplier):
        if not supplier.is_active:
            raise serializers.ValidationError("Select an active supplier.")
        return supplier

    def validate_items(self, items):
        if not items:
            raise serializers.ValidationError("Add at least one purchase order item.")
        return items

    @transaction.atomic
    def create(self, validated_data):
        lines = validated_data.pop("items")
        order = PurchaseOrder.objects.create(
            **validated_data, created_by=self.context["request"].user
        )
        self._replace_lines(order, lines)
        return order

    @transaction.atomic
    def update(self, instance, validated_data):
        if instance.status not in (
            PurchaseOrder.Status.DRAFT,
            PurchaseOrder.Status.REJECTED,
        ):
            raise serializers.ValidationError(
                {"detail": "Only draft or rejected purchase orders can be edited."}
            )
        lines = validated_data.pop("items", None)
        instance = super().update(instance, validated_data)
        if lines is not None:
            self._replace_lines(instance, lines)
        return instance

    @staticmethod
    def _replace_lines(order, lines):
        order.items.all().delete()
        total = Decimal("0.00")
        for line in lines:
            line_total = line_amounts(
                line["quantity"],
                line["unit_price_ugx"],
                line.get("discount_percent", Decimal("0")),
                line.get("tax_percent", Decimal("0")),
            )[3]
            PurchaseOrderLine.objects.create(
                purchase_order=order, line_total_ugx=line_total, **line
            )
            total += line_total
        order.total_amount_ugx = total
        order.save(update_fields=("total_amount_ugx", "updated_at"))


class PurchaseApprovalSerializer(serializers.ModelSerializer):
    decided_by_name = serializers.CharField(
        source="decided_by.get_full_name", read_only=True
    )

    class Meta:
        model = PurchaseApproval
        fields = ("id", "decision", "notes", "decided_by_name", "decided_at")


class GoodsReceiptLineSerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(
        source="purchase_order_line.item.name", read_only=True
    )
    quantity_ordered = serializers.DecimalField(
        source="purchase_order_line.quantity",
        max_digits=14,
        decimal_places=3,
        read_only=True,
    )
    quantity_remaining = serializers.SerializerMethodField()

    class Meta:
        model = GoodsReceiptLine
        fields = (
            "id",
            "purchase_order_line",
            "item_name",
            "quantity_ordered",
            "quantity_received",
            "quantity_rejected",
            "quantity_remaining",
            "unit_cost_ugx",
            "batch_number",
            "expiry_date",
        )
        read_only_fields = ("id", "item_name", "quantity_ordered", "quantity_remaining")

    def get_quantity_remaining(self, receipt_line):
        line = receipt_line.purchase_order_line
        return line.quantity - line.received_quantity


class GoodsReceiptSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(
        source="purchase_order.supplier.name", read_only=True
    )
    purchase_order_number = serializers.CharField(
        source="purchase_order.number", read_only=True
    )
    items = GoodsReceiptLineSerializer(many=True)

    class Meta:
        model = GoodsReceipt
        fields = (
            "id",
            "number",
            "purchase_order",
            "purchase_order_number",
            "supplier_name",
            "received_date",
            "received_by",
            "status",
            "delivery_notes",
            "confirmed_at",
            "created_at",
            "items",
        )
        read_only_fields = (
            "id",
            "number",
            "received_by",
            "status",
            "confirmed_at",
            "created_at",
        )

    def validate(self, attrs):
        order = attrs.get("purchase_order", getattr(self.instance, "purchase_order", None))
        if order and order.status not in (
            PurchaseOrder.Status.ORDERED,
            PurchaseOrder.Status.PARTIALLY_RECEIVED,
        ):
            raise serializers.ValidationError(
                {"purchase_order": "The order must be marked ordered before receiving goods."}
            )
        for line in attrs.get("items", []):
            if (
                order
                and line["purchase_order_line"].purchase_order_id != order.id
            ):
                raise serializers.ValidationError(
                    {"items": "Each received item must belong to the selected purchase order."}
                )
        return attrs

    def validate_items(self, items):
        if not items:
            raise serializers.ValidationError("Add at least one received item.")
        return items

    @transaction.atomic
    def create(self, validated_data):
        lines = validated_data.pop("items")
        receipt = GoodsReceipt.objects.create(
            **validated_data, received_by=self.context["request"].user
        )
        for line in lines:
            GoodsReceiptLine.objects.create(receipt=receipt, **line)
        return receipt


class SupplierInvoiceLineSerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(source="item.name", read_only=True)

    class Meta:
        model = SupplierInvoiceLine
        fields = (
            "id",
            "item",
            "item_name",
            "description",
            "quantity",
            "unit_of_measure",
            "unit_price_ugx",
            "discount_percent",
            "tax_percent",
            "subtotal_ugx",
            "discount_ugx",
            "tax_ugx",
            "line_total_ugx",
        )
        read_only_fields = (
            "id",
            "item_name",
            "subtotal_ugx",
            "discount_ugx",
            "tax_ugx",
            "line_total_ugx",
        )

    def validate(self, attrs):
        if attrs.get("discount_percent", Decimal("0")) > 100:
            raise serializers.ValidationError({"discount_percent": "Must not exceed 100%."})
        if attrs.get("tax_percent", Decimal("0")) > 100:
            raise serializers.ValidationError({"tax_percent": "Must not exceed 100%."})
        return attrs


def invoice_allocated(invoice):
    return invoice.payment_allocations.filter(
        payment__reversed_at__isnull=True
    ).aggregate(total=Sum("amount_ugx"))["total"] or Decimal("0.00")


def invoice_credits(invoice):
    return invoice.credit_notes.aggregate(total=Sum("amount_ugx"))["total"] or Decimal("0.00")


def invoice_outstanding(invoice):
    return invoice.total_ugx - invoice_allocated(invoice) - invoice_credits(invoice)


class SupplierInvoiceSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    purchase_order_number = serializers.CharField(
        source="purchase_order.number", read_only=True
    )
    amount_paid_ugx = serializers.SerializerMethodField()
    outstanding_ugx = serializers.SerializerMethodField()
    effective_status = serializers.SerializerMethodField()
    goods_receipts = serializers.PrimaryKeyRelatedField(
        queryset=GoodsReceipt.objects.all(), many=True, required=False
    )
    items = SupplierInvoiceLineSerializer(many=True)

    class Meta:
        model = SupplierInvoice
        fields = (
            "id",
            "supplier",
            "supplier_name",
            "supplier_invoice_number",
            "purchase_order",
            "purchase_order_number",
            "goods_receipts",
            "invoice_date",
            "due_date",
            "subtotal_ugx",
            "discount_ugx",
            "tax_ugx",
            "total_ugx",
            "amount_paid_ugx",
            "outstanding_ugx",
            "status",
            "effective_status",
            "attachment",
            "notes",
            "created_by",
            "posted_at",
            "created_at",
            "items",
        )
        read_only_fields = (
            "id",
            "subtotal_ugx",
            "discount_ugx",
            "tax_ugx",
            "total_ugx",
            "amount_paid_ugx",
            "outstanding_ugx",
            "effective_status",
            "status",
            "created_by",
            "posted_at",
            "created_at",
        )

    def get_amount_paid_ugx(self, invoice):
        return invoice_allocated(invoice)

    def get_outstanding_ugx(self, invoice):
        return invoice_outstanding(invoice)

    def get_effective_status(self, invoice):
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

    def validate(self, attrs):
        supplier = attrs.get("supplier", getattr(self.instance, "supplier", None))
        po = attrs.get("purchase_order", getattr(self.instance, "purchase_order", None))
        if supplier and not supplier.is_active:
            raise serializers.ValidationError(
                {"supplier": "Select an active supplier."}
            )
        if supplier and po and po.supplier_id != supplier.id:
            raise serializers.ValidationError(
                {"purchase_order": "The purchase order must belong to this supplier."}
            )
        receipts = attrs.get("goods_receipts")
        if receipts is not None:
            for receipt in receipts:
                if receipt.purchase_order.supplier_id != supplier.id:
                    raise serializers.ValidationError(
                        {"goods_receipts": "Each receipt must belong to this supplier."}
                    )
                if receipt.status != GoodsReceipt.Status.CONFIRMED:
                    raise serializers.ValidationError(
                        {"goods_receipts": "Only confirmed receipts may be linked."}
                    )
                if po and receipt.purchase_order_id != po.id:
                    raise serializers.ValidationError(
                        {"goods_receipts": "Receipts must belong to the selected purchase order."}
                    )
        if self.instance and self.instance.status != SupplierInvoice.Status.DRAFT:
            raise serializers.ValidationError(
                {"detail": "Only draft supplier invoices can be edited."}
            )
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        lines = validated_data.pop("items")
        receipts = validated_data.pop("goods_receipts", [])
        invoice = SupplierInvoice.objects.create(
            **validated_data, created_by=self.context["request"].user
        )
        invoice.goods_receipts.set(receipts)
        self._replace_lines(invoice, lines)
        return invoice

    @transaction.atomic
    def update(self, instance, validated_data):
        lines = validated_data.pop("items", None)
        receipts = validated_data.pop("goods_receipts", None)
        invoice = super().update(instance, validated_data)
        if receipts is not None:
            invoice.goods_receipts.set(receipts)
        if lines is not None:
            self._replace_lines(invoice, lines)
        return invoice

    @staticmethod
    def _replace_lines(invoice, lines):
        invoice.items.all().delete()
        subtotal = discount = tax = total = Decimal("0.00")
        for line in lines:
            row = line_amounts(
                line["quantity"],
                line["unit_price_ugx"],
                line.get("discount_percent", Decimal("0")),
                line.get("tax_percent", Decimal("0")),
            )
            subtotal += row[0]
            discount += row[1]
            tax += row[2]
            total += row[3]
            SupplierInvoiceLine.objects.create(
                invoice=invoice,
                subtotal_ugx=row[0],
                discount_ugx=row[1],
                tax_ugx=row[2],
                line_total_ugx=row[3],
                **line,
            )
        invoice.subtotal_ugx = subtotal
        invoice.discount_ugx = discount
        invoice.tax_ugx = tax
        invoice.total_ugx = total
        invoice.save(
            update_fields=("subtotal_ugx", "discount_ugx", "tax_ugx", "total_ugx")
        )


class PaymentAllocationSerializer(serializers.ModelSerializer):
    invoice_number = serializers.CharField(
        source="invoice.supplier_invoice_number", read_only=True
    )

    class Meta:
        model = PaymentAllocation
        fields = ("id", "invoice", "invoice_number", "amount_ugx")


class SupplierPaymentSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    payment_account_name = serializers.CharField(
        source="payment_account.name", read_only=True
    )
    allocations = PaymentAllocationSerializer(many=True)

    class Meta:
        model = SupplierPayment
        fields = (
            "id",
            "number",
            "supplier",
            "supplier_name",
            "payment_date",
            "amount_ugx",
            "method",
            "transaction_reference",
            "payment_account",
            "payment_account_name",
            "notes",
            "recorded_by",
            "reversed_at",
            "reversal_reason",
            "created_at",
            "allocations",
        )
        read_only_fields = (
            "id",
            "number",
            "recorded_by",
            "reversed_at",
            "reversal_reason",
            "created_at",
        )

    def validate(self, attrs):
        allocations = attrs.get("allocations", [])
        if not allocations:
            raise serializers.ValidationError(
                {"allocations": "Allocate the payment to at least one invoice."}
            )
        supplier = attrs["supplier"]
        account = attrs["payment_account"]
        finance_settings = PurchasingSettings.objects.filter(pk=1).first()
        if (
            not account.is_active
            or account.account_type != FinanceAccount.AccountType.ASSET
            or finance_settings is None
            or account.pk
            not in (finance_settings.cash_account_id, finance_settings.bank_account_id)
        ):
            raise serializers.ValidationError(
                {"payment_account": "Choose a cash or bank asset account."}
            )
        total = sum((row["amount_ugx"] for row in allocations), Decimal("0.00"))
        if total != attrs["amount_ugx"]:
            raise serializers.ValidationError(
                {"allocations": "Allocation amounts must equal the payment amount."}
            )
        seen = set()
        for row in allocations:
            invoice = row["invoice"]
            if invoice.supplier_id != supplier.id:
                raise serializers.ValidationError(
                    {"allocations": "Every allocated invoice must belong to this supplier."}
                )
            if invoice.status in (
                SupplierInvoice.Status.DRAFT,
                SupplierInvoice.Status.CANCELLED,
            ):
                raise serializers.ValidationError(
                    {"allocations": "Payments can only be allocated to posted invoices."}
                )
            if invoice.id in seen:
                raise serializers.ValidationError(
                    {"allocations": "Each invoice may appear only once."}
                )
            seen.add(invoice.id)
            if row["amount_ugx"] > invoice_outstanding(invoice):
                raise serializers.ValidationError(
                    {"allocations": f"Allocation exceeds the outstanding balance for {invoice.supplier_invoice_number}."}
                )
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        allocations = validated_data.pop("allocations")
        payment = SupplierPayment.objects.create(
            **validated_data, recorded_by=self.context["request"].user
        )
        for allocation in allocations:
            PaymentAllocation.objects.create(payment=payment, **allocation)
        return payment


class PurchaseReturnLineSerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(
        source="goods_receipt_line.purchase_order_line.item.name", read_only=True
    )

    class Meta:
        model = PurchaseReturnLine
        fields = ("id", "goods_receipt_line", "item_name", "quantity", "amount_ugx")
        read_only_fields = ("id", "item_name", "amount_ugx")


class PurchaseReturnSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    purchase_order_number = serializers.CharField(
        source="purchase_order.number", read_only=True
    )
    items = PurchaseReturnLineSerializer(many=True)

    class Meta:
        model = PurchaseReturn
        fields = (
            "id",
            "number",
            "supplier",
            "supplier_name",
            "purchase_order",
            "purchase_order_number",
            "invoice",
            "return_date",
            "reason",
            "authorized_by",
            "status",
            "created_at",
            "items",
        )
        read_only_fields = ("id", "number", "authorized_by", "status", "created_at")

    def validate(self, attrs):
        supplier = attrs.get("supplier", getattr(self.instance, "supplier", None))
        purchase_order = attrs.get(
            "purchase_order", getattr(self.instance, "purchase_order", None)
        )
        invoice = attrs.get("invoice", getattr(self.instance, "invoice", None))
        if purchase_order and supplier and purchase_order.supplier_id != supplier.id:
            raise serializers.ValidationError(
                {"purchase_order": "Purchase order and supplier do not match."}
            )
        if invoice and purchase_order and invoice.purchase_order_id != purchase_order.id:
            raise serializers.ValidationError(
                {"invoice": "Invoice must be linked to the selected purchase order."}
            )
        if invoice and invoice.status == SupplierInvoice.Status.CANCELLED:
            raise serializers.ValidationError(
                {"invoice": "Cancelled supplier invoices cannot be linked to a return."}
            )
        return attrs

    def validate_items(self, items):
        if not items:
            raise serializers.ValidationError("Add at least one returned item.")
        receipt_line_ids = [line["goods_receipt_line"].id for line in items]
        if len(receipt_line_ids) != len(set(receipt_line_ids)):
            raise serializers.ValidationError(
                "Each received item may appear only once in a return."
            )
        return items

    @transaction.atomic
    def create(self, validated_data):
        lines = validated_data.pop("items")
        purchase_return = PurchaseReturn.objects.create(
            **validated_data, authorized_by=self.context["request"].user
        )
        for line in lines:
            PurchaseReturnLine.objects.create(purchase_return=purchase_return, **line)
        return purchase_return


class PurchasingSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = PurchasingSettings
        fields = (
            "approval_threshold_ugx",
            "inventory_account",
            "grni_account",
            "payable_account",
            "cash_account",
            "bank_account",
            "expense_account",
            "tax_asset_account",
            "sales_revenue_account",
            "accounts_receivable_account",
            "sales_tax_liability_account",
            "cogs_account",
        )

    def validate(self, attrs):
        types = {
            "inventory_account": FinanceAccount.AccountType.ASSET,
            "grni_account": FinanceAccount.AccountType.LIABILITY,
            "payable_account": FinanceAccount.AccountType.LIABILITY,
            "cash_account": FinanceAccount.AccountType.ASSET,
            "bank_account": FinanceAccount.AccountType.ASSET,
            "expense_account": FinanceAccount.AccountType.EXPENSE,
            "tax_asset_account": FinanceAccount.AccountType.ASSET,
            "sales_revenue_account": FinanceAccount.AccountType.INCOME,
            "accounts_receivable_account": FinanceAccount.AccountType.ASSET,
            "sales_tax_liability_account": FinanceAccount.AccountType.LIABILITY,
            "cogs_account": FinanceAccount.AccountType.EXPENSE,
        }
        for field, expected_type in types.items():
            account = attrs.get(field, getattr(self.instance, field, None))
            if account and (
                not account.is_active or account.account_type != expected_type
            ):
                raise serializers.ValidationError(
                    {field: f"Choose an active {expected_type} account."}
                )
        return attrs


class FinanceAccountSerializer(serializers.ModelSerializer):
    class Meta:
        model = FinanceAccount
        fields = ("id", "code", "name", "account_type", "is_active")
