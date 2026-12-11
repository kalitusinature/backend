from uuid import uuid4
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Q
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .email_notifications import (
    send_order_review_invitation_email,
    send_payment_receipt_email,
)
from .models import (
    Category,
    LabelBatch,
    LabelIdentifier,
    Order,
    OrderItem,
    Payment,
    Product,
)
from .category_utils import visible_category_ids
from .catalog_cache import (
    product_catalog_cache_key,
    read_product_catalog_cache,
    store_product_catalog_cache,
)
from .order_inventory import deduct_order_inventory_once
from .payment_api_views import create_payment_receipt
from .staff_api_serializers import (
    StaffOrderSerializer,
    StaffPaymentReceiptSerializer,
)
from .staff_api_views import StaffApiMixin
from purchasing.models import CashFinanceTransaction
from purchasing.services import (
    cash_finance_account_for_payment_method,
    record_cash_finance_transaction,
)


class POSLineSerializer(serializers.Serializer):
    product = serializers.SlugRelatedField(
        slug_field="slug",
        queryset=Product.objects.none(),
    )
    quantity = serializers.IntegerField(min_value=1, max_value=99)

class POSCheckoutSerializer(serializers.Serializer):
    guest_name = serializers.CharField(
        max_length=120, required=False, allow_blank=True
    )
    phone = serializers.CharField(max_length=40, required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True)
    payment_method = serializers.ChoiceField(
        choices=(
            Payment.Method.CASH,
            Payment.Method.CARD_AT_COUNTER,
            Payment.Method.MOBILE_MONEY,
        )
    )
    transaction_reference = serializers.CharField(
        max_length=120, required=False, allow_blank=True
    )
    idempotency_key = serializers.CharField(
        max_length=120, required=False, allow_blank=True
    )
    individual_identifiers = serializers.ListField(
        child=serializers.CharField(max_length=96),
        required=False,
        allow_empty=True,
    )
    items = POSLineSerializer(many=True, allow_empty=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["items"].child.fields["product"].queryset = (
            Product.objects.filter(
                is_available=True,
                allow_sales=True,
                categories__in=visible_category_ids(),
            ).distinct()
        )

    def validate(self, attrs):
        quantities = {}
        for line in attrs["items"]:
            product_id = line["product"].pk
            quantities[product_id] = quantities.get(product_id, 0) + line["quantity"]
            if quantities[product_id] > 99:
                raise serializers.ValidationError(
                    {"items": "The maximum quantity for a product is 99."}
                )
        reference = attrs.get("transaction_reference", "").strip()
        if attrs["payment_method"] == Payment.Method.MOBILE_MONEY and not reference:
            raise serializers.ValidationError(
                {"transaction_reference": "Enter the mobile-money transaction reference."}
            )
        attrs["transaction_reference"] = reference
        return attrs


class StaffPOSResolve(StaffApiMixin, APIView):
    def post(self, request):
        code = str(request.data.get("code", "")).strip()
        if not code:
            raise ValidationError({"code": "Enter or scan a barcode or QR code."})

        individual_code_types = (
            LabelBatch.CodeType.INDIVIDUAL_QR,
            LabelBatch.CodeType.BOTH,
        )
        item = (
            LabelIdentifier.objects.select_related("batch", "product")
            .filter(
                Q(identifier=code) | Q(qr_payload=code),
                batch__code_type__in=individual_code_types,
            )
            .first()
        )
        if item:
            if item.status not in (
                LabelIdentifier.Status.ACTIVATED,
                LabelIdentifier.Status.ISSUED,
            ):
                raise ValidationError(
                    {"code": f"This individual item is not available. Status: {item.status}."}
                )
            product = item.product
            return Response({
                "type": "individual",
                "identifier": item.identifier,
                "status": item.status,
                "batch": item.batch.reference,
                "batch_number": item.batch_number,
                "expiry_date": item.expiry_date,
                "product": pos_product_row(product),
            })

        product = (
            Product.objects.filter(
                Q(barcode=code) | Q(sku=code) | Q(slug=code)
            )
            .filter(
                is_available=True,
                allow_sales=True,
                categories__in=visible_category_ids(),
            )
            .distinct()
            .first()
        )
        if product:
            return Response({
                "type": "product",
                "identifier": f"KALITUSI:PRODUCT:{product.slug}",
                "status": "registered",
                "product": pos_product_row(product),
            })

        item = (
            LabelIdentifier.objects.select_related("batch", "product")
            .filter(
                barcode_payload=code,
                batch__code_type__in=individual_code_types,
            )
            .first()
        )
        if item:
            if item.status not in (
                LabelIdentifier.Status.ACTIVATED,
                LabelIdentifier.Status.ISSUED,
            ):
                raise ValidationError(
                    {"code": f"This individual item is not available. Status: {item.status}."}
                )
            return Response({
                "type": "individual",
                "identifier": item.identifier,
                "status": item.status,
                "batch": item.batch.reference,
                "batch_number": item.batch_number,
                "expiry_date": item.expiry_date,
                "product": pos_product_row(item.product),
            })

        product_label = (
            LabelIdentifier.objects.select_related("product")
            .filter(
                Q(qr_payload=code) | Q(barcode_payload=code),
                batch__code_type__in=(
                    LabelBatch.CodeType.BARCODE,
                    LabelBatch.CodeType.PRODUCT_QR,
                ),
                product__is_available=True,
                product__allow_sales=True,
                product__categories__in=visible_category_ids(),
            )
            .first()
        )
        if product_label:
            product = product_label.product
            return Response({
                "type": "product",
                "identifier": f"KALITUSI:PRODUCT:{product.slug}",
                "status": "registered",
                "product": pos_product_row(product),
            })

        raise ValidationError(
            {"code": "No available product or active individual item matches this code."}
        )


def pos_product_row(product):
    category = getattr(product.category, "name", "")
    stock_quantity = None
    linked_items = product.purchasing_items.all()
    if linked_items.exists():
        stock_quantity = sum(
            (item.quantity_on_hand for item in linked_items),
            Decimal("0"),
        )
    return {
        "id": product.pk,
        "slug": product.slug,
        "name": product.name,
        "category_id": product.category_id,
        "category_name": category,
        "categories": [],
        "price_ugx": product.price_ugx,
        "image_url": product.image_url,
        "sku": product.sku,
        "barcode": product.barcode,
        "description": product.description,
        "unit_of_measure": product.unit_of_measure,
        "stock_quantity": (
            float(stock_quantity)
            if stock_quantity is not None
            else None
        ),
        "stock_quantity": float(stock_quantity) if stock_quantity is not None else None,
        "description": product.description,
        "unit_of_measure": product.unit_of_measure,
    }


class StaffPOSCatalog(StaffApiMixin, APIView):
    def get(self, request):
        cache_key = product_catalog_cache_key(request, "staff-pos-catalog")
        cached_data = read_product_catalog_cache(cache_key)
        if cached_data is not None:
            return Response(cached_data)

        allowed_category_ids = visible_category_ids()
        visible_categories = Category.objects.filter(
            pk__in=allowed_category_ids
        ).select_related("parent")
        products = (
            Product.objects.filter(
                is_available=True,
                allow_sales=True,
                categories__in=allowed_category_ids,
            )
            .select_related("category")
            .prefetch_related(
                Prefetch("categories", queryset=visible_categories)
            )
            .order_by("category__sort_order", "category__name", "sort_order", "name")
            .distinct()
        )
        product_rows = []
        for product in products:
            categories = list(product.categories.all())
            primary_category = categories[0] if categories else product.category
            linked_items = product.purchasing_items.all()
            stock_quantity = (
                sum((item.quantity_on_hand for item in linked_items), Decimal("0"))
                if linked_items.exists()
                else None
            )
            product_rows.append(
                {
                    "id": product.pk,
                    "slug": product.slug,
                    "name": product.name,
                    "category_id": primary_category.pk,
                    "category_name": primary_category.name,
                    "categories": [
                        {
                            "id": category.pk,
                            "name": category.name,
                            "slug": category.slug,
                            "path": category.path,
                        }
                        for category in categories
                    ],
                    "price_ugx": product.price_ugx,
                    "image_url": product.image_url,
                    "sku": product.sku,
                    "barcode": product.barcode,
                }
            )
        response_data = {"products": product_rows}
        store_product_catalog_cache(cache_key, response_data)
        return Response(response_data)


class StaffPOSCheckout(StaffApiMixin, APIView):
    @transaction.atomic
    def post(self, request):
        serializer = POSCheckoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        idempotency_key = data.get("idempotency_key", "").strip()
        if idempotency_key:
            existing_payment = (
                Payment.objects.select_related("order", "receipt")
                .filter(idempotency_key=idempotency_key)
                .first()
            )
            if existing_payment:
                existing_order = (
                    Order.objects.prefetch_related("items")
                    .get(pk=existing_payment.order_id)
                )
                return Response(
                    {
                        "order": StaffOrderSerializer(existing_order).data,
                        "payment": StaffPaymentReceiptSerializer(existing_payment).data,
                        "email_available": bool(existing_order.email),
                    },
                    status=status.HTTP_200_OK,
                )

        individual_codes = list(dict.fromkeys(data.get("individual_identifiers", [])))
        individual_items = {}
        for code in individual_codes:
            item = (
                LabelIdentifier.objects.select_for_update()
                .select_related("product")
                .filter(identifier=code)
                .first()
            )
            if not item:
                raise ValidationError(
                    {"individual_identifiers": f"Unknown individual identifier: {code}"}
                )
            if item.status not in (
                LabelIdentifier.Status.ACTIVATED,
                LabelIdentifier.Status.ISSUED,
            ):
                raise ValidationError(
                    {"individual_identifiers": f"{code} is {item.status} and cannot be sold."}
                )
            individual_items[item.identifier] = item

        requested = {}
        for line in data["items"]:
            product_id = line["product"].pk
            requested[product_id] = requested.get(product_id, 0) + line["quantity"]
        products = {
            product.pk: product
            for product in Product.objects.select_for_update()
            .filter(
                pk__in=requested,
                is_available=True,
                allow_sales=True,
            )
            .filter(categories__in=visible_category_ids())
            .select_related("category")
            .order_by("pk")
        }
        if len(products) != len(requested):
            raise ValidationError(
                {"items": "A selected product is no longer available for sale."}
            )
        for item in individual_items.values():
            if item.product_id not in requested:
                raise ValidationError(
                    {
                        "individual_identifiers":
                        f"{item.identifier} belongs to a product not in this transaction."
                    }
                )
            if requested[item.product_id] < sum(
                1 for other in individual_items.values()
                if other.product_id == item.product_id
            ):
                raise ValidationError(
                    {
                        "individual_identifiers":
                        f"The quantity for {item.product.name} does not match its individual identifiers."
                    }
                )

        total_ugx = sum(
            products[product_id].price_ugx * quantity
            for product_id, quantity in requested.items()
        )
        if not 0 < total_ugx <= 2_147_483_647:
            raise ValidationError(
                {"items": "The total must be greater than zero and within the supported limit."}
            )

        transaction_reference = data["transaction_reference"]
        if not transaction_reference:
            transaction_reference = f"POS-{uuid4().hex[:20].upper()}"
        if Payment.objects.filter(
            transaction_reference__iexact=transaction_reference
        ).exists():
            raise ValidationError(
                {"transaction_reference": "This transaction reference has already been recorded."}
            )

        order = Order.objects.create(
            status=Order.Status.COMPLETED,
            order_type=Order.OrderType.DINE_IN,
            location="Counter",
            guest_name=data.get("guest_name", "").strip() or "Walk-in customer",
            phone=data.get("phone", "").strip(),
            email=data.get("email", "").strip(),
            payment_method=data["payment_method"],
            payment_status=Order.PaymentStatus.UNPAID,
            total_ugx=total_ugx,
            note="Point-of-sale counter sale",
        )
        OrderItem.objects.bulk_create(
            [
                OrderItem(
                    order=order,
                    product=products[product_id],
                    product_name=products[product_id].name,
                    unit_price_ugx=products[product_id].price_ugx,
                    quantity=quantity,
                    line_total_ugx=products[product_id].price_ugx * quantity,
                )
                for product_id, quantity in requested.items()
            ]
        )

        deduct_order_inventory_once(order, request.user, force_stage=True)
        for item in individual_items.values():
            item.status = LabelIdentifier.Status.SOLD
            item.sold_at = timezone.now()
            item.sold_order = order
            item.save(update_fields=("status", "sold_at", "sold_order"))

        try:
            with transaction.atomic():
                payment = Payment.objects.create(
                    order=order,
                    amount_ugx=total_ugx,
                    method=data["payment_method"],
                    transaction_reference=transaction_reference,
                    idempotency_key=idempotency_key or None,
                    status=Payment.Status.VERIFIED,
                    verified_by=request.user,
                )
        except IntegrityError as error:
            if Payment.objects.filter(
                transaction_reference__iexact=transaction_reference
            ).exists():
                raise ValidationError(
                    {"transaction_reference": "This transaction reference has already been recorded."}
                ) from error
            raise
        create_payment_receipt(payment)
        cash_account = cash_finance_account_for_payment_method(payment.method)
        record_cash_finance_transaction(
            account=cash_account,
            transaction_type=CashFinanceTransaction.TransactionType.RECEIPT,
            idempotency_key=f"sale-payment:{payment.pk}",
            transaction_date=timezone.localdate(payment.verified_at),
            description=f"POS sale received for {order.number}",
            amount=payment.amount_ugx,
            actor=request.user,
            related_party=order.guest_name,
        )
        order.payment_status = Order.PaymentStatus.PAID
        order.save(update_fields=("payment_status", "updated_at"))

        transaction.on_commit(
            lambda: send_payment_receipt_email(payment),
            robust=True,
        )
        if order.email:
            transaction.on_commit(
                lambda: send_order_review_invitation_email(order),
                robust=True,
            )

        payment = Payment.objects.select_related(
            "order", "receipt"
        ).get(pk=payment.pk)
        order = Order.objects.prefetch_related("items").get(pk=order.pk)
        return Response(
            {
                "order": StaffOrderSerializer(order).data,
                "payment": StaffPaymentReceiptSerializer(payment).data,
                "email_available": bool(order.email),
            },
            status=status.HTTP_201_CREATED,
        )
