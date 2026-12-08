import uuid
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q, Sum
from django.utils import timezone
from django.utils.text import slugify


class SupplierCategory(models.Model):
    name = models.CharField(max_length=80, unique=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "supplier categories"

    def __str__(self):
        return self.name


class Supplier(models.Model):
    name = models.CharField(max_length=160)
    contact_person = models.CharField(max_length=120, blank=True)
    phone = models.CharField(max_length=40, blank=True)
    email = models.EmailField(blank=True)
    address = models.TextField(blank=True)
    tin = models.CharField(max_length=40, blank=True)
    category = models.ForeignKey(
        SupplierCategory,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="suppliers",
    )
    products = models.ManyToManyField("PurchasingItem", blank=True, related_name="suppliers")
    payment_terms = models.CharField(max_length=120, blank=True)
    payment_details = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_suppliers",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "id"]

    def __str__(self):
        return self.name


class FinanceAccount(models.Model):
    class AccountType(models.TextChoices):
        ASSET = "asset", "Asset"
        LIABILITY = "liability", "Liability"
        EQUITY = "equity", "Equity"
        INCOME = "income", "Income"
        EXPENSE = "expense", "Expense"

    code = models.CharField(max_length=12, unique=True)
    name = models.CharField(max_length=120, unique=True)
    account_type = models.CharField(max_length=12, choices=AccountType.choices)
    is_active = models.BooleanField(default=True)
    is_system = models.BooleanField(default=False)

    class Meta:
        ordering = ["code"]

    def __str__(self):
        return f"{self.code} — {self.name}"


class PurchasingSettings(models.Model):
    approval_threshold_ugx = models.DecimalField(
        max_digits=14, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )
    inventory_account = models.ForeignKey(
        FinanceAccount, on_delete=models.PROTECT, related_name="+"
    )
    grni_account = models.ForeignKey(
        FinanceAccount, on_delete=models.PROTECT, related_name="+"
    )
    payable_account = models.ForeignKey(
        FinanceAccount, on_delete=models.PROTECT, related_name="+"
    )
    cash_account = models.ForeignKey(
        FinanceAccount, on_delete=models.PROTECT, related_name="+"
    )
    bank_account = models.ForeignKey(
        FinanceAccount, on_delete=models.PROTECT, related_name="+"
    )
    expense_account = models.ForeignKey(
        FinanceAccount, on_delete=models.PROTECT, related_name="+"
    )
    tax_asset_account = models.ForeignKey(
        FinanceAccount, on_delete=models.PROTECT, related_name="+"
    )
    cogs_account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    sales_revenue_account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    accounts_receivable_account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    sales_tax_liability_account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)


class PurchasingItem(models.Model):
    class TrackingMethod(models.TextChoices):
        STANDARD = "standard", "Standard"
        BATCH_EXPIRY = "batch_expiry", "Batch and expiry"
        SERIALIZED = "serialized", "Serialized"

    class ItemType(models.TextChoices):
        STOCK = "stock", "Inventory item"
        SERVICE = "service", "Non-stock service"

    name = models.CharField(max_length=160)
    sku = models.CharField(max_length=48, blank=True, unique=True, null=True)
    category = models.CharField(max_length=80, blank=True)
    description = models.TextField(blank=True)
    item_type = models.CharField(
        max_length=12, choices=ItemType.choices, default=ItemType.STOCK
    )
    unit_of_measure = models.CharField(max_length=32, default="each")
    image_url = models.URLField(max_length=1000, blank=True)
    image_public_id = models.CharField(max_length=255, blank=True)
    linked_menu_product = models.ForeignKey(
        "core.Product",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="purchasing_items",
    )
    expense_account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="purchasing_items",
    )
    quantity_on_hand = models.DecimalField(
        max_digits=14, decimal_places=3, default=0, validators=[MinValueValidator(0)]
    )
    average_unit_cost_ugx = models.DecimalField(
        max_digits=14, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )
    reorder_level = models.DecimalField(
        max_digits=14, decimal_places=3, default=0, validators=[MinValueValidator(0)]
    )
    maximum_stock = models.DecimalField(
        max_digits=14, decimal_places=3, default=0, validators=[MinValueValidator(0)]
    )
    reorder_quantity = models.DecimalField(
        max_digits=14, decimal_places=3, default=0, validators=[MinValueValidator(0)]
    )
    preferred_supplier = models.ForeignKey(
        Supplier,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="preferred_inventory_items",
    )
    storage_location = models.ForeignKey(
        "InventoryLocation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="primary_inventory_items",
    )
    tracking_method = models.CharField(
        max_length=20,
        choices=TrackingMethod.choices,
        default=TrackingMethod.STANDARD,
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity_on_hand__gte=0),
                name="purchasing_item_nonnegative_stock",
            )
        ]

    def __str__(self):
        return self.name


def new_reference(prefix):
    return f"{prefix}-{timezone.localdate():%y%m%d}-{uuid.uuid4().hex[:8].upper()}"


class PurchaseOrder(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PENDING_APPROVAL = "pending_approval", "Pending approval"
        REJECTED = "rejected", "Rejected"
        APPROVED = "approved", "Approved"
        ORDERED = "ordered", "Ordered"
        PARTIALLY_RECEIVED = "partially_received", "Partially received"
        FULLY_RECEIVED = "fully_received", "Fully received"
        CANCELLED = "cancelled", "Cancelled"

    number = models.CharField(max_length=24, unique=True, editable=False)
    supplier = models.ForeignKey(
        Supplier, on_delete=models.PROTECT, related_name="purchase_orders"
    )
    order_date = models.DateField(default=timezone.localdate)
    expected_delivery_date = models.DateField(null=True, blank=True)
    delivery_location = models.CharField(max_length=160, blank=True)
    notes = models.TextField(blank=True)
    status = models.CharField(
        max_length=24, choices=Status.choices, default=Status.DRAFT, db_index=True
    )
    total_amount_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_purchase_orders",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def save(self, *args, **kwargs):
        if not self.number:
            self.number = new_reference("PO")
        super().save(*args, **kwargs)

    def __str__(self):
        return self.number


class PurchaseOrderLine(models.Model):
    purchase_order = models.ForeignKey(
        PurchaseOrder, on_delete=models.CASCADE, related_name="items"
    )
    item = models.ForeignKey(
        PurchasingItem, on_delete=models.PROTECT, related_name="purchase_order_lines"
    )
    description = models.CharField(max_length=200, blank=True)
    quantity = models.DecimalField(
        max_digits=14, decimal_places=3, validators=[MinValueValidator(Decimal("0.001"))]
    )
    unit_of_measure = models.CharField(max_length=32)
    unit_price_ugx = models.DecimalField(
        max_digits=14, decimal_places=2, validators=[MinValueValidator(0)]
    )
    discount_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )
    tax_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )
    line_total_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    received_quantity = models.DecimalField(
        max_digits=14, decimal_places=3, default=0, validators=[MinValueValidator(0)]
    )

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(discount_percent__lte=100),
                name="purchase_line_discount_max_100",
            ),
            models.CheckConstraint(
                condition=Q(tax_percent__lte=100),
                name="purchase_line_tax_max_100",
            ),
        ]

    def calculate_total(self):
        subtotal = self.quantity * self.unit_price_ugx
        discounted = subtotal * (1 - self.discount_percent / 100)
        return (discounted * (1 + self.tax_percent / 100)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )


class PurchaseApproval(models.Model):
    class Decision(models.TextChoices):
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    purchase_order = models.ForeignKey(
        PurchaseOrder, on_delete=models.CASCADE, related_name="approvals"
    )
    decision = models.CharField(max_length=12, choices=Decision.choices)
    notes = models.TextField(blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    decided_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-decided_at", "-pk"]


class GoodsReceipt(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        CONFIRMED = "confirmed", "Confirmed"
        CANCELLED = "cancelled", "Cancelled"

    number = models.CharField(max_length=24, unique=True, editable=False)
    purchase_order = models.ForeignKey(
        PurchaseOrder, on_delete=models.PROTECT, related_name="receipts"
    )
    received_date = models.DateField(default=timezone.localdate)
    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.DRAFT, db_index=True
    )
    delivery_notes = models.TextField(blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def save(self, *args, **kwargs):
        if not self.number:
            self.number = new_reference("GR")
        super().save(*args, **kwargs)


class GoodsReceiptLine(models.Model):
    receipt = models.ForeignKey(
        GoodsReceipt, on_delete=models.CASCADE, related_name="items"
    )
    purchase_order_line = models.ForeignKey(
        PurchaseOrderLine, on_delete=models.PROTECT, related_name="receipt_items"
    )
    quantity_received = models.DecimalField(
        max_digits=14, decimal_places=3, validators=[MinValueValidator(Decimal("0.001"))]
    )
    quantity_rejected = models.DecimalField(
        max_digits=14, decimal_places=3, default=0, validators=[MinValueValidator(0)]
    )
    unit_cost_ugx = models.DecimalField(
        max_digits=14, decimal_places=2, validators=[MinValueValidator(0)]
    )
    batch_number = models.CharField(max_length=80, blank=True)
    expiry_date = models.DateField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity_rejected__lte=F("quantity_received")),
                name="goods_receipt_rejected_not_over_received",
            )
        ]

    @property
    def accepted_quantity(self):
        return self.quantity_received - self.quantity_rejected


class SupplierInvoice(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        UNPAID = "unpaid", "Unpaid"
        PARTIALLY_PAID = "partially_paid", "Partially paid"
        PAID = "paid", "Paid"
        OVERDUE = "overdue", "Overdue"
        CANCELLED = "cancelled", "Cancelled"

    supplier = models.ForeignKey(
        Supplier, on_delete=models.PROTECT, related_name="invoices"
    )
    supplier_invoice_number = models.CharField(max_length=80)
    purchase_order = models.ForeignKey(
        PurchaseOrder,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invoices",
    )
    goods_receipts = models.ManyToManyField(
        GoodsReceipt, blank=True, related_name="supplier_invoices"
    )
    invoice_date = models.DateField()
    due_date = models.DateField(null=True, blank=True)
    subtotal_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    discount_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.DRAFT, db_index=True
    )
    attachment = models.FileField(
        upload_to="purchasing/supplier-invoices/", blank=True, null=True
    )
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_supplier_invoices",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-invoice_date", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=("supplier", "supplier_invoice_number"),
                name="unique_supplier_invoice_number",
            ),
            models.CheckConstraint(
                condition=Q(total_ugx__gte=0),
                name="supplier_invoice_nonnegative_total",
            ),
        ]

    def __str__(self):
        return self.supplier_invoice_number


class SupplierInvoiceLine(models.Model):
    invoice = models.ForeignKey(
        SupplierInvoice, on_delete=models.CASCADE, related_name="items"
    )
    item = models.ForeignKey(
        PurchasingItem, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    description = models.CharField(max_length=200)
    quantity = models.DecimalField(
        max_digits=14, decimal_places=3, validators=[MinValueValidator(Decimal("0.001"))]
    )
    unit_of_measure = models.CharField(max_length=32)
    unit_price_ugx = models.DecimalField(
        max_digits=14, decimal_places=2, validators=[MinValueValidator(0)]
    )
    discount_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )
    tax_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )
    subtotal_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    discount_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    line_total_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)


class SupplierPayment(models.Model):
    class Method(models.TextChoices):
        CASH = "cash", "Cash"
        MTN = "mtn_mobile_money", "MTN Mobile Money"
        AIRTEL = "airtel_money", "Airtel Money"
        BANK = "bank_transfer", "Bank transfer"
        CARD = "card", "Card"
        OTHER = "other", "Other"

    number = models.CharField(max_length=24, unique=True, editable=False)
    supplier = models.ForeignKey(
        Supplier, on_delete=models.PROTECT, related_name="payments"
    )
    payment_date = models.DateField(default=timezone.localdate)
    amount_ugx = models.DecimalField(
        max_digits=14, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )
    method = models.CharField(max_length=24, choices=Method.choices)
    transaction_reference = models.CharField(max_length=100, blank=True)
    payment_account = models.ForeignKey(
        FinanceAccount, on_delete=models.PROTECT, related_name="supplier_payments"
    )
    notes = models.TextField(blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    reversed_at = models.DateTimeField(null=True, blank=True)
    reversed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    reversal_reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-payment_date", "-pk"]

    def save(self, *args, **kwargs):
        if not self.number:
            self.number = new_reference("PAY")
        super().save(*args, **kwargs)


class PaymentAllocation(models.Model):
    payment = models.ForeignKey(
        SupplierPayment, on_delete=models.PROTECT, related_name="allocations"
    )
    invoice = models.ForeignKey(
        SupplierInvoice, on_delete=models.PROTECT, related_name="payment_allocations"
    )
    amount_ugx = models.DecimalField(
        max_digits=14, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("payment", "invoice"), name="unique_supplier_payment_allocation"
            )
        ]


class PurchaseReturn(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        POSTED = "posted", "Posted"
        CANCELLED = "cancelled", "Cancelled"

    number = models.CharField(max_length=24, unique=True, editable=False)
    supplier = models.ForeignKey(
        Supplier, on_delete=models.PROTECT, related_name="returns"
    )
    purchase_order = models.ForeignKey(
        PurchaseOrder, on_delete=models.PROTECT, related_name="returns"
    )
    invoice = models.ForeignKey(
        "SupplierInvoice",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="purchase_returns",
    )
    return_date = models.DateField(default=timezone.localdate)
    reason = models.TextField()
    authorized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.DRAFT
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.number:
            self.number = new_reference("RET")
        super().save(*args, **kwargs)


class PurchaseReturnLine(models.Model):
    purchase_return = models.ForeignKey(
        PurchaseReturn, on_delete=models.CASCADE, related_name="items"
    )
    goods_receipt_line = models.ForeignKey(
        GoodsReceiptLine, on_delete=models.PROTECT, related_name="return_items"
    )
    quantity = models.DecimalField(
        max_digits=14, decimal_places=3, validators=[MinValueValidator(Decimal("0.001"))]
    )
    amount_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)


class SupplierCreditNote(models.Model):
    number = models.CharField(max_length=80)
    supplier = models.ForeignKey(
        Supplier, on_delete=models.PROTECT, related_name="credit_notes"
    )
    purchase_return = models.OneToOneField(
        PurchaseReturn, on_delete=models.PROTECT, related_name="credit_note"
    )
    invoice = models.ForeignKey(
        SupplierInvoice,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="credit_notes",
    )
    amount_ugx = models.DecimalField(max_digits=14, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("supplier", "number"), name="unique_supplier_credit_note"
            )
        ]


class UnitOfMeasure(models.Model):
    code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=64)
    unit_type = models.CharField(
        max_length=16,
        choices=[
            ("weight", "Weight"),
            ("volume", "Volume"),
            ("quantity", "Quantity"),
        ],
        default="quantity",
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["unit_type", "name"]

    def __str__(self):
        return self.name


class UnitConversion(models.Model):
    from_unit = models.ForeignKey(
        UnitOfMeasure,
        on_delete=models.PROTECT,
        related_name="outgoing_conversions",
    )
    to_unit = models.ForeignKey(
        UnitOfMeasure,
        on_delete=models.PROTECT,
        related_name="incoming_conversions",
    )
    factor = models.DecimalField(
        max_digits=20,
        decimal_places=9,
        validators=[MinValueValidator(Decimal("0.000000001"))],
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("from_unit", "to_unit"),
                name="unique_inventory_unit_conversion",
            )
        ]


class InventoryLocation(models.Model):
    name = models.CharField(max_length=120, unique=True)
    code = models.CharField(max_length=32, unique=True)
    location_type = models.CharField(
        max_length=24,
        choices=[
            ("store", "Main store"),
            ("kitchen", "Kitchen"),
            ("restaurant", "Restaurant"),
            ("department", "Department"),
        ],
        default="store",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class InventoryStockBalance(models.Model):
    item = models.ForeignKey(
        PurchasingItem,
        on_delete=models.PROTECT,
        related_name="inventory_balances",
    )
    location = models.ForeignKey(
        InventoryLocation,
        on_delete=models.PROTECT,
        related_name="stock_balances",
    )
    quantity_on_hand = models.DecimalField(
        max_digits=18,
        decimal_places=3,
        default=0,
        validators=[MinValueValidator(0)],
    )
    average_unit_cost_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    low_stock_alert_active = models.BooleanField(default=False)
    out_of_stock_alert_active = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("item", "location"),
                name="unique_item_location_stock_balance",
            ),
            models.CheckConstraint(
                condition=Q(quantity_on_hand__gte=0),
                name="inventory_balance_nonnegative",
            ),
        ]


class InventoryStockBatch(models.Model):
    item = models.ForeignKey(
        PurchasingItem,
        on_delete=models.PROTECT,
        related_name="inventory_batches",
    )
    location = models.ForeignKey(
        InventoryLocation,
        on_delete=models.PROTECT,
        related_name="stock_batches",
    )
    batch_number = models.CharField(max_length=80)
    production_date = models.DateField(null=True, blank=True)
    expiry_date = models.DateField(null=True, blank=True)
    quantity_remaining = models.DecimalField(
        max_digits=18,
        decimal_places=3,
        default=0,
        validators=[MinValueValidator(0)],
    )
    unit_cost_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    supplier = models.ForeignKey(
        Supplier,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="inventory_batches",
    )
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["expiry_date", "received_at", "id"]


class InventoryStockMovementQuerySet(models.QuerySet):
    def delete(self):
        raise ValidationError(
            "Posted inventory movements cannot be deleted; post a reversal or adjustment."
        )


class InventoryStockMovement(models.Model):
    class MovementType(models.TextChoices):
        OPENING = "opening", "Opening Stock"
        RECEIPT = "receipt", "Supplier Purchase Received"
        SALES = "sales", "Restaurant Sales Consumption"
        INTERNAL = "internal", "Internal Usage"
        ACCOMMODATION = "accommodation", "Accommodation Consumption"
        TRANSFER_IN = "transfer_in", "Stock Transfer In"
        TRANSFER_OUT = "transfer_out", "Stock Transfer Out"
        ADJUSTMENT = "adjustment", "Stock Adjustment"
        POSITIVE_ADJUSTMENT = "positive_adjustment", "Positive Adjustment"
        NEGATIVE_ADJUSTMENT = "negative_adjustment", "Negative Adjustment"
        PHYSICAL_CORRECTION = "physical_correction", "Physical Stock Correction"
        LOSS = "loss", "Stock Loss"
        RETURN = "return", "Stock Return"
        CUSTOMER_RETURN = "customer_return", "Customer Return"
        PURCHASE_RETURN = "purchase_return", "Supplier Purchase Return"
        STOCK_INCREASE = "stock_increase", "Approved Stock Increase"
        ISSUE = "issue", "Other Authorized Issues"
        DAMAGED = "damaged", "Damaged Stock"
        EXPIRED = "expired", "Expired Stock"
        SPOILAGE = "spoilage", "Spoilage"
        THEFT = "theft", "Theft"
        MISSING = "missing", "Missing Stock"
        WASTAGE = "wastage", "Preparation Wastage"
        CORRECTION = "correction", "Correction"
        REVERSAL = "reversal", "Reversal"

    reference = models.CharField(max_length=32, unique=True, editable=False)
    item = models.ForeignKey(
        PurchasingItem,
        on_delete=models.PROTECT,
        related_name="inventory_movements",
    )
    consumed_product = models.ForeignKey(
        "core.Product",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="inventory_consumption_movements",
    )
    reversal_of = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reversal_movements",
    )
    location = models.ForeignKey(
        InventoryLocation,
        on_delete=models.PROTECT,
        related_name="stock_movements",
    )
    movement_type = models.CharField(max_length=24, choices=MovementType.choices)
    quantity_in = models.DecimalField(
        max_digits=18,
        decimal_places=3,
        default=0,
        validators=[MinValueValidator(0)],
    )
    quantity_out = models.DecimalField(
        max_digits=18,
        decimal_places=3,
        default=0,
        validators=[MinValueValidator(0)],
    )
    previous_balance = models.DecimalField(max_digits=18, decimal_places=3)
    new_balance = models.DecimalField(max_digits=18, decimal_places=3)
    unit_cost_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    total_value_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    source_type = models.CharField(max_length=32, blank=True)
    source_id = models.CharField(max_length=64, blank=True)
    idempotency_key = models.CharField(max_length=64, blank=True)
    department = models.CharField(max_length=120, blank=True)
    supplier = models.ForeignKey(
        Supplier,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="inventory_movements",
    )
    batch = models.ForeignKey(
        InventoryStockBatch,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="movements",
    )
    reason = models.CharField(max_length=240, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="inventory_movements",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_inventory_movements",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    objects = InventoryStockMovementQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=("idempotency_key",),
                condition=~Q(idempotency_key=""),
                name="unique_inventory_movement_idempotency_key",
            )
        ]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference("STM")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            "Posted inventory movements cannot be deleted; post a reversal or adjustment."
        )


class InventoryStockTransfer(models.Model):
    reference = models.CharField(max_length=32, unique=True, editable=False)
    item = models.ForeignKey(
        PurchasingItem, on_delete=models.PROTECT, related_name="stock_transfers"
    )
    source_location = models.ForeignKey(
        InventoryLocation, on_delete=models.PROTECT, related_name="transfers_out"
    )
    destination_location = models.ForeignKey(
        InventoryLocation, on_delete=models.PROTECT, related_name="transfers_in"
    )
    quantity = models.DecimalField(
        max_digits=18,
        decimal_places=3,
        validators=[MinValueValidator(Decimal("0.001"))],
    )
    unit_cost_ugx = models.DecimalField(max_digits=14, decimal_places=2)
    source_movement = models.OneToOneField(
        InventoryStockMovement,
        on_delete=models.PROTECT,
        related_name="transfer_source",
    )
    destination_movement = models.OneToOneField(
        InventoryStockMovement,
        on_delete=models.PROTECT,
        related_name="transfer_destination",
    )
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="inventory_stock_transfers",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference("TRF")
        super().save(*args, **kwargs)


class InventoryCustomerReturn(models.Model):
    reference = models.CharField(max_length=32, unique=True, editable=False)
    idempotency_key = models.CharField(max_length=64, unique=True)
    item = models.ForeignKey(
        PurchasingItem, on_delete=models.PROTECT, related_name="customer_returns"
    )
    location = models.ForeignKey(
        InventoryLocation, on_delete=models.PROTECT, related_name="customer_returns"
    )
    quantity = models.DecimalField(
        max_digits=18,
        decimal_places=3,
        validators=[MinValueValidator(Decimal("0.001"))],
    )
    unit_cost_ugx = models.DecimalField(max_digits=14, decimal_places=2)
    source_reference = models.CharField(max_length=100, blank=True)
    reason = models.CharField(max_length=240)
    approved_for_resale = models.BooleanField(default=False)
    movement = models.OneToOneField(
        InventoryStockMovement,
        on_delete=models.PROTECT,
        related_name="customer_return",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="inventory_customer_returns",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="approved_inventory_customer_returns",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference("CRN")
        super().save(*args, **kwargs)


class Recipe(models.Model):
    product = models.OneToOneField(
        "core.Product",
        on_delete=models.CASCADE,
        related_name="inventory_recipe",
    )
    name = models.CharField(max_length=160, blank=True)
    code = models.CharField(max_length=48, unique=True, null=True, blank=True)
    description = models.TextField(blank=True)
    preparation_instructions = models.TextField(blank=True)
    serving_size = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        default=1,
        validators=[MinValueValidator(Decimal("0.001"))],
    )
    preparation_time_minutes = models.PositiveSmallIntegerField(default=0)
    other_cost_ugx = models.DecimalField(
        max_digits=14, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )
    wastage_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    auto_unavailable_when_insufficient = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_inventory_recipes",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_inventory_recipes",
    )
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class RecipeIngredient(models.Model):
    recipe = models.ForeignKey(
        Recipe,
        on_delete=models.CASCADE,
        related_name="ingredients",
    )
    item = models.ForeignKey(
        PurchasingItem,
        on_delete=models.PROTECT,
        related_name="recipe_ingredients",
    )
    quantity = models.DecimalField(
        max_digits=14,
        decimal_places=3,
        validators=[MinValueValidator(Decimal("0.001"))],
    )
    unit_of_measure = models.CharField(max_length=32)
    wastage_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    notes = models.CharField(max_length=240, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("recipe", "item"),
                name="unique_recipe_inventory_item",
            )
        ]


class RecipeVersion(models.Model):
    recipe = models.ForeignKey(
        Recipe, on_delete=models.PROTECT, related_name="versions"
    )
    version = models.PositiveIntegerField()
    snapshot = models.JSONField(default=dict)
    change_summary = models.CharField(max_length=240, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recipe_versions_created",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-version"]
        constraints = [
            models.UniqueConstraint(
                fields=("recipe", "version"), name="unique_recipe_version"
            )
        ]


class RecipeCostHistory(models.Model):
    recipe = models.ForeignKey(
        Recipe, on_delete=models.PROTECT, related_name="cost_history"
    )
    ingredient_cost_ugx = models.DecimalField(max_digits=14, decimal_places=2)
    other_cost_ugx = models.DecimalField(max_digits=14, decimal_places=2)
    total_cost_ugx = models.DecimalField(max_digits=14, decimal_places=2)
    cost_snapshot = models.JSONField(default=list)
    reason = models.CharField(max_length=64)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recipe_cost_changes_recorded",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class StockDeduction(models.Model):
    order = models.ForeignKey(
        "core.Order",
        on_delete=models.PROTECT,
        related_name="inventory_deductions",
    )
    status_at_deduction = models.CharField(max_length=16)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("order", "status_at_deduction"),
                name="unique_order_inventory_deduction",
            )
        ]


class StockLossRecord(models.Model):
    item = models.ForeignKey(
        PurchasingItem,
        on_delete=models.PROTECT,
        related_name="loss_records",
    )
    location = models.ForeignKey(
        InventoryLocation,
        on_delete=models.PROTECT,
        related_name="loss_records",
    )
    quantity = models.DecimalField(
        max_digits=18,
        decimal_places=3,
        validators=[MinValueValidator(Decimal("0.001"))],
    )
    reason = models.CharField(max_length=32)
    department = models.CharField(max_length=120, blank=True)
    unit_cost_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(0)],
    )
    total_value_ugx = models.DecimalField(max_digits=14, decimal_places=2)
    notes = models.TextField(blank=True)
    support_document_url = models.URLField(max_length=1000, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="recorded_stock_losses",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_stock_losses",
    )
    created_at = models.DateTimeField(auto_now_add=True)


class StockAdjustmentRecord(models.Model):
    item = models.ForeignKey(
        PurchasingItem,
        on_delete=models.PROTECT,
        related_name="adjustment_records",
    )
    location = models.ForeignKey(
        InventoryLocation,
        on_delete=models.PROTECT,
        related_name="adjustment_records",
    )
    system_quantity = models.DecimalField(max_digits=18, decimal_places=3)
    actual_quantity = models.DecimalField(
        max_digits=18,
        decimal_places=3,
        validators=[MinValueValidator(0)],
    )
    difference = models.DecimalField(max_digits=18, decimal_places=3)
    reason = models.CharField(max_length=32)
    notes = models.TextField(blank=True)
    adjusted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="stock_adjustments",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_stock_adjustments",
    )
    created_at = models.DateTimeField(auto_now_add=True)


class StockTakingSession(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SUBMITTED = "submitted", "Submitted"
        APPROVED = "approved", "Approved"
        CANCELLED = "cancelled", "Cancelled"

    reference = models.CharField(max_length=32, unique=True, editable=False)
    location = models.ForeignKey(
        InventoryLocation,
        on_delete=models.PROTECT,
        related_name="stock_taking_sessions",
    )
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.DRAFT, db_index=True
    )
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_stock_taking_sessions",
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_stock_taking_sessions",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_stock_taking_sessions",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference("STC")
        super().save(*args, **kwargs)


class StockTakingLine(models.Model):
    session = models.ForeignKey(
        StockTakingSession,
        on_delete=models.CASCADE,
        related_name="lines",
    )
    item = models.ForeignKey(
        PurchasingItem,
        on_delete=models.PROTECT,
        related_name="stock_taking_lines",
    )
    system_quantity = models.DecimalField(max_digits=18, decimal_places=3)
    physical_quantity = models.DecimalField(
        max_digits=18,
        decimal_places=3,
        validators=[MinValueValidator(0)],
    )
    unit_cost_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(0)],
    )
    reason = models.CharField(max_length=240, blank=True)
    movement = models.ForeignKey(
        InventoryStockMovement,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="stock_taking_lines",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("session", "item"),
                name="unique_stock_count_item",
            )
        ]


class InventoryAuditLog(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="inventory_audit_logs",
    )
    action = models.CharField(max_length=64)
    object_type = models.CharField(max_length=64)
    object_id = models.CharField(max_length=64)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class FinanceDepartment(models.Model):
    name = models.CharField(max_length=120, unique=True)
    code = models.CharField(max_length=32, unique=True)
    description = models.TextField(blank=True)
    manager = models.ForeignKey(
        "FinanceEmployee",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="managed_departments",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["name"]

    def save(self, *args, **kwargs):
        self.updated_at = timezone.now()
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = set(kwargs["update_fields"]) | {"updated_at"}
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class FinanceJobPosition(models.Model):
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=32, unique=True, blank=True)
    department = models.ForeignKey(
        FinanceDepartment,
        on_delete=models.PROTECT,
        related_name="positions",
    )
    job_description = models.TextField(blank=True)
    responsibilities = models.TextField(blank=True)
    reports_to = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="direct_reports",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["department__name", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=("department", "name"),
                name="unique_finance_position_per_department",
            )
        ]

    def __str__(self):
        return f"{self.name} — {self.department.name}"

    def save(self, *args, **kwargs):
        self.updated_at = timezone.now()
        if self.code:
            self.code = self.code.strip().upper()
        else:
            department_code = FinanceDepartment.objects.only("code").get(
                pk=self.department_id
            ).code
            title_code = slugify(self.name).replace("-", "_").upper()
            base = f"{department_code}_{title_code}".strip("_")[:32].rstrip("_")
            base = base or "POSITION"
            self.code = base
            suffix_number = 2
            while FinanceJobPosition.objects.filter(code__iexact=self.code).exclude(
                pk=self.pk
            ).exists():
                suffix = f"_{suffix_number}"
                self.code = f"{base[:32 - len(suffix)].rstrip('_')}{suffix}"
                suffix_number += 1
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = set(kwargs["update_fields"]) | {
                "code",
                "updated_at",
            }
        super().save(*args, **kwargs)


class FinanceExpenseCategory(models.Model):
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=32)
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="subcategories",
    )
    department = models.ForeignKey(
        FinanceDepartment,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="expense_categories",
    )
    account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        related_name="expense_categories",
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("code",),
                name="unique_finance_expense_category_code",
            )
        ]
        ordering = ["name"]

    def __str__(self):
        return self.name


class AccountingPeriod(models.Model):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        CLOSED = "closed", "Closed"

    name = models.CharField(max_length=64)
    start_date = models.DateField()
    end_date = models.DateField()
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.OPEN,
    )
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="closed_accounting_periods",
    )
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("start_date", "end_date"),
                name="unique_accounting_period_dates",
            ),
            models.CheckConstraint(
                condition=Q(end_date__gt=F("start_date")),
                name="accounting_period_valid_dates",
            ),
        ]
        ordering = ["-start_date"]


class CashFinanceAccount(models.Model):
    class AccountKind(models.TextChoices):
        CASH = "cash", "Cash"
        BANK = "bank", "Bank"
        MOBILE_MONEY = "mobile_money", "Mobile money"
        OTHER = "other", "Other"

    name = models.CharField(max_length=120)
    account_number = models.CharField(max_length=80, blank=True)
    kind = models.CharField(
        max_length=16,
        choices=AccountKind.choices,
        default=AccountKind.CASH,
    )
    finance_account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        related_name="cash_finance_accounts",
    )
    opening_balance_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
    )
    opening_balance_date = models.DateField(default=timezone.localdate)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("name",),
                name="unique_cash_finance_account_name",
            )
        ]
        ordering = ["kind", "name"]

    def balance_ugx(self):
        result = self.transactions.aggregate(
            total=Sum("net_ugx")
        )["total"] or Decimal("0")
        return (self.opening_balance_ugx + result).quantize(Decimal("0.01"))


class CashFinanceTransaction(models.Model):
    class TransactionType(models.TextChoices):
        RECEIPT = "receipt", "Receipt"
        PAYMENT = "payment", "Payment"
        DEPOSIT = "deposit", "Deposit"
        WITHDRAWAL = "withdrawal", "Withdrawal"
        TRANSFER_IN = "transfer_in", "Transfer in"
        TRANSFER_OUT = "transfer_out", "Transfer out"
        BANK_CHARGE = "bank_charge", "Bank charge"
        ADJUSTMENT = "adjustment", "Adjustment"

    account = models.ForeignKey(
        CashFinanceAccount,
        on_delete=models.PROTECT,
        related_name="transactions",
    )
    transaction_type = models.CharField(
        max_length=16,
        choices=TransactionType.choices,
    )
    reference = models.CharField(max_length=32, unique=True, editable=False)
    idempotency_key = models.CharField(
        max_length=64,
        unique=True,
        blank=True,
    )
    transaction_date = models.DateField(default=timezone.localdate)
    description = models.CharField(max_length=240)
    amount_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    net_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
    )
    department = models.ForeignKey(
        FinanceDepartment,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cash_transactions",
    )
    category = models.ForeignKey(
        FinanceExpenseCategory,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cash_transactions",
    )
    related_party = models.CharField(max_length=160, blank=True)
    attachment_url = models.URLField(max_length=1000, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_finance_cash_transactions",
    )
    journal_entry = models.OneToOneField(
        "JournalEntry",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cash_transaction",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-transaction_date", "-id"]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference("FTR")
        super().save(*args, **kwargs)


class ManualFinanceTransaction(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        POSTED = "posted", "Posted"
        VOID = "void", "Voided"

    reference = models.CharField(max_length=32, unique=True, editable=False)
    idempotency_key = models.CharField(max_length=64, unique=True)
    transaction_date = models.DateField(default=timezone.localdate)
    description = models.CharField(max_length=240)
    category = models.CharField(max_length=64)
    amount_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    payment_method = models.CharField(max_length=32, default="cash")
    cash_account = models.ForeignKey(
        CashFinanceAccount,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="manual_transactions",
    )
    department = models.ForeignKey(
        FinanceDepartment,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="manual_transactions",
    )
    debit_account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        related_name="manual_debit_transactions",
    )
    credit_account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        related_name="manual_credit_transactions",
    )
    related_party = models.CharField(max_length=160, blank=True)
    attachment_url = models.URLField(max_length=1000, blank=True)
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_manual_finance_transactions",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_manual_finance_transactions",
    )
    journal_entry = models.OneToOneField(
        "JournalEntry",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="manual_transaction",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    posted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-transaction_date", "-id"]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference("FTM")
        super().save(*args, **kwargs)


class StaffExpenseRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending approval"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    reference = models.CharField(max_length=32, unique=True, editable=False)
    category = models.ForeignKey(
        FinanceExpenseCategory,
        on_delete=models.PROTECT,
        related_name="staff_expense_requests",
    )
    expense_date = models.DateField(default=timezone.localdate)
    description = models.CharField(max_length=240)
    amount_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    receipt_url = models.URLField(max_length=1000, blank=True)
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.PENDING,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="staff_expense_requests",
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reviewed_staff_expense_requests",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_notes = models.TextField(blank=True)
    finance_transaction = models.OneToOneField(
        ManualFinanceTransaction,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="staff_expense_request",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference("EXP")
        super().save(*args, **kwargs)


class FixedBusinessAsset(models.Model):
    class DepreciationMethod(models.TextChoices):
        STRAIGHT_LINE = "straight_line", "Straight line"
        NONE = "none", "No depreciation"

    name = models.CharField(max_length=160)
    asset_number = models.CharField(max_length=64, unique=True)
    department = models.ForeignKey(
        FinanceDepartment,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="fixed_assets",
    )
    location = models.CharField(max_length=160, blank=True)
    purchase_date = models.DateField()
    purchase_cost_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(0)],
    )
    acquisition_cost_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    useful_life_months = models.PositiveIntegerField(default=60)
    salvage_value_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    depreciation_method = models.CharField(
        max_length=16,
        choices=DepreciationMethod.choices,
        default=DepreciationMethod.STRAIGHT_LINE,
    )
    asset_account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        related_name="fixed_assets",
    )
    accumulated_depreciation_account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        related_name="accumulated_depreciation_assets",
    )
    depreciation_expense_account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        related_name="depreciation_expense_assets",
    )
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_fixed_assets",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def acquisition_value_ugx(self):
        return self.purchase_cost_ugx + self.acquisition_cost_ugx

    def accumulated_depreciation_ugx(self, as_of=None):
        rows = self.depreciation_records.all()
        if as_of:
            rows = rows.filter(depreciation_date__lte=as_of)
        total = rows.aggregate(total=Sum("amount_ugx"))["total"] or Decimal("0")
        return Decimal(total).quantize(Decimal("0.01"))

    def book_value_ugx(self, as_of=None):
        return (
            self.acquisition_value_ugx
            - self.accumulated_depreciation_ugx(as_of)
        ).quantize(Decimal("0.01"))


class FixedAssetDepreciation(models.Model):
    asset = models.ForeignKey(
        FixedBusinessAsset,
        on_delete=models.PROTECT,
        related_name="depreciation_records",
    )
    depreciation_date = models.DateField()
    amount_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    journal_entry = models.OneToOneField(
        "JournalEntry",
        on_delete=models.PROTECT,
        related_name="asset_depreciation",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="asset_depreciation_records",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("asset", "depreciation_date"),
                name="unique_asset_monthly_depreciation",
            )
        ]
        ordering = ["-depreciation_date", "-id"]


class BusinessLiability(models.Model):
    class LiabilityKind(models.TextChoices):
        BANK_LOAN = "bank_loan", "Bank loan"
        OWNER_LOAN = "owner_loan", "Owner loan"
        SUPPLIER_DEBT = "supplier_debt", "Supplier debt"
        SALARY_PAYABLE = "salary_payable", "Salary payable"
        TAX_PAYABLE = "tax_payable", "Tax payable"
        OTHER = "other", "Other liability"

    reference = models.CharField(max_length=32, unique=True, editable=False)
    kind = models.CharField(max_length=16, choices=LiabilityKind.choices)
    name = models.CharField(max_length=160)
    lender_or_payee = models.CharField(max_length=160, blank=True)
    principal_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
    )
    interest_rate_percent = models.DecimalField(
        max_digits=7,
        decimal_places=4,
        default=0,
    )
    liability_account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        related_name="business_liabilities",
    )
    opening_date = models.DateField(default=timezone.localdate)
    due_date = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_business_liabilities",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-opening_date", "name"]

    def outstanding_ugx(self):
        paid = (
            self.payments.aggregate(total=Sum("amount_ugx"))["total"]
            or Decimal("0")
        )
        return (self.principal_ugx - paid).quantize(Decimal("0.01"))

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference("LBL")
        super().save(*args, **kwargs)


class LiabilityPayment(models.Model):
    liability = models.ForeignKey(
        BusinessLiability,
        on_delete=models.PROTECT,
        related_name="payments",
    )
    payment_date = models.DateField(default=timezone.localdate)
    amount_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    principal_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
    )
    interest_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
    )
    cash_account = models.ForeignKey(
        CashFinanceAccount,
        on_delete=models.PROTECT,
        related_name="liability_payments",
    )
    journal_entry = models.OneToOneField(
        "JournalEntry",
        on_delete=models.PROTECT,
        related_name="liability_payment",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="liability_payments",
    )
    created_at = models.DateTimeField(auto_now_add=True)


class FinanceEmployee(models.Model):
    class EmploymentType(models.TextChoices):
        PERMANENT = "permanent", "Permanent"
        CONTRACT = "contract", "Contract"
        CASUAL = "casual", "Casual"
        SEASONAL = "seasonal", "Seasonal"
        INTERN = "intern", "Intern"

    class PayBasis(models.TextChoices):
        MONTHLY = "monthly", "Monthly"
        DAILY = "daily", "Daily"

    class PaymentMethod(models.TextChoices):
        BANK = "bank", "Bank"
        MOBILE_MONEY = "mobile_money", "Mobile money"
        CASH = "cash", "Cash"

    name = models.CharField(max_length=160)
    first_name = models.CharField(max_length=80, blank=True)
    middle_name = models.CharField(max_length=80, blank=True)
    last_name = models.CharField(max_length=80, blank=True)
    employee_number = models.CharField(max_length=32, unique=True)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="finance_employee",
    )
    date_of_birth = models.DateField(null=True, blank=True)
    gender = models.CharField(max_length=32, blank=True)
    nationality = models.CharField(max_length=80, blank=True)
    national_id = models.CharField(max_length=80, blank=True)
    phone = models.CharField(max_length=40, blank=True)
    email = models.EmailField(blank=True)
    profile_photo_url = models.URLField(max_length=1000, blank=True)
    address = models.TextField(blank=True)
    emergency_contact_name = models.CharField(max_length=160, blank=True)
    emergency_contact_relationship = models.CharField(max_length=80, blank=True)
    emergency_contact_phone = models.CharField(max_length=40, blank=True)
    department = models.ForeignKey(
        FinanceDepartment,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="employees",
    )
    position = models.ForeignKey(
        FinanceJobPosition,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="employees",
    )
    employment_type = models.CharField(
        max_length=16,
        choices=EmploymentType.choices,
        default=EmploymentType.PERMANENT,
    )
    reporting_manager = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="direct_reports",
    )
    date_hired = models.DateField(null=True, blank=True)
    contract_start_date = models.DateField(null=True, blank=True)
    contract_end_date = models.DateField(null=True, blank=True)
    probation_months = models.PositiveSmallIntegerField(null=True, blank=True)
    work_location = models.CharField(max_length=160, blank=True)
    employee_category = models.CharField(max_length=80, blank=True)
    basic_salary_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    pay_basis = models.CharField(
        max_length=12,
        choices=PayBasis.choices,
        default=PayBasis.MONTHLY,
    )
    daily_rate_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    scheduled_weekdays = models.JSONField(default=list, blank=True)
    payment_method = models.CharField(
        max_length=16,
        choices=PaymentMethod.choices,
        blank=True,
    )
    bank_name = models.CharField(max_length=120, blank=True)
    bank_account_name = models.CharField(max_length=160, blank=True)
    bank_account_number = models.CharField(max_length=80, blank=True)
    mobile_money_provider = models.CharField(max_length=80, blank=True)
    mobile_money_number = models.CharField(max_length=40, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]


class StaffManagementAuditLog(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="staff_management_audit_logs",
    )
    action = models.CharField(max_length=32)
    object_type = models.CharField(max_length=32)
    object_id = models.CharField(max_length=64)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class StaffEmployeeAssignmentHistory(models.Model):
    employee = models.ForeignKey(
        FinanceEmployee,
        on_delete=models.PROTECT,
        related_name="assignment_history",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="staff_assignment_changes",
    )
    previous_department = models.ForeignKey(
        FinanceDepartment,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="previous_employee_assignments",
    )
    new_department = models.ForeignKey(
        FinanceDepartment,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="new_employee_assignments",
    )
    previous_position = models.ForeignKey(
        FinanceJobPosition,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="previous_employee_assignments",
    )
    new_position = models.ForeignKey(
        FinanceJobPosition,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="new_employee_assignments",
    )
    previous_department_name = models.CharField(max_length=120, blank=True)
    new_department_name = models.CharField(max_length=120, blank=True)
    previous_position_name = models.CharField(max_length=120, blank=True)
    new_position_name = models.CharField(max_length=120, blank=True)
    reason = models.CharField(max_length=255, blank=True)
    changed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-changed_at", "-id"]
        indexes = [
            models.Index(
                fields=["employee", "-changed_at"],
                name="purchasing__employe_85bd09_idx",
            ),
        ]


class PayrollPeriod(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        APPROVED = "approved", "Approved"
        PAID = "paid", "Paid"
        CANCELLED = "cancelled", "Cancelled"

    name = models.CharField(max_length=64)
    start_date = models.DateField()
    end_date = models.DateField()
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_payroll_periods",
    )
    journal_entry = models.OneToOneField(
        "JournalEntry",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="payroll_period",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_payroll_periods",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("start_date", "end_date"),
                name="unique_payroll_period_dates",
            )
        ]
        ordering = ["-start_date"]


class PayrollLine(models.Model):
    payroll = models.ForeignKey(
        PayrollPeriod,
        on_delete=models.CASCADE,
        related_name="lines",
    )
    employee = models.ForeignKey(
        FinanceEmployee,
        on_delete=models.PROTECT,
        related_name="payroll_lines",
    )
    basic_salary_ugx = models.DecimalField(max_digits=14, decimal_places=2)
    allowances_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    overtime_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    deductions_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    advance_repayment_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    paye_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    nssf_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    net_salary_ugx = models.DecimalField(max_digits=14, decimal_places=2)
    calculation_snapshot = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("payroll", "employee"),
                name="unique_employee_payroll_period",
            )
        ]


class StaffTask(models.Model):
    class Status(models.TextChoices):
        ASSIGNED = "assigned", "Assigned"
        SUBMITTED = "submitted", "Submitted for review"
        REJECTED = "rejected", "Needs more work"
        CONFIRMED = "confirmed", "Confirmed"

    title = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    employee = models.ForeignKey(
        FinanceEmployee,
        on_delete=models.PROTECT,
        related_name="staff_tasks",
    )
    due_date = models.DateField()
    allotted_hours = models.DecimalField(
        max_digits=7,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    visible_to_employees = models.BooleanField(default=True)
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.ASSIGNED,
    )
    completion_comment = models.TextField(blank=True)
    review_comment = models.TextField(blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_staff_tasks",
    )
    payroll_review_required_at = models.DateTimeField(null=True, blank=True)
    deduction_approved_at = models.DateTimeField(null=True, blank=True)
    deduction_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_staff_task_deductions",
    )
    payroll_line = models.ForeignKey(
        PayrollLine,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="staff_task_deductions",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_staff_tasks",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["due_date", "-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["employee", "status", "due_date"],
                name="purchasing_task_employee_idx",
            ),
            models.Index(
                fields=["status", "due_date"],
                name="purchasing_task_status_due_idx",
            ),
        ]


class PayrollAttendance(models.Model):
    class Status(models.TextChoices):
        PRESENT = "present", "Present"
        ABSENT = "absent", "Absent"
        LATE = "late", "Late"
        HALF_DAY = "half_day", "Half day"
        ON_LEAVE = "on_leave", "On leave"

    employee = models.ForeignKey(
        FinanceEmployee,
        on_delete=models.PROTECT,
        related_name="payroll_attendance",
    )
    work_date = models.DateField()
    status = models.CharField(max_length=8, choices=Status.choices)
    worked_hours = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    check_in_time = models.TimeField(null=True, blank=True)
    check_out_time = models.TimeField(null=True, blank=True)
    note = models.CharField(max_length=240, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_payroll_attendance",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="updated_payroll_attendance",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["work_date", "employee__name"]
        constraints = [
            models.UniqueConstraint(
                fields=("employee", "work_date"),
                name="unique_employee_attendance_date",
            )
        ]


class PayrollAttendanceAudit(models.Model):
    attendance = models.ForeignKey(
        PayrollAttendance,
        on_delete=models.PROTECT,
        related_name="audit_entries",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="payroll_attendance_audit_entries",
    )
    previous_values = models.JSONField(null=True, blank=True)
    new_values = models.JSONField()
    reason = models.CharField(max_length=240, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class EmployeeSelfServiceRequest(models.Model):
    class RequestType(models.TextChoices):
        SALARY_PAYMENT = "salary_payment", "Salary payment"
        SALARY_ADVANCE = "salary_advance", "Salary advance"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        UNDER_REVIEW = "under_review", "Under Review"
        APPROVED = "approved", "Approved"
        PARTIALLY_APPROVED = "partially_approved", "Partially Approved"
        REJECTED = "rejected", "Rejected"
        PAID = "paid", "Paid"
        CANCELLED = "cancelled", "Cancelled"

    reference = models.CharField(max_length=32, unique=True, editable=False)
    employee = models.ForeignKey(
        FinanceEmployee,
        on_delete=models.PROTECT,
        related_name="self_service_requests",
    )
    request_type = models.CharField(max_length=20, choices=RequestType.choices)
    payroll = models.ForeignKey(
        PayrollPeriod,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="employee_payment_requests",
    )
    amount_requested_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    reason = models.CharField(max_length=120)
    message = models.TextField(blank=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )
    amount_approved_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    management_comments = models.TextField(blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_employee_self_service_requests",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    repayment_per_period_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    repayment_start_period = models.DateField(null=True, blank=True)
    advance_account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="employee_advance_requests",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=("employee", "payroll"),
                condition=Q(
                    request_type="salary_payment",
                    status__in=("pending", "under_review", "approved", "partially_approved"),
                ),
                name="uniq_active_employee_salary_request",
            ),
            models.CheckConstraint(
                condition=Q(amount_approved_ugx__gte=0),
                name="employee_request_approved_nonnegative",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference("ESS")
        super().save(*args, **kwargs)


class EmployeeSelfServiceRequestHistory(models.Model):
    request = models.ForeignKey(
        EmployeeSelfServiceRequest,
        on_delete=models.PROTECT,
        related_name="history",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="employee_self_service_request_history",
    )
    action = models.CharField(max_length=32)
    previous_status = models.CharField(max_length=20, blank=True)
    new_status = models.CharField(max_length=20, blank=True)
    amount_ugx = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    comments = models.TextField(blank=True)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]


class EmployeeRequestDisbursement(models.Model):
    request = models.ForeignKey(
        EmployeeSelfServiceRequest,
        on_delete=models.PROTECT,
        related_name="disbursements",
    )
    amount_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    payment_date = models.DateField(default=timezone.localdate)
    cash_account = models.ForeignKey(
        CashFinanceAccount,
        on_delete=models.PROTECT,
        related_name="employee_request_disbursements",
    )
    cash_transaction = models.OneToOneField(
        CashFinanceTransaction,
        on_delete=models.PROTECT,
        related_name="employee_request_disbursement",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="employee_request_disbursements",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["payment_date", "pk"]


class EmployeeAdvanceRepayment(models.Model):
    request = models.ForeignKey(
        EmployeeSelfServiceRequest,
        on_delete=models.PROTECT,
        related_name="repayments",
    )
    payroll_line = models.ForeignKey(
        PayrollLine,
        on_delete=models.PROTECT,
        related_name="advance_repayments",
    )
    amount_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("request", "payroll_line"),
                name="uniq_advance_repayment_payroll",
            )
        ]
        ordering = ["created_at", "pk"]


class LivestockFinanceAsset(models.Model):
    animal_or_group_name = models.CharField(max_length=160)
    tag_number = models.CharField(max_length=64, unique=True)
    animal_type = models.CharField(max_length=80)
    breed = models.CharField(max_length=80, blank=True)
    purchase_date = models.DateField()
    purchase_price_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    acquisition_cost_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
    )
    carrying_value_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
    )
    asset_account = models.ForeignKey(
        FinanceAccount,
        on_delete=models.PROTECT,
        related_name="livestock_assets",
    )
    status = models.CharField(
        max_length=16,
        choices=[
            ("active", "Active"),
            ("sold", "Sold"),
            ("lost", "Lost or deceased"),
        ],
        default="active",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="livestock_finance_records",
    )
    created_at = models.DateTimeField(auto_now_add=True)


class FarmProductionRecord(models.Model):
    production_date = models.DateField(default=timezone.localdate)
    product_name = models.CharField(max_length=160)
    quantity = models.DecimalField(
        max_digits=18,
        decimal_places=3,
        validators=[MinValueValidator(Decimal("0.001"))],
    )
    unit = models.CharField(max_length=32)
    livestock_asset = models.ForeignKey(
        LivestockFinanceAsset,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="production_records",
    )
    inventory_item = models.ForeignKey(
        PurchasingItem,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="farm_production_records",
    )
    production_cost_ugx = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
    )
    notes = models.TextField(blank=True)
    movement = models.OneToOneField(
        InventoryStockMovement,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="farm_production",
    )
    journal_entry = models.OneToOneField(
        "JournalEntry",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="farm_production",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="farm_production_records",
    )
    created_at = models.DateTimeField(auto_now_add=True)


class ExternalOrderIngredient(models.Model):
    order = models.ForeignKey(
        "core.Order",
        on_delete=models.PROTECT,
        related_name="external_ingredients",
    )
    order_item = models.ForeignKey(
        "core.OrderItem",
        on_delete=models.PROTECT,
        related_name="external_ingredients",
    )
    item = models.ForeignKey(
        PurchasingItem,
        on_delete=models.PROTECT,
        related_name="external_order_requirements",
    )
    location = models.ForeignKey(
        InventoryLocation,
        on_delete=models.PROTECT,
        related_name="external_order_requirements",
    )
    required_quantity = models.DecimalField(max_digits=18, decimal_places=3)
    reserved_quantity = models.DecimalField(
        max_digits=18, decimal_places=3, default=0
    )
    consumed_quantity = models.DecimalField(
        max_digits=18, decimal_places=3, default=0
    )
    unit_cost_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total_cost_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    recipe_snapshot = models.JSONField(default=dict)
    movement = models.OneToOneField(
        InventoryStockMovement,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="external_order_ingredient",
    )

    class Meta:
        ordering = ["item__name", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=("order_item", "item"),
                name="unique_external_order_item_ingredient",
            ),
            models.CheckConstraint(
                condition=Q(required_quantity__gt=0),
                name="external_order_ingredient_required_positive",
            ),
        ]


class ExternalOrderDelivery(models.Model):
    class Status(models.TextChoices):
        DISPATCHED = "dispatched", "Dispatched"
        DELIVERED = "delivered", "Delivered"

    reference = models.CharField(max_length=32, unique=True, editable=False)
    order = models.ForeignKey(
        "core.Order",
        on_delete=models.PROTECT,
        related_name="external_deliveries",
    )
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.DISPATCHED
    )
    delivery_date = models.DateField(default=timezone.localdate)
    delivery_person = models.CharField(max_length=120)
    received_by = models.CharField(max_length=120, blank=True)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="external_order_deliveries",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-delivery_date", "-id"]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference("DLV")
        super().save(*args, **kwargs)


class ExternalOrderDeliveryLine(models.Model):
    delivery = models.ForeignKey(
        ExternalOrderDelivery,
        on_delete=models.PROTECT,
        related_name="items",
    )
    order_item = models.ForeignKey(
        "core.OrderItem",
        on_delete=models.PROTECT,
        related_name="external_delivery_lines",
    )
    quantity = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(999)]
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("delivery", "order_item"),
                name="unique_external_delivery_order_item",
            ),
            models.CheckConstraint(
                condition=Q(quantity__gt=0),
                name="external_delivery_quantity_positive",
            ),
        ]


class ExternalOrderActivity(models.Model):
    order = models.ForeignKey(
        "core.Order",
        on_delete=models.PROTECT,
        related_name="external_activity",
    )
    action = models.CharField(max_length=48)
    details = models.JSONField(default=dict)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="external_order_activity",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]


class StockMovement(models.Model):
    class MovementType(models.TextChoices):
        RECEIPT = "receipt", "Goods received"
        RETURN = "return", "Purchase return"

    item = models.ForeignKey(
        PurchasingItem, on_delete=models.PROTECT, related_name="stock_movements"
    )
    movement_type = models.CharField(max_length=12, choices=MovementType.choices)
    quantity = models.DecimalField(max_digits=14, decimal_places=3)
    unit_cost_ugx = models.DecimalField(max_digits=14, decimal_places=2)
    receipt_line = models.OneToOneField(
        GoodsReceiptLine,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="stock_movement",
    )
    return_line = models.OneToOneField(
        PurchaseReturnLine,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="stock_movement",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity__gt=0),
                name="stock_movement_positive_quantity",
            )
        ]


class JournalEntry(models.Model):
    class SourceType(models.TextChoices):
        GOODS_RECEIPT = "goods_receipt", "Goods receipt"
        SUPPLIER_INVOICE = "supplier_invoice", "Supplier invoice"
        SUPPLIER_PAYMENT = "supplier_payment", "Supplier payment"
        PAYMENT_REVERSAL = "payment_reversal", "Payment reversal"
        PURCHASE_RETURN = "purchase_return", "Purchase return"
        INVENTORY_MOVEMENT = "inventory_movement", "Inventory movement"
        MANUAL_TRANSACTION = "manual_transaction", "Manual transaction"
        CASH_TRANSACTION = "cash_transaction", "Cash transaction"
        FIXED_ASSET_PURCHASE = "fixed_asset_purchase", "Fixed asset purchase"
        FIXED_ASSET_DEPRECIATION = "fixed_asset_depreciation", "Fixed asset depreciation"
        LIABILITY_PAYMENT = "liability_payment", "Liability payment"
        PAYROLL = "payroll", "Payroll"
        LIVESTOCK_PURCHASE = "livestock_purchase", "Livestock purchase"
        FARM_PRODUCTION = "farm_production", "Farm production"
        FARM_SALE = "farm_sale", "Farm sale"
        FARM_SALE_PAYMENT = "farm_sale_payment", "Farm sale payment"

    reference = models.CharField(max_length=32, unique=True, editable=False)
    source_type = models.CharField(max_length=24, choices=SourceType.choices)
    source_id = models.PositiveBigIntegerField()
    entry_date = models.DateField(default=timezone.localdate)
    memo = models.CharField(max_length=240)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    reversal_of = models.OneToOneField(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="reversal"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("source_type", "source_id"),
                name="unique_journal_source",
            )
        ]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference("JE")
        super().save(*args, **kwargs)


class JournalLine(models.Model):
    entry = models.ForeignKey(
        JournalEntry, on_delete=models.PROTECT, related_name="lines"
    )
    account = models.ForeignKey(
        FinanceAccount, on_delete=models.PROTECT, related_name="journal_lines"
    )
    description = models.CharField(max_length=200, blank=True)
    debit_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    credit_ugx = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(debit_ugx__gt=0, credit_ugx=0)
                    | Q(credit_ugx__gt=0, debit_ugx=0)
                ),
                name="journal_line_exactly_one_side",
            )
        ]


class PurchaseAuditLog(models.Model):
    object_type = models.CharField(max_length=32)
    object_id = models.PositiveBigIntegerField()
    action = models.CharField(max_length=40)
    details = models.JSONField(default=dict, blank=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]


class StaffLeaveRequest(models.Model):
    class LeaveType(models.TextChoices):
        ANNUAL = "annual", "Annual leave"
        SICK = "sick", "Sick leave"
        UNPAID = "unpaid", "Unpaid leave"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        MORE_INFO = "more_info", "More information requested"

    employee = models.ForeignKey(
        FinanceEmployee,
        on_delete=models.PROTECT,
        related_name="leave_requests",
    )
    leave_type = models.CharField(max_length=12, choices=LeaveType.choices)
    start_date = models.DateField()
    end_date = models.DateField()
    reason = models.TextField(max_length=4000)
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.PENDING,
    )
    manager_comments = models.TextField(blank=True, max_length=4000)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="decided_leave_requests",
    )
    submitted_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-submitted_at", "-id"]
        indexes = [
            models.Index(fields=["status", "-submitted_at"]),
            models.Index(fields=["employee", "-submitted_at"]),
        ]


class SystemAnnouncement(models.Model):
    class Audience(models.TextChoices):
        ALL = "all", "All employees"
        DEPARTMENTS = "departments", "Selected departments"
        EMPLOYEES = "employees", "Selected employees"

    title = models.CharField(max_length=180)
    message = models.TextField(max_length=4000)
    priority = models.CharField(
        max_length=12,
        choices=[
            ("normal", "Normal"),
            ("important", "Important"),
            ("urgent", "Urgent"),
        ],
        default="normal",
    )
    audience = models.CharField(
        max_length=12,
        choices=Audience.choices,
        default=Audience.ALL,
    )
    departments = models.ManyToManyField(
        FinanceDepartment,
        blank=True,
        related_name="system_announcements",
    )
    employees = models.ManyToManyField(
        FinanceEmployee,
        blank=True,
        related_name="system_announcements",
    )
    publish_at = models.DateTimeField(default=timezone.now)
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="published_system_announcements",
    )
    dispatched_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-publish_at", "-id"]
        indexes = [models.Index(fields=["dispatched_at", "publish_at"])]
