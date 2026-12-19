import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models.functions import Lower
from django.utils.text import slugify
from django.utils import timezone


class Category(models.Model):
    name = models.CharField(max_length=80, unique=True)
    slug = models.SlugField(max_length=90, unique=True, blank=True)
    description = models.CharField(max_length=240, blank=True)
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="children",
    )
    image_url = models.URLField(max_length=1000, blank=True)
    icon = models.CharField(max_length=40, blank=True)
    sort_order = models.PositiveSmallIntegerField(default=0)
    is_visible = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "name"]
        verbose_name_plural = "categories"

    def save(self, *args, **kwargs):
        if self.parent_id:
            parent_id = self.parent_id
            visited = set()
            while parent_id is not None:
                if parent_id == self.pk:
                    raise ValidationError(
                        {"parent": "A category cannot be moved under itself or its descendants."}
                    )
                if parent_id in visited:
                    raise ValidationError({"parent": "The category hierarchy is invalid."})
                visited.add(parent_id)
                parent_id = type(self).objects.filter(
                    pk=parent_id
                ).values_list("parent_id", flat=True).first()
        if not self.slug:
            base_slug = slugify(self.name) or "category"
            candidate = base_slug
            suffix = 2
            existing = type(self).objects.all()
            if self.pk:
                existing = existing.exclude(pk=self.pk)
            while existing.filter(slug=candidate).exists():
                candidate = f"{base_slug}-{suffix}"
                suffix += 1
            self.slug = candidate
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {"slug"}
        super().save(*args, **kwargs)

    @property
    def is_active(self):
        return self.is_visible

    @is_active.setter
    def is_active(self, value):
        self.is_visible = value

    @property
    def path(self):
        parts = [self.slug]
        parent_id = self.parent_id
        visited = {self.pk}
        while parent_id is not None and parent_id not in visited:
            visited.add(parent_id)
            parent = type(self).objects.filter(pk=parent_id).values(
                "slug", "parent_id"
            ).first()
            if parent is None:
                break
            parts.append(parent["slug"])
            parent_id = parent["parent_id"]
        return "/" + "/".join(reversed(parts))

    def __str__(self):
        return self.name


class LabelBatch(models.Model):
    class CodeType(models.TextChoices):
        BARCODE = "barcode", "Barcode"
        PRODUCT_QR = "product_qr", "Product QR"
        INDIVIDUAL_QR = "individual_qr", "Individual item QR"
        BOTH = "both", "Barcode and QR"

    class Status(models.TextChoices):
        GENERATED = "generated", "Generated"
        PRINTED = "printed", "Printed"
        VOIDED = "voided", "Voided"

    reference = models.CharField(max_length=32, unique=True)
    product = models.ForeignKey(
        "Product", on_delete=models.PROTECT, related_name="label_batches"
    )
    code_type = models.CharField(max_length=20, choices=CodeType.choices)
    template = models.CharField(max_length=40, default="standard")
    quantity_generated = models.PositiveIntegerField()
    quantity_printed = models.PositiveIntegerField(default=0)
    quantity_attached = models.PositiveIntegerField(default=0)
    quantity_unused = models.PositiveIntegerField(default=0)
    quantity_damaged = models.PositiveIntegerField(default=0)
    quantity_lost = models.PositiveIntegerField(default=0)
    quantity_returned = models.PositiveIntegerField(default=0)
    quantity_voided = models.PositiveIntegerField(default=0)
    label_width_mm = models.DecimalField(
        max_digits=7, decimal_places=2, default=Decimal("50")
    )
    label_height_mm = models.DecimalField(
        max_digits=7, decimal_places=2, default=Decimal("30")
    )
    displayed_price_ugx = models.PositiveIntegerField(default=0)
    batch_number = models.CharField(max_length=80, blank=True)
    expiry_date = models.DateField(null=True, blank=True)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.GENERATED
    )
    printed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_label_batches",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")


class LabelIdentifier(models.Model):
    class Status(models.TextChoices):
        GENERATED = "generated", "Generated"
        PRINTED = "printed", "Printed"
        ISSUED = "issued", "Issued"
        UNUSED = "unused", "Unused"
        ACTIVATED = "activated", "Activated"
        DAMAGED = "damaged", "Damaged"
        LOST = "lost", "Lost"
        RETURNED = "returned", "Returned"
        SOLD = "sold", "Sold"
        VOIDED = "voided", "Voided"

    batch = models.ForeignKey(
        LabelBatch, on_delete=models.CASCADE, related_name="identifiers"
    )
    product = models.ForeignKey(
        "Product", on_delete=models.PROTECT, related_name="label_identifiers"
    )
    identifier = models.CharField(max_length=96, unique=True)
    qr_payload = models.CharField(max_length=255)
    barcode_payload = models.CharField(max_length=255, blank=True)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.GENERATED
    )
    activated_at = models.DateTimeField(null=True, blank=True)
    activated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="activated_label_identifiers",
    )
    sold_at = models.DateTimeField(null=True, blank=True)
    sold_order = models.ForeignKey(
        "Order",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sold_label_identifiers",
    )
    batch_number = models.CharField(max_length=80, blank=True)
    expiry_date = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ("batch_id", "identifier")


class LabelAuditEvent(models.Model):
    batch = models.ForeignKey(
        LabelBatch, on_delete=models.CASCADE, related_name="audit_events"
    )
    identifier = models.ForeignKey(
        LabelIdentifier,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_events",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="label_audit_events",
    )
    action = models.CharField(max_length=40)
    previous_status = models.CharField(max_length=20, blank=True)
    new_status = models.CharField(max_length=20, blank=True)
    quantity = models.PositiveIntegerField(default=1)
    reason = models.CharField(max_length=240, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")


class Product(models.Model):
    class ProductType(models.TextChoices):
        SELLABLE = "sellable", "Sellable Product"
        INVENTORY = "inventory", "Inventory Item"
        SERVICE = "service", "Service"
        COMPOSITE = "composite", "Composite Product"

    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=130, unique=True, blank=True)
    category = models.ForeignKey(
        Category, on_delete=models.PROTECT, related_name="products"
    )
    categories = models.ManyToManyField(
        Category,
        through="MenuItemCategory",
        related_name="menu_items",
        blank=True,
    )
    description = models.TextField(blank=True)
    price_ugx = models.PositiveIntegerField(validators=[MinValueValidator(0)])
    sku = models.CharField(max_length=48, blank=True)
    barcode = models.CharField(max_length=64, blank=True)
    purchase_cost_ugx = models.DecimalField(
        max_digits=14, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )
    product_type = models.CharField(
        max_length=12,
        choices=ProductType.choices,
        default=ProductType.SELLABLE,
    )
    unit_of_measure = models.CharField(max_length=32, default="piece")
    track_stock = models.BooleanField(default=False)
    allow_sales = models.BooleanField(default=True)
    allow_purchase = models.BooleanField(default=True)
    recipe_enabled = models.BooleanField(default=False)
    batch_tracking = models.BooleanField(default=False)
    expiry_tracking = models.BooleanField(default=False)
    minimum_stock_level = models.DecimalField(
        max_digits=14,
        decimal_places=3,
        default=0,
        validators=[MinValueValidator(0)],
    )
    preferred_supplier = models.ForeignKey(
        "purchasing.Supplier",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="preferred_products",
    )
    default_purchase_unit = models.CharField(max_length=32, blank=True)
    default_consumption_unit = models.CharField(max_length=32, blank=True)
    default_selling_unit = models.CharField(max_length=32, blank=True)
    stock_deduction_stage = models.CharField(
        max_length=12,
        choices=[
            ("confirmed", "When confirmed"),
            ("prepared", "When prepared"),
            ("completed", "When completed"),
        ],
        default="completed",
    )
    image_url = models.URLField(max_length=1000, blank=True)
    image_public_id = models.CharField(max_length=255, blank=True)
    is_available = models.BooleanField(default=True)
    is_menu_visible = models.BooleanField(default=True)
    is_featured = models.BooleanField(default=False)
    sort_order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "name"]

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        previous_category_id = None
        if self.pk:
            previous_category_id = type(self).objects.filter(pk=self.pk).values_list(
                "category_id", flat=True
            ).first()
        super().save(*args, **kwargs)
        if previous_category_id != self.category_id or not self.categories.exists():
            self.categories.set([self.category])

    def __str__(self):
        return self.name


class MenuItemCategory(models.Model):
    menu_item = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="category_assignments",
    )
    category = models.ForeignKey(
        Category,
        on_delete=models.CASCADE,
        related_name="menu_item_assignments",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "menu_item_categories"
        constraints = [
            models.UniqueConstraint(
                fields=("menu_item", "category"),
                name="uniq_menu_item_category",
            )
        ]


class Lodge(models.Model):
    name = models.CharField(max_length=120, unique=True)
    slug = models.SlugField(max_length=130, unique=True, blank=True)
    description = models.TextField(blank=True)
    capacity = models.PositiveSmallIntegerField(
        default=2, validators=[MinValueValidator(1), MaxValueValidator(50)]
    )
    min_nights = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(365)]
    )
    max_nights = models.PositiveSmallIntegerField(
        default=30, validators=[MinValueValidator(1), MaxValueValidator(365)]
    )
    min_advance_days = models.PositiveSmallIntegerField(
        default=0, validators=[MinValueValidator(0), MaxValueValidator(365)]
    )
    max_advance_days = models.PositiveSmallIntegerField(
        default=365, validators=[MinValueValidator(1), MaxValueValidator(365)]
    )
    checkin_weekdays = models.JSONField(default=list, blank=True)
    image_url = models.URLField(max_length=1000, blank=True)
    image_public_id = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    def sync_cover_image(self):
        primary = self.images.order_by("sort_order", "id").first()
        image_url = primary.image_url if primary else ""
        image_public_id = primary.image_public_id if primary else ""
        if self.image_url != image_url or self.image_public_id != image_public_id:
            type(self).objects.filter(pk=self.pk).update(
                image_url=image_url, image_public_id=image_public_id
            )
            self.image_url = image_url
            self.image_public_id = image_public_id

    def __str__(self):
        return self.name


class LodgeImage(models.Model):
    lodge = models.ForeignKey(
        Lodge, on_delete=models.CASCADE, related_name="images"
    )
    image_url = models.URLField(max_length=1000)
    image_public_id = models.CharField(max_length=255, blank=True)
    sort_order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_order", "id"]

    def __str__(self):
        return f"{self.lodge} image"


class LodgeBlockout(models.Model):
    lodge = models.ForeignKey(
        Lodge, on_delete=models.CASCADE, related_name="blockouts"
    )
    start_date = models.DateField()
    end_date = models.DateField()
    reason = models.CharField(max_length=160, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["start_date", "lodge__name"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(end_date__gt=models.F("start_date")),
                name="lodge_blockout_end_after_start",
            )
        ]

    def __str__(self):
        return f"{self.lodge} unavailable {self.start_date}–{self.end_date}"


class GuestCart(models.Model):
    token_digest = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class GuestCartItem(models.Model):
    cart = models.ForeignKey(GuestCart, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    quantity = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(99)]
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1, quantity__lte=99),
                name="guest_cart_quantity_1_to_99",
            ),
            models.UniqueConstraint(
                fields=("cart", "product"), name="unique_guest_cart_product"
            )
        ]


class Order(models.Model):
    class Status(models.TextChoices):
        NEW = "new", "New"
        ACCEPTED = "accepted", "Confirmed"
        PREPARING = "preparing", "Preparing"
        READY = "ready", "Ready"
        PARTIALLY_DELIVERED = "partially_delivered", "Partially delivered"
        COMPLETED = "completed", "Delivered"
        CANCELLED = "cancelled", "Cancelled"

    class OrderType(models.TextChoices):
        DINE_IN = "dine_in", "Dine-in"
        LODGE = "lodge", "Lodge / cottage"
        FARM_SALE = "farm_sale", "Farm Sale"
        EXTERNAL_BUSINESS = "external_business", "External business"

    class PaymentMethod(models.TextChoices):
        CASH = "cash", "Cash at resort"
        CARD_AT_COUNTER = "card_at_counter", "Card at counter"
        MOBILE_MONEY = "mobile_money", "Mobile money"

    class PaymentStatus(models.TextChoices):
        UNPAID = "unpaid", "Unpaid"
        PARTIAL = "partial", "Partially paid"
        PAID = "paid", "Paid in full"

    number = models.CharField(max_length=20, unique=True, editable=False)
    public_request_id = models.UUIDField(null=True, blank=True, unique=True)
    status = models.CharField(
        max_length=24, choices=Status.choices, default=Status.NEW, db_index=True
    )
    order_type = models.CharField(max_length=20, choices=OrderType.choices)
    location = models.CharField(max_length=80)
    guest_name = models.CharField(max_length=120)
    phone = models.CharField(max_length=40)
    email = models.EmailField(blank=True)
    business_name = models.CharField(max_length=160, blank=True)
    contact_person = models.CharField(max_length=120, blank=True)
    delivery_address = models.TextField(blank=True)
    delivery_notes = models.TextField(blank=True)
    order_date = models.DateField(default=timezone.localdate)
    required_delivery_date = models.DateField(null=True, blank=True)
    payment_due_date = models.DateField(null=True, blank=True)
    inventory_location = models.ForeignKey(
        "purchasing.InventoryLocation",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="external_orders",
    )
    discount_ugx = models.PositiveIntegerField(default=0)
    tax_rate_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    tax_ugx = models.PositiveIntegerField(default=0)
    delivery_charge_ugx = models.PositiveIntegerField(default=0)
    payment_method = models.CharField(
        max_length=24, choices=PaymentMethod.choices, default=PaymentMethod.CASH
    )
    payment_status = models.CharField(
        max_length=12, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID
    )
    note = models.TextField(blank=True)
    cancellation_reason = models.TextField(blank=True)
    total_ugx = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    archived_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if not self.number:
            self.number = "KR-" + uuid.uuid4().hex[:8].upper()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.number


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(
        Product, on_delete=models.SET_NULL, null=True, blank=True
    )
    product_name = models.CharField(max_length=120)
    unit_price_ugx = models.PositiveIntegerField()
    quantity = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(99)]
    )
    line_total_ugx = models.PositiveIntegerField()
    preparation_instructions = models.TextField(blank=True)
    ingredient_cost_ugx = models.PositiveIntegerField(default=0)
    preparation_cost_ugx = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.quantity} × {self.product_name}"


class OrderEmailVerification(models.Model):
    email = models.EmailField(db_index=True)
    code_hash = models.CharField(max_length=128)
    expires_at = models.DateTimeField(db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    consumed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]


class ChatConversation(models.Model):
    email = models.EmailField(unique=True)
    guest_name = models.CharField(max_length=120)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ["-updated_at"]
        verbose_name = "chat conversation"
        verbose_name_plural = "chat conversations"

    def __str__(self):
        return f"{self.guest_name} ({self.email})"


class ChatEmailVerification(models.Model):
    name = models.CharField(max_length=120)
    email = models.EmailField(db_index=True)
    code_hash = models.CharField(max_length=128)
    expires_at = models.DateTimeField(db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    consumed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]


class ChatMessage(models.Model):
    class Sender(models.TextChoices):
        CUSTOMER = "customer", "Customer"
        STAFF = "staff", "Resort team"

    conversation = models.ForeignKey(
        ChatConversation,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    sender = models.CharField(max_length=10, choices=Sender.choices)
    staff_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="chat_messages",
        null=True,
        blank=True,
    )
    body = models.TextField(max_length=2000)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    staff_read_at = models.DateTimeField(null=True, blank=True)
    customer_read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.sender}: {self.body[:60]}"


class SupportTicket(models.Model):
    name = models.CharField(max_length=120)
    email = models.EmailField()
    phone = models.CharField(max_length=40, blank=True)
    subject = models.CharField(max_length=200)
    message = models.TextField(max_length=5000)
    email_sent = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return f"Ticket #{self.pk}: {self.subject}"


class ServiceInquiry(models.Model):
    class ServiceType(models.TextChoices):
        ART_CRAFTS = "art-crafts", "Art & Crafts"
        NIGHT_CAMPING = "night-camping", "Night Camping"
        OUTSIDE_CATERING = "outside-catering", "Outside Catering"
        FORT_PORTAL_TOURS = "fort-portal-tours", "Fort Portal Tours"

    service_type = models.CharField(
        max_length=32,
        choices=ServiceType.choices,
        db_index=True,
    )
    name = models.CharField(max_length=120)
    email = models.EmailField()
    phone = models.CharField(max_length=40, blank=True)
    message = models.TextField(max_length=5000)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return f"{self.get_service_type_display()} inquiry #{self.pk}"


class LodgeReservation(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending Review"
        CONFIRMED = "confirmed", "Confirmed"
        DECLINED = "declined", "Rejected"
        CANCELLED = "cancelled", "Cancelled"
        CHECKED_IN = "checked_in", "Checked In"
        COMPLETED = "completed", "Checked Out"

    class Source(models.TextChoices):
        WEBSITE = "website", "Website"
        WALK_IN = "walk_in", "Walk-in"
        PHONE = "phone", "Phone call"
        STAFF = "staff", "Admin / staff"

    reference = models.CharField(max_length=20, unique=True, editable=False)
    lodge = models.ForeignKey(
        Lodge, on_delete=models.PROTECT, related_name="reservations"
    )
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    guest_name = models.CharField(max_length=120)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=40)
    check_in = models.DateField()
    check_out = models.DateField()
    adults = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(50)]
    )
    children = models.PositiveSmallIntegerField(
        default=0, validators=[MinValueValidator(0), MaxValueValidator(50)]
    )
    total_due_ugx = models.PositiveIntegerField(default=0)
    nightly_rate_ugx = models.PositiveIntegerField(null=True, blank=True)
    note = models.TextField(blank=True)
    cancellation_reason = models.TextField(blank=True)
    occasion = models.CharField(max_length=100, blank=True)
    source = models.CharField(
        max_length=12, choices=Source.choices, default=Source.WEBSITE, db_index=True
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = "LR-" + uuid.uuid4().hex[:8].upper()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.reference} — {self.guest_name}"


class CustomerReview(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PUBLISHED = "published", "Published"
        HIDDEN = "hidden", "Hidden"

    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="reviews",
        null=True,
        blank=True,
    )
    lodge = models.ForeignKey(
        Lodge,
        on_delete=models.CASCADE,
        related_name="reviews",
        null=True,
        blank=True,
    )
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name="customer_reviews",
        null=True,
        blank=True,
    )
    reservation = models.ForeignKey(
        LodgeReservation,
        on_delete=models.CASCADE,
        related_name="customer_reviews",
        null=True,
        blank=True,
    )
    review_request = models.OneToOneField(
        "ReviewRequest",
        on_delete=models.SET_NULL,
        related_name="review",
        null=True,
        blank=True,
    )
    reviewer_name = models.CharField(max_length=120)
    email = models.EmailField(blank=True)
    reviewer_photo_url = models.URLField(max_length=1000, blank=True)
    reviewer_photo_public_id = models.CharField(max_length=255, blank=True)
    rating = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    comment = models.TextField(max_length=2000)
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    submission_key = models.UUIDField(null=True, blank=True, unique=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        product__isnull=False,
                        lodge__isnull=True,
                        order__isnull=False,
                        reservation__isnull=True,
                    )
                    | models.Q(
                        product__isnull=False,
                        lodge__isnull=True,
                        order__isnull=True,
                        reservation__isnull=True,
                    )
                    | models.Q(
                        product__isnull=True,
                        lodge__isnull=False,
                        order__isnull=True,
                        reservation__isnull=False,
                    )
                    | models.Q(
                        product__isnull=True,
                        lodge__isnull=False,
                        order__isnull=True,
                        reservation__isnull=True,
                        review_request__isnull=False,
                    )
                ),
                name="review_target_matches_source",
            ),
            models.CheckConstraint(
                condition=models.Q(rating__gte=1, rating__lte=5),
                name="review_rating_1_to_5",
            ),
            models.UniqueConstraint(
                fields=("product", "order"),
                name="uniq_product_order_review",
            ),
            models.UniqueConstraint(
                fields=("lodge", "reservation"),
                name="uniq_lodge_reservation_review",
            ),
        ]

    def __str__(self):
        target = self.product or self.lodge
        return f"{self.rating}/5 review for {target}"


class ReviewRequest(models.Model):
    class TargetType(models.TextChoices):
        PRODUCT = "product", "Product or service"
        LODGE = "lodge", "Accommodation"

    customer = models.ForeignKey(
        "CustomerProfile",
        on_delete=models.SET_NULL,
        related_name="review_requests",
        null=True,
        blank=True,
    )
    customer_name = models.CharField(max_length=120)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=40, blank=True)
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        related_name="review_requests",
        null=True,
        blank=True,
    )
    lodge = models.ForeignKey(
        Lodge,
        on_delete=models.PROTECT,
        related_name="review_requests",
        null=True,
        blank=True,
    )
    token_digest = models.CharField(max_length=64, unique=True)
    admin_note = models.TextField(max_length=500, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="created_review_requests",
        null=True,
        blank=True,
    )
    created_by_name = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    opened_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(product__isnull=False, lodge__isnull=True)
                    | models.Q(product__isnull=True, lodge__isnull=False)
                ),
                name="review_request_exactly_one_target",
            )
        ]

    @property
    def target_type(self):
        return self.TargetType.LODGE if self.lodge_id else self.TargetType.PRODUCT

    def __str__(self):
        target = self.lodge if self.lodge_id else self.product
        return f"Review request for {self.customer_name} - {target}"


class Payment(models.Model):
    class Method(models.TextChoices):
        CASH = "cash", "Cash"
        CARD_AT_COUNTER = "card_at_counter", "Card at counter"
        MOBILE_MONEY = "mobile_money", "Mobile money"
        BANK_TRANSFER = "bank_transfer", "Bank transfer"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        VERIFIED = "verified", "Verified"

    order = models.ForeignKey(
        Order,
        on_delete=models.PROTECT,
        related_name="payments",
        null=True,
        blank=True,
    )
    reservation = models.ForeignKey(
        LodgeReservation,
        on_delete=models.PROTECT,
        related_name="payments",
        null=True,
        blank=True,
    )
    amount_ugx = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    method = models.CharField(max_length=24, choices=Method.choices)
    transaction_reference = models.CharField(max_length=120)
    idempotency_key = models.CharField(
        max_length=120, unique=True, null=True, blank=True
    )
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.VERIFIED
    )
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="verified_payments",
        null=True,
        blank=True,
    )
    verified_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-verified_at", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(order__isnull=False, reservation__isnull=True)
                    | models.Q(order__isnull=True, reservation__isnull=False)
                ),
                name="payment_has_exactly_one_target",
            ),
            models.CheckConstraint(
                condition=models.Q(amount_ugx__gt=0),
                name="payment_amount_must_be_positive",
            ),
            models.UniqueConstraint(
                Lower("transaction_reference"),
                name="unique_payment_transaction_reference_ci",
            ),
        ]

    def __str__(self):
        return self.transaction_reference


class PaymentReceipt(models.Model):
    payment = models.OneToOneField(
        Payment, on_delete=models.PROTECT, related_name="receipt"
    )
    number = models.CharField(max_length=32, unique=True)
    verification_token_digest = models.CharField(max_length=64, unique=True)
    total_due_ugx = models.PositiveIntegerField()
    paid_to_date_ugx = models.PositiveIntegerField()
    balance_ugx = models.PositiveIntegerField()
    pdf_data = models.BinaryField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return self.number


class SalesDocument(models.Model):
    class Category(models.TextChoices):
        MENU = "menu", "Menu"
        COTTAGE = "cottage", "Cottage"
        OTHERS = "others", "Others"

    class DocumentType(models.TextChoices):
        INVOICE = "invoice", "Invoice"
        RECEIPT = "receipt", "Receipt"

    class InvoiceEmailStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    number = models.CharField(max_length=32, unique=True, editable=False)
    category = models.CharField(max_length=12, choices=Category.choices, db_index=True)
    document_type = models.CharField(
        max_length=12, choices=DocumentType.choices, default=DocumentType.INVOICE
    )
    customer_name = models.CharField(max_length=120, blank=True)
    company_name = models.CharField(max_length=160, blank=True)
    customer_email = models.EmailField(blank=True)
    customer_phone = models.CharField(max_length=40, blank=True)
    service = models.CharField(max_length=160, blank=True)
    location = models.CharField(max_length=120, blank=True)
    document_date = models.DateField()
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    note = models.CharField(max_length=500, blank=True)
    booking_details = models.JSONField(default=dict, blank=True)
    payment_method = models.CharField(max_length=24, choices=Payment.Method.choices)
    amount_paid_ugx = models.PositiveIntegerField(default=0)
    total_ugx = models.PositiveIntegerField(default=0)
    subtotal_ugx = models.PositiveIntegerField(default=0)
    discount_ugx = models.PositiveIntegerField(default=0)
    tax_ugx = models.PositiveIntegerField(default=0)
    delivery_charge_ugx = models.PositiveIntegerField(default=0)
    due_date = models.DateField(null=True, blank=True)
    invoice_email_status = models.CharField(
        max_length=12, blank=True, choices=InvoiceEmailStatus.choices
    )
    invoice_email_recipient = models.EmailField(blank=True)
    invoice_email_last_attempt_at = models.DateTimeField(null=True, blank=True)
    invoice_email_sent_at = models.DateTimeField(null=True, blank=True)
    invoice_email_error = models.TextField(blank=True)
    external_order = models.OneToOneField(
        Order,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="external_invoice",
    )
    lodge = models.ForeignKey(
        Lodge,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sales_documents",
    )
    reservation = models.ForeignKey(
        LodgeReservation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sales_documents",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sales_documents",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=("category", "-created_at")),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount_paid_ugx__lte=models.F("total_ugx")),
                name="sales_document_paid_not_over_total",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(start_date__isnull=True, end_date__isnull=True)
                    | models.Q(
                        start_date__isnull=False,
                        end_date__gt=models.F("start_date"),
                    )
                ),
                name="sales_document_stay_dates_valid",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.number:
            prefix = (
                "MNU"
                if self.category == self.Category.MENU
                else "OTH"
                if self.category == self.Category.OTHERS
                else "COT"
            )
            self.number = f"{prefix}-{self.document_date:%Y%m%d}-{uuid.uuid4().hex[:8].upper()}"
        super().save(*args, **kwargs)

    def __str__(self):
        return self.number


class SalesDocumentLine(models.Model):
    class ChargeMode(models.TextChoices):
        QUANTITY = "quantity", "Quantity"
        DAYS_NIGHTS = "days_nights", "Days/Nights"
        ONE_TIME = "one_time", "One-time"

    document = models.ForeignKey(
        SalesDocument, on_delete=models.CASCADE, related_name="items"
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sales_document_lines",
    )
    description = models.CharField(max_length=160)
    quantity = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(999)]
    )
    charge_mode = models.CharField(
        max_length=16,
        choices=ChargeMode.choices,
        default=ChargeMode.QUANTITY,
    )
    unit_cost_ugx = models.PositiveIntegerField()
    line_total_ugx = models.PositiveIntegerField()

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1, quantity__lte=999),
                name="sales_document_line_quantity_1_to_999",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    line_total_ugx=models.F("quantity") * models.F("unit_cost_ugx")
                ),
                name="sales_document_line_total_matches_quantity",
            ),
        ]

    def save(self, *args, **kwargs):
        self.line_total_ugx = self.quantity * self.unit_cost_ugx
        super().save(*args, **kwargs)


class OutgoingEmail(models.Model):
    class Status(models.TextChoices):
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="outgoing_emails_created",
    )
    last_attempt_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="outgoing_emails_attempted",
    )
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.SENDING, db_index=True
    )
    to = models.JSONField(default=list)
    cc = models.JSONField(default=list, blank=True)
    bcc = models.JSONField(default=list, blank=True)
    recipient_search = models.TextField(blank=True)
    from_email = models.CharField(
        max_length=150, default="Kalitusi Nature Resort <info@kalitusi.com>"
    )
    subject = models.CharField(max_length=250)
    body_html = models.TextField(blank=True)
    body_text = models.TextField(blank=True)
    idempotency_key = models.CharField(max_length=128)
    payload_hash = models.CharField(max_length=64)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=300, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=("created_by", "idempotency_key"),
                name="unique_outgoing_email_idempotency_per_staff",
            ),
        ]
        indexes = [
            models.Index(fields=("status", "-created_at")),
        ]


class OutgoingEmailDraft(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SENT = "sent", "Sent"

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="outgoing_email_drafts_created",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="outgoing_email_drafts_updated",
    )
    status = models.CharField(
        max_length=8, choices=Status.choices, default=Status.DRAFT, db_index=True
    )
    to = models.JSONField(default=list)
    cc = models.JSONField(default=list, blank=True)
    bcc = models.JSONField(default=list, blank=True)
    subject = models.CharField(max_length=250, blank=True)
    body_html = models.TextField(blank=True)
    body_text = models.TextField(blank=True)
    sent_email = models.ForeignKey(
        OutgoingEmail,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="source_drafts",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-pk"]
        indexes = [
            models.Index(fields=("status", "-updated_at")),
        ]


class OutgoingEmailAttempt(models.Model):
    class Status(models.TextChoices):
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    email = models.ForeignKey(
        OutgoingEmail, on_delete=models.CASCADE, related_name="attempts"
    )
    initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="outgoing_email_attempts",
    )
    status = models.CharField(max_length=12, choices=Status.choices)
    error = models.CharField(max_length=300, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["started_at", "pk"]


class OutgoingEmailAttachment(models.Model):
    email = models.ForeignKey(
        OutgoingEmail,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="attachments",
    )
    draft = models.ForeignKey(
        OutgoingEmailDraft,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="attachments",
    )
    file_name = models.CharField(max_length=120)
    content_type = models.CharField(max_length=64)
    size_bytes = models.PositiveIntegerField()
    content = models.BinaryField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(email__isnull=False, draft__isnull=True)
                    | models.Q(email__isnull=True, draft__isnull=False)
                ),
                name="outgoing_attachment_has_one_owner",
            ),
        ]


class StaffProfile(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="staff_profile",
    )
    must_change_password = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Staff profile for {self.user.get_username()}"


class CustomerProfile(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="customer_profile",
    )
    full_name = models.CharField(max_length=120)
    phone = models.CharField(max_length=40)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.full_name


class WebsiteAnalyticsSession(models.Model):
    class DeviceType(models.TextChoices):
        DESKTOP = "desktop", "Desktop"
        MOBILE = "mobile", "Mobile"
        TABLET = "tablet", "Tablet"
        UNKNOWN = "unknown", "Unknown"

    session_id = models.UUIDField(unique=True)
    visitor_id = models.UUIDField(db_index=True)
    customer = models.ForeignKey(
        CustomerProfile,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="website_analytics_sessions",
    )
    current_path = models.CharField(max_length=255, blank=True)
    referrer_host = models.CharField(max_length=253, blank=True)
    device_type = models.CharField(
        max_length=12,
        choices=DeviceType.choices,
        default=DeviceType.UNKNOWN,
    )
    started_at = models.DateTimeField(auto_now_add=True, db_index=True)
    last_seen_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-last_seen_at"]
        indexes = [
            models.Index(
                fields=("last_seen_at", "device_type"),
                name="web_analytics_active_idx",
            ),
        ]


class WebsiteAnalyticsEvent(models.Model):
    class EventName(models.TextChoices):
        PAGE_VIEW = "page_view", "Page view"
        HEARTBEAT = "heartbeat", "Active heartbeat"
        CLICK = "click", "Click"
        NAVIGATION = "navigation", "Navigation"
        OUTBOUND_CLICK = "outbound_click", "Outbound click"
        FORM_START = "form_start", "Form start"
        FORM_SUBMIT = "form_submit", "Form submit"
        SEARCH = "search", "Search"
        PRODUCT_VIEW = "product_view", "Product page view"
        COTTAGE_VIEW = "cottage_view", "Cottage page view"

    session = models.ForeignKey(
        WebsiteAnalyticsSession,
        on_delete=models.CASCADE,
        related_name="events",
    )
    event_name = models.CharField(max_length=24, choices=EventName.choices)
    page_path = models.CharField(max_length=255)
    target_path = models.CharField(max_length=255, blank=True)
    target_host = models.CharField(max_length=253, blank=True)
    referrer_host = models.CharField(max_length=253, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(
                fields=("event_name", "created_at"),
                name="web_analytics_event_idx",
            ),
            models.Index(
                fields=("page_path", "created_at"),
                name="web_analytics_page_idx",
            ),
        ]


class StaffLoginHandoff(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="staff_login_handoffs",
    )
    code_digest = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField(db_index=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]


class StaffRolePageGrant(models.Model):
    group = models.ForeignKey(
        "auth.Group",
        on_delete=models.CASCADE,
        related_name="page_access_grants",
    )
    page_id = models.CharField(max_length=40)

    class Meta:
        ordering = ["group__name", "page_id"]
        constraints = [
            models.UniqueConstraint(
                fields=("group", "page_id"),
                name="unique_staff_role_page_grant",
            ),
        ]

    def __str__(self):
        return f"{self.group.name}: {self.page_id}"


class StaffCommunicationSettings(models.Model):
    messaging_enabled = models.BooleanField(default=True)
    voice_enabled = models.BooleanField(default=False)
    livekit_tested_at = models.DateTimeField(null=True, blank=True)
    livekit_test_succeeded = models.BooleanField(default=False)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="communication_settings_updates",
    )
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)


class DeveloperSession(models.Model):
    session_reference = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    token_digest = models.CharField(max_length=64, unique=True)
    credential_version = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    last_seen_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    revoked_at = models.DateTimeField(null=True, blank=True, db_index=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=512, blank=True)

    class Meta:
        ordering = ["-created_at"]


class DeveloperSecurityAuditQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("Security audit events are append-only.")

    def delete(self):
        raise ValidationError("Security audit events are append-only.")


class DeveloperSecurityAuditEvent(models.Model):
    class ActorType(models.TextChoices):
        DEVELOPER = "developer", "Developer"
        SECURITY_ADMIN = "security_admin", "Security administrator"
        SYSTEM = "system", "System"

    occurred_at = models.DateTimeField(default=timezone.now, db_index=True)
    actor_type = models.CharField(max_length=24, choices=ActorType.choices)
    actor = models.CharField(max_length=150, blank=True)
    action = models.CharField(max_length=80, db_index=True)
    result = models.CharField(max_length=24, default="success")
    session_reference = models.UUIDField(null=True, blank=True, db_index=True)
    request_id = models.CharField(max_length=64, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=512, blank=True)
    details = models.JSONField(default=dict, blank=True)
    previous_hash = models.CharField(max_length=64, blank=True)
    event_hash = models.CharField(max_length=64, unique=True)

    objects = DeveloperSecurityAuditQuerySet.as_manager()

    class Meta:
        ordering = ["-occurred_at", "-pk"]

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError("Security audit events are append-only.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Security audit events are append-only.")


class DeveloperAuditChainHead(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    last_hash = models.CharField(max_length=64, blank=True)


class DeveloperAccessControl(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    access_disabled = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="developer_access_control_updates",
    )

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)


class DeveloperDiagnosticEvent(models.Model):
    class Source(models.TextChoices):
        API = "api", "API"
        BACKEND = "backend", "Backend"
        FRONTEND = "frontend", "Frontend"
        DATABASE = "database", "Database"

    class Severity(models.TextChoices):
        INFO = "info", "Info"
        WARNING = "warning", "Warning"
        ERROR = "error", "Error"
        CRITICAL = "critical", "Critical"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        RESOLVED = "resolved", "Resolved"

    occurred_at = models.DateTimeField(default=timezone.now, db_index=True)
    source = models.CharField(max_length=16, choices=Source.choices, db_index=True)
    severity = models.CharField(max_length=16, choices=Severity.choices, db_index=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.OPEN,
        db_index=True,
    )
    module = models.CharField(max_length=120, blank=True, db_index=True)
    endpoint = models.CharField(max_length=255, blank=True)
    method = models.CharField(max_length=12, blank=True)
    status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    request_id = models.CharField(max_length=64, blank=True, db_index=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    message = models.CharField(max_length=2000)
    stack_trace = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=512, blank=True)

    class Meta:
        ordering = ["-occurred_at", "-pk"]
        indexes = [
            models.Index(
                fields=("source", "occurred_at"),
                name="dev_diag_source_time_idx",
            ),
            models.Index(
                fields=("severity", "status", "occurred_at"),
                name="dev_diag_filter_time_idx",
            ),
        ]


class StaffCommunicationPreference(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="communication_preferences",
    )
    notify_messages = models.BooleanField(default=True)
    notify_calls = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)


class StaffCommunicationPresence(models.Model):
    class Status(models.TextChoices):
        AVAILABLE = "available", "Available"
        AWAY = "away", "Away"
        BUSY = "busy", "Busy"
        DO_NOT_DISTURB = "do_not_disturb", "Do not disturb"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="communication_presence",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.AVAILABLE,
    )
    last_seen_at = models.DateTimeField(default=timezone.now, db_index=True)


class StaffConversation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    pair_key = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ["-updated_at", "-id"]


class StaffConversationParticipant(models.Model):
    conversation = models.ForeignKey(
        StaffConversation,
        on_delete=models.CASCADE,
        related_name="participants",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="staff_conversation_memberships",
    )
    last_read_at = models.DateTimeField(null=True, blank=True)
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("conversation", "user"),
                name="staff_conversation_unique_participant",
            ),
        ]
        indexes = [models.Index(fields=("user", "conversation"))]


class StaffConversationMessage(models.Model):
    conversation = models.ForeignKey(
        StaffConversation,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="staff_messages_sent",
    )
    content = models.TextField(max_length=4000)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [
            models.Index(fields=("conversation", "created_at")),
        ]


class StaffCommunicationCall(models.Model):
    class Status(models.TextChoices):
        RINGING = "ringing", "Ringing"
        ACCEPTED = "accepted", "Accepted"
        DECLINED = "declined", "Declined"
        MISSED = "missed", "Missed"
        CANCELLED = "cancelled", "Cancelled"
        ENDED = "ended", "Ended"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    caller = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="staff_calls_started",
    )
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="staff_calls_received",
    )
    conversation = models.ForeignKey(
        StaffConversation,
        on_delete=models.PROTECT,
        related_name="calls",
    )
    room_name = models.CharField(max_length=80, unique=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.RINGING,
        db_index=True,
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    end_reason = models.CharField(max_length=32, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=("caller", "status")),
            models.Index(fields=("recipient", "status")),
        ]


class StaffCommunicationCallEvent(models.Model):
    call = models.ForeignKey(
        StaffCommunicationCall,
        on_delete=models.CASCADE,
        related_name="events",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="staff_call_events",
    )
    event = models.CharField(max_length=24)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at", "id"]


class StaffCommunicationSocketTicket(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="communication_socket_tickets",
    )
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class ResortConfiguration(models.Model):
    class DateFormat(models.TextChoices):
        DAY_MONTH_YEAR = "DMY", "DD/MM/YYYY"
        MONTH_DAY_YEAR = "MDY", "MM/DD/YYYY"
        YEAR_MONTH_DAY = "YMD", "YYYY-MM-DD"

    class TimeFormat(models.TextChoices):
        TWELVE_HOUR = "12h", "12-hour"
        TWENTY_FOUR_HOUR = "24h", "24-hour"

    business_name = models.CharField(max_length=160, default="Kalitusi Nature Resort")
    trading_name = models.CharField(max_length=160, blank=True)
    business_logo_url = models.URLField(max_length=1000, blank=True)
    business_logo_public_id = models.CharField(max_length=255, blank=True)
    business_address = models.TextField(blank=True)
    district = models.CharField(max_length=120, blank=True)
    city = models.CharField(max_length=120, blank=True)
    country = models.CharField(max_length=120, default="Uganda")
    business_phone = models.CharField(max_length=40, blank=True)
    business_email = models.EmailField(blank=True)
    website = models.URLField(max_length=255, blank=True)
    registration_number = models.CharField(max_length=120, blank=True)
    tax_identification_number = models.CharField(max_length=80, blank=True)
    business_description = models.TextField(blank=True)
    authorized_representative = models.CharField(max_length=160, blank=True)
    default_currency = models.CharField(max_length=3, default="UGX")
    date_format = models.CharField(
        max_length=3,
        choices=DateFormat.choices,
        default=DateFormat.DAY_MONTH_YEAR,
    )
    time_format = models.CharField(
        max_length=3,
        choices=TimeFormat.choices,
        default=TimeFormat.TWENTY_FOUR_HOUR,
    )
    time_zone = models.CharField(max_length=64, default="Africa/Kampala")
    financial_year_start_month = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(12)],
    )
    number_locale = models.CharField(max_length=16, default="en-UG")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_resort_configurations",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "resort configuration"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def current(cls):
        configuration, _ = cls.objects.get_or_create(pk=1)
        return configuration


class SystemSettingsAuditLog(models.Model):
    category = models.CharField(max_length=32)
    target_type = models.CharField(max_length=32)
    target_id = models.CharField(max_length=64, blank=True)
    changes = models.JSONField(default=dict, blank=True)
    source = models.CharField(max_length=64, default="settings")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="system_settings_audit_logs",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["category", "-created_at"]),
        ]


class StaffNotification(models.Model):
    class Category(models.TextChoices):
        STAFF = "staff", "Staff management"
        INVENTORY = "inventory", "Inventory and stock"
        APPROVALS = "approvals", "Pending approvals"
        PAYMENTS = "payments", "Employee payments"
        RESERVATIONS = "reservations", "Reservations"
        ORDERS = "orders", "Orders"
        SYSTEM = "system", "System announcements"

    class Priority(models.TextChoices):
        NORMAL = "normal", "Normal"
        IMPORTANT = "important", "Important"
        URGENT = "urgent", "Urgent"

    class PushStatus(models.TextChoices):
        NOT_REQUESTED = "not_requested", "Not requested"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="staff_notifications",
    )
    category = models.CharField(max_length=20, choices=Category.choices)
    priority = models.CharField(
        max_length=12,
        choices=Priority.choices,
        default=Priority.NORMAL,
    )
    title = models.CharField(max_length=180)
    message = models.TextField(max_length=1200)
    event_key = models.CharField(max_length=220, blank=True)
    related_type = models.CharField(max_length=48, blank=True)
    related_id = models.CharField(max_length=80, blank=True)
    action_url = models.CharField(max_length=500, blank=True)
    page = models.CharField(max_length=40, blank=True)
    target_reference = models.CharField(max_length=120, blank=True)
    tag = models.CharField(max_length=120, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    push_status = models.CharField(
        max_length=16,
        choices=PushStatus.choices,
        default=PushStatus.NOT_REQUESTED,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["recipient", "read_at", "-created_at"]),
            models.Index(fields=["recipient", "category", "-created_at"]),
            models.Index(fields=["related_type", "related_id"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("recipient", "event_key"),
                condition=~models.Q(event_key=""),
                name="unique_staff_notification_event",
            ),
        ]


class StaffNotificationPreference(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="staff_notification_preferences",
    )
    enabled_categories = models.JSONField(null=True, blank=True, default=None)
    in_app_enabled = models.BooleanField(default=True)
    push_enabled = models.BooleanField(default=True)
    sound_enabled = models.BooleanField(default=False)
    reminder_interval_hours = models.PositiveSmallIntegerField(
        default=24,
        validators=[MinValueValidator(1), MaxValueValidator(168)],
    )
    updated_at = models.DateTimeField(auto_now=True)


class StaffNotificationSchedule(models.Model):
    key = models.CharField(max_length=32, primary_key=True)
    last_run_at = models.DateTimeField(null=True, blank=True)


class StaffPushSubscription(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_subscriptions",
    )
    endpoint = models.URLField(max_length=2048, unique=True)
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"Push subscription for {self.user.get_username()}"


class StaffReservationRead(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="reservation_reads",
    )
    reservation = models.ForeignKey(
        LodgeReservation,
        on_delete=models.CASCADE,
        related_name="staff_reads",
    )
    read_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("user", "reservation"),
                name="unique_staff_reservation_read",
            ),
        ]
