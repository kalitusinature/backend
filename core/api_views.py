import hashlib
import logging
import secrets
from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.contrib.auth.hashers import check_password, make_password
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Prefetch, Q
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from django.utils import timezone
from redis.exceptions import RedisError
from rest_framework import generics, serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, ScopedRateThrottle
from rest_framework.views import APIView

from .models import (
    Category,
    GuestCart,
    GuestCartItem,
    Lodge,
    LodgeReservation,
    Order,
    OrderEmailVerification,
    OrderItem,
    Product,
)
from .category_utils import (
    farm_category_ids,
    visible_categories_queryset,
    visible_category_from_path,
    visible_category_ids,
    visible_category_ids,
)
from .catalog_availability import product_availability
from .reservation_rules import (
    BOOKED_RESERVATION_STATUSES,
    validate_lodge_stay,
)
from .reservation_notifications import notify_new_reservation
from .email_notifications import (
    notify_order_created,
    send_order_history_verification_code,
)
from .push_notifications import (
    notify_new_order,
    notify_new_reservation as notify_staff_new_reservation,
)
from .serializers import (
    CategorySerializer,
    GuestCartItemAddSerializer,
    GuestCartItemQuantitySerializer,
    GuestCartSerializer,
    LodgeSerializer,
    OrderCreateSerializer,
    OrderHistoryCodeRequestSerializer,
    OrderHistoryCodeVerifySerializer,
    OrderReceiptSerializer,
    OrderTrackingRequestSerializer,
    OrderTrackingSerializer,
    ProductSerializer,
    ReservationCreateSerializer,
    ReservationReceiptSerializer,
)

ORDER_TRACKING_RETENTION = timedelta(days=2)
logger = logging.getLogger(__name__)


class GuestCartAccessMixin:
    authentication_classes = ()
    permission_classes = (AllowAny,)

    def get_cart(self, request):
        authorization = request.headers.get("Authorization", "")
        scheme, separator, token = authorization.partition(" ")
        if not separator or scheme.lower() != "bearer" or not token.strip():
            return None
        digest = hashlib.sha256(token.strip().encode("utf-8")).hexdigest()
        return (
            GuestCart.objects.filter(token_digest=digest)
            .prefetch_related("items__product__categories__parent")
            .first()
        )

    def unauthorized(self):
        return Response(
            {"detail": "A valid cart token is required."},
            status=status.HTTP_401_UNAUTHORIZED,
        )


class GuestCartCreate(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)

    @transaction.atomic
    def post(self, request):
        if not isinstance(request.data, dict):
            raise ValidationError({"detail": "Expected a JSON object."})
        serializer = GuestCartItemAddSerializer(
            data=request.data.get("items", []), many=True
        )
        serializer.is_valid(raise_exception=True)
        quantities = {}
        products = {}
        for item in serializer.validated_data:
            product = item["product"]
            products[product.pk] = product
            quantities[product.pk] = quantities.get(product.pk, 0) + item["quantity"]
            if quantities[product.pk] > 99:
                raise ValidationError(
                    {"items": "The maximum quantity for an item is 99."}
                )
        token = secrets.token_urlsafe(32)
        cart = GuestCart.objects.create(
            token_digest=hashlib.sha256(token.encode("utf-8")).hexdigest()
        )
        GuestCartItem.objects.bulk_create(
            [
                GuestCartItem(cart=cart, product=products[product_id], quantity=quantity)
                for product_id, quantity in quantities.items()
            ]
        )
        data = GuestCartSerializer(cart).data
        data["token"] = token
        return Response(data, status=status.HTTP_201_CREATED)


class GuestCartView(GuestCartAccessMixin, APIView):
    def get(self, request):
        cart = self.get_cart(request)
        if cart is None:
            return self.unauthorized()
        return Response(GuestCartSerializer(cart).data)

    def delete(self, request):
        cart = self.get_cart(request)
        if cart is None:
            return self.unauthorized()
        cart.items.all().delete()
        cart = GuestCart.objects.prefetch_related(
            "items__product__categories__parent"
        ).get(pk=cart.pk)
        return Response(GuestCartSerializer(cart).data)


class GuestCartItemCreate(GuestCartAccessMixin, APIView):
    @transaction.atomic
    def post(self, request):
        cart = self.get_cart(request)
        if cart is None:
            return self.unauthorized()
        serializer = GuestCartItemAddSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        product = serializer.validated_data["product"]
        quantity = serializer.validated_data["quantity"]
        cart = GuestCart.objects.select_for_update().get(pk=cart.pk)
        item = GuestCartItem.objects.filter(cart=cart, product=product).first()
        current_quantity = item.quantity if item else 0
        if current_quantity + quantity > 99:
            return Response(
                {"quantity": "The maximum quantity for an item is 99."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if item:
            item.quantity += quantity
            item.save(update_fields=["quantity"])
        else:
            GuestCartItem.objects.create(
                cart=cart, product=product, quantity=quantity
            )
        cart.save(update_fields=["updated_at"])
        return Response(
            GuestCartSerializer(cart).data, status=status.HTTP_200_OK
        )


class GuestCartItemDetail(GuestCartAccessMixin, APIView):
    def patch(self, request, product_slug):
        cart = self.get_cart(request)
        if cart is None:
            return self.unauthorized()
        serializer = GuestCartItemQuantitySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        item = cart.items.filter(product__slug=product_slug).first()
        if item is None:
            return Response(
                {"detail": "This product is not in your cart."},
                status=status.HTTP_404_NOT_FOUND,
            )
        quantity = serializer.validated_data["quantity"]
        if quantity == 0:
            item.delete()
        else:
            item.quantity = quantity
            item.save(update_fields=["quantity"])
        cart.save(update_fields=["updated_at"])
        cart = GuestCart.objects.prefetch_related(
            "items__product__categories__parent"
        ).get(pk=cart.pk)
        return Response(GuestCartSerializer(cart).data)

    def delete(self, request, product_slug):
        cart = self.get_cart(request)
        if cart is None:
            return self.unauthorized()
        cart.items.filter(product__slug=product_slug).delete()
        cart.save(update_fields=["updated_at"])
        cart = GuestCart.objects.prefetch_related(
            "items__product__categories__parent"
        ).get(pk=cart.pk)
        return Response(GuestCartSerializer(cart).data)


class CategoryList(generics.ListAPIView):
    serializer_class = CategorySerializer
    queryset = Category.objects.none()

    def get_queryset(self):
        return visible_categories_queryset().exclude(
            pk__in=farm_category_ids()
        )


class ProductList(generics.ListAPIView):
    serializer_class = ProductSerializer

    def get_queryset(self):
        farm_ids = farm_category_ids()
        allowed_category_ids = visible_category_ids().difference(farm_ids)
        visible_categories = Category.objects.filter(
            pk__in=allowed_category_ids
        ).select_related("parent")
        queryset = (
            Product.objects.filter(
                is_available=True,
                is_menu_visible=True,
                categories__in=allowed_category_ids,
            )
            .exclude(
                Q(category_id__in=farm_ids) | Q(categories__in=farm_ids)
            )
            .select_related("category")
            .prefetch_related(
                Prefetch("categories", queryset=visible_categories)
            )
            .annotate(
                review_count=Count(
                    "reviews",
                    filter=Q(reviews__status="published"),
                    distinct=True,
                ),
                average_rating=Avg(
                    "reviews__rating",
                    filter=Q(reviews__status="published"),
                ),
            )
            .distinct()
        )
        category = self.request.query_params.get("category")
        if category:
            category_record = visible_category_from_path(category)
            if category_record is None:
                queryset = queryset.none()
            else:
                queryset = queryset.filter(categories=category_record)
        featured = self.request.query_params.get("featured")
        if featured == "true":
            queryset = queryset.filter(is_featured=True)
        return queryset


class OdooMenuRateThrottle(AnonRateThrottle):
    def allow_request(self, request, view):
        try:
            return super().allow_request(request, view)
        except RedisError:
            logger.exception(
                "Could not check the Odoo menu rate limit; allowing this request."
            )
            return True


class OdooMenuFeed(APIView):
    permission_classes = (AllowAny,)
    throttle_classes = (OdooMenuRateThrottle,)

    def get(self, request, *args, **kwargs):
        from purchasing.models import (
            InventoryLocation,
            InventoryStockBalance,
            PurchasingItem,
            Recipe,
            RecipeIngredient,
        )

        farm_ids = farm_category_ids()
        visible_categories = visible_categories_queryset().exclude(
            pk__in=farm_ids
        )
        category_records = list(visible_categories)
        categories_by_id = {
            category.pk: category for category in category_records
        }
        category_paths = {}
        category_rows = []
        for category in category_records:
            path = (
                f"{category_paths.get(category.parent_id, '')}/{category.slug}"
            )
            category_paths[category.pk] = path
            category_rows.append(
                {
                    "id": category.pk,
                    "name": category.name,
                    "slug": category.slug,
                    "description": category.description,
                    "parent": category.parent_id,
                    "parent_id": category.parent_id,
                    "path": path,
                    "sort_order": category.sort_order,
                    "is_visible": category.is_visible,
                    "updated_at": category.updated_at,
                }
            )
        main_location_id = InventoryLocation.objects.filter(
            code="MAIN", is_active=True
        ).values_list("id", flat=True).first()
        if main_location_id:
            stock_balances = InventoryStockBalance.objects.filter(
                location_id=main_location_id
            ).only("id", "item_id", "location_id", "quantity_on_hand")
        else:
            stock_balances = InventoryStockBalance.objects.none()
        stock_items = (
            PurchasingItem.objects.filter(is_active=True)
            .only("id", "linked_menu_product_id", "quantity_on_hand", "unit_of_measure")
            .prefetch_related(
                Prefetch("inventory_balances", queryset=stock_balances)
            )
        )
        recipe_ingredients = RecipeIngredient.objects.select_related(
            "item"
        ).only(
            "id",
            "recipe_id",
            "item_id",
            "quantity",
            "unit_of_measure",
            "wastage_percent",
            "item__id",
            "item__unit_of_measure",
            "item__quantity_on_hand",
        ).prefetch_related(
            Prefetch("item__inventory_balances", queryset=stock_balances)
        )
        recipes = (
            Recipe.objects.filter(is_active=True)
            .only(
                "id",
                "product_id",
                "auto_unavailable_when_insufficient",
                "serving_size",
                "wastage_percent",
            )
            .prefetch_related(
                Prefetch("ingredients", queryset=recipe_ingredients)
            )
        )
        products = list(
            Product.objects.filter(
                is_menu_visible=True,
                categories__in=visible_categories,
            )
            .exclude(
                Q(category_id__in=farm_ids) | Q(categories__in=farm_ids)
            )
            .only(
                "id",
                "name",
                "slug",
                "category_id",
                "description",
                "price_ugx",
                "image_url",
                "is_featured",
                "is_available",
                "allow_sales",
                "track_stock",
                "recipe_enabled",
                "updated_at",
            )
            .prefetch_related(
                Prefetch(
                    "categories",
                    queryset=Category.objects.filter(
                        pk__in=categories_by_id
                    ).only("id"),
                ),
                Prefetch("purchasing_items", queryset=stock_items),
                Prefetch("inventory_recipe", queryset=recipes),
            )
            .annotate(
                review_count=Count(
                    "reviews",
                    filter=Q(reviews__status="published"),
                    distinct=True,
                ),
                average_rating=Avg(
                    "reviews__rating",
                    filter=Q(reviews__status="published"),
                ),
            )
            .distinct()
            .order_by("sort_order", "name", "id")
        )
        product_rows = []
        for product in products:
            assigned_categories = list(product.categories.all())
            category_ids = list(
                dict.fromkeys(category.pk for category in assigned_categories)
            )
            primary_category = next(
                (
                    categories_by_id.get(category.pk)
                    for category in assigned_categories
                    if category.pk == product.category_id
                ),
                categories_by_id.get(assigned_categories[0].pk)
                if assigned_categories
                else None,
            )
            is_available, stock_status = product_availability(
                product, main_location_id
            )
            product_rows.append(
                {
                    "id": product.pk,
                    "name": product.name,
                    "slug": product.slug,
                    "category_ids": category_ids,
                    "category_name": (
                        primary_category.name if primary_category else ""
                    ),
                    "category_slug": (
                        primary_category.slug if primary_category else ""
                    ),
                    "category_path": (
                        category_paths.get(primary_category.pk, "")
                        if primary_category
                        else ""
                    ),
                    "description": product.description,
                    "price": product.price_ugx,
                    "image": product.image_url,
                    "is_featured": product.is_featured,
                    "average_rating": product.average_rating,
                    "review_count": product.review_count,
                    "is_available": is_available,
                    "stock_status": stock_status,
                    "updated_at": product.updated_at,
                }
            )

        return Response(
            {
                "generated_at": timezone.now(),
                "categories": category_rows,
                "products": product_rows,
            }
        )

class FarmProductFeed(APIView):
    permission_classes = (AllowAny,)
    throttle_classes = (OdooMenuRateThrottle,)

    def get(self, request, *args, **kwargs):
        from purchasing.models import InventoryLocation

        category_ids = farm_category_ids()
        if not category_ids:
            return Response(
                {"detail": "The Farm Products category is not configured."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        categories = {
            category.pk: category
            for category in Category.objects.filter(pk__in=category_ids)
        }
        main_location_id = InventoryLocation.objects.filter(
            code="MAIN",
            is_active=True,
        ).values_list("id", flat=True).first()
        products = (
            Product.objects.filter(is_menu_visible=True)
            .filter(
                Q(category_id__in=category_ids)
                | Q(categories__in=category_ids)
            )
            .select_related("category")
            .prefetch_related(
                "categories",
                "purchasing_items__inventory_balances",
                "inventory_recipe__ingredients__item__inventory_balances",
            )
            .distinct()
            .order_by("sort_order", "name", "id")
        )
        rows = []
        for product in products:
            assigned_categories = [
                category
                for category in product.categories.all()
                if category.pk in categories
            ]
            primary_category = (
                categories.get(product.category_id)
                or (assigned_categories[0] if assigned_categories else None)
            )
            is_available, stock_status = product_availability(
                product,
                main_location_id,
            )
            rows.append(
                {
                    "id": product.pk,
                    "name": product.name,
                    "slug": product.slug,
                    "category_name": (
                        primary_category.name if primary_category else "Farm"
                    ),
                    "description": product.description,
                    "price": product.price_ugx,
                    "image": product.image_url,
                    "is_available": is_available,
                    "stock_status": stock_status,
                    "updated_at": product.updated_at,
                }
            )
        return Response({"generated_at": timezone.now(), "products": rows})


class LodgeList(generics.ListAPIView):
    serializer_class = LodgeSerializer

    def get_queryset(self):
        queryset = Lodge.objects.filter(is_active=True).prefetch_related("images").annotate(
            review_count=Count(
                "reviews",
                filter=Q(reviews__status="published"),
            ),
            average_rating=Avg(
                "reviews__rating",
                filter=Q(reviews__status="published"),
            ),
        )
        check_in_value = self.request.query_params.get("check_in")
        check_out_value = self.request.query_params.get("check_out")
        if bool(check_in_value) != bool(check_out_value):
            raise ValidationError(
                {"dates": "Provide both check_in and check_out in YYYY-MM-DD format."}
            )
        if check_in_value and check_out_value:
            check_in = parse_date(check_in_value)
            check_out = parse_date(check_out_value)
            if not check_in or not check_out or check_out <= check_in:
                raise ValidationError(
                    {"dates": "Provide valid dates and ensure check_out is after check_in."}
                )
            guests_value = self.request.query_params.get("guests", "1")
            try:
                guests = int(guests_value)
            except ValueError as error:
                raise ValidationError({"guests": "Provide a valid guest count."}) from error
            if guests < 1 or guests > 50:
                raise ValidationError({"guests": "Guest count must be between 1 and 50."})

            available_ids = []
            for lodge in queryset:
                try:
                    validate_lodge_stay(
                        lodge=lodge,
                        check_in=check_in,
                        check_out=check_out,
                        adults=guests,
                        children=0,
                        status=LodgeReservation.Status.CONFIRMED,
                    )
                except ValidationError:
                    continue
                available_ids.append(lodge.pk)
            queryset = queryset.filter(pk__in=available_ids)
        return queryset


class LodgeAvailability(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)

    def get(self, request, slug):
        lodge = get_object_or_404(
            Lodge.objects.prefetch_related("images"), slug=slug, is_active=True
        )
        month_value = request.query_params.get(
            "month", timezone.localdate().strftime("%Y-%m")
        )
        try:
            month_start = datetime.strptime(month_value, "%Y-%m").date()
        except ValueError as error:
            raise ValidationError({"month": "Use YYYY-MM format."}) from error
        if month_start.strftime("%Y-%m") != month_value:
            raise ValidationError({"month": "Use YYYY-MM format."})

        try:
            nights = int(request.query_params.get("nights", lodge.min_nights))
        except ValueError as error:
            raise ValidationError({"nights": "Provide a valid number of nights."}) from error
        if nights < lodge.min_nights or nights > lodge.max_nights:
            raise ValidationError(
                {
                    "nights": (
                        f"Choose between {lodge.min_nights} and "
                        f"{lodge.max_nights} nights."
                    )
                }
            )

        try:
            guests = int(request.query_params.get("guests", "1"))
        except ValueError as error:
            raise ValidationError({"guests": "Provide a valid guest count."}) from error
        if guests < 1 or guests > lodge.capacity:
            raise ValidationError(
                {"guests": f"Guest count must be between 1 and {lodge.capacity}."}
            )

        days_in_month = monthrange(month_start.year, month_start.month)[1]
        check_in_value = request.query_params.get("check_in")
        selected_check_in = None
        if check_in_value:
            selected_check_in = parse_date(check_in_value)
            if not selected_check_in:
                raise ValidationError(
                    {"check_in": "Use YYYY-MM-DD format for check-in."}
                )

        month_end = date(
            month_start.year, month_start.month, days_in_month
        ) + timedelta(days=1)
        search_start = selected_check_in or month_start
        search_end = (
            month_end
            if selected_check_in
            else month_end + timedelta(days=lodge.max_nights)
        )
        reservation_periods = list(
            LodgeReservation.objects.filter(
                lodge=lodge,
                status__in=BOOKED_RESERVATION_STATUSES,
                check_in__lt=search_end,
                check_out__gt=search_start,
            ).values_list("pk", "check_in", "check_out")
        )
        blockout_periods = list(
            lodge.blockouts.filter(
                start_date__lt=search_end,
                end_date__gt=search_start,
            ).values_list("start_date", "end_date")
        )

        available_dates = []
        unavailable_dates = []
        booked_dates = []
        for day in range(days_in_month):
            candidate_date = month_start + timedelta(days=day)
            check_in = selected_check_in or candidate_date
            check_out = (
                candidate_date
                if selected_check_in
                else candidate_date + timedelta(days=nights)
            )
            is_booked = any(
                reservation_start < check_out and reservation_end > check_in
                for _, reservation_start, reservation_end in reservation_periods
            )
            try:
                validate_lodge_stay(
                    lodge=lodge,
                    check_in=check_in,
                    check_out=check_out,
                    adults=guests,
                    children=0,
                    status=LodgeReservation.Status.CONFIRMED,
                    reservation_periods=reservation_periods,
                    blockout_periods=blockout_periods,
                )
            except ValidationError:
                unavailable_dates.append(candidate_date.isoformat())
                if is_booked:
                    booked_dates.append(candidate_date.isoformat())
            else:
                available_dates.append(candidate_date.isoformat())

        response_data = {
            "lodge": lodge.slug,
            "month": month_value,
            "nights": nights,
            "min_nights": lodge.min_nights,
            "max_nights": lodge.max_nights,
            "capacity": lodge.capacity,
            "available_dates": available_dates,
            "unavailable_dates": unavailable_dates,
            "booked_dates": booked_dates,
        }
        if selected_check_in:
            response_data["check_in"] = selected_check_in.isoformat()
            response_data["available_check_out_dates"] = available_dates
            response_data["unavailable_check_out_dates"] = unavailable_dates
            response_data["booked_check_out_dates"] = booked_dates
        return Response(response_data)


class OrderCreate(APIView):
    throttle_scope = "order_create"

    @transaction.atomic
    def post(self, request):
        raw_submission_id = (
            request.data.get("submission_id")
            if isinstance(request.data, dict)
            else None
        )
        if raw_submission_id:
            submission_id = serializers.UUIDField().run_validation(raw_submission_id)
            existing_order = Order.objects.filter(
                public_request_id=submission_id
            ).first()
            if existing_order:
                if (
                    existing_order.order_type != Order.OrderType.FARM_SALE
                    or request.data.get("order_type") != Order.OrderType.FARM_SALE
                ):
                    raise ValidationError(
                        {"submission_id": "This submission ID is already in use."}
                    )
                return Response(
                    OrderReceiptSerializer(existing_order).data,
                    status=status.HTTP_200_OK,
                )
        serializer = OrderCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        guest_cart = data.pop("_guest_cart", None)
        items = data.pop("items")
        try:
            with transaction.atomic():
                order = Order.objects.create(**data)
        except IntegrityError:
            submission_id = data.get("public_request_id")
            existing_order = (
                Order.objects.filter(public_request_id=submission_id).first()
                if submission_id
                else None
            )
            if existing_order is None:
                raise
            return Response(
                OrderReceiptSerializer(existing_order).data,
                status=status.HTTP_200_OK,
            )
        total = 0
        for line in items:
            product = line["product"]
            quantity = line["quantity"]
            line_total = product.price_ugx * quantity
            OrderItem.objects.create(
                order=order,
                product=product,
                product_name=product.name,
                unit_price_ugx=product.price_ugx,
                quantity=quantity,
                line_total_ugx=line_total,
            )
            total += line_total
        order.total_ugx = total
        order.save(update_fields=["total_ugx", "updated_at"])
        if guest_cart:
            guest_cart.items.all().delete()
        transaction.on_commit(lambda: notify_new_order(order), robust=True)
        transaction.on_commit(lambda: notify_order_created(order), robust=True)
        return Response(
            OrderReceiptSerializer(order).data, status=status.HTTP_201_CREATED
        )


class OrderTrack(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "order_track"

    def post(self, request):
        serializer = OrderTrackingRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order = get_object_or_404(
            Order.objects.filter(archived_at__isnull=True).prefetch_related(
                "items", "payments__receipt"
            ),
            number__iexact=serializer.validated_data["number"].strip(),
            email__iexact=serializer.validated_data["email"],
        )
        if order.created_at <= timezone.now() - ORDER_TRACKING_RETENTION:
            return Response(
                {"detail": "Online order tracking is available for two days after placement."},
                status=status.HTTP_410_GONE,
            )
        return Response(OrderTrackingSerializer(order).data)


class OrderHistoryCodeRequest(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "order_history_code"

    def post(self, request):
        serializer = OrderHistoryCodeRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"].strip().casefold()
        now = timezone.now()
        generic_response = {
            "detail": (
                "If this email has orders from the last two days, "
                "a verification code will be sent."
            )
        }
        recent_orders = Order.objects.filter(
            archived_at__isnull=True,
            email__iexact=email,
            created_at__gt=now - ORDER_TRACKING_RETENTION,
        )
        if not recent_orders.exists():
            return Response(generic_response)

        OrderEmailVerification.objects.filter(
            created_at__lt=now - timedelta(days=1),
        ).delete()
        recent_requests = OrderEmailVerification.objects.filter(
            email__iexact=email,
            created_at__gte=now - timedelta(hours=1),
        ).count()
        if recent_requests >= 3:
            return Response(generic_response)

        OrderEmailVerification.objects.filter(
            email__iexact=email,
            consumed_at__isnull=True,
        ).update(consumed_at=now)
        code = f"{secrets.randbelow(1_000_000):06d}"
        verification = OrderEmailVerification.objects.create(
            email=email,
            code_hash=make_password(code),
            expires_at=now + timedelta(minutes=10),
        )
        if not send_order_history_verification_code(email, code):
            verification.consumed_at = now
            verification.save(update_fields=["consumed_at"])
            return Response(
                {"detail": "Could not send a verification code. Please try again later."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(generic_response)


class OrderHistoryCodeVerify(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "order_history_verify"

    @transaction.atomic
    def post(self, request):
        serializer = OrderHistoryCodeVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"].strip().casefold()
        code = serializer.validated_data["code"]
        now = timezone.now()
        verification = (
            OrderEmailVerification.objects.select_for_update()
            .filter(email__iexact=email, consumed_at__isnull=True)
            .first()
        )
        if verification is None or verification.expires_at <= now:
            return Response(
                {"detail": "The verification code is invalid or expired."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if verification.attempts >= 5:
            return Response(
                {"detail": "Too many incorrect codes. Request a new code."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not check_password(code, verification.code_hash):
            verification.attempts += 1
            if verification.attempts >= 5:
                verification.consumed_at = now
            verification.save(update_fields=["attempts", "consumed_at"])
            return Response(
                {"detail": "The verification code is invalid or expired."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        verification.consumed_at = now
        verification.save(update_fields=["consumed_at"])
        orders = Order.objects.filter(
            archived_at__isnull=True,
            email__iexact=email,
            created_at__gt=now - ORDER_TRACKING_RETENTION,
        ).prefetch_related("items", "payments__receipt")
        return Response({"orders": OrderTrackingSerializer(orders, many=True).data})


class ReservationCreate(APIView):
    throttle_scope = "reservation_create"

    @transaction.atomic
    def post(self, request):
        serializer = ReservationCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        lodge = Lodge.objects.select_for_update().get(
            pk=serializer.validated_data["lodge"].pk
        )
        validate_lodge_stay(
            lodge=lodge,
            check_in=serializer.validated_data["check_in"],
            check_out=serializer.validated_data["check_out"],
            adults=serializer.validated_data["adults"],
            children=serializer.validated_data["children"],
            status=LodgeReservation.Status.PENDING,
        )
        reservation = serializer.save()
        transaction.on_commit(
            lambda: notify_new_reservation(reservation),
            robust=True,
        )
        transaction.on_commit(
            lambda: notify_staff_new_reservation(reservation),
            robust=True,
        )
        return Response(
            ReservationReceiptSerializer(reservation).data,
            status=status.HTTP_201_CREATED,
        )
