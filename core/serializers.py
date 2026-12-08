import hashlib

from rest_framework import serializers
from django.db.models import Avg, Count, Sum

from .models import (
    Category,
    GuestCart,
    GuestCartItem,
    Lodge,
    LodgeReservation,
    Order,
    OrderItem,
    Payment,
    Product,
)
from .category_utils import farm_category_ids, visible_category_ids
from .catalog_availability import product_availability
from .review_tokens import order_review_links, reservation_review_url
from .reservation_rules import validate_lodge_stay


def is_guest_menu_product(product):
    farm_ids = farm_category_ids()
    if (
        product.category_id in farm_ids
        or product.categories.filter(pk__in=farm_ids).exists()
    ):
        return False
    category_ids = visible_category_ids().difference(farm_ids)
    return (
        product.is_available
        and product.is_menu_visible
        and (
            product.category_id in category_ids
            or product.categories.filter(pk__in=category_ids).exists()
        )
    )


def is_guest_farm_product(product):
    if not product.is_available or not product.is_menu_visible:
        return False
    category_ids = farm_category_ids()
    if not category_ids or not product.allow_sales:
        return False
    if (
        product.category_id not in category_ids
        and not product.categories.filter(pk__in=category_ids).exists()
    ):
        return False

    from purchasing.models import InventoryLocation

    main_location_id = InventoryLocation.objects.filter(
        code="MAIN",
        is_active=True,
    ).values_list("id", flat=True).first()
    return product_availability(product, main_location_id)[0]


class CategorySerializer(serializers.ModelSerializer):
    parent = serializers.PrimaryKeyRelatedField(read_only=True)
    path = serializers.CharField(read_only=True)

    class Meta:
        model = Category
        fields = (
            "id",
            "name",
            "slug",
            "description",
            "parent",
            "path",
            "sort_order",
            "is_visible",
        )


class ProductSerializer(serializers.ModelSerializer):
    categories = serializers.SerializerMethodField()
    category_ids = serializers.SerializerMethodField()
    category_name = serializers.SerializerMethodField()
    category_slug = serializers.SerializerMethodField()
    category_path = serializers.SerializerMethodField()
    price = serializers.IntegerField(source="price_ugx", read_only=True)
    image = serializers.URLField(source="image_url", read_only=True)
    average_rating = serializers.FloatField(read_only=True, allow_null=True)
    review_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Product
        fields = (
            "id",
            "name",
            "slug",
            "categories",
            "category_ids",
            "category_name",
            "category_slug",
            "category_path",
            "description",
            "price",
            "image",
            "is_featured",
            "average_rating",
            "review_count",
        )

    def get_visible_categories(self, product):
        cached = getattr(product, "_prefetched_objects_cache", {}).get("categories")
        if cached is not None:
            return list(cached)
        return list(product.categories.filter(pk__in=visible_category_ids()))

    def get_categories(self, product):
        return CategorySerializer(self.get_visible_categories(product), many=True).data

    def get_category_ids(self, product):
        return [category.pk for category in self.get_visible_categories(product)]

    def _primary_visible_category(self, product):
        categories = self.get_visible_categories(product)
        return next(
            (category for category in categories if category.pk == product.category_id),
            categories[0] if categories else None,
        )

    def get_category_name(self, product):
        category = self._primary_visible_category(product)
        return category.name if category else ""

    def get_category_slug(self, product):
        category = self._primary_visible_category(product)
        return category.slug if category else ""

    def get_category_path(self, product):
        category = self._primary_visible_category(product)
        return category.path if category else ""


class GuestCartItemSerializer(serializers.ModelSerializer):
    product = serializers.SlugRelatedField(slug_field="slug", read_only=True)
    name = serializers.CharField(source="product.name", read_only=True)
    price = serializers.IntegerField(source="product.price_ugx", read_only=True)
    image = serializers.CharField(source="product.image_url", read_only=True)
    line_total_ugx = serializers.SerializerMethodField()

    class Meta:
        model = GuestCartItem
        fields = ("product", "name", "price", "image", "quantity", "line_total_ugx")

    def get_line_total_ugx(self, item):
        return item.product.price_ugx * item.quantity


class GuestCartSerializer(serializers.ModelSerializer):
    items = GuestCartItemSerializer(many=True, read_only=True)
    item_count = serializers.SerializerMethodField()
    subtotal_ugx = serializers.SerializerMethodField()

    class Meta:
        model = GuestCart
        fields = ("items", "item_count", "subtotal_ugx")

    def get_item_count(self, cart):
        return sum(item.quantity for item in cart.items.all())

    def get_subtotal_ugx(self, cart):
        return sum(
            item.product.price_ugx * item.quantity
            for item in cart.items.all()
        )


class GuestCartItemAddSerializer(serializers.Serializer):
    product = serializers.SlugRelatedField(
        slug_field="slug",
        queryset=Product.objects.all(),
    )
    quantity = serializers.IntegerField(min_value=1, max_value=99, default=1)

    def validate_product(self, product):
        if not is_guest_menu_product(product):
            raise serializers.ValidationError("This product is no longer available.")
        return product


class GuestCartItemQuantitySerializer(serializers.Serializer):
    quantity = serializers.IntegerField(min_value=0, max_value=99)


class LodgeSerializer(serializers.ModelSerializer):
    images = serializers.SerializerMethodField()
    average_rating = serializers.FloatField(read_only=True, allow_null=True)
    review_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Lodge
        fields = (
            "id",
            "name",
            "slug",
            "description",
            "capacity",
            "min_nights",
            "max_nights",
            "checkin_weekdays",
            "image_url",
            "images",
            "average_rating",
            "review_count",
        )

    def get_images(self, lodge):
        prefetched = getattr(lodge, "_prefetched_objects_cache", {})
        if "images" in prefetched:
            image_items = list(lodge.images.all())
        else:
            image_items = list(lodge.images.order_by("sort_order", "id"))
        urls = [image.image_url for image in image_items if image.image_url]
        if not urls and lodge.image_url:
            urls = [lodge.image_url]
        return urls


class OrderLineInputSerializer(serializers.Serializer):
    product = serializers.SlugRelatedField(
        slug_field="slug",
        queryset=Product.objects.all(),
    )
    quantity = serializers.IntegerField(min_value=1, max_value=99)

class OrderCreateSerializer(serializers.Serializer):
    guest_name = serializers.CharField(max_length=120)
    business_name = serializers.CharField(
        max_length=160, required=False, allow_blank=True
    )
    phone = serializers.CharField(max_length=40)
    email = serializers.EmailField(required=False, allow_blank=True)
    order_type = serializers.ChoiceField(choices=Order.OrderType.choices)
    location = serializers.CharField(max_length=80)
    payment_method = serializers.ChoiceField(
        choices=Order.PaymentMethod.choices, default=Order.PaymentMethod.CASH
    )
    note = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    items = OrderLineInputSerializer(many=True, allow_empty=False, required=False)
    cart_token = serializers.CharField(max_length=64, required=False, write_only=True)
    submission_id = serializers.UUIDField(
        source="public_request_id",
        required=False,
        write_only=True,
    )

    def validate(self, attrs):
        cart_token = attrs.get("cart_token")
        has_items = "items" in attrs
        if bool(cart_token) == has_items:
            raise serializers.ValidationError(
                {"items": "Provide either a cart token or an items list."}
            )
        if cart_token:
            cart = (
                GuestCart.objects.filter(
                    token_digest=hashlib.sha256(cart_token.encode("utf-8")).hexdigest()
                )
                .prefetch_related("items__product__categories__parent")
                .first()
            )
            if cart is None:
                raise serializers.ValidationError(
                    {"cart_token": "This cart is unavailable. Please refresh your cart."}
                )
            cart_items = list(cart.items.all())
            if not cart_items:
                raise serializers.ValidationError(
                    {"cart_token": "Your cart is empty."}
                )
            attrs["items"] = [
                {"product": item.product, "quantity": item.quantity}
                for item in cart_items
            ]
            attrs["_guest_cart"] = cart
            attrs.pop("cart_token")
        is_farm_order = attrs["order_type"] == Order.OrderType.FARM_SALE
        if is_farm_order and not attrs.get("email", "").strip():
            raise serializers.ValidationError(
                {"email": "An email address is required for farm order updates."}
            )
        if is_farm_order and not attrs.get("public_request_id"):
            raise serializers.ValidationError(
                {"submission_id": "A submission ID is required for farm orders."}
            )
        if not is_farm_order and attrs.get("public_request_id"):
            raise serializers.ValidationError(
                {"submission_id": "Submission IDs are only used for farm orders."}
            )
        product_is_orderable = (
            is_guest_farm_product if is_farm_order else is_guest_menu_product
        )
        if any(
            not product_is_orderable(item["product"])
            for item in attrs["items"]
        ):
            raise serializers.ValidationError(
                {"items": "A product is no longer available for this order."}
            )
        if attrs["order_type"] == Order.OrderType.DINE_IN and not attrs["location"].strip():
            raise serializers.ValidationError(
                {"location": "Enter the restaurant table number."}
            )
        if attrs["order_type"] == Order.OrderType.LODGE and not attrs["location"].strip():
            raise serializers.ValidationError(
                {"location": "Enter the lodge or cottage name/number."}
            )
        return attrs


class ReservationCreateSerializer(serializers.Serializer):
    lodge = serializers.SlugRelatedField(
        slug_field="slug", queryset=Lodge.objects.filter(is_active=True)
    )
    guest_name = serializers.CharField(max_length=120)
    email = serializers.EmailField(max_length=254)
    phone = serializers.RegexField(
        regex=r"^\+?[0-9][0-9\s().-]{5,38}[0-9]$", max_length=40
    )
    check_in = serializers.DateField()
    check_out = serializers.DateField()
    adults = serializers.IntegerField(min_value=1, max_value=50, default=1)
    children = serializers.IntegerField(min_value=0, max_value=50, default=0)
    note = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    occasion = serializers.CharField(required=False, allow_blank=True, max_length=100)

    def validate(self, attrs):
        validate_lodge_stay(
            lodge=attrs["lodge"],
            check_in=attrs["check_in"],
            check_out=attrs["check_out"],
            adults=attrs["adults"],
            children=attrs["children"],
            status=LodgeReservation.Status.PENDING,
        )
        return attrs

    def create(self, validated_data):
        return LodgeReservation.objects.create(**validated_data)


class OrderReceiptSerializer(serializers.ModelSerializer):
    class Meta:
        model = Order
        fields = ("number", "status", "total_ugx", "created_at")


class OrderTrackingRequestSerializer(serializers.Serializer):
    number = serializers.CharField(max_length=20)
    email = serializers.EmailField(max_length=254)


class OrderHistoryCodeRequestSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)


class OrderHistoryCodeVerifySerializer(OrderHistoryCodeRequestSerializer):
    code = serializers.RegexField(regex=r"^\d{6}$", max_length=6)


class OrderReceiptLookupRequestSerializer(serializers.Serializer):
    number = serializers.CharField(max_length=20)
    email = serializers.EmailField(max_length=254)


class OrderReceiptDownloadRequestSerializer(OrderReceiptLookupRequestSerializer):
    receipt_number = serializers.CharField(max_length=32)


class ReservationTrackingRequestSerializer(serializers.Serializer):
    reference = serializers.CharField(max_length=20)
    email = serializers.EmailField(max_length=254)


class ReservationReceiptDownloadRequestSerializer(
    ReservationTrackingRequestSerializer
):
    receipt_number = serializers.CharField(max_length=32)


def _verified_payment_total(target):
    prefetched = getattr(target, "_prefetched_objects_cache", {})
    if "payments" in prefetched:
        return sum(
            payment.amount_ugx
            for payment in prefetched["payments"]
            if payment.status == Payment.Status.VERIFIED
        )
    return (
        target.payments.filter(status=Payment.Status.VERIFIED).aggregate(
            total=Sum("amount_ugx")
        )["total"]
        or 0
    )


class CustomerPaymentReceiptSerializer(serializers.ModelSerializer):
    receipt_number = serializers.CharField(source="receipt.number", read_only=True)
    total_due_ugx = serializers.IntegerField(
        source="receipt.total_due_ugx", read_only=True
    )
    paid_to_date_ugx = serializers.IntegerField(
        source="receipt.paid_to_date_ugx", read_only=True
    )
    balance_ugx = serializers.IntegerField(
        source="receipt.balance_ugx", read_only=True
    )

    class Meta:
        model = Payment
        fields = (
            "receipt_number",
            "amount_ugx",
            "total_due_ugx",
            "paid_to_date_ugx",
            "balance_ugx",
            "verified_at",
        )


class OrderTrackingItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderItem
        fields = ("product_name", "unit_price_ugx", "quantity", "line_total_ugx")


class OrderTrackingSerializer(serializers.ModelSerializer):
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    payment_status_label = serializers.CharField(
        source="get_payment_status_display", read_only=True
    )
    items = OrderTrackingItemSerializer(many=True, read_only=True)
    amount_paid_ugx = serializers.SerializerMethodField()
    balance_ugx = serializers.SerializerMethodField()
    receipts = serializers.SerializerMethodField()
    review_links = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = (
            "number",
            "status",
            "status_label",
            "order_type",
            "location",
            "payment_method",
            "payment_status",
            "payment_status_label",
            "total_ugx",
            "amount_paid_ugx",
            "balance_ugx",
            "created_at",
            "updated_at",
            "items",
            "receipts",
            "review_links",
        )

    def get_amount_paid_ugx(self, order):
        amount_paid = _verified_payment_total(order)
        if (
            amount_paid == 0
            and order.payment_status == Order.PaymentStatus.PAID
        ):
            return order.total_ugx
        return amount_paid

    def get_balance_ugx(self, order):
        return max(order.total_ugx - self.get_amount_paid_ugx(order), 0)

    def get_receipts(self, order):
        return CustomerPaymentReceiptSerializer(
            [
                payment
                for payment in order.payments.all()
                if payment.status == Payment.Status.VERIFIED
                and hasattr(payment, "receipt")
            ],
            many=True,
        ).data

    def get_review_links(self, order):
        return order_review_links(order)


class ReservationReceiptSerializer(serializers.ModelSerializer):
    lodge_name = serializers.CharField(source="lodge.name", read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = LodgeReservation
        fields = (
            "reference",
            "status",
            "status_label",
            "lodge_name",
            "check_in",
            "check_out",
        )


class ReservationTrackingSerializer(serializers.ModelSerializer):
    lodge_name = serializers.CharField(source="lodge.name", read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    amount_paid_ugx = serializers.SerializerMethodField()
    balance_ugx = serializers.SerializerMethodField()
    payment_status = serializers.SerializerMethodField()
    receipts = serializers.SerializerMethodField()
    review_url = serializers.SerializerMethodField()

    class Meta:
        model = LodgeReservation
        fields = (
            "reference",
            "guest_name",
            "status",
            "status_label",
            "lodge_name",
            "check_in",
            "check_out",
            "adults",
            "children",
            "total_due_ugx",
            "amount_paid_ugx",
            "balance_ugx",
            "payment_status",
            "receipts",
            "review_url",
        )

    def get_amount_paid_ugx(self, reservation):
        return _verified_payment_total(reservation)

    def get_balance_ugx(self, reservation):
        return max(
            reservation.total_due_ugx - self.get_amount_paid_ugx(reservation),
            0,
        )

    def get_payment_status(self, reservation):
        if reservation.total_due_ugx == 0:
            return Order.PaymentStatus.UNPAID
        if self.get_balance_ugx(reservation) == 0:
            return Order.PaymentStatus.PAID
        if self.get_amount_paid_ugx(reservation):
            return Order.PaymentStatus.PARTIAL
        return Order.PaymentStatus.UNPAID

    def get_receipts(self, reservation):
        return CustomerPaymentReceiptSerializer(
            [
                payment
                for payment in reservation.payments.all()
                if payment.status == Payment.Status.VERIFIED
                and hasattr(payment, "receipt")
            ],
            many=True,
        ).data

    def get_review_url(self, reservation):
        return reservation_review_url(reservation)
